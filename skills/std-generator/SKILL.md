---
name: std-generator
description: Generate comprehensive v2.1-ENHANCED STD YAML with pattern metadata, variables, test structure from ALL STP scenarios (single file)
model: inherit
---

# STD Generator Skill (v2.1-enhanced)

## Purpose

Transforms **all scenarios** from a Software Test Plan (STP) into **ONE comprehensive v2.1-ENHANCED** Software Test Description (STD) YAML file with:

- Shared metadata and common preconditions
- **code_generation_config** (NEW in v2.1): imports, context init, timeout mappings
- **variables section per scenario** (NEW in v2.1, Ginkgo tiers): closure-scoped variable declarations
- **test_structure section per scenario** (NEW in v2.1, Ginkgo tiers): decorator placement, SIG() wrapper
- Detailed specifications for each scenario
- **Pattern metadata** (patterns, helpers, decorators, code templates)
- **Fixed code templates** (v2.1): no variable shadowing, ExpectWithOffset, auto-generated cleanups
- **Production-ready** for code generation (compiles without errors)

**Key Features:**

- Generates ONE file for ALL scenarios (not one file per scenario)
- Automatically adds pattern metadata to every scenario that has a pattern library
  to draw on (PATTERN ENHANCEMENT, scenario gate)
- Infers helper libraries from matched patterns
- Generates code templates from pattern library
- Ready for downstream code generation

## Repo Rules Integration

`project_context.repo_rules` carries the target repository's own rules, fetched at
run time from the files the project lists under `repo_files` in `repositories.yaml`
(project-resolver Step 2). Apply what each fetched file states; where it differs
from a default in this skill, the file wins:

- **`repo_rules.std_format`** (the repo's STD guide): PSE wording, `[NEGATIVE]`,
  `Parametrize:` and `Markers:` syntax, shared vs test-specific preconditions,
  `__test__ = False` placement.
- **`repo_rules.agents_rules`** (the repo's AGENTS.md or contributing rules): markers
  the suite adds by itself and so must not be emitted, forbidden constructs, fixture
  naming, how dependent tests are declared.
- **`repo_rules.testing_tiers`** (the project's tier definitions): use them, with
  `project_context.scenario_tiers`, to classify scenarios.

Apply only rules a fetched file states. With none fetched, this skill's defaults
apply, and no other team's conventions are assumed. Two things stay fixed whatever
a guide's own examples show, because validate_std.py checks them: the PSE section
names `Preconditions:`, `Steps:`, `Expected:`, and the reference keyword `STP:`, or
`Jira:` when there is no STP (never `STP Reference:`). The STP link, or the RFE/Jira
link when there is no STP, goes in the module, class or test docstring;
stub-generator writes it in the module docstring and in every test.

These rules affect the `classification`, `test_structure`, and PSE docstring generation
within each scenario in the STD YAML.

## Input Required

- `scenarios`: Array of ALL scenario rows from STP Section III
  - Each scenario has:
    - `scenario_id`: Scenario number (e.g., 1, 2, 3)
    - `tier`: Tier classification (e.g., "Tier 1", "Tier 2")
    - `priority`: Priority (e.g., "P0", "P1", "P2")
    - `description`: Scenario description text
    - `std_notes` (optional): test design kept out of the STP — work each note
      into this scenario's preconditions, steps or expected results
    - `requirement_id`: Requirement ID (e.g., "PROJ-59657")
    - `requirement_ids` (optional): Full requirement reference list for this
      scenario (Jira keys and/or fine-grained `REQ-{JIRA_KEY}-{NN}` ids) —
      copy verbatim into the STD scenario's `requirement_ids`
    - `stp_scenario_id`: The STP scenario's own heading id (e.g., "TS-01") —
      copy verbatim into the STD scenario's `stp_scenario_id`
    - `external_id`, `polarion_id`, `jira_url`, `source_pse`,
      `source_missing`, `step_results`, `review_note` (optional, scenario-list
      input only): the source system's id, the Polarion test case id, the
      scenario's own Jira link, which PSE sections the source had, each step's
      own expected result, and the team's correction — copy each verbatim into
      the STD scenario (std-orchestrator Step 1B says how they shape the PSE)
- `stp_context`: Context from the STP document
  - `jira_issue` / `jira_summary`: Jira ticket ID and summary — from a
    scenario list (std-orchestrator Step 1B), its `context.jira_id` / `context.title`
  - `feature_description`: Feature overview (from Feature Overview section)
  - `related_prs`: List of GitHub PRs (from Metadata)
  - `api_endpoints`: API endpoints (from Section I.3 API Extensions, if applicable)
  - `known_limitations`: Known limitations (from Section I.2)
  - `test_environment`: Test environment requirements (from Section II.3)
- `source_constants` (optional): Array of literal constants, from the STP's Source Constants
  section and from the collected Jira/PR data (std-orchestrator Steps 1.5 and 1.6)
  - Each constant has:
    - `name`: Constant identifier (e.g., "SENTINEL", "SCRIPT_PATH")
    - `value`: Exact value from source code (verbatim, never paraphrased)
    - `source_file`: File where the constant was found
    - `line`: Line number (or `—` for PR-derived paths)
  - Example:

    ```yaml
    source_constants:
      - name: "SENTINEL"
        value: "# --- managed section - do not edit ---"
        source_file: "pkg/scripts/sync.sh"
        line: 14
    ```

- `stp_file_path`: Path to source STP file (e.g., `outputs/PROJ-66855/stp/PROJ-66855_test_plan.md`)

## Output

**Single comprehensive STD YAML file:**

- Filename: `{JIRA_ID}_test_description.yaml`
- Example: `PROJ-66855_test_description.yaml`
- Location: `outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml`
- Size: Variable (~100-200 lines per scenario + 100 lines shared metadata)
- Format: Valid YAML with document metadata + scenarios array

**Structure:**

```yaml
# Document Metadata (shared)
document_metadata: {...}
code_generation_config: {...}
common_preconditions: {...}

# Scenarios Array (one entry per STP scenario, fields in Section 3)
scenarios:
  - scenario_id: "1"
    test_id: "TS-{JIRA_ID}-001"
  - scenario_id: "2"
    test_id: "TS-{JIRA_ID}-002"
```

The file is ONE YAML document: never write `---` separators. `yaml.safe_load`
rejects a multi-document stream, so validate_std.py exits 2 without checking
anything.

---

## Template Resolution

When generating an STD, read templates from `{project_context.config_dir}/templates/std/`
if available (provides project-specific values for infrastructure, operators, tools, etc.).
Fall back to the generic skeleton in this skill's `templates/std_template_comprehensive.yaml`
when `config_dir` is null (auto-discovery mode).

---

## STD Structure (2 Main Sections + Scenarios Array)

### Section 1: document_metadata

**Purpose:** Shared metadata for the entire test suite

**Required fields:**

```yaml
document_metadata:
  std_version: "2.1-enhanced"
  generated_date: "YYYY-MM-DD"
  jira_issue: "{JIRA_ID}"                 # scenario list: context.jira_id
  jira_summary: "{Jira issue summary}"    # scenario list: context.title
  source_bugs: ["{PROJ-XXXXX}", ...]  # If applicable
  stp_reference:
    file: "outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md"
    url: "{MERGED_STP_URL}"  # Set by std-orchestrator Step 1.7; null otherwise
    version: "v1"
    sections_covered: "Section III - Requirements-to-Tests Mapping"
  # No STP (scenario-list input): stp_reference is null and this Jira link,
  # from the list's context, is the stubs' reference instead.
  jira_url: "{JIRA_URL}"
  scenario_list:                                  # scenario-list input only
    file: "outputs/{JIRA_ID}/input/{JIRA_ID}_scenarios.yaml"
    source: "{the list's source, e.g. polarion}"

  # related_prs is internal metadata for code generation context.
  # It MUST NOT be propagated to Phase 1 stub module docstrings.
  # Stub module docstrings carry only the `STP:` and `Jira:` lines.
  related_prs:
    - repo: "{org/repo}"
      pr_number: {number}
      url: "{PR_URL}"
      title: "{PR title}"
      merged: true

  # Optional — omit if project doesn't use SIGs.
  owning_sig: "{sig-name}"
  participating_sigs: ["{sig-1}", "{sig-2}"]

  total_scenarios: {count}
  # Count by the label the scenarios carry, and omit the other set entirely:
  # tier_counts when they carry `tier` (tier mode, or auto mode with
  # scenario_tiers), the per-type counts when they carry `test_type`
  # (auto mode without scenario_tiers).
  tier_counts:
    "Tier 1": {count}
    "Tier 2": {count}
    # one key per tier the scenarios use (tier*.yaml configs, or scenario_tiers)
  unit_count: {count}
  functional_count: {count}
  integration_count: {count}
  e2e_count: {count}
  p0_count: {count}
  p1_count: {count}
  existing_coverage_count: {count}  # scenarios with EXISTING_COVERAGE status
  new_count: {count}                # scenarios with NEW status
  test_strategy_mode: "tier|auto"
```

**Derivation:**

- Extract from STP metadata table (Section I)
- Count scenarios by tier or test_type (whichever label they carry) and by priority
- Count scenarios by coverage_status
- List all related PRs from STP Section II.4

---

### Section 1.5: code_generation_config (NEW IN v2.1)

**Purpose:** Code generation configuration for downstream test file generation

**Mode-dependent population:**

#### Tier mode (`test_strategy: "tier"`)

Read from `{project_context.config_dir}/code_generation_config.yaml`. This file
contains all project-specific values: framework, imports, context init, timeout
constants, helper library mappings, and inference rules.

#### Auto mode (`test_strategy: "auto"` or `config_dir: null`)

Populate from `test_strategy` output (from test-strategy-resolver skill):

```yaml
code_generation_config:
  std_version: "2.1-enhanced"
  framework: "{test_strategy.framework}"           # e.g., "testing"
  assertion_library: "{test_strategy.assertion_library}"  # e.g., "testify"
  language: "{test_strategy.language}"              # e.g., "go"
  package_name: "{test_strategy.package_name}"      # e.g., "cli"

  # Co-located test placement
  target_test_directory: "{resolved_directory}"     # e.g., "internal/cli"
  filename_prefix: "qf_"                            # prefix for generated test files ("test_qf_" for Python)

  imports:
    standard: "{test_strategy.imports.standard}"
    framework: "{test_strategy.imports.framework}"
    project: "{test_strategy.imports.project}"

  # Omit project-specific fields in auto mode:
  # context_init, dot_imports, project-specific import groups,
  # timeout_constants, helper_library_imports
```

**Resolving `target_test_directory` (auto mode):**

1. From the PR diff `changed_files`, identify ALL package directories
   where production code was modified (e.g., `internal/cli/run.go` → `internal/cli`)
2. Verify each directory contains existing `_test.go` files (confirming
   tests belong there)
3. If a single directory dominates the changes, use it as the primary value
4. If multiple directories changed, set `target_test_directory` to the
   primary directory AND add a `target_test_directories` list field:

   ```yaml
   target_test_directory: "internal/cli"          # primary (most changes)
   target_test_directories:                        # all candidate packages
     - "internal/cli"
     - "internal/forge/github"
     - "internal/harness"
   ```

5. If no `.go` files changed (e.g., only shell scripts or docs), derive
   from `imports.project` entries — translate each import path to a
   filesystem path relative to the module root (e.g.,
   `github.com/org/repo/internal/cli` → `internal/cli`)
6. **Never set to `null`.** If nothing resolves from changed files or
   imports, scan test scenarios for referenced functions/types and resolve
   their packages. As a last resort, use the module root directory.

The test generator uses `target_test_directories` (plural) when available
to distribute tests per-scenario to the correct package. When only
`target_test_directory` (singular) is set, it still resolves per-scenario
placement from each scenario's referenced imports.

Skip project-specific fields (context_init, dot_imports, project-specific import
groups, timeout constants, helper_library_imports) when in auto mode. These are
project-specific and have no meaning for auto-detected projects.

#### Tier mode — code_generation_config schema

In tier mode, the `code_generation_config` section is populated from
`{project_context.config_dir}/code_generation_config.yaml`. The file provides:

```yaml
code_generation_config:
  std_version: "2.1-enhanced"
  framework: "{from config}"              # e.g., "ginkgo-v2"
  assertion_library: "{from config}"      # e.g., "gomega"
  language: "{from config}"               # e.g., "go"
  package_name: "{INFER_FROM_SIG}"        # resolved via config package_name_rules

  target_test_directory: "{INFER_FROM_SIG_AND_COMPONENT}"
  filename_prefix: "qf_"

  context_init: [...]                     # from config
  imports:                                # from config (groups vary per project)
    dot_imports: [...]
    standard: [...]
    # Additional project-specific import groups from config

  timeout_constants: {...}                # from config
  helper_library_imports: {...}           # from config
```

**Derivation:**

- **package_name**: Infer from `owning_sig` using `package_name_rules` in config
- **target_test_directory** (tier mode): Resolve from `components.yaml`
  `component_package_map` if available, or derive from `owning_sig` using
  `target_test_directory_rules` in config
  - If `config_dir` has `repositories.yaml` with a `test_directory` field, use that
  - Never set to `null` — use `owning_sig` default as last resort
- **filename_prefix**: `_defaults.yaml` `test_file_prefix` for the STD's
  language: `"qf_"` for Go, `"test_qf_"` for Python (pytest's default
  `python_files`, `test_*.py *_test.py`, skips `qf_{feature}.py`)
- All other fields are read directly from the project's `code_generation_config.yaml`

---

### Section 2: common_preconditions

**Purpose:** Infrastructure and environment requirements shared by ALL scenarios

**Required fields:**

```yaml
common_preconditions:
  infrastructure:
    - name: "{Platform name}"
      requirement: "{Platform version from project config}"
      validation: "{Platform validation command}"

    - name: "{Product name}"
      requirement: "{Product version from project config}"
      validation: "{Product validation command}"

    - name: "{Additional infrastructure}"
      requirement: "{From STP Section II.5}"
      validation: "{Validation command}"

  operators:
    - name: "{Operator name}"
      namespace: "{namespace}"
      validation: "{cli_tool get resource command}"

  cluster_configuration:
    topology: "{Single-node|Multi-node}"
    cpu_virtualization: "{Standard|Nested}"
    storage: "{StorageClass requirement}"
    network: "{CNI requirement}"

  rbac_requirements:
    - permission: "{verb} on {resource}"
      scope: "{Cluster|Namespace: {namespace}}"
      validation: "{cli_tool} auth can-i {verb} {resource}"
```

**Derivation:**

- Extract from STP Section II.5 (Test Environment)
- Extract from STP Section I.2 (Technology and Design Review)
- Infer RBAC from feature type (API operations, resource management)

---

### Section 3: scenarios

**Purpose:** Array of detailed scenario specifications

**Structure:** One entry per STP scenario

**Required fields for each scenario:**

```yaml
scenarios:
  - scenario_id: "{NUM}"
    test_id: "TS-{JIRA_ID}-{NUM:03d}"
    tier: "{from tier-classifier}"       # tier mode, or auto mode with project_context.scenario_tiers
    test_type: "{unit|functional|integration|e2e}"  # auto mode without scenario_tiers (use instead of tier)
    marker: "{scenario_tiers[].marker}" # optional — e.g. "tier3"; stub/test generators add it
    priority: "{P0|P1|P2}"             # as the STP writes it, phase tag included: "P0 [TP]"
    priority_comment: "P{n} — {one-line rationale from STP}"
    mvp: {true|false}
    requirement_id: "{REQUIREMENT_ID}"          # bare Jira key — unchanged, backward compatible
    requirement_ids: ["{REQ_OR_JIRA_ID}", ...]   # NEW in v2.1: full requirement reference list, copied verbatim from the STP scenario
    stp_scenario_id: "TS-{NN}"                   # NEW in v2.1: the STP scenario this implements, copied from the STP heading
    external_id: "{SOURCE_ID}"                   # optional — scenario-list input, copied verbatim
    polarion_id: "{POLARION_ID}"                 # optional — the stub lists it under Markers: as polarion("{POLARION_ID}"); a list when one test checks what several cases share
    source_pse: "{complete|partial|missing}"     # optional — scenario-list input; not complete = the stub flags proposed PSE
    source_missing: ["preconditions"]            # optional — the sections the source lacked; the stub's Source: line names them
    step_results: [{step: "...", expected: "..."}]  # optional — each step's own expected result -> that step's validation
    open_questions: ["<TBD: ...> — what is needed"]  # optional — literals no source gave (Source Constants Rule)
    review_note: "{TEAM_CORRECTION}"             # optional — the team's correction to the source's steps; the stub says so
    jira_url: "{REQUIREMENT_JIRA_URL}"           # optional — this scenario's tests link it instead of document_metadata.jira_url

    # ===== COVERAGE STATUS (from STP deduplication) =====
    coverage_status: "{NEW|PARTIAL_COVERAGE|EXISTING_COVERAGE}"  # optional, defaults to NEW
    coverage_status_source: "{static|measured}"  # optional; `measured` means a
                                          # coverage tool, not static analysis,
                                          # decided this — see scenario-builder
    covered_by:                           # present only for EXISTING_COVERAGE or PARTIAL_COVERAGE
      - test_function: "{existing test function name}"
        test_file: "{path to existing test file}"
        behavior_tested: "{brief description}"

    # ===== COVERAGE TARGETS (from scenario-builder, PR mode only) =====
    # The exact code this scenario must make execute. Copy through verbatim
    # from the STP scenario; do not synthesize. Omit when absent.
    coverage_targets:
      - file: "{path/to/source.go}"
        lines: "{45-47}"                  # null when precision is file-level
        symbol: "{EnclosingFunction}"

    # For EXISTING_COVERAGE scenarios: only include scenario_id, test_id,
    # requirement_id, coverage_status, and covered_by. Skip all sections
    # below (patterns, variables, test_structure, test_steps, assertions).

    # ===== PATTERN METADATA (AUTO-GENERATED, tier mode only) =====
    # (see "Scenario gate" under PATTERN ENHANCEMENT: not every tier-mode scenario has it)
    patterns:
      primary: "{matched_primary_pattern}"
      secondary:
        - "{matched_setup_pattern_1}"
        - "{matched_setup_pattern_2}"
        - "{matched_execution_pattern_1}"
      helpers_required:
        - name: "{helper_library_name}"
          functions: ["{function1}", "{function2}"]
          purpose: "{what_it_does}"
      decorators:
        - "{decorator_1}"
        - "{decorator_2}"

    # ===== GINKGO TIERS ONLY: variables, test_structure, code_structure =====
    # (see "Ginkgo-only sections" under PATTERN ENHANCEMENT)

    # ===== VARIABLE DECLARATIONS (AUTO-GENERATED in v2.1) =====
    variables:
      closure_scope:
        - name: "{variable_name}"
          type: "{Go_type}"
          initialized_in: "{BeforeAll|It}"
          used_in: ["{BeforeAll}", "{It}", "{AfterEach}"]
          comment: "{Brief description}"
    # =========================================================

    # ===== TEST STRUCTURE (AUTO-GENERATED in v2.1) =====
    test_structure:
      type: "{single|table-driven}"

      describe:
        wrapper: "SIG"
        description: "{Feature description}"
        decorators:
          - "{SIG_decorator}"
          - "Serial"

      context:
        description: "{Scenario description}"
        decorators:
          - "Ordered"
          - "decorators.OncePerOrderedCleanup"

      it:
        description: "should {test_objective}"
        test_id_format: "[test_id:{test_id}]"
    # ===================================================

    code_structure: |
      Context("{scenario_description}", Ordered) {
        BeforeAll(func() {
          // Setup
        })
        It("[test_id:{test_id}]should {test_objective}", func() {
          // Test
        })
      }
    # =============================================

    test_objective:
      title: "{scenario.description}"
      what: |
        {Expand scenario description into 2-3 sentences explaining:
         - What functionality is being tested
         - What specific aspect/behavior is validated
         - What operations are performed}

      why: |
        {Explain business/technical rationale:
         - Why this test is important
         - What user need it addresses
         - What could break if this fails}

      acceptance_criteria:
        - "{Criterion 1: clear, measurable condition}"
        - "{Criterion 2: ...}"

    classification:
      test_type: "{Functional|Integration|E2E}"
      scope: "{Single-component|Multi-component}"
      automation_approach: "{from project config or auto-detected}"

    specific_preconditions:
      # Scenario-specific requirements (beyond common_preconditions)
      - name: "{Specific requirement}"
        requirement: "{Details}"
        validation: "{Command}"

    test_data:
      # YAML definitions for this specific scenario
      resource_definitions:
        - name: "{resource_name}"
          type: "{ResourceType — from project's API types}"
          yaml: |
            {Complete YAML definition}

      api_endpoints:
        # If applicable
        - operation: "{operation_name}"
          method: "{GET|POST|PUT|DELETE}"
          path: "{API path}"
          expected_status: {200|201|etc}

    test_steps:
      setup:
        - step_id: "SETUP-01"
          action: "{Setup action}"
          command: "{Command or API call}"
          validation: "{Expected result}"
          pattern_id: "{matched_pattern}"        # AUTO-ADDED
          code_template: |                       # AUTO-ADDED
            {code from pattern library}

      test_execution:
        - step_id: "TEST-01"
          action: "{Test action}"
          command: "{Command or API call}"
          validation: "{Expected result}"
          pattern_id: "{matched_pattern}"        # AUTO-ADDED
          code_template: |                       # AUTO-ADDED
            {code from pattern library}

      cleanup:
        - step_id: "CLEANUP-01"
          action: "{Cleanup action}"
          command: "{Command}"

    assertions:
      - assertion_id: "ASSERT-01"
        priority: "P0"
        description: "{What is being validated}"
        condition: "{Expected condition}"
        failure_impact: "{What failure means}"

    dependencies:
      kubernetes_resources:
        - "{Resource type}: {name}"

      external_tools:
        - "{Tool name} {version}+"

      scenario_specific_rbac:
        - "{permission description}"

```

**Derivation:**

- `test_objective.title`: Use scenario.description verbatim. From a scenario list the
  description is the source's test-case title: write it as "Test that <the behaviour it
  checks>", without the source's bracketed tags ("[Storage]", "[Feature X]"); the stub's
  `[NEGATIVE]` prefix only for a case whose expected result is a failure or a refusal
- `test_objective.what`: Expand description with specifics
- `test_objective.why`: Infer from STP Section I.1 (Requirement Review)
- `acceptance_criteria`: Extract from scenario description and STP acceptance criteria
- `classification`: Infer from tier and scenario complexity
- `specific_preconditions`: Add scenario-specific requirements (e.g., external router for networking tests)
- `test_data`: Generate realistic YAML for pods, services, networks based on scenario
  - **CRITICAL — Source Constants Rule:** When `source_constants` are provided in the input,
    use them **verbatim** for any matching test_data fields. Specifically:
    - Sentinel/marker strings: use the exact `value` from source_constants, never infer or paraphrase
    - File paths: use the exact path from source_constants, never construct paths from description text
    - Template content: if a source constant provides template text, embed it as-is
    - If a test scenario references a concept that matches a source constant by name (e.g., "sentinel",
      "marker", "script path"), the STD MUST use the source_constants value — not an LLM-inferred value
    - The same applies to `test_steps` commands and `assertions`: a step that runs the CLI names its
      real flags, an assertion on a field compares it with the source_constants value
    - **Never invent a literal.** A flag, config key, field name, endpoint, identifier format,
      threshold or error message that is in neither source_constants nor the STP is written as
      `<TBD: what is needed>` and listed in the scenario's `open_questions`, never filled with a
      plausible value. An invented value fails against the shipped code; a TBD is visible
    - A constant with `conflict: true` gets its own assertion only when the scenario tests that
      disagreement; otherwise use the non-conflicting (code) value
    - If no source_constants are provided, derive test_data from scenario descriptions as before (best-effort)
- `test_steps`: Expand scenario into 5-10 detailed steps (setup → execute → cleanup)
- `assertions`: Extract validation points from scenario description (2-5 per scenario)
- `dependencies`: List K8s resources, tools, and RBAC specific to this scenario
- `requirement_ids`: Copy the STP scenario's requirement references verbatim into
  `requirement_ids`; do not re-derive or collapse them. This includes any
  fine-grained `REQ-{JIRA_KEY}-{NN}` ids and/or Jira keys the STP scenario cites.
  If the STP scenario has no references beyond its bare `requirement_id`, set
  `requirement_ids` to a single-element list containing that same value.
- `stp_scenario_id`: 1:1 mapping, in STP order — copy the STP scenario's heading
  id (e.g., `"TS-01"`) verbatim from the STP. If a single STP scenario is split
  into multiple STD scenarios, every child STD scenario carries the same
  `stp_scenario_id`.

---

## STD Quality Enforcement Rules

These rules are MANDATORY for all generated STD YAML. Violations must be fixed before output.

### Rule Q.1 — Steps Drive the System

Every `test_execution` step must perform an action that changes system state or triggers
behavior. Steps that only read or query state belong in `assertions`, not `test_steps`.

- GOOD: "Create network interface", "Patch resource spec", "Execute migration"
- BAD: "Verify resource is running" → move to assertions
- BAD: "Check that IP address matches" → assertion disguised as step, move to assertions

### Rule Q.2 — No Redundant Steps

Within a single scenario, no two `test_execution` steps may describe the same action.
If two steps share the same verb+object, merge them. Setup steps that appear in both
`setup` and `test_execution` must appear only in `setup`.

### Rule Q.3 — Shared Resources Repeat at Test Level

When a scenario's `test_steps` directly use a test resource that other scenarios
share (e.g., a resource their setup creates), the scenario's `specific_preconditions`
must re-state it, so the test is self-contained (stub-generator's Shared Resource
Repetition Rule: a shared resource a test uses directly appears in both the shared
and the test-level preconditions).

Never re-state `common_preconditions` (platform and product versions, operators,
cluster topology, RBAC): those are test environment requirements, and
`specific_preconditions` become stub Preconditions, which never list them
(stub-generator, PSE Boundary Rules).

### Rule Q.4 — Terminology Consistency

A term introduced in `test_objective` must appear verbatim in `test_steps`,
`assertions`, and `specific_preconditions`. Never substitute synonyms:

- If objective says "secondary interface", steps say "secondary interface" (not "additional NIC")
- If objective says "rolling upgrade", steps say "rolling upgrade" (not "rolling update")

Applies across: test_objective ↔ test_steps ↔ assertions ↔ specific_preconditions.

### Rule Q.5 — Active, Specific Action Verbs

All `action` fields in `test_steps` must use active, specific verbs.
Approved verbs: Create, Delete, Update, Patch, Wait, Compare, Check, Verify,
Read, Count, Execute, Send, Receive, Start, Stop, Restart, Configure, Apply, Remove.

- BAD: "The resource should be migrated" (passive)
- BAD: "Handle the migration" (vague)
- GOOD: "Execute migration of resource to target node"

### Rule Q.6 — Priority Traceability

Every scenario must include `priority` (P0/P1/P2) in its top-level fields AND
a `priority_comment` field with format: `"P{n} — {one-line rationale from STP}"`.
This links the scenario back to its STD traceability and gives reviewers context.

---

## PATTERN ENHANCEMENT (AUTO-GENERATION)

**Mode gate:** Pattern enhancement applies in **tier mode only** (`test_strategy: "tier"`).
In **auto mode**, with or without `scenario_tiers`, skip this entire section —
auto-detected projects do not have pattern libraries, decorators, or project-specific
helpers. Auto-mode scenarios use a simpler structure: `test_objective`, `test_steps`,
`assertions`, and reference `code_generation_config`.

**Scenario gate:** in tier mode a scenario gets pattern metadata (`patterns`, and
`pattern_id` / `code_template` on its steps) only when both hold:

- **Its tier is generated:** a tier config with `enabled: true` takes the scenario.
  A tier whose config has `enabled: false` is a label only: its tests are written
  elsewhere.
- **The project has a pattern library for that tier:**
  `{project_context.config_dir}/patterns/tier{N}_patterns.yaml`. `patterns/` is an
  optional directory. Without the file there are no pattern ids to choose from, and
  none may be invented.

A scenario that fails either one gets no `patterns` section and no `pattern_id` or
`code_template`: it has the auto-mode structure above.

**Ginkgo-only sections:** `variables`, `test_structure`, `code_structure`, and the
v2.1 code-template transformations (`supplemental.md`) are Ginkgo constructs. Add
them only to tier-mode scenarios whose tier config has `framework: "ginkgo-v2"` and
`enabled: true` — never in auto mode, never for another framework, and never for a
disabled tier.

**CRITICAL (tier mode only):** Every scenario that passes the scenario gate MUST include pattern metadata for production-ready STD.

**Auto-discovery guard:** If `project_context.config_dir` is null, skip this entire
Pattern Enhancement section. Auto-mode scenarios use `code_generation_config` from the
STD YAML metadata instead of pattern libraries.

For each scenario that passes the scenario gate, analyze the description and automatically add pattern metadata using the rules below.

### Pattern Matching Rules

**Requires:** `project_context.config_dir` is not null.

Apply these rules to match scenarios to patterns from the project's pattern
library at `{project_context.config_dir}/patterns/tier{N}_patterns.yaml` (one
file per tier — the project config is the source of truth for pattern ids,
keywords, and templates; never invent pattern ids not defined there):

#### 1. Keywords → Primary Pattern

Each pattern in the library declares a `keywords` list. Match the scenario
description against these keyword lists and set `patterns.primary` to the
best-matching `<pattern-id from the project's patterns/tier{N}_patterns.yaml>`.

Generic example: a library entry `resource-lifecycle-001` with
`keywords: [lifecycle, create, delete]` matches a scenario described as
"Verify resource creation and deletion".

#### 2. Resources → Setup Patterns

Identify required resources and add setup patterns:

- Resource type mentions → Add the corresponding creation/factory pattern from the library
- **Any resource creation** → Also add the library's wait-for-ready pattern (if defined)

#### 3. Actions → Execution Patterns

Each pattern declares an `actions` list. Match the scenario's test actions
against these lists and add the corresponding execution pattern ids from the
library as `patterns.secondary` entries.

#### 4. Infer Helpers from Patterns

Based on matched patterns, automatically infer required helper libraries:

**Pattern → Helper Mapping:**
Read from `{project_context.config_dir}/code_generation_config.yaml` `helper_library_imports` section.
Each pattern maps to one or more helper libraries defined in the project config.

**Helper Library Functions:**
Read from `{project_context.config_dir}/code_generation_config.yaml` `helper_functions` section.
The project config defines available helper functions, their signatures, and return types.

#### 5. Add Decorators

Add test decorators based on tier and domain, using the decorator names
defined in the project config (`{project_context.config_dir}/code_generation_config.yaml`
and the pattern library) — never hardcode decorator names from another project:

**Tier-based:** map the scenario's tier to the project's tier decorator
(e.g., Tier 1 → `decorators.Tier1`).

**Domain-based:** if the project config defines domain/SIG decorators, match
the scenario's domain (from its description and `owning_sig`) to the
corresponding decorator from the config.

**Always add (Ginkgo tiers):**

- `Ordered` (for proper test execution order)
- `decorators.OncePerOrderedCleanup` (for cleanup after ordered tests)

#### 6. Generate Code Templates

For each matched pattern:

1. **Read pattern definition** from `{project_context.config_dir}/patterns/tier{N}_patterns.yaml` (the file for the scenario's tier)
2. **Extract the `template` field** for that pattern
3. **Add as `code_template`** to the corresponding test step
4. **Add `pattern_id`** to link step to pattern

**Example:**

```yaml
test_steps:
  setup:
    - step_id: "SETUP-01"
      action: "Create resource instance"
      pattern_id: "factory-001"           # Added
      code_template: |                    # Added from pattern library
        resource := factory.NewDefault(
            builder.WithInterface(iface),
            builder.WithNetwork(network),
        )
```

#### 7. Generate Code Structure

For each Ginkgo-tier scenario, generate a Ginkgo test structure hint:

```go
Context("{scenario_description}", Ordered) {
  BeforeAll(func() {
    // Setup from test_steps.setup
  })
  It("[test_id:{test_id}]should {test_objective}", func() {
    // Test execution from test_steps.test_execution
  })
}
```

Replace placeholders:

- `{scenario_description}`: Brief description of scenario
- `{test_id}`: The test_id field (e.g., TS-PROJ12345-001)
- `{test_objective}`: The test_objective.title field

---

### Pattern Library Reference

**Location**: `{project_context.config_dir}/patterns/tier{N}_patterns.yaml`
(one file per tier: `tier1_patterns.yaml`, `tier2_patterns.yaml`, ...)

**Available Patterns:** defined entirely by the project's pattern library —
read the files, do not assume a fixed catalog. Generic example entry:
`resource-lifecycle-001` (resource create/delete tests).

Each pattern provides:

- **keywords**: Trigger words for matching
- **resources**: Applicable K8s resources
- **actions**: Test actions
- **helpers**: Required helper libraries
- **template**: Ready-to-use code template

---

### Chunked Generation

When the orchestrator calls this skill with a batch (not all scenarios):

- First call: generate document_metadata + common_preconditions +
  code_generation_config + the batch of scenarios
- Subsequent calls: generate ONLY the new batch of scenarios (YAML array
  items indented under `scenarios:`) — do NOT regenerate metadata or
  common_preconditions
- Each batch output must be a valid YAML fragment appendable to the
  scenarios array

---

## Final Validation Checklist

Before outputting the STD YAML, validate ALL of the following:

**Base STD Structure:**

- [ ] Valid YAML: ONE document with no `---` separators, parsed by `yaml.safe_load`
- [ ] document_metadata section complete
- [ ] document_metadata.std_version is "2.1-enhanced"
- [ ] common_preconditions section complete
- [ ] scenarios array has entries for ALL STP scenarios
- [ ] Each scenario has required fields:
  - [ ] scenario_id, test_id, priority, and tier or test_type (see Section 3)
  - [ ] requirement_ids (copied verbatim from the STP scenario's requirement references)
  - [ ] stp_scenario_id (copied verbatim from the STP scenario heading)
  - [ ] test_objective (title, what, why, acceptance_criteria)
  - [ ] test_steps (setup, test_execution, cleanup)
  - [ ] assertions (at least 1 per scenario)
- [ ] No "TODO" or placeholder values
- [ ] All scenario test_ids follow format: TS-{JIRA_ID}-{NUM:03d}

**Pattern Enhancement (tier mode only; "ALL scenarios" here means the ones that pass
the scenario gate):**

- [ ] No other scenario has `patterns`, `pattern_id` or `code_template`
- [ ] ALL scenarios have `patterns` section with `primary` field
- [ ] ALL scenarios have `patterns.helpers_required` array
- [ ] ALL scenarios have `patterns.decorators` array
- [ ] ALL test steps have `pattern_id` where applicable
- [ ] ALL test steps have `code_template` where applicable
- [ ] Pattern IDs match patterns in `{project_context.config_dir}/patterns/tier{N}_patterns.yaml`

**v2.1 Enhancement:**

- [ ] `code_generation_config` section exists at document level
- [ ] `code_generation_config.std_version` is "2.1-enhanced"
- [ ] `code_generation_config.package_name` is inferred from owning_sig (tier mode)

**Ginkgo tiers only** (tier mode, `framework: "ginkgo-v2"`, `enabled: true`; skip in
auto mode, for any other framework and for a disabled tier):

- [ ] ALL scenarios have `code_structure` field
- [ ] ALL scenarios have `variables` section
- [ ] ALL scenarios have `test_structure` section
- [ ] ALL `variables.closure_scope` includes at minimum: ctx, namespace, err
- [ ] ALL `test_structure.context.decorators` includes: Ordered, decorators.OncePerOrderedCleanup
- [ ] ALL code_templates use `=` (not `:=`) for closure variables
- [ ] ALL `Expect(err)` calls use `ExpectWithOffset(1, err)`
- [ ] ALL scenarios with setup steps have corresponding cleanup templates

**Quality Enforcement (Q-rules):**

- [ ] No test_execution step is a pure read/query (Q.1)
- [ ] No duplicate verb+object in test_execution within a scenario (Q.2)
- [ ] Scenarios re-state the shared test resources they use in specific_preconditions, and never a common_preconditions entry (Q.3)
- [ ] Terms used in test_objective appear verbatim in steps/assertions (Q.4)
- [ ] All action fields use approved active verbs (Q.5)
- [ ] All scenarios have priority_comment field (Q.6)

**Source Constants Compliance (when source_constants provided):**

- [ ] ALL sentinel/marker strings in test_data match source_constants values exactly
- [ ] ALL file paths in test_data match source_constants paths exactly
- [ ] No test_data field contains an LLM-inferred value when a matching source_constant exists
- [ ] test_steps commands and assertions use source_constants values (flags, fields, URNs, thresholds) verbatim
- [ ] Every literal not backed by source_constants or the STP is a `<TBD: …>` listed in `open_questions`
- [ ] Source constants are referenced with their original name in a `source_constant_ref` field

**If ANY validation fails:**

- Log error with scenario_id and specific failure
- Do NOT output incomplete STD
- Return error report to user

---

## Success Criteria

STD generation is successful when:

- ✅ Valid YAML file created
- ✅ All 3 main sections populated (document_metadata, common_preconditions, scenarios)
- ✅ Scenarios array has {total_scenarios} entries
- ✅ No duplicate scenario IDs
- ✅ File size appropriate (~150 lines per scenario + 100 lines metadata)
- ✅ Traceability complete (Jira, PRs, STP reference)

---

## Error Handling

- **If scenario description is vague:**
  - Log warning: "Scenario {num} lacks detail - generating best-effort spec"
  - Generate spec with inferred details
  - Mark for human review in validation report

- **If STP context is incomplete:**
  - Use defaults (e.g., if no PRs → empty related_prs array)
  - Generate STD with available information
  - Log warning about missing context

- **If YAML generation fails:**
  - Return error message with LLM output
  - Suggest manual review and correction
  - Provide partial output if possible

---

## Output Location

**Primary output:**

- `outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml`

**Example:**

- `outputs/PROJ-66855/std/PROJ-66855_test_description.yaml`

**Note:** This comprehensive STD YAML is the single source of truth for all test scenarios. It is used by downstream generators (stub-generator, test-generator) to produce test stubs and working test code.

---

## Usage Example

See `supplemental.md` (in this skill directory) for detailed input/output examples.

---

## v2.1 Enhancements

v2.1 adds auto-generated `code_generation_config`, `variables`, and `test_structure` sections,
plus code template transformations (variable shadowing fixes, ExpectWithOffset, auto-cleanup).

For detailed algorithms, inference rules, transformation pseudocode, and the v2.1 changelog,
see `supplemental.md` (in this skill directory).

---

**End of STD Generator Skill**
