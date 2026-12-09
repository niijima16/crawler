"""キーワードお気に入りの監視: 商品名にキーワードを含まない商品は、確認画面へ進めない。"""

import pytest

from spider.application.monitor import burst_search, check_tick
from test.fakes import PID
from test.keyword_env import NAME, PRICE, KeywordEnv, KeywordSite

pytestmark = pytest.mark.anyio

COSTUME_ID = 810297
COSTUME = "SD/OF:衣装セット I-26-02-15-291-KD-ZI"  # キーワード「〇〇」を含まない


async def _env() -> KeywordEnv:
    site = KeywordSite(found=((COSTUME_ID, COSTUME, 22_000), (PID, NAME, PRICE)))
    env = KeywordEnv(site)
    await env.account()
    await env.favorite()  # キーワード「〇〇」
    return env


async def test_the_tick_skips_products_not_named_with_the_keyword() -> None:
    env = await _env()

    await check_tick(env.deps)

    assert len(env.spawned) == 1  # 一致する PID だけ
    assert env.memory.claim("k1", COSTUME_ID)  # 処理済みにしていない
    assert not env.memory.claim("k1", PID)
    assert env.site.urls("GET", f"/product/{COSTUME_ID}") == []  # ジャンル確認もしない
    assert env.results() == []


async def test_the_burst_skips_products_not_named_with_the_keyword() -> None:
    env = await _env()

    await burst_search(env.deps)

    assert len(env.spawned) == 1
    assert env.memory.claim("k1", COSTUME_ID)
    assert env.site.urls("GET", f"/product/{COSTUME_ID}") == []
