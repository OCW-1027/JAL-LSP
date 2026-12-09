"""修行ルート検索 for JAL（非公式） — Streamlit

データ: data/flights_by_date.csv (駅探 JAL時刻表を GitHub Actions で週次自動取得)
"""
from datetime import date, timedelta
import importlib
import os
import sys

import pandas as pd
import streamlit as st


def _reload_changed_engine():
    """Streamlit Cloud は git 更新後も engine/*.py の古いモジュールを持ち続けることがあるため、
    ファイルが更新されていたら依存順に読み直す (Reboot しなくても新しいコードが動くように)."""
    reg = getattr(sys, "_jal_engine_mtimes", None)
    order = ["engine.rules", "engine.miles", "engine.data", "engine.fares", "engine.intl",
             "engine.optimizer", "engine.intl_live", "engine.live"]
    mods = [sys.modules[n] for n in order if n in sys.modules and getattr(sys.modules[n], "__file__", None)]
    cur = {m.__name__: os.path.getmtime(m.__file__) for m in mods}
    if reg is not None and all(reg.get(k) == v for k, v in cur.items()):
        return
    if reg is not None or mods:   # 初回 (登録なし) でも読み込み済みなら一度読み直す
        for m in mods:
            try:
                importlib.reload(m)
            except Exception:
                pass
    sys._jal_engine_mtimes = cur


_reload_changed_engine()

from engine.data import (load_meta, available_dates, airports, airport_label, reload)
from engine.optimizer import search_routes, route_to_dict
from engine.rules import (FARE_CLASSES, CABIN_CLASSES, STATUS_THRESHOLDS, LSP_MILESTONES,
                          fop_per_segment, LSP_PER_SEGMENT)
from engine.miles import route_miles
from engine.intl import INTL_AIRPORTS, GATEWAYS, INTL_CLASSES, FOP_RATE, intl_miles, intl_fop
from engine import fares as fares_mod
from engine.live import search_live, live_info, route_schedule
from engine.intl_live import intl_schedule, intl_roundtrip, intl_lsp, intl_pair_has_jal, SEATS as SEATS_INTL
from engine.data import flights_by_origin

APP_NAME = "修行ルート検索"
st.set_page_config(page_title=APP_NAME, page_icon="🛫", layout="wide", initial_sidebar_state="collapsed")

meta = load_meta()
dates = available_dates()
HUBS = ["HND", "ITM", "KIX", "NGO", "CTS", "FUK", "OKA"]
NAMES = meta.get("airport_names", {})
MAX_BUDGET = 15  # 共有サーバー保護のため検索時間上限


def city(code: str) -> str:
    return f"{NAMES.get(code, code)} ({code})"


JAL_DOM_TOP = "https://www.jal.co.jp/jp/ja/dom/"   # JAL 国内線トップ (予約検索フォーム)
JAL_INTL_TOP = "https://www.jal.co.jp/jp/ja/inter/"  # JAL 国際線トップ


def jal_url(o=None, d=None, dt: date | None = None) -> str:
    return JAL_DOM_TOP


def google_url(o, d, dt: date) -> str:
    return f"https://www.google.com/travel/flights?q=Flights%20from%20{o}%20to%20{d}%20on%20{dt.isoformat()}"


@st.cache_data(ttl=1800, max_entries=300, show_spinner=False)
def cached_search(bases, start, end, pattern, fare, seg_min, seg_max, top_n, budget,
                  diversify, max_per, finals, allowed, cabin, objective, use_live, live_ver):
    kw = dict(min_segments=seg_min, max_segments=seg_max, top_n=top_n,
              time_budget_sec=float(budget), diversify=diversify,
              max_per_first_dest=max_per, final_dests=list(finals) or None,
              allowed_airports=list(allowed) or None, cabin=cabin, objective=objective)
    if use_live:
        return search_live(list(bases), start, end, pattern, fare, **kw)
    return search_routes(list(bases), start, end, pattern, fare, **kw), {}


STATUS_JP = {"ok": "✓ 最新", "partner": "✓ 提携便", "notlisted": "⚠️ Google未掲載",
             "unknown": "未確認", "unchecked": "未確認", "": "未確認"}


def _yen_cell(s) -> str:
    return f"¥{s.price:,}" if s.price is not None else "—"


def _time_cell(s) -> str:
    t = f"{s.dep_time}→{s.arr_time}"
    if s.tt_dep or s.tt_arr:
        t += f"（駅探 {s.tt_dep or s.dep_time}→{s.tt_arr or s.arr_time}）"
    return t


WD = "月火水木金土日"


@st.cache_data(ttl=3600, show_spinner=False)
def route_pairs() -> list[tuple[str, str]]:
    """時刻表にある全区間 (出発, 到着)."""
    out = set()
    for d in dates[:: max(len(dates) // 20, 1)] + dates[-3:]:
        for o, fl in flights_by_origin(date.fromisoformat(d)).items():
            out.update((o, f["destination"]) for f in fl)
    return sorted(out)


@st.cache_data(ttl=1800, max_entries=200, show_spinner=False)
def cached_schedule(o, d, start, ndays, live_ver, attempt=0):
    return route_schedule(o, d, start, ndays)


def _has_unknown(sched: dict) -> bool:
    return any(v and all(f.get("price") is None for f in v) for v in sched.values())


@st.cache_data(ttl=1800, max_entries=200, show_spinner=False)
def cached_intl_schedule(o, d, start, ndays, seat):
    return intl_schedule(o, d, start, ndays, seat)


@st.cache_data(ttl=6 * 3600, max_entries=500, show_spinner=False)
def cached_intl_has_jal(o, d, day, seat):
    return intl_pair_has_jal(o, d, day, seat)


@st.cache_data(ttl=1800, max_entries=300, show_spinner=False)
def cached_intl_rt(o, d, out_day, ret_day, seat):
    return intl_roundtrip(o, d, out_day, ret_day, seat)


# 都市コード (複数空港をまとめて検索)。選択肢の値は "@TYO" のように @ を付ける
CITY_DOM = {"TYO": ("東京", ("HND", "NRT")), "OSA": ("大阪", ("ITM", "KIX")),
            "SPK": ("札幌", ("CTS", "OKD")), "NGO": ("名古屋", ("NGO", "NKM"))}
CITY_JP_INTL = {"TYO": ("東京", ("HND", "NRT")), "OSA": ("大阪", ("KIX", "ITM"))}
CITY_INTL = {"SEL": ("ソウル", ("ICN", "GMP")), "TPE": ("台北", ("TPE", "TSA")),
             "SHA": ("上海", ("PVG", "SHA")), "BJS": ("北京", ("PEK", "PKX"))}


def expand(code: str, table: dict) -> tuple:
    return table[code[1:]][1] if code.startswith("@") else (code,)


def code_label(code: str, table: dict, fmt) -> str:
    if code.startswith("@"):
        nm, aps = table[code[1:]]
        return f"🏙 {nm}（全空港: {'・'.join(aps)}）{code[1:]}"
    return fmt(code)


def merge_scheds(parts) -> dict:
    """[(o, d, {日付: 便リスト|None})] → {日付: 便リスト(各便に o,d 付き)|None}."""
    out = {}
    for o, d, sch in parts:
        for k, v in sch.items():
            if v is None:
                out.setdefault(k, None)
                continue
            cur = out.get(k) or []
            out[k] = cur + [{**f, "o": o, "d": d} for f in v]
    for k, v in out.items():
        if v:
            v.sort(key=lambda f: f.get("dep_time") or "")
    return out


def span(vals, fmt="{:,}") -> str:
    lo, hi = min(vals), max(vals)
    return fmt.format(lo) if lo == hi else f"{fmt.format(lo)}〜{fmt.format(hi)}"


def kpi_html(items) -> str:
    """[(ラベル, 値, 補足, 背景, 文字色)] → 横並びの小さなカード (スマホでも1行)."""
    out = ""
    for lab, val, sub, bg, col in items:
        out += (f"<div style='flex:1;min-width:0;background:{bg};color:{col};border-radius:10px;padding:7px 8px'>"
                f"<div style='font-size:.66rem'>{lab}</div>"
                f"<div style='font-size:1.15rem;font-weight:700;line-height:1.15;white-space:nowrap'>{val}</div>"
                + (f"<div style='font-size:.6rem;opacity:.85;white-space:nowrap'>{sub}</div>" if sub else "") + "</div>")
    return f"<div style='display:flex;gap:6px;margin:6px 0 10px 0'>{out}</div>"


def calendar_html(sched: dict, sel: date) -> str:
    """{日付: 便リスト} → 月曜始まりのカレンダー (各日の最安値)."""
    lows = {}
    for k, v in sched.items():
        if v is None:            # 取得失敗
            lows[k] = (None, -1)
            continue
        ps = [f["price"] for f in v if f.get("price")]
        lows[k] = (min(ps) if ps else None, len(v))
    vals = sorted(p for p, _ in lows.values() if p)
    if not vals:
        return "<div style='color:#888'>運賃データがありません</div>"
    cheap_cut = vals[max(len(vals) // 4 - 1, 0)]   # 下位25%を緑
    lo = vals[0]
    days = sorted(lows)
    first = date.fromisoformat(days[0])
    start = first - timedelta(days=first.weekday())
    last = date.fromisoformat(days[-1])
    cells = []
    head = "".join(f"<th style='font-weight:600;font-size:.7rem;color:{'#c0392b' if i == 6 else '#2160a8' if i == 5 else '#666'};padding:2px'>{w}</th>"
                   for i, w in enumerate(WD))
    x = start
    rows_html = ""
    while x <= last:
        tds = ""
        for _ in range(7):
            k = x.isoformat()
            if k not in lows:
                tds += "<td style='background:#fafafa;border-radius:6px'></td>"
            else:
                p, n = lows[k]
                if p is None:
                    txt, bg, col = ("運休" if n == 0 else "—"), "#f3f3f3", "#999"
                else:
                    txt = f"¥{p / 1000:.1f}k" if p < 100000 else f"¥{p // 1000}k"
                    bg, col = ("#d9f2e3", "#0b6b3a") if p <= cheap_cut else ("#fff", "#333")
                    if p == lo:
                        bg, col = "#0f6e78", "#fff"
                border = "2px solid #e67e22" if x == sel else "1px solid #e5e5e5"
                dcol = "#c0392b" if x.weekday() == 6 else "#2160a8" if x.weekday() == 5 else "#666"
                if x.month != (x - timedelta(days=1)).month or k == days[0]:
                    dlab = f"{x.month}/{x.day}"
                else:
                    dlab = str(x.day)
                tds += (f"<td data-date='{k}' style='cursor:pointer;background:{bg};border:{border};border-radius:6px;padding:3px 2px;text-align:center;vertical-align:top'>"
                        f"<div style='font-size:.62rem;color:{dcol if bg != '#0f6e78' else '#fff'}'>{dlab}</div>"
                        f"<div style='font-size:.74rem;font-weight:700;color:{col};white-space:nowrap'>{txt}</div></td>")
            x += timedelta(days=1)
        rows_html += f"<tr>{tds}</tr>"
    legend = ("<div style='font-size:.68rem;color:#666;margin-top:4px'>"
              "<span style='background:#0f6e78;color:#fff;padding:0 6px;border-radius:4px'>最安</span> "
              "<span style='background:#d9f2e3;color:#0b6b3a;padding:0 6px;border-radius:4px'>安い日（下位25%）</span> "
              "<span style='border:2px solid #e67e22;padding:0 6px;border-radius:4px'>選択日</span> ・ k=千円</div>")
    return (f"<table style='width:100%;table-layout:fixed;border-collapse:separate;border-spacing:3px'>"
            f"<tr>{head}</tr>{rows_html}</table>{legend}")


CAL_JS = """
export default function(component) {
  const { data, setTriggerValue, parentElement } = component;
  let box = parentElement.querySelector('.fare-cal');
  if (!box) { box = document.createElement('div'); box.className = 'fare-cal'; parentElement.appendChild(box); }
  box.innerHTML = data;
  box.querySelectorAll('td[data-date]').forEach((td) => {
    td.onclick = () => setTriggerValue('picked', td.getAttribute('data-date'));
  });
}
"""
CAL_CSS = """
.fare-cal { font-family: inherit; }
.fare-cal td[data-date]:hover { filter: brightness(.94); }
"""
try:
    _fare_calendar = st.components.v2.component("fare_calendar", js=CAL_JS, css=CAL_CSS)
except Exception:  # 古い Streamlit では静的表示
    _fare_calendar = None


def _on_pick(i: int, prefix: str = "cal", selkey: str = "r_sel"):
    v = st.session_state.get(f"{prefix}_{i}")
    picked = getattr(v, "picked", None)
    if picked is None and isinstance(v, dict):
        picked = v.get("picked")
    if picked:
        st.session_state.setdefault(selkey, {})[i] = picked


def fare_calendar(sched: dict, sel: date, i: int, prefix: str = "cal", selkey: str = "r_sel"):
    html = calendar_html(sched, sel)
    if _fare_calendar is None:
        st.markdown(html, unsafe_allow_html=True)
        return
    _fare_calendar(data=html, key=f"{prefix}_{i}", on_picked_change=lambda: _on_pick(i, prefix, selkey))


def choice(label, options, fmt, key, default=None, help=None):
    """segmented_control があれば使い、無ければ radio."""
    try:
        kw = {} if key in st.session_state else {"default": default}
        v = st.segmented_control(label, options, format_func=fmt, key=key, help=help, **kw)
        return v if v is not None else default
    except AttributeError:
        idx = options.index(default) if default in options else 0
        return st.radio(label, options, format_func=fmt, key=key, index=idx, horizontal=True, help=help)


# ===== プリセット =====
PRESETS = {
    "沖縄タッチ":   {"desc": "HND-OKA 往復 ×2", "dep": "HND", "finals": ["HND"], "allowed": ["HND", "OKA"], "stay": "day", "obj": "fop", "seg": (4, 6)},
    "離島周遊":     {"desc": "那覇-石垣-宮古", "dep": "OKA", "finals": ["OKA"], "allowed": ["OKA", "ISG", "MMY", "OGN"], "stay": "day", "obj": "lsp", "seg": (4, 10)},
    "九州短距離":   {"desc": "福岡-宮崎-松山", "dep": "FUK", "finals": [], "allowed": ["FUK", "KMI", "MYJ", "KMJ", "KOJ", "OIT", "NGS"], "stay": "day", "obj": "lsp", "seg": (4, 10)},
    "日帰り最大":   {"desc": "8セグ = LSP 40", "dep": "HND", "finals": ["HND"], "allowed": [], "stay": "day", "obj": "lsp", "seg": (6, 10)},
}


def apply_preset(name: str):
    p = PRESETS[name]
    st.session_state.update({"dep": p["dep"], "bases_extra": [], "finals": p["finals"],
                             "allowed": p["allowed"], "stay": p["stay"], "obj": p["obj"], "seg": p["seg"]})


# ===== ヘッダー（モバイル最適化） =====
st.markdown("""<style>
header[data-testid="stHeader"]{display:none;}
[data-testid="stToolbar"],[data-testid="stDecoration"],.stAppDeployButton{display:none;}
#MainMenu{visibility:hidden;} footer{visibility:hidden;}
.block-container{padding-top:1rem;padding-bottom:2rem;max-width:960px;}
.app-title{font-size:1.5rem;font-weight:700;line-height:1.25;margin:0;white-space:nowrap;}
.app-badge{font-size:.68rem;padding:1px 8px;border:1px solid #9a9a9a;border-radius:999px;color:#666;vertical-align:middle;margin-left:6px;font-weight:500;}
.app-sub{color:#555;font-size:.85rem;margin:4px 0 0 0;}
.app-meta{color:#888;font-size:.72rem;margin:2px 0 6px 0;}
.stTabs [data-baseweb="tab-list"]{gap:2px;}
.stTabs [data-baseweb="tab"]{padding-left:8px;padding-right:8px;}
.kpi{display:flex;gap:8px;margin:6px 0 4px 0;}
.kpi div{flex:1;border-radius:10px;padding:8px 10px;}
.kpi .l{font-size:.7rem;} .kpi .v{font-size:1.35rem;font-weight:700;line-height:1.1;}
.kpi .lsp{background:#e6f2f3;color:#0a4f56;} .kpi .fop{background:#fbf1e3;color:#8a4a08;} .kpi .mi{background:#f1f0ec;color:#4b5563;}
.card-top{display:flex;align-items:center;gap:10px;font-size:.8rem;color:#666;}
.reco{background:#0f6e78;color:#fff;padding:2px 10px;border-radius:6px;font-size:.75rem;font-weight:700;}
.rank{font-weight:700;color:#333;}
@media (max-width:640px){
  .app-title{font-size:1.25rem;}
  .stTabs [data-baseweb="tab"]{padding-left:6px;padding-right:6px;font-size:.85rem;}
  .kpi .v{font-size:1.2rem;}
}
</style>""", unsafe_allow_html=True)

LIVE = live_info() if fares_mod.AVAILABLE else {}
meta_line = (f"時刻表 {dates[0]} 〜 {dates[-1]} ・ 更新 {meta.get('fetched_at', '?')} ・ {meta.get('flights', 0):,}便"
             if dates else "時刻表データ未取得")
if LIVE.get("from"):
    meta_line += f" ／ 最新時刻・運賃 {LIVE['from']}〜{LIVE['to']}（毎日更新・最終 {LIVE['fetched_at']}）"
st.markdown(f"""<div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin:0 0 2px 0;">
  <span style="font-size:2.1rem;font-weight:800;line-height:1.15;letter-spacing:-0.01em;">🛫 {APP_NAME}</span>
  <span style="font-size:1rem;font-weight:600;color:#555;">for JAL</span>
  <span style="font-size:.7rem;padding:2px 9px;border:1px solid #9a9a9a;border-radius:999px;color:#666;">非公式</span>
</div>
<div style="color:#555;font-size:.9rem;margin:2px 0 0 0;">日付を入れるだけで、LSP・FOPが貯まる乗継ルートを提案。最新時刻・参考最安運賃は Google Flights で確認（予約はJALで）</div>
<div style="color:#888;font-size:.72rem;margin:2px 0 8px 0;">{meta_line}</div>""", unsafe_allow_html=True)

tab_search, tab_route, tab_plan, tab_table, tab_help = st.tabs(["🔍 修行ルート", "✈️ 区間検索", "📈 プラン", "📋 路線表", "📖 使い方"])

# ===== 検索 =====
with tab_search:
    if not dates:
        st.error("時刻表データがありません。GitHub Actions の update-timetable を実行してください。")
        st.stop()
    dmin, dmax = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
    ap_codes = airports()
    st.session_state.setdefault("dep", "HND" if "HND" in ap_codes else ap_codes[0])
    st.session_state.setdefault("stay", "day")
    st.session_state.setdefault("obj", "lsp")
    st.session_state.setdefault("seg", (4, 10))

    # --- かんたん検索 ---
    with st.container(border=True):
        c1, c2, c3 = st.columns([1.2, 1, 0.8])
        dep = c1.selectbox("出発空港", ap_codes, format_func=city, key="dep")
        default_day = min(max(dmin, date.today() + timedelta(days=1)), dmax)
        day = c2.date_input("日付", value=default_day, min_value=dmin, max_value=dmax, key="day")
        stay = c3.selectbox("滞在", ["day", "1n2d", "2n3d"], key="stay",
                            format_func=lambda k: {"day": "日帰り", "1n2d": "1泊2日", "2n3d": "2泊3日"}[k])
        obj = choice("なにを優先？", ["lsp", "fop", "count", "cheap"],
                     lambda k: {"lsp": "LSP（搭乗回数）", "fop": "FOP（ステイタス）", "count": "短時間で回数",
                                "cheap": "💴 安さ（LSP単価）"}[k],
                     key="obj", default=st.session_state["obj"])
        use_live = st.toggle("最新時刻・参考運賃で検索（Google Flights）", value=fares_mod.AVAILABLE, key="use_live",
                             disabled=not fares_mod.AVAILABLE or obj == "cheap",
                             help="駅探の時刻表に Google Flights の最新時刻と最安運賃を重ねて検索します。"
                                  "時刻が変わった便の乗継も正しく判定されます（JALサイトにはアクセスしません）。")
        if obj == "cheap":
            use_live = True
        go = st.button("🔍 ルートを探す", type="primary", width='stretch')

        with st.expander("詳細設定（到着空港・使う空港・運賃・座席・セグメント数）"):
            a1, a2 = st.columns(2)
            bases_extra = a1.multiselect("出発空港を追加", [c for c in ap_codes if c != dep], format_func=city, key="bases_extra")
            finals = a2.multiselect("最終到着空港（空欄=任意／出発と同じ=往復）", ap_codes, format_func=city, key="finals")
            allowed = st.multiselect("使う空港を限定（指定するとこの空港間のみ。出発・到着の指定は無視）",
                                     ap_codes, format_func=city, key="allowed")
            b1, b2, b3 = st.columns(3)
            end_day = b1.date_input("最後の出発日（複数日を一括検索）", value=day, min_value=dmin, max_value=dmax, key="end_day")
            fare = b2.selectbox("運賃（FOP計算用）", list(FARE_CLASSES), index=2, format_func=lambda k: FARE_CLASSES[k]["label"], key="fare")
            cabin = b3.selectbox("座席（FOP計算用）", list(CABIN_CLASSES), index=0, format_func=lambda k: CABIN_CLASSES[k]["label"], key="cabin")
            seg_min, seg_max = st.slider("セグメント数の範囲", 2, 24, key="seg")
            d1, d2, d3 = st.columns(3)
            top_n = d1.slider("表示件数", 5, 30, 12, key="top_n")
            budget = d2.slider("最大検索時間（秒）", 2, MAX_BUDGET, 6, key="budget")
            max_per = d3.slider("同じ組合せの最大表示数", 1, 5, 2, key="max_per")
            diversify = st.checkbox("結果を多様化する", True, key="diversify")

    st.markdown("**よく使う修行パターン**（タップで条件をセット）")
    pcols = st.columns(4)
    for col, (name, p) in zip(pcols, PRESETS.items()):
        col.button(f"{name}\n\n{p['desc']}", key=f"preset_{name}", on_click=apply_preset, args=(name,), width='stretch')

    # --- 検索実行 ---
    if go:
        bases = [dep] + [b for b in bases_extra if b != dep]
        end_day = max(end_day, day)
        # 終了日 = 最後の「出発日」。泊数ぶん後ろに延ばして検索する
        search_end = end_day + timedelta(days={"day": 0, "1n2d": 1, "2n3d": 2}[stay])
        msg = "検索中…（最新時刻・運賃を Google Flights で確認しています。最大30秒ほど）" if use_live else "検索中…"
        with st.spinner(msg):
            results, live_stat = cached_search(tuple(bases), day, search_end, stay, fare, seg_min, seg_max, top_n, budget,
                                               diversify, max_per, tuple(finals), tuple(allowed), cabin, obj,
                                               use_live, LIVE.get("fetched_at", ""))
        st.session_state["results"] = results
        st.session_state["sort_key"] = "yen_lsp" if obj == "cheap" else {"fop": "fop", "count": "time"}.get(obj, "lsp")
        st.session_state["results_ctx"] = dict(dep=dep, day=day, stay=stay, obj=obj, fare=fare, cabin=cabin,
                                               live=use_live, live_stat=live_stat)

    results = st.session_state.get("results")
    ctx = st.session_state.get("results_ctx", {})
    if results is not None:
        stay_jp = {"day": "日帰り", "1n2d": "1泊2日", "2n3d": "2泊3日"}
        obj_jp = {"lsp": "LSP優先", "fop": "FOP優先", "count": "回数優先", "cheap": "安さ優先"}
        st.markdown("---")
        if not results:
            st.info("条件に合うルートが見つかりませんでした。セグメント数の範囲を広げるか、検索時間を増やしてみてください。")
        else:
            has_fare = bool(ctx.get("live"))
            ls = ctx.get("live_stat") or {}
            if has_fare:
                notes = []
                if ls.get("mode") == "live":
                    notes.append(f"毎日取得の Google Flights データ（{LIVE.get('fetched_at', '')}）で時刻・運賃を確認")
                else:
                    notes.append(f"Google Flights で {ls.get('fetched', 0)}区間をその場で確認")
                if ls.get("dropped"):
                    notes.append(f"最新時刻で乗継が間に合わない {ls['dropped']}件を除外")
                if ls.get("failed"):
                    notes.append(f"{ls['failed']}区間は取得できず（未確認）")
                st.caption("✅ " + "・".join(notes))
            r1, r2 = st.columns([2, 1])
            r1.markdown(f"#### {city(ctx['dep'])}発 ・ {ctx['day']} ・ {stay_jp[ctx['stay']]}　"
                        f"<span style='color:#666;font-size:0.8em'>{obj_jp[ctx['obj']]}・{len(results)}件</span>", unsafe_allow_html=True)
            SORTS = {"lsp": "LSP順", "fop": "FOP順", "time": "短時間順"}
            if has_fare:
                SORTS.update({"price": "安い順", "yen_lsp": "LSP単価が安い順", "yen_fop": "FOP単価が安い順"})
            if st.session_state.get("sort_key") not in SORTS:
                st.session_state["sort_key"] = "lsp"
            sort_key = r2.selectbox("並び替え", list(SORTS), format_func=SORTS.get,
                                    key="sort_key", label_visibility="collapsed")
            view = st.radio("表示", ["カード", "表"], horizontal=True, key="view", label_visibility="collapsed")
            if sort_key == "lsp":
                results = sorted(results, key=lambda r: (-r.lsp, -r.fop))
            elif sort_key == "fop":
                results = sorted(results, key=lambda r: (-r.fop, -r.lsp))
            elif sort_key == "time":
                results = sorted(results, key=lambda r: (r.total_minutes / max(r.num_segments, 1)))
            else:
                INF = float("inf")
                def _yen(r):
                    t = r.price
                    if t is None:
                        return INF
                    return t if sort_key == "price" else t / max(r.lsp if sort_key == "yen_lsp" else r.fop, 1)
                results = sorted(results, key=lambda r: (_yen(r), -r.lsp))

            if view == "表":
                df = pd.DataFrame([route_to_dict(r) for r in results])
                df["fop_seg"] = (df["fop"] / df["segments"]).round(0).astype(int)
                cols = ["date", "route", "segments", "airports", "lsp", "fop", "fop_seg", "miles"]
                names = ["日付", "ルート", "セグ", "空港数", "LSP", "FOP", "FOP/セグ", "マイル"]
                if has_fare:
                    tot = [r.price for r in results]
                    df["yen"] = tot
                    df["yen_lsp"] = [round(t / r.lsp) if t else None for t, r in zip(tot, results)]
                    df["yen_fop"] = [round(t / r.fop, 1) if t else None for t, r in zip(tot, results)]
                    cols += ["yen", "yen_lsp", "yen_fop"]
                    names += ["運賃(円)", "円/LSP", "円/FOP"]
                show = df[cols]
                show.columns = names
                st.dataframe(show, width='stretch', hide_index=True, height=min(500, 50 + len(show) * 35))

            for i, r in enumerate(results):
                first, last = r.segments[0], r.segments[-1]
                names_path = " → ".join([NAMES.get(first.origin, first.origin)] + [NAMES.get(s.destination, s.destination) for s in r.segments])
                with st.container(border=True):
                    tag = ('<span style="background:#0f6e78;color:#fff;padding:2px 10px;border-radius:6px;font-size:.75rem;font-weight:700;">おすすめ</span>'
                           if i == 0 else f'<span style="font-weight:700;color:#333;">#{i+1}</span>')
                    date_note = f" ・ {first.flight_date} 発" if len(set(s.flight_date for s in r.segments)) > 1 or ctx.get('stay') != 'day' else ""
                    box = "flex:1;min-width:0;border-radius:10px;padding:8px 10px;"
                    fo = has_fare
                    yen_box = ""
                    if fo:
                        if r.price is not None:
                            yv, ysub = f"¥{r.price:,}", f"LSP単価 ¥{r.price // max(r.lsp, 1):,}"
                        else:
                            yv, ysub = (f"¥{r.price_partial:,}〜" if r.price_partial else "—"), f"{r.price_missing}区間 運賃不明"
                        yen_box = (f'<div style="{box}background:#eef0fb;color:#2b3a8a;"><div style="font-size:.7rem;">参考運賃</div>'
                                   f'<div style="font-size:1.3rem;font-weight:700;line-height:1.1;">{yv}</div>'
                                   f'<div style="font-size:.65rem;opacity:.8;">{ysub}</div></div>')
                    lab = "font-size:.7rem;"
                    val = "font-size:1.3rem;font-weight:700;line-height:1.1;"
                    st.markdown(f"""<div style="display:flex;align-items:center;gap:10px;font-size:.8rem;color:#666;">{tag}<span>{r.num_segments}セグ ・ {r.num_airports}空港 ・ {first.dep_time}〜{last.arr_time}{date_note}</span></div>
<div style="display:flex;gap:8px;margin:6px 0 4px 0;">
<div style="{box}background:#e6f2f3;color:#0a4f56;"><div style="{lab}">LSP</div><div style="{val}">{r.lsp}</div></div>
<div style="{box}background:#fbf1e3;color:#8a4a08;"><div style="{lab}">FOP</div><div style="{val}">{r.fop:,}</div></div>
<div style="{box}background:#f1f0ec;color:#4b5563;"><div style="{lab}">マイル</div><div style="{val}">{r.miles:,}</div></div>{yen_box}</div>""", unsafe_allow_html=True)
                    st.markdown(f"**{names_path}**")
                    with st.expander("区間の詳細・JALで確認"):
                        rows = [{"便名": s.flight_no, "日付": s.flight_date.isoformat(),
                                 "区間": f"{NAMES.get(s.origin, s.origin)} → {NAMES.get(s.destination, s.destination)}",
                                 "時刻": _time_cell(s), "マイル": s.miles,
                                 "FOP": fop_per_segment(s.miles, ctx["fare"], ctx["cabin"]),
                                 **({"参考運賃": _yen_cell(s), "確認": STATUS_JP.get(s.status, "未確認")} if fo else {}),
                                 "JAL": jal_url(s.origin, s.destination, s.flight_date),
                                 "Google": google_url(s.origin, s.destination, s.flight_date)} for j, s in enumerate(r.segments)]
                        st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True,
                                     column_config={"JAL": st.column_config.LinkColumn("JAL", display_text="JAL予約"),
                                                    "Google": st.column_config.LinkColumn("Google", display_text="Google")})
                        if any(getattr(s, "miles_est", False) for s in r.segments):
                            st.caption("※一部の区間マイルは推定値です")
                        if fo:
                            st.caption("時刻は Google Flights の最新値（駅探と違う便はカッコ内に駅探の時刻）。"
                                       "参考運賃 = 大人1名・片道の最安値（取得時点）。提携便（FDA等）は運航会社の運賃。"
                                       "「Google未掲載」は運休・満席などの可能性があります。運賃種別により FOP は変わります。"
                                       "購入前に JAL で必ず確認してください。")

    st.markdown("---")
    st.caption("時刻表出典: 駅探 JAL国内線時刻表（週1回自動更新）。本サイトは JAL とは無関係の非公式ツールです。"
               "参考運賃は Google Flights の取得時点の最安値で、実際の価格・空席とは異なる場合があります。"
               "予約前に必ず JAL 公式で運航・乗継可否・運賃をご確認ください。"
               "FOP・ステイタス基準は変更されることがあります。")

with tab_route:
    st.markdown("### ✈️ 区間検索")
    r_kind = choice("路線", ["dom", "intl"], lambda k: {"dom": "🗾 国内線", "intl": "🌏 国際線"}[k],
                    key="r_kind", default="dom")
    st.caption("JAL公式サイトのように区間と日付で便を表示。運賃は Google Flights の参考最安値、FOP・LSP・マイル付き。"
               "最安カレンダーで1か月の安い日がひと目で分かり、日付をタップするとその日の便に切り替わります。")
    if r_kind == "dom":
        if not dates:
            st.warning('時刻表データがありません')
        rmin, rmax = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
        ROUTES = route_pairs()
        ROUTESET = set(ROUTES)
        ap_origins = sorted({o for o, _ in ROUTES}, key=lambda c: (c not in HUBS, HUBS.index(c) if c in HUBS else 0, c))
        city_opts = [f"@{c}" for c, (_, aps) in CITY_DOM.items() if sum(a in ap_origins for a in aps) >= 2]
        origins = city_opts + ap_origins
        dlab = lambda c: code_label(c, CITY_DOM, city)
        with st.container(border=True):
            q1, q2 = st.columns(2)
            r_o = q1.selectbox("出発", origins, format_func=dlab, key="r_o",
                               index=origins.index("HND") if "HND" in origins else 0)
            o_aps = expand(r_o, CITY_DOM)
            ap_dests = sorted({d for o, d in ROUTES if o in o_aps and d not in o_aps}, key=lambda c: (c not in HUBS, c))
            dests = [c for c in city_opts if any(a in ap_dests for a in expand(c, CITY_DOM))
                     and not set(expand(c, CITY_DOM)) & set(o_aps)] + ap_dests
            r_d = q2.selectbox("到着", dests, format_func=dlab, key="r_d",
                               index=dests.index("OKA") if "OKA" in dests else 0)
            trip = choice("片道・往復", ["oneway", "round"], lambda k: {"oneway": "片道", "round": "往復"}[k],
                          key="r_trip", default="round")
            w1, w2 = st.columns(2)
            out_day = w1.date_input("往路 日付", value=min(max(rmin, date.today() + timedelta(days=7)), rmax),
                                    min_value=rmin, max_value=rmax, key="r_out")
            ret_day = None
            if trip == "round":
                ret_day = w2.date_input("復路 日付", value=min(out_day + timedelta(days=2), rmax),
                                        min_value=out_day, max_value=rmax, key="r_ret")
            v1, v2, v3 = st.columns(3)
            r_fare = v1.selectbox("運賃（FOP計算用）", list(FARE_CLASSES), index=2,
                                  format_func=lambda k: FARE_CLASSES[k]["label"], key="r_fare")
            r_cabin = v2.selectbox("座席", list(CABIN_CLASSES), index=0,
                                   format_func=lambda k: CABIN_CLASSES[k]["label"], key="r_cabin")
            cal_days = v3.selectbox("カレンダー", [30, 45, 60], format_func=lambda n: f"{n}日分", key="r_cal")
            r_go = st.button("✈️ 便と最安カレンダーを表示", type="primary", width='stretch', key="r_go")

        if r_go:
            legs = [("往路", r_o, r_d, out_day)]
            if trip == "round" and ret_day:
                legs.append(("復路", r_d, r_o, ret_day))
            with st.spinner("最新時刻・運賃を確認中…（初回は10〜30秒ほど）"):
                n_days = lambda day: min(cal_days, (rmax - day).days + 1)
                st.session_state["r_result"] = [
                    (lab, o, d, day, merge_scheds([
                        (a, b, cached_schedule(a, b, day, n_days(day), LIVE.get("fetched_at", ""),
                                               st.session_state.get("r_attempt", 0)))
                        for a in expand(o, CITY_DOM) for b in expand(d, CITY_DOM) if (a, b) in ROUTESET]))
                    for lab, o, d, day in legs]
            st.session_state["r_ctx"] = dict(fare=r_fare, cabin=r_cabin)
            st.session_state["r_sel"] = {}
            # 取得できなかった日があれば、次の検索ではキャッシュを使わず取り直す
            if any(_has_unknown(x[4]) for x in st.session_state["r_result"]):
                st.session_state["r_attempt"] = st.session_state.get("r_attempt", 0) + 1

        res = st.session_state.get("r_result")
        if res:
            rc = st.session_state["r_ctx"]
            sel_map = st.session_state.setdefault("r_sel", {})
            picks = []
            for i, (lab, o, d, day0, sched) in enumerate(res):
                sel_iso = sel_map.get(i, day0.isoformat())
                if sel_iso not in sched:
                    sel_iso = day0.isoformat()
                day = date.fromisoformat(sel_iso)
                pairs = sorted({(f["o"], f["d"]) for v in sched.values() if v for f in v})
                mf = {pr: route_miles(*pr) for pr in pairs}
                ff1 = {pr: fop_per_segment(mf[pr][0], rc["fare"], rc["cabin"]) for pr in pairs}
                multi = len(pairs) > 1
                miles_vals = [mf[pr][0] for pr in pairs] or [0]
                fop_vals = [ff1[pr] for pr in pairs] or [0]
                miles, est = miles_vals[0], any(mf[pr][1] for pr in pairs)
                fop1 = min(fop_vals)
                nm = lambda c: CITY_DOM[c[1:]][0] if c.startswith("@") else NAMES.get(c, c)
                st.markdown(f"<div style='font-size:1.15rem;font-weight:700;margin-top:10px'>{lab}　{nm(o)} → {nm(d)}"
                            + (f"<span style='font-size:.75rem;color:#666;font-weight:500'>　{' / '.join(f'{a}→{b}' for a, b in pairs)}</span>" if multi else "")
                            + "</div>", unsafe_allow_html=True)
                cal_low = [(k, min(p for p in (f.get("price") for f in v) if p)) for k, v in sched.items()
                           if any(f.get("price") for f in v)]
                best = min(cal_low, key=lambda x: x[1]) if cal_low else None
                bsub = ""
                if best:
                    bd = date.fromisoformat(best[0])
                    bf = next(f for f in sched[best[0]] if f.get("price") == best[1])
                    bsub = f"{bd.month}/{bd.day}・FOP単価¥{best[1] / max(ff1[(bf['o'], bf['d'])], 1):.1f}"
                st.markdown(kpi_html([
                    ("区間マイル", span(miles_vals) + ("※" if est else ""), "", "#f1f0ec", "#4b5563"),
                    ("FOP（片道）", span(fop_vals), FARE_CLASSES[rc["fare"]]["label"].split(" ")[0].split("（")[0], "#fbf1e3", "#8a4a08"),
                    ("LSP", f"{LSP_PER_SEGMENT}", "1搭乗", "#e6f2f3", "#0a4f56"),
                    ("期間の最安", f"¥{best[1]:,}" if best else "—", bsub, "#eef0fb", "#2b3a8a"),
                ]), unsafe_allow_html=True)
                # --- 最安カレンダー (日付をタップ → 下の便一覧がその日に切り替わる) ---
                st.markdown(f"**{lab}の最安カレンダー**　<span style='color:#666;font-size:.8rem'>{day0.month}/{day0.day}から{len(sched)}日 ・ "
                            f"<b>日付をタップするとその日の便を表示</b></span>", unsafe_allow_html=True)
                fare_calendar(sched, day, i)
                n_unk = sum(1 for v in sched.values() if v and all(f.get("price") is None for f in v))
                if n_unk:
                    st.caption(f"⚠️ {n_unk}日分は Google から運賃を取得できませんでした（混雑のため）。時刻表のみ表示しています。"
                               "少し時間をおいて再検索すると取れることがあります。")
                dfetch = LIVE.get("day_fetched", {}).get(day.isoformat())
                # --- 選択日の便 ---
                fl = sched.get(day.isoformat(), [])
                st.markdown(f"<div style='font-weight:700;margin:6px 0 2px 0'>📅 {day.month}月{day.day}日（{WD[day.weekday()]}）の便"
                            + (f"<span style='font-weight:400;font-size:.72rem;color:#888'>　運賃 {dfetch} 取得</span>" if dfetch else "")
                            + "</div>", unsafe_allow_html=True)
                if not fl:
                    st.info("この日は運航便がありません。")
                    continue
                prices = [f["price"] for f in fl if f.get("price")]
                day_low = min(prices) if prices else None
                star = day_low if prices and min(prices) != max(prices) else None  # 全便同額なら★なし
                rows = [{"便名": ("★" if star and f.get("price") == star else "") + f["flight_no"],
                         **({"区間": f"{f['o']}→{f['d']}"} if multi else {}),
                         "時刻": f"{f['dep_time']}→{f['arr_time']}" + ("*" if f.get("tt_dep") or f.get("tt_arr") else ""),
                         "参考運賃": f"¥{f['price']:,}" if f.get("price") else "—",
                         **({"マイル": mf[(f['o'], f['d'])][0], "FOP": ff1[(f['o'], f['d'])]}
                            if len(set(fop_vals)) > 1 else {}),
                         "JAL": JAL_DOM_TOP,
                         "確認": STATUS_JP.get(f.get("status", ""), "未確認"),
                         "駅探の時刻": (f"{f['tt_dep'] or f['dep_time']}→{f['tt_arr'] or f['arr_time']}"
                                     if f.get("tt_dep") or f.get("tt_arr") else "")} for f in fl]
                st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True,
                             height=min(420, 40 + 35 * len(rows)),
                             column_config={"JAL": st.column_config.LinkColumn("JAL", display_text="JAL予約")})
                cf = next((f for f in fl if day_low and f.get("price") == day_low), fl[0])
                picks.append((lab, day_low, mf[(cf["o"], cf["d"])][0], ff1[(cf["o"], cf["d"])], day))

            if len(picks) == 2 and picks[1][4] < picks[0][4]:
                st.warning("復路の日付が往路より前になっています。カレンダーで日付を選び直してください。")
            elif len(picks) == 2:
                tot_mi = sum(p[2] for p in picks)
                tot_fop = sum(p[3] for p in picks)
                low_sum = (picks[0][1] + picks[1][1]) if picks[0][1] and picks[1][1] else None
                with st.container(border=True):
                    st.markdown(f"**往復合計**（{picks[0][4].month}/{picks[0][4].day} 往路 + {picks[1][4].month}/{picks[1][4].day} 復路 の最安便）")
                    st.markdown(kpi_html([
                        ("参考運賃", f"¥{low_sum:,}" if low_sum else "—",
                         f"FOP単価¥{low_sum / max(tot_fop, 1):.1f}" if low_sum else "", "#eef0fb", "#2b3a8a"),
                        ("FOP", f"{tot_fop:,}", "", "#fbf1e3", "#8a4a08"),
                        ("LSP", f"{LSP_PER_SEGMENT * 2}", f"LSP単価¥{low_sum // 10:,}" if low_sum else "", "#e6f2f3", "#0a4f56"),
                        ("マイル", f"{tot_mi:,}", "", "#f1f0ec", "#4b5563"),
                    ]), unsafe_allow_html=True)
            st.caption("★=その日の最安便。時刻の * は駅探と異なる便で、Google Flights の最新時刻を表示（右端に駅探の時刻）。"
                       "参考運賃 = Google Flights の大人1名・片道の最安値（取得時点）。FOP は選んだ運賃・座席で計算した参考値です。"
                       "「—」は運賃が取得できなかった便・日。「JAL予約」は JAL 国内線トップ（予約検索）へ移動します。")

    else:  # ---------------- 国際線 ----------------
        GW_INTL = ["@TYO", "HND", "NRT", "KIX", "NGO"]
        dest_codes = [f"@{c}" for c in CITY_INTL] + sorted(
            INTL_AIRPORTS, key=lambda c: (INTL_AIRPORTS[c][3] != "asia", INTL_AIRPORTS[c][0]))
        ICITY = {**CITY_JP_INTL, **CITY_INTL}
        _iname = lambda c: f"{INTL_AIRPORTS[c][0]} ({c})" if c in INTL_AIRPORTS else city(c)
        iname = lambda c: code_label(c, ICITY, _iname)
        inm = lambda c: ICITY[c[1:]][0] if c.startswith("@") else _iname(c)
        with st.container(border=True):
            q1, q2 = st.columns(2)
            i_o = q1.selectbox("出発（日本）", GW_INTL, format_func=lambda c: code_label(c, CITY_JP_INTL, city), key="i_o",
                               index=1)
            i_d = q2.selectbox("到着（海外）", dest_codes, format_func=iname, key="i_d",
                               index=dest_codes.index("HNL") if "HNL" in dest_codes else 0)
            i_trip = choice("片道・往復", ["oneway", "round"], lambda k: {"oneway": "片道", "round": "往復"}[k],
                            key="i_trip", default="round")
            today = date.today()
            w1, w2 = st.columns(2)
            i_out = w1.date_input("往路 日付", value=today + timedelta(days=14), min_value=today,
                                  max_value=today + timedelta(days=330), key="i_out")
            i_ret = None
            if i_trip == "round":
                i_ret = w2.date_input("復路 日付", value=i_out + timedelta(days=4), min_value=i_out,
                                      max_value=today + timedelta(days=330), key="i_ret")
            v1, v2, v3 = st.columns(3)
            i_seat = v1.selectbox("座席", list(SEATS_INTL), format_func=SEATS_INTL.get, key="i_seat")
            cls_list = list(INTL_CLASSES)
            default_cls = {"economy": "H/K/M (エコノミー割引)", "premium-economy": "W/R/E (プレミアムエコノミー)",
                           "business": "J/C/D/X/I (ビジネス)", "first": "F/A (ファースト)"}[i_seat]
            i_cls = v2.selectbox("予約クラス（FOP計算用）", cls_list, index=cls_list.index(default_cls),
                                 key=f"i_cls_{i_seat}")
            i_cal = v3.selectbox("カレンダー", [30, 45, 60], format_func=lambda n: f"{n}日分", key="i_cal")
            i_go = st.button("✈️ 便と最安カレンダーを表示", type="primary", width='stretch', key="i_go")

        if i_go:
            legs = [("往路", i_o, i_d, i_out)]
            if i_trip == "round" and i_ret:
                legs.append(("復路", i_d, i_o, i_ret))
            with st.spinner("Google Flights で JAL 直行便を確認中…（10〜30秒ほど）"):
                def _pairs(o, d, day):
                    ps = [(a, b) for a in expand(o, ICITY) for b in expand(d, ICITY)]
                    if len(ps) == 1:
                        return ps
                    return [(a, b) for a, b in ps if cached_intl_has_jal(a, b, day, i_seat)] or ps[:1]
                st.session_state["i_result"] = [
                    (lab, o, d, day, merge_scheds([(a, b, cached_intl_schedule(a, b, day, i_cal, i_seat))
                                                   for a, b in _pairs(o, d, day)]))
                    for lab, o, d, day in legs]
            st.session_state["i_ctx"] = dict(seat=i_seat, cls=i_cls)
            st.session_state["i_sel"] = {}

        res = st.session_state.get("i_result")
        if res:
            ic = st.session_state["i_ctx"]
            sel_map = st.session_state.setdefault("i_sel", {})
            def _imeta(a, b):
                gw, ds = (a, b) if b in INTL_AIRPORTS else (b, a)
                mi, es = intl_miles(gw, ds)
                fo = intl_fop(mi, INTL_AIRPORTS[ds][3], ic["cls"])
                return mi, es, fo, intl_lsp(mi)
            picks = []
            for i, (lab, o, d, day0, sched) in enumerate(res):
                sel_iso = sel_map.get(i, day0.isoformat())
                day = date.fromisoformat(sel_iso if sel_iso in sched else day0.isoformat())
                pairs = sorted({(f["o"], f["d"]) for v in sched.values() if v for f in v})
                meta = {pr: _imeta(*pr) for pr in pairs}
                multi = len(pairs) > 1
                mv = [meta[pr][0] for pr in pairs] or [0]
                fv = [meta[pr][2] for pr in pairs] or [0]
                lv = [meta[pr][3] for pr in pairs] or [0]
                est = any(meta[pr][1] for pr in pairs) or not pairs
                fop1 = min(fv)
                st.markdown(f"<div style='font-size:1.15rem;font-weight:700;margin-top:10px'>{lab}　{inm(o)} → {inm(d)}"
                            + (f"<span style='font-size:.75rem;color:#666;font-weight:500'>　{' / '.join(f'{a}→{b}' for a, b in pairs)}</span>" if multi else "")
                            + "</div>", unsafe_allow_html=True)
                cal_low = [(k, min(p for p in (f.get("price") for f in v) if p)) for k, v in sched.items()
                           if v and any(f.get("price") for f in v)]
                best = min(cal_low, key=lambda x: x[1]) if cal_low else None
                bsub = ""
                if best:
                    bd = date.fromisoformat(best[0])
                    bf = next(f for f in sched[best[0]] if f.get("price") == best[1])
                    bsub = f"{bd.month}/{bd.day}・FOP単価¥{best[1] / max(meta[(bf['o'], bf['d'])][2], 1):.1f}"
                st.markdown(kpi_html([
                    ("区間マイル", span(mv) + ("※" if est else ""), "推定" if est else "", "#f1f0ec", "#4b5563"),
                    ("FOP（片道）", span(fv), ic["cls"].split(" ")[0], "#fbf1e3", "#8a4a08"),
                    ("LSP", span(lv), "1,000マイル毎5", "#e6f2f3", "#0a4f56"),
                    ("期間の最安(片道)", f"¥{best[1]:,}" if best else "—", bsub, "#eef0fb", "#2b3a8a"),
                ]), unsafe_allow_html=True)
                st.markdown(f"**{lab}の最安カレンダー（片道）**　<span style='color:#666;font-size:.8rem'>{day0.month}/{day0.day}から{len(sched)}日 ・ "
                            f"<b>日付をタップするとその日の便を表示</b></span>", unsafe_allow_html=True)
                fare_calendar(sched, day, i, prefix="ical", selkey="i_sel")
                fl = sched.get(day.isoformat())
                st.markdown(f"<div style='font-weight:700;margin:6px 0 2px 0'>📅 {day.month}月{day.day}日（{WD[day.weekday()]}）の JAL 直行便</div>",
                            unsafe_allow_html=True)
                if fl is None:
                    st.warning("この日のデータを取得できませんでした。時間をおいて再表示してください。")
                    continue
                if not fl:
                    st.info("この日は JAL の直行便がありません（Google Flights 上）。")
                    continue
                prices = [f["price"] for f in fl if f.get("price")]
                day_low = min(prices) if prices else None
                star = day_low if prices and min(prices) != max(prices) else None
                rows = [{"便名": ("★" if star and f.get("price") == star else "") + f["flight_no"],
                         **({"区間": f"{f['o']}→{f['d']}"} if multi else {}),
                         "時刻": f"{f['dep_time']}→{f['arr_time']}" + (f"（+{f['plus_days']}日）" if f.get("plus_days") else ""),
                         "参考運賃(片道)": f"¥{f['price']:,}" if f.get("price") else "—",
                         **({"FOP": meta[(f['o'], f['d'])][2]} if len(set(fv)) > 1 else {}),
                         "JAL": JAL_INTL_TOP} for f in fl]
                st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True,
                             height=min(420, 40 + 35 * len(rows)),
                             column_config={"JAL": st.column_config.LinkColumn("JAL", display_text="JAL予約")})
                cf = next((f for f in fl if day_low and f.get("price") == day_low), fl[0])
                picks.append((day_low, day, cf["o"], cf["d"]))

            if len(picks) == 2 and picks[1][1] < picks[0][1]:
                st.warning("復路の日付が往路より前になっています。カレンダーで日付を選び直してください。")
            elif len(picks) == 2:
                gw_a, ds_a = picks[0][2], picks[0][3]          # 往路の最安便の空港どうしで往復検索
                rt = cached_intl_rt(gw_a, ds_a, picks[0][1], picks[1][1], ic["seat"])
                m_rt = meta_rt = _imeta(gw_a, ds_a)
                fop1, lsp1, miles = m_rt[2], m_rt[3], m_rt[0]
                ow_sum = (picks[0][0] + picks[1][0]) if picks[0][0] and picks[1][0] else None
                with st.container(border=True):
                    st.markdown(f"**往復合計**（{picks[0][1].month}/{picks[0][1].day} 出発 → {picks[1][1].month}/{picks[1][1].day} 帰国・{gw_a}⇄{ds_a}）")
                    st.markdown(kpi_html([
                        ("往復運賃", f"¥{rt:,}" if rt else "—",
                         (f"片道×2 ¥{ow_sum // 1000:,}k" if ow_sum else ""), "#eef0fb", "#2b3a8a"),
                        ("FOP", f"{fop1 * 2:,}", f"FOP単価¥{rt / max(fop1 * 2, 1):.1f}" if rt else "", "#fbf1e3", "#8a4a08"),
                        ("LSP", f"{lsp1 * 2}", f"LSP単価¥{rt // max(lsp1 * 2, 1):,}" if rt and lsp1 else "", "#e6f2f3", "#0a4f56"),
                        ("マイル", f"{miles * 2:,}", "", "#f1f0ec", "#4b5563"),
                    ]), unsafe_allow_html=True)
                    st.caption("往復運賃 = Google Flights の往復検索での最安（往路は JAL 直行便）。国際線は往復で買う方が片道×2 よりかなり安いことが多いです。")
            st.caption("国際線は駅探の時刻表が無いため、Google Flights に出ている JAL 運航の直行便を表示しています（コードシェア便・乗継便は除外）。"
                       "参考運賃 = 大人1名の最安値（取得時点・税/燃油込みの総額表示）。区間マイルは大圏距離からの推定（※）で、"
                       "FOP は選んだ予約クラスで計算した参考値です。LSP は 1,000区間マイルごとに 5。購入前に必ず JAL で確認してください。")


with tab_plan:
    st.markdown("### 📈 年間プラン・シミュレーター")
    st.caption("現在値 + 予定している搭乗パターンから、年末の FOP / 回数 / LSP と到達ステイタスを試算します")
    c1, c2, c3, c4 = st.columns(4)
    cur_fop = c1.number_input("現在の年間FOP", 0, 300000, 0, step=1000)
    cur_cnt = c2.number_input("現在の年間搭乗回数", 0, 400, 0)
    cur_lsp = c3.number_input("現在のLSP", 0, 10000, 488, step=10)
    card_lsp = c4.number_input("カード等で年内に見込むLSP", 0, 1000, 100, step=10)

    pf, pc = st.columns(2)
    plan_fare = pf.selectbox("既定の運賃", list(FARE_CLASSES), index=2, format_func=lambda k: FARE_CLASSES[k]["label"], key="pf")
    plan_cabin = pc.selectbox("既定の座席", list(CABIN_CLASSES), index=0, format_func=lambda k: CABIN_CLASSES[k]["label"], key="pc")

    def _fop(route: str, fare_k: str, cabin_k: str) -> int:
        codes = [c.strip().upper() for c in route.replace("→", "-").split("-") if c.strip()]
        return sum(fop_per_segment(route_miles(a, b)[0], fare_k, cabin_k) for a, b in zip(codes, codes[1:]))

    default_rows = pd.DataFrame([
        {"名称": "長崎 Jクラス 往復", "ルート": "HND-NGS-HND", "座席": "J", "年間回数": 12},
        {"名称": "沖縄・石垣 8セグ", "ルート": "HND-OKA-ISG-OKA-HND-OKA-ISG-OKA-HND", "座席": "Y", "年間回数": 6},
        {"名称": "短距離 往復", "ルート": "HND-ITM-HND", "座席": "Y", "年間回数": 4},
    ])
    st.markdown("**搭乗パターン** (ルートは IATA コードをハイフン区切り。行の追加・削除可)")
    rows = st.data_editor(default_rows, num_rows="dynamic", width='stretch',
                          column_config={"座席": st.column_config.SelectboxColumn(options=list(CABIN_CLASSES))})
    calc = []
    for _, r in rows.iterrows():
        if not str(r.get("ルート", "")).strip():
            continue
        segs = str(r["ルート"]).count("-")
        cab = r["座席"] if r["座席"] in CABIN_CLASSES else plan_cabin
        f1 = _fop(str(r["ルート"]), plan_fare, cab)
        n = int(r["年間回数"] or 0)
        calc.append({"名称": r["名称"], "セグ/回": segs, "FOP/回": f1, "年間回数": n,
                     "年間セグ": segs * n, "年間FOP": f1 * n, "年間LSP": segs * n * LSP_PER_SEGMENT})
    if calc:
        cdf = pd.DataFrame(calc)
        st.dataframe(cdf, width='stretch', hide_index=True)
        tot_fop = cur_fop + int(cdf["年間FOP"].sum())
        tot_cnt = cur_cnt + int(cdf["年間セグ"].sum())
        tot_lsp = cur_lsp + int(cdf["年間LSP"].sum()) + card_lsp
        m1, m2, m3 = st.columns(3)
        m1.metric("年末 予想FOP", f"{tot_fop:,}")
        m2.metric("年末 予想搭乗回数", f"{tot_cnt}")
        m3.metric("年末 予想LSP", f"{tot_lsp:,}")

        st.markdown("**FLY ON ステイタス判定 (暦年)**")
        srows = []
        for t in STATUS_THRESHOLDS:
            by_fop = tot_fop >= t["fop"]
            by_cnt = tot_cnt >= t["count"] and tot_fop >= t["count_fop"]
            ok = by_fop or by_cnt
            need = "" if ok else f"FOPあと {t['fop']-tot_fop:,} / 回数あと {max(0, t['count']-tot_cnt)}"
            srows.append({"ステイタス": t["name"], "FOP基準": f"{t['fop']:,}",
                          "回数基準": f"{t['count']}回+{t['count_fop']:,}FOP",
                          "判定": "✅ 達成" if ok else "—", "不足": need})
        st.dataframe(pd.DataFrame(srows), width='stretch', hide_index=True)
        lrows = [{"LSP目標": m["name"], "必要LSP": f"{m['lsp']:,}",
                  "判定": "✅ 達成" if tot_lsp >= m["lsp"] else f"あと {m['lsp']-tot_lsp:,}"} for m in LSP_MILESTONES]
        st.dataframe(pd.DataFrame(lrows), width='stretch', hide_index=True)
        st.caption("※ JGCプレミアは JGC 会員のみ。ダイヤモンドMetal は JALグループ便のみで 150,000 FOP が必要。"
                   "ステイタス基準・FOP計算式は engine/rules.py で調整可。")

    st.markdown("---")
    st.markdown("**路線別 FOP 効率ランキング** (現在データに含まれる路線、選択した運賃・座席で計算)")
    from engine.data import _load_all
    pairs = set()
    for d in _load_all().values():
        for lst in d.values():
            for f in lst:
                pairs.add((f["origin"], f["destination"], f["miles"], f["miles_est"]))
    rk = sorted({(min(a, b), max(a, b), m, e) for a, b, m, e in pairs}, key=lambda x: -x[2])
    rdf = pd.DataFrame([{"路線": f"{a}-{b}", "区間マイル": f"{m}{' ※推定' if e else ''}",
                         "FOP/セグ": fop_per_segment(m, plan_fare, plan_cabin)} for a, b, m, e in rk[:40]])
    st.dataframe(rdf, width='stretch', hide_index=True, height=400)

with tab_table:
    st.markdown("### 📋 路線別 FOP・マイル表")
    st.caption("旅行計画用。国内線は現在データの全路線、国際線は JAL 主要就航地。運賃・座席を変えると FOP が再計算されます")

    # ---------- 国内線 ----------
    st.markdown("#### 🇯🇵 国内線 (全路線)")
    from engine.data import _load_all
    pairs = {}
    for d in _load_all().values():
        for lst in d.values():
            for f in lst:
                a, b = sorted((f["origin"], f["destination"]))
                pairs[(a, b)] = (f["miles"], f["miles_est"])
    t1, t2, t3 = st.columns(3)
    dom_fare = t1.selectbox("運賃", list(FARE_CLASSES), index=2, format_func=lambda k: FARE_CLASSES[k]["label"], key="tf")
    dom_cabin = t2.selectbox("座席", list(CABIN_CLASSES), index=0, format_func=lambda k: CABIN_CLASSES[k]["label"], key="tc")
    dom_ap = t3.selectbox("空港で絞り込み", ["(全て)"] + airports(), format_func=lambda c: c if c == "(全て)" else airport_label(c), key="ta")
    rows = []
    for (a, b), (m, e) in pairs.items():
        if dom_ap != "(全て)" and dom_ap not in (a, b):
            continue
        fop1 = fop_per_segment(m, dom_fare, dom_cabin)
        rows.append({"路線": f"{a} - {b}", "区間": f"{airport_label(a).split(' - ')[1]} - {airport_label(b).split(' - ')[1]}",
                     "区間マイル": m, "推定": "※" if e else "", "LSP/セグ": LSP_PER_SEGMENT,
                     "FOP/セグ": fop1, "往復FOP": fop1 * 2, "往復LSP": LSP_PER_SEGMENT * 2,
                     "フレックス普通席": fop_per_segment(m, "Flex", "Y"), "セイバー普通席": fop_per_segment(m, "Saver", "Y"),
                     "セイバーJ": fop_per_segment(m, "Saver", "J"), "フレックスJ": fop_per_segment(m, "Flex", "J"),
                     "ファースト(Flex)": fop_per_segment(m, "Flex", "F")})
    ddf = pd.DataFrame(rows).sort_values("FOP/セグ", ascending=False)
    st.dataframe(ddf, width='stretch', hide_index=True, height=480)
    st.download_button("国内線 CSV ダウンロード", ddf.to_csv(index=False).encode("utf-8-sig"),
                       "jal_domestic_fop_table.csv", "text/csv")
    st.caption(f"{len(ddf)} 路線。※=区間マイル推定 (FDA/AMX コードシェア等)。FOP = 区間マイル × 積算率 × 2 + 搭乗ボーナス")

    # ---------- 国際線 ----------
    st.markdown("#### 🌏 国際線 (JAL 主要就航地)")
    st.caption("FOP = 区間マイル × 予約クラス積算率 × 換算率 (アジア・オセアニア 1.5 / その他 1.0) + 搭乗ボーナス。"
               "区間マイルは大圏距離からの推定 (±3%程度)。data/intl_routes.csv で公式値に上書き可")
    i1, i2 = st.columns(2)
    gw = i1.selectbox("日本側の空港", list(GATEWAYS), index=0, key="igw")
    icls = i2.selectbox("予約クラス", list(INTL_CLASSES), index=3, key="icls")
    irows = []
    for code, (name, _, _, region) in INTL_AIRPORTS.items():
        m, est = intl_miles(gw, code)
        f1 = intl_fop(m, region, icls)
        irows.append({"路線": f"{gw} - {code}", "都市": name, "地域": "アジア・オセアニア" if region == "asia" else "その他",
                      "換算率": FOP_RATE[region], "区間マイル": m, "推定": "※" if est else "",
                      "FOP/片道": f1, "FOP/往復": f1 * 2, "LSP/往復": 10,
                      "ビジネス(J)往復": intl_fop(m, region, "J/C/D/X/I (ビジネス)") * 2,
                      "PE(R)往復": intl_fop(m, region, "W/R/E (プレミアムエコノミー)") * 2,
                      "Y/B往復": intl_fop(m, region, "Y/B (エコノミー正規)") * 2,
                      "H/K/M往復": intl_fop(m, region, "H/K/M (エコノミー割引)") * 2,
                      "L/V/S往復": intl_fop(m, region, "L/V/S (エコノミー割引)") * 2})
    idf = pd.DataFrame(irows).sort_values("FOP/片道", ascending=False)
    st.dataframe(idf, width='stretch', hide_index=True, height=480)
    st.download_button("国際線 CSV ダウンロード", idf.to_csv(index=False).encode("utf-8-sig"),
                       "jal_intl_fop_table.csv", "text/csv")
    st.info("国際線航空券に含まれる日本国内区間は積算率100%・搭乗ボーナス400 (国内線換算2倍) で計算されるため、"
            "例: OKA→HND→SIN の OKA-HND 区間は国内線より有利になることがあります。")

with tab_help:
    st.markdown("""
## 🎯 このツールの目的
JALのLSP (Life Status Points) を効率よく貯めるための **スケジュール組合せ検索** です。
「この日にどんな乗継ルートが組めるか」を自動で探し、LSPが多い順に表示します。

## ⚠️ 重要な前提
- **最新時刻と参考運賃は Google Flights で確認します。** 「最新時刻・参考運賃で検索」をオンにすると、
  駅探の時刻表に Google Flights の **最新の出発・到着時刻** と **最安運賃** を便名で重ねて検索します。
  駅探の時刻が古い便（冬ダイヤで到着が10分遅い等）も正しい時刻で乗継を判定し、間に合わないルートは除外します。
  今後21日分は毎日自動で全路線を取得済み、それ以降はその場で問い合わせます（JALサイトにはアクセスしません）。
- **「💴 安さ（LSP単価）」** を選ぶと、1 LSP あたりの運賃が安いルートを探します（同じ経路でも安い便の組合せを優先）。
  「安い順」「LSP単価が安い順」「FOP単価が安い順」で並び替えもできます。
- 運賃は **大人1名・片道の最安値（取得時点）** で、残席により刻々と変わります。運賃種別（セイバー等）は分からないため
  FOP は詳細設定の運賃で計算しています。**購入前に各便の JAL リンクで必ず確認**してください。
- 区間の「確認」欄: ✓最新＝便名で一致 ／ ✓提携便＝FDA等のコードシェアを時刻で一致 ／
  ⚠️Google未掲載＝運休・満席などの可能性 ／ 未確認＝Google に情報なし（RAC 便など）
- **データは日付ごとの実運航スケジュール** (駅探のJAL時刻表を週1回自動取得)。
  曜日限定便・運休は自動反映されますが、最終確認は必ず JAL 公式で。
- **LSP は 1搭乗 = 5pt** (距離不問)。短距離・多セグメントが有利です。

## ✈️ 区間検索（JAL公式のような便検索）
- 出発・到着・片道/往復・日付を選ぶと、その日の **全便の時刻と参考最安運賃** を表示（★=その日の最安便）。
- **最安カレンダー**: 往路・復路それぞれ、選んだ日から30〜60日分の「その日いちばん安い運賃」を表示。
  濃い緑=期間の最安、薄い緑=安い日（下位25%）、オレンジ枠=選んだ日。
- 上のカードに **区間マイル・FOP（選んだ運賃・座席で計算）・LSP・期間の最安値と FOP単価**、往復なら合計も表示。
- 「JAL予約」から JAL 国内線トップ（予約検索）へ。カレンダーの日付をタップすると、その日の便に切り替わります。
- **🏙 都市コード**: 出発・到着で「東京（全空港: HND・NRT）TYO」「大阪（ITM・KIX）OSA」「札幌（CTS・OKD）SPK」「名古屋（NGO・NKM）」、
  国際線では「ソウル（ICN・GMP）」「台北（TPE・TSA）」「上海（PVG・SHA）」「北京（PEK・PKX）」を選ぶと、全空港の便をまとめて表示します（表に「区間」列）。
- **🌏 国際線** に切り替えると、日本の空港（羽田・成田・関西・中部）発着の **JAL 運航の直行便** を同じ形で表示します。
  座席（エコノミー〜ファースト）を選ぶとその座席の最安値、予約クラスで FOP を計算。LSP は **1,000区間マイルごとに 5**。
  往復のときは **Google の往復検索の最安値**（片道×2 よりかなり安いことが多い）と FOP・LSP・マイルの合計を表示します。

## 🔍 検索条件
| 項目 | 意味 |
|---|---|
| ① 出発空港 | ルートの出発点 (複数可) |
| ② 最終到着空港 | 空欄=任意 / 出発と同じ=往復 / 違う=片道 |
| ③ 組合せ空港 | 指定した空港間のみで組合せ。①②は無視される |

| ① | ② | ③ | 動作 |
|---|---|---|---|
| HND | 空欄 | 空欄 | HND発、終点任意 |
| HND | OKA | 空欄 | HND→…→OKA 片道 |
| HND | HND | 空欄 | HND 往復 |
| 任意 | 任意 | HND/ITM/OKA | 3空港間で自由に組合せ |

**パターン**: 日帰り(4-8セグ) / 1泊2日(6-14セグ) / 2泊3日(10-22セグ)
**最大検索時間**: 2泊3日+多セグメントは 30秒以上を推奨
**結果の多様化**: 早朝便のある特定都市に結果が偏るのを防ぎます

## 📊 結果の見方
一覧表で概要を確認 → 各ルートを展開 → 便名・時刻・参考運賃・JALリンク。
表示マイルは JAL公式の区間マイル表 (新路線は推定値・注記あり)。FOP は参考値です。

## 🔄 データ更新
時刻表: GitHub Actions が毎週月曜に自動取得。最新時刻・運賃: 毎朝 05:40 に今後21日分・全路線を Google Flights から自動取得。
手動更新: GitHub → Actions → update-timetable → Run workflow。

## 💡 活用例
- **JGC Three Star (1500 LSP)**: 2泊3日 22セグ = 110 LSP × 約10回
- **出張ついで**: ① HND / ② ITM / 1泊2日 → 出張経路に乗継を足す
- **九州内**: ③ FUK, KMI, MYJ, KMJ, KOJ, OIT / 日帰り → 短距離連打
- **離島**: ① OKA / ② OKA / ③ OKA, ISG, MMY → 那覇-石垣-宮古ループ
""")
