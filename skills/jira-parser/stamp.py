#!/usr/bin/env python3
"""Put Jira's own text into a jira_data.yaml snapshot.

The collector writes {JIRA_ID}_jira_data.yaml itself, and a model may shorten
it: descriptions cut to one line, comments dropped, and with them the names a
plan needs (endpoints, metric names). This re-reads each issue in the snapshot
from Jira's REST API and overwrites summary, description and comments with
what Jira returns, word for word. Every other field stays as written.

It also adds what sits under the ticket: an epic's stories, and for a feature
its epics and their stories. Jira keeps those under `parent`, not as issue
links or sub-tasks, so the ticket itself does not list them, and the PR links
usually sit on them. They go into `subtasks`, their PR links into `pr_urls`:
CHILD_PR_CAP of them at most, the primary repo's first. PR links in the tests
or design-docs repo are tests and plans, not product changes; those, and the
ones over the cap, are listed under `pr_urls_not_read`.

    python3 skills/jira-parser/stamp.py outputs/PROJ-123/stp/PROJ-123_jira_data.yaml

Credentials: JIRA_URL plus JIRA_USERNAME + JIRA_API_TOKEN (basic auth), or
JIRA_API_TOKEN alone (a bearer personal access token). Read-only.
"""
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
KEY = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
CHILD_PR_CAP = 15  # child-issue PR links handed on to be read, as many as the collector's linked issues


def _get(path):
    base = os.environ["JIRA_URL"].rstrip("/")
    token, user = os.environ["JIRA_API_TOKEN"], os.environ.get("JIRA_USERNAME")
    auth = ("Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()) if user else "Bearer " + token
    req = urllib.request.Request(base + path, headers={"Authorization": auth, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch(key):
    return _get(f"/rest/api/2/issue/{key}?fields=summary,description,comment")["fields"]


def search(jql, pages=3):
    """The issues a query finds, 100 a page. Every field is asked for, because the
    PR field's id differs per Jira and the PR links are found by their URL."""
    # ponytail: 300 issues a query; raise `pages` if a ticket has more under it
    issues, token = [], None
    for _ in range(pages):
        q = {"jql": jql, "fields": "*all", "maxResults": 100, **({"nextPageToken": token} if token else {})}
        try:  # Jira Cloud retired /search for /search/jql; Server/DC only has /search
            page = _get("/rest/api/2/search/jql?" + urllib.parse.urlencode(q))
        except urllib.error.HTTPError as e:
            if e.code not in (404, 410):
                raise
            page = _get("/rest/api/2/search?" + urllib.parse.urlencode({**q, "startAt": len(issues)}))
        issues += page.get("issues") or []
        token = page.get("nextPageToken")
        if not page.get("issues") or (not token and len(issues) >= page.get("total", 0)):
            return issues
    print(f"{jql}: more than {len(issues)} issues, the rest were not read", file=sys.stderr)
    return issues


def children(key):
    """What sits under a ticket: its child issues, and the children of those that are
    epics (a feature's epics, then their stories). A story's sub-tasks are not searched."""
    if not KEY.fullmatch(key or ""):  # the key goes into a query
        return []
    found = search(f"parent = {key} ORDER BY key")
    kinds = {i["key"]: i["fields"].get("issuetype") or {} for i in found}
    epics = [k for k, kind in kinds.items() if kind.get("hierarchyLevel", 0) > 0 or kind.get("name") == "Epic"]
    if epics:
        found += search("parent in (%s) ORDER BY key" % ", ".join(epics))
    return [{"key": i["key"], "summary": f.get("summary"), "status": (f.get("status") or {}).get("name"),
             "issue_type": (f.get("issuetype") or {}).get("name"), "parent": (f.get("parent") or {}).get("key"),
             "pr_urls": sorted(set(PR_URL.findall(json.dumps(f))))}
            for i in found for f in [i["fields"]]]


def repo_roles(snapshot, key):
    """{"org/repo": "primary" | "tests" | "design_docs"} from the project's repositories.yaml, or the
    ticket's resolved copy when it has one. {} when the project is not configured (auto-discovery)."""
    try:
        resolved = Path(snapshot).resolve().parent.parent / "repositories.resolved.yaml"
        if resolved.exists():
            repos = yaml.safe_load(resolved.read_text())
        else:  # config/ sits at the project root, where the pipeline runs
            routing = yaml.safe_load(Path("config/routing.yaml").read_text())
            project = next((r["project"] for r in routing.get("routes") or []
                            if key.split("-")[0] in (r.get("jira_prefixes") or [])), routing.get("default_project"))
            repos = yaml.safe_load(Path("config/projects", project, "repositories.yaml").read_text())
        # primary last: a suite that lives in the product's own repo is the product's repo, unless
        # the project says its primary repo holds only the test suite (primary_repo.tests_only)
        own = "tests" if (repos.get("primary_repo") or {}).get("tests_only") else "primary"
        return {(r.get("full_name") or f"{r.get('org')}/{r.get('name')}").lower(): role
                for name, role in (("tier2_repo", "tests"), ("design_docs_repo", "design_docs"), ("primary_repo", own))
                for r in [repos.get(name)] if isinstance(r, dict)}
    except Exception:  # no config to read: no roles, the cap still applies
        return {}


def pick_child_prs(under, seen, roles):
    """Which of the child issues' PR links go on to be read -> ([(url, key)], not_read). A PR in the
    tests or design-docs repo is a test or a plan, not a product change, so it is only listed."""
    # ponytail: over the cap, the lowest issue keys win; rank by merge date if that drops the wrong ones
    new = []
    for c in under:
        for url in c["pr_urls"]:
            if url not in seen:
                seen.add(url)
                new.append((url, c["key"], roles.get("/".join(url.split("/")[3:5]).lower())))
    product = sorted((n for n in new if n[2] not in ("tests", "design_docs")), key=lambda n: n[2] != "primary")
    not_read = [{"url": u, "source_issue": k, "reason": role + "_repo"} for u, k, role in new if role in ("tests", "design_docs")]
    not_read += [{"url": u, "source_issue": k, "reason": "over_cap"} for u, k, _ in product[CHILD_PR_CAP:]]
    return [(u, k) for u, k, _ in product[:CHILD_PR_CAP]], not_read


def stamp(issue, fields, comments=True):
    issue["summary"] = fields.get("summary") or issue.get("summary")
    issue["description"] = fields.get("description") or ""
    if comments:
        issue["comments"] = [{"author": (c.get("author") or {}).get("displayName"),
                              "created": c.get("created"), "body": c.get("body") or "",
                              "pr_urls_found": sorted(set(PR_URL.findall(c.get("body") or "")))}
                             for c in (fields.get("comment") or {}).get("comments", [])]


def main(path):
    data = yaml.safe_load(open(path)) or {}
    main_issue = data.get("main_issue") or {}
    entries = [i for k in ("linked_issues", "subtasks") for i in data.get(k) or [] if isinstance(i, dict)]
    # a run can stamp twice: a child issue added the first time carries `parent`, and is not read again one by one
    issues = [(main_issue, True)] + [(i, False) for i in entries if not i.get("parent")]
    done = 0
    for issue, with_comments in issues:
        if not issue.get("key"):
            continue
        try:
            stamp(issue, fetch(issue["key"]), with_comments)
            done += 1
        except Exception as exc:  # a linked issue we may not read: keep what was written
            print(f"{issue['key']}: not stamped ({exc})", file=sys.stderr)
    try:
        under = children(main_issue.get("key"))
    except Exception as exc:  # no search rights, or no Jira: the snapshot keeps what was collected
        under = []
        print(f"{main_issue.get('key')}: child issues not read ({exc})", file=sys.stderr)
    if under:
        listed = {i.get("key") for i in entries}
        data["subtasks"] = list(data.get("subtasks") or []) + [c for c in under if c["key"] not in listed]
        # The children's PR links are picked here, every time. Ones the collector already took from a
        # child, or an earlier run of this script added, go back in as candidates under the same limit.
        mine = {c["key"] for c in under}
        earlier = [p for p in (data.get("pr_urls") or []) + (data.get("pr_urls_not_read") or [])
                   if isinstance(p, dict) and p.get("source_issue") in mine and p.get("url")]
        for c in under:
            c["pr_urls"] = c["pr_urls"] + sorted({p["url"] for p in earlier if p["source_issue"] == c["key"]} - set(c["pr_urls"]))
        prs = data["pr_urls"] = [p for p in data.get("pr_urls") or [] if p not in earlier]
        seen = {p.get("url") if isinstance(p, dict) else p for p in prs}
        read, not_read = pick_child_prs(under, seen, repo_roles(path, main_issue["key"]))
        prs += [{"url": u, "source_issue": k, "source_type": "child_issue", "is_main_issue": False} for u, k in read]
        data.pop("pr_urls_not_read", None)
        if not_read:
            data["pr_urls_not_read"] = not_read
        print(f"added {len(under)} child issues: {len(read)} of their PR links to read, {len(not_read)} only listed")
    with open(path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True, width=1000)
    print(f"stamped {done} of {len(issues)} issues with Jira's own text: {path}")
    return 0 if main_issue.get("key") and done else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
