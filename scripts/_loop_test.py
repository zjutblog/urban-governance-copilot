import sys
import io
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from types import SimpleNamespace

from app.agents.planner import build_plan
from app.workflow.nodes import ACTION_HANDLERS, _do_wiki_query

state = {
    "complaint": SimpleNamespace(content="太原市小店区南中环路灯长期不亮，影响夜间出行",
                                 complaint_id="t1"),
    "perception": {"category": "城建"},
}
plan = build_plan(state)
print("plan:", [(s.step_id, s.action_type) for s in plan.steps])
assert any(s.action_type == "wiki_query" for s in plan.steps), "plan 缺少 wiki_query"

step = SimpleNamespace(args={"top_k": 3}, result=None)
out = ACTION_HANDLERS["wiki_query"](state, step)
print("handler ->", out.keys(), "| hits:", len(out.get("wiki_context") or []))
print("step.result:", step.result)

# 参数校验也应放行合法 wiki_query
from app.harness.guard import HarnessGuard

g = HarnessGuard()
print("wiki_query args ok:", g.check_action_args("executor", "wiki_query", {"top_k": 3}).ok)
print("wiki_query limit ok:", g.check_limit("wiki_query", {"wiki_query": 0}).ok)
print("OK")
