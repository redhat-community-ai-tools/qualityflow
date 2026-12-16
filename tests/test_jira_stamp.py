"""skills/jira-parser/stamp.py puts Jira's own text into a shortened snapshot."""
import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("stamp", ROOT / "skills/jira-parser/stamp.py")
stamp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stamp)

JIRA = {
    "PROJ-1": {"summary": "Serve omni models", "description": "AC5: expose vllm:kv_cache_usage_perc\n...",
               "comment": {"comments": [{"author": {"displayName": "Ann"}, "created": "2026-10-01",
                                         "body": "TTS uses /v1/audio/speech, see https://github.com/o/r/pull/7"}]}},
    "PROJ-2": {"summary": "Parent", "description": "full parent text", "comment": {"comments": []}},
}


def test_stamp_restores_text_and_keeps_other_fields(tmp_path, monkeypatch):
    def fetch(key):
        if key not in JIRA:
            raise PermissionError("403")
        return JIRA[key]
    monkeypatch.setattr(stamp, "fetch", fetch)
    snap = tmp_path / "PROJ-1_jira_data.yaml"
    snap.write_text(yaml.safe_dump({
        "main_issue": {"key": "PROJ-1", "summary": "omni", "description": "one line", "status": "New"},
        "linked_issues": [{"key": "PROJ-2", "description": "short", "link_type": "clones"},
                          {"key": "OTHER-9", "description": "kept"}]}))
    assert stamp.main(str(snap)) == 0
    d = yaml.safe_load(snap.read_text())
    m = d["main_issue"]
    assert m["description"].startswith("AC5: expose vllm:kv_cache_usage_perc") and m["status"] == "New"
    assert m["comments"] == [{"author": "Ann", "created": "2026-10-01", "body": JIRA["PROJ-1"]["comment"]["comments"][0]["body"],
                              "pr_urls_found": ["https://github.com/o/r/pull/7"]}]
    assert d["linked_issues"][0] == {"key": "PROJ-2", "description": "full parent text", "link_type": "clones",
                                     "summary": "Parent"}
    assert d["linked_issues"][1]["description"] == "kept"  # unreadable: left as written


def test_stamp_adds_what_sits_under_the_ticket_and_its_pr_links(tmp_path, monkeypatch):
    """An epic's stories and a feature's epics are neither issue links nor sub-tasks, so the
    ticket does not list them, and the PR links sit on them. Feature -> epics -> their stories."""
    import urllib.error
    import urllib.parse

    def issue(key, kind, level, parent, **fields):
        return {"key": key, "fields": {"summary": key + " summary", "status": {"name": "Closed"}, "parent": {"key": parent},
                                       "issuetype": {"name": kind, "hierarchyLevel": level}, **fields}}
    found = {
        "parent = FEAT-1 ORDER BY key": [issue("PROJ-10", "Epic", 1, "FEAT-1"), issue("PROJ-20", "Epic", 1, "FEAT-1")],
        "parent in (PROJ-10, PROJ-20) ORDER BY key": [
            issue("PROJ-11", "Story", 0, "PROJ-10", customfield_10875="https://github.com/o/r/pull/7"),
            issue("PROJ-12", "Task", 0, "PROJ-10", description="https://github.com/o/r/pull/7, then https://github.com/o/r/pull/8")],
    }
    asked = []

    def cloud(path):  # one issue a page, so the pages have to be followed
        url = urllib.parse.urlsplit(path)
        q = dict(urllib.parse.parse_qsl(url.query))
        assert url.path == "/rest/api/2/search/jql" and q["fields"] == "*all", path
        asked.append(q["jql"])
        at = int(q.get("nextPageToken", 0))
        more = {"nextPageToken": str(at + 1)} if at + 1 < len(found[q["jql"]]) else {}
        return {"issues": found[q["jql"]][at:at + 1], **more}
    monkeypatch.setattr(stamp, "_get", cloud)
    monkeypatch.setattr(stamp, "fetch", lambda key: {"summary": "Feature", "description": "text"})
    snap = tmp_path / "FEAT-1_jira_data.yaml"
    snap.write_text(yaml.safe_dump({
        "main_issue": {"key": "FEAT-1"}, "subtasks": [{"key": "PROJ-10", "status": "as collected"}],
        "pr_urls": [{"url": "https://github.com/o/r/pull/7", "source_issue": "FEAT-1", "is_main_issue": True}]}))
    assert stamp.main(str(snap)) == 0
    d = yaml.safe_load(snap.read_text())
    assert [s["key"] for s in d["subtasks"]] == ["PROJ-10", "PROJ-20", "PROJ-11", "PROJ-12"]  # PROJ-10 once
    assert d["subtasks"][0]["status"] == "as collected"
    assert d["subtasks"][2] == {"key": "PROJ-11", "summary": "PROJ-11 summary", "status": "Closed", "issue_type": "Story",
                                "parent": "PROJ-10", "pr_urls": ["https://github.com/o/r/pull/7"]}
    assert d["pr_urls"][1:] == [{"url": "https://github.com/o/r/pull/8", "source_issue": "PROJ-12",
                                 "source_type": "child_issue", "is_main_issue": False}]
    assert set(asked) == set(found)  # the stories' own children are not searched

    asked.clear()
    assert stamp.children("FEAT-1 OR key > 0") == [] and not asked  # not a key: never put in a query

    def server(path):  # Server/DC: no /search/jql, pages by startAt
        if "/search/jql" in path:
            raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query))
        return {"issues": found[q["jql"]][int(q["startAt"]):][:1], "total": len(found[q["jql"]])}
    monkeypatch.setattr(stamp, "_get", server)
    assert [c["key"] for c in stamp.children("FEAT-1")] == ["PROJ-10", "PROJ-20", "PROJ-11", "PROJ-12"]


def test_child_pr_links_are_capped_and_test_and_plan_prs_are_only_listed(tmp_path, monkeypatch):
    """An epic's children can carry dozens of PR links, half of them the team's own test PRs. Only
    product PRs go on to be read, the primary repo's first, CHILD_PR_CAP at most; the rest are listed."""
    (tmp_path / "config/projects/p").mkdir(parents=True)
    (tmp_path / "config/routing.yaml").write_text(yaml.safe_dump({"routes": [{"project": "p", "jira_prefixes": ["PROJ"]}]}))
    (tmp_path / "config/projects/p/repositories.yaml").write_text(yaml.safe_dump({
        "primary_repo": {"full_name": "Org/Product"}, "tier2_repo": {"org": "org", "name": "tests"},
        "design_docs_repo": {"full_name": "org/docs"}}))
    monkeypatch.chdir(tmp_path)
    gh = "https://github.com/"
    under = [{"key": "PROJ-2", "parent": "PROJ-1",
              "pr_urls": [gh + "org/tests/pull/1", gh + "other/lib/pull/1", gh + "org/docs/pull/1"]},
             {"key": "PROJ-3", "parent": "PROJ-1",
              "pr_urls": [gh + f"org/product/pull/{n}" for n in range(1, 17)] + [gh + "org/product/pull/99"]}]
    read_one_by_one = []
    monkeypatch.setattr(stamp, "children", lambda key: [dict(c) for c in under])
    monkeypatch.setattr(stamp, "fetch", lambda key: read_one_by_one.append(key) or {"summary": "Epic", "description": "text"})
    snap = tmp_path / "outputs/PROJ-1/stp/PROJ-1_jira_data.yaml"
    snap.parent.mkdir(parents=True)
    snap.write_text(yaml.safe_dump({"main_issue": {"key": "PROJ-1"}, "pr_urls": [gh + "org/product/pull/99"]}))
    assert stamp.main(str(snap)) == 0
    d = yaml.safe_load(snap.read_text())
    assert stamp.CHILD_PR_CAP == 15
    assert d["pr_urls"][1:] == [{"url": gh + f"org/product/pull/{n}", "source_issue": "PROJ-3", "source_type": "child_issue",
                                 "is_main_issue": False} for n in range(1, 16)]  # pull/99 was already there: once
    assert d["pr_urls_not_read"] == [
        {"url": gh + "org/tests/pull/1", "source_issue": "PROJ-2", "reason": "tests_repo"},
        {"url": gh + "org/docs/pull/1", "source_issue": "PROJ-2", "reason": "design_docs_repo"},
        {"url": gh + "org/product/pull/16", "source_issue": "PROJ-3", "reason": "over_cap"},
        {"url": gh + "other/lib/pull/1", "source_issue": "PROJ-2", "reason": "over_cap"}]  # the primary repo's came first

    first = snap.read_text()  # a run can stamp twice: the same file, and the added children are not read one by one
    assert stamp.main(str(snap)) == 0 and snap.read_text() == first and read_one_by_one == ["PROJ-1", "PROJ-1"]

    assert stamp.repo_roles(str(snap), "NONE-1") == {}  # no project for the ticket: no roles, the cap alone
    (snap.parent.parent / "repositories.resolved.yaml").write_text(yaml.safe_dump({"primary_repo": {"full_name": "other/lib"}}))
    assert stamp.repo_roles(str(snap), "PROJ-1") == {"other/lib": "primary"}  # the ticket's own repo list wins
    (snap.parent.parent / "repositories.resolved.yaml").write_text(yaml.safe_dump(
        {"primary_repo": {"full_name": "org/suite", "tests_only": True}}))
    assert stamp.repo_roles(str(snap), "PROJ-1") == {"org/suite": "tests"}  # a primary repo that is only the test suite


def test_the_limit_holds_for_links_already_collected_and_on_a_second_run(tmp_path, monkeypatch):
    """The collector model sometimes searches the children itself and lists their PR links before
    this script runs, and the script can be run again on its own output. The same links are read
    either way, and a child issue is never re-read one by one."""
    monkeypatch.chdir(tmp_path)  # no config here: no repo roles, the cap alone
    gh = "https://github.com/"
    monkeypatch.setattr(stamp, "children", lambda key: [
        {"key": f"PROJ-{n}", "summary": "s", "parent": "PROJ-1", "pr_urls": [gh + f"o/r/pull/{n}"]} for n in range(2, 22)])
    fetched = []
    monkeypatch.setattr(stamp, "fetch", lambda key: fetched.append(key) or {"summary": "Epic", "description": "text"})
    by_model = [{"url": gh + f"o/r/pull/{n}", "source_issue": f"PROJ-{n}", "source_type": "custom_field", "is_main_issue": False}
                for n in range(2, 22)]
    by_model.append({"url": gh + "o/r/pull/900", "source_issue": "PROJ-2", "source_type": "comment", "is_main_issue": False})
    snap = tmp_path / "PROJ-1_jira_data.yaml"
    snap.write_text(yaml.safe_dump({"main_issue": {"key": "PROJ-1"}, "pr_urls": [gh + "o/r/pull/1"] + by_model}))
    assert stamp.main(str(snap)) == 0
    first = yaml.safe_load(snap.read_text())
    urls = [p["url"] if isinstance(p, dict) else p for p in first["pr_urls"]]
    assert len(urls) == 1 + stamp.CHILD_PR_CAP, len(urls)  # the ticket's own link, then the limit
    assert gh + "o/r/pull/900" in urls                     # a link only the model found is still a candidate
    assert len(first["pr_urls_not_read"]) == 21 - stamp.CHILD_PR_CAP
    fetched.clear()
    assert stamp.main(str(snap)) == 0
    assert yaml.safe_load(snap.read_text()) == first
    assert fetched == ["PROJ-1"], fetched
