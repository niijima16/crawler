import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from spider.application.schedule import JST
from spider.worker import Scheduler, run

pytestmark = pytest.mark.anyio


def _jst(hour: int, minute: int = 0, second: int = 0, day: int = 22, micro: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, micro, tzinfo=JST).astimezone(UTC)


BURST_START = _jst(20, 59, 59, micro=500_000)


def test_the_first_call_runs_a_tick_and_then_one_per_minute() -> None:
    scheduler = Scheduler()
    start = _jst(12)

    assert scheduler.due(start) == ["tick", "check"]
    assert scheduler.due(start + timedelta(seconds=30)) == []
    assert scheduler.due(start + timedelta(seconds=60)) == ["tick"]
    assert scheduler.due(start + timedelta(seconds=90)) == []


def test_sessions_are_prepared_once_at_two_fifty_nine() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(20, 58))

    assert set(scheduler.due(_jst(20, 59))) == {"prepare", "tick"}
    assert "prepare" not in scheduler.due(_jst(20, 59, 30))
    assert "prepare" in scheduler.due(_jst(20, 59, day=23))


def test_the_nightly_check_and_the_burst_start_at_half_a_second_before_nine() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(20, 59, 30))

    assert scheduler.due(_jst(20, 59, 59, micro=400_000)) == []
    assert set(scheduler.due(BURST_START)) == {"nightly", "burst"}


def test_the_burst_repeats_every_200ms_until_five_past_nine() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(20, 59, 30))
    scheduler.due(BURST_START)

    assert "burst" not in scheduler.due(BURST_START + timedelta(milliseconds=100))
    assert "burst" in scheduler.due(BURST_START + timedelta(milliseconds=200))
    assert "burst" not in scheduler.due(BURST_START + timedelta(milliseconds=300))
    assert "burst" in scheduler.due(BURST_START + timedelta(milliseconds=400))
    assert "burst" in scheduler.due(_jst(21, 4, 59, micro=900_000))
    assert "burst" not in scheduler.due(_jst(21, 5))


def test_the_tick_keeps_its_one_minute_interval_during_the_burst() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(20, 59, 30))
    scheduler.due(BURST_START)  # nightly が tick の代わり

    assert "tick" not in scheduler.due(_jst(21, 0, 30))
    assert "tick" in scheduler.due(BURST_START + timedelta(seconds=60))


def test_prepared_sessions_are_closed_once_at_five_past_nine() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(20, 59))

    assert "close" not in scheduler.due(_jst(21, 4, 59))
    assert "close" in scheduler.due(_jst(21, 5))
    assert "close" not in scheduler.due(_jst(21, 6))


def test_sessions_are_checked_on_the_first_call_and_every_two_hours() -> None:
    scheduler = Scheduler()

    assert "check" in scheduler.due(_jst(12))
    assert "check" not in scheduler.due(_jst(13, 59, 59))
    assert "check" in scheduler.due(_jst(14))
    assert "check" not in scheduler.due(_jst(14, 1))


def test_preparing_restarts_the_two_hour_check_clock() -> None:
    scheduler = Scheduler()
    scheduler.due(_jst(19, 30))  # 初回の check

    assert set(scheduler.due(_jst(20, 59))) == {"prepare", "tick"}  # 強制の確認が check の代わり
    assert "check" not in scheduler.due(_jst(21, 30))  # 19:30 から2時間たっても、まだ
    assert "check" in scheduler.due(_jst(22, 59))


def test_nothing_is_closed_when_nothing_was_prepared() -> None:
    scheduler = Scheduler()

    assert "close" not in scheduler.due(_jst(21, 5))


def test_the_nightly_check_runs_once_a_day() -> None:
    scheduler = Scheduler()

    assert "nightly" in scheduler.due(_jst(21, 0))
    assert "nightly" not in scheduler.due(_jst(21, 2))
    assert "nightly" in scheduler.due(_jst(21, 0, day=23))


def test_a_late_start_does_not_catch_up_on_a_missed_nightly_check() -> None:
    scheduler = Scheduler()

    assert scheduler.due(_jst(21, 30)) == ["tick", "check"]
    assert scheduler.due(_jst(22, 0)) == ["tick"]


# --- ループ -------------------------------------------------------------------


Call = Callable[[], Awaitable[Any]]


class _Loop:
    """run を偽の時計で回す。sleep ごとに step 秒進む。"""

    def __init__(self, start: datetime, step: float, rounds: int) -> None:
        self.t = start
        self.step = step
        self.rounds = rounds
        self.calls: list[str] = []
        self.release = asyncio.Event()  # ループ終了時に、止めていたタスクを放す
        self._n = 0

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=self.step)
        await asyncio.sleep(0)

    def stop(self) -> bool:
        self._n += 1
        if self._n > self.rounds:
            self.release.set()
            return True
        return False

    def action(self, name: str, *, block: bool = False, result: object = None) -> Call:
        async def call() -> object:
            self.calls.append(name)
            if block:
                await self.release.wait()
            return result

        return call

    async def run(
        self,
        *,
        tick: Call | None = None,
        nightly: Call | None = None,
        burst: Call | None = None,
        prepare: Call | None = None,
        close: Call | None = None,
        check: Call | None = None,
    ) -> None:
        await run(
            Scheduler(),
            tick=tick or self.action("tick", result=False),
            nightly=nightly or self.action("nightly", result=False),
            burst=burst or self.action("burst"),
            prepare=prepare or self.action("prepare"),
            close=close or self.action("close"),
            check=check or self.action("check"),
            clock=self,
            sleep=self.sleep,
            stop=self.stop,
        )

    def count(self, name: str) -> int:
        return self.calls.count(name)


async def test_the_loop_runs_the_due_actions_and_survives_errors() -> None:
    loop = _Loop(_jst(20, 58), step=30, rounds=9)
    failed = {"n": 0}

    async def tick() -> bool:
        loop.calls.append("tick")
        if failed["n"] == 0:
            failed["n"] += 1
            raise RuntimeError("boom")  # 失敗してもループは続く
        return False

    await loop.run(tick=tick)

    # 20:58 tick / 20:59 tick+prepare / 21:00 nightly+burst / 21:01 tick / 21:02 / 21:05 close
    assert loop.count("tick") == 4
    assert loop.count("prepare") == 1
    assert loop.count("nightly") == 1
    assert loop.count("close") == 0  # 21:02:30 で終わるので、まだ


async def test_the_loop_checks_the_sessions_when_it_starts() -> None:
    loop = _Loop(_jst(12), step=0.1, rounds=3)

    await loop.run()

    assert loop.count("check") == 1


async def test_the_loop_wakes_up_every_100ms() -> None:
    sleeps: list[float] = []
    loop = _Loop(_jst(12), step=0.1, rounds=3)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await loop.sleep(seconds)

    await run(
        Scheduler(),
        tick=loop.action("tick", result=False),
        nightly=loop.action("nightly", result=False),
        burst=loop.action("burst"),
        prepare=loop.action("prepare"),
        close=loop.action("close"),
        check=loop.action("check"),
        clock=loop,
        sleep=sleep,
        stop=loop.stop,
    )

    assert sleeps and all(s == 0.1 for s in sleeps)


async def test_bursts_are_fired_without_waiting_for_a_running_tick_or_burst() -> None:
    loop = _Loop(_jst(20, 59, 59), step=0.2, rounds=12)

    await loop.run(
        tick=loop.action("tick", block=True, result=False),
        burst=loop.action("burst", block=True),
    )

    # 20:59:59.0 の tick は終わらないまま。59.6 から 0.2秒ごとに burst（どれも終わらないまま）
    assert loop.count("tick") == 1
    assert loop.count("burst") >= 8


async def test_a_running_tick_is_not_started_again() -> None:
    loop = _Loop(_jst(12), step=30, rounds=6)

    await loop.run(tick=loop.action("tick", block=True, result=False))

    assert loop.count("tick") == 1  # 3分たっても、前の tick が終わるまで重ねない


async def test_at_most_25_bursts_run_at_once() -> None:
    loop = _Loop(BURST_START, step=0.2, rounds=40)

    await loop.run(burst=loop.action("burst", block=True))

    assert loop.count("burst") == 25


async def test_run_ticks_again_right_away_when_asked() -> None:
    loop = _Loop(_jst(12), step=0.1, rounds=5)
    asked = {"n": 0}

    async def tick() -> bool:
        loop.calls.append("tick")
        asked["n"] += 1
        return asked["n"] == 1  # 1回目だけ「すぐにやり直す」

    await loop.run(tick=tick)

    assert loop.count("tick") == 2  # 2回目はすぐ。3回目は60秒後なのでまだ


async def test_the_loop_waits_for_running_actions_before_returning() -> None:
    loop = _Loop(_jst(12), step=0.1, rounds=2)
    finished: list[str] = []

    async def tick() -> bool:
        await loop.release.wait()
        await asyncio.sleep(0)
        finished.append("tick")
        return False

    await loop.run(tick=tick)

    assert finished == ["tick"]
