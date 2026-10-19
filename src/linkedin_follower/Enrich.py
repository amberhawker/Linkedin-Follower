import time, random, os, csv, asyncio, json, uuid, re

from pathlib import Path
from typing import List, Optional
from collections import defaultdict
import requests as re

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
        unenriched = pd.read_excel("data/unenriched.xlsx")
        dataset = defaultdict(set) # form of: {"company": (unique1, unique2, unique3), ...}
        for idx, row in unenriched.iterrows():

            org = row[self.org_name]

            for colname, val in row.items():
                if colname == self.org_name: continue
                if colname in self.skip_cols: continue
                if colname == self.break_name: break
                
                name = row[colname]

                names = str.split(str(name), ",")
                for nayme in names:
                    substr = str.partition(str(nayme), "(")
                    nayme = substr[0]

                    if "not" in str(nayme).lower(): continue
                    if ")" in str(nayme): continue
                    if "-" in str(nayme): continue
                    if "nan" == str(nayme): continue

                    dataset[org].add(nayme.strip())
        return dataset

    def get_finished_names(self):
        names = []
        with open(Path(self.suceed_list), "r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            for row in reader:
                names.append(row[0])
        return names

    def build_queries(self, excel):
        # form of: {"company": [[name, query], []]...}
        dataset = defaultdict(list)
        for org in excel.keys():
            names = excel[org]
            done_names = self.get_finished_names()
            for done_name in done_names:
                if done_name in names:
                    print(f"Removed '{done_name}' from list of users to search for")
                    excel[org].discard(done_name)
            for name in names:
                #dataset[org].append([name, f'site:linkedin.com/in/ "{name}" {org}'])
                dataset[org].append([name, f'linkedin {name} {org}'])
        return dataset # List of queries

    def cache_result(self, url, name):
        file = Path("./data/urlcache.json")
        cache = json.loads(file.read_text()) if file.exists() else {}
        cache[url] = name
        file.write_text(json.dumps(cache, indent=2))

    def check_cache(self, name):
        file = Path("./data/urlcache.json")
        cache = json.loads(file.read_text()) if file.exists() else {} #url: name

        inverted = {v: k for k, v in cache.items()} # name: url
        return inverted.get(name)
        
        return None
        
    def main(self) -> None:
        excel = self.import_data()
        print("Data imported from sheet.")

        queries = self.build_queries(excel) # Returns: {"company": [[name, query], []]...}
        print("Built queries.")

        results = {}
        chosen_urls = {} # {url: name}
        finished_names = self.get_finished_names()
        for org in queries.keys():
            for guy in queries[org]:
                name = guy[0]
                if name in finished_names:
                    print(f"Skipping: {name}, since it's already been done.")
                    continue
                query = guy[1]
                cache_url = self.check_cache(name)
                if cache_url:
                    print(f"HIT cache for: {name}")
                    chosen_urls[cache_url] = name
                else:
                    print(f"MISS cache for: {name}")
                    options = self.engine.search_profile(query)
                    chosen_url = self.hatz.chud_ai(options)
                    if chosen_url:
                        chosen_urls[chosen_url] = name
                        self.cache_result(chosen_url, name)
                    else:
                        chosen_urls[str(uuid.uuid4())] = name

        connected = asyncio.run(self.browser.browser_time(chosen_urls)) # returns list of urls
        print(f"Succeeded on: {connected}")
        if not connected:
            print("No further connections completed on this run.")
        for url in connected:
            if url in chosen_urls:
                print(f"Removing {url} from the search")
                chosen_urls.pop(url)
        print(connected)