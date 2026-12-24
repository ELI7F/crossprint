"""Real sample .3mf files used by the round-trip / conversion tests.

These are the user's own downloaded model files, not vendored into the repo
(they're large, third-party, and already sit at a known path) -- tests skip
gracefully if a given sample isn't present on the machine running them.
"""
from __future__ import annotations

import os
from functools import cache
from pathlib import Path

import pytest

# Where the samples live. They are looked up by file name anywhere under this
# folder, not at a fixed path: the tests once named exact subfolders, the
# folders were reorganised, and 155 of 273 tests began skipping while the run
# still finished green. Set CROSSPRINT_SAMPLES to keep them somewhere else.
SAMPLES_ROOT = Path(os.environ.get("CROSSPRINT_SAMPLES") or Path.home() / "Downloads")


@cache
def _sample_index() -> dict[str, Path]:
    return {path.name: path for path in sorted(SAMPLES_ROOT.rglob("*.3mf"), reverse=True)}


def find_sample(filename: str) -> Path:
    """The sample's path wherever it sits under SAMPLES_ROOT. If it isn't there
    at all, a path that doesn't exist -- callers skip on that."""
    return _sample_index().get(filename, SAMPLES_ROOT / filename)


SAMPLES = {
    # A Snapmaker U1 8-color project with an interesting edit history: it embeds
    # a stray "Bambu Lab P1S" machine_settings snapshot from before the model was
    # re-targeted at U1 (see profiles/SOURCES.md). Good for exercising the
    # "numbered snapshot configs can be irrelevant to the active printer" case.
    "u1_majorasmask": find_sample("majorasmask_8color_snapmakeru1.3mf"),
    # A Bambu H2C project using stock system presets (no numbered snapshot
    # configs at all except one modified filament).
    "h2c_antiwarp": find_sample("H2C_Anti-Warp-UltimateDiffuser-H2.3mf"),
    "benchy_ams": find_sample("benchy ams test.3mf"),
    # Paired U1 / non-U1 exports of the same model -- useful for cross-checking
    # that geometry and painted colors are consistent between a U1 export and a
    # same-model Bambu export of the same underlying design.
    "voronoi_u1": find_sample("Voronoi+Toucan+AMS+170%-U1.3mf"),
    "voronoi_nonu1": find_sample("Voronoi+Toucan+AMS+170%.3mf"),
    # A 4-color U1 project. Real-world regression case: converting this to H2C
    # was the file that first surfaced the "machine preset enumerates every
    # nozzle variant, a real project only lists the ones actually configured"
    # bug -- Bambu Studio rejected the output as "Invalid configuration file"
    # (see convert/color_mapping.py's _H2C_VERIFIED_MACHINE_FIELDS).
    "u1_toucan_plus": find_sample("Toucan-Plus by Rocket Luo.3mf"),
    # A Bambu P1S project whose owner had tuned speeds and accelerations well
    # away from the stock preset. Converting it to U1 is what exposed the
    # hand-picked recipe filter in convert/settings_diff.py: 27 settings
    # differed from U1's preset, only 12 were declared, and Snapmaker Orca
    # served its own values for the rest.
    "bambu_da_boss": find_sample("da_boss1.3mf"),
    # A Bambu A1 project with an unusual history: it was converted from an
    # Anycubic Kobra X project before reaching the A1, and still carries that
    # origin in its filament preset names and catalogue ids. 11 plates,
    # 80 objects, 9 filaments. The file that exposed filament_ids being left
    # pointing at the source vendor's catalogue.
    "a1_shadow_sonic": find_sample("A1-Shadow-Sonic.3mf"),
    # An 11-plate A1 mini project (180 mm bed, 32 objects, 10 filaments). The
    # multi-plate regression case: object coordinates are absolute and spaced
    # by the *source* bed, so converting without re-placing them left every
    # object outside the target's printable area.
    "a1mini_woody": find_sample("Woody_toy_story.3mf"),
}


def sample_path(name: str) -> Path:
    path = SAMPLES[name]
    if not path.exists():
        pytest.skip(f"sample file not present on this machine: {path}")
    return path


def pytest_terminal_summary(terminalreporter):
    """Say so when samples are missing: skipped tests are easy to read as passing ones."""
    missing = sorted(name for name, path in SAMPLES.items() if not path.exists())
    if missing:
        terminalreporter.write_line(
            f"WARNING: {len(missing)} of {len(SAMPLES)} sample projects were not found under {SAMPLES_ROOT} "
            f"({', '.join(missing)}) -- every test that needs them was SKIPPED, not passed.",
            yellow=True, bold=True,
        )


@pytest.fixture
def samples():
    return {name: (path if path.exists() else None) for name, path in SAMPLES.items()}
