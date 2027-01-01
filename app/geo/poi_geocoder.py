"""高德 POI 地理编码：把"小区名/道路名/地标"精确到坐标。

用途：地图洞察"点击位置 → 弹该位置常见诉求"的小区级定位。
依赖：.env 的 AMAP_KEY（高德 Web服务 key，被 gitignore 排除）。
API：amap /v3/place/text（POI 关键词搜索，精确到楼栋/小区/道路）。
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

import requests
from dotenv import load_dotenv
from loguru import logger

# ⚠️ 必须自己加载 .env：本模块可能被独立脚本首先导入（例如标注用的证据快照脚本）。
#    依赖"别的模块碰巧先调过 load_dotenv()"会让 AMAP_KEY 静默读不到、高德悄悄失效。
load_dotenv()

_BASE = "https://restapi.amap.com/v3/place/text"

_KEY_ENV = "AMAP_KEY"


class PoiGeocoder:
    def __init__(self):
        self.key = os.getenv(_KEY_ENV, "").strip()
        self._resolve_cache: dict[tuple[str, str], tuple[float, Optional[dict[str, Any]]]] = {}
        self._cache_ttl_sec = 30 * 24 * 60 * 60
        if not self.key:
            logger.warning("AMAP_KEY 未配置（请在 .env 填写），POI 定位不可用")

    @property
    def available(self) -> bool:
        return bool(self.key)

    def search(self, keyword: str, city: Optional[str] = None, limit: int = 5) -> list[dict[str, Any]]:
        """高德 POI 关键词搜索，返回 [{name, address, lng, lat, district, type}]。"""
        if not self.key or not keyword:
            return []
        params = {"keywords": keyword, "key": self.key, "offset": limit, "extensions": "base", "page": 1}
        if city:
            params["city"] = city

        # 记账：真实打到高德的请求。缓存命中的路径不会走到这里。
        from app.harness.cost import current_ledger

        led = current_ledger()
        if led is not None:
            led.record_http(1)

        try:
            r = requests.get(_BASE, params=params, timeout=6)
            data = r.json()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"amap poi failed for {keyword!r}: {e}")
            return []
        if data.get("status") != "1":
            logger.warning(f"amap poi resp status !=1 for {keyword!r}: {data.get('info')}")
            return []

        pois = []
        for p in data.get("pois", []):
            loc = (p.get("location") or "").split(",")
            if len(loc) == 2:
                try:
                    pois.append({
                        "name": p.get("name", ""),
                        "address": p.get("address", ""),
                        "district": p.get("adname", ""),
                        "type": p.get("type", ""),
                        "lng": float(loc[0]),
                        "lat": float(loc[1]),
                    })
                except (TypeError, ValueError):
                    continue
        return pois

    def resolve(self, keyword: str, city: Optional[str] = None) -> Optional[dict[str, Any]]:
        """取第一个命中并缓存 30 天，返回 {lng, lat, name, address, district}。"""
        key = (keyword.strip(), (city or "").strip())
        cached = self._resolve_cache.get(key)
        if cached and time.time() - cached[0] < self._cache_ttl_sec:
            from app.harness.cost import current_ledger

            led = current_ledger()
            if led is not None:
                led.record_cache("amap_poi")
            return dict(cached[1]) if cached[1] else None
        pois = self.search(keyword, city=city)
        result = pois[0] if pois else None
        if result:
            self._resolve_cache[key] = (time.time(), result)
        return result

    def resolve_many(
        self,
        keywords: list[str],
        city: Optional[str] = None,
        max_workers: Optional[int] = None,
    ) -> dict[str, Optional[dict[str, Any]]]:
        """并行解析多个候选地名（**I/O 密集**，串行等网络最亏）。

        - 去重后并行：同一候选词只发一次请求；
        - 命中 30 天缓存的词不再打网络（`resolve` 内部判定）；
        - 返回 `{候选词: 命中或 None}`，调用方仍按**自己的候选顺序**取第一个命中，
          所以「候选优先级」语义不变，只是把串行等待换成并发等待；
        - 记账走 `bounded_map` 的 context 拷贝，并行时账本照样累加。
        """
        from app.harness.concurrency import bounded_map

        uniq = list(dict.fromkeys(k.strip() for k in (keywords or []) if k and k.strip()))
        if not uniq:
            return {}
        res = bounded_map(lambda kw: self.resolve(kw, city=city), uniq, max_workers=max_workers)
        return {kw: val for kw, val in zip(uniq, res.values)}


_poi: Optional[PoiGeocoder] = None


def get_poi() -> PoiGeocoder:
    global _poi
    if _poi is None:
        _poi = PoiGeocoder()
    return _poi


# 中文地点后缀（用于从留言文本正则抽取"小区/道路/地标"名称，无需 NER）
PLACE_SUFFIX = ["小区", "花园", "广场", "苑", "园", "城", "公寓", "大厦", "路", "街", "巷", "桥", "村", "镇", "街道", "学校", "医院", "公馆", "中心"]

# 碎片过滤：正则会把跨词的片段也切出来（实测「司鄂州分公司进行小区」被当成地名），
# 这些片段喂给高德会返回**错误区县的 POI**，直接污染地点字段的标注。
_FRAGMENT_BLOCK = (
    "进行", "针对", "关于", "反映", "要求", "希望", "投诉", "举报", "咨询", "建议",
    "申请", "办理", "分公司", "有限公司", "有限", "公司", "我们", "他们", "已经",
    "一直", "无法", "不能", "没有", "存在", "出现", "目前", "现在", "以及", "同时",
    "另外", "此外", "导致", "造成", "影响", "问题", "情况", "相关", "有关", "这个", "那个",
)


def _blocked_word(s: str) -> bool:
    """只看词表，不看长度——用于回退扩展时的**单个分词**判断。

    不能在这里复用 _looks_like_fragment：它含「长度<3 即碎片」的规则，
    会让「中海」「锦城」这类正常的两字词把扩展直接截断。
    """
    return any(w in s for w in _FRAGMENT_BLOCK)


def _looks_like_fragment(name: str) -> bool:
    if len(name) < 3:
        return True
    return _blocked_word(name)


# 功能词/虚词：向后扩展地点跨度时遇到它们就停。
# 没有这一步，分词后的最长跨度会把「今天上午在济宁市共青团路」整段当前地名。
_FUNC_TOKENS = {
    "在", "的", "与", "和", "及", "于", "到", "从", "对", "为", "被", "把", "所",
    "了", "着", "过", "是", "有", "无", "等", "该", "此", "其",
    "我", "你", "他", "她", "它", "我们", "你们", "他们", "本人", "自己", "大家",
    "今天", "昨天", "明天", "上午", "下午", "晚上", "目前", "现在", "当时", "近日", "近期", "长期",
    "有关部门", "相关部门", "部门", "单位", "领导", "政府", "工作人员",
    "处理", "进行", "针对", "关于", "以及", "同时", "另外", "此外",
    "希望", "要求", "反映", "投诉", "举报", "咨询", "建议", "申请",
    "一下", "一直", "已经", "无法", "不能", "没有", "存在", "出现",
    "导致", "造成", "影响", "问题", "情况", "相关", "有关",
    "交汇处", "附近", "门口", "旁边", "周围", "一带", "以及",
}


def extract_place_names(text: str) -> list[str]:
    """从留言文本抽取疑似地点名（含常见后缀的短语），作为 POI 搜索关键词。

    注意：这是轻量抽取（CPU 快、无 GPU），召回有限但零成本；
    更准的可用已有 NER 模型（ner_finetuned_v2，需 GPU）。

    v3：**先 jieba 分词，再从地点后缀往回扩展、遇到功能词即停**。

    为什么不能直接用正则或最长跨度：`[\\u4e00-\\u9fa5]{2,8}` + 后缀不认词边界，
    实测会把「今天上午在济宁市共青团路」切成「**上午在济宁市共青团路**」、
    「分公司进行小区」切成地名。这些碎片喂给高德，高德会照单全收并返回
    **别的区县的 POI**——地点字段的标注就是脏的。宁可召回低，也不要脏。
    """
    if not text:
        return []

    try:
        import jieba

        toks = [t for t in jieba.cut(text) if t and t.strip()]
    except Exception:  # noqa: BLE001
        toks = None

    names: list[str] = []

    if toks:
        suffix = tuple(PLACE_SUFFIX)
        for end, tok in enumerate(toks):
            if not tok.endswith(suffix):
                continue
            span = tok
            # 从后缀词往回扩展，遇到功能词/碎片词就停，总长不超过 12 字
            for k in range(end - 1, max(end - 6, -1), -1):
                prev = toks[k]
                if prev in _FUNC_TOKENS or _blocked_word(prev):
                    break
                if len(prev) + len(span) > 12:
                    break
                span = prev + span
            if len(span) >= 3 and not _looks_like_fragment(span) and span not in names:
                names.append(span)
    else:
        # 兜底：无 jieba 时退回正则（会有碎片，仅在装不上 jieba 时使用）
        import re

        for m in re.finditer(r"[\u4e00-\u9fa5]{2,8}(?:" + "|".join(PLACE_SUFFIX) + ")", text):
            name = m.group(0)
            if not _looks_like_fragment(name) and name not in names:
                names.append(name)

    # 长名优先：更完整的地名通常匹配得更好
    names.sort(key=len, reverse=True)
    return names[:5]
