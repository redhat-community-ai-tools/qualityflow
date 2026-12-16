#!/usr/bin/env python3
"""Pilot display fixes. The STP parser behind /api/pipelines/{id}/traceability reads the template's
Section III: "- **[KEY]** — story" groups and "*Test Scenario:*" lines, with the
label before or after the id. Before this it read only a "**TS-01: title**"
heading no template writes, so every STP showed 0 requirements."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QF_DEV", "1")
os.environ.setdefault("QF_OUTPUTS_DIR", tempfile.mkdtemp())
os.environ.setdefault("QF_CONFIG_DIR", str(ROOT / "config"))
sys.path.insert(0, str(ROOT))
import ui  # noqa: E402 — env must be set before import

STP = """### **III. Test Scenarios & Traceability**

- **[ABC-1]** — As an admin, I want X
  - *Test Scenario:* **TS-01**: [Tier 1] Verify X happens
  - *Test Scenario:* [Tier 2] **TS-02:** Verify X again
  - *Priority:* P0

- **[ABC-1]** -- As an admin, I want Y
  - *Test Scenario:* **TS-03**: Verify Y [Tier 1]
"""


def test_template_section_iii_is_parsed():
    reqs, ts = ui._parse_stp_requirements(STP, "ABC-1")
    assert reqs == ["ABC-1"]
    assert ts["TS-01"] == {"requirements": ["ABC-1"], "title": "Verify X happens", "labels": ["Tier 1"]}
    assert ts["TS-02"]["labels"] == ["Tier 2"] and ts["TS-02"]["title"] == "Verify X again"
    assert ts["TS-03"]["labels"] == ["Tier 1"] and ts["TS-03"]["title"] == "Verify Y"


def test_stp_only_ticket_lists_its_planned_scenarios(tmp_path, monkeypatch):
    stp = tmp_path / "ABC-1_test_plan.md"
    stp.write_text(STP)
    missing = tmp_path / "none"
    monkeypatch.setattr(ui, "_artifact_path", lambda j, kind: stp if kind == "stp" else missing)
    monkeypatch.setattr(ui, "_match_tests_to_scenarios", lambda j: {})
    body = ui.pipeline_traceability("ABC-1")
    assert body["summary"]["requirements_total"] == 1
    assert body["summary"]["scenarios_total"] == 3
    assert {s["link"] for s in body["requirements"][0]["scenarios"]} == {"stp"}
    assert body["summary"]["coverage_status"] == {}


def test_review_step_a_document_finished_without_is_skipped():
    # stp completed with no stp_review entry (review off, or an older run):
    # it will never run, so the card must not say "pending: STP Review".
    # std not started yet: its review is genuinely still ahead.
    phases = ui._summarize_phases({"phases": {"stp": {"status": "completed"},
                                              "std": {"status": "not_started"}}}, "ABC-1")
    assert phases["stp_review"]["status"] == "skipped"
    assert phases["stp_refine"]["status"] == "skipped"
    assert phases["std_review"]["status"] == "pending"


def test_opening_a_ticket_hides_the_section_screens():
    """Opened from Runs (or Command Center, Traceability...), that screen stayed drawn
    under the ticket, and a scrolled page showed it instead of the new ticket."""
    src = (ROOT / "ui" / "index.html").read_text()
    detail = src[src.index("async function showPipelineDetail("):]
    detail = detail[:detail.index("showLoadingSkeleton();")]
    assert "hideSectionViews();" in detail and "scrollTop = 0" in detail
    helper = src[src.index("function hideSectionViews()"):][:300]
    assert all(v in helper for v in ("commandCenterView", "runsView", "traceabilityView",
                                     "agenticView", "coverageView"))


def test_reset_toast_counts_the_files_the_server_lists():
    """The reset answer lists the archived files under files_cleared; the toast read a
    field the server never sends and always said 0 files."""
    src = (ROOT / "ui" / "index.html").read_text()
    toast = src[src.index("/reset/' + encodeURIComponent(fromPhase)"):][:400]
    assert "(result.files_cleared || []).length" in toast and "result.archived" not in toast
    assert '"files_cleared": cleared' in (ROOT / "ui.py").read_text()


def test_test_with_a_multiline_signature_is_traced():
    # Generated tests wrap long fixture lists; the [TS-...] tag sits in the
    # docstring after the closing ") -> None:", not on the line after def.
    src = (
        "def test_one(\n"
        "    vm: VM, prom: Prometheus  # (fixtures)\n"
        ") -> None:\n"
        '    """Verify one [TS-X-001]."""\n'
        "\n"
        "def test_two(vm):\n"
        '    """Verify two [TS-X-002]."""\n'
        "\n"
        "def test_three(): pass\n"
        "def test_four():\n"
        '    """No tag."""\n'
    )
    found: dict = {}
    ui._scan_python_test_file(src, "test_qf_x.py", found)
    assert sorted(found) == ["TS-X-001", "TS-X-002"]
    assert found["TS-X-001"][0]["function"] == "test_one"


def test_the_card_says_what_a_person_still_owes_after_a_persona_review(tmp_path, monkeypatch):
    """With reviewer personas, a verdict can be APPROVED while a named person
    still owes a decision or a sign-off, or while a persona did not run. Those
    are not in the verdict, so the card must say them next to it."""
    review = tmp_path / "ABC-1_stp_review.md"
    review.write_text("""# STP Review Report: ABC-1
## Verdict: APPROVED
## Findings by Dimension
## Persona Reviews

| Persona | Status | Critical | Major | Minor | Waiting on a person |
|:--|:--|--:|--:|--:|--:|
| requirements | Ran | 0 | 0 | 0 | 0 |
| product-manager | Ran | 0 | 0 | 0 | 3 |
| developer | Not run: its file could not be fetched | – | – | – | – |
| qe-lead | Ran, input missing: the feature request | 0 | 0 | 0 | 0 |

### Persona: product-manager

| Severity | Location | Evidence | Fix | Owner | Count |
|---|---|---|---|---|---|
| HIGH | II.1 | a row of the persona's own table, never counted here | x | y | 7 |

## Recommendations
""")
    monkeypatch.setattr(ui, "_artifact_path", lambda j, kind: review if kind == "stp_review" else tmp_path / "none")
    state = {"phases": {"stp": {"status": "awaiting_approval", "verdict": "APPROVED"},
                        "std": {"status": "awaiting_approval", "verdict": "APPROVED"}}}
    phases = ui._summarize_phases(state, "ABC-1")
    assert phases["stp"]["personas"] == {"waiting_on_a_person": 3, "not_run": 1, "input_missing": 1}
    assert "personas" not in phases["std"]  # no such review report
    # The ticket page draws the card from /api/pipelines/{id}, not from the list: it carries it too.
    state_dir = tmp_path / "outputs" / "ABC-1" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "pipeline_state.yaml").write_text(
        "jira_id: ABC-1\nproject_id: example\nphases:\n  stp: {status: awaiting_approval, verdict: APPROVED}\n")
    monkeypatch.setattr(ui, "OUTPUTS", tmp_path / "outputs")
    assert ui.get_pipeline("ABC-1")["phases"]["stp"]["personas"] == {"waiting_on_a_person": 3, "not_run": 1, "input_missing": 1}
    # An edited document's review is out of date, and so is what it left open.
    state["phases"]["stp"]["review_stale"] = True
    assert "personas" not in ui._summarize_phases(state, "ABC-1")["stp"]
    # A report with no persona section says nothing, as before personas existed.
    review.write_text("# STP Review Report: ABC-1\n## Verdict: APPROVED\n")
    state["phases"]["stp"]["review_stale"] = False
    assert "personas" not in ui._summarize_phases(state, "ABC-1")["stp"]
    src = (ROOT / "ui" / "index.html").read_text()
    assert "phase.personas" in src and " waiting on a person</span>" in src and " not run</span>" in src
    assert " missing an input</span>" in src  # a persona that stopped for a missing input reviewed nothing
