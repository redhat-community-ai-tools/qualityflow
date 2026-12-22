"""What's new: CHANGELOG.md parses, newest first, and ships in the image."""
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QF_DEV", "1")
os.environ.setdefault("QF_OUTPUTS_DIR", str(ROOT / "outputs"))
os.environ.setdefault("QF_CONFIG_DIR", str(ROOT / "config"))
sys.path.insert(0, str(ROOT))
import ui  # noqa: E402 — env must be set before import


def test_every_entry_is_served_newest_first(monkeypatch, tmp_path):
    entries = ui.changelog()["entries"]
    headings = re.findall(r"^## .*$", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert ["## " + e["id"] for e in entries] == headings  # a mistyped heading would drop its entry
    assert [e["date"] for e in entries] == sorted((e["date"] for e in entries), reverse=True)
    assert len({e["id"] for e in entries}) == len(entries) and all("<li>" in e["html"] for e in entries)
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    assert ui.changelog() == {"entries": []}  # an image without the file still loads the page


def test_the_image_ships_it():
    assert "!CHANGELOG.md" in (ROOT / ".containerignore").read_text().splitlines()
    assert "CHANGELOG.md" in (ROOT / "Containerfile").read_text()
