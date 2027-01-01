# -*- coding: utf-8 -*-
"""有界并行执行 —— 在**顺序可预测、账本不丢、失败不连坐**的前提下并发。

为什么需要它
------------
批量分析、多候选地理编码这类工作是**独立任务扇出**：每条互不依赖，
串行做就是把总耗时写成任务数 × 单条耗时。但直接丢线程池有三个坑：

1. **顺序会乱。** `as_completed` 按完成先后返回，批量表的行序就跟着线程调度抖动，
   同一个 CSV 两次跑出两种行序——对账、导出、比对全部失去意义。
   这里按**提交顺序**收结果，行序恒等于输入顺序。
2. **账本会丢。** `CostLedger` 用 `contextvars` 绑定到当前运行，而线程池的
   工作线程**不继承调用方的 context**：不加处理的话，并行跑出去的 LLM / HTTP
   调用在工作线程里 `current_ledger()` 拿到 None，记账静默漏掉，
   「省了钱」和「没做事」再次分不开。这里为每个任务 `copy_context()`，
   把调用方的 context 带进工作线程，账本仍是同一个对象、计数不丢不串。
3. **一条失败会拖垮整批。** 单条异常必须被隔离成 `None` + 一条错误记录，
   其余照常返回；否则 1000 行里 1 行脏数据能让整批 500。

并发度一律**有上界**（默认取 `COPILOT_MAX_WORKERS`，4），不随任务数无限膨胀。
"""
from __future__ import annotations

import contextvars
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")

#: 默认并发度上界。可通过环境变量收紧（小机器 / 限流场景）。
DEFAULT_MAX_WORKERS = max(1, int(os.getenv("COPILOT_MAX_WORKERS", "4")))


@dataclass(frozen=True)
class Failure:
    """某个下标的任务失败（保留下标，便于把错误回填到对应的输入行）。"""

    index: int
    error: str

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "error": self.error}


@dataclass
class MapResult:
    """`bounded_map` 的返回：值按输入顺序排列，失败位为 None。"""

    values: list[Any] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    workers: int = 1
    elapsed_ms: float = 0.0

    @property
    def ok_count(self) -> int:
        return len(self.values) - len(self.failures)

    @property
    def total(self) -> int:
        return len(self.values)

    def ok_values(self) -> list[Any]:
        bad = {f.index for f in self.failures}
        return [v for i, v in enumerate(self.values) if i not in bad]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "ok": self.ok_count,
            "failed": len(self.failures),
            "workers": self.workers,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "failures": [f.as_dict() for f in self.failures[:5]],
        }


def resolve_workers(n_items: int, max_workers: int | None = None) -> int:
    """实际并发度：不超过任务数，也不超过上界，至少 1。"""
    want = int(max_workers if max_workers is not None else DEFAULT_MAX_WORKERS)
    return max(1, min(want, max(1, int(n_items))))


def bounded_map(
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    max_workers: int | None = None,
    on_error: Callable[[int, BaseException], None] | None = None,
) -> MapResult:
    """对 `items` 有界并行执行 `fn`，按输入顺序返回结果。

    单个任务抛异常 → 该位置 `None`，并记入 `failures`（下标 + 错误串），
    不影响其余任务。并发度为 1 或只有 0/1 个任务时**直接原地跑**，
    不引入线程（便于确定性测试，也避免无谓开销）。
    """
    seq: Sequence[T] = list(items)
    n = len(seq)
    workers = resolve_workers(n, max_workers)
    started = time.time()
    values: list[Any] = [None] * n
    failures: list[Failure] = []

    def _record_error(i: int, exc: BaseException) -> None:
        failures.append(Failure(i, f"{type(exc).__name__}: {exc}"[:200]))
        if on_error is not None:
            try:
                on_error(i, exc)
            except Exception:  # noqa: BLE001 - 回调自身的错误不得影响主流程
                pass

    if n == 0:
        return MapResult([], [], workers, 0.0)

    if workers <= 1:
        for i, item in enumerate(seq):
            try:
                values[i] = fn(item)
            except Exception as e:  # noqa: BLE001
                _record_error(i, e)
        return MapResult(values, failures, workers, (time.time() - started) * 1000)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="copilot-par") as pool:
        # 每个任务一份 context 拷贝：工作线程不继承调用方 contextvars，
        # 不拷的话成本账本（以及任何运行级 contextvar）在工作线程里是空的。
        futures = [
            pool.submit(contextvars.copy_context().run, fn, item) for item in seq
        ]
        for i, fut in enumerate(futures):
            try:
                values[i] = fut.result()
            except Exception as e:  # noqa: BLE001
                _record_error(i, e)

    return MapResult(values, failures, workers, (time.time() - started) * 1000)


class Admission:
    """并发**准入**控制：长任务（一次 agent 运行）在入口处有界放行。

    为什么需要它而不是继续加线程：agent 运行要占 30–300 秒、持 LLM 连接与检索资源，
    `threading.Thread` 无上限地放行，高峰期会把进程拖进线程风暴与内存尖峰，
    最后表现成"整站变慢"而不是"部分请求排队"。

    这里的语义是**快速失败**：达到上限直接拒绝（HTTP 503 + 可读原因），
    让调用方重试或降级，而不是静默排队把延迟推到不可控。
    被拒绝的次数单独计数，用于判断「不够用」还是「被打」。
    """

    def __init__(self, limit: int | None = None, name: str = "agent_runs"):
        raw = limit if limit is not None else os.getenv("COPILOT_MAX_CONCURRENT_RUNS", "4")
        self.limit = max(1, int(raw))
        self.name = name
        self._sem = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self._in_flight = 0
        self._rejected = 0
        self._completed = 0

    def try_enter(self) -> bool:
        """非阻塞准入。成功返回 True（调用方**必须**在 finally 里 leave）。"""
        if not self._sem.acquire(blocking=False):
            with self._lock:
                self._rejected += 1
            return False
        with self._lock:
            self._in_flight += 1
        return True

    def leave(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1
            self._completed += 1
        try:
            self._sem.release()
        except ValueError:                  # 重复 leave：不放大容量
            pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "limit": self.limit,
                "in_flight": self._in_flight,
                "rejected": self._rejected,
                "completed": self._completed,
            }


def admission_from_env(var: str = "COPILOT_MAX_CONCURRENT_RUNS", default: int = 4,
                       name: str = "agent_runs") -> Admission:
    return Admission(limit=int(os.getenv(var, str(default))), name=name)
