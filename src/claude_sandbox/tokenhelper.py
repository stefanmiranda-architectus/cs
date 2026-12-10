"""Host-side helper that sbx runs to get a short-lived OAuth access token.

Usage: python -m claude_sandbox.tokenhelper <config.json>
The JSON holds token_url, client_id, scope and client_secret (see `cs secrets import`).
Prints only the access token on stdout. On failure prints a short message on stderr and exits
non-zero; the message never contains the client secret or a token.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 20
MAX_BODY = 1024 * 1024  # a token endpoint's answer is tiny; refuse anything bigger


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a redirect could leave https or go to another host
        return None


def _clean(text: object, secret: str, limit: int = 300) -> str:
    s = re.sub(r"\s+", " ", str(text))
    s = re.sub(r"[^\x20-\x7e]", "?", s)
    if secret:
        s = s.replace(secret, "***")
    return s[:limit]


def _read(resp) -> bytes:
    data = resp.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise RuntimeError("the token endpoint's answer is too large")
    return data


def fetch(cfg: dict) -> tuple[str, int | None]:
    """Return (access token, expires_in seconds or None), or raise RuntimeError with a safe message."""
    secret = str(cfg.get("client_secret", ""))
    url = str(cfg.get("token_url", ""))
    if not url.lower().startswith("https://"):
        raise RuntimeError("token_url must be https")
    if not all(cfg.get(k) for k in ("client_id", "scope", "client_secret")):
        raise RuntimeError("the config is missing client_id, scope or client_secret")
    body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cfg["client_id"],
                                   "client_secret": secret, "scope": cfg["scope"]}).encode("ascii")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            payload = json.loads(_read(resp).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(_read(e).decode("utf-8", errors="replace"))
            code, desc = err.get("error", ""), err.get("error_description", "")
        except RuntimeError:
            raise
        except (ValueError, AttributeError, OSError):
            code, desc = "", ""
        detail = _clean(f"{code}: {desc}" if desc else code, secret) if code else ""
        raise RuntimeError(f"HTTP {e.code} from the token endpoint" + (f": {detail}" if detail else "")) from None
    except RuntimeError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"could not get a token: {_clean(getattr(e, 'reason', e), secret)}") from None
    if isinstance(payload, dict) and payload.get("error"):
        desc = payload.get("error_description")
        raise RuntimeError(_clean(f"{payload['error']}: {desc}" if desc else payload["error"], secret))
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise RuntimeError("the token endpoint's answer has no access_token")
    expires = payload.get("expires_in")
    try:
        expires = int(expires) if expires is not None else None
    except (TypeError, ValueError):
        expires = None
    return token, expires


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m claude_sandbox.tokenhelper <config.json>", file=sys.stderr)
        return 2
    try:
        with open(argv[0], encoding="utf-8") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        print(f"error: can't read the token config: {_clean(e, '')}", file=sys.stderr)
        return 1
    try:
        token, expires = fetch(cfg)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if os.environ.get("CS_TOKEN_INFO") and expires is not None:
        print(f"expires_in={expires}", file=sys.stderr)  # only when `cs` asks, to check the refresh time
    sys.stdout.write(token)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
