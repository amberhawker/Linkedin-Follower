import csv
import json
import logging
import os
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from linkedin_follower.platforms import LINKEDIN, Platform

logger = logging.getLogger(__name__)


class RunState:
    def __init__(self, directory: Path, platform: Platform = LINKEDIN, *, profile_dir: Path | None = None):
        self.root = directory.expanduser()
        self.profile_override = profile_dir
        self.platform = platform
        self.directory = self.root / platform.key
        self.legacy_dir = self.root if platform.key == LINKEDIN.key else None
        default_profile = (self.legacy_dir or self.directory) / "chrome_profile"
        self.profile_dir = profile_dir.expanduser() if profile_dir is not None else default_profile
        self.profile_key = os.path.normcase(str(self.profile_dir.resolve()))
        self.is_default_profile = self.profile_key == os.path.normcase(str(default_profile.resolve()))
        account_key = "default" if self.is_default_profile else sha256(self.profile_key.encode()).hexdigest()[:16]
        self.cache_path = self.directory / "urlcache.json"
        self.csv_path = self.directory / "accounts" / account_key / "succeedlist.csv"
        self.cache: dict[str, dict[str, str]] = {}
        self.completed: set[str] = set()
        self._legacy_completed: set[str] = set()

    def for_platform(self, platform: Platform) -> "RunState":
        if platform.key == self.platform.key:
            return self
        return RunState(self.root, platform, profile_dir=self.profile_override)

    def load(self) -> None:
        self.cache.clear()
        self.completed.clear()
        self._legacy_completed.clear()
        data = self._read_cache()
        if isinstance(data, dict):
            for key, record in data.items():
                url = self.platform.profile_url(key)
                if not url:
                    continue
                if isinstance(record, str):
                    record = {"name": record}
                if isinstance(record, dict) and isinstance(record.get("name"), str):
                    self.cache[url] = record

        urls_by_name = defaultdict(set)
        for url, record in self.cache.items():
            urls_by_name[record["name"]].add(url)
        completion_files = [self.csv_path]
        if self.is_default_profile:
            completion_files.append(self.directory / "succeedlist.csv")
            if self.legacy_dir is not None:
                completion_files.extend([
                    self.directory / "suceedlist.csv",
                    self.legacy_dir / "succeedlist.csv",
                    self.legacy_dir / "suceedlist.csv",
                ])
        for path in completion_files:
            try:
                with path.open(newline="", encoding="utf-8-sig") as handle:
                    for row in csv.reader(handle):
                        if not row:
                            continue
                        url = self.platform.profile_url(row[0] if len(row) == 1 else row[1])
                        if url:
                            self.completed.add(url)
                        elif len(row) == 1 and len(urls_by_name[row[0]]) == 1:
                            [legacy_url] = urls_by_name[row[0]]
                            if "organization" not in self.cache[legacy_url]:
                                self._legacy_completed.add(legacy_url)
            except FileNotFoundError:
                continue
        self._legacy_completed.difference_update(self.completed)
        self.completed.update(self._legacy_completed)

    def _read_cache(self):
        paths = [self.cache_path]
        if self.legacy_dir is not None:
            paths.append(self.legacy_dir / "urlcache.json")
        for path in paths:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (ValueError, OSError) as exc:
                logger.warning("Could not read URL cache: %s", exc)
                break
        return {}

    def lookup(self, name: str, organization: str) -> str | None:
        if not organization.strip():
            return None
        matches = [
            url for url, record in self.cache.items()
            if record["name"] == name and record.get("organization") == organization
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def remember(self, url: str, name: str, organization: str) -> None:
        record = self.cache.get(url)
        if record is not None and record["name"] == name and "organization" not in record:
            account = self
            if not self.is_default_profile:
                account = RunState(self.root, self.platform)
                account.load()
            if url in account._legacy_completed:
                try:
                    account.mark_completed(url, name)
                except OSError:
                    logger.warning("Could not migrate legacy completion; leaving its cache entry unchanged.")
                    return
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
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        with self.csv_path.open("a", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerow([name, url])
        self.completed.add(url)
        self._legacy_completed.discard(url)
