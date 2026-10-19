from pathlib import Path
from stagehand import Stagehand, local_browser
import asyncio

async def launch_browser():
    print("Launching browser...")
    Path("./data/chrome_profile").mkdir(parents=True, exist_ok=True)
    profile_dir = Path("./data/chrome_profile").resolve()
    browser = await local_browser.launch(headless=False, user_data_dir=str(profile_dir))
    stagehand = await Stagehand.create(
        browser=browser
    )
    pages = await browser.context.pages()
    page = pages[0] if pages else await browser.context.new_page()
    await page.goto("https://linkedin.com")

    print("Press enter when you've successfully logged in:")
    await asyncio.to_thread(input, "Press enter when you're successfully logged in:")
    await browser.close()

if __name__ == "__main__":
    asyncio.run(launch_browser())