from __future__ import annotations

import json
import zipfile
from io import BytesIO

import pytest

import cli
from convert.pipeline import MODEL_REGISTRY, UnsupportedSourceError, _is_dropped_file, convert, inspect_source
from core.archive import ThreeMFArchive
from core.field_policy import FieldPolicy
from core.model_settings import ModelSettings

from .conftest import find_sample, sample_path

# Machine-shaped routing settings. Conversion leaves every one of these out so
# the target slicer derives them from its own presets -- writing them is what
# made Bambu Studio reject converted projects (see core/slicer_owned.py).
_VORTEK_ONLY_KEYS = (
    "master_extruder_id",
    "physical_extruder_map",
    "extruder_ams_count",
    "extruder_nozzle_stats",
)
_DROPPED_BASENAMES_PREFIXES = ("machine_settings_", "process_settings_", "filament_settings_")

# Regenerate-bucket fields whose length tracks the project's filament count
# rather than the printer's hardware, so comparing them against a reference
# file with a different number of colors proves nothing.
_FILAMENT_COUNT_SIZED = {"filament_map", "different_settings_to_system"}


def _project_settings(archive: ThreeMFArchive) -> dict:
    return json.loads(archive.get_text("Metadata/project_settings.config"))


def _assert_no_dropped_files_remain(archive: ThreeMFArchive) -> None:
    for name in archive.names():
        base = name.rsplit("/", 1)[-1]
        assert not base.startswith(_DROPPED_BASENAMES_PREFIXES), name
        assert base not in ("slice_info.config", "filament_sequence.json"), name
        assert not (base.startswith("plate_") and base.endswith(".json")), name


def _make_minimal_3mf(printer_model: str, filament_count: int = 1) -> BytesIO:
    """A synthetic, minimal-but-valid .3mf for testing the vendor-detection
    reject path in isolation -- doesn't depend on finding a real file for an
    unsupported printer, which got harder to guarantee once the registry
    grew to cover most of the Bambu lineup."""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types '
            'xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships '
            'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
        )
        zf.writestr(
            "3D/3dmodel.model",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            "<resources></resources><build></build></model>",
        )
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"printer_model": printer_model, "filament_colour": ["#FFFFFF"] * filament_count}),
        )
    buf.seek(0)
    return buf


def test_u1_to_h2c_real_8color_project():
    archive, result = convert(sample_path("u1_majorasmask"), "h2c")

    assert result.source_vendor == "u1"
    assert result.target_vendor == "h2c"
    assert result.filament_count == 8
    # AMS routing reference-count mismatch (8 != 6). Asserted by content rather
    # than by warning count, so adding an unrelated warning elsewhere doesn't
    # fail this test for the wrong reason.
    assert any("8 colors" in w and "extruder_ams_count" in w for w in result.warnings), result.warnings

    config = _project_settings(archive)
    assert config["printer_model"] == "Bambu Lab H2C"
    assert config["printer_settings_id"] == "Bambu Lab H2C 0.4 nozzle"
    # Machine-shaped settings are deliberately absent -- the slicer derives them
    # from its own presets for the printer we name. Writing them ourselves is
    # what made Bambu Studio reject the project; see core/slicer_owned.py.
    for key in _VORTEK_ONLY_KEYS:
        assert key not in config, key
    assert config["filament_map"] == ["1"] * 8
    assert config["filament_colour"] == json.loads(
        ThreeMFArchive.open(sample_path("u1_majorasmask")).get_text("Metadata/project_settings.config")
    )["filament_colour"]

    _assert_no_dropped_files_remain(archive)

    ms = ModelSettings.parse(archive.get_text("Metadata/model_settings.config"))
    assert len(ms.objects) > 0


def test_h2c_to_u1_real_6color_project():
    archive, result = convert(sample_path("h2c_antiwarp"), "u1")

    assert result.source_vendor == "h2c"
    assert result.target_vendor == "u1"
    assert result.filament_count == 6

    config = _project_settings(archive)
    assert config["printer_model"] == "Snapmaker U1"
    assert config["printer_settings_id"] == "Snapmaker U1 (0.4 nozzle)"
    for key in _VORTEK_ONLY_KEYS:
        assert key not in config, key  # must not leak H2C-only routing fields into a U1 project

    _assert_no_dropped_files_remain(archive)


def test_h2c_output_field_shapes_match_a_real_working_h2c_file():
    """Regression test for a real bug: converting u1_toucan_plus (4 colors)
    to H2C once produced machine-kinematic arrays sized for the *full*
    nozzle-variant superset the system preset enumerates (10/5 entries)
    instead of what a real saved project actually contains (8/4 entries) --
    Bambu Studio rejected the file outright as "Invalid configuration file".
    This checks every regenerate-bucket field's *shape* against a real,
    known-working H2C file for every U1 source we have, not just the one
    filament count (6) the AMS-routing constants were originally verified
    against."""
    reference = _project_settings(ThreeMFArchive.open(sample_path("h2c_antiwarp")))
    policy = FieldPolicy.load()

    for source_name in ("u1_majorasmask", "u1_toucan_plus", "voronoi_u1"):
        path = sample_path(source_name)
        archive, _ = convert(path, "h2c")
        config = _project_settings(archive)

        for key in policy.regenerate:
            if key not in reference or key not in config or key in _FILAMENT_COUNT_SIZED:
                continue
            ref_shape = len(reference[key]) if isinstance(reference[key], list) else None
            got_shape = len(config[key]) if isinstance(config[key], list) else None
            assert got_shape == ref_shape, (source_name, key, reference[key], config[key])


def test_h2d_output_field_shapes_match_a_real_working_h2d_file():
    """Same regression class as above, checked against H2D specifically --
    the shared _VORTEK_VERIFIED_MACHINE_FIELDS constants must actually match
    H2D's own real shapes, not just H2C's."""
    path = find_sample("ArticulatedCuteHedgehog_Multicolor4ColorBambuStudioH2D.3mf")
    if not path.exists():
        pytest.skip("H2D sample not present")
    reference = _project_settings(ThreeMFArchive.open(path))
    policy = FieldPolicy.load()

    archive, result = convert(sample_path("u1_majorasmask"), "h2d")
    config = _project_settings(archive)
    assert config["printer_model"] == "Bambu Lab H2D"

    for key in policy.regenerate:
        if key not in reference or key not in config or key in _FILAMENT_COUNT_SIZED:
            continue
        ref_shape = len(reference[key]) if isinstance(reference[key], list) else None
        got_shape = len(config[key]) if isinstance(config[key], list) else None
        assert got_shape == ref_shape, (key, reference[key], config[key])


def test_a1_mini_output_matches_real_single_hotend_file():
    """benchy_ams (A1 mini) round-tripped through the *source* side, then
    used as the *target*-shape reference for a U1 source converted to A1
    mini -- confirms the single-hotend class works end to end through the
    real pipeline, not just in convert.color_mapping unit tests."""
    reference = _project_settings(ThreeMFArchive.open(sample_path("benchy_ams")))

    archive, result = convert(sample_path("h2c_antiwarp"), "a1-mini")
    config = _project_settings(archive)

    assert config["printer_model"] == "Bambu Lab A1 mini"
    # The real single-hotend reference stores nozzle_type as a bare scalar; we
    # now omit the key entirely and let the slicer supply it, which sidesteps
    # the shape question and every version-dependent width along with it.
    assert isinstance(reference["nozzle_type"], str)
    for key in ("nozzle_type", "nozzle_volume"):
        assert key not in config, key
    for key in _VORTEK_ONLY_KEYS:
        assert key not in config, key
    assert not any("isn't independently verified" in w for w in result.warnings)  # a1-mini is well-verified


def test_h2d_pro_conversion_warns_as_unverified():
    """H2D Pro has no real sample to check against -- it must still work
    (reuses H2D's verified AMS routing as a same-generation best-effort
    default) but must say so."""
    archive, result = convert(sample_path("h2c_antiwarp"), "h2d-pro")
    config = _project_settings(archive)
    assert config["printer_model"] == "Bambu Lab H2D Pro"
    assert any("isn't independently verified" in w for w in result.warnings)


def test_unsupported_source_printer_rejected_cleanly():
    with pytest.raises(UnsupportedSourceError):
        convert(_make_minimal_3mf("Some Random 3D Printer"), "h2c")


def test_converting_to_same_vendor_is_rejected():
    with pytest.raises(ValueError, match="already h2c"):
        convert(sample_path("h2c_antiwarp"), "h2c")


def test_voronoi_u1_to_h2c_resembles_the_real_paired_h2c_export():
    """voronoi_u1 and voronoi_nonu1 are the same underlying model, one
    exported for U1 and one for H2C -- converting the U1 one to H2C should
    land on the same target machine identity as the real H2C export."""
    archive, result = convert(sample_path("voronoi_u1"), "h2c")
    config = _project_settings(archive)

    real_h2c = _project_settings(ThreeMFArchive.open(sample_path("voronoi_nonu1")))
    assert config["printer_model"] == real_h2c["printer_model"] == "Bambu Lab H2C"
    assert result.filament_count == len(real_h2c["filament_colour"])


def test_output_is_a_valid_reopenable_archive(tmp_path):
    archive, _ = convert(sample_path("u1_majorasmask"), "h2c")
    out = tmp_path / "converted.3mf"
    archive.write(out)

    reopened = ThreeMFArchive.open(out)
    config = json.loads(reopened.get_text("Metadata/project_settings.config"))
    assert config["printer_model"] == "Bambu Lab H2C"


def test_inspect_source_lists_every_other_registered_model_as_a_target():
    info = inspect_source(sample_path("h2c_antiwarp"))
    assert info.vendor == "h2c"
    assert set(info.available_targets) == set(MODEL_REGISTRY) - {"h2c"}


def test_cli_end_to_end(tmp_path, capsys):
    src = sample_path("h2c_antiwarp")
    out = tmp_path / "out.3mf"

    exit_code = cli.main(["convert", str(src), "--to", "u1", "-o", str(out)])

    assert exit_code == 0
    assert out.exists()
    captured = capsys.readouterr()
    assert "wrote" in captured.out
    config = json.loads(ThreeMFArchive.open(out).get_text("Metadata/project_settings.config"))
    assert config["printer_model"] == "Snapmaker U1"


def test_cli_reports_error_and_nonzero_exit_for_unsupported_source(tmp_path, capsys):
    src = tmp_path / "unsupported.3mf"
    src.write_bytes(_make_minimal_3mf("Some Random 3D Printer").read())

    exit_code = cli.main(["convert", str(src), "--to", "h2c", "-o", str(tmp_path / "out.3mf")])

    assert exit_code == 1
    assert "error:" in capsys.readouterr().err


def test_cli_models_command_lists_every_registered_slug(capsys):
    exit_code = cli.main(["models"])
    assert exit_code == 0
    out = capsys.readouterr().out
    for slug in MODEL_REGISTRY:
        assert slug in out


def test_arity_mismatches_are_reshaped_not_discarded():
    """A setting the target stores in a different shape must survive.

    The A1 wraps every speed and acceleration in a single-element list where
    the U1 stores a bare number. Dropping those keys over the brackets cost 30
    real settings on one project -- every speed and acceleration the owner had
    tuned. Unwrapping ['200'] to 200 changes nothing about the value.

    The reverse direction is asserted too: a U1 scalar becomes one entry per
    extruder for Bambu, which is what a single-extruder source meant by it.
    """
    for source, target, expect_list in (("a1_shadow_sonic", "u1", False),
                                        ("u1_toucan_plus", "h2c", True)):
        archive, _ = convert(sample_path(source), target)
        buf = BytesIO()
        try:
            archive.write(buf)
        finally:
            archive.close()
        buf.seek(0)
        with ThreeMFArchive.open(buf) as out:
            config = json.loads(out.get_text("Metadata/project_settings.config"))

        for key in ("bridge_speed", "default_acceleration", "outer_wall_speed", "travel_speed"):
            assert key in config, f"{source}->{target} dropped {key} instead of reshaping it"
            value = config[key]
            assert isinstance(value, list) is expect_list, (
                f"{source}->{target}: {key} is {value!r}, wrong shape for the target"
            )
            if expect_list:
                assert len(set(value)) == 1, f"{key} should broadcast one value, got {value!r}"


def test_no_setting_still_names_the_source_machine():
    """Nothing in the output may point back at the machine it came from.

    `bed_custom_model` was the visible one: a Bambu project carries an absolute
    path into Bambu Studio's install, and Snapmaker Orca happily loaded it and
    drew Bambu's X1 bed as a black slab sitting on the U1's plate. The user saw
    it before this suite did. `inherits_group` is the same class -- a reference
    into a library the target doesn't have.

    `print_compatible_printers` and the two `default_*_profile` keys are that
    class too, but only in the source's spelling of them: they must not name
    the *source* machine, and they must name the *target* one, which
    `test_the_print_config_declares_itself_compatible_with_the_target` covers.
    """
    import re

    source_machine = re.compile(r"BBL|Bambu|Anycubic", re.IGNORECASE)

    for source, target in (("a1_shadow_sonic", "u1"), ("bambu_da_boss", "u1")):
        archive, _ = convert(sample_path(source), target)
        buf = BytesIO()
        try:
            archive.write(buf)
        finally:
            archive.close()
        buf.seek(0)
        with ThreeMFArchive.open(buf) as out:
            config = json.loads(out.get_text("Metadata/project_settings.config"))

        offenders = {}
        for key, value in config.items():
            candidates = value if isinstance(value, list) else [value]
            hit = [v for v in candidates if isinstance(v, str) and source_machine.search(v)]
            if hit:
                offenders[key] = hit[:2]
        assert offenders == {}, f"{source}->{target} still names the source machine: {offenders}"


def test_the_print_config_declares_itself_compatible_with_the_target():
    """A print config listing no compatible printer is not applicable to the
    printer the project selects, so the slicer falls back to its default
    profile -- and every setting the user tuned disappears from the UI while
    sitting correctly in the file, correctly declared as a deviation.

    A real U1 project written by Snapmaker Orca carries
    `['Snapmaker U1 (0.4 nozzle)']`. The target's process preset does not
    define the key, so conversion has to state it.
    """
    for source, target, expected in (
        ("bambu_da_boss", "u1", "Snapmaker U1 (0.4 nozzle)"),
        ("u1_toucan_plus", "h2c", "Bambu Lab H2C 0.4 nozzle"),
    ):
        archive, _ = convert(sample_path(source), target)
        try:
            config = json.loads(archive.get_text("Metadata/project_settings.config"))
        finally:
            archive.close()

        assert config.get("print_compatible_printers") == [expected], (
            source, target, config.get("print_compatible_printers")
        )
        assert config.get("default_print_profile"), f"{source}->{target} has no default_print_profile"


def test_the_config_never_claims_a_version_newer_than_the_target():
    """Reported as "it converts but arrives without any settings, only colours".

    `version` is the config-format version, and a converted project inherited
    the *source* slicer's. A current Bambu Studio writes 02.05.00.66;
    Snapmaker Orca is built on OrcaSlicer 1.10.1.50 and discards a config
    claiming to be newer than itself. Geometry and paint still load, so the
    models and their colours appear while every setting silently falls back to
    the target's default -- with the project's own values sitting in the file,
    correctly declared as deviations, ignored wholesale.

    Verified in Snapmaker Orca by changing this one field on an otherwise
    identical file: the preset went from unmarked to "* 0.20 Standard
    @Snapmaker U1" and first layer height from the preset's 0.25 to the
    project's 0.2.
    """
    for source in ("bambu_da_boss", "a1mini_woody"):
        archive, _ = convert(sample_path(source), "u1")
        try:
            config = json.loads(archive.get_text("Metadata/project_settings.config"))
        finally:
            archive.close()

        # The version of the preset library the config was actually built from.
        assert config["version"] == "2.2.0.4", (source, config.get("version"))


def test_a_bambu_target_keeps_the_sources_version():
    """Bambu's vendored presets declare no version, so there is nothing
    truthful to replace it with -- and this is the path already verified in
    Bambu Studio, so it must not change."""
    archive, _ = convert(sample_path("u1_toucan_plus"), "h2c")
    try:
        config = json.loads(archive.get_text("Metadata/project_settings.config"))
    finally:
        archive.close()

    with ThreeMFArchive.open(sample_path("u1_toucan_plus")) as source:
        original = json.loads(source.get_text("Metadata/project_settings.config"))

    assert config["version"] == original["version"]


def test_a_project_with_embossed_text_converts():
    """Snapmaker Orca and PrusaSlicer write embossed-text objects as
    <slic3rpe:shape/> and <slic3rpe:text/> in model_settings.config without
    ever declaring xmlns:slic3rpe on the root. That is not well-formed XML, so
    a strict parser refuses the whole document -- "unbound prefix" -- and a
    project containing a single piece of embossed text failed to convert at
    all. The slicers read their own output happily, which is how it ships.
    """
    from core.model_settings import ModelSettings, declare_unbound_prefixes

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<config>\n"
        '  <object id="1">\n'
        '    <metadata key="extruder" value="2"/>\n'
        '    <slic3rpe:shape scale="1" depth="3"/>\n'
        '    <slic3rpe:text text="2" style_name="SWISS"/>\n'
        "  </object>\n"
        "</config>\n"
    )

    settings = ModelSettings.parse(xml)  # must not raise
    assert settings.objects[0].extruder == "2"

    out = settings.to_xml()
    assert "slic3rpe:shape" in out and "slic3rpe:text" in out, "the elements must round-trip"
    assert "xmlns:slic3rpe" in out, "and the output must be well-formed where the input was not"


def test_a_document_that_declares_its_prefixes_is_left_alone():
    from core.model_settings import declare_unbound_prefixes

    xml = '<config xmlns:x="urn:already"><x:thing/></config>'
    assert declare_unbound_prefixes(xml) == xml


def test_the_source_printers_gcode_is_never_carried_over():
    """A .gcode.3mf holds the project *and* the toolpath sliced for the source
    printer. That toolpath used to ride along into the converted file."""
    assert _is_dropped_file("Metadata/plate_1.gcode")
    assert _is_dropped_file("Metadata/plate_12.gcode.md5")
    assert _is_dropped_file("Metadata/plate_1.json")
    assert not _is_dropped_file("Metadata/plate_1.png")
    assert not _is_dropped_file("3D/3dmodel.model")


def _zip(parts: dict[str, str]) -> BytesIO:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in parts.items():
            zf.writestr(name, text)
    buf.seek(0)
    return buf


@pytest.mark.parametrize("settings", ["", "{not json", "[]", '"text"'])
def test_damaged_settings_are_reported_in_plain_words(settings):
    """`[]` is valid JSON and not a config; it used to reach `.get` on a list
    and surface as an internal server error."""
    source = {"3D/3dmodel.model": "<model/>", "Metadata/project_settings.config": settings}
    with pytest.raises(ValueError, match="damaged"):
        inspect_source(_zip(source))
    with pytest.raises(ValueError, match="damaged"):
        convert(_zip(source), "u1")


def test_a_3mf_without_settings_is_explained_without_leaking_internals():
    with pytest.raises(ValueError, match="Save Project As") as caught:
        convert(_zip({"3D/3dmodel.model": "<model/>"}), "u1")
    assert "object at" not in str(caught.value)


def test_settings_without_any_model_are_rejected():
    with pytest.raises(ValueError, match="no models"):
        convert(_zip({"Metadata/project_settings.config": json.dumps({"printer_model": "Bambu Lab H2C"})}), "u1")
