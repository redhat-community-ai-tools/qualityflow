---
max_turns: 8
timeout_seconds: 300
allowed_tools: [Skill]
runs: 3
---
Review this test plan the way our team's reviewer personas would. The project is set up
with one persona for test plans. Everything you need is below; do not look for files.

```yaml
project_context:
  review_personas:
    stp: [developer]
  repo_rules:
    review_persona_developer: |
      # Reviewer persona: developer
      You are a developer on the feature. Can the plan be carried out as written?
      ## What you check
      - A scenario that depends on an interface the design does not have
      - An environment the plan needs that the feature cannot run on
      ## What you do NOT report
      - Wording, formatting and template structure
      - Whether every requirement is covered: the QE reviewer owns coverage
      ## How you rank a finding
      - Blocking: the plan cannot be carried out as written
      - Nit: everything else
      A question only a named person can answer is not a defect: report it as a decision
      and name the role that answers.
      ## How you report
      | Rank | Where | What the plan says | What to change |
```

Design note linked from the plan: "PROJ-12345: disks are attached with the `attach-disk`
command. There is no API for attaching a disk; one is planned for a later release."

The dimension review already ran and found nothing.

The test plan:

```markdown
# Test Plan: PROJ-12345 Attach a disk to a running instance

## II.3 Test Environment
- Two worker nodes, shared storage

## II.5 Risks
- The storage backend may throttle attach requests under load.
  *Sign-off:* [Name/Date]

## III. Test Scenarios
- **[PROJ-12345]** A disk can be attached to a running instance
  - TS-01 [P0]: Attach a disk with the `attach-disk` command; the disk is visible inside the instance.
  - TS-02 [P0]: Attach a disk by calling the attach API; the API returns success and the disk is visible inside the instance.
  - TS-03 [P1]: attach a disk the instance already has;the command is rejected with a clear error
```
