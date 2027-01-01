"""离线地理编码：文本地点 -> 经纬度。

流程：cpca 抽取省市区（离线）-> 查行政区划中心点表（DataV 数据，离线）。
带内存缓存，避免重复计算。

硬纪律：**同名区县不许任取一行**
--------------------------------
`region_centers.csv` 里同名区县有 38 个（东区 有 香港/攀枝花，新城区 有 西安/呼和浩特，
南山区 有 深圳/鹤岗…）。旧实现用 `set_index("district").loc[dist]` 取第一行，
于是「新城区」返回哪个省完全取决于 CSV 行序——这就是"碰巧蒙对"：
同一个名字有时对、有时错，而且错得没有规律。现在改成：

1. **消歧**：约束（该区县行的 city 必须是查询里的市）能唯一确定才返回；
2. **一致**：只有一条候选、或所有候选在关键字段上取值相同，才返回；
3. **否则返回 None** —— 宁可查不到（上层记 unknown / 标 inferred），也不猜一个省。
"""
from __future__ import annotations

import os
import math
from typing import Any, Optional

import cpca
import pandas as pd
from loguru import logger

from app.geo.region_index import _MUNICIPALITIES, _norm, get_region_index, same_place

_CSV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "region_centers.csv",
)


def haversine_km(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """两点球面距离（公里）。"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class Geocoder:
    def __init__(self, csv_path: str = _CSV_PATH):
        self.df = pd.read_csv(csv_path, dtype=str)
        # 构建索引
        self._district = self.df[self.df["level"] == "district"].set_index("district")
        self._city = self.df[self.df["level"] == "city"].set_index("city")
        self._province = self.df[self.df["level"] == "province"].set_index("province")
        # 权威层级判定器（与本模块同一份 CSV，回答"这条链自洽吗"）
        self._region = get_region_index() if csv_path == _CSV_PATH else None
        self._cache: dict[str, Optional[dict[str, Any]]] = {}

    def _lookup(self, prov, city, dist) -> Optional[dict[str, Any]]:
        """按「区县 → 市 → 省」逐级下探；**任何一步消歧不了就返回 None**。"""
        if dist and dist in self._district.index:
            rows = self._district.loc[[dist]]
            if isinstance(rows, pd.Series):          # 单行
                rows = rows.to_frame().T
            ok = rows
            # 消歧 1：查询里带了市/省，就用它约束到同一棵树
            if city:
                same = ok[ok["city"].map(lambda x: same_place(_norm(x), city))]
                if len(same):
                    ok = same
            if prov:
                same = ok[ok["province"].map(lambda x: same_place(_norm(x), prov))]
                if len(same):
                    ok = same
            # 消歧 2：多条候选只有在 (省,市) 上取值一致时才敢用；
            #          否则同名区县未消歧 → 拒绝，而不是任取第一行
            keys = {( _norm(r["province"]), _norm(r["city"])) for _, r in ok.iterrows()}
            if len(keys) != 1:
                logger.debug(f"geocode ambiguous for {dist!r} (city={city!r}, prov={prov!r}): {sorted(keys)}")
                return None
            r = ok.iloc[0]
            return self._make(_norm(r["province"]), _norm(r["city"]), dist,
                              r["lng"], r["lat"], "district")
        if city and city in self._city.index:
            rows = self._city.loc[[city]]
            if isinstance(rows, pd.Series):
                rows = rows.to_frame().T
            ok = rows
            if prov:
                same = ok[ok["province"].map(lambda x: same_place(_norm(x), prov))]
                if len(same):
                    ok = same
            provs = {_norm(r["province"]) for _, r in ok.iterrows()}
            if len(provs) != 1:
                logger.debug(f"geocode ambiguous for city {city!r} (prov={prov!r}): {sorted(provs)}")
                return None
            r = ok.iloc[0]
            return self._make(_norm(r["province"]), city, "", r["lng"], r["lat"], "city")
        if prov and prov in self._province.index:
            rows = self._province.loc[[prov]]
            if isinstance(rows, pd.Series):
                rows = rows.to_frame().T
            r = rows.iloc[0]
            return self._make(prov, "", "", r["lng"], r["lat"], "province")
        return None

    @staticmethod
    def _make(prov, city, dist, lng, lat, level) -> Optional[dict[str, Any]]:
        try:
            return {
                "province": prov,
                "city": city,
                "district": dist,
                "lng": float(lng),
                "lat": float(lat),
                "level": level,
            }
        except (TypeError, ValueError):
            return None

    def geocode(self, text: str) -> Optional[dict[str, Any]]:
        text = (text or "").strip()
        if not text:
            return None
        if text in self._cache:
            return self._cache[text]

        try:
            r = cpca.transform([text]).iloc[0]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"cpca failed for {text!r}: {e}")
            self._cache[text] = None
            return None

        prov = None if pd.isna(r["省"]) else str(r["省"])
        city = None if pd.isna(r["市"]) else str(r["市"])
        dist = None if pd.isna(r["区"]) else str(r["区"])

        result = self._lookup(prov, city, dist)
        self._cache[text] = result
        return result

    def geocode_batch(self, texts: list[str]) -> list[Optional[dict[str, Any]]]:
        return [self.geocode(t) for t in texts]


_geocoder: Optional[Geocoder] = None


def get_geocoder() -> Geocoder:
    global _geocoder
    if _geocoder is None:
        _geocoder = Geocoder()
        logger.info("geocoder loaded")
    return _geocoder
