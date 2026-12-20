"""账号维护：按错峰方式执行令牌刷新、账号保活、积分刷新和全部刷新。

真实客户端没有固定时刻的批量刷新：一个设备只对应一个账号，请求由使用行为
自然分散。账号池要贴近这一点，所有针对全部账号的操作都打乱顺序，并在账号
之间留出间隔和随机抖动。令牌续期也不排固定时刻，按各账号自己的到期时间
排队，避免同一批到期的账号挤在同一分钟。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import random
import time
from typing import Any, Callable, Optional

import httpx

from . import runtime
from .accounts.store import STATUS_ACTIVE
from .checkin import normalize_time
from .upstream import activity

logger = logging.getLogger(__name__)

STATE_KEY = "maintenance_state"
CATALOG_STATE_KEY = "catalog:rotate"
# 积分到期提醒：只提示这么多天内会作废的权益包
EXPIRING_WINDOW = 14 * 86400
EXPIRING_LIMIT = 12
# 令牌续期按各账号自己的到期时间分散：进入提前量窗口后随机等这么久再刷，
# 避免同一批到期的账号挤在同一分钟，贴近真实客户端「用到才续期」的行为
TOKEN_SPREAD_SECONDS = 6 * 3600
# 续期失败或等待重试的账号，隔这么久重新排队
TOKEN_RETRY_SECONDS = 15 * 60
# 每小时一次的兜底检查：令牌剩余不足这个时间的账号立即刷新
SAFETY_WINDOW = 6 * 3600
MAX_SLOTS = 12
# 每个任务对单个账号依次做什么。模型目录是全局快照，单独走轮询逻辑。
JOB_ACTIONS: dict[str, tuple[str, ...]] = {
    "token": ("token",),
    "keepalive": ("profile",),
    "credits": ("credits",),
    "sync": ("token", "profile", "credits"),
}
JOB_LABELS = {
    "token": "令牌刷新",
    "keepalive": "账号保活",
    "credits": "积分刷新",
    "sync": "全部刷新",
    "catalogs": "模型目录",
    "model_health": "模型拥堵探针",
}
# 令牌续期不在其中：它按每个账号的到期时间排队，不对齐固定时刻
SCHEDULED_JOBS = ("keepalive", "credits", "catalogs", "model_health")
# 动作抛异常时补记的日志事件，按账号日志的分类前缀命名
ACTION_FAILURE_EVENTS = {
    "profile": "keepalive_failed",
    "credits": "credit_refresh_failed",
}
PROFILE_NAME_KEYS = ("ScreenName", "screenName", "NickName", "nickName", "Name")
# 一个账号做了几件事时，结果取最差的那个
_STATUS_RANK = {"ok": 0, "skipped": 1, "failed": 2}
WORSE_STATUS = {
    (left, right): max((left, right), key=lambda name: _STATUS_RANK[name])
    for left in _STATUS_RANK
    for right in _STATUS_RANK
}


def normalize_times(value: Any) -> list[str]:
    """把「08:30, 14:30」这样的写法拆成去重排序后的时刻列表；有不合法项时返回空列表。"""
    parts = [
        part.strip()
        for part in str(value or "").replace(";", ",").replace("，", ",").split(",")
    ]
    slots: list[str] = []
    for part in parts:
        if not part:
            continue
        text = normalize_time(part)
        if not text:
            return []
        if text not in slots:
            slots.append(text)
    return sorted(slots)[:MAX_SLOTS]


def extract_plan(data: Any, fallback: str = "") -> str:
    """从权益接口的返回里认出套餐名。"""
    packs = data.get("user_entitlement_pack_list") if isinstance(data, dict) else None
    plan = ""
    if isinstance(packs, list):
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            base = pack.get("entitlement_base_info") or {}
            if base.get("product_type") != 0:
                continue
            desc = str(pack.get("display_desc") or "").strip()
            group = str(pack.get("group_name") or "").strip()
            if desc and desc != "免费":
                plan = desc
                break
            if group and group != "免费":
                plan = group
                break
        if not plan:
            for pack in packs:
                if not isinstance(pack, dict):
                    continue
                desc = str(pack.get("display_desc") or "").strip()
                group = str(pack.get("group_name") or "").strip()
                if desc == "免费" or group == "免费":
                    plan = "Free"
                    break
    return plan or fallback


def read_balance(data: Any) -> Optional[float]:
    if not isinstance(data, dict):
        return None
    balance = data.get("total_balance")
    if isinstance(balance, (int, float)) and not isinstance(balance, bool):
        return float(balance)
    summary = data.get("balance_summary")
    if isinstance(summary, list):
        values = [
            item.get("total_balance")
            for item in summary
            if isinstance(item, dict)
            and isinstance(item.get("total_balance"), (int, float))
        ]
        if values:
            return float(sum(values))
    return None


def store_credit_packs(db: Any, account_id: str, data: Any) -> None:
    """按上游返回整体替换权益包明细。

    每个包自带到期时间与额度：剩余 = credits_limit - credits_amount
    （实测各包剩余之和与 total_balance 完全一致）。只保留还有余额且未
    过期的包，过期的自然从表里消失。

    新出现的奖励包按 credits_limit 单独记一笔收入：月度赠送的 500 由此
    精确入账，不靠余额差推算，因此同期的积分消耗不会把它冲淡。签到包已
    由签到流程记过，这里跳过；账号第一次同步只建基线，不补记已有奖励。
    """

    packs = data.get("user_entitlement_pack_list") if isinstance(data, dict) else None
    if not isinstance(packs, list):
        return
    now = int(time.time())
    rows: list[tuple[Any, ...]] = []
    bonus: list[tuple[Any, ...]] = []
    # 记下已有的包号：新出现的包才入账，避免每次刷新都记一遍
    with db.read() as conn:
        existing = {
            str(row["pack_id"])
            for row in conn.execute(
                "SELECT pack_id FROM credit_packs WHERE account_id = ?", (account_id,)
            ).fetchall()
        }
    # 首次同步只建立基线：账号里本来就有的奖励包不算新收入
    marker = f"credit:packs_seen:{account_id}"
    first_sync = not db.get_setting(marker)
    for index, pack in enumerate(packs):
        if not isinstance(pack, dict):
            continue
        base = pack.get("entitlement_base_info")
        base = base if isinstance(base, dict) else {}
        quota = base.get("quota")
        quota = quota if isinstance(quota, dict) else {}
        limit = quota.get("credits_limit")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or float(limit) <= 0
        ):
            continue
        usage = pack.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        used = usage.get("credits_amount")
        used = (
            float(used)
            if isinstance(used, (int, float)) and not isinstance(used, bool)
            else 0.0
        )
        remaining = round(float(limit) - used, 4)
        expire_at = pack.get("expire_time") or base.get("end_time") or 0
        try:
            expire_at = int(expire_at)
        except (TypeError, ValueError):
            expire_at = 0
        if remaining <= 0 or expire_at <= now:
            continue
        name = str(
            pack.get("display_desc") or pack.get("group_name") or "积分包"
        ).strip()[:60]
        pack_id = str(
            base.get("entitlement_id") or pack.get("source_id") or f"idx-{index}"
        ).strip()[:80]
        rows.append((account_id, pack_id, name, remaining, expire_at, now))
        if first_sync or pack_id in existing or pack_id.startswith("checkin_"):
            continue
        # 新出现的奖励包按额度整笔记入：月度赠送就是 500，不随消耗缩水；
        # 签到包已由签到流程记过，跳过以免重复
        bonus.append((account_id, float(limit), "bonus", now))
    with db.tx() as conn:
        conn.execute("DELETE FROM credit_packs WHERE account_id = ?", (account_id,))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO credit_packs(account_id, pack_id, name, "
                "remaining, expire_at, updated_at) VALUES(?,?,?,?,?,?)",
                rows,
            )
        if bonus:
            conn.executemany(
                "INSERT INTO credit_events(account_id, amount, reason, created_at) "
                "VALUES(?,?,?,?)",
                bonus,
            )
    if first_sync:
        db.set_setting(marker, "1")


def apply_credit_usage(db: Any, account_id: str, data: Any) -> tuple[Optional[float], Optional[float]]:
    """把一次权益接口的返回记入本地：当日用量、余额，以及余额上涨中没被记过的部分。

    权益包先入库：新出现的奖励包（如每月赠送的 500）在这一步按额度整笔
    记入收入，随后余额差再减去这笔已记金额，于是同期的积分消耗不会把它
    冲淡，也不会在 recharge 里重复记一遍。

    返回 (余额, 今日已用)。
    """
    if isinstance(data, dict):
        store_credit_packs(db, account_id, data)
    usage = data.get("usage_summary") if isinstance(data, dict) else None
    consumed = usage.get("consumed_amount") if isinstance(usage, dict) else None
    if isinstance(consumed, bool) or not isinstance(consumed, (int, float)):
        consumed = None
    used_today: Optional[float] = None
    day = dt.date.today().isoformat()
    now = int(time.time())
    if consumed is not None:
        with db.tx() as conn:
            row = conn.execute(
                "SELECT baseline, latest FROM credit_daily "
                "WHERE account_id = ? AND day = ?",
                (account_id, day),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO credit_daily(account_id, day, baseline, latest, updated_at) "
                    "VALUES(?,?,?,?,?)",
                    (account_id, day, float(consumed), float(consumed), now),
                )
            else:
                conn.execute(
                    "UPDATE credit_daily SET latest = ?, updated_at = ? "
                    "WHERE account_id = ? AND day = ?",
                    (float(consumed), now, account_id, day),
                )
        baseline = float(row["baseline"]) if row is not None else float(consumed)
        used_today = max(0.0, float(consumed) - baseline)
    balance = read_balance(data)
    if balance is not None:
        with db.read() as conn:
            previous = conn.execute(
                "SELECT balance, updated_at FROM credit_balance WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if previous is None:
            with db.tx() as conn:
                conn.execute(
                    "INSERT INTO credit_balance(account_id, balance, updated_at) "
                    "VALUES(?,?,?)",
                    (account_id, balance, now),
                )
        else:
            increased = balance - float(previous["balance"])
            if increased > 0.01:
                with db.read() as conn:
                    recorded = float(
                        conn.execute(
                            "SELECT COALESCE(SUM(amount), 0) FROM credit_events "
                            "WHERE account_id = ? AND created_at >= ?",
                            (account_id, int(previous["updated_at"])),
                        ).fetchone()[0]
                    )
                recharge = increased - recorded
                if recharge > 0.01:
                    with db.tx() as conn:
                        conn.execute(
                            "INSERT INTO credit_events(account_id, amount, reason, created_at) "
                            "VALUES(?,?,?,?)",
                            (account_id, recharge, "recharge", now),
                        )
            with db.tx() as conn:
                conn.execute(
                    "UPDATE credit_balance SET balance = ?, spent = 0, updated_at = ? "
                    "WHERE account_id = ?",
                    (balance, now, account_id),
                )
    return balance, used_today


def cached_credit(db: Any, account_id: str) -> dict[str, Any]:
    """只读本地记录的积分信息，不请求上游。

    额外返回 14 天内会过期的权益包：到期越早排越前，剩余额度是该包
    还没用掉的积分。行数上限 EXPIRING_LIMIT，避免签到奖励积太多时
    把提示挤爆。
    """

    now = int(time.time())
    with db.read() as conn:
        balance_row = conn.execute(
            "SELECT balance, COALESCE(spent, 0) AS spent, updated_at "
            "FROM credit_balance WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        daily_row = conn.execute(
            "SELECT baseline, latest FROM credit_daily "
            "WHERE account_id = ? AND day = ?",
            (account_id, dt.date.today().isoformat()),
        ).fetchone()
        pack_rows = conn.execute(
            "SELECT name, remaining, expire_at FROM credit_packs "
            "WHERE account_id = ? AND expire_at > ? AND expire_at <= ? "
            "ORDER BY expire_at ASC LIMIT ?",
            (account_id, now, now + EXPIRING_WINDOW, EXPIRING_LIMIT),
        ).fetchall()
    used = None
    if daily_row is not None:
        used = max(0.0, float(daily_row["latest"]) - float(daily_row["baseline"]))
    # 有效余额 = 上次校准的余额 − 校准之后已经结算掉的积分。
    # 四舍五入到两位，避免浮点尾差越滚越大。
    balance = None
    if balance_row is not None:
        balance = round(
            max(
                0.0,
                float(balance_row["balance"]) - float(balance_row["spent"]),
            ),
            2,
        )
    return {
        "balance": balance,
        "used_today": used,
        "updated_at": int(balance_row["updated_at"]) if balance_row else 0,
        "expiring": [
            {
                "name": str(row["name"]),
                "remaining": round(float(row["remaining"]), 2),
                "expire_at": int(row["expire_at"]),
            }
            for row in pack_rows
        ],
    }


class AccountMaintenance:
    """给全部账号做的定时与手动操作，统一走这里以保持错峰。"""

    def __init__(
        self,
        *,
        config: Any,
        db: Any,
        accounts: Any,
        refresher: Any,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        shared: bool = False,
    ) -> None:
        self.config = config
        self.db = db
        self.accounts = accounts
        self.refresher = refresher
        self.transport = transport
        # shared=True 时同一维护任务用 SQLite 锁保证多 worker 只跑一份
        self._shared = bool(shared)
        self._running: set[str] = set()
        self._manual: set[str] = set()
        # 正在进行的任务已处理的账号数，给页面显示进度
        self._progress: dict[str, int] = {}
        # 模型目录的刷新入口和缓存由应用工厂在创建后接上
        self.catalog_for: Optional[Callable[[str], Any]] = None
        self.catalog_cache: Any = None
        # 模型拥堵探针的执行入口，由应用工厂接上（需要目录与账号）
        self.model_health_probe: Optional[Callable[[], Any]] = None

    # -- settings ---------------------------------------------------------

    @property
    def stagger_seconds(self) -> int:
        return max(0, int(getattr(self.config, "account_stagger_seconds", 0) or 0))

    @property
    def jitter_seconds(self) -> int:
        return max(0, int(getattr(self.config, "account_jitter_seconds", 0) or 0))

    @property
    def margin_seconds(self) -> int:
        hours = int(getattr(self.config, "token_refresh_margin_hours", 24) or 24)
        return max(1, min(24 * 14, hours)) * 3600

    def slots(self, job: str) -> list[str]:
        if job == "keepalive":
            text = normalize_time(getattr(self.config, "keepalive_time", ""))
            return [text] if text else []
        if job == "credits":
            return normalize_times(getattr(self.config, "credit_refresh_times", ""))
        if job == "catalogs":
            text = normalize_time(getattr(self.config, "catalog_refresh_time", ""))
            return [text] if text else []
        if job == "model_health":
            # 探针默认关闭；只有设置页打开后才进入每日计划
            if self.db.get_setting("model_health_probe", "0") != "1":
                return []
            text = normalize_time(getattr(self.config, "model_health_time", "09:00"))
            return [text] if text else []
        return []

    # -- stagger ----------------------------------------------------------

    def active(self) -> list[Any]:
        return [
            record for record in self.accounts.list() if record.status == STATUS_ACTIVE
        ]

    @staticmethod
    def order(records: list[Any]) -> list[Any]:
        # 每次打乱顺序，避免总是同一个账号先发请求
        shuffled = list(records)
        random.shuffle(shuffled)
        return shuffled

    def gap(self) -> float:
        return self.stagger_seconds + random.uniform(0, self.jitter_seconds)

    # -- token scheduling -------------------------------------------------

    def _token_remaining(self, record: Any, now: dt.datetime) -> Optional[int]:
        """令牌还有多少秒到期；没有刷新令牌或没有到期时间时返回 None。"""
        if not getattr(record, "has_refresh_token", False):
            return None
        expiry = getattr(record, "token_expires_at", None)
        if not expiry:
            return None
        return int(expiry) - int(now.timestamp())

    def _token_delay(self, record: Any) -> int:
        """这个账号的续期延迟（秒）：由账号与到期时间决定，重启后不变。"""

        seed = f"{record.id}|{getattr(record, 'token_expires_at', 0)}".encode()
        value = int.from_bytes(hashlib.blake2s(seed, digest_size=8).digest(), "big")
        return value % TOKEN_SPREAD_SECONDS

    def _token_queue(self, now: dt.datetime, *, save: bool = True) -> dict[str, int]:
        """令牌续期队列：进入提前量窗口的账号各排一个自己的时刻。

        真实客户端没有固定时刻的批量续期，续期时刻跟着各自的使用行为走。
        每个账号进入窗口后，按账号与到期时间算出的延迟（0 到
        TOKEN_SPREAD_SECONDS）再刷，同一批到期的账号不会挤在同一分钟。
        """
        if not self.refresher.enabled:
            return {}
        state = self._today_state(now)
        plan: dict[str, int] = {}
        for account_id, due_at in (state.get("token_plan") or {}).items():
            try:
                plan[str(account_id)] = int(due_at)
            except (TypeError, ValueError):
                continue
        stamp = int(now.timestamp())
        changed = False
        active = {record.id: record for record in self.active()}
        # 已停用、已删除或已续期成功的账号从队列里清掉
        for account_id in list(plan):
            record = active.get(account_id)
            remaining = self._token_remaining(record, now) if record else None
            if remaining is None or remaining > self.margin_seconds:
                plan.pop(account_id)
                changed = True
        for account_id, record in active.items():
            if account_id in plan:
                continue
            remaining = self._token_remaining(record, now)
            if remaining is None or remaining > self.margin_seconds:
                continue
            # 排队时刻 = 进入提前量窗口的时刻 + 该账号自己的延迟；
            # 已经贴近过期的账号不再等，立即处理
            if remaining <= SAFETY_WINDOW:
                plan[account_id] = stamp
            else:
                plan[account_id] = (
                    int(record.token_expires_at)
                    - self.margin_seconds
                    + self._token_delay(record)
                )
            changed = True
        if changed and save:
            state["token_plan"] = plan
            self._save_state(state)
        return plan

    @staticmethod
    def _token_due(now: dt.datetime, plan: dict[str, int]) -> set[str]:
        stamp = int(now.timestamp())
        return {account_id for account_id, due in plan.items() if due <= stamp}

    # -- persisted progress -----------------------------------------------

    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.db.get_setting(STATE_KEY))
        except (TypeError, ValueError):
            data = None
        state: dict[str, Any] = {
            "day": "",
            "done": {},
            "safety": "",
            "last": {},
            "token_plan": {},
        }
        if isinstance(data, dict):
            for key in state:
                if isinstance(data.get(key), type(state[key])):
                    state[key] = data[key]
        return state

    def _save_state(self, state: dict[str, Any]) -> None:
        self.db.set_setting(STATE_KEY, json.dumps(state, ensure_ascii=False))

    def _today_state(self, now: dt.datetime) -> dict[str, Any]:
        """当天的进度；跨天后清空已完成清单，但保留上次结果与续期队列。"""
        state = self._state()
        today = now.date().isoformat()
        if state["day"] != today:
            state = {
                "day": today,
                "done": {},
                "safety": "",
                "last": state["last"],
                "token_plan": state["token_plan"],
            }
        return state

    @staticmethod
    def _at(day: dt.date, text: str) -> int:
        hour, minute = (int(part) for part in text.split(":"))
        return int(dt.datetime.combine(day, dt.time(hour, minute)).timestamp())

    def next_run(self, job: str, now: Optional[dt.datetime] = None) -> Optional[int]:
        """这个任务下一次开始的时刻；没有配置时刻时为 None。"""
        slots = self.slots(job)
        if not slots:
            return None
        now = now or dt.datetime.now()
        state = self._today_state(now)
        done = state["done"].get(job, [])
        for slot in slots:
            if slot in done:
                continue
            start = self._at(now.date(), slot)
            return max(start, int(now.timestamp()))
        return self._at(now.date() + dt.timedelta(days=1), slots[0])

    def safety_due(self, now: dt.datetime, state: dict[str, Any]) -> bool:
        return state["safety"] != f"{state['day']} {now.hour}"

    def next_safety(self, now: Optional[dt.datetime] = None) -> int:
        """下一次兜底检查的时刻：本小时还没做过就是现在，否则是下一个整点。"""
        now = now or dt.datetime.now()
        if self.safety_due(now, self._today_state(now)):
            return int(now.timestamp())
        return int(
            (now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)).timestamp()
        )

    # -- scheduling -------------------------------------------------------

    async def poll_billing(self, now: Optional[dt.datetime] = None) -> int:
        """检查超过结算窗口仍未到账的成功请求，按模型倍率估算落账。"""
        now = now or dt.datetime.now()
        self._last_billing_scan = now.timestamp()
        window_seconds = max(1, int(getattr(self.config, "billing_window_seconds", 60) or 60))
        from .api_keys import estimate_stale_credits

        count = estimate_stale_credits(self.db, older_than=window_seconds)
        if count:
            logger.info("estimated credits for %s stale request(s)", count)
        return count

    async def tick(self, now: Optional[dt.datetime] = None) -> list[str]:
        """定时调用：到点的任务跑一轮。返回这次启动了哪些任务。"""
        now = now or dt.datetime.now()
        self.refresher.clear_expired_cooldowns()
        # 兜底扫描长期未结算的成功请求：默认每 5 秒检查一次，超过结算窗口就估算
        try:
            scan_seconds = max(
                1, int(getattr(self.config, "billing_scan_seconds", 5) or 5)
            )
            if now.timestamp() - float(getattr(self, "_last_billing_scan", 0.0)) >= scan_seconds:
                await self.poll_billing(now)
        except Exception:
            logger.debug("estimate stale credits failed", exc_info=True)
        # 每小时用真实账单校准一次估算系数（样本不足时自动跳过）
        try:
            if now.timestamp() - float(getattr(self, "_last_coef_fit", 0.0)) >= 3600:
                self._last_coef_fit = now.timestamp()
                from .api_keys import calibrate_estimate_coefficients

                result = calibrate_estimate_coefficients(self.db)
                logger.info("estimate coefficients: %s", result)
        except Exception:
            logger.debug("estimate calibration failed", exc_info=True)
        state = self._today_state(now)
        started: list[str] = []
        for job in SCHEDULED_JOBS:
            if job in self._running:
                continue
            done = state["done"].get(job, [])
            slot = next(
                (
                    text
                    for text in self.slots(job)
                    if text not in done
                    and self._at(now.date(), text) <= now.timestamp()
                ),
                None,
            )
            if slot is None:
                continue
            await self.run(job, "auto")
            state = self._today_state(now)
            state["done"].setdefault(job, []).append(slot)
            self._save_state(state)
            started.append(job)
        # 令牌续期按各账号自己的到期时间排队，不跟固定时刻；全局开关关闭时不排
        if self.refresher.enabled:
            plan = self._token_queue(now)
            due = self._token_due(now, plan)
            if due and "token" not in self._running:
                await self.run("token", "auto", only=due)
                started.append("token")
                # 没刷成的隔一段时间再排队，避免每 20 秒重试一次
                state = self._today_state(now)
                retry_at = int(now.timestamp()) + TOKEN_RETRY_SECONDS
                state["token_plan"] = {
                    account_id: retry_at if account_id in due else due_at
                    for account_id, due_at in plan.items()
                }
                self._save_state(state)
            if "token" not in self._running and self.safety_due(now, state):
                await self.run("token", "safety")
                state = self._today_state(now)
                state["safety"] = f"{state['day']} {now.hour}"
                self._save_state(state)
                started.append("safety")
        return started

    def start_manual(
        self,
        job: str,
        *,
        force: bool = False,
        only: Optional[set[str]] = None,
    ) -> bool:
        """在后台启动一轮手动任务；同一任务已在进行时返回 False。

        ``force`` 用于模型目录：连仍在有效期内的账号也重新拉取。
        ``only`` 限定只处理这些账号（后台按账号池刷新时用）；None 表示全部。
        """
        if (
            job not in JOB_ACTIONS
            and job not in {"catalogs", "model_health"}
        ) or job in self._running or job in self._manual:
            return False
        self._manual.add(job)
        trigger = "force" if force else "manual"
        asyncio.get_running_loop().create_task(
            self._manual_run(job, trigger, only)
        )
        return True

    async def _manual_run(
        self, job: str, trigger: str, only: Optional[set[str]] = None
    ) -> None:
        self._manual.discard(job)
        try:
            await self.run(job, trigger, only=only)
        except Exception:
            logger.exception("manual %s failed", job)

    async def run(
        self,
        job: str,
        trigger: str = "auto",
        *,
        only: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """跑一个维护任务；多 worker 时同一任务用跨进程锁保证只跑一份。"""

        if not self._shared:
            return await self._run_unlocked(job, trigger, only=only)
        name = f"maintenance:{job}"
        owner = runtime.owner_id(f"maint-{job}:")
        if not runtime.acquire_lock_wait(
            self.db, name, owner, ttl=1800.0, timeout=0.0
        ):
            now = int(time.time())
            return {
                "job": job,
                "trigger": trigger,
                "label": JOB_LABELS.get(job, job),
                "at": now,
                "finished": now,
                "total": 0,
                "ok": 0,
                "failed": 0,
                "skipped": 1,
                "items": [],
                "busy": True,
            }
        try:
            return await self._run_unlocked(job, trigger, only=only)
        finally:
            runtime.release_lock(self.db, name, owner)

    async def _run_unlocked(
        self,
        job: str,
        trigger: str = "auto",
        *,
        only: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        """跑一个维护任务。

        账号级任务（令牌/保活/积分）默认对全部启用账号各执行一遍；目录任务只
        用一个账号拉全局快照，按轮询顺序换账号。``only`` 用于令牌续期，只处理
        队列里到点的账号。
        """
        if job == "catalogs":
            return await self._run_catalogs(trigger)
        if job == "model_health":
            return await self._run_model_health(trigger)
        actions = JOB_ACTIONS[job]
        self._running.add(job)
        self._progress[job] = 0
        started = int(time.time())
        try:
            items: list[dict[str, Any]] = []
            previous = False
            records = self.active()
            if only is not None:
                records = [record for record in records if record.id in only]
            for record in self.order(records):
                self._progress[job] = len(items)
                # 不需要发请求的账号直接记为跳过，不占用错峰间隔
                noop = self._noop(actions, record, trigger)
                if noop:
                    items.append(self._item(record, "skipped", noop))
                    continue
                if previous:
                    await asyncio.sleep(self.gap())
                previous = True
                status = "ok"
                details: list[str] = []
                for action in actions:
                    action_status, detail = await self._act(action, record, job, trigger)
                    status = WORSE_STATUS[(status, action_status)]
                    if detail:
                        details.append(detail)
                items.append(self._item(record, status, "；".join(details)))
            summary = {
                "job": job,
                "trigger": trigger,
                "label": JOB_LABELS[job],
                "at": started,
                "finished": int(time.time()),
                "total": len(items),
                "ok": sum(1 for item in items if item["status"] == "ok"),
                "failed": sum(1 for item in items if item["status"] == "failed"),
                "skipped": sum(1 for item in items if item["status"] == "skipped"),
                "items": items,
            }
            # 兜底检查的结果单独存，不覆盖当天定时刷新的结果
            result_key = "safety" if trigger == "safety" else job
            state = self._state()
            state.setdefault("last", {})[result_key] = summary
            self._save_state(state)
            logger.info(
                "maintenance %s (%s): ok=%s failed=%s skipped=%s",
                job, trigger, summary["ok"], summary["failed"], summary["skipped"],
            )
            return summary
        finally:
            # 结果保存之后才解除「进行中」，否则状态查询会看到既没在跑也没有结果
            self._running.discard(job)
            self._progress.pop(job, None)

    @staticmethod
    def _item(record: Any, status: str, detail: str) -> dict[str, Any]:
        return {
            "account_id": record.id,
            "label": str(record.label or record.username or record.id),
            "status": status,
            "detail": detail,
        }

    def _noop(self, actions: tuple[str, ...], record: Any, trigger: str) -> str:
        """这一轮对这个账号是否完全不用请求上游；是的话返回跳过原因。"""
        if "token" in actions:
            return self._token_skip_reason(record, trigger)
        return ""

    # -- catalog rotation -------------------------------------------------
    # 目录是全局快照，只需要一个账号去拉。每次轮到下一个账号，轮完一圈再从头，
    # 这样不会长期只用同一个账号，也不会每次把所有账号都打一遍。

    def catalog_order(self) -> dict[str, Any]:
        try:
            data = json.loads(self.db.get_setting(CATALOG_STATE_KEY))
        except (TypeError, ValueError):
            data = None
        state: dict[str, Any] = {"order": [], "cursor": 0}
        if isinstance(data, dict):
            if isinstance(data.get("order"), list):
                state["order"] = [str(item) for item in data["order"]]
            if isinstance(data.get("cursor"), int) and data["cursor"] >= 0:
                state["cursor"] = data["cursor"]
        return state

    def _save_catalog_order(self, state: dict[str, Any]) -> None:
        self.db.set_setting(CATALOG_STATE_KEY, json.dumps(state, ensure_ascii=False))

    def _catalog_plan(self) -> tuple[list[str], int, dict[str, Any]]:
        """当前轮询顺序、游标和账号表；不写库，状态查询可以放心调用。"""
        records = self.active()
        if not records:
            return [], 0, {}
        by_id = {record.id: record for record in records}
        state = self.catalog_order()
        order = [item for item in state["order"] if item in by_id]
        for record in records:
            if record.id not in order:
                order.append(record.id)
        if not state["order"]:
            random.shuffle(order)
        return order, state["cursor"] % len(order), by_id

    def catalog_account(self, *, save: bool = True) -> Optional[Any]:
        """轮询里轮到的账号；顺序第一次运行时打乱后固定。"""
        order, cursor, by_id = self._catalog_plan()
        if not order:
            return None
        if save:
            self._save_catalog_order({"order": order, "cursor": cursor})
        return by_id[order[cursor]]

    def advance_catalog(self) -> None:
        """游标前进一位；拉取失败也前进，避免卡在坏账号上。"""
        state = self.catalog_order()
        if state["order"]:
            state["cursor"] = (state["cursor"] + 1) % len(state["order"])
            self._save_catalog_order(state)

    def catalog_next_run(self, now: Optional[dt.datetime] = None) -> Optional[int]:
        return self.next_run("catalogs", now)

    async def _run_catalogs(self, trigger: str = "auto") -> dict[str, Any]:
        """用一个账号拉全局目录快照，成功后把游标移到下一个账号。

        定时任务、手动刷新、启动补拉都走这里，所以任何一次都只发一组请求。
        """
        self._running.add("catalogs")
        self._progress["catalogs"] = 0
        started = int(time.time())
        items: list[dict[str, Any]] = []
        try:
            record = self.catalog_account()
            if record is None:
                summary = {
                    "job": "catalogs",
                    "trigger": trigger,
                    "label": JOB_LABELS["catalogs"],
                    "at": started,
                    "finished": int(time.time()),
                    "total": 0,
                    "ok": 0,
                    "failed": 1,
                    "skipped": 0,
                    "items": [
                        {
                            "account_id": "",
                            "label": "",
                            "status": "failed",
                            "detail": "没有可用账号",
                        }
                    ],
                }
            else:
                status, detail = await self._catalog(
                    record, force=trigger == "force"
                )
                items.append(self._item(record, status, detail))
                # 失败也前进：坏账号不能长期占着轮询位
                self.advance_catalog()
                self._progress["catalogs"] = 1
                summary = {
                    "job": "catalogs",
                    "trigger": trigger,
                    "label": JOB_LABELS["catalogs"],
                    "at": started,
                    "finished": int(time.time()),
                    "total": 1,
                    "ok": sum(1 for item in items if item["status"] == "ok"),
                    "failed": sum(1 for item in items if item["status"] == "failed"),
                    "skipped": sum(
                        1 for item in items if item["status"] == "skipped"
                    ),
                    "items": items,
                }
            state = self._state()
            state.setdefault("last", {})["catalogs"] = summary
            self._save_state(state)
            logger.info(
                "maintenance catalogs (%s): %s",
                trigger,
                items[0]["detail"] if items else "no account",
            )
            return summary
        finally:
            self._running.discard("catalogs")
            self._progress.pop("catalogs", None)

    async def _run_model_health(self, trigger: str = "auto") -> dict[str, Any]:
        """每天探测一次全部模型的拥堵状态；开关关闭时直接跳过。"""

        self._running.add("model_health")
        started = int(time.time())
        label = JOB_LABELS["model_health"]
        try:
            enabled = self.db.get_setting("model_health_probe", "0") == "1"
            if not enabled or self.model_health_probe is None:
                summary = {
                    "job": "model_health",
                    "trigger": trigger,
                    "label": label,
                    "at": started,
                    "finished": int(time.time()),
                    "total": 0,
                    "ok": 0,
                    "failed": 0,
                    "skipped": 1,
                    "items": [],
                    "detail": "探针未开启",
                }
            else:
                result = await self.model_health_probe()
                items = list(result.get("items") or [])
                ok = sum(1 for item in items if item.get("status") != "unknown")
                failed = sum(1 for item in items if item.get("status") == "unknown")
                summary = {
                    "job": "model_health",
                    "trigger": trigger,
                    "label": label,
                    "at": started,
                    "finished": int(result.get("finished") or time.time()),
                    "total": len(items),
                    "ok": ok,
                    "failed": failed,
                    "skipped": 0,
                    "items": items,
                }
            state = self._state()
            state.setdefault("last", {})["model_health"] = summary
            self._save_state(state)
            logger.info(
                "maintenance model_health (%s): total=%s ok=%s failed=%s",
                trigger,
                summary["total"],
                summary["ok"],
                summary["failed"],
            )
            return summary
        finally:
            self._running.discard("model_health")
            self._progress.pop("model_health", None)

    async def _act(
        self, action: str, record: Any, job: str, trigger: str
    ) -> tuple[str, str]:
        try:
            if action == "token":
                return await self._token(record, trigger)
            if action == "catalog":
                return await self._catalog(record)
            secrets = self.accounts.get_secrets(record.id)
            if not secrets.token:
                return "failed", "账号没有令牌"
            if action == "profile":
                return await self._profile(record, secrets.token)
            return await self._credits(record, secrets.token)
        except Exception as exc:
            logger.exception("maintenance action %s failed for %s", action, record.id)
            detail = f"{type(exc).__name__}: {str(exc)[:120]}"
            # 目录失败已在 _catalog 里记过，这里只补保活与积分的异常
            event = ACTION_FAILURE_EVENTS.get(action)
            if event:
                self.accounts.log_event(record.id, event, detail)
            return "failed", detail

    def _token_skip_reason(self, record: Any, trigger: str) -> str:
        """定时刷新和兜底检查只处理快到期的令牌；返回空串表示需要刷新。"""
        if trigger == "manual":
            return ""
        if not record.has_refresh_token:
            return "没有刷新令牌"
        limit = SAFETY_WINDOW if trigger == "safety" else self.margin_seconds
        secrets = self.accounts.get_secrets(record.id)
        remaining = int(secrets.token_expires_at or 0) - int(time.time())
        if remaining > limit:
            return f"令牌还有 {remaining // 3600} 小时才到期"
        return ""

    async def _catalog(
        self, record: Any, force: bool = False
    ) -> tuple[str, str]:
        if self.catalog_for is None:
            return "skipped", "模型目录刷新没有接入"
        try:
            result = await asyncio.to_thread(
                self.catalog_for, record.id, force
            )
        except Exception as exc:
            self.accounts.log_event(
                record.id, "catalog_refresh_failed", f"{type(exc).__name__}: {str(exc)[:120]}"
            )
            raise
        count = int(result.get("model_count") or 0) if isinstance(result, dict) else 0
        if not count:
            self.accounts.log_event(record.id, "catalog_refresh_failed", "没有取到模型目录")
            return "failed", "没有取到模型目录"
        self.accounts.log_event(
            record.id, "catalog_refresh_ok", f"目录已更新（{count} 个条目）"
        )
        return "ok", f"目录已更新（{count} 个条目）"

    async def _token(self, record: Any, trigger: str) -> tuple[str, str]:
        force = trigger == "manual"
        result = await asyncio.to_thread(self.refresher.refresh, record.id, force=force)
        if result.ok and not result.skipped:
            how = "原生接口" if result.endpoint == "native" else "旧接口"
            return "ok", f"令牌已刷新（{how}）"
        if result.skipped:
            detail = result.message
            if result.message == "waiting to retry":
                detail = f"上次刷新失败，{max(1, result.retry_after // 60)} 分钟后重试"
                self.accounts.log_event(record.id, "token_refresh_skipped", detail)
            elif result.message == "not due":
                detail = "令牌未到刷新时间"
            return "skipped", detail
        detail = result.message or "刷新失败"
        if result.retry_after:
            detail = f"{detail}（{max(1, result.retry_after // 60)} 分钟后重试）"
        return "failed", detail

    async def _profile(self, record: Any, token: str) -> tuple[str, str]:
        result = await activity.user_info(
            self.config, token, transport=self.transport
        )
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if not result.get("ok"):
            detail = str(result.get("message") or "资料获取失败")
            self.accounts.log_event(record.id, "keepalive_failed", detail)
            return "failed", detail
        name = ""
        for key in PROFILE_NAME_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                name = value.strip()
                break
        if name and name != record.username:
            self.accounts.update_profile(record.id, username=name)
        detail = f"账号正常（{name or record.username or '未命名'}）"
        self.accounts.log_event(record.id, "keepalive_ok", detail)
        return "ok", detail

    async def _credits(self, record: Any, token: str) -> tuple[str, str]:
        device = self.accounts.get_device(record.id)
        result = await activity.credit_usage(
            self.config, token, device, transport=self.transport
        )
        if not result.get("ok"):
            detail = str(result.get("message") or "积分获取失败")
            self.accounts.log_event(record.id, "credit_refresh_failed", detail)
            return "failed", detail
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        balance, _ = apply_credit_usage(self.db, record.id, data)
        plan = extract_plan(data, record.plan)
        if plan and plan != record.plan:
            self.accounts.update_profile(record.id, plan=plan)
        detail = "积分已更新" if balance is None else f"余额 {balance:g}"
        self.accounts.log_event(record.id, "credit_refresh_ok", detail)
        return "ok", detail

    # -- status -----------------------------------------------------------

    def endpoint_summary(self) -> dict[str, int]:
        """各账号的令牌刷新走哪个接口。"""
        summary = {"native": 0, "legacy": 0, "unknown": 0}
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'refresh:endpoint:%'"
            ).fetchall()
        remembered = {str(row["key"]).rsplit(":", 1)[-1]: str(row["value"]) for row in rows}
        for record in self.active():
            value = remembered.get(record.id, "")
            if value == "native":
                summary["native"] += 1
            elif value == "legacy":
                summary["legacy"] += 1
            else:
                summary["unknown"] += 1
        return summary

    def status(self, now: Optional[dt.datetime] = None) -> dict[str, Any]:
        now = now or dt.datetime.now()
        # 先取运行状态再读持久化结果：任务完成时先把结果落库、再解除「进行中」，
        # 反过来读会在两者之间出现 running=False 但 last 仍是旧值（看起来像
        # 任务没有产出结果）。
        running_now = {job: self.is_running(job) for job in JOB_LABELS}
        last = self._state().get("last") or {}
        total = len(self.active())
        # 下次轮到哪个账号拉目录，给设置页显示用（只读，不写库）
        pending_catalog = self.catalog_account(save=False)
        next_account = (
            {
                "account_id": pending_catalog.id,
                "label": str(
                    pending_catalog.label
                    or pending_catalog.username
                    or pending_catalog.id
                ),
            }
            if pending_catalog is not None
            else None
        )
        # 令牌续期没有固定时刻：下次就是队列里最早到点的账号
        token_plan = self._token_queue(now, save=False)
        token_next = min(token_plan.values()) if token_plan else None
        if token_next is not None:
            token_next = max(token_next, int(now.timestamp()))
        jobs = {}
        for job, label in JOB_LABELS.items():
            running = running_now.get(job, False)
            jobs[job] = {
                "label": label,
                "slots": self.slots(job) if job in SCHEDULED_JOBS else [],
                "next_run": (
                    token_next
                    if job == "token"
                    else self.next_run(job, now) if job in SCHEDULED_JOBS else None
                ),
                "running": running,
                "progress": {"done": self._progress.get(job, 0), "total": total}
                if running
                else None,
                "last": last.get(job),
            }
        return {
            "ok": True,
            "stagger_seconds": self.stagger_seconds,
            "jitter_seconds": self.jitter_seconds,
            "token_refresh_margin_hours": self.margin_seconds // 3600,
            "keepalive_time": getattr(self.config, "keepalive_time", ""),
            "credit_refresh_times": self.slots("credits"),
            "catalog_refresh_time": getattr(self.config, "catalog_refresh_time", ""),
            "catalog_account": next_account,
            "invalid_times": {
                "keepalive_time": bool(getattr(self.config, "keepalive_time", ""))
                and not self.slots("keepalive"),
                "credit_refresh_times": bool(getattr(self.config, "credit_refresh_times", ""))
                and not self.slots("credits"),
                "catalog_refresh_time": bool(
                    getattr(self.config, "catalog_refresh_time", "")
                )
                and not self.slots("catalogs"),
            },
            "safety": {
                "next_run": self.next_safety(now)
                if self.refresher.enabled
                else None,
                "last": last.get("safety"),
            },
            "jobs": jobs,
            "endpoints": self.endpoint_summary(),
        }

    def is_running(self, job: str) -> bool:
        return job in self._running or job in self._manual
