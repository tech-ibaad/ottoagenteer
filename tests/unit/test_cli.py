"""CLI smoke tests. `version` and `auth status` are hermetic by design:
they never construct the full Runtime (see docstring in otto.cli)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from otto.cli import app

runner = CliRunner()

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def plain(output: str) -> str:
    """Strip styling. Rich colours human-readable output when the shell asks
    for it (FORCE_COLOR), which is correct behaviour but breaks assertions."""
    return _ANSI.sub("", output)


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OTTO_OPENAI__API_KEY", raising=False)
    monkeypatch.setenv("OTTO_DATA_DIR", str(tmp_path))
    # Never read the developer's real ~/.codex/auth.json from a test.
    monkeypatch.setenv(
        "OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(tmp_path / "no-codex-session.json")
    )
    monkeypatch.chdir(tmp_path)  # avoid picking up a repo-level .env
    return tmp_path


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "otto" in plain(result.output)


def test_auth_status_without_key(isolated_env: Path) -> None:
    result = runner.invoke(app, ["auth", "status"])
    assert result.exit_code == 0
    assert "Not authenticated" in plain(result.output)


def test_auth_status_with_env_key(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-abcdefghijklmnop")
    result = runner.invoke(app, ["auth", "status"])
    assert result.exit_code == 0
    assert "environment" in plain(result.output)
    assert "sk-tes" in plain(result.output)
    assert "sk-test-abcdefghijklmnop" not in plain(result.output)  # redacted


# -- inspection commands ------------------------------------------------------


def test_leads_empty(isolated_env: Path) -> None:
    result = runner.invoke(app, ["leads"])
    assert result.exit_code == 0
    assert "nothing yet" in plain(result.output)


def test_leads_json_after_a_write(isolated_env: Path) -> None:
    async def _seed() -> None:
        from otto.core.types import Lead
        from otto.memory.db import Database
        from otto.memory.store import MemoryStores

        db = Database(isolated_env / "otto.db")
        await db.connect()
        try:
            await MemoryStores(db).leads.upsert(
                Lead(full_name="Ada Lovelace", source="test", email="ada@example.com")
            )
        finally:
            await db.close()

    asyncio.run(_seed())
    result = runner.invoke(app, ["leads", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload[0]["name"] == "Ada Lovelace"
    assert payload[0]["email"] == "ada@example.com"


def test_suppress_list_and_unsuppress(isolated_env: Path) -> None:
    added = runner.invoke(app, ["suppress", "Jane@Example.com", "--reason", "bounced"])
    assert added.exit_code == 0

    listed = runner.invoke(app, ["suppressions", "--json"])
    assert listed.exit_code == 0
    entries = json.loads(listed.output)
    assert entries[0]["target"] == "jane@example.com"  # normalised
    assert entries[0]["reason"] == "bounced"

    removed = runner.invoke(app, ["unsuppress", "jane@example.com"])
    assert removed.exit_code == 0
    assert "Removed" in plain(removed.output)

    again = runner.invoke(app, ["unsuppress", "jane@example.com"])
    assert "was not suppressed" in plain(again.output)


def test_channel_scoped_suppression(isolated_env: Path) -> None:
    runner.invoke(app, ["suppress", "x@y.co", "--channel", "email", "--reason", "r"])
    entries = json.loads(runner.invoke(app, ["suppressions", "--json"]).output)
    assert entries[0]["channel"] == "email"


def test_plan_and_runs_are_empty_by_default(isolated_env: Path) -> None:
    for command in ("plan", "runs", "approvals", "messages", "videos"):
        result = runner.invoke(app, [command])
        assert result.exit_code == 0, command
        assert "nothing yet" in plain(result.output), command


def test_run_rejects_conflicting_approval_flags(isolated_env: Path) -> None:
    result = runner.invoke(app, ["run", "do a thing", "--approve-all", "--dry-run"])
    assert result.exit_code == 2
    assert "mutually exclusive" in plain(result.output)


def test_plan_reads_the_current_plan(isolated_env: Path) -> None:
    """`otto plan` reads the ledger's KV keys without building a Runtime."""

    async def _seed() -> None:
        from otto.core.events import EventBus
        from otto.memory.db import Database
        from otto.memory.store import MemoryStores
        from otto.workflows.engine import TaskLedger

        db = Database(isolated_env / "otto.db")
        await db.connect()
        try:
            ledger = TaskLedger(MemoryStores(db), EventBus())
            await ledger.create_plan(
                "launch the campaign",
                [("find leads", "lead_finder"), ("draft emails", "outreach_manager")],
            )
        finally:
            await db.close()

    asyncio.run(_seed())
    rows = json.loads(runner.invoke(app, ["plan", "--json"]).output)
    assert [r["description"] for r in rows] == ["find leads", "draft emails"]
    assert rows[0]["assignee"] == "lead_finder"
    assert rows[0]["state"] == "pending"

    table = runner.invoke(app, ["plan"])
    assert table.exit_code == 0
    assert "launch the campaign" not in plain(table.output)  # rows only, no goal column
    assert "find leads" in plain(table.output)


# -- auth --------------------------------------------------------------------


def _codex_session_file(path: Path) -> Path:
    """A `codex login`-shaped session file."""
    import base64

    def seg(payload: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    id_token = ".".join(
        [
            seg({"alg": "none"}),
            seg(
                {
                    "email": "person@example.com",
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": "acct-1",
                        "chatgpt_plan_type": "pro",
                    },
                }
            ),
            "sig",
        ]
    )
    path.write_text(
        json.dumps(
            {"tokens": {"access_token": "cli-at", "refresh_token": "cli-rt", "id_token": id_token}}
        ),
        encoding="utf-8",
    )
    return path


def test_auth_status_json_when_empty(isolated_env: Path) -> None:
    described = json.loads(runner.invoke(app, ["auth", "status", "--json"]).output)
    assert described["api_key"] is None
    assert described["codex_session"] is None
    assert described["method"] == "auto"


def test_auth_status_shows_an_adopted_codex_session(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _codex_session_file(isolated_env / "codex-auth.json")
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(session))

    result = runner.invoke(app, ["auth", "status"])
    assert result.exit_code == 0
    assert "ChatGPT sign-in" in plain(result.output)
    assert "person@example.com" in plain(result.output)
    assert "pro plan" in plain(result.output)
    assert "codex_cli" in plain(result.output)
    assert "cli-at" not in plain(result.output)  # the token itself is never printed


def test_auth_status_notes_the_precedence_when_both_exist(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-abcdefghijklmnop")
    session = _codex_session_file(isolated_env / "codex-auth.json")
    monkeypatch.setenv("OTTO_AUTH__CODEX_CLI_AUTH_PATH", str(session))

    output = plain(runner.invoke(app, ["auth", "status"]).output)
    assert "API key" in output
    assert "ChatGPT sign-in" in output
    assert "the API key is used" in output


def test_auth_login_codex_runs_the_flow(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--codex` prints the URL and saves whatever the flow returns."""
    from otto.auth.base import AuthMethod, Credentials

    class FakeFlow:
        authorize_url = "https://auth.openai.com/oauth/authorize?client_id=x&code_challenge=y"

        def __init__(self) -> None:
            self.opened = False

        def open_browser(self) -> bool:
            self.opened = True
            return False  # exercise the "show the URL" branch

        async def complete(self) -> Credentials:
            return Credentials(
                provider="openai_codex",
                method=AuthMethod.OAUTH,
                access_token="at",
                extra={"email": "person@example.com", "plan": "plus"},
            )

    flow = FakeFlow()

    async def fake_start(self) -> FakeFlow:  # noqa: ANN001
        return flow

    monkeypatch.setattr("otto.auth.openai_login.OpenAIAuth.start_codex_login", fake_start)

    result = runner.invoke(app, ["auth", "login", "--codex"])

    assert result.exit_code == 0, result.output
    assert flow.opened
    assert "auth.openai.com/oauth/authorize" in plain(result.output)
    assert "Signed in" in plain(result.output)
    assert "person@example.com" in plain(result.output)
    assert "plus plan" in plain(result.output)
    assert "tracing is disabled" in plain(result.output)  # the caveat is stated


def test_auth_login_codex_reports_failure(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from otto.core.errors import AuthenticationError

    async def fake_start(self) -> None:  # noqa: ANN001
        raise AuthenticationError("Cannot listen on localhost:1455")

    monkeypatch.setattr("otto.auth.openai_login.OpenAIAuth.start_codex_login", fake_start)
    result = runner.invoke(app, ["auth", "login", "--codex"])
    assert result.exit_code == 1
    assert "Cannot listen on localhost:1455" in plain(result.output)


def test_auth_logout_scopes(isolated_env: Path) -> None:
    from otto.auth.base import AuthMethod, Credentials
    from otto.auth.store import CredentialStore

    store = CredentialStore(isolated_env / "credentials.json")
    store.save(Credentials(provider="openai", method=AuthMethod.API_KEY, api_key="sk-" + "x" * 40))
    store.save(
        Credentials(provider="openai_codex", method=AuthMethod.OAUTH, access_token="at")
    )

    assert runner.invoke(app, ["auth", "logout", "--codex"]).exit_code == 0
    assert store.load("openai_codex") is None
    assert store.load("openai") is not None

    assert runner.invoke(app, ["auth", "logout"]).exit_code == 0
    assert store.load("openai") is None

    conflicting = runner.invoke(app, ["auth", "logout", "--codex", "--api-key"])
    assert conflicting.exit_code == 2
