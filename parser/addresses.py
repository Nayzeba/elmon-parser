"""Ночной обход адресов ДТЕК Одеські електромережі: улица → дом → группа.

Открывает страницу графиков в реальном браузере (проходит Imperva), берёт список улиц
из DisconSchedule.streets и для каждой улицы делает тот же AJAX-запрос, что и форма
на сайте (method=getHomeNum). Запросы идут через fetch() внутри страницы, поэтому
у них есть все куки WAF и CSRF-токен.

Выход (stdout): {"updated", "dtek_update", "city", "format": "city|street", "partial",
                  "streets": {"<нас. пункт>|<улица>": {"<дом>": "3.1" | "3.1,4.2"}}}
Обходятся все населённые пункты зоны ДТЕК Одеські ЕМ, Одесса первой.
Диагностика — в stderr (видно в логе Actions).
"""
import argparse
import os
import asyncio
import json
import sys
import time
from datetime import datetime, timezone

from playwright.async_api import async_playwright

from dtek import URL, norm_group

CITY_HINT = os.environ.get("CITY_HINT", "Одес")   # какой город обходить первым
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
CONCURRENCY = 2       # ДТЕК с декабря режет частые запросы — идём мягче
PAUSE = 0.6          # пауза после каждого запроса, сек
REOPEN_AFTER = 20     # столько ошибок подряд — заново открыть страницу (новые куки WAF)

JS_META = """() => {
  const f = DisconSchedule.fact || {};
  const m = document.querySelector('meta[name="csrf-token"]');
  return {
    streets: JSON.parse(JSON.stringify(DisconSchedule.streets || null)),
    update: f.update || '',
    csrf: m ? m.content : ''
  };
}"""

JS_HOUSES = """async ({city, street, update, csrf}) => {
  const b = new URLSearchParams();
  let i = 0;
  b.append('method', 'getHomeNum');
  if (city) { b.append(`data[${i}][name]`, 'city'); b.append(`data[${i}][value]`, city); i++; }
  b.append(`data[${i}][name]`, 'street'); b.append(`data[${i}][value]`, street); i++;
  if (update) { b.append(`data[${i}][name]`, 'updateFact'); b.append(`data[${i}][value]`, update); }
  const r = await fetch('/ua/ajax', {
    method: 'POST', credentials: 'same-origin',
    headers: {
      'X-CSRF-Token': csrf,
      'X-Requested-With': 'XMLHttpRequest',
      'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'
    },
    body: b.toString()
  });
  return {status: r.status, text: await r.text()};
}"""


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def pick_targets(raw):
    """Список (город, [улицы]). streets бывает списком улиц, словарём улица→… или словарём город→улицы.
    Одесса идёт первой, дальше сёла и города области по алфавиту."""
    if isinstance(raw, list):
        return [(None, [str(x) for x in raw])]
    if not isinstance(raw, dict) or not raw:
        return []
    vals = list(raw.values())
    is_city_map = sum(isinstance(v, (list, dict)) and len(v) > 0 for v in vals) > len(vals) / 2
    if not is_city_map:
        return [(None, [str(k) for k in raw])]
    out = []
    for city, v in raw.items():
        streets = [str(x) for x in (v.keys() if isinstance(v, dict) else v)] if isinstance(v, (list, dict)) else []
        if streets:
            out.append((city, streets))
    out.sort(key=lambda cs: (not (CITY_HINT in cs[0] and cs[0].startswith("м.")), cs[0]))
    return out


def parse(text):
    """None — ответ не тот (WAF/ошибка), {} — улица без домов, иначе дом→группы."""
    try:
        j = json.loads(text)
    except ValueError:
        return None
    if not isinstance(j, dict):
        return None
    data = j.get("data")
    if not isinstance(data, dict):
        return {} if "result" in j else None
    out = {}
    for house, info in data.items():
        if not isinstance(info, dict):
            continue
        reasons = info.get("sub_type_reason") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        gs = sorted({norm_group(str(r)) for r in reasons if str(r).startswith("GPV")})
        if gs:
            out[str(house).strip()] = ",".join(gs)
    return out


async def crawl(headless: bool, limit: int, budget: int) -> dict:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=headless, args=["--disable-blink-features=AutomationControlled"])
        ctx = await browser.new_context(locale="uk-UA", timezone_id="Europe/Kyiv", user_agent=UA)
        page = await ctx.new_page()

        async def open_page():
            """Открыть страницу ДТЕК; при пустой странице (WAF) — новые куки и повтор с паузой."""
            nonlocal ctx, page
            for i in range(4):
                try:
                    await page.goto(URL, wait_until="domcontentloaded", timeout=90000)
                    await page.wait_for_function(
                        "() => typeof DisconSchedule !== 'undefined' && DisconSchedule.fact", timeout=90000)
                    return await page.evaluate(JS_META)
                except Exception as e:
                    try: title = await page.title()
                    except Exception: title = "?"
                    log(f"страница ДТЕК не открылась (попытка {i + 1}): title={title!r} {str(e)[:120]}")
                    await asyncio.sleep(60 * (i + 1))
                    try: await ctx.close()
                    except Exception: pass
                    ctx = await browser.new_context(locale="uk-UA", timezone_id="Europe/Kyiv", user_agent=UA)
                    page = await ctx.new_page()
            raise RuntimeError("нет DisconSchedule после 4 попыток")

        meta = await open_page()
        raw = meta["streets"]
        targets = pick_targets(raw)
        total = sum(len(st) for _, st in targets)
        log(f"streets: тип={type(raw).__name__} населённых пунктов={len(targets)} улиц всего={total} "
            f"первые={[c for c, _ in targets[:5]]} update={meta['update']!r} csrf={'да' if meta['csrf'] else 'нет'}")
        if not targets:
            log("сырой streets (начало):", json.dumps(raw, ensure_ascii=False)[:1500])
            raise RuntimeError("список улиц пуст")
        jobs = [(c, st) for c, sts in targets for st in sts]
        if limit:
            jobs = jobs[:limit]

        args = lambda c, s: {"city": c, "street": s, "update": meta["update"], "csrf": meta["csrf"]}

        # пробный запрос — сырой ответ в лог, чтобы видеть формат
        probe = await page.evaluate(JS_HOUSES, args(*jobs[0]))
        log(f"проба {jobs[0]!r}: HTTP {probe['status']} {probe['text'][:600]}")

        result, fails, skipped = {}, [], []
        state = {"bad": 0, "done": 0, "dead": False}
        sem, reopen_lock = asyncio.Semaphore(CONCURRENCY), asyncio.Lock()
        t0 = time.time()

        async def one(city, street):
            if time.time() - t0 > budget or state["dead"]:
                skipped.append(f"{city}|{street}")
                return
            key = f"{city}|{street}" if city else street
            for attempt in range(4):
                async with sem:
                    try:
                        r = await page.evaluate(JS_HOUSES, args(city, street))
                    except Exception as e:
                        r = {"status": 0, "text": str(e)}
                    await asyncio.sleep(PAUSE)
                houses = parse(r["text"]) if r["status"] == 200 else None
                if houses is not None:
                    state["bad"] = 0
                    if houses:
                        result[key] = houses
                    break
                state["bad"] += 1
                if attempt == 0:
                    log(f"ошибка {street!r}: HTTP {r['status']} {r['text'][:200]}")
                if state["bad"] >= REOPEN_AFTER:
                    async with reopen_lock:
                        if state["bad"] >= REOPEN_AFTER:
                            log("много ошибок подряд — открываю страницу заново")
                            await asyncio.sleep(30)
                            try:
                                m = await open_page()
                                meta["csrf"], meta["update"] = m["csrf"], m["update"]
                            except Exception as e:
                                # сайт не пускает — не теряем собранное, остальное помечаем «не успели»
                                log(f"ДТЕК не пускает дальше: {e} — сохраняю то, что собрал")
                                state["dead"] = True
                            state["bad"] = 0
                if state["dead"]:
                    skipped.append(key); return
                await asyncio.sleep(5 * (attempt + 1))
            else:
                fails.append(key)
            state["done"] += 1
            if state["done"] % 100 == 0:
                log(f"{state['done']}/{len(jobs)} улиц, {time.time() - t0:.0f} c")

        await asyncio.gather(*(one(c, st) for c, st in jobs))
        await browser.close()

    houses = sum(len(v) for v in result.values())
    log(f"готово: улиц с домами {len(result)}, домов {houses}, неудач {len(fails)} {fails[:10]}, не успели по времени {len(skipped)}")
    if not houses:
        raise RuntimeError("ни одного дома — формат ответа не распознан, см. «проба» выше")
    return {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dtek_update": meta["update"],
        "city": targets[0][0],
        "format": "city|street",
        "partial": bool(limit) or len(fails) + len(skipped) > len(jobs) * 0.1,
        "test": bool(limit),
        "failed": fails,
        "skipped": len(skipped),
        "streets": dict(sorted(result.items())),
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="сколько улиц (0 = все)")
    ap.add_argument("--budget", type=int, default=15000, help="секунд на обход, потом сохраняем что успели")
    a = ap.parse_args()
    data = asyncio.run(crawl(headless=not a.headed, limit=a.limit, budget=a.budget))
    json.dump(data, sys.stdout, ensure_ascii=False, separators=(",", ":"))
