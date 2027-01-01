# -*- coding: utf-8 -*-
"""行政区划层级一致性的**权威判定**（只读 `data/region_centers.csv`）。

为什么需要这个模块
------------------
地点字段最容易出的错不是「取不到值」，而是「**把不同候选的层级拼起来**」：

- 高德返回区县 `昌吉市`（新疆），元数据 `市对象` 是 `昌吉回族自治州`；
  另一个候选「北京丽苑」的离线兜底给的是 `北京市`（省级）；
  拼起来就成了 `province=北京市, city=昌吉回族自治州, district=昌吉市`
  ——**首都的省 + 新疆的州 + 新疆的县级市**，地理上不自洽，却每一格都"有来源"。
- `data/region_centers.csv` 里同名区县有 38 个（东区/南山区/新城区/和平区…），
  「按名字取第一行」等于随机挑一个省，蒙对蒙错完全取决于行序。

所以层级不能"逐个字段各自找来源"，必须先判定候选之间**在行政区划上是否相容**，
只允许同一棵树上的层级留在最终值里。本模块就是那个判定器，也是唯一读取该 CSV
来回答「区县属于哪个市/省」的地方。

判定口径（三态，**必须区分"矛盾"与"查不到"**）
--------------------------------------------
- `True`  —— 表里证明相容（例如 梁溪区 属于 无锡市，无锡市 属于 江苏省）
- `False` —— 表里证明矛盾（例如 昌吉市 不属于 北京市）
- `None`  —— 表里查不到，无法判定（例如 POI 名、街道名，表里根本没有这些层级）

`None` **不等于** `True`。查不到时必须由调用方决定：要么丢弃该层级，要么显式标注
为推断（`inferred`）并接受它没有被证明过。把 `None` 当成 `True` 就是本模块要消灭
的那种"碰巧蒙对"。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

import pandas as pd

_CSV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
    "region_centers.csv",
)

#: 直辖市的行政区划表里 省=市=同名（北京市/北京市），比较时按"同名即等价"处理。
_MUNICIPALITIES = ("北京市", "上海市", "天津市", "重庆市")


def same_place(a: Optional[str], b: Optional[str]) -> bool:
    """两个行政区名是否指同一个地方（直辖市允许 `北京市` == `北京`）。"""
    x, y = (a or "").strip(), (b or "").strip()
    if not x or not y:
        return False
    if x == y:
        return True
    return x.rstrip("市") == y.rstrip("市") and x.rstrip("市") in (
        m.rstrip("市") for m in _MUNICIPALITIES
    )


@dataclass(frozen=True)
class RegionRef:
    """表里的一行：一条**自洽的**省/市/区县链。"""

    province: str
    city: str
    district: str
    lng: float
    lat: float
    level: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "province": self.province,
            "city": self.city,
            "district": self.district,
            "lng": self.lng,
            "lat": self.lat,
            "level": self.level,
        }


def _norm(v: Any) -> str:
    s = "" if v is None else str(v).strip()
    return "" if s.lower() in ("nan", "none") else s


class RegionIndex:
    """`region_centers.csv` 的只读索引，回答"这条链自洽吗"。"""

    def __init__(self, csv_path: str = _CSV_PATH):
        df = pd.read_csv(csv_path, dtype=str)
        for col in ("province", "city", "district", "lng", "lat", "level"):
            if col not in df.columns:
                raise ValueError(f"region_centers.csv 缺列 {col}")
        self.df = df
        self.provinces: set[str] = {_norm(v) for v in df["province"]} - {""}
        self.cities: set[str] = {_norm(v) for v in df["city"]} - {""}
        self.districts: set[str] = {_norm(v) for v in df["district"]} - {""}
        dist = df[df["level"] == "district"]
        self._district_rows: dict[str, list[RegionRef]] = {}
        for r in dist.itertuples(index=False):
            ref = self._ref(r)
            self._district_rows.setdefault(ref.district, []).append(ref)
        # 市级索引：city 行按 city 名索引；province 行按 province 名索引
        # （查询词可能就是"北京市"这种直辖市名，此时 province 行才是答案）。
        self._city_rows: dict[str, list[RegionRef]] = {}
        for lv, key in (("city", "city"), ("province", "province")):
            for r in df[df["level"] == lv].itertuples(index=False):
                ref = self._ref(r)
                name = ref.city if key == "city" else ref.province
                self._city_rows.setdefault(name, []).append(ref)

    @staticmethod
    def _ref(r: Any) -> RegionRef:
        def f(v: Any) -> float:
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        return RegionRef(_norm(r.province), _norm(r.city), _norm(r.district),
                         f(r.lng), f(r.lat), _norm(r.level))

    # ---- 存在性（用于「这个提及是不是一个真行政区」） ----

    def has_province(self, province: Optional[str]) -> bool:
        p = _norm(province)
        return bool(p) and (p in self.provinces or any(same_place(p, x) for x in self.provinces))

    def has_city(self, city: Optional[str]) -> bool:
        c = _norm(city)
        if not c:
            return False
        if c in self.cities:
            return True
        # 直辖市：表里可能只以 province 行出现（北京市/上海市/天津市/重庆市）
        return any(same_place(c, m) and (m in self.provinces) for m in _MUNICIPALITIES)

    def has_district(self, district: Optional[str]) -> bool:
        d = _norm(district)
        return bool(d) and d in self.districts

    # ---- 查询：某个区县/城市对应哪些链 ----

    def chains_of_district(self, district: Optional[str]) -> list[RegionRef]:
        return list(self._district_rows.get(_norm(district), ()))

    def chains_of_city(self, city: Optional[str]) -> list[RegionRef]:
        return self._city_index(_norm(city))

    def _city_index(self, city: str) -> list[RegionRef]:
        return list(self._city_rows.get(city, ()))

    # ---- 一致性判定（核心） ----

    def is_consistent(
        self,
        province: Optional[str] = None,
        city: Optional[str] = None,
        district: Optional[str] = None,
    ) -> Optional[bool]:
        """这三个层级能不能同时出现在一棵树上？

        返回 `True` 相容 / `False` 矛盾 / `None` 无法判定。

        **只在能给结论时才给结论**：
        - 一个层级都不给 → `None`；
        - 该层级根本不在表里（街道、POI）→ `None`；
        - 在表里对应**多条**互不相同的链（`新城区` 有 西安/呼和浩特 两行）→ `None`，
          因为"存在一条链同时满足"不等于"这条链唯一"，后者才是能当证据用的东西；
        - 一条都对不上，而查询确实给了候选 → `False`（这是真的矛盾）。
        """
        p, c, d = _norm(province), _norm(city), _norm(district)
        if not (p or c or d):
            return None
        if d:
            rows = self._district_rows.get(d)
            if not rows:
                return None
            cands = rows
        elif c:
            if not self.has_city(c):
                return None
            cands = self._city_index(c)
        elif self.has_province(p):
            cands = self._city_index(p) or [RegionRef(p, "", "", 0.0, 0.0, "province")]
        else:
            return None
        hit = [r for r in cands if self._row_matches(r, p, c, d)]
        if not hit:
            return False
        if len(hit) == 1:
            return True
        keys = {(r.province, r.city, r.district) for r in hit}
        return True if len(keys) == 1 else None

    @staticmethod
    def _row_matches(ref: RegionRef, p: str, c: str, d: str) -> bool:
        if d and not same_place(ref.district, d):
            return False
        if c and not same_place(ref.city or ref.province, c):
            return False
        if p and not same_place(ref.province, p):
            return False
        return True

    def resolve(
        self,
        province: Optional[str] = None,
        city: Optional[str] = None,
        district: Optional[str] = None,
    ) -> list[RegionRef]:
        """把这条链在表里能对上的行全部返回（可能多行 = 同名区县未消歧）。"""
        p, c, d = _norm(province), _norm(city), _norm(district)
        rows = self._district_rows.get(d, []) if d else (
            self._city_index(c) if c else []
        )
        out = []
        for ref in rows:
            if c and not same_place(ref.city or ref.province, c):
                continue
            if p and not same_place(ref.province, p):
                continue
            out.append(ref)
        return out

    def agreed(self, province: Optional[str], city: Optional[str], district: Optional[str],
               field: str) -> Optional[str]:
        """多行候选在某个字段上是否**一致**；一致才返回该值，否则 None。

        这是"不许蒙"的具体化：`新城区` 在表里对应 西安市/呼和浩特市 两个市，
        没有额外线索时哪个都不能选，必须返回 None 而不是"取第一行"。
        """
        rows = self.resolve(province, city, district)
        if not rows:
            return None
        vals = {_norm(getattr(r, field, "")) for r in rows}
        vals.discard("")
        return vals.pop() if len(vals) == 1 else None


@lru_cache(maxsize=1)
def get_region_index() -> RegionIndex:
    return RegionIndex()


def is_consistent(
    province: Optional[str] = None,
    city: Optional[str] = None,
    district: Optional[str] = None,
) -> Optional[bool]:
    return get_region_index().is_consistent(province, city, district)


def has_level_value(level: str, value: Optional[str]) -> bool:
    """这个值是不是该层级的**真实行政区名**（街道/POI 一律返回 False）。"""
    idx = get_region_index()
    if level == "province":
        return idx.has_province(value)
    if level == "city":
        return idx.has_city(value)
    if level == "district":
        return idx.has_district(value)
    return False
