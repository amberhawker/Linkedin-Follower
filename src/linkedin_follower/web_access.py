import asyncio
import re

import jwt


class CloudflareAccess:
    def __init__(self, team_domain, audience):
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", team_domain) or not audience:
            raise ValueError("Set CF_ACCESS_TEAM_DOMAIN to the Access team hostname and CF_ACCESS_AUD to the app AUD.")
        self.issuer = f"https://{team_domain.lower()}"
        self.audience = audience
        self.keys = jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", timeout=5, cooldown_duration=0)
        self.lock = asyncio.Lock()

    async def identity(self, assertion):
        if not assertion:
            return None
        async with self.lock:
            return await asyncio.to_thread(self.verify, assertion)

    def verify(self, assertion):
        try:
            header = jwt.get_unverified_header(assertion)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                return None
            key = self.keys.get_signing_key(header["kid"])
            claims = jwt.decode(assertion, key.key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["aud", "exp", "iss", "email"]})
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            return None
        email = claims["email"]
        if isinstance(email, str) and "@" in email and email == email.strip():
            return email.casefold()
        return None
