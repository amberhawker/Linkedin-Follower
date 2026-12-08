import logging
import os
import random
import re
import time
from collections.abc import Callable, Sequence

import requests
from ddgs import DDGS
from ddgs.exceptions import DDGSException

from linkedin_follower.platforms import LINKEDIN, Platform
from linkedin_follower.run_debug import debug, progress_log

logger = logging.getLogger(__name__)
DEFAULT_ENGINES = ("yahoo", "brave", "duckduckgo")


class SearchScraper:
    def __init__(self, engines: Sequence[str] = DEFAULT_ENGINES):
        self.engines = tuple(engines)
        self.last_provider = None
        if not self.engines:
            raise ValueError("Provide at least one search engine.")
        self.engine = DDGS(timeout=10)
        self.brave_api_key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()

    def _backends(self):
        if not self.brave_api_key:
            yield from self.engines
            return
        groups = [[name for item in backend.split(",") if (name := item.strip())] for backend in self.engines]
        if any("brave" in group for group in groups):
            yield "brave"
        for backend, group in zip(self.engines, groups):
            if "brave" in group:
                public = []
                for name in group:
                    if name == "brave":
                        if public:
                            yield ",".join(public)
                            public = []
                    else:
                        public.append(name)
                if public:
                    yield ",".join(public)
            else:
                yield backend

    def _brave_api_page(self, query: str, count: int, offset: int):
        started = time.monotonic()
        result_count = 0
        status = "request failed"
        try:
            response = requests.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": count, "offset": offset, "result_filter": "web"},
                headers={"X-Subscription-Token": self.brave_api_key}, timeout=10, allow_redirects=False,
            )
            status = f"HTTP {response.status_code}"
            if response.status_code != 200:
                raise DDGSException(f"Brave Search API returned HTTP {response.status_code}.")
            data = response.json()
            web = data.get("web", {}) if isinstance(data, dict) else None
            rows = web.get("results", []) if isinstance(web, dict) else None
            if not isinstance(rows, list):
                raise DDGSException("Brave Search API returned an invalid response.")
            result_count = len(rows)
            query_info = data.get("query")
            more = query_info.get("more_results_available") if isinstance(query_info, dict) else None
            return rows, more
        except (requests.RequestException, ValueError) as exc:
            raise DDGSException("Brave Search API request failed.") from exc
        finally:
            debug("Brave API · query %r · offset %d · %d results · %s · %.2fs",
                  query, offset, result_count, status, time.monotonic() - started)

    def _brave_api_results(self, query: str, max_results: int, stop_check: Callable[[], bool]):
        if max_results <= 0:
            return []
        count = min(max_results, 20)
        results = {}
        for offset in range(10):
            if stop_check():
                break
            try:
                rows, more = self._brave_api_page(query, count, offset)
            except DDGSException as exc:
                if not results:
                    raise
                logger.warning("%s Keeping results from earlier pages.", exc)
                break
            for row in rows:
                if isinstance(row, dict) and (url := row.get("url")) and isinstance(url, str):
                    results.setdefault(url, {"href": url, "title": row.get("title", ""),
                                             "body": row.get("description", "")})
            if len(results) >= max_results or more is False or (more is not True and len(rows) < count):
                break
        return list(results.values())[:max_results]

    @staticmethod
    def _wait(seconds: float, stop_check: Callable[[], bool]) -> bool:
        until = time.monotonic() + seconds
        while (remaining := until - time.monotonic()) > 0:
            if stop_check():
                return True
            time.sleep(min(0.2, remaining))
        return stop_check()

    def search_profile(
        self, query: str, stop_check: Callable[[], bool] | None = None, *, platform: Platform = LINKEDIN,
        max_results: int = 5,
    ):
        self.last_provider = None
        return next(self.iter_profile_batches(query, stop_check, platform=platform, max_results=max_results), [])

    def iter_profile_batches(
        self, query: str, stop_check: Callable[[], bool] | None = None, *, platform: Platform = LINKEDIN,
        max_results: int = 5,
    ):
        stop_check = stop_check or (lambda: False)

        if self._wait(random.uniform(1.5, 3.0), stop_check):
            return
        backends = tuple(self._backends())
        glued_title = re.compile(rf"\|\s*{re.escape(platform.name)}(?:\w|[^\x00-\x7f\s…])", re.IGNORECASE)
        for attempt, backend in enumerate(backends):
            if stop_check():
                return
            use_brave_api = backend == "brave" and bool(self.brave_api_key)
            provider = "Brave API" if use_brave_api else backend
            progress_log("Searching %s…", provider)
            started = time.monotonic()
            try:
                if use_brave_api:
                    results = self._brave_api_results(query, max_results, stop_check)
                else:
                    results = self.engine.text(query, max_results=max_results, backend=backend)
                profiles = []
                for result in results:
                    href = result.get("href") or ""
                    if not use_brave_api and glued_title.search(result.get("title") or ""):
                        debug("Search · %s · dropped combined result title · %s", provider, href)
                        continue
                    if platform.profile_url(href):
                        profiles.append(result)
                debug("Search · %s · %d profiles · %.2fs", provider, len(profiles), time.monotonic() - started)
                if profiles:
                    self.last_provider = provider
                    yield profiles
            except DDGSException as exc:
                debug("Search · %s · %s · %.2fs", provider, type(exc).__name__, time.monotonic() - started)
                if type(exc) is DDGSException and exc.args == ("No results found.",):
                    continue
                if use_brave_api:
                    logger.warning("%s", exc)
                else:
                    logger.warning("Search failed on %s (%s).", backend, type(exc).__name__)
                if attempt + 1 < len(backends) and self._wait(min(10 * 2**attempt, 30), stop_check):
                    return
