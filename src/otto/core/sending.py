"""Outbound pacing and compliance: the last checks before a message goes out.

Two jobs, both enforced in code rather than in a prompt:

* **Pacing** — per-channel hourly and daily caps, a minimum gap between
  sends, and a per-recipient-domain daily cap. Counted from the persisted
  ``sends`` table, so limits survive restarts and cannot be reset by starting
  a new run.
* **Compliance** — a cold email carries an opt-out line and (where you have
  configured one) a postal address. CAN-SPAM and PECR both require an
  unsubscribe mechanism; Otto appends one instead of trusting the model to.

Order matters: the gate runs *before* the approval prompt, so a reviewer is
never asked to approve something a throttle would refuse anyway.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog

from otto.config.settings import SendingSettings
from otto.core.errors import SendLimitError
from otto.core.types import Channel, SendRecord, new_id
from otto.memory.store import MemoryStores

logger = structlog.get_logger("otto.sending")

_UNSUB_MARKERS = ("unsubscribe", "opt out", "opt-out", "reply with 'stop'", "do not contact")


def email_domain(address: str) -> str | None:
    _, _, domain = address.strip().lower().partition("@")
    return domain or None


class SendGate:
    """Rate limits and compliance for one process, backed by the send ledger."""

    def __init__(self, stores: MemoryStores, settings: SendingSettings) -> None:
        self._stores = stores
        self._settings = settings

    # -- pacing ---------------------------------------------------------------

    async def check(self, channel: Channel, target: str) -> None:
        """Raise if sending now would breach a limit.

        Raises:
            SendLimitError: an hourly, daily, spacing, or domain cap applies.
        """
        now = datetime.now(UTC)
        channel_name = channel.value

        per_hour = self._settings.max_per_hour.get(channel_name)
        if per_hour is not None:
            used = await self._stores.sends.count_since(
                channel_name, since=now - timedelta(hours=1)
            )
            if used >= per_hour:
                raise SendLimitError(
                    f"Hourly {channel_name} limit reached ({used}/{per_hour}). "
                    f"Nothing was sent — wait, or raise OTTO_SENDING__MAX_PER_HOUR.",
                    context={"channel": channel_name, "used": used, "limit": per_hour},
                )

        per_day = self._settings.max_per_day.get(channel_name)
        if per_day is not None:
            used = await self._stores.sends.count_since(channel_name, since=now - timedelta(days=1))
            if used >= per_day:
                raise SendLimitError(
                    f"Daily {channel_name} limit reached ({used}/{per_day}). "
                    f"Nothing was sent — wait, or raise OTTO_SENDING__MAX_PER_DAY.",
                    context={"channel": channel_name, "used": used, "limit": per_day},
                )

        gap = self._settings.min_seconds_between_sends
        if gap > 0:
            last = await self._stores.sends.last_sent_at(channel_name)
            if last is not None:
                waited = (now - last).total_seconds()
                if waited < gap:
                    raise SendLimitError(
                        f"Too soon after the last {channel_name} send "
                        f"({waited:.0f}s of {gap:.0f}s). Nothing was sent; retry shortly.",
                        context={"channel": channel_name, "wait_seconds": gap - waited},
                    )

        domain_cap = self._settings.max_per_domain_per_day
        domain = email_domain(target) if channel is Channel.EMAIL else None
        if domain and domain_cap > 0:
            used = await self._stores.sends.count_domain_since(
                domain, since=now - timedelta(days=1)
            )
            if used >= domain_cap:
                raise SendLimitError(
                    f"Already sent {used} email(s) to {domain} in the last 24h "
                    f"(cap {domain_cap}). Nothing was sent — spreading contacts across "
                    f"a single company protects your sending reputation.",
                    context={"domain": domain, "used": used, "limit": domain_cap},
                )

    async def record(self, channel: Channel, target: str, *, message_id: str | None = None) -> None:
        """Log a completed send so it counts against future limits."""
        await self._stores.sends.add(
            SendRecord(
                id=new_id(),
                channel=channel.value,
                target=target.strip().lower(),
                domain=email_domain(target) if channel is Channel.EMAIL else None,
                message_id=message_id,
            )
        )

    # -- compliance -----------------------------------------------------------

    def apply_compliance(self, body: str, *, channel: Channel) -> str:
        """Append the opt-out (and address) to a cold email, if not already there.

        Only email: LinkedIn and X have platform-level blocking and their own
        rules, and an unsubscribe footer in a 280-character post is nonsense.
        """
        if channel is not Channel.EMAIL or not self._settings.require_unsubscribe:
            return body
        lowered = body.lower()
        additions: list[str] = []
        if not any(marker in lowered for marker in _UNSUB_MARKERS):
            additions.append(self._settings.unsubscribe_text)
        address = self._settings.physical_address
        if address and address.lower() not in lowered:
            additions.append(address)
        if not additions:
            return body
        return body.rstrip() + "\n\n--\n" + "\n".join(additions)

    def compliance_warnings(self) -> list[str]:
        """Configuration gaps a publisher should know about before sending."""
        warnings: list[str] = []
        if not self._settings.require_unsubscribe:
            warnings.append(
                "Unsubscribe lines are disabled (OTTO_SENDING__REQUIRE_UNSUBSCRIBE=false). "
                "CAN-SPAM and PECR both require a working opt-out on commercial email."
            )
        elif not self._settings.physical_address:
            warnings.append(
                "No postal address configured (OTTO_SENDING__PHYSICAL_ADDRESS). "
                "CAN-SPAM requires a valid physical address in commercial email."
            )
        return warnings
