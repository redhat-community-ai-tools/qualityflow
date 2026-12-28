# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Dashboard pipeline executor — a subprocess bridge to Claude Code, Cursor,
or Codex, selected per request via `runtime` ("claude" | "cursor" | "codex";
absent means QF_RUNNER_DEFAULT_RUNTIME, default "codex").

The dashboard's "Run STP/STD/tests" buttons call run_phase(); it shells out to
`claude -p "/<command> <JIRA_ID>"` (or `agent -p "/<command> <JIRA_ID>"` for
Cursor) headless from the repo root, so it reuses the deployed
agents/commands/skills and writes artifacts to outputs/ exactly like a human
running the slash command. The dashboard (ui.py) owns state + task
bookkeeping; this module only runs the command and returns/raises.

Gated behind QF_RUNNER=cli. Unset/off returns a clear "runner disabled" error
instead of crashing, so an un-provisioned host degrades gracefully. Also gated
on QF_OUTPUTS_DIR being this repo's own outputs/ — the subprocess writes there
by construction (cwd=ROOT), so a divergent dashboard outputs dir is refused up
front instead of stranding every artifact in a tree nothing reads.

See SESSION-pipeline-runner-HANDOFF.md for the full contract and host prereqs.
"""
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import qf_pr
from config.model_policy import default_model, feature_toggles, load_policy, review_bots

ROOT = Path(__file__).parent
_CMD = {"stp": "stp-builder", "std": "std-builder", "codegen": "generate-tests",
        "stp_review": "review-stp", "std_review": "review-std",
        "stp_refine": "refine-stp", "std_refine": "refine-std"}
_DEFAULT_TIMEOUT = 1800  # 30 min; phases are slow

# P0: no token may ever be persisted (pipeline_state.yaml, on the PVC). If the
# `claude`/`agent` CLI ever echoes a rejected credential back on stderr, it
# must not survive into the RuntimeError message that ui.py's _mark_failed
# writes to disk. Covers both runtimes at the one place their error paths
# converge (see run_phase's `raise RuntimeError` below) rather than patching
# each backend separately.
_SECRET_RE = re.compile(
    r"key_[A-Za-z0-9]{20,}"           # Cursor API key (legacy prefix)
    r"|crsr_[A-Za-z0-9]{20,}"       # Cursor API key (current prefix)
    r"|ATATT[A-Za-z0-9_\-]{10,}"      # Atlassian token
    r"|gh[oprsu]_[A-Za-z0-9]{20,}"    # GitHub PAT / OAuth / refresh / app tokens
    r"|github_pat_[A-Za-z0-9_]{20,}"  # GitHub fine-grained PAT
    r"|AIza[A-Za-z0-9_\-]{20,}"       # Google API key
    r"|ya29\.[A-Za-z0-9_\-]+"         # Google OAuth access token
    # Per-user Vertex ADC (gcp_adc): google-auth errors can quote the file's
    # own contents, not just its path, and that file holds a refresh token
    # redeemable for cloud-platform-scoped access tokens as that person.
    r"|1//0[A-Za-z0-9_\-]{20,}"                # Google OAuth refresh token
    r"|GOCSPX-[A-Za-z0-9_\-]{10,}"             # Google OAuth client secret
    r'|"refresh_token"\s*:\s*"[^"]+"'          # ...and the JSON fields that carry
    r'|"client_secret"\s*:\s*"[^"]+"'          #    them, whatever their shape
    r'|"private_key"\s*:\s*"[^"]+"'            # service-account JSON key
    r'|"private_key_id"\s*:\s*"[^"]+"'
    r"|sk-[A-Za-z0-9_\-]{20,}"                 # OpenAI/Codex API key
)

# A dashboard run (creds is a dict) must never inherit these from the pod. The
# owner's requirement is that NOBODY's run uses the owner's credentials, and a
# blank Settings field used to fall through to the pod's own token silently.
# Server secrets are the dashboard's, never the pipeline's (nothing under
# skills/, agents/ or commands/ reads them — pr-analyzer gets Codecov data from
# the PR's check run via `gh`, not a Codecov token).
# QF_PROXY_SECRET is the password that vouches for whoever the cluster login
# signed in: a run holding it could make changes in anyone's name.
_SERVER_SECRET_VARS = ("QUALITYFLOW_API_KEY", "SESSION_SECRET", "OIDC_CLIENT_SECRET",
                       "QF_PROXY_SECRET", "OAUTH_PROXY_COOKIE_SECRET",
                       "QF_RUN_AGENT_TOKEN",  # lets the dashboard, and only it, start a run in a run container
                       "SLACK_WEBHOOK_URL", "CODECOV_TOKEN", "CODECOV_INTERNAL_TOKEN",
                       "CODECOV_API_TOKEN", "SONAR_TOKEN", "SONARCLOUD_TOKEN")
# Identity: stripped only when ui.py says the server is multi-user (isolate=True,
# see ui._members_isolated). A single-user laptop dashboard keeps its .env
# convenience (see /api/models env_key). JIRA_URL is not a credential — kept.
_IDENTITY_VARS = ("JIRA_USERNAME", "JIRA_API_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN",
                  "GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                  "GIT_TOKEN", "QUALITYFLOW_GIT_TOKEN", "GITLAB_PERSONAL_ACCESS_TOKEN",
                  "CURSOR_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY", "ENMAAS_KEY",
                  "ANTHROPIC_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")

# The refresh token dies with the user's Google Cloud session; Red Hat runs
# Google's 16 h default, so this is a roughly-daily event, not an edge case.
# Without this mapping it surfaces as a raw google-auth trace inside a failed
# 30-minute phase, which is the difference between a tolerable re-paste and a
# support ticket (D-02 PLAN §2).
_EXPIRED_CRED_RE = re.compile(
    r"invalid_grant|Reauthentication|Could not load the default credentials")
_EXPIRED_CRED_HINT = (
    "Vertex credential expired or revoked — run `gcloud auth application-default "
    "login` again and re-paste it in Settings (Red Hat's Google Cloud session "
    "forces reauth about every 16h)")


def _redact_secrets(text):
    """Replace known credential shapes in `text` with '[redacted]'."""
    return _SECRET_RE.sub("[redacted]", text) if text else text


def _resolve_timeout():
    """QF_RUNNER_TIMEOUT in seconds, falling back to the default when it is
    malformed OR non-positive. subprocess.run(timeout=0) (or negative) fires
    immediately, so a typo'd '0'/'-5' would fail every phase with a misleading
    'timed out after 0s' — same fallback as the malformed case, plus a warning
    so the operator can see why their configured timeout didn't take effect."""
    raw = os.environ.get("QF_RUNNER_TIMEOUT")
    try:
        seconds = int(raw) if raw is not None else _DEFAULT_TIMEOUT
    except ValueError:
        seconds = 0
    if seconds <= 0:
        print("QF_RUNNER_TIMEOUT=%r is not a positive integer — using %ss"
              % (raw, _DEFAULT_TIMEOUT), file=sys.stderr)
        return _DEFAULT_TIMEOUT
    return seconds


_TIMEOUT = _resolve_timeout()


def _outputs_dir():
    """Where the dashboard reads artifacts — mirrors ui.py's OUTPUTS."""
    env = os.environ.get("QF_OUTPUTS_DIR")
    return Path(env).resolve() if env else (ROOT / "outputs").resolve()


def progress_path(jira_id, phase):
    """Where a running phase's stream-json lands so the dashboard can watch it.

    ponytail: a deterministic path instead of plumbing a callback through
    run_phase — both sides compute it, nothing to wire. Measured need
    (2026-09-09): with capture_output the child's output was invisible until
    exit, so a 30-min stall looked identical to a 30-min success in progress.
    """
    d = _outputs_dir() / jira_id / ".runs"
    return d / f"{phase}.jsonl"


def _check_outputs_aligned():
    """The `claude` subprocess must run with cwd=ROOT — it resolves .claude/
    resources, config/ and its own relative `outputs/{ID}/...` writes from cwd.
    So ROOT/outputs is where a run's artifacts land, full stop. If the dashboard
    reads a different tree (QF_OUTPUTS_DIR on a separate PVC), every phase this
    runner completes would sit in a tree nothing reads and the run would show
    'blocked' forever. Refuse loudly rather than produce that state."""
    outputs, native = _outputs_dir(), (ROOT / "outputs").resolve()
    if outputs != native:
        raise RuntimeError(
            "QF_OUTPUTS_DIR (%s) is not this repo's outputs/ (%s). The CLI runner "
            "writes artifacts relative to the repo root, so the dashboard would "
            "never see them. Point QF_OUTPUTS_DIR at %s (or unset it) to enable "
            "the runner." % (outputs, native, native))


# A checkout's own caches and environments: never copied (a run builds its own).
_COPY_SKIP = shutil.ignore_patterns(".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
                                    ".ruff_cache", ".tox")


def _private_checkouts(tmpdir, env, names):
    """{variable: a writable copy in tmpdir} for each checkout in `names` this run cannot write.

    /generate-tests writes its tests into the tests repo's checkout and collects
    them there, which runs the repo's conftest.py. A run container mounts the
    shared checkouts read-only (issue 213): code a run left in one would run
    in a later run, with that person's credentials. So such a run gets its own
    copy, gone with the run. A checkout the run can write (a laptop) is used in
    place, as before. The copy has no virtualenv: one in a shared checkout may
    be a run's leftover, so collection builds its own (`uv run`)."""
    out = {}
    for name in names:
        src = env.get(name, "")
        if not src or not os.path.isdir(src) or os.access(src, os.W_OK):
            continue
        dst = Path(tmpdir, "checkouts", name)
        shutil.copytree(src, dst, symlinks=True, ignore=_COPY_SKIP)
        for d, _, files in os.walk(dst):  # a read-only mount's modes come along with the files
            for p in [d] + [os.path.join(d, f) for f in files]:
                if not os.path.islink(p):
                    os.chmod(p, os.stat(p).st_mode | 0o200)
        out[name] = str(dst)
    return out


def _env_for(creds, isolate=False):
    """Subprocess env for the `claude`/`agent` CLI: the process's own env, with
    the calling user's Jira/GitHub/Cursor identity overlaid when given (a
    shared dashboard's runner has no identity of its own to fall back to —
    each run must carry the clicking user's MCP credentials, resolved by the
    ${VAR} placeholders in .mcp.json). creds=None leaves the ambient env
    untouched, which is what a local `python3 pipeline_runner.py run`
    invocation relies on. A dashboard run first loses the server secrets and,
    when isolate (a multi-user server), the pod's own identity — a blank field
    then stays blank instead of borrowing someone else's token.

    github_token goes to all three names: the GitHub MCP reads
    GITHUB_PERSONAL_ACCESS_TOKEN, the `gh` CLI the skills shell out to reads
    GH_TOKEN / GITHUB_TOKEN.

    cursor_api_key -> CURSOR_API_KEY only, never argv (fact C-1b, P0: argv is
    world-readable via /proc in a shared pod)."""
    env = os.environ.copy()
    if creds is not None:
        # ponytail: this strips the CHILD's env only. The dashboard keeps its own
        # secrets out of reach separately (ui._seal_server_secrets), but a run
        # in the dashboard's own container shares its UID and has a shell, so
        # it can still read another run's /proc/<pid>/environ. Run containers
        # (run_agent.py) close that; without them this ceiling stands.
        for var in _SERVER_SECRET_VARS + (_IDENTITY_VARS if isolate else ()):
            env.pop(var, None)
    for key, var in (("jira_username", "JIRA_USERNAME"), ("jira_token", "JIRA_API_TOKEN"),
                     ("github_token", "GITHUB_PERSONAL_ACCESS_TOKEN"),
                     ("github_token", "GH_TOKEN"), ("github_token", "GITHUB_TOKEN"),
                     ("cursor_api_key", "CURSOR_API_KEY"),
                     ("codex_api_key", "CODEX_API_KEY"),
                     ("enmaas_api_key", "ENMAAS_KEY")):
        val = (creds or {}).get(key)
        if val:
            env[var] = val
    return env


def _validated_adc(adc):
    """Return `adc` unchanged if it looks like an ADC/service-account JSON file,
    else raise ValueError. The message NEVER quotes the content — it is a Google
    refresh token, and ui.py persists str(e) on failure."""
    try:
        doc = json.loads(adc)
    except ValueError:
        raise ValueError(
            "Vertex credential is not valid JSON. Paste the whole contents of "
            "~/.config/gcloud/application_default_credentials.json (run "
            "`gcloud auth application-default login` first), not its path.")
    if not isinstance(doc, dict) or "type" not in doc:
        raise ValueError(
            "Vertex credential is JSON but not an ADC file (no \"type\" field). "
            "Re-run `gcloud auth application-default login` and paste the file "
            "it writes.")
    return adc


# $ per 1M tokens: (input, cached-input read, cache write, output).
# OpenAI: standard tier, short context (developers.openai.com/api/docs/pricing);
# a model with no listed cache-write price is charged its input price.
# Anthropic: first-party list prices, cache write 1.25x / read 0.1x of input
# except where Anthropic lists otherwise. Vertex bills Claude through Google and
# may differ, so the Claude CLI's own total_cost_usd always wins when present.
# Checked 2026-09-27. ponytail: a hand-kept table; an unknown model prices as
# None (the dashboard then shows tokens only) rather than a guess. OpenAI rows
# checked 2026-10-14.
MODEL_PRICES = {
    "gpt-6.1-sol": (2.0, 0.1, 2.5, 10.0),
    "gpt-6-sol": (2.0, 0.2, 2.5, 10.0),
    "gpt-6-luna": (0.1, 0.01, 0.125, 0.5),
    "gpt-6-astra": (10.0, 1.0, 12.5, 50.0),
    "gpt-5.6-sol": (4.0, 0.4, 5.0, 20.0),
    "gpt-5.6-terra": (2.0, 0.2, 2.5, 12.0),
    "gpt-5.6-luna": (0.2, 0.02, 0.25, 1.2),
    "gpt-5.5": (5.0, 0.5, 5.0, 30.0),
    "gpt-5.2": (1.75, 0.175, 1.75, 14.0),
    "gpt-5-codex": (1.25, 0.125, 1.25, 10.0),
    "gpt-5": (1.25, 0.125, 1.25, 10.0),
    "gpt-4.1": (2.0, 0.5, 2.0, 8.0),
    # Red Hat EnMaaS hosted open-weight models: no usage cost.
    "rits/zai-org/glm-5-3": (0.0, 0.0, 0.0, 0.0),
    "rits/deepseek-ai/deepseek-v4.1-flash-1017": (0.0, 0.0, 0.0, 0.0),
    "rits/meta-models/muse-spark-open-816b-a42b-nvfp4": (0.0, 0.0, 0.0, 0.0),
    "claude-fable-5-1": (10.0, 0.25, 12.5, 50.0),
    "claude-fable-5": (10.0, 1.0, 12.5, 50.0),
    "claude-opus-5-5": (4.0, 0.2, 5.0, 20.0),
    "claude-opus-5": (5.0, 0.5, 6.25, 25.0),
    "claude-opus-4-8": (5.0, 0.5, 6.25, 25.0),
    "claude-opus-4-7": (5.0, 0.5, 6.25, 25.0),
    "claude-opus-4-6": (5.0, 0.5, 6.25, 25.0),
    "claude-opus-4-5": (5.0, 0.5, 6.25, 25.0),
    "claude-opus-4-1": (15.0, 1.5, 18.75, 75.0),
    "claude-opus-4": (15.0, 1.5, 18.75, 75.0),
    "claude-sonnet-5": (2.0, 0.2, 2.5, 10.0),
    "claude-sonnet-4-6": (3.0, 0.3, 3.75, 15.0),
    "claude-sonnet-4-5": (3.0, 0.3, 3.75, 15.0),
    "claude-sonnet-4": (3.0, 0.3, 3.75, 15.0),
    "claude-haiku-4-5": (1.0, 0.1, 1.25, 5.0),
}


def _price(model):
    """MODEL_PRICES row for a model id as the CLIs report it: Vertex's
    `claude-sonnet-4@20250514`, a dated `claude-sonnet-4-20250514`, the
    `[1m]` context suffix and Cursor-style dots all resolve to the base id."""
    m = (model or "").strip().lower()
    m = re.sub(r"\[.*?\]$", "", m.split("@")[0])
    m = re.sub(r"-\d{8}$", "", m)
    return MODEL_PRICES.get(m) or MODEL_PRICES.get(m.replace(".", "-"))


def usage_cost(model, *, uncached=0, cache_read=0, cache_write=0, output=0):
    """Dollar cost of one token breakdown, or None for an unpriced model."""
    p = _price(model)
    if not p:
        return None
    return round((uncached * p[0] + cache_read * p[1] + cache_write * p[2]
                  + output * p[3]) / 1e6, 4)


def _codex_cost(model, u):
    """Codex usage counts cached and cache-written tokens INSIDE input_tokens
    (measured on a rollout: 41228 input = 20309 cached + 20913 written + 6)."""
    cached = u.get("cached_input_tokens") or 0
    written = u.get("cache_write_input_tokens") or 0
    return usage_cost(model, uncached=max((u.get("input_tokens") or 0) - cached - written, 0),
                      cache_read=cached, cache_write=written,
                      output=u.get("output_tokens") or 0)


# jira/phase -> the Codex sessions dir of the run in flight, so the dashboard's
# status poll can read Codex's running token totals (see live_usage). Same
# process as ui.py; entries exist only while a run does.
_LIVE_CODEX_SESSIONS = {}


def live_usage(jira_id, phase, stream_text):
    """Running {"cost_usd", "tokens", "model"} for a phase in flight.

    Claude: every assistant event carries its API call's usage; one call is
    split across several events that share a message id, so each id counts
    once. Codex: its --json stream reports usage only at the end of the turn,
    but its session file logs a cumulative token_count after every model call.
    An estimate from list prices — the final figure replaces it when the run
    ends. Empty dict when nothing is known yet."""
    sessions = _LIVE_CODEX_SESSIONS.get(f"{jira_id}/{phase}")
    if sessions:
        total, model = None, None
        for f in sorted(Path(sessions).rglob("*.jsonl"), key=lambda f: f.stat().st_mtime):
            for line in f.read_text(errors="replace").splitlines():
                if '"token_count"' not in line and '"turn_context"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                pl = ev.get("payload") or {}
                if ev.get("type") == "turn_context":
                    model = pl.get("model") or model
                elif pl.get("type") == "token_count":
                    total = ((pl.get("info") or {}).get("total_token_usage")) or total
        if not total:
            return {}
        model = model or _LIVE_CODEX_SESSIONS.get(f"{jira_id}/{phase}#model")
        return {"cost_usd": _codex_cost(model, total), "model": model,
                "tokens": (total.get("input_tokens") or 0) + (total.get("output_tokens") or 0)}
    calls = {}
    for line in stream_text.splitlines():
        if '"usage"' not in line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = ev.get("message") or {}
        if ev.get("type") == "assistant" and msg.get("usage"):
            calls[msg.get("id") or len(calls)] = (msg.get("model"), msg["usage"])
    if not calls:
        return {}
    cost, tokens = 0.0, 0
    for model, u in calls.values():
        c = usage_cost(model, uncached=u.get("input_tokens") or 0,
                       cache_read=u.get("cache_read_input_tokens") or 0,
                       cache_write=u.get("cache_creation_input_tokens") or 0,
                       output=u.get("output_tokens") or 0)
        cost = None if c is None or cost is None else cost + c
        tokens += sum(u.get(k) or 0 for k in ("input_tokens", "output_tokens",
                                             "cache_read_input_tokens",
                                             "cache_creation_input_tokens"))
    return {"cost_usd": None if cost is None else round(cost, 4), "tokens": tokens}


# Phases whose instructions trace code with LSP (regression-analyzer in the
# STP, lsp-tracer/feature-finder in codegen).
_LSP_PHASES = {"stp", "codegen"}
# First marker found wins. A repo with both (a Go operator with a Python test
# folder) gets the first; ponytail: one server per repo, add a second entry
# per language if mixed repos need both.
_LSP_SERVERS = (("go.mod", "go", ["gopls"]),
                ("Cargo.toml", "rust", ["rust-analyzer"]),
                ("pom.xml", "java", ["jdtls", "-data", "{data}"]),
                ("build.gradle", "java", ["jdtls", "-data", "{data}"]),
                ("build.gradle.kts", "java", ["jdtls", "-data", "{data}"]),
                ("pyproject.toml", "python", ["pyright-langserver", "--stdio"]),
                ("setup.py", "python", ["pyright-langserver", "--stdio"]),
                ("requirements.txt", "python", ["pyright-langserver", "--stdio"]),
                ("tsconfig.json", "typescript", ["typescript-language-server", "--stdio"]),
                ("package.json", "javascript", ["typescript-language-server", "--stdio"]),
                # clangd indexes only what a compile database lists; a repo
                # without one (just CMakeLists.txt) answers nothing.
                ("compile_commands.json", "c", ["clangd"]))


def _lsp_bridge_servers(env=None):
    """{name: mcp-language-server argv} — one language server per checkout:
    each *_REPO_PATH the run's environment points at a directory with a
    language marker from _LSP_SERVERS. The bridge roots the server at the repo,
    so cross-file references work; Claude Code's own LSP tool is rooted at the
    run's cwd (/app) and returned same-file references only (verified in the
    image for Python, Rust and Java). Empty when the bridge is not installed."""
    if not shutil.which("mcp-language-server"):
        return {}
    def found(root):
        return next(((m, s) for m, _, s in _LSP_SERVERS
                     if (root / m).exists() and shutil.which(s[0])), None)

    servers = {}
    for var, path in sorted((os.environ if env is None else env).items()):
        if not var.endswith("_REPO_PATH") or not path or not Path(path).is_dir():
            continue
        base = "lsp_" + re.sub(r"[^a-z0-9]+", "_", var[:-len("_REPO_PATH")].lower()).strip("_")
        # A repo with no marker at its root (several Go modules side by side,
        # e.g. maas-api/ and maas-controller/): one server per module directory.
        hit = found(Path(path))
        roots = [(base, Path(path), hit)] if hit else [
            (base + "_" + re.sub(r"[^a-z0-9]+", "_", d.name.lower()).strip("_"), d, found(d))
            for d in sorted(Path(path).iterdir()) if d.is_dir() and not d.name.startswith(".")]
        for name, root, hit in roots:
            if not hit:
                continue
            server = hit[1]
            # jdtls keeps its index in a -data dir; one per repo, outside it.
            extra = [a.replace("{data}", str(Path(tempfile.gettempdir(), "qf-jdtls", name)))
                     for a in server[1:]]
            servers[name] = ["--workspace", str(root), "--lsp", server[0]] + (["--"] + extra if extra else [])
    return servers


# The bridge also offers edit_file and rename_symbol; runs only read.
_LSP_BRIDGE_TOOLS = ("definition", "references", "hover", "diagnostics")


# Seconds one bridge call may take. Measured on a large Go repo: a cold gopls
# definition 8s, references 1s; the patched bridge exits when its server dies,
# so this only bounds a server that is alive but stuck.
_LSP_TOOL_TIMEOUT = 120


# Language servers whose on-disk cache a later process reuses, so loading a
# checkout once makes every later run's first lookup fast. Measured for gopls on
# a large Go repo (#233): first definition 33s cold, 5s on a warm cache.
_LSP_WARM_SERVERS = ("gopls",)


def warm_lsp(env=None, stop=lambda: False, skip=(), timeout=600):
    """Load each such checkout into its language server once, through the bridge
    as a run starts it, so the server's cache is warm before a run needs it.
    A deployment calls this while idle: a new pod starts with an empty cache,
    and a run's first lookup then competes with everything else the run starts
    (#233: it passed _LSP_TOOL_TIMEOUT). `stop()` true ends the current load
    (a run started, memory is short). Returns {server: seconds | "stopped" |
    "error: ..."} for the servers not in `skip`."""
    env = dict(os.environ if env is None else env)
    out = {}
    for name, args in _lsp_bridge_servers(env).items():
        if name in skip or args[args.index("--lsp") + 1] not in _LSP_WARM_SERVERS:
            continue
        out[name] = "stopped" if stop() else _warm_bridge(args, env, stop, timeout)
    return out


def _warm_bridge(args, env, stop, timeout):
    """One lookup by symbol name through the bridge: the server loads the
    workspace to answer it, whatever the answer is."""
    import queue
    import signal
    import threading
    import time

    proc = subprocess.Popen(["mcp-language-server"] + list(args), env={**env, **_bridge_env(args)},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    replies = queue.Queue()
    threading.Thread(target=lambda: [replies.put(line) for line in proc.stdout], daemon=True).start()
    started = time.time()
    try:
        for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                        "protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "qualityflow-warm", "version": "0"}}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "definition", "arguments": {"symbolName": "main"}}}):
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        while time.time() - started < timeout:
            if stop():
                return "stopped"
            try:
                reply = json.loads(replies.get(timeout=0.5))
            except queue.Empty:
                if proc.poll() is not None:
                    return "error: the bridge exited"
                continue
            except ValueError:
                continue
            if isinstance(reply, dict) and reply.get("id") == 2:
                return round(time.time() - started, 1)
        return f"error: no reply in {timeout}s"
    except OSError as exc:
        return f"error: {exc}"
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the bridge and its language server
        except OSError:
            pass


def _bridge_env(cmd):
    """The patched bridge (deploy/mcp-language-server.patch) opens workspace
    files only when asked: typescript-language-server needs them open, and for
    pyright and gopls opening them all is what hung the calls."""
    # MCP_LSP_READONLY (same patch): no edit_file/rename_symbol, for clients
    # that can't leave a server's tools out themselves (Cursor).
    return {"MCP_LSP_READONLY": "1",
            **({"MCP_LSP_PRELOAD": "1"} if "typescript-language-server" in cmd else {})}


def _codex_lsp_args(env=None):
    """Codex has no LSP tool: the bridge servers, as `-c` overrides, so the
    project's .codex/config.toml stays static."""
    args = []
    for name, cmd in _lsp_bridge_servers(env).items():
        args += ["-c", f'mcp_servers.{name}.command="mcp-language-server"',
                 "-c", f"mcp_servers.{name}.args={json.dumps(cmd)}",
                 "-c", f"mcp_servers.{name}.enabled_tools={json.dumps(list(_LSP_BRIDGE_TOOLS))}",
                 "-c", f"mcp_servers.{name}.startup_timeout_sec=120",
                 "-c", f"mcp_servers.{name}.tool_timeout_sec={_LSP_TOOL_TIMEOUT}"]
        for k, v in _bridge_env(cmd).items():
            args += ["-c", f'mcp_servers.{name}.env.{k}="{v}"']
    return args


def _cursor_lsp_home(tmpdir, env=None):
    """Cursor has no flag for extra MCP servers: it reads ~/.cursor/mcp.json
    (plus the project's .cursor/mcp.json). So a Cursor run gets a HOME of its
    own that links back to everything in the real one (caches, git and gh
    config, Cursor's login and settings) except ~/.cursor/mcp.json, which is
    the person's own servers plus the LSP bridges. Returns the env to add,
    {} when there is no bridge (the run keeps the real HOME). Without this,
    every Cursor run had no LSP and its STP said "partial analysis"."""
    servers = _lsp_bridge_servers(env)
    if not servers:
        return {}
    real, home = Path.home(), Path(tmpdir, "cursor-home")
    (home / ".cursor").mkdir(parents=True)
    for p in real.iterdir():
        if p.name != ".cursor":
            (home / p.name).symlink_to(p)
    own = {}
    if (real / ".cursor").is_dir():
        for p in (real / ".cursor").iterdir():
            if p.name != "mcp.json":
                (home / ".cursor" / p.name).symlink_to(p)
        try:
            own = json.loads((real / ".cursor" / "mcp.json").read_text()).get("mcpServers") or {}
        except (OSError, ValueError, AttributeError):
            own = {}
    own.update({n: {"command": "mcp-language-server", "args": cmd, "env": _bridge_env(cmd)}
                for n, cmd in servers.items()})
    (home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": own}))
    # Cursor's own config and login stay where they were.
    return {"HOME": str(home), "CURSOR_CONFIG_DIR": os.environ.get("CURSOR_CONFIG_DIR") or str(real / ".cursor")}


def _claude_lsp_args(tmpdir, env=None):
    """Claude runs keep the LSP plugins (symbols, hover, call hierarchy) and
    also get the bridge servers for cross-file references: an extra
    --mcp-config (added to .mcp.json, not replacing it), write tools denied."""
    servers = _lsp_bridge_servers(env)
    if not servers:
        return []
    cfg = Path(tmpdir, "lsp-mcp.json")
    cfg.write_text(json.dumps({"mcpServers": {
        n: {"command": "mcp-language-server", "args": cmd, "env": _bridge_env(cmd)}
        for n, cmd in servers.items()}}))
    # `=` form: both options take a variable number of values.
    return [f"--mcp-config={cfg}", "--disallowedTools=" + ",".join(
        f"mcp__{n}__{t}" for n in servers for t in ("edit_file", "rename_symbol"))]


def _codex_prompt(command, jira_id, flags="", lsp_servers=()):
    """Adapt a QualityFlow slash-command workflow for Codex exec.

    QualityFlow's canonical command files are written for Claude Code and
    refer to Claude-only Skill/Task primitives. Codex can still use the same
    repo contract, but must read the referenced files directly and execute the
    instructions with its own shell/file/MCP tools.

    lsp_servers names the run's LSP bridges. Models whose Codex catalog entry
    defers MCP tools behind tool search (gpt-6.1-sol: supports_search_tool,
    code_mode_only) don't see them up front; without their names a run once
    declared "no lsp_* MCP tools are registered" and fell back to text search
    with three bridges running (#211).
    """
    bridges = (
        "This run starts these LSP MCP servers: " + ", ".join(sorted(lsp_servers)) + ". If their "
        "definition/references/hover tools are not in your tool list, find them with tool search "
        "before deciding there are none. " + LSP_GUIDANCE + " "
        if lsp_servers else "")
    return (
        f"Run the QualityFlow phase `{command}` for Jira ticket `{jira_id}`"
        + (f" with the command arguments `{jira_id}{flags}` ($ARGUMENTS)" if flags else "") + ". "
        f"Read `commands/{command}.md` and every agent/skill/document it references. "
        "Treat those files as the source of truth for the workflow and artifact "
        "format. This is an execution task, not a request for a plan: perform the "
        "Jira/GitHub lookups, create or update the required files under the normal "
        f"outputs/{jira_id}/ tree, run the phase's checks, and leave the deliverable "
        "on disk. When the instructions mention Claude Code Skill or Task tools, "
        "replace those calls by directly reading and following the referenced "
        "SKILL.md/agent files. When they say to use the LSP tool, use the "
        "`lsp_*` MCP servers' definition/references/hover tools instead (one per "
        "checked-out repo, named after its *_REPO_PATH variable); when there is "
        "none, follow the instructions' no-LSP fallback and say so. "
        + bridges +
        "Never change which commit a checkout is on (no checkout, switch, pull, reset or "
        "stash in a *_REPO_PATH checkout): read the code as it is, and say so when what "
        "you need is not there. "
        "Never print environment variable values: check a credential is set "
        "with `test -n`, not `env` or `echo` (the run's output is stored). "
        "Do not rewrite source code or invent a parallel "
        "artifact layout. Finish with a concise summary of what was written and "
        "the workflow verdict."
    )


_RUNTIMES = ("claude", "cursor", "codex", "enmaas")
# EnMaaS (Red Hat's AI gateway) runs the Codex CLI with the gateway as its
# model provider (OpenAI Responses API, the run's own ENMAAS_KEY).
_ENMAAS_BASE_URL = "https://api.enmaas.devshift.net"
_ENMAAS_DEFAULT_MODEL = "rits/zai-org/glm-5-3"
# Hosted open-weight models: id -> (label, context window), from the EnMaaS page.
ENMAAS_HOSTED = {
    "rits/zai-org/glm-5-3": ("GLM 5.3", 1_000_000),
    "rits/deepseek-ai/DeepSeek-V4.1-Flash-1017": ("DeepSeek V4.1 Flash", 1_048_576),
    "rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4": ("Muse Spark", 1_048_576),  # the gateway's max_model_len
}


def enmaas_model_catalog():
    """Codex's bundled model catalog plus the EnMaaS hosted models, or None
    without a working `codex`. The hosted models are served by vLLM, which
    rejects grammar (freeform) tools such as Codex's apply_patch, so their
    entries use direct tools only (the EnMaaS page's recipe, from gpt-5.5)."""
    try:
        out = subprocess.run(["codex", "debug", "models", "--bundled"], capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, timeout=20).stdout
        models = json.loads(out)["models"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    base = next((m for m in models if m.get("slug") == "gpt-5.5"), None)
    if base is None:
        return None
    return {"models": models + [
        dict(base, slug=mid, display_name=f"{label} (EnMaaS)", auto_review_model_override=mid,
             apply_patch_tool_type=None, tool_mode="direct", supports_search_tool=False,
             input_modalities=["text"], context_window=ctx, max_context_window=ctx)
        for mid, (label, ctx) in ENMAAS_HOSTED.items()]}


def _enmaas_codex_args(tmpdir):
    """`codex exec` overrides that make EnMaaS the run's model provider."""
    url = (os.environ.get("QF_ENMAAS_BASE_URL") or _ENMAAS_BASE_URL).rstrip("/") + "/v1"
    args = []
    for kv in ('model_provider="enmaas"', 'model_providers.enmaas.name="EnMaaS"',
               f'model_providers.enmaas.base_url="{url}"',
               'model_providers.enmaas.env_key="ENMAAS_KEY"',
               'model_providers.enmaas.wire_api="responses"',
               "model_providers.enmaas.requires_openai_auth=false",
               "model_providers.enmaas.supports_websockets=false",
               'web_search="disabled"'):  # hosted models do not run built-in tools
        args += ["-c", kv]
    catalog = enmaas_model_catalog()
    if catalog:
        path = Path(tmpdir, "enmaas-models.json")
        path.write_text(json.dumps(catalog))
        args += ["-c", f'model_catalog_json="{path}"']
    return args


def default_runtime():
    """The runtime a run gets when none (or an unknown one) is given:
    QF_RUNNER_DEFAULT_RUNTIME if it names a runtime, else "codex"."""
    r = os.environ.get("QF_RUNNER_DEFAULT_RUNTIME", "").strip()
    return r if r in _RUNTIMES else "codex"


def _git(path, *args):
    # Popen, not subprocess.run: tests stub run() to stand in for the CLI, and the
    # checkout guard is not part of the command they check.
    proc = subprocess.Popen(["git", "-C", str(path), *args], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
    try:
        out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _checkout_positions(env):
    """{checkout: (commit, branch or "")} for every git checkout a *_REPO_PATH names."""
    pos = {}
    for var, path in sorted((env or {}).items()):
        if var.endswith("_REPO_PATH") and path and Path(path).is_dir():
            head = _git(path, "rev-parse", "HEAD")
            if head.returncode == 0:
                pos[path] = (head.stdout.strip(), _git(path, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip())
    return pos


def _restore_checkouts(before, restore=True):
    """A run reads the team's checkouts; it must never move one (a CNV run once
    did `git checkout main && git pull` in a product checkout to read a merged
    PR). Every move becomes a warning, and the checkout goes back where it was,
    keeping local changes, unless the dashboard manages it (QF_REPOS_DIR: its
    sync resets clean checkouts every few minutes, so going back could undo that)."""
    notes = []
    for path, (commit, branch) in before.items():
        now = _checkout_positions({"X_REPO_PATH": path}).get(path)
        if not now or now == (commit, branch):
            continue
        what = f"the run moved the {path} checkout from {branch or commit[:9]} to {now[1] or now[0][:9]}"
        if not restore:
            notes.append(f"Warning: {what}.")
            continue
        if branch and now[1] == branch:
            back = _git(path, "reset", "--keep", commit)            # same branch, moved (pull)
        elif branch:
            back = _git(path, "checkout", "-q", branch)
            if back.returncode == 0 and _git(path, "rev-parse", "HEAD").stdout.strip() != commit:
                back = _git(path, "reset", "--keep", commit)
        else:
            back = _git(path, "checkout", "-q", "--detach", commit)
        notes.append(f"Warning: {what}; " + ("put it back." if back.returncode == 0
                     else "could not put it back: " + (back.stderr.strip().splitlines() or ["?"])[-1]))
    return notes


# A headless run ends when the agent's turn does: a subagent or command it left
# running in the background dies with the process, and the step comes back with
# no output. Claude Code may launch subagents in the background on its own (an
# STP run that handed the stp-orchestrator off ended "blocked", with no STP).
FOREGROUND_ONLY = ("This is a non-interactive run: it ends when your turn ends, and anything still "
                   "running in the background is lost. Run every subagent (Agent/Task tool) and every "
                   "shell command in the foreground: never set run_in_background, and wait for each "
                   "result before you continue or finish.")

# Given to a run that has LSP bridges (#233): on a large Go repo every hover
# (by file position) timed out at _LSP_TOOL_TIMEOUT while definition/references
# by symbol name answered in the same session.
LSP_GUIDANCE = ("On a Go repo, look symbols up with definition/references by name rather than "
                "hover by file position: a hover type-checks the file's whole package and can time "
                "out on a large repo. Do not retry a code-analysis call that timed out on the same "
                "server: carry on, and say which lookup is missing.")

# A sign-off line somebody filled in; a placeholder ("[Name/Date]"), "N/A" or "None" is not one.
_FILLED_SIGN_OFF_RE = re.compile(
    r"(\*(?:Sign-off(?: \([^)*\n]*\))?|PM/Lead Agreement):\*[ \t]*)(?!\[|n/?a\b|none\b)\S.*", re.I)


@contextlib.contextmanager
def _from_scratch(jira_id):
    """An stp run with --generate starts with none of the ticket's earlier STP
    in reach: a run that found one took it for its own unfinished draft and
    edited it, the product manager's dated sign-offs included. The files come
    back when the run leaves no new STP; the .previous-* copies always do.
    They wait in outputs/.aside-<ticket>-*, where a killed process leaves them:
    the dashboard's next start puts them back (put_back_set_aside)."""
    ticket = _outputs_dir() / jira_id
    old = [p for sub in ("stp", "reviews") for p in sorted((ticket / sub).glob("*"))
           if sub == "stp" or p.name.startswith((".previous", f"{jira_id}_stp_"))]
    aside = Path(tempfile.mkdtemp(prefix=f".aside-{jira_id}-", dir=_outputs_dir())) if old else None
    for p in old:
        (aside / p.parent.name).mkdir(exist_ok=True)
        os.rename(p, aside / p.parent.name / p.name)
    try:
        yield
    finally:
        _put_back(aside, ticket)


def _put_back(aside, ticket):
    """End of a --generate run: the earlier STP returns unless a new one was written."""
    plan = ticket / "stp" / f"{ticket.name}_test_plan.md"
    written = plan.is_file()
    if aside:
        for p in sorted(aside.glob("*/*")):
            back = ticket / p.parent.name / p.name
            if (p.name.startswith(".previous") or not written) and not back.exists():
                back.parent.mkdir(parents=True, exist_ok=True)
                os.rename(p, back)
        shutil.rmtree(aside, ignore_errors=True)
    if written:  # nobody has signed a plan that was just written
        text = plan.read_text(encoding="utf-8")
        blank = _FILLED_SIGN_OFF_RE.sub(r"\1[Name/Date]", text)
        if blank != text:
            plan.write_text(blank, encoding="utf-8")


def put_back_set_aside(outputs):
    """What a killed --generate run left in outputs/.aside-<ticket>-*, back in
    its ticket. Only when no run is going: the dashboard calls it as it starts."""
    for aside in Path(outputs).glob(".aside-*-*"):
        _put_back(aside, Path(outputs) / aside.name[len(".aside-"):].rsplit("-", 1)[0])


def run_phase(model, jira_id, phase, creds=None, runtime=None, isolate=False,
              rereview=False, generate=False):
    """Run one pipeline phase via Claude Code, Cursor, Codex, or EnMaaS.
    Returns {"output", "verdict", "progress", "usage", "model"}; raises on
    failure (ui.py shows str(e)).

    runtime: "claude", "cursor", "codex" or "enmaas" — absent/empty/unknown values fall
    back to default_runtime() ("codex" unless QF_RUNNER_DEFAULT_RUNTIME says
    otherwise), never an error (frozen decision 7).
    creds: optional {"jira_username", "jira_token", "github_token",
    "cursor_api_key", "codex_api_key", "enmaas_api_key", "gcp_adc"} — the identity this one run's MCP calls
    should use (see _env_for), plus, for the claude runtime, that person's own
    Vertex ADC JSON (see the TemporaryDirectory block below). Nothing in creds
    is logged, persisted, or put in argv.
    isolate: ui.py's verdict that this is a multi-user server — strip the pod's
    own identity and require the member's own Jira/GitHub (ui._members_isolated).
    rereview: a *_refine run on a document edited since its last review — the
    command re-reviews it first instead of fixing against pre-edit findings.
    generate: an stp run that writes a new STP even when the team already has
    one for the ticket (/stp-builder --generate), instead of importing theirs."""
    if runtime not in _RUNTIMES:
        runtime = default_runtime()
    if os.environ.get("QF_RUNNER", "").lower() != "cli":
        raise RuntimeError(
            "Dashboard runner is disabled. Set QF_RUNNER=cli and ensure the "
            "selected CLI + its deployed resources are present on this host. "
            "(Or run /%s %s from the CLI.)" % (_CMD.get(phase, phase), jira_id))
    _check_outputs_aligned()
    cmd = _CMD.get(phase)
    if not cmd:
        raise ValueError(f"No command mapping for phase {phase!r}")
    policy = load_policy(ROOT, jira_id)
    explicit_model = (model or os.environ.get({"claude": "QF_RUNNER_MODEL",
             "codex": "QF_RUNNER_CODEX_MODEL", "cursor": "QF_RUNNER_CURSOR_MODEL",
             "enmaas": "QF_RUNNER_ENMAAS_MODEL"}[runtime], ""))
    model = explicit_model or default_model(policy, phase, runtime)
    model_instruction = (f"\nExplicit user model choice: {json.dumps(explicit_model)}. "
                         "Preserve this choice for child agents; bypass automatic model defaults."
                         if explicit_model else "")
    # A dashboard "Request changes" is a refine run the review verdict alone
    # would not trigger (auto-refine only acts on critical findings), so it
    # tells the command to fix majors/minors too and read the reviewer notes.
    prompt = f"/{cmd} {jira_id}"
    if phase.endswith("_refine"):
        prompt += " --address-findings" + (" --rereview" if rereview else "")
    if phase == "stp" and generate:
        prompt += " --generate"

    from config.repository_overlay import for_ticket, scoped_environment
    repositories = for_ticket(ROOT, jira_id)
    repo_env = scoped_environment(repositories, os.environ) if repositories is not None else None

    if runtime not in ("codex", "enmaas"):
        prompt += model_instruction

    if runtime == "cursor":
        # ponytail: --approve-mcps + --trust assumed required headless (fact
        # C-1c). `agent --help` (audit-runs/.../E-01/raw/help.txt) confirms
        # both default to false ("Automatically approve all MCP servers
        # (default: false)" / "Trust the current workspace without prompting
        # (default: false)") — without them .cursor/mcp.json servers likely
        # never start and Jira/GitHub MCP calls would silently no-op, which
        # looks exactly like a clean successful run that did nothing. Still
        # UNVERIFIED end-to-end (no successful authenticated run captured
        # yet — E-01's only stream attempt hit "Authentication required").
        # Safer to over-approve on a single-tenant-per-team host (same call
        # as --dangerously-skip-permissions above) than to under-approve and
        # lose data silently. Verify: run once with vs without these two
        # flags on a ticket that needs a Jira lookup and diff the `progress`
        # tool_call names in the result — MCP tool names should appear either way.
        argv = ["agent", "-p", prompt,
                "--output-format", "stream-json", "--force",
                "--approve-mcps", "--trust"]
        # Model/env overrides and phase policy were resolved above.
        chosen_model = model or os.environ.get("QF_RUNNER_CURSOR_MODEL", "") or "cursor-grok-4.6-high"
        if chosen_model == "grok-4.6":
            chosen_model = "cursor-grok-4.6-high"
        argv += ["--model", chosen_model]
    elif runtime in ("codex", "enmaas"):
        # Codex's machine-readable exec stream is JSONL, which lets the
        # dashboard keep the same tail/progress contract as the other runners.
        # The prompt adapts the Claude-authored QualityFlow workflow to Codex's
        # own tools while retaining the repository's canonical artifacts.
        chosen_model = model or (_ENMAAS_DEFAULT_MODEL if runtime == "enmaas" else
                                 os.environ.get("QF_RUNNER_CODEX_MODEL", "") or "gpt-5.6-sol")
        # ponytail: the sandbox is off because Codex's Linux sandbox is bubblewrap,
        #   which needs unprivileged user namespaces; OpenShift denies them, so
        #   workspace-write dies with "bwrap: No permissions to create a new
        #   namespace" before any command runs. The pod is the boundary, same
        #   rationale as claude's --dangerously-skip-permissions below.
        #   Upgrade path: drop this if the runner ever leaves the container.
        sandbox = os.environ.get("QF_RUNNER_CODEX_SANDBOX", "") or "danger-full-access"
        argv = ["codex", "exec", "--json", "--ephemeral",
                "--sandbox", sandbox,
                "--skip-git-repo-check", "--model", chosen_model]
        if sandbox == "workspace-write":  # a laptop run: writes stay in the repo, gh/MCP still reach the network
            # Outside full access, exec rejects any MCP call that needs approval
            # ("approval policy is never"), so pre-approve the read-only LSP
            # bridges. A -c override on a server defined only in
            # .codex/config.toml fails ("invalid transport"), so GitHub and Jira
            # get their approval and read-only limits in that file instead.
            net = os.environ.get("QF_RUNNER_CODEX_NETWORK", "on") != "off"  # off: shell can't reach GitHub
            argv += ["-c", f"sandbox_workspace_write.network_access={'true' if net else 'false'}"]
            for name in (_lsp_bridge_servers(repo_env) if phase in _LSP_PHASES else ()):  # the bridges _codex_lsp_args starts
                argv += ["-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"']
        if phase in _LSP_PHASES:
            argv += _codex_lsp_args(repo_env)
        argv.append(_codex_prompt(cmd, jira_id, prompt[len(f"/{cmd} {jira_id}"):],
                                  _lsp_bridge_servers(repo_env) if phase in _LSP_PHASES else ())
                    + model_instruction)
    else:
        # stream-json emits per-step events for the progress list; --verbose is
        # required with it. Headless writes files + calls MCP tools and can't prompt,
        # so permissions must be skipped.
        # ponytail: --dangerously-skip-permissions — host is single-tenant per team.
        #   Upgrade path: ship a settings.json allowlist and drop this flag.
        argv = ["claude", "-p", prompt,
                "--output-format", "stream-json", "--verbose",
                "--dangerously-skip-permissions",
                "--append-system-prompt", FOREGROUND_ONLY]
        # Empty policy entries preserve the CLI session fallback.
        chosen_model = model or os.environ.get("QF_RUNNER_MODEL", "")
        if chosen_model:
            argv += ["--model", chosen_model]

    # Per-user Vertex identity: the pasted ADC becomes a file only this run can
    # name, pointed at by GOOGLE_APPLICATION_CREDENTIALS in the child's env
    # (never argv — /proc/<pid>/cmdline is world-readable). subprocess.run(env=)
    # REPLACES the child environment, so this overrides any pod-level shared
    # credential outright.
    # ponytail: TemporaryDirectory is stdlib's `finally` — the dir is 0700 and
    #   unique, and it is removed on normal exit, on FileNotFoundError, on
    #   TimeoutExpired and on any later raise. Ceiling: same-UID processes (a
    #   concurrent run's agent has a shell) can read both this 0600 file and
    #   /proc/<pid>/environ; the mode only stops a DIFFERENT uid. Real fix is a
    #   process/uid boundary per run (a Job per run) or serialized runs — not now.
    scratch = _from_scratch(jira_id) if phase == "stp" and generate else contextlib.nullcontext()
    with scratch, tempfile.TemporaryDirectory(prefix="qf-gac-") as tmpdir:
        env = _env_for(creds, isolate)
        if repositories is not None:
            env = scoped_environment(repositories, env)
        if phase == "codegen":
            from config.repository_overlay import tests_checkout_vars
            env.update(_private_checkouts(tmpdir, env, tests_checkout_vars(ROOT, jira_id)))
        # Per-user Vertex PROJECT, not just the per-user credential. The ADC
        # says who you are; the project in the request path says whose quota and
        # bill the call lands on. Leaving the project pod-wide meant every
        # person's run spent ONE project's budget no matter who clicked Run —
        # per-user identity with shared billing, which is not what "your own
        # key" means. Blank falls back to the pod's value (single-user laptop).
        for _k, _v in (("gcp_project", "ANTHROPIC_VERTEX_PROJECT_ID"),
                       ("gcp_region", "CLOUD_ML_REGION")):
            _val = ((creds or {}).get(_k) or "").strip()
            if runtime == "claude" and _val:
                env[_v] = _val
        adc = (creds or {}).get("gcp_adc")
        # Defense in depth for "nobody uses my key": a dashboard run (creds is a
        # dict) must bring its own Vertex credential; never inherit the pod's.
        # creds=None is the laptop CLI, which legitimately uses local gcloud ADC.
        if runtime == "claude" and creds is not None and not (adc or "").strip():
            raise ValueError("Vertex credential required for a Claude run — "
                             "paste your ADC JSON in Settings")
        if (runtime == "claude" and creds is not None
                and not ((creds or {}).get("gcp_project") or "").strip()):
            raise ValueError("Vertex project required for a Claude run — "
                             "set your own project id in Settings")
        # Same rule for Jira/GitHub on a multi-user server, where _env_for has
        # just stripped the pod's own identity: refuse here with the Settings
        # message rather than let MCP fail deep inside a 30-minute run.
        if creds is not None and isolate:
            if not (creds.get("jira_username") or "").strip() or not (creds.get("jira_token") or "").strip():
                raise ValueError("Jira credentials required for a dashboard run — "
                                 "paste your Jira email and API token in Settings")
            if not (creds.get("github_token") or "").strip():
                raise ValueError("GitHub token required for a dashboard run — "
                                 "paste your GitHub token in Settings")
            if runtime == "claude":
                # Transcripts, ~/.claude.json and session state would otherwise
                # land in the one HOME every member's run shares. Safe to start
                # empty: the image deploys agents/commands/skills project-scoped
                # (/app/.claude) and MCP in /app/.mcp.json (Containerfile), and
                # the pod's HOME is ephemeral, so every pod start already runs
                # from an empty config. Gone with tmpdir when the run ends.
                env["CLAUDE_CONFIG_DIR"] = str(Path(tmpdir, "claude"))
                Path(env["CLAUDE_CONFIG_DIR"]).mkdir(mode=0o700)
                # The image's prebuilt config: the LSP plugins installed and
                # enabled at user scope. Plugins enabled only in the repo's
                # .claude/settings.json are skipped as repo-authored, and a
                # plugin seed registers after the LSP manager has started with
                # 0 servers — both verified in the image's --debug-file log.
                template = os.environ.get("QF_CLAUDE_CONFIG_TEMPLATE", "")
                if template and Path(template).is_dir():
                    shutil.copytree(template, env["CLAUDE_CONFIG_DIR"], dirs_exist_ok=True)
            if runtime in ("codex", "enmaas"):
                # Keep Codex's auth/cache state per run. The API key itself is
                # supplied only through this child environment and never in
                # argv or a persisted pipeline state file.
                env["CODEX_HOME"] = str(Path(tmpdir, "codex"))
                Path(env["CODEX_HOME"]).mkdir(mode=0o700)
                # This CODEX_HOME is ours and dies with tmpdir, so let Codex
                # keep its session file: it is the only place running token
                # totals appear mid-turn (live_usage). Laptop runs keep
                # --ephemeral — their CODEX_HOME is the person's own.
                if "--ephemeral" in argv:
                    argv.remove("--ephemeral")
                _LIVE_CODEX_SESSIONS[f"{jira_id}/{phase}"] = Path(env["CODEX_HOME"], "sessions")
                _LIVE_CODEX_SESSIONS[f"{jira_id}/{phase}#model"] = chosen_model
                if runtime == "codex" and not (creds.get("codex_api_key") or "").strip():
                    raise ValueError("OpenAI API key required for a Codex run — "
                                     "paste it in Settings")
        if runtime == "enmaas":
            if not env.get("ENMAAS_KEY", "").strip():
                raise ValueError("EnMaaS key required for an EnMaaS run — "
                                 "paste it in Settings (or set ENMAAS_KEY)")
            argv[-1:-1] = _enmaas_codex_args(tmpdir)  # options go before the prompt
        if runtime == "cursor" and phase in _LSP_PHASES:
            env.update(_cursor_lsp_home(tmpdir, repo_env))
            if _lsp_bridge_servers(repo_env):
                argv[2] += "\n" + LSP_GUIDANCE  # the prompt
        if runtime == "claude" and phase in _LSP_PHASES:
            lsp_args = _claude_lsp_args(tmpdir, repo_env)
            if lsp_args:
                argv += lsp_args
                argv[argv.index("--append-system-prompt") + 1] += " " + LSP_GUIDANCE
            # Cap every MCP call so a stuck one fails instead of stalling the run.
            env.setdefault("MCP_TOOL_TIMEOUT", str(_LSP_TOOL_TIMEOUT * 1000))
        if runtime == "claude" and adc:
            adc_path = Path(tmpdir, "adc.json")
            adc_path.write_text(_validated_adc(adc))
            adc_path.chmod(0o600)
            env["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_path)
        stream_file = progress_path(jira_id, phase)
        stream_file.parent.mkdir(parents=True, exist_ok=True)
        positions = _checkout_positions(env)
        moved = []
        try:
            # stdout -> a file, not a pipe: the dashboard tails it while the
            # phase runs (see progress_path), and a timeout still leaves the
            # partial stream on disk instead of losing it with the pipe.
            with open(stream_file, "w") as _out:
                # stdin closed: with a non-tty stdin (cron, CI, a background
                # job) `codex exec` waits to read "additional input" from it.
                proc = subprocess.run(argv, cwd=str(ROOT), stdout=_out,
                                      stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                      text=True, timeout=_TIMEOUT, env=env)
            # Prefer what the child actually wrote; fall back to whatever the
            # CompletedProcess carries (a stubbed subprocess.run in tests).
            _streamed = stream_file.read_text(errors="replace")
            if _streamed or not proc.stdout:
                proc.stdout = _streamed or proc.stdout or ""
        except FileNotFoundError:
            if runtime == "cursor":
                raise RuntimeError(
                    "`agent` (Cursor CLI) not found on PATH — install it "
                    "(curl https://cursor.com/install -fsS | bash) or unset "
                    "QF_RUNNER to disable the dashboard runner.")
            if runtime in ("codex", "enmaas"):
                raise RuntimeError(
                    "`codex` (OpenAI Codex CLI) not found on PATH — install it or "
                    "unset QF_RUNNER to disable the dashboard runner.")
            raise RuntimeError("`claude` CLI not found on PATH — install it or unset "
                               "QF_RUNNER to disable the dashboard runner.")
        except subprocess.TimeoutExpired as exc:
            # ponytail: fact C-6 — a Feb-2026 report of `agent -p` hanging headless.
            # The existing timeout guard (shared with the claude path) is the only
            # mitigation; no cursor-specific retry/kill logic added.
            # Surface what the run HAD done before the wall: a timeout with no
            # trace is unactionable (measured 2026-09-09 — a 30-min cursor stall
            # left nothing in the pod log but the word "timed out").
            try:
                partial = stream_file.read_text(errors="replace")
            except OSError:
                partial = ""
            if not partial:
                partial = exc.stdout or ""
                if isinstance(partial, bytes):
                    partial = partial.decode("utf-8", "replace")
            try:
                steps, _, _, _ = _parse_stream(partial)
            except Exception:
                steps = []
            where = ", ".join(steps[-5:]) if steps else "no tool calls emitted"
            raise RuntimeError(_redact_secrets(
                f"/{cmd} {jira_id} timed out after {_TIMEOUT}s "
                f"(last steps: {where}; raise QF_RUNNER_TIMEOUT if the phase "
                "legitimately needs longer)"))
        finally:
            moved = _restore_checkouts(positions, restore=not os.environ.get("QF_REPOS_DIR"))
            for note in moved:
                print(note, file=sys.stderr)
            _LIVE_CODEX_SESSIONS.pop(f"{jira_id}/{phase}", None)
            _LIVE_CODEX_SESSIONS.pop(f"{jira_id}/{phase}#model", None)
            # The stream holds every command's output and stays on the PVC; a
            # run on cnv2 printed `env` lines for token variables (2026-10-08).
            _redact_file(stream_file)
    if proc.returncode != 0:
        # Surface the real error: the stream's final result text (which carries
        # pipeline errors) plus the stderr tail, not just whichever came last.
        _, final, _, _ = _parse_stream(proc.stdout)
        # Drop the CLI's benign "Opus N not available — using Opus M" downgrade
        # banner: it's a warning, not the failure, and masks the real reason.
        stderr_lines = [ln for ln in (proc.stderr or "").splitlines()
                        if "not available" not in ln or "using" not in ln]
        stderr_tail = "\n".join(stderr_lines).strip()[-400:]
        detail = " | ".join(p for p in (final.strip(), stderr_tail) if p and p != "Completed")
        expired = bool(_EXPIRED_CRED_RE.search(proc.stderr or "") or _EXPIRED_CRED_RE.search(detail))
        detail = _redact_secrets(detail)
        if expired:
            detail = f"{detail} — {_EXPIRED_CRED_HINT}" if detail else _EXPIRED_CRED_HINT
        raise RuntimeError(f"/{cmd} {jira_id} failed (exit {proc.returncode}): {detail or 'no output'}")

    progress, final_text, usage, model = _parse_stream(proc.stdout)
    if runtime in ("codex", "enmaas") and not model:
        # Codex's JSONL stream does not currently include the selected model in
        # every version's thread.started event; the argv value is authoritative
        # for the dashboard record in that case.
        model = chosen_model
    if runtime in ("codex", "enmaas") and usage and usage.get("cost_usd") is None:
        # Codex reports tokens, never dollars; price them so Codex runs get a
        # cost like Claude runs do (it was always "—" before).
        usage["cost_usd"] = _codex_cost(model, {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cache_read_input_tokens"),
            "cache_write_input_tokens": usage.get("cache_creation_input_tokens"),
            "output_tokens": usage.get("output_tokens")})
    limit = policy.get("max_cost_usd")
    cost = usage.get("cost_usd")
    if isinstance(limit, (int, float)) and isinstance(cost, (int, float)) and cost > limit:
        warning = f"Cost warning: {phase} recorded ${cost:.4f}, exceeding max_cost_usd=${limit:.4f}."
        print(warning, file=sys.stderr)
        progress.append(warning)
        final_text += "\n" + warning
    for note in moved:  # on the run's card and in its record (printed already)
        progress.append(note)
        final_text += "\n" + note
    # The success text is persisted too (pipeline_state.yaml "output").
    final_text = _redact_secrets(final_text)
    result = {"output": final_text, "verdict": _extract_verdict(final_text),
              "progress": progress, "usage": usage, "model": model}
    if phase in _LSP_PHASES:
        result["lsp"] = _lsp_calls(proc.stdout)
    return result


def _redact_file(path):
    """Best-effort: rewrite `path` with _redact_secrets applied."""
    try:
        text = Path(path).read_text(errors="replace")
        clean = _redact_secrets(text)
        if clean != text:
            Path(path).write_text(clean)
    except OSError:
        pass


def _lsp_calls(stdout):
    """{"ok": n, "failed": n} language-server calls in a run's stream: Codex's
    mcp_tool_call items on the lsp_* bridge servers, Cursor's completed
    mcpToolCall on them, Claude's LSP tool and
    mcp__lsp_* calls (a tool_result with is_error counts as failed). The
    dashboard's "No LSP regression analysis" caveat is set from this, not from
    words in the summary. A failed call is also recorded under "failed_on",
    {server: {"timeout"|"error": n}} (the bridge name without lsp_), so the
    caveat can say which repo's analysis is missing and why (#233)."""
    ok = failed = 0
    failed_on = {}
    claude_ids = {}

    def fail(server, detail):
        nonlocal failed
        failed += 1
        text = json.dumps(detail, default=str).lower()
        cause = "timeout" if "timed out" in text or "timeout" in text else "error"
        causes = failed_on.setdefault(str(server).removeprefix("lsp_"), {})
        causes[cause] = causes.get(cause, 0) + 1

    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        item = ev.get("item") or {}
        if (ev.get("type") == "item.completed" and item.get("type") == "mcp_tool_call"
                and str(item.get("server", "")).startswith("lsp_")):
            if item.get("status") == "completed" and not item.get("error"):
                ok += 1
            else:
                fail(item["server"], [item.get("error"), item.get("result")])
        call = (ev.get("tool_call") or {}).get("mcpToolCall") if (
            ev.get("type") == "tool_call" and ev.get("subtype") == "completed") else None
        if isinstance(call, dict) and str((call.get("args") or {}).get("providerIdentifier", "")).startswith("lsp_"):
            res = call.get("result") or {}
            if isinstance(res.get("success"), dict) and not res["success"].get("isError"):
                ok += 1
            else:
                fail(call["args"]["providerIdentifier"], res)
        msg = ev.get("message")   # a Codex error event's message is a string
        for block in (msg.get("content") if isinstance(msg, dict) else None) or []:
            if not isinstance(block, dict):
                continue
            name = str(block.get("name", ""))
            if block.get("type") == "tool_use" and (name == "LSP" or name.startswith("mcp__lsp_")):
                # mcp__lsp_<repo>__<tool>; Claude's own LSP tool names no repo
                claude_ids[block.get("id")] = name.split("__")[1] if name != "LSP" else "the LSP tool"
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in claude_ids:
                if block.get("is_error"):
                    fail(claude_ids[block["tool_use_id"]], block.get("content"))
                else:
                    ok += 1
    return {"ok": ok, "failed": failed, **({"failed_on": failed_on} if failed_on else {})}


def _parse_codex_stream(stdout):
    """Parse Codex `codex exec --json` JSONL into the dashboard contract."""
    progress, final, usage, model = [], "", {}, None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "thread.started":
            model = ev.get("model") or model
        item = ev.get("item") or {}
        item_type = item.get("type")
        if ev.get("type") == "item.started":
            if item_type == "command_execution":
                progress.append("command: " + (item.get("command") or "step"))
            elif item_type == "mcp_tool_call":
                progress.append(item.get("name") or "mcp_tool")
            elif item_type in ("file_change", "web_search", "plan_update"):
                progress.append(item_type)
        elif ev.get("type") == "item.completed" and item_type == "agent_message":
            final = item.get("text") or final
        elif ev.get("type") == "turn.completed":
            # Usage is per turn; sum them (an exec is normally one turn).
            u = ev.get("usage") or {}
            prev = usage or {}
            add = lambda k, src: ((prev.get(k) or 0) + (u.get(src) or 0)) or None  # noqa: E731
            usage = {
                "input_tokens": add("input_tokens", "input_tokens"),
                "output_tokens": add("output_tokens", "output_tokens"),
                "cache_creation_input_tokens": add("cache_creation_input_tokens", "cache_write_input_tokens"),
                "cache_read_input_tokens": add("cache_read_input_tokens", "cached_input_tokens"),
                "reasoning_output_tokens": add("reasoning_output_tokens", "reasoning_output_tokens"),
                "cost_usd": None,
                "duration_ms": None,
                "num_turns": (prev.get("num_turns") or 0) + 1,
            }
        elif ev.get("type") in ("error", "turn.failed"):
            error = ev.get("message") or ev.get("error") or "Codex execution failed"
            final = str(error)
    return progress, (final or "Completed"), usage, model


def _parse_stream(stdout):
    """stream-json = one JSON object per line. Collect tool-use names as progress
    steps, the final result text as output, the result event's cost/token/
    duration usage (dropping it was the cheapest lost observability in the repo),
    and the session model off the stream's first (system/init) event — the CLI
    can silently downgrade a requested model, so this is the only place that
    knows what actually ran.

    Schema-keyed to handle both backends (fact C-2): Claude Code puts tool
    calls inline in assistant.message.content[type=="tool_use"]; Cursor emits
    them as separate top-level tool_call events (subtype started/completed).
    Everything else — system.model, the terminal result.result text, and
    result.usage/total_cost_usd — uses the SAME keys on both backends, so no
    branch is needed there; a key simply absent on one backend's result event
    (e.g. Cursor has no total_cost_usd) yields None via .get(), which is the
    correct "no cost data" degrade, not a bug.
    ponytail: measured-on-docs-schema (Cursor CLI docs, no captured E-01
    sample was available when this was written — re-check
    audit-runs/RUN-2026-09-08-dual-runtime/E-01/stream.jsonl before trusting
    this in prod). The riskiest guess is the tool_call name fallback below:
    docs describe nested readToolCall/writeToolCall shapes without naming
    their fields, so a real event that doesn't carry a `function.name` falls
    back to a generic label derived from the *ToolCall key — cosmetic only,
    it can't break parsing, just makes the progress list less specific."""
    # Codex uses a distinct JSONL event vocabulary (`thread.*`, `item.*`,
    # `turn.*`). Detect it before entering the Claude/Cursor parser so the
    # existing schemas remain byte-for-byte compatible.
    if any(line.lstrip().startswith('{"type":"thread.') or
           line.lstrip().startswith('{"type": "thread.') for line in stdout.splitlines()):
        return _parse_codex_stream(stdout)

    progress, final, usage, model = [], "", {}, None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if model is None and t == "system" and ev.get("model"):
            model = ev["model"]
        if t == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    progress.append(block.get("name", "step"))
        elif t == "tool_call" and ev.get("subtype") == "started":
            # Cursor-only event type; Claude Code never emits it. "started"
            # only (not "completed") so a call isn't counted twice.
            tc = ev.get("tool_call") or {}
            name = (tc.get("function") or {}).get("name")
            if not name:
                keys = [k for k in tc if k.endswith("ToolCall")]
                name = keys[0][:-len("ToolCall")] if keys else "step"
            progress.append(name)
        elif t == "result":
            final = ev.get("result") or final
            # The CLI's terminal result event carries usage; keep the fields the
            # dashboard can persist for a per-run cost/latency record.
            u = ev.get("usage") or {}
            usage = {
                "input_tokens": u.get("input_tokens"),
                "output_tokens": u.get("output_tokens"),
                "cache_creation_input_tokens": u.get("cache_creation_input_tokens"),
                "cache_read_input_tokens": u.get("cache_read_input_tokens"),
                "cost_usd": ev.get("total_cost_usd"),
                "duration_ms": ev.get("duration_ms"),
                "num_turns": ev.get("num_turns"),
            }
    return progress, (final or "Completed"), usage, model



_LOG_CLIP = 2000  # characters of one command's output or tool result in a run log


def _clip(text, limit=_LOG_CLIP):
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} more characters)"


def _block_text(content):
    """A tool result's text: a string, or the text parts of a content list."""
    if isinstance(content, list):
        return "\n".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
    return content if isinstance(content, str) else json.dumps(content, default=str)


def _tool_line(name, args):
    args = args if isinstance(args, dict) else {}
    if args.get("command"):
        return f"$ {args['command']}" + (f"    # {args['description']}" if args.get("description") else "")
    if args.get("file_path") or args.get("path"):
        return f"[{name}] {args.get('file_path') or args.get('path')}"
    return f"[{name}] {_clip(json.dumps(args, default=str), 400)}"


def render_stream(raw):
    """A run's stream (Claude Code stream-json, Cursor's, or Codex JSONL) as a
    transcript a person can read: each command or tool call, its result clipped
    to _LOG_CLIP, the model's messages and the final result. The dashboard's
    run log link serves it (#223); lines it doesn't know are skipped."""
    out = []
    for line in (raw or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        item = ev.get("item") or {}
        if t == "system" and ev.get("subtype") == "init":
            out.append(f"== session started, model {ev.get('model', '?')}")
        elif t == "thread.started":
            out.append("== session started")
        elif t == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and b.get("text", "").strip():
                    out.append("> " + b["text"].strip().replace("\n", "\n> "))
                elif b.get("type") == "tool_use":
                    out.append(_tool_line(b.get("name", "tool"), b.get("input")))
        elif t == "user":
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    mark = "  [error] " if b.get("is_error") else "  "
                    out.append(mark + _clip(_block_text(b.get("content"))).replace("\n", "\n  "))
        elif t == "tool_call":  # Cursor
            tc = ev.get("tool_call") or {}
            key = next((k for k in tc if k.endswith("ToolCall")), None)
            body = tc.get(key) or {} if key else {}
            if ev.get("subtype") == "started":
                name = (tc.get("function") or {}).get("name") or (key or "tool")[:-len("ToolCall")]
                out.append(_tool_line(name, body.get("args") or (tc.get("function") or {}).get("arguments")))
            elif ev.get("subtype") == "completed" and body.get("result") is not None:
                out.append("  " + _clip(_block_text(body.get("result"))).replace("\n", "\n  "))
        elif t == "item.completed":  # Codex
            kind = item.get("type")
            if kind == "command_execution":
                out.append(f"$ {item.get('command', '')}")
                if item.get("aggregated_output"):
                    out.append("  " + _clip(item["aggregated_output"]).replace("\n", "\n  "))
                if item.get("exit_code") not in (None, 0):
                    out.append(f"  (exit {item['exit_code']})")
            elif kind == "mcp_tool_call":
                out.append(f"[{item.get('server', '?')}.{item.get('tool', '?')}] "
                           + _clip(json.dumps(item.get("arguments"), default=str), 400)
                           + f" -> {item.get('status', '?')}")
                if item.get("result") is not None:
                    out.append("  " + _clip(_block_text(item["result"])).replace("\n", "\n  "))
                if item.get("error"):
                    out.append(f"  [error] {_clip(_block_text(item['error']), 400)}")
            elif kind == "agent_message" and item.get("text"):
                out.append("> " + item["text"].strip().replace("\n", "\n> "))
            elif kind == "file_change":
                out.append("[file change] " + ", ".join(c.get("path", "?") for c in item.get("changes") or []))
        elif t == "error" or t == "turn.failed":
            out.append(f"[error] {_clip(_block_text(ev.get('message') or ev.get('error') or ev), 600)}")
        elif t == "result":
            out.append(f"== result: {ev.get('subtype', '')} after {ev.get('num_turns', '?')} turns")
            if ev.get("result"):
                out.append(_clip(_block_text(ev["result"]), 4000))
    return "\n".join(out) + "\n"

def _usage_extra(result):
    """The state fields worth persisting from a run_phase() result: usage +
    model only. Verdict is deliberately NOT written here — the slash command's
    own complete-phase --extra already records it, and the regex-extracted one
    must not overwrite it."""
    extra = {}
    if result.get("usage"):
        extra["usage"] = result["usage"]
    if result.get("model"):
        extra["model"] = result["model"]
    if result.get("lsp") is not None:
        extra["lsp"] = result["lsp"]
    return extra


def persist_usage(jira_id, phase, result):
    """Best-effort: attach usage/model to the phase the slash command already
    completed. A failure here must not fail the run — the artifacts exist;
    only the observability is lost (and we say so)."""
    extra = _usage_extra(result)
    if not extra:
        print("no usage in stream result — nothing to record", file=sys.stderr)
        return
    # "python3", not sys.executable: state.py's only dependency (pyyaml) lives
    # on the system interpreter documented in SKILL.md, not necessarily on
    # whatever interpreter happened to launch this script (e.g. a bare
    # `uv run python pipeline_runner.py` with no project manifest has neither).
    proc = subprocess.run(
        ["python3", str(ROOT / "skills" / "pipeline-state" / "state.py"),
         "record-usage", jira_id, phase, "--extra", json.dumps(extra)],
        cwd=str(ROOT), capture_output=True, text=True)
    if proc.returncode != 0:
        print("warning: usage not recorded: %s" % (proc.stderr or proc.stdout).strip(),
              file=sys.stderr)
    else:
        print(proc.stdout.strip())


# The per-ticket subdirs a team dashboard accepts on POST /api/outputs/{id}.
# Anything else under outputs/{id}/ (other {lang}-tests dirs, .previous/) is
# local-only. Keep in step with ui.py's upload allowlist.
_PUSH_SUBDIRS = ("stp", "std", "reviews", "state", "go-tests", "python-tests")


def build_archive(jira_id):
    """tar.gz of outputs/<ticket> in the type-first layout the dashboard's
    upload route accepts (stp/<ticket>/..., state/<ticket>/...). Returns
    (bytes, file_count); file_count 0 means there is nothing to ship."""
    import io
    import tarfile
    src = _outputs_dir() / jira_id
    buf, n = io.BytesIO(), 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for sub in _PUSH_SUBDIRS:
            base = src / sub
            if not base.is_dir():
                continue
            for f in sorted(p for p in base.rglob("*") if p.is_file()):
                rel = f.relative_to(base)
                if any(p.startswith(".previous") for p in rel.parts):  # .previous/ and .previous-{ts}/
                    continue
                tar.add(f, arcname="%s/%s/%s" % (sub, jira_id, rel.as_posix()))
                n += 1
    return buf.getvalue(), n


def push_outputs(jira_id, url, api_key):
    """Ship a ticket's artifacts (and its pipeline_state.yaml, which carries
    the recorded cost) to a team dashboard. Returns True on HTTP 2xx. Never
    raises — like persist_usage, the run already produced its artifacts
    locally; a push failure is reported, not fatal."""
    import urllib.error
    import urllib.request
    if not url:
        print("warning: no dashboard URL (--push / QF_DASHBOARD_URL) — not pushed", file=sys.stderr)
        return False
    if not api_key:
        print("warning: QUALITYFLOW_API_KEY not set — not pushed", file=sys.stderr)
        return False
    body, n = build_archive(jira_id)
    if not n:
        print("warning: nothing to push for %s under %s" % (jira_id, _outputs_dir() / jira_id),
              file=sys.stderr)
        return False
    req = urllib.request.Request(
        url.rstrip("/") + "/api/outputs/" + jira_id, data=body, method="POST",
        headers={"Content-Type": "application/gzip", "X-API-Key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            print("pushed %d file(s) for %s to %s (HTTP %s)" % (n, jira_id, url, resp.status))
            return True
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        print("warning: dashboard rejected the push (HTTP %s): %s" % (e.code, detail), file=sys.stderr)
    except (urllib.error.URLError, OSError) as e:
        print("warning: push to %s failed: %s" % (url, e), file=sys.stderr)
    return False


# Jira label trigger (`watch`). Dashboard-independent on purpose: any team can
# run it from cron, CI, a Kubernetes CronJob or the Fullsend runner, with the
# job's own Jira/GitHub/model credentials in its environment.
_CLAIM_LABEL = "qf-running"


def _trigger_jql(prefixes, label):
    projects = ", ".join('"%s"' % p for p in sorted(prefixes))
    return 'project in (%s) AND labels = "%s" ORDER BY created ASC' % (projects, label)


def _result_label(phase, verdict, produced):
    """The label a finished run leaves on its ticket, e.g. qf-stp-approved-with-findings."""
    if not produced:
        return "qf-%s-blocked" % phase
    return "qf-%s-%s" % (phase, (verdict or "done").lower().replace("_", "-"))


def _jira(method, path, body=None):
    """One Jira REST v2 call (works on Cloud and Server/DC) with the job's own
    credentials. Returns parsed JSON, or None for an empty body."""
    import base64
    import ssl
    import urllib.request
    base = os.environ["JIRA_URL"].rstrip("/")
    auth = base64.b64encode(("%s:%s" % (os.environ["JIRA_USERNAME"],
                                        os.environ["JIRA_API_TOKEN"])).encode()).decode()
    ctx = ssl.create_default_context()
    if os.environ.get("QF_JIRA_INSECURE_TLS", "").lower() in ("1", "true", "yes"):
        ctx.check_hostname = False  # same escape hatch as ui.py, for a self-signed internal Jira
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(
        base + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Basic " + auth, "Accept": "application/json",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def _search(jql, limit):
    import urllib.error
    import urllib.parse
    q = urllib.parse.urlencode({"jql": jql, "fields": "summary", "maxResults": limit})
    try:  # Jira Cloud retired /search for /search/jql; Server/DC only has /search
        found = _jira("GET", "/rest/api/2/search/jql?" + q)
    except urllib.error.HTTPError as e:
        if e.code not in (404, 410):
            raise
        found = _jira("GET", "/rest/api/2/search?" + q)
    return [i["key"] for i in (found or {}).get("issues", [])]


def _relabel(key, remove=(), add=()):
    ops = [{"remove": l} for l in remove] + [{"add": l} for l in add]
    _jira("PUT", "/rest/api/2/issue/%s" % key, {"update": {"labels": ops}})


def _comment(key, text):
    _jira("POST", "/rest/api/2/issue/%s/comment" % key, {"body": text})


def watch(label, limit, phase="stp", model="", push="", api_key="", dry_run=False, runtime=None):
    """One pass of the label trigger: run `phase` for up to `limit` tickets in
    the routed Jira projects that carry `label`, then report back on each.

    A ticket is taken off the queue before its run (label -> qf-running) so the
    next pass skips it, and ends with a result label (qf-stp-approved,
    qf-stp-needs-revision, qf-stp-imported when the team's own STP was pulled
    in, qf-stp-blocked, qf-stp-failed) and a comment linking the dashboard's
    public page for it (QUALITYFLOW_BASE_URL) when results were pushed.
    Re-adding `label` queues it again. Returns the number of failed runs.

    ponytail: the claim is not atomic, so two passes that overlap can both
    start the same ticket; schedule passes further apart than a run takes
    (or give the CI job a concurrency group) until that matters."""
    import yaml
    missing = [v for v in ("JIRA_URL", "JIRA_USERNAME", "JIRA_API_TOKEN") if not os.environ.get(v)]
    if missing:
        raise RuntimeError("the label trigger needs %s in its environment" % ", ".join(missing))
    routing = yaml.safe_load((ROOT / "config" / "routing.yaml").read_text()) or {}
    prefixes = {p for r in routing.get("routes", []) for p in (r.get("jira_prefixes") or [])}
    if not prefixes:
        raise RuntimeError("config/routing.yaml routes no Jira projects — nothing to watch")
    keys = _search(_trigger_jql(prefixes, label), limit)
    print("%d ticket(s) labelled %s: %s" % (len(keys), label, " ".join(keys) or "-"))
    if dry_run:
        return 0
    os.environ.setdefault("QF_RUNNER", "cli")
    failed = 0
    for key in keys:
        try:  # one ticket's Jira or run error never stops the rest of the pass
            failed += not _run_ticket(key, label, phase, model, push, api_key, runtime)
        except Exception as e:
            failed += 1
            print("%s: %s" % (key, _redact_secrets(str(e))), file=sys.stderr)
    return failed


def _imported_from(key, since):
    """Where the team's own STP came from when stp-builder imported it this run
    instead of writing one (it leaves {key}_stp_source.yaml), else None."""
    import yaml
    src = _outputs_dir() / key / "stp" / ("%s_stp_source.yaml" % key)
    if not src.exists() or src.stat().st_mtime < since - 1:  # 1s slack for coarse mtimes
        return None
    found = yaml.safe_load(src.read_text()) or {}
    return found.get("pull_request") or found.get("url") or "the team's design-docs repo"


def _results_line(key, pushed):
    # QUALITYFLOW_BASE_URL is the dashboard's public address; --push may be an
    # in-cluster one that nobody reading the ticket can open.
    base = os.environ.get("QUALITYFLOW_BASE_URL", "").rstrip("/")
    if pushed and base:
        return "Results: %s/#pipeline/%s" % (base, key)
    if pushed:
        return "Results were sent to the team dashboard."
    return "Results are in outputs/%s/ where the job ran." % key


def _run_ticket(key, label, phase, model, push, api_key, runtime=None):
    import time
    _relabel(key, remove=[label], add=[_CLAIM_LABEL])
    started = time.time()
    try:
        # ponytail: runtime only when set, so run_phase stand-ins keep working.
        result = run_phase(model, key, phase, **({"runtime": runtime} if runtime else {}))
    except Exception as e:
        _relabel(key, remove=[_CLAIM_LABEL], add=["qf-%s-failed" % phase])
        _comment(key, "QualityFlow could not run %s: %s\n\nAdd the %s label again to retry."
                 % (_CMD[phase], _redact_secrets(str(e))[:500], label))
        print("%s: qf-%s-failed" % (key, phase), file=sys.stderr)
        return False
    persist_usage(key, phase, result)
    produced = phase != "stp" or (_outputs_dir() / key / "stp" / ("%s_test_plan.md" % key)).exists()
    imported = _imported_from(key, started) if phase == "stp" and produced else None
    result_label = "qf-stp-imported" if imported else _result_label(phase, result.get("verdict"), produced)
    where = _results_line(key, bool(push) and push_outputs(key, push, api_key))
    cost = (result.get("usage") or {}).get("cost_usd")
    run = "model %s%s" % (result.get("model") or "default",
                          ", $%.2f" % cost if isinstance(cost, (int, float)) else "")
    _relabel(key, remove=[_CLAIM_LABEL], add=[result_label])
    if imported:
        text = ("QualityFlow found this ticket's STP in the team's design docs and imported it "
                "unchanged: %s\nNo new plan was generated (%s).\n%s" % (imported, run, where))
    else:
        text = "QualityFlow ran %s: %s (%s).\n%s" % (
            _CMD[phase], result.get("verdict") or ("done" if produced else "no output"), run, where)
    _comment(key, text)
    print("%s: %s" % (key, result_label))
    return True


# PR review loop (`review-loop`): the dashboard's Pull PR comments -> Request
# changes -> Push to PR, with nobody clicking. Dashboard-independent like
# `watch`; it works on the outputs/ tree QualityFlow opened the PRs from
# (outputs/<ticket>/state/pr_info.yaml), with the job's own credentials.
_AUTOFIX_TOGGLE = "pr_autofix"
_LOOP_MARKER = qf_pr.LOOP_MARKER
# A push makes the bot review again, so its findings alone get this many passes
# on one PR before a person gets it as it is. A person's comment starts the
# count over.
_BOT_ROUNDS = 10
# Whose comments may change a document with no person in between: the repo's
# owner, its org's members and its collaborators (author_association). The
# loop never reads anyone else's comment; it stays on the PR for a person.
_TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


class _Skip(Exception):
    """This PR is not one the loop may touch this pass; the message says why."""


def _local_doc(key, path):
    """Where a document on the PR lives in outputs/<key>/: the inverse of the
    paths Push to PR writes (stps/<folder>/<feature>.md in a design-docs repo,
    docs/qualityflow/<key>/{stp,std,reviews}/... otherwise). None for
    anything else, such as generated tests."""
    out = _outputs_dir() / key
    if re.fullmatch(r"stps/[^/]+/[^/]+\.md", path):  # the only one on its PR, named after the feature
        return out / "stp" / ("%s_test_plan.md" % key)
    m = re.fullmatch(r"docs/qualityflow/%s/(stp|std|reviews)/([^/]+)" % re.escape(key), path)
    return out / m.group(1) / m.group(2) if m else None


class _Bot(Exception):
    """No comments to address, but the review bot is not done with the PR:
    `step` is ask, wait, clean, silent or rounds (see _bot_step)."""
    def __init__(self, step, bot, pr, until=None, answered=()):
        super().__init__(step)
        self.step, self.bot, self.pr, self.until, self.answered = step, bot, pr, until, answered


def _review_plan(key, info, label, token, named=False):
    """What the loop would do for one recorded PR, or _Skip saying why not.
    `named`: a person asked for this ticket, which stands in for the toggle and the label.
    Local checks first, so a PR it may not touch costs no GitHub call."""
    out = _outputs_dir() / key
    if not named and not feature_toggles(ROOT, key).get(_AUTOFIX_TOGGLE):
        raise _Skip("%s is off for its project" % _AUTOFIX_TOGGLE)
    if not (out / "stp" / ("%s_test_plan.md" % key)).exists():
        raise _Skip("no STP in outputs/%s/stp/" % key)
    # The dashboard's rule for Request changes (_refuse_if_downstream_built).
    std_status = (((qf_pr.read_yaml(out / "state" / "pipeline_state.yaml").get("phases") or {})
                   .get("std") or {}).get("status"))
    if ((out / "std" / ("%s_test_description.yaml" % key)).exists()
            or std_status in ("completed", "in_progress", "awaiting_approval")):
        raise _Skip("an STD was already built from this STP; changing the STP would leave it "
                    "out of date (reset from STD first, or address the comments by hand)")
    pr = qf_pr.github_api("GET", "%s/repos/%s/pulls/%s" % (qf_pr.API, info["target_repo"], info["number"]), token)
    if pr.get("state") != "open":
        raise _Skip("the PR is %s" % ("merged" if pr.get("merged_at") else pr.get("state")))
    # A draft QualityFlow opened to wait for the bots is the loop's until it is ready.
    held = bool(info.get("draft") and pr.get("draft"))
    if not (held or named) and label not in [l.get("name") for l in pr.get("labels") or []]:
        raise _Skip("no %s label on the PR" % label)
    head = pr.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    if head.get("ref") != info["branch"] or not head_repo:
        raise _Skip("the PR's branch is not %s" % info["branch"])
    bots = review_bots(ROOT, key)
    comments = qf_pr.new_review_comments(lambda url: qf_pr.github_api("GET", url, token),
                                         info["target_repo"], info["number"],
                                         info.get("comments_pulled_at") or "", _TRUSTED, bots)
    api = lambda method, url, data=None: qf_pr.github_api(method, url, token, data)  # noqa: E731
    handed_over = info.get("bot_done") == head["sha"]
    if not comments and bots and not handed_over:
        states = {b: qf_pr.bot_review_state(api, info["target_repo"], info["number"], head["sha"], b,
                                            datetime.now(timezone.utc)) for b in bots}
        for step in ("ask", "wait", "silent"):
            for b, (state, until) in states.items():
                if state == step:
                    raise _Bot(step, b, pr, until)
        answered = []
        for b in bots:  # what a pass left open, or the bot did not accept
            threads, done = qf_pr.bot_threads(api, info["target_repo"], info["number"], b)
            comments += threads
            answered += done
        if not comments:
            raise _Bot("clean", ", ".join(bots), pr, answered=answered)
        comments.sort()
    if not comments:
        raise _Skip("no new review comments from the repo's owner, members or collaborators"
                    + (" or %s" % ", ".join(bots) if bots else ""))
    only_bots = all(login in bots for _, login, _ in comments)
    if only_bots and int(info.get("bot_rounds") or 0) >= _BOT_ROUNDS:
        if not handed_over:
            raise _Bot("rounds", ", ".join(bots), pr)
        raise _Skip("%s was already answered %d times; a person's comment starts it again" % (", ".join(bots), _BOT_ROUNDS))
    message = qf_pr.github_api("GET", "%s/repos/%s/git/commits/%s" % (qf_pr.API, head_repo, head["sha"]),
                               token).get("message") or ""
    if not message.startswith(qf_pr.COMMIT_PREFIX) and head["sha"] != info.get("connected_head"):
        raise _Skip("the branch has a commit QualityFlow did not make (%s %r); not building over it"
                    % (head["sha"][:7], message.splitlines()[0][:60] if message else ""))
    return {"url": pr.get("html_url") or info.get("url"), "repo": head_repo,
            "head": head["sha"], "comments": comments, "bots": bots, "only_bots": only_bots}


def _pr_comment(info, token, text):
    qf_pr.github_api("POST", "%s/repos/%s/issues/%s/comments" % (qf_pr.API, info["target_repo"], info["number"]),
                     token, {"body": "%s\n%s" % (_LOOP_MARKER, text)})


def _bot_step(info_file, info, b, token):
    """Ask the bot for its review, or hand the PR to people: mark the draft
    ready and say on the PR what the bot left. Returns what was done."""
    name = b.bot.replace("[bot]", "")
    if b.step == "wait":
        return "waiting for %s until %s" % (name, b.until.astimezone().strftime("%H:%M"))
    api = lambda method, url, data=None: qf_pr.github_api(method, url, token, data)  # noqa: E731
    if b.step == "ask":
        api("POST", "%s/repos/%s/issues/%s/comments" % (qf_pr.API, info["target_repo"], info["number"]),
            {"body": qf_pr.bot_ask(b.bot)})
        return "asked %s for a review" % name
    if b.pr.get("draft") and info.get("draft"):
        qf_pr.mark_ready(api, b.pr["node_id"])
    text = {"clean": "%s reviewed this version and has no open comments. Ready for review." % name,
            "silent": "%s did not answer three review requests, so this version has no review from it. "
                      "Ready for review." % name,
            "rounds": "%s still has comments after %d rounds of fixes, so a person has to decide on them. "
                      "Ready for review." % (name, _BOT_ROUNDS)}[b.step]
    if b.answered:
        text += "\nAnswered but not resolved: " + ", ".join(b.answered)
    _pr_comment(info, token, text)
    info["bot_done"] = b.pr["head"]["sha"]  # said once per version
    qf_pr.write_yaml(info_file, info)
    return "handed over to people (%s)" % b.step


def _reply_to_bots(key, info, plan, token):
    """Answer each review bot thread with what the refine recorded for it in
    <key>_pr_replies.yaml ([{url, reply}]). A thread with no answer there gets
    none, and a person's thread is never answered for them. Returns the count."""
    f = _outputs_dir() / key / "reviews" / ("%s_pr_replies.yaml" % key)
    rows = qf_pr.read_yaml(f).get("replies")
    asked = "\n".join(text for _, login, text in plan["comments"] if login in plan["bots"])
    n, errors = qf_pr.reply_in_threads(lambda method, url, data=None: qf_pr.github_api(method, url, token, data),
                                       info["target_repo"], info["number"], rows, asked, _LOOP_MARKER, _redact_secrets)
    for e in errors:
        print("%s: %s" % (key, e), file=sys.stderr)
    return n


def _address(key, info, plan, model, runtime, token, run=None):
    """Queue the comments as reviewer notes, refine the STP with them, commit
    what changed on the PR's branch and say so on the PR. True when the PR is
    up to date with them; False when a person has to step in. `run` stands in
    for run_phase and records the run itself (the dashboard's)."""
    out = _outputs_dir()
    comments = plan["comments"]
    n, people = len(comments), ", ".join(sorted({login for _, login, _ in comments}))
    pending = qf_pr.notes_path(out, key, "stp")
    waiting = [note["text"] for note in qf_pr.read_notes(pending)]  # a failed refine's notes are back on it
    for _, login, text in comments:
        if text.strip() not in waiting:
            qf_pr.append_note(pending, "@" + login, text)
    # The watermark moves before the run: a comment is never pulled twice,
    # even if the refine fails (its note then goes back on the queue).
    info["comments_pulled_at"] = max(comments[-1][0], info.get("comments_pulled_at") or "")
    info["bot_rounds"] = int(info.get("bot_rounds") or 0) + 1 if plan["only_bots"] else 0
    (out / key / "reviews" / ("%s_pr_replies.yaml" % key)).unlink(missing_ok=True)  # an earlier pass's answers
    info_file = out / key / "state" / "pr_info.yaml"
    qf_pr.write_yaml(info_file, info)
    queued = qf_pr.take_notes(pending, qf_pr.feedback_path(out, key, "stp"))
    # /push-pr records pushed_blobs but not always files: either names what is on the PR.
    docs = {p: _local_doc(key, p) for p in info.get("files") or info.get("pushed_blobs") or []}
    docs = {p: f for p, f in docs.items() if f and f.exists()}
    before = {p: f.read_text(errors="replace") for p, f in docs.items()}
    stp = out / key / "stp" / ("%s_test_plan.md" % key)
    stp_before = stp.read_text(errors="replace")
    stale = ((qf_pr.read_yaml(out / key / "state" / "pipeline_state.yaml").get("phases") or {})
             .get("stp") or {}).get("review_stale") is True
    try:
        # ponytail: runtime/rereview only when set, so run_phase stand-ins keep working.
        result = (run or run_phase)(model, key, "stp_refine", **({"runtime": runtime} if runtime else {}),
                           **({"rereview": True} if stale else {}))
    except Exception as e:
        qf_pr.requeue_notes(pending, queued)
        if not info.get("refine_failed"):  # once, not on every retry
            _pr_comment(info, token, "QualityFlow could not address %d new review comment(s) (from %s): %s\n\n"
                        "They stay queued as reviewer notes for the next refine." % (n, people, _redact_secrets(str(e))[:500]))
        info["refine_failed"] = True
        qf_pr.write_yaml(info_file, info)
        print("%s: refine failed: %s" % (key, _redact_secrets(str(e))), file=sys.stderr)
        return False
    if not run:
        persist_usage(key, "stp_refine", result)
    if info.pop("refine_failed", None):
        qf_pr.write_yaml(info_file, info)
    cost = (result.get("usage") or {}).get("cost_usd")
    ran = "/refine-stp %s --address-findings ran with them as reviewer notes: verdict %s (model %s%s)." % (
        key, result.get("verdict") or "not reported", result.get("model") or "default",
        ", $%.2f" % cost if isinstance(cost, (int, float)) else "")
    # A refine invalidates the decision made on the old STP, as Request changes does.
    reset = (stp.read_text(errors="replace") != stp_before
             and qf_pr.drop_gate_decision(out / key / "state" / "approvals.yaml", "stp"))
    changed = [{"path": p, "content": f.read_text(errors="replace")} for p, f in docs.items()
               if f.read_text(errors="replace") != before[p]]
    if not changed:
        _reply_to_bots(key, info, plan, token)
        _pr_comment(info, token, "QualityFlow read %d new review comment(s) (from %s). %s\n"
                    "The documents on this PR did not change, so nothing was pushed." % (n, people, ran))
        print("%s: refined, nothing to push" % key)
        return True
    paths = [f["path"] for f in changed]
    try:
        sha = qf_pr.commit_on_branch(
            plan["repo"], info["branch"], plan["head"], changed, info.get("pushed_blobs") or {},
            "%s address review comments for %s\n\nFiles:\n%s\n\n%d review comment(s) (from %s) handed "
            "to /refine-stp --address-findings as reviewer notes." % (qf_pr.COMMIT_PREFIX, key,
                                                       "\n".join("  - " + p for p in paths), n, people),
            token)
    except (qf_pr.EditedOnPR, RuntimeError) as e:
        why = ("%s was changed on the PR since QualityFlow pushed it" % e if isinstance(e, qf_pr.EditedOnPR)
               else "GitHub refused the commit (the branch may have moved): %s" % _redact_secrets(str(e))[:300])
        _pr_comment(info, token, "QualityFlow refined the STP for %d new review comment(s) (from %s) but did "
                    "not push it: %s. The refined STP is in outputs/%s/ where the job ran." % (n, people, why, key))
        print("%s: not pushed: %s" % (key, why), file=sys.stderr)
        return False
    info["pushed_blobs"] = {**(info.get("pushed_blobs") or {}),
                            **{f["path"]: qf_pr.git_blob_sha(f["content"]) for f in changed}}
    info["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    qf_pr.write_yaml(info_file, info)
    _reply_to_bots(key, info, plan, token)  # after the push: "fixed" is true by now
    _pr_comment(info, token, "QualityFlow took %d new review comment(s) (from %s). %s\n"
                "Commit %s updates %s.%s\nA comment it did not apply is listed, with the reason, in "
                "outputs/%s/reviews/%s_stp_refinement_log.md where the job ran."
                % (n, people, ran, sha[:7], ", ".join(paths),
                   " The STP's approval was reset: it needs a new one." if reset else "", key, key))
    print("%s: pushed %s to %s" % (key, sha[:7], plan["url"]))
    return True


def bot_pass(key, token, address):
    """One step of the loop for one ticket, on a person's word (the dashboard's
    Fix button). `address(info, plan)` does a round of fixes. Returns (what
    happened, when to look again), with None for the time when it is over."""
    info_file = _outputs_dir() / key / "state" / "pr_info.yaml"
    info = qf_pr.read_yaml(info_file)
    try:
        plan = _review_plan(key, info, "", token, named=True)
    except _Skip as s:
        return str(s), None
    except _Bot as b:
        said = _bot_step(info_file, info, b, token)
        soon = datetime.now(timezone.utc) + timedelta(minutes=5)
        return said, (b.until or soon) if b.step in ("ask", "wait") else None
    n = len(plan["comments"])
    if not address(info, plan):
        return "could not finish %d comment(s); the PR says why" % n, None
    return "handled %d comment(s), waiting for the next review" % n, datetime.now(timezone.utc) + timedelta(minutes=5)


def review_loop(label, limit, model="", runtime=None, dry_run=False, waits=None, ticket=""):
    """One pass of the PR review loop. For each open PR QualityFlow opened
    (recorded in outputs/<ticket>/state/pr_info.yaml, branch
    qualityflow/<ticket>) whose project turned the pr_autofix toggle on and
    that a person labelled `label`: queue the review comments people left
    since the last pull as reviewer notes, run /refine-stp --address-findings
    with them (the dashboard's Request changes), commit the documents that
    changed on top of the PR's branch, and post one summary comment. A
    project's `pr_review_bots` are read too, and each of their threads gets an
    answer: fixed, kept for the STD, or why not. Before people review: a PR
    QualityFlow opened as a draft for those bots needs no label, and stays a
    draft until they reviewed its latest commit and have no open comment.
    When a bot is out of free reviews, a later pass asks again once the time
    it named has come; one request per repo and pass, as PRs opened by one
    account share the allowance. `waits` (a list) collects when each PR that
    is not done should be looked at again. `ticket`: only that one, with no
    toggle or label needed, since a person named it. Refines
    at most `limit` PRs. Never force-pushes, merges, closes or relabels.
    Returns the number of PRs a person has to look at.

    ponytail: like `watch`, nothing stops two overlapping passes (or a
    Request changes on the dashboard) refining the same ticket at once;
    schedule passes further apart than a refine takes."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("the review loop needs GH_TOKEN (or GITHUB_TOKEN) in its environment")
    acted = failed = 0
    waits = [] if waits is None else waits
    spent = {}  # repo -> when its bot can review again, or None when asked in this pass
    soon = lambda: datetime.now(timezone.utc) + timedelta(minutes=5)  # noqa: E731
    found = sorted(_outputs_dir().glob("%s/state/pr_info.yaml" % (ticket or "*")))
    if ticket and not found:
        raise RuntimeError("no pull request recorded for %s in outputs/: push it first" % ticket)
    for info_file in found:
        if acted >= limit:
            waits.append(soon())
            print("--max %d reached; the rest wait for the next pass" % limit)
            break
        key = info_file.parent.parent.name
        info = qf_pr.read_yaml(info_file)
        # A PR QualityFlow opened, or one a person connected and now names.
        if not (info.get("target_repo") and info.get("number") and (info.get("branch") == "qualityflow/" + key.lower()
                                                                    or (ticket and info.get("connected")))):
            continue
        try:
            plan = _review_plan(key, info, label, token, named=bool(ticket))
        except _Skip as s:
            print("%s: skip: %s" % (key, s))
            continue
        except _Bot as b:
            repo = info["target_repo"]
            if b.step == "ask" and repo in spent:
                print("%s: %s is busy with another PR of %s" % (key, b.bot, repo))
                waits.append(spent[repo] or soon())
                continue
            if b.step in ("ask", "wait"):
                spent[repo] = b.until
                waits.append(b.until or soon())
            if dry_run:
                print("%s: %s: next step: %s" % (key, b.pr.get("html_url"), b.step))
                continue
            try:
                print("%s: %s" % (key, _bot_step(info_file, info, b, token)))
            except Exception as e:
                failed += 1
                print("%s: %s" % (key, _redact_secrets(str(e))), file=sys.stderr)
            continue
        except Exception as e:
            failed += 1
            print("%s: %s" % (key, _redact_secrets(str(e))), file=sys.stderr)
            continue
        acted += 1
        if dry_run:
            print("%s: would address %d new review comment(s) on %s:" % (key, len(plan["comments"]), plan["url"]))
            for when, login, text in plan["comments"]:
                print("  %s %s: %s" % (when, login, text.splitlines()[0][:100]))
            print("  then queue them as reviewer notes, run /refine-stp %s --address-findings, commit the "
                  "changed documents on %s (no force) and comment on the PR" % (key, info["branch"]))
            continue
        os.environ.setdefault("QF_RUNNER", "cli")
        if plan["bots"]:
            waits.append(soon())  # a push gets a new review
        try:
            failed += not _address(key, info, plan, model, runtime, token)
        except Exception as e:  # one PR's error never stops the rest of the pass
            failed += 1
            print("%s: %s" % (key, _redact_secrets(str(e))), file=sys.stderr)
    return failed


def pr_check(key, ask=False, ready=False):
    """Print what the ticket's PR still waits for from the team's review bots:
    the dashboard's check before Ask for review. `ask` requests the review a
    bot still owes; `ready` takes the PR out of draft, only when nothing is
    left. Returns whether nothing is left."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("pr-check needs GH_TOKEN (or GITHUB_TOKEN) in its environment")
    info = qf_pr.read_yaml(_outputs_dir() / key / "state" / "pr_info.yaml")
    if not (info.get("target_repo") and info.get("number")):
        raise RuntimeError("no pull request recorded for %s in outputs/: push it first" % key)
    api = lambda method, url, data=None: qf_pr.github_api(method, url, token, data)  # noqa: E731
    left = qf_pr.bots_left(api, info["target_repo"], info["number"], review_bots(ROOT, key), datetime.now(timezone.utc))
    print("%s: %s%s" % (key, left["url"], " (draft)" if left["draft"] else ""))
    if left["state"] != "open":
        raise RuntimeError("the PR is %s" % left["state"])
    if not left["bots"]:
        print("  no pr_review_bots in the project's config: nothing to wait for")
    for b in left["bots"]:
        print("  %s: %s, %d open comment(s)" % (b["name"], {
            "reviewed": "reviewed the latest version", "ask": "has not reviewed the latest version (--ask requests it)",
            "wait": "busy or out of free reviews until %s" % (b["until"] and datetime.fromisoformat(b["until"]).astimezone().strftime("%H:%M")),
            "silent": "did not answer three requests"}[b["step"]], len(b["open"])))
        for text in b["open"]:
            print("    - %s %s" % (text.splitlines()[0][:100], text.splitlines()[-1]))
        if ask and b["step"] == "ask":
            api("POST", "%s/repos/%s/issues/%s/comments" % (qf_pr.API, info["target_repo"], info["number"]),
                {"body": qf_pr.bot_ask(b["bot"])})
            print("    asked %s for a review" % b["name"])
    if ready and left["draft"]:
        if left["ready"]:
            qf_pr.mark_ready(api, left["node_id"])
            print("  marked ready for review")
        else:
            print("  still a draft: not marked ready while a bot is not done (`gh pr ready` does it anyway)")
    return left["ready"]


def main(argv):
    """CLI entrypoint.

    `run <JIRA_ID> <phase> [--model M] [--push URL]` runs the phase headless
    exactly like the dashboard button and persists the usage/model the CLI
    reports — so CLI-first teams get the same cost capture as dashboard-
    triggered runs. `--push` (or QF_DASHBOARD_URL) then ships the ticket's
    outputs to the team dashboard.

    `push <JIRA_ID> [--url URL]` ships an existing outputs/<ticket> tree —
    the path for a ticket that was run interactively with the slash commands.
    Both read the dashboard key from QUALITYFLOW_API_KEY.

    `watch [--label L] [--max N] [--dry-run]` is one pass of the Jira label
    trigger (see watch()); schedule it with cron, CI or a CronJob.

    `review-loop [--label L] [--max N] [--dry-run]` is one pass of the PR
    review loop (see review_loop()): new review comments on QualityFlow's PRs
    that a team opted in (pr_autofix) and a person labelled (qf-autofix) are
    addressed with /refine-stp and the same PR updated. Schedule it like watch."""
    import argparse
    ap = argparse.ArgumentParser(prog="pipeline_runner.py", description=main.__doc__)
    sub = ap.add_subparsers(dest="op", required=True)
    p = sub.add_parser("run", help="run one phase via the default runtime's CLI "
                       "(QF_RUNNER_DEFAULT_RUNTIME, default codex) with usage capture")
    p.add_argument("jira_id")
    p.add_argument("phase", choices=sorted(_CMD))
    p.add_argument("--model", default="", help="model override (default: inherit)")
    p.add_argument("--runtime", choices=_RUNTIMES, default=None,
                   help="CLI to run it with (default: $QF_RUNNER_DEFAULT_RUNTIME or codex); "
                        "enmaas needs $ENMAAS_KEY")
    p.add_argument("--push", metavar="URL", default=os.environ.get("QF_DASHBOARD_URL", ""),
                   help="after the phase, POST outputs/<ticket> to this dashboard "
                        "(default: $QF_DASHBOARD_URL; key from $QUALITYFLOW_API_KEY)")
    q = sub.add_parser("push", help="POST an existing outputs/<ticket> tree to a dashboard")
    q.add_argument("jira_id")
    q.add_argument("--url", default=os.environ.get("QF_DASHBOARD_URL", ""),
                   help="dashboard base URL (default: $QF_DASHBOARD_URL)")
    w = sub.add_parser("watch", help="one pass of the Jira label trigger: run the STP for "
                       "labelled tickets and report back on each (schedule it with cron/CI)")
    w.add_argument("--label", default=os.environ.get("QF_TRIGGER_LABEL", "qf-generate"),
                   help="the label that queues a ticket (default: $QF_TRIGGER_LABEL or qf-generate)")
    w.add_argument("--max", type=int, default=int(os.environ.get("QF_TRIGGER_MAX", "2")),
                   help="tickets started per pass (default: $QF_TRIGGER_MAX or 2)")
    w.add_argument("--model", default="", help="model override (default: inherit)")
    w.add_argument("--runtime", choices=_RUNTIMES, default=None,
                   help="CLI to run it with (default: $QF_RUNNER_DEFAULT_RUNTIME or codex)")
    w.add_argument("--push", metavar="URL", default=os.environ.get("QF_DASHBOARD_URL", ""),
                   help="also POST each ticket's outputs to this dashboard (optional)")
    w.add_argument("--dry-run", action="store_true", help="list the queued tickets; change nothing")
    c = sub.add_parser("review-comments", help="print the review comments on a repo's pull requests as "
                       "JSON lines: what /learn-from-reviews reads (GitHub reads only)")
    c.add_argument("repo", help="owner/name")
    c.add_argument("--since", required=True, metavar="YYYY-MM-DD")
    c.add_argument("--bot", action="append", default=[], help='a review bot to include, e.g. "coderabbitai[bot]"')
    r = sub.add_parser("review-loop", help="one pass of the PR review loop: address new review comments "
                       "on QualityFlow's labelled PRs and update them (schedule it with cron/CI)")
    r.add_argument("--label", default=os.environ.get("QF_AUTOFIX_LABEL", "qf-autofix"),
                   help="the PR label a person adds to opt that PR in (default: $QF_AUTOFIX_LABEL or qf-autofix)")
    r.add_argument("--max", type=int, default=int(os.environ.get("QF_AUTOFIX_MAX", "2")),
                   help="PRs acted on per pass (default: $QF_AUTOFIX_MAX or 2)")
    r.add_argument("--model", default="", help="model override (default: inherit)")
    r.add_argument("--runtime", choices=_RUNTIMES, default=None,
                   help="CLI to run the refine with (default: $QF_RUNNER_DEFAULT_RUNTIME or codex)")
    r.add_argument("--until-ready", action="store_true",
                   help="keep going until no PR waits for a review bot, sleeping until its next free review")
    r.add_argument("--ticket", default="", metavar="JIRA_ID",
                   help="only this ticket's PR, now: needs neither the pr_autofix toggle nor the label")
    r.add_argument("--dry-run", action="store_true",
                   help="print what each PR would get; no GitHub writes, no runs, no files changed")
    k = sub.add_parser("pr-check", help="what a ticket's PR still waits for from the team's review bots; "
                       "exit 0 when they are done, so people can be asked")
    k.add_argument("jira_id")
    k.add_argument("--ask", action="store_true", help="ask a bot for the review it still owes")
    k.add_argument("--ready", action="store_true", help="take the PR out of draft, if the bots are done")
    args = ap.parse_args(argv)
    api_key = os.environ.get("QUALITYFLOW_API_KEY", "")

    if args.op == "push":
        sys.exit(0 if push_outputs(args.jira_id, args.url, api_key) else 1)
    if args.op == "watch":
        try:
            failed = watch(args.label, args.max, model=args.model, push=args.push,
                           api_key=api_key, dry_run=args.dry_run, runtime=args.runtime)
        except Exception as e:  # urllib errors, missing env, bad config: one clear line
            print("error: %s" % _redact_secrets(str(e)), file=sys.stderr)
            sys.exit(1)
        sys.exit(1 if failed else 0)
    if args.op == "review-comments":
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN") or ""
        try:
            rows = qf_pr.repo_review_comments(lambda url: qf_pr.github_api("GET", url, token), args.repo,
                                              args.since, args.bot)
        except Exception as e:
            print("error: %s" % _redact_secrets(str(e)), file=sys.stderr)
            sys.exit(1)
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        sys.exit(0)
    if args.op == "pr-check":
        try:
            done = pr_check(args.jira_id, args.ask, args.ready)
        except Exception as e:
            print("error: %s" % _redact_secrets(str(e)), file=sys.stderr)
            sys.exit(1)
        sys.exit(0 if done else 1)
    if args.op == "review-loop":
        try:
            misses = 0  # passes in a row where GitHub failed: a blip must not end a night's wait
            while True:
                waits = []
                failed = review_loop(args.label, args.max, model=args.model, runtime=args.runtime,
                                     dry_run=args.dry_run, waits=waits, ticket=args.ticket)
                misses = misses + 1 if failed and not waits else 0
                if misses and misses < 4:
                    waits.append(datetime.now(timezone.utc) + timedelta(minutes=5))
                if not (args.until_ready and waits) or args.dry_run:
                    break
                left = (min(waits) - datetime.now(timezone.utc)).total_seconds()
                time.sleep(min(max(left, 60), 3600))
        except Exception as e:
            print("error: %s" % _redact_secrets(str(e)), file=sys.stderr)
            sys.exit(1)
        sys.exit(1 if failed else 0)

    # Explicitly invoking this CLI *is* the opt-in the QF_RUNNER gate asks for;
    # the gate exists to stop the dashboard running phases on unprovisioned hosts.
    os.environ.setdefault("QF_RUNNER", "cli")
    try:
        result = run_phase(args.model, args.jira_id, args.phase,
                           **({"runtime": args.runtime} if args.runtime else {}))
    except (RuntimeError, ValueError) as e:
        print("error: %s" % e, file=sys.stderr)
        sys.exit(1)
    persist_usage(args.jira_id, args.phase, result)
    usage = result.get("usage") or {}
    print("%s %s: verdict=%s model=%s cost_usd=%s"
          % (args.jira_id, args.phase, result.get("verdict"),
             result.get("model"), usage.get("cost_usd")))
    if args.push:
        push_outputs(args.jira_id, args.push, api_key)


# A chained command's summary can MENTION a verdict it didn't reach ("refine
# runs only on NEEDS_REVISION") — a bare substring scan took the mention as the
# verdict (found on a ticket's first chained run). Require the verdict label
# and take the LAST labeled occurrence: after a refine loop that is the final
# verdict, not the initial one.
_VERDICT_RE = re.compile(
    r"[Vv]erdict[^A-Z]{0,40}(NEEDS_REVISION|APPROVED_WITH_FINDINGS|APPROVED)")
# One label can carry the whole loop: "Verdict: **NEEDS_REVISION → APPROVED**".
_VERDICT_NEXT_RE = re.compile(
    r"\**\s*(?:→|->|=>)\s*\**\s*(NEEDS_REVISION|APPROVED_WITH_FINDINGS|APPROVED)")


def _extract_verdict(text):
    labeled = list(_VERDICT_RE.finditer(text or ""))
    if labeled:
        verdict, pos = labeled[-1].group(1), labeled[-1].end()
        while m := _VERDICT_NEXT_RE.match(text, pos):
            verdict, pos = m.group(1), m.end()
        return verdict
    # Fallback for final texts with no "verdict" label at all; longest-first so
    # APPROVED_WITH_FINDINGS is never misread as its APPROVED substring.
    for v in ("APPROVED_WITH_FINDINGS", "NEEDS_REVISION", "APPROVED"):
        if v in (text or ""):
            return v
    return None


if __name__ == "__main__" and len(sys.argv) > 1:
    main(sys.argv[1:])
    sys.exit(0)

if __name__ == "__main__":  # self-check: parser on a fixture, no CLI/network
    sample = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-5"}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "jira-collector"}]}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "stp-generator"}]}}),
        json.dumps({"type": "result", "result": "STP generated. Verdict: APPROVED_WITH_FINDINGS",
                    "total_cost_usd": 0.42, "duration_ms": 1234, "num_turns": 3,
                    "usage": {"input_tokens": 100, "output_tokens": 20,
                              "cache_creation_input_tokens": 5, "cache_read_input_tokens": 7}}),
    ])
    prog, out, usage, model = _parse_stream(sample)
    assert prog == ["jira-collector", "stp-generator"], prog
    assert model == "claude-sonnet-5", model
    assert _extract_verdict(out) == "APPROVED_WITH_FINDINGS", out
    assert _extract_verdict("all clear") is None
    # regression (a ticket's first chained run): a summary that MENTIONS
    # NEEDS_REVISION while its labeled verdict is APPROVED_WITH_FINDINGS
    _chained = ("Review complete — verdict **APPROVED_WITH_FINDINGS** (0 critical). "
                "Per the workflow, `/refine-stp` runs only on `NEEDS_REVISION`, so no "
                "refinement is needed.")
    assert _extract_verdict(_chained) == "APPROVED_WITH_FINDINGS", _chained
    # after a refine loop the LAST labeled verdict is the final one
    _refined = "Initial verdict: NEEDS_REVISION ... Final verdict: APPROVED"
    assert _extract_verdict(_refined) == "APPROVED", _refined
    _arrow = "- Verdict: **NEEDS_REVISION → APPROVED_WITH_FINDINGS** after 1 refinement iteration"
    assert _extract_verdict(_arrow) == "APPROVED_WITH_FINDINGS", _arrow
    assert usage["cost_usd"] == 0.42 and usage["input_tokens"] == 100, usage
    assert usage["output_tokens"] == 20 and usage["duration_ms"] == 1234, usage
    assert usage["cache_creation_input_tokens"] == 5 and usage["cache_read_input_tokens"] == 7, usage
    # no system/init event in the stream -> model stays honestly None, not guessed
    _, _, _, no_model = _parse_stream(json.dumps(
        {"type": "result", "result": "ok", "usage": {}}))
    assert no_model is None, no_model
    # the benign downgrade banner must be filtered from a failure's stderr tail
    _err = "Warning: Opus: Opus 5 not available — using Opus 4.8 for this session\nreal error: boom"
    _kept = "\n".join(l for l in _err.splitlines()
                      if "not available" not in l or "using" not in l).strip()
    assert _kept == "real error: boom", _kept
    # every runnable phase must have a CLI command mapping
    assert set(_CMD) == {"stp", "std", "codegen", "stp_review", "std_review",
                         "stp_refine", "std_refine"}, _CMD
    assert isinstance(_TIMEOUT, int) and _TIMEOUT > 0, _TIMEOUT
    # a non-positive QF_RUNNER_TIMEOUT must fall back exactly like a malformed
    # one — timeout=0 would fire instantly and fail every phase
    _saved_timeout = os.environ.pop("QF_RUNNER_TIMEOUT", None)
    try:
        _fallback = _resolve_timeout()  # unset -> default
        for _bad in ("nope", "0", "-5", "1.5"):
            os.environ["QF_RUNNER_TIMEOUT"] = _bad
            assert _resolve_timeout() == _fallback > 0, _bad
        os.environ["QF_RUNNER_TIMEOUT"] = "60"  # a valid value still wins
        assert _resolve_timeout() == 60
    finally:
        os.environ.pop("QF_RUNNER_TIMEOUT", None)
        if _saved_timeout is not None:
            os.environ["QF_RUNNER_TIMEOUT"] = _saved_timeout
    # usage persistence: usage+model only — verdict must never be re-written
    assert _usage_extra({"usage": {"cost_usd": 1}, "model": "m", "verdict": "APPROVED"}) \
        == {"usage": {"cost_usd": 1}, "model": "m"}
    assert _usage_extra({"usage": {}, "model": None}) == {}
    # outputs alignment: a QF_OUTPUTS_DIR pointing away from ROOT/outputs must
    # refuse, not silently write artifacts into a tree the dashboard never reads
    _saved_outputs = os.environ.pop("QF_OUTPUTS_DIR", None)
    try:
        _check_outputs_aligned()  # unset -> ROOT/outputs -> no raise
        os.environ["QF_OUTPUTS_DIR"] = "/qf-elsewhere"
        try:
            _check_outputs_aligned()
            raise AssertionError("diverged QF_OUTPUTS_DIR must raise")
        except RuntimeError:
            pass
    finally:
        os.environ.pop("QF_OUTPUTS_DIR", None)
        if _saved_outputs is not None:
            os.environ["QF_OUTPUTS_DIR"] = _saved_outputs
    # label trigger: query scope and the labels a run leaves behind
    assert _trigger_jql({"B", "A"}, "qf-generate") == \
        'project in ("A", "B") AND labels = "qf-generate" ORDER BY created ASC'
    assert _result_label("stp", "APPROVED_WITH_FINDINGS", True) == "qf-stp-approved-with-findings"
    assert _result_label("stp", "NEEDS_REVISION", True) == "qf-stp-needs-revision"
    assert _result_label("stp", None, True) == "qf-stp-done"
    assert _result_label("stp", "APPROVED", False) == "qf-stp-blocked"
    print("pipeline_runner self-check passed")
