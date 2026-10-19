import time, random, os, csv, asyncio, json, uuid, re
from pathlib import Path
from typing import List, Optional, Dict
from collections import defaultdict
import requests as rq

import pandas as pd
from ddgs import DDGS
from ddgs.exceptions import DDGSException
from pydantic import BaseModel, Field

from linkedin_follower.hatz import HatzAdapter
from linkedin_follower.browser_driver import BrowserDriver
from linkedin_follower.search_scraper import SearchScraper

class Enrichinator:
    def __init__(self, hatz: HatzAdapter, engine: SearchScraper, browser: BrowserDriver, org_name: str, skip_cols: list[str], break_name: str, suceed_list: str):
        self.hatz = hatz
        self.engine = engine
        self.browser = browser
        self.org_name = org_name
        self.skip_cols = skip_cols
        self.break_name = break_name
        self.suceed_list = suceed_list


    def import_data(self):
        excel_path = Path("data/unenriched.xlsx")
        if not excel_path.exists():
            print(f"Error: Required spreadsheet '{excel_path}' does not exist.")
            print("Please create the 'data' folder and place 'unenriched.xlsx' inside it before running.")
            return None

        try:
            unenriched = pd.read_excel(excel_path)
        except Exception as e:
            print(f"Error reading Excel file '{excel_path}': {e}")
            return None

        if unenriched.empty:
            print(f"Warning: Excel file '{excel_path}' is empty.")
            return defaultdict(set)

        if self.org_name not in unenriched.columns:
            print(f"Error: Required organization column '{self.org_name}' not found in '{excel_path}'.")
            print(f"Available columns: {list(unenriched.columns)}")
            return None

        dataset = defaultdict(set) # form of: {"company": (unique1, unique2, unique3), ...}
        for idx, row in unenriched.iterrows():
            org = row[self.org_name]
            if pd.isna(org) or not str(org).strip():
                continue

            org_str = str(org).strip()

            for colname, val in row.items():
                if colname == self.org_name: continue
                if colname in self.skip_cols: continue
                if colname == self.break_name: break
                
                name = row[colname]
                if pd.isna(name):
                    continue

                names = str.split(str(name), ",")
                for nayme in names:
                    substr = str.partition(str(nayme), "(")
                    nayme = substr[0].strip()

                    if "not" in nayme.lower(): continue
                    if ")" in nayme: continue
                    if "-" in nayme: continue
                    if "nan" == nayme.lower(): continue
                    if not nayme: continue

                    dataset[org_str].add(nayme)
        return dataset

    def get_finished_names(self):
        names = []
        path = Path(self.suceed_list)
        if not path.exists():
            return names
        try:
            with open(path, "r", newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                for row in reader:
                    if row:
                        names.append(row[0])
        except Exception as e:
            print(f"Warning: Could not read finished names from {path}: {e}")
        return names

    def build_queries(self, excel):
        # form of: {"company": [[name, query], []]...}
        dataset = defaultdict(list)
        for org in excel.keys():
            names = list(excel[org])
            done_names = self.get_finished_names()
            for done_name in done_names:
                if done_name in names:
                    print(f"Removed '{done_name}' from list of users to search for")
                    excel[org].discard(done_name)
            for name in excel[org]:
                dataset[org].append([name, f'linkedin {name} {org}'])
        return dataset # List of queries

    def _load_cache(self) -> dict:
        file = Path("./data/urlcache.json")
        if not file.exists():
            return {}
        try:
            content = file.read_text(encoding="utf-8").strip()
            if not content:
                return {}
            data = json.loads(content)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError) as e:
            print(f"Warning: Corrupt or unreadable cache file ({file}): {e}. Starting with empty cache.")
            return {}

    def cache_result(self, url, name):
        file = Path("./data/urlcache.json")
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            cache = self._load_cache()
            cache[url] = name
            file.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"Warning: Failed to write URL cache ({file}): {e}")

    def check_cache(self, name):
        cache = self._load_cache()
        inverted = {v: k for k, v in cache.items()} # name: url
        return inverted.get(name)

    async def search_worker(self, queries: dict, queue: asyncio.Queue, stop_event: asyncio.Event) -> None:
        try:
            for org, people in queries.items():
                if stop_event.is_set():
                    print("Stop event detected in search worker, exiting.")
                    break
                for guy in people:
                    if stop_event.is_set():
                        print("Stop event detected in search worker, exiting.")
                        break
                    name = guy[0]
                    query = guy[1]

                    finished_names = self.get_finished_names()
                    if name in finished_names:
                        print(f"Skipping: {name}, since it's already been done.")
                        continue

                    cache_url = self.check_cache(name)
                    if cache_url:
                        print(f"HIT cache for: {name}")
                        await queue.put((cache_url, name))
                    else:
                        print(f"MISS cache for: {name}")
                        options = await asyncio.to_thread(self.engine.search_profile, query, stop_event.is_set)
                        if stop_event.is_set():
                            break
                        if not options:
                            print(f"No profile search results for: {name}")
                            continue

                        chosen_url = await asyncio.to_thread(self.hatz.chud_ai, options, name, org)
                        if stop_event.is_set():
                            break

                        if chosen_url and re.search(r"linkedin\.com/in/", chosen_url, re.IGNORECASE):
                            print(f"Selected URL for {name}: {chosen_url}")
                            await asyncio.to_thread(self.cache_result, chosen_url, name)
                            await queue.put((chosen_url, name))
                        else:
                            print(f"No valid LinkedIn profile URL chosen for: {name}")
        except Exception as e:
            print(f"Search worker encountered an error: {e}")
        finally:
            print("Search worker completed, sending completion signal.")
            await queue.put(None)

    async def run_parallel(self) -> list:
        excel = self.import_data()
        if excel is None:
            print("Enrichment aborted due to spreadsheet errors.")
            return []
        if not excel:
            print("No valid organizations or names found to enrich.")
            return []
        print("Data imported from sheet.")

        queries = self.build_queries(excel) # Returns: {"company": [[name, query], []]...}
        print("Built queries.")

        queue = asyncio.Queue()
        stop_event = asyncio.Event()

        search_task = asyncio.create_task(self.search_worker(queries, queue, stop_event))
        browser_task = asyncio.create_task(self.browser.browser_time(queue, stop_event))

        results = await asyncio.gather(search_task, browser_task, return_exceptions=True)

        browser_result = results[1]
        if isinstance(browser_result, Exception):
            print(f"Browser task encountered an exception: {browser_result}")
            connected = []
        else:
            connected = browser_result or []

        print(f"Succeeded on: {connected}")
        if not connected:
            print("No further connections completed on this run.")
        print(connected)
        return connected

    def main(self) -> None:
        asyncio.run(self.run_parallel())