"""政府工单格式 PDF 导出。

把 `app/agents/work_order.py` 生成的处理工单渲染成一份 A4 版式、
可直接打印签发的《人民网留言办理工单》。

- 中文字体使用 reportlab 内置的 STSong-Light（UnicodeCIDFont），不依赖系统字体文件。
- 版式：标题 / 编号 / 基本信息表 / 诉求原文 / 拟办意见 / 处置措施 /
  政策依据 / 参考案例 / 面向群众回复 / 复核信息 / 签发栏。
"""
from __future__ import annotations

import io
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

_FONT = "STSong-Light"
_REGISTERED = False


def _ensure_font() -> str:
    global _REGISTERED
    if not _REGISTERED:
        try:
            pdfmetrics.registerFont(UnicodeCIDFont(_FONT))
            _REGISTERED = True
        except Exception:  # noqa: BLE001
            pass
    return _FONT


def _styles() -> dict[str, ParagraphStyle]:
    f = _ensure_font()
    return {
        "title": ParagraphStyle("wo-title", fontName=f, fontSize=20, leading=26,
                                alignment=TA_CENTER, spaceAfter=6),
        "subtitle": ParagraphStyle("wo-sub", fontName=f, fontSize=10.5, leading=15,
                                   alignment=TA_CENTER, textColor=colors.HexColor("#555555")),
        "h2": ParagraphStyle("wo-h2", fontName=f, fontSize=12, leading=18,
                             spaceBefore=8, spaceAfter=4, textColor=colors.HexColor("#123a78")),
        "body": ParagraphStyle("wo-body", fontName=f, fontSize=10.5, leading=16,
                               alignment=TA_LEFT, wordWrap="CJK"),
        "kv": ParagraphStyle("wo-kv", fontName=f, fontSize=10.5, leading=15,
                             alignment=TA_LEFT, wordWrap="CJK"),
        "small": ParagraphStyle("wo-small", fontName=f, fontSize=9, leading=13,
                                textColor=colors.HexColor("#666666"), wordWrap="CJK"),
        "right": ParagraphStyle("wo-right", fontName=f, fontSize=10.5, leading=15,
                                alignment=TA_RIGHT),
    }


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    s = "" if text is None else str(text)
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return Paragraph(s.replace("\n", "<br/>"), style)


def _kv_table(rows: list[tuple[str, str]], st: dict[str, ParagraphStyle]) -> Table:
    data = [[_p(k, st["kv"]), _p(v, st["kv"])] for k, v in rows]
    t = Table(data, colWidths=[32 * mm, 132 * mm])
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#b9c4d4")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef3fa")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return t


def build_work_order_pdf(order: dict[str, Any]) -> bytes:
    """把工单 dict 渲染成 PDF 字节流。"""
    st = _styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title=f"人民网留言办理工单 {order.get('order_id', '')}",
        author="城市治理 Copilot",
    )

    flow: list[Any] = []
    flow.append(_p("人民网留言办理工单", st["title"]))
    flow.append(_p(f"编号：{order.get('order_id') or '—'}    生成时间：{order.get('created_at') or '—'}",
                   st["subtitle"]))
    flow.append(Spacer(1, 5 * mm))

    # 一、基本信息
    flow.append(_p("一、基本信息", st["h2"]))
    flow.append(_kv_table([
        ("诉求编号", order.get("order_id") or "—"),
        ("诉求类别", order.get("complaint_type") or "—"),
        ("问题领域", order.get("field") or "—"),
        ("事发区域", order.get("region") or "—"),
        ("紧急程度", order.get("urgency") or "—"),
        ("风险等级", order.get("risk_level") or "—"),
        ("处置难度", order.get("difficulty") or "—"),
        ("来源", "人民网领导留言板"),
    ], st))

    # 二、诉求摘要与原文
    flow.append(_p("二、诉求摘要", st["h2"]))
    flow.append(_p(order.get("complaint_summary") or "—", st["body"]))
    flow.append(_p("三、诉求原文", st["h2"]))
    flow.append(_p(order.get("source_content") or "—", st["body"]))

    # 四、拟办意见
    flow.append(_p("四、拟办意见", st["h2"]))
    flow.append(_kv_table([
        ("责任部门", order.get("responsible_department") or "待核实"),
        ("承 办 人", order.get("handler") or "—"),
        ("办理时限", order.get("deadline") or "—"),
    ], st))

    # 五、处置措施
    flow.append(_p("五、处置措施", st["h2"]))
    flow.append(_p(order.get("measures") or "—", st["body"]))

    # 六、政策依据
    basis = order.get("policy_basis") or []
    flow.append(_p("六、政策依据", st["h2"]))
    if basis:
        for i, b in enumerate(basis, 1):
            flow.append(_p(f"{i}. {b}", st["body"]))
    else:
        flow.append(_p("（暂无匹配条款，建议按属地管理职责办理）", st["small"]))

    # 七、参考案例
    cases = order.get("reference_cases") or []
    flow.append(_p("七、参考案例", st["h2"]))
    if cases:
        flow.append(_p("；".join(str(c) for c in cases), st["body"]))
    else:
        flow.append(_p("（无同类历史案例）", st["small"]))

    # 八、面向群众回复（拟稿）
    flow.append(_p("八、面向群众回复（拟稿）", st["h2"]))
    flow.append(_p(order.get("reply_to_citizen") or "—", st["body"]))
    flow.append(_p("（以上为系统拟稿，须经人工审核后发布）", st["small"]))

    # 九、复核信息
    flow.append(_p("九、复核信息", st["h2"]))
    flow.append(_kv_table([
        ("复核结论", order.get("review_route") or "—"),
        ("置信度", str(order.get("confidence", "—"))),
        ("风险提示", order.get("risk_warning") or "无明显风险"),
    ], st))

    # 十、签发栏
    flow.append(_p("十、签发", st["h2"]))
    sign = Table([
        [_p("承办人（签字）：__________", st["kv"]), _p("审核人（签字）：__________", st["kv"])],
        [_p("签发领导（签字）：__________", st["kv"]), _p("日期：______年____月____日", st["kv"])],
    ], colWidths=[82 * mm, 82 * mm])
    sign.setStyle(TableStyle([
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    flow.append(KeepTogether([sign]))

    doc.build(flow)
    return buf.getvalue()
