"""ローカル用のワーカー。1分ごとの監視と、毎晩21時（JST）の確認・連射を、同じユースケースで動かす。

AWS では、このユースケース（check_tick / nightly_check）を EventBridge Scheduler → Lambda から呼ぶ。
21時の 200ms ごとの連射と事前ログインは、このワーカーだけで行う。
"""

import asyncio
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from typing import Any, Literal, Protocol

from spider.application.monitor import (
    MonitorDeps,
    SessionPool,
    burst_search,
    check_tick,
    close_sessions,
    nightly_check,
    prepare_sessions,
)
from spider.application.preview import CheckoutParsers
from spider.application.retry import PreviewRuntime
from spider.application.schedule import (
    BURST_END,
    BURST_INTERVAL_SECONDS,
    BURST_START,
    JST,
    PRELOGIN_AT,
)
from spider.config import load_consent_cdp_url, load_monitor_settings, load_preview_config
from spider.infrastructure.cdp_consent import CdpConsentAssistant
from spider.infrastructure.history_parser import extract_orders
from spider.infrastructure.http_client import HttpSiteClient
from spider.infrastructure.product_parsers import (
    extract_breadcrumb_category_ids,
    extract_confirm,
    extract_order_form,
    extract_payment_options,
    extract_product_ids,
    extract_product_page,
    extract_search_results,
    is_in_cart,
    is_recaptcha_rejected,
)
from spider.wiring import SystemClock, build_store, new_id

TICK_INTERVAL = timedelta(seconds=60)
BURST_INTERVAL = timedelta(seconds=BURST_INTERVAL_SECONDS)
LOOP_SECONDS = 0.1
MAX_BURSTS_IN_FLIGHT = 25  # 投げっぱなしの連射が積み上がらないように（5秒ぶん）

log = logging.getLogger("spider.worker")
Action = Literal["tick", "nightly", "burst", "prepare", "close"]


class WallClock(Protocol):
    def now(self) -> datetime: ...


def _at(day: date, at: time_of_day) -> datetime:
    return datetime.combine(day, at, tzinfo=JST)


class Scheduler:
    """いつ何を動かすか。夜間の確認・事前ログイン・後片付けは1日1回で、起動が遅れても補わない。"""

    def __init__(self) -> None:
        self._last_tick: datetime | None = None
        self._last_burst: datetime | None = None
        self._nightly_day: date | None = None
        self._prepared_day: date | None = None
        self._closed_day: date | None = None

    def due(self, now: datetime) -> list[Action]:
        local = now.astimezone(JST)
        day = local.date()
        actions: list[Action] = []
        if _at(day, PRELOGIN_AT) <= local < _at(day, BURST_START) and self._prepared_day != day:
            self._prepared_day = day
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
                await {"nightly": nightly, "burst": burst, "prepare": prepare, "close": close}[
                    action
                ]()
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


def build_monitor_deps(
    env: Mapping[str, str],
) -> tuple[MonitorDeps, Callable[[], Awaitable[None]]]:
    store, setup = build_store(env)
    settings = load_monitor_settings(env)
    runtime = PreviewRuntime(sleep=asyncio.sleep, rng=random.random, now=time.monotonic)
    cdp_url = load_consent_cdp_url(env)
    deps = MonitorDeps(
        favorites=store.favorites,
        accounts=store.accounts,
        notifications=store.notifications,
        settings=store.settings,
        secret_box=store.secret_box,
        clock=SystemClock(),
        client_factory=HttpSiteClient,
        extract_product_page=extract_product_page,
        checkout_parsers=CheckoutParsers(
            is_in_cart=is_in_cart,
            payment_options=extract_payment_options,
            confirm=extract_confirm,
            order_form=extract_order_form,
            recaptcha_rejected=is_recaptcha_rejected,
            order_ids=lambda html: {o.order_id for o in extract_orders(html)},
        ),
        runtime=runtime,
        preview_config=load_preview_config(env),
        tick_deadline_seconds=settings.tick_deadline_seconds,
        stale_purchasing_seconds=settings.stale_purchasing_seconds,
        nightly_parallelism=settings.nightly_parallelism,
        nightly_retry_interval_seconds=settings.nightly_retry_interval_seconds,
        keyword_favorites=store.keyword_favorites,
        extract_search_results=extract_search_results,
        extract_product_ids=extract_product_ids,
        extract_category_ids=extract_breadcrumb_category_ids,
        new_id=new_id,
        consent_assistant=CdpConsentAssistant(cdp_url) if cdp_url else None,
        spawn=Spawner(),
        sessions=SessionPool(),
    )
    return deps, setup


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    deps, setup = build_monitor_deps(os.environ)
    await setup()
    log.info("worker started: tick every 60s, burst every 200ms from 20:59:59.5 to 21:05 JST")
    await run(
        Scheduler(),
        tick=lambda: check_tick(deps),
        nightly=lambda: nightly_check(deps),
        burst=lambda: burst_search(deps),
        prepare=lambda: prepare_sessions(deps),
        close=lambda: close_sessions(deps),
        clock=SystemClock(),
        sleep=asyncio.sleep,
    )


if __name__ == "__main__":
    asyncio.run(main())
