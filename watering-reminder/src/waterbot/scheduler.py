"""Database-driven reminder loop. State lives in the database, never in process memory.

The loop does not poll: after each pass it sleeps until the next relevant moment (the earliest
pending next_send_at or the 08:00 local at which a plant becomes due), capped at
MAX_SLEEP_SECONDS. The bot wakes it early through a Waker when a plant is added, a watering is
registered or a zone changes.
"""

import asyncio
import logging
from datetime import datetime

from waterbot.domain.clock import Clock
from waterbot.domain.schedule import (
    REMINDER_TIME,
    in_send_window,
    is_due,
    local_slot_to_utc,
    next_allowed_send,
    next_due_on,
    next_send_slot,
)
from waterbot.notifier import Notifier
from waterbot.storage.interface import Repository

log = logging.getLogger(__name__)

RETRY_SECONDS = 60  # pause after a failed pass
MAX_SLEEP_SECONDS = 3600  # safety cap: one pass per hour at most when nothing is pending
MIN_SLEEP_SECONDS = 1.0
WAKE_SLACK_SECONDS = 0.5  # sleep slightly past the target so the clock has surely reached it
LEASE_SECONDS = 120


class Waker:
    """Lets the bot wake the scheduler early (plant added, watering registered, zone changed)."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self.reason: str | None = None

    def notify(self, reason: str = "unknown") -> None:
        self.reason = reason
        self._event.set()

    def clear(self) -> None:
        self._event.clear()
        self.reason = None

    async def wait(self, timeout: float) -> bool:
        """Wait up to timeout seconds; True if notify() interrupted it, False on timeout."""
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except TimeoutError:
            return False
        return True


def _earliest(*times: datetime | None) -> datetime | None:
    found = [t for t in times if t is not None]
    return min(found) if found else None


async def _create_new_reminders(repo: Repository, now: datetime) -> datetime | None:
    """Create reminders for due plants; return when the next not-yet-due plant becomes due."""
    upcoming: datetime | None = None
    for plant, user in await repo.plants_without_reminder():
        zone = user.timezone
        if not zone:
            continue
        if is_due(plant, zone, now):
            due_on = next_due_on(plant, zone)
            await repo.create_reminder(plant.id, due_on, next_allowed_send(zone, now))
        else:
            upcoming = _earliest(
                upcoming, local_slot_to_utc(next_due_on(plant, zone), REMINDER_TIME, zone)
            )
    return upcoming


async def _send_due_reminders(repo: Repository, notifier: Notifier, now: datetime) -> None:
    for item in await repo.claim_due_reminders(now, LEASE_SECONDS):
        plant, zone = item.plant, item.user.timezone
        if not zone:
            continue
        if not in_send_window(zone, now):
            await repo.set_next_send_at(plant.id, next_allowed_send(zone, now))
            continue
        try:
            message_id = await notifier.send_reminder(
                plant.chat_id,
                plant.name,
                plant.plant_type,
                plant.id,
                repeat=item.reminder.send_count > 0,
            )
        except Exception:
            # The lease on next_send_at expires and a later pass retries.
            log.exception("failed to send reminder plant_id=%s chat_id=%s", plant.id, plant.chat_id)
            continue
        log.info("reminder sent plant_id=%s repeat=%s", plant.id, item.reminder.send_count > 0)
        await repo.record_sent(plant.id, now, next_send_slot(zone, now), message_id)


async def tick(repo: Repository, notifier: Notifier, clock: Clock) -> datetime | None:
    """One pass. Returns when there is next something to do (None: nothing pending)."""
    now = clock.now()
    upcoming = await _create_new_reminders(repo, now)
    await _send_due_reminders(repo, notifier, now)
    return _earliest(upcoming, await repo.earliest_next_send_at())


def sleep_seconds(wake_at: datetime | None, now: datetime) -> float:
    if wake_at is None:
        return MAX_SLEEP_SECONDS
    seconds = (wake_at - now).total_seconds() + WAKE_SLACK_SECONDS
    return min(max(seconds, MIN_SLEEP_SECONDS), MAX_SLEEP_SECONDS)


async def run_forever(
    repo: Repository, notifier: Notifier, clock: Clock, waker: Waker | None = None
) -> None:
    waker = waker or Waker()
    while True:
        waker.clear()  # a notify() during the pass makes the next wait return immediately
        try:
            wake_at = await tick(repo, notifier, clock)
            delay = sleep_seconds(wake_at, clock.now())
            wake_label = wake_at.isoformat() if wake_at else "none"
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scheduler tick failed")
            delay = RETRY_SECONDS
            wake_label = "none"
        log.info("scheduler sleeping seconds=%s wake_at=%s", delay, wake_label)
        if await waker.wait(delay):
            log.info("scheduler woken early reason=%s", waker.reason)
