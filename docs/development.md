# Development

Related docs: [Architecture](architecture.md) · [Configuration](configuration.md) ·
[Agents](agents.md)

## Setup

```bash
uv venv
uv pip install -e ".[dev]"
cp .env.example .env      # an OpenAI key is only needed to actually run agents
```

## The loop

```bash
pytest                    # unit tests, no network, no API key needed
ruff check src tests      # lint (ruff's config lives in pyproject.toml)
ruff format src tests     # formatting
mypy                      # strict; keep it at zero
otto doctor               # does the real runtime build and are integrations reachable?
```

All three of `pytest`, `ruff check`, and `mypy` must be clean before a change
lands; CI runs exactly those (`.github/workflows/ci.yml`).

For TUI work:

```bash
textual console           # in one terminal
textual run --dev otto.tui.app:OttoApp   # in another (needs a runtime; usually easier to just run `otto`)
```

## Testing conventions

- `asyncio_mode = "auto"`, so async tests need no decorator.
- Shared fixtures live in `tests/conftest.py`: `bus`, `db`, `stores`,
  `clean_env`, `settings`. `clean_env` strips `OTTO_*`/`OPENAI_API_KEY` and
  chdirs to a tmp dir so no real `.env` leaks in.
- **Fakes must not drift from the real class.** Where a fake stands in for an
  integration, subclass the real one and override only the parts that touch the
  network or a subprocess — `FakeRemotion` in `tests/unit/test_agents_video.py`
  does this, and the drift it used to hide (an async agent call against sync
  integration methods) was a real runtime bug that tests passed straight over.
- TUI tests drive Textual's `Pilot`. Two gotchas worth knowing:
  `App.query` does not descend into pushed screens (query the screen instead),
  and a property that shadows a Textual attribute — `is_running` is the one that
  bit us — silently breaks mounting.
- Tools are plain async functions, so unit-test them directly with a stub
  context (`Ctx(context=OttoContext(...))`) rather than through the SDK.

## Adding an agent

1. Write `src/otto/agents/<area>/<name>.py` with a module-level `INSTRUCTIONS`
   string, async tool functions, and:

   ```python
   def build(runtime: Runtime) -> OttoAgent:
       agent = build_sdk_agent(
           name="my_agent",
           instructions=INSTRUCTIONS,
           context=runtime.context,
           tools=[function_tool(_my_tool, name_override="my_tool")],
       )
       return OttoAgent(name="my_agent", description="…", agent=agent)
   ```

2. Add an `AgentSpec` to `otto/plugins/builtin.py` (or your own plugin set).
   Set `manages=(...)` if it consumes other agents as tools — the runtime builds
   children first — and `enabled=` if it needs configuration to make sense.
3. If the agent performs an external action, gate it (below) and document it in
   [Agents](agents.md).

## Gating an external action

Anything that sends, posts, uploads, or spends money goes through the approval
gate. Build the provider arguments **once**, hand them to the gate, and act on
what comes back:

```python
send_args = {"recipient_email": to_email, "subject": subject, "body": body}
try:
    record = await ctx.context.approval.require(
        action="email.send",                  # stable dotted id, used by rules and the audit log
        summary=f"Send email to {to_email}",  # one line for the reviewer
        detail=send_args,                     # what the modal shows
        payload=send_args,                    # what will actually be sent
        editable_fields=("subject", "body"),  # what the reviewer may rewrite
        requested_by="email_outreach",
    )
except ApprovalDeniedError as exc:
    return f"Denied: {exc}"                   # never retry a denial
except ApprovalTimeoutError as exc:
    return f"Not sent — no decision: {exc}"

result = await composio_call(ctx, "email", "GMAIL_SEND_EMAIL", record.approved_payload)
```

Rules for gated tools:

- Act on `record.approved_payload`, never on arguments rebuilt after approval.
  Otherwise what was reviewed and what was sent can diverge.
- Return a string describing what happened; do not raise into the model. A
  denial is information, not an error condition.
- Check the suppression list before drafting *and* before sending
  (`suppression_block` in `otto/agents/outreach/_tools.py`).
- Never retry a write on a transport error — `ComposioMCP.call_tool` already
  refuses to, because a retried send is a duplicate send.

## Adding an auth strategy

Implement `AuthProvider` (`get_credentials`, `validate`, plus an `activate`
that installs the credentials into the Agents SDK), give it its own
`provider_name` so its entry in the credential store cannot collide, and wire
it into `OpenAIAuth` (`otto/auth/openai_login.py`) or a sibling facade. The
OAuth primitives in `otto/auth/oauth.py` — PKCE, the loopback listener, the
token helper — are provider-neutral and worth reusing.

Two rules that the tests enforce:

- **Never resolve a callback whose `state` does not match** the one you sent.
- **Never put a token in an error message.** `_safe_error` deliberately
  extracts only `error`/`error_description` from a token response.

Tests fake the network at the `exchange_token` seam and deliver callbacks over
a real TCP socket (`tests/unit/test_auth_oauth.py`); no test opens a browser,
and `clean_env` repoints `OTTO_AUTH__CODEX_CLI_AUTH_PATH` so a suite run can
never read the developer's real `~/.codex/auth.json`.

## Adding an integration

Subclass `Integration` (`start`, `aclose`, `health_check`), then register an
`IntegrationSpec` with an `enabled` predicate that inspects settings. `aclose`
must never raise, and `health_check` should be cheap — `otto doctor` and the TUI
health screen call it. Add settings as a nested `BaseModel` on `Settings` and
document them in [Configuration](configuration.md).

## Database migrations

`MIGRATIONS` in `otto/memory/db.py` is an append-only list; `PRAGMA
user_version` tracks the applied count. Add a new string to the end — never edit
an existing entry, since deployed databases have already run it. Every write
must go through `Database.transaction()`.

## Publishing a third-party plugin

Expose an `otto.plugins` entry point resolving to a `PluginSet` (or a zero-arg
callable returning one); see the worked example at the end of
[Architecture](architecture.md#plugin-system). Otto discovers it at startup,
starts its integrations, and builds its agents alongside the built-ins.
