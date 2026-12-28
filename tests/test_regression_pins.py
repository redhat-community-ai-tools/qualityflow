#!/usr/bin/env python3
"""Pins for three fixes that shipped with no automated check behind them.

TEST-01-F03  PAT-not-in-URL. A `repo`-scoped GitHub PAT used to travel as a
             query parameter, which puts it in the uvicorn access log, the
             ingress log and the browser history — none of them rotatable.
             The fix moved it into the Authorization header / POST body.
TEST-01-F04  Legacy-layout "zero metrics". Artifacts written in the older
             type-first layout (outputs/{sub}/{id}/…) were invisible to every
             path helper, so a migrated instance reported an empty dashboard.
             The fix is the canonical-first-with-legacy-fallback resolver
             (_canonical_or_legacy / _pick_dir / _state_dir / _iter_state_files).
TEST-01-F05  _collect_pr_files folding. Generated Python tests land in the
             "tier2" group; when no separate tier2 repo is configured they used
             to be silently DROPPED from the push — collected, credited in the
             metrics, committed nowhere. The fix folds them into the primary push.

Every GitHub-bound call in this file is monkeypatched at urllib.request.urlopen:
ui.py auto-loads the repo .env at import, so a real PAT is in the process
environment and an un-patched call would hit github.com for real.

Same conventions as tests/test_state_safety.py: QF_DEV/QF_OUTPUTS_DIR set before
`import ui`, ui is a module-level singleton so globals are monkeypatched per
test, and the module-level TestClient is NOT entered as a context manager.

Run:
  uv run --python 3.11 --with pytest --with-requirements requirements.txt \\
      python -m pytest tests/test_regression_pins.py -q
"""
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QF_DEV", "1")  # ui.py refuses to import without a key otherwise
os.environ.setdefault("QF_OUTPUTS_DIR", str(ROOT / "outputs"))  # replaced per-test by the fixture
os.environ.setdefault("QF_CONFIG_DIR", str(ROOT / "config"))
sys.path.insert(0, str(ROOT))
import ui  # noqa: E402 — env must be set before import
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(ui.app)

KEY = "w8testkey"
HDR = {"X-API-Key": KEY}
# Distinctive enough that a substring search for it cannot false-positive.
TOKEN = "ghp_w8pinSENTINEL0000000000000000000000"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fresh tmp outputs/ + config/ per test, with every module global derived
    from them at import time re-pointed. Mirrors test_state_safety.py::env."""
    out = tmp_path / "outputs"
    out.mkdir()
    cfg = tmp_path / "config"
    (cfg / "projects").mkdir(parents=True)
    monkeypatch.setattr(ui, "OUTPUTS", out)
    monkeypatch.setattr(ui, "CONFIG", cfg)
    monkeypatch.setattr(ui, "COVERAGE_DIR", out / "coverage")
    monkeypatch.setattr(ui, "_TEST_COVERAGE_DIR", out / "coverage" / "_tests")
    monkeypatch.setattr(ui, "_jira_ids_cache", (0.0, []))
    monkeypatch.setattr(ui, "_metrics_cache", {})
    monkeypatch.setattr(ui, "_routing_cache", (0.0, {}))
    monkeypatch.setattr(ui, "_USAGE_LOG", out / "_usage" / "dashboard_usage.jsonl")
    monkeypatch.setattr(ui, "_API_KEY", KEY)
    monkeypatch.setattr(ui, "_rate_limits", {})
    monkeypatch.setattr(ui, "_RATE_LIMIT_MAX", 10_000)
    monkeypatch.setattr(ui, "_slack_pipeline_event", lambda *a, **k: None)
    monkeypatch.setattr(ui, "_get_approval_gates", lambda _pid: ["stp", "std"])
    monkeypatch.setattr(ui, "_infer_project", lambda _jid: "example")
    return out


# ---------------------------------------------------------------------------
# TEST-01-F03 — the PAT never appears in a URL
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def captured_requests(monkeypatch):
    """Capture every urllib Request ui.py would have sent, answer it with a
    plausible GitHub payload, and never touch the network."""
    seen: list[urllib.request.Request] = []

    def _fake_urlopen(req, *_a, **_k):
        seen.append(req)
        return _FakeResponse(_github_reply(req))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return seen


def _github_reply(req):
    """Minimum shape each _github_* helper unpacks from its response."""
    url = req.full_url
    if url.endswith("/user"):
        return {"login": "w8bot"}
    if "/git/ref/heads/" in url:
        return {"object": {"sha": "a" * 40}}
    if "/git/commits" in url:
        return {"sha": "b" * 40, "tree": {"sha": "c" * 40}}
    if "/git/trees" in url:
        return {"sha": "d" * 40}
    if url.endswith("/pulls"):
        return {"html_url": "https://github.com/o/r/pull/1", "number": 1, "state": "open"}
    if re.search(r"/repos/[^/]+/[^/]+$", url):
        # Repo lookup during fork resolution: claim direct push access so the
        # fork-creation branch (which sleeps 5s a try) is never taken.
        return {"permissions": {"push": True}, "fork": False}
    if "/repos" in url and "per_page" in url:
        return [{"name": "r1", "full_name": "w8org/r1", "language": "Go",
                 "description": "", "stargazers_count": 1, "updated_at": "",
                 "default_branch": "main", "fork": False, "archived": False}]
    return {}


def _assert_token_never_in_urls(seen, token=TOKEN):
    assert seen, "no GitHub request was captured — the test did not exercise the call path"
    for req in seen:
        assert token not in req.full_url, f"PAT leaked into the URL: {req.full_url}"
        assert token not in (req.selector or ""), f"PAT leaked into the path: {req.selector}"
    # …and it really was sent, in the header, or this test would pass on a
    # helper that simply forgot to authenticate.
    assert any(token in str(v) for req in seen for v in req.headers.values()), \
        "PAT never reached an Authorization header"


def test_github_api_sends_the_pat_in_the_header_not_the_url(captured_requests):
    ui._github_api("GET", "https://api.github.com/user", TOKEN)
    _assert_token_never_in_urls(captured_requests)
    assert captured_requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_org_repos_listing_posts_the_pat_in_the_body(env, captured_requests):
    r = client.post("/api/github/org-repos", headers=HDR,
                    json={"org": "w8org", "token": TOKEN})
    assert r.status_code == 200, r.text
    _assert_token_never_in_urls(captured_requests)


def test_push_to_pr_never_puts_the_pat_in_a_url(env, captured_requests, monkeypatch):
    jid = "PIN-1"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                    json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    _assert_token_never_in_urls(captured_requests)


def test_no_github_url_in_ui_py_source_interpolates_a_token():
    """Static backstop for the call sites this file does not drive: nothing may
    build a GitHub URL with a token/access_token query parameter."""
    src = (ROOT / "ui.py").read_text()
    offenders = [line.strip() for line in src.splitlines()
                 if re.search(r"[?&](access_)?token=", line)
                 and "github" in line.lower()]
    assert not offenders, f"token in a GitHub URL: {offenders}"


# ---------------------------------------------------------------------------
# TEST-01-F04 — legacy type-first layout still produces metrics
# ---------------------------------------------------------------------------

_PHASES = {"stp": {"status": "completed", "output": "stp/plan.md"},
           "std": {"status": "completed", "output": "std/desc.yaml"},
           "codegen": {"status": "completed", "verification": "passed"}}


def _state_doc(jira_id, phases=None):
    return {"ticket_id": jira_id, "project_id": "example",
            "phases": phases if phases is not None else _PHASES,
            "updated": "2026-01-02T00:00:00Z"}


def _seed_canonical(out: Path, jira_id: str, phases=None, marker: str = "canonical"):
    """outputs/{id}/{sub}/… — the layout the pipeline-state skill writes today."""
    (out / jira_id / "stp").mkdir(parents=True, exist_ok=True)
    (out / jira_id / "stp" / f"{jira_id}_test_plan.md").write_text(f"# plan {marker}\n")
    (out / jira_id / "std").mkdir(parents=True, exist_ok=True)
    (out / jira_id / "std" / f"{jira_id}_test_description.yaml").write_text("scenarios: []\n")
    (out / jira_id / "python-tests").mkdir(parents=True, exist_ok=True)
    (out / jira_id / "python-tests" / "test_qf_widget.py").write_text("def test_widget():\n    pass\n")
    state = out / jira_id / "state" / "pipeline_state.yaml"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(yaml.safe_dump(_state_doc(jira_id, phases), sort_keys=False))


def _seed_legacy(out: Path, jira_id: str, phases=None, marker: str = "legacy"):
    """outputs/{sub}/{id}/… — the pre-migration type-first layout the DATA-01
    probe reproduced (audit-runs/RUN-2026-09-02/DATA-01/probe_layout.txt)."""
    (out / "stp" / jira_id).mkdir(parents=True, exist_ok=True)
    (out / "stp" / jira_id / f"{jira_id}_test_plan.md").write_text(f"# plan {marker}\n")
    (out / "std" / jira_id).mkdir(parents=True, exist_ok=True)
    (out / "std" / jira_id / f"{jira_id}_test_description.yaml").write_text("scenarios: []\n")
    (out / "python-tests" / jira_id).mkdir(parents=True, exist_ok=True)
    (out / "python-tests" / jira_id / "test_qf_widget.py").write_text("def test_widget():\n    pass\n")
    state = out / "state" / jira_id / "pipeline_state.yaml"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(yaml.safe_dump(_state_doc(jira_id, phases), sort_keys=False))


def _pipeline_row(jira_id):
    r = client.get("/api/pipelines")
    assert r.status_code == 200, r.text
    rows = [row for row in r.json() if row["jira_id"] == jira_id]
    assert rows, f"{jira_id} missing from /api/pipelines"
    return rows[0]


def _metrics(project_id="example"):
    r = client.get(f"/api/metrics/{project_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _layout_snapshot(jira_id):
    """Everything the dashboard derives from the artifact tree for one ticket."""
    row = _pipeline_row(jira_id)
    m = _metrics()
    return {
        "has_state_file": row["has_state_file"],
        "phases": {k: v["status"] for k, v in row["phases"].items()},
        "totals": m["totals"],
        "phase_completion": m["phase_completion"],
        "artifacts_produced": m["value"]["artifacts_produced"],
        "tests_generated": m["value"]["tests_generated"],
        "stp_resolved": ui._artifact_path(jira_id, "stp").exists(),
        "std_resolved": ui._artifact_path(jira_id, "std").exists(),
        "state_resolved": (ui._state_dir(jira_id) / "pipeline_state.yaml").exists(),
        "swept": [j for j, _p in ui._iter_state_files()],
        "py_tests": [p.name for p in ui._find_test_files(jira_id, "python")],
    }


def test_legacy_layout_reports_the_same_non_zero_metrics_as_canonical(env, tmp_path, monkeypatch):
    """The zero-metrics regression: a legacy-layout instance listed the ticket
    but every artifact-derived number came back 0. Both trees hold the same
    ticket, so every derived number must match."""
    jid = "LEG-1"
    _seed_legacy(env, jid)
    legacy = _layout_snapshot(jid)

    canonical_root = tmp_path / "outputs_canonical"
    canonical_root.mkdir()
    _seed_canonical(canonical_root, jid)
    monkeypatch.setattr(ui, "OUTPUTS", canonical_root)
    monkeypatch.setattr(ui, "_jira_ids_cache", (0.0, []))
    monkeypatch.setattr(ui, "_metrics_cache", {})
    canonical = _layout_snapshot(jid)

    assert legacy == canonical, "legacy layout does not resolve like canonical"
    # …and the shared numbers are real, not a matched pair of zeros.
    assert canonical["totals"]["pipelines"] == 1
    assert canonical["artifacts_produced"] == {"stps": 1, "stds": 1, "reviews": 0, "total": 2}
    assert canonical["tests_generated"]["python_files"] == 1
    assert canonical["phases"]["codegen"] == "completed"
    assert canonical["swept"] == [jid]
    assert canonical["py_tests"] == ["test_qf_widget.py"]
    assert all(canonical[k] for k in ("has_state_file", "stp_resolved",
                                      "std_resolved", "state_resolved"))


def test_canonical_wins_when_both_layouts_exist(env):
    """Legacy is a fallback, never an override: a half-migrated tree must read
    the canonical copy, or a stale pre-migration artifact silently wins."""
    jid = "BOTH-1"
    _seed_legacy(env, jid, phases={"stp": {"status": "failed"}}, marker="legacy")
    _seed_canonical(env, jid, marker="canonical")

    assert "canonical" in ui._artifact_path(jid, "stp").read_text()
    assert ui._state_dir(jid) == env / jid / "state"
    # Canonical says completed (→ awaiting_approval under the gate overlay);
    # the legacy state file says failed, and must not be the one that is read.
    assert _pipeline_row(jid)["phases"]["stp"]["status"] == "awaiting_approval"
    # De-duped: one ticket, not one per layout.
    assert [j for j, _p in ui._iter_state_files()] == [jid]
    assert ui._pick_dir(env / jid / "python-tests",
                        env / "python-tests" / jid) == env / jid / "python-tests"


# ---------------------------------------------------------------------------
# TEST-01-F05 — generated Python tests reach the primary push
# ---------------------------------------------------------------------------

def _seed_repos_yaml(cfg: Path, project_id: str, primary: str, tier2: str = "", design_docs: str = ""):
    doc = {"primary_repo": {"full_name": primary, "default_branch": "main",
                            "url": f"https://github.com/{primary}"}}
    if tier2:
        doc["tier2_repo"] = {"full_name": tier2, "default_branch": "main",
                             "url": f"https://github.com/{tier2}"}
    if design_docs:
        doc["design_docs_repo"] = {"full_name": design_docs, "default_branch": "main",
                                   "url": f"https://github.com/{design_docs}"}
    d = cfg / "projects" / project_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "repositories.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))


def test_collect_pr_files_groups_and_paths(env):
    """Group keys and destination paths _run_phase_background's generation
    checksums and push_to_pr both index by."""
    jid = "COL-1"
    _seed_canonical(env, jid)
    (env / jid / "go-tests").mkdir(parents=True)
    (env / jid / "go-tests" / "qf_widget_test.go").write_text("package p\n")
    (env / jid / "reviews").mkdir(parents=True)
    (env / jid / "reviews" / f"{jid}_stp_review.md").write_text("APPROVED\n")

    groups = ui._collect_pr_files(jid)
    assert set(groups) == {"primary", "tier2", "docs"}
    assert [f["path"] for f in groups["primary"]] == [f"tests/qualityflow/{jid}/qf_widget_test.go"]
    assert [f["path"] for f in groups["tier2"]] == [f"tests/qualityflow/{jid}/test_qf_widget.py"]
    assert sorted(f["path"] for f in groups["docs"]) == [
        f"docs/qualityflow/{jid}/reviews/{jid}_stp_review.md",
        f"docs/qualityflow/{jid}/std/{jid}_test_description.yaml",
        f"docs/qualityflow/{jid}/stp/{jid}_test_plan.md",
    ]


def _pushed_paths(captured):
    """Every file path that actually made it into a create-tree request."""
    pushed = []
    for req in captured:
        if "/git/trees" in req.full_url and req.data:
            pushed.extend(item["path"] for item in json.loads(req.data)["tree"])
    return pushed


def test_python_tests_are_folded_into_the_primary_push(env, captured_requests, monkeypatch):
    """No tier2_repo configured — the Python tests must ride along with the
    primary push. They used to be collected, counted, and dropped."""
    jid = "PUSH-1"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "created"

    trees = [req for req in captured_requests if "/git/trees" in req.full_url]
    assert len(trees) == 1, "expected exactly one push, not a second tier2 PR"
    pushed = _pushed_paths(captured_requests)
    assert f"tests/qualityflow/{jid}/test_qf_widget.py" in pushed, pushed
    assert f"docs/qualityflow/{jid}/stp/{jid}_test_plan.md" in pushed, pushed


def test_python_tests_split_out_when_a_distinct_tier2_repo_exists(env, captured_requests, monkeypatch):
    """The other half of the same branch: with a real tier2 repo the folding
    must NOT happen, or the Python tests land in the wrong repository."""
    jid = "PUSH-2"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary", tier2="w8org/e2e")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text

    by_repo = {}
    for req in captured_requests:
        if "/git/trees" in req.full_url and req.data:
            repo = re.search(r"/repos/([^/]+/[^/]+)/git/trees", req.full_url).group(1)
            by_repo[repo] = [item["path"] for item in json.loads(req.data)["tree"]]
    assert by_repo["w8org/e2e"] == [f"tests/qualityflow/{jid}/test_qf_widget.py"]
    assert f"tests/qualityflow/{jid}/test_qf_widget.py" not in by_repo["w8org/primary"]


def _trees_by_repo(captured):
    by_repo: dict[str, list[str]] = {}
    for req in captured:
        if "/git/trees" in req.full_url and req.data:
            repo = re.search(r"/repos/([^/]+/[^/]+)/git/trees", req.full_url).group(1)
            by_repo[repo] = [item["path"] for item in json.loads(req.data)["tree"]]
    return by_repo


def test_design_docs_project_pushes_only_the_stp_there(env, captured_requests, monkeypatch):
    """A project that keeps STPs in a design-docs repo: the STP alone goes to
    stps/<picked folder>/, tests go to the test repo, and STD/reviews/
    intermediate files go nowhere. It used to push all of it to the test repo."""
    jid = "PUSH-6"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")

    for bad in ("", "../x", ".hidden", "a/b"):
        r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                        json={"github_token": TOKEN, "stp_folder": bad})
        assert r.status_code == 400, (bad, r.text)
    assert captured_requests == []

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                    json={"github_token": TOKEN, "stp_folder": "sig-storage"})
    assert r.status_code == 200, r.text
    by_repo = _trees_by_repo(captured_requests)
    assert by_repo["w8org/design-docs"] == [f"stps/sig-storage/{jid}.md"]
    assert by_repo["w8org/tests"] == [f"tests/qualityflow/{jid}/test_qf_widget.py"]
    assert r.json()["pr"]["target_repo"] == "w8org/design-docs"


def test_an_stps_pr_is_a_draft_where_a_review_bot_goes_first(env, captured_requests, monkeypatch):
    """Only the STP's PR, and only for a project that lists a review bot."""
    for jid, waits in (("PUSH-7", True), ("PUSH-8", False)):
        _seed_canonical(env, jid)
        _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
        monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
        monkeypatch.setattr(ui, "waits_for_bots", lambda root, key: waits)
        captured_requests.clear()
        r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                        json={"github_token": TOKEN, "stp_folder": "sig-storage"})
        assert r.status_code == 200, r.text
        opened = {re.search(r"/repos/([^/]+/[^/]+)/pulls$", q.full_url).group(1): json.loads(q.data).get("draft")
                  for q in captured_requests if q.full_url.endswith("/pulls") and q.data}
        assert opened == {"w8org/design-docs": True if waits else None, "w8org/tests": None}


def test_stp_naming_follows_the_feature():
    head = "Team Test plan\n\n## **Online VM snapshots - Quality Engineering Plan**\n"
    assert ui._stp_naming("PROJ-1", head) == ("online-vm-snapshots.md", "STP: Online VM snapshots (PROJ-1)")
    assert ui._stp_naming("PROJ-1", "## **[Feature Title/Name] - Quality Engineering Plan**") == (
        "PROJ-1.md", "STP: PROJ-1")  # the template placeholder, never filled in
    assert ui._stp_naming("PROJ-1", "# plan") == ("PROJ-1.md", "STP: PROJ-1")
    long = "## **AAQ GuestEffectiveResources Counting Mode for Guest CPU/Memory Accounting - Quality Engineering Plan**"
    name = ui._stp_naming("PROJ-1", long)[0]
    assert name == "aaq-guesteffectiveresources-counting-mode-for-guest-cpu.md"  # whole words, at most 60 characters
    assert ui._stp_naming("PROJ-1", "## **" + "x" * 80 + " - Quality Engineering Plan**")[0] == "x" * 60 + ".md"


def test_push_pr_names_the_stp_after_its_feature_and_keeps_an_open_prs_file(env, captured_requests, monkeypatch):
    """#243: the STP lands as stps/<folder>/<feature>.md with a "STP: <feature>
    (<key>)" PR title, as the team names its own; a name the person picks wins;
    an open PR keeps the file it has, so an update never adds a second copy."""
    jid = "PUSH-10"
    _seed_canonical(env, jid)
    (env / jid / "stp" / f"{jid}_test_plan.md").write_text(
        "Team Test plan\n\n## **QEMU External Snapshots - Quality Engineering Plan**\n\nbody\n")
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    push = lambda **extra: client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,  # noqa: E731
                                       json={"github_token": TOKEN, "stp_folder": "sig-storage", **extra})

    assert push(stp_filename="../x.md").status_code == 400
    assert push(stp_filename="notes.txt").status_code == 400
    r = push()
    assert r.status_code == 200, r.text
    assert _trees_by_repo(captured_requests)["w8org/design-docs"] == ["stps/sig-storage/qemu-external-snapshots.md"]
    titles = [json.loads(q.data)["title"] for q in captured_requests if q.full_url.endswith("/pulls") and q.data]
    assert titles[0] == f"STP: QEMU External Snapshots ({jid})"

    captured_requests.clear()
    ui._write_pr_info(jid, {"url": "https://github.com/w8org/design-docs/pull/9", "number": 9, "state": "open",
                            "stp_folder": "sig-storage", "files": [f"stps/sig-storage/{jid}.md"]})
    r = push(stp_filename="ignored-for-an-open-pr.md")
    assert r.status_code == 200, r.text
    pushed = ui._read_pr_info(jid)["files"]
    assert f"stps/sig-storage/{jid}.md" in pushed and "stps/sig-storage/ignored-for-an-open-pr.md" not in pushed


def test_a_closed_pr_does_not_block_a_new_push(env, captured_requests, monkeypatch):
    """A PR closed on GitHub (e.g. opened against the wrong repo) is replaced
    by the next push instead of being returned as 'existing' forever."""
    jid = "PUSH-7"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    ui._write_pr_info(jid, {"url": "https://github.com/w8org/primary/pull/9", "number": 9, "state": "merged"})

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.json()["status"] == "existing"  # merged: the document now lives in its repo

    ui._write_pr_info(jid, {"url": "https://github.com/w8org/primary/pull/9", "number": 9, "state": "closed"})
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "created"


def test_push_pr_folders_lists_the_design_docs_stps(env, monkeypatch):
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    ui._stp_folder_cache.clear()
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False: None if not anonymous else [
        {"name": "sig-storage", "type": "dir"}, {"name": "stp-template", "type": "dir"},
        {"name": "README.md", "type": "file"}, {"name": "sig-network", "type": "dir"}])
    r = client.get("/api/pipelines/PUSH-8/push-pr/folders")
    assert r.json() == {"repo": "w8org/design-docs", "folders": ["sig-network", "sig-storage"], "folder": None,
                        "name": "PUSH-8.md"}
    # The folder list is cached for the repo; the ticket's own folder and file
    # name still come with every answer (the cached one used to drop both, so
    # the dialog lost its suggested name for ten minutes).
    monkeypatch.setattr(ui, "_github_api_get", lambda *a, **k: pytest.fail("the folder list is cached"))
    assert client.get("/api/pipelines/PUSH-8/push-pr/folders").json() == r.json()
    ui._stp_folder_cache.clear()
    monkeypatch.setattr(ui, "_github_api_get", lambda *a, **k: [{"name": "sig-storage", "type": "dir"}])

    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests")
    assert client.get("/api/pipelines/PUSH-8/push-pr/folders").json() == {"repo": None, "folders": []}


def test_the_ticket_stp_folder_is_set_on_the_ticket_and_push_to_pr_uses_it(env, captured_requests, monkeypatch):
    """#231: the folder whose .qualityflow/ the ticket's runs use is set on the
    ticket (pipeline state, where project-resolver reads it), shown in its
    detail, preselected by Push to PR and its default without a pick."""
    jid = "PUSH-9"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    ui._stp_folder_cache.clear()
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False: [
        {"name": "sig-network", "type": "dir"}, {"name": "sig-storage", "type": "dir"}])
    detail = client.get(f"/api/pipelines/{jid}").json()
    assert (detail["docs_repo"], detail.get("stp_folder")) == ("w8org/design-docs", None)

    for bad in ("../x", ".hidden", "a/b"):
        assert client.post(f"/api/pipelines/{jid}/folder", headers=HDR, json={"stp_folder": bad}).status_code == 400
    assert client.post("/api/pipelines/NOPE-1/folder", headers=HDR, json={"stp_folder": "sig-network"}).status_code == 404
    r = client.post(f"/api/pipelines/{jid}/folder", headers=HDR, json={"stp_folder": "sig-network"})
    assert r.json() == {"stp_folder": "sig-network"}
    state = yaml.safe_load((env / jid / "state" / "pipeline_state.yaml").read_text())
    assert state["stp_folder"] == "sig-network" and state["phases"]  # the rest of the state kept
    assert client.get(f"/api/pipelines/{jid}").json()["stp_folder"] == "sig-network"
    assert client.get(f"/api/pipelines/{jid}/push-pr/folders").json()["folder"] == "sig-network"

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    assert _trees_by_repo(captured_requests)["w8org/design-docs"] == [f"stps/sig-network/{jid}.md"]

    assert client.post(f"/api/pipelines/{jid}/folder", headers=HDR, json={"stp_folder": ""}).json() == {"stp_folder": None}
    assert "stp_folder" not in yaml.safe_load((env / jid / "state" / "pipeline_state.yaml").read_text())
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests")
    assert client.post(f"/api/pipelines/{jid}/folder", headers=HDR, json={"stp_folder": "sig-network"}).status_code == 400
    assert client.get(f"/api/pipelines/{jid}").json()["docs_repo"] is None


def test_legacy_layout_tests_are_still_pushed(env, captured_requests, monkeypatch):
    """F04 x F05: _collect_pr_files resolves through _pick_dir, so a legacy
    tree must not push an empty PR."""
    jid = "PUSH-3"
    _seed_legacy(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    assert f"tests/qualityflow/{jid}/test_qf_widget.py" in _pushed_paths(captured_requests)


def test_push_pr_never_falls_back_to_the_server_token_when_auth_is_on(env, captured_requests, monkeypatch):
    """Member isolation: a blank member token must not push as the pod's owner."""
    jid = "PUSH-4"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "ghp_OWNERSERVERTOKEN000000000000000")

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": "  "})
    assert r.status_code == 400, r.text
    assert "Settings" in r.json()["detail"]
    assert captured_requests == []


def test_push_pr_to_a_gitlab_target_is_501_not_a_fake_success(env, captured_requests, monkeypatch):
    jid = "PUSH-5"
    _seed_canonical(env, jid)
    d = ui.CONFIG / "projects" / "example"
    d.mkdir(parents=True, exist_ok=True)
    (d / "repositories.yaml").write_text(yaml.safe_dump({"primary_repo": {
        "full_name": "w8org/gl", "default_branch": "main", "url": "https://gitlab.com/w8org/gl"}}))

    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 501, r.text
    assert "GitLab push is not supported" in r.json()["detail"]
    assert captured_requests == []


def test_generated_python_names_match_the_tests_repo_python_files(env, captured_requests, monkeypatch, tmp_path):
    """A typical tests repo's CI runs `pytest --collect-only` with testpaths =
    tests and pytest's default python_files. Push to PR sent QF's
    qf_{feature}.py / qf_test_{feature}.py there unchanged, and pytest collects
    those only when the file is named on the command line, so that CI never
    ran them."""
    # That CI invocation, on a repo shaped like it, decides what is collected:
    # the configured name must be, and the push guard must agree name for name.
    prefix = yaml.safe_load((ROOT / "config" / "_defaults.yaml").read_text())["test_file_prefix"]["python"]
    configured = f"{prefix}widget.py"  # std-generator copies the prefix into every STD
    names = (configured, "widget_test.py", "qf_widget.py", "qf_test_widget.py")
    repo = tmp_path / "tests-repo"
    case_dir = repo / "tests" / "qualityflow" / "PROJ-1"
    case_dir.mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    for i, name in enumerate(names):
        (case_dir / name).write_text(f"def test_{i}():\n    pass\n")
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
                         cwd=repo, capture_output=True, text=True, timeout=120).stdout
    collected = {line.split("::")[0].rsplit("/", 1)[-1] for line in out.splitlines() if "::" in line}
    assert collected == {configured, "widget_test.py"}, out
    assert {n for n in names if not ui._pytest_never_collects(n, "def test_0():\n")} == collected

    # Push to PR refuses such a file before any GitHub call; conftest.py passes.
    jid = "PUSH-9"
    _seed_canonical(env, jid)
    (env / jid / "python-tests" / "qf_test_gadget.py").write_text("def test_gadget():\n    pass\n")
    (env / jid / "python-tests" / "conftest.py").write_text("import pytest\n")
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/primary")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 400, r.text
    assert r.json()["detail"].startswith("pytest would never collect qf_test_gadget.py:"), r.text
    assert captured_requests == []


# ---------------------------------------------------------------------------
# FW01-11 (wave W10) — ui.py's _infer_project ended in `return prefix.lower()`,
# so an unrouted prefix whose lowercased form happened to name a
# config/projects/ directory resolved as if it were routed. routing.yaml is the
# source of truth (config/README.md), which is all resolve.py trusts.
# ---------------------------------------------------------------------------

def _routing_fixture(tmp_path, monkeypatch):
    """`example` is routed as MYPROJ only — the EXAMPLE prefix is unrouted, but
    config/projects/example exists. That is the audit's divergent case."""
    cfg = tmp_path / "config"
    (cfg / "projects" / "example").mkdir(parents=True)
    (cfg / "projects" / "example" / "project.yaml").write_text(
        yaml.safe_dump({"display_name": "My Project"}))
    (cfg / "routing.yaml").write_text(yaml.safe_dump({
        "version": "2.0",
        "routes": [{"project": "example", "jira_prefixes": ["MYPROJ"]}],
        "default_project": None,
    }))
    monkeypatch.setattr(ui, "CONFIG", cfg)
    monkeypatch.setattr(ui, "_routing_cache", (0.0, {}))
    return cfg


def test_routed_prefix_still_resolves(tmp_path, monkeypatch):
    _routing_fixture(tmp_path, monkeypatch)
    assert ui._infer_project("MYPROJ-5") == "example"
    assert ui.resolve_ticket("MYPROJ-5")["resolved"] is True


def test_coincidental_directory_name_is_not_a_route(tmp_path, monkeypatch):
    _routing_fixture(tmp_path, monkeypatch)
    assert ui._infer_project("EXAMPLE-1") == "", \
        "a config/projects/ directory name is not a routing entry"
    out = ui.resolve_ticket("EXAMPLE-1")
    assert out["resolved"] is False, out
    assert "MYPROJ" in out["error"]
    assert "suggestions" not in out  # no /stp-builder for an unrouted ticket


def test_unrouted_prefix_with_no_directory_is_unchanged(tmp_path, monkeypatch):
    """The prefix.lower() fallback stays for prefixes no route claims at all —
    /api/metrics partitioning keys off it (see test_metrics_endpoints TDRIFT)."""
    _routing_fixture(tmp_path, monkeypatch)
    assert ui._infer_project("ZZZZZ-1") == "zzzzz"
    assert ui.resolve_ticket("ZZZZZ-1")["resolved"] is False


def test_ui_and_canonical_resolver_agree(tmp_path, monkeypatch):
    """The check's actual invariant: run skills/project-resolver/resolve.py, the
    documented source of truth, over the same cases and compare the verdicts."""
    import subprocess
    _routing_fixture(tmp_path, monkeypatch)
    # resolve.py reads the REPO's config/, which routes exactly like the fixture
    # (example=MYPROJ; EXAMPLE and ZZZZZ unrouted).
    monkeypatch.setattr(ui, "CONFIG", ROOT / "config")
    monkeypatch.setattr(ui, "_routing_cache", (0.0, {}))
    env = {**os.environ}
    env.pop("SOURCE_REPO_PATH", None)  # exit 3 = auto-discovery, not a routing hit

    for jira_id in ("MYPROJ-5", "EXAMPLE-1", "ZZZZZ-1", "PROJ-1"):
        canonical = subprocess.run(
            [sys.executable, str(ROOT / "skills" / "project-resolver" / "resolve.py"), jira_id],
            capture_output=True, text=True, env=env, cwd=ROOT)
        ours = ui.resolve_ticket(jira_id)
        assert ours["resolved"] is (canonical.returncode == 0), (
            f"{jira_id}: ui.py resolved={ours['resolved']} but resolve.py "
            f"exited {canonical.returncode}\n{canonical.stderr[:400]}")


def test_imported_repos_are_written_in_full(env, monkeypatch):
    """An imported repo used to get only full_name (+language): no url, org or
    local_path_env, so no analysis step could find its checkout."""
    proj = ui.CONFIG / "projects" / "example"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "repositories.yaml").write_text(
        "primary_repo:\n  full_name: my-org/tests\n  build_command: make test\n")
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        {"default_branch": "develop", "language": "Python"})
    r = client.post("/api/projects/example/import-repos", headers=HDR, json={"repos": [
        {"url": "https://github.com/my-org/tests", "type": "primary"},
        {"url": "my-org/design-docs", "type": "design_docs"},
        "my-org/helper-lib"]})
    assert r.status_code == 200, r.text
    cfg = yaml.safe_load((proj / "repositories.yaml").read_text())
    assert cfg["primary_repo"]["build_command"] == "make test"          # kept
    assert cfg["primary_repo"]["local_path_env"] == "TESTS_REPO_PATH"
    assert cfg["design_docs_repo"]["default_branch"] == "develop"
    lib = cfg["additional_repos"][0]
    assert lib == {"name": "helper-lib", "org": "my-org", "full_name": "my-org/helper-lib",
                   "url": "https://github.com/my-org/helper-lib", "local_path_env": "HELPER_LIB_REPO_PATH",
                   "default_branch": "develop", "language": "python"}


# ---------------------------------------------------------------------------
# Project settings > Repositories: add / replace / remove one repo
# ---------------------------------------------------------------------------

@pytest.fixture
def repos_proj(env, monkeypatch):
    proj = ui.CONFIG / "projects" / "example"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "repositories.yaml").write_text(
        "primary_repo:\n  full_name: my-org/tests\n  build_command: make test\n"
        "additional_repos:\n- full_name: my-org/lib\n  note: keep me\n"
        "pr_url_patterns:\n- https://github.com/{org}/{repo}/pull/{number}\n")
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        {"default_branch": "main", "language": "Go"})
    return proj / "repositories.yaml"


def _add(repo, role):
    return client.post("/api/projects/example/repos", headers=HDR, json={"repo": repo, "role": role})


def test_repo_added_to_each_role(repos_proj):
    for repo, role in (("https://github.com/my-org/e2e.git", "tier2"),
                       ("my-org/docs", "design_docs"), ("my-org/product", "additional"),
                       ("https://github.com/my-org/new-tests/", "primary")):
        assert _add(repo, role).status_code == 200
    cfg = yaml.safe_load(repos_proj.read_text())
    assert cfg["tier2_repo"]["full_name"] == "my-org/e2e"
    assert cfg["design_docs_repo"]["local_path_env"] == "DOCS_REPO_PATH"
    assert [r["full_name"] for r in cfg["additional_repos"]] == ["my-org/lib", "my-org/product"]
    # A different tests repo replaces the slot; its old keys go with it.
    assert cfg["primary_repo"]["full_name"] == "my-org/new-tests"
    assert "build_command" not in cfg["primary_repo"] and cfg["primary_repo"]["build_system"] == ""
    assert cfg["pr_url_patterns"] == ["https://github.com/{org}/{repo}/pull/{number}"]  # rest kept


def test_repo_same_slot_keeps_keys_and_context_dedups(repos_proj):
    _add("my-org/tests", "primary")
    r = _add("my-org/lib", "additional")
    cfg = yaml.safe_load(repos_proj.read_text())
    assert cfg["primary_repo"]["build_command"] == "make test"
    assert cfg["primary_repo"]["local_path_env"] == "TESTS_REPO_PATH"
    assert len(cfg["additional_repos"]) == 1
    assert cfg["additional_repos"][0]["note"] == "keep me"
    assert cfg["additional_repos"][0]["url"] == "https://github.com/my-org/lib"
    assert [x["role"] for x in r.json()["repos"]] == ["primary", "additional"]


def test_repo_removed(repos_proj):
    _add("my-org/docs", "design_docs")
    hdel = lambda body: client.request("DELETE", "/api/projects/example/repos", headers=HDR, json=body)  # noqa: E731
    assert hdel({"repo": "my-org/lib", "role": "additional"}).status_code == 200
    assert hdel({"repo": "my-org/docs", "role": "design_docs"}).status_code == 200
    assert hdel({"repo": "my-org/tests", "role": "primary"}).status_code == 400
    cfg = yaml.safe_load(repos_proj.read_text())
    assert cfg["additional_repos"] == [] and "design_docs_repo" not in cfg
    assert cfg["primary_repo"]["full_name"] == "my-org/tests"


@pytest.mark.parametrize("repo,role", [("not-a-repo", "additional"), ("a/b/c", "additional"),
                                       ("../..", "additional"), ("my-org/x;rm", "additional"),
                                       ("my-org/x", "owner"), (None, "primary")])
def test_repo_bad_input_rejected(repos_proj, repo, role):
    before = repos_proj.read_text()
    assert _add(repo, role).status_code == 400
    assert repos_proj.read_text() == before


def test_repo_checkout_status(repos_proj, tmp_path, monkeypatch):
    checkout = tmp_path / "tests-checkout"
    checkout.mkdir()
    _add("my-org/tests", "primary")
    monkeypatch.setenv("TESTS_REPO_PATH", str(checkout))
    monkeypatch.delenv("LIB_REPO_PATH", raising=False)
    _add("my-org/lib", "additional")
    rows = {r["full_name"]: r for r in client.get("/api/projects/example").json()["repos"]}
    assert rows["my-org/tests"]["checked_out"] and rows["my-org/tests"]["checkout_path"] == str(checkout)
    assert not rows["my-org/lib"]["checked_out"] and rows["my-org/lib"]["checkout_path"] == ""
    # A variable that is set but is not a directory is neither trusted nor echoed.
    monkeypatch.setenv("TESTS_REPO_PATH", "ghp_not_a_path")
    row = client.get("/api/projects/example").json()["repos"][0]
    assert row["checked_out"] is False and row["checkout_path"] == ""


def test_an_open_pr_is_updated_on_its_own_branch(env, captured_requests, monkeypatch):
    """A refine or edit after the push lands on the open PR as a new commit on
    top of its branch (not a force-push from main), keeping the folder."""
    jid = "PUSH-8"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                    json={"github_token": TOKEN, "stp_folder": "sig-x"})
    assert r.json()["status"] == "created"
    path = f"stps/sig-x/{jid}.md"
    assert ui._read_pr_info(jid)["pushed_blobs"][path]

    branch_head = "e" * 40
    blobs = ui._read_pr_info(jid)["pushed_blobs"]
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        {"object": {"sha": branch_head}} if "/git/ref/heads/" in url
                        else {"sha": blobs.get(urllib.parse.unquote(url.split("/contents/")[1].split("?")[0]), "")})
    captured_requests.clear()
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "updated"
    parents = [json.loads(q.data)["parents"] for q in captured_requests
               if q.full_url.endswith("/git/commits") and q.data]
    assert [branch_head] in parents, parents
    assert not any(q.full_url.endswith("/git/refs") for q in captured_requests), "no new branch on update"


def test_update_refuses_to_overwrite_a_change_made_on_the_pr(env, captured_requests, monkeypatch):
    jid = "PUSH-9"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN, "stp_folder": "sig-x"})
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        {"object": {"sha": "e" * 40}} if "/git/ref/heads/" in url else {"sha": "0" * 40})
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 409, r.text
    assert "changed on the PR" in r.json()["detail"]


def _hand_opened_pr(monkeypatch, text, push=True, files=("stps/sig-x/feature.md",), state="open"):
    """A PR someone opened from their fork, on a branch of their own. Returns
    the calls made to GitHub; each write is answered with a sha."""
    calls = []

    def api(method, url, token, data=None):
        calls.append((method, url.split("api.github.com/repos/")[1], data))
        path = calls[-1][1]
        if method != "GET":
            return {"sha": "c" * 40}
        if path.endswith("/files?per_page=100"):
            return [{"filename": "stps/sig-x/old.md", "status": "removed"}] + [{"filename": f, "status": "added"} for f in files]
        if "/pulls/" in path:
            return {"state": state, "number": 7, "html_url": "https://github.com/w8org/design-docs/pull/7", "draft": True,
                    "base": {"ref": "main"}, "head": {"ref": "my-stp", "sha": "a" * 40, "repo": {"full_name": "alice/design-docs"}}}
        if "/contents/" in path:
            return {"sha": ui._git_blob_sha(text), "content": base64.b64encode(text.encode()).decode()}
        if "/git/commits/" in path:
            return {"tree": {"sha": "d" * 40}}
        return {"permissions": {"push": push}}
    monkeypatch.setattr(ui, "_github_api", api)
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        {"object": {"sha": "a" * 40}} if url.endswith("alice/design-docs/git/ref/heads/my-stp")
                        else {"sha": ui._git_blob_sha(text)} if "/contents/" in url else None)
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    return calls


def _connect_ticket(env, jid):
    import shutil
    _seed_canonical(env, jid, phases={"stp": {"status": "completed"}})
    shutil.rmtree(env / jid / "std")
    shutil.rmtree(env / jid / "python-tests")
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    return lambda **b: client.post(f"/api/pipelines/{jid}/connect-pr", headers=HDR, json={
        "url": "https://github.com/w8org/design-docs/pull/7/files", "github_token": TOKEN, **b})


def test_a_pr_opened_by_hand_is_connected_and_then_updated_in_place(env, monkeypatch):
    jid = "CONN-1"
    connect, calls = _connect_ticket(env, jid), _hand_opened_pr(monkeypatch, "# the PR's plan\n")
    stp = ui._artifact_path(jid, "stp")
    before = stp.read_text()
    # Different texts: nothing is touched until the person says which one stays.
    assert connect().json() == {"status": "differs", "path": "stps/sig-x/feature.md"}
    assert stp.read_text() == before and ui._read_pr_info(jid) is None

    r = connect(keep="pr").json()
    assert r["status"] == "connected" and r["stp_replaced"]
    assert stp.read_text() == "# the PR's plan\n"
    assert any(p.read_text() == before for p in stp.parent.glob(".previous-*/*.md")), "the old STP is kept"
    assert client.get(f"/api/pipelines/{jid}").json()["phases"]["stp"]["review_stale"]
    info = ui._read_pr_info(jid)
    assert (info["branch"], info["push_repo"], info["stp_folder"]) == ("my-stp", "alice/design-docs", "sig-x")
    assert "draft" not in info, "a person's own draft is never set ready for them"
    assert not [c for c in calls if c[0] != "GET"], "connecting writes nothing to GitHub"
    assert connect().status_code == 409  # one open PR per ticket

    stp.write_text("# refined\n")
    calls.clear()
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 200 and r.json()["status"] == "updated", r.text
    writes = [c for c in calls if c[0] != "GET"]
    assert all(c[1].startswith("alice/design-docs/git/") for c in writes), writes  # no new PR, no fork sync
    assert writes[0][2]["tree"][0]["path"] == "stps/sig-x/feature.md"
    assert writes[-1][:2] == ("PATCH", "alice/design-docs/git/refs/heads/my-stp")
    info = ui._read_pr_info(jid)
    assert info["connected"] and info["branch"] == "my-stp" and info["number"] == 7


def test_a_connected_pr_whose_branch_is_gone_gets_no_new_branch(env, monkeypatch):
    jid = "CONN-4"
    connect, calls = _connect_ticket(env, jid), _hand_opened_pr(monkeypatch, "# plan\n")
    connect(keep="pr")
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False: None)
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 409 and "my-stp" in r.json()["detail"], r.text
    assert not [c for c in calls if c[0] != "GET"]


def test_connecting_a_pr_can_keep_the_tickets_own_stp(env, monkeypatch):
    jid = "CONN-2"
    connect = _connect_ticket(env, jid)
    _hand_opened_pr(monkeypatch, "# the PR's plan\n", files=("stps/sig-x/a.md", "stps/sig-x/b.md"))
    before = ui._artifact_path(jid, "stp").read_text()
    assert connect().json() == {"status": "choose", "files": ["stps/sig-x/a.md", "stps/sig-x/b.md"]}
    assert connect(path="README.md").status_code == 400
    r = connect(path="stps/sig-x/b.md", keep="ticket").json()
    assert r["status"] == "connected" and not r["stp_replaced"]
    assert ui._artifact_path(jid, "stp").read_text() == before
    assert "connected_head" not in ui._read_pr_info(jid)  # the bot loop waits for the ticket's text to be pushed


def test_a_pr_that_cannot_be_updated_is_not_connected(env, monkeypatch):
    jid = "CONN-3"
    connect = _connect_ticket(env, jid)
    for code, setup, extra in ((400, {}, {"url": "https://github.com/other/repo/pull/7"}),
                               (400, {}, {"url": "https://github.com/w8org/design-docs/issues/7"}),
                               (403, {"push": False}, {}), (409, {"state": "closed"}, {}), (409, {"files": ()}, {})):
        _hand_opened_pr(monkeypatch, "# x\n", **setup)
        assert connect(keep="pr", **extra).status_code == code, (setup, extra)
    ui._artifact_path(jid, "stp_source").write_text("repo: w8org/design-docs\n")
    _hand_opened_pr(monkeypatch, "# x\n")
    assert connect(keep="pr").status_code == 409  # the team's own STP
    assert ui._read_pr_info(jid) is None


def test_git_blob_sha_matches_git():
    assert ui._git_blob_sha("hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_notes_queue_up_from_several_reviewers(env):
    jid = "NOTE-1"
    for who, text in (("Alice", "TS-03 duplicates TS-02"), ("Bob", "Add a negative case for TS-05")):
        r = client.post(f"/api/pipelines/{jid}/notes/stp", headers=HDR,
                        json={"text": text, "display_name": who})
        assert r.status_code == 200, r.text
    notes = client.get(f"/api/pipelines/{jid}/notes/stp").json()["notes"]
    assert [(n["who"], n["text"]) for n in notes] == [
        ("Alice", "TS-03 duplicates TS-02"), ("Bob", "Add a negative case for TS-05")]
    assert client.post(f"/api/pipelines/{jid}/notes/stp", headers=HDR, json={"text": " "}).status_code == 400
    assert client.post(f"/api/pipelines/{jid}/notes/codegen", headers=HDR, json={"text": "x"}).status_code == 400


def test_pr_comments_become_queued_notes_once(env, monkeypatch):
    jid = "NOTE-2"
    ui._write_pr_info(jid, {"url": "https://github.com/o/d/pull/4", "number": 4,
                            "target_repo": "o/d", "state": "open"})
    replies = {
        "/pulls/4/comments": [{"user": {"login": "carol"}, "body": "Wrong gate name", "path": "stps/x.md",
                               "line": 12, "created_at": "2026-10-01T10:00:00Z", "html_url": "u1"},
                              {"user": {"login": "ci[bot]"}, "body": "lint ok", "created_at": "2026-10-01T10:00:01Z"}],
        "/pulls/4/reviews": [{"user": {"login": "dan"}, "body": "Merge TS-03 into TS-02",
                              "submitted_at": "2026-10-01T11:00:00Z", "state": "CHANGES_REQUESTED"}],
        "/issues/4/comments": [],
    }
    monkeypatch.setattr(ui, "_github_api_get", lambda url, token="", anonymous=False:
                        next((v for k, v in replies.items() if k in url), []))
    r = client.post(f"/api/pipelines/{jid}/pull-pr-comments", headers=HDR, json={})
    assert r.status_code == 200, r.text
    assert r.json()["pulled"] == 2  # the bot is skipped
    notes = r.json()["notes"]
    assert notes[0]["who"] == "@carol" and "stps/x.md:12" in notes[0]["text"]
    assert client.post(f"/api/pipelines/{jid}/pull-pr-comments", headers=HDR, json={}).json()["pulled"] == 0


def test_request_review_validates_and_asks_github(env, captured_requests, monkeypatch):
    jid = "NOTE-3"
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    ui._write_pr_info(jid, {"url": "https://github.com/o/d/pull/4", "number": 4, "target_repo": "o/d"})
    assert client.post(f"/api/pipelines/{jid}/request-review", headers=HDR,
                       json={"reviewers": ["bad login!"], "github_token": TOKEN}).status_code == 400
    r = client.post(f"/api/pipelines/{jid}/request-review", headers=HDR,
                    json={"reviewers": ["@alice", "bob"], "github_token": TOKEN})
    assert r.status_code == 200, r.text
    sent = [json.loads(q.data) for q in captured_requests if q.full_url.endswith("/requested_reviewers")]
    assert sent == [{"reviewers": ["alice", "bob"]}]


def test_the_review_bot_is_checked_before_people_are_asked(env, monkeypatch):
    """pr-check reports, ask-bots asks only a bot that owes a review, Ask for
    review takes the waiting draft out of draft."""
    jid, bot = "NOTE-4", "coderabbitai[bot]"
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    monkeypatch.setattr(ui, "review_bots", lambda root, key: (bot,))
    ui._write_pr_info(jid, {"url": "https://github.com/o/d/pull/4", "number": 4, "target_repo": "o/d", "draft": True})
    check = {"app": {"slug": "coderabbitai"}, "status": "completed", "conclusion": "skipped", "output": {"title": "Review skipped"}}
    link = "https://github.com/o/d/pull/4#discussion_r7"
    threads, writes = [], []

    def github(method, url, token, data=None):
        assert token == TOKEN
        if url.endswith("/graphql") and "mutation" not in data["query"]:
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": threads}}}}}
        if method == "POST":
            writes.append((url.rsplit("/", 1)[1], data))
            return {}
        if url.endswith("/pulls/4"):
            return {"state": "open", "draft": True, "node_id": "N", "head": {"sha": "a" * 40}}
        if "/check-runs" in url:
            return {"check_runs": [check]}
        return {"committer": {"date": "2026-10-01T10:00:00Z"}} if "/git/commits/" in url else []
    monkeypatch.setattr(ui, "_github_api", github)
    post = lambda path, **body: client.post(f"/api/pipelines/{jid}/{path}", headers=HDR, json=body)  # noqa: E731

    assert post("pr-check").status_code == 400  # no token
    left = post("pr-check", github_token=TOKEN).json()
    assert left["ready"] is False and left["bots"][0]["step"] == "ask" and writes == []
    assert post("ask-bots", github_token=TOKEN).json() == {"asked": ["coderabbitai"]}
    assert writes.pop()[1]["body"].startswith("@coderabbitai review")

    check.update(conclusion="success", output={"title": "Finished"})
    threads.append({"isResolved": False, "path": "x.md", "line": 1,
                    "root": {"nodes": [{"author": {"login": "coderabbitai"}, "body": "Say why.", "url": link}]},
                    "last": {"nodes": [{"author": {"login": "coderabbitai"}, "body": "Say why.", "createdAt": "2026-10-01T10:05:00Z"}]}})
    left = post("pr-check", github_token=TOKEN).json()
    assert left["ready"] is False and "Say why." in left["bots"][0]["open"][0]
    assert post("ask-bots", github_token=TOKEN).json() == {"asked": []} and writes == []

    assert post("request-review", github_token=TOKEN, reviewers=["alice"]).status_code == 200
    assert [w[0] for w in writes] == ["requested_reviewers", "graphql"]  # asked, then out of draft


def test_fix_bot_comments_runs_the_loop_as_the_person_who_clicked(env, monkeypatch):
    """One click: a recorded refine with their credentials, a push, and the end
    of the loop once the bot is done. It holds the ticket only while it fixes."""
    jid, pr = "NOTE-5", ui.pipeline_runner
    _seed_canonical(env, jid)
    import shutil
    shutil.rmtree(ui.OUTPUTS / jid / "std", ignore_errors=True)
    stp = ui._artifact_path(jid, "stp")
    ui._write_pr_info(jid, {"url": "u", "number": 4, "target_repo": "o/d", "branch": "b", "bot_rounds": 10, "bot_done": "x",
                            "files": ["stps/a/feature.md"]})
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    monkeypatch.setattr(ui, "_members_isolated", lambda: False)  # so no Jira sign-in is needed here
    monkeypatch.setattr(ui, "_BOT_LOOP_MIN_WAIT", 0)
    monkeypatch.setattr(ui, "review_bots", lambda root, key: ("coderabbitai[bot]",))
    monkeypatch.setattr(ui, "_refuse_if_downstream_built", lambda *a: None)
    monkeypatch.setattr(pr, "_outputs_dir", lambda: ui.OUTPUTS)
    pushed, runs, steps = [], [], []
    comment = ("2026-10-01T10:00:00Z", "coderabbitai[bot]", "Say why.")

    def plan(key, info, label, token, named=False):
        assert token == TOKEN and named
        steps.append(info.get("bot_rounds"))
        if len(steps) == 1:
            return {"url": "u", "repo": "o/d", "head": "h", "comments": [comment], "bots": ("coderabbitai[bot]",), "only_bots": True}
        raise pr._Bot("clean", "coderabbitai[bot]", {})

    def refine(model, key, phase, creds=None, **kw):
        runs.append((phase, creds["github_token"], "Say why." in ui.qf_pr.feedback_path(ui.OUTPUTS, key, "stp").read_text()))
        assert client.post(f"/api/pipelines/{jid}/run/stp_review", headers=HDR,
                           json={"github_token": TOKEN, "runtime": "codex"}).status_code == 409  # the ticket is held
        stp.write_text("# fixed\n")
        return {"verdict": "APPROVED", "output": "ok", "model": "m1"}
    monkeypatch.setattr(pr, "_review_plan", plan)
    monkeypatch.setattr(pr, "_bot_step", lambda *a: "handed over to people (clean)")
    monkeypatch.setattr(pr, "_reply_to_bots", lambda *a: 1)
    monkeypatch.setattr(pr, "_pr_comment", lambda *a: None)
    monkeypatch.setattr(ui.qf_pr, "commit_on_branch", lambda *a, **k: pushed.append(a[3]) or "s" * 40)
    monkeypatch.setattr(ui.run_agent, "dispatch_phase", refine)
    real = pr.bot_pass

    def no_wait(*a):
        text, until = real(*a)
        return text, until and datetime.now(timezone.utc)
    monkeypatch.setattr(pr, "bot_pass", no_wait)

    url = f"/api/pipelines/{jid}/bot-loop"
    assert client.post(url, headers=HDR, json={"runtime": "codex"}).status_code == 400  # nobody's token but theirs
    assert client.post(url, headers=HDR, json={"github_token": TOKEN, "runtime": "codex"}).status_code == 200
    for _ in range(100):
        if not client.get(url).json()["running"]:
            break
        time.sleep(0.05)
    assert client.get(url).json() == {"running": False, "text": "handed over to people (clean)", "until": None,
                                      "actor": client.get(url).json()["actor"]}
    assert runs == [("stp_refine", TOKEN, True)] and steps == [None, 1]  # the count started over
    assert pushed == [[{"path": "stps/a/feature.md", "content": "# fixed\n"}]]
    assert ui._read_state(ui._state_dir(jid) / "pipeline_state.yaml")["phases"]["stp_refine"]["status"] == "completed"
    assert TOKEN not in "".join(p.read_text(errors="replace") for p in (ui.OUTPUTS / jid).rglob("*") if p.is_file())
    assert client.delete(url, headers=HDR).status_code == 404  # nothing left to stop


def test_fix_bot_comments_waits_while_the_ticket_is_busy_and_can_be_stopped(env, monkeypatch):
    jid, pr = "NOTE-6", ui.pipeline_runner
    loop = {"running": True, "text": "", "until": None, "actor": "a", "stop": ui.threading.Event(), "stopped_by": "bob"}
    monkeypatch.setattr(pr, "bot_pass", lambda key, token, address: address({}, {"comments": [1]}))
    monkeypatch.setitem(ui._running_tasks, f"{jid}/stp_review", {"status": "running"})
    t = ui.threading.Thread(target=ui._bot_loop, args=(jid, loop, "", "codex", {"github_token": TOKEN}))
    t.start()
    time.sleep(0.3)
    assert loop["running"] and "stp_review run in progress" in loop["text"] and loop["until"]
    loop["stop"].set()
    t.join(5)
    assert not loop["running"] and loop["text"] == "stopped by bob"


def test_runs_says_which_open_prs_have_a_review_bot(env, monkeypatch):
    jid = "NOTE-8"
    _seed_canonical(env, jid)
    monkeypatch.setattr(ui, "review_bots", lambda root, key: ("coderabbitai[bot]",))

    def has_bots(state):
        ui._write_pr_info(jid, {"url": "u", "number": 4, "state": state})
        ui._ttl_cache.clear() if hasattr(ui, "_ttl_cache") else None
        rows = client.get("/api/pipelines").json()
        rows = rows if isinstance(rows, list) else rows["pipelines"]
        return next(r for r in rows if r["jira_id"] == jid)["pr"]["has_bots"]
    assert has_bots("open") is True and has_bots("merged") is False


def test_update_pr_answers_the_review_bot(env, captured_requests, monkeypatch):
    jid, bot = "PUSH-9", "coderabbitai[bot]"
    _seed_canonical(env, jid)
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    monkeypatch.setattr(ui, "review_bots", lambda root, key: (bot,))
    monkeypatch.setattr(ui, "waits_for_bots", lambda root, key: True)
    push = lambda: client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,  # noqa: E731
                               json={"github_token": TOKEN, "stp_folder": "sig-storage"})
    assert push().status_code == 200
    link = "https://github.com/w8org/design-docs/pull/1#discussion_r7"
    monkeypatch.setattr(ui.qf_pr, "bot_threads", lambda *a: ([("t", bot, f"Say why.\n(from the PR on x.md:1: {link})")], []))
    file = ui.OUTPUTS / jid / "reviews" / f"{jid}_pr_replies.yaml"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(yaml.safe_dump({"replies": [{"url": link, "reply": "Fixed: it says why."}, {"url": link + "1", "reply": "not asked"}]}))
    captured_requests.clear()
    r = push()
    assert r.status_code == 200 and r.json()["status"] == "updated", r.text
    [said] = [q for q in captured_requests if q.full_url.endswith("/replies")]
    assert "/pulls/1/comments/7/" in said.full_url and "Fixed: it says why." in json.loads(said.data)["body"]
    assert not file.exists()


def test_unverified_tests_are_not_pushed_but_the_stp_is(env, captured_requests, monkeypatch):
    """Tests reach the team's repo only after collecting inside a checkout of it."""
    jid = "PUSH-10"
    _seed_canonical(env, jid, phases={**_PHASES, "codegen": {"status": "completed", "verification": "skipped",
                                                            "verification_reason": "pytest not installed"}})
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                    json={"github_token": TOKEN, "stp_folder": "sig-x"})
    assert r.status_code == 200, r.text
    assert "pytest not installed" in r.json()["skipped"]
    assert _trees_by_repo(captured_requests) == {"w8org/design-docs": [f"stps/sig-x/{jid}.md"]}


def test_the_teams_own_stp_is_never_pushed(env, captured_requests, monkeypatch):
    """An STP pulled in from the team's design-docs repo is already there: a
    push would open a second PR with a copy of the team's file. Only verified
    tests go anywhere, to the tests repo, with no folder or file name asked."""
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    source = {"repo": "w8org/design-docs", "path": "stps/sig-x/own-plan.md", "pull_request": "https://github.com/w8org/design-docs/pull/7"}
    push = lambda jid, **extra: client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,  # noqa: E731
                                            json={"github_token": TOKEN, **extra})

    # Nothing but the team's STP (and an STD): nothing to push, and it says why.
    _seed_canonical(env, "PUSH-13", phases={k: v for k, v in _PHASES.items() if k != "codegen"})
    (env / "PUSH-13" / "python-tests" / "test_qf_widget.py").unlink()
    (env / "PUSH-13" / "stp" / "PUSH-13_stp_source.yaml").write_text(yaml.safe_dump(source))
    r = push("PUSH-13", stp_folder="sig-x", stp_filename="copy.md")
    assert r.status_code == 409, r.text
    assert "the team's own (w8org/design-docs/stps/sig-x/own-plan.md)" in r.json()["detail"]
    assert captured_requests == []

    # With verified tests: one PR, to the tests repo, and no STP anywhere.
    _seed_canonical(env, "PUSH-14")
    (env / "PUSH-14" / "stp" / "PUSH-14_stp_source.yaml").write_text(yaml.safe_dump(source))
    r = push("PUSH-14")
    assert r.status_code == 200, r.text
    assert _trees_by_repo(captured_requests) == {"w8org/tests": ["tests/qualityflow/PUSH-14/test_qf_widget.py"]}
    assert r.json()["pr"]["target_repo"] == "w8org/tests"


def test_a_refused_stp_file_name_says_which_name(env, captured_requests, monkeypatch):
    _seed_canonical(env, "PUSH-15")
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post("/api/pipelines/PUSH-15/push-pr", headers=HDR,
                    json={"github_token": TOKEN, "stp_folder": "sig-x", "stp_filename": "stps/sig-x/my plan.md"})
    assert r.status_code == 400 and "'stps/sig-x/my plan.md'" in r.json()["detail"], r.text
    assert "no folder and no spaces" in r.json()["detail"] and captured_requests == []


def test_only_unverified_tests_to_push_is_refused(env, captured_requests, monkeypatch):
    jid = "PUSH-11"
    _seed_canonical(env, jid, phases={**_PHASES, "codegen": {"status": "completed", "verification": "failed"}})
    (env / jid / "stp" / f"{jid}_test_plan.md").unlink()
    (env / jid / "std" / f"{jid}_test_description.yaml").unlink()
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN})
    assert r.status_code == 409 and "did not pass collection" in r.json()["detail"], r.text
    assert captured_requests == []


def test_verified_tests_go_to_their_place_in_the_tests_repo(env, captured_requests, monkeypatch):
    """Codegen writes inside a checkout of the tests repo and records each
    file's target_path; the push uses it instead of tests/qualityflow/{ID}/."""
    jid = "PUSH-12"
    _seed_canonical(env, jid)
    (env / jid / "python-tests" / "summary.yaml").write_text(yaml.safe_dump(
        {"files": [{"name": "test_qf_widget.py", "target_path": "tests/widgets/test_qf_widget.py"}]}))
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR,
                    json={"github_token": TOKEN, "stp_folder": "sig-x"})
    assert r.status_code == 200, r.text
    assert _trees_by_repo(captured_requests)["w8org/tests"] == ["tests/widgets/test_qf_widget.py"]


def test_a_new_pr_is_described_in_its_repos_own_template(env, captured_requests, monkeypatch):
    """The STP PR follows the design-docs repo's pull request template. The
    tests repo keeps none here, so its PR says the same kind of thing under
    plain headings, and links the plan the tests implement."""
    jid = "PUSH-16"
    _seed_canonical(env, jid)
    (env / jid / "stp" / f"{jid}_test_plan.md").write_text(
        "## **Widget resize - Quality Engineering Plan**\n\n- **Enhancement(s):** https://example.com/veps/7\n")
    _seed_repos_yaml(ui.CONFIG, "example", primary="w8org/tests", design_docs="w8org/design-docs")
    monkeypatch.setattr(ui, "_GITHUB_TOKEN", "")
    template = "### STP Metadata\n\n**VEP issue**: <!-- a link -->\n\n### What this PR does\n<!-- summarize -->\n"
    monkeypatch.setattr(ui, "_github_get_file_content", lambda org, repo, path, token:
                        template if (repo, path) == ("design-docs", ".github/PULL_REQUEST_TEMPLATE.md") else None)
    r = client.post(f"/api/pipelines/{jid}/push-pr", headers=HDR, json={"github_token": TOKEN, "stp_folder": "sig-x"})
    assert r.status_code == 200, r.text
    bodies = {q.full_url.split("/repos/")[1].rsplit("/pulls", 1)[0]: json.loads(q.data)["body"]
              for q in captured_requests if q.full_url.endswith("/pulls") and q.data}
    docs, tests = bodies["w8org/design-docs"], bodies["w8org/tests"]
    assert docs.startswith("### STP Metadata\n\n**VEP issue**: https://example.com/veps/7\n\n### What this PR does\n\n"
                           f"Adds the Software Test Plan for **Widget resize** ([{jid}]("), docs
    assert "`stps/sig-x/widget-resize.md`" in docs and "Drafted with QualityFlow" in docs
    assert tests.startswith("## What this PR does\n\nAdds the generated tests for"), tests
    assert "None was run." in tests and "https://github.com/o/r/pull/1" in tests
