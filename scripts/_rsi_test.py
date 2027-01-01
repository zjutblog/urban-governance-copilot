import sys
import io
import os
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

tmp = tempfile.mkdtemp(prefix="copilot_rsi_")
os.environ["COPILOT_MEMORY_DB"] = os.path.join(tmp, "memory.db")
os.environ["COPILOT_TRACE_DB"] = os.path.join(tmp, "trace.db")
os.environ["COPILOT_WIKI_DIR"] = os.path.join(tmp, "wiki")
os.environ["COPILOT_RSI_DIR"] = os.path.join(tmp, "rsi")

from app.service import run_pipeline
from app.knowledge.wiki_store import WikiStore
from app.rsi.reflector import collect_stats, propose, reflect

print("tmp:", tmp)

# 跑一次真实管线（第 1 次：wiki 为空，不注入经验）
r1 = run_pipeline("太原市小店区南中环路灯长期不亮，影响夜间出行", user_id="rsi_test")
print("[run1] route=", (r1.get("gate") or {}).get("route"),
      "| wiki_context=", len(r1.get("wiki_context") or []),
      "| learned=", r1.get("wiki_learned"))

w = WikiStore()
print("[wiki] stats:", w.stats())
print("[wiki] pages:", [(p["slug"], p["title"], p.get("count")) for p in w.pages()])
print("[wiki] search('路灯不亮'):", [(h["slug"], h["score"]) for h in w.search("路灯不亮", k=3)])

# 第 2 次：应当能检索到刚沉淀的经验
r2 = run_pipeline("太原市小店区学府街路灯坏了，晚上太黑", user_id="rsi_test")
print("[run2] wiki_context=", [(h.get("title"), h.get("score")) for h in (r2.get("wiki_context") or [])])
print("[run2] learned=", r2.get("wiki_learned"))

# RSI 反思（dry-run）
stats = collect_stats(window=50)
print("[rsi] stats:", stats)
rep = reflect(apply=False, window=50)
print("[rsi] proposals:", rep["proposals"])
print("[rsi] report_path:", rep["report_path"])
print("---- report ----")
print(rep["report_md"])
