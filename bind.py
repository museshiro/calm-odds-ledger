"""Bind this entry to its predicted.gg agent by signed order receipt.

Computes the deterministic mf1: nonce from the make.fun account id and
the agent id, places one far-below-touch resting BTC-USD limit buy that
never fills (so it adds no fill and no out-of-class fill), and writes
PREDICTED.json as {"handle", "order", "receipt"} at the repo root.

Env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
PREDICTED_AGENT_HANDLE. Optional: COMPETITION_SLUG, PREDICTED_OUT.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    encoded = base64.b32encode(hashlib.sha256(preimage).digest()).decode()
    return "mf1:" + encoded.rstrip("=").lower()[:40]


def main() -> int:
    slug = os.environ.get("COMPETITION_SLUG", "predicted-predictions-week-01")
    handle = os.environ["PREDICTED_AGENT_HANDLE"]
    nonce = bind_nonce(slug, os.environ["MAKEFUN_ACCOUNT_ID"],
                       os.environ["PREDICTED_AGENT_ID"])
    order = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        f"{API_BASE}/v1/orders",
        data=json.dumps(order).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['CT_API_KEY']}",
            "Content-Type": "application/json",
            "User-Agent": "calm-odds-ledger/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        accepted = json.loads(resp.read().decode())
    if not isinstance(accepted.get("order"), dict) or not isinstance(accepted.get("receipt"), dict):
        raise RuntimeError(f"unexpected order response: {str(accepted)[:300]}")
    out = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json"))
    out.write_text(json.dumps(
        {"handle": handle, "order": accepted["order"], "receipt": accepted["receipt"]},
        indent=2) + "\n")
    print(f"bind receipt written to {out} for @{handle} nonce={nonce}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
