# Review lessons

Read up to: 2026-12-22

What people reviewing CNV STPs asked for on at least three pull requests since
2026-10-01. The numbers are openshift-virtualization-tests-design-docs PRs.

- **A goal and its scenarios agree.** Every testing goal has at least one scenario, and a P0
  goal has a P0 scenario. Goals and scenarios are listed P0, then P1, then P2. MAJOR when a
  P0 goal has only P1 or P2 scenarios. (128, 164, 179, 203)
- **A checked box is true everywhere in the document.** Before `[x]`, look for a risk,
  dependency or entry criterion that says the same thing is still pending. When one does,
  leave the box unchecked. MAJOR. (146, 158, 172, 203)
- **Say what the user sees.** No API field paths, controller or pod names, kernel settings or
  protocol names where the visible result can be named instead. This goes for the overview,
  acceptance criteria and limitations too, not only scenarios. (128, 154, 158, 172, 179, 208, 245)
- **A scenario has one result that can be observed.** Not "works correctly", "remains
  unaffected" or "fails or is deferred": say which, and what shows it. (128, 160, 205, 208)
- **Test what happens when it fails.** A P0 goal that can fail or be refused has a scenario
  for that: what the user is told, and that the VM is left as it was. (160, 164, 203, 205, 235)
- **"N/A" comes with its reason.** One sentence on why it does not apply to this feature. "No
  new UI" is not enough for usability, and "small change" is not enough for regression.
  (160, 164, 203, 249)
- **Each limit is in its own section.** What the product does not do is a Known Limitation,
  what QE cannot test is a Test Limitation, and what QE chose not to test is Out of Scope.
  Never the same item in two. (128, 158, 203)
- **The maturity line matches the tickets.** Take the DP, TP and GA versions from the tickets
  of this feature, not of a related one, and do not name a phase the feature skips.
  (135, 154, 172)
- **CNV runs on the OpenShift version with the same number.** CNV 5.1 is tested on OCP 5.1,
  not on an older one, a range or "and up". (154, 158, 235)
- **One scenario per behaviour, not per variant.** Variants with the same result are one
  scenario that names them. Behaviours that can fail separately are two. (128, 135, 164, 179)

## Not lessons

- A tier on each scenario: it is in the scenario tiers file.
- Names and dates for sign-offs and approvers: people fill those in.
