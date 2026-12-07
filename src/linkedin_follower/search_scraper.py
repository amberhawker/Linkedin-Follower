import logging
import random
import time
from collections.abc import Callable, Sequence

from ddgs import DDGS
from ddgs.exceptions import DDGSException

from linkedin_follower.platforms import LINKEDIN, Platform

logger = logging.getLogger(__name__)
DEFAULT_ENGINES = ("brave", "duckduckgo", "google", "yandex", "yahoo")


class SearchScraper:
    def __init__(self, engines: Sequence[str] = DEFAULT_ENGINES):
        self.engines = tuple(engines)
        if not self.engines:
            raise ValueError("Provide at least one search engine.")
        self.engine = DDGS(timeout=10)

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
        return next(self.iter_profile_batches(query, stop_check, platform=platform, max_results=max_results), [])

    def iter_profile_batches(
        self, query: str, stop_check: Callable[[], bool] | None = None, *, platform: Platform = LINKEDIN,
        max_results: int = 5,
    ):
        stop_check = stop_check or (lambda: False)

        if self._wait(random.uniform(1.5, 3.0), stop_check):
            return
        for attempt, backend in enumerate(self.engines):
            if stop_check():
                return
            try:
                results = self.engine.text(query, max_results=max_results, backend=backend)
                profiles = [result for result in results if platform.profile_url(result.get("href") or "")]
                if profiles:
                    yield profiles
            except DDGSException as exc:
                if type(exc) is DDGSException and exc.args == ("No results found.",):
                    continue
                logger.warning("Search failed on %s (%s).", backend, type(exc).__name__)
                if attempt + 1 < len(self.engines) and self._wait(min(10 * 2**attempt, 30), stop_check):
                    return
