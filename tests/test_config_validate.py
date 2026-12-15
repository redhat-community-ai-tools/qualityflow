"""Mutation tests for config/validate.py (FW-01-F5).

An invalid `test_strategy` used to pass validation with rc=0: the only rule that
mentioned it was tier_consistency, which a non-'tier' bogus value never fires.
Run: uv run --python 3.11 --with pytest --with-requirements requirements.txt \
python -m pytest tests/test_config_validate.py
"""
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
VALIDATE = REPO / "config" / "validate.py"


def mutated_config(tmp_path, mutate):
    """A copy of config/ with `mutate(project_yaml_dict)` applied to the example
    project. Returns the copied config dir."""
    dst = tmp_path / "config"
    shutil.copytree(REPO / "config", dst)
    proj = dst / "projects" / "example" / "project.yaml"
    data = yaml.safe_load(proj.read_text())
    mutate(data)
    proj.write_text(yaml.safe_dump(data, sort_keys=False))
    return dst


def run_validate(config_dir):
    return subprocess.run([sys.executable, str(VALIDATE), str(config_dir)],
                          capture_output=True, text=True)


def test_unmutated_config_passes(tmp_path):
    """Control: the copy itself is valid, so a failure below is the mutation."""
    proc = run_validate(mutated_config(tmp_path, lambda d: None))
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_bogus_test_strategy_fails(tmp_path):
    def mutate(data):
        data.setdefault("feature_toggles", {})["test_strategy"] = "bogus_mode"

    proc = run_validate(mutated_config(tmp_path, mutate))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "test_strategy" in proc.stdout and "bogus_mode" in proc.stdout, proc.stdout


def test_tier_is_a_valid_strategy(tmp_path):
    """'tier' must not trip the enum. The example project ships no tier*.yaml, so
    it still fails — but on the tier_consistency rule, not on the enum."""
    def mutate(data):
        data.setdefault("feature_toggles", {})["test_strategy"] = "tier"

    proc = run_validate(mutated_config(tmp_path, mutate))
    assert proc.returncode == 1, proc.stdout
    assert "Invalid test_strategy" not in proc.stdout, proc.stdout
    assert "tier*.yaml" in proc.stdout, proc.stdout


def test_scenario_tiers_need_a_tier_label_and_description(tmp_path):
    """A malformed scenario_tiers list would silently fall back to test-type
    labels in the STP, so it must fail validation."""
    good = [{"tier": "Tier 1", "description": "single feature"},
            {"tier": "Tier 3", "description": "high cost", "marker": "tier3"}]
    proc = run_validate(mutated_config(tmp_path, lambda d: d.update(scenario_tiers=good)))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    bads = ([], [{"tier": "Tier 1"}], [{"tier": "Functional", "description": "x"}])
    for i, bad in enumerate(bads):
        tmp = tmp_path / f"bad{i}"
        tmp.mkdir()
        proc = run_validate(mutated_config(tmp, lambda d, b=bad: d.update(scenario_tiers=b)))
        assert proc.returncode != 0 and "scenario_tiers" in proc.stdout + proc.stderr, bad


def test_resolver_hands_scenario_tiers_and_stp_header_through(tmp_path):
    """A team whose reviewers require tiers sets scenario_tiers; the resolver
    must hand them to the classifier, each marker included, with the team's
    STP header. resolve.py reads the config/ two levels above itself."""
    tiers = [{"tier": "Tier 1", "description": "single feature"},
             {"tier": "Tier 3", "description": "high cost", "marker": "tier3"}]
    mutated_config(tmp_path, lambda d: d.update(
        scenario_tiers=tiers, stp_document={"header": "My Project Test plan"},
        stub_marks=["manual"]))
    resolver = tmp_path / "skills" / "project-resolver" / "resolve.py"
    resolver.parent.mkdir(parents=True)
    shutil.copy(REPO / "skills" / "project-resolver" / "resolve.py", resolver)
    out = subprocess.run([sys.executable, str(resolver), "MYPROJ-1"],
                         capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    ctx = yaml.safe_load(out.stdout)["project_context"]
    assert ctx["scenario_tiers"] == tiers
    assert ctx["stp_header"] == "My Project Test plan"
    assert ctx["stub_marks"] == ["manual"]


def test_stub_marks_must_be_mark_names(tmp_path):
    proc = run_validate(mutated_config(tmp_path, lambda d: d.update(stub_marks="manual")))
    assert proc.returncode != 0 and "stub_marks" in proc.stdout + proc.stderr


def with_personas(tmp_path, personas, files=("pm",), toggles=None):
    """The example config with review_personas set and one repo_files entry per name in `files`."""
    dst = mutated_config(tmp_path, lambda d: (d.update(review_personas=personas),
                                              d.setdefault("feature_toggles", {}).update(toggles or {})))
    repos = dst / "projects" / "example" / "repositories.yaml"
    data = yaml.safe_load(repos.read_text())
    data["repo_files"] = {f"review_persona_{n}": {"repo": "primary_repo", "path": f"docs/review-personas/{n}.md"}
                          for n in files}
    repos.write_text(yaml.safe_dump(data, sort_keys=False))
    return dst


def test_review_personas_each_name_needs_its_team_file(tmp_path):
    """A persona is a file in the team's repo. A listed name with no repo_files
    entry would review with one persona fewer and say nothing."""
    proc = run_validate(with_personas(tmp_path, {"stp": ["pm"], "std": []}))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    staged = tmp_path / "staged"           # stages: the second gets the first's reports
    staged.mkdir()
    proc = run_validate(with_personas(staged, {"stp": [["qe", "dev"], ["pm"]]}, files=("qe", "dev", "pm")))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    bads = ({"stp": ["pm", "dev"]},        # dev has no repo_files entry
            {"stp": ["pm", "pm"]},         # listed twice
            {"stp": [["pm"], ["pm"]]},     # in two stages
            {"stp": [["pm"], "dev"]},      # names and stages mixed
            {"stp": "pm"},                 # not a list
            {"plan": ["pm"]},              # neither stp nor std
            ["pm"])                        # not per document
    for i, bad in enumerate(bads):
        tmp = tmp_path / f"bad{i}"
        tmp.mkdir()
        proc = run_validate(with_personas(tmp, bad))
        assert proc.returncode != 0 and "review_personas" in proc.stdout + proc.stderr, bad
    # Persona files are fetched team files: with the fetch off there is nothing to run.
    tmp = tmp_path / "nofetch"
    tmp.mkdir()
    proc = run_validate(with_personas(tmp, {"stp": ["pm"]}, toggles={"repo_files_fetch": False}))
    assert proc.returncode != 0 and "repo_files_fetch" in proc.stdout + proc.stderr


def test_review_personas_each_rule_fails_for_its_own_reason(tmp_path):
    """Every name a bad shape could be read as has its file here, so only the
    shape rule can refuse it. And a repositories.yaml the check cannot read is
    an error message, not a traceback."""
    every = ("pm", "dev", "p", "m", "p m")
    shapes = ({"stp": [["pm"], "dev"]},    # names and stages mixed
              {"stp": "pm"},               # not a list (and not the letters p and m)
              {"stp": ["p m"]})            # not a name
    for i, bad in enumerate(shapes):
        tmp = tmp_path / f"shape{i}"
        tmp.mkdir()
        proc = run_validate(with_personas(tmp, bad, files=every))
        assert proc.returncode != 0 and "must be a list of distinct persona names" in proc.stdout + proc.stderr, bad

    def with_repositories(name, change):
        tmp = tmp_path / name
        tmp.mkdir()
        dst = with_personas(tmp, {"stp": ["pm"]})
        repos = dst / "projects" / "example" / "repositories.yaml"
        repos.write_text(change(repos.read_text()))
        return run_validate(dst)

    proc = with_repositories("nopath", lambda text: text.replace("path: docs/review-personas/pm.md", "branch: main"))
    assert proc.returncode != 0 and "review_persona_pm (repo + path)" in proc.stdout + proc.stderr
    unreadable = ("repo_files: [review_persona_pm]\n",   # repo_files is not a mapping
                  "- not\n- a mapping\n",                  # nor is the file
                  "repo_files: {unclosed\n")               # not YAML
    for i, text in enumerate(unreadable):
        proc = with_repositories(f"unreadable{i}", lambda _old, text=text: text)
        out = proc.stdout + proc.stderr
        assert proc.returncode != 0 and "Traceback" not in out and "review_persona_pm" in out, text


def test_a_persona_file_comes_from_a_declared_repo_and_has_no_fallback(tmp_path):
    """A persona is instructions to a model. One whose repo the config does not
    declare would only fail at run time; one with a fallback could be supplied
    by a repo layer (the fallback is read from the merged config dir)."""
    def with_entry(name, change):
        tmp = tmp_path / name
        tmp.mkdir()
        dst = with_personas(tmp, {"stp": ["pm"]})
        repos = dst / "projects" / "example" / "repositories.yaml"
        data = yaml.safe_load(repos.read_text())
        change(data["repo_files"])
        repos.write_text(yaml.safe_dump(data, sort_keys=False))
        return run_validate(dst)

    proc = with_entry("norepo", lambda files: files["review_persona_pm"].update(repo="no_such_repo"))
    assert proc.returncode != 0 and "no_such_repo" in proc.stdout + proc.stderr
    proc = with_entry("fallback", lambda files: files["review_persona_pm"].update(fallback="templates/pm.md"))
    assert proc.returncode != 0 and "takes no fallback" in proc.stdout + proc.stderr
    proc = with_entry("shared", lambda files: files.update(report_format={
        "repo": "primary_repo", "path": "docs/format.md", "applies_to": ["personas"], "fallback": "templates/f.md"}))
    assert proc.returncode != 0 and "repo_files.report_format" in proc.stdout + proc.stderr
    proc = with_entry("fine", lambda files: files.update(report_format={
        "repo": "primary_repo", "path": "docs/format.md", "applies_to": ["personas"], "fallback": None}))
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_resolver_hands_review_personas_through(tmp_path):
    """The review reads project_context.review_personas; absent means no persona pass."""
    def resolved(root):
        resolver = root / "skills" / "project-resolver" / "resolve.py"
        resolver.parent.mkdir(parents=True)
        shutil.copy(REPO / "skills" / "project-resolver" / "resolve.py", resolver)
        out = subprocess.run([sys.executable, str(resolver), "MYPROJ-1"], capture_output=True, text=True, cwd=root)
        assert out.returncode == 0, out.stderr
        return yaml.safe_load(out.stdout)["project_context"]["review_personas"]

    off, on = tmp_path / "off", tmp_path / "on"
    off.mkdir(), on.mkdir()
    mutated_config(off, lambda d: None)
    assert resolved(off) == {}
    with_personas(on, {"stp": ["pm"], "std": []})
    assert resolved(on) == {"stp": ["pm"], "std": []}


def test_stakeholders_entry_without_name_fails(tmp_path):
    def mutate(data):
        data["stakeholders"] = {"default_reviewers": [{"name": "Jane Smith", "role": "QE"}],
                                "default_approvers": [{"github": "samlee"}]}

    proc = run_validate(mutated_config(tmp_path, mutate))
    assert proc.returncode == 1, proc.stdout
    assert "stakeholders.default_approvers[0] needs a name" in proc.stdout, proc.stdout
    assert "default_reviewers" not in proc.stdout, proc.stdout
