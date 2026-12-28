# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

QualityFlow is an AI-powered, multi-project test planning and code generation framework. It provides Claude Code and Cursor AI with agents, commands, and skills that automate:

- **STP (Software Test Plan)** generation from Jira tickets or GitHub issues
- **STD (Software Test Description)** YAML specifications from STPs
- **Working test implementations** in any language/framework (driven by project config)

## Deployment

Requires [uv](https://github.com/astral-sh/uv). No traditional build system — the project is entirely markdown, YAML, and a Python deployment script.

```bash
uv run deploy.py --target claude              # Deploy to ~/.claude/
uv run deploy.py --target cursor              # Deploy to ~/.cursor/
uv run deploy.py --target codex               # Deploy to ~/.codex/ (agents as TOML, prompts) + ~/.agents/skills/ (skills, and each command as a $skill)
uv run deploy.py --target both                # Deploy to claude + cursor
uv run deploy.py --target all                 # Deploy to claude + cursor + codex
uv run deploy.py --target both --scope project --project-path /path/to/project
uv run deploy.py --dry-run --target both      # Preview changes
uv run deploy.py --target both --validate     # Validate configs before deploying
```

After deployment, restart Claude Code or Cursor AI to load resources.

For Claude, `deploy.py` also enables the `gopls-lsp` and `pyright-lsp` plugins
(official marketplace) in `{base}/settings.json`, so `lsp_analysis` (on by
default) gets an LSP tool. The servers (`gopls`, `pyright-langserver`) must be
on PATH: `getting-started.py` offers to install them, and the image ships them.
A run without LSP says `LSP unavailable (<reason>) — used text search`.

## CI/CD

GitHub Actions workflows in `.github/workflows/validate.yml`:
- **config-validate**: Validates all project configs against `_schema.yaml`
- **deploy-dry-run**: Runs `deploy.py --dry-run` to catch broken resource copies
- **lint-specs**: Checks frontmatter in agents/commands, SKILL.md presence in skills, output path consistency

Config validation can also be run locally:
```bash
uv run config/validate.py config/                    # Validate all projects
uv run config/validate.py config/projects/example/   # Validate one project
```

## Architecture

### Resource Types

Resources are deployed to `.claude/` and/or `.cursor/` directories. The `config/` directory stays at the project root and is read at runtime.

| Source | Deployed To |
|--------|-------------|
| `agents/*.md` | `{base}/agents/` |
| `commands/*.md` | `{base}/commands/` |
| `skills/{name}/` | `{base}/skills/{name}/` |
| `config/` | *(not deployed — read from project root at runtime)* |

### Pipeline Flow

```
/stp-builder {JIRA_ID}
  → when the team's design-docs repo already has the STP for the ticket
    (default branch or an open PR), it is pulled in unchanged as the STP,
    with its source in {JIRA_ID}_stp_source.yaml, and the run stops there;
    `--generate` writes a new one anyway, `--stp <url>` picks the file
  → STP markdown (outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md)
  → auto-chains /review-stp, then /refine-stp --address-findings when the
    review has critical or major findings — one
    invocation ends with a reviewed STP (skipped when stp_review is false)

/review-stp {JIRA_ID}
  → STP review report (outputs/{JIRA_ID}/reviews/{JIRA_ID}_stp_review.md)
  → also runs automatically inside /stp-builder; standalone use is for
    re-review of an edited STP

/std-builder {JIRA_ID}
  → input: the STP, or — when there is none (bug fixes, smaller features,
    scenarios imported from an external test case management system) — a
    scenario list at outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml
    (format: std-orchestrator Step 1B; validate with
    `validate_std.py --scenarios`). With a scenario list the stp_review gate
    and the stp.status prerequisite do not apply. For Polarion, the
    **polarion-migration** skill writes one list per team after triage and team
    review (`skills/polarion-migration/migrate.py scenarios`): the cases the
    team's profile selects (not automated or retired yet), each with its
    Polarion id and its own Jira requirement. The same skill places the stubs,
    stages one tests-repo PR per team, and proposes the Polarion clean-up. A
    team's values (export columns, selection rule, Jira, tests repo, marker
    policy) live in its profile (`skills/polarion-migration/profile.example.yaml`),
    never in the engine.
  → STD YAML (outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml)
  → Test stubs (outputs/{JIRA_ID}/std/{language}-tests/, one dir per tier language)
  → auto-chains /review-std, then /refine-std --address-findings when the
    review has critical or major findings — one
    invocation ends with a reviewed STD (skipped when std_review is false)

/review-std {JIRA_ID}
  → STD review report (outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md)
  → also runs automatically inside /std-builder; standalone use is for
    re-review of an edited STD

/approve {JIRA_ID} stp|std [--reject]
  → records a person's decision on the reviewed STP or STD in
    outputs/{JIRA_ID}/state/approvals.yaml (as the dashboard's Approve does);
    /std-builder waits for the STP's, /generate-tests for the STD's. The
    dashboard's Un-approve takes a decision back: the document returns to
    awaiting approval, and what was built from it (STD, tests) is archived
    to .previous-<ts> once the person confirms

/refine-stp {JIRA_ID} --address-findings  (and /refine-std)
  → fixes MAJOR findings + reviewer notes from
    outputs/{JIRA_ID}/reviews/{JIRA_ID}_{stp|std}_feedback.md, even when approved;
    the dashboard's "Request changes" button runs it. The document is edited
    in place, never regenerated. Notes queue up from several people (dashboard
    "Add note", and "Pull PR comments" from the ticket's PR) and one Request
    changes applies all of them. "Ask for review" requests reviewers on the
    PR: peer review is additive and never gates the pipeline

/generate-tests {JIRA_ID}
  → requires a checkout of the tests repo (the env var its repositories.yaml
    local_path_env names); stops without one
  → collects the suite's fixtures/helpers/markers
    (skills/test-generator/repo_context.py context) as the only allowed vocabulary
  → Working test implementations (language determined by project config)
  → outputs/{JIRA_ID}/{language}-tests/ + the checkout at each file's
    target_path (recorded in summary.yaml)
  → verified in the checkout (repo_context.py verify: pytest --setup-plan / go compile only,
    never a test run); `verification` passed|failed|skipped on the codegen
    phase, which the dashboard labels experimental until it passes

/push-pr {JIRA_ID} [--folder <stps subfolder>] [--pr <url>]
  → opens or updates the PRs that put the STP in the team's design-docs repo
    (stps/<folder>/{JIRA_ID}.md) and verified tests in its tests repo; never
    commits to the QualityFlow repo. The dashboard's Push to PR does the same,
    and updates an open PR in place (refusing to overwrite edits made on it).
    `--pr` (Connect a PR on the dashboard) uses one a person opened by hand,
    on its own branch, instead of opening a second.
    A new PR's description fills the repo's own pull request template (what
    the PR adds, counted from the STP; its enhancement link) and leaves the
    rest of the template to the person

uv run pipeline_runner.py watch [--label qf-generate] [--max 2] [--dry-run]
  → the Jira label trigger, dashboard-independent: one pass runs the STP for
    labelled tickets in the routed Jira projects, then labels and comments on
    each (qf-running while it runs, then qf-stp-<verdict>|imported|blocked|failed).
    Any scheduler runs it (cron, CI, CronJob, Fullsend) with the job's own
    Jira/GitHub/model credentials from its environment

uv run pipeline_runner.py review-loop [--label qf-autofix] [--max 2] [--dry-run]
  → the PR review loop, dashboard-independent: one pass takes the review
    comments the repo's owner, members and collaborators left since the last
    pull on QualityFlow's open STP PRs
    (outputs/*/state/pr_info.yaml, branch qualityflow/<ticket>), queues them as
    reviewer notes, runs /refine-stp --address-findings, commits the changed
    documents on the same PR branch and posts one summary comment. Review bots
    the project lists in `pr_review_bots` are read too and each of their threads
    is answered (at most 10 passes on bot findings alone). With such bots an
    STP's PR opens as a draft and is marked ready once they reviewed its
    latest commit and have nothing open; a bot out of free reviews is asked
    again when it has one (`--until-ready` waits for it). `--ticket <JIRA_ID>` runs it for one
    ticket on a person's word, with no toggle or label; `pr-check <JIRA_ID>`
    only says what the bots left, as the dashboard's Ask for review does
    before it asks people (a warning, never a block). Otherwise off unless
    the team's pr_autofix toggle is true AND a person labelled the PR
    qf-autofix (or it is such a draft). Never force-pushes, merges, closes or relabels; skips a PR
    whose branch head is not a QualityFlow commit. Schedule it like watch,
    where outputs/ lives, with GH_TOKEN and the model runtime's credentials

/learn-from-reviews {project} [--since YYYY-MM-DD]
  → reads the review comments people and the project's review bots left on its
    design-docs PRs and proposes lessons for
    config/projects/{project}/review_lessons.md, which stp-generator and
    stp-reviewer apply; a person decides which ones go in

/fix-pr {PR_URL} [--dry-run] [--review-id=ID]
  → Fixes STP/STD documents in a PR based on review comments
  → Posts fix summary comment on PR
  → Commits and pushes updated documents
```

### Agent Orchestration

The STP pipeline uses sequential agent orchestration:

1. **jira-collector** or **github-issue-collector** — fetches issue data and linked issues via MCP (selected based on `issue_source` in project context)
2. **github-pr-fetcher** — fetches PR diffs and review comments via MCP
3. **regression-analyzer** — LSP-based call graph tracing for impact analysis
4. **stp-generator** — generates STP markdown using skills (requirement-mapper, scenario-builder, tier-classifier or test-strategy-resolver, template-engine)
5. **document-formatter** — PII sanitization and structural validation

The **stp-orchestrator** agent coordinates this pipeline. In code generation, `/generate-tests` extracts LSP patterns via the **lsp-tracer** and **feature-finder** skills.

Not every agent is reached from a command. This repo is a Claude Code plugin (`.claude-plugin/plugin.json`), and `deploy.py` also copies `agents/*.md` to `{base}/agents/`; either way every file in `agents/` is registered as an invocable subagent type. So `qualityflow`, `stp-builder`, `std-builder`, `stp-refiner`, `std-refiner`, `stp-reviewer`, `std-reviewer`, `test-generator`, `ticket-context-analyzer`, `pr-fix-agent`, and `polarion-triager` are **direct entry points** — invoked by name (or picked by the agent selector), not referenced from `commands/*.md`. An `agents/*.md` file with no inbound `.md` reference is therefore not dead code; do not treat the absence of one as evidence it can be deleted.

The **PR fix loop** processes review comments on PRs containing STP/STD documents: it classifies comments (via **comment-classifier**), auto-fixes what it can using existing skills, and flags the rest for human input. It runs when a human invokes `/fix-pr {PR_URL}` — `commands/fix-pr.md` does this work inline — or when the **pr-fix-agent** subagent is invoked directly. The automatic path is `uv run pipeline_runner.py review-loop`, run by the team's own scheduler (cron, a CI schedule, a CronJob, Fullsend): it does what a person does on the dashboard (Pull PR comments, Request changes, Push to PR) for new human comments on a PR the team opted in (`pr_autofix` toggle plus the `qf-autofix` label on the PR), sharing that code through `qf_pr.py`. No workflow in `.github/workflows/` runs either path; there is no `pull_request_review.submitted` trigger in this repo.

### Skills

Skills are reusable, specialized units invoked by agents. Each skill lives in `skills/{name}/` and contains a `SKILL.md` defining its behavior. Key categories:

- **Config:** project-resolver (Step 0 for all commands)
- **Analysis:** lsp-tracer, feature-finder, pr-analyzer
- **Mapping:** requirement-mapper, scenario-builder, tier-classifier, test-strategy-resolver
- **Generation:** template-engine, std-generator, test-generator (unified, config-driven)
- **Stubs:** stub-generator (unified, config-driven)
- **Review:** stp-reviewer, std-reviewer, review-rules-extractor, persona-reviewer (one pass per reviewer persona the team keeps in its repo)
- **PR Fix Loop:** comment-classifier (classifies review comments for auto-fix routing)
- **Utility:** jira-parser, link-resolver, pii-sanitizer, output-validator, table-generator
- **Migration:** polarion-migration (Polarion export → triaged, team-approved STD stubs; its W2 agent is **polarion-triager**)

### MCP Server Integration

Configured in `~/.claude/.mcp.json` — four servers provide external data access:

- **mcp-atlassian** — Jira issue retrieval via API v3 (tools `mcp__mcp-atlassian__*`, uses API token auth)
- **github** — PR diffs and code search (runs via npx)
- **gitlab** — Repository browsing and MR data (runs via npx)
- **deepwiki** — AI-powered repository documentation and architecture analysis

Jira uses API token auth (email + token in env vars). GitHub uses `GITHUB_PERSONAL_ACCESS_TOKEN`. GitLab uses `GITLAB_PERSONAL_ACCESS_TOKEN`.

## Multi-Project Configuration

QualityFlow supports multiple projects through a directory-per-project config system.

### Config Structure

```
config/
  _schema.yaml                    # Validation rules
  _defaults.yaml                  # Shared defaults (all projects inherit)
  routing.yaml                    # Issue source → project routing (Jira prefixes + GitHub repos)
  layers.py, merge.py             # Repo config layers (.qualityflow/): discovery, trust boundary, deep merge
  projects/
    example/                      # Example project skeleton (copy for your project)
      project.yaml               # Identity, toggles, scope boundaries
      repositories.yaml          # Repos, orgs, build system, config_sources
      .qualityflow.example/      # Starter .qualityflow/ for a team's own repo
      components.yaml            # Component → package mappings
      jira.yaml                  # Jira instance config
      environment.yaml           # Platform requirements
      pii_exceptions.yaml        # PII allowlist
      coverage.yaml              # Coverage tracking config
      patterns/                  # Pattern detection rules
      reference/                 # Reference test files
      templates/                 # Code/document templates
```

### Config Loading Flow

Every command invokes the **project-resolver** skill as Step 0:

1. Parse input → detect source type (Jira or GitHub)
2. For Jira: extract prefix (e.g., `PROJ` from `PROJ-12345`) → match against `routes[].jira_prefixes`
3. For GitHub: extract `owner/repo` (e.g., `my-org/my-repo` from URL or short form) → match against `routes[].github_repos`
4. Read `config/routing.yaml` → resolve to project (e.g., `example`)
5. Load `config/_defaults.yaml` + `config/projects/example/project.yaml`
6. Merge the repo config layers (`.qualityflow/` in the repo checkouts) over the project dir
7. Merge feature toggles (project overrides defaults)
8. Return `project_context` with `config_dir`, `feature_toggles`, `issue_source`, identity

**Auto-discovery fallback:** When routing lookup fails and
`SOURCE_REPO_PATH` is set, the project-resolver scans the target repo
for language markers (`go.mod`, `pyproject.toml`, etc.) and test
conventions. It returns a synthesized `project_context` with
`config_dir: null` and `test_strategy: "auto"`. All downstream skills
check `config_dir` before reading tier config files.

Agents then read only the config files they need from `config_dir`.

An optional `outputs/{JIRA_ID}/repositories.overlay.yaml` scopes repositories
for a ticket: `only` selects configured types or names, `add` appends entries,
then `paths` overrides checkouts by repo name. Project resolution returns
`repositories` and `repositories_file` as the authoritative downstream source;
the runner scopes checkout environment variables and LSP bridges likewise.
No overlay preserves existing behavior. See config/README.md for the format.

**Repo config layers.** A `.qualityflow/` directory in a configured repo's
local checkout, at its root or in a child directory, holds config for the code
there and is read automatically (`config/layers.py`, `config/merge.py`).
Precedence, highest first: the ticket overlay, `.qualityflow/` dirs above the
run's target (deepest first; `resolve.py --target`, passed by `/stp-builder`,
`/generate-tests` and `/fix-pr`), the target repo's root, the other repo roots
in `repositories.yaml` `config_sources.order`, `config/projects/<project>/`,
`_defaults.yaml`. Mappings deep-merge, lists replace unless their items carry
`id`/`name`, `null` removes a key. A checkout is untrusted: a layer needs the
identity marker (`version: 1` + the routed `project_id`, else it is skipped),
may hold only the files and `project.yaml` keys `_schema.yaml` `config_layers`
allows (anything else, or an unknown key, is an error), and can turn
`pii_sanitization`, `repo_files_fetch`, `stp_review`, `std_review` on but never
off (`pr_autofix` is central-only). When a layer applies, `config_dir` is the
merged copy `outputs/{JIRA_ID}/config/<project>/`, the context gains
`config_layers`, `config_provenance` and `config_hash`, and
`outputs/{JIRA_ID}/config.resolved.yaml` records them (the dashboard's ticket
view shows them); with no `.qualityflow/` the context is unchanged. In
auto-discovery the `SOURCE_REPO_PATH` layers' `project.yaml` applies, printed
as `repo_layer` with exit code 3. Lint a repo's
layers with `uv run config/validate.py --repo <checkout>`; scaffold one with
`uv run onboard.py --scaffold-repo <checkout> --project-id <id>`. See
config/README.md "Repo config layers".

### Feature Toggles

| Toggle | Default | Effect when false |
|--------|---------|-------------------|
| `polarion` | false | Omit the `PLACEHOLDER` Polarion marker in stub-generator and test-generator. A scenario imported from Polarion lists its real id under its stub's `Markers:` either way |
| `unit_tests` | false | Informational only (no command or skill gates on this toggle) |
| `test_strategy` | `"auto"` | `"auto"`: detect language/framework from source repo. `"tier"`: use `tier*.yaml` configs for classification and code generation |
| `tier1_tests` | true | Block tier 1 test generation in `/generate-tests`, skip tier 1 stubs in `/std-builder`. Only applies when `test_strategy: "tier"`. Legacy — prefer `enabled` field in tier config |
| `tier2_tests` | true | Block tier 2 test generation in `/generate-tests`, skip tier 2 stubs in `/std-builder`. Only applies when `test_strategy: "tier"`. Legacy — prefer `enabled` field in tier config |
| `stp_generation` | true | Block `/stp-builder` with early exit |
| `std_generation` | true | Block `/std-builder` with early exit |
| `stp_review` | true | Block `/review-stp` with early exit, and skip the automatic review/refine chain in `/stp-builder` |
| `std_review` | true | Block `/review-std` with early exit, and skip the automatic review/refine chain in `/std-builder` |
| `lsp_analysis` | true | Skip regression-analyzer in STP pipeline, skip lsp-tracer/feature-finder in code generation |
| `pii_sanitization` | true | Skip pii-sanitizer invocation in document-formatter |
| `repo_files_fetch` | true | Skip project-resolver's repo-file fetch step, so `repo_rules` stays empty: the STP generator writes to QualityFlow's default wording rules instead of the team's own, and the STP/STD reviewers fall back to generic default rules (lower review confidence) |
| `polarion_lint` | false | Python stubs get no `# noqa: PID001` on their `def` lines. Set it true for a tests repo that runs the RedHatQE flake8 PolarionIds plugin (`enable-extensions = PID`), which fails every test without `@pytest.mark.polarion("PROJ-<n>")`, stubs included; `/review-std` then runs `validate_std.py --polarion-lint` |
| `pr_autofix` | false | `pipeline_runner.py review-loop` skips the team's PRs. When true, it addresses new review comments on a QualityFlow PR only once a person labels that PR `qf-autofix` |

### Review Rules Resolution

The review commands (`/review-stp`, `/review-std`) use the **review-rules-extractor** skill
to produce project-specific review rules automatically. The skill reads existing config files
(`project.yaml`, `components.yaml`, `tier1.yaml`, `tier2.yaml`, `patterns/tier1_patterns.yaml`)
and optionally scans locally available repositories to extract a complete `review_rules`
structure. A static `review_rules.yaml` is optional -- if present, its values override the
dynamically extracted rules.

### Adding a New Project

1. Create `config/projects/{name}/` with required YAML files
   (`/add-repo <org/repo> --type primary|tier2|design_docs|additional` writes a
   repo's full `repositories.yaml` entry, including the `local_path_env` the
   analysis steps need to find its checkout)
2. Add route(s) in `config/routing.yaml`
3. Set `feature_toggles` to enable/disable capabilities
4. Deploy: `uv run deploy.py --target both`

Review rules are extracted automatically from the config files at review time. Optionally
create a `review_rules.yaml` to override specific values (e.g., `internal_to_user_mappings`,
`layered_product` scope).

## Source of Truth for Resources

The `agents/`, `commands/`, and `skills/` directories are the **source of truth** for all agents, commands, skills, and slash commands. The `config/` directory is the **source of truth** for project configuration. The `.claude/` and `.cursor/` directories are deployment targets — they contain copies produced by `deploy.py`.

When asked to edit agents, commands, or skills, always make changes in `agents/`, `commands/`, or `skills/`.
When asked to edit project config, always make changes in `config/`.
Never edit files under `.claude/` or `.cursor/` unless the user explicitly provides the exact path.

## Changelog

`CHANGELOG.md` is what the dashboard's What's new page and pop-up show. A change
users will notice adds a line under the newest `## YYYY-MM-DD: Title` entry, or a
new entry once that one is released, in plain words: what is different for them,
never how it was built. No team, ticket or product names.

## Key Conventions

### Test Tier Classification (Tier Mode)

When `test_strategy: "tier"`, tiers are defined by the project's `tier*.yaml` config files.
Each tier config specifies its own language, framework, and scope. Teams can define any
number of tiers (tier1.yaml, tier2.yaml, tier3.yaml, etc.) using the `tier.yaml.example` template.

A tier config with `enabled: false` still labels STP and STD scenarios, but generates
nothing unless another, enabled config takes the same tier: stub-generator and
test-generator skip its scenarios, and the STD review does not count them as missing
stubs (`validate_std.py --config-dir`). A Python tier's `markers` (e.g. `tier3`) are
carried onto its stubs and tests as pytest markers.

Unit Tests are always available as a built-in tier (developer-responsibility, not auto-generated).

### Auto Mode (Detection-Driven)

When `test_strategy: "auto"` (or when project-resolver auto-detects an
unconfigured project), QualityFlow uses detection-driven routing instead
of tier classification:

- The **test-strategy-resolver** skill scans the source repository to
  detect language, framework, and conventions
- Scenarios use descriptive labels ("unit", "functional", "integration",
  "e2e") instead of tier numbers — unless `project.yaml` defines
  `scenario_tiers`, in which case tier-classifier gives each a tier
  (labels only; code generation stays auto, and the STD counts them in
  `tier_counts`). Tiers and test types are in the scenario tiers file and the
  STD, never in the STP; a tier's `marker` (e.g. `tier3`) is carried onto its stubs and tests
  as a pytest marker
- Code generators read framework and imports from `code_generation_config`
  in the STD YAML, not from `tier*.yaml` configs
- STD scenarios carry no pattern metadata and none of the Ginkgo-only
  sections (`variables`, `test_structure`, `code_structure`); std-generator
  adds those in tier mode only, the Ginkgo ones for `ginkgo-v2` tiers
- `config_dir: null` is the universal signal to all downstream skills
  that they're in auto-discovery mode

### Coverage Deduplication

The regression-analyzer produces an `existing_test_coverage` section that
maps symbols to their existing test functions — from LSP references, and from
a text search of the tests repo checkout (Jira key, feature terms, markers) that
works for any language; a hit counts only when the test asserts the behaviour.
With no checkout it records `existing_coverage_check: skipped (<reason>)` and
the STP says the duplicate check did not run. The stp-generator uses
this to tag requirements with `coverage_status` (Section III carries
`[PARTIAL_COVERAGE]` / `[EXISTING_COVERAGE]` after the scenario id):

| Status | Meaning | STP/STD behavior |
|--------|---------|------------------|
| `NEW` | No existing tests cover this behavior | Generate scenario normally |
| `PARTIAL_COVERAGE` | Some aspects covered, gaps remain | Generate scenario for uncovered gap only |
| `EXISTING_COVERAGE` | Fully covered by existing tests | Show in STP Section III as informational; skip stub/test generation |

When `coverage_status` is absent, treat it as `NEW` (backward compatible).

An EXISTING/PARTIAL_COVERAGE claim names its test in `covered_by`; `validate_std.py`
fails a claim whose test is not in the checkouts (`coverage.claims_exist`), so a
scenario is never skipped on the strength of a test that does not exist.

**Measured coverage overrides this.** The table above is driven by static
analysis: a symbol counts as covered because a test function *references* it.
When the pipeline runs on a pull request, the **pr-analyzer** skill measures
which added lines are actually executed (from the PR's coverage check run, a
local coverage profile, or CoverPort) and emits a `coverage_gaps` block. A
symbol whose changed lines measure as unhit is downgraded from
`EXISTING_COVERAGE` to `PARTIAL_COVERAGE`, and its scenarios carry
`coverage_targets` naming the `file:lines` they must make execute. See
**scenario-builder** for the override rule. Set `COVERAGE_MODE=off` to disable.

### Output File Naming

**Pipeline artifacts** (intermediate, cleaned up post-pipeline):

```
outputs/
└── {JIRA_ID}/
    ├── stp/
    │   ├── {JIRA_ID}_test_plan.md
    │   ├── {JIRA_ID}_scenario_tiers.yaml (tier of each scenario, why, and notes for the STD)
    │   └── {JIRA_ID}_stakeholders.yaml   (people to review/sign off, Section IV)
    ├── reviews/
    │   ├── {JIRA_ID}_stp_review.md
    │   └── {JIRA_ID}_std_review.md
    ├── std/
    │   ├── {JIRA_ID}_test_description.yaml
    │   └── {language}-tests/           (one dir per tier language)
    │       └── {feature}_stubs{ext}
    └── {language}-tests/
        └── summary.yaml                (metadata only)
```

**Co-located test files** (final, placed in source package directories):

```
{target_test_directory}/
├── qf_{feature}_test.go                (Go, co-located with production code)
└── test_qf_{feature}.py                (Python)
```

The `qf_` marker distinguishes QF-generated tests from hand-written and
FS-generated tests. It goes after whatever the language's test discovery
needs at the start of the name (`test_file_prefix` in `config/_defaults.yaml`):
go test only needs the `_test.go` suffix, while pytest's default `python_files`
is `test_*.py *_test.py`. A `qf_{feature}.py` or `qf_test_{feature}.py` is
collected only when named on the command line, so the tests repo's CI never
runs it, and Push to PR refuses it. Find QF tests with
`find . -name 'qf_*_test.go' -o -name 'test_qf_*.py'`.

`/generate-tests` writes each test into the tests repo checkout at its
repo-relative `target_path` and keeps a copy in
`outputs/{JIRA_ID}/{language}-tests/`, whose `summary.yaml` records
`target_path` per file. With no checkout it stops; it never generates against a
guessed suite.

### PSE Format for Test Docstrings

All generated test stubs use Preconditions/Steps/Expected documentation,
prefixed with the test's own STP reference — or `Jira:` when the STD has no
STP. It is repeated per test, since tests move between modules. A case
migrated from Polarion links its own requirement's Jira and lists
`polarion("{its Polarion id}")` under `Markers:`. It is never a live
`@pytest.mark.polarion` on a stub: a repo's sync job can mark the case
Automated from a merged marker line, and a stub is not automated (the
migration's `package` step renders a team's own form):

```
STP: https://.../PROJ-12345_test_plan.md
Preconditions:
  - Running resource with a configured network namespace
Steps:
  1. Create a network interface spec
  2. Call the attach API
Expected:
  - Interface is attached and traffic flows
```

### PII Sanitization Rules

- Customer names → `<customer>`, `Example Corp`
- IP addresses → RFC 5737 examples (192.0.2.0/24)
- Hostnames → Generic names (worker-node-1, test-host)
- Domains → example.com

### Pattern Libraries

Generated tests use project-specific pattern libraries for idiomatic code:

- Per-tier pattern files: `config/projects/{project}/patterns/tier{N}_patterns.yaml`

Intended guidance: fresh LSP patterns (from regression-analyzer) should take priority over historical patterns. This precedence is advisory — it is not currently enforced by a mechanism.

### STP Document Structure

STPs follow a project-specific template at `config/projects/{project}/templates/stp/stp-template.md` with four sections:

- Section I: Motivation & Requirements Review (requirement review checklist, known limitations, technology review)
- Section II: Software Test Plan (scope, goals, strategy, environment, risks)
- Section III: Test Scenarios & Traceability (requirements-to-tests mapping, bullet-based format)
- Section IV: Sign-off & Approval

The STP uses checkbox-based and bullet-list formats (not tables) for most sections.
Section III uses a bullet-based format: `- **[Jira-ID]** — requirement summary` with indented test scenario and priority.

A scenario is one sentence: the action and what passes it. It carries no tier, test
type, steps or details (stp-generator Rule J). The tier and the reason for it are in
`{JIRA_ID}_scenario_tiers.yaml`, and so is test design a reviewer asks for
(`std_notes`), which std-orchestrator carries into the STD. STPs written by hand, or
before that file existed, may still carry inline tags; std-orchestrator reads them.

### Two-Phase Test Generation with Review

Phase 1 (Design): `/stp-builder` produces the STP and
auto-chains `/review-stp` — automated QE review (7 dimensions
including rule compliance, requirement coverage, and scenario
quality) — plus `/refine-stp --address-findings` when the review
has critical or major findings, so a single invocation ends with a reviewed
STP. The review remains a separate command with its own
artifact and verdict; chaining changes when it runs, not what
it is. `/std-builder` produces STD YAML + stub files with
`PendingIt()` (Go) or `__test__ = False` (Python), then
auto-chains `/review-std` — automated review (6 dimensions
including STP-STD traceability, pattern correctness, and code
generation readiness) — plus `/refine-std --address-findings` when the
review has critical or major findings, mirroring the STP chain. Stub files use the `_stubs` suffix
(`_stubs_test.go` for Go, `test_*_stubs.py` for Python) and
are written to `outputs/{JIRA_ID}/std/`.

Phase 2 (Implementation): `/generate-tests` fills in working
test bodies inside a checkout of the team's tests repo, from the product
interface each scenario drives (read in the product checkout first, from the
files `repo_context.py product` lists per scenario, and recorded as
`product_refs`), using only the
fixtures, helpers and markers that suite really has (never a `conftest.py`
that redefines one, never faked utilities, never a test that passes without
touching the product: a scenario it cannot implement is listed under
`not_implemented` and its stub stays pending, never a fixture that needs
`request.param` left unparametrized, never a team's test class imported, never a team's own file listed as output). It then collects (pytest, via
the checkout's `.venv`, else `uv run` when the repo has `uv.lock`) or compiles
(`go vet`, `go test -c`, which never runs TestMain) them there and records `verification: passed|failed|skipped` on the
`codegen` phase. The phase completes either way; anything but `passed` leaves
it unverified, and the dashboard labels code generation experimental until it
passes. Collection is the limit of that check: no generated test is run.
The language and framework are determined by project config.
Implementations are written to separate directories
(`outputs/{JIRA_ID}/{language}-tests/`, plus the checkout),
so Phase 1 stubs are preserved for reference.

### Automated Review System

Review commands (`/review-stp`, `/review-std`) perform semantic
QE review — evaluating content quality, accuracy, and
completeness rather than structural validation (which
output-validator already handles). Reviews produce structured
reports with verdicts:

| Verdict | Meaning |
|---------|---------|
| `APPROVED` | 0 critical, 0 major findings |
| `APPROVED_WITH_FINDINGS` | 0 critical, 1+ major/minor findings |
| `NEEDS_REVISION` | 1+ critical findings |

Review reports are saved to `outputs/{JIRA_ID}/reviews/`.

**Reviewer personas (optional).** A team keeps personas (a product manager, a
developer, a QE lead) as markdown files in its own repo. With `review_personas`
set in `project.yaml`, each review also runs one pass per persona through the
**persona-reviewer** skill and the report gains a `## Persona Reviews` section.
A persona's defects count toward the verdict and are fixed by refine; what only
a named person can settle (a decision, a sign-off) is listed as waiting on a
person, counted nowhere and never edited for. Off unless configured, central
config only; QualityFlow ships no persona. See `config/README.md`.

## Configuration Documentation

The file `config/README.md` documents the multi-project configuration system
(directory structure, YAML file reference, feature toggles, adding new
projects). Keep it in sync with the actual configuration:

- When adding, removing, or renaming YAML files under `config/` or
  `config/projects/`, update `config/README.md` to reflect the change.
- When adding or changing feature toggles in `_defaults.yaml` or any
  `project.yaml`, update the Feature Toggles Reference table in
  `config/README.md`.
- When changing the config loading flow (project-resolver skill, routing
  logic, defaults merging), update the relevant sections in
  `config/README.md`.
- When adding a new project under `config/projects/`, verify the
  step-by-step guide in `config/README.md` is still accurate.
### Model policy

`model_policy` in `_defaults.yaml` (opt-in per-tier models, a `max_cost_usd`
warning per run) is documented in `config/README.md`.
