# What's new in QualityFlow

What changed for the people who use QualityFlow, newest first. The dashboard
shows the entries you have not seen in a pop-up, and all of them under What's new.

## 2026-12-28: Use a pull request you opened yourself

- **Connect a PR**, on a ticket's page next to **Push to PR**, links a pull request you opened by hand to the ticket. **Update PR** then changes that one, so no second one is opened. When its test plan differs from the ticket's, you choose which one to continue with.

## 2026-12-24: Clear when no new test plan was written

- When your team already has a test plan for a ticket, QualityFlow uses it instead of writing a new one. The dashboard now says so when the run ends and on the ticket's page, with a **Generate a new STP** button next to it.
- **Generate a new STP** now starts from scratch: from Jira, the pull requests and the code, never from the STP you already have. Sign-offs start empty.
- When **Generate a new STP** ends without a new test plan, the dashboard says so instead of showing it as complete.
- When a restart of the dashboard stops **Generate a new STP**, your team's STP stays in place and is still shown as your team's.

## 2026-12-23: One button to clear the review bot's comments

- **Fix comments** on a ticket's page works through the review bot's comments on the pull request: it fixes the test plan, updates the pull request, answers each comment, waits for the bot's next free review and repeats until nothing is open. Then it marks the pull request ready for people. It runs as you, you can close the page, and **Stop** ends it. You find it on the ticket's page, and in **Runs** under the ticket's title.
- A page left open tells you when QualityFlow was updated, with a button to reload.

## 2026-12-23: The review bot goes first, people after

- **Ask for review** now checks the team's review bot first. If it still has open comments or has not reviewed the latest version, a window says so, and you choose: handle them first, or ask people anyway. The ticket's page shows the same, with a button to ask the bot for its review. On the command line: `pipeline_runner.py pr-check <ticket>`.
- **Update PR** also answers the bot's comments on the pull request: what was fixed, or why not.
- For a team with a review bot, QualityFlow opens a test plan's pull request as a draft, so reviewers get it once the bot (CodeRabbit, for example) has nothing open. A team can let QualityFlow work through the bot's comments by itself.
- When the bot's free reviews run out, QualityFlow waits until the next one is free and asks again.
- If the bot is still not satisfied after 10 rounds, or does not answer, the pull request goes to people anyway and says why.

## 2026-12-22: Shorter test plans, no tiers in them

- A test plan (STP) no longer names a tier. The tier of each scenario, and the reason for it, is in its own document, **Scenario Tiers**, next to the STP on the ticket's page.
- A scenario in the STP is one sentence: the action and what passes it. Steps, exact values and other test design are kept for the STD instead, including when a reviewer asks for them.
- The STP check now fails on a tier, numbered steps or a details list in the scenarios, and warns when one is over 35 words.
- A team can let QualityFlow answer its review bot (CodeRabbit, for example) on the pull requests it opened: it fixes what is right, and says why when it does not.
- `/learn-from-reviews` finds what reviewers keep asking for, and QualityFlow applies the ones you accept to your team's next test plans.
- This page: what changed, and a pop-up when there is something new.

## 2026-12-20: Safer runs, and migrated Polarion cases in your repo's style

- A run sees only its own ticket's files, and cannot change the shared copies of your repositories.
- A case migrated from Polarion is written in the form your tests repo uses for its test descriptions.
- One Polarion case can cover several tests, and one test several cases.

## 2026-12-16: Reviewer personas

- A team can keep reviewer personas (for example "storage lead") in its own repository. Each one reviews the STP and STD in a pass of its own.
- A ticket's child issues are read on every run, not only the first.
- Each run works in its own container, without access to anyone else's credentials.

## 2026-12-14: Plans and pull requests in your team's format

- Scenarios say what passes them, and the STP follows the rules in your team's own repository.
- A pull request QualityFlow opens fills in the repository's own description template.

## 2026-12-08: Clearer settings

- Project Settings says where each change goes and where each value comes from.
- An STP your team already wrote is used as it is, and is never pushed back as if QualityFlow wrote it.

## 2026-12-06: Your tickets are yours

- A ticket's documents and runs belong to the person who started it. You can share a ticket, or take one over on purpose.
- Changes are recorded under your own name when you sign in through the cluster login.
