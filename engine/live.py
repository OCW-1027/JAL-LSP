"""最新時刻・参考運賃つき検索.

データの優先順位:
  1) その場で Google Flights に問い合わせた結果 (30分キャッシュ)
  2) 毎日 GitHub Actions が取得した live.json.gz (今後 N 日分・全路線)
  3) 駅探の時刻表のみ (未確認)

検索の流れ:
  - 対象日が live.json に全路線そろっていれば、それを重ねて1回で検索
  - そろっていなければ、まず駅探だけで候補を広めに探し → 候補が使う区間を Google に問い合わせ
    → 最新時刻・運賃を重ねて本検索
  - 最後に、表示するルートの区間を最新化して乗継時間を再チェック (足りないものは除外)
"""
from __future__ import annotations

import gzip
import io
import json
import os
import threading
import time
import urllib.request
from datetime import date, timedelta

from . import fares
from .data import flights_by_origin
from .optimizer import search_routes, revalidate, apply_overlay, _MISSING

LIVE_URL = os.environ.get(
    "JAL_LSP_LIVE_URL",
    "https://raw.githubusercontent.com/OCW-1027/JAL-LSP/live-data/live.json.gz")
LOCAL_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "live.json.gz")
RELOAD_SEC = 60 * 60
MAX_STAGE_FETCH = 100     # 1検索で Google に問い合わせる区間数の上限 (候補用)
MAX_FINAL_FETCH = 40      # 表示ルートの最終確認用

_live = {"t": 0.0, "data": None}
_live_lock = threading.Lock()


def _decode(raw: bytes) -> dict:
    return json.loads(gzip.GzipFile(fileobj=io.BytesIO(raw)).read().decode("utf-8"))


def load_live() -> dict | None:
    """{'fetched_at': ..., 'days': {date: {'HND-OKA': {'JL901': [dep, arr, price]} | None}}}"""
    with _live_lock:
        if _live["data"] is not None and time.time() - _live["t"] < RELOAD_SEC:
            return _live["data"]
        data = None
        try:
            with urllib.request.urlopen(LIVE_URL + f"?t={int(time.time() // RELOAD_SEC)}", timeout=10) as r:
                data = _decode(r.read())
        except Exception:
            if os.path.exists(LOCAL_PATH):
                try:
                    data = _decode(open(LOCAL_PATH, "rb").read())
                except Exception:
                    data = None
        _live.update(t=time.time(), data=data or _live["data"])
        return _live["data"]


def live_info() -> dict:
    d = load_live()
    if not d:
        return {}
    days = sorted(d.get("days", {}))
    return {"fetched_at": d.get("fetched_at"), "from": days[0] if days else None,
            "to": days[-1] if days else None, "n_days": len(days),
            "day_fetched": d.get("day_fetched", {})}


def _from_live(day_iso: str, route: str):
    d = load_live()
    if not d:
        return fares_missing
    day = d.get("days", {}).get(day_iso)
    if day is None or route not in day:
        return fares_missing
    v = day[route]
    if v is None:
        return None
    return {k: {"dep": x[0], "arr": x[1], "price": x[2], "carrier": k[:2]} for k, x in v.items()}


fares_missing = object()


ONDEMAND_DEADLINE = 20   # アプリからのその場の問い合わせは最大20秒で打ち切る


def build_overlay(keys, live_fetch: bool = True, cap: int = MAX_STAGE_FETCH,
                  deadline: float | None = ONDEMAND_DEADLINE) -> tuple[dict, dict]:
    """keys: (day_iso, o, d) → overlay と統計."""
    ov, need = {}, []
    for k in dict.fromkeys(keys):
        v = _from_live(k[0], f"{k[1]}-{k[2]}")
        if v is fares_missing:
            need.append(k)
        else:
            ov[k] = v
    stats = {"from_live": len(ov), "fetched": 0, "failed": 0, "skipped": 0}
    if live_fetch and need:
        got = fares.fetch_many(need[:cap], workers=5, deadline=deadline)
        ov.update(got)
        stats["fetched"] = len(got)
        stats["failed"] = sum(1 for v in got.values() if v is None)
        stats["skipped"] = max(len(need) - cap, 0)
    return ov, stats


def _day_keys(d: date) -> list[tuple[str, str, str]]:
    return [(d.isoformat(), o, f["destination"]) for o, fl in flights_by_origin(d).items() for f in fl]


def _live_covers(days: list[date]) -> bool:
    d = load_live()
    if not d:
        return False
    have = d.get("days", {})
    for x in days:
        day = have.get(x.isoformat())
        if day is None:
            return False
        routes = {f"{o}-{dd}" for _, o, dd in _day_keys(x)}
        if not routes.issubset(day.keys()):
            return False
    return True


def _seg_keys(routes) -> list[tuple[str, str, str]]:
    return list(dict.fromkeys((s.flight_date.isoformat(), s.origin, s.destination)
                              for r in routes for s in r.segments))


def search_live(bases, start: date, end: date, pattern: str, fare_class: str, *,
                min_segments: int, max_segments: int, top_n: int, time_budget_sec: float,
                diversify: bool, max_per_first_dest: int, final_dests, allowed_airports,
                cabin: str, objective: str) -> tuple[list, dict]:
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]  # end = 旅程の最終日
    kw = dict(min_segments=min_segments, max_segments=max_segments, diversify=diversify,
              max_per_first_dest=max_per_first_dest, final_dests=final_dests,
              allowed_airports=allowed_airports, cabin=cabin)
    info = {"mode": "", "from_live": 0, "fetched": 0, "failed": 0, "dropped": 0}

    if _live_covers(days):
        overlay = {}
        for x in days:
            o2, st = build_overlay(_day_keys(x), live_fetch=False)
            overlay.update(o2)
            info["from_live"] += st["from_live"]
        info["mode"] = "live"
    else:
        # 1) 駅探だけで候補を広めに (安さ優先なら LSP 優先で候補を作る)
        pool = search_routes(list(bases), start, end, pattern, fare_class,
                             top_n=max(top_n * 4, 40), time_budget_sec=max(time_budget_sec * 0.5, 2),
                             objective="lsp" if objective == "cheap" else objective, **kw)
        keys = _seg_keys(pool)
        if allowed_airports:  # 空港を限定しているなら、その間の全区間を問い合わせる
            al = set(allowed_airports)
            keys += [k for x in days for k in _day_keys(x) if k[1] in al and k[2] in al]
        overlay, st = build_overlay(keys)
        for k in ("from_live", "fetched", "failed"):
            info[k] += st[k]
        info["mode"] = "ondemand"

    # 2) 最新時刻・運賃を重ねて本検索
    routes = search_routes(list(bases), start, end, pattern, fare_class, top_n=top_n * 2,
                           time_budget_sec=time_budget_sec, objective=objective, overlay=overlay, **kw)

    # 3) 表示ルートの未照会区間を最新化 → 乗継時間を再チェック
    missing = [k for k in _seg_keys(routes) if k not in overlay]
    if missing:
        more, st = build_overlay(missing, cap=MAX_FINAL_FETCH)
        overlay.update(more)
        info["fetched"] += st["fetched"]
        info["failed"] += st["failed"]
    out = []
    for r in routes:
        nr, ok = revalidate(r, overlay, fare_class, cabin, objective)
        if ok:
            out.append(nr)
        else:
            info["dropped"] += 1
    if objective == "cheap":
        out = [r for r in out if r.price is not None]
    return out[:top_n], info


def route_schedule(o: str, d: str, start: date, ndays: int) -> dict[str, list[dict]]:
    """区間 o→d の start から ndays 日分の便一覧 (最新時刻・参考運賃を重ねたもの).

    戻り値: {'2027-01-20': [{flight_no, dep_time, arr_time, miles, price, status, tt_dep, tt_arr, ...}], ...}
    便が無い日は空リスト。
    """
    days = [start + timedelta(days=i) for i in range(ndays)]
    flights = {x: [f for f in flights_by_origin(x).get(o, []) if f["destination"] == d] for x in days}
    keys = [(x.isoformat(), o, d) for x in days if flights[x]]
    ov, _ = build_overlay(keys, cap=ndays)
    out = {}
    for x in days:
        k = (x.isoformat(), o, d)
        rows = [apply_overlay(f, ov.get(k, _MISSING)) for f in flights[x]]
        out[x.isoformat()] = sorted(rows, key=lambda f: f["dep_time"])
    return out
