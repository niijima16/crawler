from datetime import UTC, datetime, timedelta

from spider.application.keyword_results import KeywordMemory
from spider.domain.keyword_favorite import KeywordResult

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def _result(rid: str, seconds: int) -> KeywordResult:
    return KeywordResult(
        id=rid,
        favorite_id="k1",
        kind="handoff_failed",
        message=f"m{rid}",
        created_at=T0 + timedelta(seconds=seconds),
        product_id=1,
        payment_method="8",
        handoff=None,
    )


def test_a_product_is_claimed_only_once_per_favorite() -> None:
    memory = KeywordMemory()

    assert memory.claim("k1", 100)
    assert not memory.claim("k1", 100)
    assert memory.claim("k1", 200)
    assert memory.claim("k2", 100)  # お気に入りごとに別


def test_a_released_product_can_be_claimed_again() -> None:
    memory = KeywordMemory()
    memory.claim("k1", 100)
    memory.claim("k1", 200)

    memory.release("k1", 100)

    assert memory.claim("k1", 100)
    assert not memory.claim("k1", 200)  # ほかは残る


def test_results_are_listed_newest_first() -> None:
    memory = KeywordMemory()
    memory.add(_result("r1", 1))
    memory.add(_result("r2", 2))

    assert [r.id for r in memory.list()] == ["r2", "r1"]


def test_only_the_latest_50_results_are_kept() -> None:
    memory = KeywordMemory()
    for i in range(60):
        memory.add(_result(f"r{i}", i))

    listed = memory.list()
    assert len(listed) == 50
    assert listed[0].id == "r59" and listed[-1].id == "r10"
