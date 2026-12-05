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
Inject = Callable[[str, int, float], None]


@dataclass
class Round:
    request_id: str
    prompt_tokens: int = 0
    baseline: dict[str, Any] = field(default_factory=lambda: dict(ZERO))


@dataclass
class State:
    session_id: str
    token: str
    rounds: list[Round] = field(default_factory=list)
    floor: dict[str, Any] = field(default_factory=lambda: dict(ZERO))
    updated_at: float = field(default_factory=time.time)
    poll_task: Optional[asyncio.Task] = None


class NativeBillingTracker:
    """按轮拆分原生会话账单；单实例内存状态即可。"""

    def __init__(
        self,
        fetch: Fetch,
        inject: Inject,
        *,
        poll_interval: float = 1.2,
        settle_grace: float = 12.0,
        poll_timeout: float = 60.0,
        # 基线查询挡在每轮请求前面，只给很短的时间：查不到就用上次轮询
        # 的总量当基线，差量留给后台 _poll 补，不能拖慢首字。
        fetch_timeout: float = 0.8,
        # 后台轮询不受首字影响，给足时间：大上下文（几十万 token）的账单
        # 往往要几秒才出来，按首字那种短超时会一直查不到、最后记成未结算。
        poll_fetch_timeout: float = 10.0,
    ) -> None:
        self.fetch = fetch
        self.inject = inject
        self.poll_interval = poll_interval
        self.settle_grace = settle_grace
        self.poll_timeout = poll_timeout
        self.fetch_timeout = fetch_timeout
        self.poll_fetch_timeout = poll_fetch_timeout
        self._states: dict[str, State] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # -- state ---------------------------------------------------------

    def _state(self, session_id: str, token: str) -> State:
        state = self._states.get(session_id)
        if state is None:
            state = State(session_id=session_id, token=token)
            self._states[session_id] = state
        state.token = token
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

    async def before(self, session_id: str, token: str, request_id: str) -> None:
        """请求发出前记录基线，并结算已经能确认的上一轮。"""

        if not session_id or not token:
            return
        state = self._state(session_id, token)
        async with self._lock(session_id):
            # 失败/中断的轮次没有 prompt，留着会阻塞后续结算
            state.rounds = [
                item for item in state.rounds if item.prompt_tokens > 0
            ]
            if state.rounds:
                totals = await self._totals(state)
                if totals:
                    self._settle(state, totals, force=False)
            state.rounds.append(
                Round(request_id=request_id, baseline=dict(state.floor))
            )

    async def after(
        self, session_id: str, request_id: str, prompt_tokens: int
    ) -> None:
        """记录本轮 prompt 并启动后台结算轮询。"""

        if not session_id or not request_id:
            return
        state = self._states.get(session_id)
        if state is None:
            return
        found = False
        async with self._lock(session_id):
            for item in state.rounds:
                if item.request_id == request_id:
                    item.prompt_tokens = max(0, int(prompt_tokens or 0))
                    found = True
                    break
        if found:
            self._ensure_poll(state)

    async def close(self) -> None:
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
        weight_total = sum(item.prompt_tokens for item in rounds) or 1
        for item in rounds:
            cached = min(
                item.prompt_tokens, int(round(item.prompt_tokens * ratio))
            )
            self.inject(
                item.request_id,
                cached,
                round(delta_credits * item.prompt_tokens / weight_total, 4),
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
        while True:
            await asyncio.sleep(self.poll_interval)
            totals = await self._totals(state, self.poll_fetch_timeout)
            elapsed = time.monotonic() - started
            if totals:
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
            if elapsed >= self.poll_timeout:
                return
