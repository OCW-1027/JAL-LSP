"""最新時刻・参考運賃つき検索.

データの優先順位:
  1) 検索時に Kiwi.com へ問い合わせた結果 (engine/fares.py ・3時間キャッシュ)
  2) data/fares_base.json.gz … 2026年12月中旬までに取得した保存値 (区間・日付ごとに取得日つき)
  3) 駅探の時刻表のみ (運賃なし)

取得できなかった・0件だった区間は「運休」とは決めつけず、保存値があれば取得日を添えて表示する。

ルート検索の流れ:
  - 保存値で全体をカバーできる日 → 保存値を重ねて1回で候補を作る
  - それ以外 → 駅探だけで候補を広めに作り、その区間を問い合わせてから本検索
  - 最後に、表示するルートの区間を最新化し、乗継時間と順位を計算し直す
"""
from __future__ import annotations

import gzip
import json
import os
import time
from datetime import date, timedelta
from functools import lru_cache

from . import fares
from .data import flights_by_origin
from .optimizer import search_routes, revalidate, apply_overlay, _MISSING

BASE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fares_base.json.gz")
STAGE_CAP, STAGE_DEADLINE = 60, 25      # 候補づくりのための問い合わせ (区間数, 秒)
FINAL_CAP, FINAL_DEADLINE = 45, 25      # 表示ルートの最新化
SCHEDULE_DEADLINE = 40                  # 区間検索 (カレンダー) 全体

fares_missing = object()


@lru_cache(maxsize=1)
def load_base() -> dict:
    """{日付: {'HND-OKA': [取得日, {'JL901': [dep, arr, price]}]}}"""
    try:
        with gzip.open(BASE_PATH, "rt", encoding="utf-8") as f:
            return json.load(f)["days"]
    except Exception:
        return {}


@lru_cache(maxsize=4096)
def _saved(day_iso: str, route: str):
    """保存値 → overlay 形式。無ければ fares_missing."""
    v = load_base().get(day_iso, {}).get(route)
    if not v or not v[1]:
        return fares_missing
    at = v[0]
    return {k: {"dep": x[0], "arr": x[1], "price": x[2], "carrier": k[:2], "asof": at} for k, x in v[1].items()}


def resolve(key, fresh=fares_missing):
    """1区間1日分の overlay 値を決める: 最新 > 保存値 > (取得失敗 None / 0件 {})."""
    if fresh is fares_missing:
        hit, val = fares.cached(key)
        fresh = val if hit else fares_missing
    if fresh is not fares_missing and fresh:
        return fresh
    sv = _saved(key[0], f"{key[1]}-{key[2]}")
    return sv if sv is not fares_missing else fresh


def _day_keys(d: date) -> list[tuple[str, str, str]]:
    return [(d.isoformat(), o, f["destination"]) for o, fl in flights_by_origin(d).items() for f in fl]


def _base_covers(days: list[date]) -> bool:
    for x in days:
        ks = set(_day_keys(x))
        if not ks:
            continue
        day = load_base().get(x.isoformat(), {})
        if sum(f"{o}-{d}" in day for _, o, d in ks) < len(ks) * 0.85:
            return False
    return True


def _seg_keys(routes) -> list[tuple[str, str, str]]:
    return list(dict.fromkeys((s.flight_date.isoformat(), s.origin, s.destination)
                              for r in routes for s in r.segments))


def _fetch_into(overlay: dict, keys, cap: int, deadline: float, info: dict, full: bool = False):
    """keys (優先順) のうち最新値を持っていないものを cap 件まで取得し、overlay を更新する."""
    keys = list(dict.fromkeys(keys))
    fares.fetch_many([k for k in keys if not fares.cached(k, full)[0]][:cap], deadline=deadline, full=full)
    for k in keys:
        hit, v = fares.cached(k)
        r = resolve(k, v if hit else fares_missing)
        if r is not fares_missing:
            overlay[k] = r
        if hit and v:
            info["fresh"].add(k)


def search_live(bases, start: date, end: date, pattern: str, fare_class: str, *,
                min_segments: int, max_segments: int, top_n: int, time_budget_sec: float,
                diversify: bool, max_per_first_dest: int, final_dests, allowed_airports,
                cabin: str, objective: str) -> tuple[list, dict]:
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]  # end = 旅程の最終日
    kw = dict(min_segments=min_segments, max_segments=max_segments, diversify=diversify,
              max_per_first_dest=max_per_first_dest, final_dests=final_dests,
              allowed_airports=allowed_airports, cabin=cabin)
    info = {"mode": "", "fresh": set(), "dropped": 0}

    overlay: dict = {}
    for x in days:                       # すでに持っている値 (最新キャッシュ・保存値) は無条件に重ねる
        for k in set(_day_keys(x)):
            v = resolve(k)
            if v is not fares_missing and v:
                overlay[k] = v
    if _base_covers(days):
        info["mode"] = "base"
    else:
        # 駅探だけで候補を広めに作り (安さ優先なら LSP 優先で)、使う区間を問い合わせる
        pool = search_routes(list(bases), start, end, pattern, fare_class,
                             top_n=max(top_n * 4, 40), time_budget_sec=max(time_budget_sec * 0.5, 2),
                             objective="lsp" if objective == "cheap" else objective, **kw)
        keys = _seg_keys(pool)
        if allowed_airports:             # 空港を限定しているなら、その間の全区間を優先
            al = set(allowed_airports)
            keys = [k for x in days for k in _day_keys(x) if k[1] in al and k[2] in al] + keys
        _fetch_into(overlay, keys, STAGE_CAP, STAGE_DEADLINE, info)
        info["mode"] = "ondemand"

    # 最新時刻・運賃を重ねて本検索
    routes = search_routes(list(bases), start, end, pattern, fare_class, top_n=top_n * 2,
                           time_budget_sec=time_budget_sec, objective=objective, overlay=overlay, **kw)

    # 表示ルートの区間を最新化 → 乗継時間・運賃を計算し直す
    _fetch_into(overlay, _seg_keys(routes[:top_n]) + _seg_keys(routes), FINAL_CAP, FINAL_DEADLINE, info, full=True)
    out = []
    for r in routes:
        nr, ok = revalidate(r, overlay, fare_class, cabin, objective)
        if ok:
            out.append(nr)
        else:
            info["dropped"] += 1
    if objective == "cheap":
        out = sorted((r for r in out if r.price is not None), key=lambda r: -r.score)
    out = out[:top_n]
    shown = _seg_keys(out)
    info["segments"] = len(shown)
    info["fresh"] = sum(1 for k in shown if k in info["fresh"])
    info["at"] = time.time()
    return out, info


def _rows(o: str, d: str, day: date) -> list[dict]:
    k = (day.isoformat(), o, d)
    v = resolve(k)
    fl = [f for f in flights_by_origin(day).get(o, []) if f["destination"] == d]
    return sorted((apply_overlay(f, _MISSING if v is fares_missing else v) for f in fl), key=lambda f: f["dep_time"])


def schedules(reqs, deadline: float = SCHEDULE_DEADLINE) -> list[dict[str, list[dict]]]:
    """区間検索: reqs = [(出発, 到着, 開始日, 日数), ...] をまとめて取得.

    戻り値は reqs と同じ順の {'2027-01-20': [便, ...]}。便が無い日は空リスト。
    選んだ日に近い順に問い合わせるので、時間切れでも手前の日から埋まる。
    """
    prio = []
    for i, (o, d, start, n) in enumerate(reqs):
        for j in range(n):
            x = start + timedelta(days=j)
            if any(f["destination"] == d for f in flights_by_origin(x).get(o, [])):
                prio.append((j, i, (x.isoformat(), o, d)))
    fares.fetch_many([k for _, _, k in sorted(prio)], deadline=deadline)
    return [{(start + timedelta(days=j)).isoformat(): _rows(o, d, start + timedelta(days=j)) for j in range(n)}
            for o, d, start, n in reqs]


def day_full(o: str, d: str, day: date, deadline: float = 15) -> list[dict]:
    """1日分を全便そろえて返す (15件で打ち切られた日を開いたとき用)."""
    fares.fetch_many([(day.isoformat(), o, d)], deadline=deadline, full=True)
    return _rows(o, d, day)
