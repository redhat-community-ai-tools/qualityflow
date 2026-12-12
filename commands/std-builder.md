---
name: std-builder
description: Generate STD (YAML + test stubs with PSE docstrings) from an existing STP file or a scenario list, then auto-run review and refinement so the command finishes with a reviewed STD
argument-hint: <JIRA-ID> [--priority=<p0|p1|p2>]
allowed-tools: Read, Write, Edit, Task, Glob, Grep, Skill, Bash
---

# STD Builder

Generates the complete Software Test Description (STD):
1. **STD YAML file** (internal format for automation)
2. **Test stubs with PSE docstrings** (the deliverable for human review)

Per the SOFTWARE_TEST_DESCRIPTION.md in your automation repo, the STD = docstrings in test files.

---

When the user runs this command with a Jira ID, you MUST:

## Step 0: Resolve Project

Use the Skill tool to invoke the project-resolver skill:

**Tool:** Skill
**Parameters:**
- skill: "project-resolver"
- args: "$ARGUMENTS"

This returns `project_context` containing:
- `project_id`, `display_name`, `jira_id`
- `config_dir` (path to project config files)
- `feature_toggles` (what capabilities are enabled)
- `stp_header`, `versioning`

**If project resolution fails:** Display the error and exit. Do not proceed.

**Check std_generation toggle:**
If `project_context.feature_toggles.std_generation` is false:
- Output: "STD generation is disabled for project {project_context.display_name} (std_generation toggle is false)."
- Exit. Do not proceed.

### Step 0.5: Pipeline State

Use the Skill tool to invoke the pipeline-state skill:

**Tool:** Skill
**Parameters:**
- skill: "pipeline-state"
- args: "start-phase {JIRA_ID} std"

The skill runs `init` when the ticket has no state yet, then `check`, then
`start-phase` (its Integration Pattern). This will:
1. Read or initialize pipeline state
2. Validate prerequisites (`stp.status == completed`)
3. Check approval gate: if `stp_review` is in `approval_gates` (default: yes),
   verify `outputs/{JIRA_ID}/state/approvals.yaml` has `stp_review.status == approved`
4. Check if STP has been modified since last STD generation (staleness)
5. Update `std` phase status to `in_progress`

**Scenario-list input (no STP):** look for the input first, in Step 2's order.
A ticket with a scenario list and no STP starts at this phase: `state.py check`
passes it without the `stp` prerequisite and the `stp_review` gate, since there
is no STP to complete or approve. When the ticket has no state file yet, run
`state.py init` first (pipeline-state, Integration Pattern). Note in the report
which input was used.

**If prerequisites not met:** Show the suggestion (e.g., "Run `/stp-builder` first") and exit.

**If approval gate blocks:** Show message: "STP Review is awaiting human approval.
Approve the reviewed STP from the dashboard, or run
`/approve {JIRA_ID} stp`. (The review cycle runs automatically
inside `/stp-builder`; if no review report exists yet, run
`/review-stp {JIRA_ID}` and `/refine-stp {JIRA_ID}`.)" and exit.

**If STP is stale:** Show warning but continue. The user can choose to re-run
`/stp-builder` if needed.

## Step 0.6: Parse Priority Filter (if provided)

Scan `$ARGUMENTS` for the `--priority=X` flag:

1. **Extract priority value:**
   - Pattern: `--priority=(p0|p1|p2)` (case-insensitive)
   - If found, normalize to uppercase: `priority_filter = "P0"`, `"P1"`, or `"P2"`
   - If not found, set `priority_filter = null` (generate all stubs)

2. **Validate priority value:**
   - If flag is present but value is invalid (not p0/p1/p2), report error:

     ```text
     Error: Invalid priority value.
     Use --priority=p0, --priority=p1, or --priority=p2
     ```

   - Exit command

3. **Log filter status:**
   - If `priority_filter` is set: "Filtering stub generation to priority
     {priority_filter}"
   - If null: "Generating stubs for all priorities"

**Note:** The STD YAML always contains all scenarios regardless of priority
filter. Only test stubs are filtered. This allows multiple incremental PRs
for design review (P0 stubs → P1 stubs → P2 stubs) while keeping the STD
YAML complete.

## Step 1: Parse the Jira ID

Extract the Jira ID from `project_context.jira_id` (e.g., MYPROJ-12345, PROJ-494).

## Step 2: Verify the Input Exists

**CRITICAL: STD generation requires one of two inputs.** Check in this order:

1. **STP** — `outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md`
2. **Scenario list** — `outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml`

**If the STP exists:** use it (it wins if both are present) and proceed to Step 3.

**If only the scenario list exists:** validate it before use —

```bash
python3 skills/std-reviewer/validate_std.py --scenarios \
  outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml
```

Exit code 1: relay the errors and exit. Otherwise proceed to Step 3 with the
scenario list as the input. This is the path for work that has no STP — bug
fixes, smaller features, and scenarios imported from an external test case
management system. The scenario list format is documented in **std-orchestrator
Step 1B**. For Polarion, the **polarion-migration** skill writes one list per
team (`migrate.py scenarios`).

**If neither exists:**
- Inform the user: "No STP or scenario list found for {JIRA_ID}. Run
  `/stp-builder {JIRA_ID}` first, or provide a scenario list at
  `outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml` (see std-orchestrator Step 1B)."
- Exit - do not proceed with STD generation

## Step 3: Generate STD YAML (Internal Format)

Use the Skill tool to invoke the std-orchestrator skill:

**Tool:** Skill
**Parameters:**
- skill: "std-orchestrator"
- args: "{JIRA_ID}"

The std-orchestrator skill will:
1. Read the input resolved in Step 2 — the STP file at
   `outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md`, or the scenario list at
   `outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml`
2. Parse Section III (Requirements-to-Tests Mapping table) — STP input only
3. Extract all test scenarios
4. Generate comprehensive STD YAML file:
   - Output: `outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml`
5. Validate STD YAML

## Step 4: Generate Test Stubs (The Actual STD)

After STD YAML is generated, generate test stubs with PSE docstrings.

Use the Skill tool to invoke stub-generator:

**Tool:** Skill
**Parameters:**
- skill: "stub-generator"
- args: "{JIRA_ID} {priority_filter}"
  (e.g., "PROJ-123 P0" if filtering, "PROJ-123" if not)

The stub-generator discovers enabled language configs from
`{project_context.config_dir}/`, maps STD scenarios to languages (by tier
or full-coverage), and generates stubs in the appropriate framework:
- Stubs are written to `outputs/{JIRA_ID}/std/{language}-tests/` (one directory per tier language)

Feature toggle checking and tier-to-language routing happen inside the
stub-generator — no pre-filtering needed here.

## Step 5: Report to User

Once complete, show the user:

```
✅ STD Generation Complete!

📄 Input: {the STP or scenario list path resolved in Step 2}

📊 Summary:
- Scenarios: {TOTAL_COUNT}
- STD YAML: {JIRA_ID}_test_description.yaml (internal format)

📁 STD Output (for review):
{for each language with stubs generated:}
- outputs/{JIRA_ID}/std/{language}-tests/ ({COUNT} test stubs)

📋 Phase 1 Checklist:
- [ ] STP link (or Jira link, with no STP) in the module docstring and in every test
- [ ] Tests grouped in class with shared preconditions
- [ ] Each test has: Preconditions, Steps, Expected
- [ ] Each test verifies ONE thing with ONE Expected (a migrated Polarion case keeps
      all its source's expected results in one stub)
- [ ] Python test bodies contain only PSE docstring (no `pass`); Go stubs use PendingIt() with Skip()

✅ Ready for design review!

📌 Next steps:
1. Automated review runs next (see Step 7) — the review report and verdict
   follow this summary
2. Approve the reviewed STD (dashboard, or /approve {JIRA_ID} std)
3. Submit PR for design review
4. After approval, run /generate-tests {JIRA_ID}
```

---

## Output Structure

```
outputs/{JIRA_ID}/std/
├── {JIRA_ID}_test_description.yaml     (STD YAML - internal format)
├── go-tests/                           (stubs for the scenarios routed to Go)
│   └── {feature}_stubs_test.go         (PendingIt + PSE comments)
└── python-tests/                       (stubs for the scenarios routed to Python)
    └── test_{feature}_stubs.py         (__test__=False + PSE docstrings)
```

Which tier goes to which language is project config, not a fixed mapping
(stub-generator Steps 2-3): only the directories for the languages in use exist.

---

## Workflow Overview

```
User: /std-builder {JIRA_ID}
  ↓
0. Resolve project: project-resolver → project_context
  ↓
1. Verify the input exists: the STP (outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md),
   or a scenario list (outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml)
  ↓
2. Generate STD YAML (internal):
   → outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml
  ↓
3. Generate test stubs (respecting feature toggles), one directory per language:
   → outputs/{JIRA_ID}/std/go-tests/*_stubs_test.go (scenarios routed to Go)
   → outputs/{JIRA_ID}/std/python-tests/test_*_stubs.py (scenarios routed to Python)
  ↓
4. Report results:
   STD complete - ready for design review
  ↓
5. Auto-chain review (skipped when std_review toggle is false):
   → /review-std → outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md
   → /refine-std --address-findings --no-notes, when there are critical or major findings
```

---

## Error Handling

**If neither the STP nor a scenario list is found:** see Step 2.

**If STP Section III is empty:**
- Error message: "No test scenarios found in STP Section III"
- Suggestion: "Verify STP file is complete and contains Requirements-to-Tests Mapping table"
- Exit

**If std-orchestrator skill fails:**
- Display error message from skill
- Show partial results if any
- Suggest reviewing errors and re-running

**If stub generation fails:**
- Show which stubs were generated successfully
- Report which scenarios failed
- STD YAML is still available for manual review

---

## Prerequisites

**Before running this command:**
1. ✅ An STP with Section III scenarios (run `/stp-builder {JIRA_ID}` first), or a
   scenario list at `outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml`
   (std-orchestrator Step 1B)

---

## Example Usage

**Step 1: Generate STP**
```
User: /stp-builder {JIRA_ID}
Output: outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md
```

**Step 2: Generate STD (YAML + Stubs)**
```
User: /std-builder {JIRA_ID}
Output:
   - outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml (internal)
   - outputs/{JIRA_ID}/std/{language}-tests/ (one directory per language the scenarios route to)
```

**Step 3: After Design Review - Generate Implementation**
```
User: /generate-tests {JIRA_ID}
User: /generate-tests {JIRA_ID}
Output: Full working test implementations
```

---

## Step 6: Update Pipeline State (on completion)

When `std_review` is off, Step 7 will not run the mechanical validator, so run it
now, before completing the phase. If it fails, fail the phase (below) with its
errors instead of completing it:

```bash
python3 skills/std-reviewer/validate_std.py \
  outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml \
  --stubs outputs/{JIRA_ID}/std/python-tests outputs/{JIRA_ID}/std/go-tests
```

In tier mode add `--config-dir {project_context.config_dir}`: without it the
validator cannot know which tiers have `enabled: false`, and fails their
scenarios for having no stub.

After all generation completes successfully:

**Tool:** Skill
**Parameters:**
- skill: "pipeline-state"
- args: "complete-phase {JIRA_ID} std"

First compute the STP checksum with a real command — never write the hash from
memory (a fabricated value silently defeats the STD-staleness gate). With a
scenario list there is no STP: checksum the list file instead, and pass
`scenario_list` (its path) and `scenario_list_checksum_at_generation` in place of
`stp_checksum_at_generation`.

**Tool:** Bash
**Command:** `shasum -a 256 outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md | cut -d ' ' -f 1`

Pass phase-specific data (use the computed hash, prefixed `sha256:`):
```yaml
output: "outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml"
stp_checksum_at_generation: "sha256:{COMPUTED_HASH}"
scenario_counts:
  total: {TOTAL_COUNT}
  tier1: {TIER1_COUNT}
  tier2: {TIER2_COUNT}
stubs:
  - language: go
    path: "outputs/{JIRA_ID}/std/go-tests/"
    count: {GO_STUB_COUNT}
  - language: python
    path: "outputs/{JIRA_ID}/std/python-tests/"
    count: {PYTHON_STUB_COUNT}
```

If generation **fails**, update with:
- skill: "pipeline-state"
- args: "fail-phase {JIRA_ID} std"

After state update, show the **next-step suggestion** from the response.

---

## Step 7: Review & Refine (automatic)

The STD just generated is a draft. Chain the review cycle now — do not stop
and wait for the user to trigger it. Review and refinement stay separate
commands with separate artifacts and verdicts (they are chained, not merged):
the reviewer runs in its own context against the STP and STD artifacts, so it
can genuinely reject what the generator produced.

**Check the `std_review` toggle first:** if
`project_context.feature_toggles.std_review` is false, skip this step and
report the STD as generated but unreviewed. Do not invoke review or refine.

1. Invoke the review:

   **Tool:** Skill
   **Parameters:**
   - skill: "review-std"
   - args: "{JIRA_ID}"

   This produces `outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md` with a
   verdict (APPROVED / APPROVED_WITH_FINDINGS / NEEDS_REVISION).

2. **If the review has any CRITICAL or MAJOR findings** (verdict
   `NEEDS_REVISION`, or `APPROVED_WITH_FINDINGS` with 1+ major), invoke the
   refine loop:

   **Tool:** Skill
   **Parameters:**
   - skill: "refine-std"
   - args: "{JIRA_ID} --address-findings --no-notes"

   This iterates fix → re-review until 0 critical AND 0 major findings, or
   its iteration / no-improvement cap is hit. MINOR findings are not
   targeted. Skip this invocation when the review has 0 critical and 0 major
   (APPROVED, or APPROVED_WITH_FINDINGS with minors only).

Close with a short summary: initial verdict → final verdict (and refinement
iterations, if the loop ran), then the next step — `/generate-tests {JIRA_ID}`,
noting that the `std_review` approval gate still requires a human to approve
the reviewed STD first (dashboard, or `/approve {JIRA_ID} std`).
The automatic review does not self-approve the gate.

**Failure isolation:** if review or refinement fails, do NOT delete or
regenerate the STD. Report the saved STD paths, the sub-command's error, and
the manual recovery (`/review-std {JIRA_ID}`, then `/refine-std {JIRA_ID}` if
needed). A failed review leaves a draft STD — that is strictly better than no
STD.

---

## Notes

- **STD = Test stubs with docstrings** (per SOFTWARE_TEST_DESCRIPTION.md)
- **STD YAML = Internal format** (for automation, not for review)
- **Two-phase workflow:**
  - Phase 1 (this command): Generate stubs for design review
  - Phase 2 (/generate-*-tests): Generate full implementation
- **Test stubs are excluded from execution:**
  - Go: `PendingIt()` with `Skip()`
  - Python: `__test__ = False` with docstring-only body

---

**End of STD Builder Command**
