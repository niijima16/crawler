"""21時の連射（200ms ごとに1回ずつ投げる検索）と、事前ログインしたセッション。"""

import pytest

from spider.application.monitor import burst_search, close_sessions, prepare_sessions
from spider.application.ports import LoginFailed, UpstreamError
from spider.domain.keyword_favorite import KeywordResult
from test.fakes import PID, SHIPPING_URL
from test.keyword_env import KeywordEnv, KeywordSite

pytestmark = pytest.mark.anyio


async def _env(site: KeywordSite | None = None) -> KeywordEnv:
    env = KeywordEnv(site or KeywordSite(), prelogin_sessions=3)
    await env.account()
    await env.favorite()
    return env


def _only(notes: list[KeywordResult]) -> KeywordResult:
    assert len(notes) == 1, notes
    return notes[0]


async def test_a_burst_searches_each_enabled_favorite_once_with_a_new_session() -> None:
    env = await _env()
    await env.favorite("k2")
    await env.favorite("k3", enabled=False)

    await burst_search(env.deps)

    searches = env.site.urls("GET", "/product-list/")
    assert len(searches) == 2
    assert all("available=1" in url for url in searches)
    search_clients = {i for i, m, u, _ in env.site.log if m == "GET" and "/product-list/" in u}
    assert len(search_clients) == 2  # お気に入りごとに新しいセッション


async def test_a_burst_gives_up_on_503_without_retrying() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        raise UpstreamError

    env = await _env(KeywordSite(hook=hook))

    await burst_search(env.deps)

    assert len(env.site.urls("GET", "/product-list/")) == 1  # 次の連射がやり直しになる
    assert env.ptime.sleeps == []
    assert env.spawned == []
    assert env.memory.claim("k1", PID)


async def test_a_burst_does_nothing_while_the_master_switch_is_off() -> None:
    env = await _env()
    await env.repos.settings.set_auto_purchase_enabled(False)

    await burst_search(env.deps)

    assert env.site.log == []


async def test_a_new_arrival_in_a_burst_is_advanced_in_the_background() -> None:
    env = await _env()

    await burst_search(env.deps)

    assert len(env.spawned) == 1
    assert env.results() == []


async def test_the_genre_check_in_a_burst_retries_every_200ms() -> None:
    count = {"n": 0}

    async def hook(index: int, method: str, url: str) -> None:
        if method == "GET" and url.endswith(f"/product/{PID}") and count["n"] < 3:
            count["n"] += 1
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))

    await burst_search(env.deps)

    assert env.ptime.sleeps == [0.2, 0.2, 0.2]
    assert len(env.spawned) == 1


async def test_the_burst_advances_with_parallel_sessions_retrying_every_200ms() -> None:
    count = {"n": 0}

    async def hook(index: int, method: str, url: str) -> None:
        if method == "POST" and url == SHIPPING_URL and count["n"] < 6:
            count["n"] += 1
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))
    await burst_search(env.deps)
    env.ptime.sleeps.clear()

    await env.drain()

    assert _only(env.results()).kind == "handoff_ready"
    assert env.site.logins() == 3 + 1  # 3本の競争（事前ログインなし → それぞれログイン）+ 補充1本
    assert env.ptime.sleeps and all(s == 0.2 for s in env.ptime.sleeps)


async def test_prepared_sessions_are_used_instead_of_logging_in() -> None:
    env = await _env()
    await prepare_sessions(env.deps)
    assert env.site.logins() == 3

    await burst_search(env.deps)
    await env.drain()

    assert _only(env.results()).kind == "handoff_ready"
    assert env.site.logins() == 3 + 3  # 進める時にはログインしない（使った3本を補うだけ）


async def test_sessions_are_prepared_per_account_of_enabled_favorites() -> None:
    env = await _env()
    await env.favorite("k2")  # 同じアカウント a1
    await env.account("a2")
    await env.favorite("k3", account_id="a2")
    await env.account("a3")
    await env.favorite("k4", account_id="a3", enabled=False)

    await prepare_sessions(env.deps)

    emails = [d["email"] for _, m, _, d in env.site.log if m == "LOGIN" and d is not None]
    assert sorted(emails) == ["a1@dollyteria.test"] * 3 + ["a2@dollyteria.test"] * 3


async def test_a_login_failure_while_preparing_is_left_to_the_advance() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if method == "LOGIN":
            raise LoginFailed

    env = await _env(KeywordSite(hook=hook))

    await prepare_sessions(env.deps)  # 例外にしない

    assert all(c.closed for c in env.site.clients)


async def test_closing_sessions_keeps_one_session_per_account() -> None:
    env = await _env()
    await prepare_sessions(env.deps)

    await close_sessions(env.deps)

    assert [c.closed for c in env.site.clients] == [False, True, True]
    await burst_search(env.deps)
    await env.drain()
    # 残した1本 + 足りない2本をログインして競争し、使った後は1本だけ補う
    assert env.site.logins() == 3 + 2 + 1


async def test_a_burst_and_its_advance_write_nothing_to_the_database() -> None:
    env = await _env()
    await prepare_sessions(env.deps)
    before = await env.quiet_writes()

    await burst_search(env.deps)
    await env.drain()
    await close_sessions(env.deps)

    assert _only(env.results()).kind == "handoff_ready"
    assert env.repos.writes.count == before
