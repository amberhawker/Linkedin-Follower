import csv
import json
import logging
import re
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urlsplit

logger = logging.getLogger(__name__)


def profile_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not re.fullmatch(
        r"(?:(?:www|[a-z]{2})\.)?linkedin\.com", parsed.netloc, re.IGNORECASE
    ):
        return None
    match = re.fullmatch(r"/in/([\w.%~-]+)/?", parsed.path)
    if match is None:
        return None
    try:
        slug = unquote(match[1], errors="strict")
    except UnicodeDecodeError:
        return None
    if slug in {".", ".."} or not re.fullmatch(r"[\w.~-]+", slug):
        return None
    return f"https://www.linkedin.com/in/{quote(slug)}/"


class RunState:
    def __init__(self, directory: Path):
        self.directory = directory.expanduser()
        self.cache_path = self.directory / "urlcache.json"
        self.csv_path = self.directory / "succeedlist.csv"
        self.cache: dict[str, dict[str, str]] = {}
        self.completed: set[str] = set()

    def load(self) -> None:
        self.cache.clear()
        self.completed.clear()
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (ValueError, OSError) as exc:
            logger.warning("Could not read URL cache: %s", exc)
            data = {}
        if isinstance(data, dict):
            for key, record in data.items():
                url = profile_url(key)
                if not url:
                    continue
                if isinstance(record, str):
                    record = {"name": record}
                if isinstance(record, dict) and isinstance(record.get("name"), str):
                    self.cache[url] = record

        urls_by_name = defaultdict(set)
        for url, record in self.cache.items():
            urls_by_name[record["name"]].add(url)
        for path in (self.directory / "suceedlist.csv", self.csv_path):
            try:
                with path.open(newline="", encoding="utf-8-sig") as handle:
                    for row in csv.reader(handle):
                        if not row:
                            continue
                        url = profile_url(row[0] if len(row) == 1 else row[1])
                        if url:
                            self.completed.add(url)
                        elif len(row) == 1 and len(urls_by_name[row[0]]) == 1:
                            [legacy_url] = urls_by_name[row[0]]
                            if "organization" not in self.cache[legacy_url]:
                                self.completed.add(legacy_url)
            except FileNotFoundError:
                continue

    def lookup(self, name: str, organization: str, *, allow_legacy: bool = False) -> str | None:
        matches = [
            url for url, record in self.cache.items()
            if record["name"] == name and record.get("organization") == organization
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches and allow_legacy:
            legacy = [
                url for url, record in self.cache.items()
                if record["name"] == name
            ]
            if len(legacy) == 1 and "organization" not in self.cache[legacy[0]]:
                return legacy[0]
        return None

    def remember(self, url: str, name: str, organization: str) -> None:
        self.cache[url] = {"name": name, "organization": organization}
        self._write_cache()

    def forget(self, url: str) -> None:
        if self.cache.pop(url, None) is not None:
            self._write_cache()

    def _write_cache(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=self.directory, encoding="utf-8", delete=False) as handle:
            temp_path = Path(handle.name)
            try:
                json.dump(self.cache, handle, indent=2)
                handle.close()
                temp_path.replace(self.cache_path)
            finally:
                temp_path.unlink(missing_ok=True)

    def mark_completed(self, url: str, name: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.csv_path.open("a", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerow([name, url])
        self.completed.add(url)
