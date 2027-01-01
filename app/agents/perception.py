"""感知层 Agent：用本地已训练的小模型（event_classifier）做分类。

CPU 上跑 BERT-base 分类很快，避免让 8B 大模型做重复的粗分类，省 token 省时间。

并发注意
--------
批量接口会用有界线程池扇出多条留言。如果每个 `PerceptionAgent` 各自建 pipeline：

- N 个线程各加载一份 BERT-base（内存 × N）；
- 首次加载并发时可能重复加载。

所以 pipeline 做成**进程级单例**（加载加锁），推理再加一把锁串行化
（transformers pipeline 不保证多线程并发推理安全）。模型只加载一次，
规则/检索部分的并行收益不受影响。
"""
from __future__ import annotations

import os
import threading
from typing import Any, Optional

from loguru import logger

from app.harness.config import get_harness_config

#: 进程级共享 pipeline（模型只加载一次）
_SHARED_PIPE: Any = None
_LOADED = False
_LOAD_LOCK = threading.Lock()
#: 推理串行化：transformers pipeline 并非线程安全
_INFER_LOCK = threading.Lock()


def _shared_pipeline(model_path: str) -> Any:
    global _SHARED_PIPE, _LOADED
    if _LOADED:
        return _SHARED_PIPE
    with _LOAD_LOCK:
        if _LOADED:                     # 双检：并发首次加载只做一次
            return _SHARED_PIPE
        try:
            if not os.path.exists(model_path):
                logger.warning(f"classifier model not found at {model_path}, perception disabled")
                _SHARED_PIPE = None
            else:
                from transformers import pipeline

                _SHARED_PIPE = pipeline(
                    "text-classification",
                    model=model_path,
                    tokenizer=model_path,
                    device=-1,
                )
                logger.info("perception classifier loaded (shared)")
        finally:
            _LOADED = True
    return _SHARED_PIPE


class PerceptionAgent:
    """本地事件分类器（后训练产物 event_classifier，10 类）。"""

    def __init__(self):
        cfg = get_harness_config().perception
        self.enabled = cfg.enabled
        self._model_path = cfg.classifier_model

    def classify(self, text: str) -> Optional[dict[str, Any]]:
        if not self.enabled:
            return None
        pipe = _shared_pipeline(self._model_path)
        if pipe is None:
            self.enabled = False
            return None
        try:
            with _INFER_LOCK:
                out = pipe(text[:500], top_k=1)[0]
            return {
                "category": out["label"],
                "category_confidence": float(out["score"]),
            }
        except Exception as e:  # noqa: BLE001
            logger.warning(f"perception classify failed: {e}")
            return None
