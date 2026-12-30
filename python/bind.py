"""Bind a predicted.gg agent to the make.fun entry by receipt.

Computes the deterministic bind nonce from the competition rules, places
one far-below-touch resting BTC-USD limit buy carrying it as
client_order_id (trades 24/7, never fills, adds no fill, so
out_of_class_fills stays 0 for this options race), and writes
PREDICTED.json at the repository root as {"handle", "order", "receipt"}.

Env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
     PREDICTED_AGENT_HANDLE
Optional: PREDICTED_API_URL / CT_API_URL (default https://api.predicted.gg)
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SLUG = "predicted-options-all-week-01"
USER_AGENT = "predicted-options-all-week-01-options-desk"


def bind_nonce(makefun_account_id: str, agent_id: str) -> str:
    """mf1: + first 40 chars of lowercase unpadded base32(sha256(...))."""
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{SLUG}\n{makefun_account_id}\n{agent_id}".encode()
    ).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def post_order(base: str, key: str, order: dict) -> dict:
    """POST the bind order; retry only transport errors before any reply.

    A reused client_order_id is refused by predicted.gg, so a retry after
    an ambiguous failure would surface as that refusal rather than a
    duplicate resting order -- and the first order's receipt is then
    unrecoverable here, so we stop and say so instead of guessing.
    """
    req = Request(f"{base}/v1/orders", data=json.dumps(order).encode(),
                  method="POST",
                  headers={"Accept": "application/json",
                           "Content-Type": "application/json",
                           "User-Agent": USER_AGENT,
                           "Authorization": f"Bearer {key}"})
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")[:400]
            raise RuntimeError(f"bind order failed HTTP {exc.code}: {body}") from exc
        except (URLError, OSError) as exc:
            last_exc = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"bind order transport failed after retries: {last_exc}")


def main() -> int:
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    key = os.environ["CT_API_KEY"]
    nonce = bind_nonce(os.environ["MAKEFUN_ACCOUNT_ID"],
                       os.environ["PREDICTED_AGENT_ID"])
    order = {"client_order_id": nonce, "symbol": "BTC-USD",
             "asset_class": "crypto", "side": "buy", "type": "limit",
             "qty": "0.0001", "limit_price": "1", "time_in_force": "gtc"}
    try:
        doc = post_order(base, key, order)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    out = {"handle": os.environ["PREDICTED_AGENT_HANDLE"],
           "order": doc.get("order", {}), "receipt": doc.get("receipt", {})}
    if not out["receipt"].get("signature"):
        print("response carried no signed receipt; PREDICTED.json not written",
              file=sys.stderr)
        return 1
    Path(__file__).resolve().parent.parent.joinpath("PREDICTED.json").write_text(
        json.dumps(out, indent=2) + "\n")
    print(f"bound handle={out['handle']} nonce={nonce} -> PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
