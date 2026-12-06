from datetime import datetime, time, timedelta, timezone

JST = timezone(timedelta(hours=9), "JST")  # 日本にサマータイムは無いため、固定のオフセットで足りる
NIGHTLY_AT = time(21, 0)
# 21時は混雑（503）が前提。少し前にログインしておき、21時の直前から 200ms ごとに検索を投げる
PRELOGIN_AT = time(20, 59)
BURST_START = time(20, 59, 59, 500_000)
BURST_END = time(21, 5)
BURST_INTERVAL_SECONDS = 0.2


def next_nightly(now: datetime) -> datetime:
    """次の毎晩21時（JST）。ちょうど21時のときは翌日。"""
    local = now.astimezone(JST)
    candidate = datetime.combine(local.date(), NIGHTLY_AT, tzinfo=JST)
    return candidate if candidate > local else candidate + timedelta(days=1)
