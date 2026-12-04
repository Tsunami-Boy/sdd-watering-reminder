"""The scheduler sleeps until the next relevant moment instead of polling every minute."""

import asyncio
from datetime import date, timedelta

import pytest

from tests.fakes import FakeClock, utc
from waterbot import scheduler
from waterbot.bot.flows import BotService
from waterbot.scheduler import MAX_SLEEP_SECONDS, Waker, run_forever, sleep_seconds, tick

SANTIAGO = "America/Santiago"  # UTC-3 in January: 08:00 local = 11:00 UTC
CHAT = 1


async def setup_plant(repo, last=date(2026, 1, 10), s=7):
    await repo.ensure_user(CHAT, utc(2026, 1, 1))
    await repo.set_timezone(CHAT, SANTIAGO)
    return await repo.add_plant(CHAT, "Catalina", "Dólar", s, 14, last, utc(2026, 1, 1))


class SimulatedWaker(Waker):
    """Advances the fake clock by the requested sleep instead of waiting; stops after a limit."""

    def __init__(self, clock: FakeClock, stop_at) -> None:
        super().__init__()
        self.clock, self.stop_at = clock, stop_at
        self.delays: list[float] = []

    async def wait(self, timeout: float) -> None:
        self.delays.append(timeout)
        self.clock.advance(seconds=timeout)
        if self.clock.now() >= self.stop_at:
            raise asyncio.CancelledError


class CountingRepo:
    """Delegates to the fake repo and counts passes (one claim_due_reminders per pass)."""

    def __init__(self, repo) -> None:
        self._repo, self.passes = repo, 0

    def __getattr__(self, name):
        return getattr(self._repo, name)

    async def claim_due_reminders(self, now, lease_seconds):
        self.passes += 1
        return await self._repo.claim_due_reminders(now, lease_seconds)


async def test_idle_scheduler_wakes_at_most_once_per_hour(fake_repo, notifier):
    clock = FakeClock(utc(2026, 1, 17, 0, 0))
    repo = CountingRepo(fake_repo)
    waker = SimulatedWaker(clock, utc(2026, 1, 17, 6, 0))
    with pytest.raises(asyncio.CancelledError):
        await run_forever(repo, notifier, clock, waker)
    assert repo.passes <= 6 * 2  # objective: <= 2 passes per hour (60 before)
    assert repo.passes == 6


async def test_pending_plant_is_sent_on_time_with_few_passes(fake_repo, notifier):
    await setup_plant(fake_repo)  # due 17 Jan -> 11:00 UTC
    clock = FakeClock(utc(2026, 1, 17, 0, 0))
    repo = CountingRepo(fake_repo)
    sent_at = []

    class Recording(SimulatedWaker):
        async def wait(self, timeout):
            before = len(notifier.sent)
            await super().wait(timeout)
            sent_at.append((clock.now(), before))

    waker = Recording(clock, utc(2026, 1, 17, 11, 30))
    with pytest.raises(asyncio.CancelledError):
        await run_forever(repo, notifier, clock, waker)
    assert [s.plant_name for s in notifier.sent] == ["Catalina"]
    reminder = await fake_repo.get_reminder(1)
    assert reminder.last_sent_at is not None
    assert utc(2026, 1, 17, 11, 0) <= reminder.last_sent_at <= utc(2026, 1, 17, 11, 1)
    assert repo.passes <= 14


async def test_next_wake_is_the_due_hour_when_nothing_is_pending(fake_repo, notifier):
    await setup_plant(fake_repo)
    clock = FakeClock(utc(2026, 1, 17, 10, 30))
    wake_at = await tick(fake_repo, notifier, clock)
    assert wake_at == utc(2026, 1, 17, 11, 0)
    assert sleep_seconds(wake_at, clock.now()) == pytest.approx(1800.5)
    assert sleep_seconds(utc(2026, 1, 20), clock.now()) == MAX_SLEEP_SECONDS


async def test_next_wake_after_sending_is_the_next_slot(fake_repo, notifier):
    await setup_plant(fake_repo)
    wake_at = await tick(fake_repo, notifier, FakeClock(utc(2026, 1, 17, 11, 0)))
    assert wake_at == utc(2026, 1, 17, 15, 0)  # 12:00 local


async def test_failed_send_wakes_when_the_lease_expires(fake_repo, notifier):
    await setup_plant(fake_repo)
    notifier.fail_next = 1
    clock = FakeClock(utc(2026, 1, 17, 11, 0))
    wake_at = await tick(fake_repo, notifier, clock)
    assert wake_at == clock.now() + timedelta(seconds=scheduler.LEASE_SECONDS)


def test_no_pending_work_sleeps_the_maximum():
    assert sleep_seconds(None, utc(2026, 1, 1)) == MAX_SLEEP_SECONDS


async def test_adding_a_plant_wakes_the_scheduler(fake_repo):
    await fake_repo.ensure_user(CHAT, utc(2026, 1, 1))
    await fake_repo.set_timezone(CHAT, SANTIAGO)
    waker = Waker()
    clock = FakeClock(utc(2026, 1, 17, 12, 0))
    service = BotService(fake_repo, clock, waker)
    await service.agregar(CHAT)
    for text in ("Rosa", "Rosal", "1", "2"):
        await service.text(CHAT, text)
    await asyncio.wait_for(waker.wait(5), 1)  # returns at once because it was notified
    assert waker._event.is_set()


async def test_manual_watering_wakes_the_scheduler(fake_repo):
    plant = await setup_plant(fake_repo)
    waker = Waker()
    service = BotService(fake_repo, FakeClock(utc(2026, 1, 17, 12, 0)), waker)
    await service.callback(CHAT, f"regok:{plant.id}")
    assert waker._event.is_set()


async def test_scheduler_logs_sleep_wake_and_sent(fake_repo, notifier, caplog):
    await setup_plant(fake_repo)  # due 17 Jan -> 11:00 UTC
    clock = FakeClock(utc(2026, 1, 17, 11, 0))
    waker = Waker()
    with caplog.at_level("INFO", logger="waterbot.scheduler"):
        task = asyncio.create_task(run_forever(fake_repo, notifier, clock, waker))
        await asyncio.sleep(0.05)
        waker.notify("plant_added")
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "reminder sent plant_id=1 repeat=False" in caplog.text
    assert "scheduler sleeping seconds=" in caplog.text
    assert "wake_at=2026-01-17T15:00:00" in caplog.text
    assert "scheduler woken early reason=plant_added" in caplog.text


async def test_waker_interrupts_a_long_sleep():
    waker = Waker()
    asyncio.get_running_loop().call_later(0.01, waker.notify)
    await asyncio.wait_for(waker.wait(60), 1)
