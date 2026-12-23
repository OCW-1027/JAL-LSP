"""運賃の取得元が生きているかを毎日少しだけ確認する (GitHub Actions fare-check.yml).

3区間だけ問い合わせ、便や運賃が返らなければ exit 1 → GitHub から失敗通知メールが届く。
"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine import fares, intl_live, live  # noqa: E402

day = date.today() + timedelta(days=35)
bad = []
for o, d in (("HND", "OKA"), ("HND", "NGS")):
    rows = live.day_full(o, d, day, deadline=60)
    ok = sum(f["status"] == "ok" and bool(f["price"]) for f in rows)
    print(f"{day} {o}-{d}: {ok}/{len(rows)} 便で最新運賃を確認")
    if not rows or ok < len(rows) * 0.5:
        bad.append(f"{o}-{d}")
fl = intl_live.intl_schedules([(("HND",), ("GMP",), day, 1)], deadline=90)[0][day.isoformat()]
print(f"{day} HND-GMP: {fl and [(f['flight_no'], f['price']) for f in fl]}")
if not fl or not any(f["price"] for f in fl):
    bad.append("HND-GMP")
if bad:
    print("国内:", fares.KIWI.last_error, "/ 国際:", intl_live.SOURCE.last_error)
    print("::error::運賃を取得できない区間: " + ", ".join(bad))
    sys.exit(1)
