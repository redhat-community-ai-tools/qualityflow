"""Tier mode: a tier with `enabled: false` gets no stubs, and a tier's `markers` reach its stubs.

Both were gaps. validate_std.py failed stubs.coverage for every scenario of a
tier the project had turned off (a CNV Tier 1 scenario is a Go test in the
product repo, so it has no stub by design), and nothing read a tier*.yaml's
`markers`, so a generated Tier 3 test ran in the suite's default lane.
"""
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("validate_std", ROOT / "skills/std-reviewer/validate_std.py")
vs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vs)

PYTHON = {"enabled": True, "language": "python", "framework": "pytest"}
TIERS = {
    "tier1.yaml": {"enabled": False, "tier": "Tier 1", "language": "go", "framework": "ginkgo-v2"},
    "tier2.yaml": dict(PYTHON, tier="Tier 2"),
    "tier3.yaml": dict(PYTHON, tier="Tier 3", markers=["tier3"]),
}
STP = """## Section III: Test Scenarios & Traceability

- **[REQ-1]** — A requirement.
  - *Test Scenario:* **TS-PROJ-1-001**: Verify the thing — **Category:** Functional — **Priority:** P0
  - *Test Scenario:* **TS-PROJ-1-002**: Verify the other thing — **Category:** Functional — **Priority:** P0
"""


def _markers(names, indent):
    if not names:
        return ""
    pad = " " * indent
    return "%sMarkers:\n%s\n\n" % (pad, "\n".join("%s    - %s" % (pad, n) for n in names))


def _test(num, markers=()):
    return ('    def test_%03d(self):\n'
            '        """\n'
            '        Test that thing %d happens. [TS-PROJ-1-%03d]\n\n'
            '        STP: stp.md\n\n'
            '%s'
            '        Preconditions:\n            - A running thing\n\n'
            '        Steps:\n            1. Do it\n\n'
            '        Expected:\n            - It happened\n'
            '        """\n' % (num, num, num, _markers(markers, 8)))


def _stub(*tests, class_markers=()):
    return ('"""\nFeature Tests\n\nSTP: stp.md\nJira: PROJ-1\n"""\n\n\n'
            'class TestFeature:\n    """\n    Tests.\n\n%s    """\n    __test__ = False\n\n%s'
            % (_markers(class_markers, 4), "\n".join(tests)))


def _std(*tiers):
    """An STD with one P0 scenario per tier label, numbered from 001."""
    std = vs._std()
    base = std["scenarios"][0]
    base.pop("test_type")
    std["scenarios"] = [dict(base, test_id="TS-PROJ-1-%03d" % n, tier=tier) for n, tier in enumerate(tiers, 1)]
    std["document_metadata"].update(total_scenarios=len(tiers), p0_count=len(tiers))
    return std


def _write(tmp_path, stub, tiers=TIERS):
    """The project's tier files and one stub file (none when stub is None)."""
    (tmp_path / "python-tests").mkdir()
    if stub is not None:
        (tmp_path / "python-tests" / "test_feature_stubs.py").write_text(stub)
    (tmp_path / "stp.md").write_text(STP)
    (tmp_path / "config").mkdir()
    for name, doc in tiers.items():
        (tmp_path / "config" / name).write_text(yaml.safe_dump(doc))
    return vs.tier_configs(str(tmp_path / "config"))


def _validate(tmp_path, std, tiers):
    return vs.validate(std, str(tmp_path), None, [str(tmp_path / "python-tests")], tiers=tiers)


def _no_stub(rep):
    """The ids stubs.coverage reports as having no stub."""
    lines = [e.split("scenarios with no stub: ")[1] for e in rep.errors if "scenarios with no stub" in e]
    return lines[0].split(", ") if lines else []


def test_a_disabled_tier_needs_no_stub(tmp_path):
    tiers = _write(tmp_path, _stub(_test(3)))
    std = _std("Tier 1 (Functional)", "tier 1: functional", "Tier 2 (End-to-End)")  # however the label is written

    # Without the project's tier configs the validator cannot know Tier 1 is off.
    assert _no_stub(_validate(tmp_path, std, ())) == ["TS-PROJ-1-001", "TS-PROJ-1-002"]

    rep = _validate(tmp_path, std, tiers)
    assert not rep.errors, rep.errors
    assert rep.checks["stubs.coverage"] == "pass"


def test_a_stub_for_a_disabled_tier_is_reported(tmp_path):
    tiers = _write(tmp_path, _stub(_test(1), _test(2)))
    rep = _validate(tmp_path, _std("Tier 1", "Tier 2"), tiers)
    assert rep.checks["stubs.coverage"] == "fail"
    assert "enabled: false" in rep.errors[0] and "TS-PROJ-1-001" in rep.errors[0]
    assert "TS-PROJ-1-002" not in rep.errors[0]


def test_a_disabled_tier_turns_off_only_its_own_scenarios(tmp_path):
    # "Tier 10" is not "Tier 1"; a tier no file names and a scenario with no tier still need stubs.
    tiers = _write(tmp_path, _stub(_test(4)))
    std = _std("Tier 10", "Tier 4", "", "Tier 2")
    assert _no_stub(_validate(tmp_path, std, tiers)) == ["TS-PROJ-1-001", "TS-PROJ-1-002", "TS-PROJ-1-003"]


@pytest.mark.parametrize("extra", [
    {"tier1_python.yaml": dict(PYTHON, tier="Tier 1")},  # a second, enabled config for the tier
    {"tier0.yaml": PYTHON},                             # an enabled config with no tier takes every scenario
])
def test_a_tier_is_off_only_when_no_enabled_config_takes_it(tmp_path, extra):
    tiers = _write(tmp_path, _stub(_test(2)), dict(TIERS, **extra))
    assert _no_stub(_validate(tmp_path, _std("Tier 1", "Tier 2"), tiers)) == ["TS-PROJ-1-001"]


def test_a_disabled_file_that_names_no_tier_turns_nothing_off(tmp_path):
    # The template's `tier: ""`, copied and disabled, must not excuse scenarios no file takes.
    tiers = _write(tmp_path, _stub(_test(2)), {"tier1.yaml": dict(TIERS["tier1.yaml"], tier=""),
                                               "tier2.yaml": TIERS["tier2.yaml"]})
    assert _no_stub(_validate(tmp_path, _std("Tier 3", "Tier 2"), tiers)) == ["TS-PROJ-1-001"]


def test_no_warning_when_every_scenario_is_in_a_disabled_tier(tmp_path):
    tiers = _write(tmp_path, None)
    std = _std("Tier 1", "Tier 1")
    assert _validate(tmp_path, std, ()).checks["stubs.present"] == "warn"
    rep = _validate(tmp_path, std, tiers)
    assert not rep.errors and not rep.warnings, rep.errors + rep.warnings
    # One scenario of an enabled tier, and the missing stubs are worth a warning again.
    assert _validate(tmp_path, _std("Tier 1", "Tier 2"), tiers).checks["stubs.present"] == "warn"


@pytest.mark.parametrize("labels, stub, ok", [
    (("Tier 3", "Tier 2"), _stub(_test(1), _test(2)), False),
    (("Tier 3", "Tier 2"), _stub(_test(1, markers=["tier3"]), _test(2)), True),
    (("Tier 3", "Tier 2"), _stub(_test(1, markers=["pytest.mark.tier3"]), _test(2)), True),
    (("Tier 3", "Tier 2"), _stub(_test(1, markers=['polarion("PROJ-9")']), _test(2, markers=["tier3"])), False),
    # A class's Markers: reach every test in it: they count only when the whole class is Tier 3.
    (("Tier 3", "Tier 3"), _stub(_test(1), _test(2), class_markers=["gating", "tier3"]), True),
    (("Tier 3", "Tier 2"), _stub(_test(1), _test(2), class_markers=["gating", "tier3"]), False),
])
def test_a_tier_marker_is_listed_under_markers(tmp_path, labels, stub, ok):
    tiers = _write(tmp_path, stub)
    rep = _validate(tmp_path, _std(*labels), tiers)
    assert rep.checks["stubs.tier_markers"] == ("pass" if ok else "fail"), rep.errors
    if not ok:
        (error,) = [e for e in rep.errors if "stubs.tier_markers" in e]
        assert "test_001" in error and "`- tier3`" in error and "test_002" not in error


def test_tier_configs_reads_what_the_generators_read(tmp_path):
    tiers = _write(tmp_path, None, dict(TIERS, **{
        "tier4.yaml": dict(PYTHON, tier="Tier 4", markers="slow"),                       # one name, not a list
        "tier5.yaml": "not a mapping",                                                   # skipped, not fatal
        "tier6.yaml": dict(PYTHON, enabled="true", markers=["@pytest.mark.gpu", 3]),     # no tier; odd values
        "tier7.yaml": dict(PYTHON, tier="Tier 7", enabled="no", markers=3)}))
    assert [(t["tier"], t["enabled"], t["markers"]) for t in tiers] == [
        ("Tier 1", False, []), ("Tier 2", True, []), ("Tier 3", True, ["tier3"]), ("Tier 4", True, ["slow"]),
        (None, True, ["gpu"]), ("Tier 7", False, [])]
    assert vs.tier_configs(str(tmp_path / "no-such-dir")) == []


def test_config_dir_on_the_command_line(tmp_path, capsys):
    _write(tmp_path, _stub(_test(2)))
    std = tmp_path / "PROJ-1_test_description.yaml"
    std.write_text(yaml.safe_dump(_std("Tier 1", "Tier 2")))

    with pytest.raises(SystemExit) as blind:
        vs.main([str(std), "--checkouts"])
    assert blind.value.code == 1 and "scenarios with no stub: TS-PROJ-1-001" in capsys.readouterr().out

    with pytest.raises(SystemExit) as told:
        vs.main([str(std), "--checkouts", "--config-dir", str(tmp_path / "config")])
    assert told.value.code == 0, capsys.readouterr().out

    with pytest.raises(SystemExit) as wrong:
        vs.main([str(std), "--checkouts", "--config-dir", str(tmp_path / "no-such-dir")])
    assert wrong.value.code == 2 and "is not a directory" in capsys.readouterr().err
