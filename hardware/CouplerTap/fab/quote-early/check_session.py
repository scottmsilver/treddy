#!/usr/bin/env python3
"""Read-only: is the saved JLC session still signed in? Prints only the URL reached."""
import asyncio
from explore_common import jq

async def main():
    async with await jq.open_browser(headed=False) as context:
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://jlcpcb.com/user-center/", wait_until="domcontentloaded")
        await page.wait_for_timeout(8000)
        print("reached:", page.url.split("?")[0])
        print("signed in" if "passport.jlcpcb.com" not in page.url else "NOT signed in")

asyncio.run(main())
