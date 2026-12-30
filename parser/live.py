"""Реальное состояние света по данным ДТЕК (раз в 5 минут, после графика).

Для каждой улицы делает тот же запрос, что форма на сайте (method=getHomeNum). ДТЕК отдаёт по каждому дому
то же, что жёлтый блок «За вашою адресою в даний момент відсутня електроенергія»:
  sub_type   — причина: «Аварійні ремонтні роботи», «Екстренні відключення…», «Стабілізаційне відключення…»
  start_date — «04:02 22.11.2026», end_date — «11:03 22.11.2026» (орієнтовний час відновлення)
  sub_type_reason — ["GPV1.1"]
Пустой sub_type/start_date — свет по адресу есть.

Улицы:
  1) watch.json — улицы из адресов подписчиков Telegram-бота (только «город|улица», без домов и без людей);
  2) выборка — по 3 улицы Одессы на каждую группу из ночного addresses.json, чтобы понять, массовое ли отключение.

Выход (stdout): {"at", "update", "checked": ["город|улица", …],
                  "addr":   {"город|улица": {"дом": ["причина", "начало", "конец"]}}   — только дома без света,
                  "groups": {"3.1": {"checked": 14, "off": 9, "reason": "…", "start": "…", "end": "…"}}}
"""
import argparse
import os
import random
import asyncio
import gzip
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

from playwright.async_api import async_playwright

from dtek import URL, PROFILE, norm_group, normalize
from addresses import JS_META, JS_HOUSES

ODESA = "м. Одеса"
# MAIN_CITY: город, по которому считаем статистику групп. Пусто — весь регион (Киев: улицы без города, Киевская обл.: все сёла)
MAIN = os.environ.get("MAIN_CITY", ODESA)
PER_GROUP = 3
CONCURRENCY = 2          # мягче к сайту ДТЕК: 2 запроса параллельно и случайная пауза между ними
PAUSE = (0.4, 1.2)
ATTEMPTS = int(os.environ.get("ATTEMPTS") or 3)   # пока ДТЕК не пускает, workflow ставит 1


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def load_json(path):
    if not path:
        return None
    try:
        op = gzip.open if path.endswith(".gz") else open
        with op(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"не прочитал {path}: {e}")
        return None


def sample_streets(addr_db) -> list[str]:
    """По каждой группе — улицы Одессы, где больше всего домов этой группы."""
    if not addr_db:
        return []
    by_group = defaultdict(Counter)
    for key, houses in (addr_db.get("streets") or {}).items():
        city = key.split("|", 1)[0] if "|" in key else (MAIN or None)
        if MAIN and city != MAIN:
            continue
        for gs in houses.values():
            for g in str(gs).split(","):
                if g:
                    by_group[g][key] += 1
    out = []
    for g in sorted(by_group):
        out += [k for k, _ in by_group[g].most_common(PER_GROUP)]
    return out


def parse_live(text):
    """None — ответ не тот; иначе {дом: (причина|"", начало, конец, [группы])}."""
    try:
        j = json.loads(text)
    except ValueError:
        return None
    data = j.get("data") if isinstance(j, dict) else None
    if not isinstance(data, dict):
        return {} if isinstance(j, dict) and "result" in j else None
    out = {}
    for house, info in data.items():
        if not isinstance(info, dict):
            continue
        reasons = info.get("sub_type_reason") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        gs = sorted({norm_group(str(r)) for r in reasons if str(r).startswith("GPV")})
        out[str(house).strip()] = (
            str(info.get("sub_type") or "").strip(),
            str(info.get("start_date") or "").strip(),
            str(info.get("end_date") or "").strip(),
            gs,
        )
    return out


def ts(s):
    """«11:03 22.11.2026» → сортируемый ключ."""
    try:
        return datetime.strptime(s, "%H:%M %d.%m.%Y")
    except ValueError:
        return None


async def run(headless, streets):
    async with async_playwright() as p:
        # тот же профиль, что у dtek.py (график берётся прямо перед нами) — куки WAF уже есть
        ctx = await p.chromium.launch_persistent_context(
            PROFILE, headless=headless, args=["--disable-blink-features=AutomationControlled"],
            locale="uk-UA", timezone_id="Europe/Kyiv",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        # картинки, шрифты и видео не нужны — меньше запросов к ДТЕК (скрипты оставляем: на них проверка Incapsula)
        await page.route("**/*", lambda r: r.abort() if r.request.resource_type in ("image", "font", "media") else r.continue_())
        seen = {}                                     # что сайт отдал на саму страницу — для диагностики
        page.on("response", lambda r: seen.update(status=r.status) if r.request.resource_type == "document" else None)
        for attempt in range(ATTEMPTS):               # защита сайта иногда держит страницу — перезагружаем, а не ждём 90 с
            try:
                await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_function("() => typeof DisconSchedule !== 'undefined' && DisconSchedule.fact", timeout=40000)
                break
            except Exception as e:
                log(f"страница ДТЕК не готова (попытка {attempt + 1}): {str(e)[:120]}")
                try:
                    info = (await page.title(), await page.evaluate("() => document.body ? document.body.innerText : ''"),
                            await page.content())
                    log(f"HTTP {seen.get('status')} title={info[0]!r} text={' '.join(info[1].split())[:300]!r} html={len(info[2])} {info[2][:300]!r}")
                except Exception as e2:
                    log(f"HTTP {seen.get('status')}, страницу не прочитать: {str(e2)[:120]}")
                if attempt == ATTEMPTS - 1:
                    raise
                await asyncio.sleep(5)
        # график — с этой же страницы, отдельный заход fetch.py больше не нужен
        sched = normalize(await page.evaluate(
            "() => JSON.parse(JSON.stringify({preset: DisconSchedule.preset, fact: DisconSchedule.fact}))"))
        meta = await page.evaluate(JS_META)
        sem = asyncio.Semaphore(CONCURRENCY)
        res, first = {}, [True]

        async def one(key):
            city, street = key.split("|", 1) if "|" in key else (MAIN or None, key)
            for attempt in range(2):
                async with sem:
                    try:
                        r = await page.evaluate(JS_HOUSES, {"city": city, "street": street,
                                                            "update": meta["update"], "csrf": meta["csrf"]})
                    except Exception as e:
                        r = {"status": 0, "text": str(e)}
                    await asyncio.sleep(random.uniform(*PAUSE))
                if first[0]:
                    first[0] = False
                    log(f"проба {key!r}: HTTP {r['status']} {r['text'][:700]}")
                h = parse_live(r["text"]) if r["status"] == 200 else None
                if h is not None:
                    res[f"{city}|{street}" if city else street] = h
                    return
                await asyncio.sleep(3)
            log(f"не ответила улица {key!r}")

        await asyncio.gather(*(one(k) for k in streets))
        await ctx.close()
        return meta["update"], res, sched


def build(update, res, watch):
    watch = set(watch)
    addr, groups = {}, defaultdict(lambda: {"checked": 0, "off": 0, "r": Counter(), "s": [], "e": []})
    for key, houses in res.items():
        for house, (reason, start, end, gs) in houses.items():
            off = bool(reason or start)
            if off and key in watch:
                addr.setdefault(key, {})[house] = [reason, start, end]
            if not MAIN or key.startswith(MAIN + "|"):
                for g in gs:
                    G = groups[g]
                    G["checked"] += 1
                    if off:
                        G["off"] += 1
                        G["r"][reason] += 1
                        if ts(start): G["s"].append(start)
                        if ts(end): G["e"].append(end)
    gout = {}
    for g, G in sorted(groups.items()):
        o = {"checked": G["checked"], "off": G["off"]}
        if G["off"]:
            o["reason"] = G["r"].most_common(1)[0][0]
            if G["s"]: o["start"] = min(G["s"], key=ts)
            if G["e"]: o["end"] = max(G["e"], key=ts)
        gout[g] = o
    return {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "update": update,
        "checked": sorted(k for k in res if k in watch),
        "addr": addr,
        "groups": gout,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--watch", help="watch.json: [\"город|улица\", …]")
    ap.add_argument("--addresses", help="addresses.json(.gz) для выборки по группам")
    ap.add_argument("--schedule-out", help="куда записать график (формат fetch.py) — берётся с той же страницы")
    ap.add_argument("--source", default="dtek-oem.com.ua")
    ap.add_argument("--no-sample", action="store_true", help="контрольные улицы групп не опрашивать, взять из --sample-cache")
    ap.add_argument("--sample-cache", help="файл с последними ответами по контрольным улицам")
    a = ap.parse_args()
    w = [s for s in (load_json(a.watch) or []) if isinstance(s, str)][:600]
    sample = sample_streets(load_json(a.addresses))
    cache = load_json(a.sample_cache) if a.sample_cache else None
    skip = a.no_sample and cache is not None                  # нет кэша — опрашиваем как обычно
    streets = list(dict.fromkeys(w + ([] if skip else sample)))
    log(f"улиц: подписчики {len(w)}, контрольные {'из кэша' if skip else len(sample)}, всего запросов {len(streets)}")
    update, res, sched = asyncio.run(run(not a.headed, streets))
    if a.schedule_out:
        if sched["groups"]:
            sched["source"] = a.source
            with open(a.schedule_out, "w", encoding="utf-8") as f:
                json.dump(sched, f, ensure_ascii=False, separators=(",", ":"))
        else:
            log("пустой график")
    if a.sample_cache:
        if skip:
            for k, v in cache.items():
                res.setdefault(k, v)
        else:
            sk = {k if "|" in k or not MAIN else f"{MAIN}|{k}" for k in sample}   # ключи как в res (см. one())
            with open(a.sample_cache, "w", encoding="utf-8") as f:
                json.dump({k: v for k, v in res.items() if k in sk}, f, ensure_ascii=False)
    if not res:
        sys.exit("ни одна улица не ответила")
    json.dump(build(update, res, w), sys.stdout, ensure_ascii=False, separators=(",", ":"))
