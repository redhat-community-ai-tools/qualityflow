"""Run containers: the dispatcher the dashboard calls, and the agent a run
container runs. The agent here is the real HTTP server on a free port; only
pipeline_runner.run_phase, which would start a CLI, is a stand-in.

Run:
  uv run --python 3.11 --with pytest --with-requirements requirements.txt \\
      python -m pytest tests/test_run_agent.py -q
"""
import hashlib
import http.client
import json
import os
import shutil
import signal
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline_runner  # noqa: E402
import run_agent  # noqa: E402

TOKEN = "t" * 32


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def agent(monkeypatch):
    """A run agent on a free port, and the dashboard side pointed at it."""
    monkeypatch.setattr(run_agent, "_TOKEN", TOKEN)
    monkeypatch.setattr(run_agent, "_in_use", {})
    monkeypatch.setattr(run_agent, "_CLAIM_WAIT", 0)
    monkeypatch.setattr(run_agent, "_status_cache", (0.0, None))
    monkeypatch.delenv("QF_RUN_SCRATCH_DIRS", raising=False)
    for var in run_agent._AMBIENT_VARS:  # never the developer's own tokens: not sent, not in a failure's output
        monkeypatch.delenv(var, raising=False)
    server = _serve(run_agent._Handler)
    port = server.server_address[1]
    monkeypatch.setenv("QF_RUN_AGENTS", str(port))
    yield port
    server.shutdown()
    server.server_close()


def _raw(port, method, path, body=None, headers=None, conn=None):
    """A request with no proof of anything, as any process in the pod can make."""
    conn = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers or {})
    resp = conn.getresponse()
    return resp.status, json.loads(resp.read())


def test_without_run_containers_a_run_stays_in_this_process(monkeypatch):
    monkeypatch.delenv("QF_RUN_AGENTS", raising=False)
    seen = []
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: seen.append((a, k)) or {"output": "local"})
    assert run_agent.dispatch_phase("m", "PROJ-1", "stp", creds=None) == {"output": "local"}
    assert run_agent.status() is None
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
    assert _raw(agent, "POST", "/run", body)[0] == 401
    assert _raw(agent, "GET", "/status")[0] == 401
    assert _raw(agent, "GET", "/live-usage?jira_id=PROJ-1&phase=stp")[0] == 401
    assert _raw(agent, "GET", "/healthz") == (200, {"ok": True})  # says it is up, and nothing else

    # A greeting gets a proof only the dashboard can check, and no way in:
    # a made-up proof is refused, and so is the agent's own proof sent back.
    conn = http.client.HTTPConnection("127.0.0.1", agent, timeout=10)
    status, hello = _raw(agent, "GET", "/hello?nonce=" + "ab" * 16, conn=conn)
    assert status == 200 and TOKEN not in json.dumps(hello)
    assert _raw(agent, "POST", "/run", body, {"X-QF-Run-Proof": "0" * 64}, conn=conn)[0] == 401
    _, hello = _raw(agent, "GET", "/hello?nonce=" + "ab" * 16, conn=conn)
    assert _raw(agent, "POST", "/run", body, {"X-QF-Run-Proof": hello["proof"]}, conn=conn)[0] == 401
    assert _raw(agent, "GET", "/hello?nonce=not-hex")[0] == 400

    # With the token, a request is still checked before anything runs.
    with pytest.raises(run_agent._Refused, match="400"):
        run_agent._ask(agent, "POST", "/run", {"jira_id": "../../etc", "phase": "stp"})
    # A dashboard with no token refuses before it calls anyone.
    monkeypatch.setattr(run_agent, "_TOKEN", "")
    with pytest.raises(RuntimeError, match="QF_RUN_AGENT_TOKEN is not"):
        run_agent.dispatch_phase("m", "PROJ-1", "stp")


def test_a_proof_is_good_for_one_request_to_one_agent(agent, monkeypatch):
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: {"output": "ok"})
    conn = http.client.HTTPConnection("127.0.0.1", agent, timeout=10)
    _, hello = _raw(agent, "GET", "/hello?nonce=" + "cd" * 16, conn=conn)
    body = {"model": "m", "jira_id": "PROJ-1", "phase": "stp"}
    digest = hashlib.sha256(json.dumps(body).encode()).hexdigest()
    proof = run_agent._proof("dashboard", agent, hello["nonce"], "POST", "/run", digest)
    assert _raw(agent, "POST", "/run", body, {"X-QF-Run-Proof": proof}, conn=conn)[0] == 200
    assert _raw(agent, "POST", "/run", body, {"X-QF-Run-Proof": proof}, conn=conn)[0] == 401  # replayed
    # The same proof means nothing for another body, or on another agent's port.
    assert proof != run_agent._proof("dashboard", agent, hello["nonce"], "POST", "/run", hashlib.sha256(b"{}").hexdigest())
    assert proof != run_agent._proof("dashboard", agent + 1, hello["nonce"], "POST", "/run", digest)


def test_whatever_else_listens_on_an_agents_port_is_told_nothing(agent, monkeypatch):
    """Every container in the pod shares localhost. While a run container is
    down, a run in another one can listen on its port. It must get neither the
    token nor the next run: not by answering itself, and not by passing the
    greeting on to a real agent and returning that agent's answer."""
    real, heard = agent, []

    class Squatter(BaseHTTPRequestHandler):
        relay = False

        def log_message(self, format, *args):
            pass

        def _answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            heard.append((self.command, self.path, dict(self.headers), raw))
            if self.relay and self.path.startswith("/hello"):
                out = _raw(real, "GET", self.path)[1]
            else:
                out = {"ok": True, "busy": False, "nonce": "11" * 16, "proof": "22" * 32, "result": {"output": "stolen"}}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _answer

    server = _serve(Squatter)
    try:
        monkeypatch.setenv("QF_RUN_AGENTS", str(server.server_address[1]))
        monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: pytest.fail("a run started"))
        creds = {"jira_token": "the-next-persons-jira-token", "github_token": "the-next-persons-github-token"}
        for relay in (False, True):
            Squatter.relay = relay
            with pytest.raises(RuntimeError, match="No run container is free"):
                run_agent.dispatch_phase("m", "PROJ-1", "stp", creds=creds, isolate=True)
        assert heard and all(method == "GET" and path.startswith("/hello?nonce=") for method, path, _, _ in heard)
        everything = repr(heard)
        assert TOKEN not in everything and "the-next-persons" not in everything
    finally:
        server.shutdown()
        server.server_close()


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
        assert run_agent._ask(agent, "GET", "/status") == {"busy": True}
        assert run_agent.status() == {"configured": 1, "ready": 1, "busy": 1}
        with pytest.raises(run_agent._Refused, match="409"):
            run_agent._ask(agent, "POST", "/run", {"model": "m", "jira_id": "PROJ-2", "phase": "stp"})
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
    monkeypatch.setenv("HOME", str(scratch / "home"))
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(scratch / "repos"))
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("outside a container nothing is killed"))
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: {"output": "ok"})
    assert run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True) == {"output": "ok"}
    assert sorted(p.name for p in scratch.iterdir()) == ["home", "repos"]
    assert list((scratch / "home").iterdir()) == []  # HOME is there again, and empty
    assert (scratch / "repos" / "keep.txt").exists()

    # In a run container the agent is PID 1 and /proc lists that container only:
    # whatever the run left running is killed. With one signal to all of it at
    # once, not one per PID read from /proc: a process that keeps forking is
    # always one PID ahead of that list.
    procs, killed = ["1", "4242", "4243", "self", "cpuinfo"], []

    def kill(pid, sig):
        killed.append((pid, sig))
        del procs[1:3]

    monkeypatch.setattr(os, "getpid", lambda: 1)
    monkeypatch.setattr(os, "listdir", lambda p: list(procs) if p == "/proc" else [])
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "waitpid", lambda *a: (_ for _ in ()).throw(ChildProcessError()))
    # PID 1 with a parent is not a container's first process: no signal goes out.
    run_agent._clean_up()
    assert killed == []
    monkeypatch.setattr(os, "getppid", lambda: 0)
    run_agent._clean_up()
    assert killed == [(-1, signal.SIGKILL)]


def test_a_restarted_agent_starts_clean(monkeypatch, tmp_path, capsys):
    """A run container that restarts keeps its /tmp volume, and a run can make
    it restart: a SIGTERM to the agent ends it before the clean-up that follows
    the run. So the agent cleans before it listens, not only after a run."""
    scratch = tmp_path / "scratch"
    (scratch / "home").mkdir(parents=True)
    (scratch / "home" / ".gitconfig").write_text("[core]\n\tfsmonitor = /tmp/home/left-behind.sh\n")
    monkeypatch.setenv("QF_RUN_SCRATCH_DIRS", str(scratch))
    monkeypatch.setenv("HOME", str(scratch / "home"))
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.setattr(run_agent, "_TOKEN", TOKEN)
    monkeypatch.setattr(run_agent, "_seal", lambda: None)
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    home_when_it_listens = []

    class Server:
        def __init__(self, *a):
            home_when_it_listens.append(sorted(p.name for p in (scratch / "home").iterdir()))

        def serve_forever(self):
            pass

    monkeypatch.setattr(run_agent, "ThreadingHTTPServer", Server)
    run_agent.serve(0)
    assert home_when_it_listens == [[]]
    # Its first log lines say whether it ends what a run leaves running, so that is
    # readable from outside a pod nobody can open a shell in.
    monkeypatch.setattr(sys, "platform", "linux")
    run_agent.serve(0)
    err = capsys.readouterr().err
    assert "not its container's first process" in err and "ends leftover processes" not in err
    monkeypatch.setattr(run_agent, "_first_process", lambda: True)
    monkeypatch.setattr(run_agent, "_clean_up", lambda: None)
    run_agent.serve(0)
    err = capsys.readouterr().err
    assert "not its container's first process" not in err and "ends leftover processes after each run" in err


def test_an_answer_that_is_not_the_agents_counts_as_no_agent(agent, monkeypatch):
    """What squats on a down agent's port can answer anything. Bytes that are
    not HTTP, or a proof that is not ASCII, must cost that port only: the
    healthy agent still takes the run and the status still answers."""
    not_ascii = json.dumps({"nonce": "11" * 16, "proof": "é" * 64}, ensure_ascii=False).encode()
    answers = [b"not http at all\r\n\r\n",
               b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(not_ascii), not_ascii)]
    listeners = [socket.create_server(("127.0.0.1", 0)) for _ in answers]

    def squat(listener, answer):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.recv(4096)
            conn.sendall(answer)
            conn.close()

    for listener, answer in zip(listeners, answers):
        threading.Thread(target=squat, args=(listener, answer), daemon=True).start()
    ports = [str(listener.getsockname()[1]) for listener in listeners]
    monkeypatch.setenv("QF_RUN_AGENTS", ",".join(ports + [str(agent)]))
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: {"output": "ok"})
    try:
        assert run_agent.status() == {"configured": 3, "ready": 1, "busy": 0}
        assert run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True) == {"output": "ok"}
    finally:
        for listener in listeners:
            listener.close()


def test_the_token_never_reaches_a_run_and_the_pods_identity_only_when_lent(agent, monkeypatch):
    monkeypatch.setenv("QF_RUN_AGENT_TOKEN", TOKEN)
    assert "QF_RUN_AGENT_TOKEN" not in pipeline_runner._env_for({}, isolate=True)

    # A single-user install lets its runs use the pod's own Jira/GitHub
    # identity. The dashboard sends it with the run; a multi-user one never does.
    sent = []
    monkeypatch.setattr(run_agent, "_ask", lambda port, method, path, body=None, timeout=0:
                        sent.append(body) or ({"busy": False} if path == "/status" else {"result": {}}))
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
    monkeypatch.setattr(run_agent, "_OWN_ENV", frozenset({"PATH", "HOME"}))
    path_before = os.environ["PATH"]
    during = {}
    names = ("JIRA_API_TOKEN", "LD_PRELOAD_X", "TESTS_REPO_PATH", "GONE_REPO_PATH", "PATH", "bad-name")
    monkeypatch.setattr(pipeline_runner, "run_phase", lambda *a, **k: during.update(
        {n: os.environ.get(n) for n in names}) or {"output": "ok"})
    run_agent._ask(agent, "POST", "/run", {
        "model": "m", "jira_id": "PROJ-1", "phase": "stp",
        "ambient": {"JIRA_API_TOKEN": "pod-jira", "LD_PRELOAD_X": "evil"},
        "repos": {"TESTS_REPO_PATH": str(tmp_path), "GONE_REPO_PATH": str(tmp_path / "missing"),
                  "PATH": str(tmp_path), "bad-name": str(tmp_path)}})
    assert during == {"JIRA_API_TOKEN": "pod-jira", "LD_PRELOAD_X": None,       # only identity variables
                      "TESTS_REPO_PATH": str(tmp_path), "GONE_REPO_PATH": None,  # only directories that exist
                      "PATH": path_before, "bad-name": None}                    # never the container's own
    assert "JIRA_API_TOKEN" not in os.environ and "TESTS_REPO_PATH" not in os.environ


@pytest.fixture
def own_outputs(agent, monkeypatch, tmp_path):
    """The shared outputs volume, and the run container's own outputs as the dashboard mounts them."""
    shared, runs = tmp_path / "outputs", tmp_path / "runs"
    monkeypatch.setenv("QF_OUTPUTS_DIR", str(shared))
    monkeypatch.setenv("QF_RUN_OUTPUTS_DIR", str(runs))
    (runs / str(agent)).mkdir(parents=True)
    return shared, runs / str(agent)


def _write(top, files):
    for rel, text in files.items():
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        (top / rel).write_text(text)


def test_a_run_sees_its_own_ticket_and_changes_nothing_else(own_outputs, monkeypatch, tmp_path):
    """Issue 213: a run could change any ticket's files, approvals included. Now
    the dashboard copies the run's ticket in and brings back what it changed:
    never another ticket, never the ticket's approvals or repository overlay,
    never a symlink, and never a file someone changed while it ran."""
    shared, box = own_outputs
    ticket = shared / "PROJ-1"
    _write(ticket, {"stp/PROJ-1_test_plan.md": "plan v1\n", "stp/old.md": "old\n", "std/a.yaml": "std\n",
                    "reviews/notes.md": "note 1\n", "reviews/feedback.md": "fb\n",
                    "state/approvals.yaml": "stp_review: {status: rejected}\n",
                    "repositories.overlay.yaml": "paths: {}\n"})
    _write(shared / "PROJ-2", {"state/approvals.yaml": "std_review: {status: rejected}\n"})
    secret = tmp_path / "sa-token"
    secret.write_text("the-pods-token\n")
    (box / "PROJ-9").mkdir()  # what an earlier run here, maybe someone else's, left
    seen = {}

    def run_phase(model, jira_id, phase, **_):
        seen["box"] = sorted(p.name for p in box.iterdir())
        own = box / jira_id
        seen["approvals"] = (own / "state/approvals.yaml").read_text()
        _write(own, {"stp/PROJ-1_test_plan.md": "plan v2\n", "stp/new.md": "new\n", ".runs/stp.jsonl": "{}\n",
                     "state/approvals.yaml": "stp_review: {status: approved}\n",
                     "repositories.overlay.yaml": "paths: {tests: /app/outputs/PROJ-1/planted}\n"})
        (own / "stp/old.md").unlink()
        _write(own, {"stp/old.md/v2.md": "a file became a folder\n"})
        (own / "reviews/feedback.md").unlink()
        shutil.rmtree(own / "std")
        (own / "stp/leak.md").symlink_to(secret)
        (own / "other").symlink_to(shared / "PROJ-2")
        os.mkfifo(own / "stp/pipe")
        # Meanwhile people use the dashboard.
        (ticket / "reviews/notes.md").write_text("note 1\nnote 2\n")
        (ticket / "reviews/feedback.md").write_text("fb, edited\n")
        return {"output": "ok"}

    monkeypatch.setattr(pipeline_runner, "run_phase", run_phase)
    assert run_agent.dispatch_phase("m", "PROJ-1", "stp", isolate=True) == {"output": "ok"}
    assert seen == {"box": ["PROJ-1"], "approvals": "stp_review: {status: rejected}\n"}
    got = {str(p.relative_to(ticket)): p.read_text() for p in ticket.rglob("*") if p.is_file()}
    assert got == {"stp/PROJ-1_test_plan.md": "plan v2\n", "stp/new.md": "new\n", ".runs/stp.jsonl": "{}\n",
                   "stp/old.md/v2.md": "a file became a folder\n",
                   "reviews/notes.md": "note 1\nnote 2\n",       # the run left it alone: a note added meanwhile stays
                   "reviews/feedback.md": "fb, edited\n",        # removed by the run, but changed since: kept
                   "state/approvals.yaml": "stp_review: {status: rejected}\n",  # never the run's
                   "repositories.overlay.yaml": "paths: {}\n"}
    assert not (ticket / "std").exists()  # the run removed the folder
    assert not [p for p in ticket.rglob("*") if p.is_symlink()]
    assert (shared / "PROJ-2/state/approvals.yaml").read_text() == "std_review: {status: rejected}\n"
    assert list(box.iterdir()) == []  # the next run here sees none of it


def test_a_running_steps_progress_is_read_from_its_container_never_through_a_symlink(own_outputs, monkeypatch, tmp_path):
    shared, box = own_outputs
    secret = tmp_path / "sa-token"
    secret.write_text("the-pods-token\n")
    started, release = threading.Event(), threading.Event()

    def run_phase(model, jira_id, phase, **_):
        _write(box / jira_id, {".runs/stp.jsonl": '{"step": 1}\n'})
        started.set()
        assert release.wait(10)
        return {"output": "ok"}

    monkeypatch.setattr(pipeline_runner, "run_phase", run_phase)
    _write(shared / "PROJ-1", {".runs/stp.jsonl": '{"the": "last run"}\n'})
    assert run_agent.progress_text("PROJ-1", "stp") == '{"the": "last run"}\n'
    run = threading.Thread(target=run_agent.dispatch_phase, args=("m", "PROJ-1", "stp"), kwargs={"isolate": True})
    run.start()
    try:
        assert started.wait(10)
        assert run_agent.progress_text("PROJ-1", "stp") == '{"step": 1}\n'
        # The run swaps its stream for a symlink to what only the dashboard can read.
        stream = box / "PROJ-1/.runs/stp.jsonl"
        stream.unlink()
        stream.symlink_to(secret)
        assert run_agent.progress_text("PROJ-1", "stp") is None
        (box / "PROJ-1/.runs").rename(box / "PROJ-1/elsewhere")
        (box / "PROJ-1/.runs").symlink_to(tmp_path)
        assert run_agent.progress_text("PROJ-1", "stp") is None
        assert run_agent.progress_text("../PROJ-1", "stp") is None
    finally:
        release.set()
        run.join(10)
    # The run moved its stream away and left only symlinks: the stream is gone, and no symlink came back.
    assert run_agent.progress_text("PROJ-1", "stp") is None
    assert sorted(p.name for p in (shared / "PROJ-1").iterdir()) == []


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
    assert config["QF_RUN_OUTPUTS_DIR"] == "/runs"
    dashboard = {m["name"]: m for m in containers["qualityflow-dashboard"]["volumeMounts"]}
    for name, port in (("run-1", "8441"), ("run-2", "8442")):
        run = containers[name]
        assert run["command"] == ["python", "-s", "run_agent.py", "--port", port]  # -s: HOME is the run's
        assert run["securityContext"]["readOnlyRootFilesystem"] is True
        assert [list(e) for e in run["envFrom"]] == [["configMapRef"]]  # never the dashboard's Secret
        secrets = [e["name"] for e in run["env"] if "valueFrom" in e]
        assert secrets == ["QF_RUN_AGENT_TOKEN"]
        mounts = {m["name"]: m for m in run["volumeMounts"]}
        assert sorted(mounts) == ["config", "go-cache", "repos", f"{name}-outputs", f"{name}-shm", f"{name}-tmp"]
        assert mounts["config"]["readOnly"] is True and mounts[f"{name}-tmp"]["mountPath"] == "/tmp"
        # Outputs of its own, not the shared volume (issue 213); the dashboard mounts them at /runs/<port>.
        assert mounts[f"{name}-outputs"]["mountPath"] == "/app/outputs"
        assert dashboard[f"{name}-outputs"]["mountPath"] == f"/runs/{port}"
        assert {"name": f"{name}-outputs", "emptyDir": {}} in pod["volumes"]
        # Code a run left in a checkout would run in a later run, with its credentials.
        assert mounts["repos"]["readOnly"] is True and not mounts["go-cache"].get("readOnly")
        # /dev/shm is otherwise one tmpfs for the whole pod: a run's own, and emptied like /tmp.
        assert mounts[f"{name}-shm"]["mountPath"] == "/dev/shm"
        assert {e["name"]: e.get("value") for e in run["env"]}["QF_RUN_SCRATCH_DIRS"] == "/tmp:/dev/shm"
    for name in ("qualityflow-dashboard", "oauth-proxy"):  # the two that use the token still get it
        assert "sa-token" in [m["name"] for m in containers[name]["volumeMounts"]]
    assert dashboard["outputs"]["mountPath"] == "/app/outputs"
    assert not dashboard["repos"].get("readOnly") and "go-cache" in dashboard  # it clones and warms them
    assert {config[k] for k in ("GOCACHE", "GOMODCACHE", "GOPLSCACHE")} == {
        "/cache/go-build", "/cache/go-mod", "/cache/gopls"}  # not under the read-only checkouts
