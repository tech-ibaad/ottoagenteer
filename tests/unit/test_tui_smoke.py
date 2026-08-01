"""TUI smoke tests driven by Textual's pilot, against a lightweight FakeRuntime."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from textual.widgets import Button, Label

from otto.auth.base import AuthMethod, Credentials
from otto.config.settings import Settings
from otto.core.approval import ApprovalDecision, ApprovalGate
from otto.core.errors import ApprovalDeniedError
from otto.core.events import EventBus
from otto.memory.db import Database
from otto.memory.store import MemoryStores
from otto.runtime import HealthReport
from otto.tui.app import OttoApp
from otto.tui.screens.approval import ApprovalModal
from otto.tui.screens.approvals import ApprovalsScreen
from otto.tui.screens.chat import ChatScreen
from otto.tui.screens.dashboard import DashboardScreen
from otto.tui.screens.health import HealthScreen
from otto.tui.screens.help import HelpScreen
from otto.tui.screens.plan import PlanScreen
from otto.tui.widgets.chat_log import AgentMessage


class FakeAuth:
    def __init__(self) -> None:
        self.logged_in_with: str | None = None

    async def login_with_api_key(self, api_key: str) -> Credentials:
        self.logged_in_with = api_key
        return Credentials(provider="openai", method=AuthMethod.API_KEY, api_key=api_key)

    def activate(self, credentials: Credentials) -> None:
        pass


class FakeRuntime:
    """Just enough Runtime surface for the TUI: bus, approval, stores, auth."""

    def __init__(self, db: Database, tmp_path: Any) -> None:
        self.settings = Settings(data_dir=tmp_path, _env_file=None)
        self.bus = EventBus()
        self.approval = ApprovalGate(self.bus)
        self.stores = MemoryStores(db)
        self.is_authenticated = True
        self.credentials: object = object()
        self.auth = FakeAuth()
        self.agents: dict[str, object] = {"manager": object()}
        self.goals: list[str] = []

    async def run_goal(self, goal: str, **_: Any) -> str:
        self.goals.append(goal)
        return f"Echo: {goal}"

    async def health(self) -> list[HealthReport]:
        return [HealthReport(name="database", kind="storage", ok=True, detail="fake")]

    async def aclose(self) -> None:
        pass


@pytest.fixture
async def fake_runtime(tmp_path) -> AsyncIterator[FakeRuntime]:
    db = Database(tmp_path / "otto.db")
    await db.connect()
    try:
        yield FakeRuntime(db, tmp_path)
    finally:
        await db.close()


def _messages(app: OttoApp) -> list[str]:
    """Chat bubbles currently rendered. Query the screen, not the app: App.query
    does not descend into pushed screens."""
    return [str(widget.content) for widget in app.chat_screen.query(AgentMessage)]


async def _wait_for(pilot, predicate, *, ticks: int = 100) -> bool:
    for _ in range(ticks):
        await pilot.pause(0.02)
        if predicate():
            return True
    return False


async def test_app_boots_to_chat_screen(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ChatScreen)


async def test_submit_runs_goal_and_renders_reply(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(*"hi otto")
        await pilot.press("enter")
        # The bus-consumer worker never finishes, so poll rather than
        # wait_for_complete().
        assert await _wait_for(
            pilot, lambda: any("Echo: hi otto" in m for m in _messages(app))
        ), _messages(app)
        assert fake_runtime.goals == ["hi otto"]


async def test_approval_modal_resolves_gate(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        pending = asyncio.create_task(
            fake_runtime.approval.require(
                action="email.send",
                summary="Send outreach email to jane@example.com",
                detail={"recipient_email": "jane@example.com", "subject": "Hello"},
                requested_by="outreach_manager",
            )
        )
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))

        await pilot.press("a")
        record = await asyncio.wait_for(pending, timeout=5)
        assert record.decision is ApprovalDecision.APPROVED
        assert fake_runtime.approval.pending_ids == []


async def test_approval_edit_reaches_the_payload(fake_runtime: FakeRuntime) -> None:
    """What the reviewer edits is what the tool is told to send."""
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        pending = asyncio.create_task(
            fake_runtime.approval.require(
                action="twitter.post",
                summary="Post tweet",
                detail={"text": "original"},
                payload={"text": "original"},
                editable_fields=("text",),
                requested_by="twitter_outreach",
            )
        )
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))

        await pilot.press("e")  # focus the editable field
        for _ in range(len("original")):  # clear it
            await pilot.press("backspace")
        await pilot.press(*"edited")
        await pilot.press("ctrl+s")

        record = await asyncio.wait_for(pending, timeout=5)
        assert record.decision is ApprovalDecision.APPROVED
        assert record.was_edited
        assert record.approved_payload == {"text": "edited"}


async def test_approval_trust_skips_the_next_modal(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        first = asyncio.create_task(
            fake_runtime.approval.require(
                action="elevenlabs.synthesize",
                summary="Synthesize a voiceover",
                detail={"characters": 100},
                requested_by="asset_generator",
            )
        )
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))
        await pilot.press("t")  # approve + trust
        assert (await asyncio.wait_for(first, timeout=5)).decision is ApprovalDecision.APPROVED

        # The second request of the same kind resolves without a modal.
        second = await asyncio.wait_for(
            fake_runtime.approval.require(
                action="elevenlabs.synthesize",
                summary="Synthesize another voiceover",
                detail={"characters": 50},
                requested_by="asset_generator",
            ),
            timeout=5,
        )
        assert second.decision is ApprovalDecision.APPROVED
        assert "trusted" in second.reason


async def test_two_approvals_are_shown_one_at_a_time(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        first = asyncio.create_task(
            fake_runtime.approval.require(
                action="email.send", summary="first", detail={}, requested_by="email_outreach"
            )
        )
        await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))
        second = asyncio.create_task(
            fake_runtime.approval.require(
                action="email.send", summary="second", detail={}, requested_by="email_outreach"
            )
        )
        await pilot.pause(0.05)
        # Still exactly one modal on screen.
        assert len([s for s in app.screen_stack if isinstance(s, ApprovalModal)]) == 1

        await pilot.press("a")
        assert (await asyncio.wait_for(first, timeout=5)).decision is ApprovalDecision.APPROVED
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))
        await pilot.press("d")
        with pytest.raises(ApprovalDeniedError):
            await asyncio.wait_for(second, timeout=5)


@pytest.mark.parametrize(
    ("key", "screen_type"),
    [
        ("f1", HelpScreen),
        ("f2", DashboardScreen),
        ("f3", ApprovalsScreen),
        ("f4", PlanScreen),
        ("f5", HealthScreen),
    ],
)
async def test_function_keys_open_and_close_screens(
    fake_runtime: FakeRuntime, key: str, screen_type: type
) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(key)
        assert await _wait_for(pilot, lambda: isinstance(app.screen, screen_type))
        await pilot.press("escape")
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ChatScreen))


async def test_slash_command_opens_dashboard(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(*"/dashboard")
        await pilot.press("enter")
        assert await _wait_for(pilot, lambda: isinstance(app.screen, DashboardScreen))
        assert fake_runtime.goals == []  # a command is not a goal


async def test_slash_suppress_writes_the_list(fake_runtime: FakeRuntime) -> None:
    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press(*"/suppress Jane@Example.com asked to stop")
        await pilot.press("enter")

        async def _stored() -> bool:
            hit = await fake_runtime.stores.suppressions.find("jane@example.com", "email")
            return hit is not None

        for _ in range(100):
            await pilot.pause(0.02)
            if await _stored():
                break
        hit = await fake_runtime.stores.suppressions.find("jane@example.com", "email")
        assert hit is not None
        assert hit.reason == "asked to stop"


async def test_status_bar_tracks_agent_and_plan(fake_runtime: FakeRuntime) -> None:
    from otto.core.events import EventKind

    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        bus = fake_runtime.bus
        bus.emit(EventKind.AGENT_STARTED, "manager", input="go")
        bus.emit(
            EventKind.PLAN_CREATED,
            "task_ledger",
            plan_id="p1",
            goal="go",
            tasks=[{"id": "t1"}, {"id": "t2"}],
        )
        bus.emit(EventKind.TASK_UPDATED, "task_ledger", task_id="t1", state="done")
        status = app.chat_screen.status
        assert await _wait_for(pilot, lambda: status.tasks_done == 1)
        assert status.agent == "manager"
        assert status.tasks_total == 2
        assert "plan 1/2" in status.line()


async def test_status_bar_does_not_collide_with_the_footer(fake_runtime: FakeRuntime) -> None:
    """Regression: three bottom-docked widgets shared one row and the footer
    painted over the status bar, making it invisible."""
    from textual.widgets import Footer, Input

    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        status = app.chat_screen.status
        footer = app.chat_screen.query_one(Footer)
        chat_input = app.chat_screen.query_one("#chat-input", Input)

        assert status.region.height == 1
        assert not status.region.overlaps(footer.region)
        assert not status.region.overlaps(chat_input.region)
        assert status.region.y < chat_input.region.y  # sits above the prompt


async def test_approval_dialog_keeps_its_buttons_on_screen(fake_runtime: FakeRuntime) -> None:
    """A long payload must scroll inside the detail pane, not push the
    decision buttons out of the dialog."""
    from textual.widgets import Button

    app = OttoApp(fake_runtime)  # type: ignore[arg-type]
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        args = {"recipient_email": "a@b.co", "subject": "s", "body": "line\n" * 200}
        pending = asyncio.create_task(
            fake_runtime.approval.require(
                action="email.send",
                summary="Send a very long email",
                detail=args,
                payload=args,
                editable_fields=("subject", "body"),
                requested_by="email_outreach",
            )
        )
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ApprovalModal))

        dialog = app.screen.query_one("#approval-dialog")
        for button_id in ("approve", "deny", "trust"):
            button = app.screen.query_one(f"#{button_id}", Button)
            assert dialog.region.contains_region(button.region), button_id

        await pilot.press("d")
        with pytest.raises(ApprovalDeniedError):
            await asyncio.wait_for(pending, timeout=5)


# -- auth screen --------------------------------------------------------------


class UnauthenticatedRuntime(FakeRuntime):
    """Boots with no credentials so the auth modal appears."""

    def __init__(self, db: Database, tmp_path: Any) -> None:
        super().__init__(db, tmp_path)
        self.is_authenticated = False
        self.credentials = None
        self.auth = FakeCodexAuth()


class FakeCodexAuth(FakeAuth):
    """Records which sign-in path the screen used."""

    def __init__(self) -> None:
        super().__init__()
        self.codex_started = False
        self.activated: list[Credentials] = []
        self.flow = FakeCodexFlow()

    async def start_codex_login(self) -> FakeCodexFlow:
        self.codex_started = True
        return self.flow

    def activate(self, credentials: Credentials) -> None:
        self.activated.append(credentials)


class FakeCodexFlow:
    authorize_url = "https://auth.openai.com/oauth/authorize?client_id=x"

    def __init__(self) -> None:
        self.opened = False
        self._done: asyncio.Future[Credentials] = asyncio.get_event_loop().create_future()

    def open_browser(self) -> bool:
        self.opened = True
        return False

    async def complete(self) -> Credentials:
        return await self._done

    def finish(self) -> None:
        from otto.auth.base import AuthMethod

        self._done.set_result(
            Credentials(
                provider="openai_codex",
                method=AuthMethod.OAUTH,
                access_token="at",
                extra={"email": "person@example.com"},
            )
        )


@pytest.fixture
async def unauthenticated(tmp_path) -> AsyncIterator[UnauthenticatedRuntime]:
    db = Database(tmp_path / "otto.db")
    await db.connect()
    try:
        yield UnauthenticatedRuntime(db, tmp_path)
    finally:
        await db.close()


async def test_auth_screen_offers_both_sign_in_paths(
    unauthenticated: UnauthenticatedRuntime,
) -> None:
    from otto.tui.screens.auth import AuthScreen

    app = OttoApp(unauthenticated)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, AuthScreen)
        labels = {str(b.label) for b in app.screen.query(Button)}
        assert any("ChatGPT" in label for label in labels)
        assert any("Validate" in label for label in labels)


async def test_auth_screen_codex_flow_shows_the_url_then_signs_in(
    unauthenticated: UnauthenticatedRuntime,
) -> None:
    from otto.tui.screens.auth import AuthScreen

    app = OttoApp(unauthenticated)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, AuthScreen)

        await pilot.press("ctrl+o")
        status = screen.query_one("#auth-error", Label)
        assert await _wait_for(pilot, lambda: "auth.openai.com" in str(status.content))
        assert unauthenticated.auth.codex_started
        assert unauthenticated.auth.flow.opened

        unauthenticated.auth.flow.finish()
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ChatScreen))
        assert unauthenticated.credentials is not None
        assert unauthenticated.auth.activated[0].access_token == "at"


async def test_enter_on_an_empty_key_field_starts_the_chatgpt_flow(
    unauthenticated: UnauthenticatedRuntime,
) -> None:
    """The no-API-key path must be reachable without knowing the chord."""
    from otto.tui.screens.auth import AuthScreen

    app = OttoApp(unauthenticated)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, AuthScreen)
        await pilot.press("enter")
        assert await _wait_for(pilot, lambda: unauthenticated.auth.codex_started)


async def test_auth_screen_api_key_path_still_works(
    unauthenticated: UnauthenticatedRuntime,
) -> None:
    from otto.tui.screens.auth import AuthScreen

    app = OttoApp(unauthenticated)  # type: ignore[arg-type]
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, AuthScreen)
        await pilot.press(*("sk-proj-" + "x" * 20))
        await pilot.press("enter")
        assert await _wait_for(pilot, lambda: isinstance(app.screen, ChatScreen))
        assert unauthenticated.auth.logged_in_with == "sk-proj-" + "x" * 20
        assert not unauthenticated.auth.codex_started
