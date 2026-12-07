from hashlib import sha256
from shutil import move

from linkedin_follower.platforms import PLATFORMS
from linkedin_follower.state import RunState


def owner_key(owner):
    return sha256(owner.encode()).hexdigest()


def move_legacy(source, target):
    if not source.exists() and not source.is_symlink():
        return
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Cannot migrate legacy data: {target} already exists.")
    target.parent.mkdir(parents=True, exist_ok=True)
    move(str(source), str(target))


class UserStorage:
    def __init__(self, state_dir, profile_dir):
        self.state_dir = state_dir.resolve()
        self.profile_dir = profile_dir.expanduser().resolve() if profile_dir is not None else None
        self.users = self.state_dir / "users"
        if self.profile_dir is not None and (
            self.state_dir.is_relative_to(self.profile_dir) or self.profile_dir.is_relative_to(self.users)
            or self.profile_dir.is_relative_to(self.state_dir / "web")
        ):
            raise ValueError("The Chrome profile directory overlaps dashboard data.")

    def paths(self, owner):
        key = owner_key(owner)
        state = self.users / key
        if self.profile_dir is None:
            return state, None
        if self.profile_dir.is_relative_to(self.state_dir):
            return state, state / self.profile_dir.relative_to(self.state_dir)
        return state, self.profile_dir / ".follower-users" / key

    def migrate(self, first_admin):
        self.users.mkdir(parents=True, exist_ok=True)
        marker = self.users / ".legacy-owner"
        if marker.exists():
            owner = marker.read_text(encoding="utf-8").strip()
        elif first_admin:
            owner = first_admin
            pending = marker.with_suffix(".tmp")
            pending.write_text(owner, encoding="utf-8")
            pending.replace(marker)
        else:
            return None
        complete = self.users / ".legacy-complete"
        if complete.exists():
            return owner
        state, profile = self.paths(owner)
        old_accounts = [RunState(self.state_dir, platform, profile_dir=self.profile_dir)
                        for platform in PLATFORMS.values()]
        external_links = {}
        for platform in PLATFORMS.values():
            default_profile = RunState(self.state_dir, platform).profile_dir
            if default_profile.is_symlink() and not (target := default_profile.resolve()).is_relative_to(self.state_dir):
                external_links[default_profile] = target

        for name in ("urlcache.json", "succeedlist.csv", "suceedlist.csv", "chrome_profile", *PLATFORMS):
            source = self.state_dir / name
            if source not in external_links or external_links[source] != self.profile_dir:
                move_legacy(source, state / name)
        for link, target in external_links.items():
            migrated = state / link.relative_to(self.state_dir)
            if target == self.profile_dir:
                if migrated.is_symlink():
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(target, target_is_directory=True)
                    migrated.unlink()
            elif migrated.is_symlink() and migrated.resolve() != target:
                pending_link = migrated.with_name(f".{migrated.name}.migration")
                pending_link.symlink_to(target, target_is_directory=True)
                pending_link.replace(migrated)
        if self.profile_dir is not None and self.profile_dir.is_dir():
            for entry in self.profile_dir.iterdir():
                if entry.name != ".follower-users":
                    move_legacy(entry, profile / entry.name)
        for old_account in old_accounts:
            account = RunState(state, old_account.platform, profile_dir=profile)
            old_path = state / old_account.csv_path.relative_to(self.state_dir)
            if old_path != account.csv_path:
                move_legacy(old_path, account.csv_path)
        complete.touch()
        return owner
