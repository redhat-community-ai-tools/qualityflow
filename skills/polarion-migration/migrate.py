#!/usr/bin/env python3
"""Polarion -> a team's tests repo, one subcommand per stage.

The team's profile (profile.example.yaml documents every key) says how its
export spells its fields, which cases are not migrated yet, how a case reaches
its Jira requirement, and its tests repo's conventions. SKILL.md next to this
file is the runbook. A run directory (keep it under outputs/, which git
ignores) holds everything for one export: the frozen profile and CSVs, the
case ledger, triage context and verdicts, team review sheets, placement,
packaged stubs, PR bodies and the Polarion reconciliation proposal.

    init           W0  freeze the profile, the exports and the tests-repo snapshot
    profile        --  re-freeze an edited profile into the run
    check-profile  --  check a profile file
    ledger         W1  one row per exported case row, holds, count reconciliation
    teams          --  freeze the owner-approved team map
    triage         W2  queue the requirement groups; merge the agent's verdicts
    review         W3  team sheets; import decisions; calibrate triage against them
    scenarios      W4  a std-builder scenario list per team (approved migrate rows)
    place          W4  where each stub goes: siblings, folder map, model, owner
    package        W4  split std-builder stubs into tests-repo modules, check them
    stage          W5  copy one team's package into a fresh tests-repo branch
    record-pr      W5  record the PR and where each stub ended up
    reconcile      W6  proposed Polarion Status and Automation per case, per team
    verify         W6  diff a fresh export against that proposal

Nothing here logs in to Polarion, Jira or GitHub, commits, or pushes.

Exit codes: 0 = done, 1 = checks failed (the output lists them),
2 = usage or file problem.
"""

import argparse
import ast
import collections
import configparser
import copy
import csv
import datetime
import hashlib
import html
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL_VERSION = 2  # 2: the team's values come from its profile

# ------------------------------------------------------------------ constants

# The fields of an export row. A profile's export.columns maps each one to the
# header(s) its export uses, the first present winning (every Jira header is
# read). Headers compare by norm(), so "Test Steps", "testSteps" and
# "test_steps" are one name.
FIELDS = ("id", "type", "title", "status", "automation", "linked", "importance", "setup", "steps",
          "expected", "description", "component", "subcomponent", "updated", "hyperlinks", "jira")
CASE_FIELDS = tuple(f for f in FIELDS if f != "jira")
REQUIREMENT_FIELDS = ("id", "type", "title", "status", "jira")
REQUIREMENT_REQUIRED = ("id", "jira")
PSE_FIELDS = ("setup", "steps", "expected", "description")
STATES = ("status", "automation")  # a case's two state fields
TYPES = ("testcase", "requirement", "other")  # what a Type value means (export.types)

VERDICTS = ("migrate", "covered-by-implemented-test", "designed-as-stub", "retire-candidate",
            "manual-only-review", "needs-investigation")
DECISIONS = ("migrate", "link-existing", "retire", "hold")
# The decision a verdict predicts; manual-only-review predicts none.
EXPECTED_DECISION = {"migrate": "migrate", "covered-by-implemented-test": "link-existing",
                     "designed-as-stub": "link-existing", "retire-candidate": "retire",
                     "needs-investigation": "hold"}
UNCERTAINTY = ("low", "medium", "high")
# Jira resolutions that make a case a retirement *signal* for triage. Not a
# rule: implemented functionality can outlive an issue's resolution.
RETIRE_RESOLUTIONS = {"wontdo", "wontfix", "obsolete", "duplicate", "notabug", "rejected"}
JIRA_HOLDS = {"no-linked-requirement", "requirement-not-in-export", "requirement-without-jira",
              "case-without-jira", "invalid-jira-url", "bare-key-is-polarion-id", "bare-key-no-base",
              "wrong-jira-project", "ambiguous-jira"}

WORK_ITEM = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b")
JIRA_URL = re.compile(r"https?://[^\s,;|\"'<>]+/browse/([A-Z][A-Z0-9_]*-\d+)")
# One link per line, or per ';' / '|', or per ', ' when a whole next link
# follows (its ID then a title, a '(role)', another link or the end); a link
# starts with its work item ID, after an optional role ('verifies: ID',
# 'verifies ID', '[verifies] ID') and project ('PROJ/ID'), and may end with
# '(role)'.
LINK_SPLIT = re.compile(r"[\n;|]+|,\s*(?=(?:[A-Za-z][A-Za-z _-]*:\s*)?(?:[\w.-]+/)?[A-Z][A-Z0-9_]*-\d+\b"
                        r"(?:\s+[-–]\s|\s*[(,]|\s*$))")
LINK = re.compile(r"\s*(?:\[?([A-Za-z][A-Za-z _-]*?)\]?\s*(?::\s*|\s+))?[\"'\[]?(?:[\w.-]+/)?"
                  r"([A-Z][A-Z0-9_]*-\d+)\b")
# Polarion's link role names, for a trailing '(role)': any other parenthesis is title text.
LINK_ROLES = {"verifies", "is verified by", "relates to", "is related to", "parent", "has parent", "is parent of",
              "depends on", "is depended on by", "duplicates", "is duplicated by", "implements",
              "is implemented by", "follows", "precedes", "triggered by", "triggers", "branched from",
              "derived from", "refines", "is refined by", "tests", "is tested by", "mitigates", "clones",
              "is cloned by", "blocks", "is blocked by"}
SOURCE_REF = re.compile(r"^(https?://\S+|[\w.-]+(/[\w.-]+)?@[0-9a-f]{7,40}:[^\s:]+(:\d+(-\d+)?)?)$")
# QualityFlow's own stubs (std-builder's output) list a case's id under
# Markers: as polarion("ID"); `package` renders the team's form (its ids).
CANONICAL_MARK = "polarion"
# A stub's docstring fields a profile may not drop (stubs.drop): its link and its steps.
KEPT_FIELDS = ("Jira", "STP", "Markers", "Parametrize", "Preconditions", "Steps", "Expected")
# stub-generator's link from a stub to its STD scenario: QualityFlow's own, gone from a packaged stub.
TEST_ID_TAG = re.compile(r"\s*\[TS-[A-Za-z0-9-]+\]")
FIELD = re.compile(r"\s*([A-Z][A-Za-z ]*):")  # a docstring field's first line, as validate_std reads it
HTML_TAG = re.compile(r"<\s*/?\s*(table|tbody|thead|tr|td|th|p|br|div|span|ul|ol|li|b|i|u|s|strong|em|a|img|"
                      r"pre|code|tt|h[1-6]|sup|sub|font|hr|style|script|blockquote|strike)\b[^>]*>", re.I)
LIVE_KINDS = ("decorator", "param", "pytestmark", "other", "unparsed")
BUILTIN_MARKS = {"parametrize", "skip", "skipif", "xfail", "usefixtures", "filterwarnings"}
SKIP_DIRS = {"__pycache__", "node_modules", "venv", "site-packages"}


class Problem(Exception):
    """A usage or input problem: main prints it and exits 2."""


class Failed(Exception):
    """Checks failed: main prints every error and exits 1."""

    def __init__(self, errors):
        super().__init__("%d problem(s)" % len(errors))
        self.errors = errors


# -------------------------------------------------------------------- helpers

def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(value):
    """'Not Automated' -> 'notautomated', so labels and ids compare alike."""
    return re.sub(r"[\s_'-]", "", value or "").lower()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    """Atomic, so a crash never leaves half a ledger."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def write_csv(path, columns, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for row in rows:
            w.writerow({c: row.get(c, "") for c in columns})


def git(repo, *args):
    """stdout of a git command in repo, or None when it fails."""
    try:
        out = subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                             text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip()


def repo_snapshot(path, base="main", required=True):
    head = git(path, "rev-parse", "HEAD")
    if head is None:
        if required:
            raise Problem("%s is not a git checkout" % path)
        return {"path": os.path.abspath(path), "commit": None}
    return {"path": os.path.abspath(path), "commit": head,
            "branch": git(path, "rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(git(path, "status", "--porcelain")),
            "base": base, "origin_base": git(path, "rev-parse", "--verify", "-q", "origin/" + base),
            "remote": git(path, "remote", "get-url", "origin")}


def rel_path(path, root):
    """A tests-repo folder or file path: relative, normalised, under the repo's tests root."""
    p = os.path.normpath(str(path or "")).replace("\\", "/")
    if os.path.isabs(p) or p == ".." or p.startswith("../") or not (p == root or p.startswith(root + "/")):
        return None
    return p


def under(path, roots):
    return any(path == r or path.startswith(r + "/") for r in roots)


def test_node(root):
    """A test's node ID: root/...py::[Class::]name, no [params]."""
    return re.compile(r"^%s/\S+\.py::\w+(::\w+)*$" % re.escape(root))


def mark_patterns(mark):
    """(`mark("ID")` anywhere in a file, a `- mark("ID")` entry under Markers:)."""
    m = re.escape(mark)
    return (re.compile(r"""\b%s\(\s*["']([A-Z][A-Z0-9_]*-\d+)["']""" % m),
            re.compile(r"""^\s*-\s*%s\(\s*["']([^"']+)["']\s*\)\s*$""" % m, re.M))


def id_line_pattern(line):
    """The profile's ids.line ("Polarion: {id}") as a regex for a line of its own; group 1 is the id."""
    head, tail = (re.escape(x).replace(r"\ ", r"\s*") for x in line.split("{id}"))
    return re.compile(r"^\s*%s([A-Z][A-Z0-9_]*-\d+)%s\s*$" % (head, tail), re.M)


def matches(state, rule):
    """Whether a case's {field: value} (norm()ed) meets a profile rule such as {status: inactive}."""
    return all(state.get(f) == norm(v) for f, v in rule.items())


# ------------------------------------------------------------------- profile

# Every key a profile has: a type, or the keys under it. None of them has a
# default, since an engine default would be some team's value.
PROFILE = {
    "profile": str,
    "export": {"encoding": str, "columns": dict, "steps_headers": dict, "types": dict, "values": dict,
               "aliases": dict, "priority": dict},
    "selection": {"exclude": list, "review_only": (dict, type(None))},
    "trace": {"via": str, "roles": list, "jira_base": str, "jira_hosts": list, "jira_projects": list},
    "repo": {"slug": str, "default_branch": str, "root": str, "framework": str, "pr_url": str},
    "ids": {"mark": str, "stub_carrier": str, "line": (str, type(None)), "sync": (str, type(None))},
    "stubs": {"def_suffix": str, "jira_suffix": str, "marks": list, "drop": list},
    "scenarios": {"label": dict},
    "checks": list,
    "pr": {"branch": str, "notes": list},
    "end_state": {"automated": dict, "retired": dict},
    "triage": {"jira_cloud": str, "jira_pr_field": str, "product_repos": list, "plan_repo": str},
}
KIND = {str: "text", list: "a list", dict: "a mapping", type(None): "null"}


def check_profile(prof):
    """Problems with a migration profile: [str]."""
    errs = []

    def shape(doc, spec, at):
        if not isinstance(doc, dict):
            errs.append("%s: must be a mapping" % (at.rstrip(".") or "the profile"))
            return
        errs.extend("%s%s: not a profile key" % (at, k) for k in sorted(set(doc) - set(spec), key=str))
        for k, want in spec.items():
            if k not in doc:
                errs.append("%s%s: missing (every key is required)" % (at, k))
            elif isinstance(want, dict):
                shape(doc[k], want, at + k + ".")
            elif not isinstance(doc[k], want):
                errs.append("%s%s: must be %s" % (at, k, " or ".join(
                    KIND[t] for t in (want if isinstance(want, tuple) else (want,)))))

    def texts(value):
        return isinstance(value, list) and all(isinstance(x, str) for x in value)

    def keyed(doc, keys, at, check, what):
        errs.extend("%s.%s: not one of %s" % (at, k, ", ".join(keys)) for k in sorted(set(doc) - set(keys), key=str))
        for k in keys:
            if not check(doc.get(k)):
                errs.append("%s.%s: %s" % (at, k, what))

    shape(prof, PROFILE, "")
    if errs:
        return errs
    ex, tr, repo, ids = prof["export"], prof["trace"], prof["repo"], prof["ids"]
    keyed(ex["columns"], FIELDS, "export.columns", texts, "a list of headers ([] when the export has none)")
    need = ("id", "title", "status", "automation", "jira") + (("linked",) if tr["via"] == "requirement" else ())
    errs.extend("export.columns.%s: the engine reads this field; name its header" % f
                for f in need if texts(ex["columns"].get(f)) and not ex["columns"][f])
    keyed(ex["steps_headers"], ("step", "expected", "index"), "export.steps_headers", texts, "a list of labels")
    keyed(ex["types"], TYPES, "export.types", texts, "a list of Type values")
    if texts(ex["types"].get("testcase")) and not ex["types"]["testcase"]:
        errs.append("export.types.testcase: name the Type value of a test case")
    keyed(ex["values"], STATES, "export.values", lambda v: texts(v) and v, "a non-empty list of values")
    values = {f: {norm(v) for v in ex["values"].get(f) if isinstance(v, str)} if isinstance(ex["values"].get(f), list)
              else set() for f in STATES}
    keyed(ex["aliases"], STATES, "export.aliases", lambda v: isinstance(v, dict) and all(
        isinstance(a, str) and isinstance(b, str) for a, b in v.items()), "a mapping, export label -> a value")
    for f in STATES:
        aliases = ex["aliases"].get(f)
        for label, value in (aliases if isinstance(aliases, dict) else {}).items():
            if isinstance(value, str) and norm(value) not in values[f]:
                errs.append("export.aliases.%s: %r -> %r, not one of export.values.%s" % (f, label, value, f))
    if not all(isinstance(k, str) and v in ("P0", "P1", "P2") for k, v in ex["priority"].items()):
        errs.append("export.priority: maps an importance value to P0, P1 or P2")

    def state(rule, at):
        if not (isinstance(rule, dict) and rule):
            errs.append("%s: a mapping of status and/or automation to a value" % at)
            return
        for f, v in rule.items():
            if f not in STATES:
                errs.append("%s: %r is not status or automation" % (at, f))
            elif not isinstance(v, str) or norm(v) not in values[f]:
                errs.append("%s: %r is not one of export.values.%s" % (at, v, f))

    for i, rule in enumerate(prof["selection"]["exclude"]):
        state(rule, "selection.exclude[%d]" % i)
    if prof["selection"]["review_only"] is not None:
        state(prof["selection"]["review_only"], "selection.review_only")
    for k in ("automated", "retired"):
        state(prof["end_state"][k], "end_state." + k)
    if tr["via"] not in ("requirement", "case"):
        errs.append("trace.via: requirement (case -> requirement -> Jira) or case (the case links Jira)")
    if not texts(tr["roles"]):
        errs.append("trace.roles: a list of link roles")
    if not re.fullmatch(r"https://[^/\s]+/?", tr["jira_base"]):
        errs.append("trace.jira_base: the Jira base URL, like https://jira.example.com")
    if not all(isinstance(h, str) and re.fullmatch(r"[\w.-]+(:\d+)?", h) for h in tr["jira_hosts"]):
        errs.append("trace.jira_hosts: host names")
    if not all(isinstance(p, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", p) for p in tr["jira_projects"]):
        errs.append("trace.jira_projects: Jira project keys")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo["slug"]):
        errs.append("repo.slug: owner/name")
    if not re.fullmatch(r"[\w./-]+", repo["default_branch"]):
        errs.append("repo.default_branch: a branch name")
    root = os.path.normpath(repo["root"]).replace("\\", "/")
    if root != repo["root"] or os.path.isabs(root) or root.startswith("..") or root == ".":
        errs.append("repo.root: a normalised folder in the repo, e.g. tests")
    if repo["framework"] != "pytest":
        errs.append("repo.framework: pytest (the only one this version reads)")
    if not repo["pr_url"].startswith("https://") or "{n}" not in repo["pr_url"]:
        errs.append("repo.pr_url: an https URL with {n} for the number, and {slug} for repo.slug")
    if not re.fullmatch(r"[A-Za-z_]\w*", ids["mark"]):
        errs.append("ids.mark: a pytest mark name")
    if ids["stub_carrier"] not in ("markers", "decorator", "line"):
        errs.append("ids.stub_carrier: markers, decorator or line")
    if ids["line"] is not None and not (ids["line"].count("{id}") == 1 and ids["line"].split("{id}")[0].strip()
                                        and "\n" not in ids["line"]):
        errs.append('ids.line: one docstring line with text before {id}, e.g. "Polarion: {id}", or null')
    if ids["stub_carrier"] == "line" and ids["line"] is None:
        errs.append("ids.stub_carrier: line needs ids.line")
    if ids["sync"] is not None:
        try:
            re.compile(ids["sync"])
        except re.error as e:
            errs.append("ids.sync: not a regex (%s)" % e)
    for key in ("def_suffix", "jira_suffix"):
        if prof["stubs"][key] and not prof["stubs"][key].startswith("#"):
            errs.append("stubs.%s: a comment (# ...), or empty" % key)
    if not all(isinstance(m, str) and re.fullmatch(r"[A-Za-z_]\w*", m) for m in prof["stubs"]["marks"]):
        errs.append("stubs.marks: pytest mark names")
    if not all(isinstance(f, str) and re.fullmatch(r"[A-Z][A-Za-z ]*", f) and f not in KEPT_FIELDS
               for f in prof["stubs"]["drop"]):
        errs.append("stubs.drop: docstring field names such as Priority or Source (never %s)"
                    % ", ".join(KEPT_FIELDS))
    label = prof["scenarios"]["label"]
    if not (len(label) == 1 and set(label) <= {"tier", "test_type"}
            and isinstance(next(iter(label.values())), str) and next(iter(label.values())).strip()):
        errs.append('scenarios.label: {tier: "..."} or {test_type: "..."}')
    for i, c in enumerate(prof["checks"]):
        if not (isinstance(c, dict) and set(c) == {"run", "ok"} and texts(c["run"]) and "{files}" in c["run"]
                and isinstance(c["ok"], list) and c["ok"]
                and all(isinstance(x, int) and not isinstance(x, bool) for x in c["ok"])):
            errs.append('checks[%d]: {run: [command, args..., "{files}"], ok: [exit codes that pass]}' % i)
    if "{team}" not in prof["pr"]["branch"] or "{batch}" not in prof["pr"]["branch"]:
        errs.append("pr.branch: a branch name with {team} and {batch}")
    if not texts(prof["pr"]["notes"]):
        errs.append("pr.notes: a list of lines")
    if not texts(prof["triage"]["product_repos"]):
        errs.append("triage.product_repos: a list of owner/name")
    return errs


def read_profile(path):
    """A profile file, checked: raises Failed with every problem it has."""
    try:
        with open(path, encoding="utf-8") as f:
            prof = yaml.safe_load(f)
    except OSError as e:
        raise Problem("%s: %s" % (path, e.strerror)) from None
    except yaml.YAMLError as e:
        raise Problem("%s is not YAML: %s" % (path, e)) from None
    errors = check_profile(prof)
    if errors:
        raise Failed(["%s: %s" % (path, e) for e in errors])
    return prof


def freeze_profile(run, src, prof):
    """Copy a checked profile into the run; its stamp for the manifest."""
    dst = run_file(run, "profile.yaml")
    os.makedirs(run, exist_ok=True)
    if os.path.realpath(src) != os.path.realpath(dst):
        shutil.copyfile(src, dst)
    return {"name": prof["profile"], "source": os.path.abspath(src), "sha256": sha256(dst), "frozen": now()}


def load_profile(run):
    path = run_file(run, "profile.yaml")
    if not os.path.exists(path):
        raise Problem("%s has no profile.yaml: run `init` with --profile" % run)
    return read_profile(path)


def profile_stamp(run):
    """What an output records of the profile it was made with."""
    return {"name": load_profile(run)["profile"], "sha256": sha256(run_file(run, "profile.yaml"))}


def canon_of(prof, field):
    """norm()ed value -> its meaning for one state field: the value itself, or an export.aliases target."""
    aliases = {norm(k): norm(v) for k, v in prof["export"]["aliases"][field].items()}
    return lambda value: aliases.get(norm(value), norm(value))


# ------------------------------------------------------------------- run dir

def run_file(run, *parts):
    return os.path.join(run, *parts)


def load_manifest(run):
    path = run_file(run, "manifest.json")
    if not os.path.exists(path):
        raise Problem("%s has no manifest.json: run `init` first" % run)
    manifest = load_json(path)
    if manifest.get("tool_version") != TOOL_VERSION:
        raise Problem("%s was made by tool version %s; this is version %d: start a new run"
                      % (run, manifest.get("tool_version"), TOOL_VERSION))
    return manifest


def load_ledger(run):
    path = run_file(run, "ledger.json")
    if not os.path.exists(path):
        raise Problem("%s has no ledger.json: run `ledger` first" % run)
    return load_json(path)


LEDGER_CSV = ("row", "polarion_id", "state", "holds", "flags", "title", "status", "automation",
              "jira_url", "requirements", "existing", "team", "verdict", "decision", "folder",
              "pr", "proposed_status", "proposed_automation", "ready")


def save_ledger(run, ledger):
    save_json(run_file(run, "ledger.json"), ledger)
    flat = []
    for r in ledger["rows"]:
        src = r.get("source", {})
        cleanup = r.get("cleanup") or {}
        flat.append({
            "row": r["row"], "polarion_id": r["polarion_id"], "state": r["state"],
            "holds": " ".join(r["holds"]), "flags": " ".join(r["flags"]),
            "title": src.get("title", ""), "status": src.get("status", ""),
            "automation": src.get("automation", ""), "jira_url": r.get("jira_url") or "",
            "requirements": " ".join(x["id"] for x in r.get("requirements", [])),
            "existing": "; ".join(fmt_occ(o) for o in r.get("existing", [])),
            "team": r.get("team") or "", "verdict": (r.get("triage") or {}).get("verdict", ""),
            "decision": (r.get("decision") or {}).get("decision", ""),
            "folder": (r.get("placement") or {}).get("folder", ""),
            "pr": (r.get("pr") or {}).get("url", ""),
            "proposed_status": cleanup.get("proposed_status", ""),
            "proposed_automation": cleanup.get("proposed_automation", ""),
            "ready": "" if "ready" not in cleanup else "yes" if cleanup["ready"] else "no",
        })
    write_csv(run_file(run, "ledger.csv"), LEDGER_CSV, flat)


def tests_repo(run, override, root):
    path = override or (load_manifest(run).get("tests_repo") or {}).get("path")
    if not path:
        raise Problem("no tests repo: pass --tests-repo (or give one to `init`)")
    if not os.path.isdir(os.path.join(path, root)):
        raise Problem("%s has no %s/ directory (the profile's repo.root)" % (path, root))
    return path


def load_teams(run, required=True):
    path = run_file(run, "teams.yaml")
    if not os.path.exists(path):
        if required:
            raise Problem("%s has no teams.yaml: run `teams` with the owner-approved map" % run)
        return None
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ------------------------------------------------------------------- CSV input

def detect_encoding(path, encoding):
    """A byte-order mark wins over the profile's encoding: Excel saves "Unicode Text" as UTF-16."""
    with open(path, "rb") as f:
        head = f.read(4)
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    return encoding


ODS = "urn:oasis:names:tc:opendocument:xmlns:%s:1.0"


def ods_rows(path):
    """The first sheet of an OpenDocument spreadsheet (.ods), as lists of cell text.

    A cell's paragraphs and line breaks are lines. A sheet pads to its edge
    with repeated empty cells and rows: repeats are capped, and trailing
    empty cells and empty rows dropped.
    """
    t, x = "{%s}" % (ODS % "table"), "{%s}" % (ODS % "text")

    def text(el):
        out = [el.text or ""]
        for c in el:
            if c.tag == x + "s":
                out.append(" " * int(c.get(x + "c", "1")))
            elif c.tag == x + "tab":
                out.append("\t")
            elif c.tag == x + "line-break":
                out.append("\n")
            else:
                out.append(text(c))
            out.append(c.tail or "")
        return "".join(out)

    try:
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("content.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        raise Problem("%s is not an OpenDocument spreadsheet (%s)" % (path, e)) from None
    sheet = next(root.iter(t + "table"), None)
    rows = []
    for r in sheet.iter(t + "table-row") if sheet is not None else ():
        cells = []
        for c in r:
            if c.tag in (t + "table-cell", t + "covered-table-cell"):
                value = "\n".join(text(p) for p in c.findall(x + "p"))
                cells += [value] * min(int(c.get(t + "number-columns-repeated", "1")), 1024)
        while cells and not cells[-1]:
            cells.pop()
        rows += [cells] * (min(int(r.get(t + "number-rows-repeated", "1")), 1024) if cells else 0)
    return rows


REPEAT = re.compile(r" \(\d+\)$")


def unique_header(header):
    """A repeated header name gets " (2)", " (3)"...: cells are read by name, so
    without it the last copy would silently win. The profile names the first
    copy as it is, a later one as "Description (2)"."""
    seen = collections.Counter()
    out = []
    for h in header:
        seen[h] += 1
        out.append("%s (%d)" % (h, seen[h]) if h and seen[h] > 1 else h)
    return out


def read_csv(path, encoding):
    """(header, delimiter, records); a record is (number, line, cells, problem).

    Empty cells past the header's end are dropped (spreadsheet writers pad
    rows); a row with fewer cells reads the missing ones as empty, and its
    cells then have fewer keys than the header. An .ods file reads its first
    sheet, its line numbers being sheet rows. A repeated header is numbered
    (unique_header).
    """
    if path.lower().endswith(".ods"):
        sheet = ods_rows(path)
        header = unique_header([h.strip() for h in (sheet[0] if sheet else [])])
        if not any(header):
            raise Problem("%s has no header row" % path)
        records = []
        for line, cells in enumerate(sheet[1:], 2):
            if any(c.strip() for c in cells):
                records.append((len(records) + 1, line, dict(zip(header, cells)),
                                "%d fields, the header has %d" % (len(cells), len(header))
                                if len(cells) > len(header) else None))
        return header, None, records
    encoding = detect_encoding(path, encoding)
    csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))  # rich text can hold inline images
    try:
        with open(path, encoding=encoding, newline="") as f:
            first = f.readline()
            f.seek(0)
            delimiter = max(",;\t", key=first.count)
            reader = csv.reader(f, delimiter=delimiter)
            header = unique_header([h.strip().lstrip("﻿") for h in next(reader, [])])
            if not any(header):
                raise Problem("%s has no header row" % path)
            records = []
            for cells in reader:
                if not any(c.strip() for c in cells):
                    continue
                while len(cells) > len(header) and not cells[-1].strip():
                    cells.pop()
                problem = None
                if len(cells) > len(header):
                    problem = "%d fields, the header has %d" % (len(cells), len(header))
                records.append((len(records) + 1, reader.line_num, dict(zip(header, cells)), problem))
    except UnicodeDecodeError as e:
        raise Problem("%s is not valid %s (%s): re-export it, or set the profile's export.encoding"
                      % (path, encoding, e.reason)) from None
    except csv.Error as e:
        raise Problem("%s: malformed CSV: %s" % (path, e)) from None
    return header, delimiter, records


def map_columns(header, columns, required, path, fields=FIELDS):
    """field -> the header it is found under, for the fields this file carries.

    `columns` is the profile's export.columns; headers compare by norm().
    Fails naming the export's columns when a required field is missing.
    """
    by_norm = {}
    for h in header:
        by_norm.setdefault(norm(h), h)
    found = {}
    for field in fields:
        for name in columns[field]:
            if norm(name) in by_norm:
                found[field] = by_norm[norm(name)]
                break
    missing = [f for f in required if f not in found]
    if missing:
        raise Problem("%s has no %s column (name its header in the profile's export.columns); its columns: %s"
                      % (path, ", ".join(missing), ", ".join(header)))
    return found


def getter(cells, columns):
    return lambda field: (cells.get(columns.get(field)) or "").strip()


class _Text(HTMLParser):
    """Rich text -> plain text, keeping line and cell breaks.

    `rows` collects table rows as (cells, every cell a <th>). Omitted </td>,
    </tr> and </table> (valid HTML) close at the next cell or row, or at the
    end. Style and script content is dropped.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.rows, self.row, self.cell, self.skip = [], [], None, None, 0
        self.row_th = self.cell_th = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skip += 1
        elif tag in ("td", "th"):
            self.end_cell()
            if self.row is None:
                self.row, self.row_th = [], True
            self.cell, self.cell_th = [], tag == "th"
        elif tag == "tr":
            self.end_row()
            self.row, self.row_th = [], True
        elif tag in ("br", "li", "p", "div") or re.fullmatch(r"h\d", tag):
            self._put("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th"):
            self.end_cell()
        elif tag in ("tr", "table"):
            self.end_row()
        if tag in ("p", "div", "li", "ul", "ol", "table") or re.fullmatch(r"h\d", tag):
            self._put("\n")

    def handle_data(self, data):
        if not self.skip:
            self._put(data)

    def end_cell(self):
        if self.cell is not None:
            self.row.append("".join(self.cell))
            self.row_th = self.row_th and self.cell_th
            self.cell = None
            self.out.append("\t")

    def end_row(self):
        self.end_cell()
        if self.row is not None:
            self.rows.append((self.row, self.row_th and bool(self.row)))
            self.row = None
            self.out.append("\n")

    def _put(self, text):
        self.out.append(text)
        if self.cell is not None:
            self.cell.append(text)


def parse_html(text):
    p = _Text()
    p.feed(text)
    p.close()
    p.end_row()
    return "".join(p.out), p.rows


def plain(text):
    text = text or ""
    if not HTML_TAG.search(text) and HTML_TAG.search(html.unescape(text)):
        text = html.unescape(text)  # rich text exported entity-escaped
    return parse_html(text)[0] if HTML_TAG.search(text) else html.unescape(text)


LIST_MARK = re.compile(r"^\s*(?:step\s*#?\d+\s*[.):]?|#?\d+[.)]|[-*•])\s+", re.I)
STEP_NUMBER = re.compile(r"^\s*(?:step\s*#?\d+\s*[.):]?|#?\d+[.)])\s+", re.I)
EXPECTED_LINE = re.compile(r"^\s*(?:expected(?:\s+results?)?|results?)\s*:\s*(.*)$", re.I)
STEP_INDEX = re.compile(r"(?:step\s*)?#?\d+[.):]?", re.I)


def label(text):
    """A step-table header cell as compared with the profile's steps_headers."""
    return norm(text).strip(":")


def clean(line):
    return re.sub(r"\s+", " ", LIST_MARK.sub("", line)).strip()


def lines(text):
    """Non-empty lines, without list numbering or bullets."""
    return [x for x in map(clean, (text or "").splitlines()) if x]


def items(text):
    """Setup text as items, one per numbered line.

    When the first line is numbered, an unnumbered line after it (a nested
    bullet, a config snippet) belongs to the item above, its layout kept as
    further lines of that item. Otherwise every line is an item, as lines()
    gives them.
    """
    raw = [x.rstrip() for x in (text or "").splitlines() if x.strip()]
    if not raw or not STEP_NUMBER.match(raw[0]):
        return lines(text)
    groups = []
    for line in raw:
        if STEP_NUMBER.match(line):
            groups.append([clean(line), []])
        else:
            groups[-1][1].append(line)
    out = []
    for first, rest in groups:
        pad = min((len(x) - len(x.lstrip()) for x in rest), default=0)
        out.append("\n".join([first] + [x[pad:] for x in rest]))
    return [x for x in out if x.strip()]


def plain_steps(text):
    """(steps, expected, pairs) from steps written as text.

    When the first line is numbered ("1.", "1)", "Step 1:"), an unnumbered
    line continues the step above it. "Expected: ..." is that step's result.
    """
    raw = [x for x in text.splitlines() if x.strip()]
    numbered = bool(raw) and bool(STEP_NUMBER.match(raw[0]))
    steps, results, loose = [], [], []
    for line in raw:
        e = EXPECTED_LINE.match(line)
        if e:
            if steps:
                results[-1] = " ".join(filter(None, [results[-1], clean(e.group(1))]))
            else:
                loose.append(clean(e.group(1)))
        elif numbered and steps and not STEP_NUMBER.match(line):
            if results[-1]:
                results[-1] += " " + clean(line)
            else:
                steps[-1] += " " + clean(line)
        elif clean(line):
            steps.append(clean(line))
            results.append("")
    pairs = [{"step": s, "expected": r} for s, r in zip(steps, results)] if any(results) else []
    return steps, loose + [r for r in results if r], pairs


def tab_table(raw, step_l, result_l):
    """A step table a spreadsheet export flattened into its cell's text: a header
    line of tab-separated labels ("Step<TAB>Expected Result<TAB>"), then one row
    per step, its cells separated by tabs and ended by a tab and a newline, a
    cell spanning lines. As an HTML table for split_steps; None when it is not one."""
    head, sep, body = raw.partition("\n")
    names = head.rstrip("\t").split("\t")
    labels = {label(c) for c in names}
    if not sep or len(names) < 2 or not (labels & step_l and labels & result_l):
        return None
    cell = lambda tag, c: "<%s>%s</%s>" % (tag, html.escape(c.strip()).replace("\n", "<br>"), tag)
    rows = [r.split("\t") for r in body.rstrip("\t\n").split("\t\n") if r.strip()]
    return "<table><tr>%s</tr>%s</table>" % ("".join(cell("th", c) for c in names),
                                             "".join("<tr>%s</tr>" % "".join(cell("td", c) for c in r) for r in rows))


def split_steps(raw, headers):
    """(steps, expected, pairs) from a Test Steps cell: an HTML table, or text.

    A header row (all <th>, all labels the profile's steps_headers knows, or a
    first row naming both a step and an expected column) names the table's
    columns; without one they are [index,] step, expected result. Any further
    column stays on its step as "Label: value", and text before or after the
    table stays a step of its own, in order. pairs keeps each row's step with
    its own expected result ("" when the row has none), so a step never
    borrows another row's result.
    """
    step_l, result_l = {label(x) for x in headers["step"]}, {label(x) for x in headers["expected"]}
    index_l = {""} | {label(x) for x in headers["index"]}  # an unnamed column is an index too
    raw = raw or ""
    raw = tab_table(raw, step_l, result_l) or raw
    if not re.search(r"<t[rd]\b", raw, re.I) and re.search(r"&lt;\s*t[rd]\b", raw, re.I):
        raw = html.unescape(raw)  # rich text exported entity-escaped
    if not re.search(r"<t[rd]\b", raw, re.I):
        return plain_steps(plain(raw))
    ends = [m.end() for m in re.finditer(r"</table\s*>", raw, re.I)]
    before = lines(plain(raw[:re.search(r"<table\b|<t[rd]\b", raw, re.I).start()]))
    after = lines(plain(raw[ends[-1]:])) if ends else []
    steps, expected, pairs, heads, names = [], [], [], None, None
    for cells, th in parse_html(raw)[1]:
        cells = ["; ".join(lines(c)) for c in cells]
        labels = [label(c) for c in cells]
        first = heads is None and not steps
        if any(cells) and (th or all(x in step_l | result_l | index_l for x in labels) or (
                first and set(labels) & step_l and set(labels) & result_l)):
            heads, names = labels, [c.lower().strip(" :") for c in cells]
            continue
        if not any(cells):
            continue
        if heads:
            cols = [i for i, h in enumerate(heads) if h in step_l]
            ei = next((i for i, h in enumerate(heads) if h in result_l), None)
            skip = {i for i, h in enumerate(heads) if h in index_l}
            si = cols[0] if cols else None
            if len(cols) > 1 and si < len(cells) and STEP_INDEX.fullmatch(cells[si]):
                skip.add(si)  # a "Step" column of "Step 1" indexes: the next one has the text
                si = cols[1]
        else:
            skip = {0} if len(cells) > 1 and STEP_INDEX.fullmatch(cells[0]) else set()
            rest = [i for i in range(len(cells)) if i not in skip]
            si, ei = rest[0], rest[1] if len(rest) > 1 else None
        if si is None:
            si = next((i for i in range(len(cells)) if i not in skip and i != ei), None)
        step = cells[si] if si is not None and si < len(cells) else ""
        result = cells[ei] if ei is not None and ei < len(cells) else ""
        extra = ["%s: %s" % ((names[i] if names and i < len(names) and names[i] else "note").capitalize(), c)
                 for i, c in enumerate(cells) if c and i not in skip | {si, ei}]
        step = "; ".join(filter(None, [step] + extra))
        if step:
            steps.append(step)
            pairs.append({"step": step, "expected": result})
        if result:
            expected.append(result)
    if pairs:
        pairs = ([{"step": s, "expected": ""} for s in before] + pairs
                 + [{"step": s, "expected": ""} for s in after])
    return before + steps + after, expected, pairs


def fold_step_rows(header, records, cols, headers):
    """(records, steps header, rows folded) for a one-row-per-step export.

    Polarion's spreadsheet export writes a case's first step on the case's own
    row and each further step on a row with an empty ID, under an index column
    ("#"), a step column and an expected-result column (the profile's
    steps_headers). Such a row joins the case above it when every other cell
    it fills repeats that case's (a project/ID column does); the case's steps
    become one table that split_steps reads, a pair per row. Any other row is
    left as it is. An export without an index column comes back unchanged.
    """
    claimed = set(cols.values())

    def column(field, names):
        if cols.get(field):
            return cols[field]
        want = {label(x) for x in names}
        return next((h for h in header if h not in claimed and label(h) in want), None)

    index = next((h for h in header if h not in claimed and label(h) in {label(x) for x in headers["index"]}),
                 None)
    step = column("steps", headers["step"])
    result = column("expected", headers["expected"])
    if not index or not step:
        return records, None, 0
    per_step = {index, step, result}
    out, case, folded = [], None, 0
    for n, line, cells, problem in records:
        if case and not problem and not (cells.get(cols["id"]) or "").strip() and all(
                not (v or "").strip() or h in per_step or v == case[2].get(h) for h, v in cells.items()):
            case[4].append(cells)
            folded += 1
            continue
        case = [n, line, cells, problem, [cells]]
        out.append(case)
    rows = []
    for n, line, cells, problem, steps in out:
        if any((c.get(step) or "").strip() for c in steps):
            cells = dict(cells, **{step: "<table><tr><th>%s</th><th>%s</th><th>%s</th></tr>%s</table>" % (
                html.escape(index), html.escape(step), html.escape(result or "Expected"), "".join(
                    "<tr>%s</tr>" % "".join("<td>%s</td>" % html.escape(c.get(h) or "") for h in (index, step, result))
                    for c in steps))})
            if result:
                cells[result] = ""
        rows.append((n, line, cells, problem))
    return rows, step, folded


def normalize_pse(setup, steps, expected, headers):
    """The case's own Preconditions/Steps/Expected, and which of them it lacks.

    Whatever a case lacks, std-builder has to propose, and the stub says so.
    """
    st, ex, pairs = split_steps(steps, headers)
    ex += lines(plain(expected))
    pre = items(plain(setup))
    missing = [name for name, have in (("preconditions", pre), ("steps", st), ("expected", ex))
               if not have]
    source = "complete" if not missing else "missing" if len(missing) == 3 else "partial"
    return {"preconditions": pre, "steps": st, "expected": ex, "step_results": pairs,
            "missing": missing, "source": source}


def parse_links(cell, roles=()):
    """[(work item id, role)] from a Linked Work Items cell.

    One link per line, or per ';', '|' or ', ' before the next whole link, as
    'role: ID - title', 'role ID', 'ID - title (role)' or a bare ID, after any
    list mark. Only the ID that starts a link counts: an ID inside a title is
    title text. A part in another shape (a Polarion URL) gives its first ID
    with no role, so the case resolves or holds where it shows. A trailing
    '(…)' is a role only when it names one (LINK_ROLES, or `roles`). Roles are
    lower case, '_' read as a space.
    """
    names = {norm(r) for r in LINK_ROLES} | set(roles)
    out = []
    for part in LINK_SPLIT.split(plain(cell)):
        part = LIST_MARK.sub("", part).strip()
        m = LINK.match(part)
        if m:
            wid, role = m.group(2), m.group(1) or ""
            if not role:
                s = re.search(r"\(([A-Za-z][A-Za-z _-]*)\)\s*$", part)
                role = s.group(1) if s and norm(s.group(1)) in names else ""
        else:
            ids = WORK_ITEM.findall(re.split(r"\s[-–]\s", part, maxsplit=1)[0])
            if not ids:
                continue
            wid, role = ids[0], ""
        if wid not in [o[0] for o in out]:
            out.append((wid, " ".join(role.lower().replace("_", " ").split())))
    return out


def parse_jira(cell, jira_base, hosts, polarion_ids):
    """(links, problem, bare): every Jira issue a requirement's cell links, or why none.

    A link on the base's host, or on one of `hosts` (the profile's
    trace.jira_hosts: the same Jira under an older name), is rewritten to the
    base; a link on any other host is refused.
    """
    links, foreign = [], []
    base_host = urllib.parse.urlparse(jira_base).netloc.lower() if jira_base else None
    for m in JIRA_URL.finditer(cell or ""):
        url, key = m.group(0), m.group(1)
        if jira_base:
            if urllib.parse.urlparse(url).netloc.lower() not in {h.lower() for h in hosts} | {base_host}:
                foreign.append(url)
                continue
            url = "%s/browse/%s" % (jira_base.rstrip("/"), key)
        if key not in [k for _, k in links]:
            links.append((url, key))
    if links:
        return links, None, False
    if foreign:
        return [], "invalid-jira-url", False
    if not (cell or "").strip():
        return [], "requirement-without-jira", False
    if "://" in cell:
        if re.search(r"jira|atlassian|/browse/", cell, re.I):
            return [], "invalid-jira-url", False
        return [], "requirement-without-jira", False
    keys = WORK_ITEM.findall(cell)
    if not keys:
        return [], "requirement-without-jira", False
    # A bare key. Polarion IDs and Jira keys can share a prefix, so a key that
    # is also a Polarion work item in this export is never taken for Jira's.
    if any(k in polarion_ids for k in keys):
        return [], "bare-key-is-polarion-id", True
    if not jira_base:
        return [], "bare-key-no-base", True
    return [("%s/browse/%s" % (jira_base.rstrip("/"), k), k) for k in keys], None, True


# ------------------------------------------------------------ tests-repo scan

def dotted(expr):
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        parts.append(expr.id)
        return ".".join(reversed(parts))
    return None


def deco_name(d):
    return dotted(d.func if isinstance(d, ast.Call) else d) or ""


DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def parent_map(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def assigns_test_false(stmt):
    """The target of `x.__test__ = False` ("x", or "Cls.test_m") / `__test__ = False` (""), else None."""
    if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is False):
        return None
    for t in stmt.targets:
        if isinstance(t, ast.Name) and t.id == "__test__":
            return ""
        if isinstance(t, ast.Attribute) and t.attr == "__test__" and dotted(t.value):
            return dotted(t.value)
    return None


def skip_mark(expr):
    """'skip' or 'xfail run=False' when a mark, or a list of marks, switches a test off."""
    for d in expr.elts if isinstance(expr, (ast.List, ast.Tuple)) else [expr]:
        name = deco_name(d)
        if name.endswith("mark.skip"):
            return "skip"
        if name.endswith("mark.xfail") and isinstance(d, ast.Call) and any(
                k.arg == "run" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in d.keywords):
            return "xfail run=False"
    return None


def pytestmark_off(body):
    """Why a module's or class's `pytestmark = ...` switches its tests off, or None."""
    for s in body:
        if isinstance(s, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                             for t in s.targets) and skip_mark(s.value):
            return skip_mark(s.value)
    return None


def def_chain(node, parents):
    """The test and the defs around it, innermost first."""
    chain = []
    while isinstance(node, DEFS):
        chain.append(node)
        node = parents.get(node)
    return chain


def why_off(node, parents, tree):
    """Why a test function/class/module is switched off, or None.

    A `__test__ = False` anywhere around the test wins: unlike a skip, it keeps
    the test from being collected at all.
    ponytail: a skip inside one pytest.param(marks=...) and a __test__ = False
    inherited from a base class are not seen; the tests repo has neither.
    """
    if any(assigns_test_false(s) == "" for s in tree.body):
        return "module __test__ = False"
    chain = def_chain(node, parents)
    for i, n in enumerate(chain):
        if isinstance(n, ast.ClassDef) and any(assigns_test_false(s) == "" for s in n.body):
            return "class __test__ = False"
        # `name.__test__ = False` in an enclosing scope, by its dotted name there
        rel = n.name
        for scope in chain[i + 1:] + [tree]:
            if any(assigns_test_false(s) == rel for s in scope.body):
                return "%s __test__ = False" % ("class" if isinstance(n, ast.ClassDef) else "function")
            if isinstance(scope, ast.ClassDef):
                rel = "%s.%s" % (scope.name, rel)
    if pytestmark_off(tree.body):
        return "module pytestmark " + pytestmark_off(tree.body)
    for n in chain:
        if isinstance(n, ast.ClassDef) and pytestmark_off(n.body):
            return "class pytestmark " + pytestmark_off(n.body)
        off = next(filter(None, map(skip_mark, n.decorator_list)), None)
        if off:
            return off
    return None


def body_statements(func):
    """Statements beyond a docstring, `pass` or `...`."""
    return [n for n in func.body
            if not (isinstance(n, ast.Pass) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                                                and (isinstance(n.value.value, str) or n.value.value is Ellipsis)))]


def fixture_args(func):
    return [x.arg for x in func.args.posonlyargs + func.args.args + func.args.kwonlyargs
            if x.arg not in ("self", "cls")]


def implemented(node):
    """A test with code, or one whose fixtures do the work (`def test_x(self, server): pass`).

    A design stub has neither: the STD guide keeps fixture names out of Phase 1.
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return bool(body_statements(node) or fixture_args(node))
    return any(implemented(n) for n in ast.walk(node)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"))


def node_id(rel, node, parents):
    names = []
    while isinstance(node, DEFS):
        names.append(node.name)
        node = parents.get(node)
    return "::".join([rel] + list(reversed(names)))


def locate(call, parents):
    """(kind, the def/class/module the marker applies to, or None)."""
    node, kind = call, None
    while node in parents:
        parent = parents[node]
        if isinstance(parent, DEFS) and node in parent.decorator_list:
            return kind or "decorator", parent
        if kind is None and isinstance(parent, ast.Call) and deco_name(parent).endswith("param"):
            kind = "param"
        if isinstance(parent, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                                  for t in parent.targets):
            return "pytestmark", parents.get(parent)
        if isinstance(parent, DEFS + (ast.Module,)):
            break
        node = parent
    return kind or "other", None


def owner_fields(occ, rel, owner, parents, tree, collected):
    """Add the test a marker or docstring line belongs to: its node id, implemented, disabled, collected."""
    occ["test"] = rel if isinstance(owner, ast.Module) else node_id(rel, owner, parents)
    occ["implemented"] = implemented(owner)
    off = why_off(owner, parents, tree)
    if off:
        occ["disabled"] = off
    if collected is not None:
        occ["collected"] = any(c == occ["test"] or c.startswith(occ["test"] + "::") for c in collected)
    return occ


def scan_file(rel, text, mark, collected=None, line=None):
    """Every `mark("ID")` (the profile's ids.mark) in one file, with where and how it is used.

    With the profile's ids.line ("Polarion: {id}"), a test's docstring line naming
    its id counts too, as kind "docstring-line": a repo may name the ids that way.
    """
    text_id = mark_patterns(mark)[0]
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [{"id": m.group(1), "path": rel, "line": text.count("\n", 0, m.start()) + 1,
                 "kind": "unparsed"} for m in text_id.finditer(text)]
    parents = parent_map(tree)
    out, call_lines = [], set()
    if line:
        docs = [(n.body[0], n) for n in ast.walk(tree) if isinstance(n, DEFS + (ast.Module,)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)
                and isinstance(n.body[0].value.value, str)]
        for m in id_line_pattern(line).finditer(text):
            n = text.count("\n", 0, m.start(1)) + 1
            owner = next((o for d, o in docs if d.lineno <= n <= d.end_lineno), None)
            occ = {"id": m.group(1), "path": rel, "line": n, "kind": "docstring-line" if owner else "text"}
            out.append(owner_fields(occ, rel, owner, parents, tree, collected) if owner else occ)
            call_lines.add(n)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and deco_name(node).split(".")[-2:] == ["mark", mark]
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and WORK_ITEM.fullmatch(node.args[0].value)):
            continue
        call_lines.update((node.lineno, node.args[0].lineno))
        kind, owner = locate(node, parents)
        occ = {"id": node.args[0].value, "path": rel, "line": node.args[0].lineno, "kind": kind}
        if owner is not None:
            owner_fields(occ, rel, owner, parents, tree, collected)
        out.append(occ)
    text_lines = text.splitlines()
    for m in text_id.finditer(text):
        n = text.count("\n", 0, m.start()) + 1
        if n in call_lines:
            continue
        line = text_lines[n - 1].strip()
        kind = ("comment" if line.startswith("#")
                else "markers-entry" if re.match(r"-\s*%s\(" % re.escape(mark), line) else "text")
        out.append({"id": m.group(1), "path": rel, "line": n, "kind": kind})
    return out


def scan_repo(repo, mark, collected=None, line=None):
    """{polarion id: [occurrence]} for every `mark("ID")`, and ids.line docstring line, in a checkout."""
    head = line.split("{id}")[0].strip() if line else None
    found = {}
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            if mark not in text and not (head and head in text):
                continue
            for occ in scan_file(os.path.relpath(path, repo).replace("\\", "/"), text, mark, collected, line):
                found.setdefault(occ["id"], []).append(occ)
    return found


def read_collected(path):
    """Node ids from `pytest --collect-only -q` output, without parameters."""
    with open(path, encoding="utf-8") as f:
        return {re.sub(r"\[.*\]$", "", line.strip()) for line in f if "::" in line}


def fmt_occ(o):
    extra = [o["kind"]]
    if o.get("implemented"):
        extra.append("implemented")
    if o.get("disabled"):
        extra.append("disabled: " + o["disabled"])
    if o.get("collected") is False:
        extra.append("not collected")
    return "%s:%s (%s)" % (o["path"], o["line"], ", ".join(extra))


def implemented_evidence(occurrences):
    """Live markers, or ids.line docstring lines, on an implemented, enabled (and, if known, collected) test."""
    return [o for o in occurrences if o["kind"] in LIVE_KINDS + ("docstring-line",) and o.get("implemented")
            and not o.get("disabled") and o.get("collected") is not False]


# ------------------------------------------------------------------ W0: init

def describe_csv(path, encoding):
    if path.lower().endswith(".ods"):
        header, _, records = read_csv(path, encoding)
        return {"encoding": None, "bom": False, "delimiter": None, "header": header, "records": len(records)}
    encoding = detect_encoding(path, encoding)
    header, delimiter, records = read_csv(path, encoding)
    with open(path, "rb") as f:
        bom = f.read(3).startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"))
    return {"encoding": encoding, "bom": bom, "delimiter": delimiter, "header": header,
            "records": len(records)}


def cmd_init(a):
    run = a.run
    if os.path.exists(run_file(run, "manifest.json")):
        raise Problem("%s is already initialised: a new export gets a new run directory" % run)
    top = git(HERE, "rev-parse", "--show-toplevel")
    inside = top and os.path.realpath(run).startswith(os.path.realpath(top) + os.sep)
    if inside and git(HERE, "check-ignore", "-q", os.path.realpath(run)) is None:
        print("WARNING: %s is not ignored by git; raw export data could be committed. "
              "Keep runs under outputs/." % run)
    # Check everything before freezing anything, so a failed init can be re-run.
    prof = read_profile(a.profile)
    if prof["trace"]["via"] == "case" and a.requirements:
        raise Problem("the profile's trace.via is case: each case links its Jira, so there is no requirements "
                      "export to give")
    fixed = {}  # a state field the export's query pinned and the export left out: the values it allows
    for item in a.fixed or ():
        field, _, given = item.partition("=")
        vals = [v.strip() for v in given.split(",") if v.strip()]
        if field not in STATES or not vals:
            raise Problem("--fixed %s: give %s=VALUE[,VALUE...]" % (item, " or ".join(STATES)))
        bad = [v for v in vals if canon_of(prof, field)(v) not in {norm(x) for x in prof["export"]["values"][field]}]
        if bad:
            raise Problem("--fixed %s: %s is not in the profile's export.values.%s" % (item, ", ".join(bad), field))
        fixed[field] = vals
    srcs = [(role, src) for role, src in (("cases", a.cases), ("requirements", a.requirements)) if src]
    described = {}
    for role, src in srcs:
        if not os.path.isfile(src):
            raise Problem("no such file: %s" % src)
        described[role] = describe_csv(src, prof["export"]["encoding"])
    base = prof["repo"]["default_branch"]
    tests = repo_snapshot(a.tests_repo, base) if a.tests_repo else None
    inputs = {}
    for role, src in srcs:
        dst = run_file(run, "input", role + os.path.splitext(src)[1].lower())
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):  # left by an init that failed before its manifest
            os.chmod(dst, 0o644)
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o444)
        inputs[role] = dict(file=os.path.relpath(dst, run), source=os.path.abspath(src),
                            sha256=sha256(dst), bytes=os.path.getsize(dst), **described[role])
    manifest = {
        "tool_version": TOOL_VERSION, "created": now(),
        "profile": freeze_profile(run, a.profile, prof),
        "export": {"query": a.query, "exported_at": a.exported_at, "exported_by": a.exported_by,
                   "note": a.note, "expect_cases": a.expect_cases, "fixed": fixed},
        "single_export": not a.requirements,
        "inputs": inputs,
        "qf": repo_snapshot(HERE, required=False),
        "tests_repo": tests,
    }
    snap = manifest["tests_repo"]
    if snap and (snap["dirty"] or snap["commit"] != snap["origin_base"]):
        print("WARNING: the tests repo is %s; freeze a clean checkout of origin/%s"
              % ("dirty" if snap["dirty"] else "not at origin/" + base, base))
    save_json(run_file(run, "manifest.json"), manifest)
    print("profile: %s (%s), sha256 %s" % (prof["profile"], a.profile, manifest["profile"]["sha256"][:12]))
    for role, info in inputs.items():
        print("%s: %s, %d records, sha256 %s" % (role, info["source"], info["records"],
                                                 info["sha256"][:12]))
    if snap:
        print("tests repo: %s @ %s" % (snap["path"], snap["commit"][:12]))
    print("wrote %s" % run_file(run, "manifest.json"))
    return 0


def cmd_profile(a):
    """Re-freeze an edited profile: the manifest keeps the one it replaces."""
    manifest = load_manifest(a.run)
    prof = read_profile(a.file)
    old = manifest.get("profile")
    manifest["profile"] = freeze_profile(a.run, a.file, prof)
    if old:
        manifest.setdefault("profile_history", []).append(old)
    save_json(run_file(a.run, "manifest.json"), manifest)
    print("froze %s (sha256 %s, was %s). Re-run what it changes: ledger --force for export, selection or "
          "trace; package for ids, stubs or repo" % (a.file, manifest["profile"]["sha256"][:12],
                                                    (old or {}).get("sha256", "-")[:12]))
    return 0


def cmd_check_profile(a):
    prof = read_profile(a.file)
    print("%s: a valid profile (%s)" % (a.file, prof["profile"]))
    return 0


# ---------------------------------------------------------------- W1: ledger

def resolve_jira(links, reqs, case_ids, projects, roles):
    """(requirements, unknown links, other links, (url, key) or None, holds, detail, flags).

    Only a link with a requirement role (`roles`, or none at all) names the
    case's requirement; links with other roles are kept as context.
    """
    req_links = [(w, role) for w, role in links if not role or norm(role) in roles]
    other = [{"id": w, "role": role} for w, role in links if (w, role) not in req_links]
    found = [dict(id=w, role=role, title=reqs[w]["title"], jira=[u for u, _ in reqs[w]["jira"]],
                  keys=[k for _, k in reqs[w]["jira"]], problem=reqs[w]["problem"])
             for w, role in req_links if w in reqs]
    unknown = [w for w, _ in req_links if w not in reqs and w not in case_ids]
    flags = []
    if not links:
        return found, unknown, other, None, ["no-linked-requirement"], ["no linked work items"], flags
    if not req_links:
        return (found, unknown, other, None, ["no-linked-requirement"],
                ["no link with a requirement role (%s); its links: %s" % (
                    ", ".join(sorted(roles)), ", ".join("%(id)s (%(role)s)" % o for o in other))], flags)
    if unknown:
        return (found, unknown, other, None, ["requirement-not-in-export"],
                ["linked %s; not in the requirements export" % ", ".join(unknown)], flags)
    if not found:
        return (found, unknown, other, None, ["no-linked-requirement"],
                ["its links are test cases: %s" % ", ".join(w for w, _ in req_links)], flags)
    keys = collections.OrderedDict()
    for r in found:
        for url, key in reqs[r["id"]]["jira"]:
            keys.setdefault(key, url)
        if reqs[r["id"]]["bare"] and reqs[r["id"]]["jira"]:
            flags.append("jira-from-bare-key")
    if not keys:
        codes = sorted({r["problem"] for r in found})
        return found, unknown, other, None, codes, ["%s: %s" % (r["id"], r["problem"]) for r in found], flags
    holds, detail = [], []
    wrong = [k for k in keys if projects and k.split("-")[0] not in projects]
    if wrong:
        holds.append("wrong-jira-project")
        detail.append("Jira %s is outside %s" % (", ".join(wrong), ", ".join(sorted(projects))))
    if len(keys) > 1:
        holds.append("ambiguous-jira")
        detail.append("; ".join("%s -> %s" % (r["id"], ", ".join(r["keys"]) or r["problem"])
                                for r in found))
    if any(r["problem"] for r in found):
        flags.append("other-requirement-without-jira")
    if holds:
        return found, unknown, other, None, holds, detail, flags
    key, url = next(iter(keys.items()))
    return found, unknown, other, (url, key), [], [], flags


def cmd_ledger(a):
    run = a.run
    manifest = load_manifest(run)
    prof = load_profile(run)
    ex, tr = prof["export"], prof["trace"]
    path = run_file(run, "ledger.json")
    if os.path.exists(path) and not a.force:
        old = load_json(path)
        if any(r.get(k) for r in old["rows"] for k in ("triage", "decision", "placement", "pr")):
            raise Problem("the ledger already holds triage or review results; --force rebuilds it "
                          "and drops them")
    known = {f: {norm(v) for v in ex["values"][f]} for f in STATES}
    canon = {f: canon_of(prof, f) for f in STATES}
    roles = {norm(r) for r in tr["roles"]}
    projects = set(tr["jira_projects"])
    via_case = tr["via"] == "case"  # each case links its Jira itself: it is its own requirement

    inputs = manifest["inputs"]
    single = "requirements" not in inputs
    cases_path = run_file(run, inputs["cases"]["file"])
    header, _, records = read_csv(cases_path, inputs["cases"]["encoding"])
    fixed = (manifest.get("export") or {}).get("fixed") or {}
    required = ("id", "title") + tuple(f for f in STATES if f not in fixed) + (
        ("jira",) if via_case else ("linked",) + (("type",) if single else ()))
    cols = map_columns(header, ex["columns"], required, cases_path, FIELDS if via_case else CASE_FIELDS)
    # A state field with no column that the query pinned (init --fixed): every value it allows.
    from_query = {f: [canon[f](v) for v in fixed[f]] for f in STATES if f in fixed and f not in cols}
    input_records = len(records)
    records, step_col, folded = fold_step_rows(header, records, cols, ex["steps_headers"])
    if step_col:
        cols["steps"] = step_col
    if via_case:
        req_path, req_header, req_records, req_cols = cases_path, header, [], {}
    elif single:
        req_path, req_header, req_records = cases_path, header, records
    else:
        req_path = run_file(run, inputs["requirements"]["file"])
        req_header, _, req_records = read_csv(req_path, inputs["requirements"]["encoding"])
    if not via_case:
        req_cols = map_columns(req_header, ex["columns"], REQUIREMENT_REQUIRED, req_path, REQUIREMENT_FIELDS)
    # Every Jira-ish column counts: an empty Jira column must not hide a link in Hyperlinks.
    jira_names = {norm(n) for n in ex["columns"]["jira"]}
    jira_headers = [h for h in req_header if norm(h) in jira_names]
    type_of = {norm(v): t for t in TYPES for v in ex["types"][t]}

    def kind(value):
        """testcase, requirement, other, or None for a Type the profile does not name."""
        return type_of.get(norm(value))

    reqs, req_defects = collections.OrderedDict(), []
    for n, line, cells, problem in req_records:
        get = getter(cells, req_cols)
        if "type" in req_cols and kind(get("type")) == "testcase":
            continue
        if problem or not get("id"):
            req_defects.append("requirements row %d (line %d): %s" % (n, line, problem or "empty ID"))
            continue
        cell = "\n".join(cells.get(h) or "" for h in jira_headers)
        if get("id") in reqs:
            if reqs[get("id")]["cell"].strip() != cell.strip():
                req_defects.append("requirements row %d (line %d): %s is on an earlier row with another "
                                   "Jira link" % (n, line, get("id")))
                reqs[get("id")]["cell"] += "\n" + cell  # both links count: its cases hold as ambiguous
            continue
        reqs[get("id")] = {"title": get("title"), "status": get("status"), "cell": cell}
    case_ids = {getter(c, cols)("id") for _, _, c, _ in records} - {""}
    if via_case:  # the case's own Jira columns: the first row of an ID counts, as in the ledger
        for _, _, cells, problem in records:
            get = getter(cells, cols)
            if not problem and get("id") and not ("type" in cols and get("type") and kind(get("type")) != "testcase"):
                reqs.setdefault(get("id"), {"title": "", "status": "",
                                            "cell": "\n".join(cells.get(h) or "" for h in jira_headers)})
    ids = case_ids | set(reqs)
    for req in reqs.values():
        req["jira"], req["problem"], req["bare"] = parse_jira(req.pop("cell"), tr["jira_base"], tr["jira_hosts"],
                                                              ids)
        if via_case and req["problem"] == "requirement-without-jira":
            req["problem"] = "case-without-jira"

    repo = a.tests_repo or (manifest.get("tests_repo") or {}).get("path")
    inventory, inv_meta = {}, None
    if repo:
        collected = read_collected(a.collected) if a.collected else None
        inventory = scan_repo(repo, prof["ids"]["mark"], collected, prof["ids"]["line"])
        inv_meta = dict(repo_snapshot(repo, prof["repo"]["default_branch"]), collected_from=a.collected,
                        scanned=now(), ids=len(inventory))
        frozen = (manifest.get("tests_repo") or {}).get("commit")
        if frozen and inv_meta["commit"] != frozen:
            print("WARNING: the tests repo moved from %s (init) to %s"
                  % (frozen[:12], inv_meta["commit"][:12]))
        save_json(run_file(run, "inventory.json"), dict(inv_meta, occurrences=inventory))

    rows, first, non_cases, missing_reqs = [], {}, collections.Counter(), collections.Counter()
    values = {f: collections.Counter() for f in ("type", "status", "automation", "role")}
    for n, line, cells, problem in records:
        get = getter(cells, cols)
        k = None
        if "type" in cols and get("type"):
            values["type"][get("type")] += 1
            k = kind(get("type"))
            if not problem and k in ("requirement", "other"):
                non_cases[get("type")] += 1
                continue
        pid = get("id")
        row = {"row": n, "line": line, "polarion_id": pid, "state": None, "holds": [], "flags": [],
               "detail": [], "source": {f: get(f) for f in cols if f != "id"}}
        rows.append(row)
        if problem or not pid or not WORK_ITEM.fullmatch(pid):
            row["state"] = "invalid"
            row["detail"].append(problem or ("ID %r is not a work item ID" % pid if pid else "empty ID"))
            continue
        if len(cells) < len(header):
            row["flags"].append("short-row")  # its missing trailing cells read as empty
        if pid in first:
            row["state"] = "duplicate"
            row["duplicate_of"] = first[pid]["row"]
            if any(first[pid]["source"].get(f) != row["source"].get(f) for f in row["source"]):
                row["flags"].append("conflicting-duplicate")
            continue
        first[pid] = row
        state = {f: canon[f](get(f)) for f in STATES}
        for f in STATES:
            values[f][("query: " + " | ".join(fixed[f])) if f in from_query else get(f)] += 1
        row["existing"] = inventory.get(pid, [])
        if any(o["kind"] in LIVE_KINDS for o in row["existing"]):
            row["flags"].append("existing-marker")
            if implemented_evidence(row["existing"]):
                row["flags"].append("implemented-in-code")
            # A live marker on a test that never runs: a sync job may already show it automated.
            if any(o["kind"] in LIVE_KINDS and o.get("disabled") for o in row["existing"]):
                row["flags"].append("live-marker-on-stub")
        elif row["existing"]:
            row["flags"].append("id-mentioned-in-code")
            if implemented_evidence(row["existing"]):  # its ids.line on a test that runs
                row["flags"].append("implemented-in-code")
        row["pse"] = normalize_pse(get("setup"), get("steps"), get("expected"), ex["steps_headers"])
        if via_case:
            links = [(pid, "self")]
        else:
            links = parse_links(get("linked"), roles)
            values["role"].update(role or "(none)" for _, role in links)
        (row["requirements"], row["unknown_links"], row["other_links"], jira, holds, detail,
         flags) = resolve_jira(links, reqs, case_ids, projects, roles | ({"self"} if via_case else set()))
        missing_reqs.update(row["unknown_links"])
        if jira:
            row["jira_url"], row["jira_key"] = jira
        # One state per value the query allows; with every field in the export, just the row's own.
        variants = [dict(state, **dict(zip(from_query, combo))) for combo in itertools.product(*from_query.values())]
        hits = [next((r for r in prof["selection"]["exclude"] if matches(v, r)), None) for v in variants]
        if all(hits):
            row["state"] = "excluded"
            row["detail"].append(", ".join("%s is %s" % (f.capitalize(), v) for f, v in hits[0].items()))
            continue
        review = prof["selection"]["review_only"]
        if review and all(matches(v, review) for v in variants):
            row["flags"].append("manual-only")
        elif review and any(matches(v, review) for v in variants):
            row["flags"].append("maybe-manual-only")  # the export cannot tell: the team checks
        if "type" in cols and get("type") and k is None:
            row["holds"].append("unexpected-type")
            row["detail"].append("Type %r is not one the profile's export.types names" % get("type"))
        for field in STATES:
            if field in from_query:
                row["flags"].append("%s-from-query" % field)
                if any(hits):
                    row["holds"].append("%s-empty" % field)
                    row["detail"].append("%s is not in the export, and the query allows %s: some are excluded"
                                         % (field.capitalize(), ", ".join(fixed[field])))
            elif not state[field]:
                row["holds"].append("%s-empty" % field)
                row["detail"].append("%s is empty: not a confirmed value" % field.capitalize())
            elif state[field] not in known[field]:
                row["holds"].append("unexpected-%s" % field)
                row["detail"].append("%s %r is not one of the profile's export.values" % (field.capitalize(),
                                                                                          get(field)))
        row["holds"] += holds
        row["detail"] += detail
        row["flags"] += flags
        row["state"] = "held" if row["holds"] else "resolved"

    counts = collections.Counter(r["state"] for r in rows)
    excluded = collections.Counter(r["detail"][0] for r in rows if r["state"] == "excluded")
    held = collections.Counter(h for r in rows if r["state"] == "held" for h in r["holds"])
    unaccounted = input_records - folded - sum(non_cases.values()) - sum(counts.values())
    ledger = {
        "tool_version": TOOL_VERSION, "created": now(), "profile": profile_stamp(run),
        "columns": {"cases": cols, "requirements": req_cols, "jira": jira_headers},
        "inventory": inv_meta,
        "counts": {"input_records": input_records, "step_rows": folded, "not_a_test_case": sum(non_cases.values()),
                   "not_a_test_case_types": dict(non_cases),
                   "test_case_rows": len(rows), "states": dict(counts),
                   "excluded": dict(excluded), "holds": dict(held), "unaccounted": unaccounted},
        "values_seen": {f: dict(c) for f, c in values.items()},
        "missing_requirements": dict(missing_reqs),
        "requirement_defects": req_defects,
        "requirements": reqs,
        "rows": rows,
    }
    save_ledger(run, ledger)
    print("case columns: %s" % "; ".join("%s=%s" % kv for kv in cols.items()))
    unread = [h for h in header if h and h not in cols.values() and h not in jira_headers]
    if unread:
        print("  not read: %s" % ", ".join(unread))
    for f in from_query:
        print("  %s: no column; the query allows %s" % (f, ", ".join(fixed[f])))
    repeated = [h for h in header if REPEAT.search(h)]
    if repeated:
        print("WARNING: repeated headers, numbered: %s. The first copy of each is read unless the profile "
              "names a numbered one; check which copy holds the case's own text" % ", ".join(repeated))
    if not single:
        print("requirement columns: %s; Jira from %s" % (
            "; ".join("%s=%s" % kv for kv in req_cols.items() if kv[0] != "jira"), ", ".join(jira_headers)))
    for f in PSE_FIELDS:
        if f not in cols:
            print("WARNING: no %s column: every case reads as having none (name its header in the profile's "
                  "export.columns.%s)" % (f, f))
    print("input records %21d" % input_records)
    if folded:
        print("  step rows (folded into a case) %2d" % folded)
    print("  not a test case %17d  %s" % (sum(non_cases.values()), dict(non_cases) or ""))
    print("  test-case rows %18d" % len(rows))
    for reason, k in sorted(excluded.items()):
        print("    excluded (%s) %*d" % (reason, max(1, 19 - len(reason)), k))
    for state in ("resolved", "held", "duplicate", "invalid"):
        print("    %-30s %3d" % (state, counts.get(state, 0)))
    for code, k in sorted(held.items()):
        print("      hold %-24s %3d" % (code, k))
    print("unaccounted %23d" % unaccounted)
    expect = (manifest.get("export") or {}).get("expect_cases")
    if expect is not None and expect != len(rows):
        print("WARNING: the owner expects %d test cases; the export has %d test-case rows" % (expect, len(rows)))
    for field, c in values.items():
        if c:
            print("%s values seen: %s" % (field, ", ".join("%r x%d" % kv for kv in sorted(c.items()))))
    if missing_reqs:
        print("linked requirements missing from the requirements export (%d): %s" % (
            len(missing_reqs), ", ".join("%s x%d" % kv for kv in missing_reqs.most_common(20))))
    defects = [r for r in rows if r["state"] == "invalid" or "conflicting-duplicate" in r["flags"]]
    if defects or req_defects:
        print("Fix in the export before triage:")
        for r in defects:
            print("  row %d (line %d, %s): %s" % (r["row"], r["line"], r["polarion_id"] or "no ID",
                                                  ", ".join(r["detail"]) or "conflicting duplicate of row %d"
                                                  % r["duplicate_of"]))
        for d in req_defects:
            print("  " + d)
    short = [r["polarion_id"] for r in rows if "short-row" in r["flags"]]
    if short:
        print("Check in the export: %d row(s) had fewer cells than the header (read as empty): %s"
              % (len(short), ", ".join(short[:20])))
    print("wrote %s and %s" % (run_file(run, "ledger.json"), run_file(run, "ledger.csv")))
    if unaccounted:
        raise Failed(["%d input row(s) unaccounted for" % unaccounted])
    return 0


# ----------------------------------------------------------------- team map

def component_folder(row, teams, root):
    comp = row["source"].get("component", "")
    sub = row["source"].get("subcomponent", "")
    table = {k.lower(): v for k, v in (teams.get("components") or {}).items()}
    for key in (("%s/%s" % (comp, sub)) if sub else None, comp):
        if key and key.lower() in table:
            return rel_path(table[key.lower()], root)
    return None


def team_for_folder(folder, teams):
    best = None
    for name, t in teams["teams"].items():
        for root in t.get("roots") or []:
            if under(folder, [root]) and (best is None or len(root) > len(best[1])):
                best = (name, root)
    return best[0] if best else None


def check_teams(doc, repo, root):
    errors = []
    if not isinstance(doc, dict) or not isinstance(doc.get("teams"), dict) or not doc["teams"]:
        return ["the team map needs a `teams:` mapping"]
    for name, t in doc["teams"].items():
        if not re.fullmatch(r"[a-z0-9_-]+", str(name)):
            errors.append("team %r: use a lowercase name (letters, digits, _ -)" % name)
        t = t or {}
        roots = t.get("roots") or []
        if not roots:
            errors.append("team %s: no roots" % name)
        for r in roots:
            if rel_path(r, root) != r:
                errors.append("team %s: root %r is not a normalised path under %s/" % (name, r, root))
            elif repo and not os.path.isdir(os.path.join(repo, r)):
                errors.append("team %s: root %s does not exist in %s" % (name, r, repo))
        track = t.get("tracking_jira")
        if track and not JIRA_URL.fullmatch(track):
            errors.append("team %s: tracking_jira %r is not a Jira issue URL" % (name, track))
    owners = collections.Counter(c.lower() for t in doc["teams"].values()
                                 for c in (t or {}).get("components") or [])
    errors += ["component %r is claimed by %d teams" % (c, k) for c, k in owners.items() if k > 1]
    roots = collections.Counter(r for t in doc["teams"].values() for r in (t or {}).get("roots") or [])
    errors += ["root %s belongs to %d teams" % (r, k) for r, k in roots.items() if k > 1]
    claimed = {c.lower(): name for name, t in doc["teams"].items() for c in (t or {}).get("components") or []}
    for comp, folder in (doc.get("components") or {}).items():
        p = rel_path(folder, root)
        owner = p and team_for_folder(p, doc)
        if p != folder:
            errors.append("component %r: %r is not a normalised path under %s/" % (comp, folder, root))
        elif not owner:
            errors.append("component %r: %s is under no team's roots" % (comp, p))
        elif repo and not os.path.isdir(os.path.join(repo, p)):
            errors.append("component %r: %s does not exist in %s" % (comp, p, repo))
        elif claimed.get(comp.lower(), owner) != owner:
            errors.append("component %r: team %s claims it, but %s is %s's folder"
                          % (comp, claimed[comp.lower()], p, owner))
    return errors


def cmd_teams(a):
    with open(a.file, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    repo = a.tests_repo or (load_manifest(a.run).get("tests_repo") or {}).get("path")
    errors = check_teams(doc, repo, load_profile(a.run)["repo"]["root"])
    if errors:
        raise Failed(errors)
    shutil.copyfile(a.file, run_file(a.run, "teams.yaml"))
    print("froze %s (sha256 %s): %d team(s), %d component folder(s), approved by %s on %s"
          % (a.file, sha256(a.file)[:12], len(doc["teams"]), len(doc.get("components") or {}),
             doc.get("approved_by") or "(nobody yet)", doc.get("approved_on") or "-"))
    return 0


# ----------------------------------------------------------------- W2: triage

def full_title(src):
    """A case's title. An export can cut a long one short ("…" or "..."): then
    the description's first line, when it starts with what is left."""
    title = (src.get("title") or "").strip()
    cut = re.sub(r"\s*(?:\.\.\.|…)$", "", title)
    if cut == title or not cut:
        return title
    first = next((re.sub(r"\s+", " ", x).strip() for x in plain(src.get("description", "")).splitlines()
                  if x.strip()), "")
    return first if first.startswith(re.sub(r"\s+", " ", cut)) else title


def case_brief(r):
    src = r["source"]
    return {"polarion_id": r["polarion_id"], "row": r["row"], "title": full_title(src),
            "status": src.get("status", ""), "automation": src.get("automation", ""),
            "component": src.get("component", ""), "updated": src.get("updated", ""),
            "pse": r.get("pse"), "description": re.sub(r"\s+", " ", plain(src.get("description", ""))),
            "hyperlinks": src.get("hyperlinks", ""), "flags": r["flags"],
            "existing": [fmt_occ(o) for o in r.get("existing", [])]}


def latest_context(run, key):
    """The newest context file for a Jira key: names sort by their UTC stamp."""
    d = run_file(run, "triage", "context")
    names = sorted(n for n in (os.listdir(d) if os.path.isdir(d) else [])
                   if n.startswith(key + "@") and n.endswith(".json"))
    return names[-1] if names else None


def cmd_triage_queue(a):
    ledger = load_ledger(a.run)
    rows = ledger["rows"]
    defects = [r for r in rows if r["state"] == "invalid" or "conflicting-duplicate" in r["flags"]]
    if defects and not a.allow_defects:
        raise Problem("%d export defect(s) (invalid or conflicting duplicate rows) — fix the export "
                      "first, or pass --allow-defects" % len(defects))
    groups = collections.OrderedDict()
    for r in rows:
        if r["state"] == "resolved":
            groups.setdefault(r["jira_key"], []).append(r)
    out = []
    for key, members in groups.items():
        req_ids = {x["id"] for r in members for x in r["requirements"] if x["role"] != "self"}
        ids = {r["polarion_id"] for r in members}
        siblings = [{"polarion_id": r["polarion_id"], "title": r["source"].get("title", ""),
                     "state": r["state"], "automation": r["source"].get("automation", ""),
                     "steps": r.get("pse", {}).get("steps", []),
                     "existing": [fmt_occ(o) for o in r.get("existing", [])]}
                    for r in rows if r["state"] in ("resolved", "held", "excluded")
                    and r["polarion_id"] not in ids
                    and (r.get("jira_key") == key or req_ids & {x["id"] for x in r.get("requirements", [])})]
        out.append({"jira_key": key, "jira_url": members[0]["jira_url"],
                    "requirements": sorted(req_ids), "cases": [case_brief(r) for r in members],
                    "siblings": siblings,
                    "context_file": "triage/context/%s@<UTC stamp>.json" % key,
                    "verdict_file": "triage/verdicts/%s.json" % key})
    queue = {"created": now(), "profile": profile_stamp(a.run), "groups": out,
             "how": "skills/polarion-migration/SKILL.md, W2; agents/polarion-triager.md"}
    for d in ("context", "verdicts"):
        os.makedirs(run_file(a.run, "triage", d), exist_ok=True)
    save_json(run_file(a.run, "triage", "queue.json"), queue)
    print("queued %d requirement group(s), %d case(s) -> %s"
          % (len(out), sum(len(g["cases"]) for g in out), run_file(a.run, "triage", "queue.json")))
    held = sum(1 for r in rows if r["state"] == "held")
    if held:
        print("%d held case(s) stay out of triage; their holds name the missing data" % held)
    return 0


def test_exists(repo, node):
    """Whether root/...py::[Class::]name names a def (in that class) in the repo."""
    path, _, rest = node.partition("::")
    full = os.path.join(repo, path)
    if not os.path.isfile(full):
        return False
    with open(full, encoding="utf-8", errors="replace") as f:
        text = f.read()
    try:
        body = ast.parse(text).body
    except SyntaxError:
        return re.search(r"\bdef %s\b" % re.escape(rest.split("::")[-1]), text) is not None
    for name in rest.split("::"):
        node = next((n for n in body if isinstance(n, DEFS) and n.name == name), None)
        if node is None:
            return False
        body = node.body
    return True


def check_verdicts(group, doc, ctx, ctx_name, root, repo=None):
    errs = []
    node = test_node(root)
    where = "verdicts/%s.json" % group["jira_key"]
    if doc.get("jira_key") != group["jira_key"]:
        errs.append("%s: jira_key is %r" % (where, doc.get("jira_key")))
    if doc.get("context_snapshot") != ctx_name:
        errs.append("%s: context_snapshot %r is not the latest context, %s"
                    % (where, doc.get("context_snapshot"), ctx_name))
    want = {c["polarion_id"]: c for c in group["cases"]}
    seen = set()
    for c in doc.get("cases") or []:
        pid = c.get("polarion_id")
        at = "%s %s" % (where, pid)
        if pid not in want:
            errs.append("%s: not a case of this group" % at)
            continue
        if pid in seen:
            errs.append("%s: listed twice" % at)
        seen.add(pid)
        verdict = c.get("verdict")
        if verdict not in VERDICTS:
            errs.append("%s: verdict %r is not one of %s" % (at, verdict, ", ".join(VERDICTS)))
        if not str(c.get("rationale") or "").strip():
            errs.append("%s: no rationale" % at)
        if c.get("uncertainty") not in UNCERTAINTY:
            errs.append("%s: uncertainty must be one of %s" % (at, ", ".join(UNCERTAINTY)))
        if not c.get("proposed_team"):
            errs.append("%s: no proposed_team (use \"unknown\")" % at)
        evidence = c.get("evidence") or []
        for e in evidence:
            if not (isinstance(e, dict) and str(e.get("claim") or "").strip()
                    and SOURCE_REF.match(str(e.get("source") or ""))):
                errs.append("%s: evidence %r needs a claim and a source (a URL, or "
                            "repo@commit:path:line)" % (at, e))
        if verdict != "needs-investigation" and not evidence:
            errs.append("%s: %s needs evidence" % (at, verdict))
        manual = "manual-only" in want[pid]["flags"]
        if manual and verdict != "manual-only-review":
            errs.append("%s: a manual-only case (the profile's selection.review_only) gets manual-only-review" % at)
        if ctx.get("error") and not manual and verdict != "needs-investigation":
            errs.append("%s: the Jira fetch failed (%s), so the verdict is needs-investigation"
                        % (at, ctx["error"]))
        tests = covered_list(c.get("covered_by"))
        if verdict in ("covered-by-implemented-test", "designed-as-stub") and not tests:
            errs.append("%s: %s needs covered_by: the test(s), %s/...py::name" % (at, verdict, root))
        if any(not node.match(t) for t in tests):
            errs.append("%s: covered_by names tests as %s/...py::Class::test_name, no [params]" % (at, root))
        elif repo:
            errs += ["%s: covered_by %s is not in the tests repo" % (at, t) for t in tests
                     if not test_exists(repo, t)]
        gaps = c.get("gaps") or []
        if not isinstance(gaps, list) or not all(isinstance(g, str) for g in gaps):
            errs.append("%s: gaps is a list of strings" % at)
        if c.get("suggested_jira") and not JIRA_URL.fullmatch(str(c["suggested_jira"])):
            errs.append("%s: suggested_jira %r is not a Jira issue URL" % (at, c["suggested_jira"]))
    for pid in sorted(set(want) - seen):
        errs.append("%s: no verdict for %s" % (where, pid))
    return errs


def covered_list(value):
    """covered_by as a list: one test, or several (push/pull twins)."""
    if not value:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def check_context(ctx, key, name):
    """The context file's own shape and sources; its claims back the verdicts."""
    errs = []
    if ctx.get("jira_key") != key:
        errs.append("context/%s: jira_key is %r" % (name, ctx.get("jira_key")))
    if not ctx.get("fetched_at") or "error" not in ctx:
        errs.append("context/%s: needs fetched_at and error (null when the Jira fetch worked)" % name)
    for section in ("product", "tests_repo"):
        for e in ctx.get(section) or []:
            if not (isinstance(e, dict) and str(e.get("claim") or "").strip()
                    and SOURCE_REF.match(str(e.get("source") or ""))):
                errs.append("context/%s: %s entry %r needs a claim and a source" % (name, section, e))
    return errs


def context_signals(ctx):
    jira = ctx.get("jira") or {}
    out = []
    if norm(jira.get("resolution")) in RETIRE_RESOLUTIONS:
        out.append("Jira resolution %s (a signal, not a rule)" % jira.get("resolution"))
    for link in jira.get("links") or []:
        if "obsolet" in norm(link.get("type")) or "supersed" in norm(link.get("type")):
            out.append("Jira %s %s" % (link.get("type"), link.get("key")))
    for pr in ctx.get("prs") or []:
        # A revert names its PR; "not checked" (the triager's own marker) is no signal.
        if re.search(r"https?://|\d", str(pr.get("reverted_by") or "")):
            out.append("PR %s reverted by %s" % (pr.get("url"), pr.get("reverted_by")))
    return out


def cmd_triage_merge(a):
    run = a.run
    ledger = load_ledger(run)
    queue = load_json(run_file(run, "triage", "queue.json"))
    repo = (load_manifest(run).get("tests_repo") or {}).get("path")
    root = load_profile(run)["repo"]["root"]
    by_id = {r["polarion_id"]: r for r in ledger["rows"] if r["state"] == "resolved"}
    errors, merged, pending = [], 0, []
    groups = [g for g in queue["groups"] if not a.group or g["jira_key"] == a.group]
    if a.group and not groups:
        raise Problem("no group %s in the queue" % a.group)
    for g in groups:
        vpath = run_file(run, g["verdict_file"])
        if not os.path.exists(vpath):
            pending += [c["polarion_id"] for c in g["cases"]]
            continue
        ctx_name = latest_context(run, g["jira_key"])
        if not ctx_name:
            errors.append("%s: no context file in triage/context/ for its verdicts" % g["jira_key"])
            continue
        ctx = load_json(run_file(run, "triage", "context", ctx_name))
        doc = load_json(vpath)
        errs = check_context(ctx, g["jira_key"], ctx_name) + check_verdicts(g, doc, ctx, ctx_name, root, repo)
        errs += ["%s: %s is no longer resolved under this Jira in the ledger; re-run `triage queue`"
                 % (g["jira_key"], c["polarion_id"]) for c in g["cases"]
                 if (by_id.get(c["polarion_id"]) or {}).get("jira_key") != g["jira_key"]]
        if errs:
            errors += errs
            continue
        signals = context_signals(ctx)
        jira = {k: (ctx.get("jira") or {}).get(k) for k in ("type", "status", "resolution", "summary")}
        for c in doc["cases"]:
            row = by_id[c["polarion_id"]]
            new = {"verdict": c["verdict"], "rationale": c["rationale"], "uncertainty": c["uncertainty"],
                   "proposed_team": c["proposed_team"], "evidence": c.get("evidence") or [],
                   "covered_by": covered_list(c.get("covered_by")), "gaps": c.get("gaps") or [],
                   "suggested_jira": c.get("suggested_jira"), "context": ctx_name, "jira": jira,
                   "signals": signals, "model": doc.get("model"), "merged": now()}
            old = row.get("triage")
            if old and (old["verdict"], old["context"]) != (new["verdict"], new["context"]):
                row.setdefault("triage_history", []).append(old)
            row["triage"] = new
            merged += 1
    if a.dry_run:
        print("checked %d verdict(s); nothing written (--dry-run)" % merged)
        if errors:
            raise Failed(errors)
        return 0
    save_ledger(run, ledger)
    print("merged %d verdict(s); %d case(s) still without a verdict" % (merged, len(pending)))
    verdicts = collections.Counter(r["triage"]["verdict"] for r in by_id.values() if r.get("triage"))
    for v in VERDICTS:
        print("  %-28s %d" % (v, verdicts.get(v, 0)))
    if errors:
        raise Failed(errors)
    return 0


# ----------------------------------------------------------------- W3: review

SHEET = ("polarion_id", "team", "row", "title", "source_status", "source_automation", "state", "holds",
         "flags", "jira_url", "jira_candidates", "requirements", "existing_code", "triage_verdict",
         "triage_uncertainty", "triage_rationale", "triage_covered_by", "triage_gaps",
         "triage_suggested_jira", "triage_evidence",
         "decision", "chosen_jira", "pse_note", "existing_test", "attach_id", "retire_reason",
         "polarion_owner", "reviewer", "date", "rationale", "sheet_version")
FILL = SHEET[SHEET.index("decision"):SHEET.index("sheet_version")]
YES, NO = {"yes", "y", "true"}, {"no", "n", "false"}


def fill_value(column, value):
    """A sheet cell the way an import reads it: spreadsheets reformat dates and booleans."""
    v = (value or "").strip()
    if column == "decision":
        return v.lower()
    if column == "attach_id":
        return "yes" if v.lower() in YES else "no" if v.lower() in NO else v.lower()
    if column == "date":
        return v[:10]  # "2026-10-08 00:00:00" from a spreadsheet
    if column == "chosen_jira" and JIRA_URL.fullmatch(v):
        return JIRA_URL.fullmatch(v).group(1)  # the import rewrites the host; the issue is what counts
    return v


def case_ids(value):
    """An STD scenario's polarion_id as a list: one case's id, or several when a test checks what
    several cases share."""
    return [value] if isinstance(value, str) and value else [v for v in value or [] if isinstance(v, str) and v]


def case_jira(row):
    """The Jira requirement a case's stubs link: the team's choice, else the one traced from Polarion."""
    return (row.get("decision") or {}).get("chosen_jira") or row.get("jira_url")


def stub_inputs(row):
    """The parts of a team's decision that its packaged stub was built from."""
    d = row.get("decision") or {}
    return {k: d.get(k) or "" for k in ("decision", "chosen_jira", "pse_note")}


def team_of(row, teams, root):
    """The folder map, then the teams' own components, then the triage's proposal."""
    if teams:
        folder = component_folder(row, teams, root)
        team = folder and team_for_folder(folder, teams)
        if team:
            return team
        comp = row["source"].get("component", "").lower()
        for name, t in teams["teams"].items():
            if comp and comp in [c.lower() for c in (t or {}).get("components") or []]:
                return name
        proposal = (row.get("triage") or {}).get("proposed_team")
        if proposal in teams["teams"]:
            return proposal
    return "unassigned"


def sheet_row(r):
    t = r.get("triage") or {}
    d = r.get("decision") or {}
    out = {"polarion_id": r["polarion_id"], "team": r.get("team") or "", "row": r["row"],
           "title": full_title(r["source"]),
           "source_status": r["source"].get("status", ""),
           "source_automation": r["source"].get("automation", ""), "state": r["state"],
           "holds": "; ".join(r["holds"] + r["detail"]) if r["holds"] else "",
           "flags": " ".join(r["flags"]), "jira_url": r.get("jira_url") or "",
           "jira_candidates": " ".join(u for x in r.get("requirements", []) for u in x["jira"]),
           "requirements": " ".join("%s (%s)" % (x["id"], x["role"] or "link")
                                    for x in r.get("requirements", [])),
           "existing_code": "; ".join(fmt_occ(o) for o in r.get("existing", [])),
           "triage_verdict": t.get("verdict", ""), "triage_uncertainty": t.get("uncertainty", ""),
           "triage_rationale": t.get("rationale", ""),
           "triage_covered_by": " ".join(covered_list(t.get("covered_by"))),
           "triage_gaps": " | ".join(t.get("gaps") or []),
           "triage_suggested_jira": t.get("suggested_jira") or "",
           "triage_evidence": " | ".join("%s <%s>" % (e["claim"], e["source"])
                                         for e in t.get("evidence") or [])}
    out.update({c: d.get(c, "") for c in FILL})
    out["sheet_version"] = r.get("sheet_version", "")
    return out


def cmd_review_sheets(a):
    run = a.run
    ledger = load_ledger(run)
    teams = load_teams(run, required=False)
    rows = collections.OrderedDict((r["polarion_id"], r) for r in ledger["rows"]
                                   if r["state"] in ("resolved", "held"))
    review = run_file(run, "review")
    old = sorted(n for n in (os.listdir(review) if os.path.isdir(review) else []) if n.endswith(".csv"))
    names = set((teams or {}).get("teams") or {}) | {"unassigned"}
    old = [n for n in old if n[:-len(".csv")] in names]  # other files there are the reviewers' own
    if not a.force:  # a sheet's edits that were never imported would be lost
        pending = []
        for name in old:
            for _, _, cells, _ in read_csv(os.path.join(review, name), "utf-8-sig")[2]:
                r = rows.get((cells.get("polarion_id") or "").strip())
                # A move needs a reviewer but makes no decision: that cell counts with a decision only.
                compare = ("team",) + tuple(c for c in FILL if c != "reviewer" or (r or {}).get("decision"))
                if r and any(fill_value(c, cells.get(c)) != fill_value(c, sheet_row(r)[c]) for c in compare):
                    pending.append("%s %s" % (name, r["polarion_id"]))
        if pending:
            raise Problem("edits not imported yet: %s. Import them first, or --force overwrites them"
                          % ", ".join(pending))
    by_team = collections.OrderedDict()
    root = load_profile(run)["repo"]["root"]
    for r in rows.values():
        if not r.get("team_set_by"):  # a reviewer's reassignment sticks
            r["team"] = team_of(r, teams, root)
        by_team.setdefault(r["team"], []).append(r)
    version = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    for team, members in by_team.items():
        for r in members:
            r["sheet_version"] = "%s@%s" % (team, version)
        path = run_file(run, "review", team + ".csv")
        write_csv(path, SHEET, [sheet_row(r) for r in members])
        print("%s: %d case(s) -> %s" % (team, len(members), path))
    for name in old:
        if name[:-len(".csv")] not in by_team:
            os.remove(os.path.join(review, name))
            print("removed %s: none of its cases is that team's any more" % name)
    save_ledger(run, ledger)
    return 0


def cmd_review_import(a):
    run = a.run
    ledger = load_ledger(run)
    repo = a.tests_repo or (load_manifest(run).get("tests_repo") or {}).get("path")
    header, _, records = read_csv(a.sheet, "utf-8-sig")
    missing = [c for c in ("polarion_id", "row", "sheet_version") + FILL if c not in header]
    if missing:
        raise Problem("%s lacks column(s) %s: regenerate it with `review sheets`"
                      % (a.sheet, ", ".join(missing)))
    rows = {r["polarion_id"]: r for r in ledger["rows"] if r["state"] in ("resolved", "held")}
    teams = load_teams(run, required=False)
    trackers = {m.group(1) for t in ((teams or {}).get("teams") or {}).values()
                for m in [JIRA_URL.fullmatch((t or {}).get("tracking_jira") or "")] if m}
    prof = load_profile(run)
    projects, base, hosts = set(prof["trace"]["jira_projects"]), prof["trace"]["jira_base"], prof["trace"]["jira_hosts"]
    root = prof["repo"]["root"]
    errors, updates, moves, seen = [], [], [], {}
    for n, _, cells, problem in records:
        get = getter(cells, {c: c for c in header})
        decision = fill_value("decision", get("decision"))
        at = "%s row %d (%s)" % (os.path.basename(a.sheet), n, get("polarion_id"))
        row = rows.get(get("polarion_id"))
        if get("polarion_id") in seen:
            errors.append("%s: also on row %d of the sheet" % (at, seen[get("polarion_id")]))
            continue
        seen[get("polarion_id")] = n
        if row and get("sheet_version") != row.get("sheet_version"):
            if any(get(c) for c in FILL) or get("team") != row.get("team"):
                errors.append("%s: comes from an older sheet (%s); the case is on %s now: fill that one"
                              % (at, get("sheet_version") or "no version", row.get("sheet_version")))
            continue
        if row and get("row") != str(row["row"]):
            errors.append("%s: the ledger has this case on row %d, the sheet says %r: it was re-sorted "
                          "or edited out of line; regenerate it" % (at, row["row"], get("row")))
            continue
        team = row.get("team") if row else None
        if row and get("team") and get("team") != row.get("team"):
            if not teams or get("team") not in teams["teams"]:
                errors.append("%s: team %r is not in teams.yaml" % (at, get("team")))
            elif not get("reviewer"):
                errors.append("%s: moving a case to another team needs a reviewer" % at)
            else:
                moves.append((row, get("team"), get("reviewer")))
                team = get("team")
        if not decision:
            if row and row.get("decision"):
                errors.append("%s: the decision cell is empty, but %s was imported: to withdraw a "
                              "decision, write hold" % (at, row["decision"]["decision"]))
            continue
        if problem or not row:
            errors.append("%s: %s" % (at, problem or "not an eligible case in the ledger"))
            continue
        if decision not in DECISIONS:
            errors.append("%s: decision %r is not one of %s" % (at, decision, ", ".join(DECISIONS)))
        for c in ("reviewer", "rationale"):
            if not get(c):
                errors.append("%s: %s is required" % (at, c))
        try:
            datetime.date.fromisoformat(fill_value("date", get("date")))
        except ValueError:
            errors.append("%s: date must be YYYY-MM-DD" % at)
        chosen = get("chosen_jira")
        m = JIRA_URL.fullmatch(chosen) if chosen else None
        if chosen and not m:
            errors.append("%s: chosen_jira %r is not a Jira issue URL" % (at, chosen))
        elif m and m.group(1) in trackers:
            errors.append("%s: chosen_jira %s is a team's tracking Jira, not the case's own requirement"
                          % (at, m.group(1)))
        elif m and projects and m.group(1).split("-")[0] not in projects:
            errors.append("%s: chosen_jira %s is outside %s" % (at, chosen, ", ".join(sorted(projects))))
        elif m and base:  # the ledger's form of a Jira link: the base host, no query
            links, bad, _ = parse_jira(chosen, base, hosts, set())
            if bad:
                errors.append("%s: chosen_jira %s is not on %s" % (at, chosen, base))
            else:
                chosen = links[0][0]
        if decision == "migrate" and not (chosen or row.get("jira_url")):
            errors.append("%s: the Jira link is on hold (%s): name it in chosen_jira"
                          % (at, ", ".join(sorted(set(row["holds"]) & JIRA_HOLDS))))
        if decision == "migrate" and not (teams and team in teams["teams"]):
            errors.append("%s: migrate needs a team from teams.yaml: put it in the team cell" % at)
        if decision == "link-existing":
            test = get("existing_test")
            if not test_node(root).match(test):
                errors.append("%s: existing_test must be %s/...py::name" % (at, root))
            elif repo and not test_exists(repo, test):
                errors.append("%s: %s is not in %s" % (at, test, repo))
            if fill_value("attach_id", get("attach_id")) not in ("yes", "no"):
                errors.append("%s: attach_id must be yes or no" % at)
        if decision == "retire":
            for c in ("retire_reason", "polarion_owner"):
                if not get(c):
                    errors.append("%s: retire needs %s" % (at, c))
        updates.append((row, dict({c: fill_value(c, get(c)) for c in FILL}, chosen_jira=chosen,
                                  sheet=os.path.basename(a.sheet), imported=now())))
    if errors:
        raise Failed(errors)
    for row, d in updates:
        row["decision"] = d
    for row, team, reviewer in moves:
        row["team"], row["team_set_by"] = team, reviewer
    save_ledger(run, ledger)
    decided = collections.Counter(d["decision"] for _, d in updates)
    print("imported %d decision(s) from %s: %s" % (len(updates), a.sheet, dict(decided)))
    pending = [r["polarion_id"] for r in rows.values() if not r.get("decision")]
    print("%d eligible case(s) have no decision yet" % len(pending))
    return 0


def cmd_review_calibrate(a):
    run = a.run
    ledger = load_ledger(run)
    rows = [r for r in ledger["rows"] if r.get("triage") and r.get("decision")]
    matrix = collections.defaultdict(collections.Counter)
    for r in rows:
        matrix[r["triage"]["verdict"]][r["decision"]["decision"]] += 1
    per_verdict, disagreements = {}, []
    for v in VERDICTS:
        n = sum(matrix[v].values())
        expected = EXPECTED_DECISION.get(v)
        agree = matrix[v][expected] if expected else None
        per_verdict[v] = {"reviewed": n, "expected_decision": expected, "agreed": agree,
                          "rate": round(agree / n, 2) if expected and n else None,
                          "decisions": dict(matrix[v])}
    for r in rows:
        v, d = r["triage"]["verdict"], r["decision"]["decision"]
        if EXPECTED_DECISION.get(v) and EXPECTED_DECISION[v] != d:
            disagreements.append({"polarion_id": r["polarion_id"], "verdict": v, "decision": d,
                                  "triage_rationale": r["triage"]["rationale"],
                                  "review_rationale": r["decision"]["rationale"]})
    false_retire = [x for x in disagreements if x["verdict"] == "retire-candidate"
                    and x["decision"] in ("migrate", "link-existing")]
    no_evidence = [r["polarion_id"] for r in rows
                   if r["triage"]["verdict"] == "needs-investigation" or not r["triage"]["evidence"]]
    scored = [x for x in per_verdict.values() if x["expected_decision"]]
    total = sum(x["reviewed"] for x in scored)
    report = {"created": now(), "reviewed_with_verdict": len(rows),
              "overall_agreement": round(sum(x["agreed"] for x in scored) / total, 2) if total else None,
              "per_verdict": per_verdict, "disagreements": disagreements,
              "false_retirement_proposals": false_retire, "missing_evidence": no_evidence,
              "note": "Descriptive for this sample only, not a claim of general accuracy."}
    save_json(run_file(run, "review", "calibration.json"), report)
    md = ["# Triage calibration", "", report["note"], "",
          "Reviewed cases with a triage verdict: %d. Overall agreement: %s." % (
              len(rows), "n/a" if report["overall_agreement"] is None else report["overall_agreement"]),
          "", "| Verdict | Reviewed | Expected decision | Agreed | Decisions |", "|---|---|---|---|---|"]
    for v, x in per_verdict.items():
        md.append("| %s | %d | %s | %s | %s |" % (v, x["reviewed"], x["expected_decision"] or "-",
                                                 "-" if x["agreed"] is None else x["agreed"],
                                                 ", ".join("%s %d" % kv for kv in sorted(x["decisions"].items()))))
    md += ["", "False retirement proposals: %d" % len(false_retire)]
    md += ["- %(polarion_id)s: %(verdict)s -> %(decision)s (%(review_rationale)s)" % x for x in false_retire]
    md += ["", "Disagreements: %d" % len(disagreements)]
    md += ["- %(polarion_id)s: %(verdict)s -> %(decision)s" % x for x in disagreements]
    md += ["", "Needs-investigation or no evidence: %s" % (", ".join(no_evidence) or "none")]
    with open(run_file(run, "review", "calibration.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print("\n".join(md))
    return 0


# ------------------------------------------------------------ W4: scenarios

def team_rows(ledger, team, decision="migrate"):
    return [r for r in ledger["rows"] if r.get("team") == team
            and (r.get("decision") or {}).get("decision") == decision]


def tracking(teams, team):
    url = (teams["teams"].get(team) or {}).get("tracking_jira")
    if not url:
        raise Problem("team %s has no tracking_jira in teams.yaml: the owner supplies one per "
                      "team batch" % team)
    return url, JIRA_URL.fullmatch(url).group(1)


def requirement_title(row, key):
    for x in row.get("requirements", []):
        if key in x["keys"]:
            return x["title"]
    return None


def cmd_scenarios(a):
    run = a.run
    ledger = load_ledger(run)
    teams = load_teams(run)
    prof = load_profile(run)
    priority = {norm(k): v for k, v in prof["export"]["priority"].items()}
    validate_std = std_validator()
    names = [a.team] if a.team else list(teams["teams"])
    for team in names:
        if team not in teams["teams"]:
            raise Problem("no team %r in teams.yaml" % team)
        rows = team_rows(ledger, team)
        if not rows:
            print("%s: no approved migrate case; nothing to generate (a valid result)" % team)
            m = JIRA_URL.fullmatch((teams["teams"].get(team) or {}).get("tracking_jira") or "")
            stale = m and os.path.join(a.outputs, m.group(1), "input", m.group(1) + "_scenarios.yaml")
            if stale and os.path.exists(stale):
                print("WARNING: an earlier scenario list is still at %s: delete it before /std-builder" % stale)
            continue
        url, key = tracking(teams, team)
        scenarios = []
        for i, r in enumerate(rows, 1):
            jira = r["decision"].get("chosen_jira") or r["jira_url"]
            jkey = JIRA_URL.fullmatch(jira).group(1)
            s = {"scenario_id": i, "polarion_id": r["polarion_id"], "requirement_id": jkey,
                 "jira_url": jira}
            summary = requirement_title(r, jkey)
            if summary:
                s["requirement_summary"] = summary
            s.update(prof["scenarios"]["label"])
            importance = r["source"].get("importance", "")
            s["priority"] = priority.get(norm(importance), "P2")
            s["priority_comment"] = ("%s — Polarion importance %s" % (s["priority"], importance) if importance
                                     else "P2 — Polarion sets no importance")
            s["description"] = full_title(r["source"])
            for field in ("preconditions", "steps", "expected"):
                if r["pse"][field]:
                    s[field] = r["pse"][field]
            s["source_pse"] = r["pse"]["source"]
            if r["pse"]["missing"]:
                s["source_missing"] = r["pse"]["missing"]
            if any(p["expected"] for p in r["pse"]["step_results"]):
                s["step_results"] = r["pse"]["step_results"]
            if r["decision"].get("pse_note"):
                s["review_note"] = r["decision"]["pse_note"]
            desc = re.sub(r"\s+", " ", plain(r["source"].get("description", ""))).strip()
            if desc:
                s["source_description"] = desc
            scenarios.append(s)
            r["scenario"] = {"tracking_jira": url, "scenario_id": i}
        doc = {"source": "polarion",
               "context": {"jira_id": key, "title": "Polarion migration: %s" % team,
                           "feature_description": "Polarion test cases the %s team approved for "
                           "migration. Each keeps its Polarion id and links its own Jira "
                           "requirement." % team,
                           "jira_url": url},
               "scenarios": scenarios}
        rep = validate_std.validate_scenarios(doc)
        if rep.errors:
            raise Failed(["%s: %s" % (team, e) for e in rep.errors])
        out = os.path.join(a.outputs, key, "input", key + "_scenarios.yaml")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)
        print("%s: %d scenario(s) -> %s (next: /std-builder %s)" % (team, len(scenarios), out, key))
    save_ledger(run, ledger)
    return 0


# ---------------------------------------------------------------- W4: place

def candidate_folders(repo, roots):
    """Existing folders under the team's roots that hold tests, with a few names each."""
    out = []
    for root in roots:
        for d, dirs, files in os.walk(os.path.join(repo, root)):
            dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS)
            tests = sorted(f for f in files if f.startswith("test_") and f.endswith(".py"))
            if not tests:
                continue
            names = []
            for f in tests:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                    names += re.findall(r"^\s*def (test_\w+)", fh.read(), re.M)
                if len(names) >= 3:
                    break
            out.append({"folder": os.path.relpath(d, repo).replace("\\", "/"), "modules": tests[:5],
                        "tests": names[:3]})
    return out


def read_owner_sheet(path):
    if not os.path.exists(path):
        return {}
    _, _, records = read_csv(path, "utf-8-sig")
    return {c.get("polarion_id", "").strip(): c for _, _, c, _ in records if c.get("folder", "").strip()}


def cmd_place(a):
    run = a.run
    ledger = load_ledger(run)
    teams = load_teams(run)
    if not (teams.get("approved_by") and teams.get("approved_on")):
        raise Problem("teams.yaml has no approved_by/approved_on: the team approves the "
                      "component-to-folder map before placement")
    team = a.team
    roots = (teams["teams"].get(team) or {}).get("roots") or []
    if not roots:
        raise Problem("no team %r with roots in teams.yaml" % team)
    prof = load_profile(run)
    root = prof["repo"]["root"]
    repo = tests_repo(run, a.tests_repo, root)
    inventory = scan_repo(repo, prof["ids"]["mark"], line=prof["ids"]["line"])
    head = git(repo, "rev-parse", "HEAD")
    rows = team_rows(ledger, team)
    candidates = candidate_folders(repo, roots)
    folders = {c["folder"] for c in candidates}
    model = {}
    mpath = run_file(run, "placement", team + ".model.json")
    if os.path.exists(mpath):
        model = {c["polarion_id"]: c for c in load_json(mpath).get("cases") or []}
    owner = read_owner_sheet(run_file(run, "placement", team + ".owner.csv"))
    approved = {r["polarion_id"] for r in rows}
    errors = ["owner sheet: %s is not an approved migrate case of %s" % (pid, team)
              for pid in sorted(set(owner) - approved)]
    errors += ["model file: %s is not an approved migrate case of %s" % (pid, team)
               for pid in sorted(set(model) - approved)]
    cases = []
    for r in rows:
        pid = r["polarion_id"]
        key = JIRA_URL.fullmatch(r["decision"].get("chosen_jira") or r["jira_url"]).group(1)
        p = {"polarion_id": pid, "layer": "unplaced", "folder": None, "confidence": None,
             "evidence": [], "candidates": []}
        sib_ids = {x["polarion_id"] for x in ledger["rows"] if x["polarion_id"] != pid
                   and x["state"] != "invalid"
                   and key in [k for q in x.get("requirements", []) for k in q["keys"]]}
        sib = [o for s in sorted(sib_ids) for o in implemented_evidence(inventory.get(s, []))]
        tally = collections.Counter(os.path.dirname(o["path"]) for o in sib)
        inside = collections.Counter({f: k for f, k in tally.items() if under(f, roots)})
        if inside:
            folder, k = inside.most_common(1)[0]
            share = k / sum(tally.values())
            p["evidence"] = ["%s (sibling %s)" % (fmt_occ(o), o["id"]) for o in sib]
            if share == 1:
                p.update(layer="sibling", folder=folder, confidence=0.95)
            elif share > 0.5:
                p.update(layer="sibling", folder=folder, confidence=0.75)
            else:
                p["candidates"] = sorted(inside)
        elif tally:
            p["evidence"] = ["siblings only outside %s: %s" % (", ".join(roots), ", ".join(sorted(tally)))]
        if p["layer"] == "unplaced":
            folder = component_folder(r, teams, root)
            if folder and under(folder, roots):
                p.update(layer="folder-map", folder=folder, confidence=0.9,
                         evidence=p["evidence"] + ["component %r -> %s (team-approved map)"
                                                   % (r["source"].get("component"), folder)])
        if p["layer"] == "unplaced" and pid in model:
            m = model[pid]
            choice, conf = rel_path(m.get("folder"), root), m.get("confidence")
            if choice not in folders:
                p["evidence"].append("model chose %r, not one of the existing candidate folders"
                                     % m.get("folder"))
            elif not isinstance(conf, (int, float)) or isinstance(conf, bool) or not a.min_confidence <= conf <= 1:
                p["evidence"].append("model chose %s at confidence %r, not between %s and 1"
                                     % (choice, conf, a.min_confidence))
            elif not m.get("cited_tests"):
                p["evidence"].append("model chose %s without citing nearby tests" % choice)
            else:
                p.update(layer="model", folder=choice, confidence=conf,
                         evidence=p["evidence"] + ["model: %s; cites %s"
                                                   % (m.get("rationale", ""), ", ".join(m["cited_tests"]))])
        if pid in owner:
            o = owner[pid]
            choice = rel_path(o.get("folder", "").strip(), root)
            if not choice or not under(choice, roots):
                errors.append("%s: owner folder %r is not under %s" % (pid, o.get("folder"), ", ".join(roots)))
            elif not (o.get("owner", "").strip() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", o.get("date", "").strip())):
                errors.append("%s: the owner row needs owner and date (YYYY-MM-DD)" % pid)
            else:
                if p["folder"] and p["folder"] != choice:
                    p["evidence"].append("owner overrode %s (%s)" % (p["folder"], p["layer"]))
                p.update(layer="owner", folder=choice, confidence=1.0,
                         evidence=p["evidence"] + ["owner %s on %s: %s" % (o["owner"].strip(), o["date"].strip(),
                                                                           o.get("note", "").strip())])
                if not os.path.isdir(os.path.join(repo, choice)):
                    p["evidence"].append("new folder: create it in the PR")
        if p["layer"] == "unplaced":
            p["candidates"] = p["candidates"] or sorted(folders)
        cases.append(p)
        r["placement"] = {k: p[k] for k in ("layer", "folder", "confidence", "evidence")}
    counts = collections.Counter(p["layer"] for p in cases)
    doc = {"team": team, "repo": {"path": repo, "commit": head}, "roots": roots, "created": now(),
           "profile": profile_stamp(run), "counts": dict(counts), "cases": cases, "candidates": candidates}
    save_json(run_file(run, "placement", team + ".json"), doc)
    save_ledger(run, ledger)
    print("%s placement: %s" % (team, ", ".join("%s %d" % kv for kv in sorted(counts.items())) or "nothing"))
    unplaced = [p["polarion_id"] for p in cases if p["layer"] == "unplaced"]
    if unplaced:
        print("unplaced (model, then owner): %s -> %s" % (", ".join(unplaced),
                                                       run_file(run, "placement", team + ".json")))
    if errors:
        raise Failed(errors)
    return 0


# -------------------------------------------------------------- W4: package

def registered_markers(repo):
    """(marker names the repo registers, whether it runs with --strict-markers).

    Reads the file pytest itself would, the first one that configures it:
    pytest.ini (even an empty one), .pytest.ini, pyproject.toml's
    [tool.pytest.ini_options], tox.ini's [pytest], setup.cfg's [tool:pytest].
    """
    names = set(BUILTIN_MARKS)
    for name, section in (("pytest.ini", "pytest"), (".pytest.ini", "pytest"), ("pyproject.toml", None),
                          ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        path = os.path.join(repo, name)
        if not os.path.exists(path):
            continue
        try:
            if section is None:
                try:
                    import tomllib
                except ImportError:  # ponytail: Python 3.9/3.10 read the other files only
                    raise Problem("%s configures pytest in pyproject.toml: reading it needs Python 3.11 or later"
                                  % repo) from None
                with open(path, "rb") as f:
                    opts = tomllib.load(f).get("tool", {}).get("pytest", {}).get("ini_options")
                if opts is None:
                    continue
                markers, addopts = opts.get("markers") or [], opts.get("addopts") or ""
                addopts = " ".join(addopts) if isinstance(addopts, list) else addopts
            else:
                cp = configparser.RawConfigParser()
                cp.read(path, encoding="utf-8")
                if not cp.has_section(section):
                    if name.endswith("pytest.ini"):
                        break  # a pytest.ini wins even when it sets nothing
                    continue
                markers = cp.get(section, "markers", fallback="").splitlines()
                addopts = cp.get(section, "addopts", fallback="")
        except (ValueError, configparser.Error) as e:  # tomllib.TOMLDecodeError is a ValueError
            raise Problem("%s: %s" % (path, e)) from None
        names |= {re.split(r"[:(\s]", m.strip(), maxsplit=1)[0] for m in markers if m.strip()}
        return names, "--strict-markers" in addopts
    return names, False


def test_functions(tree):
    """(function, enclosing class or None) for every test in a module."""
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            out.append((node, None))
        elif isinstance(node, ast.ClassDef):
            out += [(n, node) for n in node.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    return out


def span(node):
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return set(range(first, node.end_lineno + 1))


def entry_line(src, func, pid):
    """(the line of a test's `- polarion("pid")` Markers: entry, its docstring node), or (None, None)."""
    doc = func.body[0] if func.body and isinstance(func.body[0], ast.Expr) else None
    if not (doc and isinstance(doc.value, ast.Constant) and isinstance(doc.value.value, str)):
        return None, None
    entry = next((n for n in range(doc.lineno, doc.end_lineno + 1) if re.match(
        r"""\s*-\s*%s\(\s*["']%s["']""" % (CANONICAL_MARK, re.escape(pid)), src[n - 1])), None)
    return entry, doc


def markers_entry_lines(src, func, pid):
    """Lines to drop to take `- polarion("pid")` out of a test's docstring.

    The whole Markers: section goes when that entry was its only one.
    """
    entry, doc = entry_line(src, func, pid)
    if entry is None:
        return set()
    head = next((n for n in range(entry - 1, doc.lineno - 1, -1)
                 if re.match(r"\s*Markers:\s*$", src[n - 1])), None)
    rest = []
    for n in range(entry + 1, doc.end_lineno + 1):
        if not src[n - 1].strip() or re.match(r"\s*[A-Z][A-Za-z ]*:", src[n - 1]):
            break
        rest.append(n)
    others = head is not None and any(src[n - 1].strip() for n in range(head + 1, entry))
    if head is None or rest or others:
        return {entry}
    drop = set(range(head, entry + 1))
    if entry < doc.end_lineno and not src[entry].strip():
        drop.add(entry + 1)
    return drop


def noqa_codes(suffix):
    """The codes a `# noqa: ...` suffix names, or None for another comment."""
    m = re.fullmatch(r"#\s*noqa:\s*([A-Za-z]+\d+(?:\s*,\s*[A-Za-z]+\d+)*)\s*", suffix or "")
    return [c.strip() for c in m.group(1).split(",")] if m else None


def with_suffix(line, suffix):
    """A def line ending with the profile's stubs.def_suffix, once.

    stub-generator may have written it already. A `# noqa: CODE` suffix joins
    a noqa the line has (flake8 reads one per line); a bare `# noqa` covers it.
    """
    codes = noqa_codes(suffix)
    if not suffix or (codes and re.search(r"#\s*noqa(?!:)", line)):
        return line
    have = re.search(r"#\s*noqa:\s*([\w, ]+)$", line) if codes else None
    if have:
        present = {c.strip() for c in have.group(1).split(",")}
        return line.rstrip() + "".join(", " + c for c in codes if c not in present)
    return line if line.rstrip().endswith(suffix) else line.rstrip() + "  " + suffix


def without_suffix(line, suffix):
    """A def line without the profile's stubs.def_suffix: a live decorator carries the id instead."""
    codes = noqa_codes(suffix)
    if codes is None:
        return line.rstrip()[:-len(suffix)].rstrip() if suffix and line.rstrip().endswith(suffix) else line
    for c in map(re.escape, codes):
        line = re.sub(r"\s*#\s*noqa:\s*%s\s*$" % c, "", line)
        line = re.sub(r",\s*%s\b|\b%s\s*,\s*" % (c, c), "", line)
    return line


def build_module(text, tree, keep, strip, carrier, mark, suffix, jira_suffix="", marks=(), id_line=None, fields=()):
    """The module with only the tests in `keep` ({function: [polarion id, ...]}), in the team's form.

    A test carries every case it checks: one decorator, Markers: entry or ids.line line each.

    Drops decorators named in `strip`. With the "markers" carrier the id stays
    under the docstring's Markers:, as `mark("ID")`, and each def line ends
    with the profile's stubs.def_suffix; with "decorator" the stub gets
    @pytest.mark.<mark>("ID"), and loses the Markers: entry and the suffix;
    with "line" the docstring opens with its Jira line and then `id_line`
    (ids.line, "Polarion: {id}"), and loses the Markers: entry.
    Each stub gets the profile's stubs.marks it lacks, right above its def,
    and every `Jira: <url>` line ends with stubs.jira_suffix, once. Its
    docstring loses stub-generator's [TS-...] tag and the `fields`
    (stubs.drop), and `__test__ = False` moves onto each stub.
    """
    src = text.splitlines()
    drop, before, after, replace = set(), {}, {}, {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") \
                and node not in keep:
            drop |= span(node)
            drop |= {s.lineno for s in tree.body if assigns_test_false(s) == node.name}
        elif isinstance(node, ast.ClassDef):
            tests = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name.startswith("test")]
            if tests and not any(t in keep for t in tests):
                drop |= span(node)
                continue
            for t in tests:
                if t not in keep:
                    drop |= span(t)
    for func, pids in keep.items():
        for d in func.decorator_list:
            if deco_name(d).split(".")[-1] in strip:
                drop |= set(range(d.lineno, d.end_lineno + 1))
        if carrier == "decorator":
            first = min(span(func) - drop) if span(func) - drop else func.lineno
            indent = re.match(r"\s*", src[func.lineno - 1]).group(0)
            before.setdefault(first, []).extend('%s@pytest.mark.%s("%s")' % (indent, mark, p) for p in pids)
            replace[func.lineno] = without_suffix(src[func.lineno - 1], suffix)
        else:
            replace[func.lineno] = with_suffix(src[func.lineno - 1], suffix)
        for pid in pids:
            entry, _ = entry_line(src, func, pid)
            if carrier in ("decorator", "line"):
                drop |= markers_entry_lines(src, func, pid)
            elif entry and mark != CANONICAL_MARK:
                replace[entry] = re.sub(r"\b%s\(" % CANONICAL_MARK, mark + "(", src[entry - 1], count=1)
    for func, pids in keep.items():
        doc = func.body[0] if func.body and isinstance(func.body[0], ast.Expr) else None
        quotes = ('"""', "'''")
        if not (doc and isinstance(doc.value, ast.Constant) and isinstance(doc.value.value, str)
                and src[doc.lineno - 1].strip() in quotes and src[doc.end_lineno - 1].strip() in quotes):
            continue  # ponytail: stub-generator's layout (quotes on their own lines) only
        inner = range(doc.lineno + 1, doc.end_lineno)
        lines = [replace.get(n, src[n - 1]) for n in inner if n not in drop]
        drop |= set(inner)
        before.setdefault(doc.end_lineno, []).extend(
            stub_docstring(lines, pids, id_line if carrier == "line" else None, fields, jira_suffix))
    # `__test__ = False` on each stub, not its class or module, so each one can be implemented alone.
    named = {assigns_test_false(s) for s in ast.walk(tree)} - {None, ""}
    for scope in [tree] + [n for n in tree.body if isinstance(n, ast.ClassDef)]:
        drop |= {n for s in scope.body if assigns_test_false(s) == "" for n in range(s.lineno, s.end_lineno + 1)}
    for func in keep:
        cls = next((c for c in tree.body if isinstance(c, ast.ClassDef) and func in c.body), None)
        if func.name in named or (cls and "%s.%s" % (cls.name, func.name) in named):
            continue
        indent = re.match(r"\s*", src[func.lineno - 1]).group(0)
        after.setdefault(func.end_lineno, []).extend(["", ""][:1 if indent else 2] + [
            "%s%s.__test__ = False" % (indent, func.name)])
    for func in keep:
        have = {deco_name(d).split(".")[-1] for d in func.decorator_list}
        indent = re.match(r"\s*", src[func.lineno - 1]).group(0)
        before.setdefault(func.lineno, []).extend(
            "%s@pytest.mark.%s" % (indent, m) for m in marks if m not in have - set(strip))
    kept = []
    for i, line in enumerate(src, 1):
        kept += before.get(i, [])
        if i not in drop:
            line = replace.get(i, line)
            if jira_suffix and JIRA_LINE.match(line):
                line = line.rstrip() + "  " + jira_suffix
            kept.append(line)
        kept += after.get(i, [])
    body = "\n".join(x for x in kept if not re.match(r"import pytest\s*$", x))
    has_import = any(re.match(r"import pytest\s*$", x) for x in kept)
    if "pytest." not in body:
        kept = [x for x in kept if not re.match(r"import pytest\s*$", x)]
    elif not has_import:
        doc = tree.body[0] if tree.body and isinstance(tree.body[0], ast.Expr) else None
        at = len([1 for n in range(doc.end_lineno) if (n + 1) not in drop]) if doc else 0
        kept[at:at] = ["", "import pytest"]
    out, blanks = [], 0
    for line in kept:
        if line.strip():
            if blanks:
                indented = line.startswith((" ", "\t"))
                out += [""] * min(blanks, 1 if indented else 2)
            out.append(line.rstrip())
            blanks = 0
        elif out:
            blanks += 1
    return "\n".join(out) + "\n"


JIRA_LINE = re.compile(r"^\s*Jira:\s*https?://\S+\s*$")  # a Jira line with nothing after its URL


def doc_field(lines, name):
    """(the lines of a docstring field, the rest): a field runs on to the next field or a blank line."""
    field, rest, inside = [], [], False
    for x in lines:
        m = FIELD.match(x)
        if m or not x.strip():
            inside = bool(m) and m.group(1) == name
        (field if inside else rest).append(x)
    return field, rest


def stub_docstring(lines, pids, id_line=None, fields=(), jira_suffix=""):
    """A stub docstring's inside lines in the team's form (see build_module)."""
    pids = [pids] if isinstance(pids, str) else list(pids)
    for name in fields:
        lines = doc_field(lines, name)[1]
    # A section whose entries all went (every Markers: entry moved into the id lines) goes too.
    lines = [x for i, x in enumerate(lines)
             if not (re.match(r"\s*Markers:\s*$", x)
                     and not next((y for y in lines[i + 1:] if y.strip()), "").lstrip().startswith("-"))]
    out = [TEST_ID_TAG.sub("", x) for x in lines]
    out = [x.rstrip() + "  " + jira_suffix if jira_suffix and JIRA_LINE.match(x) else x for x in out]
    if id_line:
        jira, rest = doc_field(out, "Jira")
        indent = re.match(r"\s*", (jira or [x for x in out if x.strip()] or [""])[0]).group(0)
        while rest and not rest[0].strip():
            rest.pop(0)
        out = ([x for x in jira if x.strip()] + [indent + id_line.replace("{id}", p) for p in pids]
               + ([""] + rest if rest else []))
    out = [x for i, x in enumerate(out) if x.strip() or (i and out[i - 1].strip())]  # one blank between fields
    while out and not out[-1].strip():
        out.pop()
    return out


def stub_ids(func, carrier, mark, id_line=None):
    """The Polarion ids a packaged stub carries, the way the profile's ids put them."""
    if carrier == "decorator":
        return [d.args[0].value for d in func.decorator_list
                if isinstance(d, ast.Call) and deco_name(d).split(".")[-2:] == ["mark", mark] and d.args
                and isinstance(d.args[0], ast.Constant)]
    if carrier == "line":
        return id_line_pattern(id_line).findall(ast.get_docstring(func) or "")
    return mark_patterns(mark)[1].findall(std_validator().markers_block(ast.get_docstring(func) or ""))


def check_module(text, expected, rows, registered, strict, ids, stubs=None, sources=None):
    """Problems with one packaged module (`ids` and `stubs`: the profile's): [str].

    `sources` ({polarion id: the stub's Source: lines}) stands in for a Source:
    field the profile drops from the docstring (stubs.drop) and puts in the PR body.
    """
    stubs = stubs or {"jira_suffix": "", "marks": [], "drop": []}
    carrier, mark = ids["stub_carrier"], ids["mark"]
    validate = std_validator()
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return ["does not parse: %s" % e]
    errs, found, names = [], [], collections.Counter()
    parents = parent_map(tree)
    for func, cls in test_functions(tree):
        where = "%s%s" % (cls.name + "::" if cls else "", func.name)
        names[where] += 1
        if "__test__" not in (why_off(func, parents, tree) or ""):  # a skip is still collected
            errs.append("%s: would be collected; it needs __test__ = False" % where)
        if body_statements(func) or fixture_args(func):
            errs.append("%s: has an implementation or fixtures; a design stub has only its docstring"
                        % where)
        doc = ast.get_docstring(func) or ""
        lacking = [m for m in stubs["marks"] if m not in {deco_name(d).split(".")[-1] for d in func.decorator_list}]
        if lacking:
            errs.append("%s: lacks %s (stubs.marks)" % (where, ", ".join("@pytest.mark." + m for m in lacking)))
        pids = stub_ids(func, carrier, mark, ids.get("line"))
        if not pids:
            errs.append("%s: carries no Polarion id (%s)" % (
                where, "@pytest.mark.%s" % mark if carrier == "decorator" else "a `%s` line" % ids["line"]
                if carrier == "line" else '`- %s("ID")` under Markers:' % mark))
            continue
        found += pids
        stray = [p for p in pids if p not in expected]
        if stray:
            errs.append("%s: %s is not an approved case placed in this folder" % (where, ", ".join(stray)))
            continue
        if len(pids) != len(set(pids)):
            errs.append("%s: lists a Polarion id twice" % where)
        # A test carries one traceability link: the cases it checks together share their requirement.
        urls = sorted({case_jira(rows[p]) for p in pids})
        if len(urls) > 1:
            errs.append("%s: checks cases with different Jira requirements (%s): split the test" % (
                where, "; ".join("%s: %s" % (p, case_jira(rows[p])) for p in pids)))
        elif not validate.links_jira(doc, urls[0]):
            errs.append("%s: no `Jira: %s` line for its own requirement" % (where, urls[0]))
        if len(validate.REFERENCE_LINE.findall(doc)) != 1:
            errs.append("%s: needs exactly one STP:/Jira: line" % where)
        kept = [f for f in stubs.get("drop", ()) if doc_field(doc.splitlines(), f)[0]]
        if kept:
            errs.append("%s: keeps %s (stubs.drop)" % (where, ", ".join(f + ":" for f in kept)))
        moved = "Source" in stubs.get("drop", ())
        for pid in pids:
            problem = validate.source_problem((sources or {}).get(pid, "") if moved else doc,
                                              {"source_pse": rows[pid]["pse"]["source"],
                                               "source_missing": rows[pid]["pse"]["missing"],
                                               "review_note": rows[pid]["decision"].get("pse_note")})
            if problem:
                errs.append("%s: %s (%s)" % (where, problem, pid))
    errs += ["%s: defined %d times" % (n, k) for n, k in names.items() if k > 1]
    errs += ["%s: no stub" % p for p in sorted(set(expected) - set(found))]
    m = ids["sync"] and re.search(ids["sync"], text)
    if m and carrier != "decorator":
        errs.append("a live `%s` matches the repo's sync (ids.sync), so merging it would mark the case automated; "
                    "the profile keeps the id in the docstring" % m.group(0))
    for name in sorted(set(re.findall(r"pytest\.mark\.(\w+)", text))):
        if strict and name not in registered:
            errs.append("@pytest.mark.%s is not registered and the repo runs --strict-markers" % name)
    if HTML_TAG.search(text):
        errs.append("raw HTML from the export: %s" % HTML_TAG.search(text).group(0))
    if stubs["jira_suffix"]:
        errs += ["line %d: a Jira line without `%s` (stubs.jira_suffix)" % (i, stubs["jira_suffix"])
                 for i, line in enumerate(text.splitlines(), 1)
                 if re.match(r"\s*Jira:", line) and not line.rstrip().endswith(stubs["jira_suffix"])]
    return errs


def std_validator():
    sys.path.insert(0, os.path.join(HERE, "..", "std-reviewer"))
    import validate_std
    return validate_std


def cmd_package(a):
    run = a.run
    ledger = load_ledger(run)
    teams = load_teams(run)
    team = a.team
    url, key = tracking(teams, team)
    prof = load_profile(run)
    ids, root, suffix = prof["ids"], prof["repo"]["root"], prof["stubs"]["def_suffix"]
    carrier, mark = ids["stub_carrier"], ids["mark"]
    repo = tests_repo(run, a.tests_repo, root)
    rows = {r["polarion_id"]: r for r in team_rows(ledger, team)}
    if not rows:
        print("%s: no approved migrate case; nothing to package" % team)
        return 0
    unplaced = [p for p, r in rows.items() if (r.get("placement") or {}).get("layer", "unplaced") == "unplaced"]
    if unplaced:
        raise Problem("not placed yet: %s (run `place`; the owner settles the rest)" % ", ".join(unplaced))
    roots = (teams["teams"].get(team) or {}).get("roots") or []
    outside = [p for p, r in rows.items() if not under(r["placement"]["folder"] or "", roots)]
    if outside:  # placed while the case was another team's
        raise Problem("placed outside %s's roots (%s): %s; re-run `place --team %s`"
                      % (team, ", ".join(roots), ", ".join(outside), team))
    std_file = a.std or os.path.join(a.outputs, key, "std", key + "_test_description.yaml")
    stub_dir = a.stubs or os.path.join(a.outputs, key, "std", "python-tests")
    with open(std_file, encoding="utf-8") as f:
        std = yaml.safe_load(f)
    by_test_id = {s.get("test_id"): s for s in std.get("scenarios") or []}
    registered, strict = registered_markers(repo)
    strip = {"qf_test_id"} - registered
    out_dir = run_file(run, "package", team)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    errors, files, seen, removed, notes = [], [], set(), set(), {}
    for r in rows.values():  # this run's package records replace the last one's
        r.pop("package", None)
    existing = scan_repo(repo, mark, line=ids["line"])
    canonical = mark_patterns(CANONICAL_MARK)[1]
    for stub in sorted(glob_py(stub_dir)):
        with open(stub, encoding="utf-8") as f:
            text = f.read()
        tree = ast.parse(text)
        groups = collections.OrderedDict()
        for func, _ in test_functions(tree):
            # A test may check one case's check, or a check several cases share: all their ids.
            tid = next(iter(re.findall(r"\[(TS-[A-Za-z0-9-]+)\]", ast.get_docstring(func) or "")), None)
            pids = case_ids((by_test_id.get(tid) or {}).get("polarion_id"))
            pids += [p for p in canonical.findall(std_validator().markers_block(ast.get_docstring(func) or ""))
                     if p not in pids]  # its STD scenario's ids, and any its Markers: lists besides
            where = "%s::%s" % (os.path.basename(stub), func.name)
            wrong = [p for p in pids if p not in rows] or ([] if pids else ["no Polarion id"])
            if wrong:
                errors.append("%s: %s is not an approved migrate case of %s" % (where, ", ".join(wrong), team))
                continue
            folders = sorted({rows[p]["placement"]["folder"] for p in pids})
            if len(folders) > 1:
                errors.append("%s: covers cases placed in different folders (%s): place them together or "
                              "split the test" % (where, "; ".join("%s in %s" % (p, rows[p]["placement"]["folder"])
                                                                for p in pids)))
                continue
            seen |= set(pids)
            groups.setdefault(folders[0], []).append((func, pids))
        name = a.module or re.sub(r"_stubs(?=\.py$)", "", os.path.basename(stub))
        for folder, members in groups.items():
            target = "%s/%s" % (folder, name)
            module = build_module(text, tree, dict(members), strip, carrier, mark, suffix,
                                  prof["stubs"]["jira_suffix"], prof["stubs"]["marks"], ids["line"],
                                  prof["stubs"]["drop"])
            sources = {}
            for f, pids in members:  # a case's Source: note, from the first of its tests that has one
                note = "\n".join(doc_field((ast.get_docstring(f) or "").splitlines(), "Source")[0])
                for p in pids:
                    sources[p] = sources.get(p) or note
            # Only an older stub still carries one: stub-generator no longer emits it.
            removed |= strip & {deco_name(d).split(".")[-1] for f, _ in members for d in f.decorator_list}
            expected = {p for _, pids in members for p in pids}
            errs = check_module(module, expected, rows, registered, strict, ids, prof["stubs"], sources)
            if target in [f["path"] for f in files]:
                errs.append("two stub modules would both become %s: pass a different --module" % target)
            if os.path.exists(os.path.join(repo, target)):
                errs.append("%s already exists in the tests repo: pick another name with --module" % target)
            clash = [p for p in glob_py(os.path.join(repo, root), recursive=True)
                     if os.path.basename(p) == name]
            if clash and not os.path.exists(os.path.join(repo, folder, "__init__.py")):
                errs.append("%s: module name already used at %s and %s has no __init__.py"
                            % (target, os.path.relpath(clash[0], repo), folder))
            for p in expected:
                if existing.get(p):
                    errs.append("%s: %s already appears in the tests repo: %s"
                                % (target, p, "; ".join(fmt_occ(o) for o in existing[p])))
            errors += ["%s: %s" % (target, e) for e in errs]
            dst = os.path.join(out_dir, target)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8") as f:
                f.write(module)
            mod_tree = ast.parse(module) if not errs else None
            tests = []
            for func, cls in (test_functions(mod_tree) if mod_tree else []):
                pids = stub_ids(func, carrier, mark, ids["line"])
                node = "%s::%s%s" % (target, cls.name + "::" if cls else "", func.name)
                tests.append({"node": node, "polarion_ids": pids, "jira_url": case_jira(rows[pids[0]]),
                              "decided": {p: stub_inputs(rows[p]) for p in pids}})
                for p in pids:
                    if "Source" in prof["stubs"]["drop"] and sources.get(p):  # the PR body carries it
                        notes[p] = " ".join(sources[p].split()).split("Source:", 1)[1].strip()
                    pkg = rows[p].setdefault("package", {"paths": [], "nodes": [], "carrier": carrier})
                    pkg["paths"] += [target] if target not in pkg["paths"] else []
                    pkg["nodes"].append(node)
            files.append({"path": target, "source": stub, "tests": tests})
    for pid in sorted(set(rows) - seen):
        errors.append("%s: approved for migration but no stub in %s" % (pid, stub_dir))
    manifest = {"team": team, "tracking_jira": url, "created": now(), "std": std_file,
                "profile": profile_stamp(run), "repo": {"path": repo, "commit": git(repo, "rev-parse", "HEAD")},
                "stripped_markers": sorted(removed), "carrier": carrier, "mark": mark,
                "valid": not errors, "errors": errors, "source_notes": notes,
                "files": files}
    save_json(os.path.join(out_dir, "manifest.json"), manifest)
    save_ledger(run, ledger)
    print("%s: %d module(s), %d stub(s) -> %s" % (team, len(files), sum(len(f["tests"]) for f in files), out_dir))
    if removed:
        print("removed @pytest.mark.%s: the tests repo does not register it" % ", ".join(sorted(removed)))
    if errors:
        raise Failed(errors)
    return 0


def glob_py(d, recursive=False):
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS] if recursive else []
        out += [os.path.join(root, f) for f in files
                if f.endswith(".py") and f not in ("__init__.py", "conftest.py")]
    return out


# ----------------------------------------------------------------- W5: stage

def cmd_stage(a):
    run = a.run
    ledger = load_ledger(run)
    team = a.team
    pkg = run_file(run, "package", team)
    manifest_path = os.path.join(pkg, "manifest.json")
    if not os.path.exists(manifest_path):
        raise Problem("no package for %s: run `package` first" % team)
    manifest = load_json(manifest_path)
    if not manifest["valid"]:
        raise Problem("the %s package failed its checks; fix and re-run `package`" % team)
    # The package must still match the team's decisions and placements.
    want = {r["polarion_id"]: ((r.get("placement") or {}).get("folder"), stub_inputs(r))
            for r in team_rows(ledger, team)}
    got = {p: (os.path.dirname(f["path"]), (t.get("decided") or {}).get(p))
           for f in manifest["files"] for t in f["tests"] for p in t["polarion_ids"]}
    if want != got:
        changed = sorted(p for p in set(want) | set(got) if want.get(p) != got.get(p))
        raise Problem("the %s package no longer matches the ledger (%s): re-run `place` and `package`"
                      % (team, ", ".join(changed)))
    prof = load_profile(run)
    default = prof["repo"]["default_branch"]
    co = a.checkout
    if git(co, "rev-parse", "HEAD") is None:
        raise Problem("%s is not a git checkout" % co)
    if git(co, "status", "--porcelain"):
        raise Problem("%s has uncommitted changes: stage into a clean, fresh checkout" % co)
    base = git(co, "rev-parse", "HEAD")
    origin = git(co, "rev-parse", "--verify", "-q", "origin/" + default)
    if origin != base:
        raise Problem("%s is at %s, origin/%s is %s: fetch, and stage from a checkout of origin/%s"
                      % (co, base[:12], default, (origin or "missing")[:12], default))
    key = JIRA_URL.fullmatch(manifest["tracking_jira"]).group(1)
    branch = a.branch or prof["pr"]["branch"].replace("{team}", team).replace("{batch}", key.lower())
    if git(co, "rev-parse", "--verify", "-q", "refs/heads/" + branch):
        raise Problem("branch %s already exists in %s" % (branch, co))
    # Re-run the inventory against the new base: the repo may have moved.
    inventory = scan_repo(co, prof["ids"]["mark"], line=prof["ids"]["line"])
    by_id = {r["polarion_id"]: r for r in team_rows(ledger, team)}
    errors = []
    paths = [f["path"] for f in manifest["files"]]
    for f in manifest["files"]:
        if os.path.exists(os.path.join(co, f["path"])):
            errors.append("%s already exists on the new base" % f["path"])
        owned = all(by_id[p]["placement"]["layer"] == "owner" for t in f["tests"] for p in t["polarion_ids"])
        if not owned and not os.path.isdir(os.path.join(co, os.path.dirname(f["path"]))):
            errors.append("%s: folder %s is missing on the new base" % (f["path"], os.path.dirname(f["path"])))
        for p in sorted({p for t in f["tests"] for p in t["polarion_ids"]}):
            if inventory.get(p):
                errors.append("%s now appears on the new base: %s" % (
                    p, "; ".join(fmt_occ(o) for o in inventory[p])))
    if errors:
        raise Failed(errors)
    if git(co, "switch", "-c", branch) is None:
        raise Problem("could not create branch %s in %s" % (branch, co))
    for p in paths:
        os.makedirs(os.path.dirname(os.path.join(co, p)), exist_ok=True)  # an owner-approved new folder
        shutil.copyfile(os.path.join(pkg, p), os.path.join(co, p))
    git(co, "add", "--", *paths)
    staged = sorted((git(co, "diff", "--cached", "--name-only") or "").splitlines())
    if staged != sorted(paths):
        errors.append("staged files differ from the package: %s" % ", ".join(sorted(set(staged) ^ set(paths))))
    results = []
    if a.checks:  # the profile's checks, in the checkout, as argument lists: never through a shell
        for check in prof["checks"]:
            argv = [x for arg in check["run"] for x in (paths if arg == "{files}" else [arg])]
            exe = argv[0]
            found = os.path.exists(os.path.join(co, exe)) if "/" in exe and not os.path.isabs(exe) \
                else shutil.which(exe)
            shown = " ".join(argv)
            if not found:
                results.append((shown, None, "%s is not there (install it, e.g. the repo's own environment)" % exe))
                continue
            proc = subprocess.run(argv, cwd=co, capture_output=True, text=True)
            results.append((shown, 0 if proc.returncode in check["ok"] else proc.returncode or 1,
                            (proc.stdout + proc.stderr)[-2000:]))
        git(co, "add", "--", *paths)  # a check may have reformatted the files
    body = pr_body(ledger, team, manifest, base, results, prof)
    os.makedirs(run_file(run, "pr", team), exist_ok=True)
    with open(run_file(run, "pr", team, "PR_BODY.md"), "w", encoding="utf-8") as f:
        f.write(body)
    staged = {p for f in manifest["files"] for t in f["tests"] for p in t["polarion_ids"]}
    for row in ledger["rows"]:
        if row["polarion_id"] in staged and row["state"] in ("resolved", "held"):
            row["stage"] = {"branch": branch, "base": base, "checkout": os.path.abspath(co), "staged": now()}
    save_ledger(run, ledger)
    print("staged %d file(s) on branch %s in %s (base %s)" % (len(paths), branch, co, base[:12]))
    for cmd, code, _ in results:
        print("check: %s -> %s" % (cmd, "not run" if code is None else "passed" if code == 0 else "exit %d" % code))
    print("PR body: %s" % run_file(run, "pr", team, "PR_BODY.md"))
    print("next (by hand, after review of the diff): commit in %s the way the repo asks, push, and open the "
          "PR with that body" % co)
    if errors or any(code for _, code, _ in results):
        raise Failed(errors or ["a check failed; see the PR body"])
    return 0


def pr_body(ledger, team, manifest, base, results, prof):
    by_id = {r["polarion_id"]: r for r in ledger["rows"] if r["state"] in ("resolved", "held")}
    tests = [t for f in manifest["files"] for t in f["tests"]]
    cases = sorted({p for t in tests for p in t["polarion_ids"]})
    out = ["## Polarion migration: %s design stubs (%d cases, %d tests)" % (team, len(cases), len(tests)), "",
           "Tracking: %s" % manifest["tracking_jira"], "",
           "These are **design stubs** (Phase 1, `__test__ = False`), not tests that run. Each one "
           "carries a Polarion test case that was not automated, its own Jira requirement, and its "
           "steps from Polarion; %s marks any section that Polarion lacked and QualityFlow proposed."
           % ("a note under *Where the stubs differ from Polarion*" if "Source" in prof["stubs"]["drop"]
              else "a `Source:` line"), "",
           "A case with several checks has a test per check, and a check several cases share is one "
           "test that carries each of their IDs.", "",
           "| Polarion | Jira requirement | Tests | Decision |", "|---|---|---|---|"]
    for p in cases:
        d, url = by_id[p]["decision"], case_jira(by_id[p])
        nodes = [t["node"] for t in tests if p in t["polarion_ids"]]
        out.append("| %s | [%s](%s) | %s | %s (%s, %s) |" % (
            p, JIRA_URL.fullmatch(url).group(1), url, "<br>".join("`%s`" % n for n in nodes),
            d["decision"], d["reviewer"], d["date"]))
    out += ["", "### Polarion IDs and state", ""]
    mark, suffix = manifest["mark"], prof["stubs"]["def_suffix"]
    if manifest["carrier"] == "decorator":
        out.append("- Each stub carries its case's real `@pytest.mark.%s(\"ID\")`." % mark)
    elif manifest["carrier"] == "line":
        out.append("- Each stub's docstring opens with its Jira link and `%s`, with no live `@pytest.mark.%s`: "
                   "the Phase 2 PR that implements a test adds what the repo's rules then ask for."
                   % (prof["ids"]["line"].replace("{id}", "ID"), mark))
    else:
        out.append("- Each stub lists its Polarion ID under its docstring `Markers:` as `%s(\"ID\")`, with no "
                   "live `@pytest.mark.%s` yet: the Phase 2 PR that implements a test turns the entry into "
                   "the decorator.%s" % (mark, mark, " Its `def` line ends with `%s`." % suffix if suffix else ""))
    out += ["- " + note for note in prof["pr"]["notes"]]
    if manifest["stripped_markers"]:
        out.append("- Removed `@pytest.mark.%s`: this repository runs pytest with `--strict-markers` "
                   "and does not register it." % ", ".join(manifest["stripped_markers"]))
    notes = manifest.get("source_notes") or {}
    if notes:
        out += ["", "### Where the stubs differ from Polarion", ""]
        out += ["- **%s**: %s" % (p, notes[p]) for p in cases if notes.get(p)]
    out += ["", "### Validation", "",
            "- QualityFlow package checks passed: syntax, every stub excluded from collection, docstring "
            "only, at least one Polarion ID and one `Jira:` line, its cases' own, per stub, every case on a stub, "
            "no case already in the repo at base "
            "`%s`, no raw export markup." % base[:12]]
    for cmd, code, tail in results:
        out.append("- `%s`: %s" % (cmd, "not run (%s)" % tail if code is None else "passed" if code == 0
                                   else "exit %d" % code))
    others = collections.Counter(
        (r.get("decision") or {}).get("decision") or ("held" if r["state"] == "held" else "no decision")
        for r in by_id.values()
        if r.get("team") == team and (r.get("decision") or {}).get("decision") != "migrate")
    if others:
        out += ["", "### Not in this PR", ""]
        out += ["- %s: %d case(s)" % kv for kv in sorted(others.items())]
        out.append("- Retired, linked and held cases go to the Polarion owner as a separate proposal.")
    out.append("")
    return "\n".join(out)


def cmd_record_pr(a):
    run = a.run
    ledger = load_ledger(run)
    prof = load_profile(run)
    repo, ids = prof["repo"], prof["ids"]
    pattern = re.escape(repo["pr_url"]).replace(re.escape("{slug}"), re.escape(repo["slug"])) \
        .replace(re.escape("{n}"), r"\d+")
    if not re.fullmatch(pattern, a.url):
        raise Problem("--url must be a pull request of %s, like %s"
                      % (repo["slug"], repo["pr_url"].replace("{slug}", repo["slug"])))
    rows = [r for r in ledger["rows"] if r.get("team") == a.team and r.get("stage")]
    if not rows:
        raise Problem("no staged case for team %s" % a.team)
    inventory = scan_repo(a.checkout, ids["mark"], line=ids["line"]) if a.checkout else {}
    problems = []
    for r in rows:
        r["pr"] = {"url": a.url, "state": a.state, "commit": a.commit, "recorded": now()}
        if a.checkout:
            occ = inventory.get(r["polarion_id"], [])
            where = [o for o in occ if o["kind"] in ("markers-entry", "docstring-line") or o["kind"] in LIVE_KINDS]
            r["stub_location"] = ["%s:%s" % (o["path"], o["line"]) for o in where]
            if not where:
                problems.append("%s: no stub carrying it in %s" % (r["polarion_id"], a.checkout))
            elif r.get("package"):  # every stub of the case where `package` put it, or moved in review
                packaged = r["package"].get("paths") or [r["package"].get("path")]
                moved = sorted({o["path"] for o in where} - set(packaged))
                if moved:
                    r["pr"]["moved_from"] = packaged
            if ids["sync"] and (r.get("package") or {}).get("carrier") != "decorator" and any(
                    o["kind"] in LIVE_KINDS and not o.get("implemented") for o in occ):
                problems.append("%s: its stub got a live @pytest.mark.%s in review, which the repo's sync turns "
                                "into automated: take the decorator out (the Markers: entry stays) and have the "
                                "Polarion owner set it back" % (r["polarion_id"], ids["mark"]))
    save_ledger(run, ledger)
    print("recorded %s (%s) for %d case(s)" % (a.url, a.state, len(rows)))
    if problems:
        raise Failed(problems)
    return 0


# -------------------------------------------------------------- W6: reconcile

RECONCILE = ("polarion_id", "team", "original_status", "original_automation", "decision", "jira_url",
             "evidence", "proposed_status", "proposed_automation", "reason", "ready_to_apply")


def propose(r, inventory, sync_verified, prof):
    """The Polarion change one case's decision and the code on main support.

    Automated (the profile's end_state.automated, every field it names) needs
    the real ID on main: an implemented test, or a merged stub's live
    decorator that the repo's sync (ids.sync) turns into automated.
    """
    auto, retired, sync = prof["end_state"]["automated"], prof["end_state"]["retired"], prof["ids"]["sync"]
    d = r.get("decision") or {}
    occ = inventory.get(r["polarion_id"], [])
    impl = implemented_evidence(occ)
    live_stub = [o for o in occ if o["kind"] in LIVE_KINDS and not o.get("implemented")]
    carrier = (r.get("package") or {}).get("carrier")
    p = {"proposed_status": "", "proposed_automation": "", "ready": False, "reason": "",
         "evidence": "; ".join(fmt_occ(o) for o in impl or live_stub) or (r.get("pr") or {}).get("url", "")}
    later = "" if sync_verified else "; ready once the owner verifies how the sync marks it"
    automated = dict(proposed_status=auto.get("status", ""), proposed_automation=auto.get("automation", ""),
                     ready=bool(sync_verified))
    decision = d.get("decision")
    if not decision:
        p["reason"] = "no team decision yet"
    elif decision == "hold":
        p["reason"] = "held: %s" % d.get("rationale")
    elif decision == "retire" and impl:
        p["reason"] = ("retired, but implemented test %s still carries the ID: the team settles it"
                       % impl[0].get("test", impl[0]["path"]))
    elif decision == "retire":
        p.update(proposed_status=retired.get("status", ""), proposed_automation=retired.get("automation", ""),
                 ready=True, reason="team-approved retirement: %s (Polarion owner %s)" % (
                     d.get("retire_reason"), d.get("polarion_owner")))
    elif impl:
        p.update(automated, reason="implemented test %s carries the real ID" % impl[0].get("test", impl[0]["path"])
                 + later)
    elif decision == "migrate" and carrier == "decorator" and sync and live_stub \
            and (r.get("pr") or {}).get("state") == "merged":
        p.update(automated, reason="stub %s merged with the real decorator, which the repo's sync marks "
                 "automated" % live_stub[0].get("test", live_stub[0]["path"]) + later)
    elif decision == "migrate" and carrier == "markers" and sync and live_stub:
        # The sync flipped a stub's case: put both fields back as the export had them.
        p.update(proposed_status=r["source"].get("status", ""), proposed_automation=r["source"].get("automation", ""),
                 reason="its stub %s has a live marker, which the repo's sync turns into automated: take it out, "
                 "then set the case back" % fmt_occ(live_stub[0]))
    elif decision == "link-existing":
        test = d.get("existing_test")
        on = [o for o in occ if o.get("test") == test]
        if on:
            why = ("is not implemented yet" if not on[0].get("implemented") else
                   "is switched off (%s)" % on[0]["disabled"] if on[0].get("disabled") else "is not collected")
            p["reason"] = "the ID is on %s, which %s: pending until it runs" % (test, why)
        else:
            p["reason"] = ("attach the ID to %s first" if d.get("attach_id") == "yes" else
                           "covered by %s without its ID: the team decides attach or retire") % test
    elif any(o["kind"] in ("markers-entry", "docstring-line") or o["kind"] in LIVE_KINDS for o in occ):
        p["reason"] = ("stub only (an end-state gap): it stays active until a Phase 2 test with the "
                       "real ID is merged")
    else:
        p["reason"] = "approved for migration; no stub with its ID on main yet (PR: %s)" % (
            (r.get("pr") or {}).get("state") or "none recorded")
    return p


def cmd_reconcile(a):
    run = a.run
    ledger = load_ledger(run)
    prof = load_profile(run)
    repo = tests_repo(run, a.tests_repo, prof["repo"]["root"])
    inventory = scan_repo(repo, prof["ids"]["mark"], line=prof["ids"]["line"])
    head = git(repo, "rev-parse", "HEAD")
    canon = canon_of(prof, "automation")
    automated = prof["end_state"]["automated"].get("automation")
    per_team, audit = collections.OrderedDict(), []
    for r in ledger["rows"]:
        if r["state"] in ("invalid", "duplicate"):
            continue
        src = r["source"]
        if r["state"] == "excluded":
            if automated and canon(src.get("automation")) == norm(automated) and not implemented_evidence(
                    inventory.get(r["polarion_id"], [])):
                audit.append({"polarion_id": r["polarion_id"], "original_status": src.get("status", ""),
                              "original_automation": src.get("automation", ""),
                              "jira_url": r.get("jira_url") or "",
                              "code": "; ".join(fmt_occ(o) for o in inventory.get(r["polarion_id"], [])) or "none",
                              "note": "Automated in Polarion, no implemented test with this ID at %s"
                                      % (head or "")[:12]})
            continue
        p = propose(r, inventory, a.sync_verified, prof)
        r["cleanup"] = dict(p, at=head, created=now())
        team = r.get("team") or "unassigned"
        per_team.setdefault(team, []).append({
            "polarion_id": r["polarion_id"], "team": team, "original_status": src.get("status", ""),
            "original_automation": src.get("automation", ""),
            "decision": (r.get("decision") or {}).get("decision", ""),
            "jira_url": (r.get("decision") or {}).get("chosen_jira") or r.get("jira_url") or "",
            "evidence": p["evidence"], "proposed_status": p["proposed_status"],
            "proposed_automation": p["proposed_automation"], "reason": p["reason"],
            "ready_to_apply": "yes" if p["ready"] else "no"})
    for team, rows in per_team.items():
        write_csv(run_file(run, "reconcile", team + ".csv"), RECONCILE, rows)
        ready = sum(1 for x in rows if x["ready_to_apply"] == "yes")
        print("%s: %d case(s), %d ready to apply -> %s" % (team, len(rows), ready,
                                                         run_file(run, "reconcile", team + ".csv")))
    write_csv(run_file(run, "reconcile", "audit_automated_without_code.csv"),
              ("polarion_id", "original_status", "original_automation", "jira_url", "code", "note"), audit)
    print("audit: %d case(s) Automated in Polarion with no implemented test in %s" % (len(audit), repo))
    save_ledger(run, ledger)
    return 0


def cmd_verify(a):
    run = a.run
    ledger = load_ledger(run)
    prof = load_profile(run)
    enc = load_manifest(run)["inputs"]["cases"]["encoding"]
    header, _, records = read_csv(a.export, enc)
    cols = map_columns(header, prof["export"]["columns"], ("id", "status", "automation"), a.export)
    not_cases = {norm(v) for t in ("requirement", "other") for v in prof["export"]["types"][t]}
    canon = [canon_of(prof, f) for f in STATES]
    fresh = {}
    for _, _, cells, _ in records:
        get = getter(cells, cols)
        if get("id") and not ("type" in cols and norm(get("type")) in not_cases):
            fresh[get("id")] = (get("status"), get("automation"))
    results = collections.Counter()
    problems, known = [], set()
    for r in ledger["rows"]:
        if r["state"] in ("invalid", "duplicate"):
            continue
        pid = r["polarion_id"]
        known.add(pid)
        if pid not in fresh:
            problems.append("%s: missing from the fresh export" % pid)
            continue
        want = [r["source"].get("status", ""), r["source"].get("automation", "")]
        c = r.get("cleanup") or {}
        if c.get("ready"):
            want = [c.get("proposed_status") or want[0], c.get("proposed_automation") or want[1]]
        got = fresh[pid]
        if [f(x) for f, x in zip(canon, want)] == [f(x) for f, x in zip(canon, got)]:  # labels by their meaning
            results["applied as proposed" if c.get("ready") else "unchanged as expected"] += 1
        else:
            problems.append("%s: expected Status %r / Automation %r, the export has %r / %r%s" % (
                pid, want[0], want[1], got[0], got[1], "" if c.get("ready") else " (not a proposed change)"))
    new = sorted(set(fresh) - known)
    report = {"created": now(), "export": os.path.abspath(a.export), "sha256": sha256(a.export),
              "results": dict(results), "problems": problems, "new_ids": new}
    save_json(run_file(run, "reconcile", "verify.json"), report)
    for k, v in sorted(results.items()):
        print("%-24s %d" % (k, v))
    if new:
        print("not in the ledger (new in this export): %s" % ", ".join(new))
    if problems:
        raise Failed(problems)
    print("the fresh export matches the ledger")
    return 0


# ----------------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="run the built-in end-to-end check")
    sub = ap.add_subparsers(dest="cmd")

    def add(name, fn, helptext, run=True):
        p = sub.add_parser(name, help=helptext, description=helptext)
        if run:
            p.add_argument("run", help="run directory, e.g. outputs/polarion/2026-10-sample")
        p.set_defaults(fn=fn)
        return p

    p = add("init", cmd_init, "W0: freeze the profile, the exports and the tests-repo snapshot")
    p.add_argument("--profile", required=True, help="the team's migration profile (see profile.example.yaml)")
    p.add_argument("--cases", required=True, help="CSV (or .ods) export of the test cases")
    p.add_argument("--requirements", help="CSV export of the requirements they link "
                   "(omit when one export holds both item types, or the cases link Jira themselves)")
    p.add_argument("--tests-repo", help="a clean checkout of the team's tests repo at its default branch")
    p.add_argument("--query", help="the Polarion query the export came from")
    p.add_argument("--exported-at", help="when it was exported")
    p.add_argument("--exported-by", help="who exported it")
    p.add_argument("--note")
    p.add_argument("--expect-cases", type=int, help="the case count the owner expects")
    p.add_argument("--fixed", action="append", metavar="FIELD=VALUE[,VALUE]",
                   help="a status or automation the query pinned and the export has no column for, e.g. "
                   "automation=notautomated,manualonly: every value the query allows")

    p = add("profile", cmd_profile, "re-freeze an edited profile into the run")
    p.add_argument("file")

    p = add("check-profile", cmd_check_profile, "check a profile file and list its problems", run=False)
    p.add_argument("file")

    p = add("ledger", cmd_ledger, "W1: build the case ledger and reconcile the counts")
    p.add_argument("--tests-repo", help="override the checkout frozen by init")
    p.add_argument("--collected", help="output of `pytest --collect-only -q` in the tests repo")
    p.add_argument("--force", action="store_true", help="rebuild even if triage/review results exist")

    p = add("teams", cmd_teams, "freeze the owner-approved team map (teams.yaml)")
    p.add_argument("file")
    p.add_argument("--tests-repo")

    p = add("triage", None, "W2: queue requirement groups, or merge the agent's verdicts")
    p.add_argument("action", choices=("queue", "merge"))
    p.add_argument("--allow-defects", action="store_true")
    p.add_argument("--group", help="merge: only this Jira key's group")
    p.add_argument("--dry-run", action="store_true", help="merge: check, write nothing")

    p = add("review", None, "W3: team sheets, decision import, calibration")
    p.add_argument("action", choices=("sheets", "import", "calibrate"))
    p.add_argument("sheet", nargs="?", help="the filled sheet, for import")
    p.add_argument("--tests-repo")
    p.add_argument("--force", action="store_true")

    p = add("scenarios", cmd_scenarios, "W4: std-builder scenario lists for approved migrate cases")
    p.add_argument("--team")
    p.add_argument("--outputs", default="outputs", help="QF outputs root")

    p = add("place", cmd_place, "W4: place each approved stub")
    p.add_argument("--team", required=True)
    p.add_argument("--tests-repo")
    p.add_argument("--min-confidence", type=float, default=0.7)

    p = add("package", cmd_package, "W4: split std-builder stubs into tests-repo modules")
    p.add_argument("--team", required=True)
    p.add_argument("--tests-repo")
    p.add_argument("--std", help="STD YAML (default outputs/{KEY}/std/{KEY}_test_description.yaml)")
    p.add_argument("--stubs", help="stub dir (default outputs/{KEY}/std/python-tests)")
    p.add_argument("--module", help="module file name in each folder (default: the stub's, without _stubs)")
    p.add_argument("--outputs", default="outputs")

    p = add("stage", cmd_stage, "W5: copy a team's package into a fresh tests-repo branch")
    p.add_argument("--team", required=True)
    p.add_argument("--checkout", required=True, help="a clean checkout to branch from")
    p.add_argument("--branch", help="default: the profile's pr.branch")
    p.add_argument("--checks", action="store_true", help="run the profile's checks on the staged files")

    p = add("record-pr", cmd_record_pr, "W5: record a team's PR and where its stubs ended up")
    p.add_argument("--team", required=True)
    p.add_argument("--url", required=True, help="the PR, in the profile's repo.pr_url shape")
    p.add_argument("--state", required=True, choices=("open", "merged", "closed"))
    p.add_argument("--commit")
    p.add_argument("--checkout", help="a checkout of the merged result, to find the stubs")

    p = add("reconcile", cmd_reconcile, "W6: proposed Polarion changes per team")
    p.add_argument("--tests-repo", help="a checkout of the current default branch")
    p.add_argument("--sync-verified", action="store_true",
                   help="the owner verified how the sync marks an implemented test automated")

    p = add("verify", cmd_verify, "W6: diff a fresh export against the proposal")
    p.add_argument("export")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.self_test:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self_test(tmp)
        return 0
    if not a.cmd:
        ap.print_help()
        return 2
    fn = a.fn or {("triage", "queue"): cmd_triage_queue, ("triage", "merge"): cmd_triage_merge,
                  ("review", "sheets"): cmd_review_sheets, ("review", "import"): cmd_review_import,
                  ("review", "calibrate"): cmd_review_calibrate}[(a.cmd, a.action)]
    if a.cmd == "review" and a.action == "import" and not a.sheet:
        ap.error("review import needs the filled sheet")
    try:
        return fn(a)
    except Problem as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    except Failed as e:
        for err in e.errors:
            print("FAIL: %s" % err, file=sys.stderr)
        return 1


# ------------------------------------------------------------------ self-test

# Profile mappings whose keys are data, not schema: each is one leaf.
DATA_KEYS = {"export.aliases.status", "export.aliases.automation", "export.priority", "selection.review_only",
             "end_state.automated", "end_state.retired", "scenarios.label"}


def profile_leaves(doc, at=""):
    """(dotted key, value) for every leaf of a profile."""
    for k, v in doc.items():
        if isinstance(v, dict) and at + k not in DATA_KEYS:
            yield from profile_leaves(v, at + k + ".")
        else:
            yield at + k, v


def fixtures():
    """Two synthetic teams that disagree on every profile key but repo.framework.

    alpha's cases link a Polarion requirement that holds the Jira link, in two
    exports; its stubs keep the ID in the docstring, and its repo syncs live
    markers into Polarion. beta's cases hold their own Jira link, in one
    export; its stubs carry a live decorator, and nothing syncs. VOCAB says
    how each one's export spells things.
    """
    py = sys.executable
    alpha = {
        "profile": "alpha",
        "export": {
            "encoding": "utf-8-sig",
            "columns": {"id": ["ID"], "type": ["Type"], "title": ["Title"], "status": ["Status"],
                        "automation": ["Automation", "Case Automation"], "linked": ["Linked Work Items"],
                        "importance": ["Case Importance"], "setup": ["Setup"], "steps": ["Test Steps"],
                        "expected": ["Expected Result"], "description": ["Description"],
                        "component": ["Case Component"], "subcomponent": ["Subcomponent"], "updated": ["Updated"],
                        "hyperlinks": ["Hyperlinks"], "jira": ["Jira", "Hyperlinks"]},
            "steps_headers": {"step": ["Step", "Steps", "Test Step", "Step Description", "Description", "Action"],
                              "expected": ["Expected Result", "Expected Results", "Expected", "Result"],
                              "index": ["#", "No", "No.", "Step #"]},
            "types": {"testcase": ["Test Case"], "requirement": ["Requirement"], "other": ["Heading"]},
            "values": {"status": ["draft", "proposed", "approved", "needsupdate", "inactive"],
                       "automation": ["automated", "notautomated", "manualonly"]},
            "aliases": {"status": {}, "automation": {"Automated (CI)": "automated"}},
            "priority": {"critical": "P0", "high": "P1", "medium": "P2", "low": "P2"}},
        "selection": {"exclude": [{"status": "inactive"}, {"automation": "automated"}],
                      "review_only": {"automation": "manualonly"}},
        "trace": {"via": "requirement", "roles": ["verifies"], "jira_base": "https://jira.example.com",
                  "jira_hosts": ["jira-old.example.com"], "jira_projects": ["ALPHA"]},
        "repo": {"slug": "example/alpha-tests", "default_branch": "main", "root": "tests", "framework": "pytest",
                 "pr_url": "https://github.com/{slug}/pull/{n}"},
        "ids": {"mark": "polarion", "stub_carrier": "markers", "line": "Polarion: {id}",
                "sync": "(?i)pytest.mark.polarion.*?[A-Z][A-Z0-9_]*-[0-9]+"},
        "stubs": {"def_suffix": "# noqa: X100", "jira_suffix": "# <skip-link-check>", "marks": ["manual"],
                  "drop": []},
        "scenarios": {"label": {"tier": "Tier 2"}},
        "checks": [{"run": [py, "-c", "import ast, sys; [ast.parse(open(p).read()) for p in sys.argv[1:]]",
                            "{files}"], "ok": [0]}],
        "pr": {"branch": "polarion-migration/{team}-{batch}", "notes": ["Alpha CI collects these stubs."]},
        "end_state": {"automated": {"status": "approved", "automation": "automated"},
                      "retired": {"status": "inactive"}},
        "triage": {"jira_cloud": "jira.example.com", "jira_pr_field": "customfield_1",
                   "product_repos": ["example/alpha-product"], "plan_repo": "example/alpha-plans"}}
    beta = {
        "profile": "beta",
        "export": {
            "encoding": "utf-8",
            "columns": {"id": ["Work Item"], "type": ["Kind"], "title": ["Name"], "status": ["State"],
                        "automation": ["Automation Status"], "linked": [], "importance": ["Priority"],
                        "setup": ["Preconditions"], "steps": ["Procedure"], "expected": ["Expected Outcome"],
                        "description": ["Summary"], "component": ["Area"], "subcomponent": [],
                        "updated": ["Modified"], "hyperlinks": ["Links"], "jira": ["Jira"]},
            "steps_headers": {"step": ["Action"], "expected": ["Outcome"], "index": ["#", "Nr"]},
            "types": {"testcase": ["Test"], "requirement": ["Need"], "other": ["Section"]},
            "values": {"status": ["active", "draft", "obsolete"], "automation": ["scripted", "pending", "manual"]},
            "aliases": {"status": {"Retired": "obsolete"}, "automation": {}},
            "priority": {"must": "P0", "should": "P1", "could": "P2"}},
        "selection": {"exclude": [{"status": "obsolete"}, {"automation": "scripted"}],
                      "review_only": {"automation": "manual"}},
        "trace": {"via": "case", "roles": [], "jira_base": "https://issues.example.org", "jira_hosts": [],
                  "jira_projects": ["BETA"]},
        "repo": {"slug": "example/beta-suite", "default_branch": "trunk", "root": "suite", "framework": "pytest",
                 "pr_url": "https://gitlab.example.com/{slug}/-/merge_requests/{n}"},
        "ids": {"mark": "tc_id", "stub_carrier": "decorator", "line": None, "sync": None},
        "stubs": {"def_suffix": "", "jira_suffix": "", "marks": [], "drop": ["Priority"]},
        "scenarios": {"label": {"test_type": "functional"}},
        "checks": [{"run": [py, "-c", "import sys; sys.exit(5)", "{files}"], "ok": [5]}],
        "pr": {"branch": "migrate/{batch}/{team}", "notes": []},
        "end_state": {"automated": {"automation": "scripted"}, "retired": {"status": "obsolete"}},
        "triage": {"jira_cloud": "issues.example.org", "jira_pr_field": "", "product_repos": [], "plan_repo": ""}}
    return {"alpha": alpha, "beta": beta}


VOCAB = {
    "alpha": {
        "pid": "ALPHA", "encoding": "utf-8-sig", "delimiter": ",",
        "header": ["ID", "Type", "Title", "Status", "Case Automation", "Case Importance", "Linked Work Items",
                   "Test Steps", "Case Component", "Description", "Setup"],
        "type": {"case": "Test Case", "requirement": "Requirement"},
        "status": {"ok": "Approved", "inactive": "Inactive", "proposed": "Proposed", "weird": "Weird",
                   "retired": "Inactive"},
        "automation": {"todo": "Not Automated", "todo2": "notautomated", "done": "Automated", "done2": "Automated (CI)",
                       "manual": "Manual Only", "manual2": "manualonly", "blank": ""},
        "importance": {"top": "Critical", "high": "high"},
        "steps": ("Step", "Expected Result"),
        "trace": {"good": "verifies: ALPHA-100 - Device plug", "no-jira": "verifies: ALPHA-101", "bare": "ALPHA-100",
                  "two": "verifies: ALPHA-102\nverifies: ALPHA-103", "lost": "verifies: ALPHA-104", "none": "",
                  "bad-url": "verifies: ALPHA-105", "bare-polarion": "verifies: ALPHA-106",
                  "other-project": "verifies: ALPHA-107"},
        "requirements": [
            ("ALPHA-100", "Device plug", "https://polarion.example.com/#/workitem?id=ALPHA-100 "
             "https://jira-old.example.com/browse/ALPHA-45678"),
            ("ALPHA-101", "No Jira", "https://polarion.example.com/#/workitem?id=ALPHA-101"),
            ("ALPHA-102", "Feature A", "https://jira.example.com/browse/ALPHA-50001"),
            ("ALPHA-103", "Feature B", "https://jira.example.com/browse/ALPHA-50002"),
            ("ALPHA-105", "Mangled", "https://jira.example.com/jira/software/ALPHA"),
            ("ALPHA-106", "Bare key", "ALPHA-100"),
            ("ALPHA-107", "Elsewhere", "https://jira.example.com/browse/OTHER-1")],
        "holds": {4: "requirement-without-jira", 6: "ambiguous-jira", 7: "automation-empty",
                  8: "requirement-not-in-export", 9: "unexpected-status", 11: "invalid-jira-url",
                  12: "bare-key-is-polarion-id", 13: "wrong-jira-project"},
        "pytest": ("pytest.ini", "[pytest]\naddopts =\n    --strict-markers\nmarkers =\n"
                                 "    polarion: the Polarion test case a test covers\n"
                                 "    manual: a design stub, not automated yet\n")},
    "beta": {
        "pid": "BTC", "encoding": "utf-8", "delimiter": "\t",
        "header": ["Work Item", "Kind", "Name", "State", "Automation Status", "Priority", "Jira", "Procedure",
                   "Area", "Summary", "Preconditions"],
        "type": {"case": "Test", "requirement": "Need"},
        "status": {"ok": "Active", "inactive": "Retired", "proposed": "Draft", "weird": "Unknown",
                   "retired": "Obsolete"},
        "automation": {"todo": "Pending", "todo2": "pending", "done": "Scripted", "done2": "scripted",
                       "manual": "Manual", "manual2": "manual", "blank": ""},
        "importance": {"top": "Must", "high": "should"},
        "steps": ("Action", "Outcome"),
        "trace": {"good": "https://issues.example.org/browse/BETA-45678", "no-jira": "", "bare": "BETA-45678",
                  "two": "https://issues.example.org/browse/BETA-50001 https://issues.example.org/browse/BETA-50002",
                  "lost": "see the epic", "none": "", "bad-url": "https://issues.example.org/jira/software/BETA",
                  "bare-polarion": "BTC-1", "other-project": "https://issues.example.org/browse/OTHER-1"},
        "requirements": None,
        "holds": {4: "case-without-jira", 6: "ambiguous-jira", 7: "automation-empty", 8: "case-without-jira",
                  9: "unexpected-status", 11: "invalid-jira-url", 12: "bare-key-is-polarion-id",
                  13: "wrong-jira-project"},
        "pytest": ("tox.ini", "[tox]\nenvlist = py\n\n[pytest]\naddopts = --strict-markers\nmarkers =\n"
                              "    tc_id: the test case a test covers\n")},
}

# The synthetic export, the same rows for both teams: n (0 = no ID), title,
# Status, Automation, how it links Jira, importance, and what else it has.
ROWS = (
    (1, "Plug a device", "ok", "todo", "good", "top", "full"),
    (2, "Old flow", "inactive", "todo", "good", "", ""),
    (3, "Done", "ok", "done", "good", "", ""),
    (4, "Manual, no Jira", "ok", "manual", "no-jira", "", ""),
    (5, "Stubbed already", "ok", "todo2", "bare", "high", ""),
    (6, "Two features", "proposed", "todo", "two", "", ""),
    (7, "Blank automation", "ok", "blank", "good", "", ""),
    (8, "Lost requirement", "ok", "todo", "lost", "", ""),
    (0, "No id", "ok", "todo", "none", "", ""),
    (1, "Plug a device", "ok", "todo", "good", "top", "full"),
    (9, "Odd status", "weird", "todo", "good", "", ""),
    (10, "Manual check", "ok", "manual2", "good", "", ""),
    (11, "Bad link", "ok", "todo", "bad-url", "", ""),
    (12, "Bare key", "ok", "todo", "bare-polarion", "", ""),
    (13, "Other project", "ok", "todo", "other-project", "", "api"),
    (15, "Automated, no code", "ok", "done2", "good", "", ""),
    (100, "Device plug", "ok", "blank", "none", "", "requirement"),
)


def team_values(paths, fx):
    """A team's values found in the engine's own files: [str].

    Example domains, the fixtures' own IDs and lint codes, placeholders and a
    few generic tokens are allowed; any other host, repo owner, work item ID or
    lint code belongs in some team's profile, not here.
    """
    prefixes = {"PROJ", "OTHER", "UTF", "SHA"} | {VOCAB[n]["pid"] for n in fx}
    codes = {"E501"}
    for p in fx.values():
        prefixes |= set(p["trace"]["jira_projects"])
        codes |= set(noqa_codes(p["stubs"]["def_suffix"]) or [])
    owners = {"example", "example-org", "owner", "org"}
    out = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        name = os.path.basename(path)
        for m in re.finditer(r"https?://([\w.-]+)(/[^\s\"'<>)`\]]*)?", text):
            host, first = m.group(1).lower(), (m.group(2) or "/").split("/")[1]
            if not (re.search(r"(^|\.)example(\.(com|org))?$", host)
                    or host in ("github.com", "gitlab.com") and (first in owners or first.startswith("{"))):
                out.append("%s: %s" % (name, m.group(0)))
        out += ["%s: %s" % (name, m.group(0)) for m in re.finditer(r"\b([A-Z][A-Z\d]*)-\d+\b", text)
                if m.group(1) not in prefixes]
        out += ["%s: %s" % (name, m.group(0)) for m in re.finditer(r"\b([\w.-]+)/[\w.-]+@[0-9a-f]{7,40}\b", text)
                if m.group(1) not in owners]
        out += ["%s: %s" % (name, m.group(0)) for m in re.finditer(r"noqa:\s*([A-Z]+\d+)", text)
                if m.group(1) not in codes]
    return out


def self_test(tmp):
    """W0-W6 for two synthetic teams, alpha and beta, after unit checks."""
    def sh(cwd, *cmd):
        subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)

    def write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def ok(*argv):
        code = main(list(argv))
        assert code == 0, (argv, code)

    def fails(code, *argv):
        got = main(list(argv))
        assert got == code, (argv, got)

    def fill(path, decisions):
        header, _, recs = read_csv(path, "utf-8-sig")
        out = []
        for _, _, cells, _ in recs:
            cells.update(decisions.get(cells["polarion_id"], {}))
            out.append(cells)
        write_csv(path, header, out)

    fx = fixtures()
    # The profiles: both fixtures and the example are valid, and the fixtures disagree on every
    # key but repo.framework, so a value hard-coded in the engine breaks one of them.
    for name, prof in fx.items():
        assert check_profile(prof) == [], (name, check_profile(prof))
    with open(os.path.join(HERE, "profile.example.yaml"), encoding="utf-8") as f:
        assert check_profile(yaml.safe_load(f)) == []
    a_, b_ = dict(profile_leaves(fx["alpha"])), dict(profile_leaves(fx["beta"]))
    assert set(a_) == set(b_), set(a_) ^ set(b_)
    assert [k for k in a_ if a_[k] == b_[k]] == ["repo.framework"], [k for k in a_ if a_[k] == b_[k]]
    # A profile's mistakes are listed, never guessed around.
    bad = copy.deepcopy(fx["alpha"])
    del bad["trace"]["roles"]
    bad["extra"] = 1
    assert sorted(check_profile(bad)) == ["extra: not a profile key", "trace.roles: missing (every key is required)"]
    bad = copy.deepcopy(fx["alpha"])
    bad["repo"]["root"] = "../tests"
    bad["export"]["aliases"]["automation"]["Done"] = "finished"
    bad["selection"]["exclude"].append({"status": "gone"})
    bad["ids"]["stub_carrier"] = "docstring"
    bad["checks"][0]["run"] = ["true"]
    assert [e.split(":")[0] for e in check_profile(bad)] == [
        "export.aliases.automation", "selection.exclude[2]", "repo.root", "ids.stub_carrier", "checks[0]"], \
        check_profile(bad)
    # No team's hosts, repos, IDs or lint codes in the engine, its runbook, its example or its agent.
    paths = [os.path.join(HERE, n) for n in ("migrate.py", "SKILL.md", "profile.example.yaml")]
    paths += [p for p in [os.path.join(HERE, "..", "..", "agents", "polarion-triager.md")] if os.path.exists(p)]
    assert team_values(paths, fx) == [], team_values(paths, fx)

    # Scanner: a module pytestmark skip and `Cls.__test__ = False` after the class switch tests off.
    off = scan_file("tests/x/test_s.py", 'import pytest\n\npytestmark = [pytest.mark.skip(reason="r")]\n\n\n'
                    '@pytest.mark.polarion("PROJ-30")\ndef test_a(server):\n    """A."""\n', "polarion")
    assert off[0]["disabled"] == "module pytestmark skip" and not implemented_evidence(off)
    off = scan_file("tests/x/test_l.py", 'import pytest\n\n\nclass TestL:\n    @pytest.mark.polarion("PROJ-31")\n'
                    '    def test_b(self, server):\n        pass\n\n\nTestL.__test__ = False\n', "polarion")
    assert off[0]["disabled"] == "class __test__ = False"
    # Links: several per cell, a role with no colon, an ID inside a title.
    assert parse_links("verifies: PROJ-1 - A, verifies: PROJ-2 - B") == [("PROJ-1", "verifies"), ("PROJ-2", "verifies")]
    assert parse_links("verifies PROJ-1; relates_to: PROJ-2 - see PROJ-3") == [("PROJ-1", "verifies"),
                                                                             ("PROJ-2", "relates to")]
    assert parse_links("PROJ-1 - Plug, unplug (verifies)<br/>PROJ-4") == [("PROJ-1", "verifies"), ("PROJ-4", "")]
    # List marks, a project prefix, a bracketed role and a Polarion URL still give their link;
    # a parenthesis that names no role, and an ID after ', ' inside a title, are title text.
    assert parse_links("- verifies: PROJ-1 - A\n1. [verifies] PROJ/PROJ-2 - B\nhttps://p.example.com/workitem?id=PROJ-3") \
        == [("PROJ-1", "verifies"), ("PROJ-2", "verifies"), ("PROJ-3", "")]
    assert parse_links("verifies: PROJ-1 - Backup, PROJ-9 follow-up") == [("PROJ-1", "verifies")]
    assert parse_links("PROJ-1 - Storage agnostic tracking (Tech Preview)") == [("PROJ-1", "")]
    # Steps: a header row names the columns, a further column stays on its step, an index
    # column is dropped, text outside the table is kept, and unclosed cells close.
    heads = fx["alpha"]["export"]["steps_headers"]
    st, ex, _ = split_steps("<p>Use two workers</p><table><tr><th>Step</th><th>Expected Result</th>"
                            "<th>Notes</th></tr><tr><td>Start the server<td>Server runs<td>OS 9</table>", heads)
    assert st == ["Use two workers", "Start the server; Notes: OS 9"] and ex == ["Server runs"], (st, ex)
    assert split_steps("<table><tr><td>Step 1</td><td>Boot</td><td>Up</td></tr></table>", heads)[:2] == (["Boot"],
                                                                                                        ["Up"])
    # A <td> header row naming a step and a result column; text after the table stays last.
    st, ex, _ = split_steps("<table><tr><td>Step</td><td>Test Data</td><td>Expected Result</td></tr>"
                            "<tr><td>Create a server</td><td>os9</td><td>Server created</td></tr></table>"
                            "<p>Clean up</p>", heads)
    assert st == ["Create a server; Test data: os9", "Clean up"] and ex == ["Server created"], (st, ex)
    # A "Step" column of indexes beside a Description column: the text is in Description.
    st, ex, _ = split_steps("<table><tr><th>Step</th><th>Description</th><th>Expected Result</th></tr>"
                            "<tr><td>Step 1</td><td>Start the server</td><td>Server runs</td></tr></table>", heads)
    assert (st, ex) == (["Start the server"], ["Server runs"]), (st, ex)
    # beta's own header words place the same columns.
    st, ex, _ = split_steps("<table><tr><td>Nr</td><td>Action</td><td>Outcome</td></tr>"
                            "<tr><td>1</td><td>Boot</td><td>Up</td></tr></table>", fx["beta"]["export"]["steps_headers"])
    assert (st, ex) == (["Boot"], ["Up"]), (st, ex)
    # A spreadsheet export's Test Steps cell: the table flattened to tab-separated text.
    st, ex, pairs = split_steps("Step\tExpected Result\t\nBoot the server\n\n$ start srv\n\tServer runs\t\n"
                                "Ping it\tReply\t", heads)
    assert (st, ex) == (["Boot the server; $ start srv", "Ping it"], ["Server runs", "Reply"]), (st, ex)
    assert pairs[0] == {"step": "Boot the server; $ start srv", "expected": "Server runs"}, pairs
    assert tab_table("Notes\tMore\t\nfree text", {"step"}, {"expectedresult"}) is None
    assert plain_steps("1. Create a server\n   with two disks\nExpected: both attached\n2. Ping") == (
        ["Create a server with two disks", "Ping"], ["both attached"],
        [{"step": "Create a server with two disks", "expected": "both attached"}, {"step": "Ping", "expected": ""}])
    assert plain("Prepare<div>Attach</div><style>p{x}</style>").split() == ["Prepare", "Attach"]
    # Setup: a nested bullet or snippet stays with its numbered item, its layout kept.
    assert items("1. Create a server with\n- two disks\n    config: |\n      size: 1\n2. Boot it") == [
        "Create a server with\n- two disks\n    config: |\n      size: 1", "Boot it"]
    assert items("- Prepare\n- Attach") == ["Prepare", "Attach"]  # not numbered: a line per item
    # A title the export cut short reads in full from the description it starts.
    assert full_title({"title": "Reject a second VM...", "description": "Reject a second VM  with the same IP"}) \
        == "Reject a second VM with the same IP"
    assert full_title({"title": "Reject a second VM...", "description": "Something else"}) == "Reject a second VM..."
    assert full_title({"title": "Boot", "description": "Boot a VM"}) == "Boot"
    # One row per step: a row with no ID joins the case above when its other cells repeat the case's.
    hdr = ["ID", "Setup", "#", "Step", "Expected Result", "Project"]
    recs = [(i + 1, i + 2, dict(zip(hdr, c)), None) for i, c in enumerate([
        ["PROJ-1", "VM", "1", "Boot <it>", "Up", "X/PROJ-1"], ["", "", "2", "Ping", "Replies", "X/PROJ-1"],
        ["", "", "3", "Stray", "", "X/PROJ-9"], ["PROJ-2", "", "", "", "", "X/PROJ-2"]])]
    hh = fixtures()["alpha"]["export"]["steps_headers"]
    folded, col, n = fold_step_rows(hdr, recs, {"id": "ID", "setup": "Setup", "expected": "Expected Result"}, hh)
    assert (col, n, [r[2]["ID"] for r in folded]) == ("Step", 1, ["PROJ-1", "", "PROJ-2"]), (col, n, folded)
    assert split_steps(folded[0][2]["Step"], hh)[2] == [{"step": "Boot <it>", "expected": "Up"},
                                                        {"step": "Ping", "expected": "Replies"}]
    assert folded[0][2]["Expected Result"] == "" and folded[2][2]["Step"] == ""
    assert fold_step_rows(hdr[:2], recs, {"id": "ID"}, hh)[1:] == (None, 0)  # no index column: as it is
    # .ods: the first sheet, line breaks kept, repeated padding capped and dropped.
    ods = os.path.join(tmp, "sheet.ods")
    with zipfile.ZipFile(ods, "w") as z:
        z.writestr("content.xml", '<o xmlns:table="%s" xmlns:text="%s"><table:table>'
                   '<table:table-row><table:table-cell><text:p>ID</text:p></table:table-cell>'
                   '<table:table-cell table:number-columns-repeated="2"><text:p>T</text:p></table:table-cell>'
                   '<table:table-cell table:number-columns-repeated="16000"/></table:table-row>'
                   '<table:table-row><table:table-cell><text:p>PROJ-1</text:p></table:table-cell>'
                   '<table:table-cell/><table:table-cell><text:p>a<text:line-break/>b<text:s text:c="2"/>c'
                   '</text:p></table:table-cell></table:table-row>'
                   '<table:table-row table:number-rows-repeated="1048000"><table:table-cell/></table:table-row>'
                   '</table:table></o>' % (ODS % "table", ODS % "text"))
    assert ods_rows(ods) == [["ID", "T", "T"], ["PROJ-1", "", "a\nb  c"]], ods_rows(ods)
    assert read_csv(ods, None)[:3:2] == (["ID", "T", "T (2)"], [(1, 2, {"ID": "PROJ-1", "T": "", "T (2)": "a\nb  c"},
                                                                  None)]), read_csv(ods, None)  # no copy lost
    assert plain("&lt;p&gt;A server&lt;/p&gt;").strip() == "A server"
    # Jira: a link on an older host of the same Jira moves to the base; another host is refused.
    assert parse_jira("https://jira-old.example.com/browse/PROJ-7?focusedId=1", "https://jira.example.com",
                      ["jira-old.example.com"], set())[0] == [("https://jira.example.com/browse/PROJ-7", "PROJ-7")]
    assert parse_jira("https://jira.example.org/browse/PROJ-7", "https://jira.example.com", [], set())[1] \
        == "invalid-jira-url"
    # __test__ = False around a test wins over a skip on it: the stub is never collected.
    t = ast.parse("import pytest\n\n\nclass T:\n    __test__ = False\n\n    @pytest.mark.skip\n    def test_x(self):\n"
                  "        pass\n")
    assert why_off(t.body[1].body[1], parent_map(t), t) == "class __test__ = False"
    # A stub's Source: line has to say the sections are proposed, not just name them.
    vs = std_validator()
    lacking = {"source_pse": "missing", "source_missing": ["preconditions", "steps", "expected"]}
    assert vs.source_problem("Source: Polarion PROJ-1 lists no preconditions, steps or expected result; "
                             "all are proposed.", lacking) is None
    assert vs.source_problem("Source: Polarion's own steps and expected result; the preconditions are "
                             "proposed.", lacking)
    # The def suffix: joined to a noqa the line has (flake8 reads one per line), never doubled,
    # taken off for a decorator; a suffix that is no noqa is added once too.
    src = 'class T:\n    __test__ = False\n\n    def test_x(self):  # noqa: E501\n        """Doc."""\n'
    t = ast.parse(src)
    assert "# noqa: E501, X100" in build_module(src, t, {t.body[0].body[1]: ["PROJ-1"]}, set(), "markers",
                                                "polarion", "# noqa: X100")
    assert with_suffix("    def test_x(self):  # noqa: X100", "# noqa: X100").count("X100") == 1
    # One test on several cases: an id line each, and a Markers: section left empty goes.
    src = ('class T:\n    def test_x(self):\n        """\n        Test that it works.\n\n'
           '        Jira: https://j.example.com/browse/PROJ-100\n\n        Markers:\n'
           '            - polarion("PROJ-1")\n            - polarion("PROJ-2")\n\n        Steps:\n'
           '            1. Act\n        """\n')
    t = ast.parse(src)
    two = build_module(src, t, {t.body[0].body[0]: ["PROJ-1", "PROJ-2"]}, set(), "line", "polarion", "",
                       id_line="Polarion: {id}")
    assert "        Polarion: PROJ-1\n        Polarion: PROJ-2\n" in two and "Markers:" not in two, two
    case = {"decision": {}, "jira_url": "https://j.example.com/browse/PROJ-100",
            "pse": {"source": "complete", "missing": []}}
    rows = {"PROJ-1": case, "PROJ-2": case, "PROJ-3": dict(case, jira_url="https://j.example.com/browse/PROJ-200")}
    line_ids = {"stub_carrier": "line", "line": "Polarion: {id}", "mark": "polarion", "sync": None}
    assert check_module(two, {"PROJ-1", "PROJ-2"}, rows, set(), False, line_ids) == []
    assert check_module(two, {"PROJ-1", "PROJ-2", "PROJ-4"}, rows, set(), False, line_ids) == ["PROJ-4: no stub"]
    apart = two.replace("Polarion: PROJ-2", "Polarion: PROJ-3")  # cases with their own requirements
    assert any("different Jira requirements" in e
               for e in check_module(apart, {"PROJ-1", "PROJ-3"}, rows, set(), False, line_ids))
    assert without_suffix("    def test_x(self):  # noqa: E501, X100", "# noqa: X100") \
        == "    def test_x(self):  # noqa: E501"
    assert with_suffix(with_suffix("    def test_x(self):", "# see the plan"), "# see the plan") \
        == "    def test_x(self):  # see the plan"
    # A team's form: Jira line, id line, then the description; Priority and Source left out; no [TS-...].
    lines = ["        Test that it works. [TS-PROJ-1-001]", "", "        Priority: P2",
             "        Jira: https://j.example.com/browse/PROJ-1  # skip",
             "        Source: Polarion PROJ-2 lists no steps; the Steps below are", "            proposed.", "",
             "        Markers:", "            - ipv4", "", "        Steps:", "            1. Act"]
    assert stub_docstring(lines, "PROJ-2", "Polarion: {id}", ["Priority", "Source"]) == [
        "        Jira: https://j.example.com/browse/PROJ-1  # skip", "        Polarion: PROJ-2", "",
        "        Test that it works.", "", "        Markers:", "            - ipv4", "", "        Steps:",
        "            1. Act"]
    assert stub_docstring(lines, "PROJ-2")[0] == "        Test that it works." and len(stub_docstring(lines, "PROJ-2")) == 12
    # A repo that names ids by a docstring line: found with ids.line, evidence only on a test that runs.
    src = ('class TestX:\n    def test_a(self, server):\n        """\n        Polarion: PROJ-7\n        """\n'
           '        assert server\n\n    def test_b(self):\n        """\n        Polarion: PROJ-8\n        """\n\n'
           '    test_b.__test__ = False\n')
    occ = {o["id"]: o for o in scan_file("t.py", src, "polarion", line="Polarion: {id}")}
    assert occ["PROJ-7"]["kind"] == "docstring-line" and implemented_evidence([occ["PROJ-7"]]), occ
    assert occ["PROJ-8"]["test"] == "t.py::TestX::test_b" and not implemented_evidence([occ["PROJ-8"]]), occ
    assert scan_file("t.py", src, "polarion") == [] and id_line_pattern("Polarion: {id}").findall(src) \
        == ["PROJ-7", "PROJ-8"]
    assert context_signals({"prs": [{"url": "u1", "reverted_by": "not checked"},
                                    {"url": "u2", "reverted_by": "https://github.com/example/r/pull/9"}]}) \
        == ["PR u2 reverted by https://github.com/example/r/pull/9"]
    if sys.version_info >= (3, 11):  # pyproject.toml needs tomllib
        write(os.path.join(tmp, "pp", "pyproject.toml"),
              '[tool.pytest.ini_options]\naddopts = ["--strict-markers"]\nmarkers = ["tc_id: x"]\n')
        assert registered_markers(os.path.join(tmp, "pp")) == (BUILTIN_MARKS | {"tc_id"}, True)

    def flow(tmp, name, P):
        """W0-W6 for one fixture team."""
        V, tr = VOCAB[name], P["trace"]
        R, M, carrier, suffix = P["repo"]["root"], P["ids"]["mark"], P["ids"]["stub_carrier"], P["stubs"]["def_suffix"]

        def pid(n):
            return "%s-%d" % (V["pid"], n)

        def jkey(n):
            return "%s-%d" % (tr["jira_projects"][0], n)

        def jurl(n):
            return "%s/browse/%s" % (tr["jira_base"], jkey(n))

        prof_file = os.path.join(tmp, "profile.yaml")
        write(prof_file, yaml.safe_dump(P, sort_keys=False))

        def refreeze(run, changes):
            """Freeze a variant of the profile into the run: {dotted key: value}."""
            q = copy.deepcopy(P)
            for key, value in changes.items():
                *path, last = key.split(".")
                node = q
                for k in path:
                    node = node[k]
                node[last] = value
            write(os.path.join(tmp, "variant.yaml"), yaml.safe_dump(q, sort_keys=False))
            ok("profile", run, os.path.join(tmp, "variant.yaml"))

        # A tests repo: an implemented sibling (3), a parametrised one (14), a disabled stub
        # with a live marker (5), and a Markers: mention (12).
        repo = os.path.join(tmp, "repo")
        write(os.path.join(repo, V["pytest"][0]), V["pytest"][1])
        for d in ("", "web", "web/upload", "web/bridge", "api"):
            write(os.path.join(repo, R, d, "__init__.py"), "")
        write(os.path.join(repo, R, "web", "upload", "test_upload.py"),
              'import pytest\n\n\n@pytest.mark.%s("%s")\ndef test_plug_device(server):\n'
              '    """Plug a device."""\n    assert server.devices\n\n\n'
              '@pytest.mark.parametrize("x", [pytest.param(1, marks=pytest.mark.%s("%s"))])\n'
              'def test_param(x):\n    assert x\n' % (M, pid(3), M, pid(14)))
        write(os.path.join(repo, R, "web", "bridge", "test_bridge.py"),
              'import pytest\n\n\nclass TestBridge:\n    __test__ = False\n\n'
              '    @pytest.mark.%s("%s")\n    def test_bridge(self):\n        """Stub."""\n\n\n'
              'def test_other():\n    """\n    Markers:\n        - %s("%s")\n    """\n\n\n'
              'test_other.__test__ = False\n' % (M, pid(5), M, pid(12)))
        write(os.path.join(repo, R, "api", "test_disk.py"), "def test_disk():\n    assert True\n")
        sh(repo, "git", "init", "-q", "-b", P["repo"]["default_branch"])
        sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
        sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base")

        inv = scan_repo(repo, M)
        assert inv[pid(3)][0]["kind"] == "decorator" and inv[pid(3)][0]["implemented"]
        assert inv[pid(14)][0]["kind"] == "param" and inv[pid(14)][0]["test"].endswith("::test_param")
        assert inv[pid(5)][0]["disabled"] == "class __test__ = False" and not inv[pid(5)][0]["implemented"]
        assert inv[pid(12)][0]["kind"] == "markers-entry"
        assert implemented_evidence(inv[pid(3)]) and not implemented_evidence(inv[pid(5)])
        assert registered_markers(repo) == (BUILTIN_MARKS | {M} | set(P["stubs"]["marks"]), True)

        steps_html = ("<table><tr><th>#</th><th>%s</th><th>%s</th></tr>" % V["steps"]
                      + "<tr><td>1</td><td>Start a server</td><td>Server is up</td></tr>"
                      "<tr><td>2</td><td>Plug a device</td><td>Device is attached</td></tr></table>")

        def write_export(path, change=None):
            """The team's case export; `change` = {n: Status key} for a later one."""
            with open(path, "w", encoding=V["encoding"], newline="") as f:
                w = csv.writer(f, delimiter=V["delimiter"])
                w.writerow(V["header"])
                for n, title, st, au, trace, imp, extra in ROWS:
                    full = extra == "full"
                    w.writerow([pid(n) if n else "", V["type"]["requirement" if extra == "requirement" else "case"],
                                title, V["status"][(change or {}).get(n, st)], V["automation"][au],
                                V["importance"].get(imp, ""), V["trace"][trace], steps_html if full else "",
                                "API" if extra == "api" else "Web" if full else "",
                                "<p>Plug it</p>" if full else "", "A running server" if full else ""])

        cases = os.path.join(tmp, "cases.csv")
        write_export(cases)
        given = []
        if V["requirements"]:
            reqs = os.path.join(tmp, "reqs.csv")
            with open(reqs, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f, delimiter=";")  # Excel writes semicolons in some locales
                w.writerow(["ID", "Title", "Hyperlinks"])
                w.writerows(V["requirements"])
            given = ["--requirements", reqs]
        run = os.path.join(tmp, "run")

        # W0
        ok("init", run, "--profile", prof_file, "--cases", cases, *given, "--tests-repo", repo,
           "--query", "type:testcase", "--exported-at", "2026-10-06")
        man = load_manifest(run)
        assert man["inputs"]["cases"]["records"] == 17 and man["inputs"]["cases"]["delimiter"] == V["delimiter"]
        assert man["inputs"]["cases"]["sha256"] == sha256(cases) and man["tests_repo"]["commit"]
        assert man["profile"]["sha256"] == sha256(run_file(run, "profile.yaml")) == sha256(prof_file)
        fails(2, "init", run, "--profile", prof_file, "--cases", cases)  # a run is frozen once
        retry = os.path.join(tmp, "run-retry")
        fails(2, "init", retry, "--profile", prof_file, "--cases", cases, "--tests-repo", os.path.join(tmp, "nowhere"))
        ok("init", retry, "--profile", prof_file, "--cases", cases)  # the failed attempt froze nothing
        if tr["via"] == "case":  # each case holds its Jira link: a requirements export is a mistake
            fails(2, "init", os.path.join(tmp, "run-reqs"), "--profile", prof_file, "--cases", cases,
                  "--requirements", cases)
        write(os.path.join(tmp, "broken.yaml"), yaml.safe_dump(dict(P, extra=1)))
        fails(1, "init", os.path.join(tmp, "run-broken"), "--profile", os.path.join(tmp, "broken.yaml"),
              "--cases", cases)
        fails(1, "check-profile", os.path.join(tmp, "broken.yaml"))
        ok("check-profile", prof_file)

        # W1. A header the export lacks fails, naming the export's columns; re-frozen, the
        # team's own profile reads it.
        refreeze(run, {"export.columns.status": ["Nope"]})
        fails(2, "ledger", run)
        ok("profile", run, prof_file)
        assert len(load_manifest(run)["profile_history"]) == 2
        ok("ledger", run)
        led = load_ledger(run)
        by = {}
        for r in led["rows"]:
            by.setdefault(r["polarion_id"], r)
        c = led["counts"]
        assert c["input_records"] == 17 and c["not_a_test_case"] == 1 and c["unaccounted"] == 0
        assert c["states"] == {"resolved": 3, "excluded": 3, "held": 8, "invalid": 1, "duplicate": 1}, c
        assert by[pid(1)]["jira_url"] == jurl(45678) and led["profile"]["sha256"] == sha256(prof_file)
        assert by[pid(1)]["pse"]["steps"] == ["Start a server", "Plug a device"]
        assert by[pid(1)]["pse"]["expected"] == ["Server is up", "Device is attached"]
        assert by[pid(1)]["pse"]["step_results"][1] == {"step": "Plug a device", "expected": "Device is attached"}
        assert by[pid(1)]["pse"]["source"] == "complete" and by[pid(6)]["pse"]["source"] == "missing"
        assert by[pid(5)]["state"] == "resolved" and "existing-marker" in by[pid(5)]["flags"]
        assert "live-marker-on-stub" in by[pid(5)]["flags"]
        assert "implemented-in-code" not in by[pid(5)]["flags"]  # a disabled stub proves nothing
        assert ("jira-from-bare-key" in by[pid(5)]["flags"]) == (tr["via"] == "case")
        assert by[pid(10)]["state"] == "resolved" and "manual-only" in by[pid(10)]["flags"]
        holds = {p: by[p]["holds"] for p in by if by[p]["state"] == "held"}
        assert holds == {pid(n): [h] for n, h in V["holds"].items()}, holds
        assert [r["state"] for r in led["rows"] if r["polarion_id"] == pid(1)] == ["resolved", "duplicate"]
        rule = [", ".join("%s is %s" % (f.capitalize(), v) for f, v in x.items()) for x in P["selection"]["exclude"]]
        assert sorted(r["detail"][0] for r in led["rows"] if r["state"] == "excluded") == sorted(
            [rule[0], rule[1], rule[1]])  # case 15's label reads as the second rule's value (an alias)

        if tr["via"] == "requirement":
            # One combined export: field-id headers, a padded header, a short row, a requirement on
            # two rows, other link roles, a missing requirement, a Type the profile does not name,
            # an alias, and a link on the Jira's older host.
            edge = os.path.join(tmp, "edge.csv")
            with open(edge, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["ID", "Type", "Title", "Status", "Case Automation", "linkedWorkItems", "testSteps",
                            "Hyperlinks", ""])
                w.writerows([
                    ("ALPHA-21", "Test Case", "Two", "Approved", "Not Automated",
                     "verifies: ALPHA-200 - A, verifies: ALPHA-201 - B", "", "", ""),
                    ("ALPHA-22", "Test Case", "Related", "Approved", "Not Automated", "relates_to: ALPHA-200 - A",
                     "", "", ""),
                    ("ALPHA-23", "Test Case", "Lost", "Approved", "Not Automated",
                     "verifies: ALPHA-200\nverifies: ALPHA-299", "", "", ""),
                    ("ALPHA-24", "Test Cases", "Odd type", "Approved", "Not Automated", "verifies: ALPHA-200",
                     "", "", ""),
                    ("ALPHA-25", "Test Case", "CI", "Approved", "Automated (CI)", "verifies: ALPHA-200", "1. Boot",
                     "", ""),
                    ("ALPHA-26", "Test Case", "Twice", "Approved", "Not Automated", "verifies: ALPHA-202 - C", ""),
                    ("ALPHA-27", "Test Case", "Old host", "Approved", "Not Automated", "verifies: ALPHA-200 - A",
                     "", "", ""),
                    ("ALPHA-200", "Requirement", "A", "", "", "", "", "https://jira-old.example.com/browse/ALPHA-70000",
                     ""),
                    ("ALPHA-201", "Requirement", "B", "", "", "", "", "https://jira.example.com/browse/ALPHA-70001", ""),
                    ("ALPHA-202", "Requirement", "C", "", "", "", "", "https://jira.example.com/browse/ALPHA-70002", ""),
                    ("ALPHA-202", "Requirement", "C", "", "", "", "", "https://jira.example.com/browse/ALPHA-70003", ""),
                    ("ALPHA-203", "Heading", "Section", "", "", "", "", "", ""),
                ])
            erun = os.path.join(tmp, "edge-run")
            ok("init", erun, "--profile", prof_file, "--cases", edge, "--tests-repo", repo)
            ok("ledger", erun)
            eled = load_ledger(erun)
            e = {r["polarion_id"]: r for r in eled["rows"]}
            assert eled["counts"]["not_a_test_case"] == 5 and eled["columns"]["cases"]["steps"] == "testSteps"
            assert e["ALPHA-21"]["holds"] == ["ambiguous-jira"]
            assert e["ALPHA-22"]["holds"] == ["no-linked-requirement"]
            assert e["ALPHA-22"]["other_links"][0]["role"] == "relates to"
            assert e["ALPHA-23"]["holds"] == ["requirement-not-in-export"]
            assert e["ALPHA-24"]["holds"] == ["unexpected-type"] and e["ALPHA-25"]["state"] == "excluded"
            assert e["ALPHA-26"]["holds"] == ["ambiguous-jira"] and "short-row" in e["ALPHA-26"]["flags"]
            assert e["ALPHA-27"]["jira_url"] == "https://jira.example.com/browse/ALPHA-70000"

            # A query-shaped export: semicolons, a multi-line cell, repeated headers (the first copy
            # is the case's), and no Automation column since the query pinned it (init --fixed).
            qx, qreqs = os.path.join(tmp, "query.csv"), os.path.join(tmp, "query-reqs.csv")
            with open(qx, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["ID", "Case Component", "Title", "Status", "Created", "Description", "Setup",
                            "Test Steps", "Linked Work Items", "Description", "Setup", "Comments",
                            "Linked Work Items"])
                w.writerow(["ALPHA-31", "Web", "Mine", "Approved", "2020-03-31", "Own text", "1. A cluster\n2. A bridge",
                            "", "verifies: ALPHA-201 - B", "Other text", "Other setup", "", "verifies: ALPHA-299"])
                w.writerow(["ALPHA-32", "Web", "Gone", "Inactive", "2020-03-31", "", "", "", "verifies: ALPHA-201",
                            "", "", "", ""])
            with open(qreqs, "w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows([["ID", "Title", "Hyperlinks"],
                                         ["ALPHA-201", "B", "https://jira.example.com/browse/ALPHA-70001"]])
            fails(2, "init", os.path.join(tmp, "q-bad"), "--profile", prof_file, "--cases", qx,
                  "--requirements", qreqs, "--fixed", "automation=bogus")
            for name, allows in (("q-none", None), ("q-run", "notautomated,manualonly"),
                                 ("q-mixed", "automated,notautomated")):
                qrun = os.path.join(tmp, name)
                ok("init", qrun, "--profile", prof_file, "--cases", qx, "--requirements", qreqs,
                   *(["--fixed", "automation=" + allows] if allows else []))
                if not allows:
                    fails(2, "ledger", qrun)  # no Automation column, and nothing says what the query allowed
                    continue
                ok("ledger", qrun)
                q = {r["polarion_id"]: r for r in load_ledger(qrun)["rows"]}
                assert q["ALPHA-32"]["state"] == "excluded"
                if name == "q-mixed":
                    assert q["ALPHA-31"]["holds"] == ["automation-empty"], q["ALPHA-31"]
                    continue
                assert "Description (2)" in load_manifest(qrun)["inputs"]["cases"]["header"]
                assert q["ALPHA-31"]["state"] == "resolved" and q["ALPHA-31"]["jira_key"] == "ALPHA-70001"
                assert q["ALPHA-31"]["source"]["description"] == "Own text"
                assert q["ALPHA-31"]["pse"]["preconditions"] == ["A cluster", "A bridge"]
                assert {"automation-from-query", "maybe-manual-only"} <= set(q["ALPHA-31"]["flags"])

        # W2
        fails(2, "triage", run, "queue")  # the invalid row blocks triage
        ok("triage", run, "queue", "--allow-defects")
        queue = load_json(run_file(run, "triage", "queue.json"))
        K = jkey(45678)
        assert [g["jira_key"] for g in queue["groups"]] == [K]
        group = queue["groups"][0]
        assert [x["polarion_id"] for x in group["cases"]] == [pid(1), pid(5), pid(10)]
        assert pid(3) in [s["polarion_id"] for s in group["siblings"]]
        ctx_name = "%s@20261006T100000Z.json" % K
        ctx = {"jira_key": K, "fetched_at": "2026-10-06T10:00:00Z", "error": None,
               "jira": {"summary": "Device plug", "type": "Story", "status": "Closed", "resolution": "Done"},
               "product": [{"claim": "plugging is in the API", "source": "the docs"}]}
        save_json(run_file(run, "triage", "context", ctx_name), ctx)
        ev = [{"claim": "Jira story is Done", "source": jurl(45678)}]
        stub_test = "%s/web/bridge/test_bridge.py::TestBridge::test_bridge" % R
        verdicts = {"jira_key": K, "context_snapshot": ctx_name, "model": "claude-opus-5-5",
                    "cases": [dict(polarion_id=pid(1), verdict="migrate", rationale="Shipped, untested.",
                                   uncertainty="low", proposed_team="web", evidence=ev,
                                   gaps=["no second device in the case"]),
                              dict(polarion_id=pid(5), verdict="designed-as-stub", rationale="A stub has it.",
                                   uncertainty="low", proposed_team="web", evidence=ev),
                              dict(polarion_id=pid(10), verdict="retire-candidate", rationale="Manual check.",
                                   uncertainty="high", proposed_team="web", evidence=ev)]}
        save_json(run_file(run, "triage", "verdicts", K + ".json"), verdicts)
        # A context source that is not a link, a stub verdict naming no stub, a manual-only case
        # that is not manual-only-review: all refused.
        fails(1, "triage", run, "merge")
        ctx["product"] = [{"claim": "plugging is in the API", "source": "example/product@abcdef1:pkg/plug.go:10-12"},
                          {"claim": "no e2e test unplugs", "source": "example/product@abcdef1:tests/"}]
        save_json(run_file(run, "triage", "context", ctx_name), ctx)
        verdicts["cases"][1]["covered_by"] = stub_test
        verdicts["cases"][2]["verdict"] = "manual-only-review"
        verdicts["cases"][0]["evidence"] = [{"claim": "trust me", "source": "my notes"}]
        save_json(run_file(run, "triage", "verdicts", K + ".json"), verdicts)
        fails(1, "triage", run, "merge")  # evidence needs a URL or repo@commit:path[:line]
        verdicts["cases"][0]["evidence"] = ev
        save_json(run_file(run, "triage", "verdicts", K + ".json"), verdicts)
        # When the Jira fetch fails, a manual-only case stays manual-only-review.
        bad = dict(ctx, error="%s: 404" % K)
        assert not [e for e in check_verdicts(group, verdicts, bad, ctx_name, R) if pid(10) in e]
        assert [e for e in check_verdicts(group, verdicts, bad, ctx_name, R) if pid(1) + ":" in e or pid(1) + " " in e]
        ok("triage", run, "merge", "--group", K, "--dry-run")
        assert not load_ledger(run)["rows"][0].get("triage")
        ok("triage", run, "merge")
        assert load_ledger(run)["rows"][0]["triage"]["verdict"] == "migrate"
        assert load_ledger(run)["rows"][0]["triage"]["gaps"] == ["no second device in the case"]

        # Team map, W3
        teams = {"teams": {"web": {"roots": ["%s/web" % R], "reviewer": "web-lead", "tracking_jira": jurl(80001)},
                           "api": {"roots": ["%s/api" % R], "reviewer": "api-lead", "components": ["API"]}},
                 "components": {"Web": "%s/web/upload" % R}, "approved_by": "web-lead", "approved_on": "2026-10-07"}
        teams_file = os.path.join(tmp, "teams.yaml")
        write(teams_file, yaml.safe_dump(dict(teams, components={"Web": "elsewhere/web"})))
        fails(1, "teams", run, teams_file)  # a folder outside the profile's repo.root
        write(teams_file, yaml.safe_dump(teams))
        ok("teams", run, teams_file)
        ok("review", run, "sheets")
        sheet = run_file(run, "review", "web.csv")
        _, _, recs = read_csv(sheet, "utf-8-sig")
        assert sorted(cells["polarion_id"] for _, _, cells, _ in recs) == sorted([pid(1), pid(10), pid(5)])
        assert {c["polarion_id"]: c["triage_covered_by"] for _, _, c, _ in recs}[pid(5)] == stub_test
        unassigned = run_file(run, "review", "unassigned.csv")
        assert os.path.exists(unassigned)
        _, _, recs = read_csv(run_file(run, "review", "api.csv"), "utf-8-sig")
        assert [cells["polarion_id"] for _, _, cells, _ in recs] == [pid(13)]  # the team's own component

        sign = {"reviewer": "web-lead", "date": "2026-10-08", "rationale": "reviewed"}
        fill(sheet, {pid(1): dict(sign, decision="migrate"),
                     pid(5): dict(sign, decision="migrate", reviewer=""),
                     pid(10): dict(sign, decision="retire", retire_reason="covered by manual QE",
                                   polarion_owner="polarion-owner")})
        fails(1, "review", run, "import", sheet)  # case 5 has no reviewer: nothing is imported
        assert not any(r.get("decision") for r in load_ledger(run)["rows"])
        fill(sheet, {pid(5): dict(sign, decision="migrate")})
        ok("review", run, "import", sheet)
        stale = os.path.join(tmp, "web-before-regeneration.csv")
        shutil.copyfile(sheet, stale)
        # A held case: the team names the Jira the hold was about, never the batch's tracking Jira.
        fill(unassigned, {pid(6): dict(sign, decision="migrate")})
        fails(1, "review", run, "import", unassigned)  # ambiguous Jira: chosen_jira is required
        old = ("https://" + tr["jira_hosts"][0]) if tr["jira_hosts"] else tr["jira_base"]
        fill(unassigned, {pid(6): dict(sign, decision="migrate", team="web",
                                       chosen_jira="%s/browse/%s" % (old, jkey(80001)))})
        fails(1, "review", run, "import", unassigned)  # the tracking issue, on any host of the Jira
        fill(unassigned, {pid(6): dict(sign, decision="migrate", team="web", date="2026-10-08 00:00:00",
                                       chosen_jira=jurl(50001), pse_note="Use a server with two ports")})
        ok("review", run, "import", unassigned)  # a spreadsheet's date-time reads as its date
        ok("review", run, "sheets")  # the reviewer's team assignment survives a regeneration
        assert pid(6) in [c["polarion_id"] for _, _, c, _ in read_csv(sheet, "utf-8-sig")[2]]
        fails(1, "review", run, "import", stale)  # its rows come from the sheet before the regeneration
        fill(sheet, {pid(10): {"decision": ""}})
        fails(1, "review", run, "import", sheet)  # an emptied cell does not withdraw a decision: hold does
        fails(2, "review", run, "sheets")  # and a regeneration would lose that edit
        fill(sheet, {pid(10): {"decision": "retire"}})
        # A move on its own (team cell and reviewer, no decision) is imported, and is no pending edit.
        fill(unassigned, {pid(4): {"team": "api", "reviewer": "api-lead"}})
        ok("review", run, "import", unassigned)
        ok("review", run, "sheets")
        assert pid(4) in [c["polarion_id"] for _, _, c, _ in read_csv(run_file(run, "review", "api.csv"),
                                                                       "utf-8-sig")[2]]
        ok("review", run, "calibrate")
        cal = load_json(run_file(run, "review", "calibration.json"))
        assert cal["per_verdict"]["migrate"]["agreed"] == 1 and cal["overall_agreement"] == 0.5, cal
        assert [d["polarion_id"] for d in cal["disagreements"]] == [pid(5)]  # the team chose migrate

        # W4: scenario list, labelled and prioritised by the profile.
        outputs = os.path.join(tmp, "outputs")
        T = jkey(80001)
        ok("scenarios", run, "--team", "web", "--outputs", outputs)
        with open(os.path.join(outputs, T, "input", T + "_scenarios.yaml"), encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        got = {s["polarion_id"]: s for s in doc["scenarios"]}
        assert sorted(got) == sorted([pid(1), pid(5), pid(6)])
        assert all(s[k] == v for s in got.values() for k, v in P["scenarios"]["label"].items())
        assert got[pid(1)]["priority"] == "P0" and got[pid(5)]["priority"] == "P1"
        assert got[pid(6)]["jira_url"].endswith("/" + jkey(50001)) and got[pid(1)]["source_pse"] == "complete"
        assert got[pid(5)]["source_pse"] == "missing" and "steps" not in got[pid(5)]
        assert got[pid(6)]["review_note"] == "Use a server with two ports"
        assert got[pid(6)]["source_missing"] == ["preconditions", "steps", "expected"]
        assert got[pid(1)]["step_results"][0] == {"step": "Start a server", "expected": "Server is up"}
        ok("scenarios", run, "--team", "api", "--outputs", outputs)  # zero cases is a valid result

        # W4: placement. Cases 1 and 5 sit with sibling 3; case 6 has neither.
        ok("place", run, "--team", "web")
        plan = {p["polarion_id"]: p for p in load_json(run_file(run, "placement", "web.json"))["cases"]}
        assert plan[pid(1)]["layer"] == "sibling" and plan[pid(1)]["folder"] == "%s/web/upload" % R
        assert plan[pid(6)]["layer"] == "unplaced" and "%s/web/bridge" % R in plan[pid(6)]["candidates"]
        cited = ["%s/web/bridge/test_bridge.py::test_other" % R]
        save_json(run_file(run, "placement", "web.model.json"), {"cases": [
            {"polarion_id": pid(6), "folder": "%s/web/nowhere" % R, "confidence": 0.9, "rationale": "x",
             "cited_tests": cited}]})
        ok("place", run, "--team", "web")  # a folder outside the candidates is refused
        assert load_json(run_file(run, "placement", "web.json"))["counts"]["unplaced"] == 1
        save_json(run_file(run, "placement", "web.model.json"), {"cases": [
            {"polarion_id": pid(6), "folder": "%s/web/bridge" % R, "confidence": 0.8, "rationale": "bridge tests",
             "cited_tests": cited}]})
        ok("place", run, "--team", "web")
        plan = {p["polarion_id"]: p for p in load_json(run_file(run, "placement", "web.json"))["cases"]}
        assert plan[pid(6)]["layer"] == "model" and plan[pid(6)]["folder"] == "%s/web/bridge" % R

        # W4: std-builder's output for the batch (what /std-builder <tracking key> writes).
        std_dir = os.path.join(outputs, T, "std")

        def tid(i):
            return "TS-%s-%03d" % (T, i)

        write(os.path.join(std_dir, T + "_test_description.yaml"), yaml.safe_dump(
            {"document_metadata": {"jira_id": T}, "scenarios": [
                {"test_id": tid(i), "polarion_id": p} for i, p in enumerate([pid(1), pid(5), pid(6)], 1)]}))

        def stub(i, p, url, fn, note="", tail=""):
            return ('    @pytest.mark.qf_test_id("%s")\n    def %s(self):%s\n        """\n'
                    '        Test that it works. [%s]\n\n        Jira: %s\n%s\n        Markers:\n'
                    '            - polarion("%s")\n\n        Preconditions:\n            - A server\n\n'
                    '        Steps:\n            1. Act\n\n        Expected:\n            - It works\n        """\n'
                    % (tid(i), fn, tail, tid(i), url, note, p))

        stubs = ('"""\nPolarion migration: web\n\nJira: %s\n"""\n' % jurl(80001)
                 + 'import pytest\n\n\nclass TestMigrated:\n    """\n    Migrated cases.\n    """\n\n'
                 '    __test__ = False\n\n'
                 + stub(1, pid(1), jurl(45678), "test_plug_device_cold") + "\n"
                 + stub(2, pid(5), jurl(45678), "test_bridge_stub") + "\n"
                 + stub(3, pid(6), jurl(50001), "test_feature_a",
                        "        Source: Polarion %s lists no preconditions, steps or expected result; all are\n"
                        "        proposed. Steps corrected in team review.\n" % pid(6),
                        "  " + suffix if suffix else ""))  # stub-generator may write the suffix itself
        stub_file = os.path.join(std_dir, "python-tests", "test_polarion_web_stubs.py")
        write(stub_file, stubs)
        fails(1, "package", run, "--team", "web", "--outputs", outputs)  # case 5 already in the repo
        assert pid(5) in " ".join(load_json(run_file(run, "package", "web", "manifest.json"))["errors"])
        # The team takes the triage's advice after all: case 5 links the stub that has its ID.
        fill(sheet, {pid(5): dict(sign, decision="link-existing", existing_test=stub_test, attach_id="no")})
        ok("review", run, "import", sheet)
        ok("review", run, "calibrate")
        assert load_json(run_file(run, "review", "calibration.json"))["overall_agreement"] == 1.0
        write(stub_file, stubs.replace(stub(2, pid(5), jurl(45678), "test_bridge_stub") + "\n", ""))
        bridge, upload = "%s/web/bridge/test_polarion_web.py" % R, "%s/web/upload/test_polarion_web.py" % R

        def package(how):
            """Package with the frozen profile's carrier `how`; (manifest, the bridge module)."""
            ok("package", run, "--team", "web", "--outputs", outputs)
            pm = load_json(run_file(run, "package", "web", "manifest.json"))
            assert pm["valid"] and pm["carrier"] == how and pm["mark"] == M
            assert sorted(f["path"] for f in pm["files"]) == sorted([bridge, upload])
            with open(run_file(run, "package", "web", bridge), encoding="utf-8") as f:
                module = f.read()
            with open(run_file(run, "package", "web", upload), encoding="utf-8") as f:
                other = f.read()
            assert "qf_test_id" not in module and '"%s"' % pid(1) not in module and "[TS-" not in module
            assert "    test_feature_a.__test__ = False" in module and "\n    __test__ = False\n" not in module, module
            # The profile's marks sit right above each def; its Jira suffix ends every Jira line, once.
            marks = "".join("    @pytest.mark.%s\n" % m for m in P["stubs"]["marks"])
            jira = [x for x in module.splitlines() if x.strip().startswith("Jira:")]
            assert jira and all(x.endswith(P["stubs"]["jira_suffix"]) for x in jira), jira
            assert all(x.count("#") == bool(P["stubs"]["jira_suffix"]) for x in jira), jira
            if how == "markers":
                assert '- %s("%s")' % (M, pid(6)) in module
                assert ("import pytest" in module) == bool(marks) and marks + "    def test_feature_a" in module
                if suffix:  # kept where stub-generator wrote it, added where it did not: once each
                    assert "def test_feature_a(self):  %s" % suffix in module and module.count(suffix) == 1
                    assert "def test_plug_device_cold(self):  %s" % suffix in other
            elif how == "line":  # the docstring opens with the Jira line, then the id line
                assert re.search(r'def test_feature_a\(self\):.*\n        """\n        Jira: %s.*\n        Polarion: %s\n\n'
                                 r'        Test that it works\.\n' % (re.escape(jurl(50001)), pid(6)), module), module
                assert "Markers:" not in module and "Source:" not in module and "@pytest.mark.%s(" % M not in module
            else:
                assert '    @pytest.mark.%s("%s")\n%s    def test_feature_a(self):\n' % (M, pid(6), marks) in module, module
                assert "Markers:" not in module and "import pytest" in module and not (suffix and suffix in module)
            return pm, module

        pm, module = package(carrier)
        assert pm["stripped_markers"] == ["qf_test_id"]
        # The other carrier, frozen into the run, then the profile's own again.
        refreeze(run, {"ids.stub_carrier": "decorator" if carrier == "markers" else "markers"})
        _, other = package("decorator" if carrier == "markers" else "markers")
        # The line carrier, with Priority and Source left out: the Source note goes to the PR body.
        refreeze(run, {"ids.stub_carrier": "line", "ids.line": "Polarion: {id}", "stubs.drop": ["Priority", "Source"]})
        lpm, _ = package("line")
        note = lpm["source_notes"]
        assert note[pid(6)].startswith("Polarion %s lists no preconditions" % pid(6)) and pid(1) not in note, note
        body = pr_body(load_ledger(run), "web", lpm, "0" * 40, [], load_profile(run))
        assert "### Where the stubs differ from Polarion" in body and "`Polarion: ID`" in body, body
        assert "**%s**: Polarion %s lists no" % (pid(6), pid(6)) in body, body
        # A case with two checks on two tests packages; a test on two cases placed apart does not.
        with open(stub_file) as f:
            base_stubs = f.read()
        write(stub_file, base_stubs + "\n" + stub(9, pid(6), jurl(50001), "test_feature_a_second"))
        spm, _ = package("line")
        nodes = [t["node"] for f in spm["files"] for t in f["tests"] if pid(6) in t["polarion_ids"]]
        row6 = next(r for r in load_ledger(run)["rows"] if r["polarion_id"] == pid(6) and r.get("package"))
        assert len(nodes) == 2 and row6["package"]["nodes"] == nodes and row6["package"]["paths"] == [bridge], row6
        assert "| %s |" % pid(6) in pr_body(load_ledger(run), "web", spm, "0" * 40, [], load_profile(run))
        entry = '            - polarion("%s")\n' % pid(1)
        write(stub_file, base_stubs.replace(entry, entry + '            - polarion("%s")\n' % pid(6), 1))
        fails(1, "package", run, "--team", "web", "--outputs", outputs)
        assert "different folders" in " ".join(load_json(run_file(run, "package", "web", "manifest.json"))["errors"])
        write(stub_file, base_stubs)
        ok("profile", run, prof_file)
        # A live marker on a stub that keeps its ID in the docstring is refused where the repo syncs it.
        rows_by = {pid(6): next(r for r in load_ledger(run)["rows"]
                                if r["polarion_id"] == pid(6) and r["state"] == "held")}
        live = (module if carrier == "markers" else other).replace(
            "    def test_feature_a", '    @pytest.mark.%s("%s")\n    def test_feature_a' % (M, pid(6)))
        errs = check_module(live, {pid(6)}, rows_by, {M}, True, dict(P["ids"], stub_carrier="markers"))
        assert any("mark the case automated" in e for e in errs) == bool(P["ids"]["sync"]), errs
        if P["stubs"]["marks"]:  # a stub without the profile's mark or Jira suffix is refused
            bare = module.replace("    @pytest.mark.%s\n" % P["stubs"]["marks"][0], "").replace(
                "  " + P["stubs"]["jira_suffix"], "")
            errs = check_module(bare, {pid(6)}, rows_by, {M} | set(P["stubs"]["marks"]), True, P["ids"], P["stubs"])
            assert any("stubs.marks" in e for e in errs) and any("stubs.jira_suffix" in e for e in errs), errs
        # stub-generator no longer emits qf_test_id: nothing is removed, or reported as removed.
        with open(stub_file) as f:
            write(stub_file, re.sub(r'    @pytest\.mark\.qf_test_id\("[^"]*"\)\n', "", f.read()))
        pm, _ = package(carrier)
        assert pm["stripped_markers"] == []

        # W5: stage into a fresh clone, with the profile's checks; then record the merged PR.
        co = os.path.join(tmp, "checkout")
        sh(tmp, "git", "clone", "-q", repo, co)
        behind = os.path.join(tmp, "checkout-local")
        sh(tmp, "git", "clone", "-q", repo, behind)
        sh(behind, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty",
           "-m", "local")
        fails(2, "stage", run, "--team", "web", "--checkout", behind)  # not at origin/<default branch>
        led = load_ledger(run)
        row6 = next(r for r in led["rows"] if r["polarion_id"] == pid(6) and r.get("decision"))
        row6["decision"]["pse_note"] = "changed after package"
        save_ledger(run, led)
        fails(2, "stage", run, "--team", "web", "--checkout", co)  # the package predates that decision
        row6["decision"]["pse_note"] = "Use a server with two ports"
        save_ledger(run, led)
        ok("stage", run, "--team", "web", "--checkout", co, "--checks")
        branch = P["pr"]["branch"].replace("{team}", "web").replace("{batch}", T.lower())
        assert git(co, "rev-parse", "--abbrev-ref", "HEAD") == branch
        staged = sorted((git(co, "diff", "--cached", "--name-only") or "").splitlines())
        assert staged == sorted(f["path"] for f in pm["files"])
        with open(run_file(run, "pr", "web", "PR_BODY.md"), encoding="utf-8") as f:
            body = f.read()
        assert T in body and pid(6) in body and "link-existing: 1" in body and "retire: 1" in body
        assert all(note in body for note in P["pr"]["notes"]) and "`: passed" in body
        sh(co, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "stubs")
        url = P["repo"]["pr_url"].replace("{slug}", P["repo"]["slug"]).replace("{n}", "1")
        fails(2, "record-pr", run, "--team", "web", "--url", url.replace(P["repo"]["slug"], "example/elsewhere"),
              "--state", "merged")  # another repo's PR
        ok("record-pr", run, "--team", "web", "--url", url, "--state", "merged",
           "--commit", git(co, "rev-parse", "HEAD"), "--checkout", co)
        loc = next(r for r in load_ledger(run)["rows"] if r["polarion_id"] == pid(1))["stub_location"]
        path, _, line = loc[0].partition(":")
        with open(os.path.join(co, path), encoding="utf-8") as f:
            assert '%s("%s")' % (M, pid(1)) in f.read().splitlines()[int(line) - 1], loc

        # W6: the proposal in the profile's values, then a fresh export that applied it.
        ok("reconcile", run, "--tests-repo", co)
        _, _, recs = read_csv(run_file(run, "reconcile", "web.csv"), "utf-8")
        prop = {c["polarion_id"]: c for _, _, c, _ in recs}
        retired = P["end_state"]["retired"]
        assert (prop[pid(10)]["proposed_status"], prop[pid(10)]["proposed_automation"]) == (
            retired.get("status", ""), retired.get("automation", "")) and prop[pid(10)]["ready_to_apply"] == "yes"
        assert prop[pid(1)]["ready_to_apply"] == "no" and "end-state gap" in prop[pid(1)]["reason"], prop[pid(1)]
        assert "not implemented yet" in prop[pid(5)]["reason"], prop[pid(5)]  # the stub has its ID
        _, _, recs = read_csv(run_file(run, "reconcile", "audit_automated_without_code.csv"), "utf-8")
        assert [c["polarion_id"] for _, _, c, _ in recs] == [pid(15)]
        fresh = os.path.join(tmp, "fresh.csv")
        write_export(fresh, {10: "retired"})
        ok("verify", run, fresh)
        write_export(fresh)  # the retirement was not applied
        fails(1, "verify", run, fresh)
        # A retirement that an implemented test contradicts is not ready; automated needs the ID
        # on main, and is the profile's end_state.automated, every field of it.
        retire = {"decision": "retire", "retire_reason": "x", "polarion_owner": "o"}
        assert not propose({"polarion_id": pid(3), "decision": retire}, inv, True, P)["ready"]
        p = propose({"polarion_id": pid(3), "decision": {"decision": "link-existing", "existing_test": "x"}}, inv,
                    True, P)
        auto = P["end_state"]["automated"]
        assert (p["proposed_status"], p["proposed_automation"], p["ready"]) == (
            auto.get("status", ""), auto.get("automation", ""), True)
        merged = {"polarion_id": pid(6), "decision": {"decision": "migrate"}, "package": {"carrier": "decorator"},
                  "pr": {"state": "merged"}, "source": {"status": "Draft", "automation": "Pending"}}
        p = propose(merged, {}, True, P)
        assert not p["proposed_automation"] and "no stub" in p["reason"], p
        # A merged stub's live decorator counts as automated only where the repo syncs it; under the
        # markers carrier, a synced stub is set back to the export's own values.
        live = {pid(6): [{"id": pid(6), "path": "x.py", "line": 1, "kind": "decorator", "implemented": False}]}
        assert bool(propose(merged, live, True, P)["proposed_automation"]) == bool(P["ids"]["sync"])
        p = propose(dict(merged, package={"carrier": "markers"}), live, True, P)
        assert (p["proposed_status"], p["proposed_automation"]) == (
            ("Draft", "Pending") if P["ids"]["sync"] else ("", "")), p

    for name, prof in fx.items():
        flow(os.path.join(tmp, name), name, prof)
    print("self-test: OK")


if __name__ == "__main__":
    sys.exit(main())
