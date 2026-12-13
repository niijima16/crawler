"""ログイン済みセッションを常に保つ。

起動時・2時間ごとの確認、20:59 の強制確認、21:05 の縮小、使った後の補充。
"""

import asyncio

import pytest

from spider.application.monitor import (
    burst_search,
    check_sessions,
    check_tick,
    close_sessions,
    prepare_sessions,
)
from spider.application.ports import UpstreamError
from test.fakes import PRODUCT_URL
from test.keyword_env import KeywordEnv, KeywordSite

pytestmark = pytest.mark.anyio


async def _env(
    site: KeywordSite | None = None, *, nightly_parallelism: int = 2, prelogin_sessions: int = 3
) -> KeywordEnv:
    env = KeywordEnv(
        site or KeywordSite(),
        nightly_parallelism=nightly_parallelism,
        prelogin_sessions=prelogin_sessions,
    )
    await env.account()
    await env.favorite()
    return env


def _pooled(env: KeywordEnv, account_id: str = "a1") -> int:
    """プールに残っている本数（取り出して数えるので、テストの最後に使う）。"""
    return len(env.sessions.take(account_id, 99))


def _cart_clients(env: KeywordEnv) -> set[int]:
    return {i for i, m, u, _ in env.site.log if m == "POST" and u == PRODUCT_URL}


# --- 確認（起動時・2時間ごと） ---------------------------------------------------


async def test_checking_logs_in_one_session_per_account_of_enabled_favorites() -> None:
    env = await _env()
    await env.favorite("k2")  # 同じアカウント a1
    await env.account("a2")
    await env.favorite("k3", account_id="a2")
    await env.account("a3")
    await env.favorite("k4", account_id="a3", enabled=False)

    await check_sessions(env.deps)

    emails = [d["email"] for _, m, _, d in env.site.log if m == "LOGIN" and d is not None]
    assert sorted(emails) == ["a1@dollyteria.test", "a2@dollyteria.test"]


async def test_checking_does_nothing_while_the_master_switch_is_off() -> None:
    env = await _env()
    await env.repos.settings.set_auto_purchase_enabled(False)

    await check_sessions(env.deps)

    assert env.site.log == []


async def test_a_live_session_is_kept_without_logging_in_again() -> None:
    env = await _env()
    await check_sessions(env.deps)

    await check_sessions(env.deps)

    assert env.site.logins() == 1
    assert env.site.checks() == 1
    assert not env.site.clients[0].closed
    assert _pooled(env) == 1


async def test_an_expired_session_is_closed_and_replaced_with_a_new_login() -> None:
    env = await _env()
    await check_sessions(env.deps)
    env.site.expired.add(0)

    await check_sessions(env.deps)

    assert env.site.clients[0].closed
    assert env.site.logins() == 2
    assert _pooled(env) == 1


async def test_a_session_is_kept_when_the_site_errors_while_checking() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if method == "CHECK":
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))
    await check_sessions(env.deps)

    await check_sessions(env.deps)

    assert not env.site.clients[0].closed
    assert env.site.logins() == 1
    assert _pooled(env) == 1


async def test_sessions_of_an_account_no_longer_watched_are_closed() -> None:
    env = await _env()
    await check_sessions(env.deps)
    await env.repos.keyword_favorites.delete("k1")

    await check_sessions(env.deps)

    assert env.site.clients[0].closed
    assert _pooled(env) == 0


async def test_checks_running_at_the_same_time_do_not_exceed_the_size() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        await asyncio.sleep(0)  # ログインの途中で、もう一方に順番を回す

    env = await _env(KeywordSite(hook=hook))

    await asyncio.gather(check_sessions(env.deps), check_sessions(env.deps))

    assert env.site.logins() == 1
    assert _pooled(env) == 1


# --- 20:59 の強制確認と、21:05 の縮小 ---------------------------------------------


async def test_preparing_checks_the_sessions_and_grows_to_the_prelogin_size() -> None:
    env = await _env(prelogin_sessions=3)
    await check_sessions(env.deps)
    env.site.expired.add(0)

    await prepare_sessions(env.deps)

    assert env.site.checks() == 1
    assert env.site.clients[0].closed
    assert env.site.logins() == 1 + 3
    assert _pooled(env) == 3


async def test_closing_keeps_one_session_and_later_checks_keep_only_one() -> None:
    env = await _env(prelogin_sessions=3)
    await prepare_sessions(env.deps)

    await close_sessions(env.deps)
    await check_sessions(env.deps)

    assert [c.closed for c in env.site.clients] == [False, True, True]
    assert env.site.logins() == 3
    assert _pooled(env) == 1


# --- 使う・補充する --------------------------------------------------------------


async def test_the_tick_advances_with_the_pooled_session_without_logging_in() -> None:
    env = await _env()
    await check_sessions(env.deps)

    await check_tick(env.deps)
    await env.drain()

    assert env.results()[0].kind == "handoff_ready"
    assert _cart_clients(env) == {0}  # プールのセッション（ログインしていない）で進めた


async def test_a_used_session_is_refilled_without_checking() -> None:
    env = await _env()
    await check_sessions(env.deps)

    await check_tick(env.deps)
    await env.drain()

    assert env.site.logins() == 2  # 最初の1本 + 使った後の補充1本
    assert env.site.checks() == 0
    assert _pooled(env) == 1


async def test_the_nine_oclock_race_uses_the_prelogin_size() -> None:
    env = await _env(nightly_parallelism=2, prelogin_sessions=3)
    await prepare_sessions(env.deps)

    await burst_search(env.deps)
    await env.drain()

    assert env.results()[0].kind == "handoff_ready"
    assert env.site.logins() == 3 + 3  # 事前の3本で競争し、使った3本を補う
    assert _pooled(env) == 3
