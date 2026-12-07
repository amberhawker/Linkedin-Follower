import asyncio
import re
from time import monotonic

import jwt

JWKS_REFRESH_INTERVAL = 5
JWKS_CACHE_LIFETIME = 300


class CloudflareAccess:
    def __init__(self, team_domain, audience):
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", team_domain) or not audience:
            raise ValueError("Set CF_ACCESS_TEAM_DOMAIN to the Access team hostname and CF_ACCESS_AUD to the app AUD.")
        self.issuer = f"https://{team_domain.lower()}"
        self.audience = audience
        self.keys = jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", timeout=5, cache_jwk_set=False)
        self.lock = asyncio.Lock()
        self.signing_keys = {}
        self.expires_at = float("-inf")
        self.refresh_after = float("-inf")

    def cached_key(self, kid):
        return self.signing_keys.get(kid) if monotonic() < self.expires_at else None

    async def signing_key(self, kid):
        if key := self.cached_key(kid):
            return key
        async with self.lock:
            if key := self.cached_key(kid):
                return key
            if monotonic() < self.refresh_after:
                return None
            try:
                keys = await asyncio.to_thread(self.keys.get_signing_keys)
                self.signing_keys = {key.key_id: key for key in keys if key.algorithm_name == "RS256"}
                self.expires_at = monotonic() + JWKS_CACHE_LIFETIME
            finally:
                self.refresh_after = monotonic() + JWKS_REFRESH_INTERVAL
            return self.signing_keys.get(kid)

    async def identity(self, assertion):
        if not assertion:
            return None
        try:
            header = jwt.get_unverified_header(assertion)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                return None
            key = await self.signing_key(kid)
            if key is None:
                return None
            claims = jwt.decode(assertion, key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["aud", "exp", "iss", "email"]})
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            return None
        email = claims["email"]
        if isinstance(email, str) and "@" in email and email == email.strip():
            return email.casefold()
        return None
