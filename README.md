# QualityFlow

AI-powered test planning and code generation framework for [Claude Code](https://claude.ai/code), [Cursor](https://cursor.com) and [Codex](https://github.com/openai/codex) (including Red Hat's free EnMaaS models).

QualityFlow provides agents, commands, and skills that automate the full test engineering lifecycle — from Jira ticket (or GitHub issue) to working test code.

## What It Does

| Command | Output |
|---------|--------|
| `/stp-builder PROJ-12345` | Software Test Plan (STP) markdown |
| `/review-stp PROJ-12345` | Automated QE review of the STP |
| `/refine-stp PROJ-12345` | Iterative STP improvement until approved |
| `/approve PROJ-12345 stp\|std` | Records a person's approval (or `--reject`) of the reviewed STP or STD, which `/std-builder` and `/generate-tests` wait for |
| `/std-builder PROJ-12345` | Test Description YAML + test stubs |
| `/review-std PROJ-12345` | Automated review of the STD |
| `/refine-std PROJ-12345` | Iterative STD improvement until approved |
| `/generate-tests PROJ-12345` | Working test implementations (language from config) |
| `/fix-pr <PR-URL>` | Fix STP/STD documents based on PR review comments |

All commands accept a Jira ID (`PROJ-12345`), a Jira URL, a GitHub issue URL (`https://github.com/my-org/my-repo/issues/1234`), or a GitHub short form (`my-org/my-repo#1234`).

## Pipeline

```
Jira Ticket / GitHub Issue
    |
    v
/stp-builder ──> STP markdown
    |               |
    v               v
/review-stp    /refine-stp (iterative)
    |
    v
/std-builder ──> STD YAML + test stubs (all configured languages)
    |               |
    v               v
/review-std    /refine-std (iterative)
    |
    v
/generate-tests ──> Working test implementations
    |                (language and framework driven by project config)
    v
/fix-pr ──> Auto-fix PR review comments on STP/STD documents
```

## Architecture

QualityFlow's agents, commands and skills are markdown and YAML; Python scripts do the deterministic parts (config resolution, offline checks of generated tests, the headless runner and the dashboard). The three resource types deploy into Claude Code, Cursor or Codex:

- **Agents** — orchestrate multi-step workflows (e.g., STP generation pipeline with Jira collection, PR analysis, regression tracing, document generation)
- **Commands** — user-invocable slash commands that coordinate agents and skills
- **Skills** — reusable, specialized units for specific tasks (requirement mapping, scenario building, tier classification, template rendering)

### Agent Orchestration (STP Pipeline)

```
stp-orchestrator
    |
    +-- jira-collector             (fetch Jira issue + linked issues)
    +-- github-issue-collector     (fetch GitHub issue + cross-references)
    +-- github-pr-fetcher          (fetch PR diffs and review comments)
    +-- regression-analyzer        (LSP-based call graph tracing)
    +-- stp-generator              (generate STP using skills)
    |       +-- requirement-mapper
    |       +-- scenario-builder
    |       +-- tier-classifier
    |       +-- template-engine
    +-- document-formatter         (PII sanitization + validation)
```

### Multi-Project Support

QualityFlow supports multiple projects through a directory-per-project configuration system:

```
config/
    _defaults.yaml          # Shared defaults
    _schema.yaml            # Validation rules
    routing.yaml            # Jira prefix / GitHub repo -> project routing
    projects/
        example/            # Example project configuration
            project.yaml    # Identity, toggles, scope boundaries
            repositories.yaml
            components.yaml
            jira.yaml
            ...
```

Every command reads the Jira ticket prefix (e.g., `MYPROJ` from `MYPROJ-12345`) or GitHub repo (e.g., `my-org/my-repo`) and routes to the correct project configuration automatically.

## Team Dashboard

Want a shared, always-on view of pipeline runs, approvals, and coverage for your team
instead of (or alongside) the Claude Code CLI flow below? There's a FastAPI dashboard with
a Helm chart for OpenShift/Kubernetes. Start with
**[deploy/ONBOARDING.md](deploy/ONBOARDING.md)** — a 15-minute install-and-wire-your-data
checklist. Full reference (every option, env vars, SSO) is in [deploy/README.md](deploy/README.md).
To try it on a laptop: `QF_DEV=1 uv run ui.py` (unauthenticated, http://localhost:8420).
Runs reach it from a laptop with `uv run pipeline_runner.py run <TICKET> <phase>` — records cost
and pushes — or `uv run pipeline_runner.py push <TICKET>` for tickets produced interactively
(artifacts only; interactive slash-command runs record no cost). See
[ONBOARDING.md §4](ONBOARDING.md#4-optional-capture-cost-per-run-team-dashboard).

## Jira Label Trigger

People queue a ticket for a test plan by adding a label to it in Jira; a scheduled job does
the rest. No dashboard is needed. Each pass of

```bash
uv run pipeline_runner.py watch            # --label qf-generate --max 2 --dry-run --push URL
```

finds up to `--max` tickets in the Jira projects routed in `config/routing.yaml` that carry
`--label` (default `qf-generate`), takes each off the queue (label → `qf-running`), runs the
STP, and reports back on the ticket: a comment with the verdict, model and cost, and a result
label (`qf-stp-approved`, `qf-stp-approved-with-findings`, `qf-stp-needs-revision`,
`qf-stp-imported` when the team's design-docs repo already had the STP, `qf-stp-blocked`, or
`qf-stp-failed`). Adding the label again queues the ticket again. The
reviewed STP then waits for a person to approve it, as with any other run.

Run it from any scheduler: cron, a GitLab CI schedule, a GitHub Actions `schedule:`, a
Kubernetes CronJob, or the Fullsend runner. The job uses its own credentials from its
environment: `JIRA_URL`, `JIRA_USERNAME`, `JIRA_API_TOKEN`, the GitHub token, and the model
runtime's (see [deploy/README.md](deploy/README.md) for the runtime variables). Results land
in `outputs/<TICKET>/` on the machine that ran it, so keep that directory (as a CI artifact,
for example) or pass `--push` to send it to a team dashboard; set `QUALITYFLOW_BASE_URL` to the
dashboard's public address so the comment links the ticket's page there. Schedule passes further apart
than a run takes; two passes running at once can both pick up the same ticket.

## PR Review Loop

When reviewers comment on the STP pull request QualityFlow opened, a scheduled job can fold their
comments in without anyone clicking. It is off by default and needs two opt-ins: the team sets
`pr_autofix: true` under `feature_toggles` in its `project.yaml`, and a person adds the `qf-autofix`
label to each PR the loop may touch. Each pass of

```bash
uv run pipeline_runner.py review-loop      # --label qf-autofix --max 2 --dry-run --runtime R --model M
```

looks at the PRs recorded in `outputs/*/state/pr_info.yaml` (branch `qualityflow/<ticket>`) and,
for up to `--max` open, labelled PRs with human review comments newer than the last pull, does what
a person does on the dashboard: queues the comments as reviewer notes (Pull PR comments), runs
`/refine-stp --address-findings` with them (Request changes), commits the documents that changed on
top of the same PR branch (Push to PR) and posts one summary comment. It reads only comments from
the repository's owner, its organization's members and its collaborators (anyone else's stay on the
PR for a person) and, when `project.yaml` lists them under `pr_review_bots`, the team's review bots,
whose threads it also answers (at most 10 passes on a bot's findings alone). It skips other bots and
its own comments, never processes a comment twice, and never
force-pushes, merges, closes or relabels. It
leaves a PR alone when its branch head is not a QualityFlow commit (someone pushed to it), when a
file it pushed was edited on the PR, or when an STD was already built from the STP. A refine that
changes the STP resets the STP's approval, as Request changes does. `--dry-run` prints what each PR
would get and changes nothing.

Run it where `outputs/` lives (the machine or volume the PRs were pushed from), from any scheduler,
with the job's own `GH_TOKEN` (or `GITHUB_TOKEN`) plus the Jira and model runtime credentials the
refine needs. A cron line, for example: `*/30 * * * * cd /path/to/qualityflow && uv run
pipeline_runner.py review-loop`. Schedule passes further apart than a refine takes.

**Review bot first, people after.** With `pr_review_bots` set, QualityFlow opens an STP's PR as
a draft. On the dashboard, the ticket's page shows what the bot left, and Ask for review warns while it
is not done (you can go ahead anyway). Its **Fix comments** button runs the loop below for that ticket, as
the person who clicked, until the bot has nothing open. `uv run pipeline_runner.py pr-check PROJ-123` says the same on the
command line (`--ask` requests the review the bot owes, `--ready` marks the PR ready when it is done).
With `pr_autofix` on too, the loop does it all, with no label needed: it fixes and answers what the bot finds, asks for a new review
when the bot paused or its free reviews are back, and marks the PR ready when the bot has nothing
open. To let one command see it through, waiting as long as it takes (with `--ticket`, only that ticket, whatever the toggle says):

```bash
uv run pipeline_runner.py review-loop --until-ready --ticket PROJ-123
```

## Quick Start

Fastest path: the 15-minute checklist in **[ONBOARDING.md](ONBOARDING.md)**, or run the
guided wizard `uv run getting-started.py` to prompt through the same steps. The sections
below are the full manual reference for anyone who wants to see (or script) each step
individually.

**Red Hat EnMaaS (free hosted models, through Codex).** With an EnMaaS key (Atlas onboarding,
linked from the EnMaaS page on The Source), `uv run getting-started.py --enmaas` saves the key
to `~/.config/enmaas/key` and adds an `enmaas` Codex profile (`codex --profile enmaas`),
backing up every file it changes; `--enmaas-rollback` restores them. The dashboard has an
**EnMaaS** runtime (Settings → Runtime, EnMaaS Key), and the CLI takes
`pipeline_runner.py run <ticket> <phase> --runtime enmaas` with `$ENMAAS_KEY` set. Both run the
Codex CLI against the gateway; GLM 5.3, DeepSeek V4.1 Flash and Muse Spark cost nothing.

### Prerequisites

- [Claude Code](https://claude.ai/code) or [Cursor AI](https://cursor.com)
- [uv](https://github.com/astral-sh/uv) (Python package manager)
- Jira API access (API token)
- GitHub access (personal access token)

### Installation

```bash
git clone https://github.com/redhat-community-ai-tools/qualityflow.git
cd qualityflow

# Deploy to Claude Code
uv run deploy.py --target claude

# Or deploy to Cursor AI
uv run deploy.py --target cursor

# Or deploy to OpenAI Codex CLI
uv run deploy.py --target codex

# Or Claude Code + Cursor (both), or all three (all)
uv run deploy.py --target both

# Preview changes without deploying
uv run deploy.py --dry-run --target claude
```

After deployment, restart Claude Code or Cursor AI to load the resources.

For Codex, skills go to `~/.agents/skills/`, and so does every command, as a
skill of its own name: run it as `$stp-builder PROJ-12345` (type `$` to pick
one). Codex has deprecated custom prompts — the CLI no longer lists
`~/.codex/prompts/`, which the commands are still copied to at user scope
for the Codex app. Agents go
to `~/.codex/agents/` as TOML custom agents (name, description, instructions;
Claude-only `tools`/`skills`/`model` frontmatter is dropped).

### Verify Installation

After deploying and restarting Claude Code:

1. Open Claude Code in your QualityFlow clone (commands run its scripts and read its `config/` from there)
2. Type `/stp-builder` — you should see the command recognized with a description
3. If commands are not recognized, ensure you restarted Claude Code after running `deploy.py`

### Set Up MCP Servers

QualityFlow uses [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) servers to connect to Jira and GitHub. Create or update `~/.claude/.mcp.json`:

```json
{
  "mcpServers": {
    "mcp-atlassian": {
      "command": "uvx",
      "args": ["mcp-atlassian"],
      "env": {
        "JIRA_URL": "${JIRA_URL}",
        "JIRA_USERNAME": "${JIRA_USERNAME}",
        "JIRA_API_TOKEN": "${JIRA_API_TOKEN}"
      }
    },
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}"
      }
    }
  }
}
```

**What each server does:**

| Server | Purpose | Package |
|--------|---------|---------|
| `mcp-atlassian` | Jira issue retrieval, linked issues, comments | [sooperset/mcp-atlassian](https://github.com/sooperset/mcp-atlassian) |
| `github` | PR diffs, code search, file contents, GitHub issues | [@modelcontextprotocol/server-github](https://github.com/modelcontextprotocol/servers/tree/main/src/github) |

Set the environment variables in your shell profile or export them before launching Claude Code.

For Cursor AI, configure MCP servers in Cursor Settings > MCP.

For Codex, add `[mcp_servers.*]` entries to `~/.codex/config.toml`; see this
repo's `.codex/config.toml` (env var names only, no tokens).

### LSP Servers (On by Default)

Regression analysis (`lsp_analysis`, default `true`) traces call graphs with
Claude Code's `LSP` tool, for Go (gopls) and Python (pyright); the language is
detected from the checkout (`go.mod` vs `pyproject.toml`/`setup.py`/`requirements*.txt`).

- **Plugins:** `deploy.py --target claude` enables `gopls-lsp` and
  `pyright-lsp` from the official `claude-plugins-official` marketplace in
  `.claude/settings.json` (user or project scope). Nothing to install by hand.
- **Servers:** the plugins start binaries that must be on `PATH`.
  `uv run getting-started.py` checks for them and offers to install:
  - **Go:** [gopls](https://pkg.go.dev/golang.org/x/tools/gopls) — `go install golang.org/x/tools/gopls@latest`
  - **Python:** [pyright](https://github.com/microsoft/pyright) — `npm install -g pyright` (provides `pyright-langserver`)
- **Dashboard image:** ships both servers and the plugins already.

Without a server the run still finishes with text search and says so:
`LSP unavailable (<reason>) — used text search`. To turn LSP off, set
`lsp_analysis: false` in your project's `feature_toggles`.

### Configure Your Project

1. Copy the template and fill in your project's values:

```bash
cp onboarding-template.yaml my-project.yaml
# edit my-project.yaml — project_id, display_name, repo_*, jira_url,
# jira_prefixes, platform_name, components are required
```

2. Preview what `onboard.py` will generate:

```bash
uv run onboard.py --input my-project.yaml --dry-run
```

3. Apply it by re-running without `--dry-run`:

```bash
uv run onboard.py --input my-project.yaml
```

This generates the full `config/projects/<project_id>/` YAML set, validates it against
`config/_schema.yaml` before writing anything (nothing is written on a validation
failure), and appends a route to `config/routing.yaml` automatically — skipping the
append if a route for that project already exists. Use `--force` to overwrite an
existing project directory.

#### Or configure by hand

```bash
cp -r config/projects/example config/projects/myproject
```

Edit the YAML files to match your project (Jira instance, repositories, components, test
patterns), then add a route in `config/routing.yaml`:

```yaml
routes:
  - project: "myproject"
    jira_prefixes: ["MYPROJ"]
```

No re-deploy is needed for project config: `config/` is read from your clone at run time.
Re-deploy (`uv run deploy.py --target claude`) only after changing `agents/`, `commands/` or `skills/`.

### Generate Your First STP

In Claude Code, run:

```
/stp-builder PROJ-12345
```

Or with a GitHub issue:

```
/stp-builder my-org/my-repo#1234
```

## Configuration

See [`config/README.md`](config/README.md) for the full configuration reference, including:

- Project YAML file reference
- Feature toggles
- Scope boundaries
- Adding new projects
- Repo config layers: config kept in a team's own repo, in `.qualityflow/`

### Feature Toggles

Control which pipeline stages are enabled per project:

| Toggle | Default | Effect |
|--------|---------|--------|
| `test_strategy` | `"auto"` | `"auto"`: detect from repo. `"tier"`: use `tier*.yaml` configs |
| `stp_generation` | true | Enable `/stp-builder` |
| `std_generation` | true | Enable `/std-builder` |
| `lsp_analysis` | true | Run LSP-based regression analysis |
| `pii_sanitization` | true | Run PII sanitization |

## Test Tiers

Tiers are defined per-project via `tier*.yaml` config files. Each tier specifies its own
language, framework, and scope. Teams can define any number of tiers using the
`tier.yaml.example` template. Unit Tests are always available as a built-in tier.

Each tier config includes a `reference_guide` field for the team's testing guide URL
and `reference_tests` for example test file links.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on adding projects, skills, and agents.

## Glossary

| Term | Definition |
|------|-----------|
| **STP** | Software Test Plan — markdown document mapping Jira requirements to test scenarios. The tier of each scenario, and why, is in a file beside it |
| **STD** | Software Test Description — YAML specification derived from an STP, listing each test scenario with preconditions, steps, and expected results |
| **PSE** | Preconditions / Steps / Expected — structured docstring format used in all generated test stubs |
| **Tier** | Project-defined test classification level. Each tier has its own language, framework, and scope — defined via `tier*.yaml` configs |
| **MCP** | Model Context Protocol — open standard for connecting AI assistants to external tools and data sources |
| **SIG** | Special Interest Group — community team label used in some projects for test organization |
| **Approval gate** | Human-in-the-loop review point where an STP or STD review verdict must be approved before proceeding |
| **PII sanitization** | Automatic replacement of customer names, IPs, and hostnames with generic values in generated documents |

## License

Apache License 2.0. See [LICENSE](LICENSE).
