"""部分一致の検索: 商品名にキーワードを含む商品だけを対象にする。"""

import pytest

from spider.application.products import search_in_stock, search_products
from spider.domain.product import name_matches_keyword
from spider.infrastructure.product_parsers import extract_product_ids, extract_search_results
from test.keyword_env import search_page

pytestmark = pytest.mark.anyio

LUNA = "SD女の子/ルナ"
COSTUME = "SD/OF:衣装セット I-26-02-15-291-KD-ZI"


@pytest.mark.parametrize(
    ("name", "keyword"),
    [
        ("SD女の子/ルナ S-26-12-01-100-TO-ZS", LUNA),
        ("SD女の子/ルナ S-26-12-01-100-TO-ZS", "SD女の子／ルナ"),  # 全角スラッシュ
        ("SD女の子/ルナ S-26-12-01-100-TO-ZS", "sd女の子/ルナ"),  # 小文字
        ("SD女の子/ルナ S-26-12-01-100-TO-ZS", "ＳＤ女の子/ルナ"),  # 全角英字
        ("SD女の子/ﾙﾅ S-26-12-01-100-TO-ZS", LUNA),  # 半角カナの商品名
        ("ＳＤ女の子／ルナ", LUNA),  # 全角の商品名
    ],
)
def test_names_containing_the_keyword_match(name: str, keyword: str) -> None:
    assert name_matches_keyword(name, keyword)


@pytest.mark.parametrize(
    ("name", "keyword"),
    [
        (COSTUME, LUNA),
        ("SD女の子 ルナ", LUNA),  # 間に別の文字が入ると一致しない
        ("SD女の子/ルル", LUNA),
    ],
)
def test_names_without_the_keyword_do_not_match(name: str, keyword: str) -> None:
    assert not name_matches_keyword(name, keyword)


class PagesClient:
    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages

    async def login(self, email: str, password: str) -> None: ...

    async def get(self, url: str) -> str:
        return self._pages["STOCK" if "available=1" in url else "ALL"]

    async def post(self, url: str, data: dict[str, str]) -> str:
        raise NotImplementedError

    def get_cookie(self, name: str) -> str | None:
        return None

    async def is_logged_in(self) -> bool:
        raise AssertionError("使わない")

    async def aclose(self) -> None: ...


FOUND = (
    (1, "SD女の子/ルナ S-26-12-01-100-TO-ZS", 88_000),
    (2, COSTUME, 22_000),
    (3, "SD女の子/ルナ S-26-12-01-101-TO-ZS", 88_000),
)


async def test_the_search_tab_lists_only_products_named_with_the_keyword() -> None:
    client = PagesClient({"ALL": search_page(*FOUND), "STOCK": search_page(FOUND[0], FOUND[1])})

    results = await search_products(
        client, LUNA, extract_search_results, extract_product_ids, category_id=22
    )

    assert [(p.product_id, p.in_stock) for p in results] == [(1, True), (3, False)]


async def test_the_monitor_search_returns_only_products_named_with_the_keyword() -> None:
    client = PagesClient({"STOCK": search_page(*FOUND)})

    results = await search_in_stock(client, LUNA, extract_search_results, extract_product_ids, 22)

    assert [p.product_id for p in results] == [1, 3]
