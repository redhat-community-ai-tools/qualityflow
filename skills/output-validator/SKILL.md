---
name: output-validator
description: Validate STP document structure and content completeness
model: inherit
---

# Output Validator Skill

**Phase:** Post-Processing
**User-Invocable:** false

## Purpose

Validate STP document structure and content completeness.

## When to Use

Invoked by the **document-formatter** subagent to verify the STP before saving.

## How to Run

**Step 1 — mechanical checks (always run the script; never re-do these by
hand).** From the repo root:

```bash
python3 skills/output-validator/validate_doc.py <stp_file> \
  [--template <stp template>] \
  [--stp-header "{project_context.stp_header without leading '# '}"] \
  [--jira <jira_data.yaml>] [--tiers <scenario_tiers.yaml>] [--yaml]
```

- `--jira`: the jira-collector snapshot. Defaults to
  `{JIRA_ID}_jira_data.yaml` beside the STP, which is where jira-collector
  writes it, so it is usually not needed.

- `--tiers`: the scenario tiers file. Defaults to
  `{JIRA_ID}_scenario_tiers.yaml` beside the STP, where stp-generator writes it.

- `--template`: the template the STP was built from, in template-engine's
  order. If `project_context.repo_rules.stp_template` is set, write it to
  `outputs/{JIRA_ID}/stp/{JIRA_ID}_stp_template.md` and pass that path.
  Otherwise pass `{project_context.config_dir}/templates/stp/stp-template.md`
  when it exists. Leave the flag out only when the STP was built from
  template-engine's bundled template, which is the default.

- Exit code 0: no errors (warnings may still be listed — relay them).
- Exit code 1: at least one FAIL — the listed errors must be fixed before save.
- `--yaml` prints the machine-readable report; default is a plain PASS/FAIL
  table plus ERROR/WARNING lines.

The script deterministically covers two layers.

- **From the template.** The document header and feature title follow the
  template's own lines, with placeholders as wildcards. The template's
  sections must appear in order, with its `---` rules between them. Its bold
  block labels must appear too (e.g. `**Test Limitations**`, the risk
  categories), as must its fixed labelled items (checklist and field labels)
  and the keys nested under them (e.g. Feature Maturity's DP/TP/GA). An
  example item (a bullet whose sub-items carry `*Field:*` lines, such as
  `- **[Known Limitation]**` with `*Sign-off:*`) means every real item in its
  block carries those fields; a block with no items states "None". A heading
  or item marked "if applicable", "optional" or "remove this field" may be
  left out. One value rule applies when the template has the field: Feature
  Maturity values are versions, not prose.
- **One home per item** (`content.one_home_per_item`). Known Limitations,
  Out of Scope, Test Limitations and Risks are found by those names among the
  template's headings and bold block labels; a template without one is not
  checked for it. The same item title — the bold text, or the text after
  `**Risk:**` — in two of them fails, compared case- and
  punctuation-insensitively with a similarity of 0.85 or more. A pointer in a
  sub-item ("see Known Limitations") is not an item and passes.
- **QF's contract, for every team.** Section III entry format
  (`- **[Jira-ID]**` + `*Test Scenario:*` + `*Priority:*`, or the table
  layout), no tier or test type in Section III (`content.no_tiers_in_stp`), no
  numbered steps and no `*Details:*`, `*Steps:*`, `*Preconditions:*` or
  `*Expected:*` sub-items under a scenario (`content.scenarios_have_no_steps`),
  testing goals listed P0 then P1 then P2, a scenario over 35 words (warning), a scenario tiers file whose entries match
  the STP's ids, each with a tier and a reason (`tiers.match_scenarios`; no
  file is a warning), `TS-{NN}` ids unique (sequential order is a
  warning), unique requirement summaries, the fixed generic-scenario strings,
  code fences, NFR-scenario keyword cross-reference (warning), `[Name/Date]`
  placeholders never replaced by status prose, `Decision:`/`Justification:`
  blocks, non-RFC-5737 IPs and non-example emails. Appendix, Summary,
  Glossary and References sections, old-style numbering (II.4.A-D, II.6-8)
  and the removed "Current Status" field are also flagged, unless the
  template itself has them.
- **Against the Jira snapshot**, when there is one: Feature Tracking names the
  main issue's parent and Epic Tracking the main issue, the QE owner is the
  Jira QA contact when one is set, and every person's name in the document
  that nearly matches one in Jira (assignee, QA contact, reporter, watchers,
  component leads, linked assignees) is spelled exactly as Jira has it.
  Each acceptance criterion (`main_issue.acceptance_criteria`: its list
  items, or its paragraphs when a collector flattened the list) is
  mentioned in the plan (`content.acceptance_criteria`), judged by the names
  it gives in capitals (TPM, EFI, GCP, IPv6; not CamelCase or snake_case
  identifiers, which requirement-mapper rewrites, nor process words such as
  QE or CI). More than half of a criterion's names nowhere in the plan fails;
  some of them missing warns; a single missing name is not counted (a plan
  writes "custom resource" for CR). A criterion with no such names is left
  to the reviewer. A failure is fixed with a scenario, or an Out of Scope /
  Known Limitations entry naming what the criterion names and why it is not
  tested.
  Every version the metadata (Feature Maturity) and the Feature Overview give,
  as a phase's value or after a name ("Product 4.22", "(PRD 5.2)"), is one the
  snapshot names: a fix or target version or the ticket text, `v5.2.0` and
  `5.2` counting as one (`content.versions_from_jira`). A failure is fixed by
  copying the version from the ticket, or `[confirm]` when none names one.

**Step 2 — semantic checks (the ONLY LLM part of this skill).** After the
script passes, review the document for the checks a regex cannot decide:

1. **AC-Scenario Temporal Alignment.** Scan Section III.1 for temporal
   mismatches: if a requirement summary or its parent context contains
   temporal keywords ("continuous", "continuously", "throughout", "during
   the entire", "while running", "sustained", "uninterrupted", "without
   disruption") AND its test scenario only describes a final-state check
   ("Verify [noun] after", "Verify [noun] is [state]", "without interrupting"
   as end-state), emit:
   - **Warning:** "Scenario may not match AC temporal scope — AC requires
     continuous/ongoing verification but scenario appears to check end-state
     only. Consider a scenario that verifies the condition holds *during* the
     operation."
2. **Third-party vendor names.** The script cannot know which product names
   are vendors; flag any vendor names not allowed by the project's
   `pii_exceptions.yaml` (see the pii-sanitizer skill).
3. **Scenario quality beyond fixed strings.** Generic/meta scenarios that
   paraphrase "tests should pass" without matching the script's literal list.

## Output Format

Merge the script report and the semantic findings:

```yaml
validation_results:
  valid: true
  checks:
    structure.document_header: pass
    content.template_items: pass
    content.no_tiers_in_stp: pass
    # ... one line per script check ...
  errors: []
  warnings:
    - "Scenario ids are not in document order (renumber while no STD exists): TS-01, TS-35, TS-02"
total_checks: 25
passed: 25
failed: 0
warnings: 1
```

## Error Severity

| Severity | Handling |
|:---------|:---------|
| **Error** (script FAIL) | Must be fixed before save |
| **Warning** (script or semantic) | Document can be saved, but should be addressed |
| **Info** | Optional improvement suggestion |

## Auto-Fix Capabilities

Some issues can be auto-fixed after the script identifies them:

| Issue | Auto-Fix |
|:------|:---------|
| Tier or test type in Section III | Move it to the scenario's `tier` / `test_type` in the scenario tiers file |
| Steps, preconditions or details under a scenario | Move them to that scenario's `std_notes` in the scenario tiers file |
| Missing horizontal rule | Insert `---` at expected positions |
| Trailing whitespace | Remove |
| Old metadata field name | Rename "Feature in Jira" to "Feature Tracking", "Jira Tracking" to "Epic Tracking" |

Issues that CANNOT be auto-fixed:

- Missing sections (need content)
- Invalid test scenarios (need rewriting)
- Code blocks (need conceptual replacement)
- Platform-level tests (need rejection)

After any auto-fix, re-run the script to confirm a clean report.
