---
name: push-pr
description: Open or update the pull requests that put a ticket's STP in the team's design-docs repo and its generated tests in the team's tests repo — never in the QualityFlow repo
argument-hint: <JIRA-ID> [--folder <stps subfolder>] [--name <file name>] [--pr <url>]
allowed-tools: Read, Bash, Glob, Grep, Skill
---

# Push {JIRA_ID}'s outputs to the team's repos

The dashboard's **Push to PR** does the same; this is the CLI path. Outputs
belong in the team's repos, where its reviewers already work. Nothing is ever
committed to the QualityFlow repo: `outputs/` stays a local working copy.

## Input

`$ARGUMENTS`: a Jira ID, optionally `--folder <name>` (the `stps/` subfolder
in the design-docs repo, e.g. the owning SIG's).

`--pr <url>` connects a PR someone opened by hand in the design-docs repo, so
it is updated and no second one is opened (the dashboard's **Connect a PR**).

## Step 0: Resolve the project

Invoke the **project-resolver** skill with the Jira ID. From
`{project_context.config_dir}/repositories.yaml` read `design_docs_repo` and
`primary_repo` (the tests repo): `full_name`, `default_branch`.

Use `gh` (authenticated as the person running this; never print or store a
token). If you cannot push to a repo, push to your fork of it and open the PR
from there (`gh repo fork --remote=false`, then push to the fork).

## Step 1: What goes where

| Output | Repo | Path |
|---|---|---|
| `outputs/{JIRA_ID}/stp/{JIRA_ID}_test_plan.md` | `design_docs_repo` | `stps/<folder>/<name>` |
| generated tests (`outputs/{JIRA_ID}/{lang}-tests/`) | `primary_repo` | each file's `target_path` from `summary.yaml`, else `tests/qualityflow/{JIRA_ID}/<file>` |

- No `design_docs_repo`: the STP goes nowhere (it stays local); say so.
- `<name>`: `--name`, else the STP's feature title (its `## **<Feature> - Quality
  Engineering Plan**` heading) in lower-case kebab-case with `.md`, as teams name
  their STPs (`online-vm-snapshots.md`); `{JIRA_ID}.md` when the STP names no
  feature. An open PR keeps the STP file it already has. The PR title is
  `STP: <Feature> ({JIRA_ID})`.
- `<folder>`: `--folder`, else `project_context.stp_folder` (the folder the
  ticket's runs used), else the folder of the existing PR (Step 2), else
  the `stps/` subfolder whose name matches the STP's Owning SIG; with no
  match, list `gh api repos/{design_docs}/contents/stps --jq '.[]|select(.type=="dir").name'`
  and stop, asking for `--folder`.
- When the STP came from the team itself (`{JIRA_ID}_stp_source.yaml`
  exists), it is already in its repo: skip it.
- STD, reviews and intermediate YAML are not pushed.
- Tests are pushed only when the codegen phase recorded
  `verification: passed` (pipeline state). Otherwise skip them and say why.
- A Python test file pytest would never collect (not `test_*.py` /
  `*_test.py`) is refused, as on the dashboard.

## Step 2: Open or update — one PR per repo, branch `qualityflow/{jira_id lowercase}`

`outputs/{JIRA_ID}/state/pr_info.yaml` records the PR (same file the
dashboard writes: `url`, `number`, `target_repo`, `branch`, `stp_folder`,
`pushed_blobs`, and `tier2_pr` for the tests PR).

0. **`--pr <url>`:** stop if `pr_info.yaml` already records an open PR, if this
   PR is not open or not in `design_docs_repo`, or if you cannot push to its
   head repo. Find its STP (`stps/<folder>/<name>.md`, not removed; ask which
   when there are several). If its text differs from the ticket's STP, ask which
   to continue with; the PR's replaces the local file, after a copy of the old
   one goes to `stp/.previous-<YYYYmmddHHMMSS>/`, and its review and approval no
   longer count. Then record `connected: true`, `push_repo` (the head repo),
   `branch` (its own branch), `target_repo`, `url`, `number`, `state`, `files`,
   `stp_folder` and `pushed_blobs` (that file's current blob sha), plus
   `connected_head` (the head commit) unless the ticket's own text was kept.
   Say it is connected, and stop: running this command again updates it.
1. **Open PR exists:** (a connected one is on `branch` in `push_repo`) check out its branch, and before writing each file
   compare the branch's current blob sha (`git rev-parse HEAD:<path>`) with
   `pushed_blobs[<path>]`. If they differ, someone edited it on the PR: stop
   and say so — never overwrite a reviewer's change. Otherwise write the
   files, commit `QualityFlow: update for {JIRA_ID}`, push (no force).
2. **No PR, or it was closed:** branch from `default_branch`, write the
   files, commit `QualityFlow: {STP|tests} for {JIRA_ID}`, push, and
   `gh pr create` with the description below.
3. **Merged:** stop — the document now lives in its repo; change it there.

When the project's `project.yaml` lists `pr_review_bots`, open the STP's PR (not
the tests') with `--draft` and record `draft: true` in `pr_info.yaml`: people are
asked once those bots have nothing open. Say so in the output.

Record the result in `pr_info.yaml`, with `pushed_blobs` set to each file's
`git hash-object` value, so the next update can detect edits on the PR.

### A new PR's description

Use the repo's own pull request template when it keeps one
(`.github/PULL_REQUEST_TEMPLATE.md` or `.github/pull_request_template.md`,
else the same names at the repo root or under `docs/`), as the dashboard does
(`qf_pr.pr_description`):

- **Its "what this PR does" (or Description / Summary) heading:** one sentence
  naming the feature, the ticket (linked) and the file, then what the STP
  states, counted from the document: feature maturity, testing goals by
  priority, test scenarios by tier and the requirements they trace to. For the
  tests PR: the files, the STP's PR, and that the tests were collected or
  compiled in a checkout of the repo and none was run.
- **Its enhancement field** (a `**VEP issue**:` or similar labelled line):
  the STP's `Enhancement(s)` value.
- **Its notes-for-the-reviewer heading:** that the document was drafted with
  QualityFlow from the ticket.
- **Everything else stays as the template has it,** for the person to fill:
  an "issue this PR fixes", or a ticket field that closes the ticket on merge,
  is theirs to decide.

With no template, the same content goes under `## What this PR does` and
`## Notes for the reviewer`. An open PR keeps the description it has.

## Output

The PR URL(s), opened or updated, and anything skipped with the reason.
With `pr_review_bots`, the next step is the bot, then people:

- `uv run pipeline_runner.py review-loop --ticket {JIRA_ID} --until-ready` works
  through the bot's comments, waits for its next free review when it runs out,
  and marks the PR ready at the end.
- `uv run pipeline_runner.py pr-check {JIRA_ID}` only shows what the bot left
  (exit 0 when nothing). `--ask` requests a review it owes, `--ready` marks the
  PR ready when it is done.

Before you ask people for a review, run `pr-check`. When it is not done, say
what is open and ask the person whether to go ahead anyway.

Next steps: ask reviewers on the PR (`gh pr edit {n} --add-reviewer ...`, or
the dashboard's Ask for review), then fold their comments in with
`/fix-pr {PR_URL}` — it edits the document on the PR and syncs the local copy.
When the team's `pr_autofix` toggle is on, labelling the PR `qf-autofix` lets
the scheduled `uv run pipeline_runner.py review-loop` fold new comments in
instead (it reads this `pr_info.yaml`; every commit here starts with
`QualityFlow:` so the loop knows the branch head is QualityFlow's).
