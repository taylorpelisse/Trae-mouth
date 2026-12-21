"""原生工具链的缓存账单拆分。

上游账单只按会话累计，原生工具链的 create/commit 共用一个会话。这里在
每轮发起前取一次基线，用两次基线之差还原该轮的真实用量；账单结算有延迟
时先保留待结算状态，后台轮询补齐，不用比例估算硬凑。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

ZERO = {"input_tokens": 0, "cached_tokens": 0, "credits": 0.0}

Fetch = Callable[[str, str], Awaitable[Optional[dict[str, Any]]]]
# 回调参数：request_id、缓存 token、积分、是否估算
Inject = Callable[[str, int, float, bool], None]
# 上游不再给出增量时的估算：账号 + 本轮 prompt + 模型，另带本轮的输出与缓存
# token（关键字参数）→ (缓存 token, 积分)
Estimate = Callable[..., tuple[int, float]]


@dataclass
class Round:
    request_id: str
    prompt_tokens: int = 0
    # 这条用量记录在 usage_events 里写入的单轮 prompt（V5 多轮请求的累加值
    # 只用于积分分摊，缓存命中要按单轮输入折算）
    reported_prompt: int = 0
    # 积分分摊的权重：按未缓存输入、缓存输入、输出各自的单价折算；
    # 为 0 时退回按输入 token 平均分。
    cost_weight: float = 0.0
    # 本轮累计的输出与缓存 token：没有账单、只能估算时让估算计入输出
    completion_tokens: int = 0
    cached_tokens: int = 0
    baseline: dict[str, Any] = field(default_factory=lambda: dict(ZERO))


@dataclass
class State:
    session_id: str
    token: str
    account_id: str = ""
    model: str = ""
    rounds: list[Round] = field(default_factory=list)
    floor: dict[str, Any] = field(default_factory=lambda: dict(ZERO))
    updated_at: float = field(default_factory=time.time)
    poll_task: Optional[asyncio.Task] = None
    # 上一轮的结算查询：与本次上游请求并行，after() 再等它
    settle_task: Optional[asyncio.Task] = None


def _pending(task: Optional[asyncio.Task]) -> bool:
    return task is not None and not task.done()


class NativeBillingTracker:
    """按轮拆分原生会话账单；单实例内存状态即可。"""

    def __init__(
        self,
        fetch: Fetch,
        inject: Inject,
        *,
        poll_interval: float = 5.0,
        settle_grace: float = 12.0,
        # 正常结算几十秒内到账；超大会话是上游封顶、等再久也没有增量，
        # 60 秒后仍无增量就按估算落账，别白等也别一直显示「—」。
        poll_timeout: float = 60.0,
        # 上一轮的结算查询与本次上游请求并行发出，只给很短的时间：
        # 查不到就用上次轮询的总量当基线，差量留给后台 _poll 补。
        fetch_timeout: float = 0.8,
        # 后台轮询不受首字影响，给足时间：大上下文（几十万 token）的账单
        # 往往要几秒才出来，按首字那种短超时会一直查不到、最后记成未结算。
        poll_fetch_timeout: float = 10.0,
        # 上游对超大会话不再给出按轮增量时，用账号最近单价折算；不需要估算可不传
        estimate: Optional[Estimate] = None,
        # 窗口秒数可在运行时由设置改变；不传就用 poll_timeout
        timeout_provider: Optional[Callable[[], float]] = None,
        # 轮询间隔秒数同样跟随设置，改了下一轮查询立即生效
        poll_interval_provider: Optional[Callable[[], float]] = None,
    ) -> None:
        self.fetch = fetch
        self.estimate = estimate
        self.timeout_provider = timeout_provider
        self.poll_interval_provider = poll_interval_provider
        self.inject = inject
        self.poll_interval = poll_interval
        self.settle_grace = settle_grace
        self.poll_timeout = poll_timeout
        self.fetch_timeout = fetch_timeout
        self.poll_fetch_timeout = poll_fetch_timeout
        self._states: dict[str, State] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # -- state ---------------------------------------------------------

    def _state(
        self, session_id: str, token: str, account_id: str = "", model: str = ""
    ) -> State:
        state = self._states.get(session_id)
        if state is None:
            state = State(
                session_id=session_id, token=token, account_id=account_id, model=model
            )
            self._states[session_id] = state
        state.token = token
        if account_id:
            state.account_id = account_id
        if model:
            state.model = model
        state.updated_at = time.time()
        return state

    def _lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def _totals(
        self, state: State, timeout: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        try:
            result = await asyncio.wait_for(
                self.fetch(state.token, state.session_id),
                timeout=self.fetch_timeout if timeout is None else timeout,
            )
        except Exception:
            logger.debug("native billing baseline failed", exc_info=True)
            return None
        if not result:
            return None
        return {
            "input_tokens": int(result.get("input_tokens") or 0),
            "cached_tokens": int(result.get("cached_tokens") or 0),
            "credits": float(result.get("credits") or 0.0),
        }

    # -- public --------------------------------------------------------

    async def before(
        self,
        session_id: str,
        token: str,
        request_id: str,
        account_id: str = "",
        model: str = "",
    ) -> None:
        """请求发出前登记本轮；上一轮的结算查询与上游请求并行，不挡首字。

        上游要等本轮生成完才会计入它的用量，所以结算查询和上游请求同时
        发出，取到的仍是「本轮之前」的总量；查询受 fetch_timeout 限制。
        """

        if not session_id or not token:
            return
        state = self._state(session_id, token, account_id, model)
        async with self._lock(session_id):
            # 失败/中断的轮次没有 prompt，留着会阻塞后续结算
            state.rounds = [
                item for item in state.rounds if item.prompt_tokens > 0
            ]
            state.rounds.append(
                Round(request_id=request_id, baseline=dict(state.floor))
            )
            # 已有查询在途时不必再发：它返回时只结算有 prompt 的旧轮次
            if len(state.rounds) > 1 and not _pending(state.settle_task):
                state.settle_task = asyncio.create_task(
                    self._settle_previous(state)
                )

    async def _settle_previous(self, state: State) -> None:
        """查一次上游总量，把能确认的旧轮次先结算掉。"""

        totals = await self._totals(state)
        if not totals:
            return
        async with self._lock(state.session_id):
            self._settle(state, totals, force=False)

    async def after(
        self,
        session_id: str,
        request_id: str,
        prompt_tokens: int,
        reported_prompt: int = 0,
        cost_weight: float = 0.0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
    ) -> None:
        """记录本轮 prompt 并启动后台结算轮询。

        ``prompt_tokens`` 是计费权重（V5 多轮请求是各轮输入之和），
        ``reported_prompt`` 是写入用量记录的单轮 prompt；不传或为 0 时
        两者相同。``cost_weight`` 大于 0 时取代 ``prompt_tokens`` 作为分摊权重。
        """

        if not session_id or not request_id:
            return
        state = self._states.get(session_id)
        if state is None:
            logger.warning(
                "native billing round lost: usage=%s request=%s (no baseline state)",
                session_id,
                request_id,
            )
            return
        # 上一轮的结算查询还在路上时先等它收尾：本轮用量此刻还没进上游账单
        pending = state.settle_task
        state.settle_task = None
        if _pending(pending):
            try:
                await pending
            except asyncio.CancelledError:
                if not pending.cancelled():
                    raise
            except Exception:
                logger.debug("native billing settle failed", exc_info=True)
        found = False
        async with self._lock(session_id):
            for item in state.rounds:
                if item.request_id == request_id:
                    item.prompt_tokens = max(0, int(prompt_tokens or 0))
                    item.reported_prompt = max(0, int(reported_prompt or 0))
                    item.cost_weight = max(0.0, float(cost_weight or 0.0))
                    item.completion_tokens = max(0, int(completion_tokens or 0))
                    item.cached_tokens = max(0, int(cached_tokens or 0))
                    found = True
                    break
        if found:
            self._ensure_poll(state)
        else:
            logger.warning(
                "native billing round lost: usage=%s request=%s (round not registered)",
                session_id,
                request_id,
            )

    async def close(self) -> None:
        # 在途的结算查询让它跑完：最多再等 fetch_timeout，旧轮次照常落账
        for state in self._states.values():
            pending = state.settle_task
            state.settle_task = None
            if _pending(pending):
                try:
                    await pending
                except (asyncio.CancelledError, Exception):
                    pass
        for state in self._states.values():
            if state.poll_task is not None and not state.poll_task.done():
                state.poll_task.cancel()
                try:
                    await state.poll_task
                except (asyncio.CancelledError, Exception):
                    pass
        self._states.clear()

    async def drop(self, session_id: str, request_id: str) -> None:
        if not session_id:
            return
        state = self._states.get(session_id)
        if state is None:
            return
        async with self._lock(session_id):
            state.rounds = [
                item for item in state.rounds if item.request_id != request_id
            ]

    # -- settlement ----------------------------------------------------

    def _settle(self, state: State, totals: dict[str, Any], *, force: bool) -> None:
        rounds = [item for item in state.rounds if item.prompt_tokens > 0]
        if not rounds:
            return
        delta_input = max(0, totals["input_tokens"] - state.floor["input_tokens"])
        if delta_input <= 0:
            return
        expected = sum(item.prompt_tokens for item in rounds)
        if not force and expected and delta_input < int(expected * 0.9):
            # 账单还没结算到这一轮，留着下次再算
            return
        delta_cached = max(
            0, totals["cached_tokens"] - state.floor["cached_tokens"]
        )
        delta_credits = max(
            0.0, float(totals["credits"]) - float(state.floor["credits"])
        )
        # 账单里的 input 可能大于本轮 token_usage（原生 agent 内部还有规划
        # 等调用），所以按账单命中比例折算到本轮 prompt，避免出现 100% 假高。
        ratio = min(1.0, delta_cached / delta_input) if delta_input else 0.0
        def weight(item: Round) -> float:
            # 有按单价折算的权重就用它；没有时退回按输入 token 平均分
            return item.cost_weight if item.cost_weight > 0 else float(item.prompt_tokens)

        weight_total = sum(weight(item) for item in rounds) or 1
        for item in rounds:
            # 缓存按「写入用量记录的单轮 prompt」折算：V5 多轮请求的 prompt_tokens
            # 是各轮之和，直接乘比例会让缓存超过这条记录的单轮 prompt。
            base = item.reported_prompt or item.prompt_tokens
            cached = min(base, int(round(base * ratio)))
            self.inject(
                item.request_id,
                cached,
                round(delta_credits * weight(item) / weight_total, 4),
                False,
            )
        settled = {item.request_id for item in rounds}
        state.rounds = [
            item for item in state.rounds if item.request_id not in settled
        ]
        state.floor = copy.deepcopy(totals)

    def _ensure_poll(self, state: State) -> None:
        if state.poll_task is not None and not state.poll_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        state.poll_task = loop.create_task(self._poll(state))

    async def _poll(self, state: State) -> None:
        started = time.monotonic()
        last_totals: Optional[dict[str, Any]] = None
        while True:
            interval = self.poll_interval
            if self.poll_interval_provider is not None:
                try:
                    interval = float(self.poll_interval_provider())
                except Exception:
                    interval = self.poll_interval
            await asyncio.sleep(max(0.001, interval))
            totals = await self._totals(state, self.poll_fetch_timeout)
            elapsed = time.monotonic() - started
            if totals:
                last_totals = totals
                async with self._lock(state.session_id):
                    expected = sum(
                        item.prompt_tokens for item in state.rounds
                    )
                    delta_input = (
                        totals["input_tokens"] - state.floor["input_tokens"]
                    )
                    ready = expected > 0 and delta_input >= int(expected * 0.9)
                    if ready or (elapsed >= self.settle_grace and delta_input > 0):
                        self._settle(state, totals, force=True)
                    if not state.rounds:
                        return
            window = self.poll_timeout
            if self.timeout_provider is not None:
                try:
                    window = float(self.timeout_provider())
                except Exception:
                    window = self.poll_timeout
            if elapsed >= window:
                if state.rounds:
                    # 上游对超大会话不再给出按轮增量：按账号最近单价估算，
                    # 并在日志里标注，避免一直显示「—」。
                    if self.estimate is not None and state.account_id:
                        pending = [item for item in state.rounds if item.prompt_tokens > 0]
                        for item in pending:
                            # 估算要计入输出；缓存只有上游真的报了才用，
                            # 否则交给估算按账号最近的命中比例折算
                            cached, credits = self.estimate(
                                state.account_id,
                                item.prompt_tokens,
                                state.model,
                                completion_tokens=item.completion_tokens,
                                cached_tokens=item.cached_tokens or None,
                            )
                            self.inject(item.request_id, cached, credits, True)
                        state.rounds = [
                            item for item in state.rounds
                            if item.prompt_tokens <= 0
                        ]
                    logger.info(
                        "native billing unsettled: usage=%s rounds=%d prompt=%d "
                        "delta_input=%s delta_credits=%s",
                        state.session_id,
                        len(state.rounds),
                        sum(item.prompt_tokens for item in state.rounds),
                        (last_totals or {}).get("input_tokens", 0) - state.floor["input_tokens"],
                        (last_totals or {}).get("credits", 0.0) - state.floor["credits"],
                    )
                return
