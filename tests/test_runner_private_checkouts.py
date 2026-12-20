#!/usr/bin/env python3
"""Issue 213: a run container mounts the shared checkouts read-only, so a run
cannot leave code there (a conftest.py) that a later run executes with that
person's credentials. /generate-tests writes into the tests repo's checkout and
collects there, so such a run gets a private, writable copy instead.

Run: uv run --python 3.11 --with pytest --with-requirements requirements.txt \\
     python -m pytest tests/test_runner_private_checkouts.py
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline_runner  # noqa: E402
from config.repository_overlay import tests_checkout_vars as checkout_vars  # noqa: E402

needs_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                       reason="root writes a read-only directory anyway")


def read_only(path):
    for d, _, files in os.walk(path, topdown=False):
        for p in [os.path.join(d, f) for f in files] + [d]:
            os.chmod(p, 0o555 if os.path.isdir(p) else 0o444)


def writable_again(path):
    for d, _, files in os.walk(path):
        os.chmod(d, 0o755)
        for f in files:
            os.chmod(os.path.join(d, f), 0o644)


@pytest.fixture
def checkout(tmp_path):
    """A tests repo checkout as a run container sees it: read-only, with a
    virtualenv and caches a run may have left there before."""
    src = tmp_path / "tests-repo"
    (src / "tests" / "storage").mkdir(parents=True)
    (src / "tests" / "conftest.py").write_text("import pytest\n")
    (src / "tests" / "storage" / "test_a.py").write_text("def test_a():\n    pass\n")
    (src / ".venv" / "bin").mkdir(parents=True)
    (src / ".venv" / "bin" / "python").write_text("planted\n")
    (src / "tests" / "__pycache__").mkdir()
    (src / "uv.lock").write_text("")
    read_only(src)
    yield src
    writable_again(src)


@needs_permissions
def test_a_read_only_checkout_gets_its_own_writable_copy(tmp_path, checkout):
    other = tmp_path / "product"
    other.mkdir()
    read_only(other)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    env = {"SOURCE_REPO_PATH": str(checkout), "KUBEVIRT_REPO_PATH": str(other)}

    got = pipeline_runner._private_checkouts(run_dir, env, ["SOURCE_REPO_PATH", "TIER2_REPO_PATH"])

    assert list(got) == ["SOURCE_REPO_PATH"]  # only the tests repo; a product checkout is only read
    copy = Path(got["SOURCE_REPO_PATH"])
    assert copy.is_relative_to(run_dir) and (copy / "tests" / "storage" / "test_a.py").is_file()
    (copy / "tests" / "storage" / "test_qf_new.py").write_text("x\n")  # the run writes its tests
    (copy / "tests" / "conftest.py").write_text("changed\n")
    assert (checkout / "tests" / "conftest.py").read_text() == "import pytest\n"
    assert not (checkout / "tests" / "storage" / "test_qf_new.py").exists()
    # No environment a run may have planted: collection builds its own.
    assert not (copy / ".venv").exists() and not (copy / "tests" / "__pycache__").exists()
    writable_again(other)


def test_a_checkout_the_run_can_write_is_used_in_place(tmp_path):
    src = tmp_path / "tests-repo"
    src.mkdir()
    assert pipeline_runner._private_checkouts(tmp_path, {"SOURCE_REPO_PATH": str(src)}, ["SOURCE_REPO_PATH"]) == {}
    assert pipeline_runner._private_checkouts(tmp_path, {}, ["SOURCE_REPO_PATH"]) == {}  # none set


def test_the_tests_checkouts_come_from_the_projects_repositories(tmp_path):
    (tmp_path / "config" / "projects" / "p").mkdir(parents=True)
    (tmp_path / "config" / "routing.yaml").write_text(yaml.safe_dump(
        {"routes": [{"project": "p", "jira_prefixes": ["PROJ"]}], "default_project": None}))
    (tmp_path / "config" / "projects" / "p" / "repositories.yaml").write_text(yaml.safe_dump({
        "primary_repo": {"local_path_env": "TESTS_REPO_PATH"},
        "tier2_repo": {"local_path_env": "GO_TESTS_REPO_PATH"},
        "additional_repos": [{"local_path_env": "KUBEVIRT_REPO_PATH"}]}))
    assert checkout_vars(tmp_path, "PROJ-1") == ["TESTS_REPO_PATH", "GO_TESTS_REPO_PATH"]
    assert checkout_vars(tmp_path, "OTHER-1") == ["SOURCE_REPO_PATH"]  # unrouted: auto-discovery's


@needs_permissions
def test_a_codegen_run_writes_into_its_copy(tmp_path, checkout, monkeypatch):
    seen = []

    def fake_run(argv, **kwargs):
        copy = Path(kwargs["env"]["SOURCE_REPO_PATH"])
        seen.append((copy, (copy / "tests" / "conftest.py").is_file(), os.access(copy, os.W_OK)))
        return subprocess.CompletedProcess(argv, 0, stdout='{"type":"result","result":"ok"}\n', stderr="")

    monkeypatch.setattr(pipeline_runner.subprocess, "run", fake_run)
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("SOURCE_REPO_PATH", str(checkout))  # MYPROJ routes to the example project

    pipeline_runner.run_phase("", "MYPROJ-1", "codegen", runtime="claude")
    copy, has_files, writable = seen[0]
    assert copy != checkout and has_files and writable
    assert not copy.exists()  # gone with the run

    seen.clear()
    pipeline_runner.run_phase("", "MYPROJ-1", "std", runtime="claude")  # only codegen writes a checkout
    assert seen[0][0] == checkout
