from __future__ import annotations

import asyncio

import pytest

from app.upstream.native_billing import NativeBillingTracker


def make_tracker(totals: list[dict | None], seen: list[tuple[str, int, float]]):
    calls = list(totals)

    async def fetch(token: str, session_id: str):
        return calls.pop(0) if calls else None

    tracker = NativeBillingTracker(
        fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits)
        ),
        poll_interval=999,
    )
    return tracker


def test_before_settles_previous_round() -> None:
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [{"input_tokens": 100, "cached_tokens": 80, "credits": 0.1}], seen
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await tracker.before("session", "token", "r2")
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.1)]


def test_settlement_splits_credits_by_cost_weight() -> None:
    """积分按各轮折算出的权重分摊，而不是只按输入 token 平均分。"""
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [None, {"input_tokens": 200, "cached_tokens": 0, "credits": 1.0}], seen
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100, cost_weight=100.0)
        await tracker.before("session", "token", "r2")
        await tracker.after("session", "r2", 100, cost_weight=300.0)
        await tracker.before("session", "token", "r3")
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 0, 0.25), ("r2", 0, 0.75)]


def test_settlement_falls_back_to_prompt_weight() -> None:
    """没有折算权重时，仍按输入 token 平均分。"""
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [None, {"input_tokens": 300, "cached_tokens": 0, "credits": 0.9}], seen
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await tracker.before("session", "token", "r2")
        await tracker.after("session", "r2", 200)
        await tracker.before("session", "token", "r3")
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 0, 0.3), ("r2", 0, 0.6)]


def test_before_does_not_wait_for_slow_bill() -> None:
    """账单接口慢时 before() 不等它：结算查询与上游请求并行，旧轮次照常结算。"""

    seen: list[tuple[str, int, float]] = []
    started = asyncio.Event()

    async def slow_fetch(token: str, session_id: str):
        started.set()
        await asyncio.sleep(0.5)
        return {"input_tokens": 100, "cached_tokens": 80, "credits": 0.1}

    tracker = NativeBillingTracker(
        slow_fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits)
        ),
        poll_interval=999,
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        await tracker.before("session", "token", "r2")
        assert loop.time() - started_at < 0.2
        await asyncio.sleep(0)
        assert started.is_set()
        await tracker.after("session", "r2", 50)
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.1)]


def test_unsettled_rounds_are_apportioned() -> None:
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [
            {"input_tokens": 50, "cached_tokens": 0, "credits": 0.0},
            {
                "input_tokens": 250,
                "cached_tokens": 200,
                "credits": 0.2,
            },
        ],
        seen,
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await tracker.before("session", "token", "r2")
        await tracker.after("session", "r2", 150)
        await tracker.before("session", "token", "r3")
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.08), ("r2", 120, 0.12)]


def test_settle_uses_reported_prompt_for_cached_tokens() -> None:
    """V5 多轮请求：积分按各轮输入之和分摊，缓存按单轮 prompt 折算。"""
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [{"input_tokens": 400, "cached_tokens": 360, "credits": 0.4}], seen
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 400, reported_prompt=200)
        await tracker.before("session", "token", "r2")
        await tracker.close()

    asyncio.run(run())
    # 两轮输入之和 400 用于权重，缓存按单轮 200 × 0.9 = 180（不能写成 360）
    assert seen == [("r1", 180, 0.4)]


def test_poll_settles_without_next_request() -> None:
    seen: list[tuple[str, int, float]] = []
    tracker = NativeBillingTracker(
        _poll_fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits)
        ),
        poll_interval=0.01,
        settle_grace=0.01,
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await asyncio.sleep(0.08)
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.1)]


def test_poll_uses_longer_timeout_for_slow_settlement() -> None:
    """大上下文的账单要几秒才出来，后台轮询不能被首字那种短超时掐掉。"""

    seen: list[tuple[str, int, float]] = []

    async def slow_fetch(token: str, session_id: str):
        await asyncio.sleep(0.6)
        return {"input_tokens": 100, "cached_tokens": 80, "credits": 0.1}

    tracker = NativeBillingTracker(
        slow_fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits)
        ),
        poll_interval=0.01,
        settle_grace=0.01,
        fetch_timeout=0.1,
        poll_fetch_timeout=2.0,
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await asyncio.sleep(1.2)
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.1)]


def test_timeout_falls_back_to_estimate() -> None:
    """上游一直不给增量时，按估算值落账并标记 estimated；估算要拿到本轮的输出 token。"""

    seen: list[tuple[str, int, float, bool]] = []

    async def flat_fetch(token: str, session_id: str):
        return {"input_tokens": 0, "cached_tokens": 0, "credits": 0.0}

    tracker = NativeBillingTracker(
        flat_fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits, estimated)
        ),
        poll_interval=0.01,
        poll_timeout=0.05,
        estimate=lambda account_id, prompt, model, **extra: (
            int(prompt * 0.9),
            round((prompt + 10 * int(extra.get("completion_tokens") or 0)) * 0.001, 4),
        ),
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1", "account-1")
        await tracker.after("session", "r1", 1000, completion_tokens=50)
        await asyncio.sleep(0.2)
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 900, 1.5, True)]


_calls = 0


async def _poll_fetch(token: str, session_id: str):
    global _calls
    _calls += 1
    if _calls == 1:
        return None
    return {"input_tokens": 100, "cached_tokens": 80, "credits": 0.1}


def test_failed_round_does_not_block_settlement() -> None:
    seen: list[tuple[str, int, float]] = []
    tracker = make_tracker(
        [{"input_tokens": 100, "cached_tokens": 80, "credits": 0.1}], seen
    )

    async def run() -> None:
        await tracker.before("session", "token", "failed")
        await tracker.before("session", "token", "r1")
        await tracker.after("session", "r1", 100)
        await tracker.before("session", "token", "r2")
        await tracker.close()

    asyncio.run(run())
    assert seen == [("r1", 80, 0.1)]


def test_billing_defaults_and_poll_interval_follow_settings() -> None:
    from app.config import Config

    assert Config.__dataclass_fields__["billing_window_seconds"].default == 60
    assert Config.__dataclass_fields__["billing_scan_seconds"].default == 5
    tracker = NativeBillingTracker(
        _poll_fetch,
        lambda request_id, cached, credits, estimated=False: None,
    )
    assert tracker.poll_interval == 5.0
    assert tracker.poll_timeout == 60.0


def test_poll_interval_provider_queries_upstream_until_window() -> None:
    """每 N 秒查一次上游；窗口内一直没账单就按估算落账。"""

    calls = 0
    seen: list[tuple[str, int, float, bool]] = []

    async def fetch(token: str, session_id: str):
        nonlocal calls
        calls += 1
        return {"input_tokens": 0, "cached_tokens": 0, "credits": 0.0}

    tracker = NativeBillingTracker(
        fetch,
        lambda request_id, cached, credits, estimated=False: seen.append(
            (request_id, cached, credits, estimated)
        ),
        poll_interval=999,
        poll_timeout=999,
        settle_grace=999,
        poll_interval_provider=lambda: 0.01,
        timeout_provider=lambda: 0.08,
        estimate=lambda account_id, prompt, model, **kwargs: (int(prompt * 0.9), 1.0),
    )

    async def run() -> None:
        await tracker.before("session", "token", "r1", "account-1", "model-1")
        await tracker.after("session", "r1", 1000)
        await asyncio.sleep(0.25)
        await tracker.close()

    asyncio.run(run())
    assert calls >= 2
    assert seen == [("r1", 900, 1.0, True)]
