"""Small HTTP helper: timeouts, retries with backoff, polite per-host spacing."""
import time
from urllib.parse import urlparse

import requests

_session = requests.Session()
_session.headers["User-Agent"] = "solana-token-screener/0.1"
_last_call: dict[str, float] = {}
# Minimum seconds between calls per host (GeckoTerminal free tier is ~30/min).
_MIN_GAP = {
    "api.geckoterminal.com": 3.0,
    "api.rugcheck.xyz": 0.5,
    "api.dexscreener.com": 0.25,
    "api.mainnet-beta.solana.com": 1.2,  # public RPC: strict per-IP limits
}


class HttpError(RuntimeError):
    pass


def _wait(host: str) -> None:
    gap = _MIN_GAP.get(host, 0.12)
    elapsed = time.monotonic() - _last_call.get(host, 0)
    if elapsed < gap:
        time.sleep(gap - elapsed)
    _last_call[host] = time.monotonic()


def request_json(method: str, url: str, *, json=None, params=None, retries: int = 5, timeout: float = 20):
    host = urlparse(url).netloc
    last_err = None
    for attempt in range(retries + 1):
        _wait(host)
        try:
            resp = _session.request(method, url, json=json, params=params, timeout=timeout)
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = HttpError(f"{resp.status_code} from {host}")
                retry_after = resp.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else 2 ** attempt * 2
                time.sleep(min(wait, 30))
                continue
            if resp.status_code >= 400:
                raise HttpError(f"{resp.status_code} from {host}: {resp.text[:200]}")
            return resp.json()
        except (requests.ConnectionError, requests.Timeout) as e:
            last_err = e
            time.sleep(min(2 ** attempt, 10))
    raise HttpError(f"giving up on {host}: {last_err}")


def get_json(url: str, **kw):
    return request_json("GET", url, **kw)


def post_json(url: str, body, **kw):
    return request_json("POST", url, json=body, **kw)
