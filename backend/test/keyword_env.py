"""キーワードお気に入りの監視（tick / 21時の連射）のテスト用の環境。"""

from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet

from spider.application.keyword_results import KeywordMemory
from spider.application.monitor import MonitorDeps, SessionPool
from spider.application.preview import CheckoutParsers, PreviewConfig
from spider.application.retry import PreviewRuntime
from spider.domain.account import Account, Notification
from spider.domain.keyword_favorite import KeywordFavorite, KeywordResult
from spider.infrastructure.history_parser import extract_orders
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
from spider.infrastructure.secret_box import FernetSecretBox
from test.fake_repos import MemoryRepos
from test.fakes import PID, SITE, FakeSite, FakeTime

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
BODY = {1, 22}  # 登録ジャンル「SuperDollfie > 本体」の商品のパンくず
EYE = {1, 147}  # 別ジャンル「SuperDollfie > アイ」
OTHER = 810297  # 2つ目の新着（別の商品）
NAME = "SD 〇〇"
PRICE = 88_000


def search_page(*items: tuple[int, str, int]) -> str:
    cells = "".join(
        f'<li class="list_item_cell"><div data-product-id="{pid}"></div>'
        f'<span class="goods_name">{name}</span><span class="figure">{price:,}円</span></li>'
        for pid, name, price in items
    )
    return f"<ul>{cells}</ul>"


def breadcrumb(category_ids: set[int]) -> str:
    links = "".join(f'<a href="{SITE}/product-list/{i}">x</a>' for i in sorted(category_ids))
    return f'<ol class="breadcrumb_list">{links}</ol>'


class KeywordSite(FakeSite):
    """検索（在庫ありのみ）・商品ページのパンくず・確認画面までの流れを返すサイト。"""

    def __init__(
        self,
        *,
        found: tuple[tuple[int, str, int], ...] = ((PID, NAME, PRICE),),
        genres: dict[int, set[int]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.found = found
        self.genres = genres or {}  # 商品ID → パンくずのジャンル（無ければ BODY）

    def page(self, method: str, url: str) -> str:
        if method == "GET" and "/product-list/" in url:
            return search_page(*self.found)
        if method == "GET" and url.startswith(f"{SITE}/product/"):
            return breadcrumb(self.genres.get(int(url.rsplit("/", 1)[1]), BODY))
        return super().page(method, url)

    def urls(self, method: str, part: str) -> list[str]:
        return [u for _, m, u, _ in self.log if m == method and part in u]

    def logins(self) -> int:
        return len(self.requests("LOGIN", "login"))

    def checks(self) -> int:
        return len(self.requests("CHECK", "logged-in?"))


class RecordingAssistant:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def assist(self, confirm_url: str) -> None:
        self.urls.append(confirm_url)


class FixedClock:
    def now(self) -> datetime:
        return NOW


class KeywordEnv:
    def __init__(
        self, site: KeywordSite, *, nightly_parallelism: int = 3, prelogin_sessions: int = 3
    ) -> None:
        self.site = site
        self.repos = MemoryRepos()
        self.box = FernetSecretBox(Fernet.generate_key().decode())
        self.ptime = FakeTime()
        self.assistant = RecordingAssistant()
        self.sessions = SessionPool()
        self.memory = KeywordMemory()
        self.spawned: list[Coroutine[Any, Any, None]] = []
        self.results_at_spawn: list[int] = []  # spawn した時点の結果の件数
        self._ids = 0
        self.deps = MonitorDeps(
            favorites=self.repos.favorites,
            accounts=self.repos.accounts,
            notifications=self.repos.notifications,
            settings=self.repos.settings,
            secret_box=self.box,
            clock=FixedClock(),
            client_factory=site.factory,
            extract_product_page=extract_product_page,
            checkout_parsers=CheckoutParsers(
                is_in_cart=is_in_cart,
                payment_options=extract_payment_options,
                confirm=extract_confirm,
                order_form=extract_order_form,
                recaptcha_rejected=is_recaptcha_rejected,
                order_ids=lambda page: {o.order_id for o in extract_orders(page)},
            ),
            runtime=PreviewRuntime(sleep=self.ptime.sleep, rng=lambda: 1.0, now=self.ptime),
            preview_config=PreviewConfig(
                parallelism=3,
                deadline_seconds=60.0,
                history_deadline_seconds=10.0,
                allow_order_submit=False,
            ),
            tick_deadline_seconds=20.0,
            stale_purchasing_seconds=900.0,
            nightly_parallelism=nightly_parallelism,
            nightly_retry_interval_seconds=0.1,
            prelogin_sessions=prelogin_sessions,
            keyword_favorites=self.repos.keyword_favorites,
            extract_search_results=extract_search_results,
            extract_product_ids=extract_product_ids,
            extract_category_ids=extract_breadcrumb_category_ids,
            new_id=self._new_id,
            consent_assistant=self.assistant,
            spawn=self._spawn,
            sessions=self.sessions,
            keyword_memory=self.memory,
        )

    def _new_id(self) -> str:
        self._ids += 1
        return f"n{self._ids}"

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        self.results_at_spawn.append(len(self.memory.list()))
        self.spawned.append(coro)

    async def drain(self) -> None:
        """spawn されたものを順に最後まで動かす（途中で spawn されたものも含む）。"""
        while self.spawned:
            await self.spawned.pop(0)

    async def account(self, account_id: str = "a1") -> None:
        await self.repos.accounts.add(
            Account(id=account_id, label="テスト用", email=f"{account_id}@dollyteria.test"),
            self.box.encrypt("secret-pw"),
        )

    async def favorite(
        self,
        fid: str = "k1",
        *,
        account_id: str = "a1",
        cap: int | None = None,
        enabled: bool = True,
        seen: set[int] | None = None,
    ) -> KeywordFavorite:
        favorite = KeywordFavorite(
            id=fid,
            account_id=account_id,
            keyword="〇〇",
            category_id=22,
            category_label="SuperDollfie > 本体",
            payment_method="8",
            price_cap_yen=cap,
            enabled=enabled,
            new_arrival_count=0,
            created_at=NOW,
        )
        await self.repos.keyword_favorites.add(favorite, seen)
        return favorite

    async def notes(self) -> list[Notification]:
        return await self.repos.notifications.list_all()

    def results(self) -> list[KeywordResult]:
        return self.memory.list()

    async def quiet_writes(self) -> int:
        """ハートビートを記録済みにして、今の書き込み件数を返す（以降の書き込みを数えるため）。"""
        await self.repos.settings.record_tick(NOW)
        return self.repos.writes.count
