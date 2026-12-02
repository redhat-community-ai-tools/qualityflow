#!/usr/bin/env python3
"""A ticket's documents and runs are its owner's (#225, deploy/README.md "Whose
ticket it is"): another signed-in person is refused with a message naming the
owner, until the owner shares the ticket with them. Reviewing stays open.

The owned routes are enumerated from ui.app.routes, so a new route that changes
a ticket has to be either owned or listed in OPEN here.

Same conventions as tests/test_authz_matrix.py: env set before `import ui`,
TestClient not entered (no lifespan threads).
"""
import base64
import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QF_DEV", "1")
os.environ.setdefault("QF_OUTPUTS_DIR", str(ROOT / "outputs"))
os.environ.setdefault("QF_CONFIG_DIR", str(ROOT / "config"))
sys.path.insert(0, str(ROOT))
import ui  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(ui.app)
TICKET = "PROJ-7"


def person(name, email=True):
    """Signed in through the cluster login, on the dashboard's own pages."""
    h = {"Authorization": "Basic " + base64.b64encode(f"{name}:proxy-secret".encode()).decode(),
         "Sec-Fetch-Site": "same-origin"}
    return {**h, "X-Forwarded-Email": f"{name}@example.com"} if email else h


ADA, GRACE = person("ada"), person("grace")
TEAM_KEY = {"X-API-Key": "team-secret"}

# Changes to a ticket that stay open to everyone signed in, and why.
OPEN = {
    "/api/pipelines/{jira_id}/notes/{phase}": "a reviewer's note",
    "/api/pipelines/{jira_id}/approve/{phase}": "a reviewer's decision (un-approve is the owner's, tested below)",
    "/api/pipelines/{jira_id}/refresh-pr": "re-reads the PR's state from GitHub, changes nothing of the owner's",
    "/api/pipelines/{jira_id}/take-over": "the deliberate way round: recorded, and the previous owner keeps access",
}


def _ticket_routes():
    out = []
    for route in ui.app.routes:
        for method in sorted((getattr(route, "methods", set()) or set()) & {"POST", "PUT", "PATCH", "DELETE"}):
            if "{jira_id}" in route.path:
                url = route.path.replace("{jira_id}", TICKET).replace("{phase}", "stp").replace("{from_phase}", "std")
                assert "{" not in url, f"no filler for {route.path}"
                out.append((method, route.path, url))
    return out


ROUTES = _ticket_routes()
OWNED = [r for r in ROUTES if r[1] not in OPEN]


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    out = tmp_path / "outputs"
    out.mkdir()
    (tmp_path / "config" / "projects").mkdir(parents=True)
    for name, value in (("OUTPUTS", out), ("CONFIG", tmp_path / "config"),
                        ("_API_KEY", "team-secret"), ("_PROXY_SECRET", "proxy-secret"),
                        ("_OIDC_ENABLED", False), ("_API_KEYS_FILE", ""), ("_AUTH_JIRA", False),
                        ("_AUTH_GITHUB_ORG", ""), ("_OWNER_ONLY", True), ("_ADMINS", set()),
                        ("_rate_limits", {}), ("_RATE_LIMIT_MAX", 100000), ("_running_tasks", {}),
                        ("_jira_ids_cache", (0.0, [])), ("_metrics_cache", {}), ("_routing_cache", (0.0, {})),
                        ("_slack_pipeline_event", lambda *a, **k: None),
                        ("_get_approval_gates", lambda _pid: ["stp", "std"]),
                        ("_infer_project", lambda _jid: "example")):
        monkeypatch.setattr(ui, name, value)
    return out


def seed(out, **state):
    """A ticket with a state file; `state` is what the test is about."""
    path = out / TICKET / "state" / "pipeline_state.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"jira_id": TICKET, "project": "example", "phases": {}, **state}))
    return path


def refused(resp):
    return resp.status_code == 403 and "Ada's work" in resp.json()["detail"]


def reset(headers):
    """One owned change, cheap to call: reset from the std phase."""
    return client.post(f"/api/pipelines/{TICKET}/reset/std", headers=headers)


@pytest.mark.parametrize("method,path,url", OWNED, ids=[f"{m} {p}" for m, p, _ in OWNED])
def test_another_person_cannot_change_an_owned_ticket(env, method, path, url):
    seed(env, owner="ada@example.com", owner_name="Ada")
    resp = client.request(method, url, json={}, headers=GRACE)
    assert refused(resp), f"{method} {path} let someone else change Ada's ticket: {resp.status_code} {resp.text[:200]}"
    assert "share it with you, or take it over" in resp.json()["detail"]  # says what to do about it


@pytest.mark.parametrize("path", sorted(OPEN))
def test_reviewing_and_taking_over_stay_open(env, path):
    assert any(p == path for _, p, _ in ROUTES), f"{path} is no longer a route: drop it from OPEN"
    seed(env, owner="ada@example.com", owner_name="Ada")
    url = path.replace("{jira_id}", TICKET).replace("{phase}", "stp")
    resp = client.post(url, json={"text": "Looks thin on upgrade.", "action": "approve"}, headers=GRACE)
    assert not refused(resp) and resp.status_code != 403, resp.text[:200]


def test_unapprove_is_the_owners(env):
    seed(env, owner="ada@example.com", owner_name="Ada")
    assert refused(client.post(f"/api/pipelines/{TICKET}/approve/stp", json={"action": "unapprove"}, headers=GRACE))


def test_the_owner_the_team_key_and_admins_pass(env, monkeypatch):
    seed(env, owner="ada@example.com", owner_name="Ada")
    assert reset(ADA).status_code == 200
    assert reset(TEAM_KEY).status_code == 200  # CI and peer dashboards
    assert refused(reset(GRACE))
    monkeypatch.setattr(ui, "_ADMINS", {"grace@example.com"})
    assert reset(GRACE).status_code == 200


def test_sharing_lets_someone_in_and_unsharing_shuts_them_out(env):
    path = seed(env, owner="ada@example.com", owner_name="Ada")
    share = f"/api/pipelines/{TICKET}/share"
    assert refused(client.post(share, json={"shared_with": ["grace@example.com"]}, headers=GRACE))  # not by yourself
    r = client.post(share, json={"shared_with": ["Grace@Example.com", "ada@example.com"]}, headers=ADA)
    assert r.status_code == 200 and r.json() == {"owner": "ada@example.com", "shared_with": ["grace@example.com"]}
    assert reset(GRACE).status_code == 200
    assert client.get(f"/api/pipelines/{TICKET}").json()["shared_with"] == ["grace@example.com"]
    assert client.post(share, json={"shared_with": []}, headers=ADA).status_code == 200
    assert refused(reset(GRACE))
    assert client.post(share, json={"shared_with": "grace@example.com"}, headers=ADA).status_code == 400
    assert client.post(share, json={"shared_with": ["two words"]}, headers=ADA).status_code == 400
    assert yaml.safe_load(path.read_text())["shared_with"] == []


def test_the_owner_can_hand_the_ticket_over(env):
    seed(env, owner="ada@example.com", owner_name="Ada")
    r = client.post(f"/api/pipelines/{TICKET}/share", json={"shared_with": [], "owner": "grace@example.com"}, headers=ADA)
    assert r.json()["owner"] == "grace@example.com"
    assert reset(GRACE).status_code == 200 and reset(ADA).status_code == 403


def test_taking_over_is_deliberate_and_keeps_the_previous_owner_in(env, monkeypatch):
    path = seed(env, owner="ada@example.com", owner_name="Ada", shared_with=["linus@example.com"])
    take = f"/api/pipelines/{TICKET}/take-over"
    assert client.post(take, headers=TEAM_KEY).status_code == 400  # the shared key names no one
    r = client.post(take, headers=GRACE)
    assert r.status_code == 200 and r.json() == {"owner": "grace@example.com",
                                                 "shared_with": ["ada@example.com", "linus@example.com"]}
    assert reset(GRACE).status_code == 200 and reset(ADA).status_code == 200
    assert yaml.safe_load(path.read_text())["owner_name"] == "grace"
    # With admins named, only they can take a ticket over, and the refusal stops offering it.
    monkeypatch.setattr(ui, "_ADMINS", {"ada@example.com"})
    linus = person("alan")
    r = client.post(take, headers=linus)
    assert r.status_code == 403 and "admins" in r.json()["detail"]
    assert "take it over" not in reset(linus).json()["detail"]
    assert client.post(take, headers=ADA).json()["owner"] == "ada@example.com"


def test_the_owner_is_the_name_they_sign_in_with_not_the_one_runs_are_recorded_under(env, monkeypatch):
    """Runs are recorded under the Jira account from Settings first; the owner
    check sees the sign-in. Owning the ticket under the Jira name would lock
    its owner out of it."""
    monkeypatch.setattr(ui, "_jira_identity", lambda user, token, url: (
        ({"account_id": "acc-1", "email": "", "display_name": "Ada L"}, None) if user and token else (None, None)))
    body = {"jira_id": TICKET, "jira_username": "ada", "jira_token": "tok"}
    assert client.post("/api/pipelines/init", json=body, headers=ADA).status_code == 200
    assert client.get(f"/api/pipelines/{TICKET}").json()["owner"] == "ada@example.com"
    assert reset(ADA).status_code == 200


def test_whoever_starts_a_ticket_owns_it(env):
    r = client.post("/api/pipelines/init", json={"jira_id": TICKET}, headers=ADA)
    assert r.status_code == 200 and r.json()["status"] == "created"
    page = client.get(f"/api/pipelines/{TICKET}").json()
    assert page["owner"] == "ada@example.com" and page["owner_only"] is True
    r = reset(GRACE)
    assert r.status_code == 403 and "This is ada's work" in r.json()["detail"]  # the name they signed in with


def test_a_ticket_made_with_the_team_key_is_open_until_someone_named_runs_it(env):
    assert client.post("/api/pipelines/init", json={"jira_id": TICKET}, headers=TEAM_KEY).status_code == 200
    assert client.get(f"/api/pipelines/{TICKET}").json()["owner"] == ""
    assert reset(GRACE).status_code == 200 and reset(ADA).status_code == 200


def test_without_a_recorded_owner_it_is_whoever_ran_a_phase_first(env):
    seed(env, phases={
        "stp": {"status": "completed", "actor": "grace@example.com", "started_ts": "2026-03-02T10:00:00+00:00",
                "history": [{"status": "failed", "actor": "api-key", "finished_ts": "2026-03-01T08:00:00+00:00"},
                            {"status": "failed", "actor": "ada@example.com", "actor_name": "Ada",
                             "finished_ts": "2026-03-01T09:00:00+00:00"}]},
        "std": {"status": "completed", "actor": "grace@example.com"}})  # no time recorded: never first
    assert client.get(f"/api/pipelines/{TICKET}").json()["owner"] == "ada@example.com"
    assert refused(reset(GRACE)) and reset(ADA).status_code == 200


def test_a_short_cluster_username_is_the_same_person_as_their_email(env):
    seed(env, owner="ada@example.com", owner_name="Ada")
    assert reset(person("ada", email=False)).status_code == 200   # a cluster whose usernames have no "@"
    assert refused(reset(person("grace", email=False)))
    assert ui._same_person("ada", "Ada@Example.com") and not ui._same_person("ada@example.com", "ada@example.org")
    assert not ui._same_person("", "ada") and not ui._same_person("ada", "adam@example.com")


def test_it_can_be_switched_off(env, monkeypatch):
    seed(env, owner="ada@example.com", owner_name="Ada")
    monkeypatch.setattr(ui, "_OWNER_ONLY", False)
    assert reset(GRACE).status_code == 200
    assert client.get(f"/api/pipelines/{TICKET}").json()["owner_only"] is False


def test_a_dashboard_where_everyone_uses_the_team_key_has_no_owners(env, monkeypatch):
    monkeypatch.setattr(ui, "_PROXY_SECRET", "")
    seed(env, owner="ada@example.com", owner_name="Ada")
    assert reset(TEAM_KEY).status_code == 200
