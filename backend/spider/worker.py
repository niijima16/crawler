"""監視ループ（1分ごとの監視、2時間ごとのログインの確認、毎晩21時〔JST〕の確認・連射・事前ログイン）。

backend のプロセスの中で動く（main.py が lifespan で始める）。キーワード監視の結果を
同じプロセスのメモリで画面へ渡すため、別プロセスにはしない。AWS でも常駐1タスクを想定する。
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from typing import Any, Literal, Protocol

from spider.application.monitor import (
    MonitorDeps,
    burst_search,
    check_sessions,
    check_tick,
    close_sessions,
    nightly_check,
    prepare_sessions,
)
from spider.application.schedule import (
    BURST_END,
    BURST_INTERVAL_SECONDS,
    BURST_START,
    JST,
    PRELOGIN_AT,
)
from spider.wiring import SystemClock

TICK_INTERVAL = timedelta(seconds=60)
SESSION_CHECK_INTERVAL = timedelta(hours=2)
BURST_INTERVAL = timedelta(seconds=BURST_INTERVAL_SECONDS)
LOOP_SECONDS = 0.1
MAX_BURSTS_IN_FLIGHT = 25  # 投げっぱなしの連射が積み上がらないように（5秒ぶん）

log = logging.getLogger("spider.worker")
Action = Literal["tick", "nightly", "burst", "prepare", "close", "check"]


class WallClock(Protocol):
    def now(self) -> datetime: ...


def _at(day: date, at: time_of_day) -> datetime:
    return datetime.combine(day, at, tzinfo=JST)


class Scheduler:
    """いつ何を動かすか。夜間の確認・事前ログイン・後片付けは1日1回で、起動が遅れても補わない。"""

    def __init__(self) -> None:
        self._last_tick: datetime | None = None
        self._last_burst: datetime | None = None
        self._last_check: datetime | None = None
        self._nightly_day: date | None = None
        self._prepared_day: date | None = None
        self._closed_day: date | None = None

    def due(self, now: datetime) -> list[Action]:
        local = now.astimezone(JST)
        day = local.date()
        actions: list[Action] = []
        if _at(day, PRELOGIN_AT) <= local < _at(day, BURST_START) and self._prepared_day != day:
            self._prepared_day = day
            self._last_check = now  # 強制の確認が、2時間ごとの確認の代わり
            actions.append("prepare")
        in_burst = _at(day, BURST_START) <= local < _at(day, BURST_END)
        if in_burst and self._nightly_day != day:
            self._nightly_day = day
            self._last_tick = now  # 夜間の確認が tick の代わり
            actions.append("nightly")
        if self._last_tick is None or now - self._last_tick >= TICK_INTERVAL:
            self._last_tick = now
            actions.append("tick")
        if in_burst and (self._last_burst is None or now - self._last_burst >= BURST_INTERVAL):
            self._last_burst = now
            actions.append("burst")
        if local >= _at(day, BURST_END) and self._prepared_day == day and self._closed_day != day:
            self._closed_day = day
            actions.append("close")
        if self._last_check is None or now - self._last_check >= SESSION_CHECK_INTERVAL:
            self._last_check = now
            actions.append("check")
        return actions

    def retry_now(self) -> None:
        """次の due で、60秒を待たずに tick を返す。"""
        self._last_tick = None


async def run(
    scheduler: Scheduler,
    *,
    tick: Callable[[], Awaitable[bool]],
    nightly: Callable[[], Awaitable[bool]],
    burst: Callable[[], Awaitable[None]],
    prepare: Callable[[], Awaitable[None]],
    close: Callable[[], Awaitable[None]],
    check: Callable[[], Awaitable[None]],
    clock: WallClock,
    sleep: Callable[[float], Awaitable[None]],
    stop: Callable[[], bool] = lambda: False,
) -> None:
    """どれも待たずにタスクで動かす（長い処理があっても 200ms ごとの連射を止めない）。"""
    running: dict[Action, set[asyncio.Task[None]]] = {}

    async def guarded(action: Action) -> None:
        try:
            if action == "tick":
                if await tick():
                    scheduler.retry_now()  # 新着候補のジャンルを確かめられなかった
            else:
                await {
                    "nightly": nightly,
                    "burst": burst,
                    "prepare": prepare,
                    "close": close,
                    "check": check,
                }[action]()
        except Exception:
            log.exception("%s failed", action)  # 失敗してもループは続ける（資格情報は出力しない）

    while not stop():
        for action in scheduler.due(clock.now()):
            tasks = running.setdefault(action, set())
            limit = MAX_BURSTS_IN_FLIGHT if action == "burst" else 1
            if sum(not t.done() for t in tasks) >= limit:
                continue  # tick・nightly は重ねない。連射は上限まで
            task = asyncio.create_task(guarded(action))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        await sleep(LOOP_SECONDS)
    await asyncio.gather(*(t for tasks in running.values() for t in tasks))


class Spawner:
    """投げっぱなしのタスク。途中で GC されないよう参照を持つ。"""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    def __call__(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


async def run_monitor(deps: MonitorDeps) -> None:
    """監視ループ。backend の起動時に始まり、終了時にキャンセルされる。"""
    log.info(
        "monitor started: tick every 60s, login check every 2h,"
        " burst every 200ms from 20:59:59.5 to 21:05 JST"
    )
    await run(
        Scheduler(),
        tick=lambda: check_tick(deps),
        nightly=lambda: nightly_check(deps),
        burst=lambda: burst_search(deps),
        prepare=lambda: prepare_sessions(deps),
        close=lambda: close_sessions(deps),
        check=lambda: check_sessions(deps),
        clock=SystemClock(),
        sleep=asyncio.sleep,
    )
