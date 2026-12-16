"""Download Binance USDⓈ-M 2h klines into backtest/data/ as CSV (cached).

The pair universe and lookback come from the live config, so the backtest runs on
exactly the symbols the bot trades. Re-running is free: an existing CSV with a
complete window is reused.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://fapi.binance.com/fapi/v1/klines"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")

INTERVAL = os.environ.get("BT_INTERVAL", "2h")
_UNITS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000}
_AMT, _UNIT = int(INTERVAL[:-1]), _UNITS[INTERVAL[-1]]
BAR_MS = _AMT * _UNIT


def symbol_of(pair: str) -> str:
    """'BTC/USDT:USDT' -> 'BTCUSDT'."""
    return pair.split("/")[0] + pair.split("/")[1].split(":")[0]


def load_pairs(config_path: str) -> list[str]:
    import yaml

    with open(config_path) as fh:
        cfg = yaml.safe_load(fh)
    for pl in cfg.get("pairlists", []):
        if pl.get("pairs"):
            return list(pl["pairs"])
    raise SystemExit("no StaticPairList pairs in config")


def fetch_klines(symbol: str, start_ms: int, end_ms: int) -> list[list]:
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        query = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "interval": INTERVAL,
                "startTime": cursor,
                "endTime": end_ms,
                "limit": 1500,
            }
        )
        url = f"{BASE}?{query}"
        for attempt in range(5):
            try:
                with urllib.request.urlopen(url, timeout=20) as resp:
                    batch = json.load(resp)
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (418, 429):
                    time.sleep(5 * (attempt + 1))
                    continue
                if exc.code == 400:
                    # Symbol not listed yet for this window: no data to fetch.
                    return rows
                raise
            except Exception:
                time.sleep(2 * (attempt + 1))
        else:
            raise SystemExit(f"failed to fetch {symbol} after retries")

        if not batch:
            break
        rows.extend(batch)
        nxt = int(batch[-1][0]) + BAR_MS
        if nxt <= cursor:
            break
        cursor = nxt
        time.sleep(0.12)
    # de-duplicate on open time, keep chronological
    seen, out = set(), []
    for r in rows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        out.append(r)
    return out


def write_csv(path: str, rows: list[list]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for r in rows:
            w.writerow([int(r[0]), r[1], r[2], r[3], r[4], r[5]])
    os.replace(tmp, path)


def main() -> None:
    config_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(HERE), "config.yaml"
    )
    days = int(os.environ.get("BT_DAYS", "730"))
    end_ms = int(time.time() * 1000)
    end_ms -= end_ms % BAR_MS
    start_ms = end_ms - days * 24 * 60 * 60 * 1000
    start_ms -= start_ms % BAR_MS

    pairs = load_pairs(config_path)
    print(f"{len(pairs)} pairs | {INTERVAL} | {days}d | "
          f"{time.strftime('%Y-%m-%d', time.gmtime(start_ms/1000))} -> "
          f"{time.strftime('%Y-%m-%d', time.gmtime(end_ms/1000))}")

    manifest = {"interval": INTERVAL, "start_ms": start_ms, "end_ms": end_ms, "pairs": {}}
    for i, pair in enumerate(pairs, 1):
        sym = symbol_of(pair)
        path = os.path.join(DATA_DIR, f"{sym}_{INTERVAL}.csv")
        expected = (end_ms - start_ms) // BAR_MS
        if os.path.exists(path):
            with open(path) as fh:
                have = sum(1 for _ in fh) - 1
            if have >= expected * 0.98:
                manifest["pairs"][pair] = {"symbol": sym, "bars": have, "cached": True}
                print(f"[{i:2d}/{len(pairs)}] {sym:12s} cached  {have:5d} bars")
                continue
        rows = fetch_klines(sym, start_ms, end_ms)
        if not rows:
            print(f"[{i:2d}/{len(pairs)}] {sym:12s} NO DATA (not listed in window)")
            manifest["pairs"][pair] = {"symbol": sym, "bars": 0, "cached": False}
            continue
        write_csv(path, rows)
        first = time.strftime("%Y-%m-%d", time.gmtime(rows[0][0] / 1000))
        manifest["pairs"][pair] = {
            "symbol": sym, "bars": len(rows), "cached": False, "first": first,
        }
        print(f"[{i:2d}/{len(pairs)}] {sym:12s} fetched {len(rows):5d} bars from {first}")

    with open(os.path.join(DATA_DIR, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1)
    print("manifest written")


if __name__ == "__main__":
    main()