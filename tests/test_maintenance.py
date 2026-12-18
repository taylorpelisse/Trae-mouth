from __future__ import annotations

import datetime as dt
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import maintenance as maintenance_module
from app.accounts.models import build_device
from app.main import create_app
from app.upstream import model_catalog
from tests.conftest import make_jwt
from tests.test_api import setup_admin

CLIENT_ID = "ono9krqynydwx5"
EXCHANGE = "/oauth/ExchangeToken"
USER_INFO = "/cloudide/api/v3/trae/GetUserInfo"
ENT_USAGE = "/trae/api/v2/pay/ide_user_ent_usage"
CATALOG_BATCH = "/api/ide/v1/batch_get_detail_param"


def catalog_row(name: str) -> dict:
    """一个最小的 IDE 模型条目，字段结构与上游一致。"""
    return {
        "config_name": name,
        "config_source": 1,
        "usage": "chat_completion",
        "context_window_tokens": {"dev": 116000},
        "display_config": {"display_name": name.upper(), "model_capability": "chat_model"},
        "model_detail_list": [
            {"model_name": f"{name}__dev", "max_tokens": 16000, "prompt_max_tokens": 100000},
            {"model_name": f"{name}__max", "max_tokens": 64000, "prompt_max_tokens": 936000},
        ],
    }


def iso_later(seconds: int) -> str:
    moment = dt.datetime.fromtimestamp(int(time.time()) + seconds, dt.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Upstream:
    """模拟与账号维护相关的上游接口，并记下每次请求。"""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.native = "ok"  # ok | mismatch | fail
        self.exchange_fails = False
        self.names: dict[str, str] = {}
        self.balance = 250.0
        self.consumed = 40.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        token = (
            request.headers.get("authorization", "").removeprefix("Cloud-IDE-JWT ")
            or request.headers.get("x-cloudide-token", "")
        )
        self.requests.append((path, token))
        if path.endswith(EXCHANGE):
            if self.exchange_fails:
                return httpx.Response(500, text="upstream down")
            native = "/trae/api/v3" in path
            if native and self.native == "mismatch":
                return httpx.Response(
                    401,
                    json={
                        "ResponseMetadata": {
                            "Error": {"Code": "20403", "Message": "Token device not match."}
                        }
                    },
                )
            if native and self.native == "fail":
                return httpx.Response(500, text="native broken")
            return httpx.Response(
                200,
                json={
                    "Result": {
                        "Token": "native-token" if native else "legacy-token",
                        "RefreshToken": "refresh-new",
                        "TokenExpireAt": iso_later(14 * 86400),
                        "RefreshExpireAt": iso_later(180 * 86400),
                        "ClientID": CLIENT_ID,
                        "UserInfo": json.dumps({"UserID": "user"}),
                    }
                },
            )
        if path.endswith(USER_INFO):
            return httpx.Response(200, json={"Result": {"Name": self.names.get(token, "旧昵称")}})
        if path.endswith(ENT_USAGE):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "total_balance": self.balance,
                    "usage_summary": {"consumed_amount": self.consumed},
                    "user_entitlement_pack_list": [
                        {
                            "entitlement_base_info": {"product_type": 0},
                            "display_desc": "Pro",
                        }
                    ],
                },
            )
        if path.endswith(CATALOG_BATCH):
            functions = json.loads(request.content)["functions"]
            return httpx.Response(
                200,
                json={
                    "function_configs": [
                        {
                            "function": function,
                            "config_info_list": [catalog_row(f"model-{function}")],
                        }
                        for function in functions
                    ]
                },
            )
        if path.endswith("/api/remote/v1/models"):
            return httpx.Response(200, json={"code": 0, "data": {"list": []}})
        return httpx.Response(500, text="unexpected request")

    def paths(self, suffix: str) -> list[str]:
        return [path for path, _ in self.requests if path.endswith(suffix)]


@pytest.fixture
def env(config):
    """带上游模拟的应用；间隔与抖动设为 0，让测试不必等待。"""
    config.account_stagger_seconds = 0
    config.account_jitter_seconds = 0
    config.refresh_device_info = True
    upstream = Upstream()
    app = create_app(config, transport=httpx.MockTransport(upstream))
    client = TestClient(app)

    def add(user_id: str, *, token_seconds: int = 13 * 86400, refresh: bool = True) -> str:
        token = make_jwt({"data": {"id": user_id}, "exp": 4102444800})
        record, _ = app.state.accounts.add_manual(
            token=token,
            user_id=user_id,
            refresh_token=f"refresh-{user_id}" if refresh else "",
            token_expires_at=int(time.time()) + token_seconds,
            device=build_device(),
        )
        return record.id

    return SimpleNamespace(app=app, client=client, upstream=upstream, add=add)


MORNING = dt.datetime(2026, 11, 26, 9, 0)


def run(coroutine):
    import asyncio

    return asyncio.run(coroutine)


def test_normalize_times() -> None:
    assert maintenance_module.normalize_times("14:30, 08:30;08:30") == ["08:30", "14:30"]
    assert maintenance_module.normalize_times(" 08:30，20:00 ") == ["08:30", "20:00"]
    assert maintenance_module.normalize_times("") == []
    assert maintenance_module.normalize_times("8点半, 09:00") == []


def test_extract_plan_and_balance() -> None:
    data = {
        "user_entitlement_pack_list": [
            {"entitlement_base_info": {"product_type": 0}, "display_desc": "免费"},
        ],
        "balance_summary": [{"total_balance": 100}, {"total_balance": 50}],
    }
    assert maintenance_module.extract_plan(data) == "Free"
    assert maintenance_module.extract_plan({}, "Free") == "Free"
    assert maintenance_module.read_balance(data) == 150
    assert maintenance_module.read_balance({"total_balance": True}) is None


def test_estimate_uses_model_multiplier(config, env) -> None:
    """估算优先用模型倍率 ×（未缓存/缓存/输出），模型没有倍率才退回账号均价。"""

    import json

    from app import api_keys as ak

    db = env.app.state.db
    payload = {
        "groups": {
            "ide": {
                "models": [
                    {"config_name": "test-m", "usage_cost": 0.2},
                    {"config_name": "no-cost"},
                ]
            }
        }
    }
    with db.tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO model_catalog_snapshot(scope, payload, fetched_at) "
            "VALUES('ide', ?, 0)",
            (json.dumps(payload),),
        )
    ak._COST_CACHE.update({"at": 0.0, "path": "", "map": {}})
    cached, credits = ak.estimate_credits_for(
        db, "acc-1", 1_000_000, model="test-m", cached_tokens=0
    )
    assert (cached, credits) == (0, 114.0)
    # 缓存按低单价折算：50 万缓存 + 50 万未缓存
    cached, credits = ak.estimate_credits_for(
        db, "acc-1", 1_000_000, model="test-m", cached_tokens=500_000
    )
    assert cached == 500_000
    assert abs(credits - 58.4) < 0.01
    # 没有倍率的模型走账号均价兜底；账号没有样本时返回 0
    assert ak.estimate_credits_for(db, "acc-1", 1_000_000, model="no-cost") == (0, 0.0)


def test_credit_job_updates_cache_and_plan(config, env) -> None:
    account_id = env.add("user-1")
    env.app.state.accounts.update_profile(account_id, plan="Free")
    with env.client:
        setup_admin(env.client)
        summary = run(env.app.state.maintenance.run("credits", "manual"))

        assert (summary["ok"], summary["failed"]) == (1, 0)
        assert summary["items"][0]["detail"] == "余额 250"
        assert env.upstream.paths(ENT_USAGE) == [ENT_USAGE]
        cached = maintenance_module.cached_credit(env.app.state.db, account_id)
        assert cached["balance"] == 250 and cached["used_today"] == 0
        assert env.app.state.accounts.get(account_id).plan == "Pro"

        # 页面轮询积分列表不再请求上游
        before = len(env.upstream.requests)
        listed = env.client.get("/admin/api/credits").json()
        assert listed["accounts"][0]["balance"] == 250
        assert len(env.upstream.requests) == before


def test_balance_increase_is_recorded_once(config, env) -> None:
    account_id = env.add("user-1")
    db = env.app.state.db
    maintenance_module.apply_credit_usage(
        db, account_id, {"total_balance": 100, "usage_summary": {"consumed_amount": 10}}
    )
    # 同一天用量上涨只影响今日已用
    _, used = maintenance_module.apply_credit_usage(
        db, account_id, {"total_balance": 100, "usage_summary": {"consumed_amount": 35}}
    )
    assert used == 25
    # 余额上涨且没有对应的签到/充值记录时，记为充值
    maintenance_module.apply_credit_usage(
        db, account_id, {"total_balance": 200, "usage_summary": {"consumed_amount": 35}}
    )
    with db.read() as conn:
        rows = conn.execute(
            "SELECT reason, amount FROM credit_events WHERE account_id = ?", (account_id,)
        ).fetchall()
    assert [(row["reason"], row["amount"]) for row in rows] == [("recharge", 100)]


def test_settled_spend_lowers_effective_balance_until_refresh(config, env) -> None:
    account_id = env.add("user-1")
    accounts = env.app.state.accounts
    with env.client:
        setup_admin(env.client)
        run(env.app.state.maintenance.run("credits", "manual"))
        assert accounts.account_credit_balance(account_id) == 250

        # 已结算的消耗立刻扣掉有效余额，不必等下一次刷新
        accounts.add_credit_spent(account_id, 100)
        assert accounts.account_credit_balance(account_id) == 150
        cached = maintenance_module.cached_credit(env.app.state.db, account_id)
        assert cached["balance"] == 150

        # 再次校准：有效余额回到上游真实值，累计消耗清零
        run(env.app.state.maintenance.run("credits", "manual"))
        assert accounts.account_credit_balance(account_id) == 250
        with env.app.state.db.read() as conn:
            spent = conn.execute(
                "SELECT spent FROM credit_balance WHERE account_id = ?",
                (account_id,),
            ).fetchone()[0]
        assert spent == 0


def test_billing_settlement_deducts_effective_balance_once(config, env) -> None:
    account_id = env.add("user-1")
    accounts = env.app.state.accounts
    api_keys = env.app.state.api_keys
    with env.client:
        setup_admin(env.client)
        run(env.app.state.maintenance.run("credits", "manual"))
        with env.app.state.db.tx() as conn:
            conn.execute(
                "INSERT INTO usage_events(request_id, api_key_id, account_id, model, "
                "status, prompt_tokens, created_at) VALUES(?,?,?,?,?,?,?)",
                ("req-credit-1", "", account_id, "test-model", 200, 100, int(time.time())),
            )
        api_keys.attach_billing("req-credit-1", cached_tokens=10, credits=40)
        assert accounts.account_credit_balance(account_id) == 210
        # 重复回查只补差额，不会重复扣
        api_keys.attach_billing("req-credit-1", cached_tokens=10, credits=40)
        assert accounts.account_credit_balance(account_id) == 210
        api_keys.attach_billing("req-credit-1", cached_tokens=10, credits=55)
        assert accounts.account_credit_balance(account_id) == 195


def test_expiring_credit_packs_are_sorted_within_window(config, env) -> None:
    account_id = env.add("user-1")
    db = env.app.state.db
    now = int(time.time())

    def pack(name: str, limit: float, used: float, expire_at: int) -> dict:
        return {
            "display_desc": name,
            "entitlement_base_info": {
                "entitlement_id": f"{name}-{expire_at}",
                "end_time": expire_at,
                "quota": {"credits_limit": limit},
            },
            "usage": {"credits_amount": used},
            "expire_time": expire_at,
        }

    maintenance_module.apply_credit_usage(
        db,
        account_id,
        {
            "total_balance": 470,
            "user_entitlement_pack_list": [
                pack("两周后", 200, 0, now + 14 * 86400 + 60),
                pack("七天", 200, 0, now + 7 * 86400),
                pack("十四小时", 100, 0, now + 14 * 3600),
                pack("已过期", 300, 0, now - 60),
                pack("已用完", 300, 300, now + 3600),
            ],
        },
    )

    cached = maintenance_module.cached_credit(db, account_id)
    # 只留 14 天内、还有余额的包；到期越早排越前
    assert [item["name"] for item in cached["expiring"]] == [
        "十四小时",
        "七天",
    ]
    assert [item["remaining"] for item in cached["expiring"]] == [100.0, 200.0]

    # 再次刷新整体替换，过期的包自动消失
    maintenance_module.apply_credit_usage(
        db,
        account_id,
        {
            "total_balance": 200,
            "user_entitlement_pack_list": [pack("七天", 200, 0, now + 7 * 86400)],
        },
    )
    cached = maintenance_module.cached_credit(db, account_id)
    assert [item["name"] for item in cached["expiring"]] == ["七天"]


def test_monthly_bonus_pack_is_recorded_once(config, env) -> None:
    account_id = env.add("user-1")
    db = env.app.state.db
    now = int(time.time())

    def pack(pack_id: str, name: str, limit: float, used: float = 0.0) -> dict:
        return {
            "display_desc": name,
            "entitlement_base_info": {
                "entitlement_id": pack_id,
                "end_time": now + 30 * 86400,
                "quota": {"credits_limit": limit},
            },
            "usage": {"credits_amount": used},
            "expire_time": now + 30 * 86400,
        }

    def events() -> list[tuple[str, float]]:
        with db.read() as conn:
            rows = conn.execute(
                "SELECT reason, amount FROM credit_events WHERE account_id = ? "
                "ORDER BY id",
                (account_id,),
            ).fetchall()
        return [(row["reason"], row["amount"]) for row in rows]

    # 首次同步只建立基线：存量奖励包不补记成收入
    maintenance_module.apply_credit_usage(
        db,
        account_id,
        {
            "total_balance": 100,
            "user_entitlement_pack_list": [
                pack("monthly_bonus_202611", "每月登录赠送", 500, 400)
            ],
        },
    )
    assert events() == []

    # 新出现的月度赠送包按额度整笔记 500；余额同涨的部分不再记为充值
    maintenance_module.apply_credit_usage(
        db,
        account_id,
        {
            "total_balance": 600,
            "user_entitlement_pack_list": [
                pack("monthly_bonus_202611", "每月登录赠送", 500, 400),
                pack("monthly_bonus_202612", "每月登录赠送", 500),
            ],
        },
    )
    assert events() == [("bonus", 500)]

    # 再刷新不会重复记账；签到包由签到流程记，这里跳过
    maintenance_module.apply_credit_usage(
        db,
        account_id,
        {
            "total_balance": 600,
            "user_entitlement_pack_list": [
                pack("monthly_bonus_202611", "每月登录赠送", 500, 400),
                pack("monthly_bonus_202612", "每月登录赠送", 500),
                pack("checkin_20261201", "签到奖励", 100),
            ],
        },
    )
    assert events() == [("bonus", 500)]


def test_scheduled_jobs_run_once_per_slot_and_not_before(config, env) -> None:
    env.add("user-1")
    env.add("user-2")
    maintenance = env.app.state.maintenance
    config.keepalive_time = "09:00"
    config.credit_refresh_times = "09:00, 21:00"

    # 到点之前只做整点的兜底检查，令牌都还早，不发请求
    assert run(maintenance.tick(MORNING.replace(hour=8))) == ["safety"]
    assert env.upstream.requests == []
    assert maintenance.next_run("keepalive", MORNING.replace(hour=8)) == int(MORNING.timestamp())

    # 到点后保活、积分各跑一轮；换了一个小时，兜底检查也跑一轮。
    # 令牌还有 13 天，不进续期队列
    assert sorted(run(maintenance.tick(MORNING))) == ["credits", "keepalive", "safety"]
    assert len(env.upstream.paths(USER_INFO)) == 2
    assert len(env.upstream.paths(ENT_USAGE)) == 2
    # 令牌还有 13 天，定时刷新和兜底检查都不发请求
    assert env.upstream.paths(EXCHANGE) == []

    # 同一个时刻当天不重复
    assert run(maintenance.tick(MORNING + dt.timedelta(minutes=5))) == []
    assert len(env.upstream.paths(USER_INFO)) == 2
    status = maintenance.status(MORNING + dt.timedelta(minutes=5))
    assert status["jobs"]["keepalive"]["next_run"] == int(
        (MORNING + dt.timedelta(days=1)).timestamp()
    )
    assert status["jobs"]["credits"]["next_run"] == int(
        MORNING.replace(hour=21).timestamp()
    )
    assert status["jobs"]["keepalive"]["last"]["ok"] == 2

    # 第二天的同一时刻再跑
    tomorrow = MORNING + dt.timedelta(days=1)
    run(maintenance.tick(tomorrow))
    assert len(env.upstream.paths(USER_INFO)) == 4


def test_token_job_refreshes_only_accounts_close_to_expiry(config, env) -> None:
    fresh = env.add("user-fresh", token_seconds=13 * 86400)
    expiring = env.add("user-expiring", token_seconds=2 * 3600)
    maintenance = env.app.state.maintenance
    # 不需要发请求的账号不占用错峰间隔：间隔设成 5 秒也应当很快结束
    config.account_stagger_seconds = 5
    started = time.monotonic()
    summary = run(maintenance.run("token", "auto"))
    assert time.monotonic() - started < 4
    assert [item["status"] for item in summary["items"] if item["account_id"] == fresh] == ["skipped"]
    assert [item["status"] for item in summary["items"] if item["account_id"] == expiring] == ["ok"]
    # 原生接口成功后，这个账号以后都记为走原生接口
    assert env.upstream.paths(EXCHANGE) == ["/trae/api/v3" + EXCHANGE]
    assert env.app.state.db.get_setting(f"refresh:endpoint:{expiring}") == "native"
    assert "原生接口" in summary["items"][0]["detail"] + summary["items"][1]["detail"]
    assert maintenance.endpoint_summary() == {"native": 1, "legacy": 0, "unknown": 1}

    # 兜底检查：令牌还有 5 小时的账号会被刷新，其余两个不会
    later = env.add("user-later", token_seconds=5 * 3600)
    safety = run(maintenance.run("token", "safety"))
    assert sorted(item["status"] for item in safety["items"]) == ["ok", "skipped", "skipped"]
    assert len(env.upstream.paths(EXCHANGE)) == 2
    assert env.app.state.accounts.get(later).token_expires_at > time.time() + 13 * 86400


def test_mismatched_device_falls_back_to_legacy_and_stops_retrying_native(config, env) -> None:
    env.upstream.native = "mismatch"
    account_id = env.add("user-1", token_seconds=3600)
    refresher = env.app.state.refresher
    db = env.app.state.db

    first = refresher.refresh(account_id)
    assert first.ok and first.endpoint == "legacy"
    native_calls = [p for p in env.upstream.paths(EXCHANGE) if p.startswith("/trae/api/v3")]
    assert len(native_calls) == 1
    assert db.get_setting(f"refresh:endpoint:{account_id}") == "legacy"
    with db.read() as conn:
        detail = conn.execute(
            "SELECT detail FROM account_events WHERE event = 'token_refresh_ok' ORDER BY id DESC LIMIT 1"
        ).fetchone()["detail"]
    assert detail == "endpoint=legacy (token not bound to this device)"

    second = refresher.refresh(account_id, force=True)
    assert second.ok and second.endpoint == "legacy"
    # 第二次不再尝试原生接口
    native_calls = [p for p in env.upstream.paths(EXCHANGE) if p.startswith("/trae/api/v3")]
    assert len(native_calls) == 1


def test_failed_refresh_waits_before_retrying(config, env) -> None:
    env.upstream.exchange_fails = True
    account_id = env.add("user-1", token_seconds=3600)
    refresher = env.app.state.refresher

    failed = refresher.refresh(account_id)
    assert not failed.ok and failed.retry_after == 300

    # 退避期内不再请求上游
    waiting = refresher.refresh(account_id)
    assert waiting.skipped and waiting.message == "waiting to retry"
    assert len(env.upstream.paths(EXCHANGE)) == 2  # 原生一次、旧接口一次

    env.upstream.exchange_fails = False
    env.app.state.db.set_setting(f"refresh:retry_at:{account_id}", "0")
    recovered = refresher.refresh(account_id)
    assert recovered.ok and recovered.endpoint == "native"
    assert env.app.state.db.get_setting(f"refresh:failures:{account_id}") == "0"


def test_manual_refresh_runs_in_background_with_stagger(config, env) -> None:
    # 账号之间留 1 秒，保证第二轮请求发出时第一轮还在进行
    config.account_stagger_seconds = 1
    for index in range(3):
        env.add(f"user-{index}", token_seconds=3600)
    with env.client:
        headers = setup_admin(env.client)
        credits = env.client.get("/admin/api/credits?refresh=1").json()
        assert credits["refreshing"] is True and credits["started"] is True
        # 同一个任务进行中时不重复启动
        again = env.client.get("/admin/api/credits?refresh=1").json()
        assert again["refreshing"] is True and again["started"] is False
        config.account_stagger_seconds = 0
        for _ in range(100):
            status = env.client.get("/admin/api/maintenance").json()
            if not status["jobs"]["credits"]["running"]:
                break
            time.sleep(0.05)
        assert status["jobs"]["credits"]["last"]["ok"] == 3
        assert len(env.upstream.paths(ENT_USAGE)) == 3

        refreshed = env.client.post("/admin/api/accounts/refresh-all", headers=headers).json()
        assert refreshed["started"] is True
        for _ in range(100):
            status = env.client.get("/admin/api/maintenance").json()
            if not status["jobs"]["sync"]["running"]:
                break
            time.sleep(0.05)
        last = status["jobs"]["sync"]["last"]
        assert (last["ok"], last["total"]) == (3, 3)
        assert "余额 250" in last["items"][0]["detail"]
        # 全部刷新：令牌（原生）、资料、积分各一次
        assert len(env.upstream.paths(EXCHANGE)) == 3
        assert len(env.upstream.paths(USER_INFO)) == 3
        assert len(env.upstream.paths(ENT_USAGE)) == 6


def test_manual_refresh_follows_selected_pool(config, env) -> None:
    accounts = env.app.state.accounts
    pools = env.app.state.pools
    first = env.add("user-0", token_seconds=3600)
    second = env.add("user-1", token_seconds=3600)
    third = env.add("user-2", token_seconds=3600)
    pool = pools.create(name="池 A")
    accounts.set_pool(second, pool.id)
    accounts.set_pool(third, pool.id)

    def wait(job: str) -> dict:
        for _ in range(100):
            status = env.client.get("/admin/api/maintenance").json()
            if not status["jobs"][job]["running"]:
                return status["jobs"][job]["last"]
            time.sleep(0.05)
        raise AssertionError(f"{job} still running")

    with env.client:
        headers = setup_admin(env.client)
        # 刷新积分：只跑所选池里的账号
        credits = env.client.get(
            f"/admin/api/credits?refresh=1&pool_id={pool.id}"
        ).json()
        assert credits["started"] is True
        last = wait("credits")
        assert (last["ok"], last["total"]) == (2, 2)
        assert {item["account_id"] for item in last["items"]} == {second, third}
        assert len(env.upstream.paths(ENT_USAGE)) == 2

        # 选「未分组」：只跑未分组的账号
        env.client.get("/admin/api/credits?refresh=1&pool_id=none")
        last = wait("credits")
        assert {item["account_id"] for item in last["items"]} == {first}
        assert len(env.upstream.paths(ENT_USAGE)) == 3

        # 池不存在：直接拒绝，不悄悄刷成全部账号
        missing = env.client.get("/admin/api/credits?refresh=1&pool_id=pool_x")
        assert missing.status_code == 404
        assert len(env.upstream.paths(ENT_USAGE)) == 3

        # 刷新令牌同样只跑所选池：令牌、资料、积分各一次
        refreshed = env.client.post(
            f"/admin/api/accounts/refresh-all?pool_id={pool.id}", headers=headers
        ).json()
        assert refreshed["started"] is True
        last = wait("sync")
        assert (last["ok"], last["total"]) == (2, 2)
        assert {item["account_id"] for item in last["items"]} == {second, third}
        assert len(env.upstream.paths(EXCHANGE)) == 2
        assert len(env.upstream.paths(USER_INFO)) == 2
        assert len(env.upstream.paths(ENT_USAGE)) == 5


def test_single_account_credit_refresh(config, env) -> None:
    first = env.add("user-0", token_seconds=3600)
    second = env.add("user-1", token_seconds=3600)

    def wait_credits() -> dict:
        for _ in range(100):
            status = env.client.get("/admin/api/maintenance").json()
            if not status["jobs"]["credits"]["running"]:
                return status["jobs"]["credits"]["last"]
            time.sleep(0.05)
        raise AssertionError("credits still running")

    with env.client:
        headers = setup_admin(env.client)
        response = env.client.post(
            f"/admin/api/credits?refresh=1&account_id={first}",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["started"] is True
        last = wait_credits()
        assert (last["ok"], last["total"]) == (1, 1)
        assert [item["account_id"] for item in last["items"]] == [first]
        assert env.upstream.paths(ENT_USAGE) == [ENT_USAGE]

        # 账号不存在：直接 404，不能悄悄刷成全部账号
        missing = env.client.post(
            "/admin/api/credits?refresh=1&account_id=missing",
            headers=headers,
        )
        assert missing.status_code == 404
        assert len(env.upstream.paths(ENT_USAGE)) == 1

        # GET 形式同样支持单账号刷新
        get_response = env.client.get(
            f"/admin/api/credits?refresh=1&account_id={second}"
        )
        assert get_response.status_code == 200, get_response.text
        assert get_response.json()["started"] is True
        last = wait_credits()
        assert [item["account_id"] for item in last["items"]] == [second]
        assert len(env.upstream.paths(ENT_USAGE)) == 2


def test_stagger_order_is_shuffled_and_gap_includes_jitter(config, env) -> None:
    maintenance = env.app.state.maintenance
    config.account_stagger_seconds = 10
    config.account_jitter_seconds = 60
    for index in range(8):
        env.add(f"user-{index}")
    gaps = {round(maintenance.gap()) for _ in range(200)}
    assert all(10 <= gap <= 70 for gap in gaps)
    assert len(gaps) > 1
    first_positions = {
        maintenance.order(maintenance.active())[0].id for _ in range(20)
    }
    assert len(first_positions) > 1


def test_settings_manage_maintenance(config, env) -> None:
    with env.client:
        headers = setup_admin(env.client)
        patched = env.client.patch(
            "/admin/api/settings",
            json={
                "values": {
                    "account_stagger_seconds": 15,
                    "account_jitter_seconds": 120,
                    "token_refresh_margin_hours": 30,
                    "keepalive_time": "",
                    "credit_refresh_times": "07:00, 19:00, 07:00",
                }
            },
            headers=headers,
        )
        assert patched.status_code == 200, patched.text
        assert config.account_stagger_seconds == 15
        assert config.token_refresh_margin_hours == 30
        # 提前量换成秒交给刷新器
        assert env.app.state.refresher.refresh_window == 30 * 3600
        assert config.keepalive_time == ""
        assert config.credit_refresh_times == "07:00,19:00"
        status = env.client.get("/admin/api/maintenance").json()
        assert status["stagger_seconds"] == 15
        assert status["token_refresh_margin_hours"] == 30
        assert status["credit_refresh_times"] == ["07:00", "19:00"]
        assert status["jobs"]["keepalive"]["next_run"] is None
        # 令牌续期没有固定时刻：账号都还早，队列为空
        assert status["jobs"]["token"]["next_run"] is None

        for key, value in (
            ("keepalive_time", "25:00"),
            ("credit_refresh_times", "中午"),
            ("token_refresh_margin_hours", 0),
        ):
            invalid = env.client.patch(
                "/admin/api/settings", json={"values": {key: value}}, headers=headers
            )
            assert invalid.status_code == 400, key


def cached_catalog(name: str) -> dict:
    model = {
        "config_name": name,
        "display_name": name.upper(),
        "endpoint": "ide",
        "functions": ["chat_v3"],
        "provider_models": [f"{name}__dev", f"{name}__max"],
        "reasoning": {"supported": False, "levels": [], "default": "", "source": ""},
    }
    return {
        "groups": {
            "ide": {"label": "IDE Agent", "functions": ["chat_v3"], "models": [model], "model_count": 1}
        },
        "errors": {},
        "fetched_at": 1,
        "model_count": 1,
        "ok": True,
    }


def wait_job(app, job: str) -> dict:
    for _ in range(200):
        status = app.state.maintenance.status()
        if status["jobs"][job]["last"] and not status["jobs"][job]["running"]:
            return status
        time.sleep(0.05)
    raise AssertionError(f"maintenance job {job} did not finish")


def test_model_listing_reads_snapshot_without_requesting_upstream(config, env) -> None:
    """目录是全局快照：列模型只读，不因为过期就去拉。"""
    env.add("user-1")
    env.add("user-2")
    config.global_ide = True
    config.api_key = "test-key"
    cache = env.app.state.catalog_cache
    cache.put(model_catalog.IDE_SCOPE, cached_catalog("stale-model"))
    # 把快照时间推到过期之后
    cache._data[model_catalog.IDE_SCOPE] = (
        int(time.time()) - 100000,
        cache.get(model_catalog.IDE_SCOPE),
        "user-1",
    )
    headers = {"Authorization": "Bearer test-key"}

    with env.client:
        listed = env.client.get("/v1/models", headers=headers).json()
        # 过期的快照照常返回，列模型本身不请求上游
        assert [item["id"] for item in listed["data"]] == ["ide-stale-model"]
        assert env.upstream.paths(CATALOG_BATCH) == []

        # 手动刷新才拉，而且只用一个账号
        admin = setup_admin(env.client)
        refreshed = env.client.get("/admin/api/models?refresh=1", headers=admin).json()
        assert refreshed["models"]
        wait_job(env.app, "catalogs")
        assert len(env.upstream.paths(CATALOG_BATCH)) == 1
        # 第一次拉目录时顺带取 Web 部分（2 个请求）
        assert len(env.upstream.paths("/api/remote/v1/models")) == 2

        # 定时刷新（非强制）：IDE 与 Web 都还在有效期内，一个请求都不发
        run(env.app.state.maintenance.run("catalogs", "auto"))
        assert len(env.upstream.paths(CATALOG_BATCH)) == 1
        assert len(env.upstream.paths("/api/remote/v1/models")) == 2

        # 手动刷新是强制的：连 Web 一起重拉
        env.client.get("/admin/api/models?refresh=1", headers=admin)
        time.sleep(0.2)
        wait_job(env.app, "catalogs")
        assert len(env.upstream.paths(CATALOG_BATCH)) == 2
        assert len(env.upstream.paths("/api/remote/v1/models")) == 4


def test_model_listing_fetches_one_account_when_nothing_is_cached(config, env) -> None:
    for index in range(3):
        env.add(f"user-{index}")
    config.api_key = "test-key"

    with env.client:
        listed = env.client.get("/v1/models", headers={"Authorization": "Bearer test-key"}).json()
        # 一份快照都没有：同步用一个账号拉一次，保证列表不为空
        assert [item["id"] for item in listed["data"]]
        assert len(env.upstream.paths(CATALOG_BATCH)) == 1
        # 不会再为其他账号补拉：目录是全局的
        time.sleep(0.2)
        assert len(env.upstream.paths(CATALOG_BATCH)) == 1


def test_merge_snapshots_combines_ide_and_web() -> None:
    from app.main import _merge_snapshots

    ide = {
        "groups": {
            "ide": {
                "models": [
                    {
                        "config_name": "glm",
                        "reasoning": {"supported": True, "levels": ["high"], "default": "high"},
                    },
                    {"config_name": "other", "reasoning": {"supported": True, "levels": [], "default": ""}},
                ],
                "model_count": 2,
            }
        },
        "errors": {"ide": "warn"},
        "fetched_at": 100,
    }
    web = {
        "groups": {
            "remote": {"models": [{"config_name": "web-only"}], "model_count": 1},
            "ide": {
                "models": [
                    {
                        "config_name": "glm",
                        "reasoning": {"supported": True, "levels": ["light", "high"], "default": "high"},
                    }
                ],
                "model_count": 1,
            },
        },
        "errors": {},
        "fetched_at": 50,
    }

    merged = _merge_snapshots(ide, web)
    # Web 分组被带上，IDE 分组以 IDE 快照为准
    assert merged["groups"]["remote"] is web["groups"]["remote"]
    assert merged["groups"]["ide"] is ide["groups"]["ide"]
    # IDE 缺的推理档位从 Web 快照补上，没匹配到的不动
    reasoning = {
        model["config_name"]: model["reasoning"]
        for model in merged["groups"]["ide"]["models"]
    }
    assert reasoning["glm"]["levels"] == ["light", "high"]
    assert reasoning["other"]["levels"] == []
    assert merged["model_count"] == 3
    assert merged["fetched_at"] == 100
    assert merged["errors"] == {"ide": "warn"}

    # 只有一边有快照时直接用那一边
    assert _merge_snapshots(None, web)["model_count"] == 2
    assert _merge_snapshots(ide, None)["model_count"] == 2
    assert _merge_snapshots(None, None) is None


def test_admin_models_page_loads_missing_catalogs_in_background(config, env) -> None:
    env.add("user-1")
    env.add("user-2")
    with env.client:
        admin = setup_admin(env.client)
        first = env.client.get("/admin/api/models", headers=admin).json()
        # 刚启动、目录还没预热：先返回空并标记加载中，不在这里同步拉取
        assert first["models"] == [] and first["loading"] is True
        assert env.upstream.paths(CATALOG_BATCH) == []

        wait_job(env.app, "catalogs")
        second = env.client.get("/admin/api/models", headers=admin).json()
        assert second["loading"] is False
        # 全局 IDE 开启时后台展示 IDE 与 SOLO 两个通道的模型
        assert [model["id"] for model in second["models"]] == [
            "ide-model-chat_v3",
            "solo-model-builder_v3",
            "solo-model-solo_agent",
        ]
        # 目录是全局的，所有活跃账号都能用
        assert second["models"][0]["account_count"] == 2
        # 只用一个账号拉
        assert len(env.upstream.paths(CATALOG_BATCH)) == 1


def test_deleting_account_removes_its_remembered_state(config, env) -> None:
    account_id = env.add("user-1", token_seconds=3600)
    env.app.state.refresher.refresh(account_id)
    env.app.state.checkin.rotate(account_id)
    env.app.state.accounts.delete(account_id, actor="test")
    with env.app.state.db.read() as conn:
        left = conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'refresh:%' OR key LIKE 'checkin:%'"
        ).fetchall()
    assert left == []
