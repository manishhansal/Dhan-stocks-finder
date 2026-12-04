"""Live WebSocket connection test — run manually with: python3 tests/test_ws_live.py"""
import asyncio
import json
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    env = {}
    path = ROOT / ".env"
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip("\"'")
    return env


async def _run_ws_connection(client_id: str, access_token: str, timeout_s: float = 8.0):
    """Connect to Dhan WebSocket, subscribe NIFTY, wait for packets."""
    import ssl
    import websockets

    # Use certifi's CA bundle (required on macOS Python installs from python.org)
    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ssl_ctx = ssl.create_default_context()

    url = (
        f"wss://api-feed.dhan.co"
        f"?version=2&token={access_token}&clientId={client_id}&authType=2"
    )
    print(f"Connecting to Dhan WebSocket feed...")
    results = {
        "connected": False,
        "packets": 0,
        "error": None,
        "data": {},
    }
    try:
        async with websockets.connect(url, open_timeout=8, ssl=ssl_ctx) as ws:
            results["connected"] = True
            print("  Connection established.")

            # Subscribe NIFTY (IDX_I:13), BANKNIFTY (IDX_I:25), RELIANCE FUT (NSE_FNO:59097)
            sub = {
                "RequestCode": 21,
                "InstrumentCount": 3,
                "InstrumentList": [
                    {"ExchangeSegment": "IDX_I",    "SecurityId": "13"},
                    {"ExchangeSegment": "IDX_I",    "SecurityId": "25"},
                    {"ExchangeSegment": "NSE_FNO",  "SecurityId": "59097"},
                ],
            }
            await ws.send(json.dumps(sub))
            print("  Subscription sent. Waiting for packets...")

            deadline = asyncio.get_event_loop().time() + timeout_s
            while asyncio.get_event_loop().time() < deadline:
                try:
                    pkt = await asyncio.wait_for(ws.recv(), timeout=2.0)
                except asyncio.TimeoutError:
                    print("  No packet in 2s (market may be closed)")
                    break

                if isinstance(pkt, bytes):
                    results["packets"] += 1
                    first = struct.unpack('<B', pkt[:1])[0]
                    type_name = {2: "Ticker", 4: "Quote", 8: "Full", 50: "Disconnect"}.get(first, f"type={first}")
                    if first == 8 and len(pkt) >= 162:
                        _, _, exch, sid, ltp, _, ltt, avg, vol, sell, buy, oi, _, _, op, cl, hi, lo, _ = struct.unpack('<BHBIfHIfIIIIIIffff100s', pkt[:162])
                        seg = {0: "IDX_I", 2: "NSE_FNO"}.get(exch, str(exch))
                        results["data"][f"{seg}:{sid}"] = {"ltp": ltp, "oi": oi, "vol": vol}
                        print(f"  [{type_name}] {seg}:{sid}  LTP={ltp:.2f}  OI={oi:,}  vol={vol:,}")
                    elif first == 4 and len(pkt) >= 50:
                        _, _, exch, sid, ltp, _, ltt, avg, vol, sell, buy, op, cl, hi, lo = struct.unpack('<BHBIfHIfIIIffff', pkt[:50])
                        seg = {0: "IDX_I", 2: "NSE_FNO"}.get(exch, str(exch))
                        results["data"][f"{seg}:{sid}"] = {"ltp": ltp, "vol": vol}
                        print(f"  [{type_name}] {seg}:{sid}  LTP={ltp:.2f}  vol={vol:,}")
                    else:
                        print(f"  [{type_name}] {len(pkt)} bytes")

                    if results["packets"] >= 5:
                        print(f"  Got {results['packets']} packets — stopping.")
                        break
                else:
                    print(f"  Text frame: {pkt[:80]}")

    except Exception as e:
        results["error"] = f"{type(e).__name__}: {e}"
        print(f"  Error: {results['error']}")

    return results


def main():
    env = load_env()
    cid = env.get("DHAN_CLIENT_ID", "")
    tok = env.get("DHAN_ACCESS_TOKEN", "")
    if not cid or not tok:
        print("DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN missing in .env", file=sys.stderr)
        sys.exit(1)

    r = asyncio.run(_run_ws_connection(cid, tok, timeout_s=10.0))
    print()
    print("=" * 50)
    print(f"Connected:   {r['connected']}")
    print(f"Packets:     {r['packets']}")
    print(f"Instruments: {len(r['data'])}")
    if r["error"]:
        print(f"Error:       {r['error']}")
    if r["data"]:
        print("Live quotes received:")
        for k, v in r["data"].items():
            print(f"  {k}  {v}")
    print("=" * 50)
    return 0 if r["connected"] else 1


if __name__ == "__main__":
    sys.exit(main())
