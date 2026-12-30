import asyncio, base64
from playwright.async_api import async_playwright
from dtek import URL

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(headless=False, args=["--disable-blink-features=AutomationControlled"])
        page = await b.new_page(viewport={"width": 390, "height": 760}, locale="uk-UA",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36")
        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(20000)
        print("SHOT", base64.b64encode(await page.screenshot(type="jpeg", quality=60)).decode())
        for f in page.frames[1:]:
            try: print("FRAME", " ".join((await f.evaluate("() => document.body.innerText")).split())[:400])
            except Exception as e: print("FRAME ?", str(e)[:100])
        await b.close()

asyncio.run(main())
