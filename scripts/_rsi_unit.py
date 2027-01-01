import sys
import io
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from types import SimpleNamespace

from app.knowledge.distill import distill_from_state
from app.rsi.reflector import collect_stats, propose, _render_report

# ---- 1) 蒸馏：成功样本应产出经验 ----
state = {
    "gate_result": {"route": "pass", "consistency": 1.0},
    "decision": SimpleNamespace(
        responsible_department="小店区城乡管理局",
        recommended_action="现场核查路灯线路，24 小时内修复并反馈群众",
        policy_references=["《城市道路照明管理规定》第12条"],
        related_cases=["23511519"],
    ),
    "analysis": SimpleNamespace(category="城建", urgency="中", risk_level="中"),
    "work_order": {"field": "城建", "complaint_type": "求助", "urgency": "中",
                   "risk_level": "中", "deadline": "5 个工作日"},
}
lesson = distill_from_state(state)
print("distill(pass) ->", lesson["slug"], "|", lesson["title"])
print("  bullets:", lesson["bullets"])

# 失败样本不写
bad = dict(state)
bad["gate_result"] = {"route": "escalate"}
print("distill(escalate) ->", distill_from_state(bad))

# ---- 2) 阈值建议（纯函数，含边界护栏）----
cur = {"k": 3, "theta_high": 0.6, "theta_low": 0.4}
print("样本不足(5次):", propose({"total": 5}, cur))
print("升级率50%:", [(p["key"], p["current"], p["suggested"]) for p in propose(
    {"total": 100, "pass_rate": 0.5, "escalate_rate": 0.5, "avg_consistency": 0.6}, cur)])
print("升级率1%+一致性低:", [(p["key"], p["current"], p["suggested"]) for p in propose(
    {"total": 100, "pass_rate": 0.99, "escalate_rate": 0.01, "avg_consistency": 0.6}, cur)])
print("一致性高+升级20%:", [(p["key"], p["current"], p["suggested"]) for p in propose(
    {"total": 100, "pass_rate": 0.8, "escalate_rate": 0.2, "avg_consistency": 0.9}, cur)])

# ---- 3) 从真实 trace.db 只读取统计 ----
stats = collect_stats(window=100)
print("trace stats:", stats)

print("---- report ----")
print(_render_report(stats, cur, propose(stats, cur), []))
