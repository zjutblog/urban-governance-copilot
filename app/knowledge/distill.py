"""经验蒸馏：把一次成功运行压缩成一条可复用的 wiki 经验。

原则（避免污染知识库）：
- **只收成功样本**：门控 `pass`（或人工复核通过）才写；escalate/失败不写。
- **只存归纳，不存原文**：摘要 + 归口 + 措施 + 政策 + 紧急度；不落群众原文（隐私）。
- **确定性生成**：不额外调用 LLM（零成本、可复现）；LLM 摘要只作为可选增强。
"""
from __future__ import annotations

from typing import Any, Optional

from app.knowledge.wiki_store import _slugify


def _short(text: Any, n: int = 80) -> str:
    s = str(text or "").strip().replace("\n", " ")
    return s[:n] + ("…" if len(s) > n else "")


def _work_order(state: dict) -> dict:
    return state.get("work_order") or {}


def distill_from_state(state: dict) -> Optional[dict[str, Any]]:
    """从运行状态蒸馏一条经验；不该写时返回 None。"""
    route = (state.get("gate_result") or {}).get("route")
    review = state.get("review")
    review_status = getattr(review, "review_status", None) if review is not None else None
    if route != "pass" and review_status != "approved":
        return None

    decision = state.get("decision")
    analysis = state.get("analysis")
    if decision is None:
        return None

    wo = _work_order(state)
    field = wo.get("field") or getattr(analysis, "category", None) or "综合"
    complaint_type = wo.get("complaint_type") or ""
    department = (getattr(decision, "responsible_department", None) or wo.get("responsible_department") or "").strip()
    measures = (getattr(decision, "recommended_action", None) or wo.get("measures") or "").strip()
    if not department and not measures:
        return None

    policies = list(getattr(decision, "policy_references", None) or wo.get("policy_basis") or [])[:3]
    cases = list(getattr(decision, "related_cases", None) or wo.get("reference_cases") or [])[:3]
    urgency = wo.get("urgency") or getattr(analysis, "urgency", "") if analysis else wo.get("urgency", "")
    risk = wo.get("risk_level") or getattr(analysis, "risk_level", "") if analysis else wo.get("risk_level", "")
    deadline = wo.get("deadline") or ""

    title = f"{field}{('·' + complaint_type) if complaint_type else ''}类诉求办理经验"
    bullets = []
    if department:
        bullets.append(f"归口：{department}")
    if measures:
        bullets.append(f"处置：{_short(measures, 90)}")
    if policies:
        bullets.append("政策：" + "、".join(str(p) for p in policies))
    if cases:
        bullets.append("参考案例：" + "、".join(str(c) for c in cases))
    if urgency or risk:
        bullets.append(f"紧急度/风险：{urgency or '-'} / {risk or '-'}")
    if deadline:
        bullets.append(f"办理时限：{deadline}")

    slug = _slugify(f"lesson-{field}-{department}") if department else _slugify(f"lesson-{field}")
    return {
        "kind": "lesson",
        "title": title,
        "tags": [t for t in (field, complaint_type, _short(department, 20)) if t],
        "bullets": bullets,
        "slug": slug,
        "source": "run",
        "count_delta": 1,
    }
