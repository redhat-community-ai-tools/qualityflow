"""A ticket's pull request, handled the same way by the dashboard (ui.py: Pull
PR comments, Request changes, Push to PR) and by the headless review loop
(`pipeline_runner.py review-loop`): the review comments people leave on it,
the reviewer-notes queue a refine reads them from, the approval a refine
invalidates, and a commit on top of the PR's own branch.

Stdlib and PyYAML only, no FastAPI, so the runner can import it. It holds no
credentials: callers pass the token.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

API = "https://api.github.com"
# Every commit QualityFlow puts on a PR branch starts with this (Push to PR,
# /push-pr, the review loop). The review loop leaves a branch alone unless its
# head commit is one: anything else is someone's commit it must not build over.
COMMIT_PREFIX = "QualityFlow:"
# QualityFlow's own PR comments (the /fix-pr report, the review loop's summary)
# carry a marker starting like this; they are never read back as a review.
MARKER = "<!-- qualityflow:"


# --- files -----------------------------------------------------------------

class TextTimestampLoader(yaml.SafeLoader):
    """safe_load, except an unquoted timestamp stays the string it was written as.

    State files are also written by agents, by hand: an import run wrote
    `timestamp: 2026-10-08T05:45:33Z` to approvals.yaml, safe_load made it a
    datetime, and sorting it against the dashboard's own ISO strings 500'd
    /api/activity for every ticket. Every reader here expects strings."""


TextTimestampLoader.yaml_implicit_resolvers = {
    first: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def read_yaml(path) -> dict:
    """Read a YAML file, return empty dict on failure.

    Parseable-but-wrong-shaped YAML (a top-level list, a bare string) counts as
    failure: every caller indexes the result like a mapping, so returning the
    list only moves the crash one line down."""
    try:
        data = yaml.load(Path(path).read_text(), Loader=TextTimestampLoader)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_text(path, text: str) -> None:
    """Write via a sibling temp file + os.replace, so no reader ever sees half
    a file. ui.py passes its own writer, which also drops its read caches."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_yaml(path, data, write=write_text) -> None:
    write(Path(path), yaml.dump(data, default_flow_style=False, sort_keys=False))


@contextlib.contextmanager
def file_lock(path):
    """Exclusive lock on a `.lock` sidecar next to `path`.

    A sidecar rather than flock on the data file itself: the data file gets
    replaced, so a lock held on it protects nothing. Every writer of the same
    file shares it, in the dashboard and in the review loop's process alike."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(path.suffix + ".lock"), "w") as lock_fd:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)


# --- reviewer notes ----------------------------------------------------------

def notes_path(outputs, jira_id: str, doc: str) -> Path:
    """Reviewer notes queued for the next refine of `doc` (stp/std): several
    people add theirs (Add note, Pull PR comments, the review loop), and one
    refine applies them all."""
    return Path(outputs) / jira_id / "reviews" / f"{jira_id}_{doc}_notes_pending.md"


def feedback_path(outputs, jira_id: str, doc: str) -> Path:
    """The notes file `/refine-{doc} --address-findings` reads."""
    return Path(outputs) / jira_id / "reviews" / f"{jira_id}_{doc}_feedback.md"


def note_block(who: str, text: str) -> str:
    return f"<!-- {who} {datetime.now(timezone.utc).isoformat(timespec='seconds')} -->\n{text.strip()}\n"


def append_note(path, who: str, text: str, write=write_text) -> None:
    path = Path(path)
    with file_lock(path):
        prior = path.read_text(errors="replace") if path.exists() else ""
        write(path, prior + ("\n" if prior else "") + note_block(who, text))


_NOTE_HEADER_RE = re.compile(r"^<!-- (.+?) (\d{4}-\d\d-\d\dT[^ ]+) -->$", re.M)


def read_notes(path) -> list[dict]:
    path = Path(path)
    text = path.read_text(errors="replace") if path.exists() else ""
    heads = list(_NOTE_HEADER_RE.finditer(text))
    return [{"who": h.group(1), "at": h.group(2),
             "text": text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()}
            for i, h in enumerate(heads)]


def take_notes(pending, feedback, extra: str = "", write=write_text) -> str:
    """Hand every queued note, plus `extra` (one more note_block), to the
    refine: write them to `feedback` and empty the queue. With nothing queued
    the feedback file is removed, so an earlier request's notes are never
    re-applied. Returns what was handed over, for requeue_notes."""
    pending, feedback = Path(pending), Path(feedback)
    with file_lock(pending):
        queued = pending.read_text(errors="replace").strip() if pending.exists() else ""
        if extra.strip():
            queued += ("\n\n" if queued else "") + extra.strip()
        if queued:
            feedback.parent.mkdir(parents=True, exist_ok=True)
            write(feedback, f"<!-- Reviewer notes -->\n{queued}\n")
        else:
            feedback.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
    return queued


def requeue_notes(pending, queued: str, write=write_text) -> None:
    """Put the notes take_notes handed to a refine that then failed back at
    the front of the queue, ahead of any added meanwhile."""
    if not queued:
        return
    pending = Path(pending)
    with file_lock(pending):
        later = pending.read_text(errors="replace").strip() if pending.exists() else ""
        write(pending, queued + ("\n\n" + later if later else "") + "\n")


# --- approval gate -----------------------------------------------------------

def read_approvals(path) -> dict:
    """Decisions sit at the top level (ui.py and `state.py approve` write them
    there); a file written by hand from older docs nests them under
    `approvals:`. Both count, the top level winning: reading only one shape
    left a hand-written approval invisible to the dashboard while the CLI gate
    passed, and a dashboard approval invisible to the CLI."""
    doc = read_yaml(path)
    wrapped = doc.get("approvals")
    merged = dict(wrapped) if isinstance(wrapped, dict) else {}
    merged.update({k: v for k, v in doc.items() if k != "approvals"})
    return merged


def drop_gate_decision(path, doc: str, write=write_text) -> bool:
    """Drop the approve/reject decision on `doc` (stp|std), both keys, once
    the document it was made on no longer exists in that form (a refine
    changed it). True if there was one."""
    approvals = read_approvals(path)
    dropped = [k for k in (f"{doc}_review", doc) if k in approvals]
    for k in dropped:
        del approvals[k]
    if dropped:
        write_yaml(path, approvals, write)
    return bool(dropped)


# --- GitHub ----------------------------------------------------------------

def github_api(method: str, url: str, token: str, data: dict | None = None) -> dict:
    """One GitHub REST call. The token goes in the header, never the URL."""
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        raise RuntimeError(f"GitHub API error ({e.code}): {error_body}")


def github_get(url: str, token: str):
    """GET, or None when GitHub answers with an error (e.g. a file not on the branch yet)."""
    try:
        return github_api("GET", url, token)
    except RuntimeError:
        return None


def git_blob_sha(content: str) -> str:
    """The sha GitHub's contents API reports for a file with this content."""
    data = content.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def is_bot(login: str) -> bool:
    return not login or login.endswith("[bot]")


def bot_finding(body: str) -> str:
    """What a review bot's line comment asks for: its text without the
    collapsed <details> blocks (analysis logs, prompts for other agents,
    suggested patches), hidden markers and icons. "" when the bot already
    marked it addressed."""
    if "Addressed in commit" in body:
        return ""
    body, n = re.sub(r"<!--.*?-->", "", body, flags=re.S), 1
    while n:
        body, n = re.subn(r"<details>(?:(?!<details>).)*?</details>", "", body, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"</?(?:picture|source|img|sub|i)\b[^>]*>", "", body)).strip()


def new_review_comments(get, repo: str, number: int, since: str = "",
                        associations=None, bots=()) -> list[tuple[str, str, str]]:
    """The review comments people left on PR `number` of `repo` after `since`
    (a GitHub timestamp; "" for all), oldest first, as (created_at, login,
    note text): line comments, reviews and conversation comments. Bots and
    QualityFlow's own comments are skipped, and so is anyone whose
    author_association is not in `associations`, when given. A login in
    `bots` (the team's review bots) is the exception: its line comments that
    open a thread are taken, reduced to the finding. `get(url)` returns
    parsed JSON.

    ponytail: the first 100 of each kind; page through them if a PR ever
    collects more than that."""
    base = f"{API}/repos/{repo}"
    found = []
    for path, kind in ((f"/pulls/{number}/comments", "line"), (f"/pulls/{number}/reviews", "review"),
                       (f"/issues/{number}/comments", "comment")):
        items = get(base + path + "?per_page=100") or []
        for c in items if isinstance(items, list) else []:
            login = (c.get("user") or {}).get("login") or ""
            text = (c.get("body") or "").strip()
            when = c.get("created_at") or c.get("submitted_at") or ""
            review_bot = login in bots and kind == "line" and not c.get("in_reply_to_id")
            if review_bot:
                text = bot_finding(text)
            if (is_bot(login) and not review_bot) or not text or when <= since or MARKER in text:
                continue
            if not review_bot and associations is not None and c.get("author_association") not in associations:
                continue
            where = f" on {c['path']}:{c.get('line') or c.get('original_line') or ''}" if kind == "line" and c.get("path") else ""
            found.append((when, login, f"{text}\n(from the PR{where}: {c.get('html_url', '')})"))
    return sorted(found)


# How a review bot says its hourly allowance is used up, e.g. "More included
# reviews will be available in 59 minutes."
_BOT_WAIT_RE = re.compile(r"available in ((?:\d+ (?:hour|minute|second)s?(?:,| and)? ?)+)")
_BOT_ASK_MARKER = MARKER + "bot-review -->"
LOOP_MARKER = MARKER + "review-loop -->"  # on every comment QualityFlow posts itself
_THREADS_QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$number){reviewThreads(first:100){nodes{isResolved path line
root:comments(first:1){nodes{author{login} body url}}
last:comments(last:1){nodes{author{login} body createdAt}}}}}}}"""


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def bot_ask(bot: str) -> str:
    """The comment that asks a review bot for a review."""
    return "@%s review\n\n%s" % (bot.removesuffix("[bot]"), _BOT_ASK_MARKER)


def bot_threads(api, repo: str, number: int, bot: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """The bot's unresolved threads on a PR: those where it has the last word,
    shaped like new_review_comments, and the links of those someone answered.

    ponytail: the first 100 threads; page through them if a PR collects more."""
    owner, name = repo.split("/")
    got = api("POST", API + "/graphql", {"query": _THREADS_QUERY, "variables": {
        "owner": owner, "name": name, "number": int(number)}})
    if got.get("errors") or not (got.get("data") or {}).get("repository"):
        raise RuntimeError("GitHub did not return the review threads of %s PR %s: %s" % (repo, number, got.get("errors")))
    slug, open_, answered = bot.removesuffix("[bot]"), [], []
    for t in got["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
        root, last = t["root"]["nodes"][0], t["last"]["nodes"][0]
        text = bot_finding(root["body"])
        if t["isResolved"] or (root.get("author") or {}).get("login") != slug or not text:
            continue
        if (last.get("author") or {}).get("login") != slug:
            answered.append(root["url"])
            continue
        if last["body"] != root["body"] and bot_finding(last["body"]):
            text += "\n\nIts latest answer in the thread: " + bot_finding(last["body"])
        open_.append((last["createdAt"], bot, "%s\n(from the PR on %s:%s: %s)" % (
            text, t.get("path") or "", t.get("line") or "", root["url"])))
    return sorted(open_), answered


def bot_review_state(api, repo: str, number: int, sha: str, bot: str, now: datetime) -> tuple[str, datetime | None]:
    """Where the bot's review of commit `sha`, the PR's head, stands:
    ("reviewed", None); ("wait", when to look again) while it reviews or its
    allowance is used up; ("ask", None) when it has to be asked, because it
    paused, skips drafts, or was out of reviews and has them again; ("silent",
    None) when three requests got no reaction. Read from its check on the
    commit, its reviews and its comments, so nothing has to be remembered."""
    slug, base = bot.removesuffix("[bot]"), f"{API}/repos/{repo}"
    get = lambda path: api("GET", base + path)  # noqa: E731
    checks = [c for c in (get(f"/commits/{sha}/check-runs?per_page=100") or {}).get("check_runs") or []
              if (c.get("app") or {}).get("slug") == slug]
    check = max(checks, key=lambda c: c.get("started_at") or "", default={})
    title = ((check.get("output") or {}).get("title") or "").lower()
    if check.get("conclusion") == "success" and not re.search("limit|pause|skip", title):
        return "reviewed", None
    # Answering in a thread also makes a review: COMMENTED, with no text.
    if any((r.get("user") or {}).get("login") == bot and r.get("commit_id") == sha
           and (r.get("state") != "COMMENTED" or r.get("body")) for r in get(f"/pulls/{number}/reviews?per_page=100") or []):
        return "reviewed", None
    pushed = _when(get(f"/git/commits/{sha}")["committer"]["date"])
    since = min(pushed, now - timedelta(hours=1))
    limited, asks = None, []
    for c in get(f"/issues/{number}/comments?per_page=100&since={since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}") or []:
        body = c.get("body") or ""
        if _BOT_ASK_MARKER in body and _when(c["created_at"]) >= pushed:
            asks.append(_when(c["created_at"]))
        m = _BOT_WAIT_RE.search(body) if (c.get("user") or {}).get("login") == bot else None
        if m:
            said = _when(c.get("updated_at") or c["created_at"])
            left = {u + "s": int(n) for n, u in re.findall(r"(\d+) (hour|minute|second)", m.group(1))}
            limited = max(limited or (said, said), (said, said + timedelta(**left) + timedelta(minutes=1)))
    if limited and limited[1] > now:
        return "wait", limited[1]
    asks = [a for a in asks if not limited or a > limited[0]]
    grace = timedelta(minutes=15)  # a review takes about five
    if asks and max(asks) + grace > now:
        return "wait", max(asks) + grace
    if check and check.get("status") != "completed" and _when(check["started_at"]) + 2 * grace > now:
        return "wait", now + grace / 3
    if not check and not asks and pushed + grace / 3 > now:  # it starts on a push by itself
        return "wait", pushed + grace / 3
    return ("silent" if len(asks) >= 3 else "ask"), None


def bots_left(api, repo: str, number: int, bots, now: datetime) -> dict:
    """What a PR still waits for from the team's review bots: `ready` when each
    reviewed the latest commit and has no open thread. Read-only. Behind the
    dashboard's Ask for review and `pipeline_runner.py pr-check`."""
    pr = api("GET", f"{API}/repos/{repo}/pulls/{number}")
    left = []
    for b in bots:
        step, until = bot_review_state(api, repo, number, pr["head"]["sha"], b, now)
        threads, _ = bot_threads(api, repo, number, b)
        left.append({"bot": b, "name": b.removesuffix("[bot]"), "step": step,
                     "until": until.isoformat() if until else None, "open": [text for _, _, text in threads]})
    return {"url": pr.get("html_url"), "state": pr.get("state"), "draft": bool(pr.get("draft")),
            "node_id": pr.get("node_id"), "bots": left,
            "ready": all(b["step"] == "reviewed" and not b["open"] for b in left)}


def reply_in_threads(api, repo: str, number: int, replies, asked: str, marker: str, clean=str) -> tuple[int, list[str]]:
    """Post the refine's answers ([{url, reply}]) in their threads, only those
    whose link is in `asked`, the bot comments it was given. Returns how many
    were posted, and what went wrong with the others."""
    sent, errors = set(), []
    for row in replies if isinstance(replies, list) else []:
        url, reply = (str(row.get(k) or "").strip() for k in ("url", "reply")) if isinstance(row, dict) else ("", "")
        m = re.search(r"#discussion_r(\d+)$", url)
        if not (m and reply) or url in sent or url + ")" not in asked:
            continue
        try:
            api("POST", f"{API}/repos/{repo}/pulls/{number}/comments/{m.group(1)}/replies",
                {"body": "%s\n%s" % (marker, clean(reply)[:1000].replace("@", ""))})
            sent.add(url)
        except RuntimeError as e:  # a deleted thread must not stop the rest
            errors.append("no reply on %s: %s" % (url, clean(str(e))[:200]))
    return len(sent), errors


def mark_ready(api, node_id: str) -> None:
    """Take a PR out of draft (GitHub has no REST call for it)."""
    got = api("POST", API + "/graphql", {"query": "mutation($id:ID!){markPullRequestReadyForReview(input:"
                                         "{pullRequestId:$id}){pullRequest{isDraft}}}", "variables": {"id": node_id}})
    if got.get("errors"):
        raise RuntimeError("GitHub did not mark the PR ready for review: %s" % got["errors"])


def repo_review_comments(get, repo: str, since: str, bots=()) -> list[dict]:
    """Every line comment people and the review `bots` left on `repo`'s pull
    requests since `since` (a date), oldest first: what /learn-from-reviews
    reads. Replies are kept: they say which findings people agreed with."""
    out, page = [], 1
    while True:
        items = get(f"{API}/repos/{repo}/pulls/comments?since={urllib.parse.quote(since)}"
                    f"&sort=created&direction=asc&per_page=100&page={page}") or []
        for c in items:
            login = (c.get("user") or {}).get("login") or ""
            body = c.get("body") or ""
            text = bot_finding(body) if login in bots and not c.get("in_reply_to_id") else body.strip()
            if text and MARKER not in body and (login in bots or not is_bot(login)):
                out.append({"url": c.get("html_url"), "who": login, "path": c.get("path"),
                            "reply_to": c.get("in_reply_to_id"), "id": c.get("id"), "text": text})
        if len(items) < 100:
            return out
        page += 1


class EditedOnPR(Exception):
    """A file QualityFlow pushed was changed on the PR since: committing over
    it would undo someone's edit."""


def commit_on_branch(repo: str, branch: str, head_sha: str, files: list[dict], pushed_blobs: dict,
                     message: str, token: str, api=github_api, get=github_get) -> str:
    """Commit `files` ([{path, content}]) on top of `head_sha`, the tip of
    `branch` on `repo`, and move the branch to the new commit. Never a force
    push: if someone pushes in between, GitHub refuses the move instead of
    dropping their commit. Raises EditedOnPR when a file QualityFlow pushed
    before (`pushed_blobs`: path -> the blob sha it pushed) was changed on the
    PR since. Returns the new commit's sha."""
    base = f"{API}/repos/{repo}"
    for f in files:
        remote = get(f"{base}/contents/{urllib.parse.quote(f['path'])}?ref={head_sha}", token) or {}
        if pushed_blobs.get(f["path"]) and remote.get("sha") and remote["sha"] != pushed_blobs[f["path"]]:
            raise EditedOnPR(f["path"])
    base_tree = api("GET", f"{base}/git/commits/{head_sha}", token)["tree"]["sha"]
    tree = api("POST", f"{base}/git/trees", token, {"base_tree": base_tree, "tree": [
        {"path": f["path"], "mode": "100644", "type": "blob", "content": f["content"]} for f in files]})["sha"]
    sha = api("POST", f"{base}/git/commits", token,
              {"message": message, "tree": tree, "parents": [head_sha]})["sha"]
    api("PATCH", f"{base}/git/refs/heads/{urllib.parse.quote(branch, safe='')}", token, {"sha": sha})
    return sha


# --- the PR's description ----------------------------------------------------

# Where GitHub looks for a repo's pull request template.
PR_TEMPLATE_PATHS = (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
                     "PULL_REQUEST_TEMPLATE.md", "pull_request_template.md",
                     "docs/PULL_REQUEST_TEMPLATE.md", "docs/pull_request_template.md")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
# "What this PR does / why we need it:", "Description", "Summary".
_WHAT_RE = re.compile(r"\bwhat\b.*\b(pr|pull request|change)\b.*\bdo|^(short )?(description|summary)\b", re.I)
# "Special notes for your reviewer", "Reviewer notes".
_NOTES_RE = re.compile(r"\bnotes?\b.*\breviewers?\b|\breviewers?\b.*\bnotes?\b", re.I)
# A labelled line the template leaves empty: "**VEP issue**: <!-- hint -->".
_EMPTY_FIELD_RE = re.compile(r"^(\s*(?:[-*]\s+)?\*\*([^*]+?)\*\*:?)[ \t]*(?:<!--.*?-->)?[ \t]*$")


def pr_description(template: str | None, what: str, notes: str = "",
                   fields: list[tuple[str, str, str]] | None = None) -> str:
    """A pull request's description, in the shape its repo asks for.

    With the repo's own template: `what` goes under its "What this PR does"
    (or Description / Summary) heading and `notes` under its notes-for-the-
    reviewer heading. `fields` are (label, pattern, value): a labelled line the
    template leaves empty takes the value of the first field whose pattern
    matches its label ("**VEP issue**:" takes the enhancement link). Every other
    part of the template stays as it is, for the person to fill.

    With no template, or one with no such heading, the same content goes under
    plain headings; a field the template has no line for leads `what`.
    """
    fields = [f for f in (fields or []) if f[2]]
    lines = (template or "").replace("\r\n", "\n").split("\n")

    def field_for(line: str):
        m = _EMPTY_FIELD_RE.match(line)
        label = m.group(2).rstrip(":").strip() if m else ""
        return next(((m, f) for f in fields if label and re.search(f[1], label, re.I)), None)

    homeless = [f for f in fields if not any((hit := field_for(ln)) and hit[1] is f for ln in lines)]
    what = "\n".join([f"**{label}:** {value}" for label, _, value in homeless] + ([""] if homeless else []) + [what])

    # Sections: [heading line or None, body lines].
    sections: list[list] = [[None, []]]
    for line in lines:
        if _HEADING_RE.match(line):
            sections.append([line, []])
        else:
            sections[-1][1].append(line)

    out: list[str] = []
    placed = {"what": False, "notes": not notes}
    level = "##"
    for heading, body in sections:
        title = _HEADING_RE.match(heading).group(2) if heading else ""
        if heading and not placed["what"] and _WHAT_RE.search(title):
            placed["what"], level = True, _HEADING_RE.match(heading).group(1)
            body = ["", what, ""]
        elif heading and not placed["notes"] and _NOTES_RE.search(title):
            placed["notes"] = True
            body = ["", notes, ""]
        else:
            body = [(hit[0].group(1) + " " + hit[1][2]) if (hit := field_for(ln)) else ln for ln in body]
        out += ([heading] if heading else []) + body
    if not placed["what"]:
        out += ["", "## What this PR does", "", what]
    if not placed["notes"]:
        out += ["", f"{level} Notes for the reviewer", "", notes]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
