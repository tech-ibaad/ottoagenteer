"""Budget ceilings, send pacing, compliance, and the instance lock.

These enforce money, deliverability, and legal obligations, so they are
tested at the unit level even though the surrounding integration work is not.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from otto.config.settings import SendingSettings, Settings
from otto.core.budget import BudgetGuard
from otto.core.errors import BudgetExceededError, ConfigurationError, SendLimitError
from otto.core.instance import InstanceLock
from otto.core.sending import SendGate, email_domain
from otto.core.types import Channel, RunRecord, RunStatus, utcnow
from otto.memory.store import MemoryStores

# -- budget -------------------------------------------------------------------


def _settings(tmp_path: Path, **env: str) -> Settings:
    for key, value in env.items():
        os.environ[key] = value
    try:
        return Settings(data_dir=tmp_path, _env_file=None)  # type: ignore[call-arg]
    finally:
        for key in env:
            os.environ.pop(key, None)


def test_budget_unset_never_stops_a_run(clean_env, tmp_path):
    guard = BudgetGuard(Settings(data_dir=tmp_path))
    guard.record(input_tokens=10_000_000, output_tokens=10_000_000)
    guard.check()  # must not raise


def test_token_ceiling_aborts(clean_env, tmp_path, monkeypatch):
    monkeypatch.setenv("OTTO_BUDGET__MAX_TOKENS_PER_RUN", "1000")
    guard = BudgetGuard(Settings(data_dir=tmp_path))
    guard.record(input_tokens=600, output_tokens=300)
    guard.check()
    guard.record(input_tokens=900, output_tokens=200)
    with pytest.raises(BudgetExceededError, match="over the 1,000 limit"):
        guard.check()


def test_cost_ceiling_aborts_when_priced(clean_env, tmp_path, monkeypatch):
    monkeypatch.setenv("OTTO_BUDGET__MAX_COST_PER_RUN_USD", "0.01")
    monkeypatch.setenv("OTTO_OPENAI__PRICE_INPUT_PER_MTOK", "10")
    monkeypatch.setenv("OTTO_OPENAI__PRICE_OUTPUT_PER_MTOK", "10")
    guard = BudgetGuard(Settings(data_dir=tmp_path))
    guard.record(input_tokens=2_000_000, output_tokens=0)  # $20
    with pytest.raises(BudgetExceededError, match=r"\$0.01 limit"):
        guard.check()


def test_cost_ceiling_without_prices_warns_rather_than_guessing(
    clean_env, tmp_path, monkeypatch
):
    """An unpriced run must not be treated as free *or* as over budget."""
    monkeypatch.setenv("OTTO_BUDGET__MAX_COST_PER_RUN_USD", "0.01")
    guard = BudgetGuard(Settings(data_dir=tmp_path))
    guard.record(input_tokens=50_000_000, output_tokens=50_000_000)
    guard.check()  # no prices → cannot enforce, does not pretend to
    assert guard.cost_usd is None


async def test_daily_ceiling_refuses_to_start(clean_env, tmp_path, monkeypatch):
    monkeypatch.setenv("OTTO_BUDGET__MAX_COST_PER_DAY_USD", "5")
    guard = BudgetGuard(Settings(data_dir=tmp_path))
    await guard.check_daily(4.99)
    with pytest.raises(BudgetExceededError, match="daily limit"):
        await guard.check_daily(5.0)


async def test_daily_spend_reads_only_today(stores: MemoryStores):
    old = RunRecord(goal="yesterday", status=RunStatus.COMPLETED, cost_usd=9.0)
    old.started_at = utcnow() - timedelta(days=2)
    await stores.runs.upsert(old)
    await stores.runs.upsert(RunRecord(goal="today", status=RunStatus.COMPLETED, cost_usd=1.5))

    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    assert await stores.runs.cost_since(midnight) == pytest.approx(1.5)


# -- send pacing --------------------------------------------------------------


def _gate(stores: MemoryStores, **overrides: object) -> SendGate:
    defaults: dict[str, object] = {
        "max_per_hour": {"email": 100},
        "max_per_day": {"email": 100},
        "min_seconds_between_sends": 0.0,
        "max_per_domain_per_day": 0,
    }
    return SendGate(stores, SendingSettings(**{**defaults, **overrides}))  # type: ignore[arg-type]


async def test_hourly_cap(stores: MemoryStores):
    gate = _gate(stores, max_per_hour={"email": 2})
    for i in range(2):
        await gate.check(Channel.EMAIL, f"a{i}@x.co")
        await gate.record(Channel.EMAIL, f"a{i}@x.co")
    with pytest.raises(SendLimitError, match="Hourly email limit"):
        await gate.check(Channel.EMAIL, "a3@x.co")


async def test_daily_cap_counts_past_the_hour(stores: MemoryStores):
    gate = _gate(stores, max_per_hour={"email": 100}, max_per_day={"email": 1})
    await gate.record(Channel.EMAIL, "a@x.co")
    with pytest.raises(SendLimitError, match="Daily email limit"):
        await gate.check(Channel.EMAIL, "b@x.co")


async def test_minimum_spacing(stores: MemoryStores):
    gate = _gate(stores, min_seconds_between_sends=600.0)
    await gate.record(Channel.EMAIL, "a@x.co")
    with pytest.raises(SendLimitError, match="Too soon"):
        await gate.check(Channel.EMAIL, "b@x.co")


async def test_domain_cap_protects_sender_reputation(stores: MemoryStores):
    gate = _gate(stores, max_per_domain_per_day=2)
    for name in ("a", "b"):
        await gate.record(Channel.EMAIL, f"{name}@onecorp.com")
    await gate.check(Channel.EMAIL, "c@elsewhere.com")  # a different domain is fine
    with pytest.raises(SendLimitError, match="onecorp.com"):
        await gate.check(Channel.EMAIL, "c@onecorp.com")


async def test_limits_are_per_channel(stores: MemoryStores):
    gate = SendGate(
        stores,
        SendingSettings(
            max_per_hour={"email": 1, "linkedin": 1}, min_seconds_between_sends=0.0
        ),
    )
    await gate.record(Channel.EMAIL, "a@x.co")
    with pytest.raises(SendLimitError):
        await gate.check(Channel.EMAIL, "b@x.co")
    await gate.check(Channel.LINKEDIN, "lead-1")  # unaffected


async def test_limits_survive_a_restart(stores: MemoryStores):
    """Counts come from the database, so a new process cannot reset them."""
    await _gate(stores, max_per_hour={"email": 1}).record(Channel.EMAIL, "a@x.co")
    fresh_gate = _gate(stores, max_per_hour={"email": 1})  # as if newly constructed
    with pytest.raises(SendLimitError):
        await fresh_gate.check(Channel.EMAIL, "b@x.co")


def test_email_domain():
    assert email_domain("Person@Example.COM ") == "example.com"
    assert email_domain("not-an-email") is None


# -- compliance ---------------------------------------------------------------


def test_unsubscribe_is_appended_to_email(stores: MemoryStores):
    gate = SendGate(stores, SendingSettings(physical_address="1 Test St, London"))
    body = gate.apply_compliance("Hi there.", channel=Channel.EMAIL)
    assert "Hi there." in body
    assert "unsubscribe" in body.lower()
    assert "1 Test St, London" in body


def test_compliance_is_idempotent(stores: MemoryStores):
    gate = SendGate(stores, SendingSettings())
    once = gate.apply_compliance("Hi.", channel=Channel.EMAIL)
    assert gate.apply_compliance(once, channel=Channel.EMAIL) == once


def test_existing_opt_out_is_respected(stores: MemoryStores):
    gate = SendGate(stores, SendingSettings())
    body = "Hi.\n\nReply 'unsubscribe' any time."
    assert gate.apply_compliance(body, channel=Channel.EMAIL) == body


def test_no_footer_on_social_channels(stores: MemoryStores):
    """An unsubscribe line in a 280-character post is nonsense."""
    gate = SendGate(stores, SendingSettings())
    for channel in (Channel.TWITTER, Channel.LINKEDIN):
        assert gate.apply_compliance("A post.", channel=channel) == "A post."


def test_compliance_warnings_flag_a_missing_address(stores: MemoryStores):
    assert any("physical address" in w for w in SendGate(
        stores, SendingSettings()
    ).compliance_warnings())
    assert SendGate(
        stores, SendingSettings(physical_address="1 Test St")
    ).compliance_warnings() == []
    assert any("opt-out" in w for w in SendGate(
        stores, SendingSettings(require_unsubscribe=False)
    ).compliance_warnings())


# -- instance lock ------------------------------------------------------------


def test_lock_refuses_a_live_foreign_owner(tmp_path):
    lock = InstanceLock(tmp_path)
    lock.acquire()
    # Pretend the lock belongs to another live process (this interpreter's
    # parent is alive and is not us).
    (tmp_path / "otto.lock").write_text(str(os.getppid()))
    with pytest.raises(ConfigurationError, match="Another Otto"):
        InstanceLock(tmp_path).acquire()


def test_lock_reclaims_after_a_crash(tmp_path):
    (tmp_path / "otto.lock").write_text("999999")  # PID that cannot be running
    InstanceLock(tmp_path).acquire()
    assert (tmp_path / "otto.lock").read_text() == str(os.getpid())


def test_lock_released_on_exit(tmp_path):
    with InstanceLock(tmp_path) as lock:
        assert lock.path.exists()
    assert not (tmp_path / "otto.lock").exists()


def test_lock_ignores_a_corrupt_file(tmp_path):
    (tmp_path / "otto.lock").write_text("not-a-pid")
    InstanceLock(tmp_path).acquire()  # must not raise
    assert (tmp_path / "otto.lock").read_text() == str(os.getpid())
