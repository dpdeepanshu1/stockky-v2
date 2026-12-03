"""kira_push.py - E738: signed copy of an alert to the KIRA assistant's webhook. Alert text only; nothing comes back that Stockky acts on.

Signature: HMAC-SHA256 over f"{timestamp}.{body}", headers x-kira-timestamp / x-kira-signature. KIRA rejects old or repeated requests.
Env (read at call time): KIRA_HOOK_URL (https only), STOCK_WEBHOOK_SECRET. Either blank = off. One attempt, never raises.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.request

logger = logging.getLogger("kira-push")

MAX_MESSAGE_CHARS = 3000      # KIRA refuses a body over 8000 characters


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def push_to_kira(event: dict) -> bool:
    """event: {"type","title","message","as_of", optional "symbol"}. True only on HTTP 200."""
    url = (os.getenv("KIRA_HOOK_URL") or "").strip()
    secret = (os.getenv("STOCK_WEBHOOK_SECRET") or "").strip()
    if not url or not secret:
        return False
    if not url.startswith("https://"):
        logger.warning("kira_push: KIRA_HOOK_URL must start with https:// - not sent")
        return False
    try:
        payload = dict(event)
        payload["message"] = str(payload.get("message") or "")[:MAX_MESSAGE_CHARS]
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ts = str(int(time.time()))
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "content-type": "application/json", "user-agent": "stockky-kira-push",
            "x-kira-timestamp": ts, "x-kira-signature": sign(secret, ts, body)})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("kira_push: not delivered (%s)", type(e).__name__)
        return False
