"""Help screen: keys, slash commands, and the safety model in one place."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Header, Markdown

HELP = """\
# Otto

Type a goal into the input at the bottom and press **enter**. Otto's manager
agent plans it, delegates to specialists, and asks you to approve anything
that touches the outside world.

## Keys

| Key | Does |
|---|---|
| `f1` / `?` | This help |
| `f2` | Dashboard — leads, messages, videos, campaigns, research, suppressions |
| `f3` | Approvals — pending queue and decision history |
| `f4` | Plan — the manager's task ledger for the current goal |
| `f5` | Health — integrations, auth, token usage and spend |
| `ctrl+r` | Cancel the running goal |
| `ctrl+l` | Clear the chat |
| `ctrl+p` | Command palette |
| `ctrl+q` | Quit |
| `up` / `down` | Previous / next prompt (when the input is empty) |

## In the approval modal

| Key | Does |
|---|---|
| `a` | Approve |
| `e` | Edit an editable field (subject, body, text…) |
| `ctrl+s` | Approve, including your edits — the edited version is what gets sent |
| `t` | Approve **and** trust this action for the rest of the session |
| `d` / `escape` | Deny (never retried) |

## Signing in

The auth screen takes an API key, or press `ctrl+o` (or enter on an empty
field) to **sign in with ChatGPT**. That runs Codex's OAuth flow in your
browser, uses your ChatGPT plan via the Codex backend rather than
`api.openai.com`, and disables Agents-SDK tracing for the session. An existing
`codex login` is picked up automatically. An API key wins if you have both.

## Slash commands

| Command | Does |
|---|---|
| `/help`, `/dashboard`, `/approvals`, `/plan`, `/health` | Open a screen |
| `/campaigns` | Campaign progress (dashboard) |
| `/tick` | Run campaign steps that are due now |
| `/clear` | Clear the chat |
| `/suppress <email\\|handle> [reason]` | Add to the do-not-contact list |
| `/unsuppress <email\\|handle>` | Remove from the do-not-contact list |
| `/session <name>` | Switch conversation session (separate memory) |
| `/quit` | Quit |

## Safety model

Write tools (send, post, upload) are never in any agent's tool list — they
are reachable only through Otto's own gated tools, and the gate blocks until
you decide. Denials are never retried. Every decision, including your edits,
is written to an audit table. The do-not-contact list is checked before
drafting *and* before sending, and no agent can bypass it.
"""


class HelpScreen(Screen[None]):
    BINDINGS = [
        ("escape", "close", "Close"),
        ("f1", "close", "Close"),
        ("question_mark", "close", "Close"),
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with VerticalScroll(id="help-body"):
            yield Markdown(HELP)
        yield Footer()

    def action_close(self) -> None:
        self.app.pop_screen()
