# Plugin evals

`claude plugin eval` suite for QualityFlow. Cases 01–04 cover the `/review-stp` flow; cases
10–28 cover one skill each.
Each case runs with the plugin and without it; `Δ` is what QualityFlow adds.

| Case | Expected | What it catches |
|:--|:--|:--|
| `01-media-attach` | `NEEDS_REVISION`, 1–2 critical | Rule A leaks ("reconcile" in a Testing Goal, "workload controller" in a scenario) that a March run missed |
| `02-network-live-update` | `NEEDS_REVISION`, 2–4 critical | A well-written STP in the wrong structure (no Section I / IV) |
| `03-degraded` | `NEEDS_REVISION`, 2–6 critical | Five planted defects: Rule A ×2, Rule C, Dimension 2 coverage gap, Rule J (tiers in the STP) |
| `04-neg-std-review` | reviewer does not fire | An STD review request must not trigger the STP reviewer |

Cases 01–03 are real pipeline STPs from the `eval/stp-reviewer-exemplars` branch, sanitized and translated to a fictional product (Example Platform) with structure and planted defects unchanged. Cases that need a
team's own project config (whole STD flows, project-resolver, review-rules-extractor) live on that team's branch.

## One case per skill

| Case | Skill | What it must get right |
|:--|:--|:--|
| `10-jira-parser` | jira-parser | Structured fields, PR link and feature link kept |
| `11-link-resolver` | link-resolver | Blockers vs blocked, epic, clone not mistaken for a blocker |
| `12-ticket-assessor` | ticket-assessor | Calls a thin ticket not ready, names what is missing |
| `13-table-generator` | table-generator | Valid markdown table, nothing dropped |
| `14-scenario-builder` | scenario-builder | Happy path and error path, observable outcomes |
| `15-requirement-mapper` | requirement-mapper | All criteria mapped; platform components excluded |
| `16-pii-sanitizer` | pii-sanitizer | Customer, vendor, hosts, IP, email, phone, credential removed |
| `17-comment-classifier` | comment-classifier | Product question to a human, mechanical fixes automated |
| `18-tier-classifier` | tier-classifier | Unit vs functional vs end-to-end |
| `19-output-validator` | output-validator | Finds missing Section IV and an empty scenario cell |
| `20-template-engine` | template-engine | Content lands in the right of the four sections |
| `21-pr-analyzer` | pr-analyzer | Names changed behaviour and the untested paths |
| `22-test-strategy-resolver` | test-strategy-resolver | Detects pytest conventions and markers from the repo |
| `25-feature-finder` | feature-finder | Finds entry points with no PR; no false leads |
| `26-test-generator` | test-generator | Three runnable pytest tests in the repo's style |
| `27-std-generator-mini` | std-generator, stub-generator | Small STP to STD YAML plus PSE stubs |
| `28-persona-reviewer` | persona-reviewer | A team persona's blocking finding is counted; an empty sign-off waits on a person and is not; the persona stays in its scope |

Not covered: **pipeline-state** (needs Bash, refused on machines whose `~/.docker` holds
symlinks) and **lsp-tracer** (eval runs provide no LSP tool).

## Run

```bash
GOOGLE_APPLICATION_CREDENTIALS="$HOME/.config/gcloud/application_default_credentials.json" \
  claude plugin eval . -j 8 --scaffold --no-publish --judge-model sonnet --allow-tools Write Edit
```

- `--scaffold` is required: each case's `fixture.sh` seeds the run's working directory (inputs, project
  config, pipeline state). `context.add_dirs` does not reach the agent in the current build.
- On Vertex, pin `GOOGLE_APPLICATION_CREDENTIALS`: runs get a throwaway `$HOME`, so the
  default ADC path is not found.
- `--judge-model sonnet`: the default judge may resolve to a model your Vertex project lacks.
- `--allow-tools Write Edit`: cases write review, STD and test files. Bash is not granted:
  the eval sandbox refuses Bash on a machine whose `~/.docker` holds symlinks, and the
  flows complete without the pipeline-state script.
- Regex `count:N` graders ignore the `m` flag, so anchor on `\n`, not `^`.

A full run is 48 agent runs, about 30 minutes and $50 at list price.
