# Configuration

Otto reads settings from the environment and from `.env` (see
[`.env.example`](../.env.example)). Every variable carries the `OTTO_` prefix;
nested groups use a double underscore, e.g. `OTTO_OPENAI__API_KEY`. Secrets are
`SecretStr` and never appear in logs.

Related docs: [Architecture](architecture.md) · [Agents](agents.md) ·
[Development](development.md)

## Settings reference

Source of truth: `src/otto/config/settings.py`.

### Core

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_DATA_DIR` | path | `~/.otto` | Root for the database, sessions, credentials, assets, and logs |
| `OTTO_DB_FILENAME` | str | `otto.db` | SQLite filename inside the data dir |
| `OTTO_LOG_LEVEL` | `DEBUG\|INFO\|WARNING\|ERROR` | `INFO` | Structured-log verbosity |

### OpenAI (`OTTO_OPENAI__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_OPENAI__API_KEY` | secret | unset | API key; `OPENAI_API_KEY` env var takes precedence |
| `OTTO_OPENAI__ORGANIZATION` | str | unset | OpenAI organisation id |
| `OTTO_OPENAI__PROJECT` | str | unset | OpenAI project id |
| `OTTO_OPENAI__DEFAULT_MODEL` | str | `gpt-5.2` | Model for all agents unless overridden |
| `OTTO_OPENAI__MANAGER_MODEL` | str | unset | Stronger model for the orchestrators (`manager`, `outreach_manager`, `video_manager`) |
| `OTTO_OPENAI__AGENT_MODELS` | JSON object | `{}` | Per-agent overrides, e.g. `{"lead_finder": "gpt-5.2-mini"}` |
| `OTTO_OPENAI__TRACING_ENABLED` | bool | `true` | Agents SDK tracing on/off |
| `OTTO_OPENAI__PRICE_INPUT_PER_MTOK` | float | unset | USD per million input tokens, for cost estimates |
| `OTTO_OPENAI__PRICE_OUTPUT_PER_MTOK` | float | unset | USD per million output tokens |

Model resolution is most-specific-wins: `agent_models[name]` → `manager_model`
(orchestrators only) → `default_model`. With no prices configured, `otto runs`
reports cost as unknown rather than as zero.

### Composio (`OTTO_COMPOSIO__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_COMPOSIO__API_KEY` | secret | unset | Composio API key; enables tool-router session creation |
| `OTTO_COMPOSIO__GMAIL_MCP_URL` | str | unset | Explicit Gmail MCP URL (overrides session creation) |
| `OTTO_COMPOSIO__LINKEDIN_MCP_URL` | str | unset | Explicit LinkedIn MCP URL |
| `OTTO_COMPOSIO__TWITTER_MCP_URL` | str | unset | Explicit X/Twitter MCP URL |
| `OTTO_COMPOSIO__YOUTUBE_MCP_URL` | str | unset | Explicit YouTube MCP URL |
| `OTTO_COMPOSIO__SEARCH_MCP_URL` | str | unset | Explicit search MCP URL |
| `OTTO_COMPOSIO__USER_ID` | str | `otto-default` | Composio user/entity id owning the connected accounts |

### Clay (`OTTO_CLAY__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_CLAY__WEBHOOK_URL` | str | unset | Clay table webhook-source URL to push leads into |
| `OTTO_CLAY__WEBHOOK_AUTH_TOKEN` | secret | unset | Sent as `x-clay-webhook-auth`; also the callback shared secret |
| `OTTO_CLAY__CALLBACK_HOST` | str | `127.0.0.1` | Host Otto's callback listener binds to |
| `OTTO_CLAY__CALLBACK_PORT` | int | `8710` | Port for the callback listener |
| `OTTO_CLAY__ENRICHMENT_TIMEOUT_SECONDS` | float | `300` | How long to wait for Clay's enriched-row callback |

### HeyGen (`OTTO_HEYGEN__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_HEYGEN__API_KEY` | secret | unset | HeyGen API token (v3) |
| `OTTO_HEYGEN__BASE_URL` | str | `https://api.heygen.com` | API base URL |
| `OTTO_HEYGEN__DEFAULT_AVATAR_ID` | str | unset | Avatar used when a prompt names none |
| `OTTO_HEYGEN__DEFAULT_VOICE_ID` | str | unset | Voice used when a prompt names none |
| `OTTO_HEYGEN__POLL_INTERVAL_SECONDS` | float | `10` | Interval between render-status polls |
| `OTTO_HEYGEN__POLL_TIMEOUT_SECONDS` | float | `1200` | Give up waiting for a render after this long |

### ElevenLabs (`OTTO_ELEVENLABS__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_ELEVENLABS__API_KEY` | secret | unset | ElevenLabs API key |
| `OTTO_ELEVENLABS__DEFAULT_VOICE_ID` | str | `21m00Tcm4TlvDq8ikWAM` | Default voice ("Rachel") |
| `OTTO_ELEVENLABS__MODEL_ID` | str | `eleven_multilingual_v2` | TTS model |
| `OTTO_ELEVENLABS__OUTPUT_FORMAT` | str | `mp3_44100_128` | Audio output format |

### Remotion (`OTTO_REMOTION__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_REMOTION__PROJECTS_DIR` | path | `~/.otto/remotion` | Where scaffolded video projects live |
| `OTTO_REMOTION__NPX_BINARY` | str | `npx` | npx executable used to scaffold and render |
| `OTTO_REMOTION__RENDER_TIMEOUT_SECONDS` | float | `1800` | Kill a render after this long |
| `OTTO_REMOTION__CONCURRENCY` | int | unset | Render worker count (unset lets Remotion decide) |

### Budget (`OTTO_BUDGET__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_BUDGET__MAX_TOKENS_PER_RUN` | int | unset | Abort a run past this many tokens |
| `OTTO_BUDGET__MAX_COST_PER_RUN_USD` | float | unset | Abort a run past this estimated cost (needs prices) |
| `OTTO_BUDGET__MAX_COST_PER_DAY_USD` | float | unset | Refuse to start once today's spend reaches this |
| `OTTO_BUDGET__MAX_TURNS` | int | `30` | Agents-SDK turn ceiling for one run |

Ceilings **abort**, they do not warn. Usage up to the abort is still recorded,
and a cost ceiling with no token prices configured logs that it cannot be
enforced rather than silently passing.

### Sending (`OTTO_SENDING__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_SENDING__MAX_PER_HOUR` | JSON object | `{"email": 20, "linkedin": 10, "twitter": 10}` | Rolling-hour cap per channel |
| `OTTO_SENDING__MAX_PER_DAY` | JSON object | `{"email": 100, "linkedin": 30, "twitter": 50}` | Rolling-24h cap per channel |
| `OTTO_SENDING__MIN_SECONDS_BETWEEN_SENDS` | float | `20` | Minimum spacing on a channel |
| `OTTO_SENDING__MAX_PER_DOMAIN_PER_DAY` | int | `5` | Emails to one recipient domain per day (0 disables) |
| `OTTO_SENDING__REQUIRE_UNSUBSCRIBE` | bool | `true` | Append an opt-out line to cold email |
| `OTTO_SENDING__UNSUBSCRIBE_TEXT` | str | see settings | The opt-out wording |
| `OTTO_SENDING__PHYSICAL_ADDRESS` | str | unset | Postal address appended to cold email |

Counts come from the persisted `sends` table, so limits survive restarts and
cannot be reset by starting a new run. Throttles are checked **before** the
approval prompt — you are never asked to approve something a limit refuses.

### Retention (`OTTO_RETENTION__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_RETENTION__LEAD_DAYS` | int | unset | Delete *uncontacted* leads after this long |
| `OTTO_RETENTION__MESSAGE_DAYS` | int | unset | Delete messages after this long |
| `OTTO_RETENTION__RESEARCH_DAYS` | int | unset | Delete findings after this long |
| `OTTO_RETENTION__RUN_DAYS` | int | `365` | Trim the run and send ledgers |
| `OTTO_RETENTION__PURGE_ON_STARTUP` | bool | `false` | Apply the policy automatically at startup |

Approval-audit rows are never swept: they are the record of what a human
authorised. Use `otto purge` to apply the policy on demand and `otto forget
<lead-id>` for a data-subject deletion request.

### Authentication (`OTTO_AUTH__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_AUTH__METHOD` | `auto\|api_key\|codex_oauth` | `auto` | Which sign-in Otto uses |
| `OTTO_AUTH__REUSE_CODEX_CLI_LOGIN` | bool | `true` | Adopt an existing `codex login` session |
| `OTTO_AUTH__CODEX_CLI_AUTH_PATH` | path | `~/.codex/auth.json` | Where that session lives |
| `OTTO_AUTH__CODEX_CLIENT_ID` | str | Codex's public client | OAuth client id (public, no secret) |
| `OTTO_AUTH__CODEX_ISSUER` | str | `https://auth.openai.com` | Authorize/token host |
| `OTTO_AUTH__CODEX_BASE_URL` | str | `https://chatgpt.com/backend-api/codex` | API base used while signed in with ChatGPT |
| `OTTO_AUTH__CALLBACK_HOST` | str | `localhost` | Loopback redirect host |
| `OTTO_AUTH__CALLBACK_PORT` | int | `1455` | Preferred loopback redirect port (Codex's registered fallback `1457` is used if 1455 is occupied) |
| `OTTO_AUTH__CALLBACK_PATH` | str | `/auth/callback` | Loopback redirect path |
| `OTTO_AUTH__CALLBACK_TIMEOUT_SECONDS` | float | `300` | How long to wait for the browser redirect |

### Approval (`OTTO_APPROVAL__…`)

| Variable | Type | Default | Purpose |
|---|---|---|---|
| `OTTO_APPROVAL__POLICY` | `always_ask\|auto_approve\|deny_all` | `always_ask` | How external actions are gated |
| `OTTO_APPROVAL__TIMEOUT_SECONDS` | float | `1800` | Seconds to wait for a decision before failing the action closed; set empty to wait forever |
| `OTTO_APPROVAL__AUTO_APPROVE_ACTIONS` | JSON list | `[]` | fnmatch patterns approved without asking under `always_ask` |

Under `always_ask` there are two narrower escape hatches, both audited like any
other decision:

- **Rules** — `auto_approve_actions` (e.g. `["elevenlabs.*"]`) skip the prompt
  for cheap, reversible steps. `deny_all` ignores them: a dry run stays a dry run.
- **Session trust** — pressing `t` in the approval modal approves that action
  for the rest of the process (cleared on exit, or from the approvals screen).

A timeout fails the action closed and is never retried, the same as a denial.

## Integration setup guides

### OpenAI

Create a project-scoped API key ("sk-proj-…") at
<https://platform.openai.com/api-keys> and put it in `OPENAI_API_KEY` or
`OTTO_OPENAI__API_KEY`, or run `otto auth login` to validate and store one.
This is the officially supported path: it works against `api.openai.com` and
keeps tracing available. Otto's resolution order and credential store are
described in the [README](../README.md#authentication); the alternative
ChatGPT sign-in is below.

### ChatGPT (Codex) sign-in

An alternative to an API key: `otto auth login --codex` runs OAuth 2.0 with
PKCE against `auth.openai.com`, captures the redirect on
`http://localhost:1455/auth/callback`, and stores the tokens in Otto's 0600
credential file under a separate slot from any API key. In the TUI, press
`ctrl+o` on the auth screen (or enter on an empty field).

```bash
otto auth login --codex                 # browser sign in
otto auth login --codex --device-auth   # headless/device-code sign in
otto auth status            # what is configured, and which would be used
otto auth logout --codex    # drop the session, keep any API key
```

**What it is.** A public OAuth client — there is no client secret, and the
PKCE verifier plus a random `state` are what bind the callback to the process
that started it. Otto refuses a callback whose `state` does not match.

**What it is not.** These tokens do not work against `api.openai.com`. Otto
points the Agents SDK at `OTTO_AUTH__CODEX_BASE_URL`
(`https://chatgpt.com/backend-api/codex`) and sends the `chatgpt-account-id`
read from the id_token. Consequences worth knowing before you depend on it:

- Usage is billed to the **ChatGPT plan** you signed in with, under that
  plan's limits — not an API account's.
- **Tracing is turned off** for the session. The Agents-SDK exporter posts to
  `api.openai.com` with an API key; an OAuth session has no equivalent, so
  leaving tracing on would only produce export failures.
- Eligibility is enforced server-side. If runs fail with 401/403, that account
  or plan cannot drive this backend — use an API key.
- OpenAI documents this flow for its own Codex clients. Using it from a
  third-party app is not something they publish support for, and the client id
  or endpoints can change without notice. `OTTO_AUTH__CODEX_CLIENT_ID`,
  `_ISSUER`, and `_BASE_URL` exist so you can point them elsewhere if it moves.

**Reusing a `codex login`.** If `~/.codex/auth.json` exists, Otto adopts that
session rather than making you sign in twice. An adopted session carries no
recorded expiry, so Otto refreshes it once on first use to learn the real
lifetime, then keeps refreshed tokens in **its own** store — Codex's file is
never written. Turn adoption off with
`OTTO_AUTH__REUSE_CODEX_CLI_LOGIN=false`.

**Precedence.** Under `method=auto` an API key wins whenever one resolves; the
ChatGPT session is the fallback. Pin either with
`OTTO_AUTH__METHOD=api_key` or `OTTO_AUTH__METHOD=codex_oauth`.

**Callback ports.** Otto follows Codex CLI's registered callback ports: it
prefers `1455` and falls back to `1457` when the default is busy. For a remote
or headless machine, use `otto auth login --codex --device-auth` instead; it
does not require a localhost callback.

### Composio

Composio brokers Otto's access to Gmail, LinkedIn, X/Twitter, YouTube, and web
search over MCP.

1. Create an account at <https://app.composio.dev> and copy an API key into
   `OTTO_COMPOSIO__API_KEY`.
2. **Connect accounts.** For each channel you want, create an auth config for
   the toolkit and connect an account under it (dashboard, or programmatically
   via Composio's `link()` connected-account flow, which returns a redirect URL
   for the user to complete OAuth). Otto uses these toolkits: `gmail`,
   `linkedin`, `twitter`, `youtube`, and `composio_search` (the search toolkit
   needs no connected account).
3. Set `OTTO_COMPOSIO__USER_ID` to the Composio user/entity id that owns the
   connected accounts (defaults to `otto-default`).

With just the API key, Otto creates one Tool Router MCP session per channel at
first use and caches the URL. If you prefer dedicated MCP servers generated in
the Composio dashboard, set the explicit `OTTO_COMPOSIO__<CHANNEL>_MCP_URL`
variables — an explicit URL always overrides tool-router session creation for
that channel.

Caveats:

- **Twitter/X** requires bringing your own X developer app via Composio custom
  auth; the default managed app does not support posting on your behalf.
- **Managed Google apps** (Composio's default Gmail/YouTube OAuth apps) share
  quota across all Composio users and can hit limits; for production use,
  configure your own Google Cloud OAuth app in the auth config.

### Clay

Clay has no public synchronous enrichment API — automation is asynchronous and
table-mediated, and **requires a Clay plan with HTTP API access (Growth plan
or above)**. Also note webhook-created tables count against Clay's lifetime row
allowance (50k rows on typical plans), so prune test tables.

One-time table setup in the Clay UI:

1. Create a table and add a **"Monitor Webhook" source**. Copy its URL into
   `OTTO_CLAY__WEBHOOK_URL` and its auth token into
   `OTTO_CLAY__WEBHOOK_AUTH_TOKEN` (Otto sends it as `x-clay-webhook-auth`).
2. Add your enrichment columns (Find Email, Enrich Person, …).
3. Add a trailing **"HTTP API" column** that POSTs the enriched row back to
   Otto once the row's enrichments finish:
   - URL: `http://<callback_host>:<callback_port>/webhooks/clay`
   - Header: `Authorization: Bearer <webhook auth token>` (the same token
     doubles as the callback shared secret)
   - Body: JSON that maps the original `request_id` through from the source
     row plus every enriched field, e.g.:

     ```json
     {
       "request_id": "{{request_id}}",
       "lead_id": "{{lead_id}}",
       "email": "{{Find Email}}",
       "title": "{{Enrich Person.title}}",
       "company": "{{Enrich Person.company}}"
     }
     ```

Otto correlates the callback to the submission via `request_id` and resolves
the waiting enrichment call (`enrich_and_wait`), timing out after
`OTTO_CLAY__ENRICHMENT_TIMEOUT_SECONDS`.

**Reachability:** Clay must be able to reach the callback URL. For local runs
behind NAT, expose the listener with a tunnel (ngrok, cloudflared, …) and put
the tunnel URL in the Clay HTTP API column; `127.0.0.1:8710` only works when
Otto runs somewhere Clay can reach.

### HeyGen

Otto uses HeyGen's **API v3** (`x-api-key` auth, `POST /v3/videos`, polling
`GET /v3/videos/{id}`). **API v2 sunsets on 31 October 2026** — use a v3 key.

1. Get the API token from the HeyGen app: Settings → Subscriptions & API →
   API token → `OTTO_HEYGEN__API_KEY`.
2. Optionally set `OTTO_HEYGEN__DEFAULT_AVATAR_ID` and
   `OTTO_HEYGEN__DEFAULT_VOICE_ID`; the asset-generator agent can also list
   available avatars/voices at runtime.

Video generation consumes HeyGen credits, so it always passes through the
approval gate.

### ElevenLabs

Get an API key from your ElevenLabs profile and set
`OTTO_ELEVENLABS__API_KEY`. The default model is `eleven_multilingual_v2`, a
stable high-quality choice; if you switch models, check ElevenLabs' current
model list first — several older models (e.g. the v1 generation) were
deprecated by mid-2026. The default voice is "Rachel"
(`21m00Tcm4TlvDq8ikWAM`); any voice id from your voice library works.

Synthesis consumes character quota, so it is approval-gated.

### Remotion

Remotion renders motion-graphics videos locally from React projects — no API
key. Requirements:

- **Node.js 18 or newer** and `npx` on `PATH` (Otto shells out to
  `npx create-video` and `npx remotion render`; override binaries with
  `OTTO_REMOTION__NPX_BINARY`).
- Projects are scaffolded under `OTTO_REMOTION__PROJECTS_DIR`.

## Compliance before you send

Cold outreach is regulated. Otto enforces what it can in code, but the
configuration is yours to get right:

- **Opt-out** — appended to every cold email (`REQUIRE_UNSUBSCRIBE`), before
  the reviewer sees the draft, so it cannot be edited away afterwards.
- **Postal address** — CAN-SPAM requires one in commercial email. Otto has no
  default; set `OTTO_SENDING__PHYSICAL_ADDRESS`. `otto doctor` reports a ✘ on
  the `compliance` row until you do.
- **Do-not-contact** — checked before drafting and again before sending.
- **Honour opt-outs immediately** — `otto suppress <address>`, or let the
  outreach manager call `suppress_contact` when someone asks.
- **Erasure** — `otto forget <lead-id>` removes a person's record and
  messages. Keep a retention window configured so data does not accumulate
  indefinitely.

None of this is legal advice, and Otto cannot know which regime applies to
you. If you are emailing the EU or UK, check your lawful basis before the
first send.

## Verifying a configuration

```bash
otto doctor          # probes auth, storage, and every configured integration
otto doctor --json   # same, machine-readable (exit code 1 when not ready)
```

`doctor` builds the real runtime, so it also proves every agent can be
constructed. A `✘` on `openai`, `database`, or `agents` means Otto cannot run;
a `✘` on an integration only means the agents that depend on it are absent.

## Do-not-contact list

The suppression list is checked before a message is drafted *and* again before
it is sent, on the address itself — no agent can route around it, and a
suppressed send is recorded as rejected.

```bash
otto suppress jane@example.com --reason "asked to be removed"
otto suppress @handle --channel twitter --reason "blocked us"
otto suppressions
otto unsuppress jane@example.com
```

Targets are normalised (trimmed and lowercased). `--channel *` (the default)
covers every channel; a channel-specific entry only blocks that channel. Inside
a session you can also type `/suppress jane@example.com reason` in the TUI, and
the outreach manager agent has `suppress_contact` so a "please remove me" reply
is actioned immediately.

## Usage and spend

Every `run_goal` writes a row to the `runs` table with token counts and (when
prices are configured) an estimated cost. Paid asset generation appends to the
`spend` table in native units — ElevenLabs characters, HeyGen videos.

```bash
otto runs            # per-run tokens and cost, plus totals
```

The same figures appear on the TUI health screen (`f5`).

## Remotion licensing

Remotion is *source-available, not open source*. Individuals
and small teams may use it free of charge, but **for-profit organisations with
4 or more employees require a paid company licence** — see
<https://remotion.pro> and the Remotion licence terms before using Otto's
motion-graphics agent commercially.
