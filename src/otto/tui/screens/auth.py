"""First-run authentication modal: an API key, or sign in with ChatGPT."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label

from otto.auth.base import Credentials
from otto.core.errors import AuthenticationError

if TYPE_CHECKING:
    from otto.runtime import Runtime

_EXPLANATION = (
    "Otto needs OpenAI credentials. Paste an API key below (or set\n"
    "OPENAI_API_KEY / OTTO_OPENAI__API_KEY), or sign in with your ChatGPT\n"
    "account — that routes through the Codex backend and disables tracing.\n"
    "\n"
    "Leave the field empty and press enter (or ctrl+o) to sign in with ChatGPT."
)


class AuthScreen(ModalScreen[bool]):
    """Dismisses with True once the runtime holds working credentials."""

    # A modifier chord, not a bare letter: the API-key Input holds focus and
    # would swallow any printable key.
    BINDINGS = [("ctrl+o", "codex_login", "Sign in with ChatGPT")]

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime

    def compose(self) -> ComposeResult:
        with Vertical(id="auth-dialog", classes="modal-dialog"):
            yield Label("Connect to OpenAI", classes="modal-title")
            yield Label(_EXPLANATION, classes="modal-field")
            yield Input(placeholder="sk-…", password=True, id="auth-key")
            yield Label("", id="auth-error", classes="error-label")
            with Horizontal(classes="modal-buttons"):
                yield Button("Validate & Save", variant="success", id="auth-save")
                yield Button(
                    "Sign in with ChatGPT (ctrl+o)", variant="primary", id="auth-codex"
                )
                yield Button("Quit", variant="error", id="auth-quit")

    def on_mount(self) -> None:
        self.query_one("#auth-key", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "auth-quit":
            self.app.exit()
        elif event.button.id == "auth-codex":
            self.action_codex_login()
        else:
            self._login(self.query_one("#auth-key", Input).value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Enter on an empty field means "I don't have a key" — start the
        # browser sign-in rather than scolding the user.
        if not event.value.strip():
            self.action_codex_login()
            return
        self._login(event.value)

    def action_codex_login(self) -> None:
        self._codex_login()

    # -- API key ---------------------------------------------------------------

    @work(exclusive=True)
    async def _login(self, key: str) -> None:
        status = self.query_one("#auth-error", Label)
        key = key.strip()
        if not key:
            status.update("Enter an API key, or press ctrl+o to sign in with ChatGPT.")
            return
        status.update("Validating key with OpenAI…")
        try:
            credentials = await self.runtime.auth.login_with_api_key(key)
        except AuthenticationError as exc:
            status.update(str(exc))
            return
        self._finish(credentials)

    # -- ChatGPT (Codex OAuth) -------------------------------------------------

    @work(exclusive=True)
    async def _codex_login(self) -> None:
        status = self.query_one("#auth-error", Label)
        try:
            flow = await self.runtime.auth.start_codex_login()
        except AuthenticationError as exc:
            status.update(str(exc))
            return

        opened = flow.open_browser()
        status.update(
            ("Browser opened — finish signing in there.\n" if opened else "Open this URL:\n")
            + flow.authorize_url
            + "\nWaiting for the redirect…"
        )
        try:
            credentials = await flow.complete()
        except AuthenticationError as exc:
            status.update(f"{exc}\nPress ctrl+o to try again, or paste an API key.")
            return
        self._finish(credentials)

    # -- shared ----------------------------------------------------------------

    def _finish(self, credentials: Credentials) -> None:
        # Runtime contract: activate + assign directly (no runtime.py changes).
        self.runtime.auth.activate(credentials)
        self.runtime.credentials = credentials
        self.dismiss(True)
