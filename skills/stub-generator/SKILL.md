---
name: stub-generator
description: Generate test stubs with PSE docstrings from STD YAML — language and framework driven by project config
model: inherit
---

# Stub Generator Skill

## Purpose

Generates **test stubs with PSE docstrings** from STD YAML for design review (Phase 1).
Reads project config to determine which languages and frameworks to target.

**Output:** Test stubs excluded from execution, containing PSE
documentation (Preconditions/Steps/Expected) as the deliverable for
human review.

**Key Principle:** The STD = the docstrings/comments in the test files
(no separate document needed for review).

---

## Input Required

- `jira_id`: Jira ticket ID (e.g., "MYPROJ-12345", "GH-2247")
- `priority_filter`: (Optional) Priority level to generate stubs for
  ("P0", "P1", or "P2")

**Prerequisites:**

- STD YAML at `outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml`
- At least one language config file in `{project_context.config_dir}/`

---

## Output

```
outputs/{JIRA_ID}/std/
├── {JIRA_ID}_test_description.yaml        (STD YAML — already exists)
├── {language}-tests/                      (one directory per tier language)
│   └── {feature}_stubs_test.{ext}
└── ...
```

For other languages: `outputs/{JIRA_ID}/std/{language}-tests/`

---

## CRITICAL REQUIREMENT

**Generate ONE test stub per scenario of the working set (Step 2.5). No exceptions.**

- CORRECT: 12 STD scenarios, 1 Go config enabled → 12 stub functions
- CORRECT: 12 STD scenarios (9 in tier A, 3 in tier B), two tier configs → 9 stubs in language A + 3 in language B
- CORRECT: 12 STD scenarios (9 in tier A, 3 in tier B whose config has `enabled: false`) → 9 stubs, 3 reported as skipped
- WRONG: 12 STD scenarios → 5 test files with some scenarios omitted

**Pattern-based file grouping is allowed**, but **EVERY scenario of the working
set must get a test stub in at least one language.**

---

## Workflow

### Step 1: Read STD YAML

Load `outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml`

**Extract:**

- Total scenario count: `len(scenarios)`
- Each scenario's tier field (if present)
- Test objectives, preconditions, steps, assertions

### Step 2: Discover Language Targets

**Auto-discovery guard:** If `project_context.config_dir` is null (auto-discovered
project), or the project runs in auto mode (`test_strategy: "auto"`, so it has no
`tier*.yaml`), read the `code_generation_config` section from the STD
YAML instead of scanning config files. The STD YAML already contains language, framework, and import
information, which std-generator filled in (from test-strategy-resolver, or for a scenario
list from the project's `repositories.yaml`). Skip the
config file scan entirely and build the language target map from STD metadata.

**When config_dir is available:** Scan `{project_context.config_dir}/` for YAML files with
`enabled: true` and a `language:` field:

```bash
for f in {project_context.config_dir}/tier*.yaml; do
  # Each tier config has: enabled, tier, language, framework fields
  # Teams create one file per tier: tier1.yaml, tier2.yaml, tier3.yaml, etc.
done
```

Each tier config provides:

- `tier` — tier label for routing (e.g., "Tier 1", "Tier 2", "Tier 3")
- `language` — "go", "python", etc.
- `framework` — "testing", "ginkgo-v2", "pytest", etc.
- `reference_guide` (optional) — URL to team's testing guide for this tier
- `reference_tests` (optional) — URLs to example test files
- `imports` — organized by category
- `default_package` — package name for Go files
- `markers` (optional) — pytest marks every test of this tier carries (see
  **Framework: Python `pytest`**)

Note the tier configs with `enabled: false` as well. They are not language
targets, but Step 2.5 needs their `tier` labels.

### Step 2.5: Filter by Coverage Status, Disabled Tiers and Priority

**Coverage filtering (existing behavior):**

Remove scenarios with `coverage_status: EXISTING_COVERAGE` from the working
set. These represent behaviors already covered by existing tests and do not
need stubs generated.

Log the count: `"Skipping {N} scenarios with existing coverage"`

**Disabled-tier filtering:**

Remove scenarios whose tier the project turned off: a tier config with
`enabled: false` matches the scenario's tier (the prefix match of Step 3) and
no enabled config takes the scenario. That tier's tests are written elsewhere (in the product
repo's own suite, for example), so its scenarios stay in the STD for
traceability and get no stub.

Log the count: `"Skipping {N} scenarios in disabled tiers: {tier} ({test_ids})"`

**Priority filtering (new):**

If `priority_filter` is provided:

1. Remove scenarios whose priority, phase tag aside (`P0 [TP]` is a P0), is not `priority_filter`
2. Scenarios missing the `priority` field are included (backwards compatible)
3. Log the filtering result:

   ```text
   Generating stubs for priority {priority_filter}: {N} scenarios
   Skipping {M} scenarios with different priorities
   ```

If `priority_filter` is null, all scenarios proceed (default behavior).

**Final working set:** Scenarios with (`coverage_status` != EXISTING_COVERAGE)
AND (tier not disabled)
AND (`priority` == priority_filter OR priority_filter is null OR priority
field missing)

Scenarios from the final working set proceed to Step 3. If it is empty,
generate no files and report why.

### Step 3: Map Scenarios to Language Targets

**For each enabled language config:**

1. **If the config declares a `tier:` field:**
   Filter STD scenarios to ONLY those matching that tier.
   Matching is prefix-based: scenario tier "Tier 2 (End-to-End)" matches
   config tier "Tier 2".

2. **If the config has NO `tier:` field:**
   Generate stubs for ALL STD scenarios in this language.
   This is the full-coverage mode — used by projects where there is a
   single language and tiers are not relevant.

**Result:** A map of `{language_config: [scenario1, scenario2, ...]}`

**Validation after mapping:**
Every scenario of the working set must be assigned to at least one language.
If any is unassigned (e.g., a Tier 2 scenario exists but no config, enabled
or not, maps to Tier 2), log a warning listing the unmapped scenarios. A
scenario of a disabled tier is not unmapped: Step 2.5 already removed it.

### Step 4: Generate Stubs Per Language

For each enabled language config and its assigned scenarios, generate
stub files using the appropriate framework section below.

**For each scenario:**

1. Extract PSE information from STD YAML (see Transformation Rules below)
2. Generate stub with PSE documentation
3. Apply the framework-specific exclusion mechanism

**After all scenarios processed:**

4. Assemble into file(s) grouped by feature pattern
5. Save to `outputs/{JIRA_ID}/std/{language}-tests/`

### Step 5: Validate Complete Coverage

**CRITICAL VALIDATION — MANDATORY**

After all files generated:

1. Count STD scenarios assigned to each language: `N_assigned`
2. Count generated stubs per language: `N_stubs`
3. Verify: `N_stubs == N_assigned` for each language
4. Verify: every scenario of the working set (Step 2.5) appears in at least
   one language's stubs
5. If any of them is missing: ERROR + list missing scenario IDs

A scenario Step 2.5 removed (existing coverage, a disabled tier, another
priority) is not missing. Report its count, never an ERROR, and write no stub
for it.

**Priority filter applied:** If `priority_filter` was provided, validation
counts should match filtered scenarios only, not total STD scenarios. Report:

- Total STD scenarios: {total}
- Filtered to priority {priority_filter}: {filtered_count}
- Generated stubs: {generated_count}
- Coverage: {generated_count}/{filtered_count} scenarios

### Step 6: Report Results

Generate summary per language:

- Language, framework
- Scenarios assigned, stub files generated
- Total lines
- Coverage validation result (PASS/FAIL)

And once, for the run: the scenarios Step 2.5 skipped, by reason (existing
coverage, disabled tier with its tier label, priority).

---

## Phase 1 Prohibitions (All Languages)

Phase 1 stubs are **design-only**. The following MUST NOT appear:

- No fixture/helper definitions
- No framework-specific decorators or annotations
  **Exception:** `@pytest.mark.polarion("PLACEHOLDER")` when `polarion: true`.
  Never `@pytest.mark.qf_test_id` — see **Stub Identity (Python)** below
- No fixture/helper parameters in test signatures
- No framework imports beyond the minimum needed for the stub pattern
  **Exception:** `import pytest` when `polarion: true`, for that placeholder
- No PR references (PRs are STP-level context, not STD)
- No block comments above tests (all info in docstrings/PSE comments)
- No fixture names in Preconditions (use descriptive requirements)
  - GOOD: "Running application with standard image"
  - BAD: "Running resource (resource_to_restart fixture)"

---

## Framework: Go `ginkgo-v2`

When `framework: "ginkgo-v2"` in the language config:

### File Structure

```go
package {default_package}  // from config

import (
    . "github.com/onsi/ginkgo/v2"  // from config dot_imports
)

/*
{Feature} Tests

STP: {STP_URL}
Jira: {JIRA_ID}
*/

var _ = Describe("[{JIRA_ID}] {Feature}", {domain_decorator}, func() {
    /*
    Markers:
        - tier1

    Preconditions:
        - {shared preconditions}
    */

    Context("{context name}", func() {
        /*
        STP: {STP_URL}

        Preconditions:
            - {test-specific precondition}

        Steps:
            1. {step 1}
            2. {step 2}

        Expected:
            - {expected outcome}
        */
        PendingIt("[test_id:TS-{ID}-001] should {description}", func() {
            Skip("Phase 1: Design only - awaiting implementation")
        })
    })
})
```

**Rules:**

- Package name from config `default_package`
- Imports: ONLY dot-import of ginkgo/v2 (from config `dot_imports`)
- No gomega import (not needed for stubs)
- `PendingIt()` with `Skip()` inside — excluded from execution
- PSE as block comments (`/* */`) ABOVE each `PendingIt`
- `[test_id:TS-{JIRA_ID_SHORT}-{NNN}]` label in description
- Shared preconditions in `Describe` block comment
- Decorators from config (project-defined names, e.g., `decorators.Tier1`)

**Output:** `outputs/{JIRA_ID}/std/go-tests/{feature}_stubs_test.go`

---

## Framework: Go `testing`

When `framework: "testing"` in the language config:

### File Structure

```go
//go:build {build_tags}

package {default_package}  // from config

import "testing"

/*
{Feature} Tests

STP: {STP_URL}
Jira: {JIRA_ID}
*/

func TestFeatureName(t *testing.T) {
    /*
    Preconditions:
        - {shared preconditions}
    */

    /*
    STP: {STP_URL}

    Preconditions:
        - {test-specific precondition}

    Steps:
        1. {step 1}
        2. {step 2}

    Expected:
        - {expected outcome}
    */
    t.Run("should {description}", func(t *testing.T) {
        t.Skip("Phase 1: Design only - awaiting implementation")
    })
}
```

**Rules:**

- Package name from config `default_package`
- Build tags from config `build_tags` → `//go:build tag1`
- Import: ONLY `"testing"` (no testify needed for stubs)
- `t.Skip()` inside each subtest — excluded from execution
- PSE as block comments (`/* */`) ABOVE each `t.Run`
- Top-level `func TestXxx(t *testing.T)` groups related subtests
- Shared preconditions as comment block inside test function

**Output:** `outputs/{JIRA_ID}/std/go-tests/{feature}_stubs_test.go`

---

## Framework: Python `pytest`

When `framework: "pytest"` in the language config:

### File Structure

```python
"""
{Feature Name} Tests

STP: {STP_URL}
Jira: {JIRA_ID}
"""


class TestFeatureName:
    """
    Tests for {feature description}.

    Markers:
        - gating

    Parametrize:
        - storage_class: [default-storage-class, local-storage]

    Preconditions:
        - {Shared precondition 1 — resource creation}
        - {Shared precondition 2 — baseline data recorded}
    """
    __test__ = False

    def test_specific_behavior(self):
        """
        Test that {specific ONE thing being verified}. [TS-{ID}-001]

        STP: {STP_URL}

        Preconditions:
            - {Test-specific precondition}

        Steps:
            1. {Discrete action}

        Expected:
            - {Concrete, verifiable assertion}
        """
```

**Rules:**

- Module docstring: STP link + Jira only (no PR refs, no feature gates)
  Use `STP:` as the keyword (not `STP Reference:`). Target repo CI checks
  match on this exact keyword. The same `STP:` line is repeated in every
  test docstring — see **STP Traceability** below.
- Class docstring: shared Preconditions + optional Markers + optional Parametrize
- `__test__ = False` on class level (grouped tests) or after function (standalone)
- Test methods: PSE docstring as function body (no `pass` — docstring is sufficient)
- `def test_foo(self):` — no fixture parameters in signature
- No `@pytest.fixture` and no `@pytest.mark.*` decorator, with two exceptions:
  `@pytest.mark.polarion("PLACEHOLDER")` when `polarion: true` in project config,
  and one `@pytest.mark.{mark}` per entry of `project_context.stub_marks` (e.g.
  `manual`) on every test function, directly above its `def`. Only then does the
  stub `import pytest`. A scenario with a `polarion_id` gets
  no polarion decorator at all: its real id goes under the test docstring's
  `Markers:`. See **Polarion Marker** below.
- The scenario id is the `[TS-{ID}-{NNN}]` tag that ends the docstring's first
  line, on every test, whether or not `polarion` is enabled. Never a
  `@pytest.mark.qf_test_id` decorator. See **Stub Identity (Python)** below.
- **STP URL resolution:** When `stp_reference.url` exists in the STD YAML metadata
  (set by std-orchestrator when the STP has been merged into the design-docs repo),
  use that URL as `{STP_URL}`. Otherwise fall back to the local file path from
  `stp_reference.file`. Merged URLs are preferred because they remain valid after
  the output directory is cleaned up.
  **No STP at all** (smaller features, bug fixes, and STDs built from inputs other
  than an STP): omit the `STP:` line entirely and use `Jira: {JIRA_URL}` in its
  place, in the module header (one `Jira:` line, replacing both lines of the
  template above) and in every test. `{JIRA_URL}` is
  `document_metadata.jira_url`. A test whose scenario has its own `jira_url`
  links that one instead, which is how a case migrated from Polarion links its
  own requirement. One of the two keywords is always present. Never emit an
  `STP:` line with an empty or placeholder value.
- Markers documented in docstring `Markers:` section only.
  **Include ONLY markers that will become real `@pytest.mark.*` decorators in Phase 2.**
  Priority values (P0/P1/P2) are NOT markers — they are STD metadata.
  Markers the target suite adds by itself are implicit — do NOT list them. Its
  rules (`repo_rules.agents_rules`) say which, typically a default tier marker or
  team markers derived from the test's directory.
  **Exception:** a scenario whose STD entry carries a `marker` (from the project's
  `scenario_tiers`, e.g. a Tier 3 that maps to `tier3`) MUST list it. In a suite
  that gives every unmarked test its default tier, a test without that marker
  runs in the default lane.
  **Exception:** in tier mode, a scenario whose tier config lists `markers`
  (e.g. `markers: ["tier3"]` in `tier3.yaml`) MUST list each of them: under its
  test's `Markers:`, or under the class's when every test of the class is in
  that tier. validate_std.py fails a stub that lists neither
  (`stubs.tier_markers`).
  **Exception:** a scenario with a `polarion_id` MUST list `polarion("{polarion_id}")`
  under its test's `Markers:` (see **Polarion Marker**).
  If no non-implicit markers apply, **omit the `Markers:` section entirely**.
- Parametrize documented in docstring `Parametrize:` section only
- `[NEGATIVE]` prefix for failure scenario tests: tests whose Expected outcome is
  that the action fails or is refused ("Ping fails with 100% packet loss",
  "Request is rejected"). Decide from the Expected outcome, not from words in
  the title: "Service recovers after a node failure" is not negative.

**Standalone test (no class needed):**

```python
def test_specific_behavior():
    """
    Test that {specific ONE thing being verified}. [TS-{ID}-001]

    STP: {STP_URL}

    Steps:
        1. {Discrete action}

    Expected:
        - {Concrete, verifiable assertion}
    """

test_specific_behavior.__test__ = False
```

**Output:** `outputs/{JIRA_ID}/std/python-tests/test_{feature}_stubs.py`

### Stub Identity (Python)

A Python stub carries its scenario id only as the `[TS-{ID}-{NNN}]` tag in its
docstring, the counterpart of Go's `[test_id:TS-XXX]` label. It never carries
`@pytest.mark.qf_test_id`:

- `__test__ = False` does not stop pytest importing the module (that is how it
  reads `__test__`), and the import runs every decorator. An unregistered mark
  then fails collection under `--strict-markers`, and a tests repo whose CI runs
  `pytest --collect-only` fails that check on every PR that adds a stub. Without
  `--strict-markers` it is an unknown-marker warning instead.
- A stub is never collected, so pytest would never report the mark anyway.

The **test-generator** adds the real decorator, and registers it, when it
implements the test in Phase 2. validate_std.py fails a stub that carries the
decorator (`stubs.qf_test_id_marker`), and a test whose docstring has no tag
(`stubs.test_id_tag`).

### Additional Tiers

Each tier routes to whatever language and framework its `tier*.yaml` config
defines. There is no hardcoded mapping between tier numbers and languages.
The stub-generator matches each scenario's tier to its config and generates
stubs in that config's language.

### Repo Rules Integration (Python)

When `project_context.repo_rules` holds the target repository's own rules
(`agents_rules`, `std_format`), they **override** the defaults in this skill.
Apply what they state: markers the suite adds by itself (never written, not even
under `Markers:`), forbidden constructs, fixture naming, where helpers may live,
how dependent tests are declared. Assume no rule a fetched file does not state.

One rule holds either way: the STP link, or the RFE/Jira link when there is no
STP, in the module, class or test docstring. These stubs carry it in the module
docstring and in every test (see **STP Traceability**), under the `STP:` /
`Jira:` keyword even where a fetched guide's examples write `STP Reference:`.

### Polarion Lint (Conditional — Python)

When `polarion_lint: true` in the project's feature toggles, end every
`def test_*` line with `  # noqa: PID001`:

```python
    def test_specific_behavior(self):  # noqa: PID001
```

Turn it on for a tests repo that runs the RedHatQE flake8 PolarionIds plugin
(`enable-extensions = PID` in its `.flake8`). The plugin reports PID001 on every
test function without `@pytest.mark.polarion("PROJ-<n>")`, `__test__ = False` stubs
included. No decorator fits a stub: the plugin rejects `"PLACEHOLDER"` (PID002), so
leave the `polarion` toggle off, and a real id lets the repo's Polarion sync (a
post-merge job, for example) mark the case Automated while the test is still a stub.

- The noqa goes on the `def` line, where the plugin reports. On a decorator line
  it suppresses nothing.
- Never a file-level `# flake8: noqa: PID001`: flake8 reads any `# flake8: noqa`
  line as "skip this file", which turns off every other check too.
- The Phase 2 change that implements the test adds its real Polarion decorator
  and drops the noqa.

### Class-Level Preconditions (Python)

Class-level Preconditions include ONLY test-specific setup:
- Resource creation (application instances, network configs, pods, peer resources)
- Baseline data recording (identifiers, IP addresses, interface names)

Do NOT include:
- Test environment requirements (cluster version, node count, storage type)
- Platform prerequisites (platform version, product version, operator installations)

Tests assume the test environment described in the STP is already in place.
Tests that share the same setup MUST be grouped in one class. "Same setup" means
the same class-level Preconditions: the same resources, created the same way. A
test that needs a shared resource in another state (stopped rather than
running) stays in the class and states that state in its own `Preconditions:`.
Tests that need a differently created resource (another spec, another network)
go in another class, or stand alone.

**Shared Resource Repetition Rule:** When a test method's Steps or Expected
reference a resource declared in the shared (class-level) Preconditions, that
resource MUST also appear in the test method's own `Preconditions:` section.
This follows the repo convention: "When a shared resource (e.g., a database) is
directly used by a test, it must appear in both the shared and test-level
preconditions."

Use functional language for the repeated precondition — describe the state,
not the mechanism:

- GOOD: `Preconditions:\n  - Resource with backup hooks disabled`
- BAD: `Preconditions:\n  - Resource with per-resource opt-out annotation set`

### Precondition Abstraction Rule (Python)

All precondition text in stubs MUST describe the test state from the user's
perspective, not the implementation mechanism. Apply the same rewrite principles
as the STP Pre-Writing Abstraction Pass:

| Implementation Language | Functional Language |
|-------------------------|---------------------|
| "per-resource opt-out annotation" | "resource with backup hooks disabled" |
| "CRD with spec.sourcePartition set" | "restore request targeting a specific partition" |
| "controller reconciles the CR" | "restore request is processed" |
| "rsync connection established" | "file transfer connection ready" |
| "filerestore.sh helper deployed" | "restore helper available on target resource" |

This applies to BOTH shared (class-level) and test-specific preconditions.

### Polarion Marker (Conditional — Python)

The `[TS-{ID}-{NNN}]` docstring tag is QualityFlow's own id, not Polarion's, so
this toggle does not affect it (see **Stub Identity (Python)** above).

When `polarion: true` in the project's feature toggles, every test function gets
a `@pytest.mark.polarion("PLACEHOLDER")` decorator. Besides the project's
`stub_marks`, it is the only `@pytest.mark` decorator allowed in Phase 1 stubs.

**When enabled**, decorate every test:

```python
import pytest


class TestFeatureName:
    """..."""
    __test__ = False

    @pytest.mark.polarion("PLACEHOLDER")
    def test_specific_behavior(self):
        """
        Test that {specific ONE thing being verified}. [TS-{ID}-001]
        ...
        """
```

For standalone tests:

```python
@pytest.mark.polarion("PLACEHOLDER")
def test_standalone_behavior():
    """..."""

test_standalone_behavior.__test__ = False
```

**When `polarion: false`** (or not set): Do NOT add the `polarion` marker, and
do not import pytest.

The `"PLACEHOLDER"` value is intentional — it will be replaced with the actual Polarion
test case ID during Phase 2 implementation or by CI tooling.

**A scenario with a `polarion_id`** (a case migrated from Polarion) lists its
real id under the test docstring's `Markers:` section, **whatever the toggle
says**:

```python
    def test_specific_behavior(self):
        """
        Test that {specific ONE thing being verified}. [TS-{ID}-001]

        Jira: {the scenario's jira_url}

        Markers:
            - polarion("PROJ-12345")

        Preconditions:
        ...
        """
```

It gets **no** `@pytest.mark.polarion` decorator, not even the placeholder. A
repo's sync job can mark a case Automated as soon as a merged line carries
`pytest.mark.polarion("{id}")`, and a design stub is not automated. (The
Polarion migration's `package` step renders the team's own form from this one:
its profile's mark name and carrier.) The Phase 2 PR that implements the test turns the entry into
the real decorator, as it does for every `Markers:` entry. The entry is what
traces the stub back to the Polarion case it replaces: validate_std.py fails a
stub without it, and a stub that carries a live `pytest.mark.polarion` with a
real id.

**A scenario with a non-empty `source_missing`** (the source system had no
preconditions, steps or expected result; `source_pse` is then `partial` or
`missing`), **or with a `review_note`**, gets one more docstring line, right
after its `Jira:` line, so a reviewer can tell copied wording from proposed or
corrected wording:

```
Source: Polarion PROJ-12345 lists no steps; the Steps below are proposed.
```

Name every section the scenario's `source_missing` lists (`preconditions`,
`steps`, `expected`) and say they are proposed. When the scenario has a
`review_note` (a correction from the team's review), apply it and say so in the
same line, e.g. "Steps corrected in team review". validate_std.py fails a stub
whose `Source:` line misses one of these.

**A migrated case is written in the repo's STD form** (std-orchestrator's
scenario-list rules): its setup under Preconditions, its tested actions as
Steps, and each Expected an outcome someone can check. validate_std.py fails a
stub whose Expected is a bare "Done"/"Passed" or a link, whose step is a
flattened manifest or transcript, or whose description keeps the source's
bracketed tags ("Test that [Storage] ...").

**A migrated case follows the Single-Expected Rule like any other test.** A
team reviewed migrated cases as one test each and asked for one check per test,
setup as preconditions. So:

- A case whose source checks several things becomes several tests, one per
  check, each listing the case's `polarion("{polarion_id}")` under `Markers:`.
- A check several cases share (the same action and the same expected result,
  differing in a parameter or in nothing) is one test that lists every one of
  their ids, one `- polarion("ID")` entry each, often with a `Parametrize:`
  section whose values name their cases (`- paused [Polarion: PROJ-2]`).
- Every case keeps at least one test. Cases sharing a test share one Jira
  requirement (a test has one `Jira:` line), and sit in one folder.
- Expected results never name a step ("(step 2) ..."): a test with one check
  has nothing to point at.

The STD scenario behind each test carries those ids in `polarion_id`: one id,
or a list.

**Enforcement:** When `polarion: true`, the stub-generator MUST NOT output any
Python test stub file without `import pytest` at the top and
`@pytest.mark.polarion("PLACEHOLDER")` on every `def test_*` function whose
scenario has no `polarion_id`. Omitting
the marker is a generation error — Polarion-integrated projects require it for
test case traceability. The `[TS-...]` docstring tag is required regardless of
the Polarion toggle — omitting it is always a generation error.

### Dependent Tests (Python)

When tests within a class depend on execution order, list the target suite's own
dependency marker in the class `Markers:` section, the one its rules name
(`repo_rules`). A marker the suite does not register fails collection under
`--strict-markers`, so when its rules name none, keep the tests independent
instead. With `incremental` as the suite's marker:

```python
class TestSomeFeature:
    """
    Tests for feature with ordered dependencies.

    Markers:
        - incremental

    Preconditions:
        - Running resource with feature configured
    """
    __test__ = False

    def test_resource_is_created(self):
        """Test that a resource with feature can be created."""

    def test_resource_migration(self):
        """Test that a resource with feature can be migrated."""
```

---

## Polarion Toggle

If `project_context.feature_toggles.polarion` is false, omit Polarion
marker references from stubs (both Go and Python). This does NOT affect the
Python docstring `[TS-XXX]` tag or Go's `[test_id:TS-XXX]` label — those are
QualityFlow's own scenario ids, independent of Polarion, and are always
generated. Nor does it affect the `Markers:` entry of a scenario with a
real `polarion_id` (see **Polarion Marker**).

---

## PSE Boundary Rules (All Languages)

These rules are mandatory and apply to ALL frameworks. They define what
goes in each PSE section regardless of language.

### What goes in Preconditions (setup — before the test runs)

- ALL resource creation: application instances, network configs, pods, peer resources, storage
- ALL baseline data recording: "Record identifier", "Save IP address"
- Baseline state verification: confirming the starting state before the test action
- Any action that establishes the starting state for the test
- **Never** test environment requirements (cluster version, node count, operator version)

### What goes in Steps (actions — during the test)

- The test action itself: "Patch resource spec", "Execute ping", "Wait for completion"
- ONLY actions that are part of the test execution
- **Never** resource creation (that's a Precondition)
- **Never** verification statements (that's Expected)

### What goes in Expected (assertions — what the test verifies)

- Outcome verification: checking the RESULT of the test action
- Any "Verify/Confirm/Check/Ensure/Assert" that checks the OUTCOME belongs here
- Must be **concrete and verifiable**:
  - GOOD: "MAC address equals pre-change value"
  - GOOD: "Ping succeeds with 0% packet loss"
  - GOOD: "Resource is ready"
  - BAD: "Interfaces correctly configured" (missing the how)
  - BAD: "Everything works" (not verifiable)
- Must describe the **observable outcome**, not the internal mechanism

**Single-Expected Rule:** Each test MUST have exactly ONE `Expected:` statement
that captures the unified behavioral outcome. When the STD YAML `assertions` array
contains multiple entries, consolidate them into a single sentence describing the
overall expected result. The individual assertions inform the implementation (Phase 2),
not the design (Phase 1).

- WRONG: `Expected:\n  - Backup completes with status Completed\n  - No hooks executed`
- RIGHT: `Expected:\n  - Backup completes successfully without hook execution`

Write the one statement as a single bullet, the form the templates above use.

If multiple assertions test genuinely different aspects, that is a signal that the
scenario should be split into separate tests (one per aspect). Flag this during
generation and produce separate stubs. A migrated case is split the same way
(see **Polarion Marker**).

**Baseline vs Outcome verification:**

- Baseline verification (before the test action) -> **Preconditions**
- Outcome verification (after the test action) -> **Expected**

### Quick Reference

| Action | PSE Section | Example |
|--------|-------------|---------|
| Create resource/config/pod | **Preconditions** | "Running resource with secondary interface" |
| Record baseline data | **Preconditions** | "Identifier and interface name recorded" |
| Verify baseline state | **Preconditions** | "Resource is in Ready state before test action" |
| Patch/Update resource | **Steps** | "Update resource spec to reference target config" |
| Wait for completion | **Steps** | "Wait for operation to complete" |
| Execute command | **Steps** | "Ping from resource-A to resource-B" |
| Verify/Confirm outcome | **Expected** | "Ping succeeds with 0% packet loss" |
| Assert state | **Expected** | "Resource is ready after operation" |

### Priority Traceability

Every generated stub must include the scenario priority in its PSE header,
immediately after the test description line:

- Go: `// Priority: P0 — {rationale from STD priority_comment}`
- Python: `Priority: P0 — {rationale from STD priority_comment}` (inside the docstring, before Preconditions)

This links each stub back to its STD priority classification for reviewers.

### STP Traceability

Every generated stub must also carry the STP reference in its **own** PSE
header, not only in the module/file header, because tests get moved between
modules during refactors and a file-level reference does not travel with them:

- Go: `STP: {STP_URL}` as the first line of the per-test block comment
- Python: `STP: {STP_URL}` inside the test docstring, after the Priority line
  (after the description line when no priority is present), before Preconditions

Same keyword and same value as the module header (`stp_reference.url`, falling
back to `stp_reference.file`), so a grep for `STP:` finds every test.

When the STD has no STP, the per-test line is `Jira: {JIRA_URL}` instead —
same placement, same rule: every test carries exactly one of the two. The URL
is the scenario's own `jira_url` when it has one (a case migrated from Polarion
links its own requirement), otherwise `document_metadata.jira_url`.
When the tests repo's rules ask for a comment after a Jira link (a link
checker's skip marker, such as `# <skip-link-check>` for a closed Jira),
end every `Jira:` line, module header included, with it:
`Jira: {JIRA_URL}  # <skip-link-check>`. Nothing else may follow the URL.

The `[TS-{ID}-{NNN}]` tag (Go: `[test_id:TS-{ID}-{NNN}]`) remains the stable
identity: the id survives a renamed or moved STP, the line makes it resolvable
by a human reading one test.

---

## STD YAML to PSE Transformation

### Field Mapping

| STD YAML Field | PSE Section | Transformation |
|----------------|-------------|----------------|
| `priority` + `priority_comment` | Priority line | "Priority: P{n} — {rationale}" |
| `test_objective.title` | Brief description | "Test that {title}" (Python) / "should {title}" (Go) |
| `specific_preconditions[*].requirement` | Preconditions | Bullet list |
| `test_steps.setup` | Preconditions (context) | Add to preconditions |
| `test_steps.test_execution[*].action` | Steps | Numbered list — filter "Verify/Confirm" actions to Expected |
| `test_objective.acceptance_criteria[0]` | Expected | Natural language |
| `assertions[*].description` | Expected (fallback) | Natural language |
| Expected outcome is a failure or refusal (`acceptance_criteria`, `assertions`) | [NEGATIVE] marker | Prefix in description |

### Assertion Wording Patterns (for Expected section)

| Wording Pattern | Maps To |
|-----------------|---------|
| `X equals Y` | `assert x == y` |
| `X does not equal Y` | `assert x != y` |
| `Resource is "Ready"` | `assert resource.status == Ready` |
| `File exists` / `Resource x exists` | `assert exists(x)` |
| `X contains Y` | `assert y in x` |
| `Ping succeeds` / `Operation succeeds` | `assert operation()` (no exception) |
| `Ping fails` / `Operation fails` | `assert` raises exception or returns failure |

---

## Success Criteria

Stub generation succeeds when:

- Every scenario of the working set (Step 2.5) has a corresponding stub function
  in at least one language, and no scenario of a disabled tier has one
- Every Python stub of a tier whose config lists `markers` lists them under `Markers:`
- Every stub has PSE documentation (Preconditions/Steps/Expected)
- Every stub carries its own `STP:` line (not just the file header)
- Each test verifies **ONE thing** with ONE Expected (a migrated Polarion case
  split per check; every case on at least one test)
- Related tests are grouped (classes in Python, top-level funcs in Go)
- Stubs are excluded from execution (PendingIt/t.Skip/__test__=False)
- Negative tests are marked with `[NEGATIVE]`
- Valid syntax in all generated files
- Files saved to `outputs/{JIRA_ID}/std/{language}-tests/`
- With `project_context.stub_marks` set, every Python test function has `@pytest.mark.{mark}` for each
- With `polarion_lint: true`, every Python `def test_*` line ends with `# noqa: PID001`

---

## Error Handling

**STD not found:**

- Error: "STD file not found at outputs/{JIRA_ID}/std/{JIRA_ID}_test_description.yaml"
- Suggestion: "Run `/std-builder {JIRA_ID}` first"
- Exit

**No language configs found:**

- Error: "No enabled language configs found in {project_context.config_dir}/"
- Suggestion: "Create a {language}.yaml config with `enabled: true`"
- Exit
- Not when every scenario is in a disabled tier (Step 2.5 leaves an empty
  working set): that is the project's choice. Report it and write no files

**Unmapped scenarios (warning, not fatal):**

- Warning: "N scenarios have no matching language config (tier: X)"
- List scenario IDs
- Continue with mapped scenarios
- Not for a tier whose config has `enabled: false`: that is the project's
  choice, handled in Step 2.5

---

**End of Stub Generator Skill**
