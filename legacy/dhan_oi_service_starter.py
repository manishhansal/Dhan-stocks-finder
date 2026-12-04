"""Safe starter outline for a local DhanHQ option-chain/OI service.

This intentionally does NOT place orders. Verify endpoint/schema against current
DhanHQ docs and your API entitlement before running. Keep credentials in env vars.
"""
import os
import json
import time
import requests
from typing import Any

BASE = "https://api.dhan.co/v2"
CLIENT_ID = os.getenv("DHAN_CLIENT_ID")
ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN")

if not CLIENT_ID or not ACCESS_TOKEN:
    raise SystemExit("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in your local environment.")

session = requests.Session()
session.headers.update({
    "client-id": CLIENT_ID,
    "access-token": ACCESS_TOKEN,
    "Content-Type": "application/json",
})


def expiry_list(underlying_security_id: int, underlying_segment: str) -> Any:
    """Fetch expiry list. Confirm request schema in Dhan's current API docs."""
    url = f"{BASE}/optionchain/expirylist"
    payload = {"UnderlyingScrip": underlying_security_id, "UnderlyingSeg": underlying_segment}
    response = session.post(url, json=payload, timeout=10)
    response.raise_for_status()
    return response.json()


def option_chain(underlying_security_id: int, underlying_segment: str, expiry: str) -> Any:
    """Fetch chain snapshot for selected expiry (schema per Dhan API)."""
    url = f"{BASE}/optionchain"
    payload = {
        "UnderlyingScrip": underlying_security_id,
        "UnderlyingSeg": underlying_segment,
        "Expiry": expiry,
    }
    response = session.post(url, json=payload, timeout=10)
    response.raise_for_status()
    return response.json()


def summarize_chain(chain: dict) -> dict:
    """Generic summary; inspect response structure and adapt to actual schema."""
    data = chain.get("data", {}) if isinstance(chain, dict) else {}
    oc = data.get("oc", {}) if isinstance(data, dict) else {}
    rows = []
    ce_oi = pe_oi = ce_oi_change = pe_oi_change = 0
    for strike, legs in oc.items():
        ce = legs.get("ce", {})
        pe = legs.get("pe", {})
        ce_oi += int(ce.get("oi", 0) or 0)
        pe_oi += int(pe.get("oi", 0) or 0)
        ce_oi_change += int(ce.get("oi_change", ce.get("oiChange", 0)) or 0)
        pe_oi_change += int(pe.get("oi_change", pe.get("oiChange", 0)) or 0)
        rows.append({"strike": strike, "ce": ce, "pe": pe})
    return {"ce_oi": ce_oi, "pe_oi": pe_oi,
            "ce_oi_change": ce_oi_change, "pe_oi_change": pe_oi_change,
            "strikes": rows, "raw": chain}


if __name__ == "__main__":
    # Example: replace these values with correct IDs/segment for the underlying.
    # No defaults are supplied because security IDs/segments must be verified.
    sid = int(os.environ["UNDERLYING_SECURITY_ID"])
    seg = os.environ["UNDERLYING_SEGMENT"]
    expiries = expiry_list(sid, seg)
    print(json.dumps(expiries, indent=2))
    expiry = os.environ.get("EXPIRY_DATE")
    if not expiry:
        print("Set EXPIRY_DATE after inspecting the expiry response.")
    else:
        chain = option_chain(sid, seg, expiry)
        print(json.dumps(summarize_chain(chain), indent=2))
