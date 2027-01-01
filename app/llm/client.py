"""LLM 客户端 —— OpenAI 兼容接口抽象。

默认接本机 Ollama Qwen；改 .env 可切回 DeepSeek 云端 API 或配置远端 vLLM。

配置解析优先级：请求级 cfg > .env。cfg 随 GovernanceState.llm_config 在
pipeline 内逐节点传递，不写任何进程级全局变量——多用户并发时各自的
api_key/base_url/model 互不干扰（修复原 set_llm_config 全局覆盖问题）。

记账（v2）：`get_llm()` 是本项目**唯一**的 LLM 出口，因此成本回调统一挂在这里。
只要当前运行绑定了 CostLedger（见 app/harness/cost.py），每次调用都会被自动记账，
拿的是服务端返回的真实 token 用量。详见 docs/BUDGET_SPEC_V0.md。
"""
from __future__ import annotations

import os
from typing import Any, Optional, Sequence

from dotenv import load_dotenv
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI

from app.harness.cost import CostCallbackHandler, current_ledger

load_dotenv()

# 默认云端 DeepSeek；如需本地 Ollama，把 .env 改成 http://localhost:11434/v1 + qwen3:8b
_DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
_DEFAULT_MODEL = "deepseek-chat"


def _base_url() -> str:
    return os.getenv("LLM_BASE_URL", _DEFAULT_BASE_URL)


def _model() -> str:
    return os.getenv("LLM_MODEL", _DEFAULT_MODEL)


def resolve_llm_config(cfg: dict | None = None) -> dict:
    """合并请求级配置与 .env：cfg 中非空字段优先，缺失字段回落 .env。

    支持「双线」：
      LLM_MODE=local  → 本机 Ollama Qwen（默认 qwen3:8b）
      LLM_MODE=cloud  → 云端（DeepSeek：LLM_BASE_URL / LLM_MODEL / LLM_API_KEY）
    请求级 cfg 若显式带 base_url/model 则总是生效；只带 api_key 时按 mode 决定 backend 再覆盖 key。
    """
    cfg = cfg or {}
    mode = os.getenv("LLM_MODE", "cloud").strip().lower()
    explicit_url = bool(cfg.get("base_url") or cfg.get("model"))

    if mode == "local" and not explicit_url:
        base = os.getenv("LOCAL_BASE_URL", "http://localhost:11434/v1")
        model = os.getenv("LOCAL_MODEL", "qwen3:0.6b")
        api_key = cfg.get("api_key") or os.getenv("LOCAL_API_KEY") or os.getenv("LLM_API_KEY", "")
    else:
        base = cfg.get("base_url") or _base_url()
        model = cfg.get("model") or _model()
        api_key = cfg.get("api_key") or os.getenv("LLM_API_KEY", "")
    return {"api_key": api_key, "base_url": base, "model": model}


def resolve_seed(seed: Optional[int] = None) -> Optional[int]:
    """随机种子的解析优先级：显式参数 > 请求级 cfg > 环境变量 LLM_SEED。

    实验要求「同输入 + 同快照可重放」，因此种子必须能被显式固定并落进 run_meta。
    未配置时返回 None，表示沿用服务端默认（不可复现，账本会如实反映）。
    """
    if seed is not None:
        return int(seed)
    env = os.getenv("LLM_SEED", "").strip()
    return int(env) if env.lstrip("-").isdigit() else None


def get_llm(
    temperature: float = 0.2,
    cfg: dict | None = None,
    seed: Optional[int] = None,
    callbacks: Optional[Sequence[BaseCallbackHandler]] = None,
) -> ChatOpenAI:
    """按需创建 LLM 实例（不缓存）。cfg 为请求级配置（取自 state.llm_config）。

    - `seed`：固定随机种子（实验可复现的前提之一）
    - 当前运行若绑定了 CostLedger，自动挂上记账回调，调用方无需关心
    """
    c = resolve_llm_config(cfg)
    if seed is None and isinstance(cfg, dict):
        seed = cfg.get("seed")
    resolved_seed = resolve_seed(seed)

    # 记账回调放在最前，保证即使调用方自己传了 callbacks 也不会漏账
    cbs: list[BaseCallbackHandler] = []
    if current_ledger() is not None:
        cbs.append(CostCallbackHandler())
    if callbacks:
        cbs.extend(callbacks)

    kwargs: dict[str, Any] = {}
    if resolved_seed is not None:
        kwargs["seed"] = resolved_seed
    if cbs:
        kwargs["callbacks"] = cbs

    return ChatOpenAI(
        base_url=c["base_url"],
        api_key=c["api_key"],
        model=c["model"],
        temperature=temperature,
        timeout=120,
        **kwargs,
    )


def prepare_prompt(prompt: str, cfg: dict | None = None) -> str:
    """Disable Qwen3's free-form thinking for schema-oriented application calls.

    未关闭 thinking 的代价是实测的：一句「只回复两个字：收到」在开启 thinking 时
    输出 128 个 token。全实验必须固定同一档，否则预算口径不可比。
    """
    c = resolve_llm_config(cfg)
    if "qwen3" in c["model"].lower():
        return f"{prompt.rstrip()}\n/no_think"
    return prompt
