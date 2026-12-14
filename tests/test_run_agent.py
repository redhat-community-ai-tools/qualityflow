"""Run containers: the dispatcher the dashboard calls, and the agent a run
container runs. The agent here is the real HTTP server on a free port; only
pipeline_runner.run_phase, which would start a CLI, is a stand-in.

Run:
  uv run --python 3.11 --with pytest --with-requirements requirements.txt \\
      python -m pytest tests/test_run_agent.py -q
"""
import json
import os
import signal
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline_runner  # noqa: E402
import run_agent  # noqa: E402

TOKEN = "t" * 32


@pytest.fixture
def agent(monkeypatch):
    """A run agent on a free port, and the dashboard side pointed at it."""
    monkeypatch.setattr(run_agent, "_TOKEN", TOKEN)
    monkeypatch.setattr(run_agent, "_in_use", {})
    monkeypatch.setattr(run_agent, "_CLAIM_WAIT", 0)
    monkeypatch.delenv("QF_RUN_SCRATCH_DIRS", raising=False)
    for var in run_agent._AMBIENT_VARS:  # never the developer's own tokens: not sent, not in a failure's output
        monkeypatch.delenv(var, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), run_agent._Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("QF_RUN_AGENTS", str(server.server_address[1]))
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _post(url, body, token=TOKEN):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-QF-Run-Token": token} if token else {})
    try:
        with run_agent._open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_without_run_containers_a_run_stays_in_this_process(monkeypatch):
    monkeypatch.delenv("QF_RUN_AGENTS", raising=False)
    seen = []
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: seen.append((a, k)) or {"output": "local"})
    assert run_agent.dispatch_phase("m", "PROJ-1", "stp", creds=None) == {"output": "local"}
    assert seen == [(("m", "PROJ-1", "stp"), {"creds": None})]
    assert run_agent.agents() == []


def test_a_run_in_its_container_gives_the_same_result_and_the_same_errors(agent, monkeypatch):
    seen = {}

    def run_phase(model, jira_id, phase, **kwargs):
        seen.update(kwargs, model=model, jira_id=jira_id, phase=phase)
        return {"output": "done", "verdict": "APPROVED", "usage": {"cost_usd": 0.5}}

    monkeypatch.setattr(pipeline_runner, "run_phase", run_phase)
    creds = {"jira_token": "j", "github_token": "g"}
    out = run_agent.dispatch_phase("m", "PROJ-1", "stp", creds=creds, runtime="codex", isolate=True, generate=True)
    assert out == {"output": "done", "verdict": "APPROVED", "usage": {"cost_usd": 0.5}}
    assert seen == {"model": "m", "jira_id": "PROJ-1", "phase": "stp", "creds": creds,
                    "runtime": "codex", "isolate": True, "generate": True}
    assert run_agent._in_use == {}  # the container is free again

    def fail(exc):
        def run_phase(*_a, **_k):
            raise exc
        monkeypatch.setattr(pipeline_runner, "run_phase", run_phase)

    fail(ValueError("Jira credentials required for a dashboard run"))
    with pytest.raises(ValueError, match="Jira credentials required"):
        run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)
    fail(RuntimeError("/stp-builder PROJ-1 failed (exit 1): boom"))
    with pytest.raises(RuntimeError, match=r"failed \(exit 1\): boom"):
        run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)
    fail(KeyError("usage"))
    with pytest.raises(RuntimeError, match="KeyError: 'usage'"):
        run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)
    assert run_agent._in_use == {}


def test_only_the_dashboard_can_start_a_run(agent, monkeypatch):
    """A run in one container can reach every other container's port on
    localhost. Without the token it starts nothing and learns nothing."""
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: pytest.fail("a run started"))
    body = {"model": "m", "jira_id": "PROJ-1", "phase": "stp"}
    assert _post(agent + "/run", body, token="")[0] == 401
    assert _post(agent + "/run", body, token="x" * 32)[0] == 401
    with pytest.raises(urllib.error.HTTPError) as e:
        run_agent._open(agent + "/live-usage?jira_id=PROJ-1&phase=stp", timeout=5)
    assert e.value.code == 401
    with run_agent._open(agent + "/healthz", timeout=5) as resp:  # says only whether it is busy
        assert json.loads(resp.read()) == {"ok": True, "busy": False}
    # With the token, a request is still checked before anything runs.
    assert _post(agent + "/run", {"jira_id": "../../etc", "phase": "stp"})[0] == 400
    # A dashboard with no token refuses before it calls anyone.
    monkeypatch.setattr(run_agent, "_TOKEN", "")
    with pytest.raises(RuntimeError, match="QF_RUN_AGENT_TOKEN is not"):
        run_agent.dispatch_phase("m", "PROJ-1", "stp")


def test_a_container_takes_one_run_at_a_time_and_reports_its_live_usage(agent, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def run_phase(*_a, **_k):
        started.set()
        assert release.wait(10)
        return {"output": "first"}

    monkeypatch.setattr(pipeline_runner, "run_phase", run_phase)
    monkeypatch.setattr(pipeline_runner, "live_usage", lambda jira_id, phase, stream: {"tokens": 7, "run": f"{jira_id}/{phase}"})
    results = []
    first = threading.Thread(target=lambda: results.append(run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)))
    first.start()
    try:
        assert started.wait(10)
        assert _post(agent + "/run", {"model": "m", "jira_id": "PROJ-2", "phase": "stp"})[0] == 409
        with pytest.raises(RuntimeError, match="No run container is free"):
            run_agent.dispatch_phase("m", "PROJ-2", "stp", isolate=True)
        # The running totals of a Codex run sit in its container: asked there.
        assert run_agent.live_usage("PROJ-1", "stp", "") == {"tokens": 7, "run": "PROJ-1/stp"}
    finally:
        release.set()
        first.join(10)
    assert results == [{"output": "first"}]
    # No run of this ticket in a container: computed here, from the stream.
    assert run_agent.live_usage("PROJ-9", "stp", "") == {"tokens": 7, "run": "PROJ-9/stp"}


def test_nothing_of_a_run_is_left_for_the_next(agent, monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    (scratch / "home" / ".config" / "gh").mkdir(parents=True)
    (scratch / "home" / ".config" / "gh" / "hosts.yml").write_text("oauth_token: left-behind\n")
    (scratch / "token.txt").write_text("left-behind\n")
    (scratch / "repos").mkdir()  # a shared volume mounted inside the scratch directory
    (scratch / "repos" / "keep.txt").write_text("another run's checkout\n")
    monkeypatch.setenv("QF_RUN_SCRATCH_DIRS", f"{scratch}:{tmp_path / 'missing'}")
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(scratch / "repos"))
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("outside a container nothing is killed"))
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: {"output": "ok"})
    assert run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True) == {"output": "ok"}
    assert sorted(p.name for p in scratch.iterdir()) == ["repos"]
    assert (scratch / "repos" / "keep.txt").exists()

    # In a run container the agent is PID 1 and /proc lists that container only:
    # whatever the run left running is killed.
    killed = []
    monkeypatch.setattr(os, "getpid", lambda: 1)
    monkeypatch.setattr(os, "listdir", lambda p: ["1", "4242", "4243", "self", "cpuinfo"] if p == "/proc" else [])
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(os, "waitpid", lambda *a: (_ for _ in ()).throw(ChildProcessError()))
    run_agent._clean_up()
    assert killed == [(4242, signal.SIGKILL), (4243, signal.SIGKILL)]


def test_the_token_never_reaches_a_run_and_the_pods_identity_only_when_lent(agent, monkeypatch):
    monkeypatch.setenv("QF_RUN_AGENT_TOKEN", TOKEN)
    assert "QF_RUN_AGENT_TOKEN" not in pipeline_runner._env_for({}, isolate=True)

    # A single-user install lets its runs use the pod's own Jira/GitHub
    # identity. The dashboard sends it with the run; a multi-user one never does.
    sent = []
    monkeypatch.setattr(run_agent, "_call", lambda a, path, body=None, timeout=0:
                        sent.append(body) or ({"busy": False} if path == "/healthz" else {"result": {}}))
    monkeypatch.setenv("JIRA_API_TOKEN", "pod-jira")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/a/path/in/another/container")
    run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=False)
    assert sorted(sent[-1]["ambient"]) == ["JIRA_API_TOKEN"] and sent[-1]["ambient"]["JIRA_API_TOKEN"] == "pod-jira"
    run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)
    assert "ambient" not in sent[-1]
    # Where the checkouts are is not an identity: every run is told.
    monkeypatch.setattr(run_agent, "repo_env", lambda: {"TESTS_REPO_PATH": "/repos/tests"})
    run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True)
    assert sent[-1]["repos"] == {"TESTS_REPO_PATH": "/repos/tests"}
    monkeypatch.undo()


def test_the_agent_uses_a_lent_identity_and_the_checkout_paths_for_that_run_only(agent, monkeypatch, tmp_path):
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    monkeypatch.setattr(run_agent, "_OWN_ENV", frozenset({"PATH", "HOME"}))
    path_before = os.environ["PATH"]
    during = {}
    names = ("JIRA_API_TOKEN", "LD_PRELOAD_X", "TESTS_REPO_PATH", "GONE_REPO_PATH", "PATH", "bad-name")
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: during.update(
        {n: os.environ.get(n) for n in names}) or {"output": "ok"})
    status, _ = _post(agent + "/run", {
        "model": "m", "jira_id": "PROJ-1", "phase": "stp",
        "ambient": {"JIRA_API_TOKEN": "pod-jira", "LD_PRELOAD_X": "evil"},
        "repos": {"TESTS_REPO_PATH": str(tmp_path), "GONE_REPO_PATH": str(tmp_path / "missing"),
                  "PATH": str(tmp_path), "bad-name": str(tmp_path)}})
    assert status == 200
    assert during == {"JIRA_API_TOKEN": "pod-jira", "LD_PRELOAD_X": None,       # only identity variables
                      "TESTS_REPO_PATH": str(tmp_path), "GONE_REPO_PATH": None,  # only directories that exist
                      "PATH": path_before, "bad-name": None}                    # never the container's own
    assert "JIRA_API_TOKEN" not in os.environ and "TESTS_REPO_PATH" not in os.environ


def test_the_chart_gives_a_run_container_nothing_of_the_dashboards():
    """Rendered with helm, so it runs where helm is installed."""
    import shutil
    import subprocess

    import yaml
    if not shutil.which("helm"):
        pytest.skip("helm is not installed")
    chart = str(ROOT / "deploy" / "helm" / "qualityflow-dashboard")

    def render(*sets):
        out = subprocess.run(["helm", "template", "qf", chart, "--set", "runner.enabled=true",
                              "--set", "auth.apiKey=k", *sets], capture_output=True, text=True, check=True).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        pod = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["spec"]
        config = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
        return pod, config, {c["name"]: c for c in pod["containers"]}

    pod, config, containers = render()
    assert "automountServiceAccountToken" not in pod and "QF_RUN_AGENTS" not in config
    assert not [n for n in containers if n.startswith("run-")]

    pod, config, containers = render("--set", "runner.containers.count=2", "--set", "auth.openshiftLogin.enabled=true")
    assert pod["automountServiceAccountToken"] is False
    assert config["QF_RUN_AGENTS"] == "8441,8442" and config["QF_REPOS_DIR"] == "/repos"
    for name, port in (("run-1", "8441"), ("run-2", "8442")):
        run = containers[name]
        assert run["command"] == ["python", "run_agent.py", "--port", port]
        assert run["securityContext"]["readOnlyRootFilesystem"] is True
        assert [list(e) for e in run["envFrom"]] == [["configMapRef"]]  # never the dashboard's Secret
        secrets = [e["name"] for e in run["env"] if "valueFrom" in e]
        assert secrets == ["QF_RUN_AGENT_TOKEN"]
        mounts = {m["name"]: m for m in run["volumeMounts"]}
        assert sorted(mounts) == ["config", "outputs", "repos", f"{name}-tmp"]
        assert mounts["config"]["readOnly"] is True and mounts[f"{name}-tmp"]["mountPath"] == "/tmp"
    for name in ("qualityflow-dashboard", "oauth-proxy"):  # the two that use the token still get it
        assert "sa-token" in [m["name"] for m in containers[name]["volumeMounts"]]
    assert "repos" in [m["name"] for m in containers["qualityflow-dashboard"]["volumeMounts"]]
