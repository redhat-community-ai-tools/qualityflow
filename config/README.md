# QualityFlow Configuration Guide

This directory contains the multi-project configuration system for QualityFlow.
Each project gets its own subdirectory under `projects/` with YAML files that
control every aspect of test plan generation, test code generation, and
pipeline behavior.

## How Config Loading Works

Every QualityFlow command (`/stp-builder`, `/std-builder`, `/generate-tests`)
invokes the **project-resolver** skill as Step 0:

1. Parse the Jira ID to extract the prefix (e.g., `MYPROJ` from `MYPROJ-123`)
2. Look up the prefix in `routing.yaml` to find the project (e.g., `example`)
3. Load `_defaults.yaml` (shared defaults for all projects)
4. Load `projects/<project>/project.yaml` (project-specific overrides)
5. Merge the repo config layers (`.qualityflow/` directories in the repo
   checkouts, see [Repo config layers](#repo-config-layers-qualityflow)) over
   the project dir; with none, nothing changes
6. Merge feature toggles (project values override defaults)
7. Return `project_context` with `config_dir`, `feature_toggles`, and identity

Agents then read only the config files they need from the resolved `config_dir`.

## Directory Structure

```text
config/
  _schema.yaml                          # Validation rules for project configs
  _defaults.yaml                        # Shared defaults (all projects inherit)
  routing.yaml                          # Jira prefix -> project routing
  layers.py                             # Repo config layers: discovery + trust boundary
  merge.py                              # Deep merge of config layers
  projects/
    example/                            # Example project (copy for your own)
      project.yaml                      # Identity, toggles, scope boundaries
      repositories.yaml                 # Repos, orgs, build system, config_sources
      .qualityflow.example/             # Starter .qualityflow/ for a team's repo
      components.yaml                   # Component -> package mappings
      jira.yaml                         # Jira instance config
      environment.yaml                  # Platform requirements
      pii_exceptions.yaml               # PII allowlist
      coverage.yaml                     # Coverage tracking config
      patterns/                         # Pattern detection rules
        tier{N}_patterns.yaml            # Per-tier code patterns
      reference/                        # Reference test files
      templates/                        # Code/document templates
        stp/                            # STP document templates
        std/                            # STD YAML templates
```

## Adding a New Project

### Step 1: Copy the example skeleton

```bash
cp -r config/projects/example config/projects/<name>
```

### Step 2: Add routes in `routing.yaml`

Add a route that maps your Jira prefixes (and GitHub repos, if any) to your project:

```yaml
routes:
  - project: "<name>"
    jira_prefixes: ["MYPROJ", "MYBUGS"]
```

### Step 3: Edit the YAML files

Update each file with your project's real values. The required files are:

| File | Purpose |
|------|---------|
| `project.yaml` | Core identity, feature toggles, scope boundaries |
| `repositories.yaml` | Repository locations and build configuration |
| `components.yaml` | Component-to-package mappings for code analysis |
| `jira.yaml` or `github.yaml` | Issue source config — at least one of the two is required. `jira.yaml`: Jira instance URL, prefixes, custom fields. `github.yaml`: GitHub label mappings (free-form) |
| `environment.yaml` | Platform, cluster requirements |
| `pii_exceptions.yaml` | Allowed names and vendor replacements |

### Step 4: Create optional files based on feature toggles

| File | Required when |
|------|---------------|
| `tier*.yaml` (one per tier) | `test_strategy: "tier"`. Copy `tier.yaml.example` for each tier your project defines |
| `code_generation_config.yaml` | `test_strategy: "tier"` with custom code gen settings |
| `coverage.yaml` | Coverage tracking is needed, or coverage-gap driven test planning is wanted on PRs |

### Step 5: Add optional directories

These directories are optional but recommended:

- `patterns/` -- Pattern YAML files for code generation
- `reference/` -- Example test files the generators learn from
- `templates/` -- STP/STD/test file templates
- `polarion-migration/` -- Only for a team migrating off Polarion; see below

### Step 6: Deploy and test

```bash
uv run deploy.py --target both
# Then run a command against a Jira ID with your new prefix
```

## File Reference

### routing.yaml

Maps Jira issue prefixes to project directories.

```yaml
routes:
  - project: "example"           # Directory name under projects/
    jira_prefixes: ["MYPROJ"]    # Jira prefixes to match
    github_repos: ["my-org/my-repo"]  # optional: GitHub issues from these repos

default_project: null        # null = fail on unknown prefix
                             # Set to a project ID for fallback
```

Multiple prefixes can route to the same project (e.g., if your team uses
multiple Jira boards).

### project.yaml

Core identity and behavior configuration.

```yaml
project_id: "example"                           # Must match directory name
display_name: "My Project"                      # Human-readable name
description: "Example project for QualityFlow"
```

**feature_toggles** -- Override defaults from `_defaults.yaml`:

```yaml
feature_toggles:
  test_strategy: "auto"     # "auto" or "tier"
  # Per-tier enable/disable is controlled by the `enabled` field in each tier*.yaml
```

See [Feature Toggles Reference](#feature-toggles-reference) for all toggles.

**versioning** -- Product and platform version strings used in STP documents:

```yaml
versioning:
  product_name: "My Product"
  platform_name: "Kubernetes"
  current_version: "1.0"
```

**stp_document** -- The first line of every generated STP (default `Test Plan`);
set it to your template's own header:

```yaml
stp_document:
  header: "My Project Test plan"
```

**scenario_tiers** (optional, auto mode) -- Classify scenarios by your team's
tiers instead of auto mode's test types (`functional`, `e2e`, ...). The tier and
the reason for it are in `{JIRA_ID}_scenario_tiers.yaml` beside the STP (the STP
names none), and from there in the STD. Labels only: stubs and tests are still generated from the auto-detected
framework, and the STD counts scenarios in `tier_counts` instead of per-type
counts. tier-classifier decides by each `description` (and by
`repo_rules.testing_tiers` when fetched); a `marker` is listed in the stub and
becomes a `@pytest.mark.{marker}` decorator in the generated test.

```yaml
scenario_tiers:
  - tier: "Tier 1"
    description: "Single feature in isolation"
  - tier: "Tier 2"
    description: "Complete user workflows, multi-feature integration, upgrades"
  - tier: "Tier 3"
    description: "High execution cost: Windows guests, scale, soak"
    marker: "tier3"
```

**pr_review_bots** (optional) -- GitHub logins of the review bots on your
design-docs repo. Without it, bot comments are ignored everywhere. With it, the
PR review loop and the dashboard's Pull PR comments also take the bot's line
comments as reviewer notes, and the loop answers each of its threads: fixed,
kept for the STD, or not changed and why.

People see the PR when the bot is done with it: QualityFlow opens an STP's PR as
a draft. The dashboard shows what the bot left and warns on Ask for review until
nothing is open (`pipeline_runner.py pr-check` on the command line); asking
people marks the PR ready. Its Fix comments button runs the loop described here
for one ticket, as the person who clicked, with `pr_autofix` off too. With `pr_autofix` on as well, the loop does all of it
and marks the PR ready once the bot reviewed the latest commit and has no open
comment. A bot on a free plan
runs out of reviews (CodeRabbit: from one an hour, per person opening PRs), and
does not come back by itself. The loop reads when the next one is free from the
bot's own message, asks again then (`@coderabbitai review`), and does the same
when the bot paused or skips drafts. After 10 rounds on the bot's findings alone,
or three requests it did not react to, the PR is marked ready anyway and says so.
A person can mark it ready at any time; the loop then lets go of it. The request
and "available in N minutes" wording are CodeRabbit's; another bot is answered,
but may need its own.

```yaml
pr_review_bots: ["coderabbitai[bot]"]
```

**stub_marks** (optional) -- pytest marks every Python STD stub carries as a
real decorator, for a tests repo that marks its not-yet-automated (docstring-only)
tests, e.g. `@pytest.mark.manual`. The tests repo must register each mark (a stub
module is imported at collection, so an unregistered mark fails under
`--strict-markers`). `/generate-tests` leaves them off the implemented test.

```yaml
stub_marks: [manual]
```

**review_personas** (optional) -- Reviewer personas: the points of view a team
wants a document read from (a product manager, a developer, a QE lead), kept as
plain markdown files in the team's own repo so its people's AI reviewers and
QualityFlow's review use the same files. For each name listed, `/review-stp` or
`/review-std` runs one more review pass with that persona's file (the
**persona-reviewer** skill) and adds a section for it to the review report.

```yaml
review_personas:
  stp: [requirements, developer, product-manager]
  std: [developer]
```

- Each name needs a `repo_files` entry `review_persona_<name>` in
  `repositories.yaml`, with a `repo` that file declares and a `path`; a name
  without one fails validation. A persona file takes no `fallback`: it is
  fetched from its repo's default branch, or the persona does not run. QualityFlow ships no
  persona, only a short example to copy:
  `templates/review-persona.example.md`.
- A file every persona shares (the report format they write in, the team's
  severity levels) is a `repo_files` entry marked `applies_to: [personas]`.
- A list of names is one stage: the personas do not depend on each other and
  can run at the same time. When some personas build on what others found (a
  product manager deciding on the defects a requirements persona filed), write
  stages, a list of lists: each stage is given the reports of the stages
  before it.

  ```yaml
  review_personas:
    stp:
      - [requirements, developer]
      - [product-manager]
  ```
- A persona's **defects** count toward the verdict like any finding, tagged with
  the persona, and Request changes (`--address-findings`) fixes the critical and
  major ones. What only a named person can settle, an empty sign-off line or a
  decision, is listed as **waiting on a person**, whatever rank the team's files
  give it: it is not counted, does not change the verdict, and is never fixed by
  an edit. A finding whose fix would choose the answer to one of those items is
  left open too, counted, until the person answers. A sign-off line that is
  missing, or filled with `Agreed` or `TBD`, is a defect. A persona that only
  asks for decisions, never files defects, counts nothing: all of its rows wait
  on a person.
- A persona often leaves some checks to another persona. Configure the ones it
  names, or those checks are not made: nothing in the report points them out.
- The passes run wherever the review runs, including the review `/stp-builder`
  and `/std-builder` chain, and not in the PR fix loop (`/fix-pr`). A re-review
  inside refine re-runs only the personas whose defects were edited for; before
  refine records its verdict, every other persona reads the edited document
  once, so a recorded verdict never rests on a reading from before the edit.
- The dashboard's approve card shows, next to the verdict, how many items are
  waiting on a person, how many personas did not run, and how many ran without
  an input they need (a persona often stops there and reports nothing).
- Persona files are fetched for a review or a refine only, and only the personas
  listed for that document: a generation run does not load them.
- Off unless set: with no `review_personas` a review is exactly what it was.
  Each pass is one more model call and shows in the run's cost.
- Central config only: a repo config layer may not set it, since it decides how
  many model calls every review makes. Needs `repo_files_fetch: true`.

**stakeholders** (optional) -- People every STP of this project lists for
review and sign-off, beside the ones from Jira (assignee, QA contact, reporter,
watchers, component leads) and the design-docs repo's CODEOWNERS. stp-generator
writes them all to `outputs/{JIRA_ID}/stp/{JIRA_ID}_stakeholders.yaml` and fills
Section IV from it; `role` is the Section IV line an entry fills (e.g. `QE Lead`),
`github` its handle. The sign-off itself stays a `[Name/Date]` placeholder.

```yaml
stakeholders:
  default_reviewers:
    - {name: "Jane Smith", github: "jsmith", role: "QE"}
  default_approvers:
    - {name: "Sam Lee", github: "samlee", role: "QE Lead"}
```

**time_saved** -- Per-team calibration for the dashboard's "Time Saved"
estimate. Any subset overrides the shared defaults in `_defaults.yaml`; unset
keys inherit. These are assumptions about by-hand authoring effort, not measured
numbers -- set them to what an STP / scenario / test actually costs your team.

```yaml
time_saved:
  hours_per_stp: 2.0        # per generated STP
  hours_per_scenario: 0.5   # per STD scenario (when the STD carries scenario metadata)
  hours_per_std: 1.5        # flat per-STD fallback when a doc has no scenario metadata
  minutes_per_test: 20      # per generated test
```

Resolution precedence per coefficient: `project.yaml time_saved` >
`_defaults.yaml time_saved` > `QF_HOURS_PER_*` / `QF_MINUTES_PER_TEST` env var >
built-in default. The env vars remain a deployment-level fallback for keys set
in neither config file.

**review_sla** -- Thresholds for the dashboard's review-cycle watch
(`GET /api/metrics/review-cycle`, the Command Center "Review cycle" tile and
the Slack nudges). The poller derives, for every open PR in the project's
`primary_repo` (or the `watch_repos` list when set), which side the ball is on;
a PR breaches when it has been in that state longer than the threshold below.
`additional_repos` are not polled — they are usually upstream repos whose PRs
are not the team's to review. Any subset overrides `_defaults.yaml`; unset keys
inherit. Draft and approved PRs are tracked but never nudged; PRs authored by a
bot (`…[bot]`) or an `ignore_logins` entry are skipped entirely.

```yaml
review_sla:
  enabled: true             # false = do not poll this project (the example template sets this)
  reviewer_hours: 24        # waiting_reviewer -- nobody has (re-)reviewed
  author_hours: 48          # waiting_author -- changes requested, no response
  ack_hours: 24             # waiting_ack -- author answered, nobody followed up
  stale_days: 5             # no activity of any kind for this long
  renudge_hours: 24         # minimum gap between nudges for the same PR
  ignore_logins: []         # service accounts (anything ending in "[bot]" is ignored already)
  slack_users: {}           # github_login -> Slack member id, for @mentions
  watch_repos: []           # org/repo list to poll; empty = primary_repo only
```

Resolution precedence per key: `project.yaml review_sla` >
`_defaults.yaml review_sla` > built-in default. Polling needs a GitHub token
(`GITHUB_PERSONAL_ACCESS_TOKEN` / `GITHUB_TOKEN`); without one the loop logs
once at startup and the endpoint reports `{"available": false}`. The poll
interval is `QF_REVIEW_POLL_INTERVAL` seconds (default 600). A PR that leaves the open
list is kept for 30 days as a completed cycle (`merged`/`closed`) so the medians
cover finished reviews, not only the live queue; a Monday-morning Slack digest
per project summarises it (`QF_REVIEW_DIGEST=off` to silence).

**scope_boundaries** -- Define what is in/out of scope for this project:

```yaml
scope_boundaries:
  validation_gate: "Does this test exercise our project's code?"
  testing_levels:
    reject:
      - level: "Platform"
        description: "Core platform features not owned by this team"
    accept:
      - level: "Project"
        description: "Features owned and maintained by this team"
```


### Per-ticket repository overlay

Create `outputs/PROJ-12345/repositories.overlay.yaml` to scope one ticket.
`outputs/` is gitignored; shared config and environment variables are unchanged.

```yaml
only: [primary]                 # configured repo types or repository names
add:                           # appended after filtering, same entry shape
  - name: my-fork
    org: my-org
    full_name: my-org/my-fork
    url: https://github.com/my-org/my-fork
    local_path_env: MY_FORK_REPO_PATH
    default_branch: main
paths:                         # repository name -> local checkout
  my-fork: /tmp/my-fork
```

All keys are optional. `only` accepts `primary`, `tier2`, `design_docs`,
`additional`, their config keys, or exact repo names; an empty list excludes
all configured repos. `add` appends to `additional_repos` after filtering.
`paths` applies last to retained/added repos, taking precedence over their
`local_path_env`; relative paths are relative to the run's working directory.
Without an overlay, behavior is unchanged.

Project resolution returns the authoritative `project_context.repositories`
and a ticket-local `repositories.resolved.yaml` filename for downstream tools.
Analysis, repo-file fetching and generation use only that list. The pipeline
runner restricts checkout environment variables and LSP bridges to the same
list for this run, without changing the parent process environment.

### Repo config layers (.qualityflow/)

A team can keep QualityFlow config in its own repos, next to the tests and test
plans it describes, and review it there. A `.qualityflow/` directory at the
root of a configured repo's local checkout (the directory its `local_path_env`
names) configures that repo; one in a child directory (`tests/.qualityflow/`,
`tests/e2e/.qualityflow/`) configures the code under it. They are read
automatically; there is no toggle. `config/layers.py` finds and checks them,
`config/merge.py` merges them.

```text
<repo>/.qualityflow/
  project.yaml                  # required: version: 1, project_id, then overrides
  components.yaml  environment.yaml  coverage.yaml  review_rules.yaml
  code_generation_config.yaml  tier*.yaml  patterns/*.yaml
  repositories.yaml             # additional_repos only: context repos (below)
  templates/**  reference/**    # copied whole
  README.md                     # for the repo's readers; never loaded
```

`uv run onboard.py --scaffold-repo <checkout> --project-id <id>` writes a starter
one (from `projects/example/.qualityflow.example/`).

**Precedence**, highest first:

| # | Layer |
|---|-------|
| 1 | `outputs/{JIRA_ID}/repositories.overlay.yaml` (which repos and checkouts; above) |
| 2 | `.qualityflow/` in each ancestor of the target path, deepest first |
| 3 | `.qualityflow/` at the root of the target's repo |
| 4 | `.qualityflow/` at the root of the other repos, in `config_sources.order` |
| 5 | `config/projects/<project>/` |
| 6 | `config/_defaults.yaml` |

The target is what the run works on: `/stp-builder` passes the design-docs
repo's `stps/` tree, `/generate-tests` the STD's `target_test_directory` in the
tests repo, `/fix-pr` the PR's changed documents (`resolve.py --target`).
Without a target only the repo roots apply.

**A ticket's `stps/` folder.** A design-docs repo can keep one layer per team
or SIG, `stps/<folder>/.qualityflow/`, next to that team's STPs. For a project
with a `design_docs_repo`, `resolve.py` finds the ticket's folder (first found:
`/stp-builder --folder <name>`, the folder recorded in pipeline state as
`stp_folder`, the imported STP's path, the ticket's PR, the `stps/` subfolder
named after the STP's Owning SIG) and, when the caller passes no target or the
`/stp-builder` one, targets `stps/<folder>`. So the folder's layer applies to
the STP run and to every later step (STD, reviews, refines), which pass the
Jira ID alone. It records the folder in pipeline state, prints
`config: stps/<folder> (from <source>)`, and with no folder known says that no
folder's layer applies. The dashboard shows the folder on the ticket, with a
Set/Change control; Push to PR defaults to it. Changing it changes the next
run's config (and its `config_hash`).

**`config_sources`** in `repositories.yaml` (all optional; the example project
shows the defaults):

```yaml
config_sources:
  order: [primary_repo, tier2_repo, design_docs_repo, additional_repos]  # layer 4, highest first
  nested: true            # false: repo roots only
  exclude: []             # repos whose .qualityflow/ never applies (key, type or name)
  allow_sensitive: []     # [pii_exceptions.yaml]: let a layer set PII exceptions
  layer_repo_orgs: []     # orgs a layer may add context repos from, beyond the central repos' own
  allow_ref_from_layers: false  # true: a layer's context repo may pin ref/branch
```

A repo without a local checkout contributes nothing.

**Merge rules.** Mappings merge key by key, the higher layer winning; scalars
replace; lists replace, except lists whose items are all mappings with an `id`
(else all with a `name`), which merge item by item (a matching item
deep-merges, a new one is appended). A list key can say
`{merge: append, value: [...]}` or `{merge: replace, value: [...]}` instead.
`null` removes the key, so it reads as unset. Each layer is checked before the
merge and the merged config is validated like a project dir after it.

**Nested layers join.** A layer in a child directory (`stps/sig-network/.qualityflow/`)
supplements the layers below it: a list of plain values (strings, numbers, such
as a tier's `reference_tests` or `stub_marks`) keeps their items and adds its
own new ones, instead of replacing the list. Everything else merges as above:
keyed lists by `id`/`name`, other lists of mappings replace, and a
`{merge: replace, value: [...]}` directive still empties or replaces one list.
The repo's root layer chooses for all its nested layers with `nested_layers`
in its `project.yaml`: `join` (the default) or `override` (their lists replace,
as between the other layers). A repo root over the central config always
replaces. `config_layers` records each nested layer's mode as `lists`.

**Trust boundary.** A checkout can be a fork or a PR branch, so a layer can
change only what `_schema.yaml` `config_layers` lists:

- **Identity marker.** `project.yaml` must hold `version: 1` and the
  `project_id` the layer configures. A layer for another project is skipped
  with a warning (`status: skipped_mismatch`); a layer without the marker is an
  error.
- **Files.** Only the files above. Anything else is an error, including
  `jira.yaml` (its instance URL is where each person's Jira token goes),
  `github.yaml` and `polarion-migration/`; `pii_exceptions.yaml` only with the
  central `allow_sensitive` opt-in.
- **Context repos.** A layer's `repositories.yaml` may hold `additional_repos`
  and nothing else: `primary_repo` and `tier2_repo` (where generated tests
  land), `design_docs_repo`, `repo_files`, `config_sources` and the rest stay
  central, so a checked-in file never redirects a run. Each entry needs a
  `name` and an `https` `url` on a `layer_repos.hosts` host, whose org one of
  the central repos already uses or `config_sources.layer_repo_orgs` lists. It
  may add `org`, `full_name` (both must match the url), `default_branch`,
  `language`, `description` and a `local_path_env` named `*_REPO_PATH` that is
  not another repo's checkout. No `local_path` or credentials; `ref`/`branch`
  only with `allow_ref_from_layers: true`. Entries are appended by name, at any
  depth: re-declaring a known repo is fine, naming a different repo the same is
  an error. Provenance records each added repo
  (`repositories.yaml:additional_repos.<name>`), and the ticket overlay applies
  over them. The repo-aware steps open a context repo through its
  `local_path_env` checkout like any other; the dashboard's checkout sync clones
  only the central repos.
- **Keys.** A layer's `project.yaml` may set `description`, `feature_toggles`, `versioning`,
  `stp_document`, `scope_boundaries`, `scenario_tiers`, `stub_marks`,
  `sig_mappings`, `decorator_mappings`, and (a repo-root layer only)
  `nested_layers`; `display_name`, `review_sla`,
  `model_policy`, `stakeholders`, `review_personas`, `pr_review_bots` and anything else are errors. In the other
  files a top-level key must be in the file's `_schema.yaml` spec or already in
  the central file; a toggle must exist in `_defaults.yaml` or the central
  `project.yaml`. A typo fails the run, naming the file and layer.
  `pr_autofix` (the review loop pushing to PRs unattended) is central-only.
- **Ratchet.** `pii_sanitization`, `repo_files_fetch`, `stp_review` and
  `std_review` can be turned on by a layer, never off: a `false` over a central
  `true` is ignored with a warning.
- **Data only.** Symlinks inside a `.qualityflow/` are errors, and it must lie
  inside its checkout; nothing in a layer is ever run.

**What a run sees.** When a layer applies, `project_context.config_dir` is a
merged copy at `outputs/{JIRA_ID}/config/<project>/`, so agents read the merged
files where they always read config, and the context gains `config_layers`,
`config_provenance` (which layer set each overridden key) and `config_hash`.
`outputs/{JIRA_ID}/config.resolved.yaml` holds all of it, and pipeline-state's
`complete-phase` records the hash on the phase, so a re-run after a repo config
change shows a different hash. The dashboard's ticket view shows which layers
applied and the layer each overridden setting came from, with any warnings.
Its project settings (**Configuration**) show every file and key the same way,
for the layers a ticket's runs reach or the repo roots: the central value, each
layer over it, and what each overrides. There the central values a layer could
also set are editable (re-validated before they are written); a layer's values
link to their file in its repo; what only the central config may set is locked.
Where the dashboard's config dir is not where the config lives (a deployment
whose config is baked into its image), `QF_CONFIG_PR_REPO` makes every config
change made in the dashboard a commit on a reviewed PR in that repo instead
(deploy/README.md lists the settings): nothing changes until it merges and the
dashboard is redeployed.
Without any `.qualityflow/`, `project_context` is exactly as before.

**Auto-discovery** (no route, `config_dir: null`) reads the `.qualityflow/`
layers in `SOURCE_REPO_PATH` too. With no central project to check against, the
shallowest layer's `project_id` names the project and a layer declaring another
is skipped. Only `project.yaml` applies, over the auto-discovery toggles with
the same ratchet: `resolve.py` prints it as `repo_layer` with exit code 3, and
the auto-discovery flow lays it over the context it synthesizes.

**Checking a repo.** `uv run config/validate.py --repo <checkout>` checks every
`.qualityflow/` in it the way a run loads it, against the central project its
marker names (or the schema alone when this config has no such project), so a
team can run it in its own CI with a QualityFlow checkout. It also warns when a
tier file's `reference_tests` point into a repo that no `repositories.yaml`
declares (central, the layer, or a layer above it): that checkout is never
opened, so the reference is never read. Editors validate
`.qualityflow/project.yaml` with `schemas/qualityflow.schema.json` (first line
`# yaml-language-server: $schema=<raw URL of that file>`). Without a QualityFlow
checkout, a team's CI can check that file against the same schema:
`uvx check-jsonschema --schemafile <raw URL of the schema> .qualityflow/project.yaml`.

### repositories.yaml

Repository locations for code analysis and test generation. `/add-repo
<org/repo> [--type primary|tier2|design_docs|additional]` (or the
**Repositories** section of the dashboard's project settings, or its repo
import) writes an entry in full; every repo the pipeline should read needs
`local_path_env`, the variable that points at its local checkout. The
dashboard section shows each repo as checked out only when that variable is
set where the dashboard runs and names an existing directory.

**primary_repo** (required) -- The main source code repository:

```yaml
primary_repo:
  name: "my-project"                   # Repository name
  org: "my-org"                        # GitHub organization
  full_name: "my-org/my-project"       # org/name
  url: "https://github.com/my-org/my-project"
  local_path_env: "SOURCE_REPO_PATH"   # Env var pointing to local clone
  default_branch: "main"
  language: "go"                       # Primary language
  build_system: "make"                 # Build system (make, bazel, etc.)
  build_command: "make test"           # Command to run tests
  # tests_only: true                   # this repo holds only the test suite
```

Set `tests_only: true` when the primary repository is a test suite and the
product lives in `additional_repos`. A ticket's child issues can carry dozens of
PR links; the collector passes on at most 15 of them to be read as product
changes, the primary repository's first. PRs in a tests-only primary
repository, in `tier2_repo` and in `design_docs_repo` are tests and plans: they
are listed in the Jira snapshot under `pr_urls_not_read`, like the ones over
the 15, and are not read.

**tier2_repo** (optional) -- Separate repository for end-to-end tests:

```yaml
tier2_repo:
  name: "my-project-e2e"
  org: "my-org"
  full_name: "my-org/my-project-e2e"
  local_path_env: "TESTS_REPO_PATH"    # Env var pointing to local clone
  default_branch: "main"
  language: "python"
```

`/generate-tests` requires a local clone of the repo that holds the tests
(`tier2_repo` when its `language` matches the tests', else `primary_repo`),
found through that entry's `local_path_env`. It reads the suite's fixtures,
helpers and markers there, writes the tests into it and checks them with the
repo's own tooling (`pytest --setup-plan`: collection plus every fixture
resolved, nothing runs; Go: vet + compile); without the clone it stops.

When the suite cannot even be collected without a cluster (its root conftest
connects at import), give that entry a `verify:` block with what the repo's own
CI sets to collect offline (look in its `tox.ini` or CI workflow):

```yaml
primary_repo:
  # ...
  verify:
    env: {MY_SUITE_ARCH: amd64}             # env vars for the check
    args: ["--tc-file=tests/config.py"]     # extra pytest arguments
```

**design_docs_repo** + **repo_files** (optional, recommended) -- Where the team
keeps its STPs and STP template. project-resolver fetches each `repo_files`
entry into `project_context.repo_rules` at run time (toggle `repo_files_fetch`);
`stp_template` then outranks every local template, so generated STPs follow the
team's current template instead of QF's bundled copy. `agents_rules` and
`std_format` point at the tests repo's own contributor rules and STD guide; the
STD skills apply what they state, and assume no rule they do not state.
`fallback` is read from the project's config dir when the fetch fails.
The design-docs repo's `.github/CODEOWNERS` (or `CODEOWNERS`) is read too, when
present, into `project_context.codeowners`: STP stakeholders (see `stakeholders`).

```yaml
design_docs_repo:
  name: "my-project-design-docs"
  org: "my-org"
  full_name: "my-org/my-project-design-docs"
  default_branch: "main"

repo_files:
  stp_template:                        # used by template-engine, stp-generator, stp-reviewer
    repo: "design_docs_repo"
    path: "stps/stp-template/stp.md"
    fallback: "templates/stp/stp-template.md"
  stp_guide:     { repo: "design_docs_repo", path: "docs/stp-guide.md", fallback: null }
  testing_tiers: { repo: "design_docs_repo", path: "docs/testing-tiers.md", fallback: null }
  stp_review_rules: { repo: "design_docs_repo", path: "AGENTS.md", fallback: null }  # stp-reviewer
  agents_rules: { repo: "primary_repo", path: "AGENTS.md", fallback: null }  # STD skills + test-generator
  std_format:   { repo: "primary_repo", path: "docs/STD_GUIDE.md", fallback: null }  # STD skills
```

The STP generator writes to `stp_guide`, `stp_review_rules` and `testing_tiers`
as well as the template: where one of them conflicts with QualityFlow's own
wording rules, the team's file wins.

A team with more guidance than these names cover lists it under any other
name, marked `applies_to: [stp]`. The STP generator and the STP reviewer then
apply it as the team's own rules, and its `description` tells them what it
covers. An entry with no `applies_to` and a name no skill reads is fetched and
not used.

```yaml
repo_files:
  maturity_guide:
    repo: "design_docs_repo"
    path: "docs/testing-maturity-guide.md"
    fallback: null
    applies_to: [stp]                  # read by the STP generator and reviewer
    description: "What an STP must cover at each maturity phase"
```

Reviewer personas are `repo_files` entries too (see `review_personas` in
`project.yaml`): one `review_persona_<name>` per persona, and
`applies_to: [personas]` on a file all of them share. They are read by the
persona passes only, never as general review rules.

```yaml
repo_files:
  review_persona_product-manager:
    repo: "design_docs_repo"
    path: "docs/review-personas/product-manager.md"
    fallback: null
  persona_report_format:               # any name: applies_to marks it as shared
    repo: "design_docs_repo"
    path: "docs/review-personas/output-format.md"
    fallback: null
    applies_to: [personas]
    description: "The report format every persona writes in"
```

### components.yaml

Maps source code components to package paths and features. Used by the
regression-analyzer and code generation agents to understand project structure.

```yaml
component_package_map:
  api:
    package_path: "pkg/api/"
    features:
      - { name: "REST API", path: "pkg/api/handlers/" }
      - { name: "Authentication", path: "pkg/api/auth/" }

path_to_feature:
  "pkg/api/handlers/": "REST API"
  "pkg/api/auth/": "Authentication"
```

### jira.yaml

Jira instance configuration for the jira-collector agent.

```yaml
instance:
  url: "https://your-org.atlassian.net"
  browse_pattern: "https://your-org.atlassian.net/browse/{key}"

prefixes:
  - "MYPROJ"

custom_fields:
  feature_link: "Feature Link"
  git_pull_request: "Git Pull Request"
  qa_contact: "QA Contact"   # optional: the STP's QE Owner comes from this field

pr_url_scan_pattern: "https://github.com/.*/pull/\\d+"
```

### tier*.yaml (tier configs)

Per-tier test generation configuration. Each project defines its own tiers
using `tier.yaml.example` as a template. Each tier specifies its own language
and framework — there is no hardcoded mapping between tier numbers and languages.

Copy `tier.yaml.example` once per tier: `tier1.yaml`, `tier2.yaml`, `tier3.yaml`, etc.

```yaml
enabled: true
tier: "Tier 1"                     # Tier label (must be unique per project)
display_name: "Functional"         # Human-readable tier name
language: "go"                     # Any language: go, python, java, rust, etc.
framework: "ginkgo-v2"            # Framework for this tier
```

Key sections (vary by language):

- **imports** -- Organized by category (language-specific)
- **helper_libraries** -- Test helper package import paths
- **timeout_constants** -- Named timeout constants available in the framework
- **test_patterns** -- Framework-specific naming conventions
- **markers** -- pytest marks every test of the tier carries (Python tiers):
  a stub lists them under `Markers:`, the generated test gets
  `@pytest.mark.<name>`. Leave out a marker the suite adds by itself
- **reference_guide** -- URL to team's testing guide for this tier
- **reference_tests** -- URLs to example test files

### code_generation_config.yaml

Project-specific code generation settings used by the `std-generator` skill
when producing STD YAML in tier mode. In auto mode (`test_strategy: "auto"`
or `config_dir: null`), the `test-strategy-resolver` skill detects these
values from the source repository instead.

Key sections:

- **framework/language** -- Target test framework and language
- **imports** -- Organized import groups for generated test files
- **helper_library_imports** -- Import paths for test helper packages
- **helper_functions** -- Available functions per helper library
- **variable_type_inference** -- Function name to Go type mapping
- **cleanup_templates** -- Resource cleanup code by type
- **package_name_rules** -- Rules for inferring test package names

### environment.yaml

Platform and infrastructure requirements for test execution.

```yaml
platform:
  name: "Kubernetes"
  short_name: "K8s"
  cli_tools:
    - "kubectl"

cluster_requirements:
  topology: "Single-node"
  min_worker_nodes: 1
```

### pii_exceptions.yaml

Controls PII sanitization behavior. Names listed here are allowed in generated
documents without replacement.

```yaml
allowed_product_names:
  - "Kubernetes"

allowed_project_names:
  - "Go"
  - "Python"

vendor_replacements:
  cloud: "Cloud Provider"
  hardware: "Hardware Vendor"
```

`allowed_*` lists are read by `skills/pii-sanitizer/sanitize.py` (the
deterministic pass). `vendor_replacements` is read by the pii-sanitizer skill's
judgment pass: each key names a vendor category in that skill's replacement
table (`virtualization`, `network`, `storage`, `cloud`, `hardware`, `gpu`,
`nic`, `backup`), and its value overrides that category's default replacement
text. Omitted keys keep the skill's default.

## Feature Toggles Reference

Feature toggles are defined in `_defaults.yaml` and can be overridden per
project in `project.yaml`. Project values take precedence. A repo config layer
can override them too, except that it can only turn `pii_sanitization`,
`repo_files_fetch`, `stp_review` and `std_review` on, never off.

| Toggle | Default | Effect |
|--------|---------|--------|
| `polarion` | `false` | `true`: Include a `PLACEHOLDER` Polarion test case marker in generated test stubs and tests. `false`: Omit it. A scenario imported from Polarion (`polarion_id`) lists its real id under its stub's `Markers:` either way, and its Phase 2 test gets the real decorator |
| `unit_tests` | `false` | Informational only |
| `test_strategy` | `"auto"` | `"auto"`: Detect language/framework from source repo (see [Auto vs Tier Mode](#auto-vs-tier-mode)). `"tier"`: Use `tier*.yaml` configs for classification and code generation |
| `tier1_tests` | `true` | Legacy toggle for backward compat. Prefer `enabled` field in tier config. Only applies when `test_strategy: "tier"` |
| `tier2_tests` | `true` | Legacy toggle for backward compat. Prefer `enabled` field in tier config. Only applies when `test_strategy: "tier"` |
| `stp_generation` | `true` | `true`: Enable `/stp-builder`. `false`: Block `/stp-builder` with early exit |
| `std_generation` | `true` | `true`: Enable `/std-builder`. `false`: Block `/std-builder` with early exit |
| `stp_review` | `true` | `true`: Enable `/review-stp`, and `/stp-builder` auto-chains review + refinement after generating the STP. `false`: Block `/review-stp` and skip the auto-chain |
| `std_review` | `true` | `true`: Enable `/review-std`, and `/std-builder` auto-chains review + refinement after generating the STD. `false`: Block `/review-std` and skip the auto-chain |
| `lsp_analysis` | `true` | `true`: Run regression-analyzer in STP pipeline, run lsp-tracer/feature-finder in code generation. `false`: Skip LSP-based analysis |
| `pii_sanitization` | `true` | `true`: Run pii-sanitizer in document-formatter. `false`: Skip PII sanitization |
| `repo_files_fetch` | `true` | `true`: project-resolver fetches the `repo_files` declared in `repositories.yaml` into `repo_rules`. `false`: Skip that step — `repo_rules` stays empty: the STP generator writes to QualityFlow's default wording rules instead of the team's own, and the STP/STD reviewers fall back to generic default rules (lower review confidence) |
| `polarion_lint` | `false` | `true`: Every Python stub's `def test_*` line ends with `# noqa: PID001`, and the STD review checks it (`validate_std.py --polarion-lint`). For a tests repo that runs the RedHatQE flake8 PolarionIds plugin (`enable-extensions = PID` in `.flake8`), which reports PID001 on any test without `@pytest.mark.polarion("PROJ-<n>")`, `__test__ = False` stubs included. `false`: No noqa |
| `pr_autofix` | `false` | `true`: `uv run pipeline_runner.py review-loop` may act on this team's QualityFlow PRs, but only on a PR a person labelled `qf-autofix`, or a draft waiting for the bots in `pr_review_bots`: it queues the review comments its owner, members and collaborators left since the last pull as reviewer notes (a review bot's too, when `project.yaml` lists it under `pr_review_bots`), runs `/refine-stp --address-findings`, commits the changed documents on the same PR branch (never a force push) and posts one summary comment. `false`: The loop skips the team's PRs; comments are handled by hand (Pull PR comments + Request changes on the dashboard, or `/fix-pr`) |

## Auto vs Tier Mode

The `test_strategy` toggle controls how QualityFlow classifies test scenarios
and selects code generation frameworks.

### Tier mode (`test_strategy: "tier"`)

Used by projects that have one or more `tier*.yaml` files in their
config directory:

- **Classification:** The `tier-classifier` skill reads the project's
  tier configs and assigns scenarios to the appropriate tier
- **Code generation:** Reads framework, imports, and patterns from
  each tier's config file
- **Routing:** Each tier config's `enabled` field controls whether
  that tier's generator runs. A tier with `enabled: false` is still a label
  for STP and STD scenarios (its tests are written elsewhere): unless another,
  enabled config takes the same tier, they get no stubs and no tests, and the
  STD review does not count them as missing (`validate_std.py --config-dir`)
- **Scenario labels:** From tier config's `tier` field, in the scenario tiers
  file and the STD, never in the STP

### Auto mode (`test_strategy: "auto"`)

Used by unconfigured projects or projects without a config directory
(`config_dir: null`):

- **Detection:** The `test-strategy-resolver` skill scans the source
  repository to detect language, framework, and conventions
- **Code generation:** Reads framework, imports, and package name from
  `code_generation_config` in the STD YAML (populated by detection)
- **Routing:** Routes to generators by detected language, not by tier
  counts
- **Scenario labels** (in the scenario tiers file and the STD): descriptive types ("unit", "functional", "integration",
  "e2e") instead of tier numbers
- **Coverage dedup:** Scenarios with `coverage_status: EXISTING_COVERAGE`
  are skipped (no stubs or tests generated for already-tested behaviors)

### Coverage-gap driven planning (PR runs)

When the pipeline is triggered by a **pull request** and `COVERAGE_MODE` is not
`off`, the `pr-analyzer` skill measures which of the PR's added lines are not
executed by tests, and STP scenarios are aimed at those lines.

Sources are tried in order, first answer wins:

| Source | Needs | Gives |
|--------|-------|-------|
| PR coverage check run (`codecov/patch`) | `gh` only | Patch %, per-file %, gate |
| Local coverage profile | `SOURCE_REPO_PATH` + `coverage_gap.command` | Exact uncovered line numbers |
| CoverPort `product_coverage` | Codecov flag, or registry access | Whether code ever ran in a live env |

The `coverage_gap` section of `coverage.yaml` configures sources 2 and 3;
source 1 works with no config. Measured results override the static
`coverage_status` verdict — see the Coverage Deduplication section of the root
`CLAUDE.md`. When no source answers, the pipeline runs exactly as before.

### Feeding live coverage to the dashboard (from CI)

The QualityFlow dashboard ingests raw coverage reports at
`POST /api/coverage/upload` (auto-detects Go `coverage.out`, LCOV, and Cobertura
XML). A composite action ships the report from a product repo's CI — add one
step after your tests produce a coverage file:

```yaml
- uses: redhat-community-ai-tools/qualityflow/.github/actions/coverage-upload@main
  with:
    coverage-file: coverage.out          # or lcov.info / coverage.xml
    dashboard-url: https://qf.example.com # your dashboard base URL, no trailing slash
    api-key: ${{ secrets.QUALITYFLOW_API_KEY }}
    # branch: defaults to github.ref_name
```

`org`, `repo`, and `commit` are derived from the `github` context. Set the
`QUALITYFLOW_API_KEY` repo (or org) secret to match the dashboard's
`QUALITYFLOW_API_KEY`; when the dashboard runs without a key (local mode) any
value is accepted. Uploaded coverage is stored per repo/commit and surfaces in
the dashboard's per-repo coverage view and trend.

Teams **already onboarded to CoverPort** need no CI step: CoverPort's
coverage-processor pipeline publishes coverage to SonarCloud, and the dashboard
reads it back automatically. The per-repo coverage endpoint falls back
direct-upload → SonarCloud → Codecov, so an onboarded repo shows coverage
labelled "via CoverPort (SonarCloud)" out of the box.

Set at deploy time (only for private Sonar projects / self-hosted SonarQube):

- `SONAR_TOKEN` (or `SONARCLOUD_TOKEN`) — auth for private projects.
- `SONAR_HOST_URL` — defaults to `https://sonarcloud.io`; point at a self-hosted
  SonarQube if needed.

The Sonar project key defaults to `{org}_{repo}` (the convention in each repo's
`sonar-project.properties`). Override per repo in `coverage.yaml` with a
`sonar_project_key` field on the repo entry.

### How auto mode activates

Auto mode activates when the project-resolver cannot find a configured
project for the Jira prefix AND the `SOURCE_REPO_PATH` environment
variable points to a local repository checkout. The resolver scans the
repo for language markers (`go.mod`, `pyproject.toml`, etc.) and test
conventions, then returns a synthesized `project_context` with
`config_dir: null` and `test_strategy: "auto"`.

### Toggle interaction

| `test_strategy` | Tier configs | Required? |
|:----------------|:-------------|:----------|
| `"tier"` | `enabled` field in each `tier*.yaml` controls which generators run | At least one `tier*.yaml` (enforced by schema) |
| `"auto"` | Ignored (routing by detected language) | No |

### Auto-discovery `project_context` shape

When auto mode activates, the returned `project_context` looks different from
a configured project:

```yaml
# Auto-discovered (config_dir: null)
project_id: "auto-my-org-my-repo"
display_name: "my-org/my-repo (auto-detected)"
config_dir: null                        # <-- downstream skills check this
feature_toggles:
  test_strategy: "auto"
  lsp_analysis: true
  pii_sanitization: true
detected:
  language: "go"
  framework: "ginkgo-v2"
  test_directory: "tests/"
```

All downstream skills (std-generator, stub-generator, test-generator,
review-rules-extractor) check `config_dir` before reading config files and
fall back to STD YAML metadata or defaults when it is null.

## Config Validation

Validate project configs from the command line:

```bash
# Validate all projects
uv run config/validate.py config/

# Validate a single project
uv run config/validate.py config/projects/example/

# Validate a repo's .qualityflow/ directories
uv run config/validate.py --repo ~/src/my-tests
```

The validation script checks: required files exist, required YAML fields
present, toggle-to-file consistency, the `config_sources` block, and YAML
syntax. It also runs as part
of CI (`.github/workflows/validate.yml`).

Add `--validate` to `deploy.py` to validate before deploying:

```bash
uv run deploy.py --target both --validate
```

## Schema Validation

`_schema.yaml` defines validation rules that the project-resolver checks:

- **Required files** -- Every project must have `project.yaml`,
  `repositories.yaml`, `components.yaml`, `environment.yaml`,
  and `pii_exceptions.yaml`
- **Issue source files** -- At least one of `jira.yaml` or `github.yaml`
  must exist and parse (a project needs Jira, GitHub, or both)
- **Optional files** -- `tier*.yaml` configs are required when
  `test_strategy` is `"tier"` (at least one must exist)
- **Required fields** -- Each YAML file has required fields (e.g.,
  `project.yaml` must have `project_id` and `display_name`; tier configs
  must have `enabled`, `tier`, `language`, `framework`)
- **Tier consistency** -- When `test_strategy` is `"tier"`, at least one
  `tier*.yaml` file must exist. These checks are skipped in auto mode

## Defaults Inheritance

`_defaults.yaml` provides shared defaults inherited by all projects:

- **feature_toggles** -- Default toggle values (projects override individual
  toggles, unset toggles inherit the default)
- **output_structure** -- File path patterns for all output types (STP, STD,
  stubs, tests) using `{JIRA_ID}` and `{feature}` placeholders
- **test_id_format** -- Pattern for test scenario IDs
  (`TS-{JIRA_ID}-{NUM:03d}`)
- **pii_rules** -- Default PII replacement values (customer names, IPs,
  hostnames, domains)
- **stp_defaults** -- Default STP document settings

Projects do not need to redefine these values unless they want different
behavior.

## Optional Directories

### patterns/

Contains YAML files with code patterns for the test generators:

- `tier{N}_patterns.yaml` -- Per-tier code patterns (one file per tier)

A tier without a file gets no pattern metadata in its STDs, and the STD review
does not ask for it.

Fresh LSP patterns extracted at runtime take priority over these historical
patterns.

### reference/

Contains example test files that generators use as style references:

- `tier{N}/` -- Per-tier example test files

Each subdirectory should include a `README.md` explaining what the reference
files demonstrate.

### templates/

Contains templates for document and code generation:

- `stp/` -- STP markdown templates (`stp-template.md`)
- `std/` -- STD YAML templates (`std_template.yaml`)
- `tier{N}/` -- Per-tier test file templates

### polarion-migration/

A team that migrates its Polarion test cases with the **polarion-migration**
skill can keep its inputs here, on the team's own branch: they are that team's
values, so they never land on the shared branch.

- `profile.yaml` -- the migration profile: export columns and values, the
  selection rule, the Jira trace, the tests repo and its marker policy (see
  `skills/polarion-migration/profile.example.yaml`; check one with
  `migrate.py check-profile FILE`)
- `teams.yaml` -- the team map: team roots, owned components, reviewers,
  tracking Jira, the component -> folder table

`migrate.py init RUN --profile FILE` takes the path; nothing reads this folder
by name.

### Model policy

`model_policy` in `_defaults.yaml` holds three opt-in tiers, each a map of
runtime (`claude`, `codex`, `cursor`, `enmaas`) to a model id, plus `max_cost_usd`. The
tiers ship empty, so every run keeps its runtime's default model until a
project sets them in `project.yaml`, e.g.
`model_policy: {review: {claude: opus}, cheap: {claude: haiku}}`. Use model ids
your host can reach.

- `standard`: generation and refinement runs; `review`: `stp_review` and
  `std_review` only; `cheap`: collection and formatting subagents, when the
  runtime can pick a subagent's model (otherwise they inherit).
- An explicit model (the dashboard picker, `--model`, or `QF_RUNNER_MODEL` /
  `QF_RUNNER_CODEX_MODEL` / `QF_RUNNER_CURSOR_MODEL`) always wins. Skills never
  pin a model in their frontmatter (`model: inherit`; CI rejects a model id
  there): on the Claude runtime a skill's pin would override the chosen model.
- `max_cost_usd` (default 5; `null` disables): a completed runner phase whose
  recorded cost is above it gets a warning in its output. It never stops a run.
