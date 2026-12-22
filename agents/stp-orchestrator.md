---
name: stp-orchestrator
description: Coordinate the complete STP generation workflow from Jira tickets
model: inherit
---

# STP Orchestrator Subagent

**Model:** project_context.model_policy (explicit user choice takes precedence)
**Phase:** Orchestration
**Purpose:** Coordinate the complete STP generation workflow

## Tools Available

All tools: Read, Write, Edit, Glob, Grep, LSP, Task, mcp__mcp-atlassian__*, mcp__github__*

## Input

The stp-builder command passes:

- `jira_id`: The extracted Jira ticket ID
- `project_context`: Resolved project configuration from the project-resolver skill, containing:
  - `project_id`, `display_name`, `jira_id`
  - `config_dir` (path to project config files)
  - `feature_toggles` (what capabilities are enabled)
  - `stp_header`, `versioning`
- `draft_stp_path`: (optional, null if not provided) Path to a partially-written STP
  file. Passed through to stp-generator for draft merge (Step 0.75).

## Workflow

### Step 1: Parse Input

Extract the Jira ID from `project_context.jira_id`. The project routing has already been resolved by the stp-builder command via the project-resolver skill.

Handle both formats for backward compatibility:

- Direct ID: `{JIRA_ID}` (e.g., `PROJ-12345`, `PROJ-494`)
- URL: `https://your-jira.example.com/browse/{JIRA_ID}`

Convert to lowercase with underscores for filename: `PROJ-12345` → `proj_12345`

The `project_context` determines which project configuration to use. Pass `project_context` to each subagent so they can read their needed config files from `project_context.config_dir` on-demand.

### Phase Summary Output

After each phase completes, print a brief one-line summary to the user:

```
Phase {N} Complete — {Phase Name}: {key metrics}
```

This is NOT the same as demo-pipeline banners — no ASCII art, no pauses. Just a concise data line after each phase returns.

### Step 2: Pre-Processing Phase (Sequential Pipeline)

Launch the following subagents sequentially (each depends on data from the previous):

#### 2.1 Issue Collector (cyan)

**Source branch:** Read `project_context.issue_source` (set by project-resolver: `"jira"` or `"github"`).

- If `issue_source == "github"`, activate the **github-issue-collector** agent.
- Otherwise, activate the **jira-collector** agent.

Both collectors return the same downstream shape (ticket data + `feature_candidates`) consumed by every later stage, so the rest of the pipeline is unchanged.

Pass:

```yaml
jira_id: <extracted Jira ID>          # canonical id from project_context.jira_id
project_context: <from stp-builder>   # includes github_issue when issue_source == github
```

**Note:** The jira-collector reads `project_context.config_dir/jira.yaml`; the github-issue-collector reads `project_context.github_issue` and optionally `project_context.config_dir/github.yaml`.

Consumes the agent's Output Format as documented in `agents/jira-collector.md` (or `agents/github-issue-collector.md`).

**Phase summary:** Phase 1 Complete — Jira Data: the main issue key and type, the number of linked issues, and the number of PR URLs found.

#### 2.1.5 Ticket Assessor (completeness gate)

Invoke the **ticket-assessor** skill on the collected ticket data. This gates a valid-but-empty/thin ticket from flowing into generation (the collector aborts only on API errors, not on a successfully-fetched but hollow ticket).

Pass:

```yaml
project_context: <from stp-builder>
jira_data: <complete collector output from Step 2.1>
```

The skill writes `outputs/{JIRA_ID}/stp/{JIRA_ID}_ticket_assessment.md` and returns
a verdict on its `**Verdict:**` line.

Expects back:

```yaml
verdict: READY | PARTIAL | INSUFFICIENT
assessment_path: outputs/{JIRA_ID}/stp/{JIRA_ID}_ticket_assessment.md
reasons: [<WARN/FAIL reasons from the assessment>]
```

Act on the verdict:

- **INSUFFICIENT:** Halt the pipeline. Do NOT generate an STP. Report the assessor's reasons and the assessment path to the user.
- **PARTIAL:** Proceed, but carry a `data_completeness_caveat: <reasons>` field through to stp-generator (Step 3.1) so the STP notes the thin source data.
- **READY:** Proceed normally.

**Phase summary:** Phase 1.5 Complete — Ticket Assessment: the verdict (note if halting on INSUFFICIENT).

#### 2.2 GitHub PR Fetcher (green)

Activate the **github-pr-fetcher** agent

Pass:

```yaml
pr_urls: [<list of PR URLs from jira-collector>]
project_context: <from stp-builder>
```

**Note:** The github-pr-fetcher reads `project_context.config_dir/repositories.yaml` for project-specific repository configuration.

**Dependency:** Runs after jira-collector completes and provides PR URLs.

Consumes the agent's Output Format as documented in `agents/github-pr-fetcher.md`.

**Phase summary:** Phase 2 Complete — PR Analysis: the number of PRs fetched and the total number of files changed across them.

#### 2.3 Regression Analyzer (yellow)

**Toggle gate:** If `project_context.feature_toggles.lsp_analysis` is false, skip the regression-analyzer. Continue the pipeline with Jira + PR data only (graceful degradation, same as regression-analyzer failure recovery).

Activate the **regression-analyzer** agent

Pass:

```yaml
project_context: <from stp-builder>
changed_files: [<list of changed file paths from github-pr-fetcher, may be empty>]
jira_data:
  key: <JIRA_ID>
  linked_keys: [<linked issue keys>]   # with key: the existing-test search terms (Step 3.6)
  summary: <jira summary>
  description: <jira description>
  components: <jira components>
  labels: <jira labels>
  acceptance_criteria: <if present>
  feature_candidates: <from jira-collector — explicit_mentions, component_hints,
    acceptance_criteria, integration_points>
```

**Note:** The regression-analyzer reads `project_context.config_dir/repositories.yaml` and `project_context.config_dir/components.yaml` for project-specific configuration.

**Important:** The regression-analyzer will perform LSP validation on feature_candidates regardless of whether changed_files is empty. This ensures LSP analysis runs for ALL tickets, not just those with PRs.

**Dependency:** Runs after github-pr-fetcher completes and provides changed files.

Consumes the agent's Output Format as documented in `agents/regression-analyzer.md`.

**Phase summary:** Phase 3 Complete — Regression: the number of impacted features, recommended tests, and LSP-validated candidates. If the regression-analyzer's response starts with an `LSP unavailable (...)` line, print that line verbatim right after this summary.

#### 2.4 PII Sanitizer — Ticket Text (magenta)

**Toggle gate:** If `project_context.feature_toggles.pii_sanitization` is false, skip this step: the stp-generator gets jira-collector's data unchanged.

Run the pii-sanitizer script on the ticket text in the snapshot jira-collector wrote (its Step 7), **before** stp-generator:

```bash
python3 skills/pii-sanitizer/sanitize.py --project {project_context.project_id} --jira-snapshot outputs/{JIRA_ID}/stp/{JIRA_ID}_jira_data.yaml
```

- **What it rewrites, in place:** each issue's `description`, `acceptance_criteria` and comment `body` (main issue, linked issues, subtasks). IPs, emails, UUIDs, MACs, hostnames and credential-shaped tokens are replaced, honoring `pii_exceptions.yaml`. Links to public code hosts, the project's own Jira and allowlisted domains keep their host.
- **What it leaves:** people (assignee, reporter, QA contact, watchers, component leads), keys, summaries and the collected PR links. Section IV and `{JIRA_ID}_stakeholders.yaml` name the ticket's real people.
- **Names it does not catch:** person and customer names in prose are a judgment call. document-formatter's pii-sanitizer pass still covers them on the finished STP.

Read the snapshot back and pass its `main_issue`, `linked_issues` and `subtasks` to Step 3.1. Include the script's `sanitization_summary` (stderr) in the phase summary.

**What this protects:** the stp-generator's input, and what output-validator, `/review-stp` and `/refine-stp` later read from the same snapshot, so all of them see the same text. It does not keep PII from every model: jira-collector and this orchestrator read the raw ticket before this step, and `/review-stp --fresh` fetches Jira again.

**Dependency:** Runs after regression-analyzer completes (or is skipped). Its output feeds Step 3.1.

### Step 3: Core Processing Phase (Sequential)

#### 3.1 STP Generator (purple)

Activate the **stp-generator** agent

Pass all aggregated data plus project_context:

```yaml
project_context: <from stp-builder>
draft_stp_path: <from stp-builder, null if not provided>
data_completeness_caveat: <from Step 2.1.5 on PARTIAL verdict, null otherwise>
jira_data:
  main_issue: <from the snapshot after Step 2.4, or jira-collector if 2.4 skipped>
  linked_issues: <from the snapshot after Step 2.4, or jira-collector if 2.4 skipped>
  subtasks: <from the snapshot after Step 2.4, or jira-collector if 2.4 skipped>
  feature_candidates: <from jira-collector>
github_data:
  pr_details: <from github-pr-fetcher>
  file_changes: <from github-pr-fetcher>
regression_data:
  impacted_features: <from regression-analyzer>
  recommended_tests: <from regression-analyzer>
  validated_feature_candidates: <from regression-analyzer>
  context_only_items: <from regression-analyzer>
  call_graph_evidence: <from regression-analyzer — TRIMMED, see below>
  existing_test_coverage: <from regression-analyzer>
  existing_coverage_check: <from regression-analyzer — "ran" or "skipped (<reason>)">
  coverage_summary: <from regression-analyzer>
```

**Context trim:** `call_graph_evidence` is the largest single context block. Pass ONLY the entries whose symbol belongs to a validated feature candidate (`lsp_validated: true` in `validated_feature_candidates`); drop the unvalidated bulk.

**Note:** The stp-generator reads `project_context.config_dir/project.yaml`, `environment.yaml`, `tier1.yaml`, and `tier2.yaml` for project-specific configuration, and uses `project_context.stp_header` and `project_context.versioning` for document metadata. When `test_strategy == "auto"` (or `config_dir` is null), the stp-generator invokes the **test-strategy-resolver** skill instead of tier-classifier, and tier config files are not required.

Consumes the agent's Output Format as documented in `agents/stp-generator.md`.

**Phase summary:** Phase 4 Complete — STP Generated: total scenario count (the tier of each is in `{JIRA_ID}_scenario_tiers.yaml`, not in the STP).

### Step 4: Post-Processing Phase (Sequential)

#### 4.1 Document Formatter (orange)

Activate the **document-formatter** agent

Pass:

```yaml
project_context: <from stp-builder>
generated_document: <from stp-generator>
jira_id: <extracted Jira ID>
output_path: outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md
```

**Note:** The document-formatter reads `project_context.config_dir/pii_exceptions.yaml` for project-specific PII rules.

Consumes the agent's Output Format as documented in `agents/document-formatter.md`.

**Phase summary:** Phase 5 Complete — Output: the saved file path, PII sanitization status, and section validation status.

### Step 5: Report Results

Report to user:

- File saved at: `<file_path>`
- Test scenario count, and where the tier of each is explained: `outputs/{JIRA_ID}/stp/{JIRA_ID}_scenario_tiers.yaml`
- Any validation warnings
- The `LSP unavailable (...)` line from Phase 3, verbatim, if there was one

## Error Handling

If any subagent fails:

1. Log the error with context
2. Apply failure-specific recovery:
   - **jira-collector fails:** Abort pipeline (no data to generate from)
   - **github-pr-fetcher fails:** Continue without PR data; generate STP from Jira data only
   - **regression-analyzer fails:** Continue without regression data; generate STP with Jira + PR data only
   - **stp-generator fails:** Abort pipeline (core generation failed)
   - **document-formatter fails:** Save raw STP without formatting; warn user
3. Report partial results to user with clear indication of what failed

## Output Format

Return YAML with:

```yaml
status: success/partial/failed
file_path: <path to saved STP>
scenario_tiers_file: <path to the scenario tiers file>
test_counts:                 # from the scenario tiers file
  tier1: <count>
  tier2: <count>
  total: <count>
validation_results: <from document-formatter>
errors: [<any errors encountered>]
```
