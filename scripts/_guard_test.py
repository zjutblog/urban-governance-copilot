import sys
import io
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from app.harness.config import get_harness_config
from app.harness.guard import HarnessGuard

cfg = get_harness_config()
print("== config ==")
print("action_limits:", cfg.action_limits)
print("mcp_allowlist servers:", (cfg.mcp_allowlist or {}).get("servers"))
print("self_improvement:", cfg.self_improvement.model_dump())
print("safety:", cfg.safety.model_dump())

g = HarnessGuard()

print("\n== 参数校验 ==")
cases = [
    ("mcp_call 合法", {"server": "model_tools", "tool": "run_model", "arguments": {"model_name": "x"}}),
    ("mcp_call 越权 server", {"server": "evil", "tool": "run_model", "arguments": {}}),
    ("mcp_call 越权 tool", {"server": "model_tools", "tool": "rm_rf", "arguments": {}}),
    ("top_k 越界", {"top_k": 99}),
    ("top_k 非法", {"top_k": "abc"}),
    ("超长 query", {"query": "x" * 3000}),
]
for name, args in cases:
    r = g.check_action_args("executor", "mcp_call" if args.get("server") or args.get("tool") else "retrieve", args)
    print(f"  {name}: ok={r.ok} reason={r.reason}")

print("\n== 次数上限 ==")
print("  decide 首次:", g.check_limit("decide", {"decide": 0}).ok)
print("  decide 第二次:", g.check_limit("decide", {"decide": 1}).ok, "|", g.check_limit("decide", {"decide": 1}).reason)
print("  wiki_query 第3次:", g.check_limit("wiki_query", {"wiki_query": 2}).ok)

print("\n== 熔断开关 ==")
os.environ["COPILOT_SAFE_MODE"] = "1"
print("  write(decide) 熔断:", g.check_safety_switch("decide").ok, "|", g.check_safety_switch("decide").reason)
print("  read(retrieve) 放行:", g.check_safety_switch("retrieve").ok)
os.environ.pop("COPILOT_SAFE_MODE")

print("\n== 白名单 ==")
print("  executor 可调 wiki_query:", g.check_action("executor", "wiki_query").ok)
print("  analyst 可调 wiki_query:", g.check_action("analyst", "wiki_query").ok)
print("  decision 越权调 retrieve:", g.check_action("decision", "retrieve").ok)

print("\n== RSI 准入闸门 ==")
import app.rsi.reflector as rf
from types import SimpleNamespace

proposals = [{"key": "theta_high", "current": 0.6, "suggested": 0.55, "reason": "x"}]
# 默认配置（dry_run=True）→ 拒绝
ok, reasons = rf.admission_gate({"total": 100, "pass_rate": 0.9}, proposals, token="tk")
print("  dry_run 拒绝:", ok, "|", reasons)
# 模拟放开 dry_run
orig = rf._sm_config
rf._sm_config = lambda: SimpleNamespace(
    enabled=True, dry_run=False, apply_requires_token=True, apply_token="tk",
    min_samples=20, max_delta=0.05, non_regression_epsilon=0.005,
    mutable_surface=["quality_gate"], immutable=[])
print("  样本不足:", rf.admission_gate({"total": 5, "pass_rate": 0.9}, proposals, "tk")[1])
print("  令牌错误:", rf.admission_gate({"total": 100, "pass_rate": 0.9}, proposals, "bad")[1])
print("  合法通过:", rf.admission_gate({"total": 100, "pass_rate": 0.9}, proposals, "tk"))
print("  超大步长:", rf.admission_gate({"total": 100, "pass_rate": 0.9},
      [{"key": "theta_high", "current": 0.6, "suggested": 0.9, "reason": "x"}], "tk")[1])
print("  非法可变面:", rf.admission_gate({"total": 100, "pass_rate": 0.9},
      [{"key": "action_safety", "current": 1, "suggested": 2, "reason": "x"}], "tk")[1])
rf._sm_config = orig

print("\n== 哈希链（内存校验）==")
import json, hashlib
rec = {"ts": "t", "decision": "admit", "x": 1}
rec["prev_hash"] = "GENESIS"
rec["hash"] = hashlib.sha256(rf._canonical(rec).encode()).hexdigest()
print("  canonical 稳定:", rf._canonical(rec) == rf._canonical(dict(rec)))
print("  篡改检测:", hashlib.sha256(rf._canonical({**rec, 'x': 2}).encode()).hexdigest() != rec["hash"])
