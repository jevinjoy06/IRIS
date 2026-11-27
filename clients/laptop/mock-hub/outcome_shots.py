"""Mock-hub scenarios for every task outcome, driven with Playwright (Chromium).

Shots: the ambient ribbon right after each task ends, then the Command Center
Tasks view and the detail pane of the non-trivial outcomes.

Requires the mock hub and vite already running, e.g.
  PORT=7871 node mock-hub/server.js
  node node_modules/vite/bin/vite.js --port 5181 --strictPort --host 127.0.0.1
Usage: python mock-hub/outcome_shots.py <outdir>
"""
import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

APP = os.environ.get("APP_URL", "http://127.0.0.1:5181/")
HUB = os.environ.get("HUB_HTTP", "http://127.0.0.1:7871")
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/screenshots").resolve()

EXPECT = {
    "done": ("Done", "text-st-ok"),
    "partial": ("Partly done", "text-st-acting"),
    "declined": ("You declined", "text-tx-2"),
    "failed": ("Failed", "text-st-fail"),
    "cancelled": ("Cancelled", "text-tx-3"),
    "timed_out": ("Timed out", "text-tx-3"),
}
fails = 0


def check(name, ok, detail=""):
    global fails
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' - ' + detail if detail else ''}")
    fails += 0 if ok else 1


def post(path):
    req = urllib.request.Request(HUB + path, method="POST")
    return json.load(urllib.request.urlopen(req, timeout=5))


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(viewport={"width": 420, "height": 720}, device_scale_factor=1.5)
        page = await ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto(APP + "?hub=" + urllib.parse.quote(HUB.replace("http", "ws") + "/ws", safe=""))
        await asyncio.sleep(1.5)

        for kind, (label, cls) in EXPECT.items():
            post(f"/__mock/outcome?kind={kind}")
            await asyncio.sleep(3.0)
            loc = page.locator("main").get_by_text(label, exact=True)
            n = await loc.count()
            check(f'ribbon shows "{label}" for {kind}', n >= 1)
            if n:
                got = await loc.first.get_attribute("class") or ""
                check(f"ribbon {kind} uses {cls}", cls in got, got)
            await page.screenshot(path=str(OUT / f"outcome-ribbon-{kind}.png"))
            await asyncio.sleep(9.5)  # let the ribbon linger out

        await page.set_viewport_size({"width": 1180, "height": 780})
        await asyncio.sleep(0.5)
        await page.get_by_role("button", name="Command Center").click()
        await asyncio.sleep(0.5)
        await page.get_by_role("navigation", name="Command Center").get_by_role("button", name="Tasks").click()
        await asyncio.sleep(1.2)
        await page.screenshot(path=str(OUT / "outcome-tasks-list.png"))
        for title, shot, label in [
            ("Delete the old reports folder", "declined", "You declined"),
            ("Copy the budget to the share", "partial", "Partly done"),
            ("Restart the print spooler", "failed", "Failed"),
            ("Scan every drive for duplicates", "timed_out", "Timed out"),
        ]:
            await page.get_by_role("button", name=title).first.click()
            await asyncio.sleep(0.5)
            body = await page.locator("section").last.inner_text()
            check(f'task detail "{title}" chip says {label}', label in body, body[:100].replace("\n", " | "))
            await page.screenshot(path=str(OUT / f"outcome-task-{shot}.png"))
        check("no page errors", not errors, ";".join(errors))
        await browser.close()
    sys.exit(1 if fails else 0)


asyncio.run(main())
