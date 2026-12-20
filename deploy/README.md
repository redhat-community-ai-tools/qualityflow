# Deploying QualityFlow Dashboard

Helm chart: [`helm/qualityflow-dashboard`](helm/qualityflow-dashboard/). Targets OpenShift
(`restricted-v2` SCC) but also works on plain Kubernetes via `ingress.enabled=true`.

**Onboarding a team?** Start with [ONBOARDING.md](ONBOARDING.md) — the 15-minute
install-and-wire-your-data checklist. This page is the full reference (every option, the
env-var table, SSO, manager rollup).

## Quick start

```bash
helm install qf ./deploy/helm/qualityflow-dashboard \
  --set auth.apiKey="$(openssl rand -hex 24)" \
  --set image.tag=0.2.1
```

`auth.apiKey` is optional — set it to gate writes (approve/reject, run, push-PR, delete)
behind a shared key. Left blank, the chart deploys with `QF_DEV=1` instead (unauthenticated
writes), which is a reasonable call when the cluster's network access is already restricted
to the team. `auth.existingSecret` brings your own Secret with a `QUALITYFLOW_API_KEY` key
instead of either.

The image defaults to `ghcr.io/redhat-community-ai-tools/qualityflow-dashboard`, published
by [`.github/workflows/publish-image.yml`](../.github/workflows/publish-image.yml) on every
`vX.Y.Z` tag. `image.tag` defaults to the chart's `appVersion`, so a plain install is
already pinned to a released image — set it only to test an unreleased build. Note the
published image tags are unprefixed (`0.2.0`), even though the git tag that builds them
is `v0.2.0`.

### Pulling the image (it's private)

Org policy disables public GHCR packages, so the published image is **private** — the
cluster needs pull credentials. Create a GHCR read token (a classic PAT with the
`read:packages` scope) and wire it one of two ways:

```bash
# 1. Bring your own pull secret (recommended — the token never enters the Helm release):
kubectl create secret docker-registry ghcr-pull \
  --docker-server=ghcr.io --docker-username=<user> --docker-password=<token>
helm install qf ./deploy/helm/qualityflow-dashboard \
  --set auth.apiKey="$(openssl rand -hex 24)" --set image.tag=0.2.1 \
  --set 'image.pullSecrets[0].name=ghcr-pull'

# 2. Or let the chart create the dockerconfigjson secret from the token:
helm install qf ./deploy/helm/qualityflow-dashboard \
  --set auth.apiKey="$(openssl rand -hex 24)" --set image.tag=0.2.1 \
  --set image.pullSecret.create=true \
  --set image.pullSecret.username=<user> --set image.pullSecret.token=<token>
```

If you mirror the image into your own internal registry, override `image.repository`
(and point the pull secret at that registry instead).

On OpenShift a Route is created by default. Get the URL:

```bash
oc get route qf-qualityflow-dashboard -o jsonpath='{.spec.host}{"\n"}'
```

Set `route.host` to pin a hostname instead of the cluster-assigned one, or
`--set route.enabled=false --set ingress.enabled=true --set ingress.host=...` on
non-OpenShift clusters.

## Single-replica / in-memory state

Task state, rate limiting, and background-job bookkeeping all live in the dashboard
process's memory — there is no shared store. The chart hardcodes `replicas: 1` in
`templates/deployment.yaml` and ships no HPA. Do not scale this Deployment out; a second
pod would run its own disconnected view of the world and split task state between the two.
If you need HA, that's an application-level change first (state needs to move out of
process), not a chart change.

## Manager rollup vs. team instance

By default this chart deploys a single **team instance** that runs its own pipelines. To
stand up a **manager rollup** that instead polls other teams' dashboards and merges their
views, set the `peers` list in values:

```bash
helm install qf-manager ./deploy/helm/qualityflow-dashboard \
  --set auth.apiKey="$SHARED_KEY" \
  --set image.tag=0.2.1 \
  --set 'peers[0].label=team-a' --set 'peers[0].url=https://team-a-qf.apps.cluster-a.example.com' \
  --set 'peers[1].label=team-b' --set 'peers[1].url=https://team-b-qf.apps.cluster-b.example.com'
```

The chart renders that into `QF_PEERS` on the ConfigMap. Peers are polled with the manager's
own `QUALITYFLOW_API_KEY` as the bearer token, so every peer team instance must share that
key (give them the same `auth.apiKey`, or an `auth.existingSecret` holding it). A manager
with `peers` set stops running its own pipelines — deploy it as a separate release from the
team instances.

## Signing in

Reads are open. Any change (run a phase, approve, edit, push) has to prove who is making it,
in one of the ways below. Each is off until you set it, you can turn on several, and any one
is enough. Whichever one a person uses is who the change is recorded under (approvals, the
audit log, "Me" in the metrics). The shared key names no one, so it records `api-key`.

| Way | A person… | Who can get in | You set (Helm / env) | Needs |
|---|---|---|---|---|
| Team key | pastes the team's key in Settings | anyone you hand it to | `auth.apiKey` / `QUALITYFLOW_API_KEY` | nothing |
| Personal keys | pastes their own key in Settings | whoever you made a key for; remove the line to revoke | `auth.personalKeysSecret` / `QF_API_KEYS_FILE` | `scripts/qf_personal_key.py` per person |
| Own Jira token | uses the Jira email and API token already in Settings | anyone Jira accepts (limit by `auth.allowedDomains`) | `auth.jira` / `QF_AUTH_JIRA=1` | nothing; members already enter these for runs |
| Own GitHub token | uses the GitHub token already in Settings | members of one GitHub organization | `auth.githubOrg` / `QF_AUTH_GITHUB_ORG` | membership public, or a token with `read:org` |
| SSO (OIDC) | clicks Sign in | your IdP's users (limit by domain or group) | `oidc.*` / `OIDC_*` (below) | a client registered with the IdP |
| Cluster login | opens the dashboard and logs in to OpenShift | whoever can see the namespace | `auth.openshiftLogin.enabled` | OpenShift; `route.enabled` |

The team key keeps working next to any of the others, for CI uploads and peer dashboards.
Settings shows each person which ways this dashboard takes, and a refused change says what to
do instead of "missing API key".

**Personal keys.** `uv run scripts/qf_personal_key.py "Ada Lovelace" ada@example.com` prints a
key (give it to that person) and the line for the keys file, which holds only its sha256:

```bash
oc create secret generic qf-personal-keys --from-file=keys.yaml
helm upgrade qf ./deploy/helm/qualityflow-dashboard --reuse-values --set auth.personalKeysSecret=qf-personal-keys
```

Editing the Secret adds or revokes people without a restart (the dashboard re-reads the file
when it changes).

**Own Jira or GitHub token.** Nothing to hand out: people sign in with what they already put in
Settings for runs. The dashboard asks Jira (`/myself`, at `JIRA_URL` or else the first
project's `jira.yaml`) or GitHub (`/user`, then the organization's member list) who the token
belongs to, and remembers the answer for an hour. Set `auth.allowedDomains` with Jira (the
chart requires it): without it every account your Jira knows gets in. Jira can hide a person's
email, and such an account is then refused. On Jira Server/Data Center people can edit their
own email, so there the domain check proves less: prefer Jira Cloud or SSO. A client that fails
10 checks in a minute is not checked again until the minute is up.

**Cluster login.** An OpenShift oauth-proxy runs next to the dashboard and the Route points at
it, so people see the cluster's login page; only those who can `get services` in the namespace
can sign in. The proxy passes the user on with a password only it and the dashboard know
(`QF_PROXY_SECRET`, generated into the Secret), so a request that goes round the proxy can't
claim a user, and its cookie is SameSite=lax; the dashboard also refuses a change signed in
this way unless it comes from its own pages. Changes are recorded under the person's whole
cluster username (`ada@example.com` when the cluster's login gives emails, else `ada`). CI and
peer dashboards use the second Route,
`<release>-api`, with the team key: it skips the login, so reads there are open (as they are
everywhere without the cluster login) and changes still need a key.

### Whose ticket it is

Once people sign in under their own name, a ticket's work belongs to one person: whoever
started it, or else whoever first ran a phase of it. Only the owner can edit its documents,
run or reset phases, push or close its PR, or delete it. Anyone else gets a message naming the
owner. The ticket's page shows the owner and a **Share** link, where the owner lists the
people who may also change it. Reviewing stays open to everyone signed in: adding a note,
approving, rejecting.

The rule guards against accidents, so there is a deliberate way round it: **Take over** on the
ticket's page makes you its owner, for when the owner is away or the ticket was started under
another name. The previous owner keeps access and the audit log records it.

- A ticket no named person has run yet (for example, one made with the team key) is open
  until someone runs a phase of it under their own name.
- The team key passes this check, so CI uploads and peer dashboards keep working. It names no
  one, so a dashboard where everybody uses the team key has no owners.
- `QF_ADMINS` (comma-separated usernames or emails) lists people who may change any ticket.
  When it is set, only they can take a ticket over. `QF_OWNER_ONLY=0` switches the rule off.

## SSO / OIDC login

By default writes are gated by `QUALITYFLOW_API_KEY` and reads are anonymous. To have people
log in as themselves (and attribute approvals/deletes to the real user), enable OIDC against
your IdP. A worked, commented example is
[`helm/qualityflow-dashboard/values-oidc-example.yaml`](helm/qualityflow-dashboard/values-oidc-example.yaml):

```bash
helm upgrade qf ./deploy/helm/qualityflow-dashboard --reuse-values \
  -f ./deploy/helm/qualityflow-dashboard/values-oidc-example.yaml
```

Register `https://<your-route-host>/auth/callback` as the client's redirect URI. The discovery
URL is derived from `oidc.issuer` (`<issuer>/.well-known/openid-configuration`), or set
`oidc.discoveryUrl` directly. `oidc.publicRead: true` keeps reads open and gates only writes.
`SESSION_SECRET` is auto-generated into the Secret if you leave `oidc.sessionSecret` blank.
Restrict who may sign in with `oidc.allowedDomains` / `oidc.allowedGroups`. All OIDC env vars
are in the table below.

## Turning on in-dashboard runs

The published image ships the `claude` CLI, the pinned Codex CLI, the deployed `.claude/` slash commands
(`deploy.py --scope project`, run at image build time), and a project-scoped
`.mcp.json`. Setting `QF_RUNNER=cli` makes the dashboard's Run STP/STD/tests buttons
real instead of "runner disabled" — they shell out to the person's runtime
(`codex exec`, `claude -p /<command>` or Cursor's `agent -p`; Codex unless they
picked another in Settings or `QF_RUNNER_DEFAULT_RUNTIME` says otherwise) exactly
like a human running the slash command locally, and write to `QF_OUTPUTS_DIR`.
The image also ships a pinned, checksum-verified [RTK](https://github.com/rtk-ai/rtk)
binary, which compresses shell-command output for the agent: Claude runs get its
PreToolUse hook from `/app/.claude/settings.json`; Codex runs get an instruction in
`/app/AGENTS.md` (rtk has no Codex hook, so it is followed, not enforced).

On a shared server (API key or SSO on) each run uses only the clicking member's own
Jira/GitHub/Cursor/Codex/Vertex credentials: the pod's own tokens are stripped from the
run's environment. The dashboard's own secrets (the team key, the session and login
secrets, the Slack webhook, the coverage tokens) stay inside its process: at startup it
drops them from its environment, so nothing it starts inherits them, and on Linux it hides
its process from `/proc` reads by other processes. Known limit: by default every run
shares the dashboard's container and UID, so two runs going at once can still read each
other's credentials through `/proc`, and a run can read files the dashboard can. One of
those files is the pod's service-account token: with the chart's Role it can start Jobs in
the namespace, and a Job can mount the namespace's Secrets. **Run containers** (below)
close both. Without them, `QF_MAX_CONCURRENT_RUNS=1` removes the first part, and an install
that does not use on-cluster coverage collection can drop the token from the dashboard
container (`automountServiceAccountToken: false`, with the token mounted only into the
login sidecar when the cluster login is on).

### Run containers

`runner.containers.count: N` (chart value, 0 by default) adds N containers to the
dashboard's pod and runs every run in one of them instead of in the dashboard's own
container. N is how many runs can go at once.

| | Runs in the dashboard's container | Runs in run containers |
|---|---|---|
| Another run's Jira, GitHub and model credentials | Readable through `/proc` | Not reachable: each container has its own process table |
| The dashboard's Secret (team key, login and session secrets) | Kept out of the run's environment and `/proc` | Not in the container at all |
| The pod's service-account token | Readable | Not mounted |
| What a run leaves behind (a process, a `gh` login, a file in `/tmp`) | Stays for the next run | Removed after every run; the container's own files are read-only |
| The repo checkouts | Writable | Read-only; a run that writes tests gets its own copy |
| Other tickets' outputs, and its own ticket's approvals | Writable | Not reachable: a run gets a copy of its own ticket's folder |

How it works: each run container starts one process, the run agent (`run_agent.py`), which
listens on localhost. The dashboard hands it a run with the clicking member's credentials;
the agent executes the same `pipeline_runner.run_phase` the dashboard would, then kills
whatever the run left running (every process in the container at once, so one that keeps
forking cannot stay ahead) and empties `/tmp` (which holds `HOME`) and its own `/dev/shm`.
It does the same before it takes its first run, because a container that restarts keeps
its `/tmp`, and a run can make it restart. Only the dashboard
can start a run there: it and the agents share `QF_RUN_AGENT_TOKEN`, which the chart
generates and which never reaches a run. The token is never sent either. Every container
in a pod shares localhost, so a run could listen on the port of a run container that is
down; the agent proves it knows the token before the dashboard sends it anything, and the
dashboard proves the same with each request.

To turn it on:

- Set `runner.containers.count` (and `runner.containers.resources`; a run container needs
  what a run needs today, language servers included, and the node must fit N of them).
- With `auth.existingSecret`, add a `QF_RUN_AGENT_TOKEN` key to that Secret.
- The repo checkouts move to a volume every container mounts (`QF_REPOS_DIR=/repos`), so
  the first start clones them again.

The checkouts are read-only in a run container. Otherwise a run could leave code in one
that a later run executes with that person's credentials: collecting generated tests runs
the repo's `conftest.py`. Test generation is the one step that writes into a checkout (it
writes its tests there and collects them), so that run gets a private copy of the tests
repo's checkout (`primary_repo`, and `tier2_repo` when set), which goes away with the run.
The copy leaves out any virtualenv in the shared checkout, so collection builds its own
(`uv run`, with the repo's `uv.lock`); the generated tests reach the PR from the outputs
volume as before. The dashboard keeps the checkouts up to date, and a run can no longer
leave one with local changes, which stopped it from being updated.

Go's build, module and language-server caches are on a volume of their own that every
container writes (`/cache`). A run can change what is there; nothing QualityFlow runs
executes compiled Go code (`go vet` and `go test -c` only), so a changed cache can mislead
an answer, not run code in a later run.

A run container does not mount the outputs volume. It has outputs of its own (an
`emptyDir` the dashboard also mounts, at `/runs/<port>`): before a run the dashboard copies
the run's ticket folder there and nothing else, and after it brings back what the run
changed in that folder. So a run cannot read or change another ticket, and two of its own
ticket's files are never taken from it:

- `state/approvals.yaml`: the decisions people made. Only Approve, Un-approve and `/approve`
  change them.
- `repositories.overlay.yaml`: which checkouts the ticket's runs use. A path in it could
  point a later run's test collection at code this run wrote.

A file the run did not change is left as it is in the outputs volume, so a note someone
adds during the run is kept, and one it removed goes only if nobody changed it meanwhile.
A symlink the run made is never followed or brought back. A running step's progress and
log are read from its run container until it ends. If the dashboard restarts during a
run, that run's output is lost: run the step again.

How much memory: give a run container what the dashboard had for runs. Measured on a
project with large Go repos: a review peaked near 0.9 GB, and generating an STP, which
starts the language servers, peaked at 5.8 GB with their caches warm. With a 6Gi limit
the first, cold run was killed part way (the container restarts with exit code 137; the
dashboard says the run container stopped and to run the step again); the chart's default
is the dashboard's own limit, 8Gi.

What it costs: each run container reserves its own memory, and a run starts from an empty
`HOME`, so a tool that caches there is fetched again on every run (the Jira MCP server
that `uvx` downloads, for one). Go's caches are shared instead (above), so the cache the
dashboard warms while idle still serves runs. Test generation also builds the tests
repo's Python environment again on every run.

The image ships the GitHub CLI (`gh`, pinned by version and digest): the past-signers
lookup and the PR skills use it, with the clicking member's own token.

The image also ships the Cursor CLI (`agent`, pinned by version — see the
Containerfile comment on why the upstream `cursor.com/install` script can't be
pinned directly), `.cursor/` slash commands from the same `deploy.py --target
both` invocation, and a project-scoped `.cursor/mcp.json` with the same
mcp-atlassian + github servers and `${VAR}` placeholders as `.mcp.json` above.
Both CLIs are installed to a fixed, root-owned path (`/usr/local/bin`) rather
than a build-time `$HOME`, so they're on `PATH` for whatever arbitrary UID
OpenShift assigns at runtime, not just the UID that built the image. Measured
in-image: `agent` expands `${VAR}` placeholders inside an `.cursor/mcp.json`
`env` block from the process environment the same way `claude` does for
`.mcp.json` — see `audit-runs/RUN-2026-09-08-dual-runtime/A-02` for the
experiment. Whether headless Cursor runs additionally need `--approve-mcps`
and/or `--trust` to actually start those MCP servers (beyond the `-f`/`--force`
analog of Claude's `--dangerously-skip-permissions`) is still open — the CLI
would not spawn an unapproved server for `agent mcp list`/`list-tools` until
one was explicitly `agent mcp enable`d, and that approval state is scoped
per-project-path, which a shared, per-request headless invocation will need to
account for.

**This has no server-side Jira/GitHub identity of its own.** `.mcp.json`'s
`${JIRA_URL}`/`${JIRA_USERNAME}`/`${JIRA_API_TOKEN}`/`${GITHUB_PERSONAL_ACCESS_TOKEN}`
placeholders resolve from whatever environment the `claude` subprocess runs with, and
`pipeline_runner.py` overlays each request's own credentials there — the same browser-
stored, sent-per-request, never-persisted-server-side pattern "Push to PR" already uses.
Each person sets their Jira email + API token (and optionally their own GitHub token) in
the dashboard's own User Settings; that's what their Run clicks use. Server-side
`JIRA_URL`/`JIRA_USERNAME`/`JIRA_API_TOKEN`/`GITHUB_PERSONAL_ACCESS_TOKEN` env vars are
only the fallback for a request with no browser credentials (i.e. `QF_DASHBOARD_URL`
unset locally) — set none of them if you want every run attributed to a real person.

**Runtime, Cursor, Codex, and EnMaaS follow the same per-user pattern.** User Settings also has a
Runtime selector (Claude via Vertex / Cursor / Codex / EnMaaS), a Cursor API Key field, an
OpenAI/Codex API Key field, and an EnMaaS Key field. Each run's POST body carries `runtime` ("claude", "cursor",
"codex" or "enmaas"; absent or unknown means `QF_RUNNER_DEFAULT_RUNTIME`, default "codex") and the selected runtime key — browser-stored, sent only for that one request, overlaid onto the
subprocess env for that run only, and never persisted server-side (not in
`pipeline_state.yaml`, not logged, no server-side default). There is no server-side
fallback for `cursor_api_key`: unlike the Jira/GitHub env vars above, this credential is
per-user only by construction — an operator cannot pre-configure a shared Cursor key.
A person who never picked a runtime in Settings gets the server default
(`default_runtime` in `GET /api/models`), and Settings shows it selected.
The model picker next to each Run button is runtime-aware (`GET /api/models` returns
`{"default_runtime": "codex", "claude": {...}, "cursor": {...}, "codex": {...}, "enmaas": {...}}`); Cursor's default model (`cursor-grok-4.6-high`)
is pre-selected, and the picker lists the rest of the Cursor catalog (Composer, Claude,
Gemini, Grok variants) unless `QF_RUNNER_CURSOR_MODELS` replaces it.

**EnMaaS** is Red Hat's AI gateway (one key, from Atlas onboarding, for every model it
serves; the hosted GLM 5.3, DeepSeek V4.1 Flash and Muse Spark have no usage cost). An EnMaaS run is
`codex exec` with the gateway as its model provider (OpenAI Responses API) and the person's
key as `ENMAAS_KEY`; everything else is a Codex run. The hosted models are served by vLLM,
which rejects grammar tools, so the run's model catalog adds them with direct tools only
(the EnMaaS page's recipe). Hosted models price at $0 in `MODEL_PRICES`.

### Per-user Vertex credential

Each person supplies **two** things in Settings, not one:

- **Vertex credential (ADC JSON)** — who the run authenticates as.
- **Vertex project ID** — whose quota and bill the call lands on. The pod's
  `ANTHROPIC_VERTEX_PROJECT_ID` is only a fallback for a single-user (no-auth)
  dashboard; on a shared server a Claude run with no project is refused, because
  otherwise every person's run would spend one project's budget.
  `CLOUD_ML_REGION` can be overridden per user the same way.


When the dashboard runs Claude on Vertex (`ANTHROPIC_VERTEX_PROJECT_ID` set), **every
Claude run carries the clicking user's own Google identity, or it is refused.** A blank
credential returns `400 "Paste your Vertex credential in Settings (gcloud auth
application-default login)"` — there is deliberately **no** fallback to a shared,
server-mounted `GOOGLE_APPLICATION_CREDENTIALS`, so a run can never be silently billed
and audited to one person's account. The previously mounted `gcp-adc` secret and the
Deployment's `GOOGLE_APPLICATION_CREDENTIALS` env var are no longer used and should be
removed.

What each person does, once per Google Cloud session:

```bash
gcloud auth application-default login
cat ~/.config/gcloud/application_default_credentials.json   # macOS/Linux
```

and pastes the whole file contents into **User Settings → Vertex credential (ADC JSON)**.
Everyone shares the same project (`ANTHROPIC_VERTEX_PROJECT_ID`) and region
(`CLOUD_ML_REGION`); only the identity is per user, and each person needs
`roles/aiplatform.user` on that project.

Where it lives: browser `localStorage` only (`qf_gcp_adc`), sent in the run POST body,
written by `pipeline_runner.py` to a mode-0600 file inside a fresh 0700 temp dir for the
life of that one subprocess, pointed at by `GOOGLE_APPLICATION_CREDENTIALS` in the child
env (never argv), and deleted when the run ends — including on timeout or exception. It
is never logged, never written to `pipeline_state.yaml`, and refresh-token/client-secret
shapes are redacted out of any error text the CLI hands back. The Settings field is
never re-populated with the stored value; it shows "Credential stored" instead.

Expiry: the ADC file dies with the user's Google Cloud session (Google's default is 16h,
so in practice about once per working day). A run that hits it fails with "Vertex
credential expired or revoked — run `gcloud auth application-default login` again and
re-paste it in Settings". To revoke: `gcloud auth application-default revoke`, plus
clearing the field in Settings.

Trade-off, stated plainly: the pasted file holds a **refresh token for that person's
whole Google Cloud identity** (cloud-platform scope — Vertex accepts nothing narrower),
so it is now the largest credential in browser storage on this origin. What it buys is a
real per-person audit principal in GCP and no single shared account whose expiry takes
the whole team down at once.

The Helm chart mounts the outputs PVC at `/app/outputs`, matching the runner's
repository-relative artifact path. Set `runner.enabled: true` to enable the
dashboard Run buttons; leave it false when the image is used only for browsing
or uploads.

Headless runs pass `--dangerously-skip-permissions` to the CLI (writing files and
calling MCP tools can't prompt). That is a real trade-off once multiple people can
trigger it on shared infra — review it before turning `QF_RUNNER=cli` on for a team,
not just for a single-operator pilot.

## Observability

- `GET /metrics` (hand-rolled Prometheus text format) is served **unauthenticated**,
  same posture as `/healthz`/`/readyz` — it's exempt from the API-key/OIDC gate so
  a scraper doesn't need a credential. It's only reachable within the cluster via
  the ClusterIP Service by default; don't expose it externally without a
  NetworkPolicy or equivalent if that's a concern in your cluster.
- Structured JSON logs (`QF_LOG_FORMAT=json`) are the default so log shipping
  (Loki/ELK/etc.) doesn't need a custom parser; set `logging.level`/`logging.format`
  in `values.yaml` to change either.
- To let a Prometheus Operator scrape `/metrics` automatically, set
  `--set monitoring.enabled=true` (optionally `monitoring.interval` and
  `monitoring.labels` to match your Prometheus CR's `serviceMonitorSelector`).
  This renders a `ServiceMonitor` (`templates/servicemonitor.yaml`); it requires
  the Prometheus Operator CRDs, which is why it's off by default — leaving it
  disabled keeps the chart installable on clusters that don't have them.
- Alerting rules ship with the chart but are gated *separately*, so switching on
  scraping doesn't also start paging someone: `--set monitoring.enabled=true
  --set monitoring.rules.enabled=true` renders a `PrometheusRule`
  (`templates/prometheusrule.yaml`) with five alerts — pod not ready, >3 phase
  failures in 15m, git sync stale >15m, a data volume over 90% full, and a 5xx
  rate over 5%. `monitoring.rules.labels` matches your Prometheus CR's
  `ruleSelector`. Each alert maps to an entry in [Troubleshooting](#troubleshooting).
- `QF_FORWARDED_ALLOW_IPS` (`network.forwardedAllowIps`) controls which hop the
  app trusts for `X-Forwarded-For` when it identifies a caller for the
  write-endpoint rate limiter. **The chart's default is `*`** — trust exactly the
  one hop that connected, which behind this chart's own topology (ClusterIP
  Service, pod not otherwise reachable) is the Route/Ingress router, so the
  address it appends is the real client. The old `127.0.0.1` default trusted
  nothing, so every user keyed on the router pod and one person's clicking
  rate-limited the whole team out. Narrow it to the ingress controller's pod or
  service CIDR (e.g. `10.128.0.0/14`) whenever something else can reach the pod
  directly — `hostNetwork`, a NodePort Service, or a mesh sidecar — because then
  a client can append its own last hop. (`127.0.0.1` remains `ui.py`'s built-in
  default for a bare, non-chart run.)

## Troubleshooting

Detect → diagnose → fix. The signals below are the ones the chart's
[alerting rules](#observability) fire on, so an alert lands you in the matching entry.

### PVC full / ENOSPC

- **Detect** — `qf_disk_free_bytes / qf_disk_total_bytes` under 0.1
  (`QualityFlowDiskNearlyFull`); `/readyz` starts returning 503 because its write
  probe fails; uploads return `507`.
- **Diagnose** — `oc exec deploy/qf-qualityflow-dashboard -- df -h /app/outputs /data/config`.
  It is almost always the outputs volume: every re-run of a phase snapshots the
  previous artifacts under `outputs/<TICKET>/.previous`.
- **Fix** — prune the snapshots, then resize if it refills:
  ```bash
  oc exec deploy/qf-qualityflow-dashboard -- sh -c 'rm -rf /app/outputs/*/.previous'
  oc patch pvc qf-qualityflow-dashboard-outputs \
    -p '{"spec":{"resources":{"requests":{"storage":"20Gi"}}}}'   # needs an expandable StorageClass
  ```
  `persistence.outputs.size` in values keeps the new size across upgrades.

### Git sync stale or failing

- **Detect** — `qf_git_sync_last_success_timestamp` more than 900s behind `time()`
  (`QualityFlowGitSyncStale`); `GET /api/status` shows an old `last_sync`; the pod
  logs carry `Git sync failed`.
- **Diagnose** — the log line names the git error. Auth failure = `git.token` is
  missing, expired, or lacks read access to `git.repoUrl`. A timeout with no
  further detail = the remote is unreachable from the pod (egress policy, proxy)
  and `GIT_SYNC_TIMEOUT` (default 120s) killed it.
- **Fix** — rotate/set the token and force a sync:
  ```bash
  helm upgrade qf ./deploy/helm/qualityflow-dashboard --reuse-values --set git.token=<pat>
  curl -sf -X POST -H "X-API-Key: $QUALITYFLOW_API_KEY" https://<route-host>/api/sync
  ```
  Never put the credential in `git.repoUrl` — that value lands in the ConfigMap and
  is served by the anonymous `/api/status`. `git.token` goes to the Secret and is
  injected into the clone URL at runtime.

### OIDC redirect mismatch / login loop

- **Detect** — the IdP returns a 4xx on `/auth/callback` (`redirect_uri_mismatch`,
  `invalid_client`), or login "succeeds" and bounces straight back to the login
  page because no session cookie was stored.
- **Diagnose** — compare the three: `oidc.redirectUri` in values, the redirect URI
  registered on the IdP client, and the actual Route host
  (`oc get route qf-qualityflow-dashboard -o jsonpath='{.spec.host}'`).
- **Fix** — `OIDC_REDIRECT_URI` must equal `https://<route-host>/auth/callback`
  **exactly**: same scheme, same host, no trailing slash. If the browser reaches the
  dashboard over plain `http` (port-forward, no TLS on the Route), the always-`Secure`
  session cookie is dropped and login loops — that is what `QF_INSECURE_COOKIES=1` is
  for, and it is for local development only, never a cluster the team uses.

### API key rotation

1. Generate the new key and roll it into the release:
   ```bash
   NEW=$(openssl rand -hex 24)
   helm upgrade qf ./deploy/helm/qualityflow-dashboard --reuse-values --set auth.apiKey="$NEW"
   ```
   With `auth.existingSecret`, update `QUALITYFLOW_API_KEY` in that Secret and restart
   the Deployment instead (`oc rollout restart deploy/qf-qualityflow-dashboard`).
2. Update the `QUALITYFLOW_API_KEY` CI secret in **every onboarded repo** — the coverage
   upload job authenticates with it and starts failing 401 the moment the key changes.
3. If this instance is a manager rollup (`QF_PEERS` set), the same key is the bearer
   token it polls peers with: rotate every peer team instance to the new key in the
   same window, or the rollup goes blank.

### Pod OOMKilled

- **Detect** — `QualityFlowPodNotReady`, restart count climbing, and
  `oc describe pod -l app.kubernetes.io/name=qualityflow-dashboard` showing
  `Last State: Terminated, Reason: OOMKilled`.
- **Quieter form** — the kernel kills the biggest process in the pod, which during a run is
  usually a language server (gopls on a large Go repo), not the dashboard. The pod does
  not restart; the run's LSP calls fail instead and the phase shows
  "No LSP regression analysis" or "N of M LSP calls failed", followed by which server
  failed and how, e.g. "(3 timeouts on <repo>)". Check with
  `oc exec deploy/qf-qualityflow-dashboard -- cat /sys/fs/cgroup/memory.events`:
  `oom_kill` above 0 is this.
- **Diagnose** — the language servers dominate: gopls peaked at ~3.7 GB on a large Go repo (~160 MB checkout, Linux) with
  the patched bridge. Apart from them, the list/metrics routes hold a working set
  proportional to the number of tickets on the outputs PVC; count yours with
  `oc exec deploy/qf-qualityflow-dashboard -- sh -c 'ls /app/outputs | wc -l'`.
- **Fix** — raise the limit (default 8Gi) and let it restart:
  ```bash
  helm upgrade qf ./deploy/helm/qualityflow-dashboard --reuse-values \
    --set resources.limits.memory=12Gi
  ```
  Do **not** add replicas instead — task state is per-process (see
  [Single-replica](#single-replica--in-memory-state)).

### Backup and restore

What is on each volume, and what a backup is actually protecting:

| PVC | Holds | Regenerable? |
|---|---|---|
| `...-outputs` | STP/STD/test artifacts per ticket | Yes — re-run the pipeline |
| `...-outputs` | approvals, audit log, coverage history, usage log | **No** |
| `...-config` | pipeline config synced from `git.repoUrl` | Yes — from git |
| `...-config` | local edits made in the UI | **No** |

Back up (either one):

```bash
# CSI snapshot, if your StorageClass supports it — atomic, stays in-cluster
oc create -f - <<'EOF'
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata: {name: qf-outputs-backup}
spec: {source: {persistentVolumeClaimName: qf-qualityflow-dashboard-outputs}}
EOF

# or copy both mounts out to a workstation
oc rsync deploy/qf-qualityflow-dashboard:/app/outputs ./qf-backup/outputs
oc rsync deploy/qf-qualityflow-dashboard:/data/config  ./qf-backup/config
```

Restore:

- **Same namespace, data still there.** Both PVCs carry `helm.sh/resource-policy: keep`,
  so `helm uninstall` leaves them; a fresh `helm install qf ...` with the same release
  name re-binds to the existing PVCs and the data comes back with it. Nothing to restore.
- **Data lost, or a new cluster.** Install first so the PVCs and pod exist, then push the
  copy back in and restart:
  ```bash
  helm install qf ./deploy/helm/qualityflow-dashboard -f values.yaml
  oc rsync ./qf-backup/outputs/ deploy/qf-qualityflow-dashboard:/app/outputs
  oc rsync ./qf-backup/config/  deploy/qf-qualityflow-dashboard:/data/config
  oc rollout restart deploy/qf-qualityflow-dashboard
  ```
  From a VolumeSnapshot instead: create the PVCs from the snapshot (`spec.dataSource`)
  under the names `<release>-qualityflow-dashboard-outputs` / `-config` *before*
  `helm install`. Helm only adopts a pre-existing object that already carries its
  ownership metadata, so stamp it on first, or the install fails on "invalid ownership":
  ```bash
  for p in outputs config; do
    oc label   pvc qf-qualityflow-dashboard-$p app.kubernetes.io/managed-by=Helm
    oc annotate pvc qf-qualityflow-dashboard-$p \
      meta.helm.sh/release-name=qf meta.helm.sh/release-namespace="$(oc project -q)"
  done
  ```
  PVCs left behind by `helm uninstall` already have all of that — this is only for
  volumes you created yourself.

Rolling back a bad upgrade is `helm rollback` — see [PILOT.md](PILOT.md#rollback).

## Environment variables

Source of truth: the module docstring at the top of `../ui.py` and its
`os.environ.get(...)` call sites. Every variable below is read by `ui.py` — the
host/port/data-dir env binding and the Jira-TLS toggle landed in the Phase 1
container-readiness change; CLI flags (`--host`/`--port`) still override the env.

| Variable | Purpose | Default | Required |
|---|---|---|---|
| `QUALITYFLOW_API_KEY` | The team key: machine auth (CI upload, peer rollup) and one way to sign in for a change ([Signing in](#signing-in)) | — | No — but one sign-in way or `QF_DEV=1` must be set, or `ui.py` refuses to start |
| `QF_API_KEYS_FILE` | Personal keys: a YAML list of `{name, email, sha256}` (`scripts/qf_personal_key.py`); re-read when it changes | unset | No |
| `QF_AUTH_JIRA` | `1`: a person's own Jira email + API token (Settings) signs them in | unset | No |
| `QF_AUTH_GITHUB_ORG` | A person's own GitHub token signs them in when they are a member of this organization | unset | No |
| `QF_AUTH_ALLOWED_DOMAINS` | Comma-separated email domains the Jira and personal-key ways accept | unset (any) | No |
| `QF_PROXY_SECRET` | Cluster login: the password the oauth-proxy passes with the signed-in user (chart generates it) | unset | No |
| `QF_OWNER_ONLY` | A ticket's documents and runs can be changed only by its owner and the people the owner shared it with ("Whose ticket it is" above). `0` switches it off | `1` | No |
| `QF_ADMINS` | Comma-separated usernames or emails of people who may change any ticket. When set, only they can take a ticket over | unset (anyone signed in can take over) | No |
| `QF_DEV` | Unauthenticated-writes mode — the only thing this toggles is letting `ui.py` start with no sign-in way set | unset | No |
| `QF_HOST` | Bind address (env; `--host` overrides) | `0.0.0.0` | No |
| `PORT` | Listen port (env; `--port` overrides) | `8420` | No |
| `QF_OUTPUTS_DIR` | Writable outputs directory (points at the outputs PVC mount) | `/app/outputs` | No |
| `QF_CONFIG_DIR` | Writable config directory (points at the config PVC mount) | `/data/config` | No |
| `QF_CONFIG_PR_REPO` | Set when the config dir is not where the config lives (e.g. baked into the image, so a restart drops dashboard edits): the `owner/repo` that holds it. Each config change made in the dashboard (Configuration, Repositories, toggles, import) is then committed to a PR on that repo, `qualityflow/config-<project>`, opened with the editor's GitHub token, instead of changing the files here; it applies once the PR merges and the dashboard is redeployed. Creating a project from the dashboard is refused | unset (edits write `QF_CONFIG_DIR`) | No |
| `QF_CONFIG_PR_BRANCH` | The branch those PRs target | `main` | No |
| `QF_CONFIG_PR_ROOT` | The config dir's path in that repo | `config` | No |
| `QF_CLUSTER_LABEL` | Free-text label identifying this cluster/instance in the UI | `local` | No |
| `QUALITYFLOW_BASE_URL` | This dashboard's own external URL (chart: `dashboardUrl`). **Must be set for coverage onboarding**: the workflow it commits to your repos POSTs `QUALITYFLOW_API_KEY` to this URL, so it is never taken from the request's `Host` header or body — `/api/coverage/onboard` and `/api/coverage/bulk-onboard` return `503` while it is unset | unset | Only for coverage onboarding |
| `QF_LOG_FORMAT` | Structured logging output format: `json` or `text` | `json` | No |
| `QF_LOG_LEVEL` | Log level (`DEBUG`/`INFO`/`WARNING`/`ERROR`) | `INFO` | No |
| `QF_FORWARDED_ALLOW_IPS` | Upstream hop(s) trusted for `X-Forwarded-For` when computing client IP (rate limiter). Narrow it if anything can reach the pod directly — see [Observability](#observability) | `*` from the chart (`network.forwardedAllowIps`); `127.0.0.1` in a bare `ui.py` run | No |
| `QF_PEERS` / `QF_PEERS_FILE` | Comma-separated peer dashboard URLs (or a file of them) — presence makes this a manager rollup | unset | No |
| `QF_RUNNER` | `cli` turns on the dashboard's Run/Push buttons — see "Turning on in-dashboard runs" below | unset | No |
| `QF_RUNNER_DEFAULT_RUNTIME` | Runtime (`claude`, `cursor`, `codex` or `enmaas`) for a run whose request names none — everyone who has not picked one in Settings, and `pipeline_runner.py run`. Anyone can still pick another in Settings; an unknown value means `codex` | `codex` | No |
| `QF_RUNNER_MODEL` / `QF_RUNNER_MODELS` | Default model / dropdown choices for the runner's Claude bucket. Empty `QF_RUNNER_MODELS` uses the built-in Claude CLI catalog, including aliases, 1M-context variants, and Vertex-pinned IDs | inherit session / built-in catalog | No |
| `QF_RUNNER_CURSOR_MODELS` | Extra/override model ids offered in the runner's Cursor bucket, comma-separated. Empty = built-in catalog (Grok, Composer, Claude, Gemini). Cursor's default (`cursor-grok-4.6-high`) is always included | built-in catalog | No |
| `QF_RUNNER_CODEX_MODEL` / `QF_RUNNER_CODEX_MODELS` | Default model / dropdown choices for the Codex bucket. Empty `QF_RUNNER_CODEX_MODELS` offers every model the image's Codex CLI lists (`codex debug models`) plus the built-in list, so a new model needs only a `CODEX_CLI_VERSION` bump; one with no price row runs and reports tokens without a cost | `gpt-5.6-sol` (default), the CLI's models, then `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-6-astra`, `gpt-5.5`, `gpt-5.2` (plus retained legacy choices) | No |
| `QF_RUNNER_ENMAAS_MODEL` / `QF_RUNNER_ENMAAS_MODELS` | Default model / dropdown choices for the EnMaaS bucket (exact gateway model ids; add a frontier model only if your keys may spend budget on it) | `rits/zai-org/glm-5-3`; GLM 5.3, DeepSeek V4.1 Flash and Muse Spark | No |
| `QF_ENMAAS_BASE_URL` | EnMaaS gateway URL (no `/v1`) | `https://api.enmaas.devshift.net` | No |
| `ENMAAS_KEY` | EnMaaS key for a single-user laptop dashboard or `pipeline_runner.py run`; stripped from member runs on a shared server, where each person pastes their own | unset | No |
| `QF_RUNNER_TIMEOUT` | Runner execution timeout | — | No |
| `QF_RUNNER_CODEX_SANDBOX` | Codex `--sandbox` mode. `workspace-write` is for a laptop run: writes stay in the repo (add other checkouts under `[sandbox_workspace_write] writable_roots` in `.codex/config.toml`), and the run's LSP bridges are pre-approved | `danger-full-access` (the pod is the boundary) | No |
| `QF_RUNNER_CODEX_NETWORK` | With `workspace-write`: `off` cuts the shell's network (MCP servers still reach Jira) | `on` | No |
| `QF_MAX_CONCURRENT_RUNS` | Pipeline runs allowed at once on this dashboard (all members, all tickets). Past it a Run answers 429; a ticket also runs one phase at a time (409). One pod shares 2 CPU / 8Gi and one UID across runs | `2` | No |
| `QF_JIRA_INSECURE_TLS` | Skip TLS verification for internal self-signed Jira (default: verify) | unset | No |
| `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | IdP client credentials | unset (OIDC off) | No |
| `OIDC_DISCOVERY_URL` | `.well-known/openid-configuration` URL | unset | No |
| `OIDC_ISSUER` | Alternative to discovery URL; discovery URL is derived from it | unset | No |
| `OIDC_REDIRECT_URI` | Override behind a TLS-terminating proxy | derived | No |
| `OIDC_ALLOWED_DOMAINS` / `OIDC_ALLOWED_GROUPS` | CSV allowlists (email domain / IdP group claim) | unset (allow all) | No |
| `OIDC_PUBLIC_READ` | Allow anonymous GETs, require login only for writes | `false` | No |
| `SESSION_SECRET` | Cookie-signing secret — **required whenever OIDC is enabled**; chart auto-generates one if `oidc.sessionSecret` is left blank | — | Conditional |
| `GIT_REPO_URL` / `GIT_BRANCH` | Pull pipeline config from git instead of the bundled default | unset / `main` | No |
| `GIT_SYNC_INTERVAL` | Seconds between background git syncs | `300` | No |
| `QF_REPOS_DIR` | Where the dashboard shallow-clones every repo in the projects' `repositories.yaml` (tests repo, design docs, context repos) and then fast-forwards it each sync interval; it sets each repo's `local_path_env` to its checkout, so runs get LSP and the existing-test search. A variable the operator sets is left alone. Unset = off (laptops use their own clones). The pod's status is on `/api/status` → `team_repos` | `/tmp/qualityflow-team-repos` (image) | No |
| `QF_LSP_WARM` | After startup, while no run is going, the dashboard loads each Go checkout into its language server once, so the server's on-disk cache is warm before a run's first code lookup (a new pod starts with an empty cache: measured on a large Go repo, the first lookup took 33 s cold and 5 s warm). A run that starts meanwhile stops the load, and it is tried again when idle. It stops for good if the container passes three quarters of its memory limit: the Go language server took about 4 GiB on that repo. Progress is on `/api/status` → `lsp_warm`. `0` switches it off | `1` | No |
| `QF_CLAUDE_CONFIG_TEMPLATE` | A Claude config dir copied into every Claude run's fresh `CLAUDE_CONFIG_DIR`; the image's has the LSP plugins for Go, Python, TypeScript/JavaScript, Java, C/C++ and Rust installed. STP and codegen runs (Claude and Codex) also get one `mcp-language-server` per checked-out repo, rooted at the repo, for cross-file references | `/opt/claude-config` (image) | No |
| `QF_REVIEW_POLL_INTERVAL` | Seconds between PR review-cycle polls (needs a GitHub token; loop is off without one) | `600` | No |
| `QF_REVIEW_NUDGES` | `off` keeps the review-cycle tile/insights/history but sends no Slack nudges — use it for a first rollout on a repo with a long queue, then flip to `on` | `on` | No |
| `QF_REVIEW_DIGEST` | `off` disables the Monday-morning (06:00 UTC) Slack digest per project: over-SLA count with the change since last week, medians, completed cycles, five oldest waits. `POST /api/review-cycle/digest` (write-gated) sends it on demand | `on` | No |
| `ANTHROPIC_VERTEX_PROJECT_ID` / `CLOUD_ML_REGION` | Use Vertex AI as the Claude backend | unset / `us-east5` | No |
| `ANTHROPIC_API_KEY` | Use the direct Anthropic API instead of Vertex | unset | No |
| `CLAUDE_MODEL` | Model id for the dashboard's own Claude client | `claude-sonnet-4@20250514` | No |
| `SONAR_TOKEN` | SonarQube/SonarCloud auth | unset | No |
| `SONARCLOUD_TOKEN` | Alias for `SONAR_TOKEN`, read only if that is unset. The chart only ever sets `SONAR_TOKEN` (from `tokens.sonar.token`) — this name exists for hand-rolled deployments | unset | No |
| `SONAR_HOST_URL` | SonarQube/SonarCloud base URL | `https://sonarcloud.io` | No |
| `CODECOV_API_TOKEN` | Codecov API auth | unset | No |
| `SLACK_WEBHOOK_URL` | Slack notifications | unset (no-op if unset) | No |
| `CORS_ORIGINS` | Comma-separated allowed CORS origins | unset (same-origin only) | No |
| `GITHUB_TOKEN` / `GITHUB_PERSONAL_ACCESS_TOKEN` | GitHub API auth (PRs, issues) | unset | No |
| `GITLAB_PERSONAL_ACCESS_TOKEN` | GitLab API auth | unset | No |
| `QUALITYFLOW_GIT_TOKEN` | Single-token fallback for both forges, read only when the forge-specific name above is unset. The chart sets the specific names (from `tokens.github` / `tokens.gitlab`) — this name exists for hand-rolled deployments | unset | No |
| `JIRA_URL` / `JIRA_API_TOKEN` | Jira base URL and API token (`JIRA_USERNAME` also read) | unset | No |

The image's language servers: Go and Python always; `--build-arg LSP_EXTRA_LANGUAGES="typescript java c rust"` (the default) picks the rest. A team whose repos are only Go and Python builds with `LSP_EXTRA_LANGUAGES=""` and saves about 1 GB uncompressed.

The chart splits these across a ConfigMap (non-secret) and a Secret (`QUALITYFLOW_API_KEY`,
`SESSION_SECRET`, and any of the tokens above you set under `values.yaml`'s `tokens.*`) —
see `templates/configmap.yaml` and `templates/secret.yaml`. Set `auth.existingSecret` to
bring your own Secret instead of letting the chart create one.

Variables with no dedicated `values.yaml` key of their own — `QF_JIRA_INSECURE_TLS`,
`QF_RUNNER_TIMEOUT`, `GIT_SYNC_INTERVAL`, `QF_REVIEW_POLL_INTERVAL`, `QF_REVIEW_NUDGES`, `QF_REVIEW_DIGEST`, `SLACK_WEBHOOK_URL` — go
through the chart's
`extraEnv` map, which is rendered into the same ConfigMap:

```yaml
extraEnv:
  QF_RUNNER_TIMEOUT: "900"
  GIT_SYNC_INTERVAL: "60"
```

`extraEnv` is rendered *before* the chart-managed keys, so anything that does have its own
key (`logging.level`, `cors.origins`, ...) must be set there — a duplicate in `extraEnv` is
overridden. It lands in a ConfigMap in plaintext; route real secrets through
`auth.existingSecret` instead.

## Cluster overlays

Some per-team config should reach the image but never the public repo — the
`review_sla.slack_users` map of GitHub logins to Slack member ids is the
canonical case. Keep such files under `deploy/cluster-<name>/config/…`,
mirroring the `config/` tree; that directory is gitignored (`deploy/cluster-*/`).
At build time copy it over the checkout before `oc start-build --from-dir` /
`podman build`, so an overlaid `config/projects/<team>/project.yaml` replaces the
committed one. Overlays are whole files, not merges: start from a copy of the
committed file and add the private keys. The `example` project's `project.yaml`
shows the `review_sla` block an overlay typically carries.

## Cutting a release

**Bump `Chart.yaml` before you tag.** `values.yaml` leaves `image.tag` empty and
`deployment.yaml` falls back to `.Chart.AppVersion`, so `appVersion` is what a default
install actually pulls. Tagging without bumping it leaves the chart installing the
*previous* image while the git tag claims otherwise — and nothing fails, so the only
symptom is a cluster quietly running old code.

1. **Bump `deploy/helm/qualityflow-dashboard/Chart.yaml`** — both `version` (the chart)
   and `appVersion` (the image, and the `app.kubernetes.io/version` pod label). Use the
   unprefixed number: `0.3.0`, not `v0.3.0`.
2. **Merge that to `main`**, so the tag lands on a commit whose chart is self-consistent.
3. **Tag and push** — this is what triggers the build:
   ```bash
   git tag -a v0.3.0 -m "v0.3.0 — <one line>"
   git push origin v0.3.0
   ```
4. **Watch [`publish-image.yml`](../.github/workflows/publish-image.yml)** and confirm it
   pushed. Nothing else builds the `Containerfile` — it is *not* exercised by PR CI, so a
   broken dependency or COPY path first surfaces here. If it fails, delete the tag
   (`git push --delete origin v0.3.0`), fix, and re-tag.
5. **Verify the tags that actually reached the registry**, rather than trusting the green
   check:
   ```bash
   gh run view <run-id> --log | grep -oE 'qualityflow-dashboard:[A-Za-z0-9._-]+' | sort -u
   ```
   Expect exactly four: `X.Y.Z`, `X.Y`, `latest`, and `sha-<short>`. All unprefixed — a
   `v` in front of the number means something upstream changed and the chart's default
   will no longer resolve.
6. **Write the release notes** (`gh release create v0.3.0 --verify-tag --notes-file …`).
   Lead with breaking changes and what to do about them — an operator reads this while
   deciding whether an upgrade is safe, not afterwards.

### Version choice

Pre-1.0, bump the **minor** for anything breaking, not just for features: a changed API
verb or response shape, a values key that now fails the render, or an endpoint that starts
rejecting input it used to accept. `v0.2.0` carried four such changes.

### Checking what a release will pull

```bash
helm template t deploy/helm/qualityflow-dashboard --set auth.apiKey=x | grep 'image:'
```

Run it before tagging. If that prints the previous version, step 1 hasn't been done.
