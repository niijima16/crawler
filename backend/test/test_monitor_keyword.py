"""1分ごとの監視（tick）でのキーワードお気に入り: 新着を見つけたら worker が確認画面まで進める。"""

import asyncio

import pytest

from spider.application.monitor import check_tick, nightly_check
from spider.application.ports import LoginFailed, UpstreamError
from spider.application.use_cases import ProductNotFound
from spider.domain.keyword_favorite import KeywordResult
from test.fakes import CONFIRM_URL, PID, SHIPPING_URL
from test.keyword_env import EYE, NAME, OTHER, PRICE, KeywordEnv, KeywordSite

pytestmark = pytest.mark.anyio


async def _env(
    site: KeywordSite | None = None,
    *,
    cap: int | None = None,
    enabled: bool = True,
) -> KeywordEnv:
    env = KeywordEnv(site or KeywordSite())
    await env.account()
    await env.favorite(cap=cap, enabled=enabled)
    return env


def _only(notes: list[KeywordResult]) -> KeywordResult:
    assert len(notes) == 1, notes
    return notes[0]


# --- 検知 ---------------------------------------------------------------------


async def test_the_search_asks_only_for_products_in_stock() -> None:
    env = await _env()

    await check_tick(env.deps)

    searches = env.site.urls("GET", "/product-list/")
    assert len(searches) == 1
    assert "available=1" in searches[0]


async def test_a_new_arrival_is_advanced_in_the_background() -> None:
    env = await _env()

    retry = await check_tick(env.deps)

    assert retry is False
    assert len(env.spawned) == 1  # 確認画面へ進める処理は待たずに投げる
    assert env.results() == []  # 「新着あり」の通知は出さない
    assert env.site.requests("POST", SHIPPING_URL) == []


async def test_already_seen_products_are_not_advanced_again() -> None:
    env = await _env()
    env.memory.claim("k1", PID)

    await check_tick(env.deps)

    assert env.spawned == []
    assert env.results() == []


async def test_each_arrival_is_advanced_once_even_under_concurrency() -> None:
    env = await _env()

    await asyncio.gather(check_tick(env.deps), check_tick(env.deps))

    assert len(env.spawned) == 1


async def test_price_over_the_cap_is_skipped_and_not_advanced() -> None:
    env = await _env(cap=PRICE - 1)
    before = await env.quiet_writes()

    await check_tick(env.deps)

    assert env.spawned == []
    note = _only(env.results())
    assert note.kind == "skipped_price_cap"
    assert env.repos.writes.count == before  # DB に書かない
    assert note.product_id == PID
    assert not env.memory.claim("k1", PID)  # seen 済み


async def test_disabled_keyword_favorites_are_ignored() -> None:
    env = await _env(enabled=False)

    await check_tick(env.deps)

    assert env.site.log == []
    assert env.spawned == []


async def test_master_switch_off_does_not_advance_or_mark_seen() -> None:
    env = await _env()
    await env.repos.settings.set_auto_purchase_enabled(False)

    await check_tick(env.deps)

    assert env.spawned == []
    assert env.memory.claim("k1", PID)  # まだ seen に入っていない


async def test_a_search_503_skips_this_round() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        raise UpstreamError

    env = await _env(KeywordSite(hook=hook))

    await check_tick(env.deps)

    assert env.spawned == []
    assert env.memory.claim("k1", PID)


async def test_products_of_another_genre_are_not_advanced() -> None:
    site = KeywordSite(found=((PID, NAME, PRICE), (OTHER, "〇〇 アイ", 5_000)), genres={OTHER: EYE})
    env = await _env(site)

    await check_tick(env.deps)
    product_pages_before = len(site.urls("GET", f"/product/{OTHER}"))
    await check_tick(env.deps)

    assert len(env.spawned) == 1  # PID だけ
    assert not env.memory.claim("k1", OTHER)  # seen に残る
    assert len(site.urls("GET", f"/product/{OTHER}")) == product_pages_before  # 開き直さない


async def test_a_product_page_503_releases_the_product_and_asks_to_retry() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if "/product/" in url and method == "GET":
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))

    retry = await check_tick(env.deps)

    assert retry is True
    assert env.spawned == []
    assert env.memory.claim("k1", PID)  # seen から外れている


async def test_a_missing_product_page_is_not_advanced() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if method == "GET" and url.endswith(f"/product/{PID}"):
            raise ProductNotFound

    env = await _env(KeywordSite(hook=hook))

    retry = await check_tick(env.deps)

    assert retry is False
    assert env.spawned == []


async def test_the_nightly_check_leaves_keyword_favorites_to_the_burst() -> None:
    env = await _env()

    await nightly_check(env.deps)

    assert env.site.urls("GET", "/product-list/") == []
    assert env.spawned == []


# --- 確認画面まで進める（tick） ----------------------------------------------


async def test_reaching_the_confirmation_starts_the_consent_assist_then_hands_off() -> None:
    env = await _env()
    await check_tick(env.deps)

    await env.drain()

    note = _only(env.results())
    assert note.kind == "handoff_ready"
    assert note.product_id == PID and note.payment_method == "8"
    assert NAME in note.message and f"{PRICE:,}円" in note.message
    assert note.handoff is not None
    assert note.handoff.cookie_value == "sess-xyz"
    assert "sess-xyz" not in note.message
    # 同意チェックの補助は、通知（＝画面が拡張に渡す）より先に始める（進行・セッションの補充・補助）
    assert env.results_at_spawn == [0, 0, 0]
    assert env.assistant.urls == [CONFIRM_URL]


async def test_the_tick_advances_with_one_session() -> None:
    env = await _env()
    await check_tick(env.deps)

    await env.drain()

    assert env.site.logins() == 1 + 1  # 進める1本 + 使った後の補充1本
    assert env.site.requests("POST", CONFIRM_URL) == []  # 確定は送らない


async def test_the_tick_keeps_trying_a_busy_step_for_a_long_time() -> None:
    count = {"n": 0}

    async def hook(index: int, method: str, url: str) -> None:
        if method == "POST" and url == SHIPPING_URL and count["n"] < 200:
            count["n"] += 1
            raise UpstreamError  # 0.5秒×200 = 100秒（tick の制限時間 20秒を超える）

    env = await _env(KeywordSite(hook=hook))
    await check_tick(env.deps)

    await env.drain()

    assert _only(env.results()).kind == "handoff_ready"
    assert env.site.logins() == 1 + 1  # ログインからやり直していない（+ 使った後の補充1本）


async def test_without_the_consent_assistant_the_handoff_still_happens() -> None:
    env = await _env()
    env.deps = env.deps._replace(consent_assistant=None)
    await check_tick(env.deps)

    await env.drain()

    assert _only(env.results()).kind == "handoff_ready"


@pytest.mark.parametrize(
    ("site", "reason"),
    [
        (KeywordSite(cart="product_page_soldout.html"), "売り切れ"),
        (KeywordSite(shipping="cart_shipping_no_pickup.html"), "支払方法"),
    ],
)
async def test_a_failed_advance_is_notified_with_the_reason(site: KeywordSite, reason: str) -> None:
    env = await _env(site)
    await check_tick(env.deps)

    await env.drain()

    note = _only(env.results())
    assert note.kind == "handoff_failed"
    assert reason in note.message and NAME in note.message
    assert note.handoff is None
    assert env.assistant.urls == []


async def test_a_login_failure_is_notified() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if method == "LOGIN":
            raise LoginFailed

    env = await _env(KeywordSite(hook=hook))
    await check_tick(env.deps)

    await env.drain()

    note = _only(env.results())
    assert note.kind == "handoff_failed" and "ログイン" in note.message


async def test_a_step_busy_until_the_deadline_is_notified_as_timed_out() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if method == "POST" and url == SHIPPING_URL:
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))
    await check_tick(env.deps)

    await env.drain()

    note = _only(env.results())
    assert note.kind == "handoff_failed" and "時間切れ" in note.message


async def test_a_missing_account_is_notified() -> None:
    env = KeywordEnv(KeywordSite())
    await env.favorite()  # アカウントは登録しない
    await check_tick(env.deps)

    await env.drain()

    note = _only(env.results())
    assert note.kind == "handoff_failed"
    assert env.site.logins() == 0


# --- DB に書かない ------------------------------------------------------------


async def test_the_tick_and_the_advance_write_nothing_to_the_database() -> None:
    env = await _env()
    before = await env.quiet_writes()

    await check_tick(env.deps)
    await env.drain()

    assert _only(env.results()).kind == "handoff_ready"
    assert env.repos.writes.count == before
    assert await env.notes() == []


async def test_a_failure_writes_nothing_to_the_database() -> None:
    env = await _env(KeywordSite(cart="product_page_soldout.html"))
    before = await env.quiet_writes()

    await check_tick(env.deps)
    await env.drain()

    assert _only(env.results()).kind == "handoff_failed"
    assert env.repos.writes.count == before


async def test_a_released_product_writes_nothing_to_the_database() -> None:
    async def hook(index: int, method: str, url: str) -> None:
        if "/product/" in url and method == "GET":
            raise UpstreamError

    env = await _env(KeywordSite(hook=hook))
    before = await env.quiet_writes()

    await check_tick(env.deps)

    assert env.repos.writes.count == before
