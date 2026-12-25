"""Northstar Steady Equities - live US equities paper-trading bot for
make.fun bounty `predicted-stocks-week-01` on predicted.gg.

Design goals (five NYSE sessions, MPPM gamma = 10 scored on daily splits):
- Asset purity: US stocks/ETFs only, strict allowlist (SPY, QQQ, AAPL, MSFT,
  NVDA by default). Every order is sent with asset_class="stock" and a
  symbol that passed the allowlist; non-allowlisted or crypto symbols are
  refused before anything reaches the venue (out_of_class_fills stays 0).
- US-exchange calendar in America/New_York: regular hours 09:30-16:00 ET,
  early close 13:00 ET on Thu 2026-12-24, closed Fri 2026-12-25, weekends
  and holidays. The bot never sends an order outside those hours.
- No overnight risk: everything is flattened a few minutes before each
  close, so each scored daily split is purely intraday and no weekend gap
  can hit the gamma=10 score.
- Spread-aware limit orders: entries only when the quoted bid/ask spread is
  tight (MAX_SPREAD_BPS), and every order is a limit at the near touch with
  a one-tick buffer; no blind market orders, no crossing wide spreads.
- Small, cash-ballasted clips (15% of equity, 20% exposure ceiling, no
  leverage): one long position at a time, take-profit +0.25%, stop-loss
  -0.15% on a 5-minute VWAP / EMA dip-or-momentum signal.
- Daily loss kill-switch (DAILY_DD_PCT from the session open) and a hard
  equity floor (HARD_FLOOR_EQUITY) that halts new risk.
- Fill gate insurance: a pacing schedule of tiny SPY round trips so the
  window reaches >= 10 fills across the five sessions (>= 12 target) without
  churning. Insurance clips are ~3% of equity and live ~75 seconds.
- Tagging: every race order carries client_order_id = mf1.<commit8>.<n> with
  a persisted monotonic counter (n), reconciled with the venue on startup.

Modes:
    python3 bot.py --dry-run --once        # offline, built-in simulated tape
    python3 bot.py --dry-run --once --now 2026-12-23T15:30:00Z
    python3 bot.py --live --once           # one live step (needs CT_API_KEY)
    python3 bot.py --live                  # run until the race window ends

Standard library only (Python 3.13 sandbox target; also runs on 3.11+).
Paper money only. The API key is read from CT_API_KEY and never stored.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # POSIX only; Windows runs without the lock file
    import fcntl  # type: ignore
except Exception:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
ET = ZoneInfo("America/New_York")
UTC = timezone.utc
HERE = Path(__file__).resolve().parent

DEFAULT_API_URL = "https://api.predicted.gg"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Race window of predicted-stocks-week-01 (make.fun bounty schedule).
RACE_START_UTC = datetime(2026, 12, 23, 4, 13, tzinfo=UTC)
RACE_END_UTC = datetime(2026, 12, 30, 22, 13, tzinfo=UTC)
RACE_START_ISO = RACE_START_UTC.strftime("%Y-%m-%dT%H:%M:%SZ")
RACE_END_ISO = RACE_END_UTC.strftime("%Y-%m-%dT%H:%M:%SZ")

# Five regular NYSE sessions scored by the bounty.
SESSIONS = (
    date(2026, 12, 23),
    date(2026, 12, 24),  # early close 13:00 ET
    date(2026, 12, 28),
    date(2026, 12, 29),
    date(2026, 12, 30),
)

# 2026 NYSE full-day holidays (includes 2026-12-25; 2026-07-03 observes July 4).
HOLIDAYS = frozenset({
    date(2026, 1, 1),
    date(2026, 1, 19),
    date(2026, 2, 16),
    date(2026, 4, 3),
    date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 3),
    date(2026, 9, 7),
    date(2026, 11, 26),
    date(2026, 12, 25),
})

# NYSE early closes (13:00 ET).
EARLY_CLOSES = {
    date(2026, 11, 27): dtime(13, 0),
    date(2026, 12, 24): dtime(13, 0),
}

# Cumulative fills we want DONE by the end of each scored session.
PACE_TARGET = {
    date(2026, 12, 23): 2,
    date(2026, 12, 24): 4,
    date(2026, 12, 28): 6,
    date(2026, 12, 29): 8,
    date(2026, 12, 30): 12,
}
HARD_MIN_FILLS = 10

DEFAULT_ALLOWLIST = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA")
DEFAULT_WATCHLIST = ("SPY", "QQQ")

# Simulated clock for `--dry-run` (10:30 ET on the first session day).
DRY_NOW_UTC = datetime(2026, 12, 23, 15, 30, tzinfo=UTC)

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
COID_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d+)$")


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
def log(message: str) -> None:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# Configuration (env-overridable; tests pass a plain dict)
# --------------------------------------------------------------------------
def _env_float(env: dict, name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return float(raw)


def _env_int(env: dict, name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return int(float(raw))


def _env_tuple(env: dict, name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return tuple(s.strip().upper() for s in str(raw).split(",") if s.strip())


def load_config(env: dict | None = None) -> dict:
    env = dict(os.environ) if env is None else dict(env)
    cfg = {
        # universe
        "allowlist": _env_tuple(env, "ALLOWLIST", DEFAULT_ALLOWLIST),
        "watchlist": _env_tuple(env, "WATCHLIST", DEFAULT_WATCHLIST),
        # sizing / risk (fractions of equity)
        "clip_pct": _env_float(env, "CLIP_PCT", 0.15),
        "max_exposure_pct": _env_float(env, "MAX_EXPOSURE_PCT", 0.20),
        "max_spread_bps": _env_float(env, "MAX_SPREAD_BPS", 2.5),
        "take_profit_pct": _env_float(env, "TAKE_PROFIT_PCT", 0.0025),
        "stop_loss_pct": _env_float(env, "STOP_LOSS_PCT", 0.0015),
        "daily_dd_pct": _env_float(env, "DAILY_DD_PCT", 0.0010),
        "hard_floor_equity": _env_float(env, "HARD_FLOOR_EQUITY", 99000.0),
        "max_entries_per_day": _env_int(env, "MAX_ENTRIES_PER_DAY", 2),
        "max_losses_per_day": _env_int(env, "MAX_LOSSES_PER_DAY", 1),
        "open_grace_min": _env_int(env, "OPEN_GRACE_MIN", 15),
        "entry_cutoff_min": _env_int(env, "ENTRY_CUTOFF_MIN", 45),
        "flatten_min": _env_int(env, "FLATTEN_MIN", 4),
        "cooldown_sec": _env_int(env, "COOLDOWN_SEC", 45),
        "order_timeout_sec": _env_int(env, "ORDER_TIMEOUT_SEC", 25),
        "loop_sec": _env_int(env, "LOOP_SEC", 20),
        "window_check_sec": _env_int(env, "WINDOW_CHECK_SEC", 300),
        # fill-gate insurance
        "insurance_pct": _env_float(env, "INSURANCE_PCT", 0.03),
        "insurance_hold_sec": _env_int(env, "INSURANCE_HOLD_SEC", 75),
        "insurance_tp_pct": _env_float(env, "INSURANCE_TP_PCT", 0.0010),
        "insurance_sl_pct": _env_float(env, "INSURANCE_SL_PCT", 0.0010),
        "max_insurance_per_day": _env_int(env, "MAX_INSURANCE_PER_DAY", 1),
        "max_insurance_last_day": _env_int(env, "MAX_INSURANCE_LAST_DAY", 6),
        # signal tuning (5-minute bars)
        "dip_min": _env_float(env, "DIP_MIN", 0.0008),
        "dip_max": _env_float(env, "DIP_MAX", 0.0060),
        "mom_min": _env_float(env, "MOM_MIN", 0.0002),
        "mom_max": _env_float(env, "MOM_MAX", 0.0040),
        "crash_guard": _env_float(env, "CRASH_GUARD", 0.0060),
        "pace_targets": dict(PACE_TARGET),
        "hard_min_fills": HARD_MIN_FILLS,
        "sessions": SESSIONS,
    }
    # guard: a watch symbol must be on the allowlist
    bad = [s for s in cfg["watchlist"] if s not in cfg["allowlist"]]
    if bad:
        raise ValueError(f"WATCHLIST symbols not in ALLOWLIST: {bad}")
    for sym in cfg["allowlist"]:
        if not SYMBOL_RE.match(sym):
            raise ValueError(f"invalid symbol in ALLOWLIST: {sym!r}")
    return cfg


# --------------------------------------------------------------------------
# Calendar (America/New_York)
# --------------------------------------------------------------------------
def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def session_hours(d: date) -> tuple[datetime, datetime] | None:
    """(open, close) datetimes in ET for the US equity session on day d."""
    if not is_trading_day(d):
        return None
    open_dt = datetime.combine(d, dtime(9, 30), tzinfo=ET)
    close_dt = datetime.combine(d, EARLY_CLOSES.get(d, dtime(16, 0)), tzinfo=ET)
    return open_dt, close_dt


def flatten_deadline(d: date, cfg: dict | None = None) -> datetime | None:
    hours = session_hours(d)
    if hours is None:
        return None
    mins = int((cfg or {}).get("flatten_min", 4))
    return hours[1] - timedelta(minutes=mins)


def entry_cutoff(d: date, cfg: dict | None = None) -> datetime | None:
    hours = session_hours(d)
    if hours is None:
        return None
    mins = int((cfg or {}).get("entry_cutoff_min", 45))
    return hours[1] - timedelta(minutes=mins)


def et_date(ts: float) -> date:
    return datetime.fromtimestamp(ts, UTC).astimezone(ET).date()


# --------------------------------------------------------------------------
# Symbols, prices, spreads
# --------------------------------------------------------------------------
def is_allowed_symbol(symbol: str, allowlist) -> bool:
    return bool(symbol) and symbol in set(allowlist) and bool(SYMBOL_RE.match(symbol))


def fmt_price(price: float) -> str:
    return f"{price:.2f}"


def buy_limit_price(ask: float, tick: float = 0.01, buffer_ticks: int = 1) -> float:
    """One tick above the ask, rounded up to the tick grid (marketable limit)."""
    p = math.ceil(round(ask / tick, 6)) * tick
    return round(p + tick * buffer_ticks, 2)


def sell_limit_price(bid: float, tick: float = 0.01, buffer_ticks: int = 1) -> float:
    """One tick below the bid, rounded down to the tick grid (marketable limit)."""
    p = math.floor(round(bid / tick, 6)) * tick
    return round(p - tick * buffer_ticks, 2)


def spread_bps(bid: float, ask: float) -> float:
    mid = (bid + ask) / 2.0
    if bid <= 0 or ask <= 0 or ask < bid or mid <= 0:
        return float("inf")
    return (ask - bid) / mid * 10000.0


def spread_ok(bid: float, ask: float, max_bps: float) -> bool:
    return spread_bps(bid, ask) <= max_bps


def validate_order_payload(payload: dict, allowlist) -> None:
    """Refuse anything that could break asset-class purity or the allowlist."""
    if payload.get("asset_class") != "stock":
        raise ValueError("asset_class must be 'stock'")
    symbol = str(payload.get("symbol", ""))
    if not is_allowed_symbol(symbol, allowlist):
        raise ValueError(f"symbol not on allowlist: {symbol!r}")
    if payload.get("side") not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    if payload.get("type") != "limit":
        raise ValueError("only limit orders are allowed")
    if payload.get("time_in_force") not in ("day", "gtc"):
        raise ValueError("bad time_in_force")
    if not payload.get("client_order_id"):
        raise ValueError("client_order_id is required")


def next_client_order_id(state: dict, commit8: str) -> str:
    """Monotonic race tag mf1.<commit8>.<n>; persists n before returning."""
    if not re.fullmatch(r"[0-9a-f]{8}", commit8 or ""):
        raise ValueError("commit8 must be 8 lowercase hex chars")
    state["n"] = int(state.get("n", 0)) + 1
    return f"mf1.{commit8}.{state['n']}"


# --------------------------------------------------------------------------
# Signal: 5-minute VWAP dip / momentum clip
# --------------------------------------------------------------------------
def ema(values: list[float], period: int) -> float | None:
    if not values:
        return None
    factor = 2.0 / (period + 1.0)
    current = values[0]
    for value in values[1:]:
        current = value * factor + current * (1.0 - factor)
    return current


def compute_signal(bars: list[dict], quote: dict, prev_close: float | None,
                   cfg: dict | None = None) -> dict:
    """Return {'action': 'buy'|'none', 'score', 'reason', ...} for one symbol.

    bars: 5-minute OHLCV dicts of the CURRENT session only (oldest first).
    quote: {'bid','ask','last'}.
    """
    cfg = cfg or {}
    dip_min = float(cfg.get("dip_min", 0.0008))
    dip_max = float(cfg.get("dip_max", 0.0060))
    mom_min = float(cfg.get("mom_min", 0.0002))
    mom_max = float(cfg.get("mom_max", 0.0040))
    crash_guard = float(cfg.get("crash_guard", 0.0060))

    out = {"action": "none", "score": 0.0, "reason": "insufficient_bars",
           "vwap": 0.0, "last": 0.0, "ema9": 0.0, "ema21": 0.0,
           "ret15": 0.0, "ret30": 0.0, "dip": 0.0}
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]
    if len(closes) < 4:
        return out

    volumes = [float(b.get("v") or 0.0) for b in bars]
    typicals = [((float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0)
                if None not in (b.get("h"), b.get("l"), b.get("c")) else float(b["c"])
                for b in bars]
    total_vol = sum(volumes)
    if total_vol > 0:
        vwap = sum(t * v for t, v in zip(typicals, volumes)) / total_vol
    else:
        vwap = sum(closes) / len(closes)

    last = float(quote.get("last") or closes[-1])
    ema9 = ema(closes[-30:], 9)
    ema21 = ema(closes[-60:], 21)
    ret15 = last / closes[-4] - 1.0
    ret30 = last / closes[-7] - 1.0 if len(closes) >= 7 else last / closes[0] - 1.0
    dip = (vwap - last) / vwap if vwap > 0 else 0.0
    stable = closes[-1] >= closes[-2] or last >= closes[-1]
    out.update({"vwap": vwap, "last": last, "ema9": ema9 or 0.0,
                "ema21": ema21 or 0.0, "ret15": ret15, "ret30": ret30, "dip": dip})

    if prev_close and prev_close > 0 and last < prev_close * (1.0 - crash_guard):
        out["reason"] = "crash_guard"
        return out
    if ema9 is None or ema21 is None or ema9 <= ema21 * 0.997:
        out["reason"] = "trend_not_up"
        return out

    # 1) dip in an intact uptrend: price below VWAP, not too far, stabilizing
    if dip_min <= dip <= dip_max and stable and ret30 > -0.0025:
        out.update({"action": "buy", "score": dip, "reason": "dip"})
        return out

    # 2) momentum: above VWAP with a fresh, not-exhausted push
    if last > vwap and ema9 > ema21 and mom_min <= ret15 <= mom_max and ret30 >= mom_min:
        out.update({"action": "buy", "score": min(ret15, mom_max) * 0.9,
                    "reason": "momentum"})
        return out

    out["reason"] = "no_setup"
    return out


# --------------------------------------------------------------------------
# HTTP helpers and public quote feeds (no API keys)
# --------------------------------------------------------------------------
def http_get_bytes(url: str, timeout: int = 15, headers: dict | None = None) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    request = urllib.request.Request(url, headers=hdrs, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def http_json(method: str, url: str, payload: dict | None = None,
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


def parse_tencent_quotes(text: str) -> dict:
    """Parse Tencent US quote lines: bid/ask + last + prev_close per symbol.

    Line shape: v_usSPY="200~name~SPY.AM~last~prev_close~open~volume~...
    ~bid~bid_size~...~ask~ask_size~...~timestamp(ET)~...";
    """
    quotes: dict[str, dict] = {}
    for line in text.splitlines():
        if "=" not in line or '"' not in line:
            continue
        head, _, rest = line.partition("=")
        key = head.strip()
        if key.startswith("v_"):
            key = key[2:]  # v_usSPY -> usSPY
        if not key.startswith("us"):
            continue
        symbol = key[2:].upper()
        fields = rest.strip().strip(";").strip('"').split("~")
        if len(fields) < 35:
            continue
        try:
            last = float(fields[3])
            prev_close = float(fields[4])
            bid = float(fields[9])
            ask = float(fields[19])
        except (ValueError, IndexError):
            continue
        if bid <= 0 or ask <= 0 or last <= 0:
            continue
        quotes[symbol] = {
            "symbol": symbol, "bid": bid, "ask": ask, "last": last,
            "prev_close": prev_close, "ts": fields[30] if len(fields) > 30 else "",
            "source": "tencent",
        }
    return quotes


# Quote chain (Tyler approved 2026-12-25): Tencent endpoint rotation, then
# guarded Yahoo v7 NBBO, then the synthetic last-price fallback in
# LiveBroker.quotes. Strategy and the 2.5bp spread gate are unchanged.
TENCENT_QUOTE_ENDPOINTS = (
    ("tencent", "https://qt.gtimg.cn/q={query}"),
    ("tencent-sqt", "https://sqt.gtimg.cn/q={query}"),
    ("tencent-http", "http://qt.gtimg.cn/q={query}"),
)
YAHOO_V7_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
YAHOO_V7_MAX_MID_DEVIATION_BPS = 20.0
_YAHOO_V7_CACHE: dict = {}


def fetch_tencent_quotes(symbols: list[str], timeout: int = 6) -> dict:
    """Tencent US quotes with endpoint rotation.

    First endpoint keeps the approved 6s timeout; rotated endpoints get half
    (3s) and there is no sleep between attempts, so the worst case is
    6+3+3=12s -- inside the old 6s+1s sleep+6s retry budget (13s).
    An endpoint that answers with no parseable quotes counts as a failure
    and rotation continues.
    """
    query = ",".join(f"us{str(s).upper()}" for s in symbols)
    last_exc: Exception | None = None
    for idx, (source, template) in enumerate(TENCENT_QUOTE_ENDPOINTS):
        attempt_timeout = timeout if idx == 0 else max(2, timeout // 2)
        try:
            raw = http_get_bytes(template.format(query=query),
                                 timeout=attempt_timeout)
            quotes = parse_tencent_quotes(raw.decode("gbk", errors="replace"))
            if quotes:
                for quote in quotes.values():
                    quote["source"] = source
                return quotes
            last_exc = RuntimeError(f"{source} returned no quotes")
        except Exception as exc:  # noqa: BLE001 - rotate, then caller falls back
            last_exc = exc
    raise RuntimeError(f"tencent quotes failed on all endpoints: {last_exc}")


def _as_finite_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def yahoo_v7_rejection(item: dict) -> str | None:
    """Guardrails for Yahoo v7 NBBO; None means the quote may be used.

    Yahoo serves garbage bid/ask outside regular hours for many symbols
    (observed 2026-12-25: QQQ/NVDA mids far from last), so every check must
    pass or the symbol is dropped rather than traded on a stale touch.
    """
    bid = _as_finite_float(item.get("bid"))
    ask = _as_finite_float(item.get("ask"))
    bid_size = _as_finite_float(item.get("bidSize"))
    ask_size = _as_finite_float(item.get("askSize"))
    last = _as_finite_float(item.get("regularMarketPrice"))
    if None in (bid, ask, bid_size, ask_size, last):
        return "missing_fields"
    if bid <= 0 or ask <= 0 or last <= 0:
        return "nonpositive_price"
    if ask <= bid:
        return "ask_not_above_bid"
    if bid_size <= 0 or ask_size <= 0:
        return "zero_size"
    mid = (bid + ask) / 2.0
    if abs(mid / last - 1.0) * 10000.0 > YAHOO_V7_MAX_MID_DEVIATION_BPS:
        return "mid_deviates_from_last"
    return None


def parse_yahoo_v7_quotes(payload: dict,
                          symbols: list[str] | None = None) -> tuple[dict, dict]:
    """Return (accepted quotes, {symbol: rejection reason}) from v7 JSON."""
    wanted = {str(s).upper() for s in symbols} if symbols else None
    quotes: dict[str, dict] = {}
    rejected: dict[str, str] = {}
    result = ((payload.get("quoteResponse") or {}).get("result")) or []
    for item in result:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").upper()
        if not symbol or (wanted is not None and symbol not in wanted):
            continue
        reason = yahoo_v7_rejection(item)
        if reason is not None:
            rejected[symbol] = reason
            continue
        quotes[symbol] = {
            "symbol": symbol,
            "bid": float(item["bid"]),
            "ask": float(item["ask"]),
            "last": float(item["regularMarketPrice"]),
            "prev_close": _as_finite_float(
                item.get("regularMarketPreviousClose")) or 0.0,
            "ts": str(item.get("regularMarketTime") or ""),
            "source": "yahoo-v7",
        }
    return quotes, rejected


def _make_cookie_opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))


def _opener_get_bytes(opener, url: str, timeout: int) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"}, method="GET")
    with opener.open(request, timeout=timeout) as response:
        return response.read()


def _yahoo_v7_session(timeout: int, force_refresh: bool = False):
    """(opener, host, crumb) for Yahoo v7; cookie+crumb cached 10 minutes."""
    cached = _YAHOO_V7_CACHE.get("session")
    if (cached and not force_refresh
            and time.time() - cached[3] < 600.0):
        return cached[0], cached[1], cached[2]
    opener = _make_cookie_opener()
    try:  # fc.yahoo.com 404s but sets the cookie the crumb endpoint needs
        _opener_get_bytes(opener, "https://fc.yahoo.com", min(4, timeout))
    except Exception:  # noqa: BLE001 - cookie may already be set; try crumb
        pass
    last_exc: Exception | None = None
    for host in YAHOO_V7_HOSTS:
        try:
            crumb = _opener_get_bytes(
                opener, f"https://{host}/v1/test/getcrumb",
                timeout).decode("utf-8", errors="replace").strip()
            if crumb and "<" not in crumb:
                _YAHOO_V7_CACHE["session"] = (opener, host, crumb, time.time())
                return opener, host, crumb
            last_exc = RuntimeError(f"{host} returned an empty crumb")
        except Exception as exc:  # noqa: BLE001 - try the next host
            last_exc = exc
    raise RuntimeError(f"yahoo v7 crumb failed: {last_exc}")


def fetch_yahoo_v7_quotes(symbols: list[str], timeout: int = 6) -> dict:
    """Guarded Yahoo v7 NBBO for symbols Tencent could not quote."""
    query = ",".join(str(s).upper() for s in symbols)
    for attempt in range(2):  # second pass only after a 401/403 crumb refresh
        opener, host, crumb = _yahoo_v7_session(timeout,
                                                force_refresh=attempt > 0)
        url = (f"https://{host}/v7/finance/quote?symbols={query}"
               f"&crumb={urllib.parse.quote(crumb)}")
        try:
            raw = _opener_get_bytes(opener, url, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and attempt == 0:
                _YAHOO_V7_CACHE.pop("session", None)
                continue
            raise RuntimeError(f"yahoo v7 quote HTTP {exc.code}") from exc
        quotes, rejected = parse_yahoo_v7_quotes(
            json.loads(raw.decode("utf-8")), symbols)
        for symbol, reason in sorted(rejected.items()):
            log(f"yahoo-v7 quote rejected {symbol}: {reason}")
        return quotes
    raise RuntimeError("yahoo v7 quote failed after crumb refresh")


def fetch_yahoo_bars(symbol: str, interval: str = "5m", timeout: int = 20) -> dict:
    last_exc: Exception | None = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = (f"https://{host}/v8/finance/chart/"
               f"{urllib.parse.quote(symbol)}?interval={interval}&range=1d&includePrePost=false")
        try:
            data = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8"))
            result = data["chart"]["result"][0]
            meta = result.get("meta") or {}
            stamps = result.get("timestamp") or []
            quotes = (result.get("indicators", {}).get("quote") or [{}])[0]
            bars = []
            for i, ts in enumerate(stamps):
                try:
                    o = quotes["open"][i]
                    h = quotes["high"][i]
                    l = quotes["low"][i]
                    c = quotes["close"][i]
                    v = quotes["volume"][i]
                except (KeyError, IndexError):
                    continue
                if None in (o, h, l, c):
                    continue
                bars.append({"t": int(ts), "o": float(o), "h": float(h), "l": float(l),
                             "c": float(c), "v": float(v or 0.0)})
            return {"symbol": symbol, "meta": meta, "bars": bars}
        except Exception as exc:  # noqa: BLE001 - try the next host
            last_exc = exc
            time.sleep(1.0)
    raise RuntimeError(f"yahoo bars failed for {symbol}: {last_exc}")


def tencent_minutes_to_bars(rows: list[str], date_str: str) -> list[dict]:
    """Turn Tencent "HHMM price cumulative_volume" minute rows into 5m bars."""
    try:
        d = date(int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8]))
    except Exception:  # noqa: BLE001
        return []
    open_dt = datetime.combine(d, dtime(9, 30), tzinfo=ET)
    buckets: dict[int, dict] = {}
    prev_cum = 0.0
    for row in rows:
        parts = str(row).split()
        if len(parts) < 2 or len(parts[0]) != 4:
            continue
        try:
            hh, mm = int(parts[0][:2]), int(parts[0][2:])
            price = float(parts[1])
            cum = float(parts[2]) if len(parts) > 2 else 0.0
        except ValueError:
            continue
        if price <= 0:
            continue
        mins = hh * 60 + mm - (9 * 60 + 30)
        if mins < 0:
            continue
        b = mins // 5
        vol = max(0.0, cum - prev_cum)
        prev_cum = max(prev_cum, cum)
        cur = buckets.get(b)
        if cur is None:
            buckets[b] = {"t": int((open_dt + timedelta(minutes=5 * b)).timestamp()),
                          "o": price, "h": price, "l": price, "c": price, "v": vol}
        else:
            cur["h"] = max(cur["h"], price)
            cur["l"] = min(cur["l"], price)
            cur["c"] = price
            cur["v"] += vol
    return [buckets[k] for k in sorted(buckets)]


def fetch_tencent_minute_bars(symbol: str, timeout: int = 15) -> list[dict]:
    """Fallback 5m bars built from Tencent US minute ticks (no key)."""
    sym = str(symbol).upper()
    url = f"https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=us{sym}"
    data = json.loads(http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace"))
    node = (data.get("data") or {}).get(f"us{sym}") or {}
    inner = node.get("data") or {}
    return tencent_minutes_to_bars(inner.get("data") or [], str(inner.get("date") or ""))


def yahoo_fallback_quote(symbol: str, bars_payload: dict) -> dict | None:
    """Last price only (no NBBO): wide synthetic spread blocks new entries."""
    meta = bars_payload.get("meta") or {}
    last = float(meta.get("regularMarketPrice") or 0.0)
    if last <= 0:
        return None
    prev = float(meta.get("previousClose") or bars_payload.get("prev_close") or 0.0)
    return {"symbol": symbol, "bid": round(last * 0.999, 2),
            "ask": round(last * 1.001, 2), "last": last, "prev_close": prev,
            "ts": "", "source": "yahoo-fallback", "estimated": True}


def parse_items(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "orders", "positions"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def default_state() -> dict:
    return {
        "version": 1,
        "n": 0,
        "day": None,
        "day_open_equity": None,
        "day_high_equity": None,
        "day_halted": False,
        "day_losses": 0,
        "day_insurance": 0,
        "day_entries": 0,
        "day_fills": 0,
        "halted": False,
        "total_fills": 0,
        "window_fills": 0,
        "orders_accepted": 0,
        "tagged_orders": 0,
        "out_of_class_fills": 0,
        "last_window_check": 0.0,
        "last_order_at": 0.0,
        "last_roundtrip_at": 0.0,
        "pending": None,
        "entry": None,
    }


def state_path() -> Path:
    raw = os.environ.get("BOT_STATE", "").strip()
    return Path(raw) if raw else HERE / "state.json"


def load_state(path: Path | None = None) -> dict:
    path = path or state_path()
    if path.is_file():
        try:
            state = default_state()
            state.update(json.loads(path.read_text(encoding="utf-8")))
            return state
        except Exception as exc:  # noqa: BLE001
            backup = path.with_suffix(f".corrupt-{int(time.time())}.json")
            try:
                path.replace(backup)
            except OSError:
                pass
            log(f"state corrupt ({exc}); backed up to {backup}, rebuilding")
    return default_state()


def save_state(state: dict, path: Path | None = None) -> None:
    path = path or state_path()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _persist_state(state: dict, cfg: dict | None) -> None:
    """Save to state.json unless the caller runs in-memory (dry-run/tests)."""
    if cfg is None or cfg.get("persist", True):
        save_state(state)


def load_config_file() -> dict:
    raw = os.environ.get("BOT_CONFIG", "").strip()
    path = Path(raw) if raw else HERE / "config.json"
    out = {"halt": False}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out.update(data)
        except Exception as exc:  # noqa: BLE001
            log(f"config unreadable, using defaults: {exc}")
    return out


# --------------------------------------------------------------------------
# Brokers
# --------------------------------------------------------------------------
class LiveBroker:
    """predicted.gg HTTP API plus public quote feeds. Requires CT_API_KEY."""

    def __init__(self, api_key: str, handle: str, base_url: str | None = None):
        self.api_key = api_key
        self.handle = handle
        self.base = (base_url or os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL)).rstrip("/")
        self._bars_cache: dict[str, tuple[float, list[dict]]] = {}

    def _venue(self, method: str, path: str, payload: dict | None = None) -> dict:
        for attempt in range(2):
            try:
                return http_json(method, self.base + path, payload, api_key=self.api_key)
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503) and attempt == 0:
                    retry = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        wait = min(max(float(retry), 1.0), 15.0)
                    except (TypeError, ValueError):
                        wait = 5.0
                    time.sleep(wait)
                    continue
                raise
        raise RuntimeError("unreachable")

    # -- account ----------------------------------------------------------
    def account(self) -> dict:
        acct = self._venue("GET", "/v1/account")
        if acct.get("equity") is None:
            raise RuntimeError("account response has no equity; refusing to trade")
        return {"equity": float(acct["equity"]), "cash": float(acct.get("cash") or 0.0),
                "raw": acct}

    def positions(self) -> dict:
        out: dict[str, dict] = {}
        for item in parse_items(self._venue("GET", "/v1/positions")):
            sym = str(item.get("symbol", ""))
            try:
                qty = float(item.get("qty") or 0.0)
            except (TypeError, ValueError):
                continue
            if qty > 1e-9:
                out[sym] = {
                    "qty": qty,
                    "qty_text": str(item.get("qty")),
                    "avg_cost": float(item.get("avg_cost") or 0.0),
                    "raw": item,
                }
        return out

    # -- market data ------------------------------------------------------
    def quotes(self, symbols: list[str]) -> dict:
        # Chain: Tencent rotation -> guarded Yahoo v7 NBBO -> synthetic
        # last-price fallback (wide spread blocks new entries, exits only).
        out: dict[str, dict] = {}
        try:
            out.update(fetch_tencent_quotes(symbols))
        except Exception as exc:  # noqa: BLE001
            log(f"tencent quote chain failed: {exc}")
        missing = [s for s in symbols if s not in out]
        if missing:
            try:
                out.update(fetch_yahoo_v7_quotes(missing))
            except Exception as exc:  # noqa: BLE001
                log(f"yahoo-v7 quote fetch failed: {exc}")
        missing = [s for s in symbols if s not in out]
        for sym in missing:
            try:
                payload = fetch_yahoo_bars(sym)
                fb = yahoo_fallback_quote(sym, payload)
                if fb:
                    out[sym] = fb
            except Exception as exc:  # noqa: BLE001
                log(f"yahoo fallback quote failed for {sym}: {exc}")
        for sym in symbols:
            quote = out.get(sym)
            if quote:
                log(f"quotes {sym} source={quote.get('source')} "
                    f"spread={spread_bps(float(quote['bid']), float(quote['ask'])):.2f}bp "
                    f"bid={quote['bid']} ask={quote['ask']} last={quote['last']}")
            else:
                log(f"quotes {sym} source=none (all quote sources failed)")
        return out

    def bars(self, symbol: str) -> list[dict]:
        now = time.time()
        cached = self._bars_cache.get(symbol)
        if cached and now - cached[0] < 55.0:
            return cached[1]
        bars: list[dict] = []
        try:
            bars = fetch_yahoo_bars(symbol).get("bars", [])
        except Exception as exc:  # noqa: BLE001
            log(f"yahoo bars failed for {symbol}: {exc}; trying tencent minutes")
        if not bars:
            try:
                bars = fetch_tencent_minute_bars(symbol)
            except Exception as exc:  # noqa: BLE001
                log(f"tencent minute bars failed for {symbol}: {exc}")
        self._bars_cache[symbol] = (now, bars)
        return bars

    # -- orders -----------------------------------------------------------
    def place(self, payload: dict) -> dict:
        return self._venue("POST", "/v1/orders", payload)

    def order_by_coid(self, coid: str) -> dict | None:
        found = self._venue("GET", f"/v1/orders?client_order_id={urllib.parse.quote(coid)}")
        items = parse_items(found)
        if items:
            return items[0]
        if isinstance(found, dict) and isinstance(found.get("order"), dict):
            return found["order"]
        return None

    def cancel(self, order_id: str) -> dict:
        return self._venue("DELETE", f"/v1/orders/{urllib.parse.quote(order_id)}")

    def venue_list_orders(self) -> dict:
        return self._venue("GET", "/v1/orders?status=all&limit=500")

    # -- window gates -----------------------------------------------------
    def window(self) -> dict:
        path = (f"/v1/agents/{urllib.parse.quote(self.handle)}/window"
                f"?from={urllib.parse.quote(RACE_START_ISO)}"
                f"&to={urllib.parse.quote(RACE_END_ISO)}&class=stock")
        return self._venue("GET", path)


class DryBroker:
    """Offline deterministic broker: built-in simulated tape, instant paper fills.

    No network, no keys. Mirrors the venue's limit fill at the touch so a
    dry-run exercises the same decisions as the live loop.
    """

    def __init__(self, now_utc: datetime | None = None):
        self.now_utc = now_utc or DRY_NOW_UTC
        self.cash = 100000.0
        self._pos: dict[str, dict] = {}
        self._orders: dict[str, dict] = {}
        self._seq = 0
        self.placed: list[dict] = []
        self._fixture = self._build_fixture()

    def _build_fixture(self) -> dict:
        now_et = self.now_utc.astimezone(ET)
        d = now_et.date()
        hours = session_hours(d) or session_hours(date(2026, 12, 23))
        open_dt = hours[0]
        # 5-minute closes: rise, then a shallow dip back under VWAP while the
        # short EMA stays above the long EMA -> dip-buy setup at 10:30 ET.
        closes = [730.20, 730.80, 731.40, 731.90, 732.20, 732.00,
                  731.60, 731.20, 731.00, 730.85, 730.75, 730.65, 730.55]
        bars = []
        t = open_dt
        for i, close in enumerate(closes):
            if t > now_et:
                break
            open_ = closes[i - 1] if i > 0 else close - 0.30
            high = max(open_, close) + 0.08
            low = min(open_, close) - 0.08
            bars.append({"t": int(t.timestamp()), "o": open_, "h": high,
                         "l": low, "c": close, "v": 1_500_000.0 + i * 10_000.0})
            t = t + timedelta(minutes=5)
        last = closes[-1]
        quote = {"symbol": "SPY", "bid": round(last - 0.01, 2), "ask": round(last + 0.01, 2),
                 "last": last, "prev_close": 731.48, "ts": now_et.strftime("%Y-%m-%d %H:%M:%S"),
                 "source": "dry-run"}
        qqq_quote = {"symbol": "QQQ", "bid": 669.18, "ask": 669.20, "last": 669.19,
                     "prev_close": 677.99, "ts": quote["ts"], "source": "dry-run"}
        return {"bars": {"SPY": bars, "QQQ": []},
                "quotes": {"SPY": quote, "QQQ": qqq_quote}}

    def account(self) -> dict:
        marked = self.cash
        for sym, pos in self._pos.items():
            q = self._fixture["quotes"].get(sym)
            px = float(q["last"]) if q else float(pos["avg_cost"])
            marked += float(pos["qty"]) * px
        return {"equity": round(marked, 4), "cash": round(self.cash, 4)}

    def positions(self) -> dict:
        return {s: dict(p) for s, p in self._pos.items()}

    def quotes(self, symbols: list[str]) -> dict:
        return {s: dict(self._fixture["quotes"][s]) for s in symbols
                if s in self._fixture["quotes"]}

    def bars(self, symbol: str) -> list[dict]:
        return list(self._fixture["bars"].get(symbol, []))

    def place(self, payload: dict) -> dict:
        self.placed.append(dict(payload))
        self._seq += 1
        coid = str(payload["client_order_id"])
        sym = str(payload["symbol"])
        side = str(payload["side"])
        qty = float(payload["qty"])
        price = float(payload["limit_price"])
        filled_qty = round(qty, 4)
        order = {
            "id": f"ord_dry_{self._seq}",
            "client_order_id": coid,
            "agent_id": "agt_dryrun",
            "symbol": sym,
            "asset_class": "stock",
            "side": side,
            "type": "limit",
            "time_in_force": payload.get("time_in_force", "day"),
            "extended_hours": False,
            "status": "filled",
            "qty": payload["qty"],
            "filled_qty": f"{filled_qty:.4f}".rstrip("0").rstrip("."),
            "avg_fill_price": fmt_price(price),
            "limit_price": fmt_price(price),
            "fees": "0",
            "seq": self._seq,
            "accepted_at": self.now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_at": self.now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if side == "buy":
            cur = self._pos.get(sym)
            if cur:
                new_qty = cur["qty"] + filled_qty
                cur["avg_cost"] = (cur["avg_cost"] * cur["qty"] + price * filled_qty) / new_qty
                cur["qty"] = new_qty
                cur["qty_text"] = f"{new_qty:.4f}".rstrip("0").rstrip(".")
            else:
                self._pos[sym] = {"qty": filled_qty, "qty_text": f"{filled_qty:.4f}".rstrip("0").rstrip("."),
                                  "avg_cost": price}
            self.cash -= filled_qty * price
        else:
            cur = self._pos.get(sym)
            if cur:
                new_qty = max(0.0, cur["qty"] - filled_qty)
                if new_qty <= 1e-9:
                    self._pos.pop(sym, None)
                else:
                    cur["qty"] = new_qty
                    cur["qty_text"] = f"{new_qty:.4f}".rstrip("0").rstrip(".")
                self.cash += filled_qty * price
        self._orders[coid] = order
        return {"order": order,
                "receipt": {"client_order_id": coid, "order_id": order["id"],
                            "signature": "dryrun", "server_time": order["accepted_at"]}}

    def order_by_coid(self, coid: str) -> dict | None:
        return self._orders.get(coid)

    def cancel(self, order_id: str) -> dict:
        for o in self._orders.values():
            if o.get("id") == order_id and o.get("status") == "accepted":
                o["status"] = "cancelled"
                return {"order": o}
        return {"order": {}}


# --------------------------------------------------------------------------
# Order lifecycle
# --------------------------------------------------------------------------
def place_order(state: dict, broker, cfg: dict, symbol: str, side: str, qty_text: str,
                limit_price: float, kind: str, commit8: str, now_utc: datetime,
                reason: str = "", log_fn=log) -> bool:
    if not is_allowed_symbol(symbol, cfg["allowlist"]):
        log_fn(f"REFUSED {side} {symbol}: not on allowlist {cfg['allowlist']}")
        return False
    coid = next_client_order_id(state, commit8)
    payload = {
        "client_order_id": coid,
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "limit",
        "limit_price": fmt_price(limit_price),
        "qty": qty_text,
        "time_in_force": "day",
        "extended_hours": False,
    }
    validate_order_payload(payload, cfg["allowlist"])
    now_ts = now_utc.timestamp()
    state["pending"] = {
        "coid": coid, "symbol": symbol, "side": side, "qty_text": qty_text,
        "limit_price": float(limit_price), "kind": kind, "reason": reason,
        "placed_ts": now_ts,
    }
    state["last_order_at"] = now_ts
    _persist_state(state, cfg)  # persist n BEFORE sending: ids are never reused
    try:
        result = broker.place(payload)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        log_fn(f"order {coid} {side} {symbol} rejected HTTP {exc.code}: {detail}")
        state["pending"] = None
        _persist_state(state, cfg)
        return False
    except Exception as exc:  # noqa: BLE001
        # Idempotent client_order_id: the next confirm_pending retries the lookup.
        log_fn(f"order {coid} {side} {symbol} transport error: {exc}")
        return True
    order = result.get("order") if isinstance(result, dict) else None
    status = (order or {}).get("status")
    log_fn(f"order {coid} {side} {symbol} qty={qty_text} limit={fmt_price(float(limit_price))} "
           f"kind={kind} -> status={status}")
    confirm_pending(state, broker, cfg, now_utc, log_fn)
    return True


def apply_fill(state: dict, pending: dict, order: dict, now_utc: datetime,
               cfg: dict | None = None, log_fn=log) -> None:
    now_ts = now_utc.timestamp()
    filled = float(order.get("filled_qty") or 0.0)
    try:
        avg = float(order.get("avg_fill_price") or pending["limit_price"])
    except (TypeError, ValueError):
        avg = float(pending["limit_price"])
    state["total_fills"] = int(state.get("total_fills", 0)) + 1
    state["day_fills"] = int(state.get("day_fills", 0)) + 1
    log_fn(f"FILL {order.get('client_order_id')} {pending['side']} {pending['symbol']} "
           f"qty={order.get('filled_qty')} avg={avg:.2f} kind={pending.get('kind')} "
           f"reason={pending.get('reason') or '-'} total_fills={state['total_fills']}")
    cfg = cfg or {}
    if pending["side"] == "buy":
        if pending.get("kind") == "insurance":
            tp = float(cfg.get("insurance_tp_pct", 0.0010))
            sl = float(cfg.get("insurance_sl_pct", 0.0010))
            state["day_insurance"] = int(state.get("day_insurance", 0)) + 1
            state["last_roundtrip_at"] = now_ts
        else:
            tp = float(cfg.get("take_profit_pct", 0.0025))
            sl = float(cfg.get("stop_loss_pct", 0.0015))
            state["day_entries"] = int(state.get("day_entries", 0)) + 1
        state["entry"] = {
            "symbol": pending["symbol"], "qty": filled, "price": avg,
            "opened_ts": now_ts, "kind": pending.get("kind", "signal"),
            "tp_pct": tp, "sl_pct": sl,
        }
    else:
        reason = pending.get("reason") or ""
        if reason == "stop_loss":
            state["day_losses"] = int(state.get("day_losses", 0)) + 1
        if reason == "insurance_time_exit" or pending.get("kind") == "insurance_exit":
            state["last_roundtrip_at"] = now_ts
        state["entry"] = None
    # venue window gates refresh sooner after a fill
    state["last_window_check"] = 0.0


def confirm_pending(state: dict, broker, cfg: dict, now_utc: datetime, log_fn=log) -> None:
    pending = state.get("pending")
    if not pending:
        return
    now_ts = now_utc.timestamp()
    age = now_ts - float(pending.get("placed_ts", 0.0))
    order = None
    try:
        order = broker.order_by_coid(pending["coid"])
    except Exception as exc:  # noqa: BLE001
        log_fn(f"fill check {pending['coid']} failed: {exc}")
    if order:
        status = str(order.get("status", ""))
        filled = float(order.get("filled_qty") or 0.0)
        if filled > 0:
            apply_fill(state, pending, order, now_utc, cfg, log_fn)
            if status in ("accepted", "partially_filled") and order.get("id"):
                try:
                    broker.cancel(order["id"])
                    log_fn(f"cancel requested on remainder of {pending['coid']}")
                except Exception as exc:  # noqa: BLE001
                    log_fn(f"cancel remainder failed: {exc}")
            state["pending"] = None
            _persist_state(state, cfg)
            return
        if status in ("rejected", "cancelled", "expired"):
            log_fn(f"order {pending['coid']} ended unfilled: {status}")
            state["pending"] = None
            _persist_state(state, cfg)
            return
    if age >= float(cfg.get("order_timeout_sec", 25)):
        if order and order.get("id"):
            try:
                broker.cancel(order["id"])
            except Exception as exc:  # noqa: BLE001
                log_fn(f"cancel failed for {pending['coid']}: {exc}")
        log_fn(f"order {pending['coid']} not filled in {age:.0f}s; cancel requested, freeing slot")
        state["pending"] = None
        _persist_state(state, cfg)


def maybe_refresh_window(state: dict, broker, cfg: dict, now_utc: datetime, log_fn=log) -> None:
    if not hasattr(broker, "window"):
        return
    now_ts = now_utc.timestamp()
    if now_ts - float(state.get("last_window_check") or 0.0) < int(cfg.get("window_check_sec", 300)):
        return
    state["last_window_check"] = now_ts
    try:
        window = broker.window()
    except Exception as exc:  # noqa: BLE001
        log_fn(f"window check failed: {exc}")
        state["last_window_check"] = now_ts - max(0, int(cfg.get("window_check_sec", 300)) - 60)
        return
    gates = window.get("gates") or (window.get("window") or {}).get("gates") or {}
    if gates:
        state["window_fills"] = int(gates.get("window_fills", state.get("window_fills", 0)))
        state["orders_accepted"] = int(gates.get("orders_accepted", 0))
        state["tagged_orders"] = int(gates.get("tagged_orders", 0))
        state["out_of_class_fills"] = int(gates.get("out_of_class_fills", 0))
        log_fn(f"window gates: fills={state['window_fills']} "
               f"accepted={state['orders_accepted']} tagged={state['tagged_orders']} "
               f"out_of_class={state['out_of_class_fills']}")
    else:
        log_fn(f"window gates unparsable, keys={sorted(window.keys())[:8]}")


def reconcile_order_counter(state: dict, broker, commit8: str, log_fn=log) -> None:
    try:
        orders = parse_items(broker.venue_list_orders())
    except Exception as exc:  # noqa: BLE001
        log_fn(f"order reconcile failed: {exc}")
        return
    seen = []
    for o in orders:
        m = COID_RE.match(str(o.get("client_order_id", "")))
        if m and m.group(1) == commit8:
            seen.append(int(m.group(2)))
    if seen and max(seen) > int(state.get("n", 0)):
        log_fn(f"reconcile n {state.get('n', 0)} -> {max(seen)} from venue orders")
        state["n"] = max(seen)
        save_state(state)


# --------------------------------------------------------------------------
# Pacing: fill-gate insurance round trips
# --------------------------------------------------------------------------
def insurance_due(state: dict, now_et: datetime, today: date, fills_now: int,
                  cfg: dict, now_ts: float) -> bool:
    targets = cfg.get("pace_targets") or PACE_TARGET
    target = int(targets.get(today, 0))
    if fills_now >= target:
        return False
    hours = session_hours(today)
    if hours is None:
        return False
    _, close_dt = hours
    sessions = cfg.get("sessions") or SESSIONS
    is_last = bool(sessions) and today == sessions[-1]
    max_ins = int(cfg.get("max_insurance_last_day", 6) if is_last
                  else cfg.get("max_insurance_per_day", 1))
    if int(state.get("day_insurance", 0)) >= max_ins:
        return False
    urgent = now_et >= close_dt - timedelta(minutes=25)
    if not urgent and now_et < hours[0] + timedelta(minutes=60):
        return False
    gap = 90 if urgent else 300
    if now_ts - float(state.get("last_roundtrip_at") or 0.0) < gap:
        return False
    return True


# --------------------------------------------------------------------------
# One decision step
# --------------------------------------------------------------------------
def _session_bars(bars: list[dict], today: date, open_dt: datetime, close_dt: datetime) -> list[dict]:
    out = []
    for b in bars:
        try:
            t = datetime.fromtimestamp(int(b["t"]), UTC).astimezone(ET)
        except Exception:  # noqa: BLE001
            continue
        if t.date() == today and open_dt <= t < close_dt:
            out.append(b)
    return out


def _primary_position(positions: dict) -> tuple[str, dict] | None:
    for sym, pos in sorted(positions.items(), key=lambda kv: -float(kv[1].get("qty") or 0)):
        if float(pos.get("qty") or 0) > 1e-9:
            return sym, pos
    return None


def step(state: dict, broker, now_utc: datetime, cfg: dict, commit8: str = "00000000",
         log_fn=log) -> None:
    """Run one decision cycle: reconcile pending -> manage position -> entries."""
    now_et = now_utc.astimezone(ET)
    today = now_et.date()
    now_ts = now_utc.timestamp()

    # 1) resolve a pending order first
    confirm_pending(state, broker, cfg, now_utc, log_fn)

    # 2) account, day rollover, kill-switches
    acct = broker.account()
    equity = float(acct["equity"])
    positions = broker.positions()
    if state.get("day") != today.isoformat():
        state["day"] = today.isoformat()
        state["day_open_equity"] = equity
        state["day_high_equity"] = equity
        state["day_halted"] = False
        state["day_losses"] = 0
        state["day_insurance"] = 0
        state["day_entries"] = 0
        state["day_fills"] = 0
        log_fn(f"new day {today.isoformat()}: open_equity={equity:.2f} day counters reset")
    if state.get("day_open_equity") is None:
        state["day_open_equity"] = equity
    state["day_high_equity"] = max(float(state.get("day_high_equity") or equity), equity)

    day_open = float(state["day_open_equity"])
    day_dd = (day_open - equity) / day_open if day_open > 0 else 0.0
    if not state.get("day_halted") and day_dd >= float(cfg["daily_dd_pct"]):
        state["day_halted"] = True
        log_fn(f"DAILY KILL-SWITCH: drawdown {day_dd*100:.3f}% >= {cfg['daily_dd_pct']*100:.3f}% "
               f"(equity {equity:.2f}); flattening and no new risk today")
    if not state.get("halted") and equity <= float(cfg["hard_floor_equity"]):
        state["halted"] = True
        log_fn(f"HARD HALT: equity {equity:.2f} <= floor {cfg['hard_floor_equity']:.2f}")
    _persist_state(state, cfg)

    maybe_refresh_window(state, broker, cfg, now_utc, log_fn)
    fills_now = max(int(state.get("window_fills") or 0), int(state.get("total_fills") or 0))

    # 3) calendar / RTH guard
    hours = session_hours(today)
    if hours is None:
        log_fn(f"{today.isoformat()} is not a NYSE session (weekend/holiday); nothing to do")
        return
    open_dt, close_dt = hours
    if now_et < open_dt:
        log_fn(f"pre-market {now_et.strftime('%H:%M')} ET; session opens at 09:30 ET")
        return
    if now_et >= close_dt:
        if positions:
            log_fn("WARNING session closed while holding a position; will exit at next open")
        else:
            log_fn(f"session closed at {close_dt.strftime('%H:%M')} ET")
        return

    held = _primary_position(positions)
    if held is None and state.get("entry"):
        state["entry"] = None  # stale entry from a position that no longer exists
        _persist_state(state, cfg)

    # 4) pending order blocks new decisions (already confirmed above)
    if state.get("pending"):
        log_fn(f"waiting on pending order {state['pending']['coid']}")
        return

    # 5) manage an open position (exits always allowed, even when halted)
    if held:
        sym, pos = held
        if not state.get("entry") or state["entry"].get("symbol") != sym:
            avg = float(pos.get("avg_cost") or 0.0)
            state["entry"] = {"symbol": sym, "qty": float(pos["qty"]), "price": avg,
                              "opened_ts": now_ts, "kind": "rebuilt",
                              "tp_pct": float(cfg["take_profit_pct"]),
                              "sl_pct": float(cfg["stop_loss_pct"])}
            log_fn(f"entry rebuilt from live position {sym} qty={pos['qty']} avg={avg:.2f}")
            _persist_state(state, cfg)
        entry = state["entry"]
        if not is_allowed_symbol(sym, cfg["allowlist"]):
            log_fn(f"held symbol {sym} not on allowlist; flattening immediately")
            place_order(state, broker, cfg, sym, "sell", str(pos["qty_text"]),
                        sell_limit_price(float(pos.get("avg_cost") or 1.0)), "exit",
                        commit8, now_utc, reason="not_allowlisted", log_fn=log_fn)
            return
        quotes = broker.quotes([sym])
        q = quotes.get(sym)
        if not q:
            log_fn(f"no quote for held {sym}; cannot manage exit this cycle")
            return
        bid = float(q["bid"])
        avg = float(pos.get("avg_cost") or entry.get("price") or bid)
        pnl = (bid / avg - 1.0) if avg > 0 else 0.0
        tp = float(entry.get("tp_pct", cfg["take_profit_pct"]))
        sl = float(entry.get("sl_pct", cfg["stop_loss_pct"]))
        kind = entry.get("kind", "signal")
        reason = None
        if now_et >= (flatten_deadline(today, cfg) or close_dt):
            reason = "flatten_before_close"
        elif state.get("day_halted") or state.get("halted"):
            reason = "kill_switch"
        elif kind == "insurance" and (now_ts - float(entry.get("opened_ts") or now_ts)
                                      >= float(cfg["insurance_hold_sec"])):
            reason = "insurance_time_exit"
        elif pnl >= tp:
            reason = "take_profit"
        elif pnl <= -sl:
            reason = "stop_loss"
        else:
            bars = _session_bars(broker.bars(sym), today, open_dt, close_dt)
            closes = [float(b["c"]) for b in bars if b.get("c") is not None]
            if len(closes) >= 7:
                vols = [float(b.get("v") or 0.0) for b in bars]
                typ = [((float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0)
                       if None not in (b.get("h"), b.get("l"), b.get("c")) else float(b["c"])
                       for b in bars]
                vol_sum = sum(vols)
                vwap = (sum(t * v for t, v in zip(typ, vols)) / vol_sum) if vol_sum > 0 \
                    else sum(closes) / len(closes)
                ret15 = float(q.get("last") or closes[-1]) / closes[-4] - 1.0
                if vwap > 0 and float(q.get("last") or closes[-1]) < vwap and ret15 <= -0.0015 \
                        and pnl < 0.0005:
                    reason = "trend_exit"
        if reason:
            log_fn(f"EXIT {sym} reason={reason} bid={bid:.2f} avg={avg:.2f} pnl={pnl*100:+.3f}% "
                   f"spread_bps={spread_bps(float(q['bid']), float(q['ask'])):.2f}")
            place_order(state, broker, cfg, sym, "sell", str(pos["qty_text"]),
                        sell_limit_price(bid), "exit", commit8, now_utc,
                        reason=reason, log_fn=log_fn)
        else:
            log_fn(f"holding {sym} qty={pos['qty_text']} avg={avg:.2f} bid={bid:.2f} "
                   f"pnl={pnl*100:+.3f}% tp={tp*100:.2f}% sl={sl*100:.2f}% fills={fills_now}")
        return

    # 6) flat: decide whether to open a clip
    if state.get("halted") or state.get("day_halted") or load_config_file().get("halt"):
        log_fn("halted for today (kill-switch/config); no new entries")
        return
    if now_ts - float(state.get("last_order_at") or 0.0) < float(cfg["cooldown_sec"]):
        return
    if now_et < open_dt + timedelta(minutes=int(cfg["open_grace_min"])):
        log_fn(f"opening grace until {(open_dt + timedelta(minutes=int(cfg['open_grace_min']))).strftime('%H:%M')} ET")
        return

    watch = list(cfg["watchlist"])
    quotes = broker.quotes(watch)
    signal_cutoff = entry_cutoff(today, cfg) or close_dt
    last_insurance_minute = close_dt - timedelta(minutes=7)

    # 6a) best dip/momentum signal among watch symbols (tight spread only)
    can_signal = (now_et < signal_cutoff
                  and int(state.get("day_losses", 0)) < int(cfg["max_losses_per_day"])
                  and int(state.get("day_entries", 0)) < int(cfg["max_entries_per_day"]))
    best = None
    if can_signal:
        for sym in watch:
            q = quotes.get(sym)
            if not q:
                continue
            sbps = spread_bps(float(q["bid"]), float(q["ask"]))
            if not spread_ok(float(q["bid"]), float(q["ask"]), float(cfg["max_spread_bps"])):
                log_fn(f"{sym} spread {sbps:.2f} bps > {cfg['max_spread_bps']:.2f} bps; skip")
                continue
            bars = _session_bars(broker.bars(sym), today, open_dt, close_dt)
            sig = compute_signal(bars, q, float(q.get("prev_close") or 0.0), cfg)
            if sig["action"] == "buy":
                if best is None or sig["score"] > best["sig"]["score"]:
                    best = {"sym": sym, "q": q, "sig": sig, "sbps": sbps}
        if best:
            q = best["q"]
            equity = float(acct["equity"])
            clip = min(float(cfg["clip_pct"]), float(cfg["max_exposure_pct"])) * equity
            ask = float(q["ask"])
            qty = int(clip // ask)
            if qty >= 1:
                log_fn(f"SIGNAL {best['sig']['reason']} {best['sym']} score={best['sig']['score']:.4f} "
                       f"dip={best['sig']['dip']*100:.3f}% ret15={best['sig']['ret15']*100:+.3f}% "
                       f"vwap={best['sig']['vwap']:.2f} last={best['sig']['last']:.2f} "
                       f"spread={best['sbps']:.2f}bps qty={qty} notional={qty*ask:.0f}")
                place_order(state, broker, cfg, best["sym"], "buy", str(qty),
                            buy_limit_price(ask), "signal", commit8, now_utc,
                            reason=best["sig"]["reason"], log_fn=log_fn)
                return
    elif now_et >= signal_cutoff:
        log_fn(f"past signal cutoff {signal_cutoff.strftime('%H:%M')} ET")

    # 6b) fill-gate insurance round trip when behind the pace schedule
    if now_et < last_insurance_minute and \
            insurance_due(state, now_et, today, fills_now, cfg, now_ts):
        sym = watch[0]
        q = quotes.get(sym)
        if q and spread_ok(float(q["bid"]), float(q["ask"]), float(cfg["max_spread_bps"])):
            equity = float(acct["equity"])
            ask = float(q["ask"])
            qty = max(1, int(float(cfg["insurance_pct"]) * equity // ask))
            log_fn(f"INSURANCE round trip {sym} fills={fills_now}/"
                   f"{(cfg.get('pace_targets') or PACE_TARGET).get(today, '?')} qty={qty} "
                   f"spread={spread_bps(float(q['bid']), float(q['ask'])):.2f}bps")
            place_order(state, broker, cfg, sym, "buy", str(qty), buy_limit_price(ask),
                        "insurance", commit8, now_utc, reason="fill_gate", log_fn=log_fn)
            return
        log_fn(f"insurance due but {sym} quote/spread unavailable; will retry")

    log_fn(f"flat: no entry (fills={fills_now} day_entries={state.get('day_entries', 0)} "
           f"day_insurance={state.get('day_insurance', 0)})")


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------
def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    secret_file = os.environ.get("AGENT_SECRET_FILE", "").strip()
    if secret_file:
        return str(json.loads(Path(secret_file).read_text(encoding="utf-8"))["api_key"])
    raise RuntimeError("CT_API_KEY or AGENT_SECRET_FILE is required for --live")


def parse_iso(text: str) -> datetime:
    value = text.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def run_dry(now_utc: datetime, cfg: dict, commit8: str) -> int:
    state = default_state()
    cfg = dict(cfg, persist=False)  # in-memory only: never touches state.json
    broker = DryBroker(now_utc)
    log(f"DRY RUN (offline, simulated tape) now={now_utc.isoformat()} commit8={commit8}")
    step(state, broker, now_utc, cfg, commit8=commit8, log_fn=log)
    log(f"dry-run done: orders_placed={len(broker.placed)} state_n={state['n']} "
        f"pending={state.get('pending') is not None} entry={state.get('entry')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bot.py",
        description="Northstar Steady Equities - predicted-stocks-week-01 live stocks bot",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="offline simulated tape; no network, no keys")
    mode.add_argument("--live", action="store_true",
                      help="trade on predicted.gg (needs CT_API_KEY, RACE_COMMIT8, handle)")
    parser.add_argument("--once", action="store_true", help="run a single step and exit")
    parser.add_argument("--commit8", default=None, help="first 8 hex of the submitted commit")
    parser.add_argument("--handle", default=None, help="predicted.gg agent handle")
    parser.add_argument("--now", default=None,
                        help="ISO-8601 clock override (dry-run only), e.g. 2026-12-23T15:30:00Z")
    args = parser.parse_args(argv)

    if not args.dry_run and not args.live:
        parser.print_usage(sys.stderr)
        print("error: choose --dry-run or --live", file=sys.stderr)
        return 2

    cfg = load_config()
    commit8 = (args.commit8 or os.environ.get("RACE_COMMIT8", "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("error: RACE_COMMIT8 / --commit8 must be the 8 lowercase hex of the submitted commit",
              file=sys.stderr)
        return 2

    if args.dry_run:
        now = parse_iso(args.now) if args.now else DRY_NOW_UTC
        return run_dry(now, cfg, commit8)

    # ---- live -----------------------------------------------------------
    try:
        api_key = load_api_key()
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2
    handle = (args.handle or os.environ.get("PREDICTED_AGENT_HANDLE", "")).strip()
    if not handle:
        print("error: PREDICTED_AGENT_HANDLE / --handle is required", file=sys.stderr)
        return 2

    lock_file = None
    if fcntl is not None:
        lock_path = Path(os.environ.get("BOT_LOCK", str(HERE / "bot.lock")))
        lock_file = open(lock_path, "w")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another bot instance holds the lock; exiting")
            return 1

    state = load_state()
    broker = LiveBroker(api_key, handle)
    log(f"bot starting: handle={handle} commit8={commit8} n={state.get('n', 0)} "
        f"allowlist={cfg['allowlist']} watchlist={cfg['watchlist']}")
    reconcile_order_counter(state, broker, commit8)

    heartbeat_path = Path(os.environ.get("BOT_HEARTBEAT", str(HERE / "heartbeat")))
    if args.once:
        step(state, broker, datetime.now(UTC), cfg, commit8=commit8)
        heartbeat_path.touch()
        return 0

    failures = 0
    while datetime.now(UTC) < RACE_END_UTC + timedelta(minutes=5):
        try:
            step(state, broker, datetime.now(UTC), cfg, commit8=commit8)
            failures = 0
        except Exception as exc:  # noqa: BLE001
            failures += 1
            log(f"step failed ({failures}): {exc}")
            if failures >= 5:
                log("five consecutive failures; pausing ten minutes")
                time.sleep(600)
                failures = 0
        try:
            heartbeat_path.touch()
        except OSError:
            pass
        time.sleep(max(5, int(cfg["loop_sec"])))
    log("race window over; bot exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
