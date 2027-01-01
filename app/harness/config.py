"""Harness 配置加载。"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Any, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "configs",
    "harness.yaml",
)


class RuntimeLimits(BaseModel):
    max_steps: int = 8
    max_revisions: int = 2
    max_wall_time_sec: int = 300
    max_retry_per_step: int = 2


class BudgetLimits(BaseModel):
    """三轴预算（见 docs/BUDGET_SPEC_V0.md）。

    为什么不是单一的 max_steps：`stats`（本地毫秒级）与 `mcp_call`（专业模型数十秒）
    都只记 1 步，成本差几个数量级；而真正最贵的 self-consistency 采样过去根本不记账。
    把「工具调用 / LLM 调用 / 外部 HTTP」拆成三轴，才谈得上「同预算比较」。

    这里的值是**上限**（保证产品不被误伤）。实验档位通过环境变量收紧，
    无需改动共享配置文件：
        MAX_TOOL_CALLS=6 MAX_LLM_CALLS=12 MAX_EXTERNAL_HTTP_CALLS=8
    """

    max_tool_calls: int = 12
    max_llm_calls: int = 40
    max_external_http_calls: int = 24
    max_wall_time_sec: int = 300
    max_revisions: int = 2


class QualityGateConfig(BaseModel):
    algorithm: str = "self_consistency"
    k: int = 3
    temperature: float = 0.7
    theta_high: float = 0.6
    theta_low: float = 0.4
    max_retries: int = 2
    vote_fields: list[str] = Field(default_factory=lambda: ["responsible_department"])


class PerceptionConfig(BaseModel):
    classifier_model: str = "D:/jupyter_work/event_classifier/best_model"
    enabled: bool = True


class SafetyConfig(BaseModel):
    """运行期安全开关（kill switch / 审计）。"""

    kill_switch_env: str = "COPILOT_SAFE_MODE"   # 置 1 时禁止一切 write 与自进化
    audit_path: str = "data/audit/blocked.jsonl"
    max_query_chars: int = 2000
    max_tool_args_bytes: int = 8192


class SelfImprovementConfig(BaseModel):
    """RSI（自我改进）护栏：只允许改 harness 的可变面，默认只报告不落盘。"""

    enabled: bool = True
    dry_run: bool = True                  # 默认只产出报告，不写配置
    apply_requires_token: bool = True     # apply 时必须提供 COPILOT_RSI_APPLY_TOKEN
    apply_token: str = ""                 # 期望令牌；留空表示接受任意非空令牌
    min_samples: int = 20
    max_delta: float = 0.05               # 单次阈值最大变化
    non_regression_epsilon: float = 0.005  # 通过率允许的最大退化
    mutable_surface: list[str] = Field(default_factory=lambda: ["quality_gate"])
    immutable: list[str] = Field(default_factory=lambda: [
        "action_safety", "action_allowlist", "budget", "require_human_approval", "runtime"
    ])


class HarnessConfig(BaseModel):
    runtime: RuntimeLimits = Field(default_factory=RuntimeLimits)
    budget: BudgetLimits = Field(default_factory=BudgetLimits)
    action_safety: dict[str, str] = Field(default_factory=dict)
    action_allowlist: dict[str, list[str]] = Field(default_factory=dict)
    action_limits: dict[str, int] = Field(default_factory=dict)   # 单次运行某动作最多调用几次
    mcp_allowlist: dict[str, Any] = Field(default_factory=dict)   # {"servers": [...], "tools": [...]}
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    self_improvement: SelfImprovementConfig = Field(default_factory=SelfImprovementConfig)
    require_human_approval: bool = True
    quality_gate: QualityGateConfig = Field(default_factory=QualityGateConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)

    def safety_of(self, action_type: str) -> str:
        return self.action_safety.get(action_type, "read")

    def allowed_actions(self, agent_role: str) -> list[str]:
        return self.action_allowlist.get(agent_role, [])

    def limit_of(self, action_type: str) -> Optional[int]:
        v = self.action_limits.get(action_type)
        return int(v) if isinstance(v, int) else None


@lru_cache(maxsize=1)
def get_harness_config() -> HarnessConfig:
    raw: dict[str, Any] = {}
    if os.path.exists(_CONFIG_PATH):
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    cfg = HarnessConfig(**raw)
    # 环境变量覆盖（便于 CPU 快速调试 self-consistency 采样数 / 收紧实验预算）
    if os.getenv("QUALITY_GATE_K"):
        cfg.quality_gate.k = int(os.getenv("QUALITY_GATE_K"))
    for env_name, field_name in (
        ("MAX_TOOL_CALLS", "max_tool_calls"),
        ("MAX_LLM_CALLS", "max_llm_calls"),
        ("MAX_EXTERNAL_HTTP_CALLS", "max_external_http_calls"),
        ("MAX_WALL_TIME_SEC", "max_wall_time_sec"),
        ("MAX_REVISIONS", "max_revisions"),
    ):
        v = os.getenv(env_name)
        if v and v.strip().lstrip("-").isdigit():
            setattr(cfg.budget, field_name, int(v))
    return cfg
