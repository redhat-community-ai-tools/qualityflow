---
name: review-std
description: Review a generated STD (YAML + test stubs) for traceability, pattern correctness, and code readiness
argument-hint: <JIRA-ID>
allowed-tools: Read, Write, Edit, Task, Glob, Grep, Skill
---

# Review STD for $ARGUMENTS

You are the STD Reviewer entry point. Perform a comprehensive QE review of the generated
STD (YAML + test stubs) by invoking the **std-reviewer** skill.

## Input

The user has provided: `$ARGUMENTS`

This should be a Jira ticket ID (e.g., `PROJ-123`, `PROJ-789`) for which an STD
has already been generated.

Split `$ARGUMENTS` on whitespace: tokens starting with `--` are flags, the remaining
token is the Jira ID. Pass only the Jira ID to project-resolver — never the flags.

This command reviews the document **as it is on disk now** — including a manual
edit made after an earlier review — and does not write `approvals.yaml`; its only
state write is Step 7b.

## Workflow

### Step 0: Resolve Project

Use the Skill tool to invoke the project-resolver skill:

**Tool:** Skill
**Parameters:**
- skill: "project-resolver"
- args: "{JIRA_ID}" (the Jira ID token from `$ARGUMENTS`, flags stripped)

This returns `project_context` containing:
- `project_id`, `display_name`, `jira_id`
- `config_dir` (path to project config files)
- `feature_toggles` (what capabilities are enabled)
- `stp_header`, `versioning`

**If project resolution fails:** Display the error and exit. Do not proceed.

**Check std_review toggle:**
If `project_context.feature_toggles.std_review` is false:
- Output: "STD review is disabled for project {project_context.display_name} (std_review toggle is false)."
- Exit. Do not proceed.

### Step 1: Parse the Jira ID

Extract the Jira ID from `project_context.jira_id` (e.g., PROJ-456).

### Step 2: Verify STD Files Exist

Check that the STD YAML file exists:
```
outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml
```

**If STD YAML does NOT exist:**
- Inform the user: "STD file not found. Please run `/std-builder {JIRA_ID}` first."
- Exit — do not proceed with review.

**If STD YAML exists:**
- Read the full STD YAML content.

Also check for stub files (these may or may not exist depending on feature toggles):

**Go stubs:**
```
outputs/{JIRA_ID}/std/go-tests/
```
- Use Glob to find `*_stubs_test.go` files
- If found, read each stub file

**Python stubs:**
```
outputs/{JIRA_ID}/std/python-tests/
```
- Use Glob to find `test_*_stubs.py` files
- If found, read each stub file

Record which artifacts are available:
```yaml
artifacts:
  std_yaml: true
  go_stubs: true/false
  go_stub_files: [list of file paths]
  python_stubs: true/false
  python_stub_files: [list of file paths]
```

### Step 3: Read Source STP

The STD was generated from an STP. Read the source STP for traceability checking:
```
outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md
```

**If STP file does NOT exist:**
- Log a warning: "STP file not found. Traceability review (Dimension 1) will be skipped."
- Set `stp_available: false`
- Continue with remaining dimensions

**If STP file exists:**
- Read the full STP content.
- Parse Section III (Requirements-to-Tests Mapping table) to extract the scenario list.
- Set `stp_available: true`

### Step 3.5: Resolve Review Rules

Invoke the **review-rules-extractor** skill to produce project-specific review rules:

**Tool:** Skill
**Parameters:**

- skill: "review-rules-extractor"
- args: "{JIRA_ID}"

The skill reads project config files (`project.yaml`, `components.yaml`, `tier1.yaml`,
`tier2.yaml`, `patterns/tier1_patterns.yaml`) and optionally scans repositories to extract
review rules dynamically. If a static `review_rules.yaml` exists in the project's config
directory, its values take priority as overrides.

The output is a complete `review_rules` data structure identical to the format the
std-reviewer skill expects. The `_extraction_metadata` section indicates where each
piece of data came from (config files, repo scans, static override, or defaults).

**If extraction fails entirely:** Log a warning and continue without project-specific
rules. The std-reviewer skill's general rules still apply.

### Step 4: Load Pattern Libraries

Read the pattern libraries for pattern validation (Dimension 3), one file per tier:
```
{project_context.config_dir}/patterns/tier{N}_patterns.yaml
```

**If a tier has no pattern library:**
- Log a warning: "No pattern library for {tier}. Dimension 3 does not apply to its scenarios."
- Continue

**If the project has none at all:** also set `pattern_library_available: false`.

### Step 5: Invoke std-reviewer Skill

Use the Skill tool to invoke the std-reviewer skill:

**Tool:** Skill
**Parameters:**
- skill: "std-reviewer"
- args: "{JIRA_ID}"

The skill receives context from the conversation including:
- The STD YAML content (read in Step 2)
- The stub file contents (read in Step 2, if available)
- The STP content (read in Step 3, if available)
- The project review rules (read in Step 3.5, if available)
- The pattern library (read in Step 4, if available)
- The project_context (from Step 0)

Perform the review across all 7 dimensions:
1. **STP-STD Traceability** — Forward and reverse coverage mapping (if STP available)
2. **STD YAML Structure** — v2.1-enhanced specification compliance
3. **Pattern Matching Correctness** — Primary patterns, helpers, decorators
4. **Test Step Quality** — Setup/execution/cleanup flow and assertion quality
4.5. **STD Content Policy** — No banned references, no implementation details, environment separation
5. **PSE Docstring Quality** — Preconditions/Steps/Expected in stub files (if stubs available)
6. **Code Generation Readiness** — Variables, imports, code structure validity

### Step 5.5: Reviewer Personas (only when configured)

If `project_context.review_personas.std` lists at least one name, apply the
**persona-reviewer** skill now, after the dimensions and before the report: one pass per
persona file the team keeps in its repo (`repo_rules.review_persona_<name>`), each in
its own subagent where the Task tool is available, otherwise one after another here.

It returns a `## Persona Reviews` section, the personas' defect counts and their
recommendation lines. Step 6 counts those defects with the dimension findings. Items
*waiting on a person* (a decision or a sign-off only a named role can give) are listed
in that section and counted nowhere.

If the list is empty or absent, skip this step: nothing about the review changes, and
neither the report nor the run's output mentions personas.

### Step 6: Generate Review Report

Generate the structured review report per the std-reviewer skill's output format.

Determine the verdict, over the dimension findings plus the persona defects from Step 5.5:
- **APPROVED:** 0 critical findings, 0 major findings
- **APPROVED_WITH_FINDINGS:** 0 critical findings, 1+ major or minor findings
- **NEEDS_REVISION:** 1+ critical findings

Determine confidence level (a configured reviewer persona that did not run, or ran with an
input missing, caps it at MEDIUM):
- **HIGH:** STD YAML valid, STP available, stub files present, pattern library available
- **MEDIUM:** STD YAML valid and STP available, but stubs or pattern library missing
- **LOW:** STD YAML valid but STP unavailable

### Step 7: Save Review Report

Create the output directory and save the review report:

```
outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md
```

Use the Write tool to save the report.

### Step 7b: Update Pipeline State

Record the review outcome so the state file (and dashboard) always match the
saved report — a standalone re-review that skips this leaves a stale verdict
on record:

**Tool:** Skill
**Parameters:**
- skill: "pipeline-state"
- args: "complete-phase {JIRA_ID} std_review"

Pass the review outcome via `--output` and `--extra`:
```yaml
output: "outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md"
verdict: {APPROVED | APPROVED_WITH_FINDINGS | NEEDS_REVISION}
findings:
  critical: {X}
  major: {Y}
  minor: {Z}
```

If the review itself **fails** (no report produced), use:
- skill: "pipeline-state"
- args: "fail-phase {JIRA_ID} std_review --error '{message}'"

### Step 8: Report to User

Once complete, show the user:

```
STD Review Complete: {JIRA_ID}

Verdict: {APPROVED | APPROVED_WITH_FINDINGS | NEEDS_REVISION}
Confidence: {HIGH | MEDIUM | LOW}

Findings: {X} critical, {Y} major, {Z} minor
{If personas ran:} Personas: {n} of {configured} ran, {W} items waiting on a person

Reviewed:
  STD YAML:      outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml
  Go Stubs:      {count} files (or "N/A")
  Python Stubs:  {count} files (or "N/A")

Report: outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md

Traceability:
  STP scenarios:       {count}
  STD scenarios:       {count}
  Forward coverage:    {X}/{Y} ({percent}%)
  Orphan STD scenarios: {count}

{If NEEDS_REVISION:}
Critical findings require attention before proceeding to test generation.
Review the report for details and recommendations.

{If APPROVED_WITH_FINDINGS:}
STD is usable but has findings worth addressing.
Review the report for improvement recommendations.

{If APPROVED:}
STD passes all review checks. Ready for test generation.
Next steps:
  /generate-tests {JIRA_ID}         (test implementations)
```

---

## Error Handling

**If STD YAML not found:**
- Error message: "STD file not found at outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml"
- Suggestion: "Please run `/std-builder {JIRA_ID}` first to create the STD"
- Exit without proceeding

**If STD YAML is invalid YAML:**
- Report as CRITICAL finding
- Attempt partial review of structure
- Verdict: NEEDS_REVISION

**If STP file not found:**
- Warning: "STP file not found. Skipping traceability review (Dimension 1)."
- Continue with remaining dimensions at reduced confidence

**If stub files not found:**
- Warning: "No stub files found. Skipping PSE docstring review (Dimension 5)."
- Continue with remaining dimensions

**If review skill fails:**
- Display error message
- Suggest reviewing the STD manually
- Do not save a partial report

---

## Prerequisites

**Before running this command:**
1. STD must exist (run `/std-builder {JIRA_ID}` first)
2. STP should exist for full traceability review (run `/stp-builder {JIRA_ID}` before STD)

---

## Example Usage

```
User: /review-std PROJ-456
Output: outputs/PROJ-456/reviews/PROJ-456_std_review.md

User: /review-std PROJ-789
Output: outputs/PROJ-789/reviews/PROJ-789_std_review.md
```

---

## Workflow Overview

```
User: /review-std {JIRA_ID}
  |
  v
0. Resolve project: project-resolver -> project_context
  |
  v
1. Verify STD exists: outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml
  |
  v
2. Read stub files (Go and/or Python, if available)
  |
  v
3. Read source STP (for traceability, if available)
  |
  v
3.5. Resolve review rules: review-rules-extractor -> review_rules
  |
  v
4. Load pattern library (for pattern validation, if available)
  |
  v
5. Invoke std-reviewer skill (7 dimensions)
  |
  v
5.5 Reviewer personas, when configured: persona-reviewer (one pass per team persona)
  |
  v
6. Generate and save review report:
   -> outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md
  |
  v
7. Report verdict to user
```

---

**End of Review STD Command**
