# Architecture

Otto is a single-process asyncio application: a `Runtime` object owns every
subsystem, agents run through the OpenAI Agents SDK, and everything the user
sees flows through one event bus into the Textual TUI.

Related docs: [Configuration](configuration.md) · [Agents](agents.md) ·
[Development](development.md)

## Module map

| Module | Responsibility |
|---|---|
| `otto.config` | Pydantic settings loaded from environment/`.env` (`OTTO_` prefix, `__` nesting) |
| `otto.auth` | Provider-abstract authentication: API-key and ChatGPT/Codex OAuth (PKCE) strategies, 0600 credential store |
| `otto.core` | Cross-cutting primitives: event bus, approval gate, domain types, retry policy, error hierarchy, logging |
| `otto.memory` | aiosqlite database with ordered migrations; typed repositories per domain type; KV store |
| `otto.plugins` | Plugin contracts (`PluginSet`/`AgentSpec`/`IntegrationSpec`), registry, built-in plugin set |
| `otto.integrations` | Async wrappers for external services: Composio MCP, Clay, HeyGen, ElevenLabs, Remotion |
| `otto.agents` | Agent construction (`OttoAgent`, `build_sdk_agent`), shared run context, agent implementations |
| `otto.workflows` | `TaskLedger` (plan/task bookkeeping) and `CampaignScheduler` (multi-touch sequences) |
| `otto.tui` | Textual application: chat, dashboard, approvals, plan, health, and help screens |
| `otto.runtime` | Composition root: constructs and owns every subsystem; the only object the TUI/CLI touch |
| `otto.cli` | Typer entry point: `otto` (TUI) and `otto run "…"` (headless) |

## Runtime lifecycle

```python
runtime = await Runtime.create(settings)   # wire everything
await runtime.ensure_authenticated()       # resolve + activate OpenAI credentials
result = await runtime.run_goal("...")     # streams events to runtime.bus
await runtime.aclose()
```

`Runtime.create` performs, in order:

1. **Logging + database** — connect aiosqlite, run append-only migrations
   (`PRAGMA user_version`), build the `MemoryStores` repositories.
2. **Event bus and approval gate** — the gate persists every decision to the
   `approval_audit` table via an `on_record` hook.
3. **Plugin discovery** — register the built-in `PluginSet`, then discover
   third-party sets from the `otto.plugins` entry point.
4. **Integrations start** — each enabled `IntegrationSpec` (its `enabled`
   predicate inspects settings) is built and `start()`ed; disabled ones are
   skipped and logged.
5. **Agents built children-first** — agent specs declare `manages` edges;
   the runtime builds a spec only once everything it manages is already built
   (managers consume children via `OttoAgent.as_tool`). A dependency cycle or
   missing dependency raises `PluginError`.

`run_goal` hands the goal to the `manager` agent with a persistent
`SQLiteSession` (conversation memory), streams the run onto the bus, and writes
a row to the `runs` ledger with the token usage the run consumed — on success
*and* on failure, so spend is auditable after the fact.

`aclose` fails every pending approval closed before shutting anything down: a
reviewer who has gone away can never answer, and the tool coroutine awaiting
that decision would otherwise hang forever.

`health()` probes storage, credentials, and each integration's
`health_check()`, backing both `otto doctor` and the TUI's health screen.

## Agent tree

```
manager
├── outreach_manager
│   ├── lead_finder
│   ├── lead_enricher
│   ├── email_outreach
│   ├── linkedin_outreach
│   └── twitter_outreach
├── video_manager
│   ├── asset_generator
│   ├── motion_graphics
│   └── youtube_uploader
├── idea_research
└── lead_finder          (also directly reachable by the manager)
```

Edges are agent-as-tool calls, not handoffs: an orchestrator invokes a child
as a function tool and receives its final output.

## Event flow

Agents run via `run_streamed_to_bus` (`otto/agents/base.py`), which consumes
the SDK's stream and republishes each event as a typed `OttoEvent`:

```
Agents SDK stream events ──► run_streamed_to_bus ──► EventBus ──► TUI
                                                            ├──► structured logs
(text deltas, tool calls/results, handoffs)                 └──► tests
```

Event kinds cover agent lifecycle (`AGENT_STARTED/FINISHED/FAILED/DELTA/HANDOFF`,
`TOOL_CALLED/RESULT`), human-in-the-loop (`APPROVAL_REQUESTED/RESOLVED`), and
workflow progress (`PLAN_CREATED`, `TASK_UPDATED`). The bus is fan-out pub/sub
with a bounded queue per subscriber; a wedged subscriber drops events (counted
in `bus.dropped`) rather than stalling the runtime.

## Approval sequence

Every tool performing an external action passes through the `ApprovalGate`:

```
tool (e.g. send_email)
  │ approval.require(action="email.send", summary, detail, requested_by)
  │
  ├─ policy AUTO_APPROVE ─► record + proceed
  ├─ policy DENY_ALL ─────► record + raise ApprovalDeniedError
  │
  └─ policy ALWAYS_ASK:
       │ emit APPROVAL_REQUESTED ─────────► TUI shows approval modal
       │ await future (optional timeout)          │  human decides
       │ ◄──────────── gate.resolve(request_id, decision, reason)
       │
       ├─ approved ─► record + emit APPROVAL_RESOLVED ─► perform the send
       ├─ denied ───► record + raise ApprovalDeniedError (never retried)
       └─ timeout ──► record + raise ApprovalTimeoutError
```

Every outcome is appended to the in-memory audit log, persisted to the
`approval_audit` table (readable via `ApprovalAuditStore.list`, `otto approvals`,
and the TUI's approvals screen), and announced on the bus.

Two properties are worth stating explicitly.

**What was reviewed is what is sent.** The caller builds the provider arguments
*once*, passes them as `payload=`, and then acts on
`ApprovalRecord.approved_payload` — never on arguments rebuilt after the
decision. That also makes reviewer edits meaningful: fields the request lists in
`editable_fields` can be rewritten in the modal, and `resolve()` discards edits
to any other key, so a payload cannot be redirected (e.g. a recipient swapped)
through the edit path.

**Nothing is left undecided.** The TUI queues requests and shows one modal at a
time; if a modal fails to open it denies the request rather than leaving the
tool suspended; `timeout_seconds` defaults to 30 minutes; and shutdown cancels
whatever is still pending. Denials and timeouts are never retried, because a
retried send is a duplicate send.

## Authentication

```
Runtime.auth  →  OpenAIAuth            (chooses a strategy, activates it)
                 ├── OpenAIAuthProvider   API key   → set_default_openai_key()
                 └── CodexOAuthProvider   OAuth     → set_default_openai_client(
                                                        base_url=codex_base_url)
```

`OpenAIAuth.get_credentials()` follows `settings.auth.method`. Under `auto` an
API key wins whenever one resolves (environment, settings, or store) and a
stored ChatGPT session is the fallback; `activate()` then dispatches on the
credential's method, so the rest of the runtime never knows which was used.

The OAuth path is authorization-code + PKCE with a loopback redirect
(RFC 8252). `otto/auth/oauth.py` holds the provider-neutral pieces — verifier
and challenge, a one-shot `LoopbackCallbackServer` that answers exactly one
path and refuses a callback whose `state` does not match, and the token-request
helper (which never echoes response fields other than `error`/
`error_description` into messages). `otto/auth/codex_auth.py` supplies the
endpoints, reads the account id out of the id_token, refreshes shortly before
expiry, and can adopt an existing `~/.codex/auth.json` session — writing
refreshed tokens only to Otto's own store.

Because those tokens address the ChatGPT/Codex backend rather than
`api.openai.com`, activating one also disables Agents-SDK tracing: the exporter
authenticates with an API key that an OAuth session does not have. See
[Configuration](configuration.md#chatgpt-codex-sign-in) for the operational
caveats.

## Campaign sequencing

```
otto tick ──► CampaignScheduler.due()      what is ready, given delays and state
          ──► Runtime.run_goal(step task)  outreach agent drafts it
          ──► approval gate + send gate    human decides; limits apply
          ──► record_outcome()             advance, or park for a day
```

`CampaignScheduler` contains no LLM calls: it decides *what* should happen and
*when*, and the outreach agent decides *what to say*. Because each step is an
ordinary goal, follow-ups inherit the whole safety model — approval, the
do-not-contact list, rate limits, compliance text.

Stops are absolute and checked at dispatch: a reply (`mark_replied`), a
suppression, a paused campaign, or an erased lead all remove work from the
queue before an agent is ever invoked.

## Spend, pacing, and compliance

Three enforcement points, none of which is a prompt:

- `BudgetGuard` (`otto/core/budget.py`) is fed usage on every stream event and
  raises `BudgetExceededError` mid-run when a ceiling is crossed; the daily
  ceiling is checked against the run ledger *before* a run starts.
- `SendGate` (`otto/core/sending.py`) counts the persisted `sends` table for
  hourly, daily, spacing, and per-domain limits — so restarting does not reset
  them — and appends the opt-out line before the reviewer sees the draft.
- `RetentionSweeper` (`otto/memory/store.py`) applies retention windows and
  implements `otto forget` for erasure requests.

## Crash safety

Otto holds an advisory PID lock on its data directory (`otto/core/instance.py`)
because a second process would interleave writes on the single SQLite
connection and keep its own approval queue. A lock left by a crash is detected
via the dead PID and reclaimed.

At startup `Runtime._reconcile` fails forward anything a previous process left
mid-flight — runs still marked RUNNING, video jobs in GENERATING_ASSETS or
RENDERING — because nothing about them is resumable once the subprocess and
provider poll are gone. Clay submissions are recorded in the KV store before
Otto waits, and a callback that arrives with nobody waiting is stored rather
than dropped.

## Untrusted content

Search results and inbox contents pass through
`otto/agents/guardrails.py`: instruction-like spans are stripped, the
remainder is fenced with provenance, and long pages are truncated so a hostile
page cannot flood the context. This reduces what reaches the model; the
structural defence is still that write tools are absent from every tool list
and every external action passes the human gate.

## Do-not-contact list

`SuppressionStore` holds `(target, channel)` rows, where `channel` may be `*`.
Outreach tools check it twice — before drafting (via the lead's address for that
channel) and again immediately before sending (on the address being used) —
*before* the approval gate, so a suppressed contact never even reaches a
reviewer. A failed lookup refuses the send rather than allowing it.

## Read/write tool split (Composio)

The security-critical design decision lives in `otto/integrations/composio.py`.
Each channel (email, linkedin, twitter, youtube, search) is a `ToolkitGroup`
declaring separate `read_tools` and `write_tools`:

- **Read tools** are exposed to the model via a per-group MCP server
  (`MCPServerStreamableHttp`) with a static allowlist filter. The model can
  fetch emails, search, or look up profiles freely.
- **Write tools** (send, post, upload) are *never present in any MCP server's
  tool list*. They are reachable only through `ComposioMCP.call_tool`, invoked
  from Otto's own function tools, which call `ApprovalGate.require` first.

Why: the model can never call a send tool directly, even if prompted or
prompt-injected to — the tool simply does not exist in its tool list, and the
only code path to the write tool passes through the human gate. `call_tool`
also fails closed on any tool name not declared in the group's lists.

Composio sessions are created via the Tool Router API
(`POST /api/v3.1/tool_router/session`, one per channel group and user) and the
resulting MCP URLs cached in the KV store; explicit
`OTTO_COMPOSIO__<GROUP>_MCP_URL` settings override session creation. A cached
URL that Composio has expired surfaces as a connect failure: Otto drops it,
mints a fresh session, and retries once (only when the URL came from a session
it can re-mint — an operator-supplied URL fails loudly instead).

`call_tool` retries **reads** once and **writes** never: a send whose response
was lost but which reached the provider must not be repeated.

## Memory design

Three complementary layers, all SQLite under `~/.otto/`:

1. **Domain JSON tables** (`otto.db`) — leads, campaigns, messages, video
   jobs, research findings, approval audit. Full objects are stored as JSON
   documents; frequently-queried fields (status, email, channel…) are
   mirrored into indexed columns. Typed repositories in `otto/memory/store.py`.
2. **SDK conversation memory** (`sessions.db`) — the Agents SDK's
   `SQLiteSession`, one per named session, giving multi-turn continuity.
3. **KV cache** (the `kv` table) — small runtime state: Composio session
   URLs, current plan pointer, serialised plans.

Schema v2 adds three tables: `suppressions` (do-not-contact), `runs` (per-goal
token usage and cost), and `spend` (paid external actions in native units —
ElevenLabs characters, HeyGen videos).

All writes go through `Database.transaction()`, which serialises them on a lock
and commits atomically. Without it, two tasks sharing the single aiosqlite
connection can interleave statements and one task's `commit()` can flush the
other's half-written state.

## TUI structure

```
OttoApp
├── ChatScreen        prompt + transcript + activity feed + status bar
├── AuthScreen        modal shown when no credentials resolve
├── DashboardScreen   f2  leads, messages, videos, campaigns, research,
│                         do-not-contact, runs
├── ApprovalsScreen   f3  pending queue + persisted decision history
├── PlanScreen        f4  the manager's task ledger for the current goal
├── HealthScreen      f5  runtime.health() + token usage + spend
├── HelpScreen        f1  keys, slash commands, safety model
└── ApprovalModal         approve / edit / deny / approve+trust
```

Two workers run on the app's event loop: `bus-consumer` fans events out to the
transcript, activity panel, and status bar; `approval-queue` drains queued
`APPROVAL_REQUESTED` events into modals one at a time. The chat screen runs each
goal in a cancellable Textual worker (`ctrl+r`), and slash commands (`/help`,
`/plan`, `/suppress …`, `/session …`) are handled locally without invoking an
agent.

## Retry policy

`otto/core/retry.py` centralises retries on tenacity: exponential backoff with
jitter (default 4 attempts, 30 s max wait), honouring `Retry-After` on rate
limits. Only exceptions classified retryable are retried — transient httpx
errors, HTTP 408/429/5xx, and `OttoError`s that set `retryable=True`.
An `ApprovalDeniedError` is never retryable by design: a denial is a decision,
and retrying it could produce a duplicate send.

## Plugin system

Otto is assembled from *plugin sets* — frozen dataclasses in
`otto/plugins/base.py`:

- `AgentSpec(name, description, build, manages=(), enabled=…)` — `build`
  receives the `Runtime` and returns an `OttoAgent`; `manages` wires
  agent-as-tool edges; `enabled` inspects settings.
- `IntegrationSpec(name, description, build, enabled=…)` — `build` returns an
  `Integration` (async `start`/`aclose`/`health_check` lifecycle).
- `PluginSet(name, agents, integrations, metadata)` — a named bundle.

Built-ins ship as the `builtin` plugin set (`otto/plugins/builtin.py`). Third
parties publish an `otto.plugins` entry point resolving to a `PluginSet` (or a
zero-arg callable returning one):

```toml
# pyproject.toml of otto-slack (a hypothetical third-party package)
[project.entry-points."otto.plugins"]
slack = "otto_slack.plugin:plugin_set"
```

```python
# otto_slack/plugin.py
from otto.plugins.base import AgentSpec, IntegrationSpec, PluginSet

def _build_slack(runtime):
    from otto_slack.integration import SlackIntegration
    return SlackIntegration(runtime.settings)

def _build_agent(runtime):
    from otto_slack.agent import build
    return build(runtime)

def plugin_set() -> PluginSet:
    return PluginSet(
        name="slack",
        integrations=(IntegrationSpec(
            name="slack", description="Slack messaging", build=_build_slack,
        ),),
        agents=(AgentSpec(
            name="slack_outreach", description="Sends Slack DMs (gated)",
            build=_build_agent,
        ),),
    )
```

The registry discovers it at startup; its integration starts and its agent is
built alongside the built-ins. See [Development](development.md) for the full
extension guides.
