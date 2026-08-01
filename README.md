# Otto — AI Marketing CLI

Otto is a multi-agent AI marketing assistant that runs in your terminal. A tree of
twelve specialised agents — built on the **OpenAI Agents SDK** and rendered in a
**Textual** TUI — plans and executes lead generation, enrichment, multi-channel
outreach, research, and video production, with a human in the approval loop for
every external action.

## Features

- **Multi-agent orchestration** on the OpenAI Agents SDK: a top-level manager
  plans work into a persistent task ledger and delegates to domain managers and
  specialists (agents-as-tools, children built before their orchestrators).
- **Textual TUI** with screens for the conversation, a dashboard over
  everything stored, the approval queue, the live plan, and a health/spend view
  — all fed by one event bus; plus a headless `otto run "…"` mode.
- **Human-approval gate for every external action.** Sending an email, posting
  to LinkedIn/X, uploading to YouTube, or spending HeyGen/ElevenLabs credits
  suspends the agent until you decide. You can **edit the draft in the approval
  modal** — the edited version is what gets sent — or approve and trust that
  action for the rest of the session. Policies: `always_ask` (default),
  `auto_approve` (headless/CI), `deny_all` (dry run), plus per-action
  auto-approve rules.
- **Campaign sequences with follow-ups**: define a multi-touch sequence once
  ("day 0 email, day 3 bump, day 7 LinkedIn"), enrol leads, and run what is
  due with `otto tick`. A reply or an opt-out stops the sequence immediately.
- **Do-not-contact list** checked before drafting *and* before sending, on the
  address itself, so no agent can route around it.
- **Pacing and compliance built in**: per-channel hourly/daily caps, a
  per-domain cap, minimum spacing, and an opt-out line appended to every cold
  email before it reaches the reviewer.
- **Spend ceilings that stop a run**, not just report on it, plus a daily cap.
- **Crash-safe**: one instance per data directory, work interrupted by a crash
  is reconciled at startup, and Clay enrichments survive a restart.
- **Usage and spend ledgers**: per-goal token counts (and cost, if you configure
  prices) plus a record of every paid HeyGen/ElevenLabs action.
- **SQLite persistence**: leads, campaigns, messages, video jobs, research
  findings, suppressions, runs, spend, an approval audit log, and SDK
  conversation sessions all live under `~/.otto/`.
- **Plugin architecture**: agents and integrations are declared as
  `AgentSpec`/`IntegrationSpec` bundles; third-party packages contribute via the
  `otto.plugins` entry point.
- **Integrations**: Clay (async lead enrichment via table webhooks), Composio
  (Gmail, LinkedIn, X, YouTube, web search over MCP), HeyGen v3 (avatar video),
  ElevenLabs (voiceover), Remotion (local motion-graphics rendering).

## Requirements

- Python 3.11+
- Node.js 18+ with `npx` (only for Remotion motion-graphics rendering)
- An OpenAI API key; all other integrations are optional and enabled by configuration

## Install

```bash
uv venv
uv pip install -e ".[dev]"
```

## Quick start

```bash
cp .env.example .env   # fill in at least your OpenAI key
otto doctor            # check auth, storage, and integrations
otto                   # launch the TUI
otto run "find 10 leads at seed-stage fintechs and draft intro emails"
```

Inside the TUI: `f1` help, `f2` dashboard, `f3` approvals, `f4` plan,
`f5` health, `ctrl+r` cancel the running goal. Slash commands (`/plan`,
`/suppress jane@example.com`, `/session client-a`) work from the prompt.

Agents and integrations enable themselves based on what you configure: with no
Composio key the outreach channels are absent; with no HeyGen key the avatar
tools are absent; and so on.

## Authentication

Two ways in. Both sit behind the provider-abstract `AuthProvider` interface
(`src/otto/auth/base.py`), and `OTTO_AUTH__METHOD` (`auto` by default) picks
between them.

### API key — the documented path

```bash
otto auth login                 # validates, then saves to ~/.otto/credentials.json (0600)
```

Resolution order: `OPENAI_API_KEY` → `OTTO_OPENAI__API_KEY` in `.env`/settings
→ the local credential store → the TUI prompt. Works against
`api.openai.com`, keeps Agents-SDK tracing available, and is what Otto uses
when both methods are configured.

### Sign in with ChatGPT (Codex OAuth)

```bash
otto auth login --codex         # browser OAuth 2.0 + PKCE, no key to paste
otto auth login --codex --device-auth  # headless device-code OAuth
```

In the TUI: press `ctrl+o` on the auth screen (or enter on an empty field). If
you have already run `codex login`, Otto adopts that session from
`~/.codex/auth.json` automatically — disable with
`OTTO_AUTH__REUSE_CODEX_CLI_LOGIN=false`.

Know what this does before you rely on it:

- It uses your **ChatGPT plan**, not an API account, and talks to the
  **ChatGPT/Codex backend** (`https://chatgpt.com/backend-api/codex`) rather
  than `api.openai.com`.
- **Agents-SDK tracing is disabled** while it is active — the trace exporter
  needs an `api.openai.com` key, which an OAuth session has no equivalent of.
- Whether a given account or plan may drive it is enforced server-side. A
  401/403 at run time means "not this account" and the fix is an API key.
- OpenAI publishes this flow for its own Codex clients, not for third-party
  apps; the client id and endpoints can change without notice.

Tokens (access, refresh, and the account id read from the id_token) are stored
in the same 0600 credential file, under a separate provider slot so both
methods can coexist. Otto refreshes shortly before expiry and never writes
back to Codex's own file. `otto auth status` shows exactly what is configured
and which one would be used.

## Agent roster

| Agent | Role |
|---|---|
| `manager` | Top-level orchestrator: plans, delegates, tracks, retries |
| `outreach_manager` | Coordinates outreach across all channels |
| `video_manager` | Orchestrates video creation workflows |
| `lead_finder` | Discovers and manages prospects |
| `lead_enricher` | Enriches leads through Clay |
| `email_outreach` | Sends and manages email campaigns (Composio Gmail MCP) |
| `linkedin_outreach` | Handles LinkedIn outreach (Composio LinkedIn MCP) |
| `twitter_outreach` | Manages X/Twitter outreach (Composio Twitter MCP) |
| `idea_research` | Performs web research through Composio Search MCP |
| `asset_generator` | Generates avatar videos (HeyGen) and voiceovers (ElevenLabs) |
| `motion_graphics` | Generates and renders Remotion motion-graphics projects locally |
| `youtube_uploader` | Uploads finished videos to YouTube (Composio MCP) |

## Command line

| Command | Does |
|---|---|
| `otto` | Launch the TUI |
| `otto run GOAL [--approve-all\|--dry-run] [--session S]` | One headless run |
| `otto doctor` | Probe auth, storage, and every integration (exit 1 if not ready) |
| `otto auth login [--codex]\|status\|logout` | API key, or sign in with ChatGPT |
| `otto leads\|messages\|videos\|approvals\|runs\|plan` | Inspect stored state |
| `otto campaigns\|due\|tick` | Sequences: list, preview what is due, run it |
| `otto suppress\|unsuppress\|suppressions` | Manage the do-not-contact list |
| `otto forget <lead>\|purge\|backup <path>` | Erase a person, apply retention, back up |

Every inspection command takes `--json`.

## Campaigns

```bash
otto run "create a 3-step campaign for seed fintech CTOs and enrol my new leads"
otto campaigns          # progress per campaign
otto due                # what would run right now
otto tick               # run it — each send still needs your approval
```

A campaign is an objective plus an ordered sequence. Otto tracks each lead's
position and when the next step falls due; `otto tick` runs whatever is ready.
Steps that are refused (rate limit, denial) are retried tomorrow rather than
lost, and a reply ends the sequence for that lead everywhere.

`tick` is deliberately a command, not a daemon: it goes through the same
approval gate as everything else. Schedule it only with an approval policy you
have chosen on purpose.

## Operating it

- **One Otto per data directory.** A second process is refused with a clear
  message; a lock left by a crash is reclaimed automatically.
- **Crash recovery.** Runs and video jobs interrupted by an exit are marked
  failed at startup with a reason, instead of looking active forever.
- **Backups.** `otto backup ~/otto-backup.db` uses SQLite's online backup, so
  it is safe while Otto is running.
- **Logs.** `~/.otto/otto.log.jsonl` rotates at 10 MB, and every event passes
  through a redaction pass so tokens and keys never land in it.
- **Budgets.** Set `OTTO_BUDGET__MAX_COST_PER_DAY_USD` before leaving it
  unattended.

## Safety model

Two mechanisms keep the model from acting on the outside world unsupervised.
First, Composio tools are split: **read** tools (fetch email, search, look up
profiles) are exposed to agents through per-channel MCP servers with static
allowlists, while **write** tools (send, post, upload) are never in the model's
tool list at all — they are reachable only through Otto's own function tools,
which run the approval gate before invoking them. Second, the gate itself
suspends the tool coroutine until a human decision arrives; a denial raises a
non-retryable error, and every decision is recorded in a persistent audit table.

Three further properties make that hold up in practice. The arguments the
reviewer sees *are* the arguments that get sent — tools act on
`ApprovalRecord.approved_payload` rather than rebuilding them after approval, and
edits to fields the request did not mark editable are discarded. Writes are never
retried, because a send whose response was lost but which reached the provider
must not be repeated. And nothing is left undecided: requests queue one modal at
a time, a failed dialog denies rather than hangs, approvals time out after 30
minutes by default, and shutdown fails anything still pending closed.

## Documentation

- [Architecture](docs/architecture.md) — module map, runtime lifecycle, event and approval flow, plugin system
- [Configuration](docs/configuration.md) — full settings reference and per-integration setup guides
- [Agents](docs/agents.md) — every agent's tools, behaviour, and example prompts
- [Development](docs/development.md) — dev setup, tests, and extension guides

## Licence

MIT. Note that Remotion itself is source-available with its own licensing terms
— see [docs/configuration.md](docs/configuration.md#remotion).
