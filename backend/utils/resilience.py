"""失败兜底基础能力：错误分类 + 熔断器 + 降级执行器。

对应 docs/fallback.md 的 L1 调用层（§3.1）与熔断器（§4）、降级链（§5）。
仅做「分类 / 熔断 / 重试 / 降级」的通用编排，不耦合任何具体 provider。

设计约束（见 fallback.md）：
  - P1 分类先于动作：先 classify() 再决定重试/降级/失败；
  - P5 兜底有上限：重试次数、熔断阈值、冷却时长均可配置；
  - 重试仅对幂等调用生效：调用方需显式 idempotent=True。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)


class FailureClass(Enum):
    """失败分类（对齐 fallback.md §1 P1 的四分法）。"""

    TRANSIENT = "transient"
    RECOVERABLE = "recoverable"
    FATAL = "fatal"


_TRANSIENT_HINTS = (
    "timeout", "timed out", "connection", "network", "reset", "unavailable",
    "502", "503", "504", "429", "rate limit", "too many requests",
)
_FATAL_HINTS = (
    "401", "403", "unauthorized", "forbidden", "api key", "authentication",
    "invalid api", "permission", "not found (model", "model not found",
)


def _status_code(exc: Exception) -> Optional[int]:
    """尽力从异常对象上取 HTTP 状态码（各 SDK 字段名不一）。"""
    for attr in ("status_code", "http_status", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return code if isinstance(code, int) else None


def classify(exc: Exception) -> FailureClass:
    """把异常归类为瞬时 / 可恢复 / 不可重试。

    - 401/403/鉴权类 → FATAL（立即失败，不重试）
    - 超时 / 连接 / 429 / 5xx → TRANSIENT（退避重试）
    - 结构化输出非法（JSON/schema 等）→ RECOVERABLE（换参重试 / 降级）
    - 其余默认 TRANSIENT（宁可多试一次也不误杀）
    """
    code = _status_code(exc)
    if code in (401, 403):
        return FailureClass.FATAL

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return FailureClass.TRANSIENT

    text = f"{type(exc).__name__}: {exc}".lower()

    if any(h in text for h in _FATAL_HINTS):
        return FailureClass.FATAL
    if code in (429,) or (code is not None and 500 <= code < 600):
        return FailureClass.TRANSIENT
    if isinstance(exc, (ValueError,)) and ("json" in text or "schema" in text or "parse" in text):
        return FailureClass.RECOVERABLE
    if any(h in text for h in _TRANSIENT_HINTS):
        return FailureClass.TRANSIENT
    return FailureClass.TRANSIENT


def retry_delay(attempt: int, base: float = 1.0, cap: float = 8.0) -> float:
    """指数退避：1s → 2s → 4s … ，封顶 cap（对齐 llm.py 现有 8s 上限）。"""
    return min(base * (2 ** (attempt - 1)), cap)


class CircuitBreaker:
    """连续失败熔断器（fallback.md §4）。

    key 作用域：一般用 (provider, model) 或 tool_id，各键互不影响。
    CLOSED --连续 N 次失败--> OPEN --冷却 T 秒--> HALF_OPEN --成功--> CLOSED
                                               --失败--> OPEN
    线程/协程安全：单事件循环内使用，桩状态为普通字典即可。
    """

    def __init__(self, fail_threshold: int = 5, cooldown: float = 30.0) -> None:
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown = max(0.0, float(cooldown))
        self._state: dict[Any, dict[str, float]] = {}

    def allow(self, key: Any) -> bool:
        """是否放行一次真实调用（OPEN 且未到冷却结束 → 拒绝）。"""
        st = self._state.get(key)
        if not st:
            return True
        if st.get("open_until", 0.0) <= time.monotonic():
            return True
        return False

    def record_success(self, key: Any) -> None:
        self._state.pop(key, None)

    def record_failure(self, key: Any) -> None:
        st = self._state.setdefault(key, {"fails": 0.0, "open_until": 0.0})
        st["fails"] += 1
        if st["fails"] >= self.fail_threshold:
            st["open_until"] = time.monotonic() + self.cooldown
            st["fails"] = 0.0
            logger.warning(f"[resilience] circuit OPEN for {key}, cooldown {self.cooldown}s")

    def is_open(self, key: Any) -> bool:
        return not self.allow(key)


_DEFAULT_BREAKER = CircuitBreaker()


@dataclass
class Degradation:
    """一条降级记录（与 run.degradations[] 的条目同构）。"""

    code: str
    detail: str = ""
    stage: str = ""
    at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%S"))

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail, "stage": self.stage, "at": self.at}


async def with_retry(
    fn: Callable[[], Awaitable[Any]],
    *,
    breaker: Optional[CircuitBreaker] = None,
    key: Any = None,
    max_retries: int = 3,
    idempotent: bool = True,
    on_retry: Optional[Callable[[int, Exception], Awaitable[None]]] = None,
    timeout: Optional[float] = None,
) -> Any:
    """带分类重试与熔断的单档调用执行器。

    行为：
      - FATAL → 立即抛出（不重试）；
      - TRANSIENT/RECOVERABLE → 退避重试至多 max_retries 次；
      - 非幂等调用（idempotent=False）一次失败即抛（禁止盲目重试，见 fallback.md §3.1）；
      - 熔断 OPEN 时直接抛出（呼叫方应据此走降级链）。
    返回原始结果或抛出最后一次异常；降级链由 with_fallback 负责。
    """
    if breaker is not None and key is not None and not breaker.allow(key):
        raise RuntimeError(f"circuit open for {key}")

    attempt = 0
    last_exc: Optional[Exception] = None
    while True:
        try:
            if timeout is not None:
                result = await asyncio.wait_for(fn(), timeout=timeout)
            else:
                result = await fn()
            if breaker is not None and key is not None:
                breaker.record_success(key)
            return result
        except Exception as exc:  # noqa: BLE001 - 分类后决定动作
            last_exc = exc
            kind = classify(exc)
            if breaker is not None and key is not None:
                breaker.record_failure(key)
            if kind is FailureClass.FATAL or not idempotent:
                raise
            if attempt >= max_retries:
                raise
            attempt += 1
            if on_retry is not None:
                await on_retry(attempt, exc)
            await asyncio.sleep(retry_delay(attempt))


async def with_fallback(
    chain: list[tuple[str, Callable[[], Awaitable[Any]]]],
    *,
    breaker: Optional[CircuitBreaker] = None,
    breaker_key: Any = None,
    max_retries: int = 3,
    idempotent: bool = True,
    timeout: Optional[float] = None,
) -> tuple[Any, list[Degradation]]:
    """按降级链有序执行（fallback.md §5）。

    chain 形如 [("smart", lambda: ...), ("fast", lambda: ...)]，逐档尝试：
    每档先 with_retry，耗尽 / FATAL / 熔断时切下一档；全部失败抛出最后异常。
    返回 (结果, 降级记录列表)；降级列表为空表示未降级（走上链首成功）。
    """
    degradations: list[Degradation] = []
    last_exc: Optional[Exception] = None
    for idx, (tier, fn) in enumerate(chain):
        try:
            result = await with_retry(
                fn,
                breaker=breaker,
                key=breaker_key if breaker_key is not None else tier,
                max_retries=max_retries,
                idempotent=idempotent,
                timeout=timeout,
            )
            if idx > 0:
                degradations.append(
                    Degradation(code="model_fallback", detail=f"降级到 {tier} 档成功")
                )
            return result, degradations
        except Exception as exc:  # noqa: BLE001 - 尝试下一档
            last_exc = exc
            # FATAL 不降级（如鉴权失败，换档也无意义）
            if classify(exc) is FailureClass.FATAL:
                raise
    assert last_exc is not None
    raise last_exc