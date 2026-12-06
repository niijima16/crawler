import asyncio
from collections.abc import Callable
from urllib.parse import urlencode

from spider.application.ports import SiteClient
from spider.application.use_cases import SITE
from spider.domain.product import ProductSummary, name_matches_keyword


async def get_product(
    client: SiteClient,
    product_id: int,
    extract: Callable[[str, int], ProductSummary],
) -> ProductSummary:
    return extract(await client.get(f"{SITE}/product/{product_id}"), product_id)


async def search_products(
    client: SiteClient,
    keyword: str,
    extract_results: Callable[[str, set[int]], list[ProductSummary]],
    extract_ids: Callable[[str], set[int]],
    category_id: int | None = None,
) -> list[ProductSummary]:
    """部分一致検索。一覧では在庫の有無が分からないため、在庫ありのみの検索との差で判定する。

    category_id を渡すと、そのカテゴリ（ジャンル）内で検索する。
    """
    path = (
        f"{SITE}/product-list/{category_id}" if category_id is not None else f"{SITE}/product-list"
    )
    query = urlencode({"keyword": keyword})
    everything, in_stock = await asyncio.gather(
        client.get(f"{path}?{query}"),
        client.get(f"{path}?{query}&available=1"),
    )
    return _named_with(keyword, extract_results(everything, extract_ids(in_stock)))


async def search_in_stock(
    client: SiteClient,
    keyword: str,
    extract_results: Callable[[str, set[int]], list[ProductSummary]],
    extract_ids: Callable[[str], set[int]],
    category_id: int,
) -> list[ProductSummary]:
    """在庫ありだけの検索（1リクエスト）。監視では在庫なしを使わないため、これで足りる。"""
    query = urlencode({"keyword": keyword})
    page = await client.get(f"{SITE}/product-list/{category_id}?{query}&available=1")
    return _named_with(keyword, extract_results(page, extract_ids(page)))


def _named_with(keyword: str, products: list[ProductSummary]) -> list[ProductSummary]:
    """商品名にキーワードを含むものだけ（サイトの検索は関係の薄い商品も返すため）。"""
    return [p for p in products if name_matches_keyword(p.name, keyword)]
