"""End-to-end orchestration: parse a source .3mf, classify + remap its
active config for a different printer, and produce the converted .3mf.

Supports any pair among the registered models below: Snapmaker U1 and every
Bambu Lab model the vendored BBL library (profiles/bambu_h2c -- the full
vendor directory, not H2C-only) actually defines a "<model> 0.4 nozzle"
system preset for. Verification depth varies by model -- see
convert/color_mapping.py's module docstring for exactly what's confirmed
against a real project file (H2C, H2D, A1 mini) versus best-effort
(everything else in the same hotend class). Models outside this registry
are rejected with a clear error rather than silently extrapolated.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from convert.color_mapping import hotend_class, map_colors_to_bambu, map_colors_to_u1, remap_object_extruders
from convert.filament_defaults import fill_missing_filament_defaults
from convert.filament_mapping import map_filaments_to_target
from convert.filament_slots import normalize_filament_slots
from convert.filament_variants import expand_per_variant_options
from convert.layer_heights import clamp_layer_height_profile
from convert.paint_transfer import remap_paint_colors
from convert.plate_layout import bed_size, relayout_for_target_bed
from convert.project_identity import declare_bambu_project, sanitize_bambu_plate_names
from convert.purge_matrix import flush_multiplier_for_target, reshape_purge_matrix
from convert.report import ChangeReport
from convert.settings_diff import compute_different_settings_to_system
from core.archive import PathOrStream, ThreeMFArchive
from core.field_policy import FieldPolicy
from core.model_settings import ModelSettings, set_plate_filament_maps
from core.preset_resolver import PresetLibrary, flatten
from core.shapes import harmonize_shapes
from core.slicer_owned import strip_slicer_owned
from core.project_settings import ProjectSettings
from core.vocabulary import (
    filter_to_vocabulary,
    load_enums,
    load_option_types,
    load_ranges,
    load_variant_options,
    load_vocabulary,
    repair_enum_values,
    repair_out_of_range,
    repair_value_types,
)

PROFILES_ROOT = Path(__file__).parent.parent / "profiles"

# slug -> exact printer_model string, taken from the vendored system machine
# presets themselves (profiles/bambu_h2c/machine/*.json's own "printer_model"
# field), not guessed -- see the diagnostic that built this list.
MODEL_REGISTRY: dict[str, str] = {
    "u1": "Snapmaker U1",
    "h2c": "Bambu Lab H2C",
    "h2d": "Bambu Lab H2D",
    "h2d-pro": "Bambu Lab H2D Pro",
    "h2s": "Bambu Lab H2S",
    "x2d": "Bambu Lab X2D",
    "a1": "Bambu Lab A1",
    "a1-mini": "Bambu Lab A1 mini",
    "a2l": "Bambu Lab A2L",
    "p1p": "Bambu Lab P1P",
    "p1s": "Bambu Lab P1S",
    "p2s": "Bambu Lab P2S",
    "x1": "Bambu Lab X1",
    "x1c": "Bambu Lab X1 Carbon",
    "x1e": "Bambu Lab X1E",
}
_MODEL_BY_PRINTER_MODEL = {v: k for k, v in MODEL_REGISTRY.items()}

# Models with enough real-project verification (see color_mapping.py) to
# recommend without a "largely unverified" caveat. Everything else in
# MODEL_REGISTRY still works (same general mechanism), just less checked.
_WELL_VERIFIED_MODELS = {"u1", "h2c", "h2d", "a1-mini"}


def _vendor_dir(slug: str) -> Path:
    return PROFILES_ROOT / ("snapmaker_u1" if slug == "u1" else "bambu_h2c")


def _machine_preset_name(slug: str) -> str:
    model = MODEL_REGISTRY[slug]
    return f"{model} (0.4 nozzle)" if slug == "u1" else f"{model} 0.4 nozzle"


# Bambu abbreviates three models inside preset names, so the tag cannot be
# derived from the model's label for them. Deriving it anyway produced
# "@BBL X1 Carbon", which no preset carries: nothing matched, the tie fell
# through to the shortest name, and an X1 Carbon project was handed
# "Bambu PLA Basic @BBL A1" -- along with every value filled in from it.
_MODEL_TAGS = {"x1c": "@BBL X1C", "a1-mini": "@BBL A1M", "h2d-pro": "@BBL H2DP"}


def _model_tag(slug: str) -> str:
    """The marker a vendor puts in filament preset names to tie them to a
    printer -- "Bambu PLA Basic @BBL H2C", "Snapmaker PLA Matte @U1"."""
    if slug == "u1":
        return "@U1"
    return _MODEL_TAGS.get(slug) or f"@BBL {MODEL_REGISTRY[slug].removeprefix('Bambu Lab ')}"


# Whole Metadata/ files dropped rather than carried over -- see
# policy/field_map.yaml's trailing comment for why each is safe to drop.
# Settings whose length tracks the project's filament count rather than the
# printer's hardware, so the target preset is not a valid shape reference.
_FILAMENT_SIZED_KEYS = {
    "filament_colour", "filament_type", "filament_settings_id", "filament_ids", "filament_map",
    "different_settings_to_system", "flush_volumes_matrix", "flush_volumes_vector",
}

_DROP_FILE_PREFIXES = ("Metadata/filament_settings_", "Metadata/process_settings_", "Metadata/machine_settings_")
_DROP_FILE_NAMES = ("slice_info.config", "filament_sequence.json")


def _is_dropped_file(name: str) -> bool:
    if name.startswith(_DROP_FILE_PREFIXES):
        return True
    base = name.rsplit("/", 1)[-1]
    if base in _DROP_FILE_NAMES:
        return True
    # plate_N.json is the slice summary; plate_N.gcode (and its .md5) is the
    # source printer's actual toolpath, which a .gcode.3mf carries alongside
    # the project. Shipping that inside a file that now claims to be for a
    # different machine is the one thing conversion must never do.
    return base.startswith("plate_") and (base.endswith(".json") or ".gcode" in base)


class UnsupportedSourceError(ValueError):
    pass


def detect_vendor(project: ProjectSettings) -> str:
    """Returns the registry slug (e.g. "h2d", "a1-mini", "u1") for a
    project's active printer_model, or raises if it's not a model this tool
    has any data for."""
    model = project.printer_model or ""
    slug = _MODEL_BY_PRINTER_MODEL.get(model)
    if slug is None:
        named = f"this project is set up for {model!r}, which" if model else "this project doesn't say which printer it is for, so it"
        raise UnsupportedSourceError(
            f"{named} can't be converted. Supported printers: "
            f"{', '.join(sorted(MODEL_REGISTRY.values()))}."
        )
    return slug


def _read_project(archive: ThreeMFArchive) -> ProjectSettings:
    """The project's settings, or a ValueError a person can act on.

    Both callers show the message to whoever uploaded the file, so it says
    what is wrong with the file rather than quoting the JSON parser at them.
    """
    text = archive.get_text("Metadata/project_settings.config")
    if text is None:
        raise ValueError(
            "this isn't a project saved from a slicer -- it holds no print settings. "
            "Open it in the slicer and use File > Save Project As, then convert that file."
        )
    try:
        project = ProjectSettings.parse(text)
    except ValueError:
        project = None
    if project is None or not isinstance(project.data, dict):
        raise ValueError("the print settings inside this project are damaged and can't be read.")
    if not archive.has("3D/3dmodel.model"):
        raise ValueError("this file holds print settings but no models, so there is nothing to convert.")
    return project


@dataclass
class ConversionResult:
    source_vendor: str
    target_vendor: str
    filament_count: int
    warnings: list[str] = field(default_factory=list)
    # Everything conversion did, not just the parts that need attention --
    # see convert/report.py for why both exist.
    report: ChangeReport = field(default_factory=ChangeReport)

    def note(
        self,
        category: str,
        title: str,
        *,
        detail: str = "",
        items: Iterable[str] = (),
        warning: str | None = None,
    ) -> None:
        """Record a change, and optionally the warning sentence for it.

        One call site for both keeps the two from drifting: every warning is
        a change, so a change recorded without its warning (or the reverse)
        would mean the change list and the warning list disagree about what
        happened.
        """
        self.report.add(category, title, detail=detail, items=items, needs_check=warning is not None)
        if warning is not None:
            self.warnings.append(warning)


@dataclass
class SourceInfo:
    vendor: str
    printer_model: str
    filament_count: int
    available_targets: list[str]


def inspect_source(source_path: PathOrStream) -> SourceInfo:
    """Cheap peek at a .3mf's active printer/color config, without doing any
    conversion work -- used by the web UI to show what it detected and let
    the user pick a target before committing to a conversion."""
    # Closed on the way out: inspection reads one small part, and leaving the
    # container open would hold a file handle for a request that is done with it.
    with ThreeMFArchive.open(source_path) as archive:
        project = _read_project(archive)
    vendor = detect_vendor(project)
    return SourceInfo(
        vendor=vendor,
        printer_model=project.printer_model or "",
        filament_count=len(project.filament_colour),
        available_targets=[slug for slug in MODEL_REGISTRY if slug != vendor],
    )


def convert(source_path: PathOrStream, target: str) -> tuple[ThreeMFArchive, ConversionResult]:
    if target not in MODEL_REGISTRY:
        raise ValueError(f"unknown target {target!r}, expected one of {sorted(MODEL_REGISTRY)}")

    archive = ThreeMFArchive.open(source_path)
    project = _read_project(archive)

    source_vendor = detect_vendor(project)
    if source_vendor == target:
        raise ValueError(f"source is already {target} ({project.printer_model!r}) -- nothing to convert")

    policy = FieldPolicy.load()
    passthrough, _regenerate_src, _drop = policy.split(project.data)

    target_library = PresetLibrary(_vendor_dir(target))
    target_preset_name = _machine_preset_name(target)
    target_machine = target_library.get("machine", target_preset_name)
    if target_machine is None:
        raise LookupError(f"{target_preset_name!r} not found in {_vendor_dir(target)}")
    flat_target_machine = flatten("machine", target_machine, target_library)

    # Real files do not always agree with themselves about how many filaments
    # they have, and every count downstream is derived from this one -- see
    # convert/filament_slots.py for the two projects that made it necessary.
    slots = normalize_filament_slots(
        colour=project.filament_colour,
        type_=project.filament_type,
        settings_id=project.filament_settings_id,
        extra_lengths={
            key: len(value)
            for key in ("filament_ids", "filament_map")
            if isinstance(value := project.get(key), list)
        },
    )

    if target == "u1":
        mapping = map_colors_to_u1(slots.colour, slots.type, slots.settings_id)
    else:
        mapping = map_colors_to_bambu(
            MODEL_REGISTRY[target],
            slots.colour,
            slots.type,
            slots.settings_id,
            target_library,
            target_preset_name,
        )

    result = ConversionResult(
        source_vendor=source_vendor,
        target_vendor=target,
        filament_count=len(mapping.filament_colour),
    )
    for warning in slots.warnings:
        result.note("filaments", warning, warning=warning)
    for warning in mapping.warnings:
        result.note("colors", warning, warning=warning)

    # Slot numbers only move when the target routes colors differently; saying
    # so when they didn't would be noise, so add_rename drops the no-ops.
    result.report.add_rename(
        "colors",
        "Colour slots re-routed",
        [(f"slot {src}", f"slot {dst}") for src, dst in sorted(mapping.slot_map.items())],
        detail="Painted triangles and per-object assignments follow this mapping.",
    )
    if target not in _WELL_VERIFIED_MODELS:
        result.note(
            "verify",
            f"{MODEL_REGISTRY[target]} is a best-effort target",
            detail="Same mechanism as the verified models in its hardware class, but no real project "
            "file from this machine has been checked field-by-field.",
            warning=f"{MODEL_REGISTRY[target]} isn't independently verified against a real project file -- "
            "it uses the same mechanism as verified models in its hardware class, but double-check "
            "the result opens cleanly in Bambu Studio before printing.",
        )

    # Every model is targeted at its 0.4 nozzle preset, so a project sliced for
    # a different nozzle keeps its line widths and flow while landing on a
    # profile built for a nozzle it wasn't sliced for. That opens and prints,
    # which is exactly why it needs saying -- nothing else in the file will.
    source_variant = str(project.get_scalar("printer_variant", default="") or "")
    if source_variant and source_variant != "0.4":
        result.note(
            "verify",
            f"Source was sliced for a {source_variant} mm nozzle",
            detail=f"Only the 0.4 mm profile is available for {MODEL_REGISTRY[target]}, so the project "
            "lands on it. Re-check line widths, flow and layer height before printing.",
            warning=f"source project uses a {source_variant} mm nozzle but only the 0.4 mm target profile "
            "is supported -- review line width and flow settings after opening.",
        )

    new_config = dict(passthrough)
    # Fill every regenerate-bucket key the target machine preset actually defines,
    # except ones this target's hardware class must never carry (see mapping.exclude_fields) --
    # not "drop everything and hope the slicer has a sane fallback."
    regenerated: list[str] = []
    for key in policy.regenerate:
        if key in mapping.exclude_fields:
            continue
        if key in flat_target_machine:
            new_config[key] = flat_target_machine[key]
            regenerated.append(key)
    # Color/AMS routing (computed, not a flat machine-preset copy) wins over the generic fill above.
    new_config.update(mapping.target_fields)
    # Machine identity, set explicitly regardless of what the source called these.
    identity_before = {k: project.get(k) for k in ("printer_settings_id", "printer_model", "printer_variant")}
    new_config["printer_settings_id"] = target_preset_name
    new_config["printer_model"] = flat_target_machine.get("printer_model", MODEL_REGISTRY[target])
    new_config["printer_variant"] = flat_target_machine.get("printer_variant", "0.4")
    target_print_profile_name = flat_target_machine.get("default_print_profile", project.print_settings_id)
    new_config["print_settings_id"] = target_print_profile_name

    result.report.add_rename(
        "printer",
        "Printer identity rewritten",
        [(str(identity_before[k] or "(unset)"), str(new_config[k])) for k in identity_before],
        detail=f"The project now declares itself a {MODEL_REGISTRY[target]} project.",
    )
    result.report.add_rename(
        "process",
        "Print preset re-pointed",
        [(str(project.print_settings_id or "(unset)"), str(target_print_profile_name))],
        detail="The source's own print values are kept and marked as deviations from this preset.",
    )
    result.report.add(
        "settings",
        f"{len(regenerated)} machine setting(s) regenerated from the target's preset",
        detail="Printer identity, kinematics, G-code and host-connection fields come from the target's "
        "own system preset; everything else passes through from the source unchanged.",
        items=sorted(regenerated),
    )

    # Re-point the filament presets at ones the target actually has. Keeping the
    # source's names leaves a dangling reference to a "custom" preset whose
    # definition conversion deletes, which Bambu Studio rejects outright --
    # see convert/filament_mapping.py.
    filament_mapping = map_filaments_to_target(
        filament_types=mapping.filament_type,
        target_library=target_library,
        model_tag=_model_tag(target),
        fallback_preset=(flat_target_machine.get("default_filament_profile") or [None])[0],
        # Only the 0.4 profile is targeted for every model, so this is the
        # nozzle the filament presets have to match -- picking one published
        # for a different nozzle is what this prevents.
        nozzle=str(new_config.get("printer_variant") or "0.4"),
    )
    # These two pass through from the source and are normally identical to
    # what came in. Writing them explicitly matters only when the source's
    # filament arrays disagreed and normalize_filament_slots padded them --
    # otherwise the padding would never reach the output and the project would
    # keep declaring fewer colours than it has filaments.
    new_config["filament_colour"] = mapping.filament_colour
    new_config["filament_type"] = mapping.filament_type

    new_config["filament_settings_id"] = filament_mapping.filament_settings_id
    # The catalogue codes must move with the names. Rewriting one and not the
    # other leaves the project claiming a Bambu preset while still carrying the
    # source vendor's id -- see convert/filament_mapping.py.
    new_config["filament_ids"] = filament_mapping.filament_ids
    new_config["filament_vendor"] = filament_mapping.filament_vendor
    for warning in filament_mapping.warnings:
        result.note("filaments", warning, warning=warning)
    result.report.add_rename(
        "filaments",
        "Filament presets re-pointed at ones the target has",
        zip(project.filament_settings_id, filament_mapping.filament_settings_id),
        detail="A preset name the target doesn't know reads to it as a custom preset whose definition "
        "should be bundled in the project -- and conversion drops those bundles.",
    )

    # A real project file is a flattened preset plus the user's overrides. A
    # converted one carried only what the source happened to have, which left
    # most of the target's filament keys absent -- and the slicer does not
    # always fall back to the preset the project names. `filament_prime_volume`
    # is the case that surfaced it: absent, Bambu Studio reads the partial
    # purge volume as zero and warns about colour mixing. Runs before the
    # per-variant expansion below so the values it adds are widened with
    # everything else. See convert/filament_defaults.py.
    defaults = fill_missing_filament_defaults(
        new_config,
        filament_settings_id=filament_mapping.filament_settings_id,
        target_library=target_library,
        filament_count=result.filament_count,
    )
    new_config = defaults.config
    if defaults.filled:
        result.report.add(
            "filaments",
            f"Filled {len(defaults.filled)} filament setting(s) from the target's own presets",
            detail="The project had no value for these, so each slot takes the value of the preset it "
            "now names. They are the preset's own values, so none of them is marked as a deviation -- "
            "the file just stops being silent about settings it was always going to inherit.",
            items=defaults.filled,
        )

    # A dual-hotend target stores every per-filament setting once per extruder
    # variant. The source printer is single-variant, so its arrays are half the
    # length the target indexes into -- and that alone gets the project
    # rejected. See convert/filament_variants.py.
    expansion = expand_per_variant_options(
        new_config,
        variant_options=load_variant_options(_vendor_dir(target)),
        filament_count=result.filament_count,
        variant_names=mapping.filament_variants,
    )
    new_config = expansion.config
    if expansion.expanded:
        result.note(
            "settings",
            f"Expanded {len(expansion.expanded)} per-filament setting(s) to one entry per extruder variant",
            detail=f"{MODEL_REGISTRY[target]} has more than one extruder variant and stores these once "
            "per variant; the source printer has one, so its arrays were half the length the target "
            "indexes into. Values are unchanged.",
            items=sorted(expansion.expanded),
            warning=f"expanded {len(expansion.expanded)} per-filament setting(s) to one entry per extruder "
            f"variant, as {MODEL_REGISTRY[target]} stores them per variant.",
        )

    # Drop everything the target slicer has no definition for. The source is a
    # different fork with ~200 settings of its own, and handing those to the
    # target makes it reject the project outright -- see core/vocabulary.py.
    # This runs before the deviation list below so that list can never name a
    # key that is no longer in the config.
    new_config, dropped = filter_to_vocabulary(new_config, load_vocabulary(_vendor_dir(target)))
    if dropped:
        result.note(
            "settings",
            f"Dropped {len(dropped)} setting(s) the target's slicer doesn't define",
            detail=f"{MODEL_REGISTRY[target]}'s slicer is a different OrcaSlicer fork and has never heard "
            "of these; keeping them would make it refuse to open the file. Its own defaults apply.",
            items=sorted(dropped),
            warning=f"dropped {len(dropped)} setting(s) that {MODEL_REGISTRY[target]}'s slicer doesn't define "
            f"(e.g. {', '.join(dropped[:3])}) -- they have no equivalent on the target and keeping "
            "them would make it refuse to open the file.",
        )

    # Shared option names don't guarantee shared *values*: Snapmaker writes
    # `ironing_pattern: rectilinear`, which Bambu Studio can't parse. Substitute
    # the target preset's own value for anything outside its enum.
    flat_target_print = (
        flatten("process", target_library.get("process", target_print_profile_name), target_library)
        if target_library.get("process", target_print_profile_name) is not None
        else {}
    )
    new_config, substitutions = repair_enum_values(
        new_config,
        target_enums=load_enums(_vendor_dir(target)),
        source_enums=load_enums(_vendor_dir(source_vendor)),
        fallbacks={**flat_target_print, **flat_target_machine},
    )
    # Same story one level down: the forks also disagree about a setting's
    # *type*, and a value the target can't parse for its declared type is
    # fatal -- it aborts the whole config load, which the slicer then reports
    # as an invalid configuration file with no geometry.
    new_config, retyped = repair_value_types(
        new_config,
        option_types=load_option_types(_vendor_dir(target)),
        fallbacks={**flat_target_print, **flat_target_machine},
    )
    substitutions += retyped

    # Bounds diverge as well, and this is the failure that hides: Orca reports
    # "invalid values found in the 3mf" and quietly substitutes its own
    # defaults, so the project opens but the settings never arrive.
    new_config, rebounded = repair_out_of_range(
        new_config,
        ranges=load_ranges(_vendor_dir(target)),
        fallbacks={**flat_target_print, **flat_target_machine},
    )
    substitutions += rebounded
    if substitutions:
        result.note(
            "settings",
            f"Replaced {len(substitutions)} value(s) the target can't accept",
            detail="Shared setting names don't guarantee shared values, types or bounds between the two "
            "forks. Each of these was translated by its human label where possible, and otherwise "
            "replaced with the target's own value.",
            items=list(substitutions),
            warning=f"{MODEL_REGISTRY[target]} doesn't accept some of the source's setting values; "
            f"used its own instead ({'; '.join(substitutions)}).",
        )

    # Drop settings the target stores with a different arity -- typically a
    # per-extruder vector where the source has one number. Keeping them (and
    # marking them as deliberate overrides below) produced a project that
    # loaded its config but showed no geometry. See core/shapes.py.
    new_config, shape_dropped, shape_reshaped, shape_collapsed = harmonize_shapes(
        new_config,
        target_defaults={**flat_target_print, **flat_target_machine},
        keep=load_variant_options(_vendor_dir(target)) | _FILAMENT_SIZED_KEYS,
        target_types=load_option_types(_vendor_dir(target)),
    )
    if shape_reshaped:
        result.note(
            "settings",
            f"Reshaped {len(shape_reshaped)} setting(s) into the target's storage arity",
            detail="A setting one fork stores as a single number the other stores once per extruder. "
            "The values themselves are unchanged.",
            items=sorted(shape_reshaped),
            warning=f"rewrote {len(shape_reshaped)} setting(s) into the shape {MODEL_REGISTRY[target]} stores "
            f"them in (e.g. {', '.join(shape_reshaped[:3])}); the values themselves are unchanged.",
        )
    if shape_collapsed:
        result.note(
            "settings",
            f"Took the primary extruder's value for {len(shape_collapsed)} per-extruder setting(s)",
            detail=f"{MODEL_REGISTRY[target]} stores each of these as one value while the source stores "
            "one per nozzle variant, and the variants disagree. The first entry is the first extruder's "
            "standard nozzle -- the configuration the project actually prints with -- so that value is "
            "used and the other variants' are discarded.",
            items=sorted(shape_collapsed),
            warning=f"kept the primary extruder's value for {len(shape_collapsed)} per-extruder setting(s) "
            f"that {MODEL_REGISTRY[target]} stores as a single value "
            f"(e.g. {', '.join(shape_collapsed[:3])}); other nozzle variants' values were discarded.",
        )
    if shape_dropped:
        result.note(
            "settings",
            f"Dropped {len(shape_dropped)} per-extruder setting(s) that disagree across extruders",
            detail=f"{MODEL_REGISTRY[target]} stores each of these as one value, and the source's "
            "extruders don't agree on what it should be -- so there is no single correct answer to "
            "carry over. The target's own value applies.",
            items=sorted(shape_dropped),
            warning=f"dropped {len(shape_dropped)} setting(s) whose per-extruder values disagree and which "
            f"{MODEL_REGISTRY[target]} stores as a single value (e.g. {', '.join(shape_dropped[:3])}); "
            "its own values apply.",
        )

    # Hand the machine layer back to the slicer. Its widths depend on how the
    # installed version pairs printer variants with filament compatibility, and
    # guessing them is what produced "Invalid configuration file" -- see
    # core/slicer_owned.py.
    new_config, slicer_keys = strip_slicer_owned(new_config, load_variant_options(_vendor_dir(target)))

    # Three of those are stripped because they name the *source* machine, and
    # then have to be re-stated for the target rather than left absent.
    #
    # `print_compatible_printers` is the one that matters. A real U1 project
    # written by Snapmaker Orca carries `['Snapmaker U1 (0.4 nozzle)']`; the
    # target's process preset does not define it, so nothing fills the gap if
    # conversion leaves it out. A print config that lists no compatible printer
    # is not applicable to the printer the project selects, and the slicer
    # falls back to its default profile -- which presents exactly as "none of
    # my settings came across", with the values sitting correctly in the file
    # and correctly declared as deviations the whole time.
    # `version` is the config-format version, and a converted project inherits
    # the *source* slicer's. That is not cosmetic: the target refuses to apply
    # a config claiming to come from a version newer than itself.
    #
    # This is the failure it fixes, and it was reported as "it converts but
    # arrives without any settings, only colours". A current Bambu Studio
    # writes 02.05.00.66; Snapmaker Orca is built on OrcaSlicer 1.10.1.50 and
    # discards the whole config as too new. Geometry and paint still load, so
    # the models and their colours appear and every setting is the target's
    # default -- with the file's values sitting in it, correctly declared as
    # deviations, being ignored wholesale.
    #
    # Proven by changing this one field on an otherwise identical file: the
    # preset went from unmarked to "* 0.20 Standard @Snapmaker U1", and first
    # layer height from the preset's 0.25 to the project's 0.2. The `version`
    # in the config is enough on its own -- the authoring-application string in
    # 3dmodel.model can stay as it is, which matters because that part is the
    # geometry and reaches 137 MB on a real U1 project.
    #
    # The honest value is the version of the preset library this config was
    # built from: everything in it comes from those presets. Bambu's vendored
    # presets declare none, so a Bambu target keeps what the source had --
    # which is what the verified U1-to-Bambu path already does.
    target_library_version = flat_target_machine.get("version")
    if target_library_version:
        new_config["version"] = target_library_version

    # Purge volumes are stored per filament *pair*, so their size follows the
    # hotend class and they cannot simply be carried across one. Dropping them
    # with the rest of the machine layer assumed the slicer would supply its
    # own; it does not. Bambu Studio reports "Purge volumes matrix do not match
    # to the correct size!" and sets partial purging to zero, which means
    # colour bleeding into the model on every tool change.
    target_is_dual = target != "u1" and hotend_class(target_machine) == "vortek"
    purge = reshape_purge_matrix(
        matrix=project.get("flush_volumes_matrix"),
        vector=project.get("flush_volumes_vector"),
        filament_count=result.filament_count,
        target_is_dual_hotend=target_is_dual,
    )

    # The multiplier scales every entry of that matrix, so dropping it undoes
    # the matrix entirely -- "Partial purging volume set to 0". No preset
    # defines it, so nothing filled it back in. See convert/purge_matrix.py.
    new_config["flush_multiplier"] = flush_multiplier_for_target(
        project.get("flush_multiplier"), target_is_dual_hotend=target_is_dual
    )
    if purge.matrix:
        new_config["flush_volumes_matrix"] = purge.matrix
        if purge.vector:
            new_config["flush_volumes_vector"] = purge.vector
        result.report.add(
            "colors",
            f"Rebuilt the purge volume matrix for {MODEL_REGISTRY[target]}",
            detail="Purge volumes are stored per filament pair, so the matrix is sized by the target's "
            "hotend count -- one block per filament pair on a single hotend, two on a dual. Your own "
            "volumes are reshaped rather than replaced, since they were computed from your colours.",
        )
    for warning in purge.warnings:
        result.note("colors", warning, warning=warning)

    new_config["print_compatible_printers"] = [target_preset_name]
    for key in ("default_print_profile", "default_filament_profile"):
        if key in flat_target_machine:
            new_config[key] = flat_target_machine[key]
    if slicer_keys:
        result.note(
            "settings",
            f"Left {len(slicer_keys)} machine setting(s) for the slicer to fill in",
            detail="Nozzle variants, per-extruder kinematics and AMS routing can't be synthesised "
            "statically -- their widths depend on the installed slicer version. Omitting them and "
            "letting the slicer supply them is what makes the file load. Purge volumes used to be "
            "left here too; they are not, because the slicer does not in fact supply them.",
            items=sorted(slicer_keys),
            warning=f"left {len(slicer_keys)} machine setting(s) for {MODEL_REGISTRY[target]}'s slicer to fill in "
            "from its own presets (nozzle variants, per-extruder kinematics, AMS routing).",
        )

    # The project now names the target's stock print preset while carrying the
    # source's own print values. Tell the slicer which of those values deviate,
    # or it will serve the preset's defaults and discard them -- see
    # convert/settings_diff.py for how that failure was found.
    target_print_profile = target_library.get("process", target_print_profile_name)
    if target_print_profile is not None:
        # One flattened target preset per slot, in slot order. Each slot's
        # values have to be declared against the preset that slot now names, or
        # the slicer serves the preset's own -- the same failure the print
        # section prevents, one scope down. See convert/settings_diff.py.
        flat_filament_profiles: list[dict | None] = []
        for preset_name in filament_mapping.filament_settings_id:
            preset = target_library.get("filament", preset_name) if preset_name else None
            flat_filament_profiles.append(
                flatten("filament", preset, target_library) if preset is not None else None
            )

        deviations = compute_different_settings_to_system(
            config=new_config,
            flat_print_profile=flatten("process", target_print_profile, target_library),
            filament_count=result.filament_count,
            flat_filament_profiles=flat_filament_profiles,
        )
        new_config["different_settings_to_system"] = deviations
        # deviations[0] is the print-config slot; the rest are per-filament.
        kept = sorted(str(deviations[0]).split(";")) if deviations and deviations[0] else []
        result.report.add(
            "process",
            f"{len(kept)} print setting(s) kept from the source and marked as deviations",
            detail="Carrying a value over isn't enough: the file has to declare that it differs from the "
            "preset it names, or the slicer serves the preset's default instead and the source's value "
            "is silently discarded.",
            items=kept,
        )
        filament_marked = sum(len(str(s).split(";")) for s in deviations[1:-1] if s)
        if filament_marked:
            slots_with = [
                f"slot {i + 1} ({filament_mapping.filament_settings_id[i]}): {len(str(s).split(';'))}"
                for i, s in enumerate(deviations[1:-1])
                if s
            ]
            result.report.add(
                "filaments",
                f"{filament_marked} filament setting(s) across {len(slots_with)} slot(s) marked as deviations",
                detail="Each slot now names one of the target's own filament presets, so any value it "
                "differs on -- bed and nozzle temperatures, flow ratio, max volumetric speed -- has to "
                "be declared or the slicer serves the preset's value instead.",
                items=slots_with,
            )
    else:
        result.note(
            "process",
            "Per-setting deviations could not be marked",
            detail=f"The target's print preset {target_print_profile_name!r} isn't in the vendored profile "
            "library, so there was nothing to diff against.",
            warning=f"target print preset {target_print_profile_name!r} not found in the vendored profile "
            "library, so per-setting deviations couldn't be marked -- the slicer may reset print "
            "settings (layer height, infill, walls) to its own defaults when opening this file.",
        )

    archive.set_text("Metadata/project_settings.config", ProjectSettings(data=new_config).to_json())

    # Bambu Studio's importer only loads a project's configuration and plate
    # membership when 3dmodel.model declares an Application starting with
    # "BambuStudio-". A Snapmaker source says "Snapmaker_Orca-2.4.0", so the
    # geometry loaded and the plates and settings did not -- objects scattered
    # across one plate with every setting at the target's default. It is a
    # dialect marker, not a claim of authorship, so the original is kept beside
    # it as Crossprint:SourceApplication.
    if target != "u1" and declare_bambu_project(archive):
        result.note(
            "files",
            "Declared the Bambu project dialect so plates and settings load",
            detail="Bambu Studio reads project config and plate membership only from a file whose "
            "Application metadata starts with BambuStudio-. The source's own value is kept as "
            "Crossprint:SourceApplication.",
        )

    model_settings_text = archive.get_text("Metadata/model_settings.config")
    if model_settings_text is not None:
        ms = ModelSettings.parse(model_settings_text)
        remap_object_extruders(ms, mapping.slot_map)
        if target != "u1":
            renamed = sanitize_bambu_plate_names(ms)
            if renamed:
                result.note(
                    "geometry",
                    f"Renamed {len(renamed)} plate(s) Bambu will not accept",
                    detail="Bambu rejects filename-reserved characters in a plate's display name; "
                    "this project had a plate called \"Lid fillers / Plexiglas model\".",
                    items=renamed,
                )
        # Each plate carries its own copy of the extruder assignment and the
        # slicer reads that one, so a plate left saying every slot feeds
        # extruder 1 overrides a project that routed TPU to extruder 2.
        plate_map = new_config.get("filament_map")
        if isinstance(plate_map, list) and plate_map:
            updated = set_plate_filament_maps(ms, plate_map)
            if updated:
                result.report.add(
                    "colors",
                    f"Updated the extruder assignment on {updated} plate(s)",
                    detail="Each plate stores its own copy, and the slicer reads the plate's rather "
                    "than the project's.",
                )
        archive.set_text("Metadata/model_settings.config", ms.to_xml())

    # Object coordinates are absolute and laid out from the *source* bed. Move
    # them onto the target's bed, or they sit in a corner of a larger one and
    # fall outside a smaller one -- see convert/plate_layout.py.
    layout = relayout_for_target_bed(
        archive,
        model_settings_xml=archive.get_text("Metadata/model_settings.config"),
        source_bed=bed_size(project.get_list("printable_area")),
        target_bed=bed_size(flat_target_machine.get("printable_area")),
    )
    if layout.objects_moved:
        result.note(
            "geometry",
            f"Re-placed {layout.objects_moved} object(s) across {layout.plate_count} plate(s)",
            detail="Object positions are absolute, in a world laid out as a grid of plates spaced from "
            f"the *source* bed. Left alone they would land outside {MODEL_REGISTRY[target]}'s printable "
            "area; each object keeps the plate the user put it on.",
            warning=f"re-placed {layout.objects_moved} object(s) across {layout.plate_count} plate(s) for "
            f"{MODEL_REGISTRY[target]}'s bed.",
        )
    for warning in layout.warnings:
        result.note("geometry", warning, warning=warning)

    # An adaptive layer-height profile is only valid within the target's own
    # nozzle range; leave one height out of bounds and the slicer throws the
    # whole profile away -- see convert/layer_heights.py.
    heights = clamp_layer_height_profile(archive, flat_target_machine)
    if heights.points_clamped:
        low, high = heights.allowed
        result.note(
            "geometry",
            f"Clamped {heights.points_clamped} of {heights.points_total} variable layer-height point(s)",
            detail=f"A single point outside {MODEL_REGISTRY[target]}'s {low:g}-{high:g} mm nozzle range makes "
            f"the slicer discard the whole profile, so the {heights.points_clamped} offending point(s) "
            f"(highest was {heights.extreme:.3f} mm) were pulled into range and the rest kept as designed.",
            warning=f"clamped {heights.points_clamped} of {heights.points_total} variable layer-height point(s) "
            f"into {MODEL_REGISTRY[target]}'s {low:g}-{high:g} mm range (highest was {heights.extreme:.3f} mm); "
            "the rest of the profile is preserved.",
        )

    paint_report = remap_paint_colors(archive, mapping.slot_map, max_target_slot=result.filament_count)
    if paint_report.out_of_range:
        result.note(
            "paint",
            f"{len(paint_report.out_of_range)} painted triangle(s) point past the target's filament list",
            detail="Their colour slot doesn't exist on the target, so the slicer will fall back to the "
            "object's base filament for those facets.",
            warning=f"{len(paint_report.out_of_range)} painted triangle(s) reference a color slot "
            "beyond the target's filament list -- check paint in the slicer before printing.",
        )

    dropped_files = [name for name in archive.names() if _is_dropped_file(name)]
    for name in dropped_files:
        archive.remove(name)
    if dropped_files:
        result.report.add(
            "files",
            f"Removed {len(dropped_files)} bundled file(s) belonging to the source printer",
            detail="Numbered preset snapshots and cached slice results describe the source machine and "
            "would contradict the converted config. The slicer rebuilds them on the next slice.",
            items=sorted(dropped_files),
        )

    return archive, result
