"""A PR QualityFlow opens is described in the shape its repo asks for: the
repo's own pull request template, filled with what the pushed document states.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QF_DEV", "1")  # ui.py refuses to import without a key otherwise
os.environ.setdefault("QF_OUTPUTS_DIR", str(ROOT / "outputs"))
os.environ.setdefault("QF_CONFIG_DIR", str(ROOT / "config"))
sys.path.insert(0, str(ROOT))
import qf_pr  # noqa: E402
import ui  # noqa: E402 — env must be set before import

DOCS_TEMPLATE = """### STP Metadata

**VEP issue**: <!-- For example, https://example.com/enhancements/pull/2 -->

### What this PR does
<!-- Please summarize the STP update here -->

### Special notes for your reviewer
"""

TESTS_TEMPLATE = """##### What this PR does / why we need it:

##### Which issue(s) this PR fixes:

##### Special notes for reviewer:

##### jira-ticket:
<!--  full-ticket-url needs to be provided. This would add a link to the pull request to the jira and close it when the pull request is merged
If the task is not tracked by a Jira ticket, just write "NONE".
-->
"""

FIELDS = [("Enhancement", r"vep|kep|enhancement|proposal|design", "https://example.com/veps/7")]

STP = """# Test plan

## **Online VM snapshots - Quality Engineering Plan**

### **Metadata & Tracking**

- **Enhancement(s):** [VEP 7](https://example.com/veps/7)
- **Feature Maturity:**
  <!-- - TP: 9.9 (an example in a comment is not the document) -->
  - DP: N/A
  - TP: 4.22
  - GA: 5.0
- **Owning SIG:** sig-storage

**Testing Goals**

- **[P0]** Verify a snapshot completes while the VM runs.
- **[P0]** Verify a restored snapshot matches the captured state.
- **[P1]** Verify the guest stays responsive under load.

### **III. Test Scenarios & Traceability**

- **[PROJ-1]** — As a VM owner, I want a snapshot of a running VM
  - *Test Scenario:* **TS-01**: [Tier 1] Verify the snapshot completes while the VM runs
    - *Priority:* P0
  - *Test Scenario:* **TS-02**: [Tier 2] Verify the guest stays responsive
    - *Priority:* P1 [TP]
- **[PROJ-2]** — As a VM owner, I want to restore a snapshot
  - *Test Scenario:* **TS-03**: [Tier 2] Verify the restored VM matches the captured state
    - *Priority:* P0
"""


def test_a_template_is_filled_where_it_asks_and_left_alone_elsewhere():
    body = qf_pr.pr_description(DOCS_TEMPLATE, "Adds the plan.", "Drafted with QualityFlow.", FIELDS)
    assert body == ("### STP Metadata\n\n**VEP issue**: https://example.com/veps/7\n\n"
                    "### What this PR does\n\nAdds the plan.\n\n"
                    "### Special notes for your reviewer\n\nDrafted with QualityFlow.\n")

    body = qf_pr.pr_description(TESTS_TEMPLATE, "Adds the tests.", "Review them as new code.")
    assert "##### What this PR does / why we need it:\n\nAdds the tests.\n" in body
    assert "##### Special notes for reviewer:\n\nReview them as new code.\n" in body
    # Left for the person: an issue this PR "fixes", and a ticket field that
    # closes the ticket on merge.
    assert "##### Which issue(s) this PR fixes:\n\n#####" in body
    assert body.rstrip().endswith('just write "NONE".\n-->')


def test_without_a_template_the_same_content_gets_plain_headings():
    for template in (None, "", "Thanks for contributing!\n"):
        body = qf_pr.pr_description(template, "Adds the plan.", "Drafted with QualityFlow.", FIELDS)
        assert "## What this PR does\n\n**Enhancement:** https://example.com/veps/7\n\nAdds the plan.\n" in body
        assert body.endswith("## Notes for the reviewer\n\nDrafted with QualityFlow.\n")
    assert qf_pr.pr_description("Thanks for contributing!\n", "x").startswith("Thanks for contributing!\n\n## What")
    # A field with no value never empties or invents a line.
    blank = qf_pr.pr_description(DOCS_TEMPLATE, "Adds the plan.", fields=[("Enhancement", "vep", "")])
    assert "**VEP issue**: <!-- For example" in blank and "Enhancement" not in blank


def test_an_stp_pr_is_described_by_what_the_stp_counts():
    what, fields = ui._stp_pr_text("PROJ-1", "https://jira.example.com", STP, "stps/sig-storage/online-vm-snapshots.md")
    assert what == (
        "Adds the Software Test Plan for **Online VM snapshots** "
        "([PROJ-1](https://jira.example.com/browse/PROJ-1)): `stps/sig-storage/online-vm-snapshots.md`.\n\n"
        "- Feature maturity: TP 4.22, GA 5.0\n"
        "- 3 testing goals (2 P0, 1 P1)\n"
        "- 3 test scenarios (1 Tier 1, 2 Tier 2), traced to PROJ-1, PROJ-2")
    assert fields[0][2] == "[VEP 7](https://example.com/veps/7)"
    # A plan that states none of it is still described, by its ticket and path.
    what, fields = ui._stp_pr_text("PROJ-1", "", "# plan\n- **Enhancement(s):** [Links to enhancement(s)]\n", "stps/x/PROJ-1.md")
    assert what == "Adds the Software Test Plan for PROJ-1: `stps/x/PROJ-1.md`." and fields[0][2] == ""


def test_a_tests_pr_says_they_were_collected_and_never_run():
    files = [{"path": "tests/storage/test_qf_snapshot.py"}]
    what = ui._files_pr_text("PROJ-1", "https://jira.example.com", files, True, plan_url="https://github.com/o/r/pull/1")
    assert "- `tests/storage/test_qf_snapshot.py`" in what and "https://github.com/o/r/pull/1" in what
    assert what.endswith("None was run.")
    assert "run" not in ui._files_pr_text("PROJ-1", "", files, False)
