"""A migrated case's stub follows the repo's STD form, not its source's layout.

A team rejected Polarion stubs that kept Polarion's own text: "Done" as every
expected result, links to a document, YAML manifests flattened into one step,
and the source's bracketed title. validate_std.py's stubs.pse_form catches those.

Run: uv run --python 3.11 --with pytest --with-pyyaml python -m pytest tests/test_migrated_stub_form.py
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("validate_std", ROOT / "skills/std-reviewer/validate_std.py")
vs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vs)

PASTED = """Jira: https://jira.example.com/browse/PROJ-1
Polarion: PROJ-2

Test that [Storage][Feature] Set up and validate a cluster.

Preconditions:
    - The resources named by the source steps are available

Steps:
    1. Create a PVC as follows:; apiVersion: v1; kind: PersistentVolumeClaim; metadata:; name: pvc-1
    2. Run on the guest:; sg_persist -i -k /dev/sda; a; b; c; d; e; f
    3. Validate the cluster

Expected:
    - Done
    - Done; See: https://docs.example.com/doc#bookmark
    - (step 3) Passed
    - See https://docs.example.com/validate
"""

WRITTEN = """Jira: https://jira.example.com/browse/PROJ-1
Polarion: PROJ-2

Test that a cluster set up on a shared LUN passes its validation.

Preconditions:
    - PVC in Block mode, ReadWriteOnce, 1Gi, bound to the local PV
    - Running VM with the PVC attached as a SCSI LUN with reservation enabled

Steps:
    1. Register a reservation key on the LUN from the guest with sg_persist
    2. Run the cluster validation

Expected:
    - (step 1) sg_persist lists the registered key
    - Every test of the cluster validation report passed
"""


def test_a_source_pasted_as_is_is_refused():
    problems = vs.pse_form_problems(PASTED)
    assert any("bracketed tags" in p for p in problems)
    assert sum("checkbox" in p for p in problems) == 3  # Done, Done; See: <link>, (step 3) Passed
    assert sum("is a link" in p for p in problems) == 1
    assert sum("flattened manifest" in p for p in problems) == 2  # a manifest, a transcript


def test_a_reworded_source_is_refused_too():
    reworded = PASTED.replace("Test that [Storage][Feature] Set up and validate a cluster.",
                              "Test that  Set up and validate a cluster.")
    reworded = reworded.replace("    3. Validate the cluster",
                                "    3. Perform Test Case PROJ-3 - set up the cluster\n"
                                "    4. sg_persist -i -k /dev/sda. LIO-ORG disk1 4.0. Peripheral device type: disk. "
                                + "PR generation=0x0, there are NO registered reservation keys. " * 5)
    problems = vs.pse_form_problems(reworded)
    assert any("source's title" in p for p in problems)
    assert any("runs another case" in p for p in problems)
    assert sum("flattened manifest" in p for p in problems) == 3  # the long transcript too


def test_a_case_in_the_repos_form_passes():
    assert vs.pse_form_problems(WRITTEN) == []
    assert vs.pse_form_problems("[NEGATIVE] Test that a full disk refuses a write.\n") == []
    assert vs.pse_form_problems("Test that Windows Server failover clustering keeps the disk.\n") == []
