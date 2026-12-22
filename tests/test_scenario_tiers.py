"""The tier of each scenario, and why, is a file beside the STP that names none."""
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

STP = """## III. Test Scenarios
- **[ABC-1]** — As an admin, I want X
  - *Test Scenario:* **TS-01**: Verify X happens
    - *Priority:* P0
"""
TIERS = """scenarios:
  - id: TS-01
    tier: Tier 2
    why: Two features | together <script>alert(1)</script>
    std_notes: [compare checksums]
"""


def test_the_dashboard_shows_each_tier_with_its_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "OUTPUTS", tmp_path)
    d = tmp_path / "ABC-1" / "stp"
    d.mkdir(parents=True)
    (d / "ABC-1_test_plan.md").write_text(STP)
    f = d / "ABC-1_scenario_tiers.yaml"
    f.write_text(TIERS)
    assert "scenario_tiers" in [a["type"] for a in ui._list_artifacts("ABC-1")]
    assert "scenario_tiers" in (ROOT / "ui" / "index.html").read_text()

    html = ui.get_artifact("ABC-1", "scenario_tiers")["html"]
    for text in ("Verify X happens", "Tier 2", "Two features | together", "compare checksums"):
        assert text in html
    assert "<script" not in html

    scenario = ui.pipeline_traceability("ABC-1")["requirements"][0]["scenarios"][0]
    assert scenario["test_type"] == "Tier 2"

    f.write_text("scenarios: nonsense\n")  # malformed: the raw file, never a 500
    assert ui.get_artifact("ABC-1", "scenario_tiers")["html"] is None
    assert ui.pipeline_traceability("ABC-1")["requirements"][0]["scenarios"][0]["test_type"] is None
