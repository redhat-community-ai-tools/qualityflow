#!/usr/bin/env python3
"""Run a pipeline phase in a container of its own.

A dashboard run is an agent with a shell. Inside the dashboard's own container,
two runs going at once can read each other's Jira, GitHub and model credentials
through /proc, and every run can reach whatever that container holds. A run
container closes that: it has its own process table, holds none of the
dashboard's secrets, and is cleaned after every run, so nothing a run left
behind (a process, a file with a token in it) meets the next person's run.

  run agent    `python run_agent.py --port N`, the only process a run
               container starts. It takes one run at a time from the dashboard
               over localhost and executes pipeline_runner.run_phase there.
  dispatcher   dispatch_phase(), what the dashboard calls. With QF_RUN_AGENTS
               set it hands the run to a free agent; without it, it is
               pipeline_runner.run_phase in this process, as before.

What this does not close: every run still writes the same outputs volume and
the same repo checkouts, so a run can change another ticket's files. That
takes a volume per run (a Job per run).

Stdlib only. QF_RUN_AGENT_TOKEN lets the dashboard, and nothing else in the
pod, start a run: both sides read it once at import, and it never reaches a
run's environment (pipeline_runner._SERVER_SECRET_VARS). It is never sent
either. Every container in a pod shares localhost, so a run could listen on
the port of a run container that is down: each side proves it knows the token
(_proof) before the other says anything worth hearing.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pipeline_runner

_TOKEN = os.environ.get("QF_RUN_AGENT_TOKEN", "")
_HEADER = "X-QF-Run-Proof"
_RUN_ARGS = ("model", "jira_id", "phase", "creds", "runtime", "isolate", "rereview", "generate")
_JIRA_ID_RE = re.compile(r"[A-Z][A-Z0-9]*-\d+")
# The pod's own Jira/GitHub/model identity, which a single-user install lets
# its runs use. A path to a credential file means nothing in another container.
_AMBIENT_VARS = tuple(v for v in pipeline_runner._IDENTITY_VARS if v != "GOOGLE_APPLICATION_CREDENTIALS")
_OWN_ENV = frozenset(os.environ)  # what this process was started with: a run request never overrides it
_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")


def _proof(who: str, port: int, *parts: str) -> str:
    """That the speaker knows the token, without sending it: an HMAC over who
    speaks ("agent" or "dashboard"), the agent's port and the rest. The port
    is in it so an answer one agent gave cannot be passed off as another's,
    and the nonces so no proof serves twice."""
    return hmac.new(_TOKEN.encode(), "|".join((who, str(port)) + parts).encode(), hashlib.sha256).hexdigest()


def repo_env() -> dict:
    """{variable: checkout path} for the repo checkouts a run reads. The
    dashboard clones them and points these variables at them in its own
    environment (ui._sync_team_repos), which a run container does not share:
    ui.py replaces this with the function that lists them."""
    return {}


# --- the dashboard's side ----------------------------------------------------

_in_use: dict[int, str] = {}  # agent port -> the "JIRA-1/phase" it is running
_lock = threading.Lock()
_CLAIM_WAIT = 60  # seconds to wait for a free agent that answers


class _Refused(RuntimeError):
    """The agent answered, and the answer was no."""


def agents() -> list[int]:
    """The run agents' localhost ports, from QF_RUN_AGENTS ("8441,8442").
    Empty means runs stay in this process."""
    return [int(i) for i in os.environ.get("QF_RUN_AGENTS", "").split(",") if i.strip().isdigit()]


def _ask(port: int, method: str, path: str, body=None, timeout: float = 10):
    """One request to the agent on `port`, on one connection: first it proves
    it is the agent, and only then is anything sent to it. Whatever else
    listens on that port gets a random number and nothing more."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        mine = secrets.token_hex(16)
        conn.request("GET", "/hello?nonce=" + mine)
        hello = json.loads(conn.getresponse().read())
        theirs = str(hello.get("nonce") or "") if isinstance(hello, dict) else ""
        proof = str(hello.get("proof") or "") if theirs else ""
        # isascii: compare_digest raises on any other string, and the string is whatever answered.
        if not proof.isascii() or not hmac.compare_digest(proof, _proof("agent", port, mine, theirs)):
            raise ConnectionError(f"what answers on port {port} is not the run agent")
        data = b"" if body is None else json.dumps(body).encode()
        conn.sock.settimeout(timeout)
        conn.request(method, path, body=data, headers={
            _HEADER: _proof("dashboard", port, theirs, method, path, hashlib.sha256(data).hexdigest()),
            "Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read())
        if resp.status != 200:
            raise _Refused(f"HTTP {resp.status}")
        return payload
    except http.client.HTTPException as e:
        if isinstance(e, OSError):  # RemoteDisconnected: the callers expect it as it is
            raise
        # Bytes that are not HTTP, or an answer cut off half way: the same as no answer.
        raise ConnectionError(f"no HTTP answer on port {port} ({type(e).__name__})") from e
    finally:
        conn.close()


def _claim(key: str) -> int:
    """A free agent that proves itself, marked as this run's."""
    deadline = time.monotonic() + _CLAIM_WAIT
    while True:
        with _lock:
            free = [a for a in agents() if a not in _in_use]
        for agent in free:
            try:
                if _ask(agent, "GET", "/status", timeout=3).get("busy"):
                    continue
            except (OSError, ValueError, RuntimeError):
                continue  # not up yet, or not the agent
            with _lock:
                if agent not in _in_use:
                    _in_use[agent] = key
                    return agent
        if time.monotonic() >= deadline:
            raise RuntimeError("No run container is free: each one takes one run at a time. "
                               "Try again when a running step finishes.")
        time.sleep(2)


def dispatch_phase(model, jira_id, phase, **kwargs):
    """pipeline_runner.run_phase, in a run container when the install has them
    (QF_RUN_AGENTS). Same arguments, same result, same exceptions."""
    if not agents():
        return pipeline_runner.run_phase(model, jira_id, phase, **kwargs)
    if not _TOKEN:
        raise RuntimeError("QF_RUN_AGENTS is set but QF_RUN_AGENT_TOKEN is not: "
                           "the dashboard cannot start a run in a run container without it.")
    body = dict(kwargs, model=model, jira_id=jira_id, phase=phase)
    if not kwargs.get("isolate"):
        body["ambient"] = {v: os.environ[v] for v in _AMBIENT_VARS if os.environ.get(v)}
    body["repos"] = repo_env()
    agent = _claim(f"{jira_id}/{phase}")
    try:
        out = _ask(agent, "POST", "/run", body, timeout=pipeline_runner._TIMEOUT + 300)
    except _Refused as e:
        raise RuntimeError(f"The run container refused the run ({e}).")
    except (OSError, ValueError) as e:
        raise RuntimeError("The run container stopped before the run finished "
                           f"({type(e).__name__}). What the run wrote so far is kept; run the step again.")
    finally:
        with _lock:
            _in_use.pop(agent, None)
    err = out.get("error")
    if err:
        raise (ValueError if err.get("type") == "ValueError" else RuntimeError)(err.get("message") or "the run failed")
    return out["result"]


_status_cache: tuple = (0.0, None)


def status():
    """{"configured", "ready", "busy"} run containers, for the dashboard's
    status; None on an install without them. "ready" counts the agents that
    answer and prove themselves. Kept a few seconds: the page asks often."""
    global _status_cache
    ports = agents()
    if not ports:
        return None
    if _status_cache[1] and time.monotonic() - _status_cache[0] < 10:
        return _status_cache[1]
    ready = busy = 0
    for port in ports:
        try:
            busy += bool(_ask(port, "GET", "/status", timeout=3).get("busy"))
            ready += 1
        except (OSError, ValueError, RuntimeError):
            pass
    _status_cache = (time.monotonic(), {"configured": len(ports), "ready": ready, "busy": busy})
    return _status_cache[1]


def live_usage(jira_id, phase, stream_text):
    """pipeline_runner.live_usage for a run wherever it is: a Codex run's
    running totals sit in its own container, so its agent is asked for them."""
    with _lock:
        agent = next((a for a, key in _in_use.items() if key == f"{jira_id}/{phase}"), None)
    if agent:
        try:
            return _ask(agent, "GET", "/live-usage?" + urllib.parse.urlencode({"jira_id": jira_id, "phase": phase}),
                        timeout=5)
        except (OSError, ValueError, RuntimeError):
            pass
    return pipeline_runner.live_usage(jira_id, phase, stream_text)


# --- the run container's side ------------------------------------------------

_busy = threading.Lock()


def _seal() -> None:
    """Keep the token from the runs this process starts: out of the environment
    they inherit, and (Linux) out of reach in /proc/<pid>/environ and mem, which
    a run under the same user could otherwise read. Same as the dashboard's
    ui._seal_server_secrets."""
    for var in pipeline_runner._SERVER_SECRET_VARS:
        os.environ.pop(var, None)
    if sys.platform.startswith("linux"):
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE, off
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")


def _first_process() -> bool:
    """Is this the first process of a container? PID 1 with no parent: true of a
    container's command and of nothing on a laptop. Only then does /proc list this
    container's processes alone, and only then are they this agent's to end."""
    return os.getpid() == 1 and os.getppid() == 0


def _clean_up() -> None:
    """Leave nothing of the finished run for the next one: no process, and no
    file in the scratch directories (QF_RUN_SCRATCH_DIRS, ':'-separated; the
    chart sets it to the container's /tmp, which also holds HOME).

    Processes are swept only as PID 1, which a run container's agent is: there
    /proc lists that container's processes and nothing else. Anywhere else (a
    laptop, a test) every process in /proc is somebody else's.

    The sweep is one signal to all of them at once (kill -1), not one per PID
    read from /proc: a process that keeps forking is always one PID ahead of
    that list, and would be there to read the next run's environment. It is
    sent only by a PID 1 that has no parent, which is true of a container's
    first process and of nothing on a laptop: there the same call would end
    every process the user owns."""
    if _first_process():
        deadline = time.monotonic() + 30
        while True:
            try:
                os.kill(-1, signal.SIGKILL)
            except OSError:
                pass  # nothing else is running
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                pass
            if not any(e.isdigit() and e != "1" for e in os.listdir("/proc")):
                break
            if time.monotonic() > deadline:
                # Something will not die. Ending PID 1 ends the container and all in it;
                # the restarted agent cleans the files before it takes a run.
                print("run agent: a process outlived the clean-up; restarting the container", file=sys.stderr)
                os._exit(1)
            time.sleep(0.02)
    for scratch in filter(None, os.environ.get("QF_RUN_SCRATCH_DIRS", "").split(":")):
        try:
            entries = list(os.scandir(scratch))
        except OSError:
            continue
        for entry in entries:
            if os.path.ismount(entry.path):  # a volume mounted inside it is not this run's to empty
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass
    _make_home()


def _make_home() -> None:
    """HOME, when the scratch directory holds it, is gone after a clean-up."""
    home = os.environ.get("HOME", "")
    if home and any(home.startswith(d.rstrip("/") + "/") for d in os.environ.get("QF_RUN_SCRATCH_DIRS", "").split(":") if d):
        os.makedirs(home, mode=0o700, exist_ok=True)


class _Handler(BaseHTTPRequestHandler):
    server_version = "qf-run-agent"
    protocol_version = "HTTP/1.1"  # the proof and the request it covers travel on one connection
    timeout = 60                   # an idle connection is dropped; a run in progress is not idle
    _nonce = ""                    # this connection's, from /hello; good for one request

    def log_message(self, format, *args):  # nothing worth a log line per poll
        pass

    def _send(self, code: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _from_the_dashboard(self, body: bytes = b"") -> bool:
        nonce, self._nonce = self._nonce, ""
        expected = _proof("dashboard", self.server.server_address[1], nonce, self.command, self.path,
                          hashlib.sha256(body).hexdigest())
        proof = self.headers.get(_HEADER, "")
        if nonce and proof.isascii() and hmac.compare_digest(proof, expected):
            return True
        self._send(401, {"error": "this port takes runs from the dashboard only"})
        return False

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/healthz":
            return self._send(200, {"ok": True})
        if url.path == "/hello":
            theirs = (urllib.parse.parse_qs(url.query).get("nonce") or [""])[0]
            if not re.fullmatch(r"[0-9a-f]{16,64}", theirs):
                return self._send(400, {"error": "bad nonce"})
            self._nonce = secrets.token_hex(16)
            return self._send(200, {"nonce": self._nonce,
                                    "proof": _proof("agent", self.server.server_address[1], theirs, self._nonce)})
        if url.path not in ("/status", "/live-usage"):
            return self._send(404, {"error": "not found"})
        if not self._from_the_dashboard():
            return
        if url.path == "/status":
            return self._send(200, {"busy": _busy.locked()})
        q = urllib.parse.parse_qs(url.query)
        jira_id, phase = (q.get("jira_id") or [""])[0], (q.get("phase") or [""])[0]
        if not _JIRA_ID_RE.fullmatch(jira_id) or phase not in pipeline_runner._CMD:
            return self._send(400, {"error": "bad jira_id or phase"})
        try:
            stream = pipeline_runner.progress_path(jira_id, phase).read_text(errors="replace")
        except OSError:
            stream = ""
        self._send(200, pipeline_runner.live_usage(jira_id, phase, stream))

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != "/run":
            return self._send(404, {"error": "not found"})
        if not self._from_the_dashboard(raw):
            return
        try:
            body = json.loads(raw)
            if not _JIRA_ID_RE.fullmatch(str(body.get("jira_id") or "")):
                raise ValueError("bad jira_id")
            ambient = {k: str(v) for k, v in (body.get("ambient") or {}).items() if k in _AMBIENT_VARS}
            # Where the checkouts are: a directory, under a name this container did not set itself.
            ambient.update({k: str(v) for k, v in (body.get("repos") or {}).items()
                            if _ENV_NAME_RE.fullmatch(str(k)) and k not in _OWN_ENV and os.path.isdir(str(v))})
        except (ValueError, AttributeError):
            return self._send(400, {"error": "bad request"})
        if not _busy.acquire(blocking=False):
            return self._send(409, {"error": "a run is in progress here"})
        try:
            os.environ.update(ambient)
            try:
                out = {"result": pipeline_runner.run_phase(**{k: body[k] for k in _RUN_ARGS if k in body})}
            except ValueError as e:
                out = {"error": {"type": "ValueError", "message": str(e)}}
            except Exception as e:  # RuntimeError is the runner's own; anything else is still this run's failure
                message = str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}"
                out = {"error": {"type": "RuntimeError", "message": pipeline_runner._redact_secrets(message)}}
            finally:
                for var in ambient:
                    os.environ.pop(var, None)
                _clean_up()
            try:
                self._send(200, out)
            except OSError:
                pass  # the dashboard went away; the run's files are on the shared volume
        finally:
            _busy.release()


def serve(port: int) -> None:
    if not _TOKEN:
        sys.exit("QF_RUN_AGENT_TOKEN is not set: refusing to take runs from anyone on localhost.")
    _seal()
    # Before it listens, not only after a run: a restarted container keeps its
    # /tmp volume, and a run can end this process (SIGTERM, an OOM kill) before
    # the clean-up that follows it. What that run left would meet the next one.
    _clean_up()
    os.environ.setdefault("QF_RUNNER", "cli")  # being a run agent is the opt-in the gate asks for
    if os.access(pipeline_runner.ROOT / "pipeline_runner.py", os.W_OK):
        print("warning: this container's code is writable, so a run could change what the next run "
              "executes. Give run containers a read-only root filesystem.", file=sys.stderr)
    sweeps = _first_process()
    if sys.platform.startswith("linux") and not sweeps:
        # A shell or an init wrapped around the command, or a shared process namespace.
        print("warning: this agent is not its container's first process, so what a run leaves running "
              "is not ended. Make run_agent.py the container's command.", file=sys.stderr)
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"run agent listening on 127.0.0.1:{port}"
          + (", ends leftover processes after each run" if sweeps else ""), file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="The run agent of a QualityFlow run container.")
    ap.add_argument("--port", type=int, required=True)
    serve(ap.parse_args().port)
