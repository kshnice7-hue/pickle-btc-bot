#!/usr/bin/env python3
"""Tiny smoke-test client for a deployed PickleBTCBot server.

Usage:
    BASE_URL=https://pickle-btc-bot.onrender.com python3 smoke_check.py
    # token is read from the BOT_ADMIN_TOKEN environment variable (never printed)

Set SKIP_STATUS=1 to call only /health.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE_URL = (os.environ.get("BASE_URL") or (sys.argv[1] if len(sys.argv) > 1 else "")).strip().rstrip("/")
TOKEN = os.environ.get("BOT_ADMIN_TOKEN", "").strip()


def _get(path: str, auth: bool = False) -> tuple[int, dict | None, str]:
    req = urllib.request.Request(BASE_URL + path, method="GET")
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    return status, data, body


def main() -> int:
    if not BASE_URL:
        print("BASE_URL is required")
        return 2
    code, data, raw = _get("/health")
    print(f"GET /health -> HTTP {code}")
    print(json.dumps(data, ensure_ascii=False, indent=2) if data is not None else raw[:500])
    if os.environ.get("SKIP_STATUS") == "1" or not TOKEN:
        return 0 if code == 200 else 1

    code, data, raw = _get("/status", auth=True)
    print(f"\nGET /status -> HTTP {code}")
    if data is None:
        print(raw[:500])
        return 1
    if code == 200:
        slim = {
            "ok": data.get("ok"),
            "symbol": data.get("symbol"),
            "wallet": data.get("wallet"),
            "positions": data.get("positions"),
            "open_orders": data.get("open_orders"),
            "ticker": data.get("ticker"),
            "atr": data.get("atr"),
            "manager_tracking": (data.get("manager") or {}).get("tracking"),
            "manager_last_tick_at": (data.get("manager") or {}).get("last_tick_at"),
            "manager_loop_alive": (data.get("manager") or {}).get("loop_alive"),
            "errors": data.get("errors"),
        }
        print(json.dumps(slim, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
