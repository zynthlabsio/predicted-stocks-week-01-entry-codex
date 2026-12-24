"""Live US equities bot for make.fun predicted-stocks-week-01 (Python 3.13, stdlib only).

Zynth Momentum: trend-following MA(4/12) crossover on SPY/AAPL/NVDA, max 15% of
equity per symbol, market orders, time_in_force=day, every race order tagged
"mf1.<commit8>.<n>".

Price feed: Yahoo Finance chart API (query1, query2 fallback). predicted.gg serves
no market quotes, so the bot fetches its own prices and seeds its MA history with
the last 12 daily closes at startup. Trading only happens while Yahoo reports
marketState REGULAR for the symbol's exchange, so no orders are attempted outside
regular NYSE hours (stock market orders are rejected 422 session_closed then).

Order counter `n` persists in BOT_STATE_FILE (outside the repo) so a restart never
reuses a client_order_id.

Required environment variables (never commit keys):
  CT_API_KEY        API key for the bound predicted.gg agent
  RACE_COMMIT8      First 8 hex chars of the submitted git commit SHA
Optional:
  TRADE_SYMBOLS     Comma-separated symbols (default "SPY,AAPL,NVDA")
  POLL_INTERVAL_SEC Seconds between ticks (default "300")
  MAX_POSITION_FRAC Max equity fraction per symbol (default "0.15")
  BOT_STATE_FILE    Path to the persisted order-counter file
  ONCE              Set to "1" to run one cycle and exit
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
ASSET_CLASS = "stock"
TIME_IN_FORCE = "day"
YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def yahoo_chart(symbol: str, range_: str, interval: str) -> dict[str, Any]:
    """Fetch one Yahoo chart document, trying query1 then query2."""
    last_exc: Exception | None = None
    for host in YAHOO_HOSTS:
        url = f"https://{host}/v8/finance/chart/{symbol}?range={range_}&interval={interval}"
        req = Request(url, method="GET", headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        try:
            with urlopen(req, timeout=15) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            results = doc.get("chart", {}).get("result") or []
            if results:
                return results[0]
            raise RuntimeError(f"Yahoo chart empty for {symbol}")
        except (HTTPError, URLError, RuntimeError, ValueError) as exc:
            last_exc = exc
    raise RuntimeError(f"Yahoo chart failed for {symbol}: {last_exc}")


def fetch_daily_closes(symbol: str, count: int = 12) -> list[float]:
    doc = yahoo_chart(symbol, "1mo", "1d")
    closes = [c for c in (doc.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
    vals = [float(c) for c in closes if math.isfinite(float(c)) and float(c) > 0.0]
    return vals[-count:]


def fetch_live_price(symbol: str) -> tuple[float | None, str]:
    """Return (latest price, marketState) for a symbol from Yahoo intraday data."""
    doc = yahoo_chart(symbol, "1d", "1m")
    meta = doc.get("meta", {})
    state = str(meta.get("marketState", "")).upper()
    closes = [c for c in (doc.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
    price = None
    if closes:
        price = float(closes[-1])
    elif meta.get("regularMarketPrice") is not None:
        price = float(meta["regularMarketPrice"])
    if price is not None and (not math.isfinite(price) or price <= 0.0):
        price = None
    return price, state


def compute_signal(closes: list[float]) -> int:
    if len(closes) < 12:
        return 0
    fast = sum(closes[-4:]) / 4.0
    slow = sum(closes[-12:]) / 12.0
    if slow <= 0.0:
        return 0
    diff = (fast - slow) / slow
    if diff > 0.004:
        return 1
    if diff < -0.004:
        return -1
    return 0


@dataclass
class PositionInfo:
    qty: float = 0.0
    mark_price: float | None = None


@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    max_pos_frac: float
    state_path: Path
    seq: int = 0
    history: dict[str, deque[float]] = field(default_factory=dict)

    def save_seq(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"seq": self.seq}) + "\n", encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            print(f"warning: could not persist order counter: {exc}", file=sys.stderr)

    def load_seq(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.seq = int(data.get("seq", 0))
        except (OSError, ValueError, TypeError):
            self.seq = 0


def run_step(state: BotState) -> None:
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")

    pos_list = api_json(state.base_url, state.api_key, "/v1/positions")
    positions: dict[str, PositionInfo] = {}
    for item in pos_list.get("items", []):
        sym = str(item["symbol"])
        raw_mark = item.get("mark_price")
        mark_val = float(raw_mark) if raw_mark is not None else None
        positions[sym] = PositionInfo(qty=float(item.get("qty") or 0.0), mark_price=mark_val)

    for symbol in state.symbols:
        pos = positions.get(symbol, PositionInfo())
        try:
            price, market_state = fetch_live_price(symbol)
        except RuntimeError as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] price feed failed for {symbol}: {exc}", file=sys.stderr)
            continue
        if price is None:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] no live price for {symbol}", file=sys.stderr)
            continue
        if market_state != "REGULAR":
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} market {market_state or 'unknown'} — no trading (price {price:.2f})")
            continue

        buf = state.history.setdefault(symbol, deque(maxlen=32))
        buf.append(price)
        signal = compute_signal(list(buf))

        current_value = pos.qty * price
        target_notional = (equity * state.max_pos_frac) if signal > 0 else 0.0
        delta_notional = target_notional - current_value
        if abs(delta_notional) < equity * 0.01:
            continue

        state.seq += 1
        state.save_seq()
        client_order_id = f"mf1.{state.commit8}.{state.seq}"
        if delta_notional > 0.0:
            order_request: dict[str, Any] = {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "buy",
                "type": "market",
                "notional": f"{delta_notional:.2f}",
                "time_in_force": TIME_IN_FORCE,
            }
            size_desc = f"${order_request['notional']}"
        else:
            sell_qty = min(pos.qty, abs(delta_notional) / price)
            if sell_qty <= 0.0:
                continue
            order_request = {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "asset_class": ASSET_CLASS,
                "side": "sell",
                "type": "market",
                "qty": f"{sell_qty:.6f}",
                "time_in_force": TIME_IN_FORCE,
            }
            size_desc = order_request["qty"]

        accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_request)
        accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        accepted_receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        order_status = accepted_order.get("status", "accepted")
        order_id = accepted_receipt.get("order_id") or accepted_order.get("id") or ""
        ts = datetime.now(timezone.utc).isoformat()
        print(
            f"[{ts}] {order_request['side']} {size_desc} {symbol} @ {price:.2f} "
            f"signal={signal} id={client_order_id} order={order_id} status={order_status}"
        )


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters from your submitted commit SHA")
    symbols = [s.strip() for s in os.environ.get("TRADE_SYMBOLS", "SPY,AAPL,NVDA").split(",") if s.strip()]
    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
    max_pos_frac = min(0.25, max(0.01, float(os.environ.get("MAX_POSITION_FRAC", "0.15"))))
    state_path = Path(
        os.environ.get("BOT_STATE_FILE", str(Path.home() / ".config" / "predicted" / "bot-state-predicted-stocks-week-01.json"))
    )
    run_once = os.environ.get("ONCE", "") == "1"

    state = BotState(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        max_pos_frac=max_pos_frac,
        state_path=state_path,
    )
    state.load_seq()
    print(
        f"Starting Zynth Momentum bot (asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, "
        f"symbols={','.join(symbols)}, commit8={commit8}, resume_seq={state.seq})"
    )
    for symbol in symbols:
        try:
            seed = fetch_daily_closes(symbol, 12)
            state.history[symbol] = deque(seed, maxlen=32)
            print(f"Seeded {symbol} history with {len(seed)} daily closes (last {seed[-1]:.2f})")
        except RuntimeError as exc:
            print(f"warning: could not seed {symbol} history: {exc}", file=sys.stderr)
            state.history[symbol] = deque(maxlen=32)

    while True:
        try:
            run_step(state)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
