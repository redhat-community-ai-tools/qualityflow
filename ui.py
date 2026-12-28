"""QualityFlow Dashboard — FastAPI backend serving the pipeline UI.

Launch:
    QF_DEV=1 uv run ui.py              # laptop, no auth: http://localhost:8420
    QF_DEV=1 uv run ui.py --port 9000  # custom port
    (a shared server sets QUALITYFLOW_API_KEY instead of QF_DEV)

SSO/OIDC (optional, per-cluster — unset = anonymous reads + API-key writes as before):
    OIDC_CLIENT_ID, OIDC_CLIENT_SECRET   # from your IdP (Keycloak/Red Hat SSO/Google/...)
    OIDC_DISCOVERY_URL                    # .well-known/openid-configuration URL
        (or OIDC_ISSUER, from which the discovery URL is derived)
    SESSION_SECRET                        # required when OIDC is set; random 32+ char string
    OIDC_REDIRECT_URI                     # optional; set behind a TLS-terminating proxy
    OIDC_ALLOWED_DOMAINS / OIDC_ALLOWED_GROUPS  # optional CSV allowlists (email domain / claim)
    OIDC_PUBLIC_READ=true                 # optional; allow anonymous GETs, require login for writes
    Machines (CI upload, peer rollup) keep using QUALITYFLOW_API_KEY (X-API-Key or Bearer).
"""

# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "fastapi>=0.115",
#     "uvicorn>=0.34",
#     "pyyaml>=6.0",
#     "markdown>=3.7",
#     "bleach>=6.1",
#     "gitpython>=3.1",
#     "authlib>=1.3",
#     "httpx>=0.27",
#     "itsdangerous>=2.2",
#     "anthropic>=0.39",
# ]
# ///

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import concurrent.futures
import contextlib
import contextvars
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import bleach
import markdown
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from config.model_policy import review_bots, waits_for_bots
import qf_pr  # the PR helpers ui.py shares with pipeline_runner.py review-loop
import pipeline_runner  # its PR review loop, for Fix the review bot's comments
import run_agent  # at import, not at first run: it reads its token before the server seals its secrets

logger = logging.getLogger("qualityflow.dashboard")

# ---------------------------------------------------------------------------
# Structured logging — JSON lines by default, correlated to the request-id
# that RequestIDMiddleware (below) stamps on every request. QF_LOG_FORMAT=text
# gives human-readable output for local dev; QF_LOG_LEVEL sets the level.
# ---------------------------------------------------------------------------

_request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)


class _RequestIDLogFilter(logging.Filter):
    """Stamps the current request's id (set by RequestIDMiddleware) onto every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        # extra={"request_id": ...} wins: the middleware logs after its context is reset.
        record.request_id = getattr(record, "request_id", None) or _request_id_ctx.get()
        return True


class _JsonLogFormatter(logging.Formatter):
    """One JSON object per line: timestamp, level, logger, message, request_id (when set)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = getattr(record, "request_id", None)
        if req_id:
            payload["request_id"] = req_id
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _strip_query(value):
    """'/api/x?token=abc' -> '/api/x'; anything else passes through unchanged."""
    if isinstance(value, str) and value.startswith("/") and "?" in value:
        return value.split("?", 1)[0]
    return value


class _AccessLogQueryFilter(logging.Filter):
    """Drop query strings from access-log paths.

    uvicorn logs '%s - "%s %s HTTP/%s" %d' with the raw path+query in args, so
    anything a client puts in the query string lands verbatim in the log
    pipeline. No current route accepts a secret that way (W1/W5) — this keeps a
    future one from being recorded. Lives on the logger, not a handler, so it
    applies to every handler attached to uvicorn.access.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_strip_query(a) for a in record.args)
        record.msg = _strip_query(record.msg)
        return True


# Every logger that must reach the log pipeline as JSON. uvicorn's access/error
# loggers used to keep their own plain-text handlers, so the overwhelming
# majority of emitted lines were unparseable under QF_LOG_FORMAT=json (OBS-01-F2).
_MANAGED_LOGGERS = ("qualityflow.dashboard", "uvicorn", "uvicorn.access", "uvicorn.error")


def _setup_logging() -> None:
    """Configure the dashboard logger *and* uvicorn's access/error loggers at
    import time (env QF_LOG_FORMAT=json|text, QF_LOG_LEVEL=DEBUG|INFO|...), all
    through the same formatter + request-id filter so every line is one format.

    main() passes log_config=None to uvicorn.run so this survives server start —
    uvicorn's default dictConfig would otherwise replace these handlers."""
    level = getattr(logging, os.environ.get("QF_LOG_LEVEL", "INFO").upper(), logging.INFO)
    text_mode = os.environ.get("QF_LOG_FORMAT", "json").strip().lower() == "text"
    for name in _MANAGED_LOGGERS:
        handler = logging.StreamHandler()
        handler.addFilter(_RequestIDLogFilter())
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")
            if text_mode else _JsonLogFormatter()
        )
        log = logging.getLogger(name)
        log.handlers.clear()
        log.addHandler(handler)
        log.setLevel(level)
        log.propagate = False  # own handler — avoid double-emit via root
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogQueryFilter) for f in access.filters):
        access.addFilter(_AccessLogQueryFilter())


_setup_logging()

ROOT = Path(__file__).parent

# Load .env (gitignored) so `uv run ui.py` picks up tokens without a dotenv dep.
# .env overrides the inherited shell env on purpose: it's explicit local config
# (e.g. replacing a stale GITHUB_PERSONAL_ACCESS_TOKEN exported elsewhere).
# ponytail: naive KEY=VALUE parser, swap for python-dotenv if you need quoting/interpolation.
_env_file = ROOT / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        _k, _, _v = _line.partition("=")
        os.environ[_k.strip()] = _v.strip().strip('"').strip("'")

# Data dirs are env-overridable so they can live on separate writable PVCs
# while the code/resources stay on a read-only image layer.
OUTPUTS = Path(os.environ["QF_OUTPUTS_DIR"]).resolve() if os.environ.get("QF_OUTPUTS_DIR") else ROOT / "outputs"
RESOURCES = ROOT
CONFIG = Path(os.environ["QF_CONFIG_DIR"]).resolve() if os.environ.get("QF_CONFIG_DIR") else ROOT / "config"

# Allowlist for sanitizing rendered artifact markdown (STP/STD content is
# derived from Jira ticket text, which is attacker-influenceable — this is
# the trust boundary before the HTML is injected client-side via innerHTML).
_MD_ALLOWED_TAGS = [
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "blockquote", "pre", "code", "em", "strong", "del",
    "a", "img", "table", "thead", "tbody", "tr", "th", "td", "span",
]
_MD_ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title"],
    "code": ["class"],
    "span": ["class"],
    "th": ["align"],
    "td": ["align"],
}


_TASK_ITEM = re.compile(r"<li>(\s*<p>)?\[([ xX])\]\s")


def _md_to_html(raw: str) -> str:
    """Markdown -> sanitized HTML, same allowlist/trust-boundary as get_artifact.

    tab_length=2: STPs nest lists with 2-space indents (team templates and
    GitHub both do). Python-Markdown's default of 4 flattened every nested
    bullet into its parent list, so the dashboard showed a Known Limitation, its
    detail and its sign-off as three unrelated siblings.
    Task-list items (`- [x] ...`) become a checkbox glyph; this runs after
    bleach and only inserts fixed markup, so it adds nothing untrusted."""
    html = bleach.clean(
        markdown.markdown(raw, extensions=["tables", "fenced_code"], tab_length=2),
        tags=_MD_ALLOWED_TAGS,
        attributes=_MD_ALLOWED_ATTRS,
        strip=True,
    )
    return _TASK_ITEM.sub(
        lambda m: '<li class="task">' + (m.group(1) or "") + '<span class="task-box">'
        + ("\u2611" if m.group(2) in "xX" else "\u2610") + "</span>",
        html)


def _state_dir(jira_id: str) -> Path:
    """Per-ticket state dir. Canonical JIRA-first (outputs/{id}/state/) — the layout
    the pipeline-state skill writes — with a fallback to legacy type-first
    (outputs/state/{id}/) so pilot data from before the migration still resolves.
    New writes land in canonical when neither exists yet."""
    canonical = OUTPUTS / jira_id / "state"
    if canonical.is_dir():
        return canonical
    legacy = OUTPUTS / "state" / jira_id
    if legacy.is_dir():
        return legacy
    return canonical


_COMMIT_SHA_RE = re.compile(r"^[a-fA-F0-9]{7,40}$")


def _safe_path_segment(value: str, fallback: str = "_") -> str:
    """Reduce untrusted input to exactly one safe filesystem path segment.

    Mapping everything outside [A-Za-z0-9_.-] to '_' kills separators, but on
    its own it still passes '.' and '..' through unchanged — and a bare '..'
    segment traverses a level. Both are replaced, so the result provably names
    a child of whatever directory it is joined to.

    Use this for any untrusted value interpolated into a path. Where the value
    has a known shape (a commit SHA), prefer rejecting it outright with a 400
    over silently rewriting it into a path that won't be found.
    """
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", value or "")
    return fallback if safe in ("", ".", "..") else safe


def _iter_state_files():
    """Yield (jira_id, pipeline_state.yaml Path) across both layouts, canonical
    first, de-duped by ticket. Used for whole-instance sweeps (startup
    reconciliation, pipeline count)."""
    seen: set[str] = set()
    if OUTPUTS.is_dir():
        for p in OUTPUTS.glob("*/state/pipeline_state.yaml"):  # canonical
            jid = p.parent.parent.name
            if re.match(r"^[A-Z]+-\d+$", jid) and jid not in seen:
                seen.add(jid)
                yield jid, p
    legacy_root = OUTPUTS / "state"
    if legacy_root.is_dir():
        for p in legacy_root.glob("*/pipeline_state.yaml"):  # legacy type-first
            jid = p.parent.name
            if re.match(r"^[A-Z]+-\d+$", jid) and jid not in seen:
                seen.add(jid)
                yield jid, p

# ---------------------------------------------------------------------------
# Claude / Vertex AI client
# ---------------------------------------------------------------------------

_VERTEX_PROJECT = os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", "")
_VERTEX_REGION = os.environ.get("CLOUD_ML_REGION", "us-east5")
_ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
_CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4@20250514")

# Model selection for the dashboard pipeline runner (UI picker + backend default).
# Empty default = inherit the `claude` CLI session model (safest — always valid).
# Configure via env:
#   QF_RUNNER_MODEL   default model id passed to the runner ("" = inherit session)
#   QF_RUNNER_MODELS  comma-separated model ids offered in the UI dropdown
_RUNNER_MODEL_DEFAULT = os.environ.get("QF_RUNNER_MODEL", "")
_RUNNER_MODELS = [m.strip() for m in os.environ.get("QF_RUNNER_MODELS", "").split(",") if m.strip()]
_CLAUDE_MODEL_LABELS = {
    "sonnet": "Sonnet (latest)",
    "claude-sonnet-5": "Sonnet 5",
    "claude-sonnet-5[1m]": "Sonnet 5 (1M context)",
    "claude-sonnet-4-6": "Sonnet 4.6",
    "claude-sonnet-4-6[1m]": "Sonnet 4.6 (1M context)",
    "claude-opus-4-8": "Opus 4.8",
    "claude-opus-4-8[1m]": "Opus 4.8 (1M context)",
    "opus": "Opus (latest)",
    "claude-opus-4-6": "Opus 4.6",
    "claude-sonnet-4-5": "Sonnet 4.5",
    "claude-sonnet-4-5@20250929": "Sonnet 4.5 (Vertex pinned)",
    "haiku": "Haiku (latest)",
    "claude-haiku-4-5": "Haiku 4.5",
    "claude-haiku-4-5@20251001": "Haiku 4.5 (Vertex pinned)",
}
_CLAUDE_MODEL_CATALOG = list(_CLAUDE_MODEL_LABELS)
if not _RUNNER_MODELS:
    _RUNNER_MODELS = _CLAUDE_MODEL_CATALOG.copy()

# Cursor runtime's model list. Default is the team's pinned lean (frozen
# decision 4: default WITH override). IDs are the Cursor CLI `--list-models`
# ids (`cursor-grok-4.6-high`, not the old shorthand `grok-4.6`). Operators
# can replace the catalog via QF_RUNNER_CURSOR_MODELS (comma-separated ids).
_RUNNER_CURSOR_MODEL_DEFAULT = "cursor-grok-4.6-high"
_CURSOR_MODEL_CATALOG = [
    ("cursor-grok-4.6-high", "Cursor Grok 4.6"),
    ("cursor-grok-4.6-xhigh", "Cursor Grok 4.6 Extra High"),
    ("cursor-grok-4.6-medium", "Cursor Grok 4.6 Medium"),
    ("cursor-grok-4.6-low", "Cursor Grok 4.6 Low"),
    ("composer-2.5", "Composer 2.5"),
    ("cursor-grok-4.5-high", "Cursor Grok 4.5"),
    ("cursor-grok-4.5-medium", "Cursor Grok 4.5 Medium"),
    ("cursor-grok-4.5-low", "Cursor Grok 4.5 Low"),
    ("claude-4.6-opus-high", "Claude Opus 4.6"),
    ("claude-4.6-opus-max", "Claude Opus 4.6 Max"),
    ("claude-4.6-opus-high-thinking", "Claude Opus 4.6 Thinking"),
    ("claude-4.6-opus-max-thinking", "Claude Opus 4.6 Max Thinking"),
    ("claude-sonnet-5-high", "Claude Sonnet 5"),
    ("claude-sonnet-5-xhigh", "Claude Sonnet 5 Extra High"),
    ("claude-sonnet-5-thinking-high", "Claude Sonnet 5 Thinking"),
    ("claude-sonnet-5-thinking-xhigh", "Claude Sonnet 5 Extra High Thinking"),
    ("claude-4.6-sonnet-medium", "Claude Sonnet 4.6"),
    ("claude-4.6-sonnet-medium-thinking", "Claude Sonnet 4.6 Thinking"),
    ("claude-4.5-opus-high", "Claude Opus 4.5"),
    ("claude-4.5-opus-high-thinking", "Claude Opus 4.5 Thinking"),
    ("claude-4.5-sonnet", "Claude Sonnet 4.5"),
    ("claude-4.5-sonnet-thinking", "Claude Sonnet 4.5 Thinking"),
    ("claude-4-sonnet", "Claude Sonnet 4"),
    ("claude-4-sonnet-thinking", "Claude Sonnet 4 Thinking"),
    ("gemini-3.1-pro", "Gemini 3.1 Pro"),
    ("gemini-3-flash", "Gemini 3 Flash"),
]
_CURSOR_MODEL_LABELS = dict(_CURSOR_MODEL_CATALOG)
_RUNNER_CURSOR_MODELS = [m.strip() for m in os.environ.get("QF_RUNNER_CURSOR_MODELS", "").split(",") if m.strip()]
if not _RUNNER_CURSOR_MODELS:
    _RUNNER_CURSOR_MODELS = [mid for mid, _ in _CURSOR_MODEL_CATALOG]
if _RUNNER_CURSOR_MODEL_DEFAULT not in _RUNNER_CURSOR_MODELS:
    # The default must always be a legal choice — otherwise the model picker's
    # own pre-selected value (see ui/index.html's _modelPickerHtml) would trip
    # the allowlist check below the moment an operator sets
    # QF_RUNNER_CURSOR_MODELS without including it.
    _RUNNER_CURSOR_MODELS.insert(0, _RUNNER_CURSOR_MODEL_DEFAULT)

# Codex runtime. The picker adds whatever the image's Codex CLI lists
# (_codex_catalog), so a new model needs only a CLI bump; a label and a
# MODEL_PRICES row add its price. The allowlist remains operator-configurable
# because model availability can vary by account/project.
# Default is Sol, not the flagship Astra: Astra is 2.5x Sol's price and each
# person pays from their own OpenAI budget (a pilot user burned most of a
# month's budget on Astra-by-default runs, 2026-09). Prices are in the labels
# so the picker shows what a choice costs — OpenAI standard tier, short
# context, $ per 1M input / output tokens, checked 2026-10-14; the same table
# drives cost reporting (pipeline_runner.MODEL_PRICES).
_CODEX_MODEL_LABELS = {
    "gpt-6.1-sol": "GPT-6.1 Sol · $2 / $10",
    "gpt-6-sol": "GPT-6 Sol · $2 / $10",
    "gpt-6-luna": "GPT-6 Luna · $0.10 / $0.50",
    "gpt-6-astra": "GPT-6 Astra · $10 / $50",
    "gpt-5.6-sol": "GPT-5.6 Sol · $4 / $20",
    "gpt-5.6-terra": "GPT-5.6 Terra · $2 / $12",
    "gpt-5.6-luna": "GPT-5.6 Luna · $0.20 / $1.20",
    "gpt-5.5": "GPT-5.5 · $5 / $30",
    "gpt-5.2": "GPT-5.2 · $1.75 / $14",
    # Retain the previous entries for existing browser selections and
    # operator-configured deployments.
    "gpt-5-codex": "GPT-5 Codex (legacy) · $1.25 / $10",
    "gpt-5": "GPT-5 (legacy) · $1.25 / $10",
    "gpt-4.1": "GPT-4.1 (legacy) · $2 / $8",
}
_RUNNER_CODEX_MODEL_DEFAULT = os.environ.get("QF_RUNNER_CODEX_MODEL", "gpt-5.6-sol")
_CODEX_MODELS_KNOWN = [
    "gpt-5.6-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna",
    "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-astra",
    "gpt-5.5", "gpt-5.2",
    "gpt-5-codex", "gpt-5", "gpt-4.1",
]


def _codex_catalog() -> dict:
    """{id: display name} of the models the installed Codex CLI lists for API
    use, in its order; {} without a working `codex`. `codex debug models`
    reads the catalog shipped with the CLI (or its cache): no key, no network."""
    try:
        out = subprocess.run(["codex", "debug", "models"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=20).stdout
        return {m["slug"]: m.get("display_name") or m["slug"] for m in json.loads(out)["models"]
                if m.get("visibility") == "list" and m.get("supported_in_api")}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {}


def _codex_models(catalog: dict) -> list:
    """The picker: the default, then models the CLI has that the list above
    does not (a new release shows up with the CLI bump that supports it), then
    the list above. A model with no MODEL_PRICES row runs and reports tokens,
    not cost; its label is the CLI's name, without a price."""
    for mid, name in catalog.items():
        _CODEX_MODEL_LABELS.setdefault(mid, name)
    new = [m for m in catalog if m not in _CODEX_MODELS_KNOWN]
    return list(dict.fromkeys([_RUNNER_CODEX_MODEL_DEFAULT, *new, *_CODEX_MODELS_KNOWN]))


_RUNNER_CODEX_MODELS = [m.strip() for m in os.environ.get("QF_RUNNER_CODEX_MODELS", "").split(",") if m.strip()]
if not _RUNNER_CODEX_MODELS:
    _RUNNER_CODEX_MODELS = _codex_models(_codex_catalog())
if _RUNNER_CODEX_MODEL_DEFAULT not in _RUNNER_CODEX_MODELS:
    _RUNNER_CODEX_MODELS.insert(0, _RUNNER_CODEX_MODEL_DEFAULT)

# Runtime a run gets when the browser sends none (a person who never opened
# Settings) or an unknown one. One setting for the dashboard and the runner
# (pipeline_runner.default_runtime reads the same variable); everyone can still
# pick another runtime in Settings.
# EnMaaS: Red Hat's AI gateway, run through the Codex CLI (pipeline_runner
# makes the gateway Codex's model provider); one key for all of its models. The hosted
# open-weight models have no usage cost; frontier models spend the person's
# EnMaaS budget. The catalog can omit hosted models, so they are pinned here.
_RUNNER_ENMAAS_MODEL_DEFAULT = os.environ.get("QF_RUNNER_ENMAAS_MODEL", "rits/zai-org/glm-5-3")
_ENMAAS_MODEL_LABELS = {
    "rits/zai-org/glm-5-3": "GLM 5.3 (hosted, free)",
    "rits/deepseek-ai/DeepSeek-V4.1-Flash-1017": "DeepSeek V4.1 Flash (hosted, free)",
    "rits/meta-models/Muse-Spark-Open-816B-A42B-NVFP4": "Muse Spark (hosted, free)",
}
_RUNNER_ENMAAS_MODELS = [m.strip() for m in os.environ.get("QF_RUNNER_ENMAAS_MODELS", "").split(",") if m.strip()]
if not _RUNNER_ENMAAS_MODELS:
    _RUNNER_ENMAAS_MODELS = list(_ENMAAS_MODEL_LABELS)
if _RUNNER_ENMAAS_MODEL_DEFAULT not in _RUNNER_ENMAAS_MODELS:
    _RUNNER_ENMAAS_MODELS.insert(0, _RUNNER_ENMAAS_MODEL_DEFAULT)

_RUNTIMES = ("claude", "cursor", "codex", "enmaas")
_RUNNER_DEFAULT_RUNTIME = os.environ.get("QF_RUNNER_DEFAULT_RUNTIME", "").strip()
if _RUNNER_DEFAULT_RUNTIME not in _RUNTIMES:
    _RUNNER_DEFAULT_RUNTIME = "codex"


def _claude_available() -> bool:
    return bool(_VERTEX_PROJECT or _ANTHROPIC_API_KEY)

from contextlib import asynccontextmanager


def _get_git_short_hash() -> str:
    """Return short git commit hash, the baked-in QF_COMMIT, or 'unknown'.

    In a checkout git wins; in the container image there is no .git, so the
    build-arg-baked QF_COMMIT env (see Containerfile) is the fallback."""
    try:
        import subprocess
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT), stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        return os.environ.get("QF_COMMIT", "unknown")


def _seal_server_secrets() -> None:
    """Keep the server's own secrets inside this process (#213).

    A run's agent has a shell under the dashboard's user, so whatever sits in
    a process's environment is one `cat /proc/<pid>/environ` away from it. By
    the time the server starts, each secret is in a module constant, so:
    - drop them from os.environ: nothing the dashboard starts from here on
      (git, the language servers, a run) inherits them;
    - mark this process non-dumpable (Linux): its /proc/<pid>/environ and
      /proc/<pid>/mem become unreadable to other processes of the same user.
    That covers the server's secrets. Two runs going at once can still read
    each other's credentials: that takes a pod per run."""
    import pipeline_runner
    for var in pipeline_runner._SERVER_SECRET_VARS:
        os.environ.pop(var, None)
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE, off
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")
    except Exception as e:
        logger.warning("Could not hide this process's environment from other processes: %s", e)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Startup: reconciliation, background git-sync loop, and banner.

    The first git sync happens *inside* the loop thread (immediately, before the
    first interval wait) — never inline here. A black-holed remote used to keep
    uvicorn from binding at all, so /healthz was refused for as long as git hung
    and the kubelet crash-looped the pod."""
    _seal_server_secrets()  # first: before anything is started that would inherit them
    commit = _get_git_short_hash()
    # ponytail: a phase can only be "in_progress" while a background thread is
    # running it, tracked in the in-memory _running_tasks dict — a restart
    # always wipes that. Any state file still marked in_progress belongs to a
    # thread that died with the old process, so it's stuck forever unless we
    # flip it here. Sweep both layouts via _iter_state_files.
    def _fail_stuck_phases(data: dict) -> dict:
        for phase in data.get("phases", {}).values():
            if isinstance(phase, dict) and phase.get("status") == "in_progress":
                phase["status"] = "failed"
                phase["error"] = "Interrupted by dashboard restart"
        return data

    try:
        import pipeline_runner
        pipeline_runner.put_back_set_aside(OUTPUTS)
    except Exception as e:
        logger.warning("Startup reconciliation could not put an earlier STP back: %s", e)

    _reconciled = 0
    n_pipelines = 0
    for _jid, _state_file in _iter_state_files():
        n_pipelines += 1
        try:
            _data = _read_state(_state_file)
            if any(isinstance(p, dict) and p.get("status") == "in_progress"
                   for p in _data.get("phases", {}).values()):
                _atomic_yaml_update(_state_file, _fail_stuck_phases)
                _reconciled += 1
                _data = _read_state(_state_file)
            _stp = _data.get("phases", {}).get("stp")
            if (isinstance(_stp, dict) and _stp.get("status") == "failed"
                    and str(_stp.get("error")).startswith("Interrupted by dashboard")
                    and _artifact_path(_jid, "stp").is_file()):
                _generate_wrote_nothing(_jid)  # still the team's STP: say so again
        except Exception as e:
            logger.warning("Startup reconciliation skipped %s: %s", _state_file, e)
    if _reconciled:
        logger.info("Startup reconciliation: marked %d pipeline(s) failed (was in_progress at restart)", _reconciled)
    # Same sweep, same point in startup, for the coverage-collection tasks —
    # they die with the process exactly like an in_progress phase does.
    try:
        _stale_tasks = _reconcile_collection_tasks()
    except Exception as e:
        logger.warning("Startup reconciliation skipped coverage tasks: %s", e)
        _stale_tasks = 0
    if _stale_tasks:
        logger.info("Startup reconciliation: marked %d coverage task(s) failed (was in-flight at restart)",
                    _stale_tasks)
    _start_git_sync_loop()
    _start_team_repos_loop()
    _start_lsp_warm_loop()
    _start_review_cycle_loop()
    # One structured line an operator can read straight off `oc logs` to confirm
    # the effective config. Values only — no tokens, no credentialed URLs.
    logger.info(
        "QualityFlow Dashboard ready  |  commit=%s  |  pipelines=%d  |  outputs=%s  |  claude=%s"
        "  |  auth=%s  |  runner=%s  |  peers=%d  |  config=%s",
        commit, n_pipelines, str(OUTPUTS), "yes" if _claude_available() else "no",
        ",".join(_auth_modes()) or "none",
        "yes" if (ROOT / "pipeline_runner.py").is_file() else "no",
        len(_get_peers()), str(CONFIG),
    )
    yield
    # ponytail: shutdown-side complement to the startup reconciliation above —
    # startup fails stuck phases left by a *previous* process death; this drains
    # what's in-flight in *this* process so the next restart doesn't repeat the work.
    _shutdown_event.set()  # wakes the git-sync loop immediately instead of sleeping out its interval
    _drained = 0
    with _tasks_lock:
        _in_flight = [k for k, v in _running_tasks.items() if v.get("status") == "running"]
    for _key in _in_flight:
        try:
            _jid, _phase = _key.split("/", 1)
            state_file = _state_dir(_jid) / "pipeline_state.yaml"

            def _mark_interrupted(state, _phase=_phase):
                if not state:
                    return state
                phase_data = state.get("phases", {}).get(_phase)
                if isinstance(phase_data, dict) and phase_data.get("status") == "in_progress":
                    phase_data["status"] = "failed"
                    phase_data["error"] = "Interrupted by dashboard shutdown"
                return state

            _atomic_yaml_update(state_file, _mark_interrupted)
            _drained += 1
        except Exception as e:
            logger.warning("Shutdown drain skipped %s: %s", _key, e)
    if _drained:
        logger.info("Graceful shutdown: marked %d in-flight phase(s) failed", _drained)
    logger.info("QualityFlow Dashboard shutting down gracefully")


# Keep in step with deploy/helm/qualityflow-dashboard/Chart.yaml appVersion —
# tests/test_observability.py pins the two together.
__version__ = "0.2.1"
app = FastAPI(title="QualityFlow Dashboard", version=__version__, lifespan=_lifespan)


# ---------------------------------------------------------------------------
# Middleware — security headers
# ---------------------------------------------------------------------------

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response as StarletteResponse


_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Attach a unique request ID to every request for log correlation. It is on
    every log line the request writes, its audit records and its response
    (X-Request-ID), and the dashboard shows it on errors, so one id traces an
    action from the click to the logs."""

    async def dispatch(self, request: Request, call_next):
        sent = request.headers.get("x-request-id") or ""
        # A caller's own id is kept only when it is a plain token: it lands in the
        # audit log and in error messages.
        req_id = sent if _REQUEST_ID_RE.fullmatch(sent) else uuid.uuid4().hex[:12]
        request.state.request_id = req_id
        token = _request_id_ctx.set(req_id)
        try:
            response: StarletteResponse = await call_next(request)
        except Exception:
            # Without this the client gets a bare "Internal Server Error" and no id
            # to match against the traceback logged here.
            logger.exception("Unhandled error on %s %s", request.method, request.url.path)
            response = JSONResponse({"detail": "Internal server error", "request_id": req_id},
                                    status_code=500)
        finally:
            _request_id_ctx.reset(token)
        response.headers["X-Request-ID"] = req_id
        # Every failed action and every server error leaves a line carrying the id
        # the person was shown (a refused write otherwise logs nothing). Failed
        # reads are left out: the dashboard polls, and a 404 there is routine.
        if response.status_code >= 500 or (response.status_code >= 400 and request.method not in ("GET", "HEAD")):
            logger.warning("%s %s -> %d", request.method, request.url.path, response.status_code,
                           extra={"request_id": req_id})
        _record_http_metric(request.method, response.status_code)
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: StarletteResponse = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        # ponytail: assets are vendored and served locally from /vendor (air-gap friendly) —
        # no more external CDN/font hosts in the default policy.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "base-uri 'self'; "
            "frame-ancestors 'self'; "
            "form-action 'self'"
        )
        # Cache: HTML pages = no-cache, API = short-lived
        path = request.url.path
        if path == "/" or path.endswith(".html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif path.startswith("/api/"):
            # ponytail: no browser-side max-age — it caused stale reads right after
            # a write (e.g. approve then re-fetch within the window). The app's own
            # ETag/If-None-Match conditional caching already saves bandwidth on
            # auto-refresh without this correctness problem.
            response.headers.setdefault("Cache-Control", "no-store")
        return response


app.add_middleware(RequestIDMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)

# ---------------------------------------------------------------------------
# Middleware — CORS for cross-cluster dashboard access
# ---------------------------------------------------------------------------

_CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "").split(",") if os.environ.get("CORS_ORIGINS") else []


class CORSMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        origin = request.headers.get("origin", "")
        allowed = origin and (_is_trusted_origin(origin) or origin in _CORS_ORIGINS)

        # Handle CORS preflight (OPTIONS) — must return 204 before call_next
        if request.method == "OPTIONS" and allowed:
            response = StarletteResponse(status_code=204)
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
            response.headers["Access-Control-Max-Age"] = "3600"
            response.headers["Vary"] = "Origin"
            return response

        response: StarletteResponse = await call_next(request)
        # Allow same-origin always; allow configured origins
        if allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
            response.headers["Access-Control-Max-Age"] = "3600"
            response.headers["Vary"] = "Origin"
        return response


def _hostname_of(entry: str) -> str:
    """Extract a bare hostname from a CORS_ORIGINS entry (full origin URL or bare host)."""
    entry = entry.strip()
    return (urllib.parse.urlparse(entry).hostname if "://" in entry else entry) or ""


# ponytail: no substring matching — an entry must equal the request's host exactly.
_TRUSTED_HOSTS = {h for h in (_hostname_of(o) for o in _CORS_ORIGINS) if h}


def _is_trusted_origin(origin: str) -> bool:
    """Check if origin is a QualityFlow dashboard instance: localhost, or a host
    explicitly allow-listed via the CORS_ORIGINS env var. Exact match only."""
    host = urllib.parse.urlparse(origin).hostname or ""
    return host in ("localhost", "127.0.0.1") or host in _TRUSTED_HOSTS


# Always enable CORS — the middleware checks trusted origins + configured origins
app.add_middleware(CORSMiddleware)

# ---------------------------------------------------------------------------
# Auth — API key for write operations
# ---------------------------------------------------------------------------

_API_KEY = os.environ.get("QUALITYFLOW_API_KEY", "")
def _env_on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


# Ways besides the shared key for a person to prove who they are (deploy/README.md
# "Signing in"): each is off until its variable is set, and any one is enough.
_API_KEYS_FILE = os.environ.get("QF_API_KEYS_FILE", "").strip()     # personal keys
_AUTH_JIRA = _env_on("QF_AUTH_JIRA")                                  # own Jira token
_AUTH_GITHUB_ORG = os.environ.get("QF_AUTH_GITHUB_ORG", "").strip()  # own GitHub token
_PROXY_SECRET = os.environ.get("QF_PROXY_SECRET", "").strip()        # cluster login (oauth-proxy)
_AUTH_ALLOWED_DOMAINS = [d.strip().lower() for d in
                         os.environ.get("QF_AUTH_ALLOWED_DOMAINS", "").split(",") if d.strip()]
# A ticket's documents and runs are its owner's (_check_owner). QF_OWNER_ONLY=0
# switches that off. QF_ADMINS (usernames or emails) may change any ticket, and
# when it is set only they can take a ticket over; unset, anyone signed in can.
_OWNER_ONLY = os.environ.get("QF_OWNER_ONLY", "1").strip().lower() not in ("0", "false", "no")
_ADMINS = {a.strip().lower() for a in os.environ.get("QF_ADMINS", "").split(",") if a.strip()}
_NO_ONE = ("", "api-key", "anonymous")  # recorded when nobody proved who they were

_SSO_CONFIGURED = bool(os.environ.get("OIDC_CLIENT_ID") and os.environ.get("OIDC_CLIENT_SECRET")
                       and (os.environ.get("OIDC_DISCOVERY_URL") or os.environ.get("OIDC_ISSUER")))
if not (_API_KEY or _API_KEYS_FILE or _AUTH_JIRA or _AUTH_GITHUB_ORG or _PROXY_SECRET
        or _SSO_CONFIGURED) and not _env_on("QF_DEV"):
    print(
        "FATAL: no sign-in is configured, so write endpoints would be "
        "unauthenticated. Set QUALITYFLOW_API_KEY to a strong secret (or another "
        "sign-in way, deploy/README.md \"Signing in\"), or set QF_DEV=1 to run locally with "
        "unauthenticated writes (dev only).",
        file=sys.stderr,
    )
    raise SystemExit(1)
if _AUTH_JIRA and not _AUTH_ALLOWED_DOMAINS:
    print("WARNING: QF_AUTH_JIRA is on without QF_AUTH_ALLOWED_DOMAINS, so any account the "
          "Jira instance knows can make changes. Set it to your company's email domain.",
          file=sys.stderr)
_BASE_URL = os.environ.get("QUALITYFLOW_BASE_URL", "")  # e.g. https://qualityflow.apps.mycluster.com

# Simple in-memory rate limiter for write endpoints (per-IP, sliding window)
_rate_limits: dict[str, list[float]] = {}
_rate_limits_lock = threading.Lock()
_RATE_LIMIT_WINDOW = 60  # seconds
_RATE_LIMIT_MAX = 30  # max write requests per window per IP


def _parse_trusted_hops(raw: str) -> list:
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part or part == "*":
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("QF_FORWARDED_ALLOW_IPS: ignoring unparseable entry %r", part)
    return nets


_FORWARDED_ALLOW_IPS = os.environ.get("QF_FORWARDED_ALLOW_IPS", "127.0.0.1")
_TRUSTED_HOPS = _parse_trusted_hops(_FORWARDED_ALLOW_IPS)
_TRUST_ANY_HOP = "*" in (p.strip() for p in _FORWARDED_ALLOW_IPS.split(","))


def _is_trusted_hop(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False  # not an address we could have configured → not ours
    return any(ip in net for net in _TRUSTED_HOPS)


def _client_key(request: Request) -> str:
    """Identify the caller for rate limiting: the last hop we do NOT trust.

    request.client.host alone is wrong in both directions behind a proxy: with
    a narrow forwarded_allow_ips every user shares the router pod's address
    (30 UI clicks locked out the whole team), and with a wide one a client
    rotating X-Forwarded-For gets an unbounded budget. Each proxy *appends* to
    X-Forwarded-For, so the connection chain reads
    [...client-supplied..., ...our proxies..., peer]: walk it from the right
    past the hops we trust and stop at the first address we did not put there.
    An untrusted peer means the whole header is hearsay and we key on the peer,
    which nobody can forge.
    """
    peer = request.client.host if request.client else "unknown"
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if _TRUST_ANY_HOP:
        # "*" = whatever connected is a proxy, so its own view of the client
        # (the entry it appended) is the key. Only safe while nothing can reach
        # the app without going through that proxy — see the chart's values.yaml.
        return hops[-1] if hops else peer
    for addr in reversed([*hops, peer]):
        if not _is_trusted_hop(addr):
            return addr
    return peer  # every hop is trusted (odd config) — fall back to the peer


def _check_rate_limit(request: Request):
    """Rate limit write endpoints. Raises 429 if exceeded."""
    client_ip = _client_key(request)
    now = time.time()
    with _rate_limits_lock:
        window = _rate_limits.setdefault(client_ip, [])
        # Prune old entries
        _rate_limits[client_ip] = [t for t in window if now - t < _RATE_LIMIT_WINDOW]
        if len(_rate_limits[client_ip]) >= _RATE_LIMIT_MAX:
            raise HTTPException(429, "Rate limit exceeded. Try again later.",
                                headers={"Retry-After": str(_RATE_LIMIT_WINDOW)})
        _rate_limits[client_ip].append(now)
        # Prune stale IPs periodically (keep dict bounded)
        if len(_rate_limits) > 1000:
            cutoff = now - _RATE_LIMIT_WINDOW * 2
            stale_ips = [ip for ip, ts in _rate_limits.items() if not ts or ts[-1] < cutoff]
            for ip in stale_ips:
                _rate_limits.pop(ip, None)


_CREDENTIALED_URL_RE = re.compile(r"://[^/\s@]+@")


def _redact_url(text: str) -> str:
    """Strip `user:token@` out of any URL in `text`.

    Takes text rather than a URL so the same helper covers both jobs: what
    /api/status hands back, and git's error messages (which quote the remote,
    and the remote may carry the injected GIT_TOKEN).
    """
    return _CREDENTIALED_URL_RE.sub("://", text) if text else text


# _request_base_url (this dashboard's URL guessed from Host/X-Forwarded-Proto)
# is gone: its only two callers baked the result into a generated CI workflow
# that POSTs QUALITYFLOW_API_KEY, and both now use _key_carrying_base_url.
# Don't reintroduce it — a client-controlled header is not this host's name.


def _key_carrying_base_url() -> str:
    """This dashboard's URL for a generated CI workflow that POSTs our API key.

    SEC01-C29: both the request body and the Host header are caller-controlled,
    so neither may name the host that receives QUALITYFLOW_API_KEY — a generated
    workflow is committed to someone else's repo and runs unattended. Only the
    operator-configured value is trusted; unset is a 503, never a guess.
    """
    if not _BASE_URL:
        raise HTTPException(
            503,
            "QUALITYFLOW_BASE_URL is not configured. Set it (Helm: dashboardUrl) "
            "before onboarding — the generated workflow POSTs QUALITYFLOW_API_KEY "
            "to this URL, so it cannot be taken from the request.",
        )
    return _BASE_URL


def _insecure_cookies() -> bool:
    """Session cookie is Secure unless explicitly opted out of.

    It used to be Secure only when OIDC_REDIRECT_URI/QUALITYFLOW_BASE_URL began
    with https — behind a TLS-terminating Route neither has to, and the session
    cookie then travelled in the clear.
    """
    return os.environ.get("QF_INSECURE_COOKIES", "").lower() in ("1", "true", "yes")


def _safe_dest(dest: str) -> str:
    """Post-login redirect target, restricted to a path on this host.

    "//evil.tld" and "/\\evil.tld" are protocol-relative URLs, not paths —
    browsers follow them off-site, so a bare startswith("/") is not a guard.
    """
    return "/" if not dest.startswith("/") or dest[:2] in ("//", "/\\") else dest


_MAX_COVERAGE_BYTES = 10 * 1024 * 1024
# The JSON coverage routes cap the `data` field at _MAX_COVERAGE_BYTES, so the
# envelope (field names, metadata, base64 padding) needs headroom above it or a
# payload the post-parse check accepts would be rejected at the door.
_MAX_COVERAGE_JSON_BYTES = _MAX_COVERAGE_BYTES + 1024 * 1024


def _reject_oversize_body(request: Request, limit: int) -> None:
    """413 on a declared Content-Length over `limit`, *before* the body is read.

    The post-read `len(body) > limit` checks are the real enforcement (a client
    can lie or omit Content-Length), but by the time they run the whole body is
    already resident — this closes that window for the honest-but-huge case.
    A non-numeric header is ignored rather than 400'd: the body-size check
    behind it still holds. [D01-35]
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"Request body too large. Maximum {limit // (1024 * 1024)} MB.")


def _check_api_key_or_origin(request: Request, x_api_key: str, jira_id: str = ""):
    """Every write endpoint's gate: the caller must prove who they are by one
    of the configured ways (_write_identity). No-op in dev mode (none set).
    With `jira_id`, the change is to that ticket's documents or runs, which
    are its owner's (_check_owner).
    (The name predates the other ways; the Referer bypass it once had is gone.)"""
    if not _members_isolated():
        return
    who = _write_identity(request, x_api_key)
    if who is None:
        raise HTTPException(403, _auth_hint())
    if who["source"] == "proxy" and not _same_site(request):
        # The proxy's cookie rides along on any site's form post; the custom
        # headers and the SameSite=lax SSO cookie the other ways use do not.
        raise HTTPException(403, "Changes must come from the dashboard's own pages.")
    if jira_id:
        _check_owner(who, jira_id)


async def _check_identity(request: Request, x_api_key: str, jira_id: str = "") -> None:
    """_check_api_key_or_origin for async handlers: the Jira and GitHub
    lookups are blocking HTTP calls, so when one is needed it runs in a
    thread, never on the event loop."""
    if (_members_isolated() and _needs_lookup(request)
            and _write_identity(request, x_api_key, network=False) is None):
        await asyncio.to_thread(_check_api_key_or_origin, request, x_api_key, jira_id)
    else:
        _check_api_key_or_origin(request, x_api_key, jira_id)


def _ticket_owner(state: dict | None) -> tuple[str, str]:
    """(owner, display name) of a ticket's work: the recorded owner, else
    whoever first ran a phase of it under their own name. ("", "") when no
    named person has, and such a ticket is open to everyone signed in."""
    state = state or {}
    if str(state.get("owner") or "").lower() not in _NO_ONE:
        return str(state["owner"]), str(state.get("owner_name") or "")
    import qf_metrics
    runs = [a for p in (state.get("phases") or {}).values() if isinstance(p, dict)
            for a in qf_metrics.phase_attempts(p) if str(a.get("actor") or "").lower() not in _NO_ONE]
    if not runs:
        return "", ""
    # An attempt with no time recorded sorts last ("~" is after every digit).
    first = min(runs, key=lambda a: str(a.get("started_ts") or a.get("finished_ts") or "~").replace("T", " "))
    return str(first["actor"]), str(first.get("actor_name") or "")


def _pin_owner(state: dict, who: dict | None = None) -> None:
    """Write the ticket's owner into its state, so it no longer depends on run
    history: whoever _ticket_owner says, else `who` when they are a named
    person. A ticket nobody named has touched stays unowned."""
    owner, name = _ticket_owner(state)
    if not owner and who and who["actor"].lower() not in _NO_ONE:
        owner, name = who["actor"], who["actor_name"]
    if owner:
        state["owner"], state["owner_name"] = owner, name


def _same_person(a: str, b: str) -> bool:
    """One person under two sign-in ways: the same name, or a short cluster
    username ("ada") and the email it starts ("ada@example.com")."""
    a, b = a.strip().lower(), b.strip().lower()
    if not a or not b:
        return False
    return a == b or (("@" in a) != ("@" in b) and a.split("@")[0] == b.split("@")[0])


def _check_owner(who: dict, jira_id: str) -> None:
    """Refuse a change to a ticket's documents or runs by anyone but its owner,
    the people the owner shared it with, and QF_ADMINS (#225). It guards
    against accidents between named people, so it applies only where people
    sign in under their own name: the shared key (CI, peer dashboards, whoever
    runs this dashboard) passes. Reviewing stays open to everyone: adding a
    note, approving, rejecting."""
    if not _OWNER_ONLY or who["source"] == "team_key" or not re.fullmatch(r"[A-Z]+-\d+", jira_id):
        return
    state = _read_state(_state_dir(jira_id) / "pipeline_state.yaml") or {}
    owner, name = _ticket_owner(state)
    if not owner:
        return
    if _is_one_of(who, [owner, *(str(p) for p in state.get("shared_with") or []), *_ADMINS]):
        return
    raise HTTPException(403, f"This is {name or owner}'s work, so only they can change it or run things on it. "
                             "Ask them to share it with you" + (" (Share, on the ticket's page)." if _ADMINS else
                             ", or take it over (both on the ticket's page)."))


def _is_one_of(who: dict, people) -> bool:
    return any(_same_person(mine, other) for mine in (who["actor"], who["email"]) for other in people)


def _owner_identity(request: Request, x_api_key: str, who: dict) -> dict:
    """Who a ticket is owned under: the name the owner check will see on this
    person's next change (their sign-in), which is not always the one their
    run is recorded under (`who`: the Jira account from Settings comes first
    there). The shared key names no one, so then it is `who`."""
    signed_in = _write_identity(request, x_api_key)
    return signed_in if signed_in and signed_in["source"] != "team_key" else who


def _needs_lookup(request: Request) -> bool:
    """The request carries a token that only Jira or GitHub can vouch for."""
    h = request.headers
    return bool((_AUTH_JIRA and h.get("x-jira-token")) or (_AUTH_GITHUB_ORG and h.get("x-github-token")))


def _same_site(request: Request) -> bool:
    """Sent by this dashboard's own pages: Sec-Fetch-Site when the browser
    sends it (all current ones do), else an Origin matching the Host."""
    site = request.headers.get("sec-fetch-site", "")
    if site:
        return site in ("same-origin", "none")
    origin = request.headers.get("origin", "")
    return not origin or urllib.parse.urlparse(origin).netloc == request.headers.get("host", "")


def _auth_hint() -> str:
    """The 403 text: what this server accepts, in words a person can act on.
    Mentions Settings when one applies, which makes the page open Settings."""
    ways = []
    if _OIDC_ENABLED:
        ways.append("sign in (top right)")
    if _PROXY_SECRET:
        ways.append("open the dashboard through its sign-in page")
    if _AUTH_JIRA:
        ways.append("enter your Jira email and API token in Settings")
    if _AUTH_GITHUB_ORG:
        ways.append(f"enter your GitHub token in Settings (as a member of {_AUTH_GITHUB_ORG})")
    if _API_KEYS_FILE:
        ways.append("enter your personal dashboard key in Settings")
    if _API_KEY:
        ways.append("enter the team's dashboard key in Settings (ask whoever runs this dashboard)")
    return "This dashboard doesn't know who you are yet. To make changes, " + "; or ".join(ways) + "."


# ---------------------------------------------------------------------------
# Auth — OIDC/SSO (optional, per-cluster). Unconfigured → behaves exactly as
# before: API-key for writes, anonymous reads. When configured, a logged-in
# session (or the shared API key, for CI/peer machines) is required.
# ---------------------------------------------------------------------------

_OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
_OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
_OIDC_DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL", "") or (
    os.environ["OIDC_ISSUER"].rstrip("/") + "/.well-known/openid-configuration"
    if os.environ.get("OIDC_ISSUER") else "")
_OIDC_REDIRECT_URI = os.environ.get("OIDC_REDIRECT_URI", "")  # override behind a TLS-terminating proxy
_OIDC_ALLOWED_DOMAINS = [d.strip().lower() for d in os.environ.get("OIDC_ALLOWED_DOMAINS", "").split(",") if d.strip()]
_OIDC_ALLOWED_GROUPS = [g.strip() for g in os.environ.get("OIDC_ALLOWED_GROUPS", "").split(",") if g.strip()]
_OIDC_PUBLIC_READ = os.environ.get("OIDC_PUBLIC_READ", "").lower() in ("1", "true", "yes")
_SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
_OIDC_ENABLED = bool(_OIDC_CLIENT_ID and _OIDC_CLIENT_SECRET and _OIDC_DISCOVERY_URL)


def _members_isolated() -> bool:
    """A shared team server (API key or SSO on): every run and push must use
    the clicking member's own credentials, never the pod's. The one place this
    is decided — the run/push gates and pipeline_runner's env strip all key off
    it (the runner is told, it does not re-derive it)."""
    return bool(_API_KEY or _OIDC_ENABLED or _API_KEYS_FILE or _AUTH_JIRA
                or _AUTH_GITHUB_ORG or _PROXY_SECRET)


def _auth_modes() -> list[str]:
    """The sign-in ways this server accepts, for /api/status and the page."""
    return [m for m, on in (("oidc", _OIDC_ENABLED), ("proxy", bool(_PROXY_SECRET)),
                            ("jira", _AUTH_JIRA), ("github", bool(_AUTH_GITHUB_ORG)),
                            ("personal_key", bool(_API_KEYS_FILE)), ("team_key", bool(_API_KEY)))
            if on]

_oauth = None
_AUTH_EXEMPT_PREFIXES = ("/auth/", "/healthz", "/readyz", "/favicon", "/metrics")


def _machine_authorized(request: Request) -> bool:
    """True if the request carries the shared API key (CI upload, peer rollup).
    Accepts it as X-API-Key or Authorization: Bearer."""
    if not _API_KEY:
        return False
    key = request.headers.get("x-api-key", "")
    if not key:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    return bool(key) and hmac.compare_digest(key, _API_KEY)


def _session_user(request: Request):
    """Logged-in user dict from the session, or None. Safe when SSO is off."""
    try:
        return request.session.get("user")
    except (AssertionError, AttributeError):
        return None  # SessionMiddleware not installed (SSO disabled)


def _authorized_user(email: str, groups) -> bool:
    """Enforce optional domain/group allowlists on an authenticated identity."""
    if _OIDC_ALLOWED_DOMAINS and email.rpartition("@")[2] not in _OIDC_ALLOWED_DOMAINS:
        return False
    if _OIDC_ALLOWED_GROUPS and not (set(groups or []) & set(_OIDC_ALLOWED_GROUPS)):
        return False
    return True


def _domain_ok(email: str) -> bool:
    """QF_AUTH_ALLOWED_DOMAINS, when set, limits who the Jira and personal-key
    ways let in by email domain. SSO has OIDC_ALLOWED_DOMAINS; the cluster
    login lets in whoever the cluster (and the proxy's --openshift-sar) does."""
    return not _AUTH_ALLOWED_DOMAINS or email.rpartition("@")[2].lower() in _AUTH_ALLOWED_DOMAINS


_personal_keys_cache: tuple[float, dict[str, dict]] = (0.0, {})


def _personal_keys() -> dict[str, dict]:
    """sha256(key) -> {name, email} from QF_API_KEYS_FILE (a list of
    {name, email, sha256}; scripts/qf_personal_key.py writes a line). Re-read
    when the file changes, so adding or removing a person needs no restart.
    An unreadable file means no personal keys, never an open door."""
    global _personal_keys_cache
    try:
        mtime = os.path.getmtime(_API_KEYS_FILE)
        if mtime == _personal_keys_cache[0]:
            return _personal_keys_cache[1]
        rows = yaml.safe_load(Path(_API_KEYS_FILE).read_text()) or []
        keys = {str(r["sha256"]).strip().lower(): {"name": str(r.get("name") or ""),
                                                   "email": str(r.get("email") or "").lower()}
                for r in rows if isinstance(r, dict) and r.get("sha256")}
    except Exception as e:
        logger.warning("QF_API_KEYS_FILE unreadable: %s", type(e).__name__)
        return {}
    _personal_keys_cache = (mtime, keys)
    return keys


_github_member_cache: dict[str, tuple[float, dict | None]] = {}
_github_member_lock = threading.Lock()
_GITHUB_MEMBER_MAX = 256
_sign_in_failures: dict[str, list[float]] = {}
_sign_in_failures_lock = threading.Lock()
_SIGN_IN_FAILURES_MAX = 10  # failed Jira/GitHub checks per client per _RATE_LIMIT_WINDOW


def _sign_in_blocked(request: Request, failed: bool = False) -> bool:
    """True when this client has failed too many Jira/GitHub sign-in checks
    lately: each one is a login attempt against someone's account, made from
    our address. failed=True records one more."""
    key, now = _client_key(request), time.time()
    with _sign_in_failures_lock:
        recent = [t for t in _sign_in_failures.get(key, []) if now - t < _RATE_LIMIT_WINDOW]
        if failed:
            recent.append(now)
        if recent:
            _sign_in_failures[key] = recent
        else:
            _sign_in_failures.pop(key, None)
        if len(_sign_in_failures) > 1000:  # keep it bounded
            _sign_in_failures.clear()
        return len(recent) >= _SIGN_IN_FAILURES_MAX


def _github_member(token: str) -> dict | None:
    """{login, name, email} when `token` belongs to a member of
    QF_AUTH_GITHUB_ORG, else None. The membership has to be visible to the
    token: public, or a token with read:org. Answers (yes and no) are cached
    for an hour per sha256(token); a GitHub outage is not cached."""
    if not (token and _AUTH_GITHUB_ORG):
        return None
    key = hashlib.sha256(token.encode()).hexdigest()
    with _github_member_lock:
        hit = _github_member_cache.get(key)
    if hit and time.time() - hit[0] < _JIRA_IDENTITY_TTL:
        return hit[1]
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
    try:
        with urllib.request.urlopen(urllib.request.Request("https://api.github.com/user", headers=headers),
                                    timeout=5, context=ssl.create_default_context()) as resp:
            me = json.loads(resp.read())
        login = me.get("login") or ""
        url = f"https://api.github.com/orgs/{urllib.parse.quote(_AUTH_GITHUB_ORG)}/members/{urllib.parse.quote(login)}"
        try:  # 204 = member; 302/404 = not a member, or a membership the token can't see
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=5, context=ssl.create_default_context()) as resp:
                member = resp.status == 204
        except urllib.error.HTTPError as e:
            if e.code not in (302, 404):
                raise
            member = False
        result = ({"login": login, "name": me.get("name") or login,
                   "email": (me.get("email") or "").lower()} if login and member else None)
    except urllib.error.HTTPError as e:
        if e.code != 401:  # a GitHub outage or rate limit is not an answer
            logger.warning("GitHub sign-in check failed: HTTP %s", e.code)
            return None
        result = None  # bad token
    except Exception as e:
        logger.warning("GitHub sign-in check failed: %s", type(e).__name__)
        return None
    with _github_member_lock:
        if len(_github_member_cache) >= _GITHUB_MEMBER_MAX:
            _github_member_cache.pop(next(iter(_github_member_cache)))  # oldest
        _github_member_cache[key] = (time.time(), result)
    return result


def _write_identity(request: Request, x_api_key: str = "", network: bool = True) -> dict | None:
    """Who is making this write, by the first configured way that proves it,
    or None. Same shape as _actor_identity: {actor, actor_name, email, source}.
    The Jira and GitHub ways ask those services (blocking, on a cache miss):
    async callers go through _check_identity / asyncio.to_thread, and
    network=False skips them."""
    def who(actor, name, email, source):
        return {"actor": actor, "actor_name": name, "email": email, "source": source}

    user = _session_user(request)
    if user:
        email = user.get("email") or ""
        return who(email or user.get("name") or "sso-user", user.get("name") or "", email, "oidc")
    h = request.headers
    # The cluster login (oauth-proxy) passes the signed-in user as HTTP Basic
    # auth with a password only it and we know, so a request that went round
    # it can't claim a user. The Basic user is only the part of the cluster
    # username before "@"; the whole username comes in X-Forwarded-Email. That
    # header alone proves nothing (the proxy leaves a client's own copy in
    # place for a user with no email, e.g. one from its password file), so it
    # counts only next to the proxy's password and only when it names the same
    # user. A user with no "@" gets "<name>@cluster.local", which is no email.
    auth = h.get("authorization", "")
    if _PROXY_SECRET and auth.lower().startswith("basic "):
        try:
            user, _, password = base64.b64decode(auth[6:].strip()).decode().partition(":")
        except Exception:
            user, password = "", ""
        if user and password and hmac.compare_digest(password.encode(), _PROXY_SECRET.encode()):
            email = user.lower() if "@" in user else ""
            forwarded = h.get("x-forwarded-email", "").strip().lower()
            name, _, domain = forwarded.partition("@")
            if not email and name == user.lower() and domain and "@" not in domain and domain != "cluster.local":
                email = forwarded
            return who(email or user, user, email, "proxy")
    key = (x_api_key or h.get("x-api-key", "")).strip()
    if not key and h.get("authorization", "").lower().startswith("bearer "):
        key = h["authorization"][7:].strip()
    if key and _API_KEYS_FILE:
        person = _personal_keys().get(hashlib.sha256(key.encode()).hexdigest())
        if person and _domain_ok(person["email"]):
            return who(person["email"] or person["name"], person["name"], person["email"], "personal_key")
    if key and _API_KEY and hmac.compare_digest(key, _API_KEY):
        return who("api-key", "", "", "team_key")
    jira_user, jira_token = h.get("x-jira-username", "").strip(), h.get("x-jira-token", "").strip()
    gh_token = h.get("x-github-token", "").strip()
    tried = (_AUTH_JIRA and jira_user and jira_token) or (_AUTH_GITHUB_ORG and gh_token)
    if not (network and tried) or _sign_in_blocked(request):
        return None
    if _AUTH_JIRA and jira_user and jira_token:
        ident, _err = _jira_identity(jira_user, jira_token, _team_jira_url())
        if ident and _domain_ok(ident["email"]):
            return who(ident["email"] or ident["account_id"], ident["display_name"], ident["email"], "jira")
    if _AUTH_GITHUB_ORG and gh_token:
        gh = _github_member(gh_token)
        if gh:
            return who(gh["email"] or gh["login"], gh["name"], gh["email"], "github")
    _sign_in_blocked(request, failed=True)
    return None


def _team_jira_url() -> str:
    """The Jira that Jira sign-in asks: JIRA_URL, else the first project's
    jira.yaml (a team dashboard serves one team's Jira)."""
    url = _jira_base_url()
    if url != _JIRA_URL_PLACEHOLDER:
        return url
    for project in sorted(p.name for p in (CONFIG / "projects").glob("*") if p.is_dir()):
        url = _jira_base_url(project)
        if url != _JIRA_URL_PLACEHOLDER:
            return url
    return url


_JIRA_IDENTITY_TTL = 3600
_JIRA_IDENTITY_MAX = 256
_jira_identity_cache: dict[str, tuple[float, dict | None, str | None]] = {}
_jira_identity_lock = threading.Lock()


def _jira_identity(username: str, token: str, base_url: str) -> tuple[dict | None, str | None]:
    """(identity, error) for a member's own Jira credentials, via GET /myself.

    identity = {account_id, email, display_name}. 401 -> (None, "invalid Jira
    credentials"); 403 (CAPTCHA/lockout), network and other failures, or no
    Jira URL -> (None, <reason>) — callers fall back to the old attribution,
    never block. Successes and 401s are cached per sha256(base_url, username,
    token) for an hour; everything else is not.
    The token only ever goes into the Authorization header — never a log line.
    """
    if not (username and token):
        return None, None
    if not base_url or base_url == _JIRA_URL_PLACEHOLDER:
        return None, "Jira URL not configured on this dashboard"
    key = hashlib.sha256(f"{base_url}\0{username}\0{token}".encode()).hexdigest()
    now = time.time()
    with _jira_identity_lock:
        hit = _jira_identity_cache.get(key)
    if hit and now - hit[0] < _JIRA_IDENTITY_TTL:
        return hit[1], hit[2]
    creds = base64.b64encode(f"{username}:{token}".encode()).decode()
    req = urllib.request.Request(f"{base_url}/rest/api/2/myself", headers={
        "Authorization": f"Basic {creds}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, context=_jira_ssl_context(), timeout=5) as resp:
            raw = json.loads(resp.read())
        # Cloud has accountId; Server/DC has key/name instead. emailAddress can be
        # hidden by the user's Atlassian privacy settings.
        result = ({"account_id": raw.get("accountId") or raw.get("key") or raw.get("name") or "",
                   "email": (raw.get("emailAddress") or "").lower(),
                   "display_name": raw.get("displayName") or ""}, None)
        if not (result[0]["account_id"] or result[0]["email"]):
            return None, None
    except urllib.error.HTTPError as e:
        if e.code != 401:  # 403 can be a transient CAPTCHA/lockout — not cached
            logger.warning("jira identity lookup failed: HTTP %s", e.code)
            return None, (f"Jira refused the credentials (HTTP 403 — possibly a CAPTCHA or lockout; "
                          f"log in to Jira in a browser and retry)" if e.code == 403
                          else f"Jira returned HTTP {e.code}")
        result = (None, "invalid Jira credentials")
    except Exception as e:
        logger.warning("jira identity lookup failed: %s", type(e).__name__)
        return None, "could not reach Jira"
    with _jira_identity_lock:
        if len(_jira_identity_cache) >= _JIRA_IDENTITY_MAX:
            _jira_identity_cache.pop(next(iter(_jira_identity_cache)))  # oldest insert
        _jira_identity_cache[key] = (now, *result)
    return result


def _actor_identity(request: Request, x_api_key: str = "", body: dict | None = None,
                    project_id: str | None = None) -> dict:
    """{actor, actor_name, email, source[, error]} for attribution.

    Order: OIDC session user -> the member's own Jira identity, verified
    server-side from the jira_username/jira_token in `body` (what Settings >
    Verify checks) -> any other sign-in way (_write_identity) -> "api-key" /
    "anonymous". Anything the client merely *claims* (display name, a cached
    email) never lands here — same rule as approve_phase's claimed_name."""
    user = _session_user(request)
    if user:
        email = user.get("email") or ""
        return {"actor": email or user.get("name") or "sso-user", "actor_name": user.get("name") or "",
                "email": email, "source": "oidc"}
    body = body if isinstance(body, dict) else {}
    ident, error = _jira_identity(str(body.get("jira_username") or "").strip(),
                                  str(body.get("jira_token") or "").strip(), _jira_base_url(project_id))
    if ident:
        return {"actor": ident["email"] or ident["account_id"], "actor_name": ident["display_name"],
                "email": ident["email"], "source": "jira"}
    signed_in = _write_identity(request, x_api_key)
    if signed_in and signed_in["source"] != "team_key":  # the shared key names no one
        return dict(signed_in, error=error) if error else signed_in
    out = {"actor": "api-key" if x_api_key or _machine_authorized(request) else "anonymous",
           "actor_name": "", "email": "", "source": "none"}
    if error:
        out["error"] = error
    return out


def _resolve_actor(request: Request, x_api_key: str = "", body: dict | None = None,
                   project_id: str | None = None) -> str:
    """Best-effort identity for audit logging — see _actor_identity."""
    return _actor_identity(request, x_api_key, body, project_id)["actor"]


def _audit(action: str, actor: str, jira_id: str = "-", phase: str = "-", **fields) -> None:
    """Record one audit event: the stdout line the routes already emitted, plus
    a durable JSON line under outputs/.audit/audit.jsonl.

    logger.info alone lands in the container's stdout buffer, which nobody reads
    back and no restart survives (OBS-01-F6). One append-only log for the whole
    dashboard rather than one per ticket: the ticket's own state dir is exactly
    what DELETE /api/pipelines/{id} destroys, so a per-ticket log would take the
    record of its own deletion with it.

    ponytail: append-only, never rotated — an audit log that silently drops the
    oldest events is worse than a large one. Ship a log shipper (or a size cap
    with an archive) if a deployment ever outgrows the file.
    """
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    logger.info("audit action=%s jira_id=%s phase=%s actor=%s %s",
                action, jira_id, phase, actor, extra)
    path = OUTPUTS / ".audit" / "audit.jsonl"
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "action": action,
           "jira_id": jira_id, "phase": phase, "actor": actor, **fields}
    if _request_id_ctx.get():  # the id the person sees on an error, and every log line carries
        row["request_id"] = _request_id_ctx.get()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _yaml_lock(path), open(path, "a") as f:  # append-only: no read-modify-write to lose
            f.write(json.dumps(row, default=str) + "\n")
            f.flush()
    except Exception:
        logger.exception("audit append failed for action=%s", action)


class AuthMiddleware(BaseHTTPMiddleware):
    """Gate every request behind a session (or API key) when SSO is enabled.
    Browsers get redirected to login; API/XHR callers get 401."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (request.method == "OPTIONS"
                or path.startswith(_AUTH_EXEMPT_PREFIXES)
                or _write_identity(request, network=False) is not None
                or (request.method not in ("GET", "HEAD") and _needs_lookup(request)
                    and await asyncio.to_thread(_write_identity, request) is not None)
                or (_OIDC_PUBLIC_READ and request.method in ("GET", "HEAD"))):
            return await call_next(request)
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            request.session["post_login"] = request.url.path
            return RedirectResponse("/auth/login")
        return JSONResponse({"detail": "Authentication required" if request.method in ("GET", "HEAD")
                             else _auth_hint()}, status_code=401)


def _setup_oidc() -> None:
    """Register the OIDC client + session/auth middleware. No-op when unconfigured."""
    global _oauth
    if not _OIDC_ENABLED:
        return
    if not _SESSION_SECRET:
        raise RuntimeError("SESSION_SECRET must be set when OIDC/SSO is configured")
    from authlib.integrations.starlette_client import OAuth
    from starlette.middleware.sessions import SessionMiddleware

    _oauth = OAuth()
    _oauth.register(
        name="oidc",
        server_metadata_url=_OIDC_DISCOVERY_URL,
        client_id=_OIDC_CLIENT_ID,
        client_secret=_OIDC_CLIENT_SECRET,
        client_kwargs={"scope": "openid email profile"},
    )
    # SessionMiddleware must wrap AuthMiddleware so request.session is populated
    # first; last-added is outermost, so add Auth then Session.
    app.add_middleware(AuthMiddleware)
    if _insecure_cookies():
        logger.warning("QF_INSECURE_COOKIES is set — the session cookie will be sent over "
                       "plain HTTP. Local development only.")
    app.add_middleware(
        SessionMiddleware,
        secret_key=_SESSION_SECRET,
        same_site="lax",  # required so the cookie survives the IdP callback redirect
        https_only=not _insecure_cookies(),
        max_age=8 * 3600,
    )
    logger.info("OIDC/SSO enabled (discovery=%s, public_read=%s)", _OIDC_DISCOVERY_URL, _OIDC_PUBLIC_READ)


@app.get("/auth/login")
async def auth_login(request: Request):
    if not _OIDC_ENABLED or _oauth is None:
        raise HTTPException(404, "SSO is not enabled")
    redirect_uri = _OIDC_REDIRECT_URI or str(request.url_for("auth_callback"))
    try:
        # authorize_redirect() lazily fetches the IdP discovery document over
        # HTTP. Unreachable IdP => a stack-trace 500 on the login link; mirror
        # the callback handler and return a plain upstream-failure status.
        return await _oauth.oidc.authorize_redirect(request, redirect_uri)
    except Exception as e:
        logger.warning("OIDC discovery failed: %s", _redact_url(str(e)))
        raise HTTPException(503, "SSO temporarily unavailable")


@app.get("/auth/callback", name="auth_callback")
async def auth_callback(request: Request):
    if not _OIDC_ENABLED or _oauth is None:
        raise HTTPException(404, "SSO is not enabled")
    try:
        token = await _oauth.oidc.authorize_access_token(request)  # validates the id_token via JWKS
    except Exception as e:
        logger.warning("OIDC callback failed: %s", e)
        raise HTTPException(403, "Authentication failed")
    info = token.get("userinfo") or {}
    email = (info.get("email") or "").lower()
    groups = info.get("groups") or info.get("roles") or []
    if not _authorized_user(email, groups):
        raise HTTPException(403, "Your account is not authorized for this dashboard")
    request.session["user"] = {"email": email,
                               "name": info.get("name") or info.get("preferred_username") or email}
    return RedirectResponse(_safe_dest(request.session.pop("post_login", "/") or "/"))


@app.get("/auth/logout")
async def auth_logout(request: Request):
    request.session.pop("user", None)
    return RedirectResponse("/")


_setup_oidc()


# ---------------------------------------------------------------------------
# Git Sync — pulls outputs from GitLab in production
# ---------------------------------------------------------------------------

_git_sync_lock = threading.Lock()
_last_sync: str | None = None
# Full-precision companion to _last_sync, which is truncated to whole seconds
# for display. Used as the "has the dashboard edited this since?" floor in the
# sync merge policy, where a second of slop reads every file as locally edited.
_last_sync_ts: float = 0.0
_shutdown_event = threading.Event()  # signals the git-sync loop to stop on shutdown
_GIT_SYNC_TIMEOUT = int(os.environ.get("GIT_SYNC_TIMEOUT", "120"))  # seconds; SIGKILLs a hung git
# Belt and braces for a remote that answers but dribbles: abort a transfer that
# stays under 1 KB/s for 30s. git honours these only for http(s) transports.
_GIT_SLOW_ENV = {"GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "30"}


def _git_auth_env(url: str) -> dict:
    """GIT_TOKEN for one git command, for an http(s) remote that carries no
    credentials of its own — as an http.extraHeader passed through git's
    GIT_CONFIG_COUNT/KEY/VALUE env (git >= 2.31), so it is never in argv and
    never written to disk. It used to go into the remote URL, which git stores
    in the scratch clone's .git/config — readable by every pipeline run (same
    UID). x-access-token is GitHub's username for a PAT and GitLab/Gitea accept
    any username, so one Basic header covers all three.
    """
    token = os.environ.get("GIT_TOKEN", "")
    parts = urllib.parse.urlsplit(url)
    if not token or parts.scheme not in ("http", "https") or "@" in parts.netloc:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def _repo_identity(url: str) -> tuple[str, str]:
    """(host, path) of a git URL with any embedded credentials dropped — the
    part that says *which repo*, so a rotated token never reads as a move."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1].lower()  # hostnames are case-insensitive, paths are not
    path = parts.path.rstrip("/")
    return host, path[:-4] if path.endswith(".git") else path


_GIT_SCRATCH = Path("/tmp/qualityflow-repo")  # clone/pull workspace; module-level so tests can repoint it
_GIT_SYNC_MANIFEST = ".git-sync-manifest.json"


def _prune_unsynced_config(synced_rel: set[str], had_config: bool) -> None:
    """Remove config files a previous sync pulled from git and git has since
    dropped upstream — a project deleted from the repo stops resolving. [D01-25]

    Scoped by a manifest of what the *last* sync actually copied, not by "every
    local file the clone doesn't have": a project authored through the dashboard
    was never in the manifest, so it is never pruned. That is the reason a plain
    dst-minus-src walk was not safe here. outputs/ is deliberately left alone —
    it holds artifacts the dashboard itself writes.

    ponytail: files only. An emptied project directory is left behind; nothing
    resolves a directory without its project.yaml, so it is inert.
    """
    if not had_config:
        return  # clone carries no config/ — this sync delivered nothing, prune nothing
    manifest = CONFIG / _GIT_SYNC_MANIFEST
    try:
        previous = set(json.loads(manifest.read_text()))
    except Exception:
        previous = set()
    for rel in sorted(previous - synced_rel):
        # The manifest lives on the same writable PVC as the data, so treat it
        # as untrusted input rather than as something only we ever wrote.
        if not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts:
            continue
        stale = CONFIG / rel
        if stale.is_file():
            stale.unlink()
            logger.info("Git sync: pruned config/%s (removed upstream)", rel)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(sorted(synced_rel)))


def _git_sync() -> dict:
    """Pull latest changes from the configured Git remote."""
    global _last_sync, _last_sync_ts
    repo_url = os.environ.get("GIT_REPO_URL", "")
    branch = os.environ.get("GIT_BRANCH", "main")

    if not repo_url:
        return {"status": "skipped", "reason": "GIT_REPO_URL not set (local mode)"}

    # Non-blocking: a second caller returns immediately instead of parking a
    # threadpool thread behind the first one's git process. 45 concurrent
    # /api/sync calls used to queue on this lock and starve the anyio pool.
    if not _git_sync_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        try:
            import shutil

            import git  # type: ignore[import-untyped]

            # Clone/pull into a scratch directory, then copy data into the app
            repo_path = _GIT_SCRATCH
            git_env = {**_GIT_SLOW_ENV, **_git_auth_env(repo_url)}
            repo = git.Repo(repo_path) if (repo_path / ".git").exists() else None
            # W3-noted: set_url below rewrites origin unconditionally, so a
            # scratch clone left behind by a different GIT_REPO_URL would be
            # pulled into. Unrelated history makes the ff-only pull fail loudly
            # rather than merge foreign content, but re-cloning is cheaper than
            # diagnosing that. Host+path only — a clone written by an older
            # build stores a URL carrying the token.
            if repo is not None and _repo_identity(repo.remotes.origin.url) != _repo_identity(repo_url):
                logger.warning("Scratch clone at %s points at %s, not %s — re-cloning",
                               repo_path, _redact_url(repo.remotes.origin.url), _redact_url(repo_url))
                shutil.rmtree(repo_path, ignore_errors=True)
                repo = None
            if repo is not None:
                repo.git.update_environment(**git_env)  # picks up a rotated GIT_TOKEN
                origin = repo.remotes.origin
                origin.set_url(repo_url)  # token-free; also scrubs one an older build stored
                origin.fetch(kill_after_timeout=_GIT_SYNC_TIMEOUT)
                origin.pull(branch, ff_only=True, kill_after_timeout=_GIT_SYNC_TIMEOUT)
            else:
                # No .git here, but the path may still exist — a clone killed
                # mid-way, or a scratch tree left by something else. git clone
                # refuses a non-empty destination, so sync would fail on every
                # pass until someone deleted the dir by hand. Start clean.
                shutil.rmtree(repo_path, ignore_errors=True)
                repo_path.mkdir(parents=True, exist_ok=True)
                git.Repo.clone_from(repo_url, repo_path, branch=branch, depth=1,
                                    env=git_env, kill_after_timeout=_GIT_SYNC_TIMEOUT)

            # Sync into the mounted data dirs, NOT ROOT/*: in-cluster those are
            # separate PVCs (QF_OUTPUTS_DIR/QF_CONFIG_DIR) while ROOT is the
            # read-mostly image layer, so writing to ROOT/outputs succeeded and
            # was then never read by anything.
            # config/ is synced because GIT_REPO_URL is documented as "pull
            # pipeline config from git instead of the bundled default".
            #
            # git no longer blanket-wins over config/: a file whose mtime is
            # newer than the last successful sync was edited through the
            # dashboard/API since git last spoke, and keeps its local content
            # (D01-24). git still wins on the first sync (no floor yet) and on
            # every file the dashboard has not touched. ponytail: mtime, not a
            # 3-way merge — the unit is the whole file, and a file edited on
            # both sides keeps the local edit until someone resolves it.
            sync_floor = _last_sync_ts
            synced_rel: set[str] = set()
            for sub, dst in (("outputs", OUTPUTS), ("config", CONFIG)):
                src = repo_path / sub
                if not src.is_dir():
                    continue
                for item in src.rglob("*"):
                    rel = item.relative_to(src)
                    target = dst / rel
                    if item.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if sub == "config":
                        synced_rel.add(str(rel))
                    if target.exists():
                        local_mtime = target.stat().st_mtime
                        # outputs/ too: a dashboard edit, refine or run rewrote the
                        # file. outputs/ also keeps a file newer than the clone's
                        # copy, or the edit kept by one sync is reverted by the next
                        # (the floor moves past it) whenever git never changed it.
                        # Not for config/: it is seeded from the image, whose copies can
                        # be newer than the clone's, and git must still win there.
                        if ((sync_floor and local_mtime > sync_floor)
                                or (sub == "outputs" and local_mtime > item.stat().st_mtime)):
                            logger.info("Git sync: keeping locally edited %s/%s "
                                        "(modified after the last sync)", sub, rel)
                            continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)  # copy2: preserve mtime (duration/timeline metrics read it)
            _prune_unsynced_config(synced_rel, (repo_path / "config").is_dir())
            _invalidate_state_caches()  # bulk copy bypasses _atomic_write_text

            # Floor recorded after the copy: every file this sync wrote carries the
            # clone's mtime, which is older, so an untouched file never trips the
            # "locally edited" test on the next pass.
            _last_sync_ts = time.time()
            _last_sync = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return {"status": "ok", "synced_at": _last_sync, "branch": branch}
        except Exception as e:
            # git quotes the remote in its errors, and the remote may carry GIT_TOKEN
            msg = _redact_url(str(e))
            logger.warning("Git sync failed: %s", msg)
            return {"status": "error", "error": msg}
    finally:
        _git_sync_lock.release()


# Team repos (tests repo, product code, design docs) the pipeline analyzes. A
# laptop has its own clones and exports <NAME>_REPO_PATH; a dashboard pod has
# neither, so without this every dashboard run skipped LSP and the existing-test
# search. The image sets QF_REPOS_DIR; unset (a laptop) leaves this off.
_OPERATOR_ENV = frozenset(os.environ)  # variables the operator set: never overridden
_TEAM_REPO_TIMEOUT = int(os.environ.get("QF_REPOS_TIMEOUT", "900"))  # a large repo's first clone
_team_repos_lock = threading.Lock()
_team_repos_status: dict = {"status": "off"}


def _configured_team_repos() -> list[dict]:
    """Every repositories.yaml entry, across projects, that names an https url
    and a local_path_env — the variable the pipeline reads for its checkout."""
    out = []
    for f in sorted(CONFIG.glob("projects/*/repositories.yaml")):
        if f.parent.name == "example":
            continue
        try:
            data = _read_yaml(f) or {}
        except Exception:
            continue
        entries = [data.get(k) for k in ("primary_repo", "tier2_repo", "design_docs_repo")]
        entries += list(data.get("additional_repos") or [])
        out += [e for e in entries if isinstance(e, dict)
                and str(e.get("url", "")).startswith("https://")
                and re.fullmatch(r"[A-Z][A-Z0-9_]*", str(e.get("local_path_env", "")))]
    return out


def _team_repo_env() -> dict:
    """{local_path_env: checkout path} as this process has them now: what a run
    in a run container, which does not share this environment, is told."""
    names = {e["local_path_env"] for e in _configured_team_repos()}
    return {n: os.environ[n] for n in sorted(names) if os.environ.get(n)}


run_agent.repo_env = _team_repo_env


def _sync_team_repos() -> dict:
    """Shallow-clone each configured team repo under QF_REPOS_DIR (later passes
    fast-forward it) and point its local_path_env there, so dashboard runs —
    whose env is copied from this process — find the checkout like a laptop run.
    ponytail: one sequential pass; a slow first clone delays the others."""
    global _team_repos_status
    root = os.environ.get("QF_REPOS_DIR", "")
    if not root:
        return {"status": "off"}
    if not _team_repos_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        import git  # type: ignore[import-untyped]

        repos: dict[str, str] = {}
        for e in _configured_team_repos():
            env_var = e["local_path_env"]
            if env_var in _OPERATOR_ENV:
                repos[e["url"]] = "operator-set"
                continue
            host, path = _repo_identity(e["url"])
            dest = Path(root, re.sub(r"[^A-Za-z0-9_.-]", "_", path.strip("/").replace("/", "__")))
            git_env = {**_GIT_SLOW_ENV, **_git_auth_env(e["url"])}
            try:
                if (dest / ".git").exists():
                    repo = git.Repo(dest)
                    # A run may be using it (codegen collects generated tests in
                    # the tests repo): never move a checkout with local changes.
                    if not repo.is_dirty(untracked_files=True):
                        repo.git.update_environment(**git_env)
                        repo.remotes.origin.fetch(depth=1, kill_after_timeout=_TEAM_REPO_TIMEOUT)
                        repo.git.reset("--hard", "FETCH_HEAD")
                else:
                    shutil.rmtree(dest, ignore_errors=True)  # a clone killed mid-way
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    kw = {"branch": e["default_branch"]} if e.get("default_branch") else {}
                    git.Repo.clone_from(e["url"], dest, depth=1, single_branch=True, env=git_env,
                                        kill_after_timeout=_TEAM_REPO_TIMEOUT, **kw)
                os.environ[env_var] = str(dest)
                repos[e["url"]] = "ok"
            except Exception as exc:
                repos[e["url"]] = "error: " + _redact_url(str(exc))[:300]
                logger.warning("Team repo %s: %s", e["url"], repos[e["url"]])
        _team_repos_status = {"status": "ok", "synced_at": datetime.now(timezone.utc)
                              .isoformat(timespec="seconds"), "repos": repos}
        return _team_repos_status
    finally:
        _team_repos_lock.release()


def _start_team_repos_loop() -> None:
    if not os.environ.get("QF_REPOS_DIR"):
        return
    interval = int(os.environ.get("GIT_SYNC_INTERVAL", "300"))

    def loop():
        while not _shutdown_event.is_set():
            logger.info("Team repos: %s", _sync_team_repos().get("status"))
            if _shutdown_event.wait(interval):
                break

    threading.Thread(target=loop, daemon=True).start()


_lsp_warm_status: dict = {"status": "off"}


def _memory_short() -> bool:
    """Is this container past three quarters of its memory limit (cgroup v2)?
    False where there is no limit to read (a laptop)."""
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        return limit != "max" and int(Path("/sys/fs/cgroup/memory.current").read_text()) > 0.75 * int(limit)
    except (OSError, ValueError):
        return False


def _run_in_flight() -> bool:
    with _tasks_lock:
        return any(v.get("status") == "running" for v in _running_tasks.values())


def _start_lsp_warm_loop() -> None:
    """Warm the language-server cache of each Go checkout once per process, while
    no run is going (#233): a new pod starts with an empty cache, and a run's
    first code lookup then timed out. A run that starts meanwhile stops the load
    (the run's own server does it instead, and two at once could exhaust the
    pod's memory); it is tried again when the dashboard is idle. Short memory
    ends it for good. QF_LSP_WARM=0 switches it off."""
    global _lsp_warm_status
    if os.environ.get("QF_LSP_WARM", "1").strip().lower() in ("0", "false", "no", "off"):
        return
    _lsp_warm_status = {"status": "waiting", "servers": {}}

    def loop():
        global _lsp_warm_status
        done: dict = {}
        _shutdown_event.wait(30)  # after startup and the first requests
        for _ in range(120):  # the checkouts first: QF_REPOS_DIR clones them in its own thread
            if _shutdown_event.is_set() or _team_repos_status.get("status") != "off" or not os.environ.get("QF_REPOS_DIR"):
                break
            _shutdown_event.wait(15)
        while not _shutdown_event.is_set():
            if not _run_in_flight():
                short = []

                def stop():
                    if _memory_short():
                        short.append(1)
                    return bool(short) or _shutdown_event.is_set() or _run_in_flight()
                _lsp_warm_status = {"status": "warming", "servers": dict(done)}
                try:
                    import pipeline_runner  # the bridge setup a run uses

                    result = pipeline_runner.warm_lsp(dict(os.environ), stop=stop, skip=tuple(done))
                except Exception as exc:  # never take the dashboard down for a cache
                    logger.warning("LSP warm-up failed: %s", exc)
                    _lsp_warm_status = {"status": "error", "servers": dict(done)}
                    return
                done.update({k: v for k, v in result.items() if v != "stopped"})
                if short or "stopped" not in result.values():
                    _lsp_warm_status = {"status": "stopped: memory is short" if short else "done",
                                        "servers": {**result, **done},
                                        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                    logger.info("LSP warm-up: %s", _lsp_warm_status)
                    return
                _lsp_warm_status = {"status": "waiting", "servers": dict(done)}
            _shutdown_event.wait(30)

    threading.Thread(target=loop, daemon=True).start()


def _start_git_sync_loop() -> None:
    """Background thread that periodically syncs from Git."""
    interval = int(os.environ.get("GIT_SYNC_INTERVAL", "300"))
    repo_url = os.environ.get("GIT_REPO_URL", "")
    if not repo_url:
        logger.info("GIT_REPO_URL not set — git sync disabled (local mode)")
        return

    logger.info("Starting git sync loop (interval=%ds, branch=%s)",
                interval, os.environ.get("GIT_BRANCH", "main"))

    def loop():
        while not _shutdown_event.is_set():
            result = _git_sync()  # first sync runs immediately — ASAP, but off the startup path
            logger.info("Git sync: %s", result.get("status"))
            # An unreachable remote at boot is the quiet failure: config never
            # syncs, /readyz still passes (it checks CONFIG is present, not that
            # it is current), and the pod serves whatever the image seeded. Say
            # so loudly. /readyz deliberately stays ready — failing it on a
            # transient network error would crash-loop the pod over a
            # recoverable condition — so the operator-visible signals are this
            # line, last_sync on /api/status, and the
            # qf_git_sync_last_success_timestamp metric (0 until a sync
            # succeeds, which is what an alert should watch). [D01-26]
            if result.get("status") == "error" and _last_sync is None:
                logger.warning(
                    "Git sync has never succeeded for %s — serving the config baked into "
                    "the image, which MAY BE STALE (feature toggles, approval gates and "
                    "routing are all defaults). Alert on qf_git_sync_last_success_timestamp == 0.",
                    _redact_url(repo_url))
            if _shutdown_event.wait(interval):
                break

    t = threading.Thread(target=loop, daemon=True)
    t.start()


@app.post("/api/sync")
def trigger_sync(request: Request, x_api_key: str = Header(default="")):
    """Manually trigger a git pull to refresh outputs.

    POST + authenticated + rate-limited: it spends network and disk on the
    server's behalf, so it is a write, not a read. Stays a sync `def` (anyio
    threadpool) — the non-blocking lock in _git_sync means at most one thread
    is ever inside git, the rest return {"status": "busy"} immediately."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key)
    return _git_sync()


_CHANGELOG_ENTRY_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2}): (.+)$", re.M)


@app.get("/api/changelog")
def changelog():
    """CHANGELOG.md's entries, newest first, for What's new and its pop-up."""
    try:
        parts = _CHANGELOG_ENTRY_RE.split((ROOT / "CHANGELOG.md").read_text())[1:]
    except OSError:
        parts = []
    return {"entries": [{"id": f"{date}: {title}", "date": date, "title": title, "html": _md_to_html(body)}
                        for date, title, body in zip(parts[::3], parts[1::3], parts[2::3])]}


@app.get("/api/status")
def dashboard_status(request: Request):
    """Dashboard health and sync status."""
    has_api_key = _members_isolated()  # any sign-in way, not only the shared key
    user = _session_user(request)
    if not user and _PROXY_SECRET:  # signed in by the cluster login in front of us
        w = _write_identity(request)
        if w and w["source"] == "proxy":
            user = {"name": w["actor_name"] or w["actor"], "email": w["email"]}
    return {
        "version": app.version,
        "commit": os.environ.get("QF_COMMIT", ""),  # an open page offers a reload when it changes
        "mode": "production" if os.environ.get("GIT_REPO_URL") or has_api_key else "local",
        "auth_enabled": has_api_key,
        "auth_modes": _auth_modes(),
        "auth_github_org": _AUTH_GITHUB_ORG,
        # Redacted: this endpoint is anonymous, and a repoUrl configured the old
        # way (https://user:TOKEN@host/...) handed the token to every caller.
        "git_repo": _redact_url(os.environ.get("GIT_REPO_URL", "")),
        "git_branch": os.environ.get("GIT_BRANCH", "main"),
        "last_sync": _last_sync,
        "team_repos": _team_repos_status,
        "lsp_warm": _lsp_warm_status,
        "run_containers": run_agent.status(),  # None: runs execute in this process
        "root": str(ROOT),
        "manager_mode": bool(_get_peers()),
        "sso_enabled": _OIDC_ENABLED,
        "user": user,
    }


@app.post("/api/post-check")
async def post_check(request: Request):
    """POST reachability test — verifies POST requests reach the backend."""
    return {"ok": True, "method": "POST", "source": "qualityflow-backend"}


@app.get("/healthz")
def healthz():
    """Liveness probe for Kubernetes."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Readiness probe — OUTPUTS readable+writable, CONFIG readable.

    CONFIG gets a read probe only (it is read-only in a normal deployment), but
    it does get one: without it a failed/delayed config PVC mount left the pod
    Ready while /api/projects and every routing lookup silently returned empty.
    """
    # /readyz is unauthenticated by design, so the 503 body says *which* probe
    # failed and nothing more: the raw exception text carries the absolute path
    # it tripped over (PermissionError/FileNotFoundError name it), which is
    # internal-layout disclosure. Full detail goes to the log instead.
    probing = "outputs"
    try:
        if not OUTPUTS.is_dir():
            OUTPUTS.mkdir(parents=True, exist_ok=True)
        # Verify read access by listing contents
        list(OUTPUTS.iterdir())
        # Verify write access by touching a probe file
        probe = OUTPUTS / ".readyz_probe"
        probe.write_text("ok")
        probe.unlink(missing_ok=True)
        probing = "config"
        if not CONFIG.is_dir():
            raise RuntimeError("config directory is not readable")
        list(CONFIG.iterdir())
        return {"status": "ready", "outputs_accessible": True, "outputs_writable": True,
                "config_accessible": True}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Readiness probe failed (%s)", probing)
        raise HTTPException(503, f"Not ready: {probing} directory check failed")


# ---------------------------------------------------------------------------
# Prometheus metrics — hand-rolled text exposition (no client dependency).
# ---------------------------------------------------------------------------

_http_request_counts: dict[tuple[str, int], int] = {}
_http_request_counts_lock = threading.Lock()

# Failed pipeline phase runs, by phase. ponytail: Counter's increment is a
# single bytecode-level dict op under the GIL and the only writer is
# _run_phase_background — no lock, unlike the HTTP counts which the middleware
# hits on every request.
_pipeline_run_failures: collections.Counter[str] = collections.Counter()

# The other three named failure modes from OBS-01-F3, same no-lock rationale:
# background threads that are not a phase run (coverage collection), peer
# rollup fan-out, and coverage uploads. Keyed so a label can be added later
# without changing the call sites; only the peer/project ones export a label.
_background_task_failures: collections.Counter[str] = collections.Counter()
_peer_rollup_failures: collections.Counter[str] = collections.Counter()
_coverage_upload_failures: collections.Counter[str] = collections.Counter()


def _record_http_metric(method: str, status: int) -> None:
    key = (method, status)
    with _http_request_counts_lock:
        _http_request_counts[key] = _http_request_counts.get(key, 0) + 1


def _prom_escape(value: str) -> str:
    """Minimal escaping for a Prometheus label value."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


@app.get("/metrics")
def metrics():
    """Prometheus text exposition format. Auth-exempt — see _AUTH_EXEMPT_PREFIXES."""
    lines = [
        "# HELP qf_pipelines_total Number of pipelines with state on disk.",
        "# TYPE qf_pipelines_total gauge",
        f"qf_pipelines_total {sum(1 for _ in _iter_state_files())}",
        "# HELP qf_running_tasks In-memory background pipeline tasks currently running.",
        "# TYPE qf_running_tasks gauge",
        f"qf_running_tasks {len(_running_tasks)}",
        "# HELP qf_build_info Build info, value is always 1; commit label carries the version.",
        "# TYPE qf_build_info gauge",
        f'qf_build_info{{commit="{_prom_escape(_get_git_short_hash())}"}} 1',
        "# HELP qf_http_requests_total Total HTTP requests by method and status code.",
        "# TYPE qf_http_requests_total counter",
    ]
    with _http_request_counts_lock:
        counts = dict(_http_request_counts)
    for (method, status), count in sorted(counts.items()):
        lines.append(f'qf_http_requests_total{{method="{_prom_escape(method)}",status="{status}"}} {count}')

    lines += [
        "# HELP qf_pipeline_run_failures_total Pipeline phase runs that ended in failure, by phase.",
        "# TYPE qf_pipeline_run_failures_total counter",
    ]
    for phase, count in sorted(_pipeline_run_failures.items()):
        lines.append(f'qf_pipeline_run_failures_total{{phase="{_prom_escape(phase)}"}} {count}')

    lines += [
        "# HELP qf_background_task_failures_total Background worker threads that ended in failure.",
        "# TYPE qf_background_task_failures_total counter",
        f"qf_background_task_failures_total {sum(_background_task_failures.values())}",
        "# HELP qf_peer_rollup_failures_total Peer rollup fetches that failed, by peer.",
        "# TYPE qf_peer_rollup_failures_total counter",
    ]
    for peer, count in sorted(_peer_rollup_failures.items()):
        lines.append(f'qf_peer_rollup_failures_total{{peer="{_prom_escape(peer)}"}} {count}')
    lines += [
        "# HELP qf_coverage_upload_failures_total Rejected or failed coverage uploads, by project.",
        "# TYPE qf_coverage_upload_failures_total counter",
    ]
    for project, count in sorted(_coverage_upload_failures.items()):
        lines.append(f'qf_coverage_upload_failures_total{{project="{_prom_escape(project)}"}} {count}')

    # --- ops gauges: the two PVCs filling up, and git-sync going stale. Both
    # are what actually pages someone; neither was visible before (OPS-01-F3).
    disk = []
    for mount, path in (("outputs", OUTPUTS), ("config", CONFIG)):
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue  # unmounted/unreadable: skip the mount, never break the scrape
        disk.append((mount, usage))
    if disk:
        lines += ["# HELP qf_disk_free_bytes Free bytes on the filesystem backing a data mount.",
                  "# TYPE qf_disk_free_bytes gauge"]
        lines += [f'qf_disk_free_bytes{{mount="{m}"}} {u.free}' for m, u in disk]
        lines += ["# HELP qf_disk_total_bytes Total bytes of the filesystem backing a data mount.",
                  "# TYPE qf_disk_total_bytes gauge"]
        lines += [f'qf_disk_total_bytes{{mount="{m}"}} {u.total}' for m, u in disk]

    try:
        _sync_ts = datetime.fromisoformat(_last_sync).timestamp() if _last_sync else 0
    except ValueError:
        _sync_ts = 0  # 0 = never synced successfully, which is what an alert wants
    lines += [
        "# HELP qf_git_sync_last_success_timestamp Unix time of the last successful git sync, 0 if never.",
        "# TYPE qf_git_sync_last_success_timestamp gauge",
        f"qf_git_sync_last_success_timestamp {_sync_ts}",
    ]

    # --- per-project value/business gauges (reuses the /api/metrics cache+TTL,
    # so a scrape only recomputes for projects whose cache has actually expired) ---
    projects_dir = CONFIG / "projects"
    project_ids = sorted(
        p.name for p in projects_dir.iterdir() if (p / "project.yaml").exists()
    ) if projects_dir.is_dir() else []
    per_project: dict[str, dict] = {}
    for pid in project_ids:
        try:
            per_project[pid] = get_metrics(pid)
        except Exception:
            pass  # ponytail: one broken project must never break the scrape

    def _project_gauge(name: str, help_text: str, getter) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for pid, m in per_project.items():
            try:
                v = getter(m)
            except Exception:
                continue
            if v is None:
                continue
            lines.append(f'{name}{{project="{_prom_escape(pid)}"}} {v}')

    _project_gauge("qf_project_pipelines_total", "Total pipelines for the project.",
                    lambda m: m["totals"]["pipelines"])
    _project_gauge("qf_project_pipelines_completed", "Completed pipelines for the project.",
                    lambda m: m["totals"]["completed"])
    _project_gauge("qf_project_tests_generated", "Total generated tests for the project.",
                    lambda m: m["value"]["tests_generated"]["total_tests"])
    _project_gauge("qf_project_time_saved_hours", "Estimated engineering hours saved for the project.",
                    lambda m: m["value"]["time_saved_hours"])
    _project_gauge("qf_project_coverage_pct", "Current code coverage percentage for the project.",
                    lambda m: m["value"]["coverage"]["current_pct"])
    _project_gauge("qf_project_reviews_auto_approved", "Auto-approved review count for the project.",
                    lambda m: m["value"]["review_quality"]["auto_approved"])
    _project_gauge("qf_project_reviews_human_approved", "Human-approved review count for the project.",
                    lambda m: m["value"]["review_quality"]["human_approved"])

    return StarletteResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_read_yaml = qf_pr.read_yaml


def _read_state(path: Path) -> dict:
    """Read a pipeline_state.yaml, coercing `phases` to a dict.

    Same reason as above one level in: a hand-edited or half-written state file
    with `phases:` set to a scalar made `phases.get(...)` blow up and 500'd the
    WHOLE /api/pipelines list, not just the one bad ticket."""
    state = _read_yaml(path)
    if not isinstance(state.get("phases"), dict):
        state["phases"] = {}
    return state


_JIRA_URL_PLACEHOLDER = "https://your-org.atlassian.net"


def _jira_base_url(project_id: str | None = None) -> str:
    """Configured Jira base URL: env JIRA_URL, else the project's jira.yaml, else the placeholder."""
    env_url = os.environ.get("JIRA_URL", "")
    if env_url:
        return env_url.rstrip("/")
    if project_id:
        jira_cfg = _read_yaml(CONFIG / "projects" / project_id / "jira.yaml")
        url = (jira_cfg.get("instance", {}) or {}).get("url") or jira_cfg.get("jira_url") or jira_cfg.get("url")
        if url:
            return url.rstrip("/")
    return _JIRA_URL_PLACEHOLDER


def _read_md_frontmatter(path: Path) -> dict[str, str]:
    """Extract YAML front-matter from a markdown file."""
    try:
        text = path.read_text()
    except Exception:
        return {}
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return {}
    try:
        return yaml.safe_load(m.group(1)) or {}
    except Exception:
        return {}


def _file_modified(path: Path) -> str | None:
    """Return ISO-formatted mtime (UTC) or None."""
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return None


def _canonical_or_legacy(jira_id: str, sub: str, fname: str) -> Path:
    """A single output file, canonical-first with a legacy-layout fallback.

    QF writes artifacts JIRA-first today: outputs/{id}/{sub}/{fname}. Older
    data (and some not-yet-migrated call sites) used type-first:
    outputs/{sub}/{id}/{fname}. Prefer canonical; fall back to legacy only if
    canonical doesn't exist, so old data still shows up. Returns the
    canonical path even when neither exists (keeps writes canonical).
    """
    canonical = OUTPUTS / jira_id / sub / fname
    if canonical.exists():
        return canonical
    legacy = OUTPUTS / sub / jira_id / fname
    return legacy if legacy.exists() else canonical


def _pick_dir(*candidates: Path) -> Path | None:
    """First candidate dir that exists — canonical jira-first layout first,
    type-first as legacy fallback. Shared by _collect_pr_files and the value
    metrics (tests_generated.total_tests)."""
    for d in candidates:
        if d.is_dir():
            return d
    return None


def _test_dirs(jira_id: str, lang: str) -> list[Path]:
    """Every layout QF has shipped generated tests under, canonical first.

    DATA-01-F9: three consumers each kept their own list and two of them only
    knew two layouts, so a ticket whose tests live under outputs/std/{id}/
    counted as codegen-complete in the rollup while push-PR shipped the docs and
    silently omitted the tests. One list, four consumers (_find_test_files,
    _collect_pr_files, _ticket_test_count, get_artifact) — they cannot drift.
    """
    return [
        OUTPUTS / jira_id / f"{lang}-tests",          # canonical JIRA-first
        OUTPUTS / f"{lang}-tests" / jira_id,          # legacy type-first
        OUTPUTS / "std" / jira_id / f"{lang}-tests",  # nested under the STD dir
    ]


_SKILL_VERSION: str | None = None


def _compute_skill_version() -> str:
    """Short content hash of every skill/agent instruction file, computed once
    and cached. Stamped on each phase run (see _run_phase_background) so a
    pipeline_state entry says which skill/agent prompt version produced it —
    without this, a skill edit is invisible in the run history.

    sha256 over sorted "relpath + content" for every RESOURCES/skills/**/SKILL.md
    and ROOT/agents/*.md file, truncated to 12 hex chars. Falls back to
    "unknown" (never raises) if the dirs are missing or unreadable.
    """
    global _SKILL_VERSION
    if _SKILL_VERSION is not None:
        return _SKILL_VERSION
    try:
        files: list[Path] = []
        skills_dir = RESOURCES / "skills"
        if skills_dir.is_dir():
            files.extend(skills_dir.glob("**/SKILL.md"))
        agents_dir = ROOT / "agents"
        if agents_dir.is_dir():
            files.extend(agents_dir.glob("*.md"))
        if not files:
            _SKILL_VERSION = "unknown"
        else:
            h = hashlib.sha256()
            for f in sorted(files, key=lambda p: str(p.relative_to(ROOT))):
                h.update(str(f.relative_to(ROOT)).encode())
                h.update(f.read_bytes())
            _SKILL_VERSION = h.hexdigest()[:12]
    except Exception:
        _SKILL_VERSION = "unknown"
    return _SKILL_VERSION


_HISTORY_CAP = 10
_TERMINAL_PHASE_STATUSES = ("completed", "failed", "blocked", "skipped")
# Go test declarations: `func TestFoo(t *testing.T)`. Anchored to line start so a
# mention inside a comment or string doesn't inflate the count. Benchmarks and
# fuzz targets are deliberately excluded — they aren't tests for this purpose.
_GO_TEST_FUNC_RE = re.compile(r"(?m)^func\s+(Test[A-Z_]\w*)\s*\(")


def _record_phase_result(phases: dict, phase: str, phase_data: dict) -> None:
    """Write `phase_data` into phases[phase], carrying forward (and, if the
    outgoing entry reached a terminal status, extending) phases[phase]['history']
    — capped at 10 entries.

    Two call sites share this: the run endpoint's "in_progress" placeholder
    write (where a just-finished terminal result would otherwise be silently
    discarded the moment a re-run starts) and the background thread's
    completed/failed write (where the placeholder's already-archived history
    must not be dropped just because "in_progress" itself isn't terminal).
    The archived copy is intentionally compact (status/verdict/model/
    finished_ts/actor/cost_usd only) so history doesn't balloon with every past run's full
    `output` text.
    """
    prev = phases.get(phase)
    history = list(prev.get("history", [])) if isinstance(prev, dict) else []
    # "Same run": the outgoing entry is this run's own in_progress placeholder.
    # Only this writer sets finished_ts, so a dashboard run that has started_ts
    # but no finished_ts is still in flight — even when its status already says
    # completed, because the CLI's `state.py complete-phase` flips status in
    # place before the background thread gets here. Archiving that would
    # double-count the run and drop its actor from the live entry.
    same_run = isinstance(prev, dict) and "finished_ts" not in prev and (
        "started_ts" in prev or prev.get("status") not in _TERMINAL_PHASE_STATUSES)
    if isinstance(prev, dict) and prev.get("status") in _TERMINAL_PHASE_STATUSES and not same_run:
        entry = {k: prev[k] for k in ("status", "verdict", "model", "finished_ts", "actor", "actor_name")
                 if k in prev}
        # Keep each earlier run's cost: a re-run (or another Request changes
        # round) replaces `usage`, and the phase's total spend is the sum.
        cost = (prev.get("usage") or {}).get("cost_usd")
        if isinstance(cost, (int, float)):
            entry["cost_usd"] = cost
        history.append(entry)
    if history:
        phase_data["history"] = history[-_HISTORY_CAP:]
    # Carry started_ts (and who started the run) across the in_progress ->
    # completed/failed write. Both writes go through here and the terminal one
    # builds a fresh dict, so without this the start time is lost and the
    # duration is unrecoverable.
    if same_run:
        for k in ("started_ts", "actor", "actor_name"):
            if k in prev and k not in phase_data:
                phase_data[k] = prev[k]
        # The terminal write also keeps what the CLI wrote in place during this
        # run (`state.py complete-phase --extra`: codegen's `verification`,
        # `test_count`, std's checksums...). The placeholder write does not: a
        # pre-dashboard in_progress entry may hold an older run's fields.
        if phase_data.get("status") in _TERMINAL_PHASE_STATUSES:
            for k, v in prev.items():
                if k not in phase_data and k not in ("history", "error"):
                    phase_data[k] = v
    phases[phase] = phase_data


_ARTIFACT_KINDS: dict[str, tuple[str, str]] = {
    "stp": ("stp", "{id}_test_plan.md"),
    "std": ("std", "{id}_test_description.yaml"),
    "stp_review": ("reviews", "{id}_stp_review.md"),
    "std_review": ("reviews", "{id}_std_review.md"),
    # "Request changes" (a dashboard *_refine run): the refine command's own log,
    # and the reviewer notes the dashboard hands it.
    "stp_refinement_log": ("reviews", "{id}_stp_refinement_log.md"),
    "std_refinement_log": ("reviews", "{id}_std_refinement_log.md"),
    "stp_feedback": ("reviews", "{id}_stp_feedback.md"),
    "std_feedback": ("reviews", "{id}_std_feedback.md"),
    # The team's own STP, pulled in by stp-builder Step 0.5 instead of generated.
    "stp_source": ("stp", "{id}_stp_source.yaml"),
    # regression-analyzer's YAML: the LSP evidence (callers, file:line) that
    # the STP may not quote. Shown so a reviewer can check what was traced.
    "regression_analysis": ("stp", "{id}_regression_analysis.yaml"),
    # The tier of each STP scenario and why: the STP itself names none.
    "scenario_tiers": ("stp", "{id}_scenario_tiers.yaml"),
}


def _artifact_path(jira_id: str, kind: str) -> Path:
    """Canonical-first artifact path with legacy fallback. kind: a _ARTIFACT_KINDS key."""
    sub, fname_pattern = _ARTIFACT_KINDS[kind]
    return _canonical_or_legacy(jira_id, sub, fname_pattern.format(id=jira_id))


def _phase_artifact_exists(jira_id: str, kind: str) -> bool:
    return _artifact_path(jira_id, kind).exists()


def _file_sha(path: Path) -> str:
    """sha256 of the file bytes, first 16 hex — the edit route's optimistic-lock token."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


_jira_ids_cache: tuple[float, list[str]] = (0.0, [])
_JIRA_IDS_CACHE_TTL = 3  # seconds — brief cache to avoid redundant scans within a refresh cycle

# Shared TTL cache for the read-heavy list/metrics routes. Declared up here
# rather than beside /api/metrics because /api/pipelines (just below) needs it
# too. The TTL stays short on purpose: the `claude` CLI runner writes state
# files from OUTSIDE this process, so it is the staleness bound for external
# writers. In-process writes don't wait for it — see _invalidate_state_caches.
_metrics_cache: dict[str, tuple[float, object]] = {}
_METRICS_CACHE_TTL = 10
_cache_locks: dict[str, threading.Lock] = {}
_cache_locks_guard = threading.Lock()


def _cached(key: str, compute):
    """`compute()`'s value for `key`, memoized for _METRICS_CACHE_TTL seconds.

    Single-flight per key: the Command Center fires ~10 fetches in parallel on
    load and they all miss together — without the lock every one of them
    rescans every ticket's YAML, all fighting over the same GIL. The waiters
    reuse the winner's result instead.

    ponytail: one lock per key, never evicted. Keys are route names and project
    ids — bounded by the UI's own vocabulary. Add an LRU if that stops holding.
    """
    hit = _metrics_cache.get(key)
    if hit and time.time() - hit[0] < _METRICS_CACHE_TTL:
        return hit[1]
    with _cache_locks_guard:
        lock = _cache_locks.setdefault(key, threading.Lock())
    with lock:
        hit = _metrics_cache.get(key)  # filled while we waited on the lock?
        if hit and time.time() - hit[0] < _METRICS_CACHE_TTL:
            return hit[1]
        value = compute()
        _metrics_cache[key] = (time.time(), value)
        return value


def _invalidate_state_caches() -> None:
    """Drop the derived caches after an in-process write under outputs/.

    Called from _atomic_write_text (which every YAML writer goes through) and
    from the bulk file operations that bypass it, so a dashboard-driven change
    shows on the next request instead of up to _METRICS_CACHE_TTL later.
    """
    global _jira_ids_cache
    _metrics_cache.clear()
    _jira_ids_cache = (0.0, [])


def _scan_jira_ids() -> list[str]:
    """Discover all Jira IDs with any output artifacts (cached briefly)."""
    global _jira_ids_cache
    now = time.time()
    if now - _jira_ids_cache[0] < _JIRA_IDS_CACHE_TTL:
        return _jira_ids_cache[1]
    ids: set[str] = set()
    if OUTPUTS.is_dir():
        # Canonical JIRA-first: outputs/{JIRA-ID}/...
        for child in OUTPUTS.iterdir():
            if child.is_dir() and re.match(r"^[A-Z]+-\d+$", child.name):
                ids.add(child.name)
        # Legacy type-first: outputs/{type}/{JIRA-ID}/... (backward compat)
        for sub in ("stp", "std", "reviews", "state", "go-tests", "python-tests"):
            d = OUTPUTS / sub
            if d.is_dir():
                for child in d.iterdir():
                    if child.is_dir() and re.match(r"^[A-Z]+-\d+$", child.name):
                        ids.add(child.name)
    result = sorted(ids)
    _jira_ids_cache = (now, result)
    return result


# ---------------------------------------------------------------------------
# API: Pipelines
# ---------------------------------------------------------------------------

@app.get("/api/pipelines")
def list_pipelines(request: Request):
    """List all Jira IDs and their pipeline state summary.

    Body + ETag are rendered together and cached as one pair, so a conditional
    request is answered from the cache: the md5 used to be computed *after* the
    full per-ticket scan, which made a 304 cost exactly as much as a 200.
    """
    body, etag = _cached("pipelines", _render_pipelines)
    if request.headers.get("if-none-match", "") == etag:
        return StarletteResponse(status_code=304, headers={"ETag": etag})
    return StarletteResponse(content=body, media_type="application/json",
                             headers={"ETag": etag})


def _render_pipelines() -> tuple[str, str]:
    """(body_json, etag) for /api/pipelines — the expensive part, cached.

    Reads through _project_states so the per-ticket YAML scan is shared with
    every /api/metrics route instead of being a second full pass: on the
    Command Center's parallel load both used to run at once, on one GIL.
    """
    results = []
    for jira_id, shared in _project_states(""):
        state = dict(shared, phases=_gated_phases(jira_id, shared))
        state_file = _state_dir(jira_id) / "pipeline_state.yaml"
        pr_info = _read_pr_info(jira_id)
        pr_summary = None
        if pr_info:
            pr_summary = {
                "url": pr_info.get("url", ""),
                "state": pr_info.get("state", "unknown"),
                "number": pr_info.get("number"),
                # Runs shows the review bot's line only where there is one to check.
                "has_bots": pr_info.get("state") == "open" and bool(review_bots(ROOT, jira_id)),
            }
            if pr_info.get("tier2_pr"):
                pr_summary["tier2_url"] = pr_info["tier2_pr"].get("url", "")
        approvals = _read_approvals(jira_id)
        auto_approved = [gate for gate, entry in approvals.items()
                          if isinstance(entry, dict) and entry.get("reviewer") == "dashboard (auto)"]
        results.append({
            "jira_id": jira_id,
            "project_id": state.get("project_id", _infer_project(jira_id)),
            "has_state_file": state_file.exists(),
            "phases": _summarize_phases(state, jira_id),
            "updated": state.get("updated", _file_modified(state_file) if state_file.exists() else None),
            "pr": pr_summary,
            "auto_approved": auto_approved,
            "caveats": _detect_caveats(state),
            "team": _ticket_team(jira_id, shared),
            "members": _ticket_members(shared),
        })
    # ETag: hash the response to enable 304 Not Modified for auto-refresh.
    # Compact separators because this string is now what goes on the wire —
    # it used to be hashed for the ETag and then re-serialized by JSONResponse,
    # so the advertised ETag was not a hash of the bytes actually sent.
    body = json.dumps(results, default=str, separators=(",", ":"))
    return body, '"' + hashlib.md5(body.encode()).hexdigest()[:16] + '"'


@app.get("/api/pipelines/matrix")
def pipeline_matrix():
    """All pipelines as a flat table for the comparison view."""
    return _cached("matrix", _build_matrix)


def _build_matrix() -> list[dict]:
    rows = []
    phase_names = ["stp", "std", "codegen"]

    for jira_id, state in _project_states(""):
        # Same overlay the list and detail routes apply — without it the matrix
        # reported a gated phase as completed (3/3) while the detail view showed
        # awaiting_approval for the same ticket.
        phases = _gated_phases(jira_id, state)
        pr_info = _read_pr_info(jira_id)

        completed = sum(1 for p in phase_names if phases.get(p, {}).get("status") == "completed")
        total = len(phase_names)

        if completed == total:
            overall = "complete"
        elif completed == 0:
            overall = "not_started"
        else:
            overall = "in_progress"

        current_phase = None
        for p in phase_names:
            if phases.get(p, {}).get("status") != "completed":
                current_phase = p
                break

        row: dict = {
            "jira_id": jira_id,
            "project_id": state.get("project_id", _infer_project(jira_id)),
            "overall": overall,
            "progress": f"{completed}/{total}",
            "current_phase": current_phase,
            # staleness column in the matrix view reads this
            "updated": state.get("updated") or state.get("created"),
        }
        for p in phase_names:
            phase_data = phases.get(p, {})
            row[p] = {
                "status": phase_data.get("status", "pending"),
                "verdict": phase_data.get("verdict"),
            }

        if pr_info:
            row["pr"] = {
                "url": pr_info.get("url", ""),
                "state": pr_info.get("state", "unknown"),
            }
        else:
            row["pr"] = None

        rows.append(row)

    return rows


@app.get("/api/pipelines/{jira_id}")
def get_pipeline(jira_id: str):
    """Get full pipeline state for a Jira ID."""
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    if state_file.exists():
        state = _read_state(state_file)
    else:
        state = _infer_state(jira_id)
    state["_artifacts"] = _list_artifacts(jira_id)
    # Include feature toggles so frontend can show skipped phases
    project_id = state.get("project_id") or state.get("project") or _infer_project(jira_id)
    toggles = _load_project_toggles(project_id)
    # Repo config layers (.qualityflow/, config/README.md): resolve.py records what
    # applied and which layer each overridden key came from; the effective toggles
    # are in its merged copy of the project dir.
    resolved = OUTPUTS / jira_id / "config.resolved.yaml"
    if resolved.is_file():
        cfg = _read_yaml(resolved) or {}
        state["config_resolved"] = {k: cfg.get(k) for k in ("config_hash", "config_layers", "config_provenance")}
        merged = OUTPUTS / jira_id / "config" / project_id / "project.yaml"
        if project_id and merged.is_file():
            toggles = {**toggles, **((_read_yaml(merged) or {}).get("feature_toggles") or {})}
    state["feature_toggles"] = toggles
    # The STP folder control shows only where STPs live in a design-docs repo (#231).
    state["docs_repo"] = _get_target_repo(project_id, "design_docs").get("full_name") if project_id else None
    # Whose work it is, when that limits who can change it (_check_owner).
    state["owner"], state["owner_name"] = _ticket_owner(state)
    state["owner_only"] = _OWNER_ONLY and _members_isolated()
    # Gate overlay + gates list for the Approve card — on BOTH state sources
    # (idempotent re-run on the inferred path).
    gates = _get_approval_gates(project_id)
    state["gates"] = gates
    _apply_approval_gates(state.get("phases") or {}, jira_id, gates)
    # The Approve card is drawn from this payload, not from the list's: it says here
    # what the review left for a person.
    for _doc, _ph in (state.get("phases") or {}).items():
        _open = _personas_left_open(_ph, jira_id, _doc) if isinstance(_ph, dict) else None
        if _open:
            _ph["personas"] = _open
    # PR info — last-known state from disk; the GitHub lookup and the
    # pr_info.yaml write happen in a background thread (D01-08: this is a GET).
    pr_info = _read_pr_info(jira_id)
    if pr_info:
        state["pr"] = _refresh_pr_state(jira_id, pr_info)
        state["review_bots"] = [b.removesuffix("[bot]") for b in review_bots(ROOT, jira_id)]

    # Same enrichments the list endpoint carries — the detail view renders
    # caveat/auto-approval chips and rich phase output from THIS payload.
    state["caveats"] = _detect_caveats(state)
    source = _artifact_path(jira_id, "stp_source")
    if source.exists():
        try:
            state["stp_source"] = _read_yaml(source)
        except Exception:
            logger.exception("Could not read %s", source)
    state["auto_approved"] = [
        g for g, e in _read_approvals(jira_id).items()
        if isinstance(e, dict) and e.get("reviewer") == "dashboard (auto)"
    ]
    for _ph in (state.get("phases") or {}).values():
        if isinstance(_ph, dict) and _ph.get("output"):
            _ph["output_html"] = _md_to_html(str(_ph["output"])[:20000])

    return state


_routing_cache: tuple[float, dict] = (0.0, {})
_ROUTING_CACHE_TTL = 30  # seconds — routing.yaml rarely changes


def _infer_project(jira_id: str) -> str:
    """Infer project from Jira prefix (cached routing).

    An unrouted prefix falls back to prefix.lower() — a name that usually has no
    config/projects/ directory, which is how resolve_ticket rejects it. The
    exception is a prefix whose lowercased form collides with a project
    routing.yaml already routes under a *different* prefix: that directory
    exists, so the guess looked routed. routing.yaml is the source of truth
    (config/README.md), so this returns "" (unrouted) there instead — EXAMPLE-1
    used to resolve to the `example` project (routed as MYPROJ) while
    skills/project-resolver/resolve.py rejected it (FW01-11).
    """
    global _routing_cache
    now = time.time()
    if now - _routing_cache[0] > _ROUTING_CACHE_TTL:
        _routing_cache = (now, _read_yaml(CONFIG / "routing.yaml"))
    routing = _routing_cache[1]
    prefix = jira_id.split("-")[0].upper()
    routed_projects = set()
    for route in routing.get("routes", []):
        # v2 format: jira_prefixes list
        for p in route.get("jira_prefixes", []):
            if p.upper() == prefix:
                return route.get("project", prefix.lower())
        routed_projects.add(route.get("project"))
    guess = prefix.lower()
    return "" if guess in routed_projects else guess


def _load_project_toggles(project_id: str) -> dict:
    """Load merged feature toggles for a project (defaults + project overrides)."""
    defaults = _read_yaml(CONFIG / "_defaults.yaml")
    default_toggles = defaults.get("feature_toggles", {}) if defaults else {}
    proj_yaml = CONFIG / "projects" / project_id / "project.yaml"
    proj_cfg = _read_yaml(proj_yaml) if proj_yaml.exists() else {}
    return {**default_toggles, **proj_cfg.get("feature_toggles", {})}


# Coefficients for the time-saved estimate (see _compute_value_metrics). These
# are a per-team calibration heuristic, not a measured number — a team should
# tune them to its real by-hand authoring pace before quoting the figure.
_TIME_SAVED_DEFAULTS = {
    "hours_per_stp": 2.0,
    "hours_per_scenario": 0.5,
    "hours_per_std": 1.5,        # flat per-STD fallback when a doc has no scenario metadata
    "minutes_per_test": 20.0,
}
_TIME_SAVED_ENV = {
    "hours_per_stp": "QF_HOURS_PER_STP",
    "hours_per_scenario": "QF_HOURS_PER_SCENARIO",
    "hours_per_std": "QF_HOURS_PER_STD",
    "minutes_per_test": "QF_MINUTES_PER_TEST",
}


def _coerce_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _load_time_saved_coeffs(project_id: str) -> dict:
    """Resolve the four time-saved coefficients for a project.

    Precedence per key: project.yaml `time_saved` > `_defaults.yaml` `time_saved`
    > QF_* env var > built-in default. Config is the per-team knob; the env vars
    stay as a deployment-level fallback so existing installs keep working."""
    defaults_cfg = (_read_yaml(CONFIG / "_defaults.yaml") or {}).get("time_saved") or {}
    proj_yaml = CONFIG / "projects" / project_id / "project.yaml"
    proj_cfg = (_read_yaml(proj_yaml) if proj_yaml.exists() else {}) or {}
    proj_ts = proj_cfg.get("time_saved") or {}
    coeffs = {}
    for key, default in _TIME_SAVED_DEFAULTS.items():
        if key in proj_ts:
            coeffs[key] = _coerce_float(proj_ts[key], default)
        elif key in defaults_cfg:
            coeffs[key] = _coerce_float(defaults_cfg[key], default)
        else:
            coeffs[key] = _coerce_float(os.environ.get(_TIME_SAVED_ENV[key]), default)
    return coeffs


_VERDICT_ALTS = (
    r"APPROVED_WITH_FINDINGS|APPROVED\s+WITH\s+FINDINGS|APPROVED|"
    r"NEEDS_REVISION|NEEDS\s+REVISION|PASS|WARN|FAIL"
)
# Anchor on an explicit "Verdict: X" line, or a "## Verdict" heading with the
# value on the next line — NOT a bare word anywhere in the doc. A preamble
# that happens to say "this looks approved so far" must not count.
_VERDICT_LINE_RE = re.compile(rf"(?im)^[ \t]*(?:#{{1,6}}[ \t]*)?verdict[ \t]*:?[ \t]*[-:]?[ \t]*({_VERDICT_ALTS})\b")
_VERDICT_HEADING_RE = re.compile(rf"(?im)^#{{1,6}}[ \t]*verdict[ \t]*\n+[ \t]*({_VERDICT_ALTS})\b")


def _extract_verdict_from_md(path: Path) -> str | None:
    """Extract verdict (PASS/WARN/FAIL/APPROVED/etc.) from a markdown file.

    Anchors on an explicit verdict line/heading (first match wins) rather than
    scanning the whole doc for bare words. Falls back to a plain substring scan
    (APPROVED family only, matching the mapping callers already use) only when
    no explicit verdict line/heading is present, for older docs.
    """
    try:
        text = path.read_text()
    except Exception as e:
        logger.debug("verdict extraction: cannot read %s: %s", path, e)
        return None
    head = text[:4000]
    for pattern in (_VERDICT_LINE_RE, _VERDICT_HEADING_RE):
        m = pattern.search(head)
        if m:
            return m.group(1).upper().replace(" ", "_")
    # ponytail: fallback substring scan for docs without an explicit verdict line/heading
    cl = head[:2000].lower()
    if "needs_revision" in cl or "needs revision" in cl:
        return "NEEDS_REVISION"
    if "approved_with_findings" in cl or "approved with findings" in cl:
        return "APPROVED_WITH_FINDINGS"
    if "approved" in cl:
        return "APPROVED"
    return None


def _persona_summary_from_md(path: Path) -> dict | None:
    """What a review report's `## Persona Reviews` table leaves for a person:
    the items waiting on a person, the personas that did not run, and the ones
    that ran without an input they need (many stop there and report nothing).
    None when the report has no such section (no reviewer personas configured).

    Only the summary table is read (up to the first persona's own heading): a
    persona's report below it is in its team's format."""
    try:
        text = path.read_text()
    except OSError:
        return None
    start = re.search(r"(?m)^## Persona Reviews[ \t]*$", text)
    if not start:
        return None
    table = re.split(r"(?m)^#{2,3} ", text[start.end():], maxsplit=1)[0]
    waiting = not_run = input_missing = 0
    for line in table.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 6 or cells[0].lower() == "persona" or not cells[0].strip(":- "):
            continue  # not a row of the table, its header, or its divider
        not_run += cells[1].lower().startswith("not run")
        input_missing += cells[1].lower().startswith("ran, input missing")
        waiting += int(cells[5]) if cells[5].isdigit() else 0
    return {"waiting_on_a_person": waiting, "not_run": not_run, "input_missing": input_missing}


def _personas_left_open(phase: dict, jira_id: str, doc: str) -> dict | None:
    """What the current review of `doc` left for a person, for the Approve card: a
    verdict can be APPROVED while a named person still owes a decision or a sign-off,
    or while a persona did not run. None for any other phase, a document with no
    verdict, and one edited since its review (what that review left open is out of date)."""
    if doc not in ("stp", "std") or not phase.get("verdict") or phase.get("review_stale"):
        return None
    personas = _persona_summary_from_md(_artifact_path(jira_id, f"{doc}_review"))
    return personas if personas and any(personas.values()) else None


def _find_test_files(jira_id: str, lang: str) -> list[Path]:
    """Generated test files for a ticket, across the layouts QF has shipped.

    Tests have lived in three places over time: top-level type-first
    (outputs/go-tests/{id}/), JIRA-first (outputs/{id}/go-tests/), and nested
    under the STD dir (outputs/std/{id}/go-tests/). Check all three.
    """
    # QF codegen names tests qf_{feature}_test.go and test_qf_{feature}.py (see
    # CLAUDE.md). qf_*.py still matches the Python files written before that
    # rule, and test_*.py also plain test_{feature}.py files.
    # Exclude *_stubs* so STD stub files (test_*_stubs.py) never count as tests.
    patterns = ("qf_*.go",) if lang == "go" else ("qf_*.py", "test_*.py")
    dirs = _test_dirs(jira_id, lang)
    files: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for pat in patterns:
            files.extend(p for p in d.glob(pat) if "_stubs" not in p.name)
    return files


def _phase_deliverable_exists(jira_id: str, phase: str) -> bool:
    """Did a *runnable phase* (stp|std|codegen) actually produce its deliverable?
    A command can exit 0 while declining to run (disabled toggle, unmet
    prerequisite, unsatisfied approval gate), so exit-0 alone must not mark a
    phase 'completed'. (Distinct from _phase_artifact_exists, which keys on
    artifact *kind* stp|std|stp_review|std_review for metric counting.)"""
    if phase == "codegen":
        return bool(_find_test_files(jira_id, "go") or _find_test_files(jira_id, "python"))
    if phase in ("stp", "std"):
        return _phase_artifact_exists(jira_id, phase)  # canonical-or-legacy
    return True  # unknown phase — don't second-guess


# TTL cache for the PR-state lookup behind the read routes: /api/pipelines
# calls _infer_state in a loop per refresh, and each miss is a GitHub API call.
# Keyed by PR URL. The explicit /refresh-pr endpoint updates it.
_pr_state_cache: dict[str, tuple[str, float]] = {}  # url → (state, fetched_ts)
_PR_STATE_CACHE_TTL = 300  # seconds


def _pr_state_refresh_worker(jira_id: str, pr_info: dict, token: str,
                             request_id: str | None = None) -> None:
    """Fetch a PR's current state and persist it. Runs off the request path."""
    if request_id:
        _request_id_ctx.set(request_id)
    url = pr_info.get("url", "")
    try:
        repo, nr = pr_info.get("target_repo", ""), pr_info.get("number")
        if not (repo and nr):
            return
        data = _github_api("GET", f"https://api.github.com/repos/{repo}/pulls/{nr}", token)
        new_state = "merged" if data.get("merged") else data.get("state", pr_info.get("state"))
        _pr_state_cache[url] = (new_state, time.time())
        if new_state != pr_info.get("state"):
            _write_pr_info(jira_id, {**pr_info, "state": new_state})
    except Exception as e:
        # Non-critical: the reserved cache entry already holds the last-known
        # state, so a down GitHub doesn't re-spawn a thread on every poll.
        logger.debug("PR state refresh failed for %s (%s): %s", jira_id, url, e)


def _refresh_pr_state(jira_id: str, pr_info: dict) -> dict:
    """`pr_info` with the freshest state already known, refreshing in the background.

    D01-08: the GitHub call and the pr_info.yaml write used to run inline in
    GET /api/pipelines/{id} and _infer_state — a read route blocking on a
    third-party API and writing state. Same daemon-thread pattern as
    _run_phase_background; the response serves last-known state from disk.
    _pr_state_cache doubles as the throttle — the slot is reserved before the
    thread starts, so polling spawns at most one thread per PR per TTL.
    """
    url = pr_info.get("url") or ""
    if not url:
        return pr_info
    cached = _pr_state_cache.get(url)
    if cached and (time.time() - cached[1]) < _PR_STATE_CACHE_TTL:
        return {**pr_info, "state": cached[0]}  # in memory only — no write on a read
    token = _GITHUB_TOKEN if pr_info.get("platform", "github") == "github" else _GITLAB_TOKEN
    if not token:
        return pr_info
    _pr_state_cache[url] = (pr_info.get("state", "unknown"), time.time())
    threading.Thread(
        target=_pr_state_refresh_worker,
        args=(jira_id, dict(pr_info), token),
        # Read here, in the request's context — the thread's own context is empty.
        kwargs={"request_id": _request_id_ctx.get()},
        daemon=True,
    ).start()
    return pr_info


# Dashboard gate phases ("stp"/"std") map to the CLI state machine's approval
# keys ("stp_review"/"std_review") — the keys /std-builder and /generate-tests
# actually read. Writing or reading any other key makes an approval invisible
# to the pipeline (found on a pilot ticket: a dashboard approval landed under "stp"
# and the CLI gate stayed blocked).
_GATE_APPROVAL_KEY = {"stp": "stp_review", "std": "std_review"}


def _apply_approval_gates(phases: dict, jira_id: str, gates: list) -> None:
    """Overlay approval-gate status onto a phases dict, whatever wrote it.

    A completed gated phase with no recorded approval becomes awaiting_approval
    (which is what makes the dashboard's Approve card render); one with a
    decision carries it as phase["approval"]. Runs on inferred AND runner-written
    state — previously only the inferred path applied it, so pipelines with a
    real state file never showed an Approve control. Idempotent."""
    approvals = _read_approvals(jira_id)
    for gate_phase in gates:
        phase_data = phases.get(gate_phase)
        if not isinstance(phase_data, dict) or phase_data.get("status") != "completed":
            continue
        key = _GATE_APPROVAL_KEY.get(gate_phase, gate_phase)
        approval = approvals.get(key) or approvals.get(gate_phase)  # legacy key
        if approval:
            phase_data["approval"] = approval
        # W8-B2: a rejection is a decision, so the overlay used to release the
        # phase back to "completed" — it then dropped out of Needs You, counted
        # as done in the rollup and opened the downstream gate, all while the
        # CLI stayed blocked on approvals.yaml. A rejected gate is still waiting
        # on a human; phase["approval"]["status"] carries the distinction.
        if not approval or approval.get("status") == "rejected":
            phase_data["status"] = "awaiting_approval"


def _infer_state(jira_id: str) -> dict:
    """Build a synthetic state from file existence when no state YAML exists."""
    phases = {}
    # STP (includes internal review + refine)
    stp = _artifact_path(jira_id, "stp")
    stp_rev = _artifact_path(jira_id, "stp_review")
    stp_data: dict = {"status": "completed" if stp.exists() else "pending",
                      "output": str(stp.relative_to(OUTPUTS)) if stp.exists() else None}
    if stp_rev.exists():
        stp_data["verdict"] = _extract_verdict_from_md(stp_rev)
    phases["stp"] = stp_data
    # STD (includes internal review + refine)
    std = _artifact_path(jira_id, "std")
    std_rev = _artifact_path(jira_id, "std_review")
    std_data: dict = {"status": "completed" if std.exists() else "pending",
                      "output": str(std.relative_to(OUTPUTS)) if std.exists() else None}
    if std_rev.exists():
        std_data["verdict"] = _extract_verdict_from_md(std_rev)
    phases["std"] = std_data
    # Test generation (any language)
    has_go = bool(_find_test_files(jira_id, "go"))
    has_py = bool(_find_test_files(jira_id, "python"))
    phases["codegen"] = {"status": "completed" if has_go or has_py else "pending"}

    # Apply approval gates
    project_id = _infer_project(jira_id)
    gates = _get_approval_gates(project_id)
    _apply_approval_gates(phases, jira_id, gates)

    # PR info — TTL-cached so the list endpoint doesn't make one API call per
    # state-file-less pipeline per refresh (PERF-03), and off-request so this
    # read path neither blocks on GitHub nor writes pr_info.yaml (D01-08).
    pr_info = _read_pr_info(jira_id)
    if pr_info:
        pr_info = _refresh_pr_state(jira_id, pr_info)

    result: dict = {
        "ticket_id": jira_id,
        "project_id": _infer_project(jira_id),
        "phases": phases,
        "gates": gates,
        "_inferred": True,
    }
    if pr_info:
        result["pr"] = pr_info
    return result


# The pipeline-state skill's canonical phase list (skills/pipeline-state/state.py).
# Keep in sync with PHASES there — the dashboard timeline renders this order.
# codegen is one generic phase (language-agnostic, config-driven), not split by
# language — see the note on PHASES in state.py.
_CANONICAL_PHASES = ("stp", "stp_review", "stp_refine", "std", "std_review",
                     "std_refine", "codegen")
_SUMMARY_PHASES = _CANONICAL_PHASES
# Legacy per-language codegen keys some old state files still carry. A completed
# one counts as codegen done when a run predates the collapse and never wrote a
# `codegen` entry. ponytail: drop this once no such state files remain.
_LEGACY_CODEGEN_PHASES = ("go_codegen", "python_codegen")

_PHASE_DISPLAY = {
    "stp": "STP Generation", "stp_review": "STP Review",
    "stp_refine": "STP Refinement", "std": "STD Generation",
    "std_review": "STD Review", "std_refine": "STD Refinement",
    "codegen": "Code Generation",
}


# The two pipeline writers name their phase timestamps differently: the
# pipeline-state skill (CLI slash commands) writes started/completed, the
# dashboard's own run endpoint writes started_ts/finished_ts. Read both, or
# every CLI-driven run reports no duration at all.
_PHASE_START_KEYS = ("started_ts", "started")
_PHASE_END_KEYS = ("finished_ts", "completed")


def _phase_timestamps(phase) -> tuple[str | None, str | None]:
    """(start, end) ISO strings for a phase, whichever writer recorded them."""
    if not isinstance(phase, dict):
        return None, None
    start = next((phase[k] for k in _PHASE_START_KEYS if phase.get(k)), None)
    end = next((phase[k] for k in _PHASE_END_KEYS if phase.get(k)), None)
    return start, end


def _phase_duration_seconds(phase) -> float | None:
    """Wall-clock seconds a phase took, from the timestamps the run recorded.

    Returns None unless both ends are present and the result is positive —
    mtime-derived clocks skew across a git sync or container rebuild, and a
    negative duration is worse than an absent one."""
    start_raw, end_raw = _phase_timestamps(phase)
    try:
        start = datetime.fromisoformat(start_raw).timestamp()  # type: ignore[arg-type]
        end = datetime.fromisoformat(end_raw).timestamp()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return round(end - start, 1) if end > start else None


def _summarize_phases(state: dict, _jira_id: str) -> dict:
    """Return a compact phase → status map. Each phase's markdown `output` (the
    agent's narration of the run) is rendered to sanitized HTML too, capped at
    20000 chars input, so the dashboard can show it without a raw-artifact fetch.

    Emits every canonical phase, not just the three the legacy UI drew: the
    review and refine phases are where approvals and reruns actually happen, and
    collapsing them hid that state from every consumer of this endpoint."""
    phases = state.get("phases", {})
    # codegen is one generic phase now. Old state files that predate the collapse
    # may carry a completed go_codegen/python_codegen but no `codegen` entry — read
    # such a run as codegen-done so it isn't stuck permanently "pending".
    legacy_codegen_done = any(
        (phases.get(k) or {}).get("status") == "completed"
        for k in _LEGACY_CODEGEN_PHASES
    )
    summary = {}
    for phase_name in _SUMMARY_PHASES:
        phase = phases.get(phase_name) or {}
        status = phase.get("status", "pending")
        if phase_name == "codegen" and status == "pending" and legacy_codegen_done:
            status = "completed"
        # A review/refine step its document finished without (turned off, or a
        # run older than the step) will never run: skipped, not pending.
        parent = phase_name.rsplit("_", 1)[0]
        if (phase_name not in phases and parent != phase_name
                and (phases.get(parent) or {}).get("status") in ("completed", "awaiting_approval")):
            status = "skipped"
        entry = {
            "status": status,
            "verdict": phase.get("verdict"),
            "label": _PHASE_DISPLAY[phase_name],
        }
        started, finished = _phase_timestamps(phase)
        if started:
            entry["started_ts"] = started
        if finished:
            entry["finished_ts"] = finished
        for key in ("model", "error", "actor", "actor_name"):
            if phase.get(key):
                entry[key] = phase[key]
        usage = phase.get("usage")
        if isinstance(usage, dict) and usage.get("cost_usd") is not None:
            entry["usage"] = {"cost_usd": usage["cost_usd"]}
        personas = _personas_left_open(phase, _jira_id, phase_name)
        if personas:
            entry["personas"] = personas
        duration = _phase_duration_seconds(phase)
        if duration is not None:
            entry["duration_seconds"] = duration
        output = phase.get("output") or ""
        if output:
            entry["output_html"] = _md_to_html(output[:20000])
        summary[phase_name] = entry
    return summary


# Gate/phase output text is scanned for these substrings (case-insensitive) to
# surface degraded-run conditions the pipeline narrated but didn't fail on.
# ponytail: substring heuristics on free-text narration, not structured
# signals — good enough to flag "look closer", not meant to be exhaustive.
_CAVEAT_ORDER = ("stp", "stp_review", "std", "std_review", "codegen")


def _detect_caveats(state: dict) -> list[str]:
    """Short-label caveats detected in any phase's `output` text, deduped,
    in order of first appearance."""
    phases = state.get("phases") or {}
    ordered_names = list(_CAVEAT_ORDER) + [p for p in phases if p not in _CAVEAT_ORDER]
    caveats: list[str] = []

    def _add(label: str) -> None:
        if label not in caveats:
            caveats.append(label)

    for name in ordered_names:
        phase = phases.get(name)
        if not isinstance(phase, dict):
            continue
        # Only the plan and test-writing runs get the LSP bridges (pipeline_runner
        # _LSP_PHASES). A review or refine run says it had no LSP by design; on
        # CNV-79308 that put "partial analysis" on a plan with 16 good LSP calls.
        lsp_phase = name == "stp" or name.endswith("codegen")
        lsp = phase.get("lsp") if lsp_phase else None
        if isinstance(lsp, dict):
            # Counted from the run's own stream (pipeline_runner._lsp_calls).
            # The text check below fired on "refinement skipped" next to an
            # unrelated "LSP" (cnv2, 2026-10-08).
            ok, failed = lsp.get("ok") or 0, lsp.get("failed") or 0
            # Which repo's analysis is missing, and why (#233): "(3 timeouts on source)".
            why = ", ".join(f"{n} {cause}{'s' if n > 1 else ''} on {server}"
                            for server, causes in sorted((lsp.get("failed_on") or {}).items())
                            for cause, n in sorted(causes.items()))
            why = f" ({why})" if why else ""
            if not ok:
                _add("No LSP regression analysis" + why)
            elif failed:
                _add(f"{failed} of {ok + failed} LSP calls failed{why}")
        text = (phase.get("output") or "")
        if not text:
            continue
        low = text.lower()
        if "mcp auth failed" in low:
            _add("GitHub data incomplete")
        if (lsp_phase and not isinstance(lsp, dict) and "lsp" in low
                and any(w in low for w in ("skipped", "not set", "unavailable"))):
            _add("No LSP regression analysis")
        if "source_repo_path" in low and any(w in low for w in ("not set", "unset")):
            _add("No source checkout")
        if "reconstructed" in low:
            _add("Requirements reconstructed")
        if "best-effort" in low:
            _add("Best-effort test data")
    return caveats


# ---------------------------------------------------------------------------
# API: Activity Feed
# ---------------------------------------------------------------------------

_ARTIFACT_EVENT_MAP: list[tuple[str, str, str]] = [
    # (output_subdir, filename_pattern, event_label)
    ("stp", "{id}_ticket_assessment.md", "Ticket assessed"),
    ("stp", "{id}_test_plan.md", "STP generated"),
    ("reviews", "{id}_stp_review.md", "STP reviewed"),
    ("std", "{id}_test_description.yaml", "STD generated"),
    ("reviews", "{id}_std_review.md", "STD reviewed"),
]


_activity_cache: tuple[float, list[dict]] = (0.0, [])
_ACTIVITY_CACHE_TTL = 5  # seconds — activity feed is expensive, cache briefly


@app.get("/api/activity")
def activity_feed(limit: int = 30):
    """Recent activity across all pipelines, reverse chronological (cached)."""
    global _activity_cache
    now = time.time()
    if now - _activity_cache[0] < _ACTIVITY_CACHE_TTL:
        return _activity_cache[1][:limit]
    events: list[dict] = []
    for jira_id in _scan_jira_ids():
        project_id = _infer_project(jira_id)

        # Artifact-based events
        for subdir, pattern, label in _ARTIFACT_EVENT_MAP:
            path = _canonical_or_legacy(jira_id, subdir, pattern.format(id=jira_id))
            if path.exists():
                verdict = _extract_verdict_from_md(path) if path.suffix == ".md" else None
                events.append({
                    "jira_id": jira_id,
                    "project_id": project_id,
                    "event": label,
                    "verdict": verdict,
                    "timestamp": _file_modified(path),
                })

        # Go tests
        go_files = _find_test_files(jira_id, "go")
        if go_files:
            latest = max(f.stat().st_mtime for f in go_files)
            events.append({
                "jira_id": jira_id, "project_id": project_id,
                "event": f"Go tests generated ({len(go_files)} files)",
                "timestamp": datetime.fromtimestamp(latest, tz=timezone.utc).isoformat(timespec="seconds"),
            })

        # Python tests
        py_files = _find_test_files(jira_id, "python")
        if py_files:
            latest = max(f.stat().st_mtime for f in py_files)
            events.append({
                "jira_id": jira_id, "project_id": project_id,
                "event": f"Python tests generated ({len(py_files)} files)",
                "timestamp": datetime.fromtimestamp(latest, tz=timezone.utc).isoformat(timespec="seconds"),
            })

        # PR events
        pr_info = _read_pr_info(jira_id)
        if pr_info and pr_info.get("created"):
            events.append({
                "jira_id": jira_id, "project_id": project_id,
                "event": "PR pushed",
                "url": pr_info.get("url", ""),
                "timestamp": pr_info["created"],
            })
            # PR state change (close/reopen)
            if pr_info.get("state_changed"):
                state_label = pr_info.get("state", "unknown")
                events.append({
                    "jira_id": jira_id, "project_id": project_id,
                    "event": f"PR {state_label}",
                    "url": pr_info.get("url", ""),
                    "timestamp": pr_info["state_changed"],
                })

        # Approval events
        approvals = _read_approvals(jira_id)
        for phase, approval in approvals.items():
            if approval.get("timestamp"):
                events.append({
                    "jira_id": jira_id, "project_id": project_id,
                    "event": f"{phase.replace('_', ' ').title()} {approval.get('action', 'reviewed')}",
                    "timestamp": approval["timestamp"],
                })

    # Sort by timestamp descending, cache full result
    events.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
    _activity_cache = (time.time(), events)
    return events[:limit]


# ---------------------------------------------------------------------------
# API: Metrics
# ---------------------------------------------------------------------------

_TRENDS_DIR = OUTPUTS / "_trends"

def _append_trend_snapshot(project_id: str, value: dict, pipelines: int, completed: int) -> None:
    """Append today's value snapshot to the project's trend file (one row/day).

    ponytail: flat YAML list behind a lock, no database — same-day recompute
    replaces the last entry in place (idempotent with the /api/metrics cache),
    capped at 104 entries (~2 years of daily snapshots).
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tests_meta = value.get("tests_generated") or {}
    coverage = value.get("coverage") or {}
    review_quality = value.get("review_quality") or {}
    record = {
        "date": today,
        "pipelines": pipelines,
        "completed": completed,
        "tests": tests_meta.get("total_tests") or tests_meta.get("total_files") or 0,
        "time_saved_hours": value.get("time_saved_hours"),
        "coverage_pct": coverage.get("current_pct"),
        "auto_approved": review_quality.get("auto_approved", 0),
        "human_approved": review_quality.get("human_approved", 0),
    }

    def _update(data: dict) -> dict:
        history = data.get("history") if isinstance(data, dict) else None
        if not isinstance(history, list):
            history = []
        if history and history[-1].get("date") == today:
            history[-1] = record
        else:
            history.append(record)
        return {"history": history[-104:]}

    # invalidate_cache=False: this write is a side effect of get_metrics' own
    # cache miss, and the blanket _metrics_cache.clear() would drop the entry
    # get_metrics is about to store — so every /api/rollup call paid the full
    # multi-project scan instead of one per _METRICS_CACHE_TTL.
    # ponytail: the one cache entry this leaves stale is /api/trends/{id}'s, for
    # at most _METRICS_CACHE_TTL (10 s), on a chart with one point per DAY.
    _atomic_yaml_update(_TRENDS_DIR / f"{project_id}.yaml", _update, invalidate_cache=False)


@app.get("/api/trends/{project_id}")
def get_trends(project_id: str):
    """Daily value-metrics history for a project. Read-only — see _append_trend_snapshot.

    `all` merges every project's trend file by date: counts sum, coverage_pct
    averages over projects that reported one that day."""
    return _cached(f"trends:{project_id}", lambda: _compute_trends(project_id))


def _compute_trends(project_id: str) -> dict:
    if project_id != "all":
        data = _read_yaml(_TRENDS_DIR / f"{project_id}.yaml")
        return {"history": data.get("history", [])}

    by_date: dict[str, dict] = {}
    cov_by_date: dict[str, list] = {}
    for path in sorted(_TRENDS_DIR.glob("*.yaml")) if _TRENDS_DIR.is_dir() else []:
        for row in (_read_yaml(path).get("history") or []):
            date = row.get("date")
            if not date:
                continue
            merged = by_date.setdefault(
                date,
                {"date": date, "pipelines": 0, "completed": 0, "tests": 0,
                 "time_saved_hours": 0.0, "coverage_pct": None,
                 "auto_approved": 0, "human_approved": 0},
            )
            for k in ("pipelines", "completed", "tests", "auto_approved", "human_approved"):
                merged[k] += row.get(k) or 0
            merged["time_saved_hours"] = round(
                merged["time_saved_hours"] + (row.get("time_saved_hours") or 0), 1
            )
            if isinstance(row.get("coverage_pct"), (int, float)):
                cov_by_date.setdefault(date, []).append(row["coverage_pct"])
    for date, covs in cov_by_date.items():
        by_date[date]["coverage_pct"] = round(sum(covs) / len(covs), 1)
    return {"history": [by_date[d] for d in sorted(by_date)]}


def _ticket_test_count(jira_id: str) -> int:
    """Generated-test count for one ticket, python + go combined.

    Extracted out of _compute_value_metrics so /api/metrics/roi can report a
    per-ticket test count without re-deriving it. Python prefers
    python-tests/summary.yaml's `test_count` (compat fallback:
    `generated_tests`, an older/wrong key some summaries still carry), else
    counts `def test_` in the generated files (_find_test_files) directly. Go
    has no summary.yaml equivalent, so its functions are always counted via regex.
    """
    count = 0
    py_dir = _pick_dir(*_test_dirs(jira_id, "python"))
    summary_path = py_dir / "summary.yaml" if py_dir else None
    counted = False
    if summary_path and summary_path.exists():
        try:
            summary = yaml.safe_load(summary_path.read_text()) or {}
            n = summary.get("test_count", summary.get("generated_tests"))
            if isinstance(n, (int, float)):
                count += int(n)
                counted = True
        except Exception:
            pass
    if not counted and py_dir:
        for f in _find_test_files(jira_id, "python"):
            try:
                count += f.read_text(errors="ignore").count("def test_")
            except Exception:
                pass  # best-effort — skip unreadable files
    for f in _find_test_files(jira_id, "go"):
        try:
            count += len(_GO_TEST_FUNC_RE.findall(f.read_text(errors="ignore")))
        except Exception:
            pass  # best-effort — skip unreadable files
    return count


def _compute_value_metrics(project_id: str, states: list[dict]) -> dict:
    """Derive value-demonstration metrics from existing pipeline data."""
    # states carry "ticket_id" (pipeline_state.yaml + _infer_state); "jira_id" fallback for safety
    jira_ids = [str(jid) for s in states
                if (jid := s.get("ticket_id") or s.get("jira_id"))]

    # Time-saved coefficients, resolved per team: project.yaml `time_saved` >
    # `_defaults.yaml` `time_saved` > QF_* env var > built-in default. A per-team
    # calibration heuristic, not a measured number — see _load_time_saved_coeffs.
    coeffs = _load_time_saved_coeffs(project_id)
    # Time saved credits only work a person accepted: an STP/STD past its
    # approval gate (completed, after the gate overlay), tests from a completed
    # codegen. A draft waiting for review, or one rejected, saved nobody time.
    accepted: dict[str, set[str]] = {}
    for s in states:
        jid = str(s.get("ticket_id") or s.get("jira_id") or "")
        if jid:
            gated = _gated_phases(jid, s)
            accepted[jid] = {p for p in ("stp", "std", "codegen")
                             if (gated.get(p) or {}).get("status") == "completed"}

    # --- tests_generated ---
    go_files = 0
    py_files = 0
    total_lines = 0
    for jid in jira_ids:
        for f in _find_test_files(jid, "go"):
            go_files += 1
            try:
                total_lines += len(f.read_text(errors="ignore").splitlines())
            except Exception:
                pass  # best-effort — skip unreadable files
        for f in _find_test_files(jid, "python"):
            py_files += 1
            try:
                total_lines += len(f.read_text(errors="ignore").splitlines())
            except Exception:
                pass  # best-effort — skip unreadable files

    # total_tests: prefer python-tests/summary.yaml's `test_count` (what the
    # codegen skill actually writes — `generated_tests` kept as a compat
    # fallback for older summaries); else count `def test_` in the generated
    # test files themselves. Go has no summary.yaml equivalent, so its functions
    # are always counted directly via regex.
    # scaffolded_files: generated test files that are `raise NotImplementedError`
    # stubs rather than runnable tests (checked across go + python).
    total_tests = 0
    scaffolded_files = 0
    for jid in jira_ids:
        total_tests += _ticket_test_count(jid)
        for f in _find_test_files(jid, "go") + _find_test_files(jid, "python"):
            try:
                if "raise NotImplementedError" in f.read_text(errors="ignore"):
                    scaffolded_files += 1
            except Exception:
                pass  # best-effort — skip unreadable files

    # --- scenarios --- (from each STD's document_metadata; tickets without an
    # STD artifact contribute nothing. Also feeds the STD share of time_saved.)
    scenario_totals = {k: 0 for k in
                        ("total", "p0", "p1", "p2", "e2e", "functional", "integration", "unit")}
    _SCENARIO_KEYS = {
        "total": "total_scenarios", "p0": "p0_count", "p1": "p1_count", "p2": "p2_count",
        "e2e": "e2e_count", "functional": "functional_count",
        "integration": "integration_count", "unit": "unit_count",
    }
    std_hours_total = 0.0
    hours_per_scenario = coeffs["hours_per_scenario"]
    hours_per_std = coeffs["hours_per_std"]  # old per-STD fallback, no document_metadata
    for jid in jira_ids:
        std_path = _artifact_path(jid, "std")
        if not std_path.exists():
            continue
        std_accepted = "std" in accepted.get(jid, ())
        try:
            std_doc = yaml.safe_load(std_path.read_text()) or {}
        except Exception:
            std_doc = {}
        meta = std_doc.get("document_metadata")
        if meta:
            for out_key, yaml_key in _SCENARIO_KEYS.items():
                scenario_totals[out_key] += meta.get(yaml_key) or 0
            if std_accepted:
                std_hours_total += (meta.get("total_scenarios") or 0) * hours_per_scenario
        elif std_accepted:
            std_hours_total += hours_per_std  # no document_metadata — old flat-per-STD credit

    # --- review_quality (auto vs. human decisions from approvals.yaml) ---
    rq_human_approved = rq_auto_approved = rq_human_rejected = 0
    for jid in jira_ids:
        for _gate, entry in _read_approvals(jid).items():
            if not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if status == "rejected":
                rq_human_rejected += 1
            elif status == "approved":
                if entry.get("reviewer") == "dashboard (auto)":
                    rq_auto_approved += 1
                else:
                    rq_human_approved += 1

    # --- artifacts_produced ---
    stps = stds = reviews = 0
    for jid in jira_ids:
        if _phase_artifact_exists(jid, "stp"):
            stps += 1
        if _phase_artifact_exists(jid, "std"):
            stds += 1
        if _phase_artifact_exists(jid, "stp_review"):
            reviews += 1
        if _phase_artifact_exists(jid, "std_review"):
            reviews += 1

    # --- phase_durations ---
    # Only the timestamps a run recorded, in either writer's keys. The old
    # fallback took file mtimes minus `created`: that measures how long a
    # ticket sat waiting for review (one pilot STP read 438h), not how long the
    # phase ran, and mtimes move on every sync, rebuild or restore.
    def _ts(value) -> float | None:
        try:
            return datetime.fromisoformat(value).timestamp() if value else None
        except (TypeError, ValueError):
            return None

    def _recorded(state: dict, phase: str) -> float | None:
        entry = (state.get("phases") or {}).get(phase)
        if not isinstance(entry, dict):
            return None
        started, finished = _phase_timestamps(entry)  # both writer dialects
        start, end = _ts(started), _ts(finished)
        return (end - start) / 3600 if start and end and end > start else None

    # Per-ticket so the totals below stay aligned across phases.
    per_ticket: list[dict[str, float]] = []
    for s in states:
        d = {p: h for p in ("stp", "std", "codegen") if (h := _recorded(s, p)) is not None}
        if d:
            per_ticket.append(d)

    def _avg(lst: list[float]) -> float | None:
        return round(sum(lst) / len(lst), 2) if lst else None

    stp_durations = [d["stp"] for d in per_ticket if "stp" in d]
    std_durations = [d["std"] for d in per_ticket if "std" in d]
    codegen_durations = [d["codegen"] for d in per_ticket if "codegen" in d]
    # Only tickets that went all the way through contribute an end-to-end total.
    full_runs = [d for d in per_ticket if {"stp", "std", "codegen"} <= d.keys()]

    # --- pr_stats ---
    total_prs = 0
    merged_prs = 0
    merge_hours: list[float] = []
    for jid in jira_ids:
        pr_path = _state_dir(jid) / "pr_info.yaml"
        if not pr_path.exists():
            continue
        try:
            pr = yaml.safe_load(pr_path.read_text()) or {}
        except Exception:
            continue
        total_prs += 1
        if pr.get("state") == "merged":
            merged_prs += 1
            pr_created = pr.get("created")
            pr_merged = pr.get("state_changed") or pr.get("merged_at")
            if pr_created and pr_merged:
                try:
                    c = datetime.fromisoformat(pr_created).timestamp()
                    m = datetime.fromisoformat(pr_merged).timestamp()
                    merge_hours.append((m - c) / 3600)
                except Exception:
                    pass

    # --- coverage ---
    cov_repos = _get_coverage_repos_config()
    project_repos = [r for r in cov_repos if r.get("project_id") == project_id]
    current_pct = None
    delta = None
    uploads = 0
    cov_trend: list[dict] = []

    def _pct_of(totals: dict):
        # "coverage" is the key every writer in this file emits (and what's on
        # disk); the other two are legacy spellings kept as fallback.
        return totals.get("coverage") or totals.get("coverage_pct") or totals.get("line_rate")

    # Aggregate across the project's repos by line count rather than letting the
    # last repo in the loop win. Falls back to a plain mean when a repo's totals
    # predate hits/lines being recorded.
    agg_hits = agg_lines = 0
    loose_pcts: list[float] = []
    # date -> [hits, lines] so multi-repo projects get one point per day, not one
    # per repo per day stacked on the same x position.
    trend_by_date: dict[str, list[float]] = {}
    prev_hits = prev_lines = 0
    prev_pcts: list[float] = []

    for repo_cfg in project_repos:
        org, repo = repo_cfg.get("org", ""), repo_cfg.get("repo", "")
        if not org or not repo:
            continue
        latest = _load_latest_coverage(org, repo)
        if latest:
            uploads += 1
            totals = latest.get("totals", {})
            pct = _pct_of(totals)
            hits, lines = totals.get("hits"), totals.get("lines")
            if isinstance(hits, (int, float)) and isinstance(lines, (int, float)) and lines:
                agg_hits += hits
                agg_lines += lines
            elif isinstance(pct, (int, float)):
                loose_pcts.append(float(pct))
        history = _load_coverage_history(org, repo)
        if history:
            uploads = max(uploads, len(history))
            # History is newest-first (_store_coverage does history.insert(0, …)),
            # so the newest 30 are history[:30] and chronological order is that
            # reversed. Reading history[-30:] took the OLDEST 30, backwards.
            for entry in reversed(history[:30]):
                t = entry.get("totals", {})
                pct = _pct_of(t)
                if pct is None:
                    continue
                day = (entry.get("timestamp") or "")[:10]
                h, ln = t.get("hits"), t.get("lines")
                if not (isinstance(h, (int, float)) and isinstance(ln, (int, float)) and ln):
                    h, ln = float(pct), 100.0  # weight a bare % as if out of 100 lines
                slot = trend_by_date.setdefault(day, [0.0, 0.0])
                slot[0] += float(h)
                slot[1] += float(ln)
            # Delta is vs. the PREVIOUS upload, which on a newest-first list is
            # index 1. Index 0 is the current one — subtracting it from itself is
            # why every delta on the dashboard read as 0.
            if len(history) >= 2:
                pt = history[1].get("totals", {})
                ppct = _pct_of(pt)
                ph, pln = pt.get("hits"), pt.get("lines")
                if isinstance(ph, (int, float)) and isinstance(pln, (int, float)) and pln:
                    prev_hits += ph
                    prev_lines += pln
                elif isinstance(ppct, (int, float)):
                    prev_pcts.append(float(ppct))

    def _blend(hits: float, lines: float, loose: list[float]):
        """Line-weighted where we have line counts, mean where we only have a %."""
        parts = ([hits / lines * 100] if lines else []) + ([sum(loose) / len(loose)] if loose else [])
        return round(sum(parts) / len(parts), 1) if parts else None

    current_pct = _blend(agg_hits, agg_lines, loose_pcts)
    prev_pct = _blend(prev_hits, prev_lines, prev_pcts)
    if current_pct is not None and prev_pct is not None:
        delta = round(current_pct - prev_pct, 1)
    cov_trend = [
        {"date": d, "coverage": round(hl[0] / hl[1] * 100, 1)}
        for d, hl in sorted(trend_by_date.items())
        if hl[1]
    ]

    # --- review_quality ---
    total_verdicts = 0
    approved = 0
    findings = 0
    needs_rev = 0
    for jid in jira_ids:
        for review_name in (f"{jid}_stp_review.md", f"{jid}_std_review.md"):
            rp = _canonical_or_legacy(jid, "reviews", review_name)
            if not rp.exists():
                continue
            verdict = _extract_verdict_from_md(rp)  # anchored on "Verdict:" line/heading, not a bare-word scan
            if verdict is None:
                continue
            total_verdicts += 1
            if verdict == "NEEDS_REVISION":
                needs_rev += 1
            elif verdict == "APPROVED_WITH_FINDINGS":
                findings += 1
            elif verdict == "APPROVED":
                approved += 1

    # --- time_saved (headline value claim) ---
    # STP credit stays per-artifact; STD credit is now per-scenario
    # (std_hours_total, computed above alongside `scenarios`) since a 40-scenario
    # STD and a 3-scenario STD don't take the same time to author by hand; test
    # credit is now per-test (total_tests), not per-file, for the same reason.
    hours_per_stp = coeffs["hours_per_stp"]
    minutes_per_test = coeffs["minutes_per_test"]
    # The team's own STP, pulled in from its design-docs repo, saved QF nothing.
    stps_accepted = sum(1 for jid in jira_ids if "stp" in accepted.get(jid, ())
                        and _phase_artifact_exists(jid, "stp")
                        and not _artifact_path(jid, "stp_source").exists())
    tests_accepted = sum(_ticket_test_count(jid) for jid in jira_ids
                         if "codegen" in accepted.get(jid, ()))
    time_saved_hours = round(
        stps_accepted * hours_per_stp + std_hours_total + tests_accepted * (minutes_per_test / 60), 1
    )
    time_saved_basis = (
        f"approved work only: {hours_per_stp:g}h/STP + {hours_per_scenario:g}h/scenario "
        f"(or {hours_per_std:g}h/STD when a doc has no scenario metadata) + "
        f"{minutes_per_test:g}m/test — assumed hours, not measured (configurable)"
    )

    # --- coverage.configured: false when the project's coverage repos are
    # unfilled-in template placeholders (org == "my-org") or have no data on
    # disk yet — the frontend uses this to gray out the coverage card instead
    # of showing a misleading 0%.
    coverage_configured = bool(project_repos) and uploads > 0 and not all(
        r.get("org") == "my-org" for r in project_repos
    )

    return {
        "time_saved_hours": time_saved_hours,
        # index.html reads the bare number above directly (arithmetic, no
        # `.value`) — kept as-is. This flagged form is additive, for the new
        # ROI-aware frontend (also available structured the same
        # way from /api/metrics/roi).
        "time_saved_hours_flagged": {"value": time_saved_hours, "estimated": True},
        "time_saved_basis": time_saved_basis,
        "estimate": True,
        "tests_generated": {
            "total_files": go_files + py_files,
            "go_files": go_files,
            "python_files": py_files,
            "lines": total_lines,
            "estimated_lines": total_lines,  # alias — kept for frontends reading the old key
            "total_tests": total_tests,
            "scaffolded_files": scaffolded_files,
        },
        "scenarios": scenario_totals,
        "artifacts_produced": {
            "stps": stps,
            "stds": stds,
            "reviews": reviews,
            "total": stps + stds + reviews,
        },
        "phase_durations": {
            "stp_avg_hours": _avg(stp_durations),
            "std_avg_hours": _avg(std_durations),
            "codegen_avg_hours": _avg(codegen_durations),
            "total_avg_hours": _avg([d["stp"] + d["std"] + d["codegen"] for d in full_runs]),
        },
        "pr_stats": {
            "total_prs": total_prs,
            "merged": merged_prs,
            "merge_rate_pct": round(merged_prs / total_prs * 100) if total_prs else 0,
            "avg_merge_hours": round(sum(merge_hours) / len(merge_hours), 1) if merge_hours else None,
        },
        "coverage": {
            "current_pct": current_pct,
            "delta": delta,
            # patch_coverage_pct removed: it was declared, never assigned and
            # never read (the UI's patch % comes from /api/coverage/test/{p}).
            # Patch coverage is PR-scoped; there's no project-wide value to put
            # here. Re-add only with a real source, not a None placeholder.
            "uploads": uploads,
            "trend": cov_trend,
            "configured": coverage_configured,
            # measured: current_pct is a line-weighted blend of hits/lines read
            # straight off uploaded coverage tool reports, not a formula over
            # pipeline state and no configurable coefficients involved.
            "basis": "measured",
        },
        "review_quality": {
            "total": total_verdicts,
            "approved_pct": round(approved / total_verdicts * 100) if total_verdicts else 0,
            "needs_revision_pct": round(needs_rev / total_verdicts * 100) if total_verdicts else 0,
            "findings_pct": round(findings / total_verdicts * 100) if total_verdicts else 0,
            "human_approved": rq_human_approved,
            "auto_approved": rq_auto_approved,
            "human_rejected": rq_human_rejected,
        },
    }


# ---------------------------------------------------------------------------
# API: ROI / Gaps / Quality-trend / Drift / Usage
#
# Five read endpoints + one write (beacon). Registered *before*
# /api/metrics/{project_id} below — that catch-all would otherwise swallow
# e.g. /api/metrics/roi as project_id="roi". All read from the
# same per-ticket pipeline_state.yaml + traceability data everything else on
# this page already reads; none re-parse or re-implement that. Every one
# degrades to available:false / empty lists on missing data — never a 500.
# ---------------------------------------------------------------------------

def _project_states(project_id: str) -> list[tuple[str, dict]]:
    """[(jira_id, state)] for every ticket in a project. Blank or "_all" ->
    every ticket with outputs. Same discovery + state-loading as get_metrics(),
    just keyed by jira_id instead of grouped.

    Cached: this per-ticket YAML scan is the one expensive read every
    /api/metrics/* route repeats, so it is deduplicated once here instead of
    per route. Callers must treat the states as read-only — within the TTL they
    are shared across routes (none of the current callers mutate them; roi and
    _engineering_states already copy with dict(s, ...))."""
    def _scan():
        out = []
        for jira_id in _scan_jira_ids():
            if project_id and project_id not in ("_all", "all") and _infer_project(jira_id) != project_id:
                continue
            state_file = _state_dir(jira_id) / "pipeline_state.yaml"
            state = _read_state(state_file) if state_file.exists() else _infer_state(jira_id)
            out.append((jira_id, state))
        return out

    # "", "all" and "_all" all mean "every ticket" — one cache key, or the
    # Command Center (which asks for ?project=all) and /api/pipelines (which
    # asks for "") would each pay for the same scan.
    scope = "_all" if project_id in ("", "all", "_all") else project_id
    return _cached(f"states:{scope}", _scan)


def _member_states(project_id: str, member: str = "", team: str = "") -> list[tuple[str, dict]]:
    """_project_states narrowed to the tickets `member` ran at least one phase
    attempt of, and to `team`'s tickets (_ticket_team). Ticket-level on purpose:
    roi/engineering/quality-trend measure whole tickets, so a member's view is
    "the tickets I worked on", not a phase-sliced fragment of them. Blank member
    and team = the whole project, unchanged."""
    states = _project_states(project_id)
    if not member and not team:
        return states
    return [(jid, s) for jid, s in states if _in_scope(jid, s, member, team)]


def _in_scope(jira_id: str, state: dict, member: str = "", team: str = "") -> bool:
    return (not member or _ran_by(state, member)) and (not team or _ticket_team(jira_id, state) == team)


TEAM_UNASSIGNED = "unassigned"
_OWNING_SIG = re.compile(r"^\s*- \*\*Owning SIG:\*\*\s*(.+?)\s*$", re.M)


def _ticket_team(jira_id: str, state: dict | None = None) -> str:
    """The ticket's team for the team filter (#239): its stps/<folder> in the
    design-docs repo (pipeline state, the imported STP's path, its PR), else its
    STP's Owning SIG as a slug ("SIG Network" -> "sig-network"), else
    TEAM_UNASSIGNED. Same order as project-resolver's ticket_folder."""
    if state is None:
        state = _read_state(_state_dir(jira_id) / "pipeline_state.yaml") or {}
    folder = (state or {}).get("stp_folder")
    if not folder:
        source = OUTPUTS / jira_id / "stp" / f"{jira_id}_stp_source.yaml"
        m = re.match(r"stps/([^/]+)/", str((_read_yaml(source) if source.is_file() else {}).get("path") or ""))
        folder = m and m[1]
    folder = folder or (_read_pr_info(jira_id) or {}).get("stp_folder")
    if folder:
        return str(folder)
    stp = OUTPUTS / jira_id / "stp" / f"{jira_id}_test_plan.md"
    try:
        with open(stp, errors="replace") as f:
            m = _OWNING_SIG.search(f.read(16384))  # the header; ponytail: an Owning SIG further down is missed
    except OSError:
        m = None
    sig = m[1].strip().strip("*").strip() if m else ""
    # "sig-storage (Storage Platform)" is sig-storage: a qualifier in brackets is not another team
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"\s*\(.*?\)", "", sig).lower()).strip("-")
    return slug if slug and not sig.startswith(("[", "{")) else TEAM_UNASSIGNED


def _ran_by(state: dict, member: str) -> bool:
    """Did `member` run at least one phase attempt of this ticket?"""
    import qf_metrics
    return any(qf_metrics.actor_matches(a, member)
               for p in ((state or {}).get("phases") or {}).values() if isinstance(p, dict)
               for a in qf_metrics.phase_attempts(p))


def _ticket_members(state: dict) -> list[str]:
    """Everyone who ran at least one phase attempt of this ticket, as the member
    picker names them (lowercased actors): `_ran_by` for every member at once.
    The ticket lists filter and count on it, so a picked member shows the same
    tickets there as in the metrics."""
    import qf_metrics
    return sorted({str(a.get("actor") or "").lower()
                   for p in ((state or {}).get("phases") or {}).values() if isinstance(p, dict)
                   for a in qf_metrics.phase_attempts(p)} - set(_NO_ONE))


@app.get("/api/members")
def get_members(project: str = ""):
    """Distinct run actors for the member picker: [{email, name, runs, tickets}].
    `email` is the recorded actor (an Atlassian account id when the member hides
    their email). `tickets` is how many tickets they ran a phase of, which is
    what the picker shows; `runs` counts every attempt. Unattributed historic
    attempts and the api-key/anonymous fallbacks are not members."""
    import qf_metrics
    members: dict[str, dict] = {}
    for _jid, state in _project_states(project):
        on_ticket = set()
        for phase in (state.get("phases") or {}).values():
            if not isinstance(phase, dict):
                continue
            for a in qf_metrics.phase_attempts(phase):
                actor = str(a.get("actor") or "").lower()
                if actor in _NO_ONE:  # pseudo-actors: nobody verified
                    continue
                m = members.setdefault(actor, {"email": actor, "name": "", "runs": 0, "tickets": 0})
                m["runs"] += 1
                m["tickets"] += actor not in on_ticket
                on_ticket.add(actor)
                m["name"] = m["name"] or a.get("actor_name") or ""
    return {"project": project or "_all",
            "members": sorted(members.values(), key=lambda m: (-m["runs"], m["email"]))}


def _gated_phases(jira_id: str, state: dict) -> dict:
    """`state`'s phases with the approval-gate overlay, on a copy.

    _apply_approval_gates rewrites phase entries in place and _project_states'
    states are shared across routes for the TTL, so the list views overlay onto
    their own copy. Idempotent, so a state _infer_state already gated is fine.
    """
    phases = {k: dict(v) if isinstance(v, dict) else v
              for k, v in (state.get("phases") or {}).items()}
    _apply_approval_gates(
        phases, jira_id,
        _get_approval_gates(state.get("project_id") or state.get("project")
                            or _infer_project(jira_id)))
    return phases


@app.get("/api/metrics/roi")
def get_metrics_roi(project: str = "", member: str = "", team: str = ""):
    """Per-ticket cost with its phase breakdown, plus test/requirement counts
    and the time-saved estimate. Tolerates both writer dialects: whatever a
    phase is named (codegen/python_codegen/go_codegen/...), its `usage`
    sub-dict, if present, is read the same way. Deliberately reports NO
    cross-ticket cost total — see _compute_roi. ?member= -> _member_states."""
    return _cached(f"roi:{project}:{member}:{team}", lambda: _compute_roi(project, member, team))


def _compute_roi(project: str, member: str = "", team: str = "") -> dict:
    states = _member_states(project, member, team)
    # No cross-ticket cost/token totals: a summed-across-everything figure mixed
    # models, phases and tickets into a number nobody could act on, and it was
    # never rendered anyway. Per-ticket cost with its phase breakdown stays —
    # that is the level where the number changes a decision.
    per_ticket = []
    for jira_id, state in states:
        phases = state.get("phases") or {}
        ticket_cost = 0.0
        phase_costs: dict[str, float] = {}
        for name, entry in phases.items():
            usage = entry.get("usage") if isinstance(entry, dict) else None
            if not isinstance(usage, dict):
                continue
            cost = usage.get("cost_usd")
            if isinstance(cost, (int, float)):
                ticket_cost += cost
                bucket = "codegen" if "codegen" in name else name  # go_codegen/python_codegen -> codegen
                phase_costs[bucket] = round(phase_costs.get(bucket, 0.0) + cost, 4)
        if phase_costs:
            per_ticket.append({
                "jira_id": jira_id, "cost_usd": round(ticket_cost, 4),
                "tests": _ticket_test_count(jira_id), "phases": phase_costs,
            })

    tests_accepted = sum(_ticket_test_count(jid) for jid, _ in states)
    requirements_covered = 0
    for jid, _ in states:
        try:
            requirements_covered += pipeline_traceability(jid)["summary"]["requirements_with_tests"]
        except Exception:
            logger.exception("roi: traceability failed for %s", jid)

    # Reuse the existing value-metrics formula for time_saved_hours rather
    # than re-deriving it — states need a jira_id under the key it reads.
    value_states = [dict(s, ticket_id=s.get("ticket_id") or s.get("jira_id") or jid) for jid, s in states]
    value = _compute_value_metrics(project or "_all", value_states)

    # cost_per_test / cost_per_requirement went with the totals: both divided one
    # aggregate cost by one aggregate count, so they inherited every problem the
    # total had (partial capture, mixed models, Cursor reporting no cost at all).
    return {
        "project": project or "_all",
        "tests_accepted": tests_accepted,
        "requirements_covered": requirements_covered,
        "time_saved_hours": {"value": value.get("time_saved_hours"), "estimated": True},
        "per_ticket": per_ticket,
    }


@app.get("/api/metrics/gaps")
def get_metrics_gaps(project: str = ""):
    """Requirements the traceability chain shows as uncovered or only
    weakly (inferred) linked, ranked by priority_score descending."""
    gaps = []
    for jira_id, _state in _project_states(project):
        try:
            trace = pipeline_traceability(jira_id)
        except Exception:
            logger.exception("gaps: traceability failed for %s", jira_id)
            continue
        for req in trace["requirements"]:
            scenarios = req["scenarios"]
            test_bearing = [s for s in scenarios if s["tests"]]
            if not test_bearing:
                status = "uncovered"
            elif any(s["link"] == "id" for s in test_bearing):
                continue  # a solid link with tests exists — fully covered, not a gap
            else:
                status = "inferred_only"
            strong = sum(1 for s in scenarios if s["link"] == "id")
            inferred = sum(1 for s in scenarios if s["link"] == "inferred")
            score = 5 if status == "uncovered" else 3
            # +3 bonus for P0/critical. The only "priority" data the
            # traceability chain actually carries is the STD scenario's own
            # priority field — no live Jira issue-priority is persisted to
            # outputs/ anywhere, so that half of the bonus is never available
            # here. We don't fake it; we just never add it.
            if any((s.get("priority") or "").upper() in ("P0", "CRITICAL") for s in scenarios):
                score += 3
            title = next((s["title"] for s in scenarios if s.get("title")), "")
            # Coverage tags ([PARTIAL_COVERAGE]) are the chip's job, not the title's;
            # an STP with no parsed scenarios (e.g. a team's own, imported) says so.
            summary = (re.sub(r"^(\s*\[[A-Z_]+\])+\s*", "", title)
                       or ("" if scenarios else "No test scenarios parsed from the STP yet"))
            gaps.append({
                "jira_id": req["id"], "epic": jira_id, "summary": summary,
                "status": status, "priority_score": score,
                "links": {"strong": strong, "inferred": inferred},
            })
    gaps.sort(key=lambda g: g["priority_score"], reverse=True)
    return {"project": project or "_all", "gaps": gaps}


@app.get("/api/metrics/quality-trend")
def get_metrics_quality_trend(project: str = "", member: str = "", team: str = ""):
    """Review-quality history: per-run verdicts/findings and a findings-by-day
    trend. ?member= / ?team= -> _member_states."""
    runs = []
    for jira_id, state in _member_states(project, member, team):
        try:
            phases = state.get("phases") or {}
            stp_entry = phases.get("stp_review") or phases.get("stp")
            std_entry = phases.get("std_review") or phases.get("std")
            stp_verdict = stp_entry.get("verdict") if isinstance(stp_entry, dict) else None
            std_verdict = std_entry.get("verdict") if isinstance(std_entry, dict) else None
            verdicts = {k: v for k, v in (("stp", stp_verdict), ("std", std_verdict)) if v}
            if not verdicts:
                continue  # nothing reviewed yet
            findings = {"critical": 0, "major": 0, "minor": 0}
            for entry in (stp_entry, std_entry):
                f = entry.get("findings") if isinstance(entry, dict) else None
                if isinstance(f, dict):
                    for k in findings:
                        findings[k] += f.get(k) or 0
            refine_loops = sum(
                1 for k, v in phases.items()
                if k.endswith("_refine") and isinstance(v, dict)
                and v.get("status") not in (None, "pending", "not_started")
            )
            date = (state.get("updated") or state.get("created") or "")[:10]
            runs.append({
                "jira_id": jira_id, "date": date, "verdicts": verdicts,
                "findings": findings,
                "refine_loops": refine_loops,
            })
        except Exception:
            logger.exception("quality-trend: skipped %s", jira_id)

    trend_by_date: dict[str, dict] = {}
    for r in runs:
        if not r["date"]:
            continue
        bucket = trend_by_date.setdefault(r["date"], {"date": r["date"], "critical": 0, "major": 0, "minor": 0})
        for k in ("critical", "major", "minor"):
            bucket[k] += r["findings"][k]

    return {
        "project": project or "_all",
        "runs": runs,
        "findings_trend": sorted(trend_by_date.values(), key=lambda b: b["date"]),
    }


@app.get("/api/metrics/drift")
def get_metrics_drift(project: str = "", member: str = "", team: str = ""):
    """Have the committed test files changed since codegen produced them?
    Recomputes the sha256 each generation_checksums entry recorded, against a
    local checkout of the target repo (SOURCE_REPO_PATH env), falling back to
    this repo's own root when unset. An unresolvable root -> available:false
    for that ticket rather than reporting everything as unchanged."""
    base = Path(os.environ.get("SOURCE_REPO_PATH") or ROOT)
    root_ok = base.is_dir()
    tickets = []
    for jira_id, state in _member_states(project, member, team):
        checksums = state.get("generation_checksums")
        if not isinstance(checksums, dict) or not checksums:
            continue
        if not root_ok:
            tickets.append({"jira_id": jira_id, "available": False, "files": [], "modified": 0, "missing": 0})
            continue
        files = []
        modified = missing = 0
        for path, expected in checksums.items():
            fp = base / path
            if not fp.is_file():
                status = "missing"
                missing += 1
            else:
                try:
                    # Same encoding the writer used (ui.py ~3388): read_text
                    # (not raw bytes) so universal-newline handling matches.
                    actual = hashlib.sha256(fp.read_text(errors="replace").encode()).hexdigest()[:16]
                except Exception:
                    actual = None
                status = "unchanged" if actual == expected else "modified"
                if status == "modified":
                    modified += 1
            files.append({"path": path, "status": status})
        tickets.append({"jira_id": jira_id, "available": True, "files": files, "modified": modified, "missing": missing})
    return {"project": project or "_all", "tickets": tickets}


def _engineering_states(project: str, member: str = "", team: str = "") -> list[dict]:
    """_project_states, flattened to state dicts carrying a guaranteed
    ticket_id — same normalization get_metrics_roi already does for
    _compute_value_metrics, reused here so qf_metrics gets one consistent
    ticket-id key regardless of which writer dialect wrote the state file."""
    return [dict(s, ticket_id=s.get("ticket_id") or s.get("jira_id") or jid)
            for jid, s in _member_states(project, member, team)]


@app.get("/api/metrics/engineering")
def get_metrics_engineering(project: str = "", member: str = "", team: str = ""):
    """Cycle time and phase durations — the qf_metrics.py aggregates. Same state scan + cache TTL as the
    other /api/metrics endpoints; the math itself lives in qf_metrics so it's
    testable without a server. ?member= -> _member_states (ticket-level)."""
    import qf_metrics
    global _metrics_cache
    cache_key = f"engineering:{project}:{member}:{team}"
    now = time.time()
    cached = _metrics_cache.get(cache_key)
    if cached and now - cached[0] < _METRICS_CACHE_TTL:
        return cached[1]

    states = _engineering_states(project, member, team)
    cycles = [c for s in states if qf_metrics.is_completed_run(s.get("phases") or {})
             and (c := qf_metrics.cycle_seconds(s.get("phases") or {}, _phase_timestamps)) is not None]
    if len(cycles) < qf_metrics.MIN_N:
        cycle = {"unavailable_reason": f"fewer than {qf_metrics.MIN_N} completed runs with a measurable cycle time",
                "n": len(cycles)}
    else:
        cycle = qf_metrics.percentile_stats(cycles)
        cycle["basis"] = "derived"

    durations = qf_metrics.phase_duration_map(states, _phase_timestamps)
    phase_durations = {family: qf_metrics.percentile_stats(vals) for family, vals in durations.items()}

    result = {
        "project": project or "_all",
        "n_completed_runs": sum(1 for s in states if qf_metrics.is_completed_run(s.get("phases") or {})),
        "cycle": cycle,
        "phase_durations": phase_durations,
    }
    _metrics_cache[cache_key] = (now, result)
    return result


@app.get("/api/metrics/models")
def get_metrics_models(project: str = "", member: str = "", team: str = ""):
    """Per-model comparison: cost, duration, verdict/approval rates across
    phase attempts. Attempts with no recorded model land in "unknown" —
    reported honestly, never guessed. ?member= keeps only the attempts that
    member ran (attempt-level, unlike the ticket-level metrics routes)."""
    import qf_metrics
    global _metrics_cache
    cache_key = f"models:{project}:{member}:{team}"
    now = time.time()
    cached = _metrics_cache.get(cache_key)
    if cached and now - cached[0] < _METRICS_CACHE_TTL:
        return cached[1]
    result = {"project": project or "_all",
              "models": qf_metrics.model_breakdown(_engineering_states(project, team=team), member or None)}
    _metrics_cache[cache_key] = (now, result)
    return result


# ---------------------------------------------------------------------------
# Review cycle — where open PRs are stuck, and on whom
#
# The derivation lives in review_cycle.py (pure, unit-tested). This section is
# the plumbing: GitHub fetch, per-project JSON persistence, the background
# poller, the SLA nudges, and the read endpoint. Registered here, above
# /api/metrics/{project_id}, because that route is a catch-all and would
# otherwise swallow /api/metrics/review-cycle.
# ---------------------------------------------------------------------------

_review_cycle_lock = threading.Lock()
_REVIEW_CYCLE_DIR_NAME = "_review_cycle"
_REVIEW_PR_CAP = 100  # open PRs polled per repo, newest-updated first (GitHub's per_page max)
# Nudges sent per pass, oldest wait first. A backlog (52 over-SLA PRs on the
# first live pass) drains over a few passes instead of one Slack blast; at
# steady state a pass rarely has more than a handful.
_REVIEW_NUDGE_BURST = 10

# Reviews + threads + head-commit date are three calls per PR; the open-PR list
# is one per repo. Anything beyond that is a call we chose not to spend.
_REVIEW_THREADS_QUERY = """
query($owner:String!,$name:String!,$number:Int!){
  repository(owner:$owner,name:$name){
    pullRequest(number:$number){
      reviewThreads(first:50){nodes{isResolved comments(first:50){nodes{author{login} createdAt}}}}
    }
  }
}
"""

_REVIEW_SIDE = {
    "waiting_reviewer": "reviewer",
    "waiting_author": "author",
    "waiting_ack": "acknowledgement",
    "stale": "author — the PR has gone quiet",
}


def _load_review_sla(project_id: str) -> dict:
    """review_sla for a project: project.yaml > _defaults.yaml > built-in.

    Same precedence walk as _load_time_saved_coeffs, one key at a time so a
    project that overrides only `reviewer_hours` still inherits the rest.
    """
    import review_cycle
    defaults_cfg = (_read_yaml(CONFIG / "_defaults.yaml") or {}).get("review_sla") or {}
    proj_yaml = CONFIG / "projects" / _safe_path_segment(project_id) / "project.yaml"
    proj_cfg = (_read_yaml(proj_yaml) if proj_yaml.exists() else {}) or {}
    proj_sla = proj_cfg.get("review_sla") or {}
    sla = dict(review_cycle.DEFAULT_SLA)
    for key in review_cycle.DEFAULT_SLA:
        if key in proj_sla:
            sla[key] = proj_sla[key]
        elif key in defaults_cfg:
            sla[key] = defaults_cfg[key]
    return sla


def _review_cycle_file(project_id: str) -> Path:
    return OUTPUTS / _REVIEW_CYCLE_DIR_NAME / f"{_safe_path_segment(project_id)}.json"


def _read_review_cycle(project_id: str) -> dict:
    path = _review_cycle_file(project_id)
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {"updated": None, "prs": {}}
    if not isinstance(data, dict) or not isinstance(data.get("prs"), dict):
        return {"updated": None, "prs": {}}
    return data


def _review_cycle_projects() -> list[str]:
    projects_dir = CONFIG / "projects"
    if not projects_dir.is_dir():
        return []
    return sorted(p.name for p in projects_dir.iterdir() if (p / "project.yaml").exists())


def _github_repos_for_project(project_id: str, sla: dict | None = None) -> list[str]:
    """GitHub `org/repo` names to poll.

    `review_sla.watch_repos` when set; otherwise the project's primary_repo
    only. additional_repos are deliberately NOT polled by default: they usually
    name upstream repos with hundreds of open PRs, none of them the team's to
    review, and every one of them would land in Needs You.

    GitLab entries are skipped — this feature is GitHub-only, and a GitLab URL
    against the GitHub API is a guaranteed 404 per pass.
    """
    watch = [r.strip() for r in ((sla or {}).get("watch_repos") or ())
             if isinstance(r, str) and "/" in r.strip()]
    if watch:
        return list(dict.fromkeys(watch))
    repos_file = CONFIG / "projects" / _safe_path_segment(project_id) / "repositories.yaml"
    if not repos_file.exists():
        return []
    cfg = _read_yaml(repos_file)
    entries = [cfg.get("primary_repo") or {}]
    names = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        full = (entry.get("full_name") or "").strip()
        if not full or "/" not in full:
            continue
        if "gitlab" in (entry.get("url") or "").lower():
            continue
        if full not in names:
            names.append(full)
    return names


def _fetch_review_threads(repo: str, number: int, token: str) -> list[dict]:
    """Unresolved/resolved review threads via GraphQL. [] on any failure —
    a missing thread list degrades the state, it must not kill the pass."""
    owner, _, name = repo.partition("/")
    try:
        payload = _github_api("POST", "https://api.github.com/graphql", token,
                              {"query": _REVIEW_THREADS_QUERY,
                               "variables": {"owner": owner, "name": name, "number": int(number)}})
    except Exception as e:
        logger.debug("review-cycle: threads for %s#%s failed: %s", repo, number, e)
        return []
    nodes = (((payload or {}).get("data") or {}).get("repository") or {}) \
        .get("pullRequest") or {}
    threads = []
    for th in ((nodes.get("reviewThreads") or {}).get("nodes") or []):
        comments = [{"login": ((c.get("author") or {}).get("login") or ""),
                     "created_at": c.get("createdAt")}
                    for c in ((th.get("comments") or {}).get("nodes") or [])]
        threads.append({"is_resolved": bool(th.get("isResolved")), "comments": comments})
    return threads


def _fetch_pr_facts(repo: str, pr: dict, token: str) -> tuple[dict, int]:
    """Turn one open-PR list entry into review_cycle.derive_state input.

    Returns (facts, api_calls_spent). Three calls: head commit date, reviews,
    review threads.
    """
    number = pr.get("number")
    calls = 0
    head_sha = ((pr.get("head") or {}).get("sha") or "")
    head_at = pr.get("updated_at")
    if head_sha:
        calls += 1
        commit = _github_api_get(f"https://api.github.com/repos/{repo}/commits/{head_sha}", token)
        committer = (((commit or {}).get("commit") or {}).get("committer") or {})
        head_at = committer.get("date") or head_at

    calls += 1
    reviews_raw = _github_api_get(
        f"https://api.github.com/repos/{repo}/pulls/{number}/reviews?per_page=100", token) or []
    reviews = [{"login": ((r.get("user") or {}).get("login") or ""),
                "state": r.get("state"), "submitted_at": r.get("submitted_at")}
               for r in reviews_raw if isinstance(r, dict)]

    calls += 1
    threads = _fetch_review_threads(repo, number, token)

    return {
        "author": ((pr.get("user") or {}).get("login") or ""),
        "draft": bool(pr.get("draft")),
        "created_at": pr.get("created_at"),
        "head_commit_at": head_at,
        "requested_reviewers": [(u or {}).get("login") or ""
                                for u in (pr.get("requested_reviewers") or [])],
        "reviews": reviews,
        "review_threads": threads,
    }, calls


def _review_nudge(rec: dict, sla: dict, now: float) -> bool:
    """One Slack line for a PR that has blown its SLA. True when it was sent.

    QF_REVIEW_NUDGES=off keeps the tile, the insights and the persisted
    history but sends nothing — the first pass on a repo with a long-lived
    queue would otherwise post one message per over-SLA PR in a single burst
    (56 on one team's primary repo the day this shipped). Flip it on once the
    team has agreed the thresholds and the channel."""
    import review_cycle
    if os.environ.get("QF_REVIEW_NUDGES", "on").strip().lower() in ("off", "0", "false", "no"):
        logger.debug("review-cycle: QF_REVIEW_NUDGES=off — not nudging %s", rec.get("url"))
        return False
    if not _SLACK_WEBHOOK:
        logger.debug("review-cycle: SLACK_WEBHOOK_URL unset — not nudging %s", rec.get("url"))
        return False
    hours = review_cycle.age_hours(rec.get("since"), now) or 0
    side = _REVIEW_SIDE.get(rec.get("state"), rec.get("state") or "someone")
    # A half-filled map (login: "") must fall back to the login, not render "<@>".
    slack_users = {k: str(v).strip() for k, v in (sla.get("slack_users") or {}).items()
                   if isinstance(v, str) and v.strip()}
    who = ", ".join(f"<@{slack_users[login]}>" if login in slack_users else login
                    for login in (rec.get("waiting_on") or [])) or "nobody assigned"
    label = f"{rec.get('repo')}#{rec.get('number')} {rec.get('title') or ''}".strip()
    _slack_notify(
        f"*Review stuck — waiting on {side} for {hours:.0f}h* | <{rec.get('url')}|{label}>\n"
        f"{who} — {rec.get('reason') or ''}"
    )
    return True


def _review_cycle_pass() -> dict:
    """One poll of every configured GitHub repo. Safe to call concurrently —
    the second caller gets {"status": "busy"} instead of a duplicate pass."""
    import review_cycle
    if not _GITHUB_TOKEN:
        return {"status": "disabled", "reason": "no GitHub token configured"}
    if not _review_cycle_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        now = time.time()
        total_calls = 0
        total_prs = 0
        nudged = 0
        budget = _REVIEW_NUDGE_BURST
        for project_id in _review_cycle_projects():
            sla = _load_review_sla(project_id)
            if not sla.get("enabled", True):
                continue  # placeholder/template project — nothing real to poll
            previous = _read_review_cycle(project_id).get("prs") or {}
            records: dict[str, dict] = {}
            due: list[dict] = []  # over SLA and past the renudge gap — nudged below, oldest first
            unlisted: set[str] = set()  # repos whose open-PR list failed this pass
            for repo in _github_repos_for_project(project_id, sla):
                total_calls += 1
                listing = _github_api_get(
                    f"https://api.github.com/repos/{repo}/pulls"
                    f"?state=open&sort=updated&direction=desc&per_page={_REVIEW_PR_CAP}",
                    _GITHUB_TOKEN)
                if not isinstance(listing, list):
                    logger.warning("review-cycle: cannot list open PRs for %s", repo)
                    unlisted.add(repo)
                    continue
                for pr in listing[:_REVIEW_PR_CAP]:
                    if not isinstance(pr, dict) or not pr.get("number"):
                        continue
                    # Bot-authored PRs (automation, dependency bumps) have no human
                    # to nudge — skip them before spending three calls on facts.
                    if review_cycle.is_ignored(((pr.get("user") or {}).get("login") or ""),
                                               sla.get("ignore_logins")):
                        continue
                    facts, calls = _fetch_pr_facts(repo, pr, _GITHUB_TOKEN)
                    total_calls += calls
                    total_prs += 1
                    derived = review_cycle.derive_state(facts, now, sla)
                    key = f"{repo}#{pr['number']}"
                    old = previous.get(key) or {}
                    history = [h for h in (old.get("history") or []) if isinstance(h, dict)]
                    entered_stale = False
                    if not history or history[-1].get("state") != derived["state"]:
                        history.append({"state": derived["state"], "since": derived["since"]})
                        entered_stale = derived["state"] == "stale"
                    rec = {
                        "url": pr.get("html_url") or "",
                        "title": pr.get("title") or "",
                        "author": facts["author"],
                        "repo": repo,
                        "number": pr["number"],
                        "state": derived["state"],
                        "since": derived["since"],
                        "waiting_on": derived["waiting_on"],
                        "reason": derived["reason"],
                        "last_nudge_ts": old.get("last_nudge_ts"),
                        "history": history,
                    }
                    if review_cycle.is_over_sla(rec["state"], rec["since"], now, sla):
                        last = review_cycle.to_ts(rec["last_nudge_ts"])
                        gap = float(sla.get("renudge_hours") or 0) * 3600
                        if entered_stale or last is None or (now - last) >= gap:
                            due.append(rec)
                    records[key] = rec

            # PRs that were tracked but are no longer in the open list: one
            # extra call decides merged/closed (kept HISTORY_DAYS so the medians
            # cover completed cycles) vs. still open but past the listing cap
            # (carried forward untouched). A repo whose listing failed carries
            # everything forward without spending a call per PR.
            for key, old in previous.items():
                if key in records or not isinstance(old, dict):
                    continue
                if old.get("state") in review_cycle.CLOSED_STATES:
                    closed = review_cycle.to_ts(old.get("closed_at"))
                    if closed is None or now - closed < review_cycle.HISTORY_DAYS * 86400:
                        records[key] = old
                    continue
                repo, number = old.get("repo"), old.get("number")
                if repo in unlisted or not repo or not number:
                    records[key] = old
                    continue
                total_calls += 1
                data = _github_api_get(f"https://api.github.com/repos/{repo}/pulls/{number}",
                                       _GITHUB_TOKEN)
                if not isinstance(data, dict) or data.get("state") != "closed":
                    records[key] = old
                    continue
                closed_at = data.get("merged_at") or data.get("closed_at") or review_cycle.to_iso(now)
                final = "merged" if data.get("merged_at") else "closed"
                history = [h for h in (old.get("history") or []) if isinstance(h, dict)]
                history.append({"state": final, "since": closed_at})
                records[key] = {**old, "state": final, "since": closed_at,
                                "closed_at": closed_at, "waiting_on": [], "reason": "",
                                "history": history}

            # Oldest wait first, at most _REVIEW_NUDGE_BURST per pass across all
            # projects. Stamp only when a message actually went out: with nudges
            # off (or no webhook) the record stays un-nudged, so the first pass
            # after flipping them on fires immediately. Anything left over is
            # still over SLA and un-stamped, so the next pass picks it up.
            due.sort(key=lambda r: r.get("since") or "")
            for rec in due:
                if budget <= 0:
                    break
                if _review_nudge(rec, sla, now):
                    rec["last_nudge_ts"] = review_cycle.to_iso(now)
                    nudged += 1
                    budget -= 1

            path = _review_cycle_file(project_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, json.dumps(
                {"updated": review_cycle.to_iso(now), "prs": records}, indent=2))
        logger.info("Review cycle pass: %d PR(s), %d GitHub API call(s), %d nudge(s)",
                    total_prs, total_calls, nudged)
        return {"status": "ok", "prs": total_prs, "api_calls": total_calls, "nudges": nudged}
    finally:
        _review_cycle_lock.release()


def _start_review_cycle_loop() -> None:
    """Background thread that polls GitHub review activity.

    Same shape as _start_git_sync_loop: daemon thread, interval from env, first
    pass inside the thread so a slow GitHub never delays the bind."""
    if not _GITHUB_TOKEN:
        logger.info("No GitHub token configured — review-cycle polling disabled")
        return
    interval = int(os.environ.get("QF_REVIEW_POLL_INTERVAL", "600"))
    logger.info("Starting review-cycle loop (interval=%ds)", interval)

    def loop():
        while not _shutdown_event.is_set():
            try:
                _review_cycle_pass()
                _maybe_send_review_digest()
            except Exception as e:
                logger.warning("Review cycle pass failed: %s", e)
            if _shutdown_event.wait(interval):
                break

    threading.Thread(target=loop, daemon=True).start()


@app.post("/api/review-cycle/refresh")
def trigger_review_cycle(request: Request, x_api_key: str = Header(default="")):
    """Force one review-cycle pass. Write-gated exactly like /api/sync: it
    spends GitHub quota and writes to disk on the server's behalf."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key)
    return _review_cycle_pass()


# --- Weekly digest ----------------------------------------------------------
# One Slack message per polled project on Monday morning (UTC): the over-SLA
# headline with the change since last week, the medians, completed cycles and
# the oldest waits. Answers "how are reviews going" without opening the
# dashboard. Snapshot of the numbers it reported lives next to the poller's
# JSON so the next digest can show the delta.

_REVIEW_DIGEST_HOUR_UTC = 6  # first pass on Monday at/after 06:00 UTC sends it
_REVIEW_DIGEST_OLDEST = 5


def _review_digest_file() -> Path:
    return OUTPUTS / _REVIEW_CYCLE_DIR_NAME / "_digest.json"


def _review_digest_text(project_id: str, previous: dict | None) -> tuple[str, dict]:
    """(Slack text, snapshot to persist) for one project."""
    import review_cycle
    data = get_metrics_review_cycle(project_id)
    s = data.get("summary") or {}
    med = s.get("median_hours") or {}
    over, n = int(s.get("over_sla") or 0), int(s.get("n") or 0)
    snap = {"over_sla": over, "n": n, "median_hours": med, "completed": s.get("completed") or 0}
    delta = ""
    if previous and isinstance(previous.get("over_sla"), int):
        diff = over - previous["over_sla"]
        delta = f" ({'+' if diff > 0 else ''}{diff} vs last week)" if diff else " (no change vs last week)"

    def hrs(v):
        return f"{v:.0f}h" if isinstance(v, (int, float)) else "—"

    lines = [f"*Review cycle — weekly digest* ({project_id})",
             f"Over SLA: *{over}* of {n} open PRs{delta}"]
    if s.get("unavailable_reason"):
        lines.append(f"Medians: {s['unavailable_reason']}")
    else:
        lines.append(f"Median wait — reviewer {hrs(med.get('waiting_reviewer'))} · "
                     f"author {hrs(med.get('waiting_author'))} · ack {hrs(med.get('waiting_ack'))}")
    lines.append(f"Completed cycles in the last {review_cycle.HISTORY_DAYS} days: {snap['completed']}")
    oldest = sorted((p for p in data.get("prs") or [] if p.get("over_sla")),
                    key=lambda p: -(p.get("age_hours") or 0))[:_REVIEW_DIGEST_OLDEST]
    if oldest:
        lines.append("Oldest waits:")
        for p in oldest:
            label = f"{str(p.get('repo') or '').split('/')[-1]}#{p.get('number')}"
            side = _REVIEW_SIDE.get(p.get("state"), p.get("state") or "")
            lines.append(f"• <{p.get('url')}|{label}> waiting on {side} for "
                         f"{p.get('age_hours') or 0:.0f}h — {p.get('title') or ''}")
    return "\n".join(lines), snap


def _send_review_digest(force: bool = False) -> dict:
    """Send the digest for every polled project. Without `force`, sends only on
    Monday at/after _REVIEW_DIGEST_HOUR_UTC, once per ISO week per project."""
    if os.environ.get("QF_REVIEW_DIGEST", "on").strip().lower() in ("off", "0", "false", "no"):
        return {"status": "disabled", "reason": "QF_REVIEW_DIGEST=off"}
    if not _SLACK_WEBHOOK:
        return {"status": "disabled", "reason": "no Slack webhook configured"}
    if not _GITHUB_TOKEN:
        return {"status": "disabled", "reason": "no GitHub token configured"}
    now = datetime.now(timezone.utc)
    week = f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}"
    if not force and (now.weekday() != 0 or now.hour < _REVIEW_DIGEST_HOUR_UTC):
        return {"status": "skipped", "reason": "not Monday morning"}
    path = _review_digest_file()
    try:
        state = json.loads(path.read_text())
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    sent = []
    for project_id in _review_cycle_projects():
        if not _load_review_sla(project_id).get("enabled", True):
            continue
        prev = state.get(project_id) if isinstance(state.get(project_id), dict) else None
        if not force and prev and prev.get("week") == week:
            continue
        text, snap = _review_digest_text(project_id, prev)
        _slack_notify(text)
        state[project_id] = {"week": week, "sent": now.isoformat(), **snap}
        sent.append(project_id)
    if sent:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, json.dumps(state, indent=2))
    return {"status": "ok", "sent": sent, "week": week}


def _maybe_send_review_digest() -> None:
    try:
        _send_review_digest()
    except Exception as e:
        logger.warning("Review digest failed: %s", e)


@app.post("/api/review-cycle/digest")
def trigger_review_digest(request: Request, x_api_key: str = Header(default="")):
    """Send the weekly digest now, whatever the day. Write-gated: it posts to
    Slack on the server's behalf."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key)
    return _send_review_digest(force=True)


@app.get("/api/metrics/review-cycle")
def get_metrics_review_cycle(project: str = ""):
    """Where open PRs are stuck, per state, with time-in-state medians.

    Reads only the JSON the poller persisted — never hits GitHub inline, so a
    dashboard load costs nothing against the API quota."""
    import review_cycle
    if not _GITHUB_TOKEN:
        return {"available": False, "reason": "no GitHub token configured"}

    def _compute():
        scope = _review_cycle_projects() if project in ("", "all", "_all") else [project]
        now = time.time()
        records: list[dict] = []
        updated = None
        for pid in scope:
            data = _read_review_cycle(pid)
            if data.get("updated") and (updated is None or data["updated"] > updated):
                updated = data["updated"]
            records.extend(r for r in (data.get("prs") or {}).values() if isinstance(r, dict))
        # One project -> its own SLA. Several -> the shared _defaults.yaml SLA;
        # comparing a merged list against one project's thresholds would be worse.
        sla = _load_review_sla(scope[0]) if len(scope) == 1 else _load_review_sla("")
        prs = []
        for rec in records:
            if rec.get("state") in review_cycle.CLOSED_STATES:
                continue  # completed cycles feed the medians, not the open list
            prs.append({
                "url": rec.get("url"), "title": rec.get("title"), "repo": rec.get("repo"),
                "number": rec.get("number"), "author": rec.get("author"),
                "state": rec.get("state"), "since": rec.get("since"),
                "age_hours": (lambda h: round(h, 1) if h is not None else None)(
                    review_cycle.age_hours(rec.get("since"), now)),
                "over_sla": review_cycle.is_over_sla(rec.get("state"), rec.get("since"), now, sla),
                "waiting_on": rec.get("waiting_on") or [],
                "reason": rec.get("reason") or "",
            })
        prs.sort(key=lambda p: p.get("since") or "")
        return {"available": True, "project": project or "_all", "updated": updated,
                "summary": review_cycle.summarize(records, now, sla), "prs": prs}

    return _cached(f"review-cycle:{project}", _compute)


_INSIGHT_SEVERITY_ORDER = {"critical": 0, "warn": 1, "info": 2}
_STALE_RUN_DAYS = 5  # matches ui/index.html's _isStaleAge amber threshold


@app.get("/api/insights")
def get_insights(project: str = "", member: str = "", team: str = ""):
    """Actionable flags: bottleneck phases, cost anomalies, phases past their
    family's P90 duration, slow human reviews (>24h), failed phases, and runs
    stuck in_progress with no update in 5+ days. Sorted critical first; an
    empty array is a fine answer — it means the data has nothing to flag, not
    that this endpoint is broken."""
    import qf_metrics
    global _metrics_cache
    cache_key = f"insights:{project}:{member}:{team}"
    now = time.time()
    cached = _metrics_cache.get(cache_key)
    if cached and now - cached[0] < _METRICS_CACHE_TTL:
        return cached[1]

    # ?member= / ?team= narrow what is flagged to those tickets; the medians
    # and P90s a run is compared against stay the whole project's.
    everyone = _engineering_states(project)
    mine = {s["ticket_id"] for s in _engineering_states(project, member, team)} if member or team else None
    states = [s for s in everyone if mine is None or s["ticket_id"] in mine]
    approvals_by_ticket = {s["ticket_id"]: _read_approvals(s["ticket_id"]) for s in states}
    insights = []

    bn = qf_metrics.bottlenecks(states, _phase_timestamps)
    for finding in bn.get("findings", []):
        label = _PHASE_DISPLAY.get(finding["family"], finding["family"])
        insights.append({
            "type": "bottleneck", "severity": "warn",
            "title": f"{label} is {round(finding['share'] * 100)}% of average cycle time",
            "detail": f"Averages {finding['mean_seconds'] / 3600:.1f}h per run"
                      + ("; " + "; ".join(finding["contributors"]) if finding["contributors"] else ""),
            "phase": finding["family"],
            "recommended_action": (finding["contributors"][0] if finding["contributors"]
                                   else "Investigate this phase's typical run — no single driver stands out yet"),
        })

    for a in qf_metrics.cost_anomalies(everyone):
        if mine is not None and a["jira_id"] not in mine:
            continue
        detail = f"${a['cost_usd']} vs ${a['median_usd']} median ({a['ratio']}x)"
        if "retry_count" in a:
            detail += f"; {a['retry_count']} rerun(s) recorded on this phase"
        insights.append({
            "type": "cost_anomaly", "severity": "warn",
            "title": f"{a['jira_id']} {_PHASE_DISPLAY.get(a['phase'], a['phase'])} cost {a['ratio']}x the median",
            "detail": detail, "jira_id": a["jira_id"], "phase": a["phase"],
            "recommended_action": "Check the run's output for why it needed more turns/tokens than usual.",
        })

    for f in qf_metrics.slow_phases(everyone, _phase_timestamps):
        if mine is not None and f["jira_id"] not in mine:
            continue
        insights.append({
            "type": "slow_phase", "severity": "warn",
            "title": f"{f['jira_id']} {_PHASE_DISPLAY.get(f['family'], f['family'])} ran "
                     f"{f['seconds'] / 3600:.1f}h — above the P90 of {f['p90_seconds'] / 3600:.1f}h",
            "detail": f"{f['ratio']}x the P90 across {f['n']} measured runs of this phase",
            "jira_id": f["jira_id"], "phase": f["family"],
            "recommended_action": "Check what this run spent its time on — turns, retries, or a stuck step.",
        })

    for s in states:
        ticket = s["ticket_id"]
        phases = s.get("phases") or {}
        for gate, entry in (approvals_by_ticket.get(ticket) or {}).items():
            if not isinstance(entry, dict) or not qf_metrics.default_is_human(entry):
                continue
            gate_ts = qf_metrics.to_ts(entry.get("timestamp"))
            review_ts = qf_metrics.to_ts(qf_metrics.review_completion_ts(phases, gate, _phase_timestamps))
            if gate_ts is None or review_ts is None or gate_ts < review_ts:
                continue
            hours = (gate_ts - review_ts) / 3600
            if hours > 24:
                insights.append({
                    "type": "review_delay", "severity": "warn",
                    "title": f"{ticket} {_PHASE_DISPLAY.get(gate, gate)} approval took {hours:.0f}h",
                    "detail": f"{entry.get('reviewer') or 'a reviewer'} approved {hours:.1f}h after the review finished",
                    "jira_id": ticket, "phase": gate,
                    "recommended_action": "Check whether this gate is a bottleneck in the approval queue.",
                })

        for name, phase in phases.items():
            if isinstance(phase, dict) and phase.get("status") == "failed":
                insights.append({
                    "type": "failed_run", "severity": "critical",
                    "title": f"{ticket} {_PHASE_DISPLAY.get(name, name)} failed",
                    "detail": (phase.get("error") or "no error message recorded")[:300],
                    "jira_id": ticket, "phase": name,
                    "recommended_action": "Investigate the error and re-run the phase.",
                })

        any_in_progress = any(isinstance(p, dict) and p.get("status") == "in_progress" for p in phases.values())
        updated_ts = qf_metrics.to_ts(s.get("updated"))
        if any_in_progress and updated_ts is not None:
            age_days = (now - updated_ts) / 86400
            if age_days > _STALE_RUN_DAYS:
                insights.append({
                    "type": "stale_run", "severity": "warn",
                    "title": f"{ticket} has been in progress for {age_days:.0f} days",
                    "detail": f"No state update recorded in over {_STALE_RUN_DAYS} days — the run may be stuck.",
                    "jira_id": ticket,
                    "recommended_action": "Check the task status, or re-trigger the phase.",
                })


    insights.sort(key=lambda i: _INSIGHT_SEVERITY_ORDER.get(i["severity"], 3))
    result = {"project": project or "_all", "insights": insights}
    _metrics_cache[cache_key] = (now, result)
    return result


_USAGE_LOG = OUTPUTS / "_usage" / "dashboard_usage.jsonl"
_USAGE_LOG_MAX_BYTES = 5 * 1024 * 1024
_BEACON_MAX_PER_WINDOW = 600  # accepted rows/minute across ALL clients
_beacon_hits: list[float] = []  # guarded by _rate_limits_lock


def _beacon_budget_ok() -> bool:
    """Global (not per-key) sliding window for the one unauthenticated writer.

    The per-key limiter caps a single client; nothing capped the total, so a
    spread of clients could grow _USAGE_LOG without bound.
    """
    global _beacon_hits
    now = time.time()
    with _rate_limits_lock:
        _beacon_hits = [t for t in _beacon_hits if now - t < _RATE_LIMIT_WINDOW]
        if len(_beacon_hits) >= _BEACON_MAX_PER_WINDOW:
            return False
        _beacon_hits.append(now)
        return True


@app.post("/api/beacon")
async def post_beacon(request: Request):
    """Record one dashboard view hit, for /api/metrics/usage to aggregate
    later (panel-pruning data — see the usage endpoint below).
    navigator.sendBeacon can't attach a custom header, so — unlike every
    other write endpoint in this file — this one skips
    _check_api_key_or_origin; it only ever appends a view name + today's
    date, plain-append, nothing sensitive."""
    _check_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    view = str((body or {}).get("view") or "").strip()[:64]
    if not view or not _beacon_budget_ok():
        return {"status": "ignored"}  # fire-and-forget: a 429 would buy the caller nothing
    _USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    row = {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "view": view}
    # Who viewed, for adoption: the SSO user, else the display name the
    # viewer set in Settings. A claimed name only counts heads; it never
    # attributes an action (that stays _actor_identity's job).
    user = _session_user(request)
    who = (user.get("email") or user.get("name")) if user else str((body or {}).get("who") or "").strip()[:64]
    if who:
        row["who"] = who
    try:
        if _USAGE_LOG.exists() and _USAGE_LOG.stat().st_size > _USAGE_LOG_MAX_BYTES:
            os.replace(_USAGE_LOG, _USAGE_LOG.with_name(_USAGE_LOG.name + ".1"))
        with open(_USAGE_LOG, "a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        logger.exception("beacon append failed")
    return {"status": "ok"}


@app.get("/api/metrics/usage")
def get_metrics_usage():
    """Per-view hit counts aggregated from the beacon log at read time
    (upsert-by-rewrite would work too; plain append is simpler and the log
    stays small — one line per page view)."""
    views: dict[str, dict] = {}
    viewers: dict[str, dict] = {}
    anonymous = 0
    if _USAGE_LOG.exists():
        try:
            lines = _USAGE_LOG.read_text().splitlines()
        except Exception:
            lines = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            view = row.get("view") if isinstance(row, dict) else None
            if not view:
                continue
            entry = views.setdefault(view, {"hits": 0, "days": set()})
            entry["hits"] += 1
            if row.get("date"):
                entry["days"].add(row["date"])
            who = row.get("who")
            if not who:
                anonymous += 1
                continue
            person = viewers.setdefault(who, {"hits": 0, "days": set()})
            person["hits"] += 1
            if row.get("date"):
                person["days"].add(row["date"])
    return {
        "views": {v: {"hits": e["hits"], "active_days": len(e["days"])} for v, e in views.items()},
        "viewers": {w: {"hits": e["hits"], "active_days": len(e["days"]),
                        "last_seen": max(e["days"]) if e["days"] else None}
                    for w, e in viewers.items()},
        "anonymous_hits": anonymous,
    }


@app.get("/api/metrics/{project_id}")
def get_metrics(project_id: str, member: str = "", team: str = ""):
    """Aggregated pipeline metrics for a project (or _all for cross-project).
    ?member= -> only the tickets that member ran a phase of; ?team= -> only
    that team's tickets (_in_scope)."""
    global _metrics_cache
    now = time.time()
    cache_key = f"{project_id}|member:{member}|team:{team}" if member or team else project_id
    cached = _metrics_cache.get(cache_key)
    if cached and now - cached[0] < _METRICS_CACHE_TTL:
        return cached[1]

    all_ids = list(_scan_jira_ids())
    is_all = project_id == "_all"

    # Filter by project
    project_pipelines: dict[str, list[dict]] = {}
    for jira_id in all_ids:
        state_path = _state_dir(jira_id) / "pipeline_state.yaml"
        if state_path.exists():
            state = _read_state(state_path)
        else:
            state = _infer_state(jira_id)
        # Partition on the state file's own project id, like /api/pipelines does.
        # The Jira prefix is only a fallback: _infer_project degrades to
        # prefix.lower() when a route is missing (stale or torn routing.yaml), which
        # would file the ticket under a phantom project and zero out the real one.
        pid = (state or {}).get("project_id") or (state or {}).get("project") or _infer_project(jira_id)
        if not is_all and pid != project_id:
            continue
        if not _in_scope(jira_id, state, member, team):
            continue
        if state:
            project_pipelines.setdefault(pid or "unknown", []).append(state)

    if is_all:
        # Cross-project comparison
        projects_summary = []
        for pid, states in sorted(project_pipelines.items()):
            total = len(states)
            completed = sum(1 for s in states if all(
                (s.get("phases", {}).get(p, {}).get("status") or "pending") in ("completed", "skipped")
                for p in ("stp", "std", "codegen")
            ))
            failed = sum(1 for s in states if any(
                (s.get("phases", {}).get(p, {}).get("status")) == "failed"
                for p in ("stp", "std", "codegen")
            ))
            projects_summary.append({
                "project_id": pid,
                "total": total,
                "completed": completed,
                "failed": failed,
                "completion_pct": round(completed / total * 100) if total else 0,
            })
        result = {"projects": projects_summary}
        _metrics_cache[cache_key] = (now, result)
        return result

    # Single-project metrics
    states = []
    for group in project_pipelines.values():
        states.extend(group)

    phase_names = ["stp", "std", "codegen"]
    phase_completion: dict[str, dict] = {}
    verdict_distribution: dict[str, dict] = {}
    timeline_buckets: dict[str, dict] = {}
    total = len(states)
    completed = 0
    failed = 0
    in_progress = 0

    for phase in phase_names:
        phase_completion[phase] = {"completed": 0, "total": 0}
        verdict_distribution[phase] = {}

    for state in states:
        phases = state.get("phases", {})
        all_done = True
        any_failed = False
        any_active = False
        for phase in phase_names:
            ph = phases.get(phase, {})
            status = ph.get("status", "pending")
            phase_completion[phase]["total"] += 1
            if status == "completed":
                phase_completion[phase]["completed"] += 1
            elif status == "failed":
                any_failed = True
            elif status in ("in_progress", "awaiting_approval"):
                any_active = True
            if status != "completed" and status != "skipped":
                all_done = False
            verdict = ph.get("verdict")
            if verdict:
                verdict_distribution[phase][verdict] = verdict_distribution[phase].get(verdict, 0) + 1
        if all_done and phases:
            completed += 1
        if any_failed:
            failed += 1
        if any_active:
            in_progress += 1

        # Timeline from timestamps
        ts = state.get("created") or state.get("updated") or ""
        day = ts[:10] if len(ts) >= 10 else ""
        if day:
            bucket = timeline_buckets.setdefault(day, {"date": day, "created": 0, "completed": 0})
            bucket["created"] += 1
            if all_done:
                bucket["completed"] += 1

    timeline = sorted(timeline_buckets.values(), key=lambda b: b["date"])

    result = {
        "totals": {
            "pipelines": total,
            "completed": completed,
            "failed": failed,
            "in_progress": in_progress,
            "completion_pct": round(completed / total * 100) if total else 0,
            # measured: a direct count of pipeline_state.yaml phase statuses,
            # not a weighted formula.
            "basis": "measured",
        },
        "phase_completion": phase_completion,
        "verdict_distribution": verdict_distribution,
        "timeline": timeline,
        "value": _compute_value_metrics(project_id, states),
    }
    if not member and not team:  # the daily trend history is the whole project's
        _append_trend_snapshot(project_id, result["value"], total, completed)
    _metrics_cache[cache_key] = (now, result)
    return result


# ---------------------------------------------------------------------------
# API: Org roll-up (manager view across self-hosted team instances)
# ---------------------------------------------------------------------------
#
# Each team runs its own dashboard against its own cluster's config + outputs.
# A manager instance lists those team instances as "peers" and polls their
# /api/rollup?local=true, so no shared datastore is needed — the team APIs
# that already exist are the source of truth. Standalone (no peers) is the
# default: /api/rollup then just returns this instance's own projects.

def _get_peers() -> list[dict]:
    """Peer team instances to roll up. Empty => standalone (team) mode.

    Source (first that exists wins):
      1. config/peers.yaml  ->  {peers: [{label, url, token?}]}  (or a bare list)
      2. env QF_PEERS       ->  "team-a=https://team-a.example,team-b=https://team-b.example"
    """
    path = Path(os.environ["QF_PEERS_FILE"]) if os.environ.get("QF_PEERS_FILE") else CONFIG / "peers.yaml"
    if path.is_file():
        try:
            data = yaml.safe_load(path.read_text()) or {}
            peers = data.get("peers", []) if isinstance(data, dict) else data
            return [p for p in peers if p.get("url")]
        except Exception:
            return []
    peers = []
    for chunk in os.environ.get("QF_PEERS", "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        label, _, url = chunk.partition("=")
        url = url or label
        peers.append({"label": label.strip(), "url": url.strip()})
    return peers


def _local_rollup(member: str = "", team: str = "") -> dict:
    """This instance's per-project summary + value metrics, for one cluster.
    ?member= / ?team= -> only those tickets (get_metrics)."""
    cluster = os.environ.get("QF_CLUSTER_LABEL", "") or "local"
    projects = []
    for p in get_metrics("_all", member, team).get("projects", []):
        pid = p["project_id"]
        proj_yaml = CONFIG / "projects" / pid / "project.yaml"
        display = _read_yaml(proj_yaml).get("display_name", pid.upper()) if proj_yaml.exists() else pid.upper()
        projects.append({**p, "display_name": display, "cluster": cluster, "url": "",
                         "value": get_metrics(pid, member, team).get("value", {})})
    return {"cluster": cluster, "projects": projects}


def _fetch_peer_rollup(peer: dict) -> dict:
    """Fetch a peer's own (local) rollup. Never asks the peer to expand further."""
    base = peer["url"].rstrip("/")
    req = urllib.request.Request(f"{base}/api/rollup?local=true")
    token = peer.get("token") or ""
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=8) as resp:  # ponytail: 8s/peer, make async if fleet grows
        data = json.loads(resp.read().decode())
    # stamp the configured label so the manager view is consistent even if the peer defaults to "local"
    data["cluster"] = peer.get("label") or data.get("cluster") or base
    for pr in data.get("projects", []):
        pr["cluster"] = data["cluster"]
        pr["url"] = base  # so the frontend can link back to the team dashboard that owns this project
    return data


@app.get("/api/rollup")
def rollup(local: bool = False, member: str = "", team: str = ""):
    """Org roll-up. On a team instance (or ?local=true) returns just this
    cluster; on a manager instance (peers configured) merges all peers.
    ?member= is this cluster only: a member's runs are recorded where they ran."""
    mine = _local_rollup(member, team)
    if local or member or team:
        return mine
    peers = _get_peers()
    clusters = [mine]
    if peers:
        # ponytail: peers are independent HTTP calls (8s timeout each) — fan out
        # instead of N sequential round-trips. Errors stay isolated per peer.
        def _fetch(peer):
            try:
                return _fetch_peer_rollup(peer)
            except Exception as e:
                label = peer.get("label") or peer.get("url") or "unknown"
                _peer_rollup_failures[label] += 1
                return {"cluster": peer.get("label") or peer.get("url"),
                        "error": str(e), "projects": []}

        # One wave, not ceil(N/8): these threads only wait on sockets, so a
        # pool narrower than the peer list just serialises 8s timeouts. The 32
        # ceiling is only there so a misconfigured peers.yaml can't spawn
        # hundreds of threads.
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(peers), 32)) as pool:
            peer_results = list(pool.map(_fetch, peers))
        clusters.extend(sorted(peer_results, key=lambda c: c.get("cluster") or ""))
    return {"clusters": clusters,
            "projects": [pr for c in clusters for pr in c.get("projects", [])]}


# ---------------------------------------------------------------------------
# API: Artifacts
# ---------------------------------------------------------------------------

@app.get("/api/artifacts/{jira_id}")
def list_artifacts(jira_id: str):
    """List all artifacts for a Jira ID."""
    return _list_artifacts(jira_id)


def _list_artifacts(jira_id: str) -> list[dict]:
    """Scan outputs for artifacts belonging to a Jira ID."""
    artifacts = []
    # Canonical JIRA-ID-first layout: outputs/{jira_id}/{stp,reviews,std}/...
    artifact_map = [
        ("stp", f"{jira_id}/stp/{jira_id}_test_plan.md", "STP"),
        ("stp_review", f"{jira_id}/reviews/{jira_id}_stp_review.md", "STP Review"),
        ("regression_analysis", f"{jira_id}/stp/{jira_id}_regression_analysis.yaml", "Regression Analysis"),
        ("scenario_tiers", f"{jira_id}/stp/{jira_id}_scenario_tiers.yaml", "Scenario Tiers (and why)"),
        ("std", f"{jira_id}/std/{jira_id}_test_description.yaml", "STD"),
        ("std_review", f"{jira_id}/reviews/{jira_id}_std_review.md", "STD Review"),
        ("stp_refinement_log", f"{jira_id}/reviews/{jira_id}_stp_refinement_log.md", "STP Refinement Log"),
        ("stp_feedback", f"{jira_id}/reviews/{jira_id}_stp_feedback.md", "STP Reviewer Notes"),
        ("std_refinement_log", f"{jira_id}/reviews/{jira_id}_std_refinement_log.md", "STD Refinement Log"),
        ("std_feedback", f"{jira_id}/reviews/{jira_id}_std_feedback.md", "STD Reviewer Notes"),
    ]
    for artifact_type, rel_path, label in artifact_map:
        full = OUTPUTS / rel_path
        if full.exists():
            artifacts.append({
                "type": artifact_type,
                "label": label,
                "path": f"outputs/{rel_path}",
                "modified": _file_modified(full),
                "size": full.stat().st_size,
            })
    # STD stubs (human-review form) live under outputs/{jira_id}/std/{lang}-tests/.
    # These are the deliverable reviewers read; the YAML above feeds codegen.
    for lang, glob, kind in (("go", "*.go", "go_stub"), ("python", "*.py", "python_stub")):
        stubs_dir = OUTPUTS / jira_id / "std" / f"{lang}-tests"
        if stubs_dir.is_dir():
            for f in sorted(stubs_dir.glob(glob)):
                artifacts.append({
                    "type": kind,
                    "label": f"STD Stubs ({lang.capitalize()}): {f.name}",
                    "path": str(f.relative_to(OUTPUTS)),
                    "modified": _file_modified(f),
                    "size": f.stat().st_size,
                })
    # Generated test files live under outputs/{jira_id}/{language}-tests/
    for lang, glob, kind in (("go", "*_test.go", "go_test"), ("python", "*.py", "python_test")):
        tests_dir = OUTPUTS / jira_id / f"{lang}-tests"
        if tests_dir.is_dir():
            for f in sorted(tests_dir.glob(glob)):
                artifacts.append({
                    "type": kind,
                    "label": f"{lang.capitalize()}: {f.name}",
                    "path": str(f.relative_to(OUTPUTS)),
                    "modified": _file_modified(f),
                    "size": f.stat().st_size,
                })
    return artifacts


def _scenario_tiers(jira_id: str) -> dict[str, dict]:
    """{"TS-01": its entry} from the ticket's scenario tiers file; {} without one."""
    rows = _read_yaml(_artifact_path(jira_id, "scenario_tiers")).get("scenarios")
    return {str(r.get("id")): r for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}


def _scenario_tiers_md(jira_id: str) -> str | None:
    """The tiers file as a table a reviewer reads, each scenario in the STP's
    own words. None when the file has no entries (the raw YAML is shown)."""
    rows = _scenario_tiers(jira_id)
    if not rows:
        return None
    stp = _artifact_path(jira_id, "stp")
    titles = _parse_stp_requirements(stp.read_text(errors="replace"), jira_id)[1] if stp.exists() else {}

    def cell(v):
        return " ".join(str(v or "").replace("|", "\\|").split())
    out = ["| Scenario | Tier | Why | Kept for the STD |", "|---|---|---|---|"]
    for sid, r in rows.items():
        notes = r.get("std_notes")
        notes = notes if isinstance(notes, list) else [notes] if notes else []
        out.append(f"| **{cell(sid)}** {cell(titles.get(sid, {}).get('title'))} | {cell(r.get('tier') or r.get('test_type'))} "
                   f"| {cell(r.get('why'))} | {cell('; '.join(str(n) for n in notes))} |")
    return "\n".join(out)


@app.get("/api/artifacts/{jira_id}/{artifact_type}")
def get_artifact(jira_id: str, artifact_type: str):
    """Read and return a specific artifact with rendered HTML for markdown."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    # Canonical-first with legacy fallback (same resolver the metrics use), so
    # the viewer opens pilot-era type-first artifacts too, not just canonical.
    path = _artifact_path(jira_id, artifact_type) if artifact_type in _ARTIFACT_KINDS else None

    # Support viewing individual Go/Python test files by path
    if not path or not path.exists():
        # Check if it's a go_test or python_test with a filename suffix
        # e.g., go_test:nad_live_update_test.go
        if ":" in artifact_type:
            kind, filename = artifact_type.split(":", 1)
            # Prevent path traversal — filename must be a bare name
            if "/" in filename or "\\" in filename or ".." in filename:
                raise HTTPException(400, f"Invalid filename: {filename}")
            if kind in ("go_test", "python_test"):
                # DATA-01-F9: canonical-only here meant legacy- and std-nested
                # test files 404'd in the viewer while the metrics counted them.
                # First candidate that actually holds the file, not just the dir.
                lang = kind.split("_", 1)[0]
                path = next((d / filename for d in _test_dirs(jira_id, lang)
                             if (d / filename).is_file()), None)
            elif kind == "go_stub":
                path = OUTPUTS / jira_id / "std" / "go-tests" / filename
            elif kind == "python_stub":
                path = OUTPUTS / jira_id / "std" / "python-tests" / filename

    if not path or not path.exists():
        raise HTTPException(404, f"Artifact '{artifact_type}' not found for {jira_id}")

    # Final safety check: resolved path must be within OUTPUTS
    try:
        path.resolve().relative_to(OUTPUTS.resolve())
    except ValueError:
        raise HTTPException(400, "Path escapes outputs directory")

    data = path.read_bytes()
    raw = data.decode()
    md = raw if path.suffix == ".md" else _scenario_tiers_md(jira_id) if artifact_type == "scenario_tiers" else None
    fmt_map = {".md": "markdown", ".yaml": "yaml", ".yml": "yaml", ".go": "go", ".py": "python"}
    return {
        "type": artifact_type,
        "path": str(path.relative_to(OUTPUTS)),
        "raw": raw,
        # ponytail: bleach.clean(strip=True) is the sanitizer here — the
        # allowlist above is the trust boundary between Jira-derived markdown
        # and the innerHTML sink in the browser. Do not widen it casually.
        "html": _md_to_html(md) if md else None,
        "format": fmt_map.get(path.suffix, "text"),
        # Edit's base_sha, and whether "What changed" has anything to diff against.
        "sha": hashlib.sha256(data).hexdigest()[:16],
        "has_previous": _latest_previous(path) is not None,
    }


_MAX_EDIT_CONTENT_BYTES = 512 * 1024
# JSON escaping can inflate the content several-fold; the content cap is the
# real limit, this only stops an absurd body before it is read.
_MAX_EDIT_BODY_BYTES = 4 * 1024 * 1024


def _save_document(jira_id: str, kind: str, path: Path, content: str, actor: str, claimed_name: str) -> None:
    """Replace the STP or STD with a person's text: snapshot the old one, record
    who, mark the review stale and drop the gate decision. The caller holds
    _ticket_maintenance and has run _refuse_if_downstream_built."""
    now = datetime.now(timezone.utc)
    _snapshot_to_previous(path, now.strftime("%Y%m%d%H%M%S"))
    _atomic_write_text(path, content)

    def _mark_edited(state):
        if not state:
            state = {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
        if not isinstance(state.get("phases"), dict):
            state["phases"] = {}
        doc = state["phases"].get(kind)
        if not isinstance(doc, dict):
            doc = state["phases"][kind] = {"status": "completed"}
        ts = now.isoformat()
        doc["edited_ts"] = ts
        doc["edited_by"] = actor
        entry = {"ts": ts, "by": actor}
        if claimed_name and claimed_name != actor:
            doc["edited_name"] = entry["claimed_name"] = claimed_name  # display only — not identity
        else:
            doc.pop("edited_name", None)
        history = doc.get("edit_history") if isinstance(doc.get("edit_history"), list) else []
        doc["edit_history"] = (history + [entry])[-_HISTORY_CAP:]
        # The review describes the text before this edit — counts included.
        doc["review_stale"] = True
        doc.pop("findings", None)
        state["updated"] = ts
        return state

    _atomic_yaml_update(_state_dir(jira_id) / "pipeline_state.yaml", _mark_edited)
    _drop_gate_decision(jira_id, kind)
    _invalidate_state_caches()  # the snapshot copy bypasses _atomic_write_text


@app.put("/api/artifacts/{jira_id}/{phase}")
async def edit_artifact(jira_id: str, phase: str, request: Request, x_api_key: str = Header(default="")):
    """Save a human edit of the STP or STD (the path segment is the document's
    phase, stp|std). Optimistic lock on base_sha; the pre-edit copy is snapshot
    for "What changed"; the gate decision goes and the review is marked stale."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    kind = phase
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    if kind not in _REFINE_DOWNSTREAM:
        raise HTTPException(400, f"Only the STP and STD can be edited, not {kind!r}")
    _reject_oversize_body(request, _MAX_EDIT_BODY_BYTES)
    raw_body = await request.body()
    if len(raw_body) > _MAX_EDIT_BODY_BYTES:
        raise HTTPException(413, "Request body too large. Maximum 4 MB.")
    try:
        body = json.loads(raw_body)
    except ValueError:
        raise HTTPException(400, "Body must be JSON: {content, base_sha}")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be JSON: {content, base_sha}")
    content, base_sha = body.get("content"), body.get("base_sha")
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(400, "Content must be a non-empty string")
    encoded = content.encode()
    if len(encoded) > _MAX_EDIT_CONTENT_BYTES:
        raise HTTPException(400, "Document is too large (max 512 KB)")
    if not isinstance(base_sha, str) or not base_sha:
        raise HTTPException(400, "base_sha is required — reload the document and re-apply your change")
    if kind == "std":
        try:
            parsed = yaml.safe_load(content)
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f" (line {mark.line + 1})" if mark else ""
            raise HTTPException(400, f"STD YAML does not parse: {getattr(e, 'problem', None) or 'invalid YAML'}{where}")
        if not isinstance(parsed, dict):
            raise HTTPException(400, "STD YAML does not parse: the document must be a mapping")

    path = _artifact_path(jira_id, kind)
    if not path.exists():
        raise HTTPException(404, f"No {kind.upper()} for {jira_id}")
    # Same rule as runs/approvals: identity comes from the member's own Jira
    # token (or SSO), resolved server-side. The verified display name wins;
    # without one, the name set in the dashboard is kept as a display-only
    # claim so a shared-API-key dashboard doesn't read "Edited by api-key".
    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, _infer_project(jira_id))
    actor = who["actor"]
    claimed_name = who["actor_name"] or str(body.get("display_name") or "").strip()[:120]

    with _ticket_maintenance(jira_id):
        if _file_sha(path) != base_sha:
            raise HTTPException(409, f"This {kind.upper()} changed since you opened it (a refine, review, "
                                     "or another member's edit) — reload it and re-apply your change.")
        _refuse_if_downstream_built(jira_id, kind)

        _save_document(jira_id, kind, path, content, actor, claimed_name)
        _audit("edit_artifact", actor, jira_id=jira_id, kind=kind, bytes=len(encoded),
               claimed_name=claimed_name or "-")
        return {"status": "saved", "sha": _file_sha(path), "has_previous": True, "review_stale": True}


# ---------------------------------------------------------------------------
# API: Skills & Commands
# ---------------------------------------------------------------------------

@app.get("/api/skills")
def list_skills():
    """List all registered skills with metadata."""
    skills_dir = RESOURCES / "skills"
    skills = []
    categories = {
        "project-resolver": "Config", "pipeline-state": "Config",
        "ticket-validator": "Validation", "ticket-assessor": "Validation",
        "lsp-tracer": "Analysis", "feature-finder": "Analysis",
        "pr-analyzer": "Analysis", "pattern-detector": "Analysis",
        "requirement-mapper": "Mapping", "scenario-builder": "Mapping",
        "tier-classifier": "Mapping",
        "template-engine": "Generation", "std-generator": "Generation",
        "go-test-generator": "Generation", "python-test-generator": "Generation",
        "std-orchestrator": "Generation",
        "go-stub-generator": "Stubs", "python-stub-generator": "Stubs",
        "stp-reviewer": "Review", "std-reviewer": "Review",
        "review-rules-extractor": "Review",
        "jira-parser": "Utility", "link-resolver": "Utility",
        "pii-sanitizer": "Utility", "output-validator": "Utility",
        "table-generator": "Utility", "doc-to-stp": "Utility",
    }
    for skill_dir in sorted(skills_dir.iterdir()):
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue
        fm = _read_md_frontmatter(skill_md)
        name = fm.get("name", skill_dir.name)
        skills.append({
            "name": name,
            "description": fm.get("description", ""),
            "category": categories.get(name, "Other"),
            "path": str(skill_md.relative_to(ROOT)),
        })
    return skills


@app.get("/api/commands")
def list_commands():
    """List all registered commands."""
    cmds_dir = RESOURCES / "commands"
    commands = []
    if cmds_dir.is_dir():
        for cmd_file in sorted(cmds_dir.glob("*.md")):
            fm = _read_md_frontmatter(cmd_file)
            commands.append({
                "name": fm.get("name", cmd_file.stem),
                "description": fm.get("description", ""),
                "path": str(cmd_file.relative_to(ROOT)),
            })
    return commands


def _parse_skill_sections(text: str) -> dict:
    """Parse a SKILL.md or command .md into structured sections.

    Extracts key sections like Purpose, When to Use, Tools Required,
    Input, Output, and Workflow by splitting on ## headings.
    """
    # Strip frontmatter
    body = re.sub(r"^---\s*\n.*?\n---\s*\n?", "", text, count=1, flags=re.DOTALL)

    sections: dict[str, str] = {}
    current_heading = ""
    current_lines: list[str] = []

    for line in body.split("\n"):
        m = re.match(r"^##\s+(.+)", line)
        if m:
            if current_heading:
                sections[current_heading] = "\n".join(current_lines).strip()
            current_heading = m.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_heading:
        sections[current_heading] = "\n".join(current_lines).strip()

    # Extract title from first # heading
    title_match = re.search(r"^#\s+(.+)", body, re.MULTILINE)
    if title_match:
        sections["_title"] = title_match.group(1).strip()

    # Extract inline metadata like **Phase:** and **User-Invocable:**
    for key in ("Phase", "User-Invocable"):
        m = re.search(rf"\*\*{key}:\*\*\s*(.+)", body)
        if m:
            sections["_" + key.lower().replace("-", "_")] = m.group(1).strip()

    return sections


@app.get("/api/skills/{skill_name}")
def get_skill_detail(skill_name: str):
    """Get full detail for a single skill including parsed sections."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", skill_name)
    skill_md = RESOURCES / "skills" / safe / "SKILL.md"
    if not skill_md.exists():
        raise HTTPException(404, f"Skill not found: {skill_name}")

    fm = _read_md_frontmatter(skill_md)
    text = skill_md.read_text()
    sections = _parse_skill_sections(text)

    return {
        "name": fm.get("name", safe),
        "description": fm.get("description", ""),
        "model": fm.get("model", ""),
        "path": str(skill_md.relative_to(ROOT)),
        "phase": sections.get("_phase", ""),
        "user_invocable": sections.get("_user_invocable", ""),
        "purpose": sections.get("Purpose", ""),
        "when_to_use": sections.get("When to Use", sections.get("When To Use", "")),
        "tools": sections.get("Tools Required", sections.get("Tools", "")),
        "input": sections.get("Input", ""),
        "output": sections.get("Output", sections.get("Output Format", "")),
        "sections": {k: v for k, v in sections.items() if not k.startswith("_")},
    }


@app.get("/api/commands/{cmd_name}")
def get_command_detail(cmd_name: str):
    """Get full detail for a single command including parsed sections."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", cmd_name)
    cmd_file = RESOURCES / "commands" / f"{safe}.md"
    if not cmd_file.exists():
        raise HTTPException(404, f"Command not found: {cmd_name}")

    fm = _read_md_frontmatter(cmd_file)
    text = cmd_file.read_text()
    sections = _parse_skill_sections(text)

    return {
        "name": fm.get("name", safe),
        "description": fm.get("description", ""),
        "argument_hint": fm.get("argument-hint", ""),
        "allowed_tools": fm.get("allowed-tools", ""),
        "path": str(cmd_file.relative_to(ROOT)),
        "purpose": sections.get("Purpose", ""),
        "workflow": sections.get("Workflow", ""),
        "input": sections.get("Input", ""),
        "output": sections.get("Output", sections.get("Output Format", "")),
        "sections": {k: v for k, v in sections.items() if not k.startswith("_")},
    }


# ---------------------------------------------------------------------------
# API: Project Config
# ---------------------------------------------------------------------------

@app.get("/api/projects")
def list_projects():
    """List configured projects."""
    projects_dir = CONFIG / "projects"
    routing = _read_yaml(CONFIG / "routing.yaml")
    prefix_map = {}
    for route in (routing.get("routes", []) if routing else []):
        proj = route.get("project", "")
        prefixes = route.get("jira_prefixes", [])
        if proj and prefixes:
            prefix_map[proj] = prefixes
    projects = []
    if projects_dir.is_dir():
        for proj_dir in sorted(projects_dir.iterdir()):
            proj_yaml = proj_dir / "project.yaml"
            if proj_yaml.exists():
                cfg = _read_yaml(proj_yaml)
                prefixes = prefix_map.get(proj_dir.name, [proj_dir.name.upper()])
                projects.append({
                    "id": proj_dir.name,
                    "display_name": cfg.get("display_name", proj_dir.name.upper()),
                    "jira_prefix": prefixes[0] if prefixes else proj_dir.name.upper(),
                    "jira_prefixes": prefixes,
                    "feature_toggles": cfg.get("feature_toggles", {}),
                })
    return projects


@app.get("/api/projects/{project_id}")
def get_project(project_id: str):
    """Get full project configuration."""
    project_id = _safe_path_segment(project_id)
    proj_dir = CONFIG / "projects" / project_id
    if not proj_dir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")

    # Load defaults + project config and merge toggles
    defaults = _read_yaml(CONFIG / "_defaults.yaml")
    default_toggles = defaults.get("feature_toggles", {})
    proj_cfg = _read_yaml(proj_dir / "project.yaml")
    merged_toggles = {**default_toggles, **proj_cfg.get("feature_toggles", {})}

    # Load related config files
    components = _read_yaml(proj_dir / "components.yaml")
    repos = _read_yaml(proj_dir / "repositories.yaml")
    env = _read_yaml(proj_dir / "environment.yaml")
    jira_cfg = _read_yaml(proj_dir / "jira.yaml")

    # Routing info
    routing = _read_yaml(CONFIG / "routing.yaml")
    prefixes = []
    for r in routing.get("routes", []):
        if r.get("project") == project_id:
            prefixes.extend(r.get("jira_prefixes", []))

    # Config files list
    config_files = []
    if proj_dir.is_dir():
        for f in sorted(proj_dir.iterdir()):
            if f.is_file() and f.suffix in (".yaml", ".yml"):
                config_files.append({
                    "name": f.name,
                    "size": f.stat().st_size,
                    "modified": _file_modified(f),
                })

    coverage = _read_yaml(proj_dir / "coverage.yaml") if (proj_dir / "coverage.yaml").exists() else {}
    pr_target = _config_pr_target()
    return {
        "id": project_id,
        "display_name": proj_cfg.get("display_name", project_id.upper()),
        "description": proj_cfg.get("description", ""),
        "jira_prefixes": prefixes,
        # For the settings page's own wording: how many repos coverage set-up
        # would open a PR in (none: the button is not offered), and where a
        # change made on the page goes when it is not written here.
        "coverage_repos": len((coverage or {}).get("repos") or []),
        "config_edits_via": dict(zip(("repo", "branch"), pr_target[:2])) if pr_target else None,
        "feature_toggles": merged_toggles,
        "versioning": proj_cfg.get("versioning", {}),
        "scope_boundaries": proj_cfg.get("scope_boundaries", {}),
        "repositories": {
            "primary": repos.get("primary_repo", {}),
            "tier2": repos.get("tier2_repo", {}),
            "additional": repos.get("additional_repos", []),
        },
        "repos": _repo_rows(repos),
        "components": list(components.get("component_package_map", {}).keys()),
        "environment": env,
        "jira": {
            "project_key": jira_cfg.get("project_key", ""),
            "custom_fields": list(jira_cfg.get("custom_fields", {}).keys()),
        },
        "config_files": config_files,
        "stp_document": proj_cfg.get("stp_document", {}),
    }


# The one toggle that is legitimately a string rather than a bool.
_TOGGLE_ENUMS = {"test_strategy": ("auto", "tier")}


def _validate_toggles(toggles) -> dict:
    """Reject unknown toggle names and wrong-typed values (W8-B1).

    Names come from config/_defaults.yaml — read, not hardcoded, so adding a
    toggle there is enough. An unreadable/absent defaults file degrades to
    permissive on *names* (a config PVC that has not synced yet must not brick
    the route) but never on types: 'false' persisted as a string reads back
    truthy, which is exactly the silent no-op this fix exists to stop.
    """
    if not isinstance(toggles, dict):
        raise HTTPException(400, "feature_toggles must be an object")
    allowed = set((_read_yaml(CONFIG / "_defaults.yaml").get("feature_toggles") or {}))
    unknown = sorted(set(toggles) - allowed) if allowed else []
    if unknown:
        raise HTTPException(400, f"Unknown feature toggle(s): {', '.join(unknown)}. "
                                 f"Known: {', '.join(sorted(allowed))}")
    bad = sorted(k for k, v in toggles.items()
                 if (v not in _TOGGLE_ENUMS[k] if k in _TOGGLE_ENUMS else not isinstance(v, bool)))
    if bad:
        raise HTTPException(400, f"Invalid value for toggle(s): {', '.join(bad)}. "
                                 "Values must be true/false"
                                 f" (except {'/'.join(_TOGGLE_ENUMS)}: one of "
                                 f"{', '.join(_TOGGLE_ENUMS['test_strategy'])})")
    return toggles


@app.put("/api/projects/{project_id}/toggles")
async def update_toggles(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Update feature toggles for a project."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    project_id = _safe_path_segment(project_id)
    proj_dir = CONFIG / "projects" / project_id
    proj_yaml = proj_dir / "project.yaml"
    if not proj_yaml.exists():
        raise HTTPException(404, f"Project '{project_id}' not found")

    body = await request.json()
    toggles = _validate_toggles(body.get("feature_toggles") if isinstance(body, dict)
                                and "feature_toggles" in body else body)

    # Read current config, update toggles, write back (atomic)
    def _update_toggles(cfg):
        if "feature_toggles" not in cfg:
            cfg["feature_toggles"] = {}
        cfg["feature_toggles"].update(toggles)
        return cfg

    docs, pr = _config_change(request, x_api_key, project_id, {"project.yaml": _update_toggles},
                              "feature toggles " + ", ".join(f"{k}={v}" for k, v in sorted(toggles.items())))
    cfg = docs["project.yaml"]

    _audit("update_toggles", _resolve_actor(request, x_api_key),
           project_id=project_id, toggles=json.dumps(toggles, sort_keys=True))
    return {"status": "ok", "feature_toggles": cfg["feature_toggles"], "config_pr": pr}


@app.post("/api/projects")
async def create_project(request: Request, x_api_key: str = Header(default="")):
    """Create a new project from the onboarding wizard."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    body = await request.json()

    # Validate required fields
    project_id = body.get("project_id", "").strip().lower()
    if not project_id or not re.match(r"^[a-z][a-z0-9_-]*$", project_id):
        raise HTTPException(400, "Invalid project_id: must be lowercase alphanumeric (a-z, 0-9, -, _)")
    proj_dir = CONFIG / "projects" / project_id
    if proj_dir.exists():
        raise HTTPException(409, f"Project '{project_id}' already exists")
    if _config_pr_target():
        repo, branch, root = _config_pr_target()
        raise HTTPException(409, f"This dashboard's config lives in {repo} ({branch}): add the project "
                                 f"there, under {root}/projects/, with a PR.")

    display_name = body.get("display_name", project_id.upper())
    description = body.get("description", "")
    jira_prefixes = body.get("jira_prefixes", [])
    jira_url = body.get("jira_url") or _jira_base_url()
    primary_repo = body.get("primary_repo", "")
    primary_language = body.get("primary_language", "go")
    primary_build = body.get("primary_build", "")
    tier2_repo = body.get("tier2_repo", "")
    tier2_language = body.get("tier2_language", "python")
    components = body.get("components", [])
    # Same allowlist as the toggles PUT — this route writes the same field into
    # the same file, so validating only one of them just moves the hole.
    feature_toggles = _validate_toggles(body.get("feature_toggles") or {})
    versioning = body.get("versioning", {})

    # Create directory structure
    proj_dir.mkdir(parents=True)
    (proj_dir / "patterns").mkdir()
    (proj_dir / "reference").mkdir()
    (proj_dir / "templates" / "stp").mkdir(parents=True)

    # project.yaml
    proj_cfg = {
        "project_id": project_id,
        "display_name": display_name,
        "description": description,
        "feature_toggles": feature_toggles or {},
        "versioning": versioning or {"product_name": display_name, "platform_name": "Kubernetes", "current_version": "1.0"},
        "stp_document": {"header": f"{display_name} Test plan"},
        "sig_mappings": {},
        "decorator_mappings": {},
        "scope_boundaries": {
            "validation_gate": f"Would removing {display_name} make this test meaningless?",
            "in_scope_resources": [],
            "out_of_scope_if_only": ["Pod", "Deployment", "StatefulSet", "ConfigMap", "Secret",
                                     "Service", "Namespace", "PersistentVolumeClaim", "Node"],
            "cli_tools": ["kubectl"],
            "domain_vocabulary": [],
        },
    }
    # Through _atomic_yaml_update, not _write_yaml: update_toggles writes this
    # same file that way, and two writers with different locking is no locking.
    _atomic_yaml_update(proj_dir / "project.yaml", lambda _d: proj_cfg)

    # jira.yaml
    jira_cfg = {
        "instance": {"url": jira_url, "browse_pattern": f"{jira_url}/browse/{{key}}"},
        "prefixes": jira_prefixes,
        "custom_fields": {},
        "pr_url_scan_pattern": "https://github.com/.*/pull/\\d+",
    }
    _write_yaml(proj_dir / "jira.yaml", jira_cfg)

    # repositories.yaml
    repos_cfg: dict = {}
    if primary_repo:
        repos_cfg["primary_repo"] = {
            "full_name": primary_repo,
            "language": primary_language,
            "build_system": primary_build or ("bazel" if primary_language == "go" else ""),
        }
    if tier2_repo:
        repos_cfg["tier2_repo"] = {"full_name": tier2_repo, "language": tier2_language}
    repos_cfg["additional_repos"] = []
    _write_yaml(proj_dir / "repositories.yaml", repos_cfg)

    # components.yaml
    comp_map = {c: {"packages": []} for c in components} if components else {}
    _write_yaml(proj_dir / "components.yaml", {"component_package_map": comp_map})

    # environment.yaml
    env_cfg = {
        "platform": {"name": "Kubernetes", "short_name": "K8s",
                      "cli_tools": ["kubectl"]},
        "cluster_requirements": {"topology": "Single-node", "min_worker_nodes": 1},
        "version_constraints": {},
    }
    _write_yaml(proj_dir / "environment.yaml", env_cfg)

    # pii_exceptions.yaml
    _write_yaml(proj_dir / "pii_exceptions.yaml", {"exceptions": []})

    # tier files based on toggles
    if feature_toggles.get("tier1_tests", True):
        _write_yaml(proj_dir / "tier1.yaml", {
            "enabled": True, "language": "go", "framework": "ginkgo-v2",
            "import_base": "", "imports": {"dot_imports": [], "standard": ["context", "time"]},
        })
    if feature_toggles.get("tier2_tests", True):
        _write_yaml(proj_dir / "tier2.yaml", {
            "enabled": True, "language": "python", "framework": "pytest",
            "python_packages": {}, "import_patterns": {"standard": ["import logging", "import pytest"]},
        })

    # STP template placeholder
    tmpl = proj_dir / "templates" / "stp" / "stp-template.md"
    tmpl.write_text(f"# {display_name} — Test Plan Template\n\nCustomize this template for your project.\n")

    # Add routes to routing.yaml (string insertion to preserve comments)
    # Raw-text read-modify-write (preserves the file's comments), but under the
    # same .lock sidecar and tmp+replace every other writer uses — routing.yaml
    # partitions all ticket data, and a torn write orphans every project in it.
    routing_path = CONFIG / "routing.yaml"
    clean_prefixes = [p.strip().upper() for p in jira_prefixes if p.strip()]
    with _yaml_lock(routing_path):
        content = routing_path.read_text() if routing_path.exists() else ""
        if f'project: "{project_id}"' not in content and f"project: {project_id}" not in content:
            prefixes_yaml = "\n".join(f'      - "{p}"' for p in clean_prefixes)
            block = f'\n  - project: "{project_id}"\n    jira_prefixes:\n{prefixes_yaml}\n'
            if "default_project:" in content:
                content = content.replace("default_project:", block + "\ndefault_project:", 1)
            else:
                content += block
            _atomic_write_text(routing_path, content)

    # Invalidate routing cache so new prefix is immediately resolvable
    global _routing_cache
    _routing_cache = (0.0, {})

    _audit("create_project", _resolve_actor(request, x_api_key),
           project_id=project_id, jira_prefixes=",".join(map(str, jira_prefixes)) or "-")
    return {"status": "created", "project_id": project_id, "config_dir": str(proj_dir.relative_to(CONFIG))}


def _repo_entry(full_name: str, language: str = "") -> dict:
    """A repositories.yaml entry in full. The default branch and language come
    from GitHub when it answers (public repo, or the pod's token); otherwise
    "main" and the given language. local_path_env names the variable that
    points at the repo's local checkout: {NAME}_REPO_PATH."""
    org, name = full_name.split("/", 1)
    info = _github_api_get(f"https://api.github.com/repos/{full_name}") or {}
    entry = {
        "name": name, "org": org, "full_name": full_name,
        "url": f"https://github.com/{full_name}",
        "local_path_env": re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_") + "_REPO_PATH",
        "default_branch": info.get("default_branch") or "main",
    }
    lang = language or (info.get("language") or "").lower()
    if lang:
        entry["language"] = lang
    return entry


# Role -> repositories.yaml key. The same four as /add-repo --type.
_REPO_SLOTS = {"primary": "primary_repo", "tier2": "tier2_repo",
               "design_docs": "design_docs_repo", "additional": "additional_repos"}


def _parse_repo(value) -> str | None:
    """org/repo from "org/repo" or a GitHub URL (.git and a trailing / dropped);
    None for anything else."""
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", str(value or "").strip()).rstrip("/")
    s = re.sub(r"\.git$", "", s)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s) or {".", ".."} & set(s.split("/")):
        return None
    return s


def _full_name(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    if entry.get("full_name"):
        return str(entry["full_name"])
    return f"{entry['org']}/{entry['name']}" if entry.get("org") and entry.get("name") else ""


def _put_repo(repos_cfg: dict, role: str, entry: dict) -> dict:
    """Write one _repo_entry into repositories.yaml data, by /add-repo's rules:
    a slot is replaced, keeping the team's own keys (build_command, ...) when it
    already holds the same repo; a context repo is appended, or completes the
    entry for the same repo without dropping its keys."""
    slot = _REPO_SLOTS[role]
    if role == "additional":
        additional = repos_cfg.get(slot) or []
        for i, r in enumerate(additional):
            if _full_name(r) == entry["full_name"]:
                additional[i] = {**entry, **r}
                break
        else:
            additional.append(entry)
        repos_cfg[slot] = additional
    else:
        prior = repos_cfg.get(slot) or {}
        repos_cfg[slot] = {**entry, **prior} if _full_name(prior) == entry["full_name"] else entry
        if slot == "primary_repo":
            repos_cfg[slot].setdefault("build_system", "")
    return repos_cfg


def _repo_rows(repos_cfg: dict) -> list[dict]:
    """The project's repos for the settings page, with their checkout status:
    checked out when the variable named by local_path_env is set in this
    process and names an existing directory. Only a directory is echoed back,
    so a local_path_env pointing at some other variable leaks nothing."""
    rows = []
    for role, slot in _REPO_SLOTS.items():
        entries = repos_cfg.get(slot) or []
        for e in entries if isinstance(entries, list) else [entries]:
            name = _full_name(e)
            if not name:
                continue
            var = str(e.get("local_path_env") or "")
            path = os.environ.get(var, "") if var else ""
            checked_out = bool(path) and os.path.isdir(path)
            url = str(e.get("url") or "")
            rows.append({
                "role": role, "full_name": name,
                "url": url if url.startswith("https://") else f"https://github.com/{name}",
                "language": e.get("language", ""),
                "checked_out": checked_out, "checkout_path": path if checked_out else "",
            })
    return rows


async def _repo_request(request: Request, project_id: str) -> tuple[Path, str, str]:
    """Project dir, org/repo and role from a {repo, role} body, validated.
    project_id: already through _safe_path_segment."""
    proj_dir = CONFIG / "projects" / project_id
    if not proj_dir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    full_name = _parse_repo(body.get("repo"))
    if not full_name:
        raise HTTPException(400, "repo: use org/repo or https://github.com/org/repo")
    role = body.get("role")
    if role not in _REPO_SLOTS:
        raise HTTPException(400, f"role: one of {', '.join(_REPO_SLOTS)}")
    return proj_dir, full_name, role


@app.post("/api/projects/{project_id}/repos")
async def add_project_repo(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Add one repo (project settings > Repositories). JSON body: {repo, role},
    role primary | tier2 | design_docs | additional. Same entry and slot rules
    as /add-repo and import-repos."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    proj_dir, full_name, role = await _repo_request(request, _safe_path_segment(project_id))
    entry = _repo_entry(full_name)  # GitHub lookup outside the file lock
    docs, pr = _config_change(request, x_api_key, proj_dir.name,
                              {"repositories.yaml": lambda c: _put_repo(c, role, entry)},
                              f"add {full_name} as the {role} repo")
    if os.environ.get("QF_REPOS_DIR") and not pr:  # clone now, not at the next sync pass
        threading.Thread(target=_sync_team_repos, daemon=True).start()
    return {"status": "ok", "repos": _repo_rows(docs["repositories.yaml"]), "config_pr": pr}


@app.delete("/api/projects/{project_id}/repos")
async def remove_project_repo(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Remove a context repo, or clear the tier2/design_docs slot when it holds
    this repo. JSON body: {repo, role}. The tests repo is replaced, never removed."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    proj_dir, full_name, role = await _repo_request(request, _safe_path_segment(project_id))
    if role == "primary":
        raise HTTPException(400, "The tests repo can be replaced, not removed")
    slot = _REPO_SLOTS[role]

    def drop(c):
        if role == "additional":
            if c.get(slot):
                c[slot] = [r for r in c[slot] if _full_name(r) != full_name]
        elif _full_name(c.get(slot)) == full_name:
            c.pop(slot)
        return c
    docs, pr = _config_change(request, x_api_key, proj_dir.name, {"repositories.yaml": drop},
                              f"remove {full_name} ({role})")
    return {"status": "ok", "repos": _repo_rows(docs["repositories.yaml"]), "config_pr": pr}


@app.post("/api/projects/{project_id}/import-repos")
async def import_repos(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Import multiple repositories into a project from a YAML/JSON list.

    JSON body:
        repos: list of {url, type?, language?}
            url: "https://github.com/org/repo" or "org/repo"
            type: "primary" | "tier2" | "design_docs" | "additional" (default: "additional")
            language: "go" | "python" | "java" | "rust" (auto-detected if omitted)

    Each entry is written in full (name, org, url, default_branch, language,
    local_path_env), the shape /add-repo writes: without local_path_env the
    analysis steps never find the repo's checkout.
    """
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)

    project_id = _safe_path_segment(project_id)
    proj_dir = CONFIG / "projects" / project_id
    if not proj_dir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")

    body = await request.json()
    repos_input = body.get("repos", [])
    if not repos_input or not isinstance(repos_input, list):
        raise HTTPException(400, "Required: repos (list of {url, type?, language?})")

    # Parse and validate each repo
    results = []
    parsed_repos = []
    for entry in repos_input:
        if isinstance(entry, str):
            entry = {"url": entry}
        url = entry.get("url", "").strip()
        full_name = _parse_repo(url)
        if not full_name:
            results.append({"url": url, "status": "error", "error": "Invalid format. Use org/repo or https://github.com/org/repo"})
            continue
        org, repo_name = full_name.split("/")
        repo_type = entry.get("type", "additional").strip().lower()
        if repo_type not in _REPO_SLOTS:
            results.append({"url": url, "status": "error", "error": f"type: one of {', '.join(_REPO_SLOTS)}"})
            continue
        language = entry.get("language", "").strip().lower()
        parsed_repos.append({"full_name": full_name, "org": org, "repo": repo_name,
                             "type": repo_type, "language": language})
        results.append({"url": url, "full_name": full_name, "type": repo_type, "status": "ok"})

    if not parsed_repos:
        raise HTTPException(400, "No valid repos found in input")

    # Update repositories.yaml
    entries = []
    for pr in parsed_repos:
        repo_entry = _repo_entry(pr["full_name"], pr["language"])
        pr["language"] = repo_entry.get("language", "")
        entries.append((pr["type"], repo_entry))

    def put_all(cfg):
        for role, repo_entry in entries:
            _put_repo(cfg, role, repo_entry)
        return cfg

    def add_coverage(cov_cfg):  # coverage.yaml: the imported repos tracked for coverage too
        cov_repos = cov_cfg.get("repos", [])
        for pr in parsed_repos:
            if not any(r.get("org") == pr["org"] and r.get("repo") == pr["repo"] for r in cov_repos):
                cov_repos.append({
                    "service": "github", "org": pr["org"], "repo": pr["repo"],
                    "label": pr["full_name"], "type": pr["type"],
                    "language": pr["language"] or "go",
                    "flags": ["unit-tests"],
                })
        cov_cfg["repos"] = cov_repos
        return cov_cfg

    _, config_pr = _config_change(request, x_api_key, project_id,
                                  {"repositories.yaml": put_all, "coverage.yaml": add_coverage},
                                  f"import {len(parsed_repos)} repos")

    return {"status": "imported", "project_id": project_id, "repos": results,
            "total": len(parsed_repos), "errors": sum(1 for r in results if r["status"] == "error"),
            "config_pr": config_pr}


# ---------------------------------------------------------------------------
# API: Configuration — where each config value comes from (#227)
# ---------------------------------------------------------------------------
# A run's config is the central project dir with the repo config layers
# (.qualityflow/ in the team's checkouts) merged over it. This view loads the
# same layers through config/layers.py's own trust boundary and shows, per key,
# the chain: the central value, then each layer that set it. Central values a
# layer could also set are editable here. Layers are repo content, changed by a
# PR in their repo, never from the dashboard; central-only keys stay locked.

_UNSET = object()


def _config_pr_target():
    """Where central config edits go when this dashboard's config dir is not
    where the config lives: (repo, branch, config dir's path in that repo),
    from QF_CONFIG_PR_REPO / QF_CONFIG_PR_BRANCH / QF_CONFIG_PR_ROOT. A
    deployment whose config is baked into its image sets it: an edit then opens
    a reviewed PR instead of changing a file the next restart throws away.
    None: edits write the files here, as before."""
    repo = os.environ.get("QF_CONFIG_PR_REPO", "").strip()
    if not repo:
        return None
    return (repo, os.environ.get("QF_CONFIG_PR_BRANCH", "").strip() or "main",
            os.environ.get("QF_CONFIG_PR_ROOT", "config").strip().strip("/") or "config")


_TOP_KEY = re.compile(r"^([A-Za-z0-9_][\w.-]*)\s*:")


def _yaml_edit_text(text: str, old: dict, new: dict) -> str:
    """`text` with only the top-level keys whose value changed rewritten, so a
    reviewer sees just the edit and the file keeps its comments; the whole file
    dumped instead when that would not read back as `new`."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    starts = [(i, m[1]) for i, line in enumerate(lines) if (m := _TOP_KEY.match(line))]
    blocks = {}
    for n, (i, key) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        while end > i + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1  # blank lines and comments just above the next key are the next key's
        blocks[key] = (i, end)
    out, added = list(lines), []
    for key in sorted(set(old) | set(new), key=lambda k: -blocks.get(k, (-1, 0))[0]):  # bottom up
        if old.get(key, _UNSET) == new.get(key, _UNSET):
            continue
        dumped = yaml.safe_dump({key: new[key]}, sort_keys=False, allow_unicode=True) if key in new else ""
        if key in blocks:
            i, end = blocks[key]
            out[i:end] = [dumped] if dumped else []
        elif dumped:
            added.append(dumped)
    result = "".join(out) + "".join(added)
    try:
        if (yaml.safe_load(result) or {}) == new:
            return result
    except yaml.YAMLError:
        pass
    return yaml.safe_dump(new, sort_keys=False, allow_unicode=True)


def _config_change(request: Request, x_api_key: str, project_id: str, updaters: dict,
                   summary: str) -> tuple[dict, dict | None]:
    """Apply {file: updater} to a project's central config files.

    Without a _config_pr_target the files here change in place, each under its
    lock. With one, the changed files are committed to the project's config
    branch (qualityflow/config-<project>), whose PR is opened on the first edit
    and collects later ones; nothing here changes until it merges and the
    dashboard is redeployed. The PR is opened with the editor's GitHub token
    (X-GitHub-Token), as Push to PR is. Returns ({file: new data}, pr or None)."""
    proj_dir = CONFIG / "projects" / project_id
    target = _config_pr_target()
    if not target:
        return {rel: _atomic_yaml_update(proj_dir / rel, fn) for rel, fn in updaters.items()}, None
    import copy

    repo, base, root = target
    token = request.headers.get("x-github-token", "").strip() or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not token:
        raise HTTPException(400, f"Config changes go through a PR on {repo}: paste your GitHub token in Settings.")
    branch = f"qualityflow/config-{project_id}"
    ref = lambda r, b: f"https://api.github.com/repos/{r}/git/ref/heads/{urllib.parse.quote(b, safe='')}"  # noqa: E731
    try:
        head_repo = _github_resolve_fork(repo, token)
        head = branch if head_repo == repo else f"{head_repo.split('/')[0]}:{branch}"
        pr = _github_find_pr(repo, head, token)
        if not pr.get("number"):  # first edit since the last config PR closed: start from the base
            _github_create_branch(head_repo, branch, _github_api("GET", ref(repo, base), token)["object"]["sha"], token)
        parent = _github_api("GET", ref(head_repo, branch), token)["object"]["sha"]
        docs, files = {}, []
        for rel, fn in updaters.items():
            path = f"{root}/projects/{project_id}/{rel}"
            got = qf_pr.github_get(f"https://api.github.com/repos/{head_repo}/contents/{urllib.parse.quote(path)}"
                                   f"?ref={urllib.parse.quote(branch, safe='')}", token)
            text = base64.b64decode(got["content"]).decode() if got and got.get("content") else ""
            old = yaml.safe_load(text) or {}
            docs[rel] = fn(copy.deepcopy(old))
            if docs[rel] != old:
                files.append({"path": path, "content": _yaml_edit_text(text, old, docs[rel])})
        if files:
            tree = _github_create_tree(
                head_repo, _github_api("GET", f"https://api.github.com/repos/{head_repo}/git/commits/{parent}",
                                       token)["tree"]["sha"], files, token)
            message = (f"config({project_id}): {summary}\n\nChanged on the QualityFlow dashboard by "
                       f"{_resolve_actor(request, x_api_key)}.")
            _github_update_ref(head_repo, branch, _github_create_commit(head_repo, message, tree, parent, token), token)
            if not pr.get("number"):
                pr = _github_create_pr(repo, head, base, f"config({project_id}): changes made on the QualityFlow dashboard",
                                       "Config changes made in the dashboard's project settings. Each commit is one change "
                                       "and names who made it. They apply once this PR merges and the dashboard is "
                                       "redeployed.", token)
    except RuntimeError as exc:
        raise HTTPException(502, f"Could not open the config PR on {repo}: {exc}") from None
    return docs, ({"url": pr.get("url"), "number": pr.get("number")} if pr.get("number") else None)


def _config_mods():
    """config/layers.py, merge.py and validate.py: the resolver's own rules,
    imported as resolve.py does (they import each other by name)."""
    code = str(ROOT / "config")
    if code not in sys.path:
        sys.path.insert(0, code)
    import layers
    import merge
    import validate as config_validate
    from repository_overlay import entries as repo_entries
    return layers, merge, config_validate, repo_entries


def _config_rules() -> tuple[dict, dict]:
    """_schema.yaml and _defaults.yaml: the dashboard's config dir, else the image's."""
    return (_read_yaml(CONFIG / "_schema.yaml") or _read_yaml(ROOT / "config" / "_schema.yaml"),
            _read_yaml(CONFIG / "_defaults.yaml") or _read_yaml(ROOT / "config" / "_defaults.yaml"))


def _config_lock(layers, schema: dict, proj_dir: Path, rel: str, key: str | None = None) -> str:
    """Why only the central config sets `key` of `rel` ("" when a repo layer may
    set it too): load_layer's own rules, from _schema.yaml config_layers."""
    rules = schema.get("config_layers") or {}
    if rel in (rules.get("sensitive_files") or []):
        return ("Sensitive: a repo layer may hold this file only when the central repositories.yaml "
                "lists it in config_sources.allow_sensitive (config_layers.sensitive_files)")
    if not any(layers._match(rel, p) for p in rules.get("allowed_files") or []):
        return "Central only: no repo .qualityflow/ may hold this file (config_layers.allowed_files)"
    if key is None or (rel, key) == ("repositories.yaml", "additional_repos"):
        return ""
    if rel == "repositories.yaml":
        return ("Central only: where tests land, the STP repo, repo_files and config_sources never "
                "come from a checked-in file")
    if rel == "project.yaml" and key in ("version", "project_id"):
        return "Names the project: never changed here"
    if key not in layers._known_keys(rel, schema, proj_dir):
        return ("Central only: a repo layer's project.yaml may not set it (config_layers.project_keys)"
                if rel == "project.yaml" else "Not a key this file takes")
    return ""


def _layer_link(layers, repo_entries, repositories: dict, layer: dict, rel: str = "") -> str:
    """https link to a layer's file (or its .qualityflow/ dir) on its repo's default branch."""
    repo = next((r for k, r in repo_entries(repositories) if (r.get("name") or k) == layer.get("repo")), None)
    full = _full_name(repo) if repo else ""
    u = (layers.repo_url(repo.get("url")) if repo else None) or (("github.com", *full.lower().split("/")) if full else None)
    if not u:
        return ""
    host, org, name = u
    path = "/".join(p for p in (str(layer.get("dir") or "."), layers.LAYER_DIR, rel) if p and p != ".")
    kind = ("-/" if host.startswith("gitlab") else "") + ("blob" if rel else "tree")
    return f"https://{host}/{org}/{name}/{kind}/{repo.get('default_branch') or 'main'}/{path}"


def _config_tickets(project_id: str) -> list[dict]:
    """Tickets whose last run applied a repo config layer of this project, newest first."""
    runs = [(p.stat().st_mtime, p.parent.name) for p in OUTPUTS.glob("*/config.resolved.yaml")
            if Path(str(_read_yaml(p).get("config_dir") or "")).name == project_id]
    return [{"id": t, "resolved": datetime.fromtimestamp(m, timezone.utc).isoformat(timespec="seconds")}
            for m, t in sorted(runs, reverse=True)]


def _yaml_text(value) -> str:
    text = yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return text.removesuffix("...\n").rstrip("\n")


def _config_leaves(merge, value, path):
    """(dotted path, value) of what a layer sets: merge.leaves' rule, with the values."""
    try:
        directive = merge.directive(value)
    except ValueError:
        directive = True
    if isinstance(value, dict) and value and not directive:
        for k, v in value.items():
            yield from _config_leaves(merge, v, f"{path}.{k}")
    else:
        yield path, value


def _config_dig(doc, path: str):
    for part in path.split("."):
        if not isinstance(doc, dict) or part not in doc:
            return _UNSET
        doc = doc[part]
    return doc


def _config_view(project_id: str, ticket: str | None) -> dict:
    layers, merge, _, repo_entries = _config_mods()
    proj_dir = CONFIG / "projects" / project_id
    schema, defaults = _config_rules()
    rules = schema.get("config_layers") or {}
    tickets = _config_tickets(project_id)
    if ticket is None:  # the newest run that applied a layer, else the repo roots now
        ticket = tickets[0]["id"] if tickets else ""
    elif ticket and ticket not in {t["id"] for t in tickets}:
        raise HTTPException(404, f"{ticket}: no run of {project_id} recorded repo config layers")
    record = _read_yaml(OUTPUTS / ticket / "config.resolved.yaml") if ticket else {}
    repositories = ((_read_yaml(OUTPUTS / ticket / "repositories.resolved.yaml") if ticket else {})
                    or _read_yaml(proj_dir / "repositories.yaml"))

    # The layers a run of the ticket gets now: its last run reached its nested
    # layers through its target, which the deepest of them stands for. No
    # ticket: a run with no target, i.e. the repo roots.
    nested = [lay for lay in record.get("config_layers") or [] if lay.get("source") == "repo_dir"]
    deepest = max(nested, key=lambda lay: len(str(lay.get("dir")).split("/")), default=None)
    targets = [f"{deepest['repo']}:{deepest['dir']}"] if deepest else []
    found = layers.discover(repositories, targets, os.environ, rules.get("default_order") or [])
    policy = layers.central(proj_dir, project_id, defaults, repositories)
    recorded = {lay.get("id"): lay for lay in record.get("config_layers") or [] if lay.get("source") != "central"}
    loaded, rows = [], []
    for f in found:
        try:
            entry, docs, files = layers.load_layer(f, schema, policy)
        except ValueError as exc:
            rel_dir = f[3].relative_to(f[2]).as_posix()
            rows.append({"id": f"{f[1]}:{rel_dir}", "source": f[0], "repo": f[1], "dir": rel_dir,
                         "status": "invalid", "error": str(exc)})
            continue
        was = recorded.pop(entry["id"], None)
        entry["changed"] = bool(was) and was.get("digest") != entry["digest"]
        entry["link"] = _layer_link(layers, repo_entries, repositories, entry)
        rows.append(entry)
        if entry["status"] == "applied":
            loaded.append((entry, docs, files))
    rows += [{**lay, "status": "gone", "error": "applied to the last run, not found now (removed, or no "
                                                "checkout of its repo on this dashboard)"} for lay in recorded.values()]
    loaded.reverse()  # lowest precedence first, as the resolver merges them

    # Effective values: the resolver's own merge (config/layers.py resolve) of
    # these layers over the central dir now, into a scratch copy.
    keyed = sorted({p.relative_to(proj_dir).as_posix() for p in [*proj_dir.glob("*.yaml"), *proj_dir.glob("patterns/*.yaml")]}
                   | {rel for _, docs, _ in loaded for rel in docs})
    effective, problem, now_hash = {}, "", None
    if loaded and not any(r.get("status") == "invalid" for r in rows):
        scratch = Path(tempfile.mkdtemp(prefix="qf-config-view-"))
        try:
            res = layers.resolve(project_id, proj_dir, repositories, schema, defaults, targets,
                                 os.environ, scratch / project_id) or {}
            if res.get("config_dir"):
                now_hash = res["config_hash"]
                effective = {rel: _read_yaml(res["config_dir"] / rel) for rel in keyed}
        except ValueError as exc:
            problem = str(exc)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    out = []
    joins = {e["id"] for e, _, _ in loaded if layers._joins(e, loaded)}  # nested layers whose plain lists add (#236)
    for rel in keyed:
        central_doc = _read_yaml(proj_dir / rel)
        levels = [("central", central_doc)] + [(e["id"], docs[rel]) for e, docs, _ in loaded if rel in docs]
        links = {e["id"]: _layer_link(layers, repo_entries, repositories, e, rel) for e, docs, _ in loaded if rel in docs}
        lock = _config_lock(layers, schema, proj_dir, rel)
        row = {"name": rel, "lock": lock, "links": links, "keys": [], "addable": [],
               "set_by": [lid for lid, _ in levels if lid != "central" or (proj_dir / rel).is_file()]}
        out.append(row)
        eff = effective.get(rel, central_doc)
        for key in dict.fromkeys([*central_doc, *(k for _, doc in levels[1:] for k in doc), *eff]):
            overrides = []
            for i, (lid, doc) in enumerate(levels):
                if lid == "central" or key not in doc:
                    continue
                if (rel, key) == ("repositories.yaml", "additional_repos"):  # appended by name, never replaced
                    lower = {r.get("name") for _, d in levels[:i] for r in d.get(key) or [] if isinstance(r, dict)}
                    overrides += [{"path": f"{key}.{r['name']}", "layer": lid, "value": str(r.get("url") or ""), "over": []}
                                  for r in doc[key] or [] if isinstance(r, dict) and r.get("name") not in lower]
                    continue
                for path, value in _config_leaves(merge, doc[key], key):
                    over = [{"layer": low, "value": _yaml_text(v)} for low, d in levels[:i]
                            if (v := _config_dig(d, path)) is not _UNSET]
                    overrides.append({"path": path, "layer": lid, "value": _yaml_text(value), "over": over,
                                      "joins": lid in joins and isinstance(value, list)
                                      and not any(isinstance(x, (dict, list)) for x in value)})
            key_lock = lock or _config_lock(layers, schema, proj_dir, rel, key)
            row["keys"].append({
                "key": key, "value": _yaml_text(eff[key]) if key in eff else None,
                "central": _yaml_text(central_doc[key]) if key in central_doc else None,
                "set_by": [lid for lid, doc in levels if key in doc], "overrides": overrides, "lock": key_lock,
                "editable": not key_lock and rel != "repositories.yaml",
                "central_only": [t for t in rules.get("central_toggles") or []]
                if (rel, key) == ("project.yaml", "feature_toggles") else [],
            })
        if not lock and rel != "repositories.yaml":
            row["addable"] = sorted(k for k in layers._known_keys(rel, schema, proj_dir) - set(central_doc)
                                    if not _config_lock(layers, schema, proj_dir, rel, k))
    for rel in sorted({rel for _, _, files in loaded for rel in files}):  # copied whole, the highest layer's wins
        holders = [e for e, _, files in loaded if rel in files]
        out.append({"name": rel, "whole": True, "lock": "", "keys": [], "addable": [],
                    "set_by": (["central"] if (proj_dir / rel).is_file() else []) + [e["id"] for e in holders],
                    "links": {e["id"]: _layer_link(layers, repo_entries, repositories, e, rel) for e in holders}})
    return {"project_id": project_id, "ticket": ticket, "tickets": tickets, "target": targets[0] if targets else "",
            "config_hash": now_hash, "run_config_hash": record.get("config_hash"), "error": problem,
            "layers": [{"id": "central", "source": "central", "dir": f"config/projects/{project_id}",
                        "status": "applied"}] + rows[::-1],
            "files": out,
            "edits_via": dict(zip(("repo", "branch"), _config_pr_target()[:2])) if _config_pr_target() else None}


@app.get("/api/projects/{project_id}/config")
def get_project_config(project_id: str, ticket: str | None = None):
    """Each config file and top-level key with the layer that set it, and what
    that overrides (#227): the central value, then each repo config layer over
    it, as a run of `ticket` gets them now (the nested layers its last run
    reached, so its folder's). Default: the newest run that applied a layer;
    ticket="" shows the repo roots, as a run with no target gets them."""
    project_id = _safe_path_segment(project_id)
    if not (CONFIG / "projects" / project_id).is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")
    if ticket and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", ticket):
        raise HTTPException(400, "ticket: a ticket id such as PROJ-123")
    return _config_view(project_id, ticket)


@app.put("/api/projects/{project_id}/config")
async def edit_project_config(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Set or remove one top-level key of a central config file (#227). JSON
    body: {file, key, value} with value as YAML text, or {file, key, remove: true}.
    Only keys a repo layer could also set: the central-only ones stay locked.
    Written only if the project still validates (config/validate.py) with it."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key)
    project_id = _safe_path_segment(project_id)
    proj_dir = CONFIG / "projects" / project_id
    if not proj_dir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    rel, key, remove = str(body.get("file") or ""), str(body.get("key") or ""), body.get("remove") is True
    if not re.fullmatch(r"(?:patterns/)?[A-Za-z0-9_-][A-Za-z0-9_.-]*\.yaml", rel) or not key:
        raise HTTPException(400, "file: a config file such as tier1.yaml; key: one of its top-level keys")
    if rel == "repositories.yaml":
        raise HTTPException(400, "Change repositories under Repositories")
    layers, _, config_validate, _ = _config_mods()
    schema, defaults = _config_rules()
    lock = _config_lock(layers, schema, proj_dir, rel) or _config_lock(layers, schema, proj_dir, rel, key)
    if lock:
        raise HTTPException(403, f"{rel} {key}: {lock}")
    value = None
    if not remove:
        try:
            value = yaml.safe_load(str(body.get("value") or ""))
        except yaml.YAMLError as exc:
            raise HTTPException(400, f"value is not valid YAML: {exc}")
        if value is None:
            raise HTTPException(400, "value is empty: send remove: true to unset the key")
    central_toggles = (schema.get("config_layers") or {}).get("central_toggles") or []

    def apply(data):
        if not isinstance(data, dict):
            raise HTTPException(400, f"{rel} is not a YAML mapping")
        new = dict(data)
        if remove:
            new.pop(key, None)
        else:
            new[key] = value
        if (rel, key) == ("project.yaml", "feature_toggles"):
            toggles = _validate_toggles(new.get("feature_toggles") or {})
            moved = [t for t in central_toggles if toggles.get(t) != (data.get("feature_toggles") or {}).get(t)]
            if moved:
                raise HTTPException(403, f"feature_toggles {', '.join(moved)}: central only "
                                         "(config_layers.central_toggles), not changed from the dashboard")
        with tempfile.TemporaryDirectory() as tmp:  # the whole project, validated with the edit
            trial = Path(tmp) / project_id
            shutil.copytree(proj_dir, trial)
            (trial / rel).parent.mkdir(parents=True, exist_ok=True)
            (trial / rel).write_text(yaml.safe_dump(new, sort_keys=False))
            errors = config_validate.validate_project(trial, schema, defaults)
        if errors:
            raise HTTPException(400, f"Not saved: {project_id} would not validate:\n"
                                     + "\n".join(e.strip() for e in errors))
        return new

    # ponytail: rewritten by yaml.dump here, so the file loses its comments, as the
    # toggles and Repositories edits already do; a config PR keeps them (_yaml_edit_text).
    _, pr = _config_change(request, x_api_key, project_id, {rel: apply},
                           f"{'remove' if remove else 'set'} {rel} {key}")
    _audit("edit_config", _resolve_actor(request, x_api_key), project_id=project_id,
           file=rel, key=key, change="removed" if remove else "set")
    return {"status": "ok", "config_pr": pr}


@app.post("/api/projects/{project_id}/bulk-onboard")
async def bulk_onboard(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Run coverage onboarding for all repos in a project's coverage.yaml.

    JSON body (optional):
        github_token: User's GitHub PAT
        repos: list of "org/repo" to onboard (default: all from coverage.yaml)
    """
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)

    project_id = _safe_path_segment(project_id)
    proj_dir = CONFIG / "projects" / project_id
    if not proj_dir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")

    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    # A user-supplied GitHub PAT is a GitHub credential, never a dashboard one:
    # it must not stand in for the API key (SEC-01-F1 auth bypass).
    user_gh_token = body.get("github_token", "").strip()
    token = user_gh_token or _GITHUB_TOKEN
    if not token:
        raise HTTPException(503, "No GitHub token available")

    # Load repos from coverage.yaml
    cov_path = proj_dir / "coverage.yaml"
    cov_cfg = _read_yaml(cov_path) if cov_path.exists() else {}
    all_repos = cov_cfg.get("repos", [])
    if not all_repos:
        raise HTTPException(400, "Code coverage is not set up for this project (its coverage.yaml lists no repos), "
                                 "so there is nothing to onboard. This does not add repositories to the project.")

    # Optional filter
    filter_repos = body.get("repos", None)

    # Dashboard URL: operator-configured only — never derived from the request.
    dashboard_url = _key_carrying_base_url()

    # Fetch GitHub username once (for DCO signoff if needed)
    gh_user_resp = _github_api("GET", "https://api.github.com/user", token)
    gh_user = gh_user_resp.get("login", "qualityflow")

    results = []
    for repo_entry in all_repos:
        org = repo_entry.get("org", "")
        repo_name = repo_entry.get("repo", "")
        full_name = f"{org}/{repo_name}"
        if filter_repos and full_name not in filter_repos:
            continue
        try:
            # Skip if already onboarded
            existing = _load_onboarding_state(org, repo_name)
            if existing and existing.get("status") == "pr_created":
                results.append({"repo": full_name, "status": "already_onboarded",
                                "pr_url": existing.get("pr", {}).get("url", "")})
                continue

            language = _github_detect_language(org, repo_name, token)
            if language not in ("go", "python"):
                results.append({"repo": full_name, "status": "skipped", "reason": f"Unsupported language: {language}"})
                continue

            # Generate instrumentation files
            if language == "go":
                gen_files = _generate_go_instrumentation(org, repo_name, token, dashboard_url)
            else:
                gen_files = _generate_python_instrumentation(org, repo_name, token, dashboard_url)
            if not gen_files:
                results.append({"repo": full_name, "status": "error", "error": "No instrumentation files generated"})
                continue

            # Extract repo context from generated files (appended by generators)
            repo_ctx = {}
            actual_files = []
            for f in gen_files:
                if "_ctx" in f:
                    repo_ctx = f["_ctx"]
                else:
                    actual_files.append(f)
            gen_files = actual_files

            # Resolve fork, create branch, tree, commit, PR
            default_branch = _github_get_default_branch(org, repo_name, token)
            push_repo = _github_resolve_fork(f"{org}/{repo_name}", token)
            pr_branch = "qualityflow/coverage-onboarding"

            base_ref = _github_api("GET",
                f"https://api.github.com/repos/{push_repo}/git/ref/heads/{default_branch}", token)
            base_sha = base_ref["object"]["sha"]
            base_commit = _github_api("GET",
                f"https://api.github.com/repos/{push_repo}/git/commits/{base_sha}", token)
            base_tree_sha = base_commit["tree"]["sha"]

            _github_create_branch(push_repo, pr_branch, base_sha, token)
            tree_sha = _github_create_tree(push_repo, base_tree_sha, gen_files, token)

            # Build commit message with DCO signoff if needed
            file_list = "\n".join(f"- {f['path']}" for f in gen_files)
            commit_msg = (
                f"Add CoverPort coverage instrumentation ({language})\n\n"
                f"Auto-generated by QualityFlow coverage onboarding.\n\n"
                f"Files added/modified:\n{file_list}\n"
            )
            if repo_ctx.get("needs_dco"):
                commit_msg += f"\nSigned-off-by: {gh_user} <{gh_user}@users.noreply.github.com>\n"

            commit_sha = _github_create_commit(push_repo, commit_msg, tree_sha, base_sha, token)
            _github_update_ref(push_repo, pr_branch, commit_sha, token)

            head_ref = pr_branch
            if push_repo != f"{org}/{repo_name}":
                head_ref = f"{push_repo.split('/')[0]}:{pr_branch}"

            # Build PR body — fill repo's PR template if one exists
            pr_template = repo_ctx.get("pr_template")
            if pr_template:
                pr_body = _fill_pr_template(pr_template, org, repo_name, language, gen_files, dashboard_url)
            else:
                pr_body = _build_default_pr_body(org, repo_name, language, gen_files, dashboard_url)

            pr_title = f"Add CoverPort coverage instrumentation ({language})"
            pr = _github_create_pr(f"{org}/{repo_name}", head_ref, default_branch,
                pr_title, pr_body, token)

            _save_onboarding_state(org, repo_name, {
                "status": "pr_created", "language": language,
                "pr": {"url": pr.get("url", ""), "number": pr.get("number", 0)},
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            results.append({"repo": full_name, "status": "pr_created", "pr_url": pr.get("url", "")})
        except Exception as e:
            logger.error("Bulk onboard failed for %s: %s", full_name, e)
            results.append({"repo": full_name, "status": "error", "error": str(e)})
        time.sleep(3)  # Avoid GitHub rate limits between repos

    return {"status": "completed", "project_id": project_id, "results": results,
            "created": sum(1 for r in results if r["status"] == "pr_created"),
            "errors": sum(1 for r in results if r["status"] == "error"),
            "skipped": sum(1 for r in results if r["status"] == "skipped")}


_ORG_REPOS_MAX_PAGES = 10  # 100/page — a scan of the org, not an archive dump


@app.post("/api/github/org-repos")
def list_org_repos(request: Request, body: dict | None = None, x_api_key: str = Header(default="")):
    """List repositories in a GitHub org/user with language info.

    POST, not GET, and the token comes from the JSON body rather than a query
    parameter: a `repo`-scoped PAT in a URL is recorded by the uvicorn access
    log, the ingress/Route log and the browser's history, none of which are
    places a credential can be rotated out of. The other call sites that pass a
    user token (push-pr, close-pr, onboard, bulk-onboard) already POST it in
    the body; this endpoint was the one that didn't.

    Body: {"org": "<org or GitHub URL>", "token": "<optional GitHub PAT>"}

    Guarded like every other write: it spends the server's GitHub token and its
    network budget on the caller's behalf. Sync `def` (anyio threadpool) — the
    pagination loop below is blocking urllib.
    """
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key)
    body = body or {}
    org = (body.get("org") or "").strip()
    token = (body.get("token") or "").strip()
    if not org:
        raise HTTPException(400, "Required field: org")

    # Extract org name from full GitHub URLs
    url_match = re.search(r"github\.com/(?:orgs/)?([a-zA-Z0-9_.-]+)", org)
    if url_match:
        org = url_match.group(1)
    if not re.match(r"^[a-zA-Z0-9_.-]+$", org):
        raise HTTPException(400, "Invalid org name")

    gh_token = token or _GITHUB_TOKEN
    if not gh_token:
        raise HTTPException(503, "No GitHub token available")

    # Try as org first, fall back to user
    repos = []
    for endpoint in [f"https://api.github.com/orgs/{org}/repos", f"https://api.github.com/users/{org}/repos"]:
        try:
            page = 1
            while page <= _ORG_REPOS_MAX_PAGES:
                data = _github_api("GET", f"{endpoint}?per_page=100&page={page}&sort=updated&type=sources", gh_token)
                if not data:
                    break
                for r in data:
                    if r.get("fork") or r.get("archived"):
                        continue
                    repos.append({
                        "name": r["name"],
                        "full_name": r["full_name"],
                        "language": (r.get("language") or "").lower(),
                        "description": r.get("description") or "",
                        "stars": r.get("stargazers_count", 0),
                        "updated": r.get("updated_at", ""),
                        "default_branch": r.get("default_branch", "main"),
                    })
                if len(data) < 100:
                    break
                page += 1
            break  # org endpoint worked, don't try user endpoint
        except RuntimeError as e:
            if "404" in str(e) and endpoint.startswith("https://api.github.com/orgs/"):
                continue  # Try as user
            raise HTTPException(502, f"GitHub API error: {e}")

    if not repos:
        raise HTTPException(404, f"No repos found for '{org}' (or org/user does not exist)")

    # Sort: supported languages first, then by stars
    supported = {"go", "python", "java", "rust", "javascript", "typescript"}
    repos.sort(key=lambda r: (0 if r["language"] in supported else 1, -r["stars"]))

    return {"org": org, "repos": repos, "total": len(repos)}


def _atomic_write_text(path: Path, text: str, invalidate_cache: bool = True) -> None:
    """Write `text` via a sibling temp file + os.replace.

    Path.write_text truncates in place: a crash (or ENOSPC) mid-write leaves a
    half-file, and a concurrent reader can observe one. Every writer of a file
    this dashboard cannot regenerate goes through here.

    The temp name appends ".tmp" rather than using with_suffix(".tmp"), which
    would turn "foo.yaml" into "foo.tmp" — the real name of a sibling "foo".

    invalidate_cache=False is for a write that is itself a side effect of
    *computing* a cached value: dropping the caches there throws away the entry
    the caller is about to store (see _append_trend_snapshot). Every other
    caller keeps the default.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        # fsync before the rename: os.replace is atomic w.r.t. *readers*, but on
        # a node/kernel crash the rename can be journalled while the temp file's
        # content is still only in the page cache, which is how an empty
        # pipeline_state.yaml survives a crash. .flush() alone does not reach
        # disk. ponytail: no fsync of the parent dir — that costs a syscall on
        # every state write to protect only the rename's own durability, and a
        # lost rename leaves the *previous* good file, not a torn one.
        with open(tmp, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    # Every in-process YAML write lands here, so this is the one place the
    # read caches have to be dropped. The bulk file operations that don't go
    # through here (git sync, upload, delete, reset) call it themselves.
    if invalidate_cache:
        _invalidate_state_caches()


def _write_yaml(path: Path, data, invalidate_cache: bool = True) -> None:
    """Write a dict (or list) to a YAML file, atomically."""
    _atomic_write_text(path, yaml.dump(data, default_flow_style=False, sort_keys=False),
                       invalidate_cache=invalidate_cache)


_yaml_lock = qf_pr.file_lock  # one sidecar lock for the dashboard and the review loop


def _atomic_yaml_update(path: Path, updater, invalidate_cache: bool = True):
    """Read-modify-write a YAML file with file-level locking.

    Args:
        path: YAML file path (created if missing).
        updater: callable(data) -> data — receives current data ({} when the
            file is missing or unparseable), returns updated data. Top-level
            lists are preserved (coverage history.yaml is one), so this does
            not go through _read_yaml, which coerces non-mappings to {}.
        invalidate_cache: forwarded to _atomic_write_text — see its docstring.

    Returns the updated data.
    """
    with _yaml_lock(path):
        try:
            data = yaml.safe_load(path.read_text()) if path.exists() else None
        except Exception:
            data = None
        data = updater({} if data is None else data)
        _write_yaml(path, data, invalidate_cache=invalidate_cache)
        return data


# ---------------------------------------------------------------------------
# API: Ticket Routing & Validation
# ---------------------------------------------------------------------------

@app.get("/api/resolve/{jira_id}")
def resolve_ticket(jira_id: str):
    """Validate a Jira ID and resolve it to a project + suggested commands."""
    jira_id = jira_id.strip().upper()
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: '{jira_id}'. Expected FORMAT: ABC-12345")

    prefix = jira_id.split("-")[0]
    routing = _read_yaml(CONFIG / "routing.yaml")
    project_id = _infer_project(jira_id)
    # "" = _infer_project found no route (CONFIG / "projects" / "" is the
    # projects dir itself, which is_dir() would happily accept).
    if not project_id or not (CONFIG / "projects" / project_id).is_dir():
        default = routing.get("default_project")
        if default:
            project_id = default
        else:
            known = []
            for r in routing.get("routes", []):
                known.extend(r.get("jira_prefixes", []))
            return {
                "jira_id": jira_id,
                "resolved": False,
                "error": f"No project configured for prefix '{prefix}'. "
                         f"Known prefixes: {', '.join(known)}",
            }

    # Load project config
    proj_yaml = CONFIG / "projects" / project_id / "project.yaml"
    proj_cfg = _read_yaml(proj_yaml) if proj_yaml.exists() else {}
    display_name = proj_cfg.get("display_name", project_id.upper())
    # _defaults.yaml + project override, same shallow merge resolve.py does —
    # reading project.yaml alone drops every inherited toggle.
    toggles = _load_project_toggles(project_id)

    # Check if artifacts already exist
    has_stp = _phase_artifact_exists(jira_id, "stp")
    has_std = _phase_artifact_exists(jira_id, "std")
    has_go = bool(_find_test_files(jira_id, "go"))
    has_py = bool(_find_test_files(jira_id, "python"))
    existing = has_stp or has_std

    # Build command suggestions based on state — suggest the next incomplete step
    suggestions = []
    if not has_stp and toggles.get("stp_generation", True):
        suggestions.append({"command": f"/stp-builder {jira_id}", "label": "Generate STP", "phase": "stp"})
    elif has_stp and not has_std and toggles.get("std_generation", True):
        suggestions.append({"command": f"/std-builder {jira_id}", "label": "Generate STD", "phase": "std"})
    elif has_std and not (has_go or has_py):
        suggestions.append({"command": f"/generate-tests {jira_id}", "label": "Generate Tests", "phase": "codegen"})

    # If everything is done, indicate completion
    if not suggestions:
        if has_stp:
            suggestions.append({"command": f"/pipeline-status {jira_id}", "label": "Pipeline Complete — View Status", "phase": "done"})
        else:
            suggestions.append({"command": f"/stp-builder {jira_id}", "label": "Generate STP", "phase": "stp"})

    return {
        "jira_id": jira_id,
        "resolved": True,
        "project_id": project_id,
        "display_name": display_name,
        "feature_toggles": toggles,
        "existing_artifacts": existing,
        "has_stp": has_stp,
        "has_std": has_std,
        "suggestions": suggestions,
    }


# ---------------------------------------------------------------------------
# Pipeline Init API — create a new pipeline entry from the dashboard
# ---------------------------------------------------------------------------

@app.post("/api/whoami")
async def whoami(request: Request, x_api_key: str = Header(default="")):
    """Who this server will attribute your runs to. Body {jira_username,
    jira_token} — the Settings "Verify" button, so it doubles as a credential
    check. POST (not GET) so the token never sits in a URL or access log."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    # The UI's selected project, so this checks the same Jira a run of that
    # project would (its jira.yaml when JIRA_URL is unset). Validated: it
    # becomes a config path segment.
    project = str(body.get("project") or "")
    project_id = project if project != "all" and re.match(r"^[a-z][a-z0-9_-]*$", project) else None
    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, project_id)
    # actor = the key runs are recorded under (email, or the Jira account id when
    # the member hides their email) — what ?member= matches.
    # Verify is about the Jira creds typed in Settings: wrong ones are reported
    # even when the person is signed in some other way.
    out = {"verified": who["source"] != "none" and "error" not in who, "email": who["email"], "actor": who["actor"],
           "display_name": who["actor_name"], "source": who["source"]}
    if "error" in who:
        out["error"] = who["error"]
    return out


@app.post("/api/pipelines/init")
async def init_pipeline(request: Request, x_api_key: str = Header(default="")):
    """Create a new pipeline entry for a Jira ticket.

    This creates the state directory so the pipeline appears in the sidebar.
    Called when a user clicks 'Start Pipeline' from the search bar.
    """
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Request body required")

    jira_id = body.get("jira_id", "").strip().upper()
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    # Check if pipeline already exists
    existing_ids = _scan_jira_ids()
    if jira_id in existing_ids:
        return {"status": "existing", "jira_id": jira_id, "message": "Pipeline already exists"}

    # Create state directory — this makes the pipeline appear in the sidebar
    state_dir = _state_dir(jira_id)
    state_dir.mkdir(parents=True, exist_ok=True)

    # Write initial pipeline_state.yaml
    project_id = _infer_project(jira_id)
    state_file = state_dir / "pipeline_state.yaml"
    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, project_id)
    owner = await asyncio.to_thread(_owner_identity, request, x_api_key, who)

    def _init(_data):
        state = {
            "jira_id": jira_id,
            "project": project_id,
            "created": datetime.now(timezone.utc).isoformat(),
            "updated": datetime.now(timezone.utc).isoformat(),
            "phases": {
                "stp": {"status": "not_started"},
                "std": {"status": "not_started"},
                "codegen": {"status": "not_started"},
            },
        }
        _pin_owner(state, owner)  # whoever starts a ticket owns its work
        return state

    _atomic_yaml_update(state_file, _init)

    _slack_pipeline_event(jira_id, "Pipeline initialized", f"Project: {project_id}")

    return {"status": "created", "jira_id": jira_id, "project_id": project_id}


# ---------------------------------------------------------------------------
# Pipeline Run API — execute a phase via Claude AI
# ---------------------------------------------------------------------------

_VALID_PHASES = ["stp", "stp_review", "stp_refine", "std", "std_review", "std_refine", "codegen"]
# "Request changes": a *_refine run re-works its parent document, which is only
# safe while nothing downstream was built from it yet.
_REFINE_PARENT = {"stp_refine": "stp", "std_refine": "std"}
_REFINE_DOWNSTREAM = {"stp": ("std", "STD was already generated from this STP — reset from STD "
                                     "before requesting STP changes"),
                      "std": ("codegen", "Tests were already generated from this STD — reset from "
                                         "Test Generation before requesting STD changes")}
# "Re-run review": re-reviews the document as it is now (e.g. after an edit).
_REVIEW_PARENT = {"stp_review": "stp", "std_review": "std"}


def _refuse_if_downstream_built(jira_id: str, doc: str) -> None:
    """409 when something downstream was already built from `doc` (stp|std):
    changing the document (refine, edit) would leave that silently out of date.
    The state file when there is one (a CLI run may be mid-flight); otherwise
    the detail route infers status from the artifact alone, which the
    deliverable check covers."""
    if _downstream_built(jira_id, doc):
        raise HTTPException(409, _REFINE_DOWNSTREAM[doc][1])


def _downstream_built(jira_id: str, doc: str) -> bool:
    """Something was already built from `doc` (an STD from the STP, tests from
    the STD), or is being built."""
    downstream = _REFINE_DOWNSTREAM[doc][0]
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    ds_status = ((_read_state(state_file)["phases"].get(downstream) or {}).get("status")
                 if state_file.exists() else None)
    return bool(_phase_deliverable_exists(jira_id, downstream)
                or ds_status in ("completed", "in_progress", "awaiting_approval"))


def _drop_gate_decision(jira_id: str, doc: str) -> bool:
    """Drop the approve/reject decision on `doc` (stp|std) — both keys, as
    reset_pipeline does — once the document it was made on no longer exists in
    that form. True if there was one."""
    return qf_pr.drop_gate_decision(_state_dir(jira_id) / "approvals.yaml", doc,
                                    write=_atomic_write_text)  # drops the state caches too


def _refresh_doc_review(phases: dict, jira_id: str, doc: str, ts: str) -> None:
    """A review of `doc` just finished (a re-review, or a refine's closing one):
    the document's verdict is that review's, and it is no longer stale."""
    doc_data = phases.get(doc)
    if not isinstance(doc_data, dict):
        doc_data = phases[doc] = {"status": "completed"}
    review = _artifact_path(jira_id, f"{doc}_review")
    if review.exists():
        doc_data["verdict"] = _extract_verdict_from_md(review)
    # The counts came from the previous review and nothing here re-parses
    # them — "APPROVED · 5 major" would read as a lie.
    doc_data.pop("findings", None)
    doc_data["reviewed_ts"] = ts
    doc_data["review_stale"] = False

# ---------------------------------------------------------------------------
# Background phase execution — avoids HTTP gateway timeouts
# ---------------------------------------------------------------------------
_running_tasks: dict[str, dict] = {}  # key: "jira_id/phase" → {status, result, error, started}
_tasks_lock = threading.Lock()
_TASK_RESULT_TTL = 600  # seconds — auto-clean completed/failed results after 10 min
try:
    _MAX_CONCURRENT_RUNS = max(1, int(os.environ.get("QF_MAX_CONCURRENT_RUNS", "2")))
except ValueError:  # a typo must not crash import; 0 would refuse every run
    _MAX_CONCURRENT_RUNS = 2
if run_agent.agents():  # a run container takes one run at a time
    _MAX_CONCURRENT_RUNS = min(_MAX_CONCURRENT_RUNS, len(run_agent.agents()))
_tickets_in_maintenance: set[str] = set()  # a reset/delete/upload is rewriting these right now


def _refuse_if_ticket_running(jira_id: str) -> None:
    """409 while any phase of `jira_id` is running. Caller holds _tasks_lock.

    Every phase of a ticket writes the same outputs/{id}/ tree and the same
    pipeline_state.yaml, so a second member's run, reset, delete or upload on
    that ticket would clobber the first run mid-flight."""
    if jira_id in _tickets_in_maintenance:
        raise HTTPException(409, f"{jira_id} is being reset, deleted or uploaded right now "
                                 "— try again in a moment.")
    for k, v in _running_tasks.items():
        if k.startswith(f"{jira_id}/") and v.get("status") == "running":
            raise HTTPException(409, f"{jira_id} has a {k.split('/', 1)[1]} run in progress "
                                     "— wait for it to finish, then try again.")


@contextlib.contextmanager
def _ticket_maintenance(jira_id: str):
    """Hold `jira_id` for a reset/delete/upload: 409 if a run holds it, and a
    run that tries to start meanwhile gets 409 too (check and claim share one
    lock acquisition, so nothing slips in between)."""
    with _tasks_lock:
        _refuse_if_ticket_running(jira_id)
        _tickets_in_maintenance.add(jira_id)
    try:
        yield
    finally:
        with _tasks_lock:
            _tickets_in_maintenance.discard(jira_id)


def _generate_wrote_nothing(jira_id: str) -> bool:
    """After "Generate a new STP": True when the run left the STP it was to
    replace, or pulled the team's in again. The record saying it is the team's
    is then put back, so the page and Push to PR keep treating it as theirs."""
    stp, source = _artifact_path(jira_id, "stp"), _artifact_path(jira_id, "stp_source")
    if source.exists():
        return True
    before = _latest_previous(stp)
    if not before or before.read_bytes() != stp.read_bytes():
        return False
    kept = before.parent / source.name
    if kept.exists():
        shutil.copy2(kept, source)
    return True


def _run_phase_background(jira_id: str, phase: str, model: str = "",
                          request_id: str | None = None, creds: dict | None = None,
                          runtime: str | None = None, actor: str = "-", rereview: bool = False,
                          generate: bool = False):
    """Execute a pipeline phase in a background thread.

    request_id is the id of the request that started this run: contextvars do
    not cross a thread boundary, so without re-setting it here every log line
    this thread emits is uncorrelated to the click that caused it (OBS-01-F2).

    creds carries the clicking user's own Jira/GitHub/Cursor/Codex/Vertex identity
    (never logged, never persisted — see run_pipeline_phase) so a shared dashboard
    still attributes each run to the person who triggered it, not one server
    token. runtime selects the backend ("claude" | "cursor" | "codex" | "enmaas"); absent
    or unknown means _RUNNER_DEFAULT_RUNTIME.
    actor is the clicking user (_resolve_actor) for the request_changes audit
    row a completed *_refine run writes — there is no request in this thread.
    rereview: a *_refine on a document edited since its last review (decided at
    accept time by the run route) — the command re-reviews before fixing."""
    if request_id:
        _request_id_ctx.set(request_id)
    if runtime not in _RUNTIMES:
        runtime = _RUNNER_DEFAULT_RUNTIME
    key = f"{jira_id}/{phase}"
    error_msg = ""
    run_started = time.time()
    try:
        # In a run container when the install has them, else in this process.
        _run_real_phase = run_agent.dispatch_phase
        # The runner shells out to the `claude`/`agent` CLI — no in-process
        # Anthropic client (and no `anthropic` dep) is ever used by it.
        if runtime == "cursor":
            default_model = _RUNNER_CURSOR_MODEL_DEFAULT
        elif runtime == "codex":
            default_model = _RUNNER_CODEX_MODEL_DEFAULT
        elif runtime == "enmaas":
            default_model = _RUNNER_ENMAAS_MODEL_DEFAULT
        else:
            default_model = _RUNNER_MODEL_DEFAULT
        # ponytail: rereview passed only when set, so run_phase stand-ins that
        # predate it keep working.
        result = _run_real_phase(model or default_model, jira_id, phase, creds=creds, runtime=runtime,
                                 isolate=_members_isolated(), **({"rereview": True} if rereview else {}),
                                 **({"generate": True} if generate else {}))

        # Update pipeline state file (atomic)
        state_file = _state_dir(jira_id) / "pipeline_state.yaml"

        # A command can exit 0 while declining to run (gate/prereq/toggle). Only
        # call it 'completed' if the deliverable is actually on disk; otherwise
        # 'blocked' so the UI shows the reason instead of a misleading green ✓.
        produced = _phase_deliverable_exists(jira_id, phase)
        if phase in _REVIEW_PARENT:
            # A re-review overwrites a review file that already existed, so
            # existence proves nothing — it must have been written by this run.
            # ponytail: 1s slack for coarse-mtime filesystems.
            review = _artifact_path(jira_id, phase)
            produced = review.exists() and review.stat().st_mtime >= run_started - 1
        if generate and produced and _generate_wrote_nothing(jira_id):
            produced = False
            result = dict(result, verdict=None, output="No new STP was written: this is still the team's STP. "
                          "Generate it again. The run said: " + (result.get("output") or "nothing"))
        final_status = "completed" if produced else "blocked"

        def _mark_completed(state):
            if not state:
                state = {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
            phase_data = {"status": final_status, "output": result.get("output", "")}
            if result.get("verdict"):
                phase_data["verdict"] = result["verdict"]
            # Persist the run's cost/token/latency (from the CLI result event) so a
            # per-run cost record exists — nothing captured this before.
            usage = {k: v for k, v in (result.get("usage") or {}).items() if v is not None}
            if usage:
                phase_data["usage"] = usage
            # Persist whatever model actually ran: the explicit override (UI model
            # picker) if one was passed, else the model the runner parsed off the
            # stream's init event — the CLI can silently downgrade a requested
            # model, so "no override" must not mean "no model recorded".
            actual_model = model or result.get("model")
            if actual_model:
                phase_data["model"] = actual_model
            if result.get("lsp") is not None:
                phase_data["lsp"] = result["lsp"]
            phase_data["skill_version"] = _compute_skill_version()
            phase_data["finished_ts"] = datetime.now(timezone.utc).isoformat()
            _record_phase_result(state.setdefault("phases", {}), phase, phase_data)

            # A refine rewrote the parent document and re-reviewed it: the parent's
            # verdict is the new review's, not the one the Approve card last showed.
            # A re-review changes only the verdict, so the gate decision stays.
            parent = _REFINE_PARENT.get(phase) or _REVIEW_PARENT.get(phase)
            if parent and final_status == "completed":
                _refresh_doc_review(state["phases"], jira_id, parent, phase_data["finished_ts"])
                if phase in _REFINE_PARENT:
                    state["phases"][parent]["refined_ts"] = phase_data["finished_ts"]

            # Generation checksums — sha256 (first 16 hex) of every test file this
            # completed codegen run produced, keyed by the same relpath the PR push
            # uses. Lets the dashboard prove which committed tests came from which
            # run, independent of git history.
            if phase == "codegen" and final_status == "completed":
                try:
                    file_groups = _collect_pr_files(jira_id)
                    checksums = {
                        item["path"]: hashlib.sha256(item["content"].encode()).hexdigest()[:16]
                        for item in file_groups.get("primary", []) + file_groups.get("tier2", [])
                    }
                    if checksums:
                        state["generation_checksums"] = checksums
                except Exception:
                    logger.exception("generation checksum computation failed for %s", jira_id)

            state["updated"] = datetime.now(timezone.utc).isoformat()
            return state

        _atomic_yaml_update(state_file, _mark_completed)

        parent = _REFINE_PARENT.get(phase)
        if parent and final_status == "completed":
            # The signed-off document no longer exists in the form that was signed
            # off, so the gate decision goes (both keys, as reset_pipeline does).
            # Only here, on success: a failed refine leaves the old decision intact.
            dropped = _drop_gate_decision(jira_id, parent)
            _audit("request_changes", actor, jira_id=jira_id, phase=phase,
                   verdict=_extract_verdict_from_md(_artifact_path(jira_id, f"{parent}_review")),
                   approval_dropped=dropped)

        _slack_pipeline_event(jira_id, f"{phase.replace('_', ' ').title()} {final_status}",
                              f"Verdict: {result.get('verdict', 'N/A')}")

        with _tasks_lock:
            _running_tasks[key] = {
                "status": final_status,
                "_finished": time.time(),
                "result": {
                    "phase": phase,
                    "jira_id": jira_id,
                    "output": result.get("output", ""),
                    "verdict": result.get("verdict"),
                    "progress": result.get("progress", []),
                },
            }
        logger.info(f"Phase {phase} for {jira_id} finished: {final_status}")

    except Exception as e:
        _pipeline_run_failures[phase] += 1
        logger.error(f"Pipeline error for {jira_id}/{phase}: {e}")
        if generate:
            try:
                _generate_wrote_nothing(jira_id)  # still the team's STP: say so again
            except OSError:
                logger.exception("Could not put the import record back for %s", jira_id)
        # Write error to state file so UI can show it (atomic)
        state_file = _state_dir(jira_id) / "pipeline_state.yaml"
        error_msg = str(e)[:500]

        def _mark_failed(state):
            if not state:
                state = {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
            phase_data = {"status": "failed", "error": error_msg}
            if _request_id_ctx.get():
                phase_data["request_id"] = _request_id_ctx.get()
            if model:
                phase_data["model"] = model
            phase_data["skill_version"] = _compute_skill_version()
            phase_data["finished_ts"] = datetime.now(timezone.utc).isoformat()
            _record_phase_result(state.setdefault("phases", {}), phase, phase_data)
            state["updated"] = datetime.now(timezone.utc).isoformat()
            return state

        # The error path must never raise: an unwritable state dir used to kill
        # this thread here, leaving _running_tasks[key] "running" forever — the
        # phase could never be re-run and the TTL prune only reaps terminal rows.
        try:
            _atomic_yaml_update(state_file, _mark_failed)
        except Exception:
            logger.exception("Could not persist failure for %s/%s", jira_id, phase)

        with _tasks_lock:
            _running_tasks[key] = {"status": "failed", "_finished": time.time(), "error": error_msg,
                                   "request_id": _request_id_ctx.get()}

    finally:
        # Last resort: whatever happened above, the task must not stay "running".
        with _tasks_lock:
            if _running_tasks.get(key, {}).get("status", "running") == "running":
                _pipeline_run_failures[phase] += 1
                _running_tasks[key] = {
                    "status": "failed", "_finished": time.time(),
                    "error": error_msg or f"Phase {phase} ended without a terminal status",
                    "request_id": _request_id_ctx.get(),
                }


@app.get("/api/models")
async def get_runner_models():
    """Models offered in the dashboard run picker, keyed by runtime. Claude's
    empty default value = inherit the `claude` session model (the safe
    default); Cursor and Codex have usable defaults. Configure Claude's list
    via QF_RUNNER_MODELS/QF_RUNNER_MODEL, Cursor's list via
    QF_RUNNER_CURSOR_MODELS, and Codex's list via QF_RUNNER_CODEX_MODELS.

    ponytail: shape changed from the old flat {default,models} to
    {claude:{...}, cursor:{...}, codex:{...}} — the only consumer is ui/index.html's
    loadRunnerModels(), updated in the same change; no versioned/legacy
    response needed for a single first-party caller.

    default_runtime is the runtime a person gets until they pick one in
    Settings (QF_RUNNER_DEFAULT_RUNTIME, "codex" unless set)."""
    cursor_labels = {mid: _CURSOR_MODEL_LABELS[mid]
                     for mid in _RUNNER_CURSOR_MODELS if mid in _CURSOR_MODEL_LABELS}
    return {
        "default_runtime": _RUNNER_DEFAULT_RUNTIME,
        "claude": {
            "default": _RUNNER_MODEL_DEFAULT,
            "models": _RUNNER_MODELS,
            "labels": {mid: _CLAUDE_MODEL_LABELS[mid]
                        for mid in _RUNNER_MODELS if mid in _CLAUDE_MODEL_LABELS},
        },
        "cursor": {
            "default": _RUNNER_CURSOR_MODEL_DEFAULT,
            "models": _RUNNER_CURSOR_MODELS,
            "labels": cursor_labels,
            # True when this process has CURSOR_API_KEY (local .env). Does
            # not reveal the key. Lets a laptop dashboard run Cursor without a
            # second paste into Settings; a shared deployment leaves this
            # false so each person still pastes their own key.
            "env_key": bool(os.environ.get("CURSOR_API_KEY")),
        },
        "codex": {
            "default": _RUNNER_CODEX_MODEL_DEFAULT,
            "models": _RUNNER_CODEX_MODELS,
            "labels": {mid: _CODEX_MODEL_LABELS[mid]
                        for mid in _RUNNER_CODEX_MODELS if mid in _CODEX_MODEL_LABELS},
            "env_key": bool(os.environ.get("CODEX_API_KEY")),
        },
        "enmaas": {
            "default": _RUNNER_ENMAAS_MODEL_DEFAULT,
            "models": _RUNNER_ENMAAS_MODELS,
            "labels": {mid: _ENMAAS_MODEL_LABELS[mid]
                        for mid in _RUNNER_ENMAAS_MODELS if mid in _ENMAAS_MODEL_LABELS},
            "env_key": bool(os.environ.get("ENMAAS_KEY")),
        },
    }


def _run_identity(body: dict) -> tuple[str, str, dict]:
    """(runtime, model, creds) a run was asked for with, or a 400 naming what
    the person still has to paste in Settings."""
    # Runtime selector: exactly "claude" | "cursor" | "codex" | "enmaas" — no
    # case-folding, this is a value match, not free text. Anything
    # absent/empty/unrecognized silently falls back to the server default
    # (QF_RUNNER_DEFAULT_RUNTIME, "codex" unless set) — never a 400 for this field.
    runtime = body.get("runtime")
    if runtime not in _RUNTIMES:
        runtime = _RUNNER_DEFAULT_RUNTIME

    # The Vertex-availability gate only applies to the Claude runtime — Cursor
    # brings its own per-user credential (cursor_api_key below) and has no
    # server-side "configured" state to check.
    gcp_adc = (body.get("gcp_adc") or "").strip()
    gcp_project = (body.get("gcp_project") or "").strip()
    gcp_region = (body.get("gcp_region") or "").strip()
    if runtime == "claude":
        if not _claude_available():  # server misconfig, not a user problem
            raise HTTPException(503, "Claude AI not configured. Set ANTHROPIC_VERTEX_PROJECT_ID or ANTHROPIC_API_KEY.")
        # "Nobody uses my key": on a Vertex-backed server every Claude run
        # carries the clicking user's OWN credential, or it does not run. There
        # is deliberately no fallback to the pod's GOOGLE_APPLICATION_CREDENTIALS
        # — a silent fallback is how this ends up 100% deployed and 0% effective.
        if _VERTEX_PROJECT and not gcp_adc:
            raise HTTPException(400, "Paste your Vertex credential in Settings "
                                     "(gcloud auth application-default login).")
        # The credential says who you are; the project says whose quota and bill
        # the call lands on. Both must be the clicking user's own, or a shared
        # server silently spends one person's Vertex budget for everybody.
        if _VERTEX_PROJECT and _members_isolated() and not gcp_project:
            raise HTTPException(400, "Set your Vertex project id in Settings "
                                     "(gcloud projects list — it is your own "
                                     "project, not a shared one).")
    elif runtime == "cursor" and _members_isolated() and not (body.get("cursor_api_key") or "").strip():
        # Same "nobody uses my key" rule as Vertex above, for the other runtime.
        # A multi-user server (API key or SSO on) must never let a blank
        # key fall through to the process's own CURSOR_API_KEY — that is how
        # one person's Cursor quota silently becomes everyone's. A single-user
        # laptop dashboard (no auth) keeps the .env convenience.
        raise HTTPException(400, "Paste your Cursor API key in Settings "
                                 "(cursor.com -> Dashboard -> API Keys).")
    elif runtime == "codex" and _members_isolated() and not (body.get("codex_api_key") or "").strip():
        raise HTTPException(400, "Paste your OpenAI API key in Settings for the Codex runtime.")
    elif runtime == "enmaas" and _members_isolated() and not (body.get("enmaas_api_key") or "").strip():
        raise HTTPException(400, "Paste your EnMaaS key in Settings for the EnMaaS runtime "
                                 "(Atlas onboarding, see source.redhat.com EnMaaS).")
    # Same rule for the MCP identity. The runner strips the pod's own
    # JIRA_*/GITHUB_* on a multi-user server, so a blank field here would run
    # with no identity at all. The route only accepts Jira ids, so every
    # dashboard run is Jira-sourced (a GitHub-issue project has no run button).
    if _members_isolated():
        if not (body.get("jira_username") or "").strip() or not (body.get("jira_token") or "").strip():
            raise HTTPException(400, "Paste your Jira email and API token in Settings "
                                     "(id.atlassian.com -> Security -> API tokens).")
        if not (body.get("github_token") or "").strip():
            raise HTTPException(400, "Paste your GitHub token in Settings "
                                     "(github.com -> Settings -> Developer settings -> Tokens).")

    # Optional model override from the UI picker ("" = backend default / inherit
    # session). When an allowlist is configured, reject anything not on it so a
    # bad id can't make the CLI exit 1.
    model = body.get("model", "") or ""
    if runtime == "cursor" and model == "grok-4.6":
        # Old picker id; Cursor CLI wants cursor-grok-4.6-high.
        model = _RUNNER_CURSOR_MODEL_DEFAULT
    if runtime == "cursor":
        allowed_models = _RUNNER_CURSOR_MODELS
    elif runtime == "codex":
        allowed_models = _RUNNER_CODEX_MODELS
    elif runtime == "enmaas":
        allowed_models = _RUNNER_ENMAAS_MODELS
    else:
        allowed_models = _RUNNER_MODELS
    if model and allowed_models and model not in allowed_models:
        raise HTTPException(400, f"Model not allowed: {model!r}. Allowed: {allowed_models}")

    # Per-user Jira/GitHub/Cursor identity for this run, same trust boundary as
    # push-PR's github_token: browser-stored, sent only for this request,
    # never logged or written to any state file. Empty is refused above on a
    # multi-user server; a single-user laptop dashboard falls back to its .env.
    # cursor_api_key follows this pattern exactly (frozen decision 2) — never
    # a server-side default, never persisted.
    creds = {
        "jira_username": (body.get("jira_username") or "").strip(),
        "jira_token": (body.get("jira_token") or "").strip(),
        "github_token": (body.get("github_token") or "").strip(),
        "cursor_api_key": (body.get("cursor_api_key") or "").strip(),
        "codex_api_key": (body.get("codex_api_key") or "").strip(),
        "enmaas_api_key": (body.get("enmaas_api_key") or "").strip(),
        # Google ADC JSON (holds a refresh token). Same rules as the tokens
        # above and then some: it lives only in this dict for the life of one
        # run, reaches the CLI as a 0600 per-run file, and is never logged,
        # echoed in an error detail, or written to pipeline_state.yaml.
        "gcp_adc": gcp_adc,
        "gcp_project": gcp_project,
        "gcp_region": gcp_region,
    }
    return runtime, model, creds


@app.post("/api/pipelines/{jira_id}/run/{phase}")
async def run_pipeline_phase(jira_id: str, phase: str, request: Request, x_api_key: str = Header(default="")):
    """Start a pipeline phase in the background. Returns immediately."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)

    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID: {jira_id}")
    if phase not in _VALID_PHASES:
        raise HTTPException(400, f"Unknown phase: {phase}. Valid: {_VALID_PHASES}")

    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}

    # Reviewer notes for "Request changes" — free text the refine command reads
    # from a file (never argv). Meaningless for any other phase, so ignored there.
    feedback = ""
    if phase in _REFINE_PARENT:
        feedback = body.get("feedback")
        if feedback is None:
            feedback = ""
        if not isinstance(feedback, str):
            raise HTTPException(400, "Reviewer notes must be a string")
        feedback = feedback.strip()
        if len(feedback) > 8000:
            raise HTTPException(400, "Reviewer notes are too long (max 8000 characters)")

    runtime, model, creds = _run_identity(body)

    # Check feature toggles — block disabled phases
    project_id = _infer_project(jira_id)
    toggles = _load_project_toggles(project_id)
    toggle_map = {"stp": "stp_generation", "std": "std_generation",
                  "stp_refine": "stp_review", "std_refine": "std_review",
                  "stp_review": "stp_review", "std_review": "std_review"}
    toggle_key = toggle_map.get(phase)
    if toggle_key and not toggles.get(toggle_key, True):
        raise HTTPException(400, f"Phase '{phase}' is disabled for project '{project_id}' (toggle: {toggle_key}=false)")

    parent = _REFINE_PARENT.get(phase)
    doc = parent or _REVIEW_PARENT.get(phase)
    if doc and not _phase_artifact_exists(jira_id, doc):
        raise HTTPException(409, f"Run {doc.upper()} first")
    if parent:
        # A review leaves the document as it is, so only a refine is refused here.
        _refuse_if_downstream_built(jira_id, parent)
    # Edited since its last review: the refine must re-review first, or it fixes
    # against findings about text that no longer exists.
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    rereview = bool(parent and state_file.exists()
                    and (_read_state(state_file)["phases"].get(parent) or {}).get("review_stale") is True)
    # "Generate a new STP" where the team already has one: /stp-builder
    # --generate, never the import. Like a refine, refused once an STD was
    # built from the imported STP.
    generate = phase == "stp" and body.get("generate") is True
    if generate:
        _refuse_if_downstream_built(jira_id, "stp")

    # This auto-approve existed because the dashboard flow once had no review
    # step, so a pending gate had no way to be unblocked from here. Both halves
    # of that premise are gone: the chained builders run real reviews
    # (/stp-builder and /std-builder auto-chain review + refine), and the
    # detail view renders an Approve/Reject card on awaiting_approval phases.
    # The human decision is therefore the DEFAULT now; set
    # QF_DASHBOARD_AUTOAPPROVE=on|true|1 to restore the old wave-through for
    # review-less demo flows. A spurious entry is ignored when the project
    # isn't gated. Approvals share the canonical path (_state_dir) the CLI
    # subprocess reads.
    _autoapprove_enabled = os.environ.get(
        "QF_DASHBOARD_AUTOAPPROVE", "").lower() in ("on", "true", "1")
    _autoapprove_gate = {"std": "stp_review", "codegen": "std_review"}.get(phase)
    if _autoapprove_gate and _autoapprove_enabled:
        _approvals = _read_approvals(jira_id)
        if _autoapprove_gate not in _approvals:
            _approvals[_autoapprove_gate] = {
                "status": "approved",
                "reviewer": "dashboard (auto)",
                "comment": "Auto-approved: dashboard run has no review step.",
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _write_approvals(jira_id, _approvals)

            # Keep pipeline_state consistent with the approval we just wrote —
            # previously the review phase stayed "pending" forever while
            # approvals.yaml said "approved", and the two files contradicted
            # each other about whether a review happened. "skipped" is the
            # honest status: the gate was waved through, no review ran.
            def _mark_gate_skipped(state):
                if not state:
                    state = {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
                gate_phase = state.setdefault("phases", {}).setdefault(_autoapprove_gate, {})
                # Never clobber a review that actually ran.
                if gate_phase.get("status") in (None, "", "pending"):
                    gate_phase["status"] = "skipped"
                    gate_phase["output"] = "Auto-approved by dashboard Run — no review was performed."
                state["updated"] = datetime.now(timezone.utc).isoformat()
                return state

            _atomic_yaml_update(_state_dir(jira_id) / "pipeline_state.yaml", _mark_gate_skipped)

    # Who clicked: verified server-side from the member's own Jira creds (or SSO)
    # — in a thread, because a cold cache means one HTTP call to Jira.
    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, project_id)
    owner = await asyncio.to_thread(_owner_identity, request, x_api_key, who)

    key = f"{jira_id}/{phase}"
    # Atomic check-and-set: check + registration in ONE lock acquisition, so two
    # concurrent clicks can't both pass the running-check and spawn two `claude`
    # subprocesses (the old code released the lock for a YAML write in between).
    with _tasks_lock:
        existing = _running_tasks.get(key)
        if existing and existing.get("status") == "running":
            return {"status": "already_running", "phase": phase, "jira_id": jira_id}
        _refuse_if_ticket_running(jira_id)
        # ponytail: a global count on one pod, where every run shares one UID
        # and 2 CPU / 4Gi. Ceiling: runs never scale past this pod; the upgrade
        # path is one Kubernetes Job per run.
        running = sum(1 for v in _running_tasks.values() if v.get("status") == "running")
        if running >= _MAX_CONCURRENT_RUNS:
            raise HTTPException(429, f"{running} runs already in progress on this dashboard "
                                     "— try again when one finishes")
        _running_tasks[key] = {"status": "running", "started": datetime.now(timezone.utc).isoformat(),
                               "actor": who["actor"]}

    actor = who["actor"]
    if parent:
        # Written only now that the run is reserved: a refused request must not
        # leave notes behind for the next refine. Blank removes the file, so a
        # previous request's notes are never re-applied.
        notes = OUTPUTS / jira_id / "reviews" / f"{jira_id}_{parent}_feedback.md"
        try:
            # The pre-refine document, for "What changed" once the run finishes.
            _snapshot_to_previous(_artifact_path(jira_id, parent),
                                  datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
            # Notes other reviewers added since the last refine (Add note, Pull PR
            # comments) go into this run too, then the queue starts empty.
            qf_pr.take_notes(_pending_notes_path(jira_id, parent), notes,
                             qf_pr.note_block(actor, feedback) if feedback else "",
                             write=_atomic_write_text)
        except OSError:
            logger.exception("Could not snapshot the document or save reviewer notes for %s/%s",
                             jira_id, phase)
            with _tasks_lock:
                _running_tasks.pop(key, None)
            raise HTTPException(500, "Could not save reviewer notes — try again")
    if generate:
        # The team's STP stays in "What changed" (a copy into .previous-<ts>/), so the
        # new one can be compared with it; its import record goes, or the ticket
        # would keep saying the STP is the team's own.
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        try:
            if _artifact_path(jira_id, "stp").exists():
                _snapshot_to_previous(_artifact_path(jira_id, "stp"), ts)
            if _artifact_path(jira_id, "stp_source").exists():
                _archive_to_previous(_artifact_path(jira_id, "stp_source"), ts)
        except OSError:
            logger.exception("Could not set the imported STP aside for %s", jira_id)
            with _tasks_lock:
                _running_tasks.pop(key, None)
            raise HTTPException(500, "Could not set the imported STP aside — try again")

    # Mark as in_progress in state file immediately (atomic)
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"

    def _mark_in_progress(state):
        if not state:
            state = {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
        # Archive the outgoing terminal result (if any) here — this is the
        # moment it's about to be overwritten. Doing it in _mark_completed/
        # _mark_failed instead is too late: by the time the background thread
        # writes its result, THIS write has already replaced the prior
        # completed/failed entry with "in_progress", so it would never look
        # terminal to _record_phase_result.
        # started_ts pairs with the finished_ts written on completion, so
        # phase_durations can use a real measured elapsed time instead of
        # inferring one from artifact file mtimes.
        _record_phase_result(
            state.setdefault("phases", {}),
            phase,
            {"status": "in_progress", "started_ts": datetime.now(timezone.utc).isoformat(),
             "actor": who["actor"], "actor_name": who["actor_name"]},
        )
        if "owner" not in state:
            _pin_owner(state, owner)  # an unowned ticket becomes its first named runner's
        state["updated"] = datetime.now(timezone.utc).isoformat()
        return state

    try:
        _atomic_yaml_update(state_file, _mark_in_progress)
        thread = threading.Thread(
            target=_run_phase_background,
            args=(jira_id, phase, model),
            # Read here, in the request's context — the thread's own context is empty.
            kwargs={"request_id": _request_id_ctx.get(), "creds": creds, "runtime": runtime,
                    "actor": actor, "rereview": rereview, "generate": generate},
            daemon=True,
        )
        thread.start()
    except Exception:
        # Roll back the reservation so a transient failure here doesn't leave the
        # phase permanently "running" (which would block every future click).
        with _tasks_lock:
            _running_tasks.pop(key, None)
        raise

    _audit("run_phase", who["actor"], jira_id=jira_id, phase=phase, runtime=runtime, source=who["source"])
    logger.info(f"Started phase {phase} for {jira_id} in background")
    return {"status": "started", "phase": phase, "jira_id": jira_id}


def _live_progress(jira_id: str, phase: str) -> dict:
    """Tool names the running phase has emitted so far, for the Running... line.

    The runner streams the CLI's stream-json to a known file while the phase
    runs (pipeline_runner.progress_path), so this is a plain tail — no IPC, no
    extra state. Best-effort: a missing/short file just means "no steps yet",
    never an error on a status poll.

    ponytail: re-parses the whole file each poll. It is one run's event stream
    (tens of KB); switch to an offset read if a phase ever writes enough to
    make this show up in a profile.
    """
    try:
        from pipeline_runner import _parse_stream
        live_usage = run_agent.live_usage  # asks the run's own container when it has one
        raw = run_agent.progress_text(jira_id, phase) or ""  # from the run's container while it runs there
        steps, _, _, model = _parse_stream(raw)
        live = live_usage(jira_id, phase, raw)
    except Exception:
        return {}
    out: dict = {}
    if steps:
        out["steps"] = steps[-12:]
        out["step_count"] = len(steps)
    if model or live.get("model"):
        out["model"] = model or live.get("model")
    # Running spend so far (list-price estimate; the recorded cost replaces it
    # when the phase ends). Absent until the first model call finishes.
    if live.get("tokens"):
        out["live_usage"] = {"cost_usd": live.get("cost_usd"), "tokens": live["tokens"]}
    return out


@app.get("/api/pipelines/{jira_id}/runs/{phase}/log")
def get_run_log(jira_id: str, phase: str, raw: bool = False):
    """What the latest run of a step did (#223): a readable transcript of its
    commands, tool calls, results and messages, or with raw=1 the stream itself.
    The stream is rewritten on each run, so this is always the latest run.
    Secrets are redacted again here: a running step's stream isn't yet."""
    if phase not in _VALID_PHASES:
        raise HTTPException(400, f"Unknown phase: {phase}. Valid: {_VALID_PHASES}")
    if _safe_path_segment(jira_id) != jira_id:
        raise HTTPException(400, "Invalid ticket id")
    stream = run_agent.progress_text(jira_id, phase, OUTPUTS)  # a running step's from its run container
    if stream is None:
        raise HTTPException(404, f"No run log for {jira_id} {phase}: it has not run on this dashboard, "
                                 "or ran before run logs were kept.")
    from pipeline_runner import _redact_secrets, render_stream
    stream = _redact_secrets(stream)
    if raw:
        return PlainTextResponse(stream, headers={
            "Content-Disposition": f'inline; filename="{jira_id}-{phase}.jsonl"'})
    return PlainTextResponse(f"# {jira_id} {phase}: the latest run's log\n\n" + render_stream(stream))


@app.get("/api/pipelines/{jira_id}/run/{phase}/status")
async def get_phase_run_status(jira_id: str, phase: str):
    """Poll for background phase execution status."""
    key = f"{jira_id}/{phase}"
    with _tasks_lock:
        task = _running_tasks.get(key)
        # Prune stale completed/failed results while holding the lock
        now = time.time()
        stale = [k for k, v in _running_tasks.items()
                 if v.get("status") in ("completed", "failed", "blocked")
                 and now - v.get("_finished", now) > _TASK_RESULT_TTL]
        for k in stale:
            _running_tasks.pop(k, None)
    if not task:
        return {"status": "idle", "phase": phase, "jira_id": jira_id}
    # Terminal results stay until the TTL prune above, not the first read: a
    # second tab or another member polling the same run must see it finish.
    if task["status"] in ("completed", "blocked"):
        return {"status": task["status"], **task.get("result", {})}
    if task["status"] == "failed":
        return {"status": "failed", "phase": phase, "jira_id": jira_id, "error": task.get("error", "Unknown error"),
                "request_id": task.get("request_id")}
    return {"status": "running", "phase": phase, "jira_id": jira_id,
            **_live_progress(jira_id, phase)}


# Fix the review bot's comments: the review loop for one ticket, as the person
# who clicked. Their credentials stay in this process's memory until it ends.
# ponytail: in memory, so a restart ends it and the person clicks again.
_bot_loops: dict[str, dict] = {}  # jira_id -> {running, text, until, actor, stop}
_BOT_LOOP_MAX = timedelta(hours=24)
_BOT_LOOP_MIN_WAIT = 30  # seconds


def _bot_loop_round(jira_id: str, info: dict, plan: dict, model: str, runtime: str, creds: dict, actor: str) -> bool:
    """One refine with the PR's comments, run and recorded like Request changes,
    then pushed and answered on the PR. The ticket must be reserved."""
    def run(_model, _key, phase, rereview=False, **_kw):
        _snapshot_to_previous(_artifact_path(jira_id, "stp"), datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
        state_file = _state_dir(jira_id) / "pipeline_state.yaml"

        def _start(state):
            state = state or {"jira_id": jira_id, "project": _infer_project(jira_id), "phases": {}}
            _record_phase_result(state.setdefault("phases", {}), phase, {
                "status": "in_progress", "started_ts": datetime.now(timezone.utc).isoformat(), "actor": actor})
            return state
        _atomic_yaml_update(state_file, _start)
        _run_phase_background(jira_id, phase, model, creds=creds, runtime=runtime, actor=actor, rereview=rereview)
        done = _read_state(state_file)["phases"].get(phase) or {}
        if done.get("status") != "completed":
            raise RuntimeError(done.get("error") or done.get("output") or "the refine did not finish")
        return done
    return pipeline_runner._address(jira_id, info, plan, model, runtime, creds["github_token"], run=run)


def _bot_loop(jira_id: str, loop: dict, model: str, runtime: str, creds: dict) -> None:
    key, end, misses = f"{jira_id}/stp_refine", datetime.now(timezone.utc) + _BOT_LOOP_MAX, 0

    class Busy(Exception):
        pass

    def address(info, plan):
        with _tasks_lock:  # the same rules as a click on Run
            try:
                _refuse_if_ticket_running(jira_id)
            except HTTPException as e:
                raise Busy(e.detail)
            if sum(1 for v in _running_tasks.values() if v.get("status") == "running") >= _MAX_CONCURRENT_RUNS:
                raise Busy("other runs are in progress")
            _running_tasks[key] = {"status": "running", "started": datetime.now(timezone.utc).isoformat(), "actor": loop["actor"]}
        loop.update(text=f"fixing {len(plan['comments'])} comment(s)", until=None)
        try:
            return _bot_loop_round(jira_id, info, plan, model, runtime, creds, loop["actor"])
        finally:
            with _tasks_lock:
                if _running_tasks.get(key, {}).get("status") == "running":  # it never got to the run
                    _running_tasks.pop(key)
    try:
        while True:
            try:
                text, until = pipeline_runner.bot_pass(jira_id, creds["github_token"], address)
                misses = 0
            except Busy as e:
                text, until = f"waiting: {e}", datetime.now(timezone.utc) + timedelta(minutes=2)
            except Exception as e:  # a GitHub blip must not end a night's wait
                misses += 1
                logger.exception("Review bot loop for %s", jira_id)
                text = "stopped: " * (misses > 3) + pipeline_runner._redact_secrets(str(e))[:300]
                until = datetime.now(timezone.utc) + timedelta(minutes=5) if misses <= 3 else None
            if until and until > end:
                text, until = "stopped after 24 hours; start it again to go on", None
            loop.update(text=text, until=until.isoformat() if until else None)
            if not until:
                break
            if loop["stop"].wait(max(_BOT_LOOP_MIN_WAIT, (until - datetime.now(timezone.utc)).total_seconds())):
                loop["text"] = f"stopped by {loop['stopped_by']}"
                break
        _slack_pipeline_event(jira_id, "Review bot loop ended", loop["text"])
    finally:
        loop.update(running=False, until=None)


@app.post("/api/pipelines/{jira_id}/bot-loop")
async def start_bot_loop(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Work through the review bot's comments on the ticket's PR until it has
    none: fix, answer, wait for its next review, then take the PR out of draft."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    _pr_target(jira_id)
    if not review_bots(ROOT, jira_id):
        raise HTTPException(409, "This project lists no review bot (pr_review_bots in its project.yaml)")
    if not _load_project_toggles(_infer_project(jira_id)).get("stp_review", True):
        raise HTTPException(400, "STP review is off for this project (stp_review)")
    if not _phase_artifact_exists(jira_id, "stp"):
        raise HTTPException(409, "Run STP first")
    _refuse_if_downstream_built(jira_id, "stp")
    runtime, model, creds = _run_identity(body)
    creds["github_token"] = creds["github_token"] or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not creds["github_token"]:
        raise HTTPException(400, "Paste your GitHub token in Settings first.")
    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, _infer_project(jira_id))
    loop = {"running": True, "text": "starting", "until": None, "actor": who["actor"], "stop": threading.Event()}
    with _tasks_lock:
        if (_bot_loops.get(jira_id) or {}).get("running"):
            raise HTTPException(409, f"Already running, started by {_bot_loops[jira_id]['actor']}")
        _bot_loops[jira_id] = loop
    # A person asked, so the count of rounds on the bot's findings starts over.
    info = _read_pr_info(jira_id)
    if info.pop("bot_rounds", None) or info.pop("bot_done", None):
        info.pop("bot_done", None)
        _write_pr_info(jira_id, info)
    threading.Thread(target=_bot_loop, args=(jira_id, loop, model, runtime, creds), daemon=True).start()
    _audit("start_bot_loop", who["actor"], jira_id=jira_id, runtime=runtime, source=who["source"])
    return {"status": "started"}


@app.get("/api/pipelines/{jira_id}/bot-loop")
def get_bot_loop(jira_id: str):
    return {k: v for k, v in (_bot_loops.get(jira_id) or {"running": False}).items() if k in ("running", "text", "until", "actor")}


@app.delete("/api/pipelines/{jira_id}/bot-loop")
async def stop_bot_loop(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Stop it: at once while it waits, after the round while it fixes."""
    await _check_identity(request, x_api_key, jira_id)
    loop = _bot_loops.get(jira_id)
    if not (loop and loop["running"]):
        raise HTTPException(404, "It is not running")
    who = await asyncio.to_thread(_resolve_actor, request, x_api_key, {}, _infer_project(jira_id))
    loop["stopped_by"] = who
    loop["stop"].set()
    _audit("stop_bot_loop", who, jira_id=jira_id)
    return {"status": "stopping"}


@app.get("/api/claude/status")
def claude_status():
    """Check if Claude AI is available for running phases.

    `available` means "this server is configured for Vertex/API", NOT "a run
    can start" — on a Vertex server each run also needs the clicking user's own
    ADC from Settings (per_user_credential), which lives in their browser and
    is unknowable from here."""
    return {
        "available": _claude_available(),
        "per_user_credential": True,
        "backend": "vertex" if _VERTEX_PROJECT else "api" if _ANTHROPIC_API_KEY else "none",
        "model": _CLAUDE_MODEL if _claude_available() else None,
        # No project id here: the pod's is the owner's personal project, and
        # each run uses the clicking user's own (see run_pipeline_phase).
        "region": _VERTEX_REGION if _VERTEX_PROJECT else None,
    }


# ---------------------------------------------------------------------------
# Output Upload API — pipeline pushes artifacts here
# ---------------------------------------------------------------------------

_LEGACY_ARTIFACT_SUBDIRS = ("stp", "std", "reviews", "go-tests", "python-tests")
# "state" is excluded — pipeline_state.yaml/pr_info.yaml are still read and
# written type-first (outputs/state/{id}/...) everywhere else in this file,
# so uploaded state files must land there too or nothing would ever read them.

# The 50 MB body cap bounds the COMPRESSED upload only; a 408 KB tar.gz of four
# 100 MB zero members wrote 400 MB. These bound what the archive expands to.
_UPLOAD_MAX_EXPANDED = 200 * 1024 * 1024  # total uncompressed bytes
_UPLOAD_MAX_MEMBERS = 5000


def _canonicalize_upload_rel(rel: Path) -> Path:
    """Rewrite a legacy type-first relative path ({sub}/{id}/...) to canonical
    JIRA-first (outputs/{id}/{sub}/...) so uploaded artifacts land where every
    read path now looks."""
    parts = rel.parts
    if len(parts) >= 2 and parts[0] in _LEGACY_ARTIFACT_SUBDIRS:
        sub, jid, *rest = parts
        return Path(jid, sub, *rest)
    return rel


def _untrusted_actors_removed(uploaded: str, prior_file: Path) -> str:
    """An uploaded pipeline_state.yaml with every `actor`/`actor_name` replaced
    by what this server already recorded for the same attempt (matched by
    phase + finished_ts, else started_ts — history entries carry only the
    former), or dropped. Attribution is only ever written by
    run_pipeline_phase from a verified identity — an upload holding the shared
    API key must not be able to name who ran something."""
    try:
        doc = yaml.safe_load(uploaded)
    except yaml.YAMLError:
        return uploaded  # unparseable: _read_state ignores it, so no actor is readable either
    if not isinstance(doc, dict) or not isinstance(doc.get("phases"), dict):
        return uploaded
    import qf_metrics

    def _key(name, entry):
        ts = entry.get("finished_ts") or entry.get("started_ts")
        return (name, str(ts)) if ts else None

    known = {}
    prior = _read_yaml(prior_file) if prior_file.is_file() else {}
    for name, phase in ((prior.get("phases") if isinstance(prior, dict) else None) or {}).items():
        if isinstance(phase, dict):
            for a in qf_metrics.phase_attempts(phase):
                if _key(name, a):
                    known[_key(name, a)] = {k: a[k] for k in ("actor", "actor_name") if k in a}
    changed = False
    for name, phase in doc["phases"].items():
        if isinstance(phase, dict):
            for a in qf_metrics.phase_attempts(phase):
                before = (a.pop("actor", None), a.pop("actor_name", None))
                a.update(known.get(_key(name, a), {}))
                changed = changed or before != (a.get("actor"), a.get("actor_name"))
    return yaml.safe_dump(doc, sort_keys=False) if changed else uploaded


def _upload_prior_state(jira_id: str, dest: Path) -> Path:
    """The state file an upload is replacing — `dest` itself, else wherever
    this ticket's state is read from today."""
    return dest if dest.is_file() else _state_dir(jira_id) / "pipeline_state.yaml"


@app.post("/api/outputs/{jira_id}")
async def upload_outputs(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Upload pipeline outputs for a Jira ticket.

    Accepts a tar.gz archive containing the outputs directory structure.
    The archive should contain paths like:
        stp/{JIRA_ID}/{JIRA_ID}_test_plan.md
        std/{JIRA_ID}/{JIRA_ID}_test_description.yaml
        reviews/{JIRA_ID}/{JIRA_ID}_stp_review.md
        go-tests/{JIRA_ID}/*_test.go
        python-tests/{JIRA_ID}/test_*.py
        state/{JIRA_ID}/pipeline_state.yaml
    """
    await _check_identity(request, x_api_key, jira_id)

    # Validate Jira ID format
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    with _ticket_maintenance(jira_id):
        content_type = request.headers.get("content-type", "")

        # Enforce max upload size (50 MB) to prevent memory exhaustion
        content_length = request.headers.get("content-length", "")
        if content_length and int(content_length) > 50 * 1024 * 1024:
            raise HTTPException(413, "Upload too large. Maximum 50 MB.")

        body = await request.body()

        if not body:
            raise HTTPException(400, "Empty request body")
        if len(body) > 50 * 1024 * 1024:
            raise HTTPException(413, "Upload too large. Maximum 50 MB.")

        # Accept tar.gz uploads
        if "application/gzip" in content_type or "application/x-tar" in content_type or "application/octet-stream" in content_type:
            try:
                with tarfile.open(fileobj=BytesIO(body), mode="r:gz") as tar:
                    # Security: validate all paths are safe before extracting
                    allowed_prefixes = ("stp/", "std/", "reviews/", "go-tests/", "python-tests/", "state/")
                    safe_members = []
                    for member in tar.getmembers():
                        # Normalize: strip leading ./
                        name = member.name.lstrip("./") if member.name.startswith("./") else member.name
                        # Block absolute paths and path traversal
                        if name.startswith("/") or ".." in name:
                            raise HTTPException(400, f"Unsafe path in archive: {name}")
                        # Skip macOS metadata, hidden files
                        basename = name.split("/")[-1]
                        if basename.startswith("._") or basename == ".DS_Store" or not name:
                            continue
                        # Only allow known output subdirectories
                        if not any(name.startswith(p) for p in allowed_prefixes):
                            continue
                        # ...and the ticket segment after that prefix must be THIS
                        # ticket. Only the prefix was validated, so a member named
                        # "stp/OTHER-9/..." uploaded for PART-1 wrote artifacts for
                        # OTHER-9. Empty = a bare directory entry ("stp/"), which
                        # extractall recreates from its files anyway.
                        ticket = name.split("/")[1] if "/" in name else ""
                        if ticket and ticket != jira_id:
                            raise HTTPException(400, f"Archive member does not belong to {jira_id}: {name}")
                        if member.size > _UPLOAD_MAX_EXPANDED:
                            raise HTTPException(413, f"Archive member too large: {name}")
                        safe_members.append(member)

                    if len(safe_members) > _UPLOAD_MAX_MEMBERS:
                        raise HTTPException(413, f"Too many files in archive. Maximum {_UPLOAD_MAX_MEMBERS}.")
                    if sum(m.size for m in safe_members) > _UPLOAD_MAX_EXPANDED:
                        raise HTTPException(413, f"Archive expands past {_UPLOAD_MAX_EXPANDED // (1024 * 1024)} MB.")

                    # Extract safe members into outputs directory
                    with tempfile.TemporaryDirectory() as tmpdir:
                        tar.extractall(tmpdir, members=safe_members, filter="data")
                        # Copy extracted files into outputs
                        import shutil
                        tmp_path = Path(tmpdir)
                        written: list[Path] = []
                        archived: list[tuple[Path, Path]] = []  # (.previous copy, dest)
                        try:
                            for item in tmp_path.rglob("*"):
                                if item.is_file():
                                    rel = item.relative_to(tmp_path)
                                    dest = OUTPUTS / _canonicalize_upload_rel(rel)
                                    # Archive existing file to .previous/ for diff
                                    if dest.exists():
                                        prev_dir = dest.parent / ".previous"
                                        prev_dir.mkdir(parents=True, exist_ok=True)
                                        shutil.copy2(dest, prev_dir / dest.name)
                                        archived.append((prev_dir / dest.name, dest))
                                    dest.parent.mkdir(parents=True, exist_ok=True)
                                    if dest.name == "pipeline_state.yaml":
                                        item.write_text(_untrusted_actors_removed(
                                            item.read_text(errors="replace"), _upload_prior_state(jira_id, dest)))
                                    shutil.copy2(item, dest)
                                    written.append(dest)
                        except OSError as e:
                            # Unwind. Previously an OSError here escaped the
                            # tarfile.TarError handler with half the tree written
                            # and the good copy already moved into .previous/.
                            for p in written:
                                p.unlink(missing_ok=True)
                            for prev, prev_dest in archived:
                                if prev.exists():
                                    shutil.move(str(prev), str(prev_dest))
                            logger.exception("Outputs upload for %s failed mid-copy; rolled back", jira_id)
                            raise HTTPException(507, f"Failed to write outputs (rolled back): {e}")

                _invalidate_state_caches()  # bulk copy bypasses _atomic_write_text
                _slack_pipeline_event(jira_id, "Pipeline outputs uploaded",
                                      f"{len(safe_members)} files")
                return {"status": "ok", "jira_id": jira_id, "message": "Outputs uploaded successfully"}
            except tarfile.TarError as e:
                raise HTTPException(400, f"Invalid tar.gz archive: {e}")

        # Accept JSON upload for single files
        elif "application/json" in content_type:
            try:
                data = await request.json()
            except Exception:
                raise HTTPException(400, "Invalid JSON body")

            file_path = data.get("path", "")
            content = data.get("content", "")
            if not file_path or not content:
                raise HTTPException(400, "JSON upload requires 'path' and 'content' fields")

            # Validate path safety
            if file_path.startswith("/") or ".." in file_path:
                raise HTTPException(400, f"Unsafe path: {file_path}")
            allowed_prefixes = ("stp/", "std/", "reviews/", "go-tests/", "python-tests/", "state/")
            if not any(file_path.startswith(p) for p in allowed_prefixes):
                raise HTTPException(400, f"Path not in allowed output directories: {file_path}")

            dest = OUTPUTS / _canonicalize_upload_rel(Path(file_path))
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.name == "pipeline_state.yaml":
                content = _untrusted_actors_removed(str(content), _upload_prior_state(jira_id, dest))
            dest.write_text(content)
            _invalidate_state_caches()
            return {"status": "ok", "jira_id": jira_id, "path": file_path}

        else:
            raise HTTPException(415, "Unsupported content type. Use application/gzip (tar.gz) or application/json")


@app.delete("/api/outputs/{jira_id}")
async def delete_outputs(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Delete all outputs for a Jira ticket. Requires API key."""
    await _check_identity(request, x_api_key, jira_id)

    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    with _ticket_maintenance(jira_id):
        # DATA-01-F11: archive instead of rmtree, the same tombstone reset_pipeline
        # already writes. Approvals, pr_info.yaml and run history are not
        # regenerable, and one click used to destroy them with no undo.
        delete_ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        deleted = []
        for subdir in ("stp", "std", "reviews", "go-tests", "python-tests", "state"):
            target = OUTPUTS / subdir / jira_id
            if target.is_dir():
                _archive_to_previous(target, delete_ts)
                deleted.append(subdir)
        # Canonical JIRA-first layout — this ticket's artifacts may live here instead.
        canonical_dir = OUTPUTS / jira_id
        if canonical_dir.is_dir():
            _archive_to_previous(canonical_dir, delete_ts)
            deleted.append(jira_id)

        if not deleted:
            raise HTTPException(404, f"No outputs found for {jira_id}")

        _invalidate_state_caches()  # archive bypasses _atomic_write_text
        _audit("delete_outputs", _resolve_actor(request, x_api_key), jira_id=jira_id,
               deleted=",".join(deleted), archived_to=f".previous-{delete_ts}")
        return {"status": "ok", "jira_id": jira_id, "deleted": deleted}


# ---------------------------------------------------------------------------
# PR Push — push test files to the team's repo (GitHub) via API, open PR
# ---------------------------------------------------------------------------

# GITHUB_TOKEN is read last but must be read: it's the name the Helm chart's
# Secret writes, and the check-run/PR-comment helpers further down already
# accept it. Without it here, a chart-installed cluster reported "no token" for
# push-PR, close-PR, org scan and bulk onboard while other GitHub calls worked.
_GITHUB_TOKEN = (
    os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    or os.environ.get("QUALITYFLOW_GIT_TOKEN", "")
    or os.environ.get("GITHUB_TOKEN", "")
)
_GITLAB_TOKEN = os.environ.get("GITLAB_PERSONAL_ACCESS_TOKEN", "") or os.environ.get("QUALITYFLOW_GIT_TOKEN", "")


def _read_pr_info(jira_id: str) -> dict | None:
    """Read PR info from state file."""
    pr_file = _state_dir(jira_id) / "pr_info.yaml"
    if pr_file.exists():
        return _read_yaml(pr_file)
    return None


def _write_pr_info(jira_id: str, info: dict) -> None:
    """Write PR info to state file."""
    state_dir = _state_dir(jira_id)
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_yaml(state_dir / "pr_info.yaml", info)


def _get_target_repo(project_id: str, tier: str = "primary") -> dict:
    """Get the target repository from project config.

    Args:
        project_id: Project ID (e.g., 'example')
        tier: 'primary' for Go/tier1 repo, 'tier2' for Python repo

    Returns dict with keys: full_name, default_branch, platform, url
    """
    repos_file = CONFIG / "projects" / project_id / "repositories.yaml"
    if not repos_file.exists():
        return {}
    repos = _read_yaml(repos_file)
    repo_key = {"tier2": "tier2_repo", "design_docs": "design_docs_repo"}.get(tier, "primary_repo")
    repo = repos.get(repo_key, {})
    if not repo:
        return {}

    url = repo.get("url", "")
    platform = "gitlab" if "gitlab" in url else "github"
    return {
        "full_name": repo.get("full_name", ""),
        "default_branch": repo.get("default_branch", "main"),
        "platform": platform,
        "url": url,
        "name": repo.get("name", ""),
        "org": repo.get("org", ""),
    }


_github_api = qf_pr.github_api


def _github_get_user(token: str) -> str:
    """Get the authenticated GitHub username."""
    result = _github_api("GET", "https://api.github.com/user", token)
    return result["login"]


def _github_resolve_fork(upstream_repo: str, token: str) -> str:
    """Find the authenticated user's fork of the upstream repo.

    Returns 'user/repo' if a fork exists, otherwise creates one.
    Falls back to upstream_repo if user has direct push access.
    """
    username = _github_get_user(token)
    repo_name = upstream_repo.split("/")[1]
    fork_full = f"{username}/{repo_name}"

    # Check if user has push access to upstream (org member, maintainer, etc.)
    try:
        upstream_info = _github_api("GET", f"https://api.github.com/repos/{upstream_repo}", token)
        if upstream_info.get("permissions", {}).get("push"):
            return upstream_repo  # Direct push — no fork needed
    except RuntimeError:
        pass

    # Check if fork exists
    try:
        fork_info = _github_api("GET", f"https://api.github.com/repos/{fork_full}", token)
        if fork_info.get("fork"):
            return fork_full
    except RuntimeError:
        pass

    # Create fork — GitHub needs time to set it up
    _github_api("POST", f"https://api.github.com/repos/{upstream_repo}/forks", token, {"default_branch_only": True})

    # Wait for fork to become available (GitHub forks are async)
    for attempt in range(12):
        time.sleep(5)
        try:
            fork_info = _github_api("GET", f"https://api.github.com/repos/{fork_full}", token)
            if fork_info.get("fork"):
                logger.info("Fork %s ready after %d seconds", fork_full, (attempt + 1) * 5)
                return fork_full
        except RuntimeError:
            pass
    logger.warning("Fork %s may not be ready yet, proceeding anyway", fork_full)
    return fork_full


def _github_create_branch(owner_repo: str, branch: str, base_sha: str, token: str) -> None:
    """Create a branch on GitHub via refs API."""
    url = f"https://api.github.com/repos/{owner_repo}/git/refs"
    try:
        _github_api("POST", url, token, {"ref": f"refs/heads/{branch}", "sha": base_sha})
    except RuntimeError as e:
        if "422" in str(e) and "Reference already exists" in str(e):
            # Branch exists — update it to the base SHA
            update_url = f"https://api.github.com/repos/{owner_repo}/git/refs/heads/{urllib.parse.quote(branch, safe='')}"
            _github_api("PATCH", update_url, token, {"sha": base_sha, "force": True})
        else:
            raise


def _github_create_tree(owner_repo: str, base_tree_sha: str, files: list[dict], token: str) -> str:
    """Create a git tree on GitHub with the given files.

    files: list of {"path": "relative/path", "content": "file content string"}
    Returns the tree SHA.
    """
    tree_items = []
    for f in files:
        tree_items.append({
            "path": f["path"],
            "mode": "100644",
            "type": "blob",
            "content": f["content"],
        })
    url = f"https://api.github.com/repos/{owner_repo}/git/trees"
    result = _github_api("POST", url, token, {"base_tree": base_tree_sha, "tree": tree_items})
    return result["sha"]


def _github_create_commit(owner_repo: str, message: str, tree_sha: str, parent_sha: str, token: str) -> str:
    """Create a commit on GitHub. Returns commit SHA."""
    url = f"https://api.github.com/repos/{owner_repo}/git/commits"
    result = _github_api("POST", url, token, {
        "message": message, "tree": tree_sha, "parents": [parent_sha],
    })
    return result["sha"]


def _github_update_ref(owner_repo: str, branch: str, sha: str, token: str) -> None:
    """Update a branch ref to point to a commit."""
    url = f"https://api.github.com/repos/{owner_repo}/git/refs/heads/{urllib.parse.quote(branch, safe='')}"
    _github_api("PATCH", url, token, {"sha": sha, "force": True})


def _github_create_pr(upstream_repo: str, head: str, base: str, title: str, body: str, token: str,
                      draft: bool = False) -> dict:
    """Create a GitHub Pull Request. Supports cross-repo (fork) PRs.

    Args:
        upstream_repo: Target repo for the PR (e.g., 'my-org/my-repo')
        head: Branch ref — 'branch' for same-repo, 'user:branch' for fork PRs
        base: Target branch (e.g., 'main')
    """
    url = f"https://api.github.com/repos/{upstream_repo}/pulls"
    try:
        result = _github_api("POST", url, token, {
            "title": title, "body": body, "head": head, "base": base, **({"draft": True} if draft else {}),
        })
        return {"url": result["html_url"], "number": result["number"], "state": result["state"],
                "draft": bool(result.get("draft"))}
    except RuntimeError as e:
        if "422" in str(e) and "already exists" in str(e).lower():
            return _github_find_pr(upstream_repo, head, token)
        raise


def _github_find_pr(upstream_repo: str, head: str, token: str) -> dict:
    """Find an existing PR for the given head ref.

    head can be 'branch' or 'user:branch' for cross-repo PRs.
    """
    url = f"https://api.github.com/repos/{upstream_repo}/pulls?head={urllib.parse.quote(head, safe=':')}&state=open"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        prs = json.loads(resp.read())
        if prs:
            return {"url": prs[0]["html_url"], "number": prs[0]["number"], "state": prs[0]["state"]}
    return {"url": "", "number": 0, "state": "unknown", "error": "PR exists but could not be found"}


# pytest's default python_files. Most tests repos keep it, and pytest
# collects any other name only when the file is named on the command line,
# so a qf_{feature}.py pushed to such a repo is never run by its CI.
# ponytail: assumes the target repo keeps the default; read its pytest.ini at
# push time if a target ever overrides python_files.
_PYTEST_PYTHON_FILES = ("test_*.py", "*_test.py")
_PY_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def test_", re.M)


def _pytest_never_collects(name: str, content: str) -> bool:
    """A module with test functions whose name pytest's python_files skips.
    conftest.py and helper modules hold no `def test_`, so they pass."""
    return (not any(fnmatch.fnmatch(name, p) for p in _PYTEST_PYTHON_FILES)
            and _PY_TEST_DEF_RE.search(content) is not None)


def _collect_pr_files(jira_id: str) -> dict[str, list[dict]]:
    """Collect output files grouped by target repo tier.

    Returns {"primary": [...], "tier2": [...], "docs": [...]}
    Each item: {"path": "relative/path/in/target/repo", "content": "...", "source": "local/path"}
    """
    groups: dict[str, list[dict]] = {"primary": [], "tier2": [], "docs": []}

    def _targets(d: Path) -> dict[str, str]:
        """file name -> its path in the tests repo, from the summary.yaml codegen
        writes (it generates inside a checkout of that repo)."""
        try:
            files = (_read_yaml(d / "summary.yaml") or {}).get("files") or []
        except Exception:
            return {}
        return {f["name"]: f["target_path"] for f in files
                if isinstance(f, dict) and f.get("name") and f.get("target_path")}

    # Go test files → primary repo. Only the qf_ generated tests, skip caches.
    go_dir = _pick_dir(*_test_dirs(jira_id, "go"))
    if go_dir:
        where = _targets(go_dir)
        for f in sorted(go_dir.glob("qf_*.go")):
            groups["primary"].append({
                "path": where.get(f.name, f"tests/qualityflow/{jira_id}/{f.name}"),
                "content": f.read_text(errors="replace"),
                "source": str(f),
            })

    # Python test files → tier2 repo. Push qf_ tests + conftest.py (needed to run),
    # skip summary.yaml and __pycache__.
    py_dir = _pick_dir(*_test_dirs(jira_id, "python"))
    if py_dir:
        where = _targets(py_dir)
        for f in sorted(py_dir.glob("*.py")):
            groups["tier2"].append({
                "path": where.get(f.name, f"tests/qualityflow/{jira_id}/{f.name}"),
                "content": f.read_text(errors="replace"),
                "source": str(f),
            })

    # STP, STD, reviews → docs (pushed to primary repo under docs/)
    for subdir, label in [("stp", "stp"), ("std", "std"), ("reviews", "reviews")]:
        sub = _pick_dir(OUTPUTS / jira_id / subdir, OUTPUTS / subdir / jira_id)
        if sub:
            for f in sub.rglob("*"):
                rel_parts = f.relative_to(sub).parts
                # dot-parts: .previous-{ts}/ snapshots (edit/refine/reset) are local history, not docs
                if (f.is_file() and not any(p.startswith(".") for p in rel_parts)
                        and "__pycache__" not in rel_parts):
                    groups["docs"].append({
                        "path": f"docs/qualityflow/{jira_id}/{label}/{f.relative_to(sub)}",
                        "content": f.read_text(errors="replace"),
                        "source": str(f),
                    })

    return groups


_git_blob_sha = qf_pr.git_blob_sha


def _pending_notes_path(jira_id: str, phase: str) -> Path:
    return qf_pr.notes_path(OUTPUTS, jira_id, phase)


def _append_pending_note(jira_id: str, phase: str, who: str, text: str) -> None:
    qf_pr.append_note(_pending_notes_path(jira_id, phase), who, text, write=_atomic_write_text)


def _read_pending_notes(jira_id: str, phase: str) -> list[dict]:
    return qf_pr.read_notes(_pending_notes_path(jira_id, phase))


def _check_notes_phase(jira_id: str, phase: str) -> None:
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    if phase not in ("stp", "std"):
        raise HTTPException(400, "Notes are for the stp or std phase")


@app.get("/api/pipelines/{jira_id}/notes/{phase}")
def get_pending_notes(jira_id: str, phase: str):
    _check_notes_phase(jira_id, phase)
    return {"notes": _read_pending_notes(jira_id, phase)}


@app.post("/api/pipelines/{jira_id}/notes/{phase}")
async def add_pending_note(jira_id: str, phase: str, request: Request, x_api_key: str = Header(default="")):
    """Queue one reviewer's note; the next Request changes applies every queued note."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    _check_notes_phase(jira_id, phase)
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "The note is empty")
    if len(text) > 4000:
        raise HTTPException(400, "The note is too long (max 4000 characters)")
    who = await asyncio.to_thread(_resolve_actor, request, x_api_key, body, _infer_project(jira_id))
    # A claimed display name labels the note for the author; it is not attribution.
    name = str(body.get("display_name") or "").strip()[:64]
    _append_pending_note(jira_id, phase, name or who, text)
    _audit("add_note", who, jira_id=jira_id, phase=phase)
    return {"notes": _read_pending_notes(jira_id, phase)}


def _pr_target(jira_id: str) -> tuple[str, int]:
    info = _read_pr_info(jira_id) or {}
    repo, number = info.get("target_repo"), info.get("number")
    if not (repo and number):
        raise HTTPException(404, f"No pull request recorded for {jira_id} — Push to PR first")
    return repo, int(number)


_is_bot = qf_pr.is_bot


@app.post("/api/pipelines/{jira_id}/pull-pr-comments")
async def pull_pr_comments(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Queue the review comments people left on the ticket's PR as reviewer
    notes, so the next Request changes edits the document with them instead
    of anyone retyping them. Only comments newer than the last pull."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    _check_notes_phase(jira_id, "stp")
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    repo, number = _pr_target(jira_id)
    token = str(body.get("github_token") or "").strip()
    since = (_read_pr_info(jira_id) or {}).get("comments_pulled_at") or ""
    found = qf_pr.new_review_comments(lambda url: _github_api_get(url, token), repo, number, since,
                                      bots=review_bots(ROOT, jira_id))
    for _, login, text in found:
        _append_pending_note(jira_id, "stp", f"@{login}", text)
    info = _read_pr_info(jira_id) or {}
    info["comments_pulled_at"] = max([since] + [w for w, _, _ in found])
    _write_pr_info(jira_id, info)
    who = await asyncio.to_thread(_resolve_actor, request, x_api_key, body, _infer_project(jira_id))
    _audit("pull_pr_comments", who, jira_id=jira_id, pulled=len(found))
    return {"pulled": len(found), "notes": _read_pending_notes(jira_id, "stp")}


@app.get("/api/pipelines/{jira_id}/reviewers")
def get_pr_reviewers(jira_id: str):
    """Peer review on the ticket's PR: who was asked, who reviewed (and how),
    and people to suggest — the STP's stakeholders that have a GitHub handle."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    suggested = []
    side = OUTPUTS / jira_id / "stp" / f"{jira_id}_stakeholders.yaml"
    if side.exists():
        try:
            doc = _read_yaml(side)
            people = doc.get("stakeholders", doc) if isinstance(doc, dict) else doc
            suggested = [{"github": p["github"], "name": p.get("name") or "", "role": p.get("role") or ""}
                         for p in people or [] if isinstance(p, dict) and p.get("github")]
        except Exception:
            logger.exception("Could not read %s", side)
    info = _read_pr_info(jira_id) or {}
    if not (info.get("target_repo") and info.get("number")):
        return {"pr": None, "requested": [], "reviews": [], "suggested": suggested}
    base = f"https://api.github.com/repos/{info['target_repo']}/pulls/{info['number']}"
    req = _github_api_get(base + "/requested_reviewers") or {}
    reviews = _github_api_get(base + "/reviews?per_page=100") or []
    latest: dict[str, str] = {}
    for r in reviews if isinstance(reviews, list) else []:
        login = (r.get("user") or {}).get("login") or ""
        if not _is_bot(login) and r.get("state") != "PENDING":
            latest[login] = r.get("state", "")
    return {"pr": info.get("url"),
            "requested": [u.get("login") for u in (req.get("users") or []) if u.get("login")],
            "reviews": [{"login": k, "state": v} for k, v in latest.items()],
            "suggested": suggested}


async def _pr_bots_request(jira_id: str, request: Request, x_api_key: str):
    """(body, GitHub call as the caller, repo, PR number, bots) for the two endpoints below."""
    await _check_identity(request, x_api_key, jira_id)
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    repo, number = _pr_target(jira_id)
    token = str(body.get("github_token") or "").strip() or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not token:
        raise HTTPException(400, "Paste your GitHub token in Settings first.")
    return body, (lambda method, url, data=None: _github_api(method, url, token, data)), repo, number, review_bots(ROOT, jira_id)


@app.post("/api/pipelines/{jira_id}/pr-check")
async def check_pr_bots(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """What the ticket's PR still waits for from the team's review bots
    (`pr_review_bots`): the page shows it, and Ask for review warns on it.
    Reads only; a POST because the caller's GitHub token is in the body."""
    _, api, repo, number, bots = await _pr_bots_request(jira_id, request, x_api_key)
    if not bots:
        return {"ready": True, "bots": []}
    try:
        return await asyncio.to_thread(qf_pr.bots_left, api, repo, number, bots, datetime.now(timezone.utc))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.post("/api/pipelines/{jira_id}/ask-bots")
async def ask_pr_bots(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Ask each review bot that still owes the PR a review for it. One that is
    reviewing or out of free reviews is not asked: that would be wasted."""
    _check_rate_limit(request)
    body, api, repo, number, bots = await _pr_bots_request(jira_id, request, x_api_key)
    try:
        left = await asyncio.to_thread(qf_pr.bots_left, api, repo, number, bots, datetime.now(timezone.utc))
        asked = [b["name"] for b in left["bots"] if b["step"] == "ask"]
        for b in left["bots"]:
            if b["step"] == "ask":
                await asyncio.to_thread(api, "POST", f"https://api.github.com/repos/{repo}/issues/{number}/comments",
                                        {"body": qf_pr.bot_ask(b["bot"])})
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    who = await asyncio.to_thread(_resolve_actor, request, x_api_key, body, _infer_project(jira_id))
    _audit("ask_review_bot", who, jira_id=jira_id, bots=",".join(asked))
    return {"asked": asked}


@app.post("/api/pipelines/{jira_id}/request-review")
async def request_pr_review(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Ask people to review the ticket's PR. Peer review is additive: it
    never gates the pipeline — approval stays the dashboard's own gate. A PR
    that was a draft for the review bots becomes ready for review."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    repo, number = _pr_target(jira_id)
    logins = [str(x).strip().lstrip("@") for x in (body.get("reviewers") or []) if str(x).strip()]
    if not logins or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", x) for x in logins):
        raise HTTPException(400, "Give one or more GitHub usernames")
    token = str(body.get("github_token") or "").strip() or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not token:
        raise HTTPException(400, "Paste your GitHub token in Settings — the request is sent as you.")
    try:
        _github_api("POST", f"https://api.github.com/repos/{repo}/pulls/{number}/requested_reviewers",
                    token, {"reviewers": logins})
        if (_read_pr_info(jira_id) or {}).get("draft"):
            pr = _github_api("GET", f"https://api.github.com/repos/{repo}/pulls/{number}", token)
            if pr.get("draft"):
                qf_pr.mark_ready(lambda method, url, data=None: _github_api(method, url, token, data), pr["node_id"])
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    who = await asyncio.to_thread(_resolve_actor, request, x_api_key, body, _infer_project(jira_id))
    _audit("request_review", who, jira_id=jira_id, reviewers=",".join(logins))
    return {"requested": logins}


_stp_folder_cache: dict[str, tuple[list[str], float]] = {}  # repo → (folders, fetched_ts)


# "## **Online VM snapshots - Quality Engineering Plan**": the feature an STP is about.
_STP_FEATURE = re.compile(r"^#{1,3}\s+\**\s*(.+?)\s*[-\u2013\u2014]+\s*Quality Engineering Plan\s*\**\s*$", re.M)


def _stp_naming(jira_id: str, text: str) -> tuple[str, str]:
    """(file name, PR title) for an STP pushed to a design-docs repo, after its
    feature, as teams name their own: "online-vm-snapshots.md" and "STP: Online
    VM snapshots (PROJ-1)". The Jira ID when the STP names no feature."""
    feature = _stp_feature(text)
    slug = re.sub(r"[^a-z0-9]+", "-", feature.lower()).strip("-")
    if len(slug) > 60:  # cut at a word boundary, never mid-word
        slug = slug[:61].rsplit("-", 1)[0] if "-" in slug[:61] else slug[:60]
    return (f"{slug}.md" if slug else f"{jira_id}.md"), (f"STP: {feature} ({jira_id})" if feature else f"STP: {jira_id}")


def _stp_feature(text: str) -> str:
    m = _STP_FEATURE.search(text or "")
    feature = m.group(1).strip().strip("*").strip() if m else ""
    return "" if feature.startswith(("[", "{")) else feature  # the template's placeholder, never filled in


# What an STP states about itself, for the description of the PR that adds it.
_STP_META_RE = re.compile(r"^-[ \t]*\*\*([^*]+?):\*\*[ \t]*(\S.*)?$", re.M)   # "- **Enhancement(s):** <links>"
_STP_PHASE_RE = re.compile(r"^[ \t]+-[ \t]*([A-Za-z][A-Za-z ]*?):[ \t]*(\S.*)$")  # "  - GA: 5.0", under Feature Maturity
_STP_GOAL_RE = re.compile(r"^[ \t]*-[ \t]*\**\[(P\d)\]", re.M)                # "- **[P0]** a testing goal"
_STP_SCENARIO_RE = re.compile(r"^[ \t]*-[ \t]*\*Test Scenario:\*(.*)$", re.M)


def _counted(kinds: list[str], noun: str) -> str:
    """"8 testing goals (4 P0, 3 P1, 1 P2)"; "" when there are none."""
    if not kinds:
        return ""
    by_kind = collections.Counter(k for k in kinds if k)
    detail = ", ".join(f"{n} {k}" for k, n in sorted(by_kind.items()))
    return f"{len(kinds)} {noun}{'' if len(kinds) == 1 else 's'}" + (f" ({detail})" if detail else "")


def _stp_pr_text(jira_id: str, jira_url: str, text: str, path: str) -> tuple[str, list[tuple[str, str, str]]]:
    """(what the PR does, fields for the repo's PR template) for the PR that
    adds an STP. Every figure is counted from the document; nothing in it is a
    summary a model wrote."""
    body = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    meta = {m.group(1).strip().lower(): (m.group(2) or "").strip() for m in _STP_META_RE.finditer(body)}
    lines = body.splitlines()

    phases: list[str] = []  # "- **Feature Maturity:**" then one indented line per phase
    start = next((i for i, ln in enumerate(lines) if re.match(r"-[ \t]*\*\*Feature Maturity:\*\*", ln)), None)
    for ln in lines[start + 1:] if start is not None else []:
        m = _STP_PHASE_RE.match(ln)
        if not m and ln.strip():
            break
        if m and not re.match(r"(?i)n/?a\b|none\b|\[", m.group(2)):
            phases.append(f"{m.group(1).strip()} {m.group(2).strip()}")

    reqs, ts_map = _parse_stp_requirements(body, jira_id)
    # The older "- **TS-01: title** [e2e, P1]" form has no "*Test Scenario:*" lines.
    scenarios = len(_STP_SCENARIO_RE.findall(body)) or len(ts_map)

    feature = _stp_feature(body)
    ticket = f"[{jira_id}]({jira_url}/browse/{jira_id})" if jira_url else jira_id
    what = [f"Adds the Software Test Plan for {f'**{feature}** ({ticket})' if feature else ticket}: `{path}`.", ""]
    if phases:
        what.append("- Feature maturity: " + ", ".join(phases))
    if goals := _counted(_STP_GOAL_RE.findall(body), "testing goal"):
        what.append(f"- {goals}")
    if found := _counted([""] * scenarios, "test scenario"):
        traced = ", ".join(reqs[:8]) + (f" and {len(reqs) - 8} more" if len(reqs) > 8 else "")
        what.append(f"- {found}" + (f", traced to {traced}" if traced else ""))

    enhancement = next((v for k, v in meta.items() if "enhancement" in k), "")
    if enhancement.startswith("[") and "](" not in enhancement:  # the template's placeholder
        enhancement = ""
    return "\n".join(what).rstrip(), [("Enhancement", r"vep|kep|enhancement|proposal|design", enhancement)]


def _files_pr_text(jira_id: str, jira_url: str, files: list[dict], tests: bool, plan_url: str = "") -> str:
    """What a PR of generated tests (or, for a project with no design-docs
    repo, of all a ticket's outputs) does."""
    ticket = f"[{jira_id}]({jira_url}/browse/{jira_id})" if jira_url else jira_id
    what = [f"Adds {'the generated tests' if tests else 'the QualityFlow outputs'} for {ticket}:", ""]
    what += [f"- `{f['path']}`" for f in files]
    if plan_url:
        what += ["", f"The plan they implement: {plan_url}"]
    if tests:  # pushed only once codegen's `verification` passed
        what += ["", "The tests were collected (pytest) or compiled (Go) in a checkout of this repo. None was run."]
    return "\n".join(what)


def _pr_template(repo: str, token: str) -> str | None:
    """The repo's own pull request template, if it keeps one where GitHub looks.
    ponytail: one template file only; a PULL_REQUEST_TEMPLATE/ directory or an
    org-wide default gets the plain description."""
    org, _, name = repo.partition("/")
    return next((t for p in qf_pr.PR_TEMPLATE_PATHS if (t := _github_get_file_content(org, name, p, token))), None)


@app.get("/api/pipelines/{jira_id}/push-pr/folders")
def push_pr_folders(jira_id: str):
    """The design-docs repo's stps/ folders, for Push to PR's folder picker.

    {"repo": null} when the project has no design_docs_repo: Push to PR then
    keeps its single PR to the primary repo."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    target = _get_target_repo(_infer_project(jira_id), "design_docs")
    repo = target.get("full_name")
    if not repo:
        return {"repo": None, "folders": []}
    cached = _stp_folder_cache.get(repo)
    if cached and time.time() - cached[1] < 600:
        folders = cached[0]
    else:
        url = f"https://api.github.com/repos/{repo}/contents/stps?ref={target.get('default_branch', 'main')}"
        # The repo is public; a pod token not SSO-authorized for its org gets a 403.
        items = _github_api_get(url)
        if not isinstance(items, list):
            items = _github_api_get(url, anonymous=True)
        if not isinstance(items, list):
            raise HTTPException(502, f"Could not list stps/ in {repo}")
        folders = sorted(i["name"] for i in items
                         if i.get("type") == "dir" and i.get("name") != "stp-template")
        _stp_folder_cache[repo] = (folders, time.time())
    # The ticket's own folder and file name come with every answer: only the
    # folder list is cached (it is the repo's, the rest is this ticket's).
    stp = _artifact_path(jira_id, "stp")
    name = _stp_naming(jira_id, stp.read_text(errors="replace") if stp.exists() else "")[0]
    return {"repo": repo, "folders": folders, "folder": _ticket_stp_folder(jira_id), "name": name}


def _ticket_stp_folder(jira_id: str) -> str | None:
    """The ticket's stps/ folder: the one its runs use (pipeline state), else its PR's."""
    state = _read_state(_state_dir(jira_id) / "pipeline_state.yaml") or {}
    return state.get("stp_folder") or (_read_pr_info(jira_id) or {}).get("stp_folder") or None


@app.post("/api/pipelines/{jira_id}/folder")
async def set_stp_folder(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Set (or clear, with an empty stp_folder) the ticket's stps/<folder> in the
    design-docs repo. Its .qualityflow/ applies to the ticket's next STP and STD
    runs (#231): project-resolver reads it from pipeline state."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    try:
        body = await request.json()
    except Exception:
        body = {}
    folder = str(body.get("stp_folder") or "").strip()
    if folder and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", folder):
        raise HTTPException(400, "stp_folder is one stps/ subfolder name (letters, digits, . _ -)")
    if not _get_target_repo(_infer_project(jira_id), "design_docs").get("full_name"):
        raise HTTPException(400, "This project has no design-docs repo")
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    if not state_file.exists():
        raise HTTPException(404, f"No pipeline for {jira_id}")

    def _set(data):
        if folder:
            data["stp_folder"] = folder
        else:
            data.pop("stp_folder", None)
        return data

    _atomic_yaml_update(state_file, _set)
    return {"stp_folder": folder or None}


@app.post("/api/pipelines/{jira_id}/share")
async def share_pipeline(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Who besides the owner may change this ticket's documents and run things
    on it (#225). Body {shared_with: [username or email, ...]}, and optionally
    {owner: ...} to hand the ticket to someone else. Only the owner, someone it
    is already shared with, or an admin gets past the gate."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    people = body.get("shared_with")
    new_owner = str(body.get("owner") or "").strip().lower()
    if not isinstance(people, list):
        raise HTTPException(400, "shared_with is a list of usernames or emails")
    people = list(dict.fromkeys(str(p).strip().lower() for p in people if str(p).strip()))
    if len(people) > 50 or not all(re.fullmatch(r"[^\s,;]{1,254}", p) for p in people + [new_owner or "x"]):
        raise HTTPException(400, "Each person is one username or email, with no spaces; 50 at most")
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    if not state_file.exists():
        raise HTTPException(404, f"No pipeline for {jira_id}")

    def _share(data):
        _pin_owner(data)
        if new_owner and not _same_person(new_owner, str(data.get("owner") or "")):
            data["owner"], data["owner_name"] = new_owner, ""
        data["shared_with"] = [p for p in people if not _same_person(p, str(data.get("owner") or ""))]
        return data

    data = _atomic_yaml_update(state_file, _share)
    _audit("share", _resolve_actor(request, x_api_key), jira_id=jira_id,
           owner=data.get("owner") or "-", shared_with=",".join(data.get("shared_with") or []) or "-")
    return {"owner": data.get("owner") or "", "shared_with": data.get("shared_with") or []}


@app.post("/api/pipelines/{jira_id}/take-over")
async def take_over_pipeline(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Make the caller the ticket's owner, on purpose (#225): for when the owner
    is away, or the ticket was started under another name. The previous owner
    keeps access, and the audit log records it. Open to everyone signed in
    under their own name, or only to QF_ADMINS when that is set. The owner
    rule guards against accidents, and this is no accident."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    who = await asyncio.to_thread(_write_identity, request, x_api_key)
    if not who or who["source"] == "team_key":
        raise HTTPException(400, "Sign in under your own name to take a ticket over.")
    if _ADMINS and not _is_one_of(who, _ADMINS):
        raise HTTPException(403, "Only this dashboard's admins can take a ticket over. "
                                 "Ask its owner to share it with you (Share, on the ticket's page).")
    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    if not state_file.exists():
        raise HTTPException(404, f"No pipeline for {jira_id}")
    previous = []

    def _take(data):
        _pin_owner(data)
        previous[:] = [str(data.get("owner") or "")]
        people = [*previous, *(str(p) for p in data.get("shared_with") or [])]
        data["owner"], data["owner_name"] = who["actor"], who["actor_name"]
        data["shared_with"] = [p for p in dict.fromkeys(people) if p and not _is_one_of(who, [p])]
        return data

    data = _atomic_yaml_update(state_file, _take)
    _audit("take_over", who["actor"], jira_id=jira_id, previous=previous[0] or "-", source=who["source"])
    return {"owner": data["owner"], "shared_with": data["shared_with"]}


_PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)(?:[/?#].*)?")


@app.post("/api/pipelines/{jira_id}/connect-pr")
async def connect_pr(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Record a PR someone opened by hand as this ticket's, so Push to PR,
    the review notes and the bot loop use it instead of opening a second one.

    Body: {url}, plus what an earlier answer asked for: `path` ("choose": the
    PR has several STPs) and `keep` ("differs": the PR's STP is not the
    ticket's), "pr" to take the PR's text into the ticket or "ticket" to keep
    the ticket's, which the next push puts on the PR. Nothing is written to
    GitHub here."""
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    try:
        body = (await request.json()) or {}
    except Exception:
        body = {}
    project_id = _infer_project(jira_id)
    repo = _get_target_repo(project_id, "design_docs").get("full_name")
    if not repo:
        raise HTTPException(400, "This project has no design-docs repo, so it has no STP pull request to connect.")
    m = _PR_URL.fullmatch(str(body.get("url") or "").strip())
    if not m or m[1].lower() != repo.lower():
        raise HTTPException(400, f"Paste the address of a pull request in {repo}: https://github.com/{repo}/pull/<number>")
    old = _read_pr_info(jira_id) or {}
    if old.get("url") and old.get("state") == "open":
        raise HTTPException(409, f"{jira_id} already has an open pull request: {old['url']}")
    stp = _artifact_path(jira_id, "stp")
    if not stp.exists():
        raise HTTPException(404, f"No STP for {jira_id} yet")
    if _artifact_path(jira_id, "stp_source").exists():
        raise HTTPException(409, "This STP is the team's own, pulled in from its repo. Generate a new STP first.")
    token = str(body.get("github_token") or "").strip() or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not token:
        raise HTTPException(400, "Paste your GitHub token in Settings first: the PR is updated as you.")
    get = lambda path: asyncio.to_thread(_github_api, "GET", f"https://api.github.com/repos/{path}", token)  # noqa: E731

    try:
        pr = await get(f"{repo}/pulls/{m[2]}")
        head = pr.get("head") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        if pr.get("state") != "open" or not head_repo:
            raise HTTPException(409, "That pull request is not open, or its branch is gone.")
        if not ((await get(head_repo)).get("permissions") or {}).get("push"):
            raise HTTPException(403, f"Your GitHub account cannot push to {head_repo}, where this pull request's "
                                     "branch is. The person who opened it has to connect it.")
        # ponytail: the PR's first 100 files; page through when an STP PR is bigger than that.
        stps = [f["filename"] for f in await get(f"{repo}/pulls/{m[2]}/files?per_page=100")
                if f.get("status") != "removed" and re.fullmatch(r"stps/[A-Za-z0-9][A-Za-z0-9._-]*/.+\.md", f["filename"])]
        if not stps:
            raise HTTPException(409, "That pull request adds or changes no STP (stps/<folder>/<name>.md).")
        path = str(body.get("path") or "") or (stps[0] if len(stps) == 1 else "")
        if not path:
            return {"status": "choose", "files": stps}
        if path not in stps:
            raise HTTPException(400, "That file is not an STP of the pull request")
        blob = await get(f"{head_repo}/contents/{urllib.parse.quote(path)}?ref={head['sha']}")
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    try:
        theirs = base64.b64decode(blob.get("content") or "").decode()
    except ValueError:
        theirs = ""
    if not theirs.strip() or len(theirs.encode()) > _MAX_EDIT_CONTENT_BYTES:
        raise HTTPException(409, f"Could not read {path} from the pull request (empty, not text, or over 512 KB).")

    who = await asyncio.to_thread(_actor_identity, request, x_api_key, body, project_id)
    keep = body.get("keep")
    with _ticket_maintenance(jira_id):
        same = stp.read_text(errors="replace").strip() == theirs.strip()
        if not same and keep not in ("pr", "ticket"):
            return {"status": "differs", "path": path}
        if not same and keep == "pr":
            _refuse_if_downstream_built(jira_id, "stp")
            _save_document(jira_id, "stp", stp, theirs, who["actor"],
                           who["actor_name"] or str(body.get("display_name") or "").strip()[:120])
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        info = {
            "jira_id": jira_id, "project_id": project_id, "platform": "github", "connected": True,
            "branch": head["ref"], "push_repo": head_repo, "base_branch": (pr.get("base") or {}).get("ref") or "main",
            "target_repo": repo, "url": pr["html_url"], "number": pr["number"], "state": "open",
            "created": pr.get("created_at") or now, "updated": now,
            "files": [path], "stp_folder": path.split("/")[1],
            # The PR's file as it is now: a later change on the PR is not overwritten.
            "pushed_blobs": {path: blob["sha"]},
        }
        # Not `draft`: that marks a PR QualityFlow holds for the review bots and
        # may set ready itself. A person's own draft stays theirs.
        if same or keep == "pr":  # the bot loop may build on this commit: the ticket has its text
            info["connected_head"] = head["sha"]
        _write_pr_info(jira_id, info)
    _invalidate_state_caches()
    _audit("connect_pr", who["actor"], jira_id=jira_id, url=info["url"], keep="same" if same else keep)
    return {"status": "connected", "pr": info, "stp_replaced": not same and keep == "pr"}


@app.post("/api/pipelines/{jira_id}/push-pr")
async def push_to_pr(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Push pipeline outputs to the team's GitHub repo and open a PR.

    Reads target repo from project config (repositories.yaml).
    Uses GitHub API directly — no local git clone needed.
    Go tests → primary_repo, Python tests → tier2_repo, docs → primary_repo.
    """
    _check_rate_limit(request)
    await _check_identity(request, x_api_key, jira_id)

    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    # An open PR is updated in place: a refine or edit after the push lands as
    # a new commit on the same branch, so reviewers see it where they review.
    # A closed one doesn't block a new push: it was abandoned (e.g. opened
    # against the wrong repo) and the new PR replaces it.
    existing = _read_pr_info(jira_id) or {}
    updating = bool(existing.get("url")) and existing.get("state") == "open"
    if existing.get("url") and existing.get("state") == "merged":
        return {"status": "existing", "pr": existing,
                "message": "This ticket's PR is merged — change the document in its repo"}

    # Parse optional body
    try:
        body = await request.json()
    except Exception:
        body = {}
    if updating and not body.get("stp_folder") and existing.get("stp_folder"):
        body["stp_folder"] = existing["stp_folder"]
    if not body.get("stp_folder"):  # the folder the ticket's runs used (#231)
        body["stp_folder"] = _ticket_stp_folder(jira_id)

    project_id = _infer_project(jira_id)
    target = _get_target_repo(project_id, "primary")
    if not target.get("full_name"):
        raise HTTPException(400, f"No target repository configured for project '{project_id}'. Check repositories.yaml")

    owner_repo = target["full_name"]
    base_branch = body.get("base_branch", target.get("default_branch", "main"))
    platform = target.get("platform", "github")
    branch_name = f"qualityflow/{jira_id.lower()}"

    # Only the GitHub API path below exists. A GitLab target used to skip the
    # push entirely and still answer "created" with an empty url.
    if platform != "github":
        raise HTTPException(501, "GitLab push is not supported yet — push this ticket's files manually.")

    # The PR is opened as the clicking member. A multi-user server (API key or SSO)
    # never falls back to the pod's own token — that would push as the owner.
    user_token = (body.get("github_token") or "").strip()
    token = user_token or ("" if _members_isolated() else _GITHUB_TOKEN)
    if not token:
        raise HTTPException(400, "Paste your GitHub token in Settings — the PR is opened as you.")

    # Collect files grouped by tier
    file_groups = _collect_pr_files(jira_id)

    # Refuse, before any GitHub call, Python tests the target repo's CI would
    # never collect: they would land as dead files that look delivered.
    uncollected = [Path(f["path"]).name for f in file_groups["tier2"]
                   if _pytest_never_collects(Path(f["path"]).name, f["content"])]
    if uncollected:
        raise HTTPException(400, f"pytest would never collect {', '.join(uncollected)}: "
                                 "name them test_qf_<feature>.py (python_files is test_*.py *_test.py), "
                                 "or Reset Phase > Code Generation and generate again.")

    # Tests reach the team's repo only once they collected inside a checkout
    # of it (codegen's `verification`). Unverified tests stay here; the STP,
    # if any, still goes.
    tests_skipped = ""
    codegen = ((_read_state(_state_dir(jira_id) / "pipeline_state.yaml") or {}).get("phases") or {}).get("codegen") or {}
    if (file_groups["primary"] or file_groups["tier2"]) and codegen.get("verification") != "passed":
        tests_skipped = ("generated tests not pushed: they did not pass collection in the tests repo "
                         f"({codegen.get('verification') or 'not verified'}"
                         f"{': ' + str(codegen['verification_reason']) if codegen.get('verification_reason') else ''})")
        file_groups["primary"] = [f for f in file_groups["primary"] if not f["path"].endswith(".go")]
        file_groups["tier2"] = []

    # A project with a design_docs_repo keeps STPs there, under
    # stps/<folder>/: the STP alone goes to that repo, chosen folder, and any
    # generated tests go to the primary (test) repo as a second PR. STD,
    # reviews and the intermediate yaml are pushed nowhere.
    docs_target = _get_target_repo(project_id, "design_docs")
    tests_target: dict = {}
    docs_title = ""
    # The team's own STP (pulled in from the design-docs repo, not generated) is
    # already there: pushing it would open a second PR with a copy of the team's
    # file. Only the tests go anywhere, to the tests repo.
    own_stp = _artifact_path(jira_id, "stp_source")
    if docs_target.get("full_name") and own_stp.exists():
        src = _read_yaml(own_stp) or {}
        where = "/".join(str(x) for x in (src.get("repo"), src.get("path")) if x) or docs_target["full_name"]
        tests = file_groups["primary"] + file_groups["tier2"]
        if not tests:
            raise HTTPException(409, f"This STP is the team's own ({where}), so there is nothing to push: "
                                     "it is already in the team's repo. "
                                     + (tests_skipped[0].upper() + tests_skipped[1:] + "." if tests_skipped else
                                        "Generated tests go to the tests repo once they pass their check."))
        file_groups = {"primary": tests, "docs": [], "tier2": []}
    elif docs_target.get("full_name"):
        folder = str(body.get("stp_folder") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", folder):
            raise HTTPException(400, f"Pick the stps/ folder in {docs_target['full_name']} for this STP.")
        stp = next((f for f in file_groups["docs"]
                    if f["path"].endswith(f"/stp/{jira_id}_test_plan.md")), None)
        if not stp:
            raise HTTPException(404, f"No STP found for {jira_id}")
        # Named after the feature, as the team names its STPs; an open PR keeps
        # the file it already has, so an update never adds a second copy.
        name, docs_title = _stp_naming(jira_id, stp["content"])
        name = str(body.get("stp_filename") or "").strip() or name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md", name):
            raise HTTPException(400, f"stp_filename {name[:80]!r}: one file name ending in .md "
                                     "(letters, digits, . _ -), with no folder and no spaces")
        kept = next((p for p in existing.get("files") or [] if p.startswith("stps/")), None) if updating else None
        file_groups = {
            "primary": [],
            "docs": [dict(stp, path=kept or f"stps/{folder}/{name}")],
            "tier2": file_groups["primary"] + file_groups["tier2"],
        }
        tests_target = target
        owner_repo = docs_target["full_name"]
        base_branch = docs_target.get("default_branch", "main")
    all_files = file_groups["primary"] + file_groups["docs"]

    # tier2 (Python) files go to a separate tier2 repo only when one is actually
    # configured and distinct from the primary. Otherwise fold them into the
    # primary push — previously they were silently DROPPED here for
    # Python-primary projects (no tier2_repo configured): collected, credited in
    # the metrics, and never committed anywhere.
    tier2_target = tests_target or _get_target_repo(project_id, "tier2")
    tier2_pr_info = None
    tier2_separate = bool(
        file_groups["tier2"]
        and tier2_target.get("full_name")
        and tier2_target["full_name"] != owner_repo
    )
    if file_groups["tier2"] and not tier2_separate:
        logger.warning(
            "push_pr: no separate tier2 repo for project %s — folding %d tier2 file(s) into the primary push to %s",
            project_id, len(file_groups["tier2"]), owner_repo,
        )
        all_files = all_files + file_groups["tier2"]

    if not all_files and not file_groups["tier2"]:
        if tests_skipped:
            raise HTTPException(409, tests_skipped[0].upper() + tests_skipped[1:])
        raise HTTPException(404, f"No output files found for {jira_id}")

    try:
        pr_result: dict = {}

        def _push_and_pr(upstream_repo: str, base_branch: str, files: list[dict], pr_title: str, pr_body: str,
                         draft: bool = False) -> dict:
            """Push files to fork (or upstream if allowed) and create a PR."""
            # Resolve where to push — fork or upstream
            # A PR someone opened by hand keeps its own branch, wherever it is;
            # the tests' PR in another repo is QualityFlow's as usual.
            connected = updating and existing.get("connected") and upstream_repo == existing.get("target_repo")
            branch = existing["branch"] if connected else branch_name
            push_repo = existing["push_repo"] if connected else _github_resolve_fork(upstream_repo, token)
            is_fork = push_repo != upstream_repo

            # Base off the repo we push to, so parent objects exist there.
            # A stale fork lacks upstream's latest objects, so create-ref would
            # 404 — sync it to upstream first (best-effort; no-op if current or
            # pushing straight to upstream).
            if is_fork and not connected:
                try:
                    _github_api("POST", f"https://api.github.com/repos/{push_repo}/merge-upstream", token, {"branch": base_branch})
                except RuntimeError:
                    pass
            # Updating an open PR: commit on top of its branch (keeping anyone's
            # commits there), unless a file we pushed was changed on GitHub since
            # — overwriting a reviewer's edit is worse than refusing.
            head_sha = None
            if updating:
                ref = _github_api_get(f"https://api.github.com/repos/{push_repo}/git/ref/heads/"
                                      f"{urllib.parse.quote(branch, safe='')}", token)
                head_sha = ((ref or {}).get("object") or {}).get("sha")
                if connected and not head_sha:
                    raise HTTPException(409, f"Could not read the PR's branch {branch} in {push_repo}: "
                                             "it was deleted, or your GitHub token cannot see it.")
            file_list = "\n".join(f"  - {f['path']}" for f in files)
            commit_msg = (f"{qf_pr.COMMIT_PREFIX} {'update' if head_sha else 'test artifacts'} for {jira_id}\n\n"
                          f"Files:\n{file_list}\n\nGenerated by QualityFlow pipeline.")
            if head_sha:
                try:
                    qf_pr.commit_on_branch(push_repo, branch, head_sha, files,
                                           existing.get("pushed_blobs") or {}, commit_msg, token,
                                           api=_github_api, get=_github_api_get)
                except qf_pr.EditedOnPR as e:
                    raise HTTPException(409, f"{e} was changed on the PR since QualityFlow pushed it. "
                                             "Pull PR comments or copy the change into the document first, "
                                             "so the push does not overwrite it.")
            else:
                base_info = _github_api("GET", f"https://api.github.com/repos/{push_repo}/git/ref/heads/{base_branch}", token)
                base_sha = base_info["object"]["sha"]
                commit_info = _github_api("GET", f"https://api.github.com/repos/{push_repo}/git/commits/{base_sha}", token)
                tree_sha = _github_create_tree(push_repo, commit_info["tree"]["sha"], files, token)
                commit_sha = _github_create_commit(push_repo, commit_msg, tree_sha, base_sha, token)
                _github_create_branch(push_repo, branch_name, commit_sha, token)
                _github_update_ref(push_repo, branch_name, commit_sha, token)

            if connected:
                return {k: existing.get(k) for k in ("url", "number", "state")}
            # Create PR on upstream — head is 'user:branch' for forks, 'branch' for same-repo
            push_user = push_repo.split("/")[0]
            head_ref = f"{push_user}:{branch_name}" if is_fork else branch_name
            return _github_create_pr(upstream_repo, head_ref, base_branch, pr_title, pr_body, token, draft)

        # The description a new PR opens with: the repo's own PR template,
        # filled in. GitHub keeps an open PR's description, which people edit.
        jira_url = _jira_base_url(project_id)

        def _describe(repo: str, what: str, notes: str, fields=None) -> str:
            return qf_pr.pr_description(_pr_template(repo, token), what, notes, fields)

        # --- Push to primary repo (Go tests + docs) ---
        if all_files:
            title = docs_title if tests_target else f"[QualityFlow] Test artifacts for {jira_id}"
            if tests_target:  # the STP alone, to the design-docs repo
                what, fields = _stp_pr_text(jira_id, jira_url, all_files[0]["content"], all_files[0]["path"])
                pr_body = _describe(owner_repo, what, f"Drafted with QualityFlow from {jira_id} and the issues "
                                                      "and pull requests it links.", fields)
            else:
                has_tests = any(f in all_files for f in file_groups["primary"] + file_groups["tier2"])
                pr_body = _describe(owner_repo, _files_pr_text(jira_id, jira_url, all_files, has_tests),
                                    f"Generated with QualityFlow for {jira_id}.")
            # An STP's PR waits as a draft for the team's review bot, until
            # the review loop or Ask for review marks it ready.
            pr_result = _push_and_pr(owner_repo, base_branch, all_files, title, pr_body,
                                     draft=bool(tests_target) and waits_for_bots(ROOT, jira_id))

        # --- Push tier2 files to tier2 repo (if separate) ---
        if tier2_separate:
            tier2_repo = tier2_target["full_name"]
            tier2_base = tier2_target.get("default_branch", "main")

            title = f"[QualityFlow] {'Tests' if tests_target else 'Tier 2 tests'} for {jira_id}"
            pr_body = _describe(
                tier2_repo,
                _files_pr_text(jira_id, jira_url, file_groups["tier2"], True,
                               plan_url=pr_result.get("url", "") if tests_target else ""),
                f"Generated with QualityFlow from the test description for {jira_id}. Review them as new code: "
                "collection is the only check they have passed.")
            tier2_pr_info = _push_and_pr(tier2_repo, tier2_base, file_groups["tier2"], title, pr_body)

        # Save PR info
        pr_info = {
            "jira_id": jira_id,
            "project_id": project_id,
            "branch": existing["branch"] if updating and existing.get("connected") else branch_name,
            "base_branch": base_branch,
            "target_repo": owner_repo,
            "platform": platform,
            "url": pr_result.get("url", ""),
            "number": pr_result.get("number"),
            "state": pr_result.get("state", "open"),
            "created": existing.get("created") if updating else datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "files": [f["path"] for f in all_files],
            # git blob shas of what we pushed: the next update refuses to
            # overwrite a file someone changed on the PR in between.
            "pushed_blobs": {f["path"]: _git_blob_sha(f["content"])
                             for f in all_files + file_groups["tier2"]},
        }
        if body.get("stp_folder"):
            pr_info["stp_folder"] = body["stp_folder"]
        if pr_result.get("draft"):
            pr_info["draft"] = True
        if updating:  # what the review loop keeps here
            pr_info.update({k: existing[k] for k in ("comments_pulled_at", "bot_rounds", "bot_done", "draft", "connected", "push_repo") if existing.get(k)})
        if tier2_pr_info:
            pr_info["tier2_pr"] = {
                "target_repo": tier2_target["full_name"],
                "url": tier2_pr_info.get("url", ""),
                "number": tier2_pr_info.get("number"),
            }
        _write_pr_info(jira_id, pr_info)

        # The fixes are on the PR now, so the review bots get their answers
        # (what the refine wrote for each thread), as the review loop does.
        replies = OUTPUTS / jira_id / "reviews" / f"{jira_id}_pr_replies.yaml"
        if updating and replies.exists():
            try:
                as_me = lambda method, url, data=None: _github_api(method, url, token, data)  # noqa: E731
                threads = [t for b in review_bots(ROOT, jira_id)
                           for _, _, t in qf_pr.bot_threads(as_me, owner_repo, pr_info["number"], b)[0]]
                _, errors = qf_pr.reply_in_threads(as_me, owner_repo, pr_info["number"], _read_yaml(replies).get("replies"),
                                                   "\n".join(threads), qf_pr.LOOP_MARKER, _redact_url)
                for e in errors:
                    logger.warning("%s: %s", jira_id, e)
                replies.unlink()  # said once
            except Exception:  # the push itself went through
                logger.exception("Could not answer the review bots on %s", pr_info.get("url"))

        # Slack notification
        _slack_pipeline_event(jira_id, "PR pushed",
                              f"{len(all_files)} files to {owner_repo}",
                              pr_info.get("url", ""))

        _audit("push_pr", await asyncio.to_thread(_resolve_actor, request, x_api_key, body, project_id),
               jira_id=jira_id,
               result="updated" if updating else "created", url=pr_info.get("url", ""))
        return {"status": "updated" if updating else "created", "pr": pr_info,
                **({"skipped": tests_skipped} if tests_skipped else {})}

    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Push to PR failed for %s", jira_id)
        raise HTTPException(500, f"Failed to push PR: {e}")


# ---------------------------------------------------------------------------
# Approval Gates — human-in-the-loop review
# ---------------------------------------------------------------------------

_DEFAULT_GATES = ["stp", "std"]  # Phases requiring manual approval before proceeding


def _get_approval_gates(project_id: str) -> list[str]:
    """Get the list of phases requiring manual approval for a project."""
    proj_yaml = CONFIG / "projects" / project_id / "project.yaml"
    if proj_yaml.exists():
        cfg = _read_yaml(proj_yaml)
        gates = cfg.get("approval_gates")
        if gates is not None:
            return gates
    return _DEFAULT_GATES


def _read_approvals(jira_id: str) -> dict:
    """Read approval state from state file (both shapes: see qf_pr.read_approvals)."""
    return qf_pr.read_approvals(_state_dir(jira_id) / "approvals.yaml")


def _write_approvals(jira_id: str, approvals: dict) -> None:
    """Write approval state to state file."""
    state_dir = _state_dir(jira_id)
    state_dir.mkdir(parents=True, exist_ok=True)
    _write_yaml(state_dir / "approvals.yaml", approvals)


@app.get("/api/pipelines/{jira_id}/approvals")
def get_approvals(jira_id: str):
    """Get approval status for all gated phases."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    project_id = _infer_project(jira_id)
    gates = _get_approval_gates(project_id)
    approvals = _read_approvals(jira_id)

    return {
        "jira_id": jira_id,
        "gates": gates,
        "approvals": approvals,
    }


def _unapprove(jira_id: str, doc: str, reviewer: str, comment: str, cascade: bool) -> dict:
    """Take back the decision on `doc` (stp|std) so it can be worked on again:
    it goes back to awaiting approval, with Edit and Request changes. What was
    already built from it (the STD from an STP, tests from an STD) would no
    longer match, so it is archived like Reset Phase; the caller confirms that
    with `cascade`."""
    approvals = _read_approvals(jira_id)
    if _GATE_APPROVAL_KEY.get(doc, doc) not in approvals and doc not in approvals:
        raise HTTPException(409, f"The {doc.upper()} has no decision to take back")
    reset: list[str] = []
    if _downstream_built(jira_id, doc):
        built = {"stp": "Test cases (STD) were", "std": "Tests were"}[doc]
        if not cascade:
            raise HTTPException(409, f"{built} built from this {doc.upper()}: un-approving it also "
                                     "moves them to history. Confirm to continue.")
        reset, _, _ = _reset_from(jira_id, _REFINE_DOWNSTREAM[doc][0])
    _drop_gate_decision(jira_id, doc)
    _audit("unapprove_phase", reviewer, jira_id=jira_id, phase=doc,
           reset=",".join(reset) or "-", comment=comment or "-")
    _slack_pipeline_event(jira_id, f"{doc.upper()} un-approved",
                          f"Reviewer: {reviewer}" + (f" — {comment}" if comment else ""))
    return {"status": "ok", "phase": doc, "unapproved": True, "reset": reset}


@app.post("/api/pipelines/{jira_id}/approve/{phase}")
async def approve_phase(jira_id: str, phase: str, request: Request, x_api_key: str = Header(default="")):
    """Approve or reject a gated phase."""
    await _check_identity(request, x_api_key)

    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    project_id = _infer_project(jira_id)
    gates = _get_approval_gates(project_id)
    if phase not in gates:
        raise HTTPException(400, f"Phase '{phase}' is not a gated phase. Gates: {gates}")

    try:
        body = await request.json()
    except Exception:
        body = {}

    action = body.get("action", "approve")  # "approve" or "reject"
    # OBS-01-F6: body.reviewer used to override the resolved identity, so a
    # caller holding only the shared API key could sign an approval under any
    # name. The audit identity is now always resolved server-side; the
    # client-supplied name is kept alongside it, clearly marked as a claim.
    reviewer = await asyncio.to_thread(_resolve_actor, request, x_api_key, body, project_id)
    claimed_name = str(body.get("reviewer") or "").strip()[:120]
    comment = body.get("comment", "")

    if action not in ("approve", "reject", "unapprove"):
        raise HTTPException(400, f"Invalid action: {action}. Must be 'approve', 'reject' or 'unapprove'")
    if action == "unapprove":
        await _check_identity(request, x_api_key, jira_id)  # archives what was built from it: the owner's call
        return _unapprove(jira_id, phase, reviewer, comment, bool(body.get("cascade")))

    approvals = _read_approvals(jira_id)
    # Write under the CLI's canonical key (stp_review/std_review) — the one the
    # pipeline-state gate actually reads. Writing "stp"/"std" recorded a decision
    # the pipeline could not see.
    approval_key = _GATE_APPROVAL_KEY.get(phase, phase)
    approvals[approval_key] = {
        "status": "approved" if action == "approve" else "rejected",
        "reviewer": reviewer,
        "comment": comment,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if claimed_name and claimed_name != reviewer:
        approvals[approval_key]["claimed_name"] = claimed_name  # display only — not identity
    _write_approvals(jira_id, approvals)

    _audit("approve_phase", reviewer, jira_id=jira_id, phase=phase,
           result=approvals[approval_key]["status"], claimed_name=claimed_name or "-")

    # Slack notification
    _slack_pipeline_event(jira_id, f"{phase.replace('_', ' ').title()} {action}ed",
                          f"Reviewer: {reviewer}" + (f" — {comment}" if comment else ""))

    return {"status": "ok", "phase": phase, "approval": approvals[approval_key]}


@app.get("/api/git/status")
def git_integration_status():
    """Check Git integration status — which tokens are configured."""
    return {
        "github": {"configured": bool(_GITHUB_TOKEN), "token_prefix": _GITHUB_TOKEN[:4] + "..." if _GITHUB_TOKEN else None},
        "gitlab": {"configured": bool(_GITLAB_TOKEN), "token_prefix": _GITLAB_TOKEN[:4] + "..." if _GITLAB_TOKEN else None},
    }


@app.get("/api/pipelines/{jira_id}/pr-status")
def get_pr_status(jira_id: str):
    """Get PR/MR status for a Jira ticket."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    pr_info = _read_pr_info(jira_id)
    if not pr_info:
        return {"status": "none", "jira_id": jira_id}
    return {"status": "exists", "pr": pr_info}


@app.post("/api/pipelines/{jira_id}/refresh-pr")
def refresh_pr_status(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Poll GitHub/GitLab for current PR state and update pr_info.yaml."""
    _check_api_key_or_origin(request, x_api_key)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    pr_info = _read_pr_info(jira_id)
    if not pr_info or not pr_info.get("url"):
        raise HTTPException(404, "No PR info found for this ticket")

    token = _GITHUB_TOKEN if pr_info.get("platform", "github") == "github" else _GITLAB_TOKEN
    if not token:
        raise HTTPException(400, "No token configured for PR platform")

    updated = False
    try:
        # Refresh primary PR
        if pr_info.get("number") and pr_info.get("target_repo"):
            repo = pr_info["target_repo"]
            data = _github_api("GET", f"https://api.github.com/repos/{repo}/pulls/{pr_info['number']}", token)
            new_state = "merged" if data.get("merged") else data.get("state", "unknown")
            # Explicit refresh is the cache-bypass path — push the fresh value
            # into the list-endpoint TTL cache so the two never disagree.
            _pr_state_cache[pr_info["url"]] = (new_state, time.time())
            if new_state != pr_info.get("state"):
                pr_info["state"] = new_state
                updated = True

        # Refresh tier2 PR
        t2 = pr_info.get("tier2_pr", {})
        if t2.get("number") and t2.get("target_repo"):
            data = _github_api("GET", f"https://api.github.com/repos/{t2['target_repo']}/pulls/{t2['number']}", token)
            new_state = "merged" if data.get("merged") else data.get("state", "unknown")
            t2["state"] = new_state
            updated = True

        if updated:
            _write_pr_info(jira_id, pr_info)

    except RuntimeError as e:
        raise HTTPException(502, f"GitHub API error: {e}")

    return {"status": "refreshed", "pr": pr_info, "changed": updated}


@app.post("/api/pipelines/{jira_id}/close-pr")
async def close_or_reopen_pr(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Close or reopen the PR(s) for a pipeline."""
    await _check_identity(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    pr_info = _read_pr_info(jira_id)
    if not pr_info or not pr_info.get("url"):
        raise HTTPException(404, "No PR info found for this ticket")

    try:
        body = await request.json()
    except Exception:
        body = {}

    action = body.get("action", "close")  # "close" or "reopen"
    new_state = "closed" if action == "close" else "open"

    # Resolve token: user-provided or server-side
    user_token = body.get("github_token", "").strip()
    token = user_token or _GITHUB_TOKEN
    if not token:
        raise HTTPException(400, "No GitHub token available. Configure in Settings.")

    try:
        # Update primary PR
        if pr_info.get("number") and pr_info.get("target_repo"):
            repo = pr_info["target_repo"]
            _github_api("PATCH", f"https://api.github.com/repos/{repo}/pulls/{pr_info['number']}",
                        token, {"state": new_state})
            pr_info["state"] = new_state

        # Update tier2 PR
        t2 = pr_info.get("tier2_pr", {})
        if t2.get("number") and t2.get("target_repo"):
            _github_api("PATCH", f"https://api.github.com/repos/{t2['target_repo']}/pulls/{t2['number']}",
                        token, {"state": new_state})
            t2["state"] = new_state

        pr_info["state_changed"] = datetime.now().isoformat(timespec="seconds")
        _write_pr_info(jira_id, pr_info)

    except RuntimeError as e:
        raise HTTPException(502, f"GitHub API error: {e}")

    _audit(f"{action}_pr", _resolve_actor(request, x_api_key), jira_id=jira_id, result=new_state)
    return {"status": new_state, "pr": pr_info}


# ---------------------------------------------------------------------------
# Jira Integration — live ticket status
# ---------------------------------------------------------------------------

_JIRA_URL = os.environ.get("JIRA_URL", "")
_JIRA_USERNAME = os.environ.get("JIRA_USERNAME", "")
_JIRA_API_TOKEN = os.environ.get("JIRA_API_TOKEN", "")

# In-memory cache: jira_id → (data, timestamp) — bounded LRU
_jira_cache: dict[str, tuple[dict, float]] = {}
_JIRA_CACHE_TTL = 300  # 5 minutes
_JIRA_ERROR_TTL = 30  # negative cache — a down Jira must not be re-hit serially every poll
_JIRA_CACHE_MAX = 200  # max entries before eviction


def _jira_cache_put(jira_id: str, result: dict, now: float) -> None:
    """Insert with bounded-size eviction (oldest first)."""
    if len(_jira_cache) >= _JIRA_CACHE_MAX:
        oldest = sorted(_jira_cache, key=lambda k: _jira_cache[k][1])
        for k in oldest[:len(_jira_cache) - _JIRA_CACHE_MAX + 1]:
            del _jira_cache[k]
    _jira_cache[jira_id] = (result, now)


def _jira_ssl_context() -> ssl.SSLContext:
    # ponytail: verified by default (Basic-auth creds go over this connection);
    # QF_JIRA_INSECURE_TLS is the escape hatch for an internal Jira with a
    # self-signed cert — never disable verification unconditionally.
    ctx = ssl.create_default_context()
    if os.environ.get("QF_JIRA_INSECURE_TLS", "").lower() in ("1", "true", "yes"):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _jira_configured() -> bool:
    return bool(_JIRA_URL and _JIRA_USERNAME and _JIRA_API_TOKEN)


def _jira_fetch(jira_id: str) -> dict:
    """Fetch ticket data from Jira REST API with caching."""
    now = time.time()
    cached = _jira_cache.get(jira_id)
    if cached:
        # Errors are cached too (PERF-05), just with a short TTL so recovery is quick.
        ttl = _JIRA_ERROR_TTL if "error" in cached[0] else _JIRA_CACHE_TTL
        if (now - cached[1]) < ttl:
            return cached[0]

    # Build Basic auth header
    creds = base64.b64encode(f"{_JIRA_USERNAME}:{_JIRA_API_TOKEN}".encode()).decode()
    fields = "summary,status,assignee,priority,issuetype,labels,components,created,updated,resolution"
    url = f"{_JIRA_URL.rstrip('/')}/rest/api/2/issue/{jira_id}?fields={fields}"

    req = urllib.request.Request(url, headers={
        "Authorization": f"Basic {creds}",
        "Accept": "application/json",
    })

    try:
        with urllib.request.urlopen(req, context=_jira_ssl_context(), timeout=10) as resp:
            raw = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            err = {"error": f"Ticket {jira_id} not found", "status_code": 404}
        else:
            err = {"error": f"Jira API error: {e.code}", "status_code": e.code}
        _jira_cache_put(jira_id, err, now)
        return err
    except Exception as e:
        err = {"error": f"Failed to connect to Jira: {e}"}
        _jira_cache_put(jira_id, err, now)
        return err

    f = raw.get("fields", {})
    result = {
        "key": raw.get("key", jira_id),
        "summary": f.get("summary", ""),
        "status": f.get("status", {}).get("name", ""),
        "status_category": f.get("status", {}).get("statusCategory", {}).get("key", ""),
        "assignee": f.get("assignee", {}).get("displayName", "Unassigned") if f.get("assignee") else "Unassigned",
        "assignee_avatar": f.get("assignee", {}).get("avatarUrls", {}).get("24x24", "") if f.get("assignee") else "",
        "priority": f.get("priority", {}).get("name", "") if f.get("priority") else "",
        "priority_icon": f.get("priority", {}).get("iconUrl", "") if f.get("priority") else "",
        "issue_type": f.get("issuetype", {}).get("name", "") if f.get("issuetype") else "",
        "issue_type_icon": f.get("issuetype", {}).get("iconUrl", "") if f.get("issuetype") else "",
        "labels": f.get("labels", []),
        "components": [c.get("name", "") for c in f.get("components", [])],
        "resolution": f.get("resolution", {}).get("name", "") if f.get("resolution") else None,
        "created": f.get("created", ""),
        "updated": f.get("updated", ""),
        "url": f"{_JIRA_URL.rstrip('/')}/browse/{jira_id}",
    }

    _jira_cache_put(jira_id, result, now)
    return result


@app.get("/api/jira/status")
def jira_status():
    """Check Jira integration status."""
    return {
        "configured": _jira_configured(),
        "url": _JIRA_URL if _jira_configured() else None,
        "username": _JIRA_USERNAME if _jira_configured() else None,
        "cache_size": len(_jira_cache),
        "cache_ttl": _JIRA_CACHE_TTL,
    }


@app.get("/api/jira/batch")
def get_jira_batch(ids: str = ""):
    """Fetch multiple Jira tickets at once. ids=PROJ-12345,PROJ-12346"""
    if not _jira_configured():
        return {"configured": False, "tickets": {}}

    jira_ids = [j.strip().upper() for j in ids.split(",") if j.strip()]
    if not jira_ids:
        return {"configured": True, "tickets": {}}

    tickets = {}
    for jid in jira_ids[:20]:  # Cap at 20 to avoid abuse
        if re.match(r"^[A-Z]+-\d+$", jid):
            tickets[jid] = _jira_fetch(jid)

    return {"configured": True, "tickets": tickets}


@app.get("/api/jira/{jira_id}")
def get_jira_ticket(jira_id: str):
    """Get live Jira ticket status."""
    jira_id = jira_id.strip().upper()
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID: {jira_id}")

    if not _jira_configured():
        return {
            "configured": False,
            "message": "Jira integration not configured. Set JIRA_URL, JIRA_USERNAME, JIRA_API_TOKEN env vars.",
        }

    data = _jira_fetch(jira_id)
    if "error" in data:
        raise HTTPException(data.get("status_code", 502), data["error"])

    return {"configured": True, **data}


# ---------------------------------------------------------------------------
# Pipeline Reset — re-run from a specific phase
# ---------------------------------------------------------------------------

_PHASE_ORDER = ["stp", "std", "codegen"]

# Map phases to the output directories/files they produce (legacy-shaped
# patterns: "{sub}/{id}/...") — _phase_output_targets() also derives the
# canonical "{id}/{sub}/..." counterpart so reset clears both layouts.
_PHASE_OUTPUTS: dict[str, list[str]] = {
    "stp": ["stp/{id}/{id}_test_plan.md", "stp/{id}/{id}_regression_analysis.yaml", "stp/{id}/{id}_scenario_tiers.yaml",
            "reviews/{id}/{id}_stp_review.md",
            "reviews/{id}/{id}_stp_refinement_log.md", "reviews/{id}/{id}_stp_feedback.md"],
    "std": ["std/{id}/", "reviews/{id}/{id}_std_review.md",
            "reviews/{id}/{id}_std_refinement_log.md", "reviews/{id}/{id}_std_feedback.md"],
    "codegen": ["go-tests/{id}/", "python-tests/{id}/"],
}


def _phase_output_targets(jira_id: str, pattern: str) -> list[Path]:
    """Canonical + legacy candidate paths for a _PHASE_OUTPUTS pattern."""
    legacy_rel = pattern.format(id=jira_id)
    legacy = OUTPUTS / legacy_rel
    parts = legacy_rel.split("/", 2)  # "{sub}/{id}/{rest}" — rest may be "" (dir patterns end in "/")
    if len(parts) < 2:
        return [legacy]
    sub, rest = parts[0], (parts[2] if len(parts) > 2 else "")
    canonical = OUTPUTS / jira_id / sub / rest if rest else OUTPUTS / jira_id / sub
    return [canonical, legacy]


_PREVIOUS_ROTATIONS_KEPT = 3


def _archive_to_previous(target: Path, ts: str) -> None:
    """Archive `target` into a timestamped .previous-{ts}/ dir before reset_pipeline
    deletes it, then prune to the 3 most recent rotations per parent dir.

    Replaces archiving straight into a single `.previous/` dir, which a second
    reset of the same phase silently destroyed (shutil.rmtree of the existing
    archive right before writing the new one) — so only the latest reset's
    "before" snapshot ever survived. See _latest_previous() for the reader side.
    """
    prev_dir = target.parent / f".previous-{ts}"
    prev_dir.mkdir(parents=True, exist_ok=True)
    target.rename(prev_dir / target.name)
    _prune_previous(target.parent)


def _snapshot_to_previous(target: Path, ts: str) -> None:
    """Copy (not move) `target` into .previous-{ts}/ right before it is rewritten
    in place — a dashboard edit, or a refine run — so artifact_diff can show
    "What changed". Same rotation dirs and pruning as _archive_to_previous.
    copy2 keeps the pre-change mtime, which is what _latest_previous orders by."""
    prev_dir = target.parent / f".previous-{ts}"
    prev_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, prev_dir / target.name)
    _prune_previous(target.parent)


def _prune_previous(parent: Path) -> None:
    """Keep the newest _PREVIOUS_ROTATIONS_KEPT .previous-{ts}/ dirs under `parent`."""
    rotations = sorted(parent.glob(".previous-*"), reverse=True)
    for old in rotations[_PREVIOUS_ROTATIONS_KEPT:]:
        shutil.rmtree(old, ignore_errors=True)


def _latest_previous(target: Path) -> Path | None:
    """Most recently archived copy of `target`, across the legacy single
    `.previous/` dir (still written by the outputs-upload endpoint) and the
    rotated `.previous-{ts}/` dirs reset_pipeline now writes. None if neither
    has an archived copy. Shared by artifact_diff."""
    candidates = [p for p in (
        target.parent / ".previous" / target.name,
        *(d / target.name for d in target.parent.glob(".previous-*")),
    ) if p.exists()]
    return max(candidates, key=lambda p: p.stat().st_mtime, default=None)


def _reset_from(jira_id: str, from_phase: str) -> tuple[list[str], list[str], str]:
    """Archive `from_phase` and everything after it to .previous-<ts>, drop their
    approvals and reset their state. Returns (phases cleared, files archived, ts)."""
    with _ticket_maintenance(jira_id):
        start_idx = _PHASE_ORDER.index(from_phase)
        phases_to_clear = _PHASE_ORDER[start_idx:]
        cleared: list[str] = []
        reset_ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

        approvals = _read_approvals(jira_id)
        dropped_approvals = False
        for phase in phases_to_clear:
            for pattern in _PHASE_OUTPUTS.get(phase, []):
                for target in _phase_output_targets(jira_id, pattern):
                    if target.exists():
                        _archive_to_previous(target, reset_ts)
                        cleared.append(str(target.relative_to(OUTPUTS)))

            # Clear approvals for this phase under BOTH keys: approve_phase writes
            # the canonical gate key ("stp_review"/"std_review"), so deleting only
            # approvals[phase] cleared nothing and the regenerated document
            # inherited the previous sign-off.
            for key in {_GATE_APPROVAL_KEY.get(phase, phase), phase}:
                if key in approvals:
                    del approvals[key]
                    dropped_approvals = True
        if dropped_approvals:
            _write_approvals(jira_id, approvals)

        # Reset the phase status too — the artifacts were just archived away, but
        # pipeline_state.yaml still read "completed" for every one of them.
        # Only touch an existing state file: tickets without one are served from
        # _infer_state, and inventing one here would freeze that inference.
        state_file = _state_dir(jira_id) / "pipeline_state.yaml"
        if state_file.exists():
            def _clear_phases(state: dict) -> dict:
                if not isinstance(state.get("phases"), dict):
                    state["phases"] = {}
                for phase in phases_to_clear:
                    state["phases"][phase] = {"status": "pending"}
                return state

            _atomic_yaml_update(state_file, _clear_phases)

        # Clear PR info if resetting from stp or earlier (full re-run)
        if start_idx <= 1:
            pr_file = _state_dir(jira_id) / "pr_info.yaml"
            if pr_file.exists():
                pr_file.unlink()
                cleared.append(f"state/{jira_id}/pr_info.yaml")

        _invalidate_state_caches()  # archive/unlink bypasses _atomic_write_text
        return phases_to_clear, cleared, reset_ts


@app.post("/api/pipelines/{jira_id}/reset/{from_phase}")
def reset_pipeline(jira_id: str, from_phase: str, request: Request, x_api_key: str = Header(default="")):
    """Reset a pipeline from a given phase — clears that phase and all downstream outputs."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    if from_phase not in _PHASE_ORDER:
        raise HTTPException(400, f"Unknown phase: {from_phase}. Valid: {', '.join(_PHASE_ORDER)}")
    phases_to_clear, cleared, reset_ts = _reset_from(jira_id, from_phase)
    _audit("reset_phase", _resolve_actor(request, x_api_key), jira_id=jira_id, phase=from_phase,
           phases_cleared=",".join(phases_to_clear), archived_to=f".previous-{reset_ts}")
    return {
        "status": "reset",
        "jira_id": jira_id,
        "from_phase": from_phase,
        "phases_cleared": phases_to_clear,
        "files_cleared": cleared,
    }


# ---------------------------------------------------------------------------
# Delete Pipeline — remove all outputs for a Jira ID
# ---------------------------------------------------------------------------

@app.delete("/api/pipelines/{jira_id}")
def delete_pipeline(jira_id: str, request: Request, x_api_key: str = Header(default="")):
    """Delete all outputs for a pipeline. Allowed from dashboard UI or with API key."""
    _check_rate_limit(request)
    _check_api_key_or_origin(request, x_api_key, jira_id)
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    with _ticket_maintenance(jira_id):
        # DATA-01-F11: archive first — same tombstone reset_pipeline writes.
        delete_ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        deleted_dirs: list[str] = []
        for subdir in ("stp", "std", "reviews", "go-tests", "python-tests", "state"):
            target = OUTPUTS / subdir / jira_id
            if target.is_dir():
                _archive_to_previous(target, delete_ts)
                deleted_dirs.append(f"{subdir}/{jira_id}")
        # Canonical JIRA-first layout — this ticket's artifacts may live here instead.
        canonical_dir = OUTPUTS / jira_id
        if canonical_dir.is_dir():
            _archive_to_previous(canonical_dir, delete_ts)
            deleted_dirs.append(jira_id)

        if not deleted_dirs:
            raise HTTPException(404, f"No outputs found for {jira_id}")

        _invalidate_state_caches()  # archive bypasses _atomic_write_text
        _audit("delete_pipeline", _resolve_actor(request, x_api_key), jira_id=jira_id,
               deleted=",".join(deleted_dirs), archived_to=f".previous-{delete_ts}")
        return {
            "status": "deleted",
            "jira_id": jira_id,
            "deleted": deleted_dirs,
        }


# ---------------------------------------------------------------------------
# Artifact Diff — compare current vs previous version
# ---------------------------------------------------------------------------

@app.get("/api/artifacts/{jira_id}/{artifact_type}/diff")
def artifact_diff(jira_id: str, artifact_type: str):
    """Return diff between current and previous version of an artifact."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    if artifact_type not in _ARTIFACT_KINDS:
        raise HTTPException(400, f"Diff not supported for artifact type: {artifact_type}")

    current_file = _artifact_path(jira_id, artifact_type)
    prev_file = _latest_previous(current_file)

    if not current_file.exists():
        raise HTTPException(404, "Current artifact not found")
    if not prev_file:
        return {"has_diff": False, "message": "No previous version available"}

    current_text = current_file.read_text(errors="replace")
    prev_text = prev_file.read_text(errors="replace")

    if current_text == prev_text:
        return {"has_diff": False, "message": "No changes between versions"}

    # Generate unified diff
    import difflib
    diff_lines = list(difflib.unified_diff(
        prev_text.splitlines(keepends=True),
        current_text.splitlines(keepends=True),
        fromfile=f"previous/{current_file.name}",
        tofile=f"current/{current_file.name}",
        n=3,
    ))
    additions = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    deletions = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))

    return {
        "has_diff": True,
        "diff": "".join(diff_lines),
        "stats": {"additions": additions, "deletions": deletions},
    }


# ---------------------------------------------------------------------------
# Pipeline Summary Export
# ---------------------------------------------------------------------------

@app.get("/api/pipelines/{jira_id}/summary")
def pipeline_summary(jira_id: str):
    """Generate a markdown summary of a pipeline for sharing."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    state_file = _state_dir(jira_id) / "pipeline_state.yaml"
    state = _read_state(state_file) if state_file.exists() else _infer_state(jira_id)
    phases = state.get("phases", {})
    project_id = state.get("project_id", _infer_project(jira_id))
    pr_info = _read_pr_info(jira_id)

    phase_labels = {
        "stp": "STP", "std": "STD", "codegen": "Test Generation",
    }
    status_emoji = {
        "completed": "done", "in_progress": "in progress",
        "awaiting_approval": "awaiting approval", "pending": "pending", "failed": "failed",
    }

    lines = [
        f"## QualityFlow Pipeline: {jira_id}",
        f"**Project:** {project_id.upper()}  ",
        f"**Jira:** {jira_id}  ",
        "",
        "| Phase | Status | Verdict |",
        "|-------|--------|---------|",
    ]
    for p_name in _PHASE_ORDER:
        phase = phases.get(p_name, {})
        st = status_emoji.get(phase.get("status", "pending"), phase.get("status", "pending"))
        verdict = phase.get("verdict", "-")
        label = phase_labels.get(p_name, p_name)
        lines.append(f"| {label} | {st} | {verdict} |")

    if pr_info and pr_info.get("url"):
        lines.extend([
            "",
            f"**PR:** [{pr_info.get('target_repo', '')}#{pr_info.get('number', '')}]({pr_info['url']}) ({pr_info.get('state', 'unknown')})",
        ])
        if pr_info.get("tier2_pr", {}).get("url"):
            t2 = pr_info["tier2_pr"]
            lines.append(f"**Tier 2 PR:** [{t2.get('target_repo', '')}#{t2.get('number', '')}]({t2['url']})")

    lines.extend(["", f"*Generated by QualityFlow dashboard — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}*"])

    return {"markdown": "\n".join(lines), "jira_id": jira_id}


# ---------------------------------------------------------------------------
# Traceability — requirements -> STP scenarios -> STD scenarios -> tests
# ---------------------------------------------------------------------------

# STP Section III "Requirements Mapping"/"Test Scenarios": a group bullet
# "- **[JIRA-KEY]** — <free text or comma-separated requirement refs>" —
# used both for the Requirements Mapping definitions and, in Test Scenarios,
# as the line directly above a TS-NN heading that carries that heading's
# requirement refs.
_STP_REQ_GROUP_RE = re.compile(r"^\s*-\s*\*\*\[([A-Za-z][A-Za-z0-9]*-\d+)\]\*\*\s*[—-]\s*(.+)$")
# Requirements Mapping definition bullet: "- **REQ-01:** description" or
# "- **REQ-{JIRA}-01:** description".
_STP_REQ_DEF_RE = re.compile(r"^\s*-\s*\*\*(REQ-[A-Za-z0-9-]+):\*\*\s*(.+)$")
# Test Scenarios heading: "  - **TS-01: Some title** [e2e, P1]".
_STP_TS_HEADING_RE = re.compile(r"^\s*-\s*\*\*TS-(\d+):\s*(.*?)\*\*\s*(?:\[([^\]]*)\])?\s*$")
# The template's scenario line, its label before or after the id or at the end:
# "  - *Test Scenario:* **TS-01**: [Tier 1] Verify ..." or
# "  - *Test Scenario:* [Tier 1] **TS-01:** Verify ...".
_STP_TS_LINE_RE = re.compile(
    r"^\s*-\s*\*Test Scenario:\*\s*(?:\[([^\]]*)\]\s*)?\*\*TS-(\d+)(?:\*\*:|:\*\*)\s*"
    r"(?:\[([^\]]*)\]\s*)?(.*?)\s*(?:\[([^\]]*)\])?\s*$")
# Requirement tokens inside a group bullet's free text: fine-grained
# REQ-{JIRA}-NN / legacy REQ-NN, or a bare Jira key.
_REQ_TOKEN_RE = re.compile(r"REQ-[A-Za-z0-9-]+|[A-Z][A-Z0-9]*-\d+")
_BARE_REQ_NN_RE = re.compile(r"^REQ-(\d+)$")


def _normalize_req_id(token: str, jira_id: str) -> str:
    """Legacy ticket-less 'REQ-01' -> 'REQ-{JIRA_ID}-01' for display. Already
    fully-qualified REQ-{JIRA}-NN ids and bare Jira keys pass through unchanged."""
    m = _BARE_REQ_NN_RE.match(token)
    return f"REQ-{jira_id}-{m.group(1)}" if m else token


def _parse_stp_requirements(text: str, jira_id: str) -> tuple[list[str], dict[str, dict]]:
    """Parse STP Section III into (req_defs, ts_map).

    req_defs: requirement ids declared in the Requirements Mapping subsection,
    in document order (deduplicated).
    ts_map: {"TS-01": {"requirements": [...], "title": str, "labels": [...]}}
    from the Test Scenarios subsection — each TS-NN heading's requirement refs
    come from the group bullet directly above it.

    Never raises — a document that doesn't match this shape just yields
    ([], {}), so a partial/legacy/malformed STP degrades gracefully instead
    of 500ing the endpoint.
    """
    req_defs: list[str] = []
    ts_map: dict[str, dict] = {}
    group_keys: list[str] = []
    try:
        pending_reqs: list[str] = []
        for line in text.splitlines():
            m_group = _STP_REQ_GROUP_RE.match(line)
            if m_group:
                # Refs in the free text, else the bracketed key itself: the
                # template's "- **[KEY]** — user story" names no other ref.
                tokens = _REQ_TOKEN_RE.findall(m_group.group(2)) or [m_group.group(1)]
                pending_reqs = [_normalize_req_id(t, jira_id) for t in tokens]
                group_keys.extend(pending_reqs)
                continue
            m_def = _STP_REQ_DEF_RE.match(line)
            if m_def:
                req_defs.append(_normalize_req_id(m_def.group(1), jira_id))
                continue
            m_ts = _STP_TS_HEADING_RE.match(line)
            if m_ts:
                labels = [s.strip() for s in (m_ts.group(3) or "").split(",") if s.strip()]
                ts_map[f"TS-{m_ts.group(1)}"] = {
                    "requirements": pending_reqs,
                    "title": m_ts.group(2).strip(),
                    "labels": labels,
                }
                continue
            m_line = _STP_TS_LINE_RE.match(line)
            if m_line:
                label = m_line.group(1) or m_line.group(3) or m_line.group(5) or ""
                ts_map[f"TS-{m_line.group(2)}"] = {
                    "requirements": pending_reqs,
                    "title": m_line.group(4).strip(),
                    "labels": [x.strip() for x in label.split(",") if x.strip()],
                }
    except Exception:
        return [], {}

    seen: set[str] = set()
    ordered: list[str] = []
    # No "REQ-NN:" definitions (the current template has none): the group
    # bullets' keys are the requirements.
    for r in req_defs or group_keys:
        if r not in seen:
            seen.add(r)
            ordered.append(r)
    return ordered, ts_map


def _parse_std_scenarios(std_data: dict) -> list[dict]:
    """STD YAML `scenarios` -> a flat list of the fields traceability needs.
    Tolerant of missing/malformed fields — a broken scenario entry is skipped,
    not fatal to the rest of the document."""
    raw = std_data.get("scenarios") if isinstance(std_data, dict) else None
    out: list[dict] = []
    for sc in raw if isinstance(raw, list) else []:
        if not isinstance(sc, dict):
            continue
        objective = sc.get("test_objective") or {}
        title = (objective.get("title") if isinstance(objective, dict) else None) or sc.get("test_id") or ""
        req_ids = sc.get("requirement_ids")
        targets = sc.get("coverage_targets")
        out.append({
            "std_test_id": sc.get("test_id"),
            "title": title,
            "stp_scenario_id": sc.get("stp_scenario_id") or None,
            "requirement_ids": req_ids if isinstance(req_ids, list) and req_ids else None,
            "requirement_id": sc.get("requirement_id"),
            # Absent coverage_status means NEW — the backward-compatible default
            # documented in CLAUDE.md, applied here so consumers don't each guess.
            "coverage_status": sc.get("coverage_status") or "NEW",
            "priority": sc.get("priority"),
            "test_type": sc.get("test_type"),
            "coverage_targets": targets if isinstance(targets, list) and targets else None,
        })
    return out


# Python: @pytest.mark.qf_test_id("TS-...") decorator — a runtime-visible marker.
_PY_QF_MARK_RE = re.compile(r'@pytest\.mark\.qf_test_id\(\s*["\']([^"\']+)["\']\s*\)')
_PY_DEF_RE = re.compile(r"^(\s*)def\s+(test_\w+)\s*\(")
# Docstring/comment fallback tag, shared by Python docstrings and Go It()/comments:
# "[TS-...]" or "[test_id:TS-...]".
_BRACKET_TAG_RE = re.compile(r"\[(?:test_id:)?(TS-[A-Za-z0-9-]+)\]")
_GO_FUNC_RE = re.compile(r"func\s+(Test\w+)\s*\(")


def _scan_python_test_file(text: str, filename: str, result: dict[str, list[dict]]) -> None:
    """Map std_test_id -> [{function, file, marker}] for one Python test file.
    marker='id' when a @pytest.mark.qf_test_id(...) decorator sits directly
    above the def; else marker='docstring' when the function's own docstring
    carries a "[TS-...]" tag. A test with neither is simply not indexed."""
    lines = text.splitlines()
    n = len(lines)
    i = 0
    while i < n:
        m = _PY_DEF_RE.match(lines[i])
        if not m:
            i += 1
            continue
        func = m.group(2)

        marker_id = None
        j = i - 1
        while j >= 0 and lines[j].strip().startswith("@"):
            dm = _PY_QF_MARK_RE.search(lines[j])
            if dm:
                marker_id = dm.group(1)
                break
            j -= 1
        if marker_id:
            result.setdefault(marker_id, []).append({"function": func, "file": filename, "marker": "id"})
            i += 1
            continue

        # The docstring follows the signature, which can span lines
        # (def test_x(\n    fixture: T,\n) -> None:) — walk to where its
        # parentheses close first.
        k, depth = i, 0
        while k < n:
            code = lines[k].split("#", 1)[0]
            depth += code.count("(") - code.count(")")
            if depth <= 0:
                break
            k += 1
        k += 1
        while k < n and not lines[k].strip():
            k += 1
        if k < n and ('"""' in lines[k] or "'''" in lines[k]):
            quote = '"""' if '"""' in lines[k] else "'''"
            doc_lines = [lines[k]]
            if lines[k].count(quote) < 2:
                m2 = k + 1
                while m2 < n and quote not in lines[m2]:
                    doc_lines.append(lines[m2])
                    m2 += 1
                if m2 < n:
                    doc_lines.append(lines[m2])
            tag = _BRACKET_TAG_RE.search("\n".join(doc_lines))
            if tag:
                result.setdefault(tag.group(1), []).append({"function": func, "file": filename, "marker": "docstring"})
        i += 1


def _scan_go_test_file(text: str, filename: str, result: dict[str, list[dict]]) -> None:
    """Map std_test_id -> [{function, file, marker}] for one Go test file, via
    the "[test_id:TS-...]" tag Go stubs embed in It()/PendingIt() descriptions
    or doc-comments near the func. Always marker='docstring' — Go has no
    runtime-visible marker equivalent to a pytest mark."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = _GO_FUNC_RE.search(line)
        if not m:
            continue
        window = "\n".join(lines[i:i + 40])
        tag = _BRACKET_TAG_RE.search(window)
        if tag:
            result.setdefault(tag.group(1), []).append({"function": m.group(1), "file": filename, "marker": "docstring"})


def _match_tests_to_scenarios(jira_id: str) -> dict[str, list[dict]]:
    """std_test_id -> [{function, file, marker}], scanning every generated
    Python/Go test file for this ticket. Degrades to {} on any read failure —
    a scenario just gets tests: [] rather than a 500."""
    result: dict[str, list[dict]] = {}
    for lang, scanner in (("python", _scan_python_test_file), ("go", _scan_go_test_file)):
        for f in _find_test_files(jira_id, lang):
            try:
                scanner(f.read_text(errors="replace"), f.name, result)
            except Exception:
                continue
    return result


@app.get("/api/pipelines/{jira_id}/ci-runs")
def pipeline_ci_runs(jira_id: str):
    """Recorded CI test runs for one ticket (outputs/{id}/ci/test_runs.yaml,
    written by scripts/qf_record_ci.py). Newest last, capped at 50 by the
    writer. {"runs": []} when nothing is recorded yet — never 404s, so the
    dashboard can show the wire-up snippet instead."""
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")
    data = _read_yaml(OUTPUTS / jira_id / "ci" / "test_runs.yaml")
    runs = data.get("runs") if isinstance(data, dict) else None
    return {"runs": runs if isinstance(runs, list) else []}


@app.get("/api/pipelines/{jira_id}/traceability")
def pipeline_traceability(jira_id: str):
    """Requirements -> STP scenarios -> STD scenarios -> generated test
    functions, for the traceability chain the dashboard renders.

    Works on both new-format artifacts (STD scenarios carry stp_scenario_id +
    requirement_ids; tests carry @pytest.mark.qf_test_id) and legacy ones
    (STD scenarios are matched to their STP TS-NN scenario by position, and
    tests are matched by a "[TS-...]" docstring tag). Built from whatever
    artifacts exist for the ticket — never 500s on a partial pipeline.
    """
    if not re.match(r"^[A-Z]+-\d+$", jira_id):
        raise HTTPException(400, f"Invalid Jira ID format: {jira_id}")

    req_defs: list[str] = []
    ts_map: dict[str, dict] = {}
    stp_path = _artifact_path(jira_id, "stp")
    if stp_path.exists():
        try:
            req_defs, ts_map = _parse_stp_requirements(stp_path.read_text(errors="replace"), jira_id)
        except Exception:
            logger.exception("traceability: STP parse failed for %s", jira_id)
    ts_order = sorted(ts_map.keys(), key=lambda t: int(t.split("-")[1])) if ts_map else []

    std_scenarios: list[dict] = []
    std_path = _artifact_path(jira_id, "std")
    if std_path.exists():
        try:
            std_scenarios = _parse_std_scenarios(_read_yaml(std_path))
        except Exception:
            logger.exception("traceability: STD parse failed for %s", jira_id)

    try:
        tests_by_std_id = _match_tests_to_scenarios(jira_id)
    except Exception:
        logger.exception("traceability: test scan failed for %s", jira_id)
        tests_by_std_id = {}

    grouped: dict[str, list[dict]] = {rid: [] for rid in req_defs}
    unique_scenarios: dict[str, dict] = {}  # dedup key -> scenario dict, for summary stats
    orphaned: list[dict] = []  # scenarios that resolved to no requirement at all

    for idx, sc in enumerate(std_scenarios):
        explicit_stp_id = sc["stp_scenario_id"]
        # A scenario carrying an explicit stp_scenario_id + requirement id is an
        # authored link, not a positional guess ("inferred"). Accept the singular
        # requirement_id (some STDs emit it instead of the plural list) so that
        # drift alone doesn't downgrade a real id-link.
        explicit_req_ids = sc["requirement_ids"] or (
            [sc["requirement_id"]] if sc.get("requirement_id") else []
        )
        link = "id" if (explicit_stp_id and explicit_req_ids) else "inferred"

        stp_id = explicit_stp_id
        if not stp_id and idx < len(ts_order):
            stp_id = ts_order[idx]

        req_ids = explicit_req_ids
        if not req_ids and stp_id:
            req_ids = ts_map.get(stp_id, {}).get("requirements")
        if not req_ids:
            bare = sc.get("requirement_id")
            req_ids = [bare] if bare else []

        std_test_id = sc["std_test_id"]
        scenario_out = {
            "stp_id": stp_id,
            "std_test_id": std_test_id,
            "title": sc["title"],
            "link": link,
            "tests": tests_by_std_id.get(std_test_id, []) if std_test_id else [],
            "coverage_status": sc["coverage_status"],
            "priority": sc["priority"],
            "test_type": sc["test_type"],
            "coverage_targets": sc["coverage_targets"],
        }
        unique_scenarios[std_test_id or f"__idx{idx}"] = scenario_out

        # A scenario that resolves to no requirement is orphaned: it used to be
        # dropped silently here, which made an unlinked scenario look identical
        # to one that was never written.
        if not req_ids:
            orphaned.append(scenario_out)
        for rid in req_ids:
            grouped.setdefault(rid, []).append(scenario_out)

    # No STD yet: the STP's own scenarios, so the view is not empty until the
    # STD exists. link "stp" = planned only, nothing to match a test against.
    if not std_scenarios:
        tiers = _scenario_tiers(jira_id)
        for ts in ts_order:
            entry = ts_map[ts]
            tier = tiers.get(ts, {})
            scenario_out = {
                "stp_id": ts, "std_test_id": None, "title": entry["title"], "link": "stp",
                "tests": [], "coverage_status": None, "priority": None,
                "test_type": tier.get("tier") or tier.get("test_type") or ", ".join(entry["labels"]) or None, "coverage_targets": None,
            }
            unique_scenarios[ts] = scenario_out
            if not entry["requirements"]:
                orphaned.append(scenario_out)
            for rid in entry["requirements"]:
                grouped.setdefault(rid, []).append(scenario_out)

    requirements = [{"id": rid, "scenarios": grouped[rid]} for rid in req_defs]
    requirements += [{"id": rid, "scenarios": scs} for rid, scs in grouped.items() if rid not in req_defs]

    coverage_status_counts: dict[str, int] = {}
    for s in unique_scenarios.values():
        status = s["coverage_status"]
        if status:
            coverage_status_counts[status] = coverage_status_counts.get(status, 0) + 1

    summary = {
        "requirements_total": len(requirements),
        "scenarios_total": len(unique_scenarios),
        "scenarios_with_tests": sum(1 for s in unique_scenarios.values() if s["tests"]),
        "requirements_with_tests": sum(1 for r in requirements if any(s["tests"] for s in r["scenarios"])),
        "scenarios_orphaned": len(orphaned),
        "coverage_status": coverage_status_counts,
    }

    return {"jira_id": jira_id, "requirements": requirements,
            "orphaned_scenarios": orphaned, "summary": summary}


# ---------------------------------------------------------------------------
# API: Agentic operations
# ---------------------------------------------------------------------------

# The autonomy ladder the review architecture is aimed at. Each level is a
# claim about what the agent is allowed to DO, not how good it is.
_AUTONOMY_LADDER = [
    {"id": "L0", "name": "Observe",
     "detail": "Agent runs and records. Nothing it produces reaches a human by default."},
    {"id": "L1", "name": "Suggest",
     "detail": "Agent posts findings where a human has to go looking for them."},
    {"id": "L2", "name": "Review",
     "detail": "Agent comments on PRs unprompted. Humans still approve every gate."},
    {"id": "L3", "name": "Gate",
     "detail": "Agent's verdict blocks a merge. Humans intervene by exception."},
]

_TIER_SCRIPT = ROOT / ".github" / "review" / "tier.sh"
_REVIEW_WORKFLOW = ROOT / ".github" / "workflows" / "ai-review.yml"


def _read_risk_policy() -> dict:
    """The review tiering policy, read from tier.sh rather than duplicated here.

    tier.sh is the only definition of these thresholds; restating them in Python
    would let the two drift silently. Parse failure degrades to
    available: false instead of reporting invented numbers."""
    policy: dict = {"available": False, "source": ".github/review/tier.sh"}
    try:
        text = _TIER_SCRIPT.read_text(errors="replace")
    except OSError:
        policy["unavailable_reason"] = "tier.sh not found in this checkout"
        return policy
    dirs = re.search(r"FULL_TIER_DIR_RE='\^\(([^)]+)\)/'", text)
    lines = re.search(r"^LINE_THRESHOLD=(\d+)", text, re.M)
    doc_lines = re.search(r"^DOC_SKIP_LINE_THRESHOLD=(\d+)", text, re.M)
    if not (dirs and lines and doc_lines):
        policy["unavailable_reason"] = "tier.sh thresholds could not be parsed"
        return policy
    policy.update({
        "available": True,
        "full_tier_dirs": dirs.group(1).split("|"),
        "line_threshold": int(lines.group(1)),
        "doc_skip_line_threshold": int(doc_lines.group(1)),
        "tiers": [
            {"id": "skip", "detail": "Doc-only diff under the size cap. No model call."},
            {"id": "lite", "detail": "Single-pass review."},
            {"id": "full", "detail": "Two-pass find-then-verify review."},
        ],
        # tier.sh classifies inside a CI run and prints one word. Nothing
        # persists that choice, so there is no distribution to chart yet.
        "distribution": None,
        "distribution_reason": "tier.sh classifies per CI run; no run history is persisted",
    })
    return policy


@app.get("/api/agentic")
def agentic_status():
    """What the pipeline is actually allowed to do on its own, and the evidence
    for moving that line.

    Everything here is derived from config and recorded approvals. Sections with
    no emitter report available: false and say why, rather than shipping a
    plausible-looking number — an autonomy dashboard that guesses is worse than
    one that admits the gap."""
    gates = list(_DEFAULT_GATES)

    # Autonomy level is a claim about behaviour, so derive it from behaviour:
    # the review workflow posts comments (L2) but no config here gates a merge.
    review_posts = _REVIEW_WORKFLOW.exists()
    level = "L2" if review_posts else "L1"

    human_approved = auto_approved = human_rejected = 0
    recent: list[dict] = []
    for jid in _scan_jira_ids():
        for gate, entry in (_read_approvals(jid) or {}).items():
            if not isinstance(entry, dict):
                continue
            reviewer = entry.get("reviewer") or ""
            status = entry.get("status")
            is_auto = reviewer == "dashboard (auto)"
            if status == "rejected":
                human_rejected += 1
            elif is_auto:
                auto_approved += 1
            elif status == "approved":
                human_approved += 1
            recent.append({
                "jira_id": jid, "gate": gate, "status": status,
                "reviewer": reviewer, "comment": entry.get("comment") or "",
                "timestamp": entry.get("timestamp"), "auto": is_auto,
            })
    recent.sort(key=lambda r: r["timestamp"] or "", reverse=True)

    decided = human_approved + auto_approved + human_rejected
    return {
        "autonomy": {
            "level": level,
            "ladder": _AUTONOMY_LADDER,
            "gates": gates,
            "blocking_merges": False,
            "basis": ("AI review posts on pull requests but no configured gate blocks a merge; "
                      f"{len(gates)} approval gate(s) still require a decision"),
        },
        "review_activity": {
            "human_approved": human_approved,
            "auto_approved": auto_approved,
            "human_rejected": human_rejected,
            "decided": decided,
            # The share of gate decisions a human actually made. This is the
            # honest read on how supervised the pipeline currently is.
            "human_share_pct": round(100 * (human_approved + human_rejected) / decided) if decided else None,
            "recent": recent[:20],
        },
        "risk_policy": _read_risk_policy(),
        "findings": {
            "available": False,
            "reason": ("review findings are written as prose in the review markdown, "
                       "not as structured severity counts the dashboard can aggregate"),
        },
    }


# ---------------------------------------------------------------------------
# Slack Notifications
# ---------------------------------------------------------------------------

_SLACK_WEBHOOK = os.environ.get("SLACK_WEBHOOK_URL", "")


def _slack_notify(text: str, blocks: list[dict] | None = None) -> None:
    """Post a notification to Slack via webhook. Fire-and-forget."""
    if not _SLACK_WEBHOOK:
        return
    payload: dict = {"text": text}
    if blocks:
        payload["blocks"] = blocks
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(_SLACK_WEBHOOK, data=data, method="POST", headers={
            "Content-Type": "application/json",
        })
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        logger.warning("Slack notification failed: %s", e)


def _slack_pipeline_event(jira_id: str, event: str, detail: str = "", url: str = "") -> None:
    """Send a formatted pipeline event to Slack."""
    project_id = _infer_project(jira_id)
    jira_url = f"{_jira_base_url(project_id)}/browse/{jira_id}"
    text = f"*{event}* | <{jira_url}|{jira_id}> ({project_id.upper()})"
    if detail:
        text += f"\n{detail}"
    if url:
        text += f"\n<{url}|View PR>"
    _slack_notify(text)


# ---------------------------------------------------------------------------
# Direct Coverage Ingestion — parse raw coverage files uploaded via API
# ---------------------------------------------------------------------------

COVERAGE_DIR = OUTPUTS / "coverage"


def _product_coverage_dir(project_id: str) -> Path:
    """Storage dir for a project's product-coverage data.

    Exists so project_id is sanitized in one place: the five call sites that
    built this path inline all sanitized the *component* segment next to it and
    left project_id raw.
    """
    return COVERAGE_DIR / "_product" / _safe_path_segment(project_id)


def _parse_go_coverage(content: str) -> dict:
    """Parse Go coverage.out into normalized coverage data with line-level detail.

    Format: mode: {atomic|set|count}
            file:startLine.startCol,endLine.endCol numStatements hitCount

    Each entry maps to a range of lines. We expand these into per-line hit data
    so GitHub Check annotations can point to specific uncovered lines.
    """
    files: dict[str, dict] = {}
    file_line_hits: dict[str, dict[int, int]] = {}  # file -> {line -> max_hits}

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("mode:"):
            continue
        # e.g. github.com/my-org/my-repo/pkg/handler/service.go:42.58,45.2 3 1
        colon_idx = line.rfind(":")
        if colon_idx == -1:
            continue
        filepath = line[:colon_idx]
        rest = line[colon_idx + 1:]
        parts = rest.split()
        if len(parts) < 2:
            continue
        try:
            stmts = int(parts[-2])
            hits = int(parts[-1])
        except ValueError:
            continue
        if filepath not in files:
            files[filepath] = {"statements": 0, "hits": 0, "misses": 0}
            file_line_hits[filepath] = {}
        files[filepath]["statements"] += stmts
        if hits > 0:
            files[filepath]["hits"] += stmts
        else:
            files[filepath]["misses"] += stmts

        # Extract line range: "startLine.startCol,endLine.endCol"
        range_part = parts[0] if parts else ""
        range_match = re.match(r"(\d+)\.\d+,(\d+)\.\d+", range_part)
        if range_match:
            start_line = int(range_match.group(1))
            end_line = int(range_match.group(2))
            for ln in range(start_line, end_line + 1):
                # Keep the max hit count if multiple ranges overlap a line
                file_line_hits[filepath][ln] = max(file_line_hits[filepath].get(ln, 0), hits)

    # Build normalized result
    file_reports = []
    total_stmts = 0
    total_hits = 0
    total_misses = 0
    for fpath, data in sorted(files.items()):
        pct = (data["hits"] / data["statements"] * 100) if data["statements"] > 0 else 0
        # Build line_details from expanded line ranges
        line_details = []
        for ln in sorted(file_line_hits.get(fpath, {}).keys()):
            line_details.append({"line": ln, "hits": file_line_hits[fpath][ln]})
        file_reports.append({
            "name": fpath,
            "coverage": round(pct, 2),
            "lines": data["statements"],
            "hits": data["hits"],
            "misses": data["misses"],
            "line_details": line_details,
        })
        total_stmts += data["statements"]
        total_hits += data["hits"]
        total_misses += data["misses"]

    overall = (total_hits / total_stmts * 100) if total_stmts > 0 else 0
    return {
        "totals": {
            "coverage": round(overall, 2),
            "files": len(files),
            "lines": total_stmts,
            "hits": total_hits,
            "misses": total_misses,
        },
        "files": file_reports,
    }


def _parse_lcov(content: str) -> dict:
    """Parse LCOV format into normalized coverage data with line-level detail.

    LCOV records:
      SF:<filepath>
      DA:<linenum>,<hitcount>
      LF:<lines_found>
      LH:<lines_hit>
      end_of_record
    """
    files: dict[str, dict] = {}
    file_line_details: dict[str, list] = {}
    current_file = None
    cur_hits = 0
    cur_lines = 0
    cur_line_details: list[dict] = []

    for line in content.splitlines():
        line = line.strip()
        if line.startswith("SF:"):
            current_file = line[3:]
            cur_hits = 0
            cur_lines = 0
            cur_line_details = []
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                cur_lines += 1
                try:
                    ln = int(parts[0])
                    h = int(parts[1])
                    cur_line_details.append({"line": ln, "hits": h})
                    if h > 0:
                        cur_hits += 1
                except ValueError:
                    pass
        elif line.startswith("LF:"):
            try:
                cur_lines = int(line[3:])
            except ValueError:
                pass
        elif line.startswith("LH:"):
            try:
                cur_hits = int(line[3:])
            except ValueError:
                pass
        elif line == "end_of_record" and current_file:
            files[current_file] = {
                "lines": cur_lines,
                "hits": cur_hits,
                "misses": cur_lines - cur_hits,
            }
            file_line_details[current_file] = cur_line_details
            current_file = None

    file_reports = []
    total_lines = 0
    total_hits = 0
    total_misses = 0
    for fpath, data in sorted(files.items()):
        pct = (data["hits"] / data["lines"] * 100) if data["lines"] > 0 else 0
        file_reports.append({
            "name": fpath,
            "coverage": round(pct, 2),
            "lines": data["lines"],
            "hits": data["hits"],
            "misses": data["misses"],
            "line_details": file_line_details.get(fpath, []),
        })
        total_lines += data["lines"]
        total_hits += data["hits"]
        total_misses += data["misses"]

    overall = (total_hits / total_lines * 100) if total_lines > 0 else 0
    return {
        "totals": {
            "coverage": round(overall, 2),
            "files": len(files),
            "lines": total_lines,
            "hits": total_hits,
            "misses": total_misses,
        },
        "files": file_reports,
    }


def _parse_cobertura_xml(content: str) -> dict:
    """Parse Cobertura XML into normalized coverage data with line-level detail.

    Works with Python pytest-cov, Java JaCoCo, and other Cobertura-format outputs.
    """
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return {"totals": {"coverage": 0, "files": 0, "lines": 0, "hits": 0, "misses": 0}, "files": []}

    file_reports = []
    total_lines = 0
    total_hits = 0

    for pkg in root.iter("package"):
        for cls in pkg.iter("class"):
            fname = cls.get("filename", "")
            lines_el = cls.findall(".//line")
            flines = len(lines_el)
            fhits = sum(1 for el in lines_el if int(el.get("hits", "0")) > 0)
            pct = (fhits / flines * 100) if flines > 0 else 0
            line_details = []
            for el in lines_el:
                try:
                    line_details.append({
                        "line": int(el.get("number", "0")),
                        "hits": int(el.get("hits", "0")),
                    })
                except ValueError:
                    pass
            file_reports.append({
                "name": fname,
                "coverage": round(pct, 2),
                "lines": flines,
                "hits": fhits,
                "misses": flines - fhits,
                "line_details": line_details,
            })
            total_lines += flines
            total_hits += fhits

    overall = (total_hits / total_lines * 100) if total_lines > 0 else 0
    total_misses = total_lines - total_hits
    return {
        "totals": {
            "coverage": round(overall, 2),
            "files": len(file_reports),
            "lines": total_lines,
            "hits": total_hits,
            "misses": total_misses,
        },
        "files": file_reports,
    }


def _detect_and_parse_coverage(content: str) -> dict:
    """Auto-detect coverage format and parse it."""
    stripped = content.strip()
    if stripped.startswith("mode:"):
        return _parse_go_coverage(content)
    if stripped.startswith("<?xml") or stripped.startswith("<coverage"):
        return _parse_cobertura_xml(content)
    if "SF:" in content and "end_of_record" in content:
        return _parse_lcov(content)
    raise ValueError("Unrecognized coverage format. Supported: Go coverage.out, LCOV, Cobertura XML")


def _coverage_repo_dir(org: str, repo: str) -> Path:
    """Return the storage directory for a repo's coverage data."""
    # Sanitize org/repo to prevent path traversal. The previous inline
    # re.sub let a bare '..' segment through unchanged.
    return COVERAGE_DIR / _safe_path_segment(org) / _safe_path_segment(repo)


def _store_coverage(org: str, repo: str, commit: str, branch: str, data: dict) -> Path:
    """Store parsed coverage data as YAML."""
    repo_dir = _coverage_repo_dir(org, repo)
    repo_dir.mkdir(parents=True, exist_ok=True)

    record = {
        "org": org,
        "repo": repo,
        "commit": commit,
        "branch": branch,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "totals": data["totals"],
        "files": data["files"],
    }

    # Store by commit
    commit_file = repo_dir / f"{commit}.yaml"
    commit_file.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False))

    # Update latest pointer
    latest_file = repo_dir / "latest.yaml"
    latest_file.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False))

    # Append to history (keep last 50 commits). Locked read-modify-write: this
    # runs from the upload route AND from the _collection_worker thread, and a
    # plain load/insert/write dropped whichever entry lost the race.
    entry = {  # summary only (no per-file data) to keep history lean
        "commit": commit,
        "branch": branch,
        "timestamp": record["timestamp"],
        "totals": data["totals"],
    }

    def _append(history):
        history = history if isinstance(history, list) else []
        # REL-F07: dedupe on (commit, branch) before the 50-entry cap. A retried
        # job, or a CI matrix uploading one shard per package, used to write N
        # entries for a single commit and evict the whole real trend.
        history = [h for h in history
                   if not (isinstance(h, dict)
                           and h.get("commit") == commit and h.get("branch") == branch)]
        history.insert(0, entry)
        return history[:50]

    _atomic_yaml_update(repo_dir / "history.yaml", _append)

    return commit_file


def _load_latest_coverage(org: str, repo: str) -> dict | None:
    """Load the latest coverage data for a repo."""
    latest = _coverage_repo_dir(org, repo) / "latest.yaml"
    if not latest.exists():
        return None
    try:
        return yaml.safe_load(latest.read_text())
    except Exception:
        return None


def _load_coverage_history(org: str, repo: str) -> list[dict]:
    """Load coverage history for a repo."""
    hist = _coverage_repo_dir(org, repo) / "history.yaml"
    if not hist.exists():
        return []
    try:
        return yaml.safe_load(hist.read_text()) or []
    except Exception:
        return []


_CODECOV_API_TOKEN = os.environ.get("CODECOV_API_TOKEN", "")
_codecov_cache: dict[str, tuple[float, dict | None]] = {}
_CODECOV_CACHE_TTL = 300  # seconds — coverage on Codecov changes at most per-CI-run


def _normalize_codecov(data: dict) -> dict | None:
    """Map a Codecov API v2 repo payload to our normalized coverage summary."""
    totals = data.get("totals") or {}
    cov = totals.get("coverage")
    if cov is None:
        return None
    return {
        "totals": {
            "coverage": round(float(cov), 2),
            "files": int(totals.get("files") or 0),
            "lines": int(totals.get("lines") or 0),
            "hits": int(totals.get("hits") or 0),
            "misses": int(totals.get("misses") or 0),
        },
        "commit": None,          # repo-detail endpoint doesn't carry a SHA
        "branch": data.get("branch"),
        "timestamp": data.get("updatestamp"),
        "_source": "codecov",
    }


def _fetch_codecov_coverage(service: str, org: str, repo: str) -> dict | None:
    """Fetch latest coverage from Codecov for repos onboarded there (cached, best-effort).

    Public repos work token-free (rate-limited); private repos need CODECOV_API_TOKEN.
    Returns None when the repo isn't on Codecov or the API is unreachable.
    """
    key = f"{service}/{org}/{repo}"
    cached = _codecov_cache.get(key)
    if cached and (time.time() - cached[0]) < _CODECOV_CACHE_TTL:
        return cached[1]

    import urllib.request
    svc = {"github": "github", "gitlab": "gitlab", "bitbucket": "bitbucket"}.get(service, "github")
    url = f"https://api.codecov.io/api/v2/{svc}/{org}/repos/{repo}/"
    headers = {"Accept": "application/json"}
    if _CODECOV_API_TOKEN:
        headers["Authorization"] = f"Bearer {_CODECOV_API_TOKEN}"
    result: dict | None = None
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            result = _normalize_codecov(json.loads(resp.read().decode()))
    except Exception as e:
        logger.info("Codecov fetch failed for %s: %s", key, e)
    _codecov_cache[key] = (time.time(), result)
    return result


# SonarCloud is where teams onboarded to CoverPort land their processed
# coverage: the coverport coverage-processor pipeline uploads via sonar-scanner
# (coverage-processor/tekton/tasks/coverage-task.yaml). We read it back with the
# same shape as the Codecov fallback so onboarded teams need no extra step.
_SONAR_HOST = os.environ.get("SONAR_HOST_URL", "https://sonarcloud.io").rstrip("/")
_SONAR_TOKEN = os.environ.get("SONAR_TOKEN", "") or os.environ.get("SONARCLOUD_TOKEN", "")
_sonar_cache: dict[str, tuple[float, dict | None]] = {}
_SONAR_CACHE_TTL = 300  # seconds — matches _CODECOV_CACHE_TTL rationale


def _resolve_sonar_project_key(org: str, repo: str) -> str:
    """Sonar projectKey for a repo: per-repo override in coverage.yaml, else org_repo.

    Teams set sonar.projectKey in their sonar-project.properties (see the
    coverport coverage-task); the conventional value is "{org}_{repo}". Allow
    a `sonar_project_key` override in the coverage repos config for the rest.
    """
    for r in _get_coverage_repos_config():
        if r.get("org") == org and r.get("repo") == repo and r.get("sonar_project_key"):
            return str(r["sonar_project_key"])
    return f"{org}_{repo}"


def _normalize_sonar(data: dict) -> dict | None:
    """Map a SonarCloud/SonarQube measures/component payload to our summary."""
    measures = {m["metric"]: m.get("value") for m in data.get("component", {}).get("measures", [])}
    cov = measures.get("coverage")
    if cov is None:
        return None
    to_cover = int(float(measures.get("lines_to_cover") or 0))
    uncovered = int(float(measures.get("uncovered_lines") or 0))
    return {
        "totals": {
            "coverage": round(float(cov), 2),
            "files": 0,  # not in the component summary; tree endpoint would need component_tree
            "lines": to_cover,
            "hits": max(to_cover - uncovered, 0),
            "misses": uncovered,
        },
        "commit": None,
        "branch": None,
        "timestamp": None,
        "_source": "sonarcloud",
    }


def _fetch_sonarcloud_coverage(service: str, org: str, repo: str) -> dict | None:
    """Fetch latest coverage from SonarCloud for CoverPort-onboarded repos (cached, best-effort).

    Public projects work token-free; private ones need SONAR_TOKEN. Returns None
    when the project isn't on Sonar or the API is unreachable.
    """
    project_key = _resolve_sonar_project_key(org, repo)
    cached = _sonar_cache.get(project_key)
    if cached and (time.time() - cached[0]) < _SONAR_CACHE_TTL:
        return cached[1]

    import urllib.request
    import urllib.parse
    metrics = "coverage,lines_to_cover,uncovered_lines,ncloc"
    url = (f"{_SONAR_HOST}/api/measures/component"
           f"?component={urllib.parse.quote(project_key)}&metricKeys={metrics}")
    headers = {"Accept": "application/json"}
    if _SONAR_TOKEN:
        headers["Authorization"] = f"Bearer {_SONAR_TOKEN}"
    result: dict | None = None
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            result = _normalize_sonar(json.loads(resp.read().decode()))
    except Exception as e:
        logger.info("SonarCloud fetch failed for %s: %s", project_key, e)
    _sonar_cache[project_key] = (time.time(), result)
    return result


def _build_coverage_tree(files: list[dict]) -> list[dict]:
    """Build a hierarchical tree from flat file coverage data."""
    tree: dict = {}
    for f in files:
        parts = f["name"].split("/")
        node = tree
        for i, part in enumerate(parts):
            if part not in node:
                node[part] = {"_children": {}, "_data": None}
            if i == len(parts) - 1:
                node[part]["_data"] = f
            node = node[part]["_children"]

    def _to_list(node: dict) -> list[dict]:
        result = []
        for name, val in sorted(node.items()):
            children = _to_list(val["_children"])
            if val["_data"]:
                # Leaf file
                entry = {
                    "name": name,
                    "coverage": val["_data"]["coverage"],
                    "lines": val["_data"]["lines"],
                    "hits": val["_data"]["hits"],
                    "misses": val["_data"]["misses"],
                    "type": "file",
                }
            else:
                # Directory — aggregate children
                total_lines = sum(c.get("lines", 0) for c in children)
                total_hits = sum(c.get("hits", 0) for c in children)
                pct = (total_hits / total_lines * 100) if total_lines > 0 else 0
                entry = {
                    "name": name,
                    "coverage": round(pct, 2),
                    "lines": total_lines,
                    "hits": total_hits,
                    "misses": total_lines - total_hits,
                    "type": "directory",
                    "children": children,
                }
            result.append(entry)
        return result

    return _to_list(tree)




@app.post("/api/coverage/upload")
async def upload_coverage(request: Request, x_api_key: str = Header(default="")):
    """Coverage upload, wrapped so every failure path — auth, validation, parse
    and store — bumps qf_coverage_upload_failures_total (OBS-01-F3). ponytail:
    one wrapper beats a counter bump at each of the ~10 raise sites."""
    project = "{}/{}".format(request.query_params.get("org", "").strip() or "?",
                             request.query_params.get("repo", "").strip() or "?")
    try:
        return await _upload_coverage(request, x_api_key)
    except Exception:
        _coverage_upload_failures[project] += 1
        raise


async def _upload_coverage(request: Request, x_api_key: str):
    """Upload raw coverage data (Go coverage.out, LCOV, or Cobertura XML).

    Query params:
        org: GitHub/GitLab org (required)
        repo: Repository name (required)
        commit: Git commit SHA (required)
        branch: Git branch (default: main)
    """
    await _check_identity(request, x_api_key)
    _check_rate_limit(request)

    org = request.query_params.get("org", "").strip()
    repo_name = request.query_params.get("repo", "").strip()
    commit = request.query_params.get("commit", "").strip()
    branch = request.query_params.get("branch", "main").strip()

    if not org or not repo_name or not commit:
        raise HTTPException(400, "Required query params: org, repo, commit")
    if not re.match(r"^[a-fA-F0-9]{7,40}$", commit):
        raise HTTPException(400, f"Invalid commit SHA: {commit}")
    # Sanitize inputs
    if not re.match(r"^[a-zA-Z0-9_.-]+$", org):
        raise HTTPException(400, f"Invalid org name: {org}")
    if not re.match(r"^[a-zA-Z0-9_.-]+$", repo_name):
        raise HTTPException(400, f"Invalid repo name: {repo_name}")

    # Read body — enforce 10 MB limit for coverage files
    _reject_oversize_body(request, _MAX_COVERAGE_BYTES)

    body = await request.body()
    if not body:
        raise HTTPException(400, "Empty request body")
    if len(body) > 10 * 1024 * 1024:
        raise HTTPException(413, "Coverage file too large. Maximum 10 MB.")

    content = body.decode("utf-8", errors="replace")

    try:
        parsed = _detect_and_parse_coverage(content)
    except ValueError as e:
        raise HTTPException(400, str(e))

    stored = _store_coverage(org, repo_name, commit, branch, parsed)
    logger.info("Coverage uploaded: %s/%s@%s — %.1f%% (%d files)",
                org, repo_name, commit[:7], parsed["totals"]["coverage"], parsed["totals"]["files"])

    return {
        "status": "ok",
        "org": org,
        "repo": repo_name,
        "commit": commit,
        "branch": branch,
        "totals": parsed["totals"],
        "source": "direct",
        "stored_at": str(stored),
    }



# ---------------------------------------------------------------------------
# One-Click Coverage Collection — run tests, parse results, store
# ---------------------------------------------------------------------------

_collection_tasks: dict[str, dict] = {}


# ponytail: one file holding the whole dict, not a task-store framework. These
# tasks were purely process-local, so a restart mid-collection left the UI
# polling a task id that 404s forever. Persisting + reconciling them gives them
# exactly the durability _lifespan already gives a stuck pipeline phase.
def _collection_tasks_file() -> Path:
    # Read OUTPUTS at call time — tests (and QF_OUTPUTS_DIR) rebind it.
    return OUTPUTS / ".collection_tasks.yaml"


def _persist_collection_tasks() -> None:
    """Snapshot _collection_tasks to disk. Best effort: never fail a request."""
    try:
        # invalidate_cache=False: this file is in no state cache, and dropping
        # them on every collection write would rescan every pipeline for nothing.
        _write_yaml(_collection_tasks_file(), dict(_collection_tasks), invalidate_cache=False)
    except Exception as e:
        logger.warning("Could not persist coverage collection tasks: %s", e)


def _reconcile_collection_tasks() -> int:
    """Reload persisted tasks, failing any the previous process died holding.

    Returns the number reconciled. Same rule as _fail_stuck_phases: a task can
    only be pending/running while a thread of *this* process owns it, so
    anything non-terminal on disk at boot belongs to a thread that died.
    """
    stale = 0
    for task_id, task in _read_yaml(_collection_tasks_file()).items():
        if not isinstance(task, dict):
            continue
        if task.get("status") in ("pending", "running"):
            task["status"] = "failed"
            task["message"] = "Interrupted by dashboard restart"
            stale += 1
        _collection_tasks[task_id] = task
    if stale:
        _persist_collection_tasks()
    return stale


def _find_repo_config(org: str, repo: str) -> dict | None:
    """Find coverage config entry for a given org/repo."""
    for r in _get_coverage_repos_config():
        if r.get("org") == org and r.get("repo") == repo:
            return r
    return None


# ---------------------------------------------------------------------------
# K8s Job-based Coverage — for e2e repos that need cluster access
# ---------------------------------------------------------------------------

_K8S_API = "https://kubernetes.default.svc"
_K8S_CA = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
_K8S_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_K8S_NS_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


def _k8s_namespace() -> str:
    return _K8S_NS_PATH.read_text().strip() if _K8S_NS_PATH.exists() else "qualityflow"


def _k8s_token() -> str:
    return _K8S_TOKEN_PATH.read_text().strip() if _K8S_TOKEN_PATH.exists() else ""


def _k8s_request(method: str, path: str, body: dict | None = None,
                 timeout: int = 30) -> tuple[int, dict | str]:
    """HTTP request to the in-cluster K8s API."""
    import urllib.request
    import urllib.error
    import ssl

    url = f"{_K8S_API}{path}"
    ctx = ssl.create_default_context(cafile=str(_K8S_CA)) if _K8S_CA.exists() else ssl._create_unverified_context()
    data = json.dumps(body).encode() if body else None
    headers = {
        "Authorization": f"Bearer {_k8s_token()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        raw = resp.read().decode()
        try:
            return resp.status, json.loads(raw)
        except Exception:
            return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except (urllib.error.URLError, OSError) as e:
        # DNS/TLS/connect/timeout — same (status, body) shape as the HTTP error
        # path so callers keep pattern-matching on status instead of catching.
        return 0, str(e)


def _k8s_get_pod_logs(pod_name: str, tail: int | None = None) -> str:
    """Read pod logs via K8s API (returns plain text, not JSON)."""
    import urllib.request
    import ssl

    ns = _k8s_namespace()
    path = f"/api/v1/namespaces/{ns}/pods/{pod_name}/log"
    if tail:
        path += f"?tailLines={tail}"
    url = f"{_K8S_API}{path}"
    ctx = ssl.create_default_context(cafile=str(_K8S_CA)) if _K8S_CA.exists() else ssl._create_unverified_context()
    headers = {"Authorization": f"Bearer {_k8s_token()}"}
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=60, context=ctx)
        return resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        return f"[log read error: {e}]"


# The Python script that runs INSIDE the K8s Job pod.
# It clones the repo, installs deps, runs pytest --cov, and outputs
# Cobertura XML between markers so the dashboard can extract it.
_E2E_COVERAGE_SCRIPT = r'''
import subprocess, sys, os, json
from pathlib import Path

ORG = os.environ["COV_ORG"]
REPO = os.environ["COV_REPO"]
TEST_PATHS = [p for p in os.environ.get("COV_TEST_PATHS", ".").split(",") if p]
TIMEOUT = int(os.environ.get("COV_TIMEOUT", "7200"))

print(f"=== QualityFlow E2E Coverage Job ===")
print(f"Repo: {ORG}/{REPO}")
print(f"Test paths: {TEST_PATHS}")

# Clone
print(">>> Cloning repository...")
subprocess.run(["git", "clone", "--depth=1",
                f"https://github.com/{ORG}/{REPO}.git", "/tmp/repo"], check=True)
os.chdir("/tmp/repo")
sha = subprocess.run(["git", "rev-parse", "HEAD"],
                     capture_output=True, text=True).stdout.strip()
print(f">>>SHA:{sha}")

# Install test tools
print(">>> Installing test tools...")
subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir",
                "pytest", "pytest-cov", "coverage"], capture_output=True)

# Install repo dependencies
print(">>> Installing dependencies...")

def pip_install(*args):
    return subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", *args],
        capture_output=True, text=True, timeout=300
    ).returncode == 0

# Strategy 1: requirements files
for rf in ["requirements.txt", "test-requirements.txt",
           "requirements/base.txt", "requirements/test.txt"]:
    if Path(rf).exists():
        print(f"  Installing from {rf}...")
        pip_install("-r", rf)

# Strategy 2: editable install
for sf in ["pyproject.toml", "setup.py"]:
    if Path(sf).exists():
        print(f"  Trying editable install from {sf}...")
        if pip_install("-e", "."):
            print("  Editable install OK")
            break
        # Strategy 3: parse pyproject.toml
        if sf == "pyproject.toml":
            print("  Editable install failed, parsing pyproject.toml...")
            try:
                import tomllib
                with open("pyproject.toml", "rb") as f:
                    data = tomllib.load(f)
                deps = list(data.get("project", {}).get("dependencies", []))
                for g in ["test", "tests", "dev", "utilities-test"]:
                    deps.extend(data.get("project", {}).get("optional-dependencies", {}).get(g, []))
                dep_groups = data.get("dependency-groups", {})
                for g in ["test", "tests", "dev"]:
                    deps.extend(dep_groups.get(g, []))
                ok = 0
                for d in deps:
                    if isinstance(d, str) and not d.startswith("{"):
                        if pip_install(d):
                            ok += 1
                print(f"  Installed {ok}/{len(deps)} deps")
            except Exception as e:
                print(f"  Parse error: {e}")
        break

# Generate kubeconfig from SA token (so kubernetes Python client works)
sa_dir = Path("/var/run/secrets/kubernetes.io/serviceaccount")
if sa_dir.exists():
    kube_dir = Path(os.environ.get("HOME", "/tmp")) / ".kube"
    kube_dir.mkdir(parents=True, exist_ok=True)
    ns = (sa_dir / "namespace").read_text().strip()
    kube_cfg = f"""apiVersion: v1
kind: Config
clusters:
- cluster:
    certificate-authority: {sa_dir}/ca.crt
    server: https://kubernetes.default.svc
  name: in-cluster
contexts:
- context:
    cluster: in-cluster
    namespace: {ns}
    user: sa
  name: default
current-context: default
users:
- name: sa
  user:
    tokenFile: {sa_dir}/token
"""
    (kube_dir / "config").write_text(kube_cfg)
    print(f">>> Generated kubeconfig for namespace '{ns}'")

# Run pre-test commands (patches, config, etc.)
PRE_CMDS = os.environ.get("COV_PRE_TEST_COMMANDS", "")
if PRE_CMDS:
    for cmd_line in PRE_CMDS.split(";;"):
        cmd_line = cmd_line.strip()
        if cmd_line:
            print(f">>> Pre-test: {cmd_line}")
            subprocess.run(cmd_line, shell=True)

# Run tests with coverage
EXTRA_ARGS = [a for a in os.environ.get("COV_PYTEST_ARGS", "").split(";;") if a.strip()]
print(">>> Running tests with coverage...")
base_args = ["--cov=.", "--cov-report=xml:/tmp/coverage.xml",
             "--override-ini=addopts=", "--tb=short"]
# Only fail-fast if no extra args override behavior
if not EXTRA_ARGS:
    base_args.append("-x")
cmd = [sys.executable, "-m", "pytest"] + TEST_PATHS + base_args + EXTRA_ARGS
try:
    r = subprocess.run(cmd, timeout=TIMEOUT)
    print(f">>> pytest exit code: {r.returncode}")
except subprocess.TimeoutExpired:
    print(f">>> pytest timed out after {TIMEOUT}s")
except Exception as e:
    print(f">>> pytest error: {e}")

# Output coverage with markers
if Path("/tmp/coverage.xml").exists():
    print("===COVERAGE_XML_START===")
    print(Path("/tmp/coverage.xml").read_text())
    print("===COVERAGE_XML_END===")
else:
    print("===NO_COVERAGE_DATA===")

print(">>> Finished")
'''


def _create_coverage_job(org: str, repo: str, config: dict) -> str:
    """Create a K8s Job for e2e coverage collection. Returns job name."""
    ns = _k8s_namespace()
    ts = int(time.time())
    safe_repo = re.sub(r"[^a-z0-9-]", "-", repo.lower())[:30]
    job_name = f"cov-{safe_repo}-{ts}"

    test_paths = ",".join(config.get("test_paths", ["."]))
    timeout_val = str(config.get("timeout", 7200))
    image = config.get("image", f"{ns}/qualityflow-dashboard:latest")

    job_body = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": ns,
            "labels": {"app": "qualityflow-coverage", "repo": safe_repo},
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": int(timeout_val) + 600,
            "ttlSecondsAfterFinished": 3600,
            "template": {
                "metadata": {"labels": {"app": "qualityflow-coverage", "job-name": job_name}},
                "spec": {
                    "serviceAccountName": "external-user",
                    "restartPolicy": "Never",
                    "containers": [{
                        "name": "runner",
                        "image": image,
                        "command": ["python3", "-c", _E2E_COVERAGE_SCRIPT],
                        "env": [
                            {"name": "COV_ORG", "value": org},
                            {"name": "COV_REPO", "value": repo},
                            {"name": "COV_TEST_PATHS", "value": test_paths},
                            {"name": "COV_TIMEOUT", "value": timeout_val},
                            {"name": "COV_PRE_TEST_COMMANDS",
                             "value": ";;".join(config.get("pre_test_commands", []))},
                            {"name": "COV_PYTEST_ARGS",
                             "value": ";;".join(config.get("pytest_args", []))},
                            {"name": "HOME", "value": "/tmp"},
                        ] + [{"name": k, "value": v}
                             for k, v in config.get("test_env", {}).items()],
                        "resources": {
                            "requests": {"memory": "2Gi", "cpu": "1"},
                            "limits": {"memory": "8Gi", "cpu": "4"},
                        },
                    }],
                },
            },
        },
    }

    status, resp = _k8s_request("POST", f"/apis/batch/v1/namespaces/{ns}/jobs", job_body)
    if status not in (200, 201):
        detail = resp["message"] if isinstance(resp, dict) and "message" in resp else str(resp)
        raise RuntimeError(f"K8s API {status}: {detail}")
    logger.info("Created coverage Job %s for %s/%s", job_name, org, repo)
    return job_name


def _get_job_status(job_name: str) -> dict:
    """Get Job completion status."""
    ns = _k8s_namespace()
    status, resp = _k8s_request("GET", f"/apis/batch/v1/namespaces/{ns}/jobs/{job_name}")
    if status != 200 or not isinstance(resp, dict):
        return {"error": True, "message": str(resp)}
    js = resp.get("status", {})
    return {
        "active": bool(js.get("active", 0)),
        "succeeded": bool(js.get("succeeded", 0)),
        "failed": bool(js.get("failed", 0)),
    }


def _get_job_pod_name(job_name: str) -> str | None:
    """Find the pod created by a Job."""
    ns = _k8s_namespace()
    status, resp = _k8s_request(
        "GET", f"/api/v1/namespaces/{ns}/pods?labelSelector=job-name={job_name}")
    if status != 200 or not isinstance(resp, dict):
        return None
    items = resp.get("items", [])
    return items[0]["metadata"]["name"] if items else None


def _delete_job(job_name: str):
    """Delete a completed Job and its pods."""
    ns = _k8s_namespace()
    _k8s_request("DELETE", f"/apis/batch/v1/namespaces/{ns}/jobs/{job_name}",
                 {"propagationPolicy": "Background"})
    logger.info("Deleted coverage Job %s", job_name)


def _collect_e2e_coverage(task_id: str, org: str, repo: str, config: dict):
    """Collect coverage for e2e repos by spawning a K8s Job on the cluster."""
    task = _collection_tasks[task_id]

    # --- Create Job ---
    task["step"] = "creating_job"
    task["message"] = "Creating test runner Job on cluster..."
    try:
        job_name = _create_coverage_job(org, repo, config)
    except Exception as e:
        task["status"] = "failed"
        task["message"] = f"Failed to create Job: {e}"
        return
    task["job_name"] = job_name
    task["message"] = f"Job '{job_name}' created, waiting for pod..."

    # --- Poll Job until completion ---
    task["step"] = "running_job"
    max_wait = config.get("timeout", 7200) + 900
    start = time.time()
    pod_name = None

    while time.time() - start < max_wait:
        js = _get_job_status(job_name)

        if js.get("error"):
            task["status"] = "failed"
            task["message"] = f"Job status error: {js.get('message', 'unknown')}"
            return

        if js["succeeded"]:
            task["message"] = "Tests completed, reading results..."
            break

        if js["failed"]:
            if not pod_name:
                pod_name = _get_job_pod_name(job_name)
            if pod_name:
                logs = _k8s_get_pod_logs(pod_name, tail=30)
                task["message"] = f"Tests failed:\n{logs[-500:]}"
            else:
                task["message"] = "Job failed (no logs available)"
            task["status"] = "failed"
            _delete_job(job_name)
            return

        # Still running — show progress from pod logs
        if not pod_name:
            pod_name = _get_job_pod_name(job_name)
        if pod_name:
            logs = _k8s_get_pod_logs(pod_name, tail=3)
            last_lines = [ln for ln in logs.strip().splitlines() if ln.strip()]
            if last_lines:
                task["message"] = last_lines[-1][:120]
        else:
            task["message"] = "Waiting for pod to start..."

        time.sleep(15)
    else:
        task["status"] = "failed"
        task["message"] = f"Job timed out after {max_wait}s"
        _delete_job(job_name)
        return

    # --- Extract coverage from pod logs ---
    task["step"] = "parsing"
    task["message"] = "Parsing coverage results..."
    if not pod_name:
        pod_name = _get_job_pod_name(job_name)
    if not pod_name:
        task["status"] = "failed"
        task["message"] = "Job completed but pod not found"
        _delete_job(job_name)
        return

    logs = _k8s_get_pod_logs(pod_name)

    # Extract commit SHA
    sha_match = re.search(r">>>SHA:([a-f0-9]+)", logs)
    sha = sha_match.group(1) if sha_match else "unknown"
    task["commit"] = sha[:12]

    # Extract Cobertura XML between markers
    marker_start = "===COVERAGE_XML_START==="
    marker_end = "===COVERAGE_XML_END==="

    if marker_start in logs and marker_end in logs:
        xml_content = logs.split(marker_start, 1)[1].split(marker_end, 1)[0].strip()
        try:
            parsed = _detect_and_parse_coverage(xml_content)
            _store_coverage(org, repo, sha, "main", parsed)
            task["status"] = "completed"
            pct = parsed["totals"]["coverage"]
            nf = parsed["totals"]["files"]
            task["message"] = f"Coverage collected — {pct:.1f}% across {nf} files"
            task["totals"] = parsed["totals"]
        except Exception as e:
            task["status"] = "failed"
            task["message"] = f"Failed to parse coverage XML: {e}"
    elif "===NO_COVERAGE_DATA===" in logs:
        # Tests ran but produced no coverage — show last log lines as context
        tail = [ln for ln in logs.splitlines() if ln.strip() and "===" not in ln][-10:]
        task["status"] = "failed"
        task["message"] = "Tests ran but no coverage data generated.\n" + "\n".join(tail)
    else:
        task["status"] = "failed"
        task["message"] = "Job completed but no coverage markers found in output"

    _delete_job(job_name)


def _collection_worker(task_id: str, org: str, repo: str, repo_config: dict):
    """Background worker: run tests with coverage profiling, parse, store."""
    task = _collection_tasks[task_id]
    repo_path = repo_config.get("local_path", "")
    language = repo_config.get("language", "go")

    try:
        task["status"] = "running"

        # --- E2e Python repos: delegate to K8s Job (needs cluster access) ---
        is_e2e = "e2e-tests" in repo_config.get("flags", [])
        on_cluster = _K8S_TOKEN_PATH.exists()
        if language == "python" and is_e2e and on_cluster:
            _collect_e2e_coverage(task_id, org, repo, repo_config)
            return

        # --- Resolve repo path ---
        task["step"] = "resolving"
        task["message"] = "Locating repository..."

        if repo_path and Path(repo_path).is_dir():
            work_dir = Path(repo_path)
            cloned = False
        else:
            # Shallow clone for public repos
            task["message"] = f"Cloning {org}/{repo} (shallow)..."
            clone_dir = Path(tempfile.mkdtemp(prefix="qf-cov-"))
            try:
                subprocess.run(
                    ["git", "clone", "--depth=1", f"https://github.com/{org}/{repo}.git", str(clone_dir)],
                    check=True, capture_output=True, timeout=300,
                )
            except subprocess.TimeoutExpired:
                task["status"] = "failed"
                task["message"] = "Clone timed out (5min limit)"
                shutil.rmtree(clone_dir, ignore_errors=True)
                return
            except Exception as exc:
                task["status"] = "failed"
                task["message"] = f"Clone failed: {exc}"
                shutil.rmtree(clone_dir, ignore_errors=True)
                return
            work_dir = clone_dir
            cloned = True

        # --- Get commit SHA ---
        try:
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=str(work_dir),
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
        except Exception:
            sha = "unknown"
        task["commit"] = sha[:12]

        # --- Auto-detect language if not configured ---
        if not language or language == "unknown":
            if (work_dir / "go.mod").exists():
                language = "go"
            elif (work_dir / "pyproject.toml").exists() or (work_dir / "setup.py").exists():
                language = "python"
            else:
                # Check file extensions
                go_files = list(work_dir.glob("**/*_test.go"))
                py_files = list(work_dir.glob("**/test_*.py"))
                language = "go" if len(go_files) > len(py_files) else "python"

        # --- Run tests ---
        if language == "go":
            _collect_go_coverage(task_id, work_dir, org, repo, sha, repo_config)
        elif language == "python":
            _collect_python_coverage(task_id, work_dir, org, repo, sha, repo_config)
        else:
            task["status"] = "failed"
            task["message"] = f"Unsupported language: {language}"
            return

        # --- Cleanup clone if needed ---
        if cloned:
            shutil.rmtree(work_dir, ignore_errors=True)

    except Exception as exc:
        task["status"] = "failed"
        task["message"] = f"Unexpected error: {exc}"


def _collect_go_coverage(task_id: str, work_dir: Path, org: str, repo: str, sha: str, config: dict):
    """Run Go tests with coverage profiling, merge profiles, store."""
    task = _collection_tasks[task_id]

    # Check Go is available
    go_check = subprocess.run(["go", "version"], capture_output=True, text=True, timeout=5)
    if go_check.returncode != 0:
        task["status"] = "failed"
        task["message"] = "Go is not installed"
        return

    # Low-memory Go environment: aggressive GC, single-threaded compilation
    go_env = {**os.environ, "GOGC": "50", "GOFLAGS": "-p=1"}

    # Download dependencies if go.mod exists (needed for cloned repos)
    if (work_dir / "go.mod").exists():
        task["step"] = "dependencies"
        task["message"] = "Downloading Go dependencies..."
        mod_result = subprocess.run(
            ["go", "mod", "download"], cwd=str(work_dir),
            capture_output=True, text=True, timeout=600, env=go_env,
        )
        if mod_result.returncode != 0:
            logger.warning("go mod download warnings: %s", mod_result.stderr[:500])

    # Determine packages to test
    test_packages = config.get("test_packages")
    if not test_packages:
        # Auto-discover packages with test files
        task["step"] = "discovering"
        task["message"] = "Discovering testable packages..."
        try:
            disc = subprocess.run(
                ["go", "list", "-f", "{{if .TestGoFiles}}{{.ImportPath}}{{end}}", "./..."],
                cwd=str(work_dir), capture_output=True, text=True, timeout=300, env=go_env,
            )
            if disc.returncode == 0 and disc.stdout.strip():
                test_packages = [p for p in disc.stdout.strip().splitlines() if p]
                if len(test_packages) > 30:
                    test_packages = test_packages[:30]
            else:
                test_packages = ["./..."]
        except subprocess.TimeoutExpired:
            test_packages = ["./..."]

    # Pre-compile to warm the build cache (avoids per-package compile timeouts)
    # Uses -p=1 via GOFLAGS to limit parallelism and reduce peak memory
    task["step"] = "compiling"
    task["message"] = "Compiling packages (build cache warmup, low-memory mode)..."
    try:
        subprocess.run(
            ["go", "build", "-o", "/dev/null", "./..."],
            cwd=str(work_dir), capture_output=True, text=True, timeout=900, env=go_env,
        )
    except subprocess.TimeoutExpired:
        task["message"] = "Build warmup timed out, continuing with tests..."

    task["step"] = "testing"
    task["message"] = f"Testing {len(test_packages)} package groups..."
    task["total_packages"] = len(test_packages)
    task["completed_packages"] = 0
    task["package_results"] = []

    _fd, _tmp = tempfile.mkstemp(suffix=".out", prefix="qf-cov-merged-")
    os.close(_fd)
    merged_profile = Path(_tmp)
    partial_profiles: list[Path] = []

    try:
        for i, pkg in enumerate(test_packages):
            task["step"] = "testing"
            pkg_short = pkg.split("/")[-1] if "/" in pkg else pkg.replace("./", "").rstrip("/.")
            task["message"] = f"Testing {pkg_short} ({i+1}/{len(test_packages)})..."
            task["completed_packages"] = i

            _fd, _tmp = tempfile.mkstemp(suffix=".out", prefix=f"qf-cov-{i}-")
            os.close(_fd)
            profile_path = Path(_tmp)
            try:
                result = subprocess.run(
                    ["go", "test", "-coverprofile", str(profile_path), "-covermode=atomic", "-timeout=180s", pkg],
                    cwd=str(work_dir), capture_output=True, text=True, timeout=300, env=go_env,
                )
            except subprocess.TimeoutExpired:
                task["package_results"].append({"pkg": pkg_short, "status": "fail", "error": "timeout"})
                if profile_path.exists():
                    profile_path.unlink(missing_ok=True)
                continue

            if profile_path.exists() and profile_path.stat().st_size > 20:
                partial_profiles.append(profile_path)
                # Extract coverage % from output
                cov_pct = ""
                for line in result.stdout.splitlines():
                    if "coverage:" in line:
                        cov_pct = line.split("coverage:")[1].strip().split()[0]
                        break
                task["package_results"].append({"pkg": pkg_short, "status": "ok", "coverage": cov_pct})
            else:
                err_msg = result.stderr[:200] if result.stderr else "no output"
                task["package_results"].append({"pkg": pkg_short, "status": "fail", "error": err_msg})
                if profile_path.exists():
                    profile_path.unlink(missing_ok=True)

        task["completed_packages"] = len(test_packages)

        if not partial_profiles:
            task["status"] = "failed"
            task["message"] = "No packages produced coverage data"
            return

        # --- Merge profiles ---
        task["step"] = "merging"
        task["message"] = f"Merging {len(partial_profiles)} coverage profiles..."

        with open(merged_profile, "w") as out:
            out.write("mode: atomic\n")
            for pf in partial_profiles:
                with open(pf) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("mode:"):
                            out.write(line + "\n")

        # --- Parse and store ---
        task["step"] = "storing"
        task["message"] = "Parsing and storing coverage data..."

        raw = merged_profile.read_text()
        parsed = _detect_and_parse_coverage(raw)
        if not parsed:
            task["status"] = "failed"
            task["message"] = "Failed to parse merged coverage"
            return

        _store_coverage(org, repo, sha, "main", parsed)

        task["status"] = "completed"
        task["message"] = "Coverage collected successfully"
        task["totals"] = parsed["totals"]

    finally:
        # Cleanup temp files
        for pf in partial_profiles:
            if pf.exists():
                pf.unlink(missing_ok=True)
        if merged_profile.exists():
            merged_profile.unlink(missing_ok=True)


def _extract_pyproject_deps(pyproject_path: Path) -> list[str]:
    """Parse pyproject.toml and extract the dependencies list directly.

    This bypasses requires-python checks that cause pip install -e . to fail
    when the container Python version doesn't match the project's requirement.
    """
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            return []
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
        deps = list(data.get("project", {}).get("dependencies", []))
        # Also grab optional test/dev dependency groups
        opt = data.get("project", {}).get("optional-dependencies", {})
        for group_name in ("test", "tests", "dev", "utilities-test"):
            deps.extend(opt.get(group_name, []))
        # Also check PEP 735 dependency-groups
        dep_groups = data.get("dependency-groups", {})
        for group_name in ("test", "tests", "dev"):
            deps.extend(dep_groups.get(group_name, []))
        # Filter out self-references like "myproject[extra]" and include-group dicts
        return [d for d in deps if isinstance(d, str)]
    except Exception:
        return []


def _collect_python_coverage(task_id: str, work_dir: Path, org: str, repo: str, sha: str, config: dict):
    """Run Python tests with coverage, parse, store."""
    task = _collection_tasks[task_id]

    # --- Install project dependencies ---
    task["step"] = "dependencies"
    task["message"] = "Installing Python dependencies..."
    deps_ok = False

    # Strategy 1: Try requirements files first (most reliable)
    for req_file in ["requirements.txt", "requirements/base.txt", "requirements/test.txt",
                     "test-requirements.txt", "requirements-dev.txt"]:
        req_path = work_dir / req_file
        if req_path.exists():
            task["message"] = f"Installing from {req_file}..."
            r = subprocess.run(
                ["pip", "install", "--no-cache-dir", "-r", str(req_path)],
                cwd=str(work_dir), capture_output=True, text=True, timeout=600,
            )
            if r.returncode == 0:
                deps_ok = True

    # Strategy 2: Try editable install from pyproject.toml / setup.py
    if not deps_ok:
        for setup_file in ["pyproject.toml", "setup.py", "setup.cfg"]:
            if (work_dir / setup_file).exists():
                task["message"] = f"Installing project from {setup_file}..."
                r = subprocess.run(
                    ["pip", "install", "--no-cache-dir", "-e", "."],
                    cwd=str(work_dir), capture_output=True, text=True, timeout=600,
                )
                if r.returncode == 0:
                    deps_ok = True
                break

    # Strategy 3: If editable install failed (e.g. Python version mismatch),
    # parse pyproject.toml directly and install deps individually
    if not deps_ok and (work_dir / "pyproject.toml").exists():
        task["message"] = "Editable install failed, extracting deps from pyproject.toml..."
        logger.info("pip install -e . failed, falling back to direct dep extraction")
        raw_deps = _extract_pyproject_deps(work_dir / "pyproject.toml")
        if raw_deps:
            # Install in batches to handle individual failures gracefully
            task["message"] = f"Installing {len(raw_deps)} dependencies directly..."
            # Split into chunks of 10 to avoid command-line length issues
            for i in range(0, len(raw_deps), 10):
                chunk = raw_deps[i:i + 10]
                r = subprocess.run(
                    ["pip", "install", "--no-cache-dir"] + chunk,
                    cwd=str(work_dir), capture_output=True, text=True, timeout=300,
                )
                if r.returncode != 0:
                    # Try one by one for the failed chunk
                    for dep in chunk:
                        subprocess.run(
                            ["pip", "install", "--no-cache-dir", dep],
                            cwd=str(work_dir), capture_output=True, text=True, timeout=120,
                        )
            deps_ok = True

    # Always ensure pytest-cov is available
    subprocess.run(
        ["pip", "install", "--no-cache-dir", "pytest-cov"],
        capture_output=True, text=True, timeout=60,
    )

    # --- Run pytest collection with coverage ---
    task["step"] = "testing"
    task["message"] = "Running pytest with coverage (collect-only)..."

    _fd, _tmp = tempfile.mkstemp(suffix=".xml", prefix="qf-pycov-")
    os.close(_fd)
    xml_path = Path(_tmp)
    try:
        result = subprocess.run(
            ["python", "-m", "pytest", "--co", "-q",
             f"--cov={work_dir}", f"--cov-report=xml:{xml_path}",
             "--override-ini=addopts=", "--override-ini=testpaths=."],
            cwd=str(work_dir), capture_output=True, text=True, timeout=600,
        )

        if xml_path.exists() and xml_path.stat().st_size > 50:
            raw = xml_path.read_text()
            parsed = _detect_and_parse_coverage(raw)
            if parsed:
                _store_coverage(org, repo, sha, "main", parsed)
                task["status"] = "completed"
                task["message"] = "Coverage collected successfully"
                task["totals"] = parsed["totals"]
                return

        # --- Fallback: source-line scan for e2e repos where pytest can't collect ---
        task["message"] = "Tests need a live cluster — scanning source lines instead..."
        logger.info("pytest collection failed for %s/%s, falling back to source scan", org, repo)
        total_files = 0
        total_lines = 0
        file_data: list[dict] = []
        for py_file in sorted(work_dir.rglob("*.py")):
            rel = py_file.relative_to(work_dir)
            # Skip hidden dirs, venvs, build artifacts
            parts = rel.parts
            if any(p.startswith(".") or p in ("venv", ".venv", "__pycache__", "build", "dist", ".tox") for p in parts):
                continue
            try:
                lines = sum(1 for line in py_file.read_text(errors="ignore").splitlines()
                            if line.strip() and not line.strip().startswith("#"))
            except Exception:
                continue
            total_files += 1
            total_lines += lines
            file_data.append({"filename": str(rel), "lines": lines, "hits": 0, "misses": lines})

        if total_files == 0:
            task["status"] = "failed"
            task["message"] = "No Python source files found"
            return

        parsed = {
            "totals": {"coverage": 0.0, "files": total_files, "lines": total_lines, "hits": 0, "misses": total_lines},
            "files": file_data,
        }
        _store_coverage(org, repo, sha, "main", parsed)
        task["status"] = "completed"
        task["message"] = f"Source scan complete — {total_files} files, {total_lines} lines (0% covered, needs cluster execution)"
        task["totals"] = parsed["totals"]
    finally:
        if xml_path.exists():
            xml_path.unlink(missing_ok=True)


def _collection_worker_thread(task_id: str, org: str, repo: str, repo_config: dict) -> None:
    """_collection_worker plus the failure metric (OBS-01-F3).

    ponytail: one wrapper at the thread boundary instead of a counter bump at
    each of the worker's ~8 `task["status"] = "failed"` branches — the worker
    swallows its own exceptions, so the escaped-exception case alone would miss
    almost every real failure. Reads the terminal status the worker left behind."""
    try:
        _collection_worker(task_id, org, repo, repo_config)
    except Exception:
        logger.exception("coverage collection worker crashed for %s/%s", org, repo)
        task = _collection_tasks.get(task_id)
        if task is not None:
            task["status"] = "failed"
            task["message"] = "Collection worker crashed"
    if (_collection_tasks.get(task_id) or {}).get("status") == "failed":
        _background_task_failures["coverage_collection"] += 1
    _persist_collection_tasks()  # terminal status reaches disk before the thread exits


@app.post("/api/coverage/collect")
async def start_coverage_collection(request: Request, x_api_key: str = Header(default="")):
    """Start one-click coverage collection for a repo.

    Query params:
        org: GitHub org (required)
        repo: Repository name (required)
    """
    await _check_identity(request, x_api_key)
    org = request.query_params.get("org", "").strip()
    repo_name = request.query_params.get("repo", "").strip()
    if not org or not repo_name:
        raise HTTPException(400, "org and repo query params are required")

    # Find repo config
    repo_config = _find_repo_config(org, repo_name)
    if not repo_config:
        raise HTTPException(404, f"No coverage config for {org}/{repo_name}")

    # Check if already collecting
    for t in _collection_tasks.values():
        if t.get("org") == org and t.get("repo") == repo_name and t["status"] in ("pending", "running"):
            return {"task_id": t["task_id"], "status": t["status"], "message": "Collection already in progress"}

    # Create task
    task_id = str(uuid.uuid4())[:8]
    task = {
        "task_id": task_id,
        "org": org,
        "repo": repo_name,
        "status": "pending",
        "step": "queued",
        "message": "Starting collection...",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "commit": "",
        "total_packages": 0,
        "completed_packages": 0,
        "package_results": [],
        "totals": None,
    }
    _collection_tasks[task_id] = task
    _persist_collection_tasks()

    # Start background thread
    thread = threading.Thread(target=_collection_worker_thread,
                              args=(task_id, org, repo_name, repo_config), daemon=True)
    thread.start()

    return {"task_id": task_id, "status": "pending", "message": "Collection started"}


@app.get("/api/coverage/collect/{task_id}")
def get_collection_status(task_id: str):
    """Get status of a coverage collection task."""
    task = _collection_tasks.get(task_id)
    if not task:
        raise HTTPException(404, f"No collection task: {task_id}")
    return task


def _get_coverage_repos_config() -> list[dict]:
    """Load coverage repo mappings from project configs."""
    repos = []
    projects_dir = CONFIG / "projects"
    if not projects_dir.is_dir():
        return repos
    for proj_dir in sorted(projects_dir.iterdir()):
        cov_file = proj_dir / "coverage.yaml"
        if cov_file.exists():
            try:
                cov = yaml.safe_load(cov_file.read_text()) or {}
                for repo_entry in cov.get("repos", []):
                    repo_entry["project_id"] = proj_dir.name
                    repos.append(repo_entry)
            except Exception:
                pass
        else:
            # Auto-derive from repositories.yaml
            repo_file = proj_dir / "repositories.yaml"
            if repo_file.exists():
                try:
                    repo_cfg = yaml.safe_load(repo_file.read_text()) or {}
                    primary = repo_cfg.get("primary_repo", {})
                    if primary.get("org") and primary.get("name"):
                        repos.append({
                            "project_id": proj_dir.name,
                            "service": "github",
                            "org": primary["org"],
                            "repo": primary["name"],
                            "label": primary.get("full_name", f"{primary['org']}/{primary['name']}"),
                            "type": "primary",
                        })
                    tier2 = repo_cfg.get("tier2_repo", {})
                    if tier2.get("org") and tier2.get("name"):
                        repos.append({
                            "project_id": proj_dir.name,
                            "service": "github",
                            "org": tier2["org"],
                            "repo": tier2["name"],
                            "label": tier2.get("full_name", f"{tier2['org']}/{tier2['name']}"),
                            "type": "tier2",
                        })
                except Exception:
                    pass
    return repos


# ---------------------------------------------------------------------------
# Product Coverage — collect from live instrumented pods via CoverPort
# ---------------------------------------------------------------------------

_product_coverage_tasks: dict[str, dict] = {}


def _get_product_coverage_config(project_id: str = "") -> dict | None:
    """Load product_coverage config from coverage.yaml files."""
    projects_dir = CONFIG / "projects"
    if not projects_dir.is_dir():
        return None
    for proj_dir in sorted(projects_dir.iterdir()):
        if project_id and proj_dir.name != project_id:
            continue
        cov_file = proj_dir / "coverage.yaml"
        if cov_file.exists():
            try:
                cov = yaml.safe_load(cov_file.read_text()) or {}
                pc = cov.get("product_coverage")
                if pc:
                    pc["project_id"] = proj_dir.name
                    return pc
            except Exception:
                pass
    return None


def _k8s_list_pods(namespace: str, label_selector: str) -> list[dict]:
    """List pods matching a label selector in a namespace."""
    path = f"/api/v1/namespaces/{namespace}/pods?labelSelector={urllib.parse.quote(label_selector)}"
    status, resp = _k8s_request("GET", path)
    if status != 200 or not isinstance(resp, dict):
        return []
    return [
        {
            "name": p["metadata"]["name"],
            "status": p["status"].get("phase", "Unknown"),
            "ip": p["status"].get("podIP", ""),
            "node": p["spec"].get("nodeName", ""),
        }
        for p in resp.get("items", [])
        if p["status"].get("phase") == "Running"
    ]


def _k8s_portforward_get(namespace: str, pod_name: str, port: int,
                         path: str, timeout: int = 30) -> tuple[int, str]:
    """HTTP GET via K8s API pod proxy (acts like port-forward).

    Uses the K8s API server's pod proxy subresource to reach a pod's HTTP
    endpoint without needing a real port-forward tunnel.
    """
    api_path = f"/api/v1/namespaces/{namespace}/pods/{pod_name}:{port}/proxy{path}"
    status, resp = _k8s_request("GET", api_path, timeout=timeout)
    if isinstance(resp, dict):
        return status, json.dumps(resp)
    return status, resp


def _parse_coverport_go_response(data: str) -> dict | None:
    """Parse CoverPort Go coverage response (base64-encoded JSON).

    Returns parsed coverage with totals and file breakdown, or None.
    """
    try:
        payload = json.loads(data)
    except (json.JSONDecodeError, TypeError):
        return None
    # CoverPort Go response fields: meta_data, counters_data (base64-encoded)
    meta_b64 = payload.get("meta_data", "") or payload.get("metadata", "")
    counters_b64 = payload.get("counters_data", "") or payload.get("counters", "")
    if not meta_b64 or not counters_b64:
        return None
    # Go binary coverage needs go tool covdata to process.
    # For now, store raw data and provide a summary.
    return {
        "format": "go-binary",
        "raw_metadata": meta_b64,
        "raw_counters": counters_b64,
        "raw_data_size": len(meta_b64) + len(counters_b64),
        "timestamp": payload.get("timestamp"),
    }


def _parse_coverport_python_response(data: str) -> dict | None:
    """Parse CoverPort Python coverage response (base64-encoded JSON or XML)."""
    try:
        payload = json.loads(data)
        cov_b64 = payload.get("coverage_data", "")
        if cov_b64:
            xml_data = base64.b64decode(cov_b64).decode("utf-8", errors="replace")
            return _parse_cobertura_xml(xml_data)
    except Exception:
        pass
    # Try as direct Cobertura XML
    if data.strip().startswith("<?xml") or "<coverage" in data[:200]:
        return _parse_cobertura_xml(data)
    return None


def _collect_product_coverage_worker(task_id: str, project_id: str):
    """Background worker: collect product coverage from all instrumented pods."""
    task = _product_coverage_tasks[task_id]
    try:
        task["status"] = "running"
        config = _get_product_coverage_config(project_id)
        if not config:
            task["status"] = "failed"
            task["message"] = f"No product_coverage config for project '{project_id}'"
            return

        namespace = config.get("namespace", "default")
        port = config.get("port", 53700)
        components = config.get("components", [])
        results = []

        for i, comp in enumerate(components):
            name = comp.get("name", f"component-{i}")
            label_sel = comp.get("label_selector", "")
            lang = comp.get("language", "go")

            task["message"] = f"Discovering {name} pods ({label_sel})..."
            task["current_component"] = name
            task["progress"] = f"{i}/{len(components)}"

            if not label_sel:
                results.append({"component": name, "status": "skipped", "reason": "no label_selector"})
                continue

            # Discover pods (per-component namespace overrides top-level)
            comp_ns = comp.get("namespace", namespace)
            pods = _k8s_list_pods(comp_ns, label_sel)
            if not pods:
                results.append({"component": name, "status": "no_pods", "pods_found": 0})
                continue

            comp_result = {"component": name, "pods_found": len(pods), "pods": []}

            for pod in pods:
                pod_name = pod["name"]
                task["message"] = f"Collecting coverage from {name}/{pod_name}..."

                # Health check first
                h_status, _ = _k8s_portforward_get(comp_ns, pod_name, port, "/health", timeout=10)
                if h_status != 200:
                    comp_result["pods"].append({
                        "pod": pod_name, "status": "no_coverport",
                        "message": f"Health check failed (status {h_status}). Pod may not have CoverPort instrumentation.",
                    })
                    continue

                # Collect coverage
                c_status, c_data = _k8s_portforward_get(comp_ns, pod_name, port, "/coverage", timeout=60)
                if c_status != 200:
                    comp_result["pods"].append({
                        "pod": pod_name, "status": "collection_failed",
                        "message": f"Coverage endpoint returned {c_status}",
                    })
                    continue

                # Parse based on language
                if lang == "python":
                    parsed = _parse_coverport_python_response(c_data)
                else:
                    parsed = _parse_coverport_go_response(c_data)

                if parsed:
                    comp_result["pods"].append({
                        "pod": pod_name, "status": "collected",
                        "format": parsed.get("format", lang),
                        "has_data": True,
                    })
                    # Store the raw coverage data for this component
                    _store_product_coverage(project_id, name, pod_name, parsed)
                    # Also store raw response JSON for drill-down decoding
                    safe_comp = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)
                    raw_path = _product_coverage_dir(project_id) / safe_comp / "raw_response.json"
                    raw_path.parent.mkdir(parents=True, exist_ok=True)
                    raw_path.write_text(c_data if isinstance(c_data, str) else c_data.decode("utf-8", errors="replace"))
                else:
                    comp_result["pods"].append({
                        "pod": pod_name, "status": "collected",
                        "format": "raw",
                        "has_data": True,
                        "raw_size": len(c_data),
                    })
                    _store_product_coverage(project_id, name, pod_name, {"format": "raw", "data": c_data[:10000]})

            results.append(comp_result)

        task["status"] = "completed"
        task["message"] = f"Collected from {len(components)} components"
        task["results"] = results
        task["completed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    except Exception as exc:
        # An unhandled error here used to kill the thread with the task still
        # "running", which the dedupe guard reads as "collection in progress" —
        # wedging every later collect for this project. Mirrors _collection_worker.
        task["status"] = "failed"
        task["error"] = str(exc)[:500]
        task["message"] = f"Unexpected error: {exc}"[:500]
        logger.exception("Product coverage collection failed for %s", project_id)


def _store_product_coverage(project_id: str, component: str, pod: str, data: dict):
    """Store product coverage data for a component."""
    safe_comp = re.sub(r"[^a-zA-Z0-9_.-]", "_", component)
    safe_pod = re.sub(r"[^a-zA-Z0-9_.-]", "_", pod)
    out_dir = _product_coverage_dir(project_id) / safe_comp
    out_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "component": component,
        "pod": pod,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **data,
    }
    (out_dir / f"{safe_pod}.yaml").write_text(
        yaml.dump(record, default_flow_style=False, sort_keys=False)
    )
    # Also update latest
    (out_dir / "latest.yaml").write_text(
        yaml.dump(record, default_flow_style=False, sort_keys=False)
    )


@app.post("/api/coverage/collect-product")
async def start_product_coverage_collection(
    request: Request, x_api_key: str = Header(default="")
):
    """One-click product coverage collection from instrumented pods.

    Discovers pods with CoverPort instrumentation via label selectors,
    port-forwards to their coverage HTTP server (port 53700), and retrieves
    coverage data. Requires dashboard running on-cluster.

    Query params:
        project: project ID (e.g. 'example') — uses product_coverage config
    """
    await _check_identity(request, x_api_key)

    if not _K8S_TOKEN_PATH.exists():
        raise HTTPException(
            503,
            "Product coverage collection requires on-cluster deployment. "
            "Dashboard must run inside K8s with service account access.",
        )

    project_id = request.query_params.get("project", "").strip()
    if not project_id:
        raise HTTPException(400, "project query param is required (e.g. project=example)")

    config = _get_product_coverage_config(project_id)
    if not config:
        raise HTTPException(404, f"No product_coverage config for project '{project_id}'")

    # Check if already collecting
    for t in _product_coverage_tasks.values():
        if t.get("project") == project_id and t["status"] in ("pending", "running"):
            return {"task_id": t["task_id"], "status": t["status"], "message": "Collection in progress"}

    task_id = str(uuid.uuid4())[:8]
    task = {
        "task_id": task_id,
        "project": project_id,
        "status": "pending",
        "message": "Starting product coverage collection...",
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "current_component": "",
        "progress": "0/0",
        "results": [],
    }
    _product_coverage_tasks[task_id] = task

    thread = threading.Thread(
        target=_collect_product_coverage_worker,
        args=(task_id, project_id),
        daemon=True,
    )
    thread.start()

    return {"task_id": task_id, "status": "pending", "message": "Collection started",
            "components": [c["name"] for c in config.get("components", [])]}


@app.get("/api/coverage/collect-product/{task_id}")
def get_product_collection_status(task_id: str):
    """Get status of a product coverage collection task."""
    task = _product_coverage_tasks.get(task_id)
    if not task:
        raise HTTPException(404, f"No product collection task: {task_id}")
    return task


@app.post("/api/coverage/product/upload")
async def upload_product_coverage(request: Request, x_api_key: str = Header(default="")):
    """Upload product coverage from an external agent (e.g. Tekton Task on team cluster).

    This is Approach C — teams run a collection agent on their own cluster,
    which discovers CoverPort-instrumented pods, collects coverage via HTTP,
    and POSTs results here. The dashboard doesn't need cluster access.

    JSON body:
        project: project ID (e.g. 'example') (required)
        component: component name (e.g. 'api') (required)
        pod: pod name that was collected from (required)
        language: 'go' or 'python' (default: 'go')
        format: coverage format — 'go-binary', 'cobertura', 'coverage-py', 'raw' (default: 'raw')
        data: coverage data (base64-encoded binary or raw text) (required)
        metadata: optional dict with extra info (namespace, labels, node, etc.)
    """
    await _check_identity(request, x_api_key)
    _check_rate_limit(request)
    _reject_oversize_body(request, _MAX_COVERAGE_JSON_BYTES)  # before the parse, not after [D01-35]

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")

    project_id = body.get("project", "").strip()
    component = body.get("component", "").strip()
    pod = body.get("pod", "").strip()
    if not project_id or not component or not pod:
        raise HTTPException(400, "Required fields: project, component, pod")

    # Sanitize
    if not re.match(r"^[a-zA-Z0-9_.-]+$", project_id):
        raise HTTPException(400, f"Invalid project ID: {project_id}")
    if not re.match(r"^[a-zA-Z0-9_.-]+$", component):
        raise HTTPException(400, f"Invalid component name: {component}")

    cov_data = body.get("data", "")
    if not cov_data:
        raise HTTPException(400, "Missing 'data' field with coverage content")
    if len(str(cov_data)) > 10 * 1024 * 1024:
        raise HTTPException(413, "Coverage data too large. Maximum 10 MB.")

    lang = body.get("language", "go")
    fmt = body.get("format", "raw")
    extra_meta = body.get("metadata", {})

    # Parse if possible
    parsed = None
    if fmt == "cobertura" and isinstance(cov_data, str):
        raw_xml = cov_data
        if not raw_xml.strip().startswith("<?xml") and not "<coverage" in raw_xml[:200]:
            try:
                raw_xml = base64.b64decode(cov_data).decode("utf-8", errors="replace")
            except Exception:
                pass
        parsed = _parse_cobertura_xml(raw_xml)

    record = {
        "component": component,
        "pod": pod,
        "language": lang,
        "format": fmt,
        "source": "external",
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if parsed:
        record["totals"] = parsed.get("totals", {})
        record["files"] = parsed.get("files", [])
    else:
        record["raw_data_size"] = len(str(cov_data))

    if extra_meta and isinstance(extra_meta, dict):
        record["metadata"] = extra_meta

    _store_product_coverage(project_id, component, pod, record)

    # Store raw coverage response for drill-down decoding (package names, etc.)
    if fmt in ("go-binary",) and isinstance(cov_data, str):
        safe_comp = re.sub(r"[^a-zA-Z0-9_.-]", "_", component)
        raw_path = _product_coverage_dir(project_id) / safe_comp / "raw_response.json"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(cov_data)

    logger.info("Product coverage uploaded: %s/%s/%s (source=external, format=%s)",
                project_id, component, pod, fmt)

    return {
        "status": "ok",
        "project": project_id,
        "component": component,
        "pod": pod,
        "format": fmt,
        "source": "external",
        "totals": record.get("totals"),
    }


# Route order matters: literal paths before parameterized ones.
# /config/{id} must precede /{id} and /{id}/{component}.

@app.get("/api/coverage/product/config/{project_id}")
def get_product_coverage_config_api(project_id: str):
    """Get product coverage configuration for a project."""
    config = _get_product_coverage_config(project_id)
    if not config:
        raise HTTPException(404, f"No product_coverage config for project '{project_id}'")
    return config


@app.get("/api/coverage/product/{project_id}")
def get_product_coverage_summary(project_id: str):
    """Get product coverage results for a project."""
    prod_dir = _product_coverage_dir(project_id)
    if not prod_dir.is_dir():
        raise HTTPException(404, f"No product coverage data for project '{project_id}'")
    components = []
    for comp_dir in sorted(prod_dir.iterdir()):
        if not comp_dir.is_dir():
            continue
        latest_file = comp_dir / "latest.yaml"
        if latest_file.exists():
            try:
                data = yaml.safe_load(latest_file.read_text()) or {}
                components.append({
                    "component": data.get("component", comp_dir.name),
                    "pod": data.get("pod"),
                    "timestamp": data.get("timestamp"),
                    "format": data.get("format"),
                    "source": data.get("source", "on-cluster"),
                    "totals": data.get("totals"),
                    "has_data": True,
                })
            except Exception:
                pass
    return {"project": project_id, "components": components}


def _extract_go_coverage_packages(meta_bytes: bytes) -> list[dict]:
    """Extract package and file names from Go binary coverage metadata."""
    packages = []
    # Extract printable strings of length >= 4 from the binary
    strings_found = []
    current = []
    for b in meta_bytes:
        if 32 <= b < 127:
            current.append(chr(b))
        else:
            if len(current) >= 4:
                strings_found.append("".join(current))
            current = []
    if len(current) >= 4:
        strings_found.append("".join(current))

    def _clean_go_path(s: str) -> str:
        """Strip leading binary noise from a Go import path."""
        for marker in ("github.com/", "gitlab.com/", "golang.org/", "google.golang.org/"):
            idx = s.find(marker)
            if idx >= 0:
                return s[idx:]
        return s

    seen_pkgs: set[str] = set()
    for s in strings_found:
        cleaned = _clean_go_path(s)
        if "/" in cleaned and "." in cleaned and not cleaned.startswith("http"):
            if cleaned.endswith(".go"):
                pkg = cleaned.rsplit("/", 1)[0] if "/" in cleaned else cleaned
                if pkg not in seen_pkgs:
                    packages.append({"package": pkg, "files": [cleaned]})
                    seen_pkgs.add(pkg)
                else:
                    for p in packages:
                        if p["package"] == pkg:
                            p["files"].append(cleaned)
                            break
            elif cleaned.count("/") >= 2:
                if cleaned not in seen_pkgs:
                    packages.append({"package": cleaned, "files": []})
                    seen_pkgs.add(cleaned)

    return packages


@app.get("/api/coverage/product/{project_id}/{component}")
def get_product_coverage_detail(project_id: str, component: str):
    """Get detailed product coverage data for a specific component."""
    safe_comp = re.sub(r"[^a-zA-Z0-9_.-]", "_", component)
    comp_dir = _product_coverage_dir(project_id) / safe_comp
    if not comp_dir.is_dir():
        raise HTTPException(404, f"No data for component '{component}'")

    latest_file = comp_dir / "latest.yaml"
    if not latest_file.exists():
        raise HTTPException(404, f"No latest data for component '{component}'")

    data = yaml.safe_load(latest_file.read_text()) or {}

    # Try to decode Go coverage metadata to extract package/file info
    packages = []

    # Check if we have the raw coverage JSON stored
    raw_file = comp_dir / "raw_response.json"
    if raw_file.exists():
        try:
            raw_resp = json.loads(raw_file.read_text())
            meta_b64 = raw_resp.get("meta_data", "")
            if meta_b64:
                meta_bytes = base64.b64decode(meta_b64)
                packages = _extract_go_coverage_packages(meta_bytes)
        except Exception:
            pass

    # Build collection history from all YAML files in the directory
    history = []
    for f in sorted(comp_dir.iterdir(), reverse=True):
        if f.suffix == ".yaml" and f.name != "latest.yaml":
            try:
                entry = yaml.safe_load(f.read_text()) or {}
                history.append({
                    "pod": entry.get("pod"),
                    "timestamp": entry.get("timestamp"),
                    "source": entry.get("source", "on-cluster"),
                    "format": entry.get("format"),
                })
            except Exception:
                pass
    # Include latest in history
    history.insert(0, {
        "pod": data.get("pod"),
        "timestamp": data.get("timestamp"),
        "source": data.get("source", "on-cluster"),
        "format": data.get("format"),
        "current": True,
    })

    return {
        "component": data.get("component", component),
        "pod": data.get("pod"),
        "timestamp": data.get("timestamp"),
        "format": data.get("format"),
        "source": data.get("source", "on-cluster"),
        "language": data.get("language", "go"),
        "metadata": data.get("metadata", {}),
        "totals": data.get("totals"),
        "packages": packages,
        "history": history[:20],
    }


# ---------------------------------------------------------------------------
# Test Coverage (CI-based) — cross-repo coverage tracking
# ---------------------------------------------------------------------------
# Solves the "test repo ≠ product repo" problem: when tests in repo B
# run against code in repo A, this tracks which test PRs improve coverage
# of the source repo — without needing Codecov.
#
# Storage layout:
#   outputs/coverage/_tests/{project}/
#     latest.yaml          — current baseline coverage
#     history.yaml         — chronological list of uploads (last 100)
#     uploads/
#       {timestamp}_{commit_short}.yaml  — individual upload records
#     prs/
#       {test_repo}_{pr_number}.yaml     — per-PR contribution records

_TEST_COVERAGE_DIR = OUTPUTS / "coverage" / "_tests"


def _test_cov_project_dir(project_id: str) -> Path:
    return _TEST_COVERAGE_DIR / _safe_path_segment(project_id)


# --- GitHub API helpers for merge-base and patch coverage ---

def _github_api_get(url: str, token: str = "", anonymous: bool = False) -> dict | None:
    """GET a GitHub API URL. Returns parsed JSON or None on failure.
    anonymous: skip the env token (public data, when that token is refused)."""
    if not token and not anonymous:
        token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        logger.debug("GitHub API GET %s failed: %s", url, exc)
        return None


def _find_merge_base(source_repo: str, source_commit: str, base_branch: str = "main") -> str | None:
    """Find the merge-base commit between source_commit and base_branch.

    Uses GitHub's compare API: GET /repos/{owner}/{repo}/compare/{base}...{head}
    The response includes 'merge_base_commit.sha'.
    """
    url = f"https://api.github.com/repos/{source_repo}/compare/{base_branch}...{source_commit}"
    data = _github_api_get(url)
    if data and "merge_base_commit" in data:
        return data["merge_base_commit"]["sha"]
    return None


def _get_commit_diff_files(source_repo: str, base_sha: str, head_sha: str) -> list[dict]:
    """Get the files changed between base and head commits.

    Returns list of {filename, status, additions, deletions, patch} dicts.
    The 'patch' field contains the unified diff with line numbers.
    """
    url = f"https://api.github.com/repos/{source_repo}/compare/{base_sha}...{head_sha}"
    data = _github_api_get(url)
    if not data or "files" not in data:
        return []
    files = []
    for f in data["files"]:
        files.append({
            "filename": f.get("filename", ""),
            "status": f.get("status", ""),  # added, modified, removed, renamed
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
            "patch": f.get("patch", ""),
        })
    return files


def _parse_diff_line_numbers(patch: str) -> list[int]:
    """Extract added line numbers from a unified diff patch string.

    Parses @@ -a,b +c,d @@ hunk headers and counts '+' lines
    to determine which line numbers in the new file were added/changed.
    """
    if not patch:
        return []
    added_lines = []
    current_line = 0
    for line in patch.split("\n"):
        if line.startswith("@@"):
            # Parse +c,d from @@ -a,b +c,d @@
            match = re.search(r"\+(\d+)", line)
            if match:
                current_line = int(match.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_lines.append(current_line)
            current_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            pass  # deleted line — don't advance new-file counter
        else:
            current_line += 1
    return added_lines


def _match_cov_file(fname: str, cov_map: dict) -> tuple[str | None, dict | None]:
    """Match a diff filename to coverage data. Returns (cov_key, cov_entry) or (None, None)."""
    for cov_file, cov_data in cov_map.items():
        if cov_file.endswith(fname) or fname.endswith(cov_file):
            return cov_file, cov_data
        cov_base = cov_file.rsplit("/", 1)[-1] if "/" in cov_file else cov_file
        diff_base = fname.rsplit("/", 1)[-1] if "/" in fname else fname
        if cov_base == diff_base:
            return cov_file, cov_data
    return None, None


def _compute_patch_coverage(
    parsed_files: list[dict],
    diff_files: list[dict],
) -> dict:
    """Compute patch coverage using per-line data when available.

    Uses line_details from parsers for precise line-level matching:
    each changed line in the diff is checked against the coverage data
    to determine if it was hit. Falls back to file-level approximation
    when line_details are not available.

    Returns {patch_coverage, covered_lines, total_lines,
             files: [{file, covered, total, coverage, uncovered_lines}]}
    """
    # Build coverage map: filename -> {coverage%, hits, lines, misses, line_hits}
    # line_hits is a dict of {line_number: hit_count} for precise matching
    cov_map: dict[str, dict] = {}
    for f in parsed_files:
        fname = f.get("name", "") or f.get("file", "")
        if not fname:
            continue
        line_hits: dict[int, int] = {}
        for ld in f.get("line_details", []):
            line_hits[ld["line"]] = ld["hits"]
        cov_map[fname] = {
            "coverage": f.get("coverage", 0),
            "hits": f.get("hits", 0),
            "lines": f.get("lines", 0) if isinstance(f.get("lines"), int) else len(f.get("lines", [])),
            "misses": f.get("misses", 0),
            "line_hits": line_hits,
        }

    total_changed = 0
    total_covered = 0
    file_details = []

    for df in diff_files:
        fname = df["filename"]
        if not any(fname.endswith(ext) for ext in (".go", ".py", ".java", ".js", ".ts", ".rs", ".c", ".cpp", ".h")):
            continue
        if df["status"] == "removed":
            continue

        added_lines = _parse_diff_line_numbers(df.get("patch", ""))
        if not added_lines:
            added_count = df.get("additions", 0)
            if added_count == 0:
                continue
        else:
            added_count = len(added_lines)

        _, matched = _match_cov_file(fname, cov_map)

        if matched and matched["line_hits"] and added_lines:
            # Precise mode: check each changed line against coverage data
            line_hits = matched["line_hits"]
            covered = sum(1 for ln in added_lines if line_hits.get(ln, 0) > 0)
            uncovered = [ln for ln in added_lines if line_hits.get(ln, 0) == 0]
            total_changed += added_count
            total_covered += covered
            file_details.append({
                "file": fname,
                "covered": covered,
                "total": added_count,
                "coverage": round(covered / added_count * 100, 1) if added_count else 0,
                "uncovered_lines": uncovered[:50],
            })
        elif matched:
            # Approximate mode: use file-level coverage
            file_cov = matched["coverage"]
            approx_covered = round(added_count * file_cov / 100)
            total_changed += added_count
            total_covered += approx_covered
            file_details.append({
                "file": fname,
                "covered": approx_covered,
                "total": added_count,
                "coverage": round(file_cov, 1),
            })
        else:
            total_changed += added_count
            file_details.append({
                "file": fname,
                "covered": 0,
                "total": added_count,
                "coverage": 0,
                "uncovered_lines": added_lines[:50] if added_lines else [],
            })

    patch_pct = round(total_covered / total_changed * 100, 1) if total_changed > 0 else 0
    return {
        "patch_coverage": patch_pct,
        "covered_lines": total_covered,
        "total_lines": total_changed,
        "files": file_details,
    }


# --- GitHub Checks API — line-level annotations on PRs ---

def _github_api_post(url: str, payload: dict, token: str = "") -> dict | None:
    """POST to a GitHub API URL. Returns parsed JSON or None on failure."""
    if not token:
        token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        logger.warning("No GitHub token — cannot POST to %s", url)
        return None
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    })
    try:
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        logger.warning("GitHub API POST %s failed: %s", url, exc)
        return None


def _github_api_patch(url: str, payload: dict, token: str = "") -> dict | None:
    """PATCH a GitHub API URL. Returns parsed JSON or None on failure."""
    if not token:
        token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        return None
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="PATCH", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    })
    try:
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        logger.warning("GitHub API PATCH %s failed: %s", url, exc)
        return None


def _build_check_annotations(patch_result: dict) -> list[dict]:
    """Build GitHub Check Run annotations from patch coverage results.

    Creates annotations for uncovered lines in changed files.
    GitHub limits: 50 annotations per API call, up to 50 calls per check run.
    We prioritize files with lowest coverage first.
    """
    annotations = []
    # Sort files by coverage ascending (worst first)
    files = sorted(patch_result.get("files", []), key=lambda f: f.get("coverage", 0))

    for pf in files:
        filepath = pf["file"]
        uncovered = pf.get("uncovered_lines", [])
        file_cov = pf.get("coverage", 0)

        if not uncovered:
            # No line-level data — add a file-level annotation if coverage is low
            if file_cov < 50 and pf.get("total", 0) > 0:
                annotations.append({
                    "path": filepath,
                    "start_line": 1,
                    "end_line": 1,
                    "annotation_level": "warning",
                    "message": f"This file has {file_cov:.0f}% coverage ({pf['covered']}/{pf['total']} changed lines covered)",
                })
            continue

        # Group consecutive uncovered lines into ranges for cleaner annotations
        ranges = []
        start = uncovered[0]
        end = uncovered[0]
        for ln in uncovered[1:]:
            if ln == end + 1:
                end = ln
            else:
                ranges.append((start, end))
                start = ln
                end = ln
        ranges.append((start, end))

        for rng_start, rng_end in ranges:
            if len(annotations) >= 50:
                break
            line_count = rng_end - rng_start + 1
            if line_count == 1:
                msg = f"Line {rng_start} is not covered by tests"
            else:
                msg = f"Lines {rng_start}-{rng_end} ({line_count} lines) are not covered by tests"
            annotations.append({
                "path": filepath,
                "start_line": rng_start,
                "end_line": rng_end,
                "annotation_level": "warning",
                "message": msg,
            })

        if len(annotations) >= 50:
            break

    return annotations


def _create_github_check_run(
    source_repo: str,
    source_commit: str,
    totals: dict,
    delta_info: dict,
    patch_result: dict | None,
    project_id: str,
) -> dict | None:
    """Create a GitHub Check Run with coverage annotations on the source commit.

    This makes coverage results visible directly in the PR diff view —
    uncovered lines get yellow warning annotations, and the check run
    summary shows overall and patch coverage.
    """
    token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        logger.warning("No GitHub token — skipping check run creation")
        return None

    cov_pct = totals.get("coverage", 0)
    delta = delta_info.get("delta", 0)
    delta_str = f"+{delta:.2f}%" if delta > 0 else f"{delta:.2f}%"

    # Determine conclusion based on patch coverage
    conclusion = "success"
    if patch_result:
        patch_pct = patch_result.get("patch_coverage", 100)
        if patch_pct < 50:
            conclusion = "failure"
        elif patch_pct < 80:
            conclusion = "neutral"

    # Build summary markdown
    summary_lines = [
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| **Overall Coverage** | **{cov_pct:.1f}%** |",
        f"| **Delta** | {delta_str} |",
    ]

    merge_base = delta_info.get("merge_base_sha")
    if merge_base:
        base_label = "merge-base" if not delta_info.get("fallback_used") else "latest upload"
        summary_lines.append(f"| **Base ({base_label})** | {delta_info.get('base_coverage', 0):.1f}% (`{merge_base[:7]}`) |")

    if patch_result and patch_result.get("total_lines", 0) > 0:
        patch_pct = patch_result["patch_coverage"]
        summary_lines.extend([
            f"| **Patch Coverage** | **{patch_pct:.1f}%** ({patch_result['covered_lines']}/{patch_result['total_lines']} lines) |",
        ])

    summary_lines.append(f"| **Files** | {totals.get('files', 0)} |")
    summary_lines.append(f"| **Lines** | {totals.get('lines', 0)} |")

    summary = "\n".join(summary_lines)

    # File breakdown
    if patch_result and patch_result.get("files"):
        summary += "\n\n### Changed Files\n\n| File | Coverage | Lines |\n|------|----------|-------|\n"
        for pf in patch_result["files"][:20]:
            fname = pf["file"].rsplit("/", 1)[-1] if "/" in pf["file"] else pf["file"]
            fc = pf.get("coverage", 0)
            icon = ":green_circle:" if fc >= 80 else (":yellow_circle:" if fc >= 50 else ":red_circle:")
            summary += f"| {icon} `{fname}` | {fc:.0f}% | {pf['covered']}/{pf['total']} |\n"

    # Build annotations from patch coverage
    annotations = []
    if patch_result:
        annotations = _build_check_annotations(patch_result)

    # Create the check run
    url = f"https://api.github.com/repos/{source_repo}/check-runs"
    payload: dict = {
        "name": "QualityFlow Coverage",
        "head_sha": source_commit,
        "status": "completed",
        "conclusion": conclusion,
        "output": {
            "title": f"Coverage: {cov_pct:.1f}% ({delta_str})",
            "summary": summary,
            "annotations": annotations[:50],
        },
    }

    result = _github_api_post(url, payload, token)
    if result and result.get("id"):
        check_run_id = result["id"]
        logger.info("Created check run %s on %s@%s (%d annotations)",
                     check_run_id, source_repo, source_commit[:7], len(annotations))

        # If more than 50 annotations, send additional batches via PATCH
        remaining = annotations[50:]
        batch_num = 0
        while remaining and batch_num < 49:  # max 50 API calls total
            batch = remaining[:50]
            remaining = remaining[50:]
            batch_num += 1
            patch_url = f"https://api.github.com/repos/{source_repo}/check-runs/{check_run_id}"
            _github_api_patch(patch_url, {
                "output": {
                    "title": f"Coverage: {cov_pct:.1f}% ({delta_str})",
                    "summary": summary,
                    "annotations": batch,
                },
            }, token)

        return {"check_run_id": check_run_id, "annotations_count": len(annotations), "conclusion": conclusion}

    return None


def _lookup_commit_coverage(project_id: str, commit_sha: str) -> dict | None:
    """Look up stored coverage data for a specific source commit.

    First checks by_commit/ for exact match, then tries prefix match, then
    searches uploads/ by short SHA.
    """
    proj_dir = _test_cov_project_dir(project_id)
    by_commit_dir = proj_dir / "by_commit"
    # Exact match
    # commit_sha reaches here from a GitHub merge-base response rather than
    # straight off a request, but it still lands in a path — sanitize before
    # joining rather than trusting the upstream's shape.
    exact = by_commit_dir / f"{_safe_path_segment(commit_sha)}.yaml"
    if exact.exists():
        try:
            return yaml.safe_load(exact.read_text())
        except Exception:
            pass
    # Prefix match in by_commit/ (handles short SHA from merge-base)
    if by_commit_dir.is_dir():
        for f in by_commit_dir.iterdir():
            if f.suffix == ".yaml" and (f.stem.startswith(commit_sha[:12]) or commit_sha.startswith(f.stem[:12])):
                try:
                    return yaml.safe_load(f.read_text())
                except Exception:
                    pass
    # Fallback: scan uploads/
    uploads_dir = proj_dir / "uploads"
    if uploads_dir.is_dir():
        short = commit_sha[:7]
        for f in uploads_dir.iterdir():
            if f.suffix == ".yaml" and short in f.name:
                try:
                    return yaml.safe_load(f.read_text())
                except Exception:
                    pass
    return None


def _store_test_coverage(
    project_id: str,
    source_repo: str,
    source_commit: str,
    test_repo: str,
    test_pr: int | None,
    parsed: dict,
    branch: str = "main",
    metadata: dict | None = None,
) -> dict:
    """Store a test coverage upload and compute delta against merge-base.

    Uses GitHub API to find the merge-base commit and computes delta against
    that (like Codecov), falling back to the last upload if merge-base lookup
    fails. Also computes patch coverage if diff data is available.

    Returns a dict with delta info, merge-base info, and patch coverage.
    """
    proj_dir = _test_cov_project_dir(project_id)
    uploads_dir = proj_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    totals = parsed.get("totals", {})
    new_pct = totals.get("coverage", 0.0)

    # --- Merge-base comparison (Codecov-style) ---
    merge_base_sha = None
    base_coverage = None
    base_pct = 0.0
    merge_base_found = False

    # Try to find merge-base via GitHub API
    merge_base_sha = _find_merge_base(source_repo, source_commit, branch)
    if merge_base_sha:
        merge_base_found = True
        # Look up coverage stored for the merge-base commit
        base_data = _lookup_commit_coverage(project_id, merge_base_sha)
        if base_data:
            base_pct = base_data.get("totals", {}).get("coverage", 0.0)
            base_coverage = base_data
            logger.info("Merge-base found: %s (%.1f%% coverage)", merge_base_sha[:7], base_pct)
        else:
            logger.info("Merge-base %s found but no coverage data stored for it", merge_base_sha[:7])

    # Fallback: if no merge-base coverage, use latest upload
    fallback_used = False
    if base_coverage is None:
        latest_file = proj_dir / "latest.yaml"
        if latest_file.exists():
            try:
                prev = yaml.safe_load(latest_file.read_text()) or {}
                base_pct = prev.get("totals", {}).get("coverage", 0.0)
                fallback_used = True
            except Exception:
                pass

    delta = round(new_pct - base_pct, 2)

    # --- Patch coverage (file-level diff analysis) ---
    patch_cov = None
    if merge_base_sha:
        diff_files = _get_commit_diff_files(source_repo, merge_base_sha, source_commit)
        if diff_files and parsed.get("files"):
            patch_cov = _compute_patch_coverage(parsed["files"], diff_files)
            logger.info("Patch coverage: %.1f%% (%d/%d changed lines covered)",
                        patch_cov["patch_coverage"],
                        patch_cov["covered_lines"],
                        patch_cov["total_lines"])

    record = {
        "project": project_id,
        "source_repo": source_repo,
        "source_commit": source_commit,
        "source_branch": branch,
        "test_repo": test_repo,
        "test_pr": test_pr,
        "timestamp": ts,
        "totals": totals,
        "delta": delta,
        "base_coverage": base_pct,
        "merge_base": {
            "sha": merge_base_sha,
            "found": merge_base_found,
            "has_coverage": base_coverage is not None,
            "fallback_used": fallback_used,
        },
        "files": parsed.get("files", []),
    }
    if patch_cov:
        record["patch"] = patch_cov
    if metadata:
        record["metadata"] = metadata

    # Store individual upload (indexed by commit for future lookup)
    commit_short = source_commit[:7] if source_commit else "unknown"
    ts_safe = ts.replace(":", "-")
    upload_file = uploads_dir / f"{ts_safe}_{commit_short}.yaml"
    upload_file.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False))

    # Also store by commit SHA for merge-base lookups
    by_commit_dir = proj_dir / "by_commit"
    by_commit_dir.mkdir(parents=True, exist_ok=True)
    commit_file = by_commit_dir / f"{source_commit}.yaml"
    commit_file.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False))

    # Update latest baseline
    latest_file = proj_dir / "latest.yaml"
    latest_file.write_text(yaml.dump(record, default_flow_style=False, sort_keys=False))

    # Append to history (keep last 100) — locked read-modify-write, same reason
    # as _store_coverage: concurrent uploads dropped each other's entries.
    history_entry = {
        "source_commit": source_commit,
        "source_branch": branch,
        "source_repo": source_repo,
        "test_repo": test_repo,
        "test_pr": test_pr,
        "timestamp": ts,
        "totals": totals,
        "delta": delta,
        "merge_base_sha": merge_base_sha,
        "merge_base_found": merge_base_found,
    }
    if patch_cov:
        history_entry["patch_coverage"] = patch_cov["patch_coverage"]

    def _append(history):
        history = history if isinstance(history, list) else []
        history.insert(0, history_entry)
        return history[:100]

    _atomic_yaml_update(proj_dir / "history.yaml", _append)

    # Store per-PR record if a test PR was provided
    if test_pr is not None:
        prs_dir = proj_dir / "prs"
        prs_dir.mkdir(parents=True, exist_ok=True)
        safe_test_repo = re.sub(r"[^a-zA-Z0-9_.-]", "_", test_repo)
        pr_file = prs_dir / f"{safe_test_repo}_{test_pr}.yaml"
        pr_record = {
            "test_repo": test_repo,
            "test_pr": test_pr,
            "source_repo": source_repo,
            "source_commit": source_commit,
            "source_branch": branch,
            "timestamp": ts,
            "totals": totals,
            "delta": delta,
            "base_coverage": base_pct,
            "merge_base_sha": merge_base_sha,
        }
        if patch_cov:
            pr_record["patch_coverage"] = patch_cov["patch_coverage"]
            pr_record["patch_lines_covered"] = patch_cov["covered_lines"]
            pr_record["patch_lines_total"] = patch_cov["total_lines"]
        pr_file.write_text(yaml.dump(pr_record, default_flow_style=False, sort_keys=False))

    return {
        "base_coverage": base_pct,
        "new_coverage": new_pct,
        "delta": delta,
        "merge_base_sha": merge_base_sha,
        "merge_base_found": merge_base_found,
        "fallback_used": fallback_used,
        "patch": patch_cov,
        "upload_file": str(upload_file),
    }


@app.post("/api/coverage/test/upload")
async def upload_test_coverage(request: Request, x_api_key: str = Header(default="")):
    """Upload test coverage from a CI run, tagged with source repo info.

    Accepts coverage data (Go coverage.out, LCOV, Cobertura XML) from a CI
    pipeline running tests in a test repo against a source/product repo.
    Computes and returns the delta against the previous baseline.

    JSON body:
        project: QualityFlow project ID (e.g. 'example') (required)
        source_repo: full repo path (e.g. 'my-org/my-repo') (required)
        source_commit: commit SHA in source repo that tests ran against (required)
        source_branch: branch in source repo (default: 'main')
        test_repo: full repo path of test repo (e.g. 'my-org/my-tests') (required)
        test_pr: PR number in test repo (optional — enables per-PR tracking)
        format: 'go', 'lcov', 'cobertura', or 'auto' (default: 'auto')
        data: coverage content as text, OR base64-encoded (required)
        metadata: optional dict with extra info (ci_job, runner, duration, etc.)
        post_pr_comment: if true and test_pr is set, post a coverage summary comment on the PR (default: false)
        create_check_run: if true, create a GitHub Check Run on source_commit with line-level annotations (default: false)
    """
    await _check_identity(request, x_api_key)
    _check_rate_limit(request)
    _reject_oversize_body(request, _MAX_COVERAGE_JSON_BYTES)  # before the parse, not after [D01-35]

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")

    project_id = body.get("project", "").strip()
    source_repo = body.get("source_repo", "").strip()
    source_commit = body.get("source_commit", "").strip()
    source_branch = body.get("source_branch", "main").strip()
    test_repo = body.get("test_repo", "").strip()
    test_pr = body.get("test_pr")
    fmt = body.get("format", "auto").strip()
    cov_data = body.get("data", "")
    extra_meta = body.get("metadata", {})
    post_comment = body.get("post_pr_comment", False)
    create_checks = body.get("create_check_run", False)

    # Validate required fields
    if not project_id or not source_repo or not source_commit or not test_repo:
        raise HTTPException(400, "Required fields: project, source_repo, source_commit, test_repo")
    if not re.match(r"^[a-zA-Z0-9_.-]+$", project_id):
        raise HTTPException(400, f"Invalid project ID: {project_id}")
    if not re.match(r"^[a-fA-F0-9]{7,40}$", source_commit):
        raise HTTPException(400, f"Invalid commit SHA: {source_commit}")
    if "/" not in source_repo or "/" not in test_repo:
        raise HTTPException(400, "source_repo and test_repo must be in 'org/repo' format")
    if test_pr is not None:
        try:
            test_pr = int(test_pr)
        except (ValueError, TypeError):
            raise HTTPException(400, "test_pr must be an integer")

    if not cov_data:
        raise HTTPException(400, "Missing 'data' field with coverage content")
    if len(str(cov_data)) > 10 * 1024 * 1024:
        raise HTTPException(413, "Coverage data too large. Maximum 10 MB.")

    # Decode base64 if needed
    content = cov_data
    if not isinstance(content, str):
        content = str(content)
    # Try base64 decode if it doesn't look like raw coverage text
    if not content.strip().startswith(("mode:", "<?xml", "<coverage", "TN:", "SF:")):
        try:
            content = base64.b64decode(content).decode("utf-8", errors="replace")
        except Exception:
            pass  # keep as-is

    # Parse coverage
    try:
        if fmt == "go" or (fmt == "auto" and content.strip().startswith("mode:")):
            parsed = _parse_go_coverage(content)
        elif fmt == "cobertura" or (fmt == "auto" and (content.strip().startswith("<?xml") or "<coverage" in content[:200])):
            parsed = _parse_cobertura_xml(content)
        elif fmt == "lcov" or (fmt == "auto" and "SF:" in content and "end_of_record" in content):
            parsed = _parse_lcov(content)
        elif fmt == "auto":
            parsed = _detect_and_parse_coverage(content)
        else:
            raise ValueError(f"Unsupported format: {fmt}")
    except ValueError as e:
        raise HTTPException(400, f"Failed to parse coverage data: {e}")

    # Store and compute delta
    delta_info = _store_test_coverage(
        project_id=project_id,
        source_repo=source_repo,
        source_commit=source_commit,
        test_repo=test_repo,
        test_pr=test_pr,
        parsed=parsed,
        branch=source_branch,
        metadata=extra_meta if isinstance(extra_meta, dict) else None,
    )

    logger.info("Test coverage uploaded: %s — %s → %s (%.1f%%, delta=%+.2f%%)",
                project_id, test_repo, source_repo,
                parsed["totals"]["coverage"], delta_info["delta"])

    # Post PR comment if requested
    pr_comment_posted = False
    if post_comment and test_pr is not None:
        try:
            pr_comment_posted = _post_coverage_pr_comment(
                test_repo=test_repo,
                test_pr=test_pr,
                project_id=project_id,
                source_repo=source_repo,
                source_commit=source_commit,
                delta_info=delta_info,
                totals=parsed["totals"],
            )
        except Exception as exc:
            logger.warning("Failed to post PR comment: %s", exc)

    # Create GitHub Check Run with line annotations if requested
    check_run_result = None
    if create_checks:
        try:
            check_run_result = _create_github_check_run(
                source_repo=source_repo,
                source_commit=source_commit,
                totals=parsed["totals"],
                delta_info=delta_info,
                patch_result=delta_info.get("patch"),
                project_id=project_id,
            )
        except Exception as exc:
            logger.warning("Failed to create check run: %s", exc)

    result = {
        "status": "ok",
        "project": project_id,
        "source_repo": source_repo,
        "source_commit": source_commit,
        "test_repo": test_repo,
        "test_pr": test_pr,
        "totals": parsed["totals"],
        "delta": delta_info["delta"],
        "base_coverage": delta_info["base_coverage"],
        "new_coverage": delta_info["new_coverage"],
        "merge_base": {
            "sha": delta_info.get("merge_base_sha"),
            "found": delta_info.get("merge_base_found", False),
            "fallback_used": delta_info.get("fallback_used", False),
        },
        "pr_comment_posted": pr_comment_posted,
    }
    if delta_info.get("patch"):
        result["patch"] = delta_info["patch"]
    if check_run_result:
        result["check_run"] = check_run_result
    return result


def _post_coverage_pr_comment(
    test_repo: str,
    test_pr: int,
    project_id: str,
    source_repo: str,
    source_commit: str,
    delta_info: dict,
    totals: dict,
) -> bool:
    """Post a coverage summary comment on a GitHub PR.

    Includes merge-base comparison and patch coverage when available.
    """
    token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        logger.warning("No GITHUB_TOKEN set — skipping PR comment")
        return False

    delta = delta_info["delta"]
    arrow = "+" if delta > 0 else ""
    indicator = ":arrow_up:" if delta > 0 else (":arrow_down:" if delta < 0 else ":left_right_arrow:")

    # Merge-base info
    merge_base_sha = delta_info.get("merge_base_sha")
    base_label = "Base (merge-base)" if merge_base_sha and not delta_info.get("fallback_used") else "Base (latest)"
    base_sha_display = f"`{merge_base_sha[:7]}`" if merge_base_sha else "—"

    comment_body = (
        f"## {indicator} Coverage Report — QualityFlow\n\n"
        f"| Metric | Value |\n"
        f"|--------|-------|\n"
        f"| **Coverage** | **{totals.get('coverage', 0):.1f}%** |\n"
        f"| **Delta vs {base_label}** | **{arrow}{delta:.2f}%** |\n"
        f"| **{base_label}** | {delta_info['base_coverage']:.1f}% ({base_sha_display}) |\n"
        f"| **Source Repo** | `{source_repo}` |\n"
        f"| **Source Commit** | `{source_commit[:7]}` |\n"
        f"| **Files** | {totals.get('files', 0)} |\n"
        f"| **Lines** | {totals.get('lines', 0)} |\n"
        f"| **Hits** | {totals.get('hits', 0)} |\n"
    )

    # Add patch coverage section if available
    patch = delta_info.get("patch")
    if patch and patch.get("total_lines", 0) > 0:
        patch_pct = patch["patch_coverage"]
        patch_indicator = ":white_check_mark:" if patch_pct >= 80 else (":warning:" if patch_pct >= 50 else ":x:")
        comment_body += (
            f"\n### {patch_indicator} Patch Coverage\n\n"
            f"**{patch_pct:.1f}%** of changed lines are covered "
            f"({patch['covered_lines']}/{patch['total_lines']} lines)\n\n"
        )
        # File-level breakdown (top 10)
        if patch.get("files"):
            comment_body += "| File | Coverage | Lines |\n|------|----------|-------|\n"
            for pf in patch["files"][:10]:
                fname = pf["file"].rsplit("/", 1)[-1] if "/" in pf["file"] else pf["file"]
                file_pct = pf.get("coverage", 0)
                file_icon = ":green_circle:" if file_pct >= 80 else (":yellow_circle:" if file_pct >= 50 else ":red_circle:")
                comment_body += f"| {file_icon} `{fname}` | {file_pct:.0f}% | {pf['covered']}/{pf['total']} |\n"
            comment_body += "\n"

    comment_body += (
        f"\n*Reported by [QualityFlow](https://github.com/your-org/qualityflow) "
        f"for project `{project_id}`*"
    )

    # Parse org/repo from test_repo
    parts = test_repo.split("/", 1)
    if len(parts) != 2:
        return False
    org, repo_name = parts

    url = f"https://api.github.com/repos/{org}/{repo_name}/issues/{test_pr}/comments"
    payload = json.dumps({"body": comment_body}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    })
    try:
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            if resp.status in (200, 201):
                logger.info("Posted coverage comment on %s#%d", test_repo, test_pr)
                return True
    except Exception as exc:
        logger.warning("PR comment failed: %s", exc)
    return False


# --- Test coverage query endpoints ---
# Route order: literal paths (/test/...) before parameterized ones.

@app.get("/api/coverage/test/{project_id}/history")
def get_test_coverage_history(project_id: str):
    """Get test coverage upload history for a project."""
    proj_dir = _test_cov_project_dir(project_id)
    history_file = proj_dir / "history.yaml"
    if not history_file.exists():
        return {"project": project_id, "history": []}
    try:
        history = yaml.safe_load(history_file.read_text()) or []
    except Exception:
        history = []
    return {"project": project_id, "history": history}


@app.get("/api/coverage/test/{project_id}/prs")
def get_test_coverage_prs(project_id: str):
    """Get per-PR coverage contributions for a project."""
    proj_dir = _test_cov_project_dir(project_id)
    prs_dir = proj_dir / "prs"
    if not prs_dir.is_dir():
        return {"project": project_id, "prs": []}
    prs = []
    for f in sorted(prs_dir.iterdir(), reverse=True):
        if f.suffix == ".yaml":
            try:
                data = yaml.safe_load(f.read_text()) or {}
                prs.append(data)
            except Exception:
                pass
    # Sort by timestamp descending
    prs.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return {"project": project_id, "prs": prs[:50]}


@app.delete("/api/coverage/test/{project_id}/reset")
def reset_test_coverage(project_id: str, request: Request, x_api_key: str = Header(default="")):
    """Reset all test coverage data for a project. Requires API key."""
    _check_api_key_or_origin(request, x_api_key)
    proj_dir = _test_cov_project_dir(project_id)
    if not proj_dir.is_dir():
        raise HTTPException(404, f"No test coverage data for project '{project_id}'")
    # Archive before removing, same as delete_pipeline/delete_outputs: an
    # unrecoverable coverage history is one mis-typed project ID away
    # otherwise. One .previous-{ts}/ per reset holds all four targets. [D01-29]
    reset_ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    removed = {"uploads": 0, "prs": 0, "history": False}
    prs_dir = proj_dir / "prs"
    if prs_dir.is_dir():
        removed["prs"] = len(list(prs_dir.glob("*.yaml")))
        _archive_to_previous(prs_dir, reset_ts)
    uploads_dir = proj_dir / "uploads"
    if uploads_dir.is_dir():
        removed["uploads"] = len(list(uploads_dir.glob("*.yaml")))
        _archive_to_previous(uploads_dir, reset_ts)
    for f in ["latest.yaml", "history.yaml"]:
        fp = proj_dir / f
        if fp.exists():
            _archive_to_previous(fp, reset_ts)
            if f == "history.yaml":
                removed["history"] = True
    _invalidate_state_caches()  # the archive rename bypasses _atomic_write_text
    _audit("reset_test_coverage", _resolve_actor(request, x_api_key),
           project_id=project_id, removed=json.dumps(removed, sort_keys=True))
    return {"status": "reset", "project": project_id, "removed": removed}


@app.get("/api/coverage/test/{project_id}")
def get_test_coverage_summary(project_id: str):
    """Get current test coverage summary with trend data for a project."""
    proj_dir = _test_cov_project_dir(project_id)
    latest_file = proj_dir / "latest.yaml"
    if not latest_file.exists():
        raise HTTPException(404, f"No test coverage data for project '{project_id}'")

    try:
        latest = yaml.safe_load(latest_file.read_text()) or {}
    except Exception:
        raise HTTPException(500, "Failed to read coverage data")

    # Load history for trend
    history_file = proj_dir / "history.yaml"
    history = []
    if history_file.exists():
        try:
            history = yaml.safe_load(history_file.read_text()) or []
        except Exception:
            pass

    # Compute trend: compare latest to 7-days-ago or earliest
    trend_points = []
    for h in history[:30]:
        trend_points.append({
            "timestamp": h.get("timestamp"),
            "coverage": h.get("totals", {}).get("coverage", 0),
            "test_pr": h.get("test_pr"),
            "test_repo": h.get("test_repo"),
            "delta": h.get("delta", 0),
        })

    # Count PRs that contributed
    prs_dir = proj_dir / "prs"
    pr_count = 0
    positive_prs = 0
    if prs_dir.is_dir():
        for f in prs_dir.iterdir():
            if f.suffix == ".yaml":
                pr_count += 1
                try:
                    d = yaml.safe_load(f.read_text()) or {}
                    if d.get("delta", 0) > 0:
                        positive_prs += 1
                except Exception:
                    pass

    result = {
        "project": project_id,
        "source_repo": latest.get("source_repo"),
        "test_repo": latest.get("test_repo"),
        "source_commit": latest.get("source_commit"),
        "source_branch": latest.get("source_branch"),
        "timestamp": latest.get("timestamp"),
        "totals": latest.get("totals", {}),
        "delta": latest.get("delta", 0),
        "base_coverage": latest.get("base_coverage", 0),
        "merge_base": latest.get("merge_base"),
        "total_uploads": len(history),
        "total_prs_tracked": pr_count,
        "positive_prs": positive_prs,
        "trend": trend_points,
    }
    # Include patch coverage from latest if available
    if latest.get("patch"):
        result["patch_coverage"] = latest["patch"].get("patch_coverage")
    # Include metadata (packages, collector, etc.)
    if latest.get("metadata"):
        result["metadata"] = latest["metadata"]
    return result


@app.get("/api/coverage/test/{project_id}/files")
def get_test_coverage_files(project_id: str, commit: str = ""):
    """Get per-file coverage breakdown for a project.

    Returns the file-level coverage data from the latest (or specified commit) upload,
    sorted by coverage ascending (worst-covered files first).
    """
    proj_dir = _test_cov_project_dir(project_id)

    # Load specific commit or latest
    if commit:
        # `commit` lands in a path. The upload side already requires a strict
        # SHA, so anything else can only be a typo or a traversal attempt —
        # reject rather than sanitize, so the two ends agree on what a commit is.
        if not _COMMIT_SHA_RE.match(commit):
            raise HTTPException(400, "Invalid commit SHA")
        data_file = proj_dir / "by_commit" / f"{commit}.yaml"
        if not data_file.exists():
            raise HTTPException(404, f"No coverage data for commit {commit[:7]}")
    else:
        data_file = proj_dir / "latest.yaml"
        if not data_file.exists():
            raise HTTPException(404, f"No test coverage data for project '{project_id}'")

    try:
        data = yaml.safe_load(data_file.read_text()) or {}
    except Exception:
        raise HTTPException(500, "Failed to read coverage data")

    files = data.get("files", [])

    # Sort by coverage ascending (worst-covered first for attention)
    files_summary = []
    for f in files:
        files_summary.append({
            "name": f.get("name", ""),
            "coverage": f.get("coverage", 0),
            "lines": f.get("lines", 0),
            "hits": f.get("hits", 0),
            "misses": f.get("misses", 0),
        })
    files_summary.sort(key=lambda x: x["coverage"])

    return {
        "project": project_id,
        "source_repo": data.get("source_repo"),
        "source_commit": data.get("source_commit"),
        "source_branch": data.get("source_branch"),
        "timestamp": data.get("timestamp"),
        "totals": data.get("totals", {}),
        "metadata": data.get("metadata", {}),
        "files": files_summary,
    }


@app.get("/api/coverage/test/{project_id}/raw")
def get_test_coverage_raw(project_id: str, commit: str = ""):
    """Download the raw coverage YAML data for a project."""
    proj_dir = _test_cov_project_dir(project_id)

    if commit:
        # Same trust boundary as /files above — and this one streams the file
        # body back, so an unvalidated segment here is an arbitrary-file read.
        if not _COMMIT_SHA_RE.match(commit):
            raise HTTPException(400, "Invalid commit SHA")
        data_file = proj_dir / "by_commit" / f"{commit}.yaml"
    else:
        data_file = proj_dir / "latest.yaml"

    if not data_file.exists():
        raise HTTPException(404, "No coverage data found")

    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(
        data_file.read_text(),
        media_type="text/yaml",
        headers={"Content-Disposition": f"attachment; filename=coverage-{project_id}.yaml"},
    )


# ---------------------------------------------------------------------------
# Coverage Onboarding — one-button repo instrumentation
# ---------------------------------------------------------------------------

def _github_detect_language(org: str, repo: str, token: str = "") -> str:
    """Detect the primary language of a GitHub repo. Returns 'go', 'python', or 'unknown'.

    Works without a token for public repos (unauthenticated GitHub API).
    """
    url = f"https://api.github.com/repos/{org}/{repo}/languages"
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        if not data:
            return "unknown"
        primary = max(data, key=data.get)
        return primary.lower()
    except Exception:
        # Try without auth as fallback (public repos)
        if token:
            return _github_detect_language(org, repo, token="")
        return "unknown"


def _github_find_file(org: str, repo: str, filename: str, token: str) -> list[dict]:
    """Search for a file in a GitHub repo. Returns list of {path, sha}."""
    try:
        url = f"https://api.github.com/search/code?q=filename:{filename}+repo:{org}/{repo}"
        data = _github_api("GET", url, token)
        return [{"path": item["path"], "sha": item.get("sha", "")} for item in data.get("items", [])]
    except Exception:
        return []


def _github_get_file_content(org: str, repo: str, path: str, token: str) -> str | None:
    """Get file content from a GitHub repo."""
    try:
        data = _github_api("GET", f"https://api.github.com/repos/{org}/{repo}/contents/{path}", token)
        if data.get("encoding") == "base64":
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        return data.get("content", "")
    except Exception:
        return None


def _github_get_default_branch(org: str, repo: str, token: str) -> str:
    """Get the default branch of a GitHub repo."""
    data = _github_api("GET", f"https://api.github.com/repos/{org}/{repo}", token)
    return data.get("default_branch", "main")


def _detect_repo_context(org: str, repo: str, token: str) -> dict:
    """Detect repo conventions: PR template, package manager, DCO, WORKDIR, etc."""
    ctx: dict = {"pr_template": None, "pkg_manager": "pip", "needs_dco": False, "workdir": "/app"}

    # Detect PR template
    for tmpl_path in (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
                      "PULL_REQUEST_TEMPLATE.md", "docs/PULL_REQUEST_TEMPLATE.md"):
        tmpl = _github_get_file_content(org, repo, tmpl_path, token)
        if tmpl:
            ctx["pr_template"] = tmpl
            break

    # Detect Python package manager
    for indicator, mgr in [("uv.lock", "uv"), ("pyproject.toml", None), ("Pipfile", "pipenv"),
                           ("poetry.lock", "poetry"), ("requirements.txt", "pip")]:
        check = _github_get_file_content(org, repo, indicator, token)
        if check is not None:
            if mgr:
                ctx["pkg_manager"] = mgr
            elif indicator == "pyproject.toml":
                if "[tool.uv]" in check or "uv" in check.split("[build-system]")[0] if "[build-system]" in check else False:
                    ctx["pkg_manager"] = "uv"
                elif "[tool.poetry]" in check:
                    ctx["pkg_manager"] = "poetry"
                else:
                    ctx["pkg_manager"] = "pip"
            break

    # Detect DCO requirement (check CONTRIBUTING.md for sign-off mentions)
    contributing = _github_get_file_content(org, repo, "CONTRIBUTING.md", token)
    if contributing and ("sign-off" in contributing.lower() or "dco" in contributing.lower()
                         or "signed-off-by" in contributing.lower()):
        ctx["needs_dco"] = True

    # Detect WORKDIR from Dockerfile
    for df_name in ("Dockerfile", "Containerfile", "build/Dockerfile"):
        df = _github_get_file_content(org, repo, df_name, token)
        if df:
            # Find last WORKDIR in the final stage
            workdirs = re.findall(r'^\s*WORKDIR\s+(\S+)', df, re.MULTILINE)
            if workdirs:
                ctx["workdir"] = workdirs[-1]
            ctx["dockerfile_name"] = df_name
            ctx["dockerfile_content"] = df
            break

    return ctx


def _generate_go_instrumentation(org: str, repo: str, token: str, dashboard_url: str,
                                  components: list[str] | None = None) -> list[dict]:
    """Generate Go CoverPort instrumentation files.

    Returns list of {path, content} for the GitHub tree API.
    """
    files: list[dict] = []
    ctx = _detect_repo_context(org, repo, token)

    # 1. Find main.go files — be selective
    all_main_files = _github_find_file(org, repo, "main.go", token)

    target_files = []
    if components:
        for mf in all_main_files:
            for comp in components:
                if mf["path"].startswith(comp.rstrip("/") + "/"):
                    target_files.append(mf)
    else:
        skip_prefixes = ("tests/", "test/", "tools/", "hack/", "staging/",
                         "vendor/", "third_party/", "examples/", "cmd/example",
                         "cmd/test", "cmd/sidecars/", "cmd/fake-", "pkg/")
        service_patterns = ("api", "controller", "handler", "operator", "server",
                            "proxy", "manager", "scheduler", "webhook", "gateway")
        for mf in all_main_files:
            path = mf["path"]
            if any(path.startswith(p) for p in skip_prefixes):
                continue
            parts = path.split("/")
            if len(parts) == 3 and parts[0] == "cmd" and parts[2] == "main.go":
                comp_name = parts[1].lower()
                if any(kw in comp_name for kw in service_patterns):
                    target_files.append(mf)

    logger.info("Onboard %s/%s: found %d main.go, targeting %d components: %s",
                org, repo, len(all_main_files), len(target_files),
                [f["path"] for f in target_files])

    # Create a separate coverport.go file next to each main.go with a build tag.
    # This means `go build` (normal) ignores it entirely — the import only exists
    # when built with `go build -tags coverport`. No production binary is affected.
    for mf in target_files:
        main_dir = "/".join(mf["path"].split("/")[:-1])
        coverport_path = f"{main_dir}/coverport.go" if main_dir else "coverport.go"

        # Check if coverport.go already exists
        existing = _github_get_file_content(org, repo, coverport_path, token)
        if existing and "konflux-ci/coverport" in existing:
            continue

        # Detect package name from main.go
        content = _github_get_file_content(org, repo, mf["path"], token)
        if content is None:
            continue
        pkg_match = re.search(r'^package\s+(\w+)', content, re.MULTILINE)
        pkg_name = pkg_match.group(1) if pkg_match else "main"

        files.append({
            "path": coverport_path,
            "content": (
                "//go:build coverport\n\n"
                f"package {pkg_name}\n\n"
                "// CoverPort: blank import starts coverage HTTP server on :53700.\n"
                "// Only compiled when: go build -tags coverport\n"
                "// Alternative: use `coverport collect` CLI without this import.\n"
                'import _ "github.com/konflux-ci/coverport/instrumentation/go"\n'
            ),
        })

    # 2. go.mod dependency
    gomod = _github_get_file_content(org, repo, "go.mod", token)
    if gomod and "konflux-ci/coverport" not in gomod:
        if "require (" in gomod:
            gomod = gomod.replace(
                "require (",
                "require (\n\tgithub.com/konflux-ci/coverport v0.0.0-00010101000000-000000000000",
                1,
            )
        else:
            gomod += "\nrequire github.com/konflux-ci/coverport v0.0.0-00010101000000-000000000000\n"
        files.append({"path": "go.mod", "content": gomod})

    # 3. Dockerfile.coverport — separate file, does NOT modify the original Dockerfile.
    df_content = ctx.get("dockerfile_content")
    df_name = ctx.get("dockerfile_name", "Dockerfile")
    if df_content:
        files.append({
            "path": "Dockerfile.coverport",
            "content": _generate_coverport_dockerfile(df_content, "go", df_name),
        })

    # 4. Tekton Task for collection
    files.append({
        "path": ".tekton/coverport-collect.yaml",
        "content": _generate_tekton_coverport_task(org, repo, dashboard_url),
    })

    # 5. GitHub Actions workflow
    files.append({
        "path": ".github/workflows/coverage-upload.yml",
        "content": _generate_github_actions_coverage(org, repo, "go", dashboard_url),
    })

    # Store context for PR body generation
    files.append({"_ctx": ctx})

    return files


def _patch_go_dockerfile(content: str) -> str:
    """Patch a Go Dockerfile for CoverPort instrumentation.

    All coverage additions are conditional on ENABLE_COVERAGE=true so
    normal builds are completely unaffected.
    """
    lines = content.split("\n")
    result = []
    added_gocoverdir = False
    added_expose = False
    added_enable_coverage_arg = False

    for line in lines:
        stripped = line.strip()

        if "ENABLE_COVERAGE" in stripped:
            added_enable_coverage_arg = True

        # Wrap go build in ENABLE_COVERAGE conditional — adds -tags coverport
        # so the coverport.go build-tagged file is compiled, plus -cover flag
        if "go build" in stripped and "-cover" not in stripped and "ENABLE_COVERAGE" not in stripped:
            indent = line[:len(line) - len(line.lstrip())]
            original_cmd = stripped
            line = (
                f'{indent}RUN if [ "$ENABLE_COVERAGE" = "true" ]; then \\\n'
                f'{indent}  {original_cmd.replace("RUN ", "").replace("run ", "")} -tags coverport -cover -covermode=atomic; \\\n'
                f'{indent}else \\\n'
                f'{indent}  {original_cmd.replace("RUN ", "").replace("run ", "")}; \\\n'
                f'{indent}fi'
            )

        if stripped.startswith("ENV") and "GOCOVERDIR" in stripped:
            added_gocoverdir = True
        if stripped.startswith("EXPOSE") and "53700" in stripped:
            added_expose = True

        result.append(line)

    # Add ENABLE_COVERAGE build arg near top (after FROM)
    if not added_enable_coverage_arg:
        for i, line in enumerate(result):
            if line.strip().startswith("FROM"):
                result.insert(i + 1, 'ARG ENABLE_COVERAGE=false')
                break

    # GOCOVERDIR and EXPOSE only when ENABLE_COVERAGE=true (conditional)
    if not added_gocoverdir or not added_expose:
        for i in range(len(result) - 1, -1, -1):
            s = result[i].strip()
            if s.startswith("CMD") or s.startswith("ENTRYPOINT"):
                conditional_lines = [
                    '# CoverPort: coverage dir + port only when ENABLE_COVERAGE=true',
                    'RUN if [ "$ENABLE_COVERAGE" = "true" ]; then mkdir -p /tmp/covdata; fi',
                ]
                if not added_gocoverdir:
                    conditional_lines.append('ENV GOCOVERDIR=${ENABLE_COVERAGE:+/tmp/covdata}')
                if not added_expose:
                    conditional_lines.append('EXPOSE 53700')
                for j, cl in enumerate(conditional_lines):
                    result.insert(i + j, cl)
                break

    return "\n".join(result)


def _generate_coverport_dockerfile(original_content: str, language: str,
                                    original_name: str = "Dockerfile",
                                    workdir: str = "/app",
                                    pkg_mgr: str = "pip") -> str:
    """Generate Dockerfile.coverport from the original Dockerfile.

    Applies coverage instrumentation to a COPY of the original — the original
    Dockerfile is never modified. Teams build the instrumented image with:
        docker build -f Dockerfile.coverport -t myapp:coverport .
    """
    header = (
        f"# Dockerfile.coverport — CoverPort instrumented build\n"
        f"# Generated from {original_name} — DO NOT edit {original_name}, this is a separate file.\n"
        f"#\n"
        f"# Normal build:       docker build -f {original_name} -t myapp .\n"
        f"# Instrumented build: docker build -f Dockerfile.coverport -t myapp:coverport .\n"
        f"#\n"
    )
    if language == "go":
        patched = _patch_go_dockerfile(original_content)
    else:
        patched = _patch_python_dockerfile(original_content, workdir=workdir, pkg_mgr=pkg_mgr)
    return header + patched


def _generate_python_instrumentation(org: str, repo: str, token: str, dashboard_url: str) -> list[dict]:
    """Generate Python CoverPort instrumentation files."""
    files: list[dict] = []
    ctx = _detect_repo_context(org, repo, token)
    workdir = ctx["workdir"]
    pkg_mgr = ctx["pkg_manager"]

    # 1. Coverage server — clean, linted code
    files.append({
        "path": "coverport/coverage_server.py",
        "content": f'''"""CoverPort coverage server — exposes coverage data via HTTP."""
import http.server
import os
import tempfile
import threading

try:
    import coverage
except ImportError:
    coverage = None  # type: ignore[assignment]

COVERAGE_PORT = int(os.environ.get("COVERAGE_PORT", "53700"))


class CoverageHandler(http.server.BaseHTTPRequestHandler):
    """Serves coverage data collected by coverage.py."""

    def do_GET(self):
        """Handle GET requests for coverage data."""
        if self.path == "/coverage":
            self._serve_coverage()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"CoverPort coverage server ready")

    def _serve_coverage(self):
        """Export and serve current coverage data as LCOV."""
        if coverage is None:
            self._send_error(503, "coverage package not installed")
            return
        cov = coverage.Coverage.current()
        if cov is None:
            self._send_error(404, "No active coverage session")
            return
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=".lcov")
            os.close(fd)
            cov.lcov_report(outfile=tmp_path)
            with open(tmp_path) as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(data.encode())
        except coverage.CoverageException as e:
            self._send_error(500, f"Coverage report failed: {{e}}")
        except OSError as e:
            self._send_error(500, f"File I/O error: {{e}}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _send_error(self, code, message):
        """Send an error response."""
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(message.encode())

    def log_message(self, fmt, *args):
        """Suppress request logs."""


def start():
    """Start coverage server in a background thread (only when ENABLE_COVERAGE=true)."""
    if os.environ.get("ENABLE_COVERAGE", "").lower() != "true":
        return
    server = http.server.HTTPServer(("0.0.0.0", COVERAGE_PORT), CoverageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


# Auto-start when imported — no-op unless ENABLE_COVERAGE=true
start()
''',
    })

    # 2. sitecustomize.py
    coveragerc_path = f"{workdir}/.coveragerc"
    files.append({
        "path": "coverport/sitecustomize.py",
        "content": f'''"""Auto-enable coverage measurement in every Python subprocess."""
import os

if os.environ.get("ENABLE_COVERAGE", "").lower() == "true":
    os.environ.setdefault("COVERAGE_PROCESS_START", "{coveragerc_path}")
    try:
        import coverage
        coverage.process_startup()
    except ImportError:
        pass
''',
    })

    # 3. .coveragerc
    files.append({
        "path": ".coveragerc",
        "content": f'''[run]
branch = True
source = .
parallel = True
omit =
    */test*
    */tests/*
    */conftest.py
    coverport/*

[report]
show_missing = True
precision = 2

[lcov]
output = coverage.lcov
''',
    })

    # 4. Dockerfile.coverport — separate file, does NOT modify original Dockerfile
    # or requirements.txt. The coverport Dockerfile handles pip install coverage.
    df_content = ctx.get("dockerfile_content")
    df_name = ctx.get("dockerfile_name", "Dockerfile")
    if df_content:
        files.append({
            "path": "Dockerfile.coverport",
            "content": _generate_coverport_dockerfile(df_content, "python", df_name, workdir, pkg_mgr),
        })

    # 6. GitHub Actions workflow
    files.append({
        "path": ".github/workflows/coverage-upload.yml",
        "content": _generate_github_actions_coverage(org, repo, "python", dashboard_url),
    })

    # Store context for PR body generation
    files.append({"_ctx": ctx})

    return files


def _patch_python_dockerfile(content: str, workdir: str = "/app", pkg_mgr: str = "pip") -> str:
    """Patch a Python Dockerfile for CoverPort instrumentation.

    All coverage additions are conditional on ENABLE_COVERAGE=true so
    normal builds are completely unaffected. Respects the repo's package
    manager (uv/pip/poetry) and WORKDIR.
    """
    lines = content.split("\n")
    result = []
    added_env = False
    added_copy = False
    added_expose = False
    added_enable_coverage_arg = False

    for line in lines:
        stripped = line.strip()
        if "COVERAGE_PROCESS_START" in stripped:
            added_env = True
        if "coverport/" in stripped and stripped.startswith("COPY"):
            added_copy = True
        if "53700" in stripped and stripped.startswith("EXPOSE"):
            added_expose = True
        if "ENABLE_COVERAGE" in stripped:
            added_enable_coverage_arg = True
        result.append(line)

    if added_env and added_copy:
        return content

    # Add ENABLE_COVERAGE build arg near top (after FROM)
    if not added_enable_coverage_arg:
        for i, line in enumerate(result):
            if line.strip().startswith("FROM"):
                result.insert(i + 1, 'ARG ENABLE_COVERAGE=false')
                break

    # Use the correct install command for the package manager
    install_cmds = {
        "uv": "uv pip install --no-cache coverage>=7.0",
        "pip": "pip install --no-cache-dir coverage>=7.0",
        "poetry": "poetry add --group dev coverage",
        "pipenv": "pipenv install coverage",
    }
    install_cmd = install_cmds.get(pkg_mgr, install_cmds["pip"])

    # All instrumentation lines are conditional on ENABLE_COVERAGE
    insert_lines = []
    insert_lines.append("# CoverPort: runtime coverage instrumentation (opt-in via ENABLE_COVERAGE=true)")
    if not added_copy:
        insert_lines.append(f"COPY coverport/ {workdir}/coverport/")
        insert_lines.append(f'RUN if [ "$ENABLE_COVERAGE" = "true" ]; then {install_cmd}; fi')
    if not added_env:
        insert_lines.append(f'ENV ENABLE_COVERAGE=${{ENABLE_COVERAGE}}')
        insert_lines.append(f'RUN if [ "$ENABLE_COVERAGE" = "true" ]; then \\')
        insert_lines.append(f'  echo "COVERAGE_PROCESS_START={workdir}/.coveragerc" >> /etc/environment; fi')
        insert_lines.append(f'ENV COVERAGE_PROCESS_START="${{ENABLE_COVERAGE:+{workdir}/.coveragerc}}"')
        insert_lines.append(f'ENV PYTHONPATH="${{ENABLE_COVERAGE:+{workdir}/coverport}}"')
        insert_lines.append(f'ENV COVERAGE_PORT="${{ENABLE_COVERAGE:+53700}}"')
    if not added_expose:
        insert_lines.append("EXPOSE 53700")

    if insert_lines:
        for i in range(len(result) - 1, -1, -1):
            s = result[i].strip()
            if s.startswith("CMD") or s.startswith("ENTRYPOINT"):
                for j, il in enumerate(insert_lines):
                    result.insert(i + j, il)
                break

    return "\n".join(result)


def _generate_tekton_coverport_task(org: str, repo: str, dashboard_url: str) -> str:
    """Generate a Tekton Task for collecting CoverPort runtime coverage.

    Uses the CoverPort CLI (coverport collect) for pod discovery and collection.
    """
    safe_dashboard = dashboard_url.rstrip("/")
    return f"""# CoverPort Coverage Collection — Tekton Task
# Run this task AFTER your e2e/integration tests as a `finally` step.
# Uses the CoverPort CLI for automated pod discovery and coverage collection.
apiVersion: tekton.dev/v1
kind: Task
metadata:
  name: coverport-collect-{repo}
  labels:
    app.kubernetes.io/part-of: qualityflow
spec:
  description: Collect CoverPort runtime coverage from {org}/{repo} pods
  params:
    - name: NAMESPACE
      description: Namespace where instrumented pods run
      type: string
      default: "{repo}"
    - name: LABEL_SELECTOR
      description: Label selector for target pods
      type: string
    - name: SNAPSHOT
      description: Konflux Snapshot JSON (alternative to LABEL_SELECTOR for Konflux CI)
      type: string
      default: ""
    - name: DASHBOARD_URL
      description: QualityFlow dashboard URL
      type: string
      default: "{safe_dashboard}"
    - name: QUALITYFLOW_API_KEY
      description: API key for QualityFlow dashboard
      type: string
      default: ""
  steps:
    - name: collect
      image: ghcr.io/konflux-ci/coverport/cli:latest
      script: |
        #!/usr/bin/env bash
        set -euo pipefail
        NAMESPACE="$(params.NAMESPACE)"
        SELECTOR="$(params.LABEL_SELECTOR)"
        SNAPSHOT="$(params.SNAPSHOT)"
        API_KEY="$(params.QUALITYFLOW_API_KEY)"
        DASHBOARD="$(params.DASHBOARD_URL)"
        OUTDIR="/tmp/coverport-output"

        if [ -n "$SNAPSHOT" ]; then
          echo "Collecting via Konflux Snapshot..."
          coverport collect --snapshot="$SNAPSHOT" --output="$OUTDIR"
        else
          echo "Collecting: namespace=$NAMESPACE selector=$SELECTOR"
          coverport collect -n "$NAMESPACE" --label-selector="$SELECTOR" --output="$OUTDIR"
        fi

        if [ -n "$API_KEY" ] && [ -n "$DASHBOARD" ]; then
          for f in "$OUTDIR"/*; do
            [ -f "$f" ] || continue
            echo "Uploading $(basename "$f")..."
            curl -s -X POST \\
              -H "Content-Type: application/octet-stream" \\
              -H "X-API-Key: $API_KEY" \\
              --data-binary @"$f" \\
              "$DASHBOARD/api/coverage/upload?org={org}&repo={repo}&commit=runtime-$(date +%s)&type=product"
          done
          echo "Uploaded to $DASHBOARD"
        else
          echo "Coverage saved to $OUTDIR (set QUALITYFLOW_API_KEY + DASHBOARD_URL to auto-upload)"
          ls -la "$OUTDIR"
        fi
"""


def _generate_github_actions_coverage(org: str, repo: str, language: str, dashboard_url: str) -> str:
    """Generate a GitHub Actions workflow for coverage collection.

    Uses proper ${{...}} escaping (double braces for Python f-string).
    No -k/--insecure flags — TLS verification is always enabled.
    Upload step only runs if coverage file exists.
    """
    safe_dashboard = dashboard_url.rstrip("/")

    if language == "go":
        # Go: unit test coverage + instrumented image build + CLI collection
        return (
            "# Auto-generated by QualityFlow Coverage Onboarding\n"
            "# Unit test coverage — go test -coverprofile (runs every push/PR)\n"
            "name: Coverage\n"
            "\n"
            "on:\n"
            "  push:\n"
            "    branches: [main, master]\n"
            "  pull_request:\n"
            "    branches: [main, master]\n"
            "  workflow_dispatch:\n"
            "    inputs:\n"
            "      label_selector:\n"
            "        description: 'Pod label selector for runtime coverage collection'\n"
            "        required: true\n"
            "        type: string\n"
            "      namespace:\n"
            "        description: 'Kubernetes namespace'\n"
            "        required: true\n"
            "        type: string\n"
            "\n"
            "jobs:\n"
            "  unit-test-coverage:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-go@v5\n"
            "        with:\n"
            '          go-version: "1.22"\n'
            "\n"
            "      - name: Run tests with coverage\n"
            "        run: go test -coverprofile=coverage.out -covermode=atomic ./...\n"
            "\n"
            "      - name: Upload coverage to QualityFlow\n"
            "        if: hashFiles('coverage.out') != ''\n"
            "        env:\n"
            "          QUALITYFLOW_API_KEY: ${{ secrets.QUALITYFLOW_API_KEY }}\n"
            "        run: |\n"
            "          curl -s -X POST \\\n"
            '            -H "Content-Type: text/plain" \\\n'
            '            -H "X-API-Key: $QUALITYFLOW_API_KEY" \\\n'
            "            --data-binary @coverage.out \\\n"
            f'            "{safe_dashboard}/api/coverage/upload?org={org}&repo={repo}'
            '&commit=${{ github.sha }}&branch=${{ github.ref_name }}"\n'
            "\n"
            "  coverport-build:\n"
            "    runs-on: ubuntu-latest\n"
            "    if: github.event_name == 'push'\n"
            "    permissions:\n"
            "      packages: write\n"
            "    env:\n"
            "      IMAGE_PREFIX: ghcr.io/${{ github.repository }}\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "\n"
            "      - name: Log in to container registry\n"
            "        uses: docker/login-action@v3\n"
            "        with:\n"
            "          registry: ghcr.io\n"
            "          username: ${{ github.actor }}\n"
            "          password: ${{ secrets.GITHUB_TOKEN }}\n"
            "\n"
            "      - name: Build instrumented image\n"
            "        run: |\n"
            "          docker build \\\n"
            "            -f Dockerfile.coverport \\\n"
            "            -t $IMAGE_PREFIX:coverport-${{ github.sha }} \\\n"
            "            -t $IMAGE_PREFIX:coverport-latest \\\n"
            "            .\n"
            "\n"
            "      - name: Push instrumented images\n"
            "        run: |\n"
            "          docker push $IMAGE_PREFIX:coverport-${{ github.sha }}\n"
            "          docker push $IMAGE_PREFIX:coverport-latest\n"
            "\n"
            "  coverport-collect:\n"
            "    runs-on: ubuntu-latest\n"
            "    if: github.event_name == 'workflow_dispatch'\n"
            "    steps:\n"
            "      - uses: actions/setup-go@v5\n"
            "        with:\n"
            '          go-version: "1.24"\n'
            "\n"
            "      - name: Install CoverPort CLI\n"
            "        run: go install github.com/konflux-ci/coverport/cli@latest\n"
            "\n"
            "      - name: Collect runtime coverage\n"
            "        run: |\n"
            '          coverport collect \\\n'
            '            -n "${{ inputs.namespace }}" \\\n'
            '            --label-selector="${{ inputs.label_selector }}" \\\n'
            '            --output=./coverage-output\n'
            "\n"
            "      - name: Upload to QualityFlow\n"
            "        env:\n"
            "          QUALITYFLOW_API_KEY: ${{ secrets.QUALITYFLOW_API_KEY }}\n"
            "        run: |\n"
            "          for f in ./coverage-output/*; do\n"
            '            [ -f "$f" ] || continue\n'
            '            curl -s -X POST \\\n'
            '              -H "Content-Type: application/octet-stream" \\\n'
            '              -H "X-API-Key: $QUALITYFLOW_API_KEY" \\\n'
            '              --data-binary @"$f" \\\n'
            f'              "{safe_dashboard}/api/coverage/upload?org={org}&repo={repo}'
            '&commit=runtime-${{ github.run_id }}&type=product"\n'
            "          done\n"
        )
    else:
        # Python: test coverage upload
        return (
            "# Auto-generated by QualityFlow Coverage Onboarding\n"
            "# Test coverage — pytest + coverage.py (runs every push/PR)\n"
            "name: Coverage\n"
            "\n"
            "on:\n"
            "  push:\n"
            "    branches: [main, master]\n"
            "  pull_request:\n"
            "    branches: [main, master]\n"
            "\n"
            "jobs:\n"
            "  test-coverage:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-python@v5\n"
            "        with:\n"
            '          python-version: "3.12"\n'
            "\n"
            "      - name: Install dependencies\n"
            "        run: |\n"
            "          pip install -r requirements.txt 2>/dev/null || pip install . 2>/dev/null || true\n"
            "          pip install coverage\n"
            "\n"
            "      - name: Run tests with coverage\n"
            "        run: |\n"
            "          coverage run -m pytest || true\n"
            "          coverage lcov -o coverage.lcov || true\n"
            "\n"
            "      - name: Upload coverage to QualityFlow\n"
            "        if: hashFiles('coverage.lcov') != ''\n"
            "        env:\n"
            "          QUALITYFLOW_API_KEY: ${{ secrets.QUALITYFLOW_API_KEY }}\n"
            "        run: |\n"
            "          curl -s -X POST \\\n"
            '            -H "Content-Type: text/plain" \\\n'
            '            -H "X-API-Key: $QUALITYFLOW_API_KEY" \\\n'
            "            --data-binary @coverage.lcov \\\n"
            f'            "{safe_dashboard}/api/coverage/upload?org={org}&repo={repo}'
            '&commit=${{ github.sha }}&branch=${{ github.ref_name }}"\n'
        )


def _fill_pr_template(template: str, org: str, repo: str, language: str,
                      gen_files: list[dict], dashboard_url: str) -> str:
    """Fill in a repo's PR template with coverage onboarding content."""
    body = template

    # Common replacements for standard PR template sections
    replacements = {
        # "What this PR does / why we need it" section
        "##### What this PR does / why we need it:": (
            "##### What this PR does / why we need it:\n\n"
            f"Adds CoverPort coverage instrumentation ({language}) to enable automated "
            f"code coverage collection and reporting via the QualityFlow dashboard.\n\n"
            "**Files added/modified:**\n" +
            "\n".join(f"- `{f['path']}`" for f in gen_files)
        ),
        # "Which issue(s) this PR fixes" section
        "##### Which issue(s) this PR fixes:": (
            "##### Which issue(s) this PR fixes:\n\n"
            "N/A — infrastructure/tooling change"
        ),
        # "Special notes for reviewer" section
        "##### Special notes for reviewer:": (
            "##### Special notes for reviewer:\n\n"
            "This is an automated PR from QualityFlow coverage onboarding. "
            "All coverage instrumentation is **opt-in** — your original Dockerfile is not modified. "
            "Build the instrumented image with: `docker build -f Dockerfile.coverport .`\n\n"
            f"Dashboard: {dashboard_url}"
        ),
        # Jira ticket section
        "##### jira-ticket:": "##### jira-ticket:\n",
    }

    for marker, replacement in replacements.items():
        if marker in body:
            # Replace the marker line and any placeholder text after it
            # Find the marker and the next section marker (next ##### line)
            idx = body.index(marker)
            next_section = body.find("\n##### ", idx + len(marker))
            if next_section == -1:
                body = body[:idx] + replacement
            else:
                body = body[:idx] + replacement + "\n\n" + body[next_section + 1:]

    # If template didn't have recognizable sections, append our content
    if all(marker not in template for marker in replacements):
        body += "\n\n" + _build_default_pr_body(org, repo, language, gen_files, dashboard_url)

    return body


def _build_default_pr_body(org: str, repo: str, language: str,
                           gen_files: list[dict], dashboard_url: str) -> str:
    """Build a default PR body when no PR template exists."""
    file_table = "| File | Purpose |\n|------|---------|"
    for f in gen_files:
        path = f["path"]
        if "coverage-upload" in path:
            desc = "GitHub Actions workflow — uploads test coverage"
        elif "coverport-collect" in path:
            desc = "Tekton Task — collects runtime coverage from pods after e2e tests"
        elif "main.go" in path or "go.mod" in path:
            desc = "CoverPort instrumentation — adds runtime coverage (opt-in via ENABLE_COVERAGE)"
        elif "coverage_server" in path:
            desc = "Coverage HTTP server — exposes coverage data on port 53700"
        elif "sitecustomize" in path:
            desc = "Auto-enables coverage.py in subprocesses"
        elif "coveragerc" in path:
            desc = "Coverage.py configuration (branch coverage, omit patterns)"
        elif "requirements" in path:
            desc = "Adds coverage.py dependency"
        elif path == "Dockerfile.coverport":
            desc = "Separate Dockerfile for instrumented builds (original Dockerfile untouched)"
        elif "Dockerfile" in path or "Containerfile" in path:
            desc = "Dockerfile patch — coverage build arg (opt-in, no effect on normal builds)"
        else:
            desc = "Instrumentation file"
        file_table += f"\n| `{path}` | {desc} |"

    return f"""## What this PR does / why we need it

Adds CoverPort coverage instrumentation ({language}) for automated code coverage
collection and reporting via the QualityFlow dashboard.

All coverage instrumentation is **opt-in** — your original Dockerfile is not modified.
A separate `Dockerfile.coverport` is provided for instrumented builds.

### Files

{file_table}

### Setup after merge

1. Add `QUALITYFLOW_API_KEY` to repository secrets (Settings > Secrets > Actions)
2. Unit test coverage uploads automatically on every push
3. For runtime/e2e coverage: build and deploy with coverage enabled (see options below)

### Coverage collection options

**Option A — CoverPort CLI (recommended)**

Install the CLI and collect from any environment with cluster access:
```bash
go install github.com/konflux-ci/coverport/cli@latest
coverport collect --label-selector=app=myservice --output=./coverage
```
For Konflux CI, use `coverport collect --snapshot="$SNAPSHOT"` in a Tekton `finally` task.

**Option B — Embedded server**

Build with `Dockerfile.coverport`, deploy to test cluster, then collect via the
Tekton task in `.tekton/coverport-collect.yaml` (add as a `finally` step in your pipeline).

### Dashboard

Coverage data appears at: [{dashboard_url}]({dashboard_url})

---
*Auto-generated by QualityFlow coverage onboarding*
"""


def _save_onboarding_state(org: str, repo: str, state: dict) -> None:
    """Save onboarding state for a repo."""
    repo_dir = _coverage_repo_dir(org, repo)
    repo_dir.mkdir(parents=True, exist_ok=True)
    # Whole-document replace, but through the same _yaml_lock sidecar the other
    # writer of this file (list_onboarding's PR-state refresh) takes, so the two
    # cannot interleave a read-modify-write with a full overwrite. [D01-09]
    _atomic_yaml_update(repo_dir / "onboarding.yaml", lambda _cur: state)


def _load_onboarding_state(org: str, repo: str) -> dict | None:
    """Load onboarding state for a repo."""
    state_file = _coverage_repo_dir(org, repo) / "onboarding.yaml"
    if not state_file.exists():
        return None
    try:
        return yaml.safe_load(state_file.read_text())
    except Exception:
        return None


@app.get("/api/coverage/detect-language")
def detect_language(org: str, repo: str):
    """Detect the primary language of a GitHub repo (works for public repos without token)."""
    if not re.match(r"^[a-zA-Z0-9_.-]+$", org) or not re.match(r"^[a-zA-Z0-9_.-]+$", repo):
        raise HTTPException(400, "Invalid org or repo name")
    try:
        lang = _github_detect_language(org, repo, _GITHUB_TOKEN)
        supported = lang in ("go", "python")
        desc = {
            "go": "Will add CoverPort Go instrumentation + GitHub Actions workflow",
            "python": "Will add coverage.py instrumentation + GitHub Actions workflow",
        }
        return {
            "language": lang,
            "supported": supported,
            "description": desc.get(lang, f"Language '{lang}' not supported for auto-onboarding (Go and Python only)"),
        }
    except Exception as e:
        raise HTTPException(502, f"Could not detect language: {e}")


@app.post("/api/coverage/onboard")
async def onboard_coverage(request: Request, x_api_key: str = Header(default="")):
    """One-button coverage onboarding: detect language, generate instrumentation, create PR.

    JSON body:
        org: GitHub org (required)
        repo: Repository name (required)
        github_token: User's GitHub PAT (optional, uses server token if not provided)
        dashboard_url: QualityFlow dashboard URL (optional; must match
            QUALITYFLOW_BASE_URL, which is where the value actually comes from)
    """
    _check_rate_limit(request)
    await _check_identity(request, x_api_key)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")

    # A user-supplied GitHub PAT is a GitHub credential, never a dashboard one:
    # it must not stand in for the API key (SEC-01-F1 auth bypass).
    user_gh_token = body.get("github_token", "").strip()

    # Use user's GitHub token if provided, otherwise fall back to server token
    token = user_gh_token or _GITHUB_TOKEN
    if not token:
        raise HTTPException(503, "No GitHub token available. Provide one in User Settings or configure GITHUB_PERSONAL_ACCESS_TOKEN on the server.")

    org = body.get("org", "").strip()
    repo_name = body.get("repo", "").strip()
    if not org or not repo_name:
        raise HTTPException(400, "Required fields: org, repo")

    # Dashboard URL: the generated workflow POSTs the repo's QUALITYFLOW_API_KEY
    # here, so a body- or Host-derived value would redirect that secret to
    # whoever asked. Operator-configured only (503 when unset), exactly as
    # bulk_onboard does; a body value is accepted only when it agrees with it.
    dashboard_url = _key_carrying_base_url()
    body_url = body.get("dashboard_url", "").strip()
    if body_url and (urllib.parse.urlsplit(body_url).netloc
                     != urllib.parse.urlsplit(dashboard_url).netloc):
        raise HTTPException(400, "dashboard_url does not match QUALITYFLOW_BASE_URL")

    # Optional: specific components to instrument (e.g. ["cmd/api-server"])
    components = body.get("components", None)
    force = body.get("force", False)

    # Check if already onboarded (skip if force=true)
    existing = _load_onboarding_state(org, repo_name)
    if existing and existing.get("status") == "pr_created" and not force:
        return {
            "status": "already_onboarded",
            "pr": existing.get("pr"),
            "language": existing.get("language"),
            "message": f"Onboarding PR already exists: {existing.get('pr', {}).get('url', '')}",
        }

    # Step 1: Detect language
    language = _github_detect_language(org, repo_name, token)
    if language not in ("go", "python"):
        raise HTTPException(
            400,
            f"Unsupported language: {language}. Currently supports Go and Python.",
        )

    # Step 2: Generate instrumentation files
    if language == "go":
        gen_files = _generate_go_instrumentation(org, repo_name, token, dashboard_url, components=components)
    else:
        gen_files = _generate_python_instrumentation(org, repo_name, token, dashboard_url)

    if not gen_files:
        raise HTTPException(400, "Could not generate instrumentation files. Check repo structure.")

    # Step 3: Create PR via GitHub API
    default_branch = _github_get_default_branch(org, repo_name, token)
    pr_branch = "qualityflow/coverage-onboarding"

    # Resolve fork or direct push
    try:
        gh_user = _github_get_user(token)
        logger.info("Onboard: authenticated as GitHub user '%s'", gh_user)
    except Exception as e:
        logger.error("Onboard: failed to get GitHub user: %s", e)
        raise HTTPException(502, f"GitHub token is invalid or expired. Check your token in User Settings.")
    push_repo = _github_resolve_fork(f"{org}/{repo_name}", token)
    logger.info("Onboard: push_repo=%s, default_branch=%s, files=%d", push_repo, default_branch, len(gen_files))

    # Get base commit
    try:
        base_ref = _github_api(
            "GET",
            f"https://api.github.com/repos/{push_repo}/git/ref/heads/{default_branch}",
            token,
        )
    except RuntimeError as e:
        logger.error("Failed to get base ref from %s: %s", push_repo, e)
        raise HTTPException(502, f"Cannot access repository {push_repo}. Fork may still be initializing — try again in 30 seconds.")
    base_sha = base_ref["object"]["sha"]
    base_commit = _github_api(
        "GET",
        f"https://api.github.com/repos/{push_repo}/git/commits/{base_sha}",
        token,
    )
    base_tree_sha = base_commit["tree"]["sha"]

    # Create branch
    _github_create_branch(push_repo, pr_branch, base_sha, token)

    # Extract repo context from generated files (appended by generators)
    repo_ctx = {}
    actual_files = []
    for f in gen_files:
        if "_ctx" in f:
            repo_ctx = f["_ctx"]
        else:
            actual_files.append(f)
    gen_files = actual_files

    # Create tree + commit
    try:
        tree_sha = _github_create_tree(push_repo, base_tree_sha, gen_files, token)
    except RuntimeError as e:
        logger.error("Failed to create tree on %s: %s", push_repo, e)
        raise HTTPException(502, f"Cannot create files on {push_repo}. Check that your GitHub token has 'repo' scope and try again.")

    # Build commit message — include DCO signoff if repo requires it
    file_list = "\n".join(f"- {f['path']}" for f in gen_files)
    commit_msg = (
        f"Add CoverPort coverage instrumentation ({language})\n\n"
        f"Auto-generated by QualityFlow coverage onboarding.\n\n"
        f"Files added/modified:\n{file_list}\n"
    )
    if repo_ctx.get("needs_dco"):
        # Add DCO signoff line
        commit_msg += f"\nSigned-off-by: {gh_user} <{gh_user}@users.noreply.github.com>\n"

    commit_sha = _github_create_commit(push_repo, commit_msg, tree_sha, base_sha, token)
    _github_update_ref(push_repo, pr_branch, commit_sha, token)

    # Create PR
    head_ref = pr_branch
    if push_repo != f"{org}/{repo_name}":
        head_ref = f"{push_repo.split('/')[0]}:{pr_branch}"

    # Build PR body — fill repo's PR template if one exists
    pr_template = repo_ctx.get("pr_template")
    if pr_template:
        pr_body = _fill_pr_template(pr_template, org, repo_name, language, gen_files, dashboard_url)
    else:
        pr_body = _build_default_pr_body(org, repo_name, language, gen_files, dashboard_url)

    pr_title = f"Add CoverPort coverage instrumentation ({language})"

    pr_info = _github_create_pr(
        f"{org}/{repo_name}",
        head_ref,
        default_branch,
        pr_title,
        pr_body,
        token,
    )

    # Save onboarding state
    onboarding_state = {
        "org": org,
        "repo": repo_name,
        "language": language,
        "status": "pr_created",
        "pr": pr_info,
        "dashboard_url": dashboard_url,
        "files_generated": [f["path"] for f in gen_files],
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _save_onboarding_state(org, repo_name, onboarding_state)

    logger.info("Coverage onboarding PR created: %s/%s (%s) — %s",
                org, repo_name, language, pr_info.get("url", ""))

    return {
        "status": "pr_created",
        "org": org,
        "repo": repo_name,
        "language": language,
        "pr": pr_info,
        "files": [f["path"] for f in gen_files],
        "dashboard_url": dashboard_url,
        "next_step": "Add QUALITYFLOW_API_KEY to repo secrets after PR is merged",
    }


@app.get("/api/coverage/onboarding")
def list_onboarding():
    """List all repos with onboarding state, including PR status refresh."""
    results = []
    if not COVERAGE_DIR.is_dir():
        return {"repos": results}

    for org_dir in sorted(COVERAGE_DIR.iterdir()):
        if not org_dir.is_dir():
            continue
        for repo_dir in sorted(org_dir.iterdir()):
            state_file = repo_dir / "onboarding.yaml"
            if not state_file.exists():
                continue
            try:
                state = yaml.safe_load(state_file.read_text()) or {}
            except Exception:
                continue

            # Refresh PR state from GitHub if token available
            pr = state.get("pr", {})
            if pr.get("url") and _GITHUB_TOKEN and pr.get("number"):
                try:
                    org = state.get("org", org_dir.name)
                    repo_name = state.get("repo", repo_dir.name)
                    gh_pr = _github_api(
                        "GET",
                        f"https://api.github.com/repos/{org}/{repo_name}/pulls/{pr['number']}",
                        _GITHUB_TOKEN,
                    )
                    new_state = "merged" if gh_pr.get("merged") else gh_pr.get("state", "open")
                    if new_state != pr.get("state"):
                        pr["state"] = new_state
                        state["pr"] = pr
                        status = {"merged": "merged", "closed": "pr_closed"}.get(new_state)
                        if status:
                            state["status"] = status

                        # Locked read-modify-write, and the update is applied to
                        # the doc as it is on disk *now* rather than to `state`
                        # read above — an onboarding POST that landed in between
                        # keeps its fields instead of being reverted. [D01-09]
                        def _apply_pr(cur, _new=new_state, _status=status):
                            cur = cur if isinstance(cur, dict) else {}
                            cur["pr"] = {**(cur.get("pr") or {}), "state": _new}
                            if _status:
                                cur["status"] = _status
                            return cur
                        _atomic_yaml_update(state_file, _apply_pr)
                except Exception:
                    pass

            # Check if repo has started sending coverage data
            has_data = (repo_dir / "latest.yaml").exists()
            state["receiving_data"] = has_data
            if has_data and state.get("status") == "merged":
                state["status"] = "active"

            results.append(state)

    return {"repos": results}


@app.get("/api/coverage/repos")
def get_coverage_repos():
    """List all repos configured for coverage tracking."""
    repos = _get_coverage_repos_config()
    for r in repos:
        local = _load_latest_coverage(r.get("org", ""), r.get("repo", ""))
        r["has_local_data"] = local is not None
        r["effective_source"] = "direct" if local else "none"
    return {"repos": repos}


@app.get("/api/coverage/{service}/{org}/{repo}")
def get_coverage_summary(service: str, org: str, repo: str):
    """Get coverage summary from direct upload data."""
    local = _load_latest_coverage(org, repo)
    if local:
        return {
            "totals": local["totals"],
            "commit": local.get("commit"),
            "branch": local.get("branch"),
            "timestamp": local.get("timestamp"),
            "_source": "direct",
        }
    sonar = _fetch_sonarcloud_coverage(service, org, repo)
    if sonar:
        return sonar
    codecov = _fetch_codecov_coverage(service, org, repo)
    if codecov:
        return codecov
    raise HTTPException(404, f"No coverage data for {org}/{repo}. Upload via POST /api/coverage/upload, or onboard the repo to CoverPort (SonarCloud) or Codecov")


@app.get("/api/coverage/{service}/{org}/{repo}/flags")
def get_coverage_flags(service: str, org: str, repo: str):
    """Get coverage breakdown by flag. Returns empty — flags are tracked per-upload."""
    return {"results": [], "_source": "direct"}


@app.get("/api/coverage/{service}/{org}/{repo}/trend")
def get_coverage_trend(service: str, org: str, repo: str, interval: str = "30d"):
    """Get coverage trend from upload history."""
    history = _load_coverage_history(org, repo)
    if history:
        return {
            "results": [
                {
                    "timestamp": h.get("timestamp"),
                    "coverage": h["totals"]["coverage"],
                    "commit": h.get("commit"),
                    "branch": h.get("branch"),
                }
                for h in history
            ],
            "_source": "direct",
        }
    return {"results": [], "_source": "direct"}


@app.get("/api/coverage/{service}/{org}/{repo}/tree")
def get_coverage_tree(service: str, org: str, repo: str, path: str = "", depth: int = 2):
    """Get file/directory coverage tree from direct upload data."""
    local = _load_latest_coverage(org, repo)
    if local and local.get("files"):
        tree = _build_coverage_tree(local["files"])
        if path:
            parts = path.strip("/").split("/")
            for part in parts:
                found = None
                for item in tree:
                    if item.get("name") == part and item.get("children"):
                        found = item["children"]
                        break
                if found is not None:
                    tree = found
                else:
                    tree = []
                    break
        return {"results": tree, "_source": "direct"}
    return {"results": [], "_source": "direct"}


@app.get("/api/coverage/{service}/{org}/{repo}/commits")
def get_coverage_commits(service: str, org: str, repo: str, branch: str = "", page_size: int = 5):
    """Get recent commits with coverage from upload history."""
    page_size = max(1, min(page_size, 25))
    history = _load_coverage_history(org, repo)
    if history:
        if branch:
            history = [h for h in history if h.get("branch") == branch]
        results = [
            {
                "commitid": h.get("commit"),
                "branch": h.get("branch"),
                "timestamp": h.get("timestamp"),
                "totals": h.get("totals"),
            }
            for h in history[:page_size]
        ]
        return {"results": results, "_source": "direct"}
    return {"results": [], "_source": "direct"}


@app.get("/api/coverage/status")
def get_coverage_status():
    """Check coverage integration status."""
    local_repos = 0
    if COVERAGE_DIR.is_dir():
        for org_dir in COVERAGE_DIR.iterdir():
            if org_dir.is_dir():
                for repo_dir in org_dir.iterdir():
                    if (repo_dir / "latest.yaml").exists():
                        local_repos += 1

    return {
        "configured": local_repos > 0,
        "repos_with_data": local_repos,
        "storage": str(COVERAGE_DIR),
        "upload_endpoint": "POST /api/coverage/upload",
    }


# ---------------------------------------------------------------------------
# Static UI
# ---------------------------------------------------------------------------

_ui_html_cache: tuple[float, str] = (0.0, "")
_UI_CACHE_TTL = 60  # seconds — re-read HTML from disk every minute


@app.get("/vendor/{path:path}")
def serve_vendor(path: str):
    """Serve vendored frontend assets (Tailwind CSS, fonts) baked into the image."""
    base = (ROOT / "ui" / "vendor").resolve()
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise HTTPException(404, "Not found")
    if not target.is_file():
        raise HTTPException(404, "Not found")
    ctype = {".css": "text/css", ".woff2": "font/woff2", ".woff": "font/woff",
             ".js": "text/javascript", ".svg": "image/svg+xml"}.get(target.suffix, "application/octet-stream")
    return FileResponse(str(target), media_type=ctype)


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    """Serve the single-page dashboard (cached in memory)."""
    global _ui_html_cache
    html_path = ROOT / "ui" / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>UI not found</h1><p>Missing ui/index.html</p>", 404)
    now = time.time()
    if now - _ui_html_cache[0] > _UI_CACHE_TTL:
        _ui_html_cache = (now, html_path.read_text())
    return HTMLResponse(_ui_html_cache[1])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="QualityFlow Dashboard")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8420")), help="Port (default: 8420, env PORT)")
    parser.add_argument("--host", default=os.environ.get("QF_HOST", "0.0.0.0"), help="Host (default: 0.0.0.0, env QF_HOST)")
    # ponytail: --no-browser is now a no-op (container runtime has no browser to open); kept so existing launch commands don't break
    parser.add_argument("--no-browser", action="store_true", help="No-op (kept for compatibility)")
    args = parser.parse_args()

    uvicorn.run(
        app, host=args.host, port=args.port, log_level="info",
        # log_config=None: keep _setup_logging()'s JSON handlers on
        # uvicorn.access/uvicorn.error instead of uvicorn's plain-text defaults.
        log_config=None,
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("QF_FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )


if __name__ == "__main__":
    main()
