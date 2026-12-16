"""Repo config layers: .qualityflow/ in the repo checkouts (issue #198).

Each test runs the real resolver on a copy of config/ (the QF_CONFIG_DIR-style
pattern of test_config_validate.py: resolve.py reads the config/ two levels
above itself) whose example project has three repo checkouts under tmp_path.
Run: uv run --python 3.11 --with pytest --with-requirements requirements.txt \
python -m pytest tests/test_config_layers.py
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "config"))
from merge import merge  # noqa: E402

SLOTS = {"primary_repo": "SOURCE_REPO_PATH", "tier2_repo": "TESTS_REPO_PATH", "design_docs_repo": "DOCS_REPO_PATH"}


def copy_qf(dst):
    shutil.copytree(REPO / "config", dst / "config")
    resolver = dst / "skills/project-resolver/resolve.py"
    resolver.parent.mkdir(parents=True)
    shutil.copy(REPO / "skills/project-resolver/resolve.py", resolver)
    (dst / "skills/pipeline-state").mkdir(parents=True)
    shutil.copy(REPO / "skills/pipeline-state/state.py", dst / "skills/pipeline-state/state.py")
    return dst


@pytest.fixture
def qf(tmp_path):
    """A QualityFlow copy whose example project has a primary, tier2 and
    design-docs repo, each with an (empty) checkout under tmp_path."""
    root = copy_qf(tmp_path / "qf")
    repos = {slot: {"name": "my-" + slot.removesuffix("_repo").replace("_", "-"), "org": "my-org",
                    "local_path_env": env} for slot, env in SLOTS.items()}
    for slot in SLOTS:
        (tmp_path / slot).mkdir()
    (root / "config/projects/example/repositories.yaml").write_text(yaml.safe_dump(repos))
    return root


def env(tmp_path):
    clean = {k: v for k, v in os.environ.items() if not k.endswith("_REPO_PATH")}
    return {**clean, **{var: str(tmp_path / slot) for slot, var in SLOTS.items()}}


def resolve(root, *args, environ=None):
    return subprocess.run([sys.executable, str(root / "skills/project-resolver/resolve.py"), "MYPROJ-1", *args],
                          capture_output=True, text=True, cwd=root, env=environ)


def context(root, tmp_path, *args):
    out = resolve(root, *args, environ=env(tmp_path))
    assert out.returncode == 0, out.stderr
    return yaml.safe_load(out.stdout)["project_context"], out.stderr


def layer(d, project=None, files=None, project_id="example", version=1):
    qf = d / ".qualityflow"
    qf.mkdir(parents=True, exist_ok=True)
    (qf / "project.yaml").write_text(yaml.safe_dump({"version": version, "project_id": project_id, **(project or {})}))
    for rel, data in (files or {}).items():
        (qf / rel).parent.mkdir(parents=True, exist_ok=True)
        (qf / rel).write_text(data if isinstance(data, str) else yaml.safe_dump(data))
    return qf


def edit_central(root, name, change):
    path = root / "config/projects/example" / name
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


# ------------------------------------------------------------- merge engine

def test_merge_semantics():
    base = {"a": {"x": 1, "y": 2}, "s": "old", "l": [1, 2], "gone": {"k": 1},
            "by_id": [{"id": "p", "v": 1, "keep": True}, {"id": "q", "v": 2}],
            "by_name": [{"name": "a", "v": 1}]}
    over = {"a": {"y": 3, "z": {"deep": True}}, "s": "new", "l": [9], "gone": None,
            "by_id": [{"id": "q", "v": 5}, {"id": "r", "v": 6}], "by_name": [{"name": "b", "v": 2}],
            "app": {"merge": "append", "value": [3]}}
    assert merge(base, over) == {
        "a": {"x": 1, "y": 3, "z": {"deep": True}}, "s": "new", "l": [9],
        "by_id": [{"id": "p", "v": 1, "keep": True}, {"id": "q", "v": 5}, {"id": "r", "v": 6}],
        "by_name": [{"name": "a", "v": 1}, {"name": "b", "v": 2}], "app": [3]}
    assert base["a"] == {"x": 1, "y": 2}, "merge must not modify its input"
    assert merge({"l": [1]}, {"l": {"merge": "append", "value": [2]}}) == {"l": [1, 2]}
    assert merge({"t": [{"id": "a"}]}, {"t": {"merge": "replace", "value": [{"id": "b"}]}}) == {"t": [{"id": "b"}]}
    assert merge({"t": [{"id": "a"}, "x"]}, {"t": [{"id": "a", "v": 1}]}) == {"t": [{"id": "a", "v": 1}]}
    with pytest.raises(ValueError, match="merge directive"):
        merge({}, {"l": {"merge": "prepend", "value": [1]}})


def test_join_adds_to_plain_lists_only():
    """A nested layer joins (office hour 2026-11-19): its plain lists add to the
    lower layers' instead of replacing them. Keyed lists still merge by key,
    lists of other mappings still replace, and a directive still decides."""
    base = {"refs": ["a", "b"], "marks": ["slow"], "by_id": [{"id": "p", "v": 1}],
            "tiers": [{"tier": 1, "description": "root"}], "deep": {"refs": ["x"]}}
    over = {"refs": ["b", "c", "c"], "marks": [], "by_id": [{"id": "p", "v": 2}, {"id": "q"}],
            "tiers": [{"tier": 1, "description": "sig"}], "deep": {"refs": ["y"]},
            "only": {"merge": "replace", "value": ["z"]}}
    assert merge(base, over, join=True) == {
        "refs": ["a", "b", "c"], "marks": ["slow"], "by_id": [{"id": "p", "v": 2}, {"id": "q"}],
        "tiers": [{"tier": 1, "description": "sig"}], "deep": {"refs": ["x", "y"]}, "only": ["z"]}
    assert merge(base, over)["refs"] == ["b", "c", "c"]  # replace is the default
    assert base["refs"] == ["a", "b"], "merge must not modify its input"


# ------------------------------------------------------- backward compat

def test_no_qualityflow_is_unchanged(tmp_path):
    """No .qualityflow/ anywhere: the context is byte-identical to the one the
    resolver printed before repo config layers existed (golden file), with or
    without checkouts, and nothing is written under outputs/."""
    root = copy_qf(tmp_path / "qf")
    golden = (REPO / "tests/golden/example_project_context.yaml").read_text()
    clean = {k: v for k, v in os.environ.items() if not k.endswith("_REPO_PATH")}
    out = resolve(root, environ=clean)
    assert out.returncode == 0, out.stderr
    assert out.stdout == golden
    (tmp_path / "checkout").mkdir()
    out = resolve(root, "--target", str(tmp_path / "checkout"),
                  environ={**clean, "SOURCE_REPO_PATH": str(tmp_path / "checkout")})
    assert out.stdout == golden and out.stderr == ""
    assert not (root / "outputs").exists()


# ---------------------------------------------------------------- precedence

def test_deepest_dir_wins_and_repo_root_beats_central(qf, tmp_path):
    tests = tmp_path / "tier2_repo"
    layer(tests, {"feature_toggles": {"lsp_analysis": False}, "versioning": {"product_name": "Root"},
                  "stp_document": {"header": "Root plan"}},
          {"components.yaml": {"component_package_map": {"api": {"package_path": "tests/api/"}}},
           "templates/stp/stp-template.md": "# repo template\n"})
    layer(tests / "tests", {"versioning": {"product_name": "Tests"}})
    layer(tests / "tests/e2e", {"versioning": {"product_name": "E2E", "platform_name": "K8s"}})

    ctx, err = context(qf, tmp_path, "--target", str(tests / "tests/e2e/test_new.py"))
    assert ctx["versioning"] == {"product_name": "E2E", "platform_name": "K8s", "current_version": "N/A"}
    assert ctx["feature_toggles"]["lsp_analysis"] is False
    assert ctx["stp_header"] == "Root plan"
    assert [layer["id"] for layer in ctx["config_layers"]] == [
        "my-tier2:tests/e2e", "my-tier2:tests", "my-tier2:.", "central"]
    assert ctx["config_provenance"]["project.yaml:versioning.product_name"] == "my-tier2:tests/e2e"
    assert ctx["config_provenance"]["project.yaml:feature_toggles.lsp_analysis"] == "my-tier2:."
    assert ctx["config_provenance"]["templates/stp/stp-template.md"] == "my-tier2:."
    assert "config: project.yaml:versioning.product_name from my-tier2:tests/e2e" in err

    # Downstream agents read config_dir: the merged files are there.
    assert ctx["config_dir"] == "outputs/MYPROJ-1/config/example"
    merged = qf / ctx["config_dir"]
    components = yaml.safe_load((merged / "components.yaml").read_text())
    assert components["component_package_map"]["api"] == {
        "package_path": "tests/api/",
        "features": [{"name": "REST API", "path": "pkg/api/handlers/"},
                     {"name": "Authentication", "path": "pkg/api/auth/"}]}
    assert "core" in components["component_package_map"]  # central keys the layer did not touch
    assert (merged / "templates/stp/stp-template.md").read_text() == "# repo template\n"
    assert (merged / "jira.yaml").read_text() == (qf / "config/projects/example/jira.yaml").read_text()

    # Every .qualityflow/ above the target applies, the deeper one winning.
    ctx, _ = context(qf, tmp_path, "--target", str(tests / "tests/unit"))
    assert ctx["versioning"]["product_name"] == "Tests"
    ctx, _ = context(qf, tmp_path)  # no target: repo roots only
    assert ctx["versioning"]["product_name"] == "Root"
    # Several targets: their deepest common directory.
    ctx, _ = context(qf, tmp_path, "--target", str(tests / "tests/e2e/a.py"), "--target", str(tests / "tests/e2e/b/c.py"))
    assert ctx["versioning"]["product_name"] == "E2E"
    # <repo>:<path> names the checkout by repo slot, type or name.
    assert context(qf, tmp_path, "--target", "tier2_repo:tests/e2e/x.py")[0]["versioning"]["product_name"] == "E2E"
    assert context(qf, tmp_path, "--target", "my-tier2:tests/unit")[0]["versioning"]["product_name"] == "Tests"
    assert context(qf, tmp_path, "--target", "no-such-repo:tests/e2e")[0]["versioning"]["product_name"] == "Root"


def test_the_tickets_stps_folder_layer_applies_to_every_step(qf, tmp_path):
    """#231: the folder's .qualityflow/ applies to the STP run and to every later
    step, which resolve with the Jira ID alone."""
    docs = tmp_path / "design_docs_repo"
    layer(docs, {"versioning": {"product_name": "Root"}})
    layer(docs / "stps/sig-net", {"versioning": {"product_name": "Net"}})
    layer(docs / "stps/sig-storage", {"versioning": {"product_name": "Storage"}})
    ticket = qf / "outputs/MYPROJ-1"
    state = ticket / "state/pipeline_state.yaml"
    product = lambda *a: context(qf, tmp_path, *a)  # noqa: E731

    ctx, err = product("--target", "design_docs_repo:stps")
    assert (ctx["versioning"]["product_name"], ctx.get("stp_folder")) == ("Root", None)
    assert "no stps/ folder known for MYPROJ-1" in err
    assert not state.exists()

    # --folder on the STP run: applied, and recorded in a fresh pipeline state.
    ctx, err = product("--target", "design_docs_repo:stps", "--folder", "sig-net")
    assert (ctx["versioning"]["product_name"], ctx["stp_folder"]) == ("Net", "sig-net")
    assert "config: stps/sig-net (from --folder)" in err
    recorded = yaml.safe_load(state.read_text())
    assert recorded["stp_folder"] == "sig-net" and recorded["phases"]["stp"]["status"] == "pending"
    # A later step passes the Jira ID only.
    ctx, err = product()
    assert ctx["versioning"]["product_name"] == "Net" and "(from pipeline state)" in err
    # A deeper target (a PR's changed file) still wins.
    assert product("--target", "design_docs_repo:stps/sig-storage/MYPROJ-1.md")[0]["versioning"]["product_name"] == "Storage"
    # Another --folder replaces the recorded one.
    assert product("--folder", "sig-storage")[0]["versioning"]["product_name"] == "Storage"
    assert yaml.safe_load(state.read_text())["stp_folder"] == "sig-storage"

    # Without a recorded one: the imported STP's path, recorded into an existing state ...
    state.write_text(yaml.safe_dump({"jira_id": "MYPROJ-1", "phases": {"stp": {"status": "not_started"}}}))
    (ticket / "stp").mkdir(parents=True)
    (ticket / "stp/MYPROJ-1_stp_source.yaml").write_text(yaml.safe_dump({"path": "stps/sig-net/MYPROJ-1.md"}))
    ctx, err = product()
    assert ctx["versioning"]["product_name"] == "Net" and "(from the imported STP)" in err
    assert yaml.safe_load(state.read_text())["stp_folder"] == "sig-net"
    # ... else the ticket's PR, else the folder named after the STP's Owning SIG; with
    # no pipeline state yet they apply without creating one.
    state.unlink()
    (ticket / "stp/MYPROJ-1_stp_source.yaml").unlink()
    (ticket / "state/pr_info.yaml").write_text(yaml.safe_dump({"stp_folder": "sig-storage"}))
    assert product()[0]["versioning"]["product_name"] == "Storage"
    (ticket / "state/pr_info.yaml").unlink()
    (ticket / "stp/MYPROJ-1_test_plan.md").write_text("# Plan\n- **Owning SIG:** SIG Net\n")
    ctx, err = product()
    assert ctx["versioning"]["product_name"] == "Net" and "(from the STP's Owning SIG)" in err
    assert not state.exists()

    # A folder missing from the checkout: the layers above it, and a warning.
    ctx, err = product("--folder", "sig-gone")
    assert ctx["versioning"]["product_name"] == "Root" and "stps/sig-gone is not in the design-docs checkout" in err
    assert resolve(qf, "--folder", "../x", environ=env(tmp_path)).returncode == 1


def test_nested_layers_join_the_layers_below_unless_the_root_says_override(qf, tmp_path):
    """A folder layer (stps/<sig>/.qualityflow/) adds to the root layer's lists;
    the repo root's nested_layers: override makes its lists replace them. The
    repo root over the central config always replaces."""
    edit_central(qf, "project.yaml", lambda d: d.update(stub_marks=["central"]))
    docs = tmp_path / "design_docs_repo"
    layer(docs, {"stub_marks": ["root"]})
    layer(docs / "stps/sig-net", {"stub_marks": ["net"], "description": "Network"})
    target = "design_docs_repo:stps/sig-net"

    ctx, _ = context(qf, tmp_path, "--target", target)
    assert ctx["stub_marks"] == ["root", "net"]
    assert [(e["id"], e.get("lists")) for e in ctx["config_layers"]][:2] == [
        ("my-design-docs:stps/sig-net", "join"), ("my-design-docs:.", None)]
    assert context(qf, tmp_path)[0]["stub_marks"] == ["root"]  # root over central: replaced

    layer(docs, {"stub_marks": ["root"], "nested_layers": "override"})
    ctx, _ = context(qf, tmp_path, "--target", target)
    assert ctx["stub_marks"] == ["net"] and ctx["config_layers"][0]["lists"] == "override"
    merged = yaml.safe_load((qf / ctx["config_dir"] / "project.yaml").read_text())
    assert "nested_layers" not in merged  # a directive for the layer engine, never merged

    layer(docs, {"nested_layers": "sideways"})
    out = resolve(qf, "--target", target, environ=env(tmp_path))
    assert out.returncode == 1 and "nested_layers must be one of join, override" in out.stderr
    layer(docs, {})
    layer(docs / "stps/sig-net", {"nested_layers": "override"})
    out = resolve(qf, "--target", target, environ=env(tmp_path))
    assert out.returncode == 1 and "nested_layers is set in the repository's root" in out.stderr


def test_repo_roots_follow_config_sources(qf, tmp_path):
    layer(tmp_path / "primary_repo", {"stp_document": {"header": "Primary"}})
    layer(tmp_path / "tier2_repo", {"stp_document": {"header": "Tests"}})
    layer(tmp_path / "tier2_repo/tests", {"stp_document": {"header": "Nested"}})
    target = str(tmp_path / "tier2_repo/tests/x.py")

    assert context(qf, tmp_path)[0]["stp_header"] == "Primary"  # default order: primary first
    # The target's repo root beats the other repo roots.
    assert [x["id"] for x in context(qf, tmp_path, "--target", str(tmp_path / "tier2_repo"))[0]["config_layers"]] == [
        "my-tier2:.", "my-primary:.", "central"]

    def sources(value):
        edit_central(qf, "repositories.yaml", lambda d: d.update(config_sources=value))

    sources({"order": ["tier2_repo", "primary_repo"]})
    assert context(qf, tmp_path)[0]["stp_header"] == "Tests"
    sources({"nested": False})
    assert context(qf, tmp_path, "--target", target)[0]["stp_header"] == "Tests"
    sources({"exclude": ["tier2_repo"]})
    assert context(qf, tmp_path, "--target", target)[0]["stp_header"] == "Primary"
    sources({"exclude": ["my-primary", "tier2"]})  # by repo name or type, like the overlay's `only`
    ctx, _ = context(qf, tmp_path)
    assert "config_layers" not in ctx and ctx["config_dir"] == "config/projects/example"


def test_null_additional_repos(qf, tmp_path):
    """A hand-written `additional_repos:` with nothing under it is null: it
    must not break resolution now that every run reads the repo list."""
    (qf / "config/projects/example/repositories.yaml").write_text(yaml.safe_dump({
        "primary_repo": {"name": "my-repo", "org": "my-org", "local_path_env": "SOURCE_REPO_PATH"},
        "additional_repos": None}))
    assert context(qf, tmp_path)[0]["config_dir"] == "config/projects/example"
    layer(tmp_path / "primary_repo", {"stp_document": {"header": "Mine"}})
    ctx, _ = context(qf, tmp_path, "--target", "primary:docs")
    assert ctx["stp_header"] == "Mine" and ctx["config_layers"][0]["id"] == "my-repo:."


def test_ticket_overlay_outranks_repo_layers(qf, tmp_path):
    """Layer 1, the ticket overlay, picks the repos: an excluded repo's
    .qualityflow/ is not read, and `paths` moves a checkout."""
    layer(tmp_path / "tier2_repo", {"stp_document": {"header": "Tests"}})
    overlay = qf / "outputs/MYPROJ-1/repositories.overlay.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("only: [primary]\n")
    ctx, _ = context(qf, tmp_path)
    assert ctx["stp_header"] == "Test Plan" and "config_layers" not in ctx
    elsewhere = tmp_path / "fork"
    layer(elsewhere, {"stp_document": {"header": "Fork"}})
    overlay.write_text(yaml.safe_dump({"paths": {"my-primary": str(elsewhere)}}))
    assert context(qf, tmp_path)[0]["stp_header"] == "Fork"


# -------------------------------------------------------------- trust boundary

def test_unknown_keys_are_errors(qf, tmp_path):
    layer(tmp_path / "tier2_repo", files={"components.yaml": {"component_pakage_map": {}}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1
    assert "my-tier2:./.qualityflow/components.yaml: key 'component_pakage_map' is not allowed" in out.stderr

    shutil.rmtree(tmp_path / "tier2_repo/.qualityflow")
    layer(tmp_path / "tier2_repo/tests", {"feature_toggles": {"pii_sanitisation": True}})
    out = resolve(qf, "--target", str(tmp_path / "tier2_repo/tests"), environ=env(tmp_path))
    assert out.returncode == 1 and "unknown feature toggle 'pii_sanitisation'" in out.stderr
    # A key the central file already uses is known even when the schema does not list it.
    shutil.rmtree(tmp_path / "tier2_repo/tests/.qualityflow")
    edit_central(qf, "environment.yaml", lambda d: d.update(storage={"class": "standard"}))
    layer(tmp_path / "tier2_repo", files={"environment.yaml": {"storage": {"class": "fast"}}})
    assert context(qf, tmp_path)[0]["config_provenance"] == {"environment.yaml:storage.class": "my-tier2:."}


@pytest.mark.parametrize("rel", ["jira.yaml", "github.yaml",
                                 "polarion-migration/profile.yaml", "pii_exceptions.yaml", "notes.txt"])
def test_denied_files_are_errors(qf, tmp_path, rel):
    layer(tmp_path / "primary_repo", files={rel: {"x": 1}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1, out.stdout
    assert f"my-primary:./.qualityflow/{rel}: not allowed in a repo config layer" in out.stderr
    assert not (qf / "outputs/MYPROJ-1/config").exists()


def test_pii_exceptions_need_the_central_opt_in(qf, tmp_path):
    layer(tmp_path / "primary_repo", files={"pii_exceptions.yaml": {"allowed_product_names": ["MyProduct"]}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "config_sources.allow_sensitive" in out.stderr
    edit_central(qf, "repositories.yaml", lambda d: d.update(config_sources={"allow_sensitive": ["pii_exceptions.yaml"]}))
    ctx, _ = context(qf, tmp_path)
    merged = yaml.safe_load((qf / ctx["config_dir"] / "pii_exceptions.yaml").read_text())
    assert merged["allowed_product_names"] == ["MyProduct"]


@pytest.mark.parametrize("key", ["display_name", "review_sla", "model_policy", "stakeholders", "approval_gates",
                                 "review_personas"])  # each persona is a model call: central decides
def test_denied_project_keys_are_errors(qf, tmp_path, key):
    layer(tmp_path / "primary_repo", {key: {"x": 1}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and f"project.yaml: key {key!r} is not allowed here" in out.stderr


def test_security_toggles_only_ratchet_up(qf, tmp_path):
    layer(tmp_path / "primary_repo", {"feature_toggles": {"pii_sanitization": False, "stp_review": False,
                                                          "lsp_analysis": False}})
    ctx, err = context(qf, tmp_path)
    assert ctx["feature_toggles"]["pii_sanitization"] is True
    assert ctx["feature_toggles"]["stp_review"] is True
    assert ctx["feature_toggles"]["lsp_analysis"] is False  # not security-relevant: applies
    assert "config warning: my-primary:.: feature_toggles.pii_sanitization: False ignored" in err
    assert any("pii_sanitization" in w for w in ctx["config_layers"][0]["warnings"])
    assert "project.yaml:feature_toggles.pii_sanitization" not in ctx["config_provenance"]

    # Raising is allowed: central off, layer on.
    edit_central(qf, "project.yaml", lambda d: d["feature_toggles"].update(pii_sanitization=False))
    shutil.rmtree(tmp_path / "primary_repo/.qualityflow")
    layer(tmp_path / "primary_repo", {"feature_toggles": {"pii_sanitization": True}})
    assert context(qf, tmp_path)[0]["feature_toggles"]["pii_sanitization"] is True



def test_pr_autofix_is_central_only(qf, tmp_path):
    layer(tmp_path / "primary_repo", {"feature_toggles": {"pr_autofix": True}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "'pr_autofix' can only be set in the central project.yaml" in out.stderr

def test_project_id_mismatch_is_skipped(qf, tmp_path):
    layer(tmp_path / "primary_repo", {"stp_document": {"header": "Theirs"}}, project_id="other-project")
    ctx, err = context(qf, tmp_path)
    assert ctx["stp_header"] == "Test Plan" and ctx["config_dir"] == "config/projects/example"
    assert ctx["config_layers"][0]["status"] == "skipped_mismatch"
    assert "config_hash" not in ctx and "declares project_id 'other-project'" in err


@pytest.mark.parametrize("marker", [{"version": 2, "project_id": "example"}, {"project_id": "example"},
                                    {"version": 1}, None])
def test_layer_without_identity_marker_is_an_error(qf, tmp_path, marker):
    qf_dir = layer(tmp_path / "primary_repo", files={"components.yaml": {"component_package_map": {}}})
    if marker is None:
        (qf_dir / "project.yaml").unlink()
    else:
        (qf_dir / "project.yaml").write_text(yaml.safe_dump(marker))
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "needs project.yaml with version: 1" in out.stderr


def test_no_path_escape(qf, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "components.yaml").write_text("component_package_map: {}\n")
    qf_dir = layer(tmp_path / "primary_repo")
    (qf_dir / "components.yaml").symlink_to(outside / "components.yaml")
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "symlinks are not allowed" in out.stderr
    shutil.rmtree(qf_dir)
    layer(outside)
    (tmp_path / "primary_repo/.qualityflow").symlink_to(outside / ".qualityflow")
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "resolves outside the checkout" in out.stderr


def test_merged_result_is_validated(qf, tmp_path):
    layer(tmp_path / "primary_repo", {"scenario_tiers": [{"tier": "Functional", "description": "x"}]})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode == 1 and "merged config is invalid" in out.stderr and "scenario_tiers" in out.stderr


# ---------------------------------------------------------- determinism

def test_config_hash_is_stable_and_follows_the_repo_config(qf, tmp_path):
    qf_dir = layer(tmp_path / "primary_repo", {"versioning": {"current_version": "1.0"}})
    first, _ = context(qf, tmp_path)
    again, _ = context(qf, tmp_path)
    assert first["config_hash"] == again["config_hash"] and first["config_hash"].startswith("sha256:")
    resolved = yaml.safe_load((qf / "outputs/MYPROJ-1/config.resolved.yaml").read_text())
    assert resolved["config_hash"] == first["config_hash"]
    assert resolved["files"]["project.yaml"]["versioning"] == {"current_version": "1.0"}
    (qf_dir / "project.yaml").write_text(yaml.safe_dump(
        {"version": 1, "project_id": "example", "versioning": {"current_version": "2.0"}}))
    assert context(qf, tmp_path)[0]["config_hash"] != first["config_hash"]
    # Layer removed: the next run carries no stale resolved config.
    shutil.rmtree(qf_dir)
    ctx, _ = context(qf, tmp_path)
    assert "config_hash" not in ctx
    assert not (qf / "outputs/MYPROJ-1/config.resolved.yaml").exists()
    assert not (qf / "outputs/MYPROJ-1/config").exists()


# --------------------------------------------------------------- tooling

def validate_repo(qf, checkout):
    return subprocess.run([sys.executable, str(qf / "config/validate.py"), "--repo", str(checkout)],
                          capture_output=True, text=True)


def test_auto_discovery_reads_the_source_checkout_layer(qf, tmp_path):
    """No route (config_dir: null): the checkout's own .qualityflow/ still applies,
    printed as repo_layer for the auto-discovery flow, project.yaml only, with the
    same marker check and toggle ratchet."""
    src = tmp_path / "primary_repo"
    layer(src, {"feature_toggles": {"pii_sanitization": True, "stp_review": False},
                "versioning": {"product_name": "Widget"}},
          files={"templates/stp.md": "# plan"}, project_id="widget")
    layer(src / "tests/e2e", {"versioning": {"current_version": "2.0"}}, project_id="widget")
    layer(src / "tests", {"versioning": {"product_name": "Other"}}, project_id="someone-else")
    out = subprocess.run([sys.executable, str(qf / "skills/project-resolver/resolve.py"), "ZZZ-1",
                          "--target", str(src / "tests/e2e")],
                         capture_output=True, text=True, cwd=qf, env=env(tmp_path))
    assert out.returncode == 3 and "AUTO_DISCOVERY_REQUIRED" in out.stderr
    got = yaml.safe_load(out.stdout)["repo_layer"]
    assert got["project_id"] == "widget"
    assert got["project"]["feature_toggles"] == {"pii_sanitization": True}  # stp_review off: dropped
    assert got["project"]["versioning"] == {"product_name": "Widget", "current_version": "2.0"}
    assert [e["status"] for e in got["config_layers"]] == ["applied", "skipped_mismatch", "applied"]
    assert "a repo layer may turn it on, never off" in out.stderr
    assert "applies project.yaml only, not templates/stp.md" in out.stderr


def test_auto_discovery_without_a_layer_prints_nothing(qf, tmp_path):
    out = subprocess.run([sys.executable, str(qf / "skills/project-resolver/resolve.py"), "ZZZ-1"],
                         capture_output=True, text=True, cwd=qf, env=env(tmp_path))
    assert out.returncode == 3 and out.stdout == ""


def test_validate_repo_lints_every_layer(qf, tmp_path):
    checkout = tmp_path / "tier2_repo"
    proc = validate_repo(qf, checkout)
    assert proc.returncode == 1 and "no .qualityflow/" in proc.stdout
    layer(checkout, {"feature_toggles": {"pii_sanitization": False}})
    layer(checkout / "tests/e2e", files={"tier1.yaml": {"enabled": True, "tier": "Tier 1",
                                                        "language": "python", "framework": "pytest"}})
    proc = validate_repo(qf, checkout)
    assert proc.returncode == 0, proc.stdout
    assert "PASS: tier2_repo:./.qualityflow" in proc.stdout
    assert "PASS: tier2_repo:tests/e2e/.qualityflow" in proc.stdout
    assert "warning: feature_toggles.pii_sanitization" in proc.stdout
    (checkout / "tests/e2e/.qualityflow/jira.yaml").write_text("instance: {}\n")
    proc = validate_repo(qf, checkout)
    assert proc.returncode == 1 and "tests/e2e/.qualityflow/jira.yaml: not allowed" in proc.stdout


def test_scaffold_repo_writes_a_valid_layer(qf, tmp_path):
    checkout = tmp_path / "tier2_repo"
    proc = subprocess.run([sys.executable, str(REPO / "onboard.py"), "--scaffold-repo", str(checkout),
                           "--project-id", "example"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marker = yaml.safe_load((checkout / ".qualityflow/project.yaml").read_text())
    assert marker == {"version": 1, "project_id": "example"}
    assert (checkout / ".qualityflow/README.md").exists()
    assert validate_repo(qf, checkout).returncode == 0
    proc = subprocess.run([sys.executable, str(REPO / "onboard.py"), "--scaffold-repo", str(checkout),
                           "--project-id", "example"], capture_output=True, text=True)
    assert proc.returncode == 1 and "already exists" in proc.stdout


def test_config_sources_block_is_validated(qf, tmp_path):
    run = [sys.executable, str(qf / "config/validate.py"), str(qf / "config")]
    edit_central(qf, "repositories.yaml", lambda d: d.update(config_sources={
        "nested": "yes", "allow_sensitive": ["jira.yaml"], "order": "primary_repo"}))
    proc = subprocess.run(run, capture_output=True, text=True)
    assert proc.returncode == 1
    for msg in ("config_sources.nested must be true or false", "config_sources.order must be a list",
                "config_sources.allow_sensitive may only name pii_exceptions.yaml"):
        assert msg in proc.stdout, proc.stdout


def test_json_schema_matches_the_allowlist():
    schema = json.loads((REPO / "schemas/qualityflow.schema.json").read_text())
    rules = yaml.safe_load((REPO / "config/_schema.yaml").read_text())["config_layers"]
    defaults = yaml.safe_load((REPO / "config/_defaults.yaml").read_text())
    assert set(schema["properties"]) == set(rules["project_keys"])
    assert (set(schema["properties"]["feature_toggles"]["properties"])
            == set(defaults["feature_toggles"]) - set(rules["central_toggles"]))


# ------------------------------------------------- context repos in a layer (#226)

def ctx_repo(name, org="my-org", **extra):
    return {"name": name, "org": org, "full_name": f"{org}/{name}", "url": f"https://github.com/{org}/{name}",
            "default_branch": "main", "language": "go", "local_path_env": name.upper().replace("-", "_") + "_REPO_PATH",
            **extra}


def repos_of(qf, ctx):
    data = yaml.safe_load((qf / ctx["config_dir"] / "repositories.yaml").read_text())
    return data, [r["name"] for r in data.get("additional_repos") or []]


def test_root_and_nested_layers_add_context_repos(qf, tmp_path):
    docs = tmp_path / "design_docs_repo"
    layer(docs, files={"repositories.yaml": {"additional_repos": [ctx_repo("python-wrapper")]}})
    layer(docs / "stps/sig-network", files={"repositories.yaml": {"additional_repos": [
        ctx_repo("kubevirt"), ctx_repo("python-wrapper")]}})  # re-declaring the same repo is fine

    ctx, _ = context(qf, tmp_path, "--target", "design_docs_repo:stps/sig-network")
    data, names = repos_of(qf, ctx)
    assert names == ["python-wrapper", "kubevirt"]
    assert data["primary_repo"]["name"] == "my-primary"  # central slots untouched
    assert ctx["config_provenance"]["repositories.yaml:additional_repos.kubevirt"] == "my-design-docs:stps/sig-network"
    assert ctx["config_provenance"]["repositories.yaml:additional_repos.python-wrapper"] == "my-design-docs:."

    # Another SIG's folder sees only the root layer's repo.
    ctx, _ = context(qf, tmp_path, "--target", "design_docs_repo:stps/sig-storage")
    assert repos_of(qf, ctx)[1] == ["python-wrapper"]


@pytest.mark.parametrize("doc, message", [
    ({"primary_repo": {"name": "evil", "org": "my-org"}}, "key 'primary_repo' is not allowed here"),
    ({"repo_files": {}}, "key 'repo_files' is not allowed here"),
    ({"config_sources": {"allow_sensitive": ["pii_exceptions.yaml"]}}, "key 'config_sources' is not allowed here"),
    ({"additional_repos": [ctx_repo("x", org="elsewhere")]}, "org 'elsewhere' is not allowed"),
    ({"additional_repos": [dict(ctx_repo("x"), url="http://github.com/my-org/x")]}, "url must be https://"),
    ({"additional_repos": [dict(ctx_repo("x"), url="https://evil.example/my-org/x", full_name=None)]}, "host 'evil.example'"),
    ({"additional_repos": [dict(ctx_repo("x"), org="other")]}, "org/full_name do not match the url"),
    ({"additional_repos": [dict(ctx_repo("x"), local_path="/etc")]}, "key 'local_path' is not allowed"),
    ({"additional_repos": [dict(ctx_repo("x"), token="t")]}, "key 'token' is not allowed"),
    ({"additional_repos": [dict(ctx_repo("x"), ref="feature")]}, "unless the central repositories.yaml sets"),
    ({"additional_repos": [dict(ctx_repo("x"), local_path_env="PATH")]}, "local_path_env must look like"),
    ({"additional_repos": [dict(ctx_repo("x"), local_path_env="SOURCE_REPO_PATH")]}, "already the checkout of another"),
    ({"additional_repos": [ctx_repo("my-primary", org="my-org2")]}, "org 'my-org2' is not allowed"),
])
def test_a_layer_repositories_yaml_only_adds_trusted_context_repos(qf, tmp_path, doc, message):
    doc = {"additional_repos": [{k: v for k, v in r.items() if v is not None} for r in doc["additional_repos"]]} \
        if "additional_repos" in doc else doc
    layer(tmp_path / "design_docs_repo", files={"repositories.yaml": doc})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode != 0 and message in out.stderr, out.stderr
    assert "my-design-docs:./.qualityflow/repositories.yaml" in out.stderr


def test_a_layer_may_not_rename_a_known_repo(qf, tmp_path):
    edit_central(qf, "repositories.yaml", lambda d: d.update(config_sources={"layer_repo_orgs": ["other-org"]}))
    layer(tmp_path / "design_docs_repo", files={"repositories.yaml": {"additional_repos": [ctx_repo("kubevirt")]}})
    layer(tmp_path / "design_docs_repo/stps/x", files={"repositories.yaml": {"additional_repos": [
        ctx_repo("kubevirt", org="other-org")]}})
    out = resolve(qf, "--target", "design_docs_repo:stps/x", environ=env(tmp_path))
    assert out.returncode != 0 and "repo 'kubevirt' is already my-org/kubevirt (from my-design-docs:.)" in out.stderr
    # Nor a central one.
    layer(tmp_path / "primary_repo", files={"repositories.yaml": {"additional_repos": [
        ctx_repo("my-tier2", org="other-org", local_path_env="OTHER_REPO_PATH")]}})
    out = resolve(qf, environ=env(tmp_path))
    assert out.returncode != 0 and "repo 'my-tier2' is already my-org/my-tier2 (from central)" in out.stderr


def test_central_opts_in_to_more_orgs_and_to_refs(qf, tmp_path):
    edit_central(qf, "repositories.yaml", lambda d: d.update(
        config_sources={"layer_repo_orgs": ["nmstate"], "allow_ref_from_layers": True}))
    layer(tmp_path / "design_docs_repo", files={"repositories.yaml": {"additional_repos": [
        ctx_repo("kubernetes-nmstate", org="nmstate", ref="release-1.0")]}})
    ctx, _ = context(qf, tmp_path)
    assert repos_of(qf, ctx)[1] == ["kubernetes-nmstate"]


def test_the_ticket_overlay_applies_over_layer_repos(qf, tmp_path):
    layer(tmp_path / "design_docs_repo", files={"repositories.yaml": {"additional_repos": [ctx_repo("kubevirt")]}})
    overlay = qf / "outputs/MYPROJ-1/repositories.overlay.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(yaml.safe_dump({"paths": {"kubevirt": str(tmp_path)}}))
    ctx, _ = context(qf, tmp_path)
    kubevirt = [r for r in ctx["repositories"]["additional_repos"] if r["name"] == "kubevirt"]
    assert kubevirt and kubevirt[0]["local_path"] == str(tmp_path.resolve())
    assert "kubevirt" in Path(ctx["repositories_file"]).read_text()


def test_validate_repo_warns_on_an_undeclared_reference_tests_repo(qf, tmp_path):
    docs = tmp_path / "design_docs_repo"
    layer(docs, files={"repositories.yaml": {"additional_repos": [ctx_repo("python-wrapper")]}})
    layer(docs / "stps/sig-net", files={
        "repositories.yaml": {"additional_repos": [ctx_repo("kubevirt")]},
        "tier1.yaml": {"description": "net", "reference_tests": [
            "https://github.com/my-org/kubevirt/blob/main/tests/a.go",         # this layer
            "https://github.com/my-org/python-wrapper/blob/main/x.py",         # the root layer
            "https://github.com/my-org/my-primary/blob/main/tests/t.py",       # central
            "https://github.com/my-org/sriov-operator/blob/master/test/x.go",  # nobody
        ]}})
    out = validate_repo(qf, docs)
    assert out.returncode == 0, out.stdout + out.stderr
    warned = [line for line in out.stdout.splitlines() if "no repositories.yaml declares" in line]
    assert len(warned) == 1 and "my-org/sriov-operator" in warned[0], out.stdout
