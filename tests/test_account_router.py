from __future__ import annotations

import time

from app.accounts.models import build_device
from app.accounts.router import AccountRouter
from app.accounts.store import (
    AccountStore,
    STATUS_ACTIVE,
    STATUS_COOLDOWN,
    STATUS_RELOGIN,
)
from app.db import Database
from app.security import SecretBox
from tests.conftest import make_jwt


def make_store(tmp_path) -> tuple[AccountStore, str, str]:
    db = Database(tmp_path / "router.db")
    db.migrate()
    store = AccountStore(db, SecretBox(b"r" * 32), default_concurrency=2)
    first, _ = store.add_manual(
        token=make_jwt({"data": {"id": "user-1"}, "exp": 4102444800}),
        user_id="user-1",
        refresh_token="r1",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    second, _ = store.add_manual(
        token=make_jwt({"data": {"id": "user-2"}, "exp": 4102444800}),
        user_id="user-2",
        refresh_token="r2",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    return store, first.id, second.id


def test_router_rotates_new_conversations_and_keeps_affinity(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)

    chosen = [router.choose().id, router.choose().id]
    assert set(chosen) == {first, second}

    router.bind("conv-1", first)
    assert router.affinity("conv-1") == first
    assert router.choose(preferred=router.affinity("conv-1")).id == first

    # Affinity survives a new router instance (DB-backed).
    restarted = AccountRouter(store, affinity_ttl=3600, cooldown=60)
    assert restarted.affinity("conv-1") == first
    assert restarted.choose(preferred=first).id == first


def test_router_rotates_each_scope_on_its_own_cursor(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    third, _ = store.add_manual(
        token=make_jwt({"data": {"id": "user-3"}, "exp": 4102444800}),
        user_id="user-3",
        refresh_token="r3",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    store.set_pool(first, "pool-a")
    store.set_pool(second, "pool-a")
    store.set_pool(third.id, "pool-b")
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)
    assert store.pool_account_ids("pool-a") == {first, second}
    assert store.pool_account_ids("pool-b") == {third.id}
    assert store.pool_account_ids("") == set()

    # 两个池各自轮转：另一个池的选号不会拨动这一池的顺序
    assert router.choose(allowed=[first, second]).id == first
    assert router.choose(allowed=[third.id]).id == third.id
    assert router.choose(allowed=[first, second]).id == second
    # 不限定时仍是全体账号一起轮转
    assert router.choose().id == first

    # 移出池 = 未分组
    store.set_pool(second, "")
    assert store.pool_account_ids("pool-a") == {first}
    assert store.clear_pool("pool-a") == 1
    assert store.pool_account_ids("pool-a") == set()


def test_router_marks_failures_and_skips_cooldown(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)
    first_record = store.get(first)
    second_record = store.get(second)
    assert first_record and second_record

    router.acquire(first)
    assert router.inflight(first) == 1
    router.release(first)
    assert router.inflight(first) == 0

    router.mark_failure(first_record, 429, "rate limited")
    assert store.get(first).status == STATUS_COOLDOWN
    assert router.choose().id == second

    router.mark_failure(second_record, 401, "expired")
    assert store.get(second).status == STATUS_RELOGIN
    assert router.choose() is None


def test_cooldown_reason_carries_status_code(tmp_path) -> None:
    """冷却原因要带状态码：账号页靠它显示「冷却（429）」。"""

    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)

    router.mark_failure(store.get(first), 429, "rate limited")
    assert store.get(first).status == STATUS_COOLDOWN
    assert store.get(first).status_reason == "HTTP 429 rate limited"

    # 上游文案里已经带了 HTTP 码，不再重复拼一个
    router.mark_failure(store.get(second), 502, "native HTTP 502: boom")
    assert store.get(second).status_reason == "native HTTP 502: boom"



def test_router_recovers_expired_cooldown(tmp_path) -> None:
    store, first, _second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)
    store.set_status(
        first,
        STATUS_COOLDOWN,
        "rate limited",
        cooldown_until=int(time.time()) - 1,
        actor="test",
    )
    chosen = router.choose()
    assert chosen is not None and chosen.id == first
    assert store.get(first).status == STATUS_ACTIVE


def test_router_skips_accounts_below_min_credits(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60, min_credits=100)
    now = int(time.time())

    # 还没刷新过积分的账号不受闸值限制，避免新导入账号被挡在门外
    assert {router.choose().id for _ in range(4)} == {first, second}

    with store.db.tx() as conn:
        conn.execute(
            "INSERT INTO credit_balance(account_id, balance, updated_at) "
            "VALUES(?,?,?)",
            (first, 40, now),
        )
        conn.execute(
            "INSERT INTO credit_balance(account_id, balance, updated_at) "
            "VALUES(?,?,?)",
            (second, 500, now),
        )
    # 低于闸值的账号不再参与选号
    assert [router.choose().id for _ in range(4)] == [second] * 4

    # 两个都低于闸值：没有可用账号，请求直接失败
    with store.db.tx() as conn:
        conn.execute(
            "UPDATE credit_balance SET balance = 10 WHERE account_id = ?",
            (second,),
        )
    assert router.active() == []
    assert router.choose() is None


def test_router_drops_stickiness_when_balance_exhausted(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60, min_credits=100)
    now = int(time.time())
    with store.db.tx() as conn:
        for account_id in (first, second):
            conn.execute(
                "INSERT INTO credit_balance(account_id, balance, updated_at) "
                "VALUES(?,?,?)",
                (account_id, 500, now),
            )
    router.bind("conv-1", first)
    assert router.affinity_or_rotate("conv-1") == first

    # 上游报额度不足后有效余额为 0：不再粘在这个账号上，选号也跳过它
    store.mark_credits_spent(first)
    assert store.account_credit_balance(first) == 0
    assert router.affinity_or_rotate("conv-1") is None
    assert [router.choose().id for _ in range(3)] == [second] * 3


def test_router_orders_expiry_then_credits_then_load(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    third, _ = store.add_manual(
        token=make_jwt({"data": {"id": "user-3"}, "exp": 4102444800}),
        user_id="user-3",
        refresh_token="r3",
        token_expires_at=int(time.time()) + 86400,
        device=build_device(),
    )
    now = int(time.time())
    with store.db.tx() as conn:
        for account_id, balance in ((first, 500), (second, 900), (third.id, 300)):
            conn.execute(
                "INSERT INTO credit_balance(account_id, balance, updated_at) "
                "VALUES(?,?,?)",
                (account_id, balance, now),
            )
        # second 两天后到期、third 一天后到期；first 没有临期积分
        conn.execute(
            "INSERT INTO credit_packs(account_id, pack_id, name, remaining, "
            "expire_at, updated_at) VALUES(?,?,?,?,?,?)",
            (second, "p2", "签到奖励", 100, now + 2 * 86400, now),
        )
        conn.execute(
            "INSERT INTO credit_packs(account_id, pack_id, name, remaining, "
            "expire_at, updated_at) VALUES(?,?,?,?,?,?)",
            (third.id, "p3", "签到奖励", 50, now + 86400, now),
        )
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60, min_credits=100)

    # 第一步看临期：third 最早到期，优先于积分更多的 second
    assert router.choose().id == third.id
    # third 并发占满后排除，选临期次早且积分最多的 second
    router.acquire(third.id)
    router.acquire(third.id)
    assert router.choose().id == second

    # 没有临期约束时按积分最多选；积分最多但并发满了也要让位
    router.release(third.id)
    router.release(third.id)
    router.prefer_expiring = False
    assert router.choose().id == second
    router.acquire(second)
    router.acquire(second)
    assert router.choose().id == first


def test_router_prefers_expiring_credits(tmp_path) -> None:
    store, first, second = make_store(tmp_path)
    router = AccountRouter(store, affinity_ttl=3600, cooldown=60)
    now = int(time.time())

    with store.db.tx() as conn:
        conn.execute(
            "INSERT INTO credit_packs(account_id, pack_id, name, remaining, "
            "expire_at, updated_at) VALUES(?,?,?,?,?,?)",
            (first, "p1", "签到奖励", 100, now + 3600, now),
        )
    # 只有第一个账号有 14 天内到期的积分，新对话优先给它
    assert [router.choose().id for _ in range(4)] == [first] * 4

    # 关闭临期优先后恢复常规轮转
    router.prefer_expiring = False
    assert {router.choose().id for _ in range(4)} == {first, second}

    # 超出 14 天窗口的包不算临期
    router.prefer_expiring = True
    with store.db.tx() as conn:
        conn.execute(
            "UPDATE credit_packs SET expire_at = ? WHERE account_id = ?",
            (now + 30 * 86400, first),
        )
    assert {router.choose().id for _ in range(4)} == {first, second}
