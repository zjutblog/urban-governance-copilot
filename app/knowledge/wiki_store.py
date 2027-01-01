"""LLM Wiki：可自我维护的治理经验知识库（markdown 页面 + BM25 检索）。

设计目标（回答"记忆机制升级"）：
- 现有 `app/storage/memory.py` 是**扁平的事实串**（用户偏好/备注），无法承载
  "某类问题该谁办、用什么措施、引用哪些条款"这类**结构化经验**。
- Wiki 把经验沉淀成**可读、可检索、可版本化**的页面：planner 规划前先查，
  decision 出决策前当"经验证据"用，run 结束后由 distiller 自动回写。

存储布局（默认 `data/wiki/`，可用 `COPILOT_WIKI_DIR` 覆盖，便于沙箱/测试隔离）：
    pages/<slug>.md          页面正文（带 frontmatter）
    revisions/<slug>/<ts>.md 每次写入的历史版本（可回滚）
    index.json               slug -> 元数据（标题/标签/次数/更新时间）

检索：复用项目中文 bigram 分词 + rank_bm25，无需向量模型，CPU 毫秒级。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Optional

from loguru import logger

from app.rag.hybrid_retriever import tokenize_zh

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DEFAULT_DIR = os.path.join(_ROOT, "data", "wiki")


def _wiki_dir() -> str:
    return os.getenv("COPILOT_WIKI_DIR") or _DEFAULT_DIR


def _slugify(text: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fa5-]+", "-", text.strip())[:60].strip("-")
    return s or "page"


class WikiStore:
    """markdown 知识页仓库（无外部依赖，可直接被人阅读/编辑）。"""

    def __init__(self, root: Optional[str] = None):
        self.root = root or _wiki_dir()
        self.pages_dir = os.path.join(self.root, "pages")
        self.rev_dir = os.path.join(self.root, "revisions")
        self.index_path = os.path.join(self.root, "index.json")
        # 目录可能只读（容器/演示挂载）：只读模式下也要能列页/检索，故 makedirs 失败不致命
        try:
            os.makedirs(self.pages_dir, exist_ok=True)
            os.makedirs(self.rev_dir, exist_ok=True)
        except OSError as e:  # noqa: BLE001
            logger.warning(f"wiki dir not writable ({e}); running read-only")
        self._index: dict[str, dict[str, Any]] = self._read_index()
        self._bm25 = None
        self._docs: list[dict[str, Any]] = []
        self._dirty = True

    # ---------------- 索引 ----------------
    def _read_index(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self.index_path, encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _write_index(self) -> None:
        try:
            with open(self.index_path, "w", encoding="utf-8") as fh:
                json.dump(self._index, fh, ensure_ascii=False, indent=1)
        except OSError as e:  # noqa: BLE001
            logger.warning(f"wiki index write failed: {e}")

    # ---------------- 页面 ----------------
    @staticmethod
    def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
        if not text.startswith("---"):
            return {}, text
        parts = text.split("---", 2)
        if len(parts) < 3:
            return {}, text
        meta: dict[str, Any] = {}
        for line in parts[1].strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        return meta, parts[2].lstrip("\n")

    def load(self, slug: str) -> Optional[dict[str, Any]]:
        path = os.path.join(self.pages_dir, f"{slug}.md")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            meta, body = self._split_frontmatter(fh.read())
        meta.setdefault("slug", slug)
        meta["body"] = body
        return {"meta": meta, "body": body}

    def pages(self, kind: Optional[str] = None) -> list[dict[str, Any]]:
        out = []
        for slug, meta in sorted(self._index.items(), key=lambda kv: kv[1].get("updated_at", ""), reverse=True):
            if kind and meta.get("kind") != kind:
                continue
            out.append({"slug": slug, **meta})
        return out

    # ---------------- 写入 ----------------
    def upsert(self, slug: str, title: str, body: str, *, kind: str = "lesson",
               tags: list[str] | None = None, source: str = "manual",
               count_delta: int = 0) -> dict[str, Any]:
        """新建或更新页面；同名页面保留历史版本（revisions/）。"""
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        old = self.load(slug)
        count = int((old or {}).get("meta", {}).get("count", 0)) + max(count_delta, 0) if old else max(count_delta, 0)
        meta = {
            "title": title,
            "kind": kind,
            "tags": ",".join(tags or []),
            "source": source,
            "created_at": (old or {}).get("meta", {}).get("created_at", now),
            "updated_at": now,
            "count": count + (1 if old is None else 0),
        }
        fm = "\n".join(f"{k}: {v}" for k, v in meta.items())
        content = f"---\n{fm}\n---\n\n{body.strip()}\n"
        path = os.path.join(self.pages_dir, f"{slug}.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        rev_path = os.path.join(self.rev_dir, slug)
        os.makedirs(rev_path, exist_ok=True)
        with open(os.path.join(rev_path, f"{int(time.time())}.md"), "w", encoding="utf-8") as fh:
            fh.write(content)
        self._index[slug] = meta
        self._write_index()
        self._dirty = True
        return {"slug": slug, **meta}

    def upsert_lesson(self, lesson: dict[str, Any]) -> dict[str, Any]:
        """经验条目写入（去重：同 title+tags 视为同一条，次数累加、要点合并）。"""
        title = (lesson.get("title") or "").strip()
        if not title:
            raise ValueError("lesson 需要 title")
        tags = [t for t in (lesson.get("tags") or []) if t]
        slug = lesson.get("slug") or _slugify(f"{lesson.get('kind', 'lesson')}-{title}")
        bullets = [b.strip() for b in (lesson.get("bullets") or []) if b.strip()]

        old = self.load(slug)
        if old:
            old_body = old["body"]
            for b in bullets:
                if b not in old_body:
                    old_body += f"\n- {b}"
            body = old_body
        else:
            body = "# " + title + "\n\n" + "\n".join(f"- {b}" for b in bullets)
        return self.upsert(
            slug, title, body, kind=lesson.get("kind", "lesson"), tags=tags,
            source=lesson.get("source", "run"), count_delta=int(lesson.get("count_delta", 0)),
        )

    # ---------------- 检索 ----------------
    def _build(self) -> None:
        from rank_bm25 import BM25Okapi

        docs = []
        for slug in self._index:
            page = self.load(slug)
            if not page:
                continue
            text = f"{page['meta'].get('title', '')}\n{page['body']}"
            docs.append({"slug": slug, "title": page["meta"].get("title", ""), "text": text})
        self._docs = docs
        self._bm25 = BM25Okapi([tokenize_zh(d["text"]) for d in docs]) if docs else None
        self._dirty = False

    def search(self, query: str, k: int = 3) -> list[dict[str, Any]]:
        """BM25 检索知识页；返回带片段的结果（供 prompt 注入 / 前端展示）。"""
        if self._dirty:
            self._build()
        if not self._bm25 or not self._docs or not (query or "").strip():
            return []
        scores = self._bm25.get_scores(tokenize_zh(query))
        idx = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        out = []
        for i in idx:
            if scores[i] <= 0:
                break
            d = self._docs[i]
            snippet = d["text"][:400]
            out.append({"slug": d["slug"], "title": d["title"], "score": round(float(scores[i]), 2), "snippet": snippet})
            if len(out) >= k:
                break
        return out

    def context_block(self, query: str, k: int = 3) -> str:
        """给 prompt 用的经验块（无命中返回空串，调用方可按需拼接）。"""
        hits = self.search(query, k=k)
        if not hits:
            return ""
        lines = []
        for i, h in enumerate(hits, 1):
            body = h["snippet"].split("\n", 2)[-1].strip().replace("\n", "；")
            lines.append(f"- [经验{i}] {h['title']}：{body[:220]}")
        return "\n".join(lines)

    def stats(self) -> dict[str, Any]:
        kinds: dict[str, int] = {}
        for meta in self._index.values():
            kinds[meta.get("kind", "lesson")] = kinds.get(meta.get("kind", "lesson"), 0) + 1
        return {"pages": len(self._index), "kinds": kinds, "dir": self.root}
