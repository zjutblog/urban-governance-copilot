"""HarnessGuard：在 agent 运行时强制边界。

负责五件事：
1. 动作白名单校验（某角色不能越权调用）
2. 预算/终止条件校验（步数、重规划次数、三轴账本）
3. 动作参数校验（MCP server/tool 白名单、top_k 上下界、查询长度、参数体积）
4. 单次运行内的动作调用次数上限（防循环刷预算）
5. 安全开关 + 阻断审计（kill switch 命中/write 越权都落审计日志）
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Optional

from app.harness.config import HarnessConfig, get_harness_config


@dataclass
class GuardResult:
    ok: bool
    reason: str = ""
    safety: str = "read"


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _audit(cfg: HarnessConfig, kind: str, payload: dict[str, Any]) -> None:
    """阻断事件审计（best-effort，绝不影响主流程）。"""
    try:
        path = cfg.safety.audit_path
        if not os.path.isabs(path):
            path = os.path.join(_root(), path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **payload}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


class HarnessGuard:
    def __init__(self, config: HarnessConfig | None = None):
        self.config = config or get_harness_config()

    # ---------- 1. 白名单 ----------
    def check_action(self, agent_role: str, action_type: str) -> GuardResult:
        """校验某角色是否被允许执行某动作。"""
        allowed = self.config.allowed_actions(agent_role)
        if action_type not in allowed:
            r = GuardResult(
                ok=False,
                reason=f"action '{action_type}' not in allowlist for role '{agent_role}'",
            )
            _audit(self.config, "denylist", {"role": agent_role, "action": action_type, "reason": r.reason})
            return r
        return GuardResult(ok=True, safety=self.config.safety_of(action_type))

    def is_write(self, action_type: str) -> bool:
        return self.config.safety_of(action_type) == "write"

    # ---------- 2. 预算 ----------
    def check_budget(self, steps_used: int, plan_revisions: int) -> GuardResult:
        """预算校验。

        优先按**真实账本**（三轴）判定：`steps_used` 只数 executor 步数，
        而 self-consistency 的 k 次采样与重试过去完全不计数，
        只按步数拦会放过「靠重试硬撑」的方法。没有账本时退回旧口径。
        """
        from app.harness.cost import current_ledger

        b = self.config.budget
        if plan_revisions >= b.max_revisions:
            return GuardResult(ok=False, reason="max_revisions reached")

        led = current_ledger()
        if led is not None:
            if led.total_tool_calls >= b.max_tool_calls:
                return GuardResult(ok=False, reason=f"max_tool_calls reached ({led.total_tool_calls})")
            if led.llm_calls >= b.max_llm_calls:
                return GuardResult(ok=False, reason=f"max_llm_calls reached ({led.llm_calls})")
            if led.external_http_calls >= b.max_external_http_calls:
                return GuardResult(
                    ok=False, reason=f"max_external_http_calls reached ({led.external_http_calls})"
                )
            if led.wall_ms >= b.max_wall_time_sec * 1000:
                return GuardResult(ok=False, reason="max_wall_time_sec reached")
            return GuardResult(ok=True)

        # 无账本（例如直接调用节点做单测）：退回步数口径
        rt = self.config.runtime
        if steps_used >= rt.max_steps:
            return GuardResult(ok=False, reason="max_steps reached")
        return GuardResult(ok=True)

    # ---------- 3. 参数校验 ----------
    def check_action_args(self, agent_role: str, action_type: str, args: dict[str, Any] | None) -> GuardResult:
        """动作参数级校验：越权的 server/tool、越界的 top_k、超长查询都拦下。"""
        args = args or {}
        cfg = self.config
        try:
            size = len(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        except Exception:  # noqa: BLE001
            size = 0
        if size > cfg.safety.max_tool_args_bytes:
            return self._deny(agent_role, action_type, f"args too large ({size} bytes)")

        query = args.get("query") or args.get("text") or ""
        if isinstance(query, str) and len(query) > cfg.safety.max_query_chars:
            return self._deny(agent_role, action_type, f"query too long ({len(query)} chars)")

        if action_type in ("retrieve", "retrieve_policy", "wiki_query", "stats", "geo_query"):
            top_k = args.get("top_k")
            if top_k is not None:
                try:
                    k = int(top_k)
                except (TypeError, ValueError):
                    return self._deny(agent_role, action_type, f"invalid top_k: {top_k!r}")
                if not (1 <= k <= 10):
                    return self._deny(agent_role, action_type, f"top_k out of range: {k}")

        if action_type == "mcp_call":
            server = str(args.get("server") or "")
            tool = str(args.get("tool") or "")
            servers = list((cfg.mcp_allowlist or {}).get("servers") or [])
            tools = list((cfg.mcp_allowlist or {}).get("tools") or [])
            if not server or (servers and server not in servers):
                return self._deny(agent_role, action_type, f"mcp server not allowed: {server!r}")
            if not tool:
                return self._deny(agent_role, action_type, "mcp tool missing")
            if tools and f"{server}/{tool}" not in tools:
                return self._deny(agent_role, action_type, f"mcp tool not allowed: {server}/{tool}")
            if not isinstance(args.get("arguments") or {}, dict):
                return self._deny(agent_role, action_type, "mcp arguments must be an object")

        return GuardResult(ok=True, safety=cfg.safety_of(action_type))

    # ---------- 4. 调用次数 ----------
    def check_limit(self, action_type: str, used_counts: dict[str, int] | None) -> GuardResult:
        limit = self.config.limit_of(action_type)
        used = int((used_counts or {}).get(action_type, 0))
        if limit is not None and used >= limit:
            return GuardResult(ok=False, reason=f"action '{action_type}' limit reached ({used}/{limit})")
        return GuardResult(ok=True)

    # ---------- 5. 安全开关 ----------
    def kill_switch_on(self) -> bool:
        env = self.config.safety.kill_switch_env or "COPILOT_SAFE_MODE"
        return str(os.getenv(env, "")).strip().lower() in ("1", "true", "on", "yes")

    def check_safety_switch(self, action_type: str) -> GuardResult:
        if self.kill_switch_on() and self.is_write(action_type):
            r = GuardResult(ok=False, reason=f"kill switch on: write action '{action_type}' blocked")
            _audit(self.config, "kill_switch", {"action": action_type})
            return r
        return GuardResult(ok=True, safety=self.config.safety_of(action_type))

    def _deny(self, role: str, action: str, reason: str) -> GuardResult:
        _audit(self.config, "args", {"role": role, "action": action, "reason": reason})
        return GuardResult(ok=False, reason=reason)
