"""Per-user credentials into the `claude` CLI subprocess.

A shared dashboard has no Jira/GitHub identity of its own — each run must
carry the clicking user's own tokens (browser-stored in Settings, sent only
for that request) so mcp-atlassian/github read THEIR credentials via the
${VAR} placeholders in .mcp.json, not a server-wide one. See _env_for in
pipeline_runner.py and the run-route plumbing in test_mutating_routes.py.

Run: uv run --python 3.11 --with pytest --with-requirements requirements.txt \
python -m pytest tests/test_pipeline_runner_creds.py -q
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline_runner  # noqa: E402


def test_env_for_without_creds_is_the_ambient_environment(monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "server-tok")
    env = pipeline_runner._env_for(None)
    assert env["JIRA_API_TOKEN"] == "server-tok"
    assert env == os.environ.copy() | {"JIRA_API_TOKEN": "server-tok"}


def test_env_for_overlays_only_the_given_keys(monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "server-tok")
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "server-gh")
    env = pipeline_runner._env_for({"jira_username": "alice@example.com",
                                    "jira_token": "alice-tok"})
    assert env["JIRA_USERNAME"] == "alice@example.com"
    assert env["JIRA_API_TOKEN"] == "alice-tok"
    assert env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "server-gh"  # untouched


def test_env_for_blank_values_never_fall_back_to_the_pods_token_on_a_multi_user_server(monkeypatch):
    """The owner's rule: NOBODY's run uses the owner's credentials. A member
    who left GitHub blank used to run as the pod's GITHUB_PERSONAL_ACCESS_TOKEN.
    A single-user laptop dashboard (isolate=False) keeps its .env fallback."""
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "server-gh")
    monkeypatch.setenv("JIRA_USERNAME", "owner@example.com")
    blank = {"jira_username": "", "jira_token": "", "github_token": ""}
    assert pipeline_runner._env_for(blank)["GITHUB_PERSONAL_ACCESS_TOKEN"] == "server-gh"

    env = pipeline_runner._env_for(blank, isolate=True)
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" not in env
    assert "JIRA_USERNAME" not in env


def test_isolation_is_ui_pys_call_not_an_env_var_the_runner_sniffs(monkeypatch):
    """P1-3: an SSO-only server has no QUALITYFLOW_API_KEY; the runner must not
    re-derive "multi-user" from it and silently keep the pod's tokens."""
    monkeypatch.delenv("QUALITYFLOW_API_KEY", raising=False)
    monkeypatch.setenv("JIRA_API_TOKEN", "owner-jira")
    assert "JIRA_API_TOKEN" not in pipeline_runner._env_for({}, isolate=True)
    monkeypatch.setenv("QUALITYFLOW_API_KEY", "dashboard-key")
    assert pipeline_runner._env_for({}, isolate=False)["JIRA_API_TOKEN"] == "owner-jira"


IDENTITY = {"JIRA_USERNAME": "owner@example.com", "JIRA_API_TOKEN": "owner-jira",
            "GITHUB_PERSONAL_ACCESS_TOKEN": "owner-gh", "GITHUB_TOKEN": "owner-gh2",
            "GH_TOKEN": "owner-gh3", "GH_ENTERPRISE_TOKEN": "owner-ghe",
            "GITHUB_ENTERPRISE_TOKEN": "owner-ghe2", "GIT_TOKEN": "owner-git",
            "QUALITYFLOW_GIT_TOKEN": "owner-git2",
            "GITLAB_PERSONAL_ACCESS_TOKEN": "owner-gl", "CURSOR_API_KEY": "owner-cursor",
            "ANTHROPIC_API_KEY": "owner-anthropic", "CODEX_API_KEY": "owner-codex",
            "OPENAI_API_KEY": "owner-openai", "GOOGLE_APPLICATION_CREDENTIALS": "/etc/owner.json"}
SERVER = {"SESSION_SECRET": "s", "OIDC_CLIENT_SECRET": "o", "SLACK_WEBHOOK_URL": "https://hooks.example.com/x",
          "CODECOV_TOKEN": "c", "CODECOV_INTERNAL_TOKEN": "c2",
          # The cluster login's password: with it a run could make changes in anyone's name.
          "QF_PROXY_SECRET": "p", "OAUTH_PROXY_COOKIE_SECRET": "k"}
MEMBER_GH = ("GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")


def test_dashboard_run_on_a_multi_user_server_strips_pod_identity_and_server_secrets(monkeypatch):
    for k, v in {**IDENTITY, **SERVER, "QUALITYFLOW_API_KEY": "dashboard-key",
                 "JIRA_URL": "https://jira.example.com"}.items():
        monkeypatch.setenv(k, v)
    env = pipeline_runner._env_for({"jira_username": "bob@example.com", "jira_token": "bob-tok",
                                    "github_token": "bob-gh", "cursor_api_key": ""}, isolate=True)
    assert env["JIRA_USERNAME"] == "bob@example.com"
    assert env["JIRA_API_TOKEN"] == "bob-tok"
    # P1-1: the GitHub MCP reads the first, `gh` (pr-analyzer & co.) the other two
    for var in MEMBER_GH:
        assert env[var] == "bob-gh", var
    for var in [k for k in IDENTITY if k not in ("JIRA_USERNAME", "JIRA_API_TOKEN") + MEMBER_GH]:
        assert var not in env, var
    for var in list(SERVER) + ["QUALITYFLOW_API_KEY"]:
        assert var not in env, var
    assert env["JIRA_URL"] == "https://jira.example.com"  # not a credential; the Jira MCP needs it


def test_server_secrets_are_stripped_even_on_a_single_user_dashboard(monkeypatch):
    for k, v in SERVER.items():
        monkeypatch.setenv(k, v)
    env = pipeline_runner._env_for({})
    assert not set(SERVER) & set(env)


def test_cli_run_keeps_the_whole_environment_even_with_an_api_key_set(monkeypatch):
    """`pipeline_runner.py run --push` reads QUALITYFLOW_API_KEY; creds=None is unchanged."""
    for k, v in {**IDENTITY, **SERVER, "QUALITYFLOW_API_KEY": "dashboard-key"}.items():
        monkeypatch.setenv(k, v)
    assert pipeline_runner._env_for(None, isolate=True) == os.environ.copy()


FAKE_ADC = ('{"type": "authorized_user", "client_id": "fake.apps.googleusercontent.com",'
            ' "client_secret": "GOCSPX-FAKEFAKEFAKE",'
            ' "refresh_token": "1//0FAKEFAKEFAKEFAKEFAKEFAKE"}')

@pytest.fixture
def capture_run(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout='{"type":"result","result":"ok"}\n', stderr="")

    monkeypatch.setattr(pipeline_runner.subprocess, "run", fake_run)
    return calls


def test_run_phase_passes_the_callers_creds_into_the_subprocess_env(monkeypatch, capture_run):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    creds = {"jira_username": "bob@example.com", "jira_token": "bob-tok", "github_token": "bob-gh",
             "gcp_adc": FAKE_ADC, "gcp_project": "test-project"}  # a dashboard Claude run must bring its own Vertex credential

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds=creds)

    _, kwargs = capture_run[0]
    env = kwargs["env"]
    assert env["JIRA_USERNAME"] == "bob@example.com"
    assert env["JIRA_API_TOKEN"] == "bob-tok"
    assert env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "bob-gh"


def test_run_phase_without_creds_is_unchanged_for_local_cli_use(monkeypatch, capture_run):
    """`python3 pipeline_runner.py run` from a laptop passes no creds — the
    subprocess must still inherit the caller's own shell environment exactly
    as before this feature existed."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("JIRA_API_TOKEN", "my-laptop-tok")

    pipeline_runner.run_phase("", "PROJ-1", "stp")

    _, kwargs = capture_run[0]
    assert kwargs["env"]["JIRA_API_TOKEN"] == "my-laptop-tok"


def test_run_phase_with_no_runtime_arg_and_claude_default_builds_claude_argv(monkeypatch, capture_run):
    """With QF_RUNNER_DEFAULT_RUNTIME=claude, a caller with no `runtime` kwarg
    gets the exact same `claude` argv as before runtime selection existed."""
    monkeypatch.setenv("QF_RUNNER_DEFAULT_RUNTIME", "claude")
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)

    pipeline_runner.run_phase("", "PROJ-1", "stp")

    argv, _ = capture_run[0]
    assert argv == ["claude", "-p", "/stp-builder PROJ-1",
                     "--output-format", "stream-json", "--verbose",
                     "--dangerously-skip-permissions",
                     "--append-system-prompt", pipeline_runner.FOREGROUND_ONLY]


def test_env_for_cursor_api_key_goes_to_env_not_argv(monkeypatch):
    env = pipeline_runner._env_for({"cursor_api_key": "sk-secret"})
    assert env["CURSOR_API_KEY"] == "sk-secret"


def test_env_for_codex_api_key_goes_to_env_not_argv(monkeypatch):
    env = pipeline_runner._env_for({"codex_api_key": "sk-secret"})
    assert env["CODEX_API_KEY"] == "sk-secret"


def test_env_for_blank_codex_api_key_does_not_clear_ambient(monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "server-codex-key")
    env = pipeline_runner._env_for({"codex_api_key": ""})
    assert env["CODEX_API_KEY"] == "server-codex-key"


def test_env_for_blank_cursor_api_key_does_not_clear_ambient(monkeypatch):
    monkeypatch.setenv("CURSOR_API_KEY", "server-cursor-key")
    env = pipeline_runner._env_for({"cursor_api_key": ""})
    assert env["CURSOR_API_KEY"] == "server-cursor-key"


# ---------------------------------------------------------------------------
# Per-user Vertex identity (gcp_adc): the pasted ADC becomes a 0600 per-run
# file, reaches the child only via GOOGLE_APPLICATION_CREDENTIALS, and is gone
# when run_phase returns — including when it raises.
# ---------------------------------------------------------------------------


@pytest.fixture
def capture_adc(monkeypatch):
    """Record the credential path/mode/content *while the subprocess runs* —
    after run_phase returns the file is gone, which is the point."""
    seen = {}

    def fake_run(argv, **kwargs):
        env = kwargs["env"]
        seen["argv"] = argv
        seen["path"] = env.get("GOOGLE_APPLICATION_CREDENTIALS")
        seen["env"] = env
        if seen["path"] and Path(seen["path"]).exists():
            p = Path(seen["path"])
            seen["mode"] = p.stat().st_mode & 0o777
            seen["content"] = p.read_text()
            seen["dir_mode"] = p.parent.stat().st_mode & 0o777
        return subprocess.CompletedProcess(argv, 0, stdout='{"type":"result","result":"ok"}\n', stderr="")

    monkeypatch.setattr(pipeline_runner.subprocess, "run", fake_run)
    return seen


def test_gcp_adc_lands_in_a_0600_file_named_only_by_the_env(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds={"gcp_adc": FAKE_ADC, "gcp_project": "test-project"})

    assert capture_adc["content"] == FAKE_ADC
    assert capture_adc["mode"] == 0o600
    assert capture_adc["dir_mode"] == 0o700
    # Never in argv (/proc/<pid>/cmdline is world-readable).
    assert not any(FAKE_ADC in a or capture_adc["path"] in a for a in capture_adc["argv"])
    # And gone once the run is over.
    assert not Path(capture_adc["path"]).exists()
    assert not Path(capture_adc["path"]).parent.exists()


def test_gcp_adc_file_is_removed_even_when_the_subprocess_raises(monkeypatch):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    seen = {}

    def boom(argv, **kwargs):
        seen["path"] = kwargs["env"]["GOOGLE_APPLICATION_CREDENTIALS"]
        assert Path(seen["path"]).exists()
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(pipeline_runner.subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        pipeline_runner.run_phase("", "PROJ-1", "stp", creds={"gcp_adc": FAKE_ADC, "gcp_project": "test-project"})
    assert not Path(seen["path"]).exists()
    assert not Path(seen["path"]).parent.exists()


def test_blank_gcp_adc_from_the_dashboard_is_refused_before_any_subprocess(monkeypatch, capture_adc):
    """Refuter P1: the runner itself must not inherit the pod's shared credential
    when a dashboard run (creds dict) brings none — not only ui.py's route gate."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/etc/gcp/shared.json")

    for blank in ({"gcp_adc": ""}, {"gcp_adc": "   "}, {}):
        with pytest.raises(ValueError, match="Vertex credential required"):
            pipeline_runner.run_phase("", "PROJ-1", "stp", creds=blank)
    assert "path" not in capture_adc  # subprocess never ran


def test_cli_path_without_creds_still_uses_local_ambient_adc(monkeypatch, capture_adc):
    """creds=None is `python3 pipeline_runner.py run` on a laptop — local gcloud ADC stays."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/home/me/adc.json")

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds=None)

    assert capture_adc["path"] == "/home/me/adc.json"


def test_cursor_runtime_ignores_gcp_adc(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds={"gcp_adc": FAKE_ADC, "gcp_project": "test-project"}, runtime="cursor")

    assert capture_adc["path"] is None


@pytest.mark.parametrize("bad", ["not json at all",
                                 "/home/alice/my-adc.json",  # pasted the path, not the contents
                                 '{"client_id": "x", "refresh_token": "1//0SECRETSECRETSECRET"}'])
def test_malformed_gcp_adc_raises_without_echoing_the_content(monkeypatch, capture_run, bad):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    with pytest.raises(ValueError) as exc_info:
        pipeline_runner.run_phase("", "PROJ-1", "stp", creds={"gcp_adc": bad})
    assert bad not in str(exc_info.value)
    assert capture_run == []  # never reached the CLI


def test_per_user_vertex_project_overrides_the_pod_wide_one(monkeypatch, capture_adc):
    """The credential says WHO you are; the project says whose quota and bill the
    call lands on. A shared pod value would spend one person's budget for all."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "shared-owner-project")
    monkeypatch.setenv("CLOUD_ML_REGION", "us-east5")

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds={
        "gcp_adc": FAKE_ADC, "gcp_project": "her-own-project", "gcp_region": "europe-west1"})

    env = capture_adc["env"]
    assert env["ANTHROPIC_VERTEX_PROJECT_ID"] == "her-own-project"
    assert env["CLOUD_ML_REGION"] == "europe-west1"


def test_blank_region_keeps_the_server_default(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "shared-owner-project")
    monkeypatch.setenv("CLOUD_ML_REGION", "us-east5")

    pipeline_runner.run_phase("", "PROJ-1", "stp", creds={
        "gcp_adc": FAKE_ADC, "gcp_project": "her-own-project", "gcp_region": ""})

    env = capture_adc["env"]
    assert env["ANTHROPIC_VERTEX_PROJECT_ID"] == "her-own-project"
    assert env["CLOUD_ML_REGION"] == "us-east5"


def test_dashboard_claude_run_without_a_project_is_refused(monkeypatch, capture_run):
    """Same rule as the credential: a dashboard run brings its own project."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    with pytest.raises(ValueError, match="Vertex project required"):
        pipeline_runner.run_phase("", "PROJ-1", "stp",
                                  creds={"gcp_adc": FAKE_ADC, "gcp_project": "  "})
    assert capture_run == [] or "argv" not in capture_run


def test_cursor_runtime_ignores_the_vertex_project(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "shared-owner-project")

    pipeline_runner.run_phase("", "PROJ-1", "stp", runtime="cursor", creds={
        "cursor_api_key": "crsr_FAKENOTAREALKEY0000000000", "gcp_project": "ignored"})

    assert capture_adc["env"]["ANTHROPIC_VERTEX_PROJECT_ID"] == "shared-owner-project"


# ---------------------------------------------------------------------------
# Member isolation on a multi-user server (isolate=True, decided by ui.py).
# ---------------------------------------------------------------------------

MEMBER = {"jira_username": "bob@example.com", "jira_token": "bob-tok", "github_token": "bob-gh",
          "gcp_adc": FAKE_ADC, "gcp_project": "bob-project"}


@pytest.mark.parametrize("blank,match", [
    ({"jira_username": ""}, "Jira credentials required"),
    ({"jira_token": "  "}, "Jira credentials required"),
    ({"github_token": ""}, "GitHub token required"),
])
def test_multi_user_run_without_member_jira_or_github_is_refused(monkeypatch, capture_run, blank, match):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("JIRA_API_TOKEN", "owner-jira")
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "owner-gh")
    for runtime in ("claude", "cursor"):
        with pytest.raises(ValueError, match=match):
            pipeline_runner.run_phase("", "PROJ-1", "stp", runtime=runtime, isolate=True,
                                      creds={**MEMBER, "cursor_api_key": "crsr_x", **blank})
    assert capture_run == []


@pytest.mark.parametrize("runtime", ["claude", "cursor"])
def test_isolated_run_child_env_carries_the_member_not_the_pod(monkeypatch, capture_adc, runtime):
    """End to end through run_phase: fails if the strip or the gh overlay is reverted."""
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    for k, v in IDENTITY.items():
        monkeypatch.setenv(k, v)

    pipeline_runner.run_phase("", "PROJ-1", "stp", runtime=runtime, isolate=True,
                              creds={**MEMBER, "cursor_api_key": "crsr_member"})

    env = capture_adc["env"]
    assert env["GH_TOKEN"] == env["GITHUB_TOKEN"] == env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "bob-gh"
    assert env["JIRA_API_TOKEN"] == "bob-tok" and env["CURSOR_API_KEY"] == "crsr_member"
    for var in ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GIT_TOKEN", "QUALITYFLOW_GIT_TOKEN",
                "GITLAB_PERSONAL_ACCESS_TOKEN", "ANTHROPIC_API_KEY"):
        assert var not in env, var
    assert env.get("GOOGLE_APPLICATION_CREDENTIALS") != "/etc/owner.json"
    assert not set(IDENTITY.values()) & set(env.values())


def test_multi_user_claude_run_gets_a_private_config_dir_and_its_own_adc(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/etc/owner.json")
    seen = {}
    fake = pipeline_runner.subprocess.run  # capture_adc's fake

    def spy(argv, **kwargs):
        d = kwargs["env"]["CLAUDE_CONFIG_DIR"]
        seen["dir"], seen["existed"] = d, Path(d).is_dir()
        return fake(argv, **kwargs)

    monkeypatch.setattr(pipeline_runner.subprocess, "run", spy)
    pipeline_runner.run_phase("", "PROJ-1", "stp", creds=MEMBER, isolate=True)

    assert seen["existed"] and Path(seen["dir"]).parent == Path(capture_adc["path"]).parent
    assert not Path(seen["dir"]).exists()  # removed with the per-run tmpdir
    assert capture_adc["content"] == FAKE_ADC  # the member's ADC, set after the strip


def test_single_user_and_cli_runs_keep_the_normal_claude_config_dir(monkeypatch, capture_adc):
    monkeypatch.setenv("QF_RUNNER", "cli")
    monkeypatch.delenv("QF_OUTPUTS_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    pipeline_runner.run_phase("", "PROJ-1", "stp", creds=MEMBER)
    assert "CLAUDE_CONFIG_DIR" not in capture_adc["env"]
    pipeline_runner.run_phase("", "PROJ-1", "stp", isolate=True)  # creds=None: the CLI
    assert "CLAUDE_CONFIG_DIR" not in capture_adc["env"]
