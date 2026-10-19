from typing import Callable, Optional
from ddgs import DDGS
from ddgs.exceptions import DDGSException
import random, time

class SearchScraper:

    def __init__(self):
        self.engine = DDGS(timeout=10)
        pass

    def search_profile(self, query: str, stop_check: Optional[Callable[[], bool]] = None):
        #backends = ["bing", "brave", "duckduckgo", "google", "mojeek", "startpage", "yandex", "yahoo"] Bing sucks shit
        backends = ["brave", "duckduckgo", "google", "yandex", "yahoo"]
        backendIdx = 0

        print(f"query: {query}")
        jitter = random.uniform(1.5, 3.0) # Jitter
        t0 = time.time()
        while time.time() - t0 < jitter:
            if stop_check and stop_check():
                return []
            time.sleep(0.2)

        for attempt in range(5):
            if stop_check and stop_check():
                return []
            try:
                print(f"backend: {backends[backendIdx]}")
                results = list(self.engine.text(query, max_results=5, backends=backends[backendIdx]))
                return [ r for r in results if "linkedin.com/in/" in r.get("href", "")] # Filter to only profiles
            except DDGSException as e:
                self.engine = DDGS(timeout=10)
                print(f"Error searching for {query}: {e}")
                backendIdx += 1
                if backendIdx >= len(backends): backendIdx = 0
                print(f"Swi: {backends[backendIdx]}")
                sleep = min(10 * (2**attempt), 30)
                print(f"Sleep for: {sleep}")
                t0 = time.time()
                while time.time() - t0 < sleep:
                    if stop_check and stop_check():
                        return []
                    time.sleep(0.5)
        return []