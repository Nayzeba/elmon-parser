"""Графики из открытого репозитория outage-data-ua (вместо сайта ДТЕК, который не пускает серверы GitHub).

Раз в 5 минут: скачать JSON по Одессе, Киеву и области → тот же формат, что отдавал парсер ДТЕК → на хостинг.
Сводку о состоянии источника шлём в api/mirror_info.php (он сам решает, писать ли админу).
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dtek import normalize

SRC = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/"
API = "https://elmon.arestov.net/api/"
TOKEN = os.environ["TOKEN"]
STALE = 3600   # источник не проверял регионы дольше часа — не выдаём его данные за свежие
REGIONS = {"odesa": "push.php", "kyiv": "region.php?r=kem&kind=schedule", "kyiv-region": "region.php?r=krem&kind=schedule"}


def call(url, data=None):
    headers = {"User-Agent": "Elmon/1.0 (+https://elmon.arestov.net)"}
    if data is not None:
        headers |= {"X-Elmon-Token": TOKEN, "Content-Type": "application/json"}
        data = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=60) as r:
        return json.load(r)


def checked_age():
    """Файлы меняются только вместе с графиком; жив ли источник — видно по времени проверки в STATUS.md."""
    req = urllib.request.Request(SRC.replace("data/", "STATUS.md"), headers={"User-Agent": "Elmon/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        m = re.search(r"(\d\d\.\d\d\.\d{4} \d\d:\d\d:\d\d) за Києвом", r.read().decode())
    t = datetime.strptime(m.group(1), "%d.%m.%Y %H:%M:%S").replace(tzinfo=ZoneInfo("Europe/Kyiv"))
    return time.time() - t.timestamp()


def one(name, target, age):
    j = call(SRC + name + ".json")
    meta, up = j.get("meta") or {}, j.get("lastUpdated") or ""
    # в источнике недельный план пустой: пустые дни убираем, иначе они рисуются как «свет весь день»
    plan = {g: {d: h for d, h in days.items() if h} for g, days in ((j.get("preset") or {}).get("data") or {}).items()}
    data = normalize({"fact": j.get("fact"), "preset": {"data": {g: d for g, d in plan.items() if d}}})
    if not data["groups"]:
        raise ValueError("пустой график")
    days = sorted({d for g in data["groups"].values() for d in g})
    info = {"ok": True, "updated": up, "days": days, "groups": len(data["groups"]),
            "fallback": bool(meta.get("fallback")), "emergency": bool(meta.get("emergency")),
            "attention": str((j.get("attention") or {}).get("text") or ""),
            "source_ok": bool((j.get("lastUpdateStatus") or {}).get("ok", True)), "stale": age > STALE}
    if not info["stale"]:
        data["source"] = "outage-data-ua"
        res = call(API + target, data)
        info["changes"] = res.get("changes", 0)
        info["hash"] = res.get("hash", "")
    return info


def main():
    if datetime.now(ZoneInfo("Europe/Kyiv")).hour < 7:   # ночью ничего не собираем
        return
    out = {}
    try:
        age = checked_age()
    except Exception as e:
        age = 0   # отчёт поменял формат — данные всё равно берём
        print("STATUS.md:", e, file=sys.stderr, flush=True)
    for name, target in REGIONS.items():
        try:
            out[name] = one(name, target, age)
        except Exception as e:
            out[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
        print(datetime.now(timezone.utc).strftime("%H:%M"), name, out[name], flush=True)
    try:
        print(call(API + "mirror_info.php", {"regions": out}), flush=True)
    except Exception as e:
        print("mirror_info:", e, file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
