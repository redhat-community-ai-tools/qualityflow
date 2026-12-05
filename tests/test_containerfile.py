"""The image must carry every top-level module ui.py imports.

qf_metrics.py was never COPY'd into the image: every local test passed, the
Helm chart rendered, and /api/metrics/engineering returned 500 in-cluster for
months. This test derives the list from ui.py itself, so the next module gets
caught at PR time instead of on the route.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _top_level_modules_imported_by_ui() -> set[str]:
    src = (ROOT / "ui.py").read_text()
    names = set(re.findall(r"^\s*(?:import|from)\s+([a-zA-Z_][a-zA-Z0-9_]*)", src, re.M))
    return {n for n in names if (ROOT / f"{n}.py").is_file()}


def test_containerfile_copies_every_local_module_ui_imports():
    copied = " ".join(
        line for line in (ROOT / "Containerfile").read_text().splitlines()
        if line.startswith("COPY ")
    )
    missing = sorted(m for m in _top_level_modules_imported_by_ui() if f"{m}.py" not in copied)
    assert not missing, f"Containerfile does not COPY: {missing}"


def test_the_guard_actually_sees_the_known_modules():
    mods = _top_level_modules_imported_by_ui()
    assert {"qf_metrics", "review_cycle"} <= mods, mods


def test_image_installs_the_claude_cli_and_deploys_qf_resources():
    """QF_RUNNER=cli shells out to `claude -p /<command>` — the CLI binary and
    a project-scoped .claude/ (via deploy.py) both have to exist in the image,
    or every in-cluster run fails deep in a subprocess instead of at build
    time. Pinned as a build-time check since pipeline_runner.py's own guard
    (`claude` CLI not found on PATH) only fires once someone clicks Run."""
    text = (ROOT / "Containerfile").read_text()
    assert "@anthropic-ai/claude-code" in text
    assert "CLAUDE_CODE_VERSION=2.1.270" in text
    assert "deploy.py" in text and "--scope project" in text
    assert "pipeline_runner.py" in text  # ui.py's `from pipeline_runner import run_phase` needs it on disk


def test_image_ships_lsp_for_claude_and_codex_runs():
    """lsp_analysis defaults to true, but the image had no language server and
    no LSP plugin, so every dashboard run fell back to grep. Claude runs get a
    fresh CLAUDE_CONFIG_DIR, so the plugins are installed into a template the
    runner copies in (a seed dir and repo-scoped enabledPlugins both left 0 LSP
    servers). Codex gets LSP through mcp-language-server. QF_REPOS_DIR makes
    the pod clone the team repos those servers analyze."""
    text = (ROOT / "Containerfile").read_text()
    assert 'pyright@${PYRIGHT_VERSION}' in text
    assert 'golang.org/x/tools/gopls@${GOPLS_VERSION}' in text and "golang" in text
    # Built from its tag with QualityFlow's patch (no pre-open, exit with the server).
    assert '--branch "${MCP_LANGUAGE_SERVER_VERSION}"' in text
    assert "COPY deploy/mcp-language-server.patch" in text and "apply /tmp/mls.patch" in text
    patch = (ROOT / "deploy" / "mcp-language-server.patch").read_text()
    assert 'os.Getenv("MCP_LSP_PRELOAD") != "1"' in patch and "os.Exit(1)" in patch
    assert "claude plugin install gopls-lsp@claude-plugins-official" in text
    assert "claude plugin install pyright-lsp@claude-plugins-official" in text
    assert "QF_CLAUDE_CONFIG_TEMPLATE=/opt/claude-config" in text
    assert "QF_REPOS_DIR=" in text
    assert 'ARG LSP_EXTRA_LANGUAGES="typescript java c rust"' in text
    for plugin in ("typescript-lsp", "jdtls-lsp", "clangd-lsp", "rust-analyzer-lsp"):
        assert f"p={plugin} " in text
    for server in ("typescript-language-server@", "clang-tools-extra", "java-21-openjdk-headless",
                   "/usr/local/bin/jdtls", "/usr/local/bin/rust-analyzer", "sha256sum -c"):
        assert server in text


def test_image_installs_the_pinned_codex_cli_and_project_config():
    text = (ROOT / "Containerfile").read_text()
    assert "@openai/codex@${CODEX_CLI_VERSION}" in text
    assert "CODEX_CLI_VERSION" in text
    assert "COPY .codex/ .codex/" in text


def test_image_installs_pinned_uv_for_atlassian_mcp():
    text = (ROOT / "Containerfile").read_text()
    assert "UV_VERSION" in text
    assert 'uv==${UV_VERSION}' in text


def test_image_bakes_an_mcp_config_with_credential_placeholders():
    """.mcp.json must reference ${VAR} placeholders, not literal values — the
    literal values only ever exist per-request in pipeline_runner._env_for's
    subprocess env, never baked into the image."""
    text = (ROOT / "Containerfile").read_text()
    assert "mcp-atlassian" in text and "${JIRA_API_TOKEN}" in text
    assert "${GITHUB_PERSONAL_ACCESS_TOKEN}" in text


def test_image_installs_the_cursor_cli_at_a_pinned_version():
    """Dual-runtime companion to the claude CLI check above: `agent` has to be
    on PATH and executable for an arbitrary OpenShift UID (fact I-1), which
    means it can't land under the build-time $HOME the upstream installer
    writes to (see the Containerfile comment). Also pin the version the same
    way @anthropic-ai/claude-code is pinned — the installer script itself has
    no pin knob (each fetch bakes in "today's latest"), so pinning means
    downloading the versioned tarball directly instead of piping the
    installer to bash."""
    lines = (ROOT / "Containerfile").read_text().splitlines()
    run_lines = " ".join(line for line in lines if not line.strip().startswith("#"))
    assert "downloads.cursor.com/lab/" in run_lines  # pinned tarball URL, not `cursor.com/install | bash`
    assert "CURSOR_AGENT_VERSION" in run_lines
    assert "/usr/local/bin/agent" in run_lines
    # would land under a build-time $HOME (I-1 trap) — the un-pinnable installer must not be executed
    assert "cursor.com/install" not in run_lines or "| bash" not in run_lines


def test_image_deploys_both_claude_and_cursor_resource_trees():
    """deploy.py --target both is the existing copier (fact C-7) — a second,
    cursor-specific COPY/deploy step would duplicate it instead of reusing it."""
    text = (ROOT / "Containerfile").read_text()
    assert "deploy.py --target both" in text
    assert "deploy.py --target claude " not in text  # not run twice with two targets


def test_image_bakes_a_cursor_mcp_config_matching_the_claude_one():
    """.cursor/mcp.json must exist alongside .mcp.json with the same
    mcp-atlassian + github servers and the same ${VAR} placeholders (fact
    C-4) — never a literal token baked into either file."""
    text = (ROOT / "Containerfile").read_text()
    assert "/app/.cursor/mcp.json" in text
    assert "cp /app/.mcp.json /app/.cursor/mcp.json" in text  # same content, not a second printf to drift


def test_containerfile_never_bakes_a_literal_token():
    """Belt-and-suspenders on top of the placeholder checks above: no line in
    the Containerfile may contain something that looks like a live credential
    (Atlassian PAT, GitHub PAT/App token, Google API key)."""
    text = (ROOT / "Containerfile").read_text()
    token_pattern = re.compile(r"ATATT|ghp_|ghs_|key_[A-Za-z0-9]{20,}|AIza")
    assert not token_pattern.search(text)


def test_image_installs_a_pinned_verified_rtk_and_wires_it_for_claude_and_codex():
    """RTK compresses shell output for pipeline runs. The binary is a pinned
    release, checked against a pinned sha256 per arch; Claude runs get the
    hook through /app/.claude (their CLAUDE_CONFIG_DIR is empty), Codex runs
    an AGENTS.md instruction (rtk has no Codex hook)."""
    import re as _re
    text = (ROOT / "Containerfile").read_text()
    assert "ARG RTK_VERSION=0.42.4" in text
    assert "releases/download/v${RTK_VERSION}/rtk-${RTK_TARGET}.tar.gz" in text
    assert _re.search(r"ARG RTK_SHA256_X86_64=[0-9a-f]{64}\n", text)
    # The static x86_64 build; the arm64 one needs a newer glibc than UBI9's.
    assert "x86_64-unknown-linux-musl" in text and "aarch64-unknown-linux-gnu" not in text
    assert "if command -v rtk >/dev/null; then python3" in text
    assert 'sha256sum -c -' in text
    assert "install -m 0755 /tmp/rtk/rtk /usr/local/bin/rtk" in text
    assert '"command": "rtk hook claude"' in text and "/app/.claude/settings.json" in text
    assert "> /app/AGENTS.md" in text
    # After deploy.py, which creates /app/.claude.
    assert text.index("deploy.py --target both") < text.index("\"command\": \"rtk hook claude\"")


def test_image_ships_the_github_cli_that_runs_shell_out_to():
    """past_signers.py reads the design-docs repo through `gh api`, the PR
    skills and commands tell the agent to use `gh`, and pipeline_runner hands
    each run the member's token as GH_TOKEN for it. The image had no `gh`: a
    dashboard run lost its past-signers list and fell back to stored snapshots
    for PR data, with only a line in the run's output to show for it. Pinned
    by version and digest, like the other downloaded tools."""
    text = (ROOT / "Containerfile").read_text()
    assert re.search(r"^ARG GH_CLI_VERSION=\d+\.\d+\.\d+$", text, re.M)
    for arch in ("AMD64", "ARM64"):
        assert re.search(rf"^ARG GH_CLI_SHA256_{arch}=[0-9a-f]{{64}}$", text, re.M), arch
    assert 'echo "${GH_SHA256}  /tmp/gh/gh.tar.gz" | sha256sum -c -' in text  # never installs unverified
    assert "install -m 0755 /tmp/gh/bin/gh /usr/local/bin/gh" in text
    assert "GH_NO_UPDATE_NOTIFIER=1" in text and "GH_PROMPT_DISABLED=1" in text  # a run is headless
    # Derived, so the image and the scripts cannot drift apart again either way.
    users = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "skills").rglob("*.py")
                   if re.search(r'\[\s*"gh"', p.read_text()))
    assert users, "nothing shells out to gh any more: drop it from the image"
