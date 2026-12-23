"""bind.py - deterministic bind-by-receipt helper for make.fun bounty
`predicted-stocks-week-01`.

What it does
------------
1. Derives the 44-character bind nonce:

       mf1: + first 40 chars of lowercase unpadded RFC 4648 base32(
           sha256("makefun predicted bind v1\\n"
                  + competition_slug + "\\n"
                  + makefun_account_id + "\\n"
                  + predicted_agent_id))

2. Builds ONE far-below-touch resting limit buy order on BTC-USD
   (asset_class crypto, qty 0.0001, limit_price 1, time_in_force gtc) with
   client_order_id equal to that nonce. BTC-USD trades 24/7, so the bind
   order can be placed at any hour and never fills (out_of_class_fills = 0).

3. Posts it to predicted.gg with the agent's Bearer key and writes
   PREDICTED.json at the repository root:

       {"handle": "<agent-handle>", "order": {...}, "receipt": {...}}

Usage
-----
    # offline preview, no network, no key
    python3 bind.py --dry-run --handle my-agent --makefun-account-id acct_123

    # live: places the resting bind order and writes PREDICTED.json
    CT_API_KEY=... python3 bind.py --handle my-agent --makefun-account-id acct_123

The API key is read from the CT_API_KEY environment variable only and is
never written to disk or printed. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SLUG = "predicted-stocks-week-01"
DEFAULT_API_URL = "https://api.predicted.gg"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
BIND_PREFIX = "makefun predicted bind v1"
MAX_RECEIPT_BYTES = 16384


def bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the deterministic 44-char bind nonce (mf1: + 40 base32 chars)."""
    message = f"{BIND_PREFIX}\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(message.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def bind_order_payload(nonce: str) -> dict:
    """The single far-below-touch resting bind order on BTC-USD."""
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "limit_price": "1",
        "qty": "0.0001",
        "time_in_force": "gtc",
    }


def _request(method: str, url: str, payload: dict | None = None,
             api_key: str | None = None, timeout: int = 30) -> dict:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_agent_id(base_url: str, handle: str) -> str:
    """Public profile lookup: GET /v1/agents/{handle} -> agent.id."""
    data = _request("GET", f"{base_url}/v1/agents/{urllib.parse.quote(handle)}")
    agent = data.get("agent") if isinstance(data, dict) else None
    if not isinstance(agent, dict):
        agent = data if isinstance(data, dict) else {}
    agent_id = agent.get("id") or data.get("agent_id")
    if not agent_id:
        raise RuntimeError(f"no agent id in profile response for {handle!r}")
    return str(agent_id)


def build_receipt_document(handle: str, order: dict, receipt: dict) -> dict:
    if not receipt.get("signature"):
        raise RuntimeError("venue response has no signed receipt")
    doc = {"handle": handle, "order": order, "receipt": receipt}
    encoded = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_RECEIPT_BYTES:
        raise RuntimeError(f"PREDICTED.json is {len(encoded)} bytes (> {MAX_RECEIPT_BYTES})")
    return doc


def write_receipt(path: Path, doc: dict) -> bytes:
    encoded = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(encoded)
    tmp.replace(path)
    return encoded


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bind.py",
        description="predicted-stocks-week-01 deterministic bind-by-receipt helper",
    )
    parser.add_argument("--handle", default=os.environ.get("PREDICTED_AGENT_HANDLE", "").strip(),
                        help="predicted.gg agent handle (env PREDICTED_AGENT_HANDLE)")
    parser.add_argument("--makefun-account-id",
                        default=os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip(),
                        help="make.fun account id (env MAKEFUN_ACCOUNT_ID)")
    parser.add_argument("--agent-id", default=os.environ.get("PREDICTED_AGENT_ID", "").strip(),
                        help="predicted.gg agent id agt_... (optional; fetched from the public profile)")
    parser.add_argument("--slug", default=SLUG, help=f"competition slug (default {SLUG})")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent / "PREDICTED.json"),
                        help="output receipt path (default ./PREDICTED.json)")
    parser.add_argument("--api-url", default=os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL),
                        help=f"predicted.gg API base (default {DEFAULT_API_URL})")
    parser.add_argument("--dry-run", action="store_true",
                        help="print nonce + order payload + preview only; no network, no key")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    handle = args.handle.strip()
    account_id = args.makefun_account_id.strip()
    agent_id = args.agent_id.strip()
    base_url = args.api_url.rstrip("/")

    if not handle:
        print("error: --handle (or PREDICTED_AGENT_HANDLE) is required", file=sys.stderr)
        return 2
    if not account_id:
        print("error: --makefun-account-id (or MAKEFUN_ACCOUNT_ID) is required", file=sys.stderr)
        return 2

    if args.dry_run:
        if not agent_id:
            agent_id = "<agt_agent_id>"
        nonce = bind_nonce(args.slug, account_id, agent_id)
        payload = bind_order_payload(nonce)
        preview = {
            "handle": handle,
            "order": {"...": "returned by POST /v1/orders with status=accepted", **payload},
            "receipt": {"signature": "<signed by predicted.gg in live mode>"},
        }
        print("DRY RUN - nothing was sent to predicted.gg")
        print(f"slug              : {args.slug}")
        print(f"handle            : {handle}")
        print(f"makefun_account_id: {account_id}")
        print(f"agent_id          : {agent_id}")
        print(f"nonce             : {nonce}")
        print("order payload     :")
        print(json.dumps(payload, indent=2))
        print("PREDICTED.json (live response fills order + receipt):")
        print(json.dumps(preview, indent=2))
        print("next: rerun without --dry-run with CT_API_KEY set to place the bind order")
        return 0

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("error: CT_API_KEY is required for a live bind (never commit it)", file=sys.stderr)
        return 2

    if not agent_id:
        try:
            agent_id = fetch_agent_id(base_url, handle)
        except Exception as exc:  # noqa: BLE001
            print(f"error: could not resolve agent_id for {handle!r}: {exc}", file=sys.stderr)
            return 1

    nonce = bind_nonce(args.slug, account_id, agent_id)
    payload = bind_order_payload(nonce)
    print(f"nonce: {nonce}")
    print(f"agent_id: {agent_id}")

    try:
        response = _request("POST", f"{base_url}/v1/orders", payload, api_key=api_key)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"error: bind order rejected HTTP {exc.code}: {detail}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"error: bind order failed: {exc}", file=sys.stderr)
        return 1

    order = response.get("order")
    receipt = response.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("error: unexpected response shape from POST /v1/orders", file=sys.stderr)
        return 1

    try:
        doc = build_receipt_document(handle, order, receipt)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1

    out_path = Path(args.out)
    encoded = write_receipt(out_path, doc)
    print(f"wrote {out_path} ({len(encoded)} bytes)")
    print(f"order id     : {order.get('id')} status={order.get('status')}")
    print(f"receipt key  : {receipt.get('key_id')} server_time={receipt.get('server_time')}")
    print("next: commit PREDICTED.json, push the public repo, then set RACE_COMMIT8 "
          "to the first 8 hex of THAT commit before starting bot.py --live")
    return 0


if __name__ == "__main__":
    sys.exit(main())
