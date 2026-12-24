"""A converted project must only name filament presets the target actually has.

Carrying the source's names over left a Bambu file claiming to use "Snapmaker
PLA Matte @U1". Bambu Studio treats an unknown name as a *custom* preset
bundled with the project, looks for its definition in the numbered
`Metadata/filament_settings_N.config` files -- which conversion deletes -- and
rejects the project as an invalid configuration file, after first warning the
user about unvetted G-code in "customized presets".
"""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest

from convert.filament_mapping import map_filaments_to_target
from convert.pipeline import MODEL_REGISTRY, _model_tag, _vendor_dir, convert
from core.archive import ThreeMFArchive
from core.preset_resolver import PresetLibrary, flatten

from .conftest import sample_path

PROFILES = Path(__file__).parent.parent / "profiles"
BAMBU = PresetLibrary(PROFILES / "bambu_h2c")
SNAPMAKER = PresetLibrary(PROFILES / "snapmaker_u1")


def _config(archive: ThreeMFArchive) -> dict:
    return json.loads(archive.get_text("Metadata/project_settings.config"))


def test_matches_material_type_and_prefers_the_plain_variant():
    result = map_filaments_to_target(["PLA", "PETG", "ABS"], BAMBU, "@BBL H2C", "Bambu PLA Basic @BBL H2C")

    assert result.warnings == []
    assert result.filament_settings_id == [
        "Bambu PLA Basic @BBL H2C",
        "Bambu PETG Basic @BBL H2C",
        "Bambu ABS @BBL H2C",
    ]


def test_every_chosen_preset_actually_exists_in_the_target_library():
    result = map_filaments_to_target(["PLA", "PETG", "ABS", "ASA", "TPU", "PVA"], BAMBU, "@BBL H2C", None)
    for name in result.filament_settings_id:
        assert BAMBU.get("filament", name) is not None, name


def test_unknown_material_falls_back_and_says_so():
    result = map_filaments_to_target(["PLA", "UNOBTANIUM"], BAMBU, "@BBL H2C", "Bambu PLA Basic @BBL H2C")

    assert result.filament_settings_id[1] == "Bambu PLA Basic @BBL H2C"
    assert any("UNOBTANIUM" in w for w in result.warnings)


def test_works_in_the_u1_direction_too():
    result = map_filaments_to_target(["PLA", "PETG"], SNAPMAKER, "@U1", None)
    for name in result.filament_settings_id:
        assert SNAPMAKER.get("filament", name) is not None, name
        assert "@U1" in name, name


@pytest.mark.parametrize(
    "source_name,target",
    [
        ("u1_toucan_plus", "h2c"),
        ("u1_majorasmask", "h2c"),
        ("u1_majorasmask", "h2d"),
        ("voronoi_u1", "h2c"),
        ("h2c_antiwarp", "u1"),
        ("h2c_antiwarp", "a1-mini"),
    ],
)
def test_converted_files_never_reference_a_preset_the_target_lacks(source_name, target):
    """The end-to-end guard: no dangling custom-preset reference, in either
    direction, for any real sample."""
    archive, _ = convert(sample_path(source_name), target)
    config = _config(archive)

    library = SNAPMAKER if target == "u1" else BAMBU
    for name in config["filament_settings_id"]:
        assert library.get("filament", name) is not None, (source_name, target, name)

    # ...and the definitions those names would have needed are indeed gone,
    # which is exactly why the names had to be real system presets.
    assert not [n for n in archive.names() if "filament_settings_" in n]


def test_filament_count_and_colours_are_untouched_by_remapping():
    source = _config(ThreeMFArchive.open(sample_path("u1_toucan_plus")))
    archive, _ = convert(sample_path("u1_toucan_plus"), "h2c")
    config = _config(archive)

    assert len(config["filament_settings_id"]) == len(source["filament_colour"])
    assert config["filament_colour"] == source["filament_colour"]
    assert config["filament_type"] == source["filament_type"]


@pytest.mark.parametrize("target", sorted(set(MODEL_REGISTRY) - {"u1"}))
def test_every_bambu_target_resolves_its_filament_presets(target):
    archive, _ = convert(sample_path("u1_majorasmask"), target)
    for name in _config(archive)["filament_settings_id"]:
        assert BAMBU.get("filament", name) is not None, (target, name)


def test_catalogue_ids_move_with_the_preset_names():
    """`filament_ids` must be rewritten alongside `filament_settings_id`.

    Both are references into the target vendor's filament library, and both
    dangle the same way if left pointing at the source's. Rewriting only the
    name produced a project that claimed "Bambu PLA Basic @BBL H2C" while still
    carrying `P3e70acc` -- a custom id inherited from an Anycubic project
    several conversions earlier. Real Bambu files only ever carry Bambu's own
    catalogue codes (GFA00, GFB01, GFL99), which is the invariant asserted here.
    """
    archive, _ = convert(sample_path("a1_shadow_sonic"), "h2c")
    buf = BytesIO()
    try:
        archive.write(buf)
    finally:
        archive.close()
    buf.seek(0)
    with ThreeMFArchive.open(buf) as out:
        config = json.loads(out.get_text("Metadata/project_settings.config"))

    names = config["filament_settings_id"]
    ids = config["filament_ids"]
    assert len(ids) == len(names)

    library = PresetLibrary(_vendor_dir("h2c"))
    for name, catalogue_id in zip(names, ids):
        expected = flatten("filament", library.get("filament", name), library).get("filament_id")
        assert catalogue_id == expected, f"{name} should carry {expected!r}, carries {catalogue_id!r}"
        assert catalogue_id, f"{name} resolved to a blank catalogue id"


# -- nozzle fit -----------------------------------------------------------


def test_does_not_pick_a_preset_published_for_another_nozzle():
    """A 0.4 mm project's PLA-CF slots were mapped to "Generic PLA-CF @U1 0.6
    nozzle" while "Snapmaker PLA-CF @U1 0.4 nozzle" sat unused in the same
    library: neither name carries a preferred variant word, so the tie fell
    through to "shortest name" and the 0.6 preset's name is shorter."""
    result = map_filaments_to_target(["PLA-CF"], SNAPMAKER, "@U1", None, nozzle="0.4")

    chosen = result.filament_settings_id[0]
    assert "0.6 nozzle" not in chosen and "0.8 nozzle" not in chosen, chosen


def test_an_unqualified_preset_still_wins_over_a_nozzle_specific_one():
    """Deliberate: the unqualified presets are the ones verified against real
    project files, so nozzle ranking only breaks ties among qualified names."""
    result = map_filaments_to_target(["PLA"], SNAPMAKER, "@U1", None, nozzle="0.4")

    assert "nozzle" not in result.filament_settings_id[0]


def test_nozzle_rank_orders_unqualified_then_matching_then_other():
    from convert.filament_mapping import _nozzle_rank

    assert _nozzle_rank("Snapmaker PLA Basic @U1", "0.4") == 0
    assert _nozzle_rank("Snapmaker PLA-CF @U1 0.4 nozzle", "0.4") == 1
    assert _nozzle_rank("Generic PLA-CF @U1 0.6 nozzle", "0.4") == 2


@pytest.mark.parametrize("target", sorted(set(MODEL_REGISTRY) - {"u1"}))
def test_every_bambu_target_gets_a_preset_published_for_it(target):
    """Bambu abbreviates some models inside preset names (X1C, A1M, H2DP). A
    tag built from the model's full label matched nothing for those three, and
    an X1 Carbon project silently inherited "Bambu PLA Basic @BBL A1"."""
    tag = _model_tag(target)
    chosen = map_filaments_to_target(["PLA"], BAMBU, tag, None).filament_settings_id[0]
    assert tag in chosen, (target, chosen)


def test_the_abbreviated_models_get_their_own_presets():
    for target, expected in (("x1c", "Bambu PLA Basic @BBL X1C"), ("a1-mini", "Bambu PLA Basic @BBL A1M"), ("h2d-pro", "Bambu PLA Basic @BBL H2DP")):
        chosen = map_filaments_to_target(["PLA"], BAMBU, _model_tag(target), None).filament_settings_id[0]
        assert chosen == expected, target
