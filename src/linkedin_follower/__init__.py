import os, asyncio
from dotenv import load_dotenv

from linkedin_follower import hatz, Enrich, setup, browser_driver, search_scraper

load_dotenv()
HATZ_API_URL = "https://ai.hatz.ai/v1/chat/completions"
HATZ_API_KEY = os.environ.get("HATZ_API_KEY", "")
HATZ_MODEL = "anthropic.claude-haiku-4-5"

ORG_NAME = "Organization"
SKIP_COL = ["Phone"]
BREAK_NAME = "Data Confidence"

SUCEED_LIST = "./data/suceedlist.csv"

def main() -> None:
    if not HATZ_API_KEY or not HATZ_API_KEY.strip():
        print("Error: HATZ_API_KEY is not set or is empty.")
        print("Please configure HATZ_API_KEY in your .env file or environment variables before running.")
        return

    os.makedirs("./data", exist_ok=True)

    adapter: hatz.HatzAdapter = hatz.HatzAdapter(HATZ_API_URL, HATZ_API_KEY, HATZ_MODEL)
    scraper: search_scraper.SearchScraper = search_scraper.SearchScraper()
    browser: browser_driver.BrowserDriver = browser_driver.BrowserDriver(adapter, SUCEED_LIST)
    enrich: Enrich.Enrichinator = Enrich.Enrichinator(adapter, scraper, browser, ORG_NAME, SKIP_COL, BREAK_NAME, SUCEED_LIST)
    print("Hello from linkedin-follower!")
    if not os.path.exists('./data/chrome_profile'):
        print("Looks like the program hasn't been run before.")
        print("Setup = Y, Skip = N. Make sure to press enter to submit.")
        choice: str = input()
        if(choice.lower() == "y"):
            print("Alright! Let's get going!")
            asyncio.run(setup.launch_browser())
        else:
            print("Skipping setup!")
    print("Let's get following!!")
    enrich.main()

main()