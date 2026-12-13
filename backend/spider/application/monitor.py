import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from functools import partial
from typing import Any, NamedTuple

from spider.application.keyword_results import KeywordMemory
from spider.application.ports import (
    AccountRepository,
    Clock,
    ConfirmPageAssistant,
    FavoriteRepository,
    KeywordFavoriteRepository,
    LoginFailed,
    NotificationRepository,
    NotPurchasable,
    PaymentMethodUnavailable,
    PreviewTimeout,
    SecretBox,
    SecretBoxError,
    SettingsRepository,
    SiteClient,
    UnsupportedPaymentMethod,
    UpstreamError,
)
from spider.application.preview import (
    AUTO_HANDOFF_DEADLINE_SECONDS,
    AUTO_HANDOFF_MAX_DELAY_SECONDS,
    CheckoutParsers,
    PreviewConfig,
    assist_quietly,
    store_pickup_preview,
)
from spider.application.products import search_in_stock
from spider.application.retry import (
    PreviewRuntime,
    backoff_delay,
    fixed_delay,
    jitter_delay,
    retrying,
)
from spider.application.schedule import BURST_INTERVAL_SECONDS
from spider.application.use_cases import SITE, ProductNotFound
from spider.domain.account import Notification, NotificationKind
from spider.domain.favorite import Favorite, FavoriteState
from spider.domain.keyword_favorite import KeywordFavorite, KeywordResult, KeywordResultKind
from spider.domain.product import Handoff, OrderResult, ProductSummary

HEARTBEAT_INTERVAL_SECONDS = 300

log = logging.getLogger(__name__)


class SessionPool:
    """アカウントごとのログイン済みセッション（メモリだけ）。

    本数は普段1本、20:59〜21:05 は事前ログインの本数。
    """

    def __init__(self) -> None:
        self._by_account: dict[str, list[SiteClient]] = {}
        self.size = 1
        self.lock = asyncio.Lock()  # 確認と補充を重ねない（本数を超えないように）

    def add(self, account_id: str, client: SiteClient) -> None:
        self._by_account.setdefault(account_id, []).append(client)

    def take(self, account_id: str, count: int | None = None) -> list[SiteClient]:
        """そのアカウントのセッションを最大 count 本（省略時は全部）取り出す（プールから外す）。"""
        clients = self._by_account.pop(account_id, [])
        taken = clients if count is None else clients[:count]
        if rest := clients[len(taken) :]:
            self._by_account[account_id] = rest
        return taken

    def accounts(self) -> set[str]:
        return set(self._by_account)


class MonitorDeps(NamedTuple):
    favorites: FavoriteRepository
    accounts: AccountRepository
    notifications: NotificationRepository
    settings: SettingsRepository
    secret_box: SecretBox
    clock: Clock
    client_factory: Callable[[], SiteClient]
    extract_product_page: Callable[[str, int], ProductSummary]
    checkout_parsers: CheckoutParsers
    runtime: PreviewRuntime
    preview_config: PreviewConfig
    tick_deadline_seconds: float
    stale_purchasing_seconds: float
    nightly_parallelism: int
    nightly_retry_interval_seconds: float
    prelogin_sessions: int  # 20:59 に用意する本数（21時のキーワードの競争もこの本数）
    keyword_favorites: KeywordFavoriteRepository
    extract_search_results: Callable[[str, set[int]], list[ProductSummary]]
    extract_product_ids: Callable[[str], set[int]]
    extract_category_ids: Callable[[str], set[int]]
    new_id: Callable[[], str]
    consent_assistant: ConfirmPageAssistant | None
    spawn: Callable[[Coroutine[Any, Any, None]], None]  # 待たずにバックグラウンドで動かす
    sessions: SessionPool
    keyword_memory: KeywordMemory  # キーワード監視の処理済み・結果（DB には書かない）


async def check_tick(deps: MonitorDeps) -> bool:
    """1分ごとの監視。1セッション・短い制限時間でする。画面には出さない。

    True なら、すぐにもう一度監視する（新着候補のジャンルを確かめられなかった）。
    """
    return await _run(deps, nightly=False)


async def nightly_check(deps: MonitorDeps) -> bool:
    """毎晩21時（JST）の商品お気に入りの確認。混雑に備え、リトライと複数セッションの競争でする。

    キーワードお気に入りは、21時の連射（burst_search）が受け持つ。
    """
    return await _run(deps, nightly=True)


async def _run(deps: MonitorDeps, *, nightly: bool) -> bool:
    now = deps.clock.now()
    await _heartbeat(deps, now)
    active = await deps.favorites.list_active()
    # 取り残しの回収は、マスタースイッチに関係なく行う（注文が送られた可能性があり、必ず知らせる）
    for favorite in active:
        if favorite.state == "purchasing":
            await _expire_if_stale(deps, favorite, now)
    if not await deps.settings.auto_purchase_enabled():
        return False  # OFF の間は、商品ページの確認もも検知もしない（検知のみでは何も残らないため）
    watching = [f for f in active if f.state == "watching"]
    if watching:
        client = deps.client_factory()
        try:
            for favorite in watching:
                await _check_favorite(deps, client, favorite, nightly)
        finally:
            await client.aclose()
    if nightly:
        return False
    return await _check_keyword_favorites(deps)


async def _heartbeat(deps: MonitorDeps, now: datetime) -> None:
    last = await deps.settings.last_tick_at()
    if last is None or now - last >= timedelta(seconds=HEARTBEAT_INTERVAL_SECONDS):
        await deps.settings.record_tick(now)


async def _move(
    deps: MonitorDeps,
    favorite: Favorite,
    current: FavoriteState,
    target: FavoriteState,
    version: int,
) -> bool:
    return await deps.favorites.transition(favorite.id, current, target, version, deps.clock.now())


async def _notify(
    deps: MonitorDeps, favorite: Favorite, kind: NotificationKind, message: str
) -> None:
    await deps.notifications.add(
        Notification(
            id=deps.new_id(),
            favorite_id=favorite.id,
            kind=kind,
            message=message,
            created_at=deps.clock.now(),
            read=False,
        )
    )


async def _expire_if_stale(deps: MonitorDeps, favorite: Favorite, now: datetime) -> None:
    """処理中のまま止まったもの。再はせず、履歴の確認を促す。"""
    if now - favorite.state_changed_at <= timedelta(seconds=deps.stale_purchasing_seconds):
        return
    if await _move(deps, favorite, "purchasing", "unknown", favorite.state_version):
        await _notify(
            deps,
            favorite,
            "unknown",
            f"処理が途中で止まりました。履歴を確認してください"
            f"（自動では再しません）: {favorite.product_name}",
        )


async def _stop_with_notice(
    deps: MonitorDeps, favorite: Favorite, kind: NotificationKind, message: str
) -> None:
    """監視中のお気に入りを止めて通知する（遷移に成功した実行だけが通知する）。"""
    if await _move(deps, favorite, "watching", "stopped", favorite.state_version):
        await _notify(deps, favorite, kind, message)


async def _check_favorite(
    deps: MonitorDeps, client: SiteClient, favorite: Favorite, nightly: bool
) -> None:
    try:
        page = await client.get(f"{SITE}/product/{favorite.product_id}")
        summary = deps.extract_product_page(page, favorite.product_id)
    except UpstreamError:
        return  # 一時的なエラーは、書き込みも通知もせず次の回に任せる
    except ProductNotFound:
        await _stop_with_notice(
            deps,
            favorite,
            "rejected",
            f"商品が見つからないため、監視を停止しました: {favorite.product_name}",
        )
        return
    if not summary.in_stock:
        return

    if not deps.preview_config.allow_order_submit:
        await _stop_with_notice(
            deps,
            favorite,
            "submit_disabled",
            f"可能になりましたが、注文確定が無効のためせず、監視を停止しました"
            f": {favorite.product_name}",
        )
        return
    cap = favorite.price_cap_yen
    if cap is not None and summary.price_yen > cap:
        await _stop_with_notice(
            deps,
            favorite,
            "skipped_price_cap",
            f"価格 {summary.price_yen:,}円が上限 {cap:,}円を超えているためせず、"
            f"監視を停止しました: {favorite.product_name}",
        )
        return
    # 条件付き遷移に成功した実行だけがする（毎分の監視と21時が重なっても1回）
    if not await _move(deps, favorite, "watching", "purchasing", favorite.state_version):
        return
    await _purchase(deps, favorite, favorite.state_version + 1, nightly)


async def _stop_account(deps: MonitorDeps, favorite: Favorite, version: int, label: str) -> None:
    """ロック防止のため、そのアカウントのお気に入りをすべて止める。"""
    await _move(deps, favorite, "purchasing", "stopped", version)
    stopped = 1
    for other in await deps.favorites.list_all(favorite.account_id):
        if other.id != favorite.id and other.state == "watching":
            if await _move(deps, other, "watching", "stopped", other.state_version):
                stopped += 1
    await _notify(
        deps,
        favorite,
        "account_stopped",
        f"{label}のログインに失敗したため、監視を停止しました（{stopped}件）。"
        "パスワードを確認して、アカウントを再登録してください。",
    )


async def _purchase(deps: MonitorDeps, favorite: Favorite, version: int, nightly: bool) -> None:
    found = await deps.accounts.get_with_secret(favorite.account_id)
    if found is None:
        await _stop_account(deps, favorite, version, f"アカウント（{favorite.account_id}）の")
        return
    account, encrypted = found
    try:
        password = deps.secret_box.decrypt(encrypted)
    except SecretBoxError:
        await _stop_account(deps, favorite, version, f"{account.label}の資格情報を復号できず、")
        return

    config = deps.preview_config
    if nightly:
        config = config._replace(parallelism=deps.nightly_parallelism)
        retry_delay = fixed_delay(deps.nightly_retry_interval_seconds)
    else:
        config = config._replace(parallelism=1, deadline_seconds=deps.tick_deadline_seconds)
        retry_delay = backoff_delay
    try:
        result = await store_pickup_preview(
            client_factory=deps.client_factory,
            parsers=deps.checkout_parsers,
            config=config,
            runtime=deps.runtime,
            email=account.email,
            password=password,
            product_id=favorite.product_id,
            payment_method_id=favorite.payment_method,
            submit_order=True,
            retry_delay=retry_delay,
        )
    except LoginFailed:
        await _stop_account(deps, favorite, version, f"{account.label}の")
        return
    except (PreviewTimeout, UpstreamError, NotPurchasable):
        await _move(deps, favorite, "purchasing", "watching", version)  # 次の監視で再試行
        return
    except (PaymentMethodUnavailable, UnsupportedPaymentMethod, ProductNotFound):
        await _move(deps, favorite, "purchasing", "stopped", version)
        await _notify(
            deps,
            favorite,
            "rejected",
            f"支払方法が選べない、または商品が見つからないため、監視を停止しました"
            f": {favorite.product_name}",
        )
        return
    except Exception:
        # 想定外の失敗は、注文が送られた可能性を否定できないため、再せず unknown にする
        await _move(deps, favorite, "purchasing", "unknown", version)
        await _notify(
            deps,
            favorite,
            "unknown",
            f"処理で想定外のエラーが起きました。履歴を確認してください"
            f"（自動では再しません）: {favorite.product_name}",
        )
        return
    await _record(deps, favorite, version, result.order)


async def _record(
    deps: MonitorDeps, favorite: Favorite, version: int, order: OrderResult | None
) -> None:
    # 注文の結果は、状態の更新に失敗しても（実行中にお気に入りが削除されたなど）必ず通知する。
    # 注文が送られた事実をユーザーに伝えることが目的で、通知を状態の更新の成否に結び付けない。
    name = favorite.product_name
    if order is not None and order.status == "submitted":
        await _move(deps, favorite, "purchasing", "purchased", version)
        await _notify(
            deps, favorite, "purchased", f"注文が確定しました（受注番号 {order.order_id}）: {name}"
        )
    elif order is not None and order.status == "rejected":
        if order.reason == "history_unavailable":
            await _move(deps, favorite, "purchasing", "watching", version)  # 注文は送っていない
            return
        await _move(deps, favorite, "purchasing", "rejected", version)
        reason = (
            "サイトの reCAPTCHA により注文は受理されませんでした（注文は作られていません）"
            if order.reason == "recaptcha"
            else "注文は受理されませんでした（注文は作られていません）"
        )
        await _notify(deps, favorite, "rejected", f"{reason}: {name}")
    else:
        await _move(deps, favorite, "purchasing", "unknown", version)
        await _notify(
            deps,
            favorite,
            "unknown",
            f"注文の成否が不明です。履歴を確認してください（自動では再しません）: {name}",
        )


def _every_burst_interval(attempt: int, rng: Callable[[], float]) -> float:
    """21時のやり直しの間隔（200ms。伸ばさない）。"""
    return BURST_INTERVAL_SECONDS


async def _search(
    deps: MonitorDeps, client: SiteClient, favorite: KeywordFavorite
) -> list[ProductSummary]:
    return await search_in_stock(
        client,
        favorite.keyword,
        deps.extract_search_results,
        deps.extract_product_ids,
        favorite.category_id,
    )


async def _check_keyword_favorites(deps: MonitorDeps) -> bool:
    """キーワードお気に入りの新着を見つけ、確認画面まで進める処理をバックグラウンドで始める。

    確かめられなかった新着候補があれば True（すぐに監視をやり直す）を返す。
    """
    retry = False
    for favorite in await deps.keyword_favorites.list_enabled():
        client = deps.client_factory()
        try:
            try:
                results = await retrying(
                    partial(_search, deps, client, favorite),
                    runtime=deps.runtime,
                    deadline_at=deps.runtime.now() + deps.tick_deadline_seconds,
                )
            except PreviewTimeout:
                continue  # 一時的なエラーは、seen を更新せず次回に任せる
            for product in results:
                if await _take(deps, client, favorite, product, nightly=False):
                    retry = True
                    break  # 残りの候補もやり直しで確かめる（まだ claim していない）
        finally:
            await client.aclose()
    return retry


async def burst_search(deps: MonitorDeps) -> None:
    """21時の連射の1回分。お気に入りごとに新しいセッションで1回だけ検索する。

    503 はやり直さない（200ms 後の次の連射がやり直しになる）。
    """
    if not await deps.settings.auto_purchase_enabled():
        return
    favorites = await deps.keyword_favorites.list_enabled()
    await asyncio.gather(*(_burst_one(deps, favorite) for favorite in favorites))


async def _burst_one(deps: MonitorDeps, favorite: KeywordFavorite) -> None:
    client = deps.client_factory()
    try:
        try:
            results = await _search(deps, client, favorite)
        except UpstreamError:
            return
        for product in results:
            if await _take(deps, client, favorite, product, nightly=True):
                return
    finally:
        await client.aclose()


async def _take(
    deps: MonitorDeps,
    client: SiteClient,
    favorite: KeywordFavorite,
    product: ProductSummary,
    *,
    nightly: bool,
) -> bool:
    """在庫ありの新着候補を確かめ、確認画面まで進める処理を投げる（待たない）。

    サイトはキーワード付きの検索でジャンルを無視するため、商品ページのパンくずでジャンルを
    確かめる。確かめられなかったら seen から外して True を返す。
    """
    if not deps.keyword_memory.claim(favorite.id, product.product_id):
        return False  # すでに処理済み
    deadline = deps.preview_config.deadline_seconds if nightly else deps.tick_deadline_seconds
    try:
        page = await retrying(
            partial(client.get, f"{SITE}/product/{product.product_id}"),
            runtime=deps.runtime,
            deadline_at=deps.runtime.now() + deadline,
            delay=_every_burst_interval if nightly else backoff_delay,
        )
    except PreviewTimeout:
        deps.keyword_memory.release(favorite.id, product.product_id)
        return True
    except ProductNotFound:
        return False
    if favorite.category_id not in deps.extract_category_ids(page):
        return False  # 別ジャンルの同名商品（seen には残し、開き直さない）
    cap = favorite.price_cap_yen
    if cap is not None and product.price_yen > cap:
        _record_result(
            deps,
            favorite,
            "skipped_price_cap",
            f"新着が価格上限を超えているためスキップ: {product.name}"
            f"（{product.price_yen:,}円 > 上限 {cap:,}円）",
            product,
        )
        return False
    deps.spawn(_advance(deps, favorite, product, nightly=nightly))
    return False


class _AccountUnavailable(Exception):
    """アカウントが無い、または資格情報を復号できない。"""


def _failure_reason(error: Exception) -> str:
    if isinstance(error, NotPurchasable):
        return "売り切れ"
    if isinstance(error, PreviewTimeout):
        return "混雑で時間切れ"
    if isinstance(error, LoginFailed):
        return "ログインに失敗"
    if isinstance(error, PaymentMethodUnavailable | UnsupportedPaymentMethod):
        return "支払方法が選べない"
    if isinstance(error, ProductNotFound):
        return "商品が見つからない"
    if isinstance(error, _AccountUnavailable):
        return "アカウントの資格情報を読めない"
    if isinstance(error, UpstreamError):
        return "サイトのエラー"
    return "想定外のエラー"


async def _advance(
    deps: MonitorDeps, favorite: KeywordFavorite, product: ProductSummary, *, nightly: bool
) -> None:
    """新着を確認画面まで進め、同意チェックの補助を始めてから、成否を通知する。"""
    label = f"{product.name}（{product.price_yen:,}円）"
    try:
        handoff = await _reach_confirmation(deps, favorite, product, nightly)
    except Exception as error:  # noqa: BLE001 - 何が起きても成否を知らせる
        if not isinstance(error, (NotPurchasable, PreviewTimeout, LoginFailed)):
            log.exception("確認画面まで進められなかった")
        _record_result(
            deps,
            favorite,
            "handoff_failed",
            f"確認画面まで進められませんでした（{_failure_reason(error)}）: {label}",
            product,
        )
        return
    # 拡張がタブを開く前に補助を始め、今あるタブを記録させておく（画面が拡張に渡すのは通知の後）
    if deps.consent_assistant is not None:
        deps.spawn(assist_quietly(deps.consent_assistant, handoff.confirm_url))
    _record_result(
        deps, favorite, "handoff_ready", f"確認画面まで進めました: {label}", product, handoff
    )


async def _reach_confirmation(
    deps: MonitorDeps, favorite: KeywordFavorite, product: ProductSummary, nightly: bool
) -> Handoff:
    found = await deps.accounts.get_with_secret(favorite.account_id)
    if found is None:
        raise _AccountUnavailable
    account, encrypted = found
    try:
        password = deps.secret_box.decrypt(encrypted)
    except SecretBoxError:
        raise _AccountUnavailable from None
    config = deps.preview_config._replace(deadline_seconds=AUTO_HANDOFF_DEADLINE_SECONDS)
    retry_delay: Callable[[int, Callable[[], float]], float]
    if nightly:
        config = config._replace(parallelism=deps.prelogin_sessions)
        retry_delay = _every_burst_interval
    else:
        config = config._replace(parallelism=1)
        retry_delay = jitter_delay(AUTO_HANDOFF_MAX_DELAY_SECONDS)
    prelogged = deps.sessions.take(favorite.account_id, config.parallelism)
    deps.spawn(_keep_sessions(deps, check=False))  # 使った分を、待たずに補う
    result = await store_pickup_preview(
        client_factory=deps.client_factory,
        parsers=deps.checkout_parsers,
        config=config,
        runtime=deps.runtime,
        email=account.email,
        password=password,
        product_id=product.product_id,
        payment_method_id=favorite.payment_method,
        submit_order=False,
        handoff=True,
        retry_delay=retry_delay,
        prelogged=prelogged,
    )
    assert result.handoff is not None  # handoff=True なので必ず入る
    return result.handoff


async def check_sessions(deps: MonitorDeps) -> None:
    """起動時と2時間ごとに、ログイン済みのセッションを確かめ、切れたものを作り直す。"""
    await _keep_sessions(deps, check=True)


async def prepare_sessions(deps: MonitorDeps) -> None:
    """21時の少し前に強制で確かめ、事前ログインの本数まで増やす。"""
    deps.sessions.size = deps.prelogin_sessions
    await _keep_sessions(deps, check=True)


async def close_sessions(deps: MonitorDeps) -> None:
    """21時の連射が終わったら、アカウントごとに1本だけ残して閉じる（普段の本数に戻す）。"""
    pool = deps.sessions
    async with pool.lock:
        pool.size = 1
        for account_id in pool.accounts():
            kept, *extra = pool.take(account_id)
            pool.add(account_id, kept)
            for client in extra:
                await client.aclose()


async def _keep_sessions(deps: MonitorDeps, *, check: bool) -> None:
    """有効なキーワードお気に入りのアカウントごとに、今の本数のログイン済みセッションを保つ。

    check: 今あるセッションのログイン状態を確かめる。
    補充のときは確かめず、足りない分だけログインする。
    """
    pool = deps.sessions
    async with pool.lock:
        account_ids: set[str] = set()
        if await deps.settings.auto_purchase_enabled():
            account_ids = {f.account_id for f in await deps.keyword_favorites.list_enabled()}
        for account_id in pool.accounts() - account_ids:
            for client in pool.take(account_id):
                await client.aclose()
        await asyncio.gather(*(_keep_account(deps, a, check) for a in account_ids))


async def _keep_account(deps: MonitorDeps, account_id: str, check: bool) -> None:
    sessions = deps.sessions.take(account_id)
    if check:
        alive = await asyncio.gather(*(_still_logged_in(c) for c in sessions))
        for client, ok in zip(sessions, alive, strict=True):
            if not ok:
                await client.aclose()
        sessions = [c for c, ok in zip(sessions, alive, strict=True) if ok]
    for client in sessions:
        deps.sessions.add(account_id, client)
    if (missing := deps.sessions.size - len(sessions)) > 0:
        await _prepare_account(deps, account_id, missing)


async def _still_logged_in(client: SiteClient) -> bool:
    try:
        return await client.is_logged_in()
    except UpstreamError:
        return True  # 混雑などで確かめられない。切れたとは見なさない


async def _prepare_account(deps: MonitorDeps, account_id: str, count: int) -> None:
    found = await deps.accounts.get_with_secret(account_id)
    if found is None:
        return
    account, encrypted = found
    try:
        password = deps.secret_box.decrypt(encrypted)
    except SecretBoxError:
        return

    async def login() -> None:
        client = deps.client_factory()
        try:
            await retrying(
                partial(client.login, account.email, password),
                runtime=deps.runtime,
                deadline_at=deps.runtime.now() + deps.preview_config.deadline_seconds,
                delay=_every_burst_interval,
            )
        except (LoginFailed, PreviewTimeout):
            await client.aclose()  # 進めるときに、ログインからやり直す
            return
        deps.sessions.add(account_id, client)

    await asyncio.gather(*(login() for _ in range(count)))


def _record_result(
    deps: MonitorDeps,
    favorite: KeywordFavorite,
    kind: KeywordResultKind,
    message: str,
    product: ProductSummary,
    handoff: Handoff | None = None,
) -> None:
    deps.keyword_memory.add(
        KeywordResult(
            id=deps.new_id(),
            favorite_id=favorite.id,
            kind=kind,
            message=message,
            created_at=deps.clock.now(),
            product_id=product.product_id,
            payment_method=favorite.payment_method,
            handoff=handoff,
        )
    )
