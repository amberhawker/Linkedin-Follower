from hashlib import sha256


def owner_key(owner):
    return sha256(owner.encode()).hexdigest()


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
