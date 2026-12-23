"""루트 최적화 엔진 (체인 검색 버전).

목표: LSP 최대화 (효율은 보조)
패턴: 당일 / 1박2일 / 2박3일

핵심 알고리즘: 일반 체인 DFS
  - 동일 base에서 출발해 동일 base로 귀환하는 모든 비행 시퀀스
  - 환승 도시 자유롭게 (예: HND→KMQ→OKA→ISG→KIX→HND)
  - MCT, 시간 윈도우, 재방문 제한 등 제약 적용

성능: time_budget_sec로 검색 시간 상한 설정.
"""

from __future__ import annotations
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from .data import flights_by_origin
from .rules import (LSP_PER_SEGMENT, fop_per_segment, safe_mct, PATTERNS)
from .fares import match_flight


# 모듈 레벨 운임 조회 캐시 (한 번의 검색 동안만 유효)
_FARE_LOOKUP_CACHE: dict = {}

# 検索ごとの設定 (search_routes が設定)。Streamlit は利用者ごとに別スレッドで動くため
# スレッドローカルにして、同時検索で設定 (座席・目的・最新時刻) が混ざらないようにする。
class _TLCfg(threading.local):
    def __init__(self):
        self.d = {"cabin": "Y", "objective": "lsp", "overlay": None, "ovcache": {}}


_TL = _TLCfg()


class _CfgProxy:
    def get(self, k, default=None):
        return _TL.d.get(k, default)

    def __getitem__(self, k):
        return _TL.d[k]

    def __setitem__(self, k, v):
        _TL.d[k] = v


SEARCH_CFG = _CfgProxy()
NO_PRICE = 10 ** 9


def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _weekday_idx(d: date) -> int:
    """월=1 ... 일=7."""
    return d.isoweekday()


@dataclass
class Segment:
    flight_no: str
    origin: str
    destination: str
    dep_time: str
    arr_time: str
    flight_date: date
    miles: int
    flight_min: int
    miles_est: bool = False
    price: Optional[int] = None   # 参考運賃 (JAL 運賃の目安)
    status: str = ""              # ok / partner / saved / notlisted / more / unknown / unchecked / "" (未照会)
    tt_dep: str = ""              # 駅探の時刻 (最新時刻で修正された場合のみ)
    tt_arr: str = ""
    asof: str = ""                # 保存値の取得日 (status == saved のとき)

    @property
    def dep_min(self) -> int:
        return _to_min(self.dep_time)

    @property
    def arr_min(self) -> int:
        return _to_min(self.arr_time)


@dataclass
class Route:
    segments: list[Segment] = field(default_factory=list)
    pattern: str = "day"
    overnight_cities: list[str] = field(default_factory=list)
    lsp: int = 0
    fop: int = 0
    miles: int = 0
    price: Optional[int] = None   # 全区間の参考運賃合計 (不明区間があれば None)
    price_partial: int = 0        # 判明している区間の合計
    price_missing: int = 0        # 運賃不明の区間数
    fare_class: str = "Saver"
    score: float = 0.0
    confidence: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def num_segments(self) -> int:
        return len(self.segments)

    @property
    def num_airports(self) -> int:
        ap = set()
        for s in self.segments:
            ap.add(s.origin)
            ap.add(s.destination)
        return len(ap)

    @property
    def total_minutes(self) -> int:
        if not self.segments:
            return 0
        first = self.segments[0]
        last = self.segments[-1]
        days = (last.flight_date - first.flight_date).days
        return days * 24 * 60 + (last.arr_min - first.dep_min)


# =====================================================================
# DB 캐싱
# =====================================================================

_MISSING = object()


def apply_overlay(f: dict, fl) -> dict:
    """駅探の1便に取得した時刻・運賃を重ねた dict を返す (元の dict は変更しない)."""
    if fl is _MISSING:
        return {**f, "price": None, "status": "unchecked", "tt_dep": "", "tt_arr": "", "asof": ""}
    rec, st = match_flight(fl, f["flight_no"], f["dep_time"])
    if not rec:
        return {**f, "price": None, "status": st, "tt_dep": "", "tt_arr": "", "asof": ""}
    dep = rec.get("dep") or f["dep_time"]
    arr = rec.get("arr") or f["arr_time"]
    if _to_min(arr) < _to_min(dep):  # 念のため (日付跨ぎは国内線では無い)
        arr = f["arr_time"]
    asof = rec.get("asof", "")
    if asof:
        st = "saved"
    changed = dep != f["dep_time"] or arr != f["arr_time"]
    return {**f, "dep_time": dep, "arr_time": arr, "price": rec.get("price"), "status": st,
            "tt_dep": f["dep_time"] if changed else "", "tt_arr": f["arr_time"] if changed else "", "asof": asof}


def _flights_by_origin_cache(flight_date: date) -> dict[str, list[dict]]:
    """その日に運航する便を出発空港別に (CSVから)。最新時刻オーバーレイがあれば適用."""
    base = flights_by_origin(flight_date)
    ov = SEARCH_CFG.get("overlay")
    if not ov:
        return base
    key = flight_date.isoformat()
    cache = SEARCH_CFG["ovcache"]
    if key in cache:
        return cache[key]
    out = {}
    for o, fl in base.items():
        lst = [apply_overlay(f, ov.get((key, o, f["destination"]), _MISSING)) for f in fl]
        lst.sort(key=lambda x: x["dep_time"])
        out[o] = lst
    cache[key] = out
    return out


def _flight_to_segment(f: dict, flight_date: date) -> Segment:
    return Segment(
        flight_no=f["flight_no"],
        origin=f["origin"],
        destination=f["destination"],
        dep_time=f["dep_time"],
        arr_time=f["arr_time"],
        flight_date=flight_date,
        miles=f["miles"],
        flight_min=60,
        miles_est=f.get("miles_est", False),
        price=f.get("price"),
        status=f.get("status", ""),
        tt_dep=f.get("tt_dep", ""),
        tt_arr=f.get("tt_arr", ""),
        asof=f.get("asof", ""),
    )


# =====================================================================
# 가격 / 점수
# =====================================================================

def clear_fare_cache():
    pass


def score_route(segments: list[Segment], fare_class: str = "Saver",
                overnight_cities: list[str] = None) -> Route:
    """目的別スコア.

    lsp   : LSP*1000 + 空港数*10 + マイル/100
    fop   : FOP (そのまま) + 空港数
    count : セグメント数*1000 - 総所要時間(分)/10  (短時間で回数を稼ぐ)
    cheap : LSP 1pt あたりの参考運賃が安いほど高スコア (運賃不明区間を含むルートは最下位)
    """
    overnight_cities = overnight_cities or []
    cabin = SEARCH_CFG.get("cabin", "Y")
    objective = SEARCH_CFG.get("objective", "lsp")
    lsp = len(segments) * LSP_PER_SEGMENT
    miles = sum(s.miles for s in segments)
    fop = sum(fop_per_segment(s.miles, fare_class, cabin) for s in segments)
    airports = set()
    for s in segments:
        airports.add(s.origin)
        airports.add(s.destination)
    known = [s.price for s in segments if s.price is not None]
    missing = len(segments) - len(known)
    total = sum(known) if not missing else None
    if objective == "cheap":
        score = (-(total / max(lsp, 1)) + lsp / 100) if total is not None else -NO_PRICE
    elif objective == "fop":
        score = fop + len(airports)
    elif objective == "count":
        first, last = segments[0], segments[-1]
        total_min = (last.flight_date - first.flight_date).days * 1440 + (last.arr_min - first.dep_min)
        score = len(segments) * 1000 - total_min / 10
    else:
        score = lsp * 1000 + len(airports) * 10 + miles / 100
    return Route(segments=segments, overnight_cities=overnight_cities,
                 lsp=lsp, fop=fop, miles=miles, price=total, fare_class=fare_class,
                 score=score, confidence=0, price_partial=sum(known), price_missing=missing)


# =====================================================================
# 핵심: 체인 DFS
# =====================================================================

def _generate_chains(start_airport: str, end_airport: Optional[str],
                     flight_date: date, flight_cache: dict,
                     min_segments: int, max_segments: int,
                     time_start_min: int = 6 * 60,
                     time_end_min: int = 22 * 60,
                     max_revisits: int = 5,
                     top_n: int = 50,
                     time_budget_sec: float = 2.0,
                     force_first_dest: Optional[str] = None,
                     allowed_airports: Optional[set[str]] = None
                     ) -> list[list[dict]]:
    """체인 검색 DFS.

    force_first_dest: 첫 비행의 도착지를 고정 (다양성 보장용).
    allowed_airports: None이면 모든 공항 허용. 지정 시 이 set 안의 공항만 사용.
                      start_airport와 end_airport는 자동으로 포함됨.
    """
    chains: list[list[dict]] = []
    seen_sigs: dict = {}      # sig -> chains 内の index
    cheap = SEARCH_CFG.get("objective") == "cheap"
    priced = bool(SEARCH_CFG.get("overlay"))   # 運賃が分かるなら同じ経路は安い便の組合せを残す

    def _cost(c):
        return sum(f.get("price") or NO_PRICE for f in c)
    start_time = _time.time()
    path: list[dict] = []

    if min_segments == 0 and (end_airport is None or end_airport == start_airport):
        chains.append([])
        seen_sigs[(start_airport,)] = 0

    def dfs(current_airport: str, current_time: int):
        if _time.time() - start_time > time_budget_sec:
            return
        if len(chains) >= top_n * 4:
            return

        valid_ending = (
            (end_airport is None or current_airport == end_airport)
            and len(path) >= max(1, min_segments)
        )
        if valid_ending:
            sig = tuple([path[0]["origin"]] +
                        [f["destination"] for f in path])
            if sig not in seen_sigs:
                seen_sigs[sig] = len(chains)
                chains.append(list(path))
            elif priced and _cost(path) < _cost(chains[seen_sigs[sig]]):
                chains[seen_sigs[sig]] = list(path)   # 同じ経路でより安い便の組合せ

        if len(path) >= max_segments:
            return

        mct = safe_mct(current_airport) if path else 0
        min_dep = current_time + mct

        flights_to_try = flight_cache.get(current_airport, [])
        # 루트에서 첫 도시를 강제 (다양성 보장)
        if not path and force_first_dest is not None:
            flights_to_try = [f for f in flights_to_try
                              if f["destination"] == force_first_dest]
        if cheap:  # 運賃の分かる便だけ、安い順に試す
            flights_to_try = sorted((f for f in flights_to_try if f.get("price")),
                                    key=lambda f: f["price"])

        for f in flights_to_try:
            dep_min = _to_min(f["dep_time"])
            if dep_min < min_dep:
                continue
            arr_min = _to_min(f["arr_time"])
            if arr_min > time_end_min:
                continue

            next_airport = f["destination"]

            # 조합 공항 제한 (allowed_airports)
            if allowed_airports is not None:
                if next_airport not in allowed_airports:
                    continue

            next_visit_count = sum(1 for ff in path
                                    if ff["destination"] == next_airport)
            if next_visit_count >= max_revisits:
                continue

            path.append(f)
            dfs(next_airport, arr_min)
            path.pop()

    dfs(start_airport, time_start_min)

    if cheap:
        chains.sort(key=lambda c: (_cost(c) / max(len(c), 1), -len(c)))
    else:
        chains.sort(key=lambda c: (-len(c), -sum(f["miles"] for f in c)))
    return chains[:top_n]


# =====================================================================
# 패턴별 검색
# =====================================================================

def search_day_chains(bases: list[str], flight_date: date,
                      fare_class: str = "Saver",
                      min_segments: int = 2, max_segments: int = 8,
                      top_n: int = 30,
                      time_start_min: int = 6 * 60,
                      time_end_min: int = 22 * 60,
                      time_budget_sec: float = 4.0,
                      allowed_airports: Optional[set[str]] = None,
                      final_dests: Optional[list[str]] = None,
                      ) -> list[Route]:
    """당일치기 체인 검색.

    bases: 출발 공항 (또는 ③ 지정 시 출발 풀)
    final_dests: 종료 공항. None이면 base로 귀환 (왕복).
                 빈 리스트나 None이 아니면 그 중 하나에서 종료.
    allowed_airports: None이면 모든 공항 허용. 지정 시 이 풀 안에서만 비행.
    """
    flights = _flights_by_origin_cache(flight_date)
    all_chains = []

    effective_allowed = None
    if allowed_airports is not None:
        effective_allowed = set(allowed_airports)

    for base in bases:
        valid_first_dests = []
        seen_dest = set()
        for f in flights.get(base, []):
            dep_min = _to_min(f["dep_time"])
            if dep_min < time_start_min:
                continue
            arr_min = _to_min(f["arr_time"])
            if arr_min > time_end_min:
                continue
            if effective_allowed is not None and f["destination"] not in effective_allowed:
                continue
            if f["destination"] not in seen_dest:
                seen_dest.add(f["destination"])
                valid_first_dests.append(f["destination"])

        if not valid_first_dests:
            continue

        per_dest_budget = max(time_budget_sec / max(len(bases), 1)
                               / max(len(valid_first_dests), 1), 0.3)
        per_dest_top = max(top_n // max(len(valid_first_dests), 1), 3)

        # 종료점 결정
        if final_dests:
            # 사용자 지정 종료점들 — 각 종료점별로 검색
            end_targets = list(final_dests)
        else:
            # 기본: base로 귀환 (왕복)
            end_targets = [base]

        for first_dest in valid_first_dests:
            for end_target in end_targets:
                chains = _generate_chains(
                    base, end_target, flight_date, flights,
                    min_segments=min_segments, max_segments=max_segments,
                    time_start_min=time_start_min, time_end_min=time_end_min,
                    top_n=per_dest_top, time_budget_sec=per_dest_budget,
                    force_first_dest=first_dest,
                    allowed_airports=effective_allowed,
                )
                all_chains.extend(chains)

    routes = []
    for chain in all_chains:
        segs = [_flight_to_segment(f, flight_date) for f in chain]
        r = score_route(segs, fare_class)
        r.pattern = "day"
        routes.append(r)

    routes.sort(key=lambda r: -r.score)
    return routes[:top_n * 3]


def search_overnight_chains(bases: list[str], start_date: date, nights: int,
                            fare_class: str = "Saver",
                            min_segments: int = 3, max_segments: int = 12,
                            top_n: int = 30,
                            time_budget_sec: float = 8.0,
                            allowed_airports: Optional[set[str]] = None,
                            final_dests: Optional[list[str]] = None,
                            ) -> list[Route]:
    """1박2일 / 2박3일 체인 검색.

    1박2일: D1 base→Y, D2 Y→end (end=base 또는 final_dests)
    2박3일: D1 base→Y, D2 Y→Z, D3 Z→end
    """
    days = [start_date + timedelta(days=i) for i in range(nights + 1)]
    flight_caches = {d: _flights_by_origin_cache(d) for d in days}

    per_day_max = min(max_segments - 1, 8) if nights >= 1 else max_segments
    per_day_max = max(per_day_max, 2)
    per_search_budget = max(time_budget_sec / 8, 0.3)

    routes = []
    seen = set()
    overall_start = _time.time()

    effective_allowed = None
    if allowed_airports is not None:
        effective_allowed = set(allowed_airports)

    for base in bases:
        if _time.time() - overall_start > time_budget_sec:
            break

        # 종료 후보 결정
        if final_dests:
            end_targets = list(final_dests)
        else:
            end_targets = [base]

        # D1: 첫 목적지별로 분산 탐색
        valid_d1_first_dests = []
        seen_dest = set()
        for f in flight_caches[days[0]].get(base, []):
            if (_to_min(f["dep_time"]) >= 6 * 60
                    and _to_min(f["arr_time"]) <= 22 * 60):
                if effective_allowed is not None and f["destination"] not in effective_allowed:
                    continue
                if f["destination"] not in seen_dest and f["destination"] != base:
                    seen_dest.add(f["destination"])
                    valid_d1_first_dests.append(f["destination"])

        d1_chains = []
        for first_dest in valid_d1_first_dests:
            sub_chains = _generate_chains(
                base, None, days[0], flight_caches[days[0]],
                min_segments=1, max_segments=per_day_max,
                top_n=5, time_budget_sec=per_search_budget,
                force_first_dest=first_dest,
                allowed_airports=effective_allowed,
            )
            d1_chains.extend(sub_chains)

        for d1 in d1_chains:
            if _time.time() - overall_start > time_budget_sec:
                break
            if not d1:
                continue
            y = d1[-1]["destination"]
            # 외박지가 종료 후보면 외박 의미 없음 (당일치기로 분류돼야 하나, 패턴 다르므로 OK)

            if nights == 1:
                # D2: y → end_target (각 종료 후보별)
                for end_target in end_targets:
                    last_chains = _generate_chains(
                        y, end_target, days[1], flight_caches[days[1]],
                        min_segments=1, max_segments=per_day_max,
                        top_n=10, time_budget_sec=per_search_budget,
                        allowed_airports=effective_allowed,
                    )
                    for dl in last_chains:
                        if not dl:
                            continue
                        full = d1 + dl
                        sig = tuple([full[0]["origin"]] +
                                    [f["destination"] for f in full])
                        if sig in seen:
                            continue
                        seen.add(sig)
                        segs = ([_flight_to_segment(f, days[0]) for f in d1] +
                                [_flight_to_segment(f, days[1]) for f in dl])
                        r = score_route(segs, fare_class, overnight_cities=[y])
                        r.pattern = "1n2d"
                        routes.append(r)

            elif nights == 2:
                d2_chains = _generate_chains(
                    y, None, days[1], flight_caches[days[1]],
                    min_segments=0, max_segments=per_day_max,
                    top_n=8, time_budget_sec=per_search_budget,
                    allowed_airports=effective_allowed,
                )
                for d2 in d2_chains:
                    if _time.time() - overall_start > time_budget_sec:
                        break
                    z = d2[-1]["destination"] if d2 else y
                    for end_target in end_targets:
                        last_chains = _generate_chains(
                            z, end_target, days[2], flight_caches[days[2]],
                            min_segments=1, max_segments=per_day_max,
                            top_n=8, time_budget_sec=per_search_budget,
                            allowed_airports=effective_allowed,
                        )
                        for dl in last_chains:
                            if not dl:
                                continue
                            full = d1 + d2 + dl
                            sig = tuple([full[0]["origin"]] +
                                        [f["destination"] for f in full])
                            if sig in seen:
                                continue
                            seen.add(sig)
                            segs = (
                                [_flight_to_segment(f, days[0]) for f in d1] +
                                [_flight_to_segment(f, days[1]) for f in d2] +
                                [_flight_to_segment(f, days[2]) for f in dl]
                            )
                            cities = [y, z if z != y else y]
                            r = score_route(segs, fare_class,
                                            overnight_cities=cities)
                            r.pattern = "2n3d"
                            routes.append(r)

    routes = [r for r in routes if r.num_segments >= min_segments]
    routes.sort(key=lambda r: -r.score)
    return routes[:top_n]


def _diversify_routes(routes: list[Route], max_per_first_dest: int = 2
                      ) -> list[Route]:
    """첫 번째 방문 도시별로 다양성 보장.

    같은 (첫 도시, 종료 도시) 조합인 결과가 max_per_first_dest개를 넘으면
    뒤로 밀어내고, 다른 조합 결과를 우선 보여줌.
    """
    by_combo: dict = {}
    primary = []
    overflow = []
    for r in routes:
        if not r.segments:
            continue
        first_dest = r.segments[0].destination
        last_dest = r.segments[-1].destination
        key = (first_dest, last_dest)
        if by_combo.get(key, 0) < max_per_first_dest:
            primary.append(r)
            by_combo[key] = by_combo.get(key, 0) + 1
        else:
            overflow.append(r)
    return primary + overflow


def search_routes(bases: list[str], start_date: date, end_date: date,
                  pattern: str, fare_class: str = "Saver",
                  min_segments: int = 2,
                  max_segments: int = 8,
                  top_n: int = 30,
                  time_budget_sec: float = 6.0,
                  diversify: bool = True,
                  max_per_first_dest: int = 2,
                  final_dests: Optional[list[str]] = None,
                  allowed_airports: Optional[list[str]] = None,
                  cabin: str = "Y",
                  objective: str = "lsp",
                  overlay: Optional[dict] = None,
                  ) -> list[Route]:
    """기간 내 모든 출발일 검색.

    bases: ① 출발 공항 (복수)
    final_dests: ② 최종 도착 공항. None/빈 리스트면 임의 도착 허용 (편도 OK).
                 단, ③ allowed_airports가 지정되면 그 안에서 종료.
    allowed_airports: ③ 조합 공항. 지정 시 이 안에서만 비행.
                     이 경우 bases와 final_dests를 자동으로 ③ 안의 모든 공항으로 확장.

    동작 정리:
    - 케이스 1 (① only):     HND 출발, 임의 도착 (편도 OK)
    - 케이스 2 (①+②):       HND 출발, OKA 도착 (편도)
    - 케이스 3 (①=②):       왕복 (HND→...→HND)
    - 케이스 4 (③ 지정):     ③ 안의 모든 공항이 출발/도착 후보 (①② 무시)
    """
    clear_fare_cache()
    SEARCH_CFG["cabin"] = cabin
    SEARCH_CFG["objective"] = objective
    SEARCH_CFG["overlay"] = overlay
    SEARCH_CFG["ovcache"] = {}

    allowed_set: Optional[set[str]] = None
    effective_bases: list[str] = list(bases)
    effective_finals: Optional[list[str]] = list(final_dests) if final_dests else None

    if allowed_airports:
        # 케이스 4: ③ 우선, ①② 무시 (또는 ③ 안에서 자유롭게)
        allowed_set = set(allowed_airports)
        # 출발 후보 = ③ 안의 공항 (① 무시)
        effective_bases = list(allowed_set)
        # 도착 후보 = ③ 안의 공항 (편도 자유)
        effective_finals = list(allowed_set)

    all_routes = []
    cur = start_date
    while cur <= end_date:
        if pattern == "day":
            all_routes.extend(search_day_chains(
                effective_bases, cur, fare_class,
                min_segments=min_segments, max_segments=max_segments,
                top_n=top_n * 3,
                time_budget_sec=min(time_budget_sec, 4.0),
                allowed_airports=allowed_set,
                final_dests=effective_finals,
            ))
        elif pattern == "1n2d":
            if cur + timedelta(days=1) <= end_date:
                all_routes.extend(search_overnight_chains(
                    effective_bases, cur, 1, fare_class,
                    min_segments=min_segments, max_segments=max_segments,
                    top_n=top_n * 3,
                    time_budget_sec=min(time_budget_sec, 6.0),
                    allowed_airports=allowed_set,
                    final_dests=effective_finals,
                ))
        elif pattern == "2n3d":
            if cur + timedelta(days=2) <= end_date:
                all_routes.extend(search_overnight_chains(
                    effective_bases, cur, 2, fare_class,
                    min_segments=min_segments, max_segments=max_segments,
                    top_n=top_n * 3,
                    time_budget_sec=min(time_budget_sec, 8.0),
                    allowed_airports=allowed_set,
                    final_dests=effective_finals,
                ))
        cur += timedelta(days=1)

    all_routes.sort(key=lambda r: -r.score)
    if objective == "cheap":
        all_routes = [r for r in all_routes if r.price is not None]
    if diversify:
        all_routes = _diversify_routes(all_routes, max_per_first_dest)
    SEARCH_CFG["overlay"] = None
    SEARCH_CFG["ovcache"] = {}
    return all_routes[:top_n]


def revalidate(r: Route, overlay: dict, fare_class: str, cabin: str, objective: str) -> tuple[Route, bool]:
    """表示前の最終確認: 最新時刻・運賃を重ね直し、乗継時間が足りるか再チェック.

    戻り値 (新しい Route, 乗継OKか)。
    """
    segs = []
    for s in r.segments:
        key = (s.flight_date.isoformat(), s.origin, s.destination)
        if key in overlay:
            f = {"flight_no": s.flight_no, "origin": s.origin, "destination": s.destination,
                 "dep_time": s.tt_dep or s.dep_time, "arr_time": s.tt_arr or s.arr_time,
                 "miles": s.miles, "miles_est": s.miles_est}
            segs.append(_flight_to_segment(apply_overlay(f, overlay[key]), s.flight_date))
        else:
            segs.append(s)
    ok = True
    for a, b in zip(segs, segs[1:]):
        if a.flight_date == b.flight_date and b.dep_min < a.arr_min + safe_mct(a.destination):
            ok = False
            break
    SEARCH_CFG["cabin"], SEARCH_CFG["objective"] = cabin, objective
    nr = score_route(segs, fare_class, overnight_cities=r.overnight_cities)
    nr.pattern = r.pattern
    return nr, ok


def route_to_dict(r: Route) -> dict:
    """결과 표시용 dict 변환."""
    if r.segments:
        path_parts = [r.segments[0].origin]
        for i, s in enumerate(r.segments):
            if i > 0 and s.flight_date != r.segments[i - 1].flight_date:
                path_parts.append("🌙")
            path_parts.append(s.destination)
        route_str = " → ".join(path_parts)
    else:
        route_str = ""

    return {
        "pattern": (PATTERNS[r.pattern]["label"]
                    if r.pattern in PATTERNS else r.pattern),
        "date": (r.segments[0].flight_date.isoformat()
                 if r.segments else ""),
        "segments": r.num_segments,
        "airports": r.num_airports,
        "lsp": r.lsp,
        "fop": r.fop,
        "miles": r.miles,
        "price_jpy": r.price,
        "fare_class": r.fare_class,
        "score": round(r.score, 2),
        "confidence": r.confidence,
        "route": route_str,
        "details": [
            {
                "flight_no": s.flight_no,
                "origin": s.origin,
                "destination": s.destination,
                "dep": f"{s.flight_date.isoformat()} {s.dep_time}",
                "arr": f"{s.flight_date.isoformat()} {s.arr_time}",
                "miles": s.miles,
            } for s in r.segments
        ],
    }
