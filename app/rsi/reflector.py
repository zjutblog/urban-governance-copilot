"""RSI：有界的递归自我改进（Recursive Self-Improvement）。

只做**事后反思 + 有边界的小步调整**，不做无约束自改：

1. **读**：从 `trace.db` 统计运行质量（通过率/升级率/一致性/低置信样本）。
2. **写（知识）**：把趋势写成 wiki 反思页（kind=reflection），成为下一轮可检索的记忆。
3. **提议**：基于样本量给出门控阈值（theta_high/theta_low/k）的小步建议。
4. **应用（可选）**：仅 `apply=True` 且满足护栏时写回 `configs/harness.yaml`：
   - 最小样本数（默认 20 次运行）——样本不足不调；
   - 单次最大步长（theta ±0.05，k ±1）与值域（theta∈[0.3,0.9]，k∈[1,5]）；
   - 先备份、再写入、最后记 changelog（可回滚）。
5. **不碰**：`configs/controller_thresholds.json`（实验试标期冻结物，需人工升版本）。

任何异常都降级为"只报告不改动"，绝不静默改配置。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from typing import Any, Optional

from loguru import logger

from app.knowledge.wiki_store import WikiStore

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TRACE_DB = os.path.join(_ROOT, "data", "trace.db")
_HARNESS_YAML = os.path.join(_ROOT, "configs", "harness.yaml")


def _rsi_dir() -> str:
    return os.getenv("COPILOT_RSI_DIR") or os.path.join(_ROOT, "data", "rsi")


_BOUNDS = {
    "theta_high": (0.30, 0.90, 0.05),
    "theta_low": (0.20, 0.80, 0.05),
    "k": (1, 5, 1),
}


# ---------------------------------------------------------------------------
# 1) 统计
# ---------------------------------------------------------------------------
def collect_stats(window: int = 200, db_path: Optional[str] = None) -> dict[str, Any]:
    path = db_path or _TRACE_DB
    out: dict[str, Any] = {"total": 0, "pass": 0, "retry": 0, "escalate": 0,
                           "avg_consistency": None, "low_consistency": 0,
                           "source": os.path.basename(path), "window": window}
    if not os.path.exists(path):
        return out
    try:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT route, consistency FROM runs WHERE route IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?", (window,)
        ).fetchall()
        conn.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"rsi stats failed: {e}")
        return out

    cons = []
    for r in rows:
        route = (r["route"] or "").strip()
        out["total"] += 1
        if route in ("pass", "retry", "escalate"):
            out[route] += 1
        c = r["consistency"]
        if isinstance(c, (int, float)):
            cons.append(float(c))
            if float(c) < 0.5:
                out["low_consistency"] += 1
    if cons:
        out["avg_consistency"] = round(sum(cons) / len(cons), 3)
    if out["total"]:
        out["pass_rate"] = round(out["pass"] / out["total"], 3)
        out["escalate_rate"] = round(out["escalate"] / out["total"], 3)
    return out


# ---------------------------------------------------------------------------
# 2) 提议
# ---------------------------------------------------------------------------
def _read_quality_gate() -> dict[str, Any]:
    import yaml

    cur = {"k": 3, "theta_high": 0.6, "theta_low": 0.4}
    try:
        with open(_HARNESS_YAML, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        cur.update({k: v for k, v in (raw.get("quality_gate") or {}).items() if k in cur})
    except Exception:  # noqa: BLE001
        pass
    return cur


def propose(stats: dict[str, Any], current: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """给出有边界的阈值建议（只建议，不写）。"""
    cur = current or _read_quality_gate()
    total = stats.get("total", 0)
    props: list[dict[str, Any]] = []
    if total < 20:
        return props  # 样本不足，不调

    pass_rate = stats.get("pass_rate", 0)
    esc_rate = stats.get("escalate_rate", 0)
    avg_c = stats.get("avg_consistency")

    def _clamp(key: str, value: float) -> float:
        lo, hi, _ = _BOUNDS[key]
        return max(lo, min(hi, value))

    # 升级率过高 → 门控偏严：下调 theta_high/theta_low
    if esc_rate > 0.35:
        props.append({"key": "theta_high", "current": cur["theta_high"],
                      "suggested": round(_clamp("theta_high", cur["theta_high"] - 0.05), 3),
                      "reason": f"升级率 {esc_rate:.0%} 偏高，门控过严"})
        props.append({"key": "theta_low", "current": cur["theta_low"],
                      "suggested": round(_clamp("theta_low", cur["theta_low"] - 0.05), 3),
                      "reason": f"升级率 {esc_rate:.0%} 偏高，门控过严"})
    # 升级率过低且一致性偏低 → 门控偏松：上调 theta_high
    if esc_rate < 0.05 and (avg_c or 1) < 0.75:
        props.append({"key": "theta_high", "current": cur["theta_high"],
                      "suggested": round(_clamp("theta_high", cur["theta_high"] + 0.05), 3),
                      "reason": f"平均一致性 {avg_c} 偏低但升级率仅 {esc_rate:.0%}，门控偏松"})
    # 一致性高且升级率高 → 采样数可增（更稳），上限 5
    if (avg_c or 0) > 0.85 and esc_rate > 0.2:
        props.append({"key": "k", "current": cur["k"],
                      "suggested": int(_clamp("k", cur["k"] + 1)),
                      "reason": f"一致性高({avg_c})但升级率 {esc_rate:.0%}，增加采样提升稳定性"})
    # 一致性偏低且 k=1 → 增加采样
    if (avg_c or 1) < 0.6 and int(cur["k"]) == 1:
        props.append({"key": "k", "current": cur["k"],
                      "suggested": int(_clamp("k", 2)),
                      "reason": "一致性偏低且采样数过少"})
    return [p for p in props if p["suggested"] != p["current"]]


# ---------------------------------------------------------------------------
# 3) 应用（准入闸门 + 哈希链审计）
# ---------------------------------------------------------------------------
def _sm_config():
    from app.harness.config import get_harness_config

    return get_harness_config().self_improvement


def _last_pass_rate(rsi_dir: str) -> Optional[float]:
    """读取上一次反思报告里的通过率（用于非退化判定）。"""
    reports = os.path.join(rsi_dir, "reports")
    if not os.path.isdir(reports):
        return None
    files = sorted((f for f in os.listdir(reports) if f.endswith(".json")), reverse=True)
    for f in files[:3]:
        try:
            with open(os.path.join(reports, f), encoding="utf-8") as fh:
                d = json.load(fh)
            pr = (d.get("stats") or {}).get("pass_rate")
            if isinstance(pr, (int, float)):
                return float(pr)
        except Exception:  # noqa: BLE001
            continue
    return None


def _canonical(rec: dict[str, Any]) -> str:
    body = {k: v for k, v in rec.items() if k not in ("hash",)}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _last_hash(path: str) -> str:
    if not os.path.exists(path):
        return "GENESIS"
    last = "GENESIS"
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    last = json.loads(line).get("hash", last)
    except Exception:  # noqa: BLE001
        pass
    return last


def verify_chain(path: Optional[str] = None) -> dict[str, Any]:
    """校验 changelog 哈希链完整性（防篡改/防重排）。"""
    p = path or os.path.join(_rsi_dir(), "changelog.jsonl")
    if not os.path.exists(p):
        return {"ok": True, "records": 0, "path": p}
    import hashlib

    prev = "GENESIS"
    n = 0
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("prev_hash") != prev:
                return {"ok": False, "records": n, "path": p, "broken_at": n + 1, "reason": "prev_hash mismatch"}
            expect = hashlib.sha256(_canonical(rec).encode("utf-8")).hexdigest()
            if rec.get("hash") != expect:
                return {"ok": False, "records": n, "path": p, "broken_at": n + 1, "reason": "hash mismatch"}
            prev = rec["hash"]
            n += 1
    return {"ok": True, "records": n, "path": p}


def admission_gate(stats: dict[str, Any], proposals: list[dict[str, Any]],
                   token: str = "") -> tuple[bool, list[str]]:
    """准入闸门：不满足任一条件就拒绝落盘（拒绝也要留痕）。"""
    sm = _sm_config()
    reasons: list[str] = []
    if not sm.enabled:
        reasons.append("self_improvement.disabled")
    if sm.dry_run:
        reasons.append("self_improvement.dry_run=true（需显式关闭才允许落盘）")
    if not proposals:
        reasons.append("no_proposals")
    if int(stats.get("total", 0)) < int(sm.min_samples):
        reasons.append(f"样本不足：{stats.get('total', 0)} < {sm.min_samples}")
    if sm.apply_requires_token:
        ok_token = bool(token) and (token == sm.apply_token if getattr(sm, "apply_token", "") else True)
        if not ok_token:
            reasons.append("缺少/不匹配的自改进令牌（COPILOT_RSI_APPLY_TOKEN）")
    # 非退化：通过率不得比上一次报告低超过 epsilon
    prev = _last_pass_rate(_rsi_dir())
    cur = stats.get("pass_rate")
    if prev is not None and isinstance(cur, (int, float)) and cur < prev - sm.non_regression_epsilon:
        reasons.append(f"非退化未通过：通过率 {cur:.3f} < 上次 {prev:.3f}")
    # 单次步长上限
    for p in proposals:
        key = p["key"]
        if key in ("theta_high", "theta_low"):
            if abs(float(p["suggested"]) - float(p["current"])) > sm.max_delta + 1e-9:
                reasons.append(f"{key} 调整幅度超过 max_delta={sm.max_delta}")
        if key not in ("k", "theta_high", "theta_low", "temperature", "max_retries"):
            reasons.append(f"{key} 不在可变面 {sm.mutable_surface} 内")
    return (len(reasons) == 0, reasons)


def _append_chained(path: str, rec: dict[str, Any]) -> dict[str, Any]:
    import hashlib

    rec = dict(rec)
    rec["prev_hash"] = _last_hash(path)
    rec["hash"] = hashlib.sha256(_canonical(rec).encode("utf-8")).hexdigest()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    return rec


def _apply(proposals: list[dict[str, Any]], stats: dict[str, Any],
           token: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    """把建议写回 harness.yaml；先过准入闸门，再备份、写入、哈希链记账。"""
    allowed, reasons = admission_gate(stats, proposals, token=token)
    changelog = os.path.join(_rsi_dir(), "changelog.jsonl")
    if not allowed:
        _append_chained(changelog, {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "decision": "reject",
            "reasons": reasons, "candidates": proposals,
        })
        return [], reasons

    rsi_dir = _rsi_dir()
    backup_dir = os.path.join(rsi_dir, "backups")
    os.makedirs(backup_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(backup_dir, f"harness-{ts}.yaml")
    try:
        shutil.copy2(_HARNESS_YAML, backup)
        with open(_HARNESS_YAML, encoding="utf-8") as fh:
            text = fh.read()
        applied = []
        for p in proposals:
            key, new = p["key"], p["suggested"]
            text = _replace_key(text, key, str(int(new)) if key == "k" else str(float(new)))
            applied.append({**p, "applied_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        with open(_HARNESS_YAML, "w", encoding="utf-8") as fh:
            fh.write(text)
        for a in applied:
            _append_chained(changelog, {
                "ts": a["applied_at"], "decision": "admit", "change": a,
                "stats_snapshot": {"total": stats.get("total"), "pass_rate": stats.get("pass_rate"),
                                   "escalate_rate": stats.get("escalate_rate")},
                "backup": backup,
            })
        try:
            from app.harness.config import get_harness_config

            get_harness_config.cache_clear()
        except Exception:  # noqa: BLE001
            pass
        return applied, []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"rsi apply failed, keep original: {e}")
        try:
            if os.path.exists(backup):
                shutil.copy2(backup, _HARNESS_YAML)
        except Exception:  # noqa: BLE001
            pass
        _append_chained(changelog, {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "decision": "error", "error": str(e),
        })
        return [], [f"apply failed: {e}"]


def _replace_key(text: str, key: str, value: str) -> str:
    import re

    return re.sub(rf"(\n\s*{key}:\s*)([^\s#]+)", rf"\g<1>{value}", text, count=1)


# ---------------------------------------------------------------------------
# 4) 主入口
# ---------------------------------------------------------------------------
def reflect(apply: bool = False, window: int = 200, wiki: Optional[WikiStore] = None,
            token: str = "") -> dict[str, Any]:
    """执行一次反思：统计 → 写 wiki 反思页 → 提议 →（可选，过准入闸门后）应用。

    `token`：自改进令牌；未显式传入时读环境变量 COPILOT_RSI_APPLY_TOKEN。
    """
    if not token:
        token = os.getenv("COPILOT_RSI_APPLY_TOKEN", "")
    stats = collect_stats(window=window)
    current = _read_quality_gate()
    proposals = propose(stats, current)
    applied: list[dict[str, Any]] = []
    rejected_reasons: list[str] = []
    if apply:
        applied, rejected_reasons = _apply(proposals, stats, token=token)

    report_md = _render_report(stats, current, proposals, applied, rejected_reasons)
    rsi_dir = _rsi_dir()
    os.makedirs(os.path.join(rsi_dir, "reports"), exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    report_path = os.path.join(rsi_dir, "reports", f"reflect-{ts}.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump({"ts": ts, "stats": stats, "current": current,
                   "proposals": proposals, "applied": applied,
                   "rejected_reasons": rejected_reasons, "report_md": report_md},
                  fh, ensure_ascii=False, indent=1)

    # 反思页写回 wiki（成为下一轮可检索的"记忆"）
    wiki_written = None
    try:
        w = wiki or WikiStore()
        wiki_written = w.upsert(
            "reflection-latest", "系统自我反思（RSI）",
            report_md, kind="reflection", source="rsi",
            tags=["rsi", "self-improvement"],
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"rsi wiki write failed: {e}")

    return {"stats": stats, "current": current, "proposals": proposals,
            "applied": applied, "rejected_reasons": rejected_reasons,
            "report_md": report_md, "report_path": report_path, "wiki": wiki_written}


def _render_report(stats: dict[str, Any], current: dict[str, Any],
                   proposals: list[dict[str, Any]], applied: list[dict[str, Any]],
                   rejected: Optional[list[str]] = None) -> str:
    total = stats.get("total", 0)
    lines = [
        "# 系统自我反思（RSI）",
        "",
        f"- 样本窗口：最近 {stats.get('window')} 次运行，实际 {total} 次",
        f"- 门控通过率：{stats.get('pass_rate', 0):.0%}；升级人工：{stats.get('escalate_rate', 0):.0%}",
        f"- 平均一致性：{stats.get('avg_consistency')}",
        f"- 当前门控阈值：k={current.get('k')}, theta_high={current.get('theta_high')}, theta_low={current.get('theta_low')}",
        "",
    ]
    if total < 20:
        lines.append("> 样本不足 20 次，本轮只记录、不调整阈值。")
    if proposals:
        lines.append("## 本轮建议")
        for p in proposals:
            mark = "已应用" if any(a["key"] == p["key"] for a in applied) else "待确认"
            lines.append(f"- {p['key']}: {p['current']} → {p['suggested']}（{p['reason']}）[{mark}]")
    else:
        lines.append("## 本轮建议")
        lines.append("- 当前指标在合理区间，无需调整阈值。")
    if applied:
        lines.append("")
        lines.append(f"> 已应用 {len(applied)} 项调整（已过准入闸门），备份与哈希链 changelog 见 data/rsi/。")
    if rejected:
        lines.append("")
        lines.append("## 准入闸门拒绝")
        for r in rejected:
            lines.append(f"- {r}")
    lines.append("")
    lines.append("> 约束：harness 是唯一可变面（权重与动作白名单不可自改）；默认 dry-run；"
                 "落盘需令牌、最小样本、非退化校验与哈希链审计。")
    return "\n".join(lines) + "\n"
