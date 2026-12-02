#!/usr/bin/env python3
"""The dashboard keeps its own secrets inside its process (#213).

A run's agent has a shell under the dashboard's user. Before this, the team
key, the login secrets and the rest were in the environment of the dashboard
and of everything it started, so `cat /proc/<pid>/environ` handed them over.

Each check runs in a fresh interpreter: sealing changes the process itself
(its environment, and on Linux whether others may read it), which must not
leak into the rest of the suite.
"""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRETS = {"QUALITYFLOW_API_KEY": "team-secret-value", "QF_PROXY_SECRET": "login-secret-value",
           "SESSION_SECRET": "session-secret-value", "SLACK_WEBHOOK_URL": "https://hooks.example.com/secret-value"}


def sealed(tmp_path, body):
    """Run `body` in a dashboard process that has started up (secrets sealed)."""
    env = {k: v for k, v in os.environ.items() if k != "QF_DEV"}
    env.update(SECRETS, QF_OUTPUTS_DIR=str(tmp_path), QF_CONFIG_DIR=str(tmp_path), PYTHONPATH=str(ROOT))
    code = "import os, subprocess, sys\nimport ui\nui._seal_server_secrets()\n" + textwrap.dedent(body)
    return subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def test_the_dashboard_still_knows_its_secrets_but_its_environment_does_not(tmp_path):
    r = sealed(tmp_path, """
        assert ui._API_KEY == "team-secret-value" and ui._PROXY_SECRET == "login-secret-value"
        assert ui._SESSION_SECRET == "session-secret-value" and ui._SLACK_WEBHOOK.endswith("secret-value")
        left = [k for k in os.environ if k in %r]
        assert not left, left
    """ % (sorted(SECRETS),))
    assert r.returncode == 0, r.stderr[-800:]


def test_nothing_the_dashboard_starts_inherits_them(tmp_path):
    r = sealed(tmp_path, """
        print(subprocess.run([sys.executable, "-c", "import os; print(sorted(os.environ.items()))"],
                             capture_output=True, text=True, check=True).stdout)
    """)
    assert r.returncode == 0, r.stderr[-800:]
    assert "secret-value" not in r.stdout and "PATH" in r.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0,
                    reason="/proc is Linux, and root may read any process")
def test_another_process_of_the_same_user_cannot_read_the_dashboards_environment(tmp_path):
    r = sealed(tmp_path, """
        peek = "import sys; sys.stdout.write(open('/proc/%d/environ').read())" % os.getpid()
        child = subprocess.run([sys.executable, "-c", peek], capture_output=True, text=True)
        print("child exit", child.returncode, "PermissionError" in child.stderr, "secret-value" in child.stdout)
    """)
    assert r.returncode == 0, r.stderr[-800:]
    assert r.stdout.strip() == "child exit 1 True False", r.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0,
                    reason="/proc is Linux, and root may read any process")
def test_without_sealing_it_could(tmp_path):
    """The control: this is the read that sealing closes."""
    env = dict(os.environ, **SECRETS)
    peek = "import sys; sys.stdout.write(open('/proc/%d/environ').read())"
    code = ("import os, subprocess, sys\n"
            f"print(subprocess.run([sys.executable, '-c', {peek!r} % os.getpid()], capture_output=True, text=True).stdout)")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert "team-secret-value" in r.stdout
