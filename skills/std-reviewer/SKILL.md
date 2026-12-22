---
name: std-reviewer
description: Semantic QE review of STD YAML and test stubs against STP traceability, pattern correctness, and PSE quality
model: inherit
version: 1.1.0
---

# STD Reviewer Skill

**Phase:** Post-Generation Review · **User-Invocable:** false
Invoked by the **review-std** command after `/std-builder` generates an STD.

## Purpose

A comprehensive **semantic QE review** of a generated STD (YAML + test stubs):
traceability to the source STP, pattern matching correctness, test step quality, PSE
docstring quality, and code generation readiness.

**Zero-trust principle:** never trust STD metadata counts — count actual scenarios. Never
trust traceability claims — verify every requirement_id against the source STP.

## How to Run

**Step 1 — mechanical checks (always run the script; never re-do these by
hand).** From the repo root:

```bash
python3 skills/std-reviewer/validate_std.py <std_yaml> \
  [--stp <stp_file>] [--stubs DIR ...] [--priority P0] [--polarion-lint] [--stub-marks MARK ...] \
  [--config-dir DIR] [--yaml]
```

The STP defaults to `document_metadata.stp_reference.file` and the stub dirs to
the `*-tests/` directories next to the STD YAML, so the usual invocation is just
the STD path. Add `--polarion-lint` when `project_context.feature_toggles.polarion_lint`
is true: every Python stub's `def` line must then carry `# noqa: PID001`
(`stubs.polarion_lint`). Add `--stub-marks <marks>` when `project_context.stub_marks`
is set: every Python stub test must carry `@pytest.mark.<mark>` for each
(`stubs.stub_marks`). Add `--config-dir {project_context.config_dir}` in tier mode
(the directory holds the project's `tier*.yaml`): a scenario of a tier that a
config with `enabled: false` names, and that no enabled config takes, then needs
no stub and must have none (`stubs.coverage`), and every Python stub of a tier
whose config lists `markers` must list them under its own `Markers:`, or under
its class's when every test of the class is in that tier (`stubs.tier_markers`).
With no shell, check that by hand too, like the rest.

- Exit code 0: no errors (warnings may still be listed — relay them).
- Exit code 1: at least one FAIL — every listed error is a finding.
- `--yaml` prints the machine-readable report; default is a PASS/FAIL table.

**No shell available** (a read-only agent, or a harness without a command
tool): the checks are still mandatory. Do each one listed below by hand from the
files — count, compare id sets, read every stub — apply the same severity
mapping, and state `Mechanical checks: done by hand (no shell)` in the report so
a reader knows they were not run by the script. Never skip them and never report
a check as passing that you did not perform.

The script deterministically covers: metadata required fields; `stp_reference`
file existence; every declared count (`total_scenarios`, `p0/p1/p2_count`,
per-type counts, `tier_counts`, `new_count`, `existing_coverage_count`) against
the scenario array; per-scenario required fields, `test_id` format and Jira
match, duplicate ids, priority and coverage_status values, empty
`test_execution`; every EXISTING/PARTIAL_COVERAGE `covered_by` entry names a
test that exists (`coverage.claims_exist`: its `test_file` is in a checkout, a
file or package directory, and defines `test_function`; checkouts default to the
`*_REPO_PATH` variables, or pass `--checkouts DIR...`; a file in no checked-out
repo is a warning, not verifiable here). The fix for a failure is to cite the
real test (the message names it when it is in another file) or to mark the
scenario NEW; STP Section III requirement -> STD scenario coverage both
ways (gaps and orphans) by set difference; STP vs STD scenario counts; and per
stub file: module reference header, per-test reference line, the Python
`[TS-...]` docstring id tag, no `@pytest.mark.qf_test_id` on a stub (pytest still
imports the module, so a `--strict-markers` repo that does not register the mark
fails collection), PSE sections, collection disabled, implementation leakage,
and stub <-> scenario coverage by id (EXISTING_COVERAGE scenarios, and with
`--config-dir` those of a disabled tier, have no stub). The reference is `STP:` when the STD has an STP and
`Jira:` when it does not (bug fixes and other non-STP inputs) — exactly one of
the two, per test. With no STP, `document_metadata.jira_url` replaces
`stp_reference`. A scenario with its own `jira_url` must be linked by that exact
URL in its test. A scenario with a `polarion_id` (one id, or a list) must list
`polarion("ID")` for each under its test docstring's `Markers:`, and no stub
may carry a live `pytest.mark.polarion` with a real id (a repo's sync job can
mark the case Automated from it). A scenario whose `source_pse` is
`partial` or `missing` needs a `Source:` line naming the proposed sections.

**Map to severity:** a `traceability.*` or `scenarios.test_execution_present`
error is **CRITICAL**; every other error is **MAJOR**; warnings are **MINOR**
unless a dimension below says otherwise.

**Step 2 — semantic checks (the ONLY LLM part of this skill).** After the script
runs, review what a regex cannot decide: whether an Expected is measurable,
whether Steps smuggle in verification, whether a scenario meaningfully matches
its STP row, pattern correctness, PSE wording quality, and the repo_rules
judgments below. Do not re-count, re-grep, or re-derive anything in the list
above — the script already decided it.

## Two-Layer Review Architecture

- **Layer 1 (General):** shared pipeline rules embedded in this file — always active.
- **Layer 2 (Project-specific):** pattern mappings, helper libraries, and code
  conventions from `{project_context.config_dir}/review_rules.yaml`, passed as context
  by review-std.

Loaded `std_rules.*` keys refine individual dimensions (pattern tables, decorator maps,
test ID formats, timeout ranges, stub conventions). The full key→dimension mapping table
is in **`reference/key-maps.md`** in this skill directory — Read it only when
review_rules is actually loaded and you need to resolve a key. **Graceful degradation:**
with no `review_rules.yaml`, all dimensions still apply using the built-in general rules;
config adds precision, never coverage.

## Input

```yaml
std_yaml_path: "outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml"
stp_file_path: "outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md"
go_stubs_dir: "outputs/{JIRA_ID}/std/go-tests/"       # may not exist
python_stubs_dir: "outputs/{JIRA_ID}/std/python-tests/" # may not exist
project_context: <from project-resolver, includes repo_rules>
review_rules: <from review_rules.yaml, if available>
```

### repo_rules Integration

When `project_context.repo_rules` holds the target repo's own rules (`agents_rules`,
`std_format`), validate the stubs against what those files state: markers the suite adds
by itself, forbidden constructs, fixture naming, helper placement, how dependent tests
are declared, `__test__ = False` placement, docstring layout and wording. **Severity:
MAJOR** for any violation — these are the team's own standards and violations cause PR
review friction. Flag only rules a fetched file states, never one carried over from
another team's repository.

QualityFlow's own stub rules apply alongside them: PSE section names exactly
`Preconditions:`, `Steps:`, `Expected:`; `[NEGATIVE]` on failure scenarios; shared
preconditions in the class/module docstring, test-specific ones in the test docstring;
each test verifies ONE thing with ONE `Expected:` assertion; Preconditions in natural
language, no fixture names; the STP link, or the RFE/Jira link when there is no STP, in
the module, class or test docstring, keyed `STP:` / `Jira:` even where a fetched guide's
examples write `STP Reference:`.

`review_persona_<name>` entries, and entries marked `applies_to: [personas]`, are the
team's reviewer personas and the files they share. They belong to the persona passes
(see Reviewer Personas below): do not apply them in the dimensions.

## Output

Review report written to `outputs/{JIRA_ID}/reviews/{JIRA_ID}_std_review.md`.

---

## Review Dimensions

7 dimensions; every finding is classified:

| Severity | Meaning | Impact on Verdict |
|:---------|:--------|:------------------|
| **CRITICAL** | Missing traceability, invalid YAML, or error producing broken tests | Blocks approval |
| **MAJOR** | Quality issue, wrong pattern, or gap to address | Flags for attention |
| **MINOR** | Improvement suggestion / stylistic | Informational only |

---

### Dimension 1: STP-STD Traceability

Verify complete bidirectional traceability between STP and STD.

#### 1a. Forward Traceability (STP → STD)

Parse STP Section III; per row extract Requirement ID, Requirement Summary, Test
Scenario(s), Tier, Priority; search the STD `scenarios` array for a match.

**Matching algorithm (deterministic, in order):**
1. **Requirement ID exact match (required):** STD `requirement_id` must exactly match a
   Section III Requirement ID; no match → orphan.
2. **Scenario text similarity (for multi-scenario requirements):** keyword overlap —
   extract keywords (nouns/verbs, minus stop words); overlap =
   `shared / min(keywords_A, keywords_B)`; ≥ 0.50 counts as a match; multiple matches →
   highest overlap wins.
3. **Tier match** (against `{JIRA_ID}_scenario_tiers.yaml` beside the STP, or the STP's own tags when it has no such file) and 4. **Priority match** (P0/P1/P2): a mismatch is a separate MAJOR
   finding, not a traceability failure.

**Classification:** Full match = ID match AND overlap ≥ 0.50 → traced. Weak match = ID
match, overlap < 0.50 → MAJOR ("scenario text diverges significantly from STP — verify
correct mapping"). No ID match → CRITICAL (orphan).

**Red flags:** **CRITICAL:** STP scenario with no STD scenario (coverage gap).
**MAJOR:** tier or priority mismatch for the same scenario.

#### 1b. Reverse Traceability (STD → STP)

Per STD scenario: `requirement_id` exists in STP Section III; description relates to the
STP row.
**CRITICAL:** STD scenario with no STP row (orphan). **MAJOR:** requirement_id not found
in STP.

#### 1c. Count Consistency

`document_metadata.total_scenarios`, `tier_counts`, and `p0_count` must match actual
array counts. **CRITICAL:** any mismatch.

#### 1d. STP Reference

`document_metadata.stp_reference.file` points to the actual STP file, valid path,
expected pattern. **MAJOR:** wrong path or missing file. An STD built from a
scenario list has no STP: `stp_reference` is null and `document_metadata.jira_url`
takes its place. Do not ask for an STP there. Nor flag what only an STP could
supply: `stp_scenario_id` is null, and `priority_comment` states the source's
own priority.

#### 1e. Priority-Testability Consistency

**CRITICAL:** a P0 scenario whose test_objective/test_steps say it "cannot be verified at
this stage" or "requires infrastructure not yet available" — cannot be both
highest-priority and untestable. Downgrade priority, resolve the blocker, or defer to a
follow-up STD.

#### 1f. Traceability ID Checklist (required on EVERY scenario)

- [ ] `requirement_ids` present and non-empty — copied verbatim from the STP scenario's
  requirement references: Jira keys and/or two-tier `REQ-{JIRA_KEY}-{NN}` ids
  (e.g. `REQ-PROJ-72329-01`).
- [ ] `stp_scenario_id` present — the STP scenario heading id in `TS-{NN}` form
  (e.g. `TS-01`), copied verbatim.

**MAJOR:** either field missing or empty on any scenario.

---

### Dimension 2: STD YAML Structure (v2.1-enhanced)

#### 2a. Document-Level Structure

- [ ] `document_metadata` with all required fields; `std_version` = "2.1-enhanced"
- [ ] `code_generation_config` exists (v2.1); its `std_version` = "2.1-enhanced";
  `package_name` inferred from `owning_sig`
- [ ] `common_preconditions` exists
- [ ] `scenarios` array exists and is non-empty

#### 2b. Per-Scenario Required Fields

Every scenario must have: `scenario_id` (sequential); `test_id` (format per config
`patterns.test_id_format`, default `TS-{JIRA_ID}-{NUM:03d}`); `tier` (a project-defined
tier), or `test_type` in auto mode without `scenario_tiers`; `priority`
("P0"/"P1"/"P2"); `requirement_id` (Jira key); `requirement_ids` (v2.1: non-empty,
verbatim from STP); `stp_scenario_id` (v2.1: e.g. "TS-01", verbatim); `test_objective`
(title, what, why, acceptance_criteria); `test_data` (resource_definitions and/or
api_endpoints); `test_steps` (setup, test_execution, cleanup arrays); `assertions`
(≥1). Tier mode adds, for a scenario whose tier is generated (a tier config with
`enabled: true` takes it): `patterns` (primary + helpers) when the project has a
pattern library for that tier
(`{project_context.config_dir}/patterns/tier{N}_patterns.yaml`), and on a Ginkgo tier
(tier config `framework: "ginkgo-v2"`) also `variables` (closure_scope array),
`test_structure` (describe/context/it) and `code_structure`. Never ask for these four
in auto mode or for a tier with `enabled: false`, for `patterns` where the tier has no
pattern library (`patterns/` is optional, and the generator may not invent pattern
ids), or for the last three on another framework (std-generator: scenario gate,
Ginkgo-only sections).

**CRITICAL:** any required field missing; `test_id` not in the expected format.
**MAJOR:** duplicate `scenario_id`/`test_id`; `tier` not matching any project tier.

#### 2c. v2.1-Specific Checks

**Universal (all tiers):** every scenario with setup steps has corresponding cleanup
steps. **Ginkgo tiers:** `variables.closure_scope` includes the required variables
(config `patterns.closure_scope_required`).

**Per-tier framework checks** — match each scenario's `tier` to its tier config's
`language`/`framework`; do NOT assume which tier uses which language — read the project's
`tier*.yaml`. A tier with `enabled: false` has no framework checks, Ginkgo ones
included: its scenarios carry none of these sections (2b).

*Go (tier config `language: "go"`):* `test_structure.context.decorators` includes Ordered
(if `ginkgo-v2`); code templates use `=` not `:=` for closure variables; `Expect(err)` →
`ExpectWithOffset(1, err)` (if `ginkgo-v2`); closure_scope includes `ctx` and `namespace`
(or per config).

*Python (tier config `language: "python"`):* no Go constructs (Ordered, BeforeAll,
ExpectWithOffset); dependent tests, fixture naming and forbidden constructs follow the
target repo's rules (`repo_rules`) where it states them.

*Cross-framework:* no constructs from one tier's language in a different-language tier's
scenarios.

**MAJOR:** missing required closure_scope variables; missing Ordered on a Go/Ginkgo
scenario; framework mismatch across languages; a dependency mechanism the repo's rules
forbid. **MINOR:** `:=` for a Go closure variable (should be `=`).

---

### Dimension 3: Pattern Matching Correctness

Applies to the scenarios that 2b requires `patterns` for. Any other scenario (auto
mode, a tier with `enabled: false`, a tier with no pattern library) is not reviewed
here: its row in the report's table reads `n/a` with the reason, and having no
`patterns` is never a finding.

#### 3a. Primary Pattern

Per scenario, read test_objective.title and test_steps; verify the primary pattern
matches the dominant action/domain (config `patterns.keyword_to_pattern` when loaded;
otherwise keyword heuristics).
**MAJOR:** pattern doesn't match scenario keywords; no primary pattern. **MINOR:**
too-generic pattern when a more specific one exists.

#### 3b. Helper Library Mapping

`patterns.helpers_required` must include the correct libraries for the matched patterns
(config `patterns.pattern_to_helpers`; otherwise consistency with the pattern and steps).
**MAJOR:** missing required helper. **MINOR:** unneeded extra helper.

#### 3c. Decorator Assignment

Config `patterns.sig_to_decorator` when loaded; otherwise verify tier decorators match
the scenario's tier, SIG/domain decorators match the subject area, and ordering
decorators exist where tests have dependencies. Always: scenario with tier X → decorator
matching tier X; ordered tests → Ordered decorator.
**MAJOR:** wrong tier decorator; missing SIG/domain decorator. **MINOR:** missing Ordered
decorator (should always be present).

#### 3d. Pattern Library Validation

Every `pattern_id` in test_steps must reference a real pattern of its scenario's tier
library (`{project_context.config_dir}/patterns/tier{N}_patterns.yaml`).
**MAJOR:** pattern_id not in the library. **MINOR:** code template diverges significantly
from the library template.

---

### Dimension 4: Test Step Quality

#### 4a. Step Completeness

Per scenario: ≥1 setup step, ≥1 test_execution step, ≥1 cleanup step.
**CRITICAL:** no test_execution steps. **MAJOR:** no cleanup (resource leak).
**MINOR:** no setup (may be intentional via common_preconditions).

#### 4b. Step Quality

Per step: `action` specific and actionable; `command`/code reference where applicable;
`validation` describes the expected outcome; step IDs sequential (SETUP-01, TEST-01, ...).
**MAJOR:** vague action ("Verify it works", "Check the result"); missing validation on a
test_execution step; uncertain verification language ("may be set", "might appear",
"should probably") — verification must be definitive. **MINOR:** non-sequential step IDs.

#### 4b.2. Abstraction Level in Test Steps

Steps and assertions use user-observable language.
**MAJOR:** internal component names ("controller removes", "handler unmounts",
"reconciler updates"); internal API object references where user-facing language
suffices; implementation verbs (reconcile, sync, propagate).
**Acceptable:** user-observable descriptions ("volume is automatically removed from the
running instance"); API-level descriptions when the API is the user interface ("resource
status shows Ready").

#### 4c. Logical Flow

Setup creates resources before execution uses them; cleanup removes what setup created;
no circular dependencies.
**MAJOR:** step references a resource not created in setup. **MINOR:** cleanup misses
some setup resources.

#### 4c.2. STP Customer Use Case Alignment

Cross-reference test setup against the STP's customer use cases — setup should reflect
realistic user workflows.
**MAJOR:** multi-step resource creation where the STP describes a single-shot user
action; setup implying a workflow no real user follows; unnecessary dependencies between
independent scenarios (each independently verifiable unless explicitly modeling a
sequential workflow, e.g. upgrade before/after).
**MINOR:** intermediate verification steps that belong in preconditions ("Verify no
connectivity" as a setup step).

#### 4d. Upgrade Test Structure

Upgrade scenarios (Tier 2, "upgrade" in title/objective) must follow before/after:
(1) verify pre-upgrade, (2) perform upgrade, (3) verify post-upgrade.
**MAJOR:** missing "before" verification (can't detect regression) or missing "after"
verification (incomplete). **MINOR:** not placed in the dedicated upgrade module/
directory structure.

#### 4e. Test Dependency Structure

Dependencies between scenarios must be justified. **Acceptable:** upgrade sequences;
ordered classes with early-failure markers; sequential lifecycle
(create→modify→verify→delete).
**MAJOR:** B depends on A but they test independent features (fragile suites); dependency
chain without an early-failure marker / ordered decorator (failures must cascade);
resource sharing between unrelated scenarios just to save setup cost — prefer
independence over speed.
**MINOR:** justified dependency with no documented direction (`depends_on`/ordering note).

#### 4f. Assertion Quality

Per assertion: `description` specific; `condition` measurable; `priority` assigned
(P0/P1).
**MAJOR:** generic description; no assertions in a scenario. **MINOR:** all assertions P0
(unrealistic — some should be P1).

---

### Dimension 4.5: STD Content Policy

STD artifacts contain design-level content only — no implementation details, invalid
references, or other-phase content.

#### 4.5a. Banned Content

**STD YAML — MAJOR:** `related_prs` or any PR URL list in `document_metadata` (PR URLs
are implementation artifacts belonging in the STP; the STD describes *what* to test, not
*what code changed*); branch names, commit SHAs, or review links in metadata.
**Stub files — MAJOR:** PR URLs/references (`PR #16412`, `github.com/.../pull/...`) in
docstrings; branch/commit references; developer names or assignees (QE Owner "TBD" is
fine).
**MINOR:** references to nonexistent documents; hardcoded local paths.

#### 4.5b. No Implementation Details in Stubs

Stubs describe **what** to test, not **how** — they are design artifacts for review.
**MAJOR:** fixture implementations (yield/return bodies); helper function
implementations; imports of project-internal modules that only make sense at
implementation time; concrete API/SDK calls in stub bodies (pending-marker bodies only).
**Acceptable:** PSE docstrings; pending-marker bodies per project conventions (config
`stub_conventions`, e.g. `PendingIt()` for Go, `pass` for Python); stdlib imports for
type annotations; declarations with descriptive names.

#### 4.5c. Test Environment Separation

Tests assume infrastructure is in place — no environment setup in stubs.
**MAJOR:** infrastructure device creation/configuration; cluster node setup/labeling;
feature-gate enablement code; network/storage provisioning.
**MINOR:** comments describing environment requirements that belong in STP II.3.

---

### Dimension 5: PSE Docstring Quality (Stub Files)

#### 5a. Go Stubs (if present)

Read each `*_stubs_test.go`. Per pending test block: PSE comment block present;
**Preconditions** specific with concrete resources (GOOD: "Running instance with network
interface on test network"; BAD: "Resource exists"); **Steps** numbered, actionable,
unambiguous (GOOD: "1. Patch resource spec to change network reference"; BAD: "1. Change
the network"); **Expected** measurable (GOOD: "Instance connects to new network;
connectivity check succeeds"; BAD: "It works"). Also: each block contains a test_id in
the expected format; module comment references the STP file (not PR URLs); **each
pending block carries its own `STP:` line** (or `Jira:` when the STD has no STP) (a file-level reference does not survive the
test being moved to another module); proper test framework structure (compiles
conceptually).

#### 5b. Python Stubs (if present)

Read each `test_*_stubs.py`. Per test function: PSE docstring in the body; same quality
criteria as Go; **each docstring carries its own `STP:` line** (or `Jira:` when the
STD has no STP) in addition to the module docstring; test collection disabled at module level (per stub conventions); body
contains only the pending marker.

#### 5c. PSE Section Classification (strict)

- **Preconditions** = true BEFORE the test: resource existence, state conditions,
  configuration, data recorded at class/setup level ("MAC address recorded").
- **Steps** = ACTIONS the test performs: API calls, user operations, state changes.
  Never "Verify..." — verification belongs in Expected.
- **Expected** = OBSERVABLE OUTCOMES with HOW to verify, measurable (GOOD: "Connectivity
  check from instance to peer on network2 succeeds with 0% packet loss"; BAD: "Instance
  is connected to network2" — no verification method; GOOD: "Resource status shows Ready
  within expected timeout"; BAD: "Resource works correctly").

**MAJOR:** "Verify..." in Steps; baseline verification in Steps ("Verify no connectivity
before change" — that's a precondition confirming initial state); Expected without a
verification method. **MINOR:** a precondition listed as a Step ("Ensure instance is
running").

**Other red flags:** **CRITICAL:** missing PSE docstring in a stub. **MAJOR:**
generic/vague P, S, or E; missing test_id in name or docstring; missing per-test
`STP:`/`Jira:` reference; PSE not
standalone-readable — a reader without the STP must understand the test; unexplained
abbreviations/domain references need a brief inline explanation (BAD: "1. Perform
measurement X"; GOOD: "1. Measure network connectivity downtime during rolling update").
**MINOR:** PSE references internal mechanisms instead of user actions.

#### 5d. Stub Completeness for Integration Areas

Stubs must cover all integration areas in the STD scenarios.
**MAJOR:** STD has upgrade scenarios but no upgrade stub file; migration scenarios but no
migration stub. **MINOR:** area stubs exist but miss some scenarios (including
snapshot/restore areas). A scenario of a tier the project turned off (Step 1,
`--config-dir`) has no stub by design: never a finding here.

---

### Dimension 6: Code Generation Readiness

Will the STD YAML produce valid, compilable test code?

#### 6a. Variable Declarations

Per `variables.closure_scope` entry: valid identifier and type for the target language;
`initialized_in` is a valid lifecycle hook; `used_in` hooks valid.
**MAJOR:** invalid type; initialized in a hook that runs after its usage hook.
**MINOR:** declared but never referenced in code_structure.

#### 6b. Import Completeness

Cross-reference `patterns.helpers_required` across scenarios against
`code_generation_config.imports`.
**MAJOR:** helper used but import missing. **MINOR:** import listed but unused.

#### 6c. Code Structure Validity

Per `code_structure`: valid framework structure (config `patterns.framework_structure`
when loaded); brackets matched; test_id placeholder in correct format; no syntax errors
in the template.
**MAJOR:** malformed structure. **MINOR:** missing test_id in test block description.

#### 6d. Timeout Appropriateness

Config `std_rules.timeouts` when loaded; otherwise heuristics: long-running operations
(resource creation, migration) need larger timeouts than quick ones (API calls, status
checks).
**MINOR:** oversized timeout for a simple operation; no timeout for a long-running one.

---

## Reviewer Personas

When `project_context.review_personas.std` lists at least one name, apply the
**persona-reviewer** skill after the dimensions and before writing the report, with
`document: std`, the STD YAML and stub paths, the source STP, and the findings above. It
runs one pass per persona file the team keeps in its repo and returns a
`## Persona Reviews` section, defect counts and recommendation lines.

- Add its defect counts to this review's: the verdict, the Summary table and the
  machine-readable block cover the dimension findings **plus** the persona defects.
- Its *waiting on a person* items are not findings and change no count.
- A persona that did not fully run caps confidence at MEDIUM.

With no personas configured, skip this section: the report has no `## Persona Reviews`
and is exactly what it was. Nothing in it, or in the run's output, mentions personas:
no summary line, no "0 of 0", no Confidence Notes row. Skip it too in the PR fix loop (`/fix-pr`, pr-fix-agent), whose
re-review checks its own fixes against the dimensions only.

---

## Review Report Format

Markdown with these sections, in order:

1. `# STD Review Report: {JIRA_ID}` + header lines: Reviewed (STD YAML, STP source, Go
   stubs dir or "N/A", Python stubs dir or "N/A"), Date, Reviewer `QualityFlow Automated
   Review (v1.1.0)`, Review Rules Schema
   (`review_rules._extraction_metadata.schema_version` or "N/A").
2. `## Verdict: {APPROVED | APPROVED_WITH_FINDINGS | NEEDS_REVISION}` — human-readable.
3. `## Summary` — table: Dimensions reviewed (X/7), Critical/Major/Minor finding counts,
   Confidence (HIGH/MEDIUM/LOW).
4. `## Traceability Summary` — table: STP scenarios, STD scenarios, forward coverage
   STP→STD (X/Y, %), reverse coverage STD→STP (X/Y, %), orphan STD scenarios, missing
   STD scenarios.
5. `## Findings by Dimension` — one subsection each for Dimensions 1, 2, 3, 4, 4.5, 5,
   6. Dim 3: per-scenario table `Scenario | Primary Pattern | Helpers | Decorators |
   Status (PASS/WARN/FAIL, or n/a where Dimension 3 does not apply)`. Dim 4:
   per-scenario table `Scenario | Setup | Execution | Cleanup | Assertions | Status`.
   Dim 5: findings per stub file, split Go/Python. Others: findings prose.
   With reviewer personas configured, `## Persona Reviews` follows here (the
   persona-reviewer skill's section), and the Summary table gains a row
   `Persona defects (included in the counts)`.
6. `## Recommendations` — numbered, severity-ordered, each prefixed
   **[CRITICAL]**/**[MAJOR]**/**[MINOR]**.
   A persona's defect also carries its persona: `**[MAJOR] [developer]**`.
7. `## Confidence Notes` — factor table (STD YAML parseable; STP available; Go stubs
   present; Python stubs present; pattern library available; all scenarios reviewed;
   review rules loaded — YES/NO each) + confidence rationale.
8. The machine-readable verdict block — the very last content in the file.

Abbreviated example:

````markdown
# STD Review Report: PROJ-123
## Verdict: NEEDS_REVISION
## Summary
| Metric | Value |
|:-------|:------|
| Critical findings | 1 |
## Traceability Summary
| Forward coverage (STP→STD) | 11/12 (92%) |
## Findings by Dimension
### Dimension 1: STP-STD Traceability
...
## Recommendations
1. **[CRITICAL]** ...
## Confidence Notes
```yaml
verdict: NEEDS_REVISION
critical_count: 1
major_count: 3
minor_count: 2
```
````

## Machine-Readable Verdict Block (required)

The report MUST end with exactly one fenced yaml block as its final content:

```yaml
verdict: APPROVED | APPROVED_WITH_FINDINGS | NEEDS_REVISION
critical_count: N
major_count: N
minor_count: N
```

Exactly these four keys; `verdict` is one of the three values; counts are integers
matching the Summary table. Persona defects are in the counts; items waiting on a
person are not. This block supplements — never replaces — the human-readable
`## Verdict:` line and does not change verdict semantics.

---

## Verdict Criteria

| Verdict | Criteria |
|:--------|:---------|
| `APPROVED` | 0 critical findings, 0 major findings |
| `APPROVED_WITH_FINDINGS` | 0 critical findings, 1+ major or minor findings |
| `NEEDS_REVISION` | 1+ critical findings |

---

## Confidence Scoring

| Level | Criteria |
|:------|:---------|
| `HIGH` | STD YAML valid, STP available, stubs present, pattern library available, all 7 dimensions reviewed, review rules `default_ratio <= 0.30` |
| `MEDIUM` | STD YAML valid and STP available, but stubs or pattern library missing, OR review rules `default_ratio <= 0.60` |
| `LOW` | STD YAML valid but STP unavailable (STD-only review), OR review rules `default_ratio > 0.60` |

A configured reviewer persona that did not run, or ran with an input missing, caps the
level at MEDIUM.

When `review_rules._extraction_metadata.default_ratio > 0.50`, add to Confidence Notes:
"Review precision reduced: {X}% of rules using generic defaults. Consider adding
project-specific `review_rules.yaml` or enabling `repo_files_fetch`."

---

## Error Handling

- **STD YAML not found:** return error, no review report.
- **STD YAML invalid:** CRITICAL finding; attempt partial review of what parses.
- **STP not found:** skip Dimension 1 (traceability); confidence LOW; note in report.
- **Stub files not found:** skip Dimension 5 (PSE quality); note in report.
- **No pattern library for a tier:** Dimension 3 does not apply to that tier's
  scenarios (2b); note in report.
- **project_context unavailable:** skip pattern library and import checks; note in report.
- **review_rules.yaml not found:** general rules only (all dimensions still apply,
  reduced precision); note in Confidence Notes.

---

**End of STD Reviewer Skill**
