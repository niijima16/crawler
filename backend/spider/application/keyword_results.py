"""キーワード監視の処理済みの記録と結果を、プロセスのメモリで持つ（DB に書かない）。"""

from collections import deque

from spider.domain.keyword_favorite import KeywordResult

MAX_RESULTS = 50


class KeywordMemory:
    """同じプロセスの監視と API で共有する。再起動すると消える。

    メソッドは await しないので、asyncio の中で claim が割り込まれない（同じ商品は1回だけ）。
    """

    def __init__(self) -> None:
        self._seen: dict[str, set[int]] = {}
        self._results: deque[KeywordResult] = deque(maxlen=MAX_RESULTS)

    def claim(self, favorite_id: str, product_id: int) -> bool:
        """初めて見た商品なら記録して True。"""
        seen = self._seen.setdefault(favorite_id, set())
        if product_id in seen:
            return False
        seen.add(product_id)
        return True

    def release(self, favorite_id: str, product_id: int) -> None:
        """記録を外す（次の監視でもう一度確かめるため）。"""
        self._seen.get(favorite_id, set()).discard(product_id)

    def add(self, result: KeywordResult) -> None:
        self._results.append(result)

    def list(self) -> list[KeywordResult]:
        """新しい順。"""
        return list(reversed(self._results))
