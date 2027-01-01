# -*- coding: utf-8 -*-
"""成本账本（Cost Ledger）—— 一次运行真实消耗的统一记账。

为什么存在
----------
`steps_used` 只在 `execute_node` 里 +1，但真正昂贵的消耗不在那里：

- `quality_gate_node` → `run_self_consistency_gate` 对**同一个 state** 连调 k 次
  `make_decision`，`max_retries` 用尽时最多 3k 次，全部不计入 `steps_used`；
- `_do_geo_query` 内部对**整个语料**做一次批量地理编码（demo 期的全库物化），
  它不是控制器的一次证据获取；
- `stats`（本地毫秒级聚合）与 `mcp_call`（专业模型跑数十秒）都只记 1 步。

不修则「同预算比较」不成立。详见 `docs/BUDGET_SPEC_V0.md`。

设计
----
- `CostLedger` 是一个纯计数对象，通过 `contextvar` 绑定到当前运行；
  线程隔离，因此多用户并发（server.py 的后台线程）互不串账。
- LLM 调用由 `CostCallbackHandler` 自动记账，拿到的是服务端返回的真实 token 用量，
  不靠人工估算——避免「忘了加一行就漏一次调用」。
- `bulk_operations` 单独一类：全库批量操作不计入预算，但必须留痕，
  否则「省了钱」和「没做事」分不开。
"""
from __future__ import annotations

import contextvars
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

__all__ = [
    "CostLedger",
    "CostCallbackHandler",
    "current_ledger",
    "start_ledger",
    "reset_ledger",
    "ledger_scope",
]


@dataclass
class CostLedger:
    """一次运行的成本账本。线程内通过 contextvar 共享。"""

    llm_calls: int = 0
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    llm_failures: int = 0           # 失败/超时的 LLM 请求：不产生 token，但确实发生了
    external_http_calls: int = 0
    estimated_tokens: bool = False  # 有调用没拿到 usage，token 数是估算/偏低

    tool_calls: Counter = field(default_factory=Counter)
    cache_hits: Counter = field(default_factory=Counter)
    bulk_operations: Counter = field(default_factory=Counter)

    started_at: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ---------- 记录 ----------

    def record_llm(self, input_tokens: int | None = None, output_tokens: int | None = None) -> None:
        with self._lock:
            self.llm_calls += 1
            if input_tokens is None and output_tokens is None:
                # 调用发生了但拿不到 usage：计数不为 0，同时标记 token 不可信
                self.estimated_tokens = True
                return
            self.llm_input_tokens += int(input_tokens or 0)
            self.llm_output_tokens += int(output_tokens or 0)

    def record_llm_failure(self) -> None:
        with self._lock:
            self.llm_calls += 1
            self.llm_failures += 1

    def record_tool(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.tool_calls[name] += n

    def record_http(self, n: int = 1) -> None:
        with self._lock:
            self.external_http_calls += n

    def record_cache(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.cache_hits[name] += n

    def record_bulk(self, name: str, n: int = 1) -> None:
        """不计入预算的全库批量操作（如整库地理编码）。只留痕，不参与约束。"""
        with self._lock:
            self.bulk_operations[name] += n

    # ---------- 输出 ----------

    @property
    def total_tool_calls(self) -> int:
        return sum(self.tool_calls.values())

    @property
    def wall_ms(self) -> float:
        return round((time.time() - self.started_at) * 1000, 1)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "llm_calls": self.llm_calls,
                "llm_input_tokens": self.llm_input_tokens,
                "llm_output_tokens": self.llm_output_tokens,
                "llm_failures": self.llm_failures,
                "tool_calls": dict(self.tool_calls),
                "total_tool_calls": sum(self.tool_calls.values()),
                "external_http_calls": self.external_http_calls,
                "cache_hits": dict(self.cache_hits),
                "bulk_operations": dict(self.bulk_operations),
                "wall_ms": self.wall_ms,
                "estimated_tokens": self.estimated_tokens,
            }

    def summary(self) -> str:
        with self._lock:
            tools = ", ".join(f"{k}={v}" for k, v in sorted(self.tool_calls.items())) or "-"
            return (
                f"llm_calls={self.llm_calls}(fail={self.llm_failures}) "
                f"tokens={self.llm_input_tokens}/{self.llm_output_tokens} "
                f"tools=[{tools}] http={self.external_http_calls} "
                f"cache={dict(self.cache_hits)} bulk={dict(self.bulk_operations)} "
                f"wall={self.wall_ms:.0f}ms"
            )


# ----------------------------------------------------------------------------
# contextvar 绑定
# ----------------------------------------------------------------------------

_LEDGER: contextvars.ContextVar[CostLedger | None] = contextvars.ContextVar("ugc_cost_ledger", default=None)


def current_ledger() -> CostLedger | None:
    """取当前运行的账本；没有则返回 None（记账是可选副作用，绝不阻断主流程）。"""
    return _LEDGER.get()


def start_ledger() -> CostLedger:
    led = CostLedger()
    _LEDGER.set(led)
    return led


def reset_ledger() -> None:
    _LEDGER.set(None)


class ledger_scope:
    """with ledger_scope() as led: ... —— 退出时自动解绑，异常安全。"""

    def __enter__(self) -> CostLedger:
        self._token = _LEDGER.set(CostLedger())
        return _LEDGER.get()  # type: ignore[return-value]

    def __exit__(self, *exc: object) -> None:
        _LEDGER.reset(self._token)


# ----------------------------------------------------------------------------
# LLM 回调：拿到服务端返回的真实 token 用量
# ----------------------------------------------------------------------------


def _extract_usage(response: Any) -> tuple[int | None, int | None]:
    """从 LangChain 的 LLMResult 里取 token 用量。

    路径1：generations[0][0].message.usage_metadata（OpenAI 兼容端点，含 Ollama）
    路径2：response.llm_output['token_usage']（部分旧实现）
    """
    try:
        for gen_list in getattr(response, "generations", []) or []:
            for gen in gen_list:
                msg = getattr(gen, "message", None)
                usage = getattr(msg, "usage_metadata", None)
                if usage:
                    return usage.get("input_tokens"), usage.get("output_tokens")
    except Exception:  # noqa: BLE001
        pass

    try:
        tu = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
        if tu:
            return tu.get("prompt_tokens"), tu.get("completion_tokens")
    except Exception:  # noqa: BLE001
        pass

    return None, None


class CostCallbackHandler(BaseCallbackHandler):
    """挂在 ChatOpenAI 上，每次 LLM 往返自动记账。

    `on_llm_error` 也计数：失败/超时的请求不产生 token，但确实消耗了时间与配额，
    不计的话「靠重试硬撑」的方法会显得免费。
    """

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:  # noqa: ANN401
        led = current_ledger()
        if led is None:
            return
        inp, out = _extract_usage(response)
        led.record_llm(inp, out)

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:  # noqa: ANN401
        led = current_ledger()
        if led is not None:
            led.record_llm_failure()
