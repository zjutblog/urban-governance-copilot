import sys
import io
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from fastapi.testclient import TestClient

import server

c = TestClient(server.app)


def t(name, method, url, **kw):
    try:
        r = c.request(method, url, **kw)
        body = r.text[:160].replace("\n", " ")
        print(f"[{r.status_code}] {name}  {body}")
    except Exception as e:  # noqa: BLE001
        print(f"[ERR] {name}: {type(e).__name__}: {e}")


t("wiki 列表", "GET", "/api/wiki")
t("wiki 检索", "GET", "/api/wiki?q=路灯")
t("wiki 详情(不存在)", "GET", "/api/wiki/page/nope")
t("rsi 历史", "GET", "/api/rsi/history")
t("rsi 反思(dry-run)", "POST", "/api/rsi/reflect", json={"apply": False})
t("rsi 反思(apply 无令牌)", "POST", "/api/rsi/reflect", json={"apply": True})
t("对话 SSE", "POST", "/api/chat/stream", json={"text": "小区路灯不亮", "user_id": "wiki_t"})
