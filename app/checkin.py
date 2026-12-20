"""每日签到：按设备号限流的规则处理与自动签到。"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import re
import time
from typing import Any, Optional

import httpx

from .accounts.store import STATUS_ACTIVE
from .upstream import activity

logger = logging.getLogger(__name__)

# 收到限流后这段时间内不再提交：紧接着重试会延长上游的限流窗口
COOLDOWN_SECONDS = 15 * 60
# 自动签到当天给未签成的账号补签的间隔
RETRY_SECONDS = 30 * 60
# 账号之间的间隔，避免同一出口集中提交
ACCOUNT_GAP_SECONDS = 3
# 当天最晚的发起时间，过了就等第二天
LAST_RUN = dt.time(23, 30)
DEFAULT_TIME = "09:00"
STATE_KEY = "checkin_auto_state"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def normalize_time(value: Any) -> str:
    """校验「HH:MM」写法，不合法时返回空串。"""
    text = str(value or "").strip()
    return text if _TIME_RE.match(text) else ""


def _label(record: Any) -> str:
    return str(record.label or record.username or record.id)


# 上游不同接口对签到奖励的字段名不一致，按顺序取第一个正数
AMOUNT_FIELDS = ("credits", "extra_credits", "total_credits", "reward")


def checkin_amount(data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    for key in AMOUNT_FIELDS:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return value
    return None


class CheckinService:
    """给一个账号签到，并处理上游按设备号的限流。"""

    def __init__(
        self,
        *,
        config: Any,
        db: Any,
        accounts: Any,
        pools: Any = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.config = config
        self.db = db
        self.accounts = accounts
        self.pools = pools
        self.transport = transport
        # 一整轮签到结束后调用，参数是这轮签到成功的账号；由应用层接到
        # 积分校准上，签到奖励和当日消耗立刻反映到余额。
        self.after_pass: Optional[Any] = None

    def generation(self, account_id: str) -> int:
        """这个账号当前的签到设备号用到第几代。"""
        raw = self.db.get_setting(f"checkin:generation:{account_id}")
        try:
            return max(0, int(json.loads(raw)))
        except (TypeError, ValueError):
            return 0

    def rotate(self, account_id: str) -> int:
        generation = self.generation(account_id) + 1
        self.db.set_setting(
            f"checkin:generation:{account_id}", json.dumps(generation)
        )
        return generation

    def cooldown_remaining(self, account_id: str, now: Optional[int] = None) -> int:
        """距离可以再次提交还有多少秒，0 表示现在就可以。"""
        raw = self.db.get_setting(f"checkin:blocked_until:{account_id}")
        try:
            until = int(json.loads(raw))
        except (TypeError, ValueError):
            return 0
        return max(0, until - int(now or time.time()))

    @staticmethod
    def _day_window(now: Optional[int] = None) -> tuple[int, int]:
        """now 所在那一天的起止时间戳（本地时区）。"""
        moment = dt.datetime.fromtimestamp(now) if now else dt.datetime.now()
        start = dt.datetime.combine(moment.date(), dt.time.min)
        return int(start.timestamp()), int((start + dt.timedelta(days=1)).timestamp())

    def signed_today(self, account_id: str, now: Optional[int] = None) -> bool:
        """今天已有签到记录：签到成功或在状态查询里上游已报今日已签。"""
        if not account_id:
            return False
        start, end = self._day_window(now)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT 1 FROM account_events WHERE account_id = ? "
                "AND event IN ('checkin_ok', 'checkin_already') "
                "AND created_at >= ? AND created_at < ? LIMIT 1",
                (account_id, start, end),
            ).fetchone()
        return row is not None

    def signed_today_ids(self, now: Optional[int] = None) -> list[str]:
        """今天有签到记录的账号 id 列表。"""
        start, end = self._day_window(now)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT DISTINCT account_id FROM account_events "
                "WHERE event IN ('checkin_ok', 'checkin_already') "
                "AND created_at >= ? AND created_at < ? AND account_id IS NOT NULL",
                (start, end),
            ).fetchall()
        return [str(row["account_id"]) for row in rows if row["account_id"]]

    def _block(self, account_id: str) -> int:
        until = int(time.time()) + COOLDOWN_SECONDS
        self.db.set_setting(f"checkin:blocked_until:{account_id}", json.dumps(until))
        return until

    def record_credit(self, account_id: str, amount: Any) -> float:
        """记一笔签到收入，当天只记一次；返回实际记入的金额。

        上游不保证在签到响应或状态里返回金额。这种情况也要记一条 0 值
        （reason 带 unknown 标记），否则会出现「今日已签」但收支里什么都没有。

        真实金额若由后续余额上涨发现，会由 maintenance 补记成充值记录。
        """

        try:
            value = float(amount)
        except (TypeError, ValueError):
            value = 0.0
        if not math.isfinite(value) or value <= 0:
            value = 0.0
        reason = "checkin" if value > 0 else "checkin:unknown"
        start = int(dt.datetime.combine(dt.date.today(), dt.time.min).timestamp())
        with self.db.tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM credit_events WHERE account_id = ? "
                "AND reason LIKE 'checkin%' AND created_at >= ? LIMIT 1",
                (account_id, start),
            ).fetchone()
            if exists:
                return 0
            conn.execute(
                "INSERT INTO credit_events(account_id, amount, reason, created_at) "
                "VALUES(?,?,?,?)",
                (account_id, value, reason, int(time.time())),
            )
        return value

    async def run(self, record: Any) -> dict[str, Any]:
        """查状态并在未签时提交签到。

        限流冷却期内直接返回剩余时间，不向上游发请求；被限流时换下一代设备号
        并进入冷却。
        """
        base: dict[str, Any] = {
            "account_id": record.id,
            "account_label": _label(record),
            "ok": False,
            "already": False,
            "claimed": False,
            "rate_limited": False,
            "code": 0,
            "message": "",
            "income": 0,
            "generation": self.generation(record.id),
        }
        # 今天已经有签到记录就不再查询/提交上游，直接按已签返回
        if self.signed_today(record.id):
            return {
                **base,
                "ok": True,
                "already": True,
                "message": "already checked in",
            }
        remaining = self.cooldown_remaining(record.id)
        if remaining > 0:
            retry_in = max(1, math.ceil(remaining / 60))
            self.accounts.log_event(
                record.id,
                "checkin_rate_limited",
                f"限流冷却中，{retry_in} 分钟后再试",
            )
            return {
                **base,
                "rate_limited": True,
                "retry_in": retry_in,
                "message": "签到设备号被限流",
            }
        secrets = self.accounts.get_secrets(record.id)
        if not secrets.token:
            self.accounts.log_event(record.id, "checkin_failed", "账号没有令牌")
            return {**base, "message": "account has no token"}
        identity = str(record.user_id or record.id)
        token = secrets.token
        generation = base["generation"]
        transport = self.transport

        async def query() -> dict[str, Any]:
            status = await activity.checkin_status(
                self.config, token, identity, generation=generation, transport=transport
            )
            return status.get("data") if isinstance(status.get("data"), dict) else {}

        data = await query()
        if data.get("checked_in") or data.get("did_checked_in"):
            amount = checkin_amount(data)
            self.accounts.log_event(record.id, "checkin_already", "今日已签")
            return {
                **base,
                "ok": True,
                "already": True,
                "message": "already checked in",
                "income": self.record_credit(record.id, amount),
            }
        claim = await activity.checkin_claim(
            self.config, token, identity, generation=generation, transport=transport
        )
        claim_data = claim.get("data") if isinstance(claim.get("data"), dict) else {}
        if claim.get("rate_limited"):
            generation = self.rotate(record.id)
            until = self._block(record.id)
            retry_in = max(1, math.ceil((until - time.time()) / 60))
            self.accounts.log_event(
                record.id,
                "checkin_rate_limited",
                f"设备号被限流，已更换设备号，{retry_in} 分钟后再试",
            )
            return {
                **base,
                "rate_limited": True,
                "code": claim.get("code") or 0,
                "message": claim.get("message") or "",
                "generation": generation,
                "retry_in": retry_in,
            }
        claimed = bool(claim.get("ok")) and not claim_data.get("risk")
        amount = checkin_amount(claim_data)
        if claimed and not amount:
            # 提交成功的响应里不带积分数，再查一次状态拿到金额
            refreshed = await query()
            amount = checkin_amount(refreshed)
        income = self.record_credit(record.id, amount) if claimed else 0
        if claimed:
            self.accounts.log_event(
                record.id, "checkin_ok", f"签到成功，获得 {income:g} 积分"
            )
        else:
            self.accounts.log_event(
                record.id,
                "checkin_failed",
                claim.get("message") or "签到失败",
            )
        return {
            **base,
            "ok": bool(claim.get("ok")),
            "claimed": claimed,
            "code": claim.get("code") or 0,
            "message": claim.get("message") or "",
            "risk": bool(claim_data.get("risk")),
            "income": income,
        }


class AutoCheckin:
    """每天在设定时刻给启用账号签到，当天没签成的按间隔补签。

    账号池可以单独关闭自动签到（未分组账号另有开关），被排除的账号不查询、
    不提交，也不进入补签队列。进度和结果保存在数据库里，服务重启后接着当天
    的进度走。
    """

    def __init__(self, service: CheckinService) -> None:
        self.service = service
        self._running = False

    @property
    def config(self) -> Any:
        return self.service.config

    def scheduled_time(self) -> Optional[dt.time]:
        text = normalize_time(
            getattr(self.config, "checkin_auto_time", "") or DEFAULT_TIME
        )
        if not text:
            return None
        hour, minute = (int(part) for part in text.split(":"))
        return dt.time(hour, minute)

    def _enabled(self) -> bool:
        return bool(getattr(self.config, "checkin_auto", False))

    def _pool_enabled_map(self) -> dict[str, bool]:
        pools = getattr(self.service, "pools", None)
        if pools is not None:
            return {pool.id: bool(pool.checkin_enabled) for pool in pools.list()}
        with self.service.db.read() as conn:
            rows = conn.execute(
                "SELECT id, checkin_enabled FROM account_pools"
            ).fetchall()
        return {str(row["id"]): bool(row["checkin_enabled"]) for row in rows}

    def _split_accounts(self) -> tuple[list[Any], list[Any]]:
        """返回（参与自动签到的启用账号，被号池排除的启用账号）。"""
        pool_map = self._pool_enabled_map()
        ungrouped = bool(getattr(self.config, "checkin_ungrouped", True))
        included: list[Any] = []
        excluded: list[Any] = []
        for record in self.service.accounts.list():
            if record.status != STATUS_ACTIVE:
                continue
            if not record.pool_id:
                allowed = ungrouped
            else:
                # 池已被删除的账号按未分组处理
                allowed = pool_map.get(record.pool_id, ungrouped)
            (included if allowed else excluded).append(record)
        return included, excluded

    def _accounts(self) -> list[Any]:
        """自动签到覆盖的账号：启用的、且所在账号池允许自动签到的账号。"""
        return self._split_accounts()[0]

    @staticmethod
    def _covered_ids(state: dict[str, Any]) -> set[str]:
        last = state.get("last") or {}
        return {
            str(item.get("account_id"))
            for item in last.get("items") or []
            if item.get("status") == "signed"
        }

    def _has_new_eligible(self, state: dict[str, Any]) -> bool:
        eligible = {record.id for record in self._accounts()}
        return bool(eligible - self._covered_ids(state))

    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.service.db.get_setting(STATE_KEY))
        except (TypeError, ValueError):
            data = None
        state: dict[str, Any] = {"day": "", "last_run": 0, "done": False, "last": None}
        if isinstance(data, dict):
            for key in state:
                if key in data:
                    state[key] = data[key]
        return state

    def _save_state(self, state: dict[str, Any]) -> None:
        self.service.db.set_setting(
            STATE_KEY, json.dumps(state, ensure_ascii=False)
        )

    @staticmethod
    def _run_at(day: dt.date, at: dt.time) -> int:
        return int(dt.datetime.combine(day, at).timestamp())

    def next_run(self, now: Optional[dt.datetime] = None) -> Optional[int]:
        """下一次发起签到的时间；未开启或时刻无效时为 None。"""
        at = self.scheduled_time()
        if not self._enabled() or not at:
            return None
        now = now or dt.datetime.now()
        state = self._state()
        today = now.date().isoformat()
        today_run = self._run_at(now.date(), at)
        if state["day"] == today and state["done"]:
            if not self._has_new_eligible(state):
                return self._run_at(now.date() + dt.timedelta(days=1), at)
            # 当天跑完后又有账号进入可签范围（如重新开启号池）：立即补一轮
            return max(today_run, int(now.timestamp()))
        if now.timestamp() < today_run:
            return today_run
        # 今天已到点：首次立即执行，之后按补签间隔
        if state["day"] == today and state["last_run"]:
            candidate = int(state["last_run"]) + RETRY_SECONDS
        else:
            candidate = int(now.timestamp())
        if candidate >= self._run_at(now.date(), LAST_RUN):
            return self._run_at(now.date() + dt.timedelta(days=1), at)
        return candidate

    async def tick(self, now: Optional[dt.datetime] = None) -> bool:
        """定时调用：到点就跑一轮。返回这次是否发起了签到。"""
        at = self.scheduled_time()
        if not self._enabled() or not at or self._running:
            return False
        now = now or dt.datetime.now()
        if now.time() < at or now.time() >= LAST_RUN:
            return False
        state = self._state()
        today = now.date().isoformat()
        if state["day"] == today:
            if state["done"]:
                if not self._has_new_eligible(state):
                    return False
                # 重新开启号池或新增账号后，当天可以直接补一轮
                state["last_run"] = 0
            if state["last_run"] and int(now.timestamp()) - int(state["last_run"]) < RETRY_SECONDS:
                return False
        await self.run_pass("auto", now=now)
        return True

    async def run_pass(
        self, trigger: str = "auto", now: Optional[dt.datetime] = None
    ) -> dict[str, Any]:
        """给参与自动签到的启用账号各签到一次，返回这一轮的结果。"""
        self._running = True
        moment = now or dt.datetime.now()
        started = int(moment.timestamp())
        today = moment.date().isoformat()
        items: list[dict[str, Any]] = []
        pending: list[str] = []
        previous = False
        included, excluded = self._split_accounts()
        try:
            for record in included:
                if previous:
                    await asyncio.sleep(ACCOUNT_GAP_SECONDS)
                previous = True
                remaining = self.service.cooldown_remaining(record.id)
                if remaining > 0:
                    items.append(
                        {
                            "account_id": record.id,
                            "label": _label(record),
                            "status": "cooldown",
                            "detail": f"限流冷却中，{math.ceil(remaining / 60)} 分钟后再试",
                        }
                    )
                    pending.append(record.id)
                    continue
                result = await self.service.run(record)
                if result["claimed"] or result["already"]:
                    status = "signed"
                    detail = (
                        "今日已签"
                        if result["already"]
                        else f"签到成功，获得 {result['income']:g} 积分"
                    )
                elif result["rate_limited"]:
                    status = "rate_limited"
                    detail = (
                        f"设备号被限流，已更换设备号，{result['retry_in']} 分钟后再试"
                    )
                else:
                    status = "failed"
                    detail = result.get("message") or "签到失败"
                items.append(
                    {
                        "account_id": record.id,
                        "label": _label(record),
                        "status": status,
                        "detail": detail,
                    }
                )
                if status != "signed":
                    pending.append(record.id)
        finally:
            self._running = False
        summary = {
            "at": started,
            "trigger": trigger,
            "day": today,
            "total": len(items),
            "signed": sum(1 for item in items if item["status"] == "signed"),
            "rate_limited": sum(
                1 for item in items if item["status"] in {"rate_limited", "cooldown"}
            ),
            "failed": sum(1 for item in items if item["status"] == "failed"),
            "pending": len(pending),
            # 所在账号池关闭了自动签到、本轮直接跳过的账号数
            "skipped": len(excluded),
            "items": items,
        }
        state = self._state()
        if state.get("day") != today:
            state = {"day": today, "last_run": 0, "done": False}
        state["last"] = summary
        if trigger == "auto":
            state["last_run"] = started
            state["done"] = not pending
        self._save_state(state)
        logger.info(
            "check-in pass finished: trigger=%s signed=%s rate_limited=%s failed=%s pending=%s",
            trigger, summary["signed"], summary["rate_limited"], summary["failed"], summary["pending"],
        )
        signed = [item["account_id"] for item in items if item["status"] == "signed"]
        hook = getattr(self.service, "after_pass", None)
        if hook:
            try:
                hook(signed)
            except Exception:
                logger.debug("check-in post action failed", exc_info=True)
        return summary

    def status(self) -> dict[str, Any]:
        """给设置页看的自动签到状态。"""
        state = self._state()
        today = dt.date.today().isoformat()
        included, excluded = self._split_accounts()
        cooldown = {
            record.id: self.service.cooldown_remaining(record.id)
            for record in included
            if self.service.cooldown_remaining(record.id) > 0
        }
        pending: list[str] = []
        if state.get("day") == today:
            last = state.get("last") or {}
            blocked = [
                item["account_id"]
                for item in last.get("items") or []
                if item.get("status") in {"rate_limited", "cooldown", "failed"}
            ]
            # 今天还没出现在上一轮结果里的可签账号（例如刚重新开启的号池）
            covered = self._covered_ids(state) | set(blocked)
            fresh = [
                record.id for record in included if record.id not in covered
            ]
            pending = blocked + fresh
        return {
            "ok": True,
            "enabled": self._enabled(),
            "time": getattr(self.config, "checkin_auto_time", "") or DEFAULT_TIME,
            "time_valid": self.scheduled_time() is not None,
            "next_run": self.next_run(),
            "running": self._running,
            "last": state.get("last"),
            "pending": pending,
            "cooldown": cooldown,
            "eligible": len(included),
            "skipped": len(excluded),
        }
