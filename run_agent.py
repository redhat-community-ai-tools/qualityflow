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
run's environment (pipeline_runner._SERVER_SECRET_VARS).
"""
from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pipeline_runner

_TOKEN = os.environ.get("QF_RUN_AGENT_TOKEN", "")
_HEADER = "X-QF-Run-Token"
_RUN_ARGS = ("model", "jira_id", "phase", "creds", "runtime", "isolate", "rereview", "generate")
_JIRA_ID_RE = re.compile(r"[A-Z][A-Z0-9]*-\d+")
# The pod's own Jira/GitHub/model identity, which a single-user install lets
# its runs use. A path to a credential file means nothing in another container.
_AMBIENT_VARS = tuple(v for v in pipeline_runner._IDENTITY_VARS if v != "GOOGLE_APPLICATION_CREDENTIALS")
_OWN_ENV = frozenset(os.environ)  # what this process was started with: a run request never overrides it
_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")


def repo_env() -> dict:
    """{variable: checkout path} for the repo checkouts a run reads. The
    dashboard clones them and points these variables at them in its own
    environment (ui._sync_team_repos), which a run container does not share:
    ui.py replaces this with the function that lists them."""
    return {}


# --- the dashboard's side ----------------------------------------------------

_in_use: dict[str, str] = {}  # agent url -> the "JIRA-1/phase" it is running
_lock = threading.Lock()
_CLAIM_WAIT = 60  # seconds to wait for a free agent that answers
_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open  # localhost: never through a proxy


def agents() -> list[str]:
    """The run agents' addresses, from QF_RUN_AGENTS: ports ("8441,8442") or
    URLs. Empty means runs stay in this process."""
    items = (i.strip() for i in os.environ.get("QF_RUN_AGENTS", "").split(","))
    return [i if "://" in i else f"http://127.0.0.1:{i}" for i in items if i]


def _call(agent: str, path: str, body=None, timeout: float = 10):
    req = urllib.request.Request(
        agent + path, data=None if body is None else json.dumps(body).encode(),
        headers={_HEADER: _TOKEN, "Content-Type": "application/json"},
        method="GET" if body is None else "POST")
    with _open(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _claim(key: str) -> str:
    """A free agent that answers, marked as this run's."""
    deadline = time.monotonic() + _CLAIM_WAIT
    while True:
        with _lock:
            free = [a for a in agents() if a not in _in_use]
        for agent in free:
            try:
                if _call(agent, "/healthz", timeout=3).get("busy"):
                    continue
            except (OSError, ValueError):
                continue  # not up yet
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
        out = _call(agent, "/run", body, timeout=pipeline_runner._TIMEOUT + 300)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"The run container refused the run (HTTP {e.code}).")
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


def live_usage(jira_id, phase, stream_text):
    """pipeline_runner.live_usage for a run wherever it is: a Codex run's
    running totals sit in its own container, so its agent is asked for them."""
    with _lock:
        agent = next((a for a, key in _in_use.items() if key == f"{jira_id}/{phase}"), None)
    if agent:
        try:
            return _call(agent, "/live-usage?" + urllib.parse.urlencode({"jira_id": jira_id, "phase": phase}),
                         timeout=5)
        except (OSError, ValueError):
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


def _clean_up() -> None:
    """Leave nothing of the finished run for the next one: no process, and no
    file in the scratch directories (QF_RUN_SCRATCH_DIRS, ':'-separated; the
    chart sets it to the container's /tmp, which also holds HOME).

    Processes are swept only as PID 1, which a run container's agent is: there
    /proc lists that container's processes and nothing else. Anywhere else (a
    laptop, a test) every process in /proc is somebody else's."""
    if os.getpid() == 1:
        for entry in os.listdir("/proc"):
            if entry.isdigit() and int(entry) != 1:
                try:
                    os.kill(int(entry), signal.SIGKILL)
                except OSError:
                    pass
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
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

    def log_message(self, format, *args):  # nothing worth a log line per poll
        pass

    def _send(self, code: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        if _TOKEN and hmac.compare_digest(self.headers.get(_HEADER, "").encode(), _TOKEN.encode()):
            return True
        self._send(401, {"error": "this port takes runs from the dashboard only"})
        return False

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/healthz":
            return self._send(200, {"ok": True, "busy": _busy.locked()})
        if url.path != "/live-usage":
            return self._send(404, {"error": "not found"})
        if not self._allowed():
            return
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
        if self.path != "/run":
            return self._send(404, {"error": "not found"})
        if not self._allowed():
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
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
    _make_home()
    os.environ.setdefault("QF_RUNNER", "cli")  # being a run agent is the opt-in the gate asks for
    if os.access(pipeline_runner.ROOT / "pipeline_runner.py", os.W_OK):
        print("warning: this container's code is writable, so a run could change what the next run "
              "executes. Give run containers a read-only root filesystem.", file=sys.stderr)
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"run agent listening on 127.0.0.1:{port}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="The run agent of a QualityFlow run container.")
    ap.add_argument("--port", type=int, required=True)
    serve(ap.parse_args().port)
