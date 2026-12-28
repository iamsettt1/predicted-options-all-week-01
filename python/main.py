"""Selaras Theta Desk - live bot for predicted-options-all-week-01.

Strategy (composed for this race): defined-risk short-premium iron condors on
SPY and QQQ, expiring the first Friday on/after 2027-01-08. The race scores
annualized MPPM at gamma=10 over five NYSE sessions (2026-12-28, 29, 30, 31
and 2027-01-04), which rewards steady theta and punishes variance hard, so
this bot sells a modest amount of far-out-of-the-money premium with bought
wings capping every side's loss, takes profit at 55% of entry credit, cuts a
side whose short strike is breached, and is flat by the final session's close.

Paper trading only, on predicted.gg (https://api.predicted.gg). Options only:
this bot never sends a stock/crypto/forex/prediction order (the BTC-USD bind
order is placed separately, once, and never fills). Every race order is a
single-leg US listed option (OCC symbol, whole contracts, regular session)
tagged client_order_id = mf1.<commit8>.<n> with a monotonic counter persisted
in the state file.

Environment:
  CT_API_KEY or PREDICTED_API_KEY   agent API key (never commit it)
  RACE_COMMIT8                      first 8 hex of the submitted commit;
                                    if unset/short, live orders are refused
                                    (tag prefix falls back to "dryrun00")
  DRY_RUN=1                         print intended orders, send none
  ONCE=1                            one tick and exit (else loop)
  POLL_INTERVAL_SEC                 loop sleep, default 300
  STATE_PATH                        default ./bot-state.json
  PREDICTED_API_URL / CT_API_URL    default https://api.predicted.gg
  SPY_CONTRACTS / QQQ_CONTRACTS     per-leg size overrides (default 8 / 5)
  SHORT_OFFSET_PCT                  short-strike distance, default 0.024
  TAKE_PROFIT_FRAC                  default 0.55
  MAX_LOSS_FRAC                     per-underlying max-loss cap vs equity,
                                    default 0.08
Stdlib only. Run:  CT_API_KEY=... RACE_COMMIT8=... python3 python/main.py
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

USER_AGENT = "selaras-theta-desk/1.0 predicted-options-all-week-01"
NY = ZoneInfo("America/New_York")
RACE_SESSIONS = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
                 date(2026, 12, 31), date(2027, 1, 4)]
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
UNDERLYINGS = {
    # wing width in dollars, default contracts per leg
    "SPY": {"width": 4, "contracts": 8},
    "QQQ": {"width": 5, "contracts": 5},
}


def log(event: str, **fields: Any) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    rec.update(fields)
    print(json.dumps(rec, default=str), flush=True)


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        val = float(raw) if raw else default
    except ValueError:
        return default
    return val if math.isfinite(val) else default


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


# --------------------------------------------------------------------------
# Pure helpers (unit-checked offline)
# --------------------------------------------------------------------------

def expiry_date() -> date:
    """First Friday on or after 2027-01-08 (that day is itself a Friday)."""
    d = date(2027, 1, 8)
    while d.weekday() != 4:  # Friday
        d += timedelta(days=1)
    return d


def occ_symbol(underlying: str, expiry: date, kind: str, strike: float) -> str:
    """OCC symbol, e.g. SPY270108P00580000 for the SPY 580 put expiring 2027-01-08."""
    if kind not in ("C", "P"):
        raise ValueError("kind must be C or P")
    return (f"{underlying.upper()}{expiry:%y%m%d}{kind}"
            f"{int(round(strike * 1000)):08d}")


def condor_strikes(spot: float, width: float, offset: float = 0.024) -> dict[str, int]:
    """Short strikes ~2.4% away, rounded away from spot to whole dollars."""
    short_put = math.floor(spot * (1.0 - offset))
    short_call = math.ceil(spot * (1.0 + offset))
    return {
        "short_put": int(short_put),
        "long_put": int(short_put - width),
        "short_call": int(short_call),
        "long_call": int(short_call + width),
    }


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    """Deterministic bind nonce (kept here for offline verification)."""
    import base64
    import hashlib
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


# --------------------------------------------------------------------------
# HTTP: curl first (the local proxy breaks urllib on some hosts), urllib as
# fallback for idempotent GETs only. POSTs are never blindly retried: on a
# transport error the caller reconciles via GETs before any re-place.
# --------------------------------------------------------------------------

class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:400]}")
        self.status = status
        self.body = body


class TransportError(RuntimeError):
    pass


def _curl_json(method: str, url: str, api_key: str,
               payload: dict[str, Any] | None) -> tuple[int, str]:
    args = ["curl", "-sS", "-w", "\n%{http_code}", "-X", method,
            "-H", "Accept: application/json", "-H", f"User-Agent: {USER_AGENT}"]
    if api_key:
        args += ["-H", f"Authorization: Bearer {api_key}"]
    if payload is not None:
        args += ["-H", "Content-Type: application/json", "-d", json.dumps(payload)]
    args.append(url)
    proc = subprocess.run(args, capture_output=True, text=True, timeout=40)
    out = proc.stdout.strip()
    if proc.returncode != 0 or "\n" not in out:
        raise TransportError(f"curl {method} {url}: rc={proc.returncode} {proc.stderr[:200]}")
    body, _, code = out.rpartition("\n")
    return int(code), body


def _urllib_json(method: str, url: str, api_key: str,
                 payload: dict[str, Any] | None) -> tuple[int, str]:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (URLError, OSError) as exc:
        raise TransportError(f"urllib {method} {url}: {exc}") from exc


class Api:
    def __init__(self, base_url: str, api_key: str):
        self.base = base_url.rstrip("/")
        self.key = api_key

    def call(self, method: str, path: str,
             payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base + path
        try:
            status, body = _curl_json(method, url, self.key, payload)
        except (TransportError, FileNotFoundError, subprocess.TimeoutExpired):
            if method != "GET":
                raise
            # Idempotent GET: one urllib fallback attempt.
            status, body = _urllib_json(method, url, self.key, payload)
        if status >= 400:
            raise ApiError(status, body)
        try:
            doc = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError as exc:
            raise TransportError(f"non-JSON response from {path}") from exc
        return doc if isinstance(doc, dict) else {"items": doc}

    def get(self, path: str) -> dict[str, Any]:
        return self.call("GET", path)

    def post_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("POST", "/v1/orders", payload)


def fetch_text(url: str) -> str:
    """Public feed fetch: curl first, urllib fallback. Raises on failure."""
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-L", "--connect-timeout", "5", "--max-time", "12",
             "-H", f"User-Agent: {USER_AGENT}", url],
            capture_output=True, text=True, timeout=20)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout
        raise TransportError(proc.stderr[:200])
    except (TransportError, FileNotFoundError, subprocess.TimeoutExpired):
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=10) as resp:
            return resp.read().decode("utf-8", "replace")


# --------------------------------------------------------------------------
# State (persisted JSON; monotonic order counter, condors, spot cache)
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {
            "n": 0,                    # monotonic order counter for tags
            "start_equity": None,      # first equity seen (drawdown guard)
            "condors": {},             # underlying -> condor record
            "spot_cache": {},          # underlying -> {price, ts}
            "entries_stopped": False,
            "last_tick": None,
        }
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, json.JSONDecodeError) as exc:
                log("state_load_failed", error=str(exc))

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def next_tag(self, commit8: str) -> str:
        self.data["n"] = int(self.data.get("n") or 0) + 1
        return f"mf1.{commit8}.{self.data['n']}"


# --------------------------------------------------------------------------
# Spot prices: stooq CSV first, Yahoo chart API fallback, cached in state.
# --------------------------------------------------------------------------

def spot_from_stooq() -> dict[str, float]:
    text = fetch_text("https://stooq.com/q/l/?s=spy.us,qqq.us&f=sd2t2ohlcv&h&e=csv")
    out: dict[str, float] = {}
    for line in text.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 7:
            sym = parts[0].replace(".US", "").upper()
            try:
                close = float(parts[6])
            except ValueError:
                continue
            if close > 0:
                out[sym] = close
    return out


def spot_from_yahoo(sym: str) -> float | None:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           "?interval=1m&range=1d")
    doc = json.loads(fetch_text(url))
    result = (doc.get("chart") or {}).get("result") or []
    if result:
        meta = result[0].get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price and float(price) > 0:
            return float(price)
    return None


def refresh_spot(state: State) -> dict[str, dict[str, Any]]:
    """Return {sym: {price, age_sec}} using fresh feeds, else the cache."""
    now = time.time()
    fresh: dict[str, float] = {}
    try:
        fresh.update(spot_from_stooq())
    except Exception as exc:  # noqa: BLE001 - feed failure must not kill tick
        log("spot_stooq_failed", error=str(exc)[:200])
    for sym in UNDERLYINGS:
        if sym not in fresh:
            try:
                price = spot_from_yahoo(sym)
                if price:
                    fresh[sym] = price
            except Exception as exc:  # noqa: BLE001
                log("spot_yahoo_failed", symbol=sym, error=str(exc)[:200])
    cache = state.data.setdefault("spot_cache", {})
    for sym, price in fresh.items():
        cache[sym] = {"price": price, "ts": now}
    out: dict[str, dict[str, Any]] = {}
    for sym in UNDERLYINGS:
        entry = cache.get(sym)
        if entry:
            out[sym] = {"price": float(entry["price"]),
                        "age_sec": now - float(entry["ts"])}
    return out


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

def fnum(value: Any) -> float | None:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


class Bot:
    def __init__(self) -> None:
        self.api_key = (os.environ.get("CT_API_KEY", "").strip()
                        or os.environ.get("PREDICTED_API_KEY", "").strip())
        base = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
        self.api = Api(base, self.api_key)
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.commit8_valid = bool(COMMIT8_RE.match(commit8))
        self.commit8 = commit8 if self.commit8_valid else "dryrun00"
        self.dry_run = os.environ.get("DRY_RUN", "") == "1"
        self.offset = env_float("SHORT_OFFSET_PCT", 0.024)
        self.take_profit = env_float("TAKE_PROFIT_FRAC", 0.55)
        self.max_loss_frac = env_float("MAX_LOSS_FRAC", 0.08)
        state_path = Path(os.environ.get("STATE_PATH", "").strip()
                          or "bot-state.json")
        self.state = State(state_path)
        self.actions: list[dict[str, Any]] = []

    # -- order plumbing -----------------------------------------------------
    def _place_once(self, symbol: str, side: str, qty: int, why: str) -> dict[str, Any] | None:
        """Place one tagged single-leg option market order. Returns the
        accepted order dict, or None if refused / dry-run / not allowed."""
        if self.dry_run or not self.commit8_valid:
            tag = f"mf1.{self.commit8}.{int(self.state.data.get('n') or 0) + 1}"
            self.actions.append({"dry": True, "symbol": symbol, "side": side,
                                 "qty": qty, "tag": tag, "why": why})
            log("dry_order", symbol=symbol, side=side, qty=qty, tag=tag, why=why,
                reason="DRY_RUN" if self.dry_run else "RACE_COMMIT8 unset/short")
            return None
        tag = self.state.next_tag(self.commit8)
        self.state.save()  # persist counter before sending: never reuse a tag
        payload = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": str(int(qty)),
            "time_in_force": "day",
        }
        try:
            accepted = self.api.post_order(payload)
        except ApiError as exc:
            self._last_refusal = str(exc)
            log("order_refused", symbol=symbol, side=side, qty=qty, tag=tag,
                why=why, error=str(exc)[:300])
            self.actions.append({"refused": True, "symbol": symbol, "side": side,
                                 "qty": qty, "tag": tag, "why": why})
            return None
        except TransportError as exc:
            # Never re-place blindly: reconcile against orders/positions.
            log("order_transport_error", symbol=symbol, tag=tag, error=str(exc)[:200])
            found = self._reconcile(tag)
            if found is not None:
                return found
            self.actions.append({"unknown": True, "symbol": symbol, "tag": tag,
                                 "why": why})
            return None
        order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        self._last_refusal = str(order.get("reason") or "")
        # Venue rejects asynchronously (feed_capacity etc.): poll briefly
        # for a terminal status so the capacity retry can react this tick.
        oid = order.get("id")
        if oid and not (fnum(order.get("filled_qty")) or 0) and \
                str(order.get("status", "")).lower() in \
                ("accepted", "new", "open", "pending"):
            for _ in range(3):
                time.sleep(2)
                try:
                    doc = self.api.get(f"/v1/orders/{oid}")
                except Exception:  # noqa: BLE001
                    break
                cur = doc.get("order") if isinstance(doc.get("order"), dict) else doc
                if isinstance(cur, dict) and cur.get("status"):
                    order = cur
                    self._last_refusal = str(order.get("reason") or "")
                    if str(order.get("status", "")).lower() in \
                            ("filled", "rejected", "cancelled", "expired"):
                        break
        log("order", symbol=symbol, side=side, qty=qty, tag=tag, why=why,
            status=order.get("status"), filled_qty=order.get("filled_qty"),
            avg_fill_price=order.get("avg_fill_price"), reason=order.get("reason"))
        self.actions.append({"symbol": symbol, "side": side, "qty": qty,
                             "tag": tag, "why": why,
                             "status": order.get("status"),
                             "filled_qty": order.get("filled_qty"),
                             "avg_fill_price": order.get("avg_fill_price")})
        return order

    def place(self, symbol: str, side: str, qty: int, why: str) -> dict[str, Any] | None:
        """Place qty, retrying smaller on feed_capacity/volume_cap refusals.

        The venue caps fills by feed volume, so a full-size short can be
        rejected outright; halving until it fills (then topping up the
        remainder at the size that worked) gets the leg on. Returns a
        synthetic order with total filled_qty across attempts.
        """
        if self.dry_run or not self.commit8_valid or qty <= 1:
            return self._place_once(symbol, side, qty, why)
        remaining, cap, total_filled, cost = qty, qty, 0, 0.0
        last: dict[str, Any] | None = None
        for _ in range(8):
            if remaining <= 0:
                break
            attempt = min(remaining, cap)
            self._last_refusal = ""
            order = self._place_once(symbol, side, attempt, why)
            last = order
            filled_qty = int(fnum((order or {}).get("filled_qty")) or 0)
            if filled_qty:
                total_filled += filled_qty
                remaining -= filled_qty
                price = fnum((order or {}).get("avg_fill_price"))
                if price is not None:
                    cost += price * filled_qty
            refusal = getattr(self, "_last_refusal", "").lower()
            capacity = "feed_capacity" in refusal or "volume_cap" in refusal
            if remaining <= 0:
                break
            if capacity:
                if attempt <= 1:
                    break
                cap = max(1, attempt // 2)
                log("capacity_retry_smaller", symbol=symbol, side=side,
                    attempt=attempt, filled=filled_qty, next_cap=cap,
                    remaining=remaining, why=why)
                continue
            if filled_qty and filled_qty >= attempt:
                continue  # top up remainder at the size that filled
            if order is not None and str(order.get("status", "")).lower() \
                    in ("accepted", "new", "open", "pending"):
                log("order_resting_no_retry", symbol=symbol, side=side,
                    attempt=attempt, filled=filled_qty, why=why)
                break
            break
        if last is None and total_filled == 0:
            return None
        return {"status": "filled" if remaining <= 0 else "partial",
                "filled_qty": total_filled,
                "avg_fill_price": (cost / total_filled) if total_filled else None}

    def _reconcile(self, tag: str) -> dict[str, Any] | None:
        try:
            doc = self.api.get("/v1/orders?limit=100")
        except Exception as exc:  # noqa: BLE001
            log("reconcile_failed", tag=tag, error=str(exc)[:200])
            return None
        items = doc.get("items") or doc.get("orders") or []
        for item in items:
            if isinstance(item, dict) and item.get("client_order_id") == tag:
                log("reconciled_order", tag=tag, status=item.get("status"),
                    filled_qty=item.get("filled_qty"))
                return item
        log("reconcile_not_found", tag=tag)
        return None

    @staticmethod
    def filled(order: dict[str, Any] | None, qty: int) -> bool:
        if not order:
            return False
        filled_qty = fnum(order.get("filled_qty")) or 0.0
        return filled_qty >= qty or str(order.get("status", "")).lower() == "filled"

    # -- condor entry -------------------------------------------------------
    def enter_condor(self, underlying: str, spot: float, equity: float,
                     today: date) -> None:
        cfg = UNDERLYINGS[underlying]
        width = cfg["width"]
        contracts = env_int(f"{underlying}_CONTRACTS", cfg["contracts"])
        # Cap estimated max loss (width * contracts * 100) at MAX_LOSS_FRAC
        # of equity; scale down on a smaller account.
        cap_contracts = int((equity * self.max_loss_frac) // (width * 100))
        contracts = max(0, min(contracts, cap_contracts))
        if contracts < 1:
            log("entry_skipped_size", underlying=underlying, equity=equity)
            return
        expiry = expiry_date()
        strikes = condor_strikes(spot, width, self.offset)
        legs = {
            "long_put": occ_symbol(underlying, expiry, "P", strikes["long_put"]),
            "short_put": occ_symbol(underlying, expiry, "P", strikes["short_put"]),
            "short_call": occ_symbol(underlying, expiry, "C", strikes["short_call"]),
            "long_call": occ_symbol(underlying, expiry, "C", strikes["long_call"]),
        }
        record: dict[str, Any] = {
            "underlying": underlying, "status": "entering",
            "expiry": expiry.isoformat(), "contracts": contracts,
            "width": width, "strikes": strikes, "legs": legs,
            "entry_spot": spot, "entry_date": today.isoformat(),
            "fill_prices": {}, "closed_sides": [],
        }
        self.state.data.setdefault("condors", {})[underlying] = record
        self.state.save()
        log("enter_condor", underlying=underlying, spot=spot, strikes=strikes,
            contracts=contracts, expiry=expiry.isoformat(), legs=legs)

        # Long wings FIRST, then shorts. A refused wing blocks its short.
        wing_ok: dict[str, bool] = {}
        for wing in ("long_put", "long_call"):
            order = self.place(legs[wing], "buy", contracts, f"open {wing}")
            if order is not None:
                record["fill_prices"][wing] = fnum(order.get("avg_fill_price"))
            wing_ok[wing] = self.filled(order, contracts) or self.dry_run \
                or not self.commit8_valid
            self.state.save()
        for short, wing in (("short_put", "long_put"), ("short_call", "long_call")):
            if not wing_ok.get(wing):
                log("short_blocked_no_wing", underlying=underlying, short=short)
                continue
            order = self.place(legs[short], "sell", contracts, f"open {short}")
            if order is not None:
                record["fill_prices"][short] = fnum(order.get("avg_fill_price"))
            if self.filled(order, contracts) and not wing_ok.get(wing):
                # Naked short must never stand: buy the wing now, else close.
                rescue = self.place(legs[wing], "buy", contracts, "rescue wing")
                if not self.filled(rescue, contracts):
                    self.place(legs[short], "buy", contracts, "close naked short")
            self.state.save()

        # Entry credit estimate from fill prices (per share, then total).
        fp = record["fill_prices"]
        if all(fp.get(k) is not None for k in legs):
            per_share = (fp["short_put"] + fp["short_call"]
                         - fp["long_put"] - fp["long_call"])
            record["entry_credit_per_share"] = per_share
            record["entry_credit_total"] = per_share * contracts * 100
            for side, short, wing in (("put", "short_put", "long_put"),
                                      ("call", "short_call", "long_call")):
                record[f"{side}_credit_total"] = (
                    (fp[short] - fp[wing]) * contracts * 100)
        record["status"] = "open"
        self.state.save()

    # -- condor management --------------------------------------------------
    def close_side(self, record: dict[str, Any], side: str, why: str,
                   positions: dict[str, dict[str, Any]]) -> None:
        """Buy back the short first, then sell the wing (only what is held)."""
        legs, contracts = record["legs"], int(record["contracts"])
        short, wing = f"short_{side}", f"long_{side}"
        short_pos = positions.get(legs[short], {})
        if (fnum(short_pos.get("qty")) or 0) < 0:
            self.place(legs[short], "buy",
                       int(abs(fnum(short_pos.get("qty")) or contracts)), why)
        wing_pos = positions.get(legs[wing], {})
        if (fnum(wing_pos.get("qty")) or 0) > 0:
            self.place(legs[wing], "sell",
                       int(fnum(wing_pos.get("qty")) or contracts), why)
        if side not in record.setdefault("closed_sides", []):
            record["closed_sides"].append(side)
        if set(record["closed_sides"]) >= {"put", "call"}:
            record["status"] = "closed"
        self.state.save()

    def close_all(self, why: str, positions: dict[str, dict[str, Any]]) -> None:
        for record in list(self.state.data.get("condors", {}).values()):
            if record.get("status") in ("open", "entering"):
                for side in ("put", "call"):
                    if side not in record.get("closed_sides", []):
                        self.close_side(record, side, why, positions)
        # Safety sweep: close any option position not in a tracked condor.
        tracked = {sym for rec in self.state.data.get("condors", {}).values()
                   for sym in rec.get("legs", {}).values()}
        for sym, pos in positions.items():
            qty = fnum(pos.get("qty")) or 0
            if sym not in tracked and qty != 0 and \
                    str(pos.get("asset_class", "option")) == "option":
                self.place(sym, "sell" if qty > 0 else "buy",
                           int(abs(qty)), f"{why} untracked")

    def manage(self, now_ny: datetime, spot: dict[str, dict[str, Any]],
               positions: dict[str, dict[str, Any]], equity: float) -> bool:
        """Returns True if everything was force-closed this tick."""
        start_equity = self.state.data.get("start_equity")
        if start_equity and equity <= 0.96 * float(start_equity):
            log("drawdown_hard_close", equity=equity, start_equity=start_equity)
            self.state.data["entries_stopped"] = True
            self.close_all("drawdown>=4%", positions)
            return True
        if now_ny.date() == RACE_SESSIONS[-1] and now_ny.time() >= dtime(15, 30):
            log("final_session_hard_close")
            self.state.data["entries_stopped"] = True
            self.close_all("final session 15:30", positions)
            return True
        for underlying, record in list(self.state.data.get("condors", {}).items()):
            if record.get("status") != "open":
                continue
            legs = record["legs"]
            leg_pnl = [fnum(positions.get(legs[k], {}).get("unrealized_pnl"))
                       for k in legs]
            credit = record.get("entry_credit_total")
            if credit and credit > 0 and all(v is not None for v in leg_pnl):
                if sum(v for v in leg_pnl if v is not None) >= \
                        self.take_profit * float(credit):
                    log("take_profit", underlying=underlying,
                        pnl=sum(leg_pnl), credit=credit)
                    for side in ("put", "call"):
                        if side not in record.get("closed_sides", []):
                            self.close_side(record, side, "take-profit", positions)
                    continue
            price = (spot.get(underlying) or {}).get("price")
            strikes = record.get("strikes", {})
            for side in ("put", "call"):
                if side in record.get("closed_sides", []):
                    continue
                breached = False
                if price is not None:
                    if side == "put" and price <= strikes.get("short_put", 0):
                        breached = True
                    if side == "call" and price >= strikes.get("short_call", 1e18):
                        breached = True
                side_credit = record.get(f"{side}_credit_total")
                side_pnl_vals = [
                    fnum(positions.get(legs[f"short_{side}"], {}).get("unrealized_pnl")),
                    fnum(positions.get(legs[f"long_{side}"], {}).get("unrealized_pnl")),
                ]
                side_loss = None
                if all(v is not None for v in side_pnl_vals):
                    side_loss = -sum(v for v in side_pnl_vals if v is not None)
                if breached or (side_credit and side_credit > 0
                                and side_loss is not None
                                and side_loss >= 1.6 * float(side_credit)):
                    log("stop_loss_side", underlying=underlying, side=side,
                        spot=price, breached=breached, side_loss=side_loss,
                        side_credit=side_credit)
                    self.close_side(record, side, "stop-loss", positions)
        return False

    def _backfill_credit(self, record: dict[str, Any],
                         positions: dict[str, dict[str, Any]]) -> None:
        """Async fills leave fill_prices null, so entry credit (and with it
        take-profit / side stop-loss) never arms. Backfill from each held
        leg's avg_cost, which is the actual entry price."""
        if record.get("entry_credit_total"):
            return
        legs = record.get("legs", {})
        fp = record.setdefault("fill_prices", {})
        for leg, sym in legs.items():
            if fp.get(leg) is None:
                avg = fnum(positions.get(sym, {}).get("avg_cost"))
                if avg is not None and avg > 0:
                    fp[leg] = avg
        if legs and all(fp.get(k) is not None for k in legs):
            contracts = int(record["contracts"])
            per_share = (fp["short_put"] + fp["short_call"]
                         - fp["long_put"] - fp["long_call"])
            record["entry_credit_per_share"] = per_share
            record["entry_credit_total"] = per_share * contracts * 100
            for side, short, wing in (("put", "short_put", "long_put"),
                                      ("call", "short_call", "long_call")):
                record[f"{side}_credit_total"] = \
                    (fp[short] - fp[wing]) * contracts * 100
            log("entry_credit_backfilled", underlying=record["underlying"],
                entry_credit_total=record["entry_credit_total"])
            self.state.save()

    def _restrike_short(self, record: dict[str, Any], side: str,
                        spot_price: float | None) -> bool:
        """Move a capacity-refused short leg to the nearest $5 strike.

        Observed 2026-12-28: the SPY 718 / QQQ 658 short puts were refused
        feed_capacity down to qty 1 across ticks while every other leg
        filled; round $5 strikes carry the feed volume. The new short sits
        < $5 closer to spot (still >= 1.5% OTM, wing already held in full,
        so risk stays defined; width grows by < $5). One-shot: a strike
        already on the $5 grid is never moved again, so this cannot ratchet
        toward spot tick after tick.
        """
        if spot_price is None or spot_price <= 0:
            return False
        short = f"short_{side}"
        strikes = record.get("strikes", {})
        old = int(strikes.get(short) or 0)
        if old <= 0 or old % 5 == 0:
            return False
        new = old + (5 - old % 5) if side == "put" else old - (old % 5)
        if side == "put" and new > spot_price * 0.985:
            return False
        if side == "call" and new < spot_price * 1.015:
            return False
        expiry = date.fromisoformat(record["expiry"])
        kind = "P" if side == "put" else "C"
        strikes[short] = new
        record["legs"][short] = occ_symbol(record["underlying"], expiry,
                                           kind, new)
        record.setdefault("fill_prices", {})[short] = None
        log("restrike_short", underlying=record["underlying"], side=side,
            old_strike=old, new_strike=new, spot=spot_price,
            symbol=record["legs"][short])
        self.state.save()
        return True

    def complete_partial(self, record: dict[str, Any],
                         positions: dict[str, dict[str, Any]],
                         spot_price: float | None) -> None:
        """Finish a condor whose legs partly refused (e.g. wide spreads).

        Wings before shorts, exactly as at entry; a held short with no wing
        is rescued first. If no leg stands at all, mark the record closed so
        the entry logic can re-strike at the current spot next tick.
        """
        legs, contracts = record["legs"], int(record["contracts"])
        held = {k: fnum(positions.get(sym, {}).get("qty")) or 0
                for k, sym in legs.items()}
        if all(v == 0 for v in held.values()):
            log("condor_no_legs_standing", underlying=record["underlying"])
            record["status"] = "closed"
            record["closed_sides"] = ["put", "call"]
            self.state.save()
            return
        strikes = record.get("strikes", {})
        for side in ("put", "call"):
            if side in record.get("closed_sides", []):
                continue
            short, wing = f"short_{side}", f"long_{side}"
            breached = spot_price is not None and (
                (side == "put" and spot_price <= strikes.get("short_put", 0))
                or (side == "call"
                    and spot_price >= strikes.get("short_call", 1e18)))
            # Wing first: top a partial wing up to full contracts (a held
            # short makes this a rescue, done even if spot breached).
            if held[wing] < contracts and (held[short] < 0 or not breached):
                want = int(contracts - held[wing])
                order = self.place(legs[wing], "buy", want,
                                   f"complete {wing}" if held[short] >= 0
                                   else "rescue wing")
                got = int(fnum((order or {}).get("filled_qty")) or 0)
                if self.dry_run or not self.commit8_valid:
                    got = want
                if order is not None and got:
                    record.setdefault("fill_prices", {})[wing] = \
                        fnum(order.get("avg_fill_price"))
                held[wing] += got
                if held[short] < 0 and held[wing] < -held[short] \
                        and not self.dry_run:
                    # Still naked beyond the wing: buy back the excess.
                    self.place(legs[short], "buy",
                               int(-held[short] - held[wing]),
                               "close naked short excess")
                    held[short] = -held[wing]
            # Short: top a partial short (e.g. -3 of 5) up to the wing size.
            target = min(contracts, held[wing])
            if not breached and held[short] > -target:
                want = int(target + held[short])
                order = self.place(legs[short], "sell", want,
                                   f"complete {short}")
                got = int(fnum((order or {}).get("filled_qty")) or 0)
                if self.dry_run or not self.commit8_valid:
                    got = want
                if order is not None and got:
                    record.setdefault("fill_prices", {})[short] = \
                        fnum(order.get("avg_fill_price"))
                held[short] -= got
                # Capacity-refused down to qty 1 with nothing held and the
                # wing in full: re-strike to the nearest $5 strike (feed
                # volume lives there) and sell that instead, same tick.
                refusal = getattr(self, "_last_refusal", "").lower()
                if got == 0 and held[short] == 0 \
                        and held[wing] >= contracts \
                        and ("feed_capacity" in refusal
                             or "volume_cap" in refusal) \
                        and self._restrike_short(record, side, spot_price):
                    order = self.place(legs[short], "sell", want,
                                       f"complete {short} restruck")
                    got = int(fnum((order or {}).get("filled_qty")) or 0)
                    if order is not None and got:
                        record.setdefault("fill_prices", {})[short] = \
                            fnum(order.get("avg_fill_price"))
                    held[short] -= got
        fp = record.get("fill_prices", {})
        if all(fp.get(k) is not None for k in legs) \
                and not record.get("entry_credit_total"):
            per_share = (fp["short_put"] + fp["short_call"]
                         - fp["long_put"] - fp["long_call"])
            record["entry_credit_per_share"] = per_share
            record["entry_credit_total"] = per_share * contracts * 100
            for side, short, wing in (("put", "short_put", "long_put"),
                                      ("call", "short_call", "long_call")):
                record[f"{side}_credit_total"] = \
                    (fp[short] - fp[wing]) * contracts * 100
        self.state.save()

    # -- one tick -------------------------------------------------------------
    def tick(self) -> dict[str, Any]:
        self.actions = []
        now_ny = datetime.now(NY)
        today = now_ny.date()
        in_session_day = today in RACE_SESSIONS
        entry_window = in_session_day and dtime(10, 0) <= now_ny.time() <= dtime(15, 30)
        session_open = in_session_day and dtime(9, 30) <= now_ny.time() <= dtime(16, 0)

        equity = None
        positions: dict[str, dict[str, Any]] = {}
        account_error = None
        if self.api_key:
            try:
                account = self.api.get("/v1/account")
                equity = fnum(account.get("equity"))
                if equity and not self.state.data.get("start_equity"):
                    self.state.data["start_equity"] = equity
                pos_doc = self.api.get("/v1/positions")
                for item in pos_doc.get("items", []):
                    if isinstance(item, dict) and item.get("symbol"):
                        positions[str(item["symbol"])] = item
            except Exception as exc:  # noqa: BLE001 - report, do not trade blind
                account_error = str(exc)[:300]
                log("account_fetch_failed", error=account_error)
        else:
            account_error = "CT_API_KEY/PREDICTED_API_KEY not set"
            log("no_api_key")

        spot = refresh_spot(self.state)
        summary: dict[str, Any] = {
            "ny_time": now_ny.isoformat(), "session_day": in_session_day,
            "entry_window": entry_window, "equity": equity,
            "spot": {k: v["price"] for k, v in spot.items()},
            "positions": {k: v.get("qty") for k, v in positions.items()},
            "account_error": account_error,
        }

        if equity is None or account_error:
            # No trustworthy account view: place nothing this tick.
            summary["actions"] = []
            self.state.data["last_tick"] = summary
            self.state.save()
            log("tick", **summary)
            return summary

        for record in self.state.data.get("condors", {}).values():
            if record.get("status") in ("open", "entering"):
                self._backfill_credit(record, positions)

        force_closed = False
        if session_open:
            force_closed = self.manage(now_ny, spot, positions, equity)

        if entry_window and not force_closed \
                and not self.state.data.get("entries_stopped"):
            start_equity = float(self.state.data.get("start_equity") or equity)
            drawdown = 1.0 - equity / start_equity if start_equity else 0.0
            sessions_left = sum(1 for d in RACE_SESSIONS if d >= today)
            condors = self.state.data.setdefault("condors", {})
            for underlying, record in list(condors.items()):
                if record.get("status") == "open":
                    legs = record.get("legs", {})
                    want = int(record.get("contracts") or 0)
                    if any(abs(fnum(positions.get(sym, {}).get("qty")) or 0)
                           != want for sym in legs.values()):
                        self.complete_partial(
                            record, positions,
                            (spot.get(underlying) or {}).get("price"))
            for underlying in UNDERLYINGS:
                record = condors.get(underlying)
                if record and record.get("status") in ("open", "entering"):
                    continue  # one condor per underlying at a time
                if record and record.get("status") == "closed":
                    # Re-entry only with >=2 sessions left and <2% drawdown.
                    if sessions_left < 2 or drawdown >= 0.02:
                        log("reentry_blocked", underlying=underlying,
                            sessions_left=sessions_left, drawdown=drawdown)
                        continue
                # Idempotency: any live position in this underlying's legs
                # means a condor already stands; never duplicate it.
                if any(sym.startswith(underlying) for sym in positions):
                    log("entry_blocked_existing_position", underlying=underlying)
                    continue
                info = spot.get(underlying)
                if not info or info["age_sec"] > 1800:
                    log("entry_blocked_no_fresh_spot", underlying=underlying,
                        age_sec=(info or {}).get("age_sec"))
                    continue
                self.enter_condor(underlying, info["price"], equity, today)
                # Refresh positions so the next underlying sees fresh state.
                try:
                    pos_doc = self.api.get("/v1/positions")
                    positions = {str(i["symbol"]): i
                                 for i in pos_doc.get("items", [])
                                 if isinstance(i, dict) and i.get("symbol")}
                except Exception as exc:  # noqa: BLE001
                    log("positions_refresh_failed", error=str(exc)[:200])

        summary["actions"] = self.actions
        summary["condors"] = {
            k: {"status": v.get("status"), "strikes": v.get("strikes"),
                "contracts": v.get("contracts"),
                "entry_credit_total": v.get("entry_credit_total")}
            for k, v in self.state.data.get("condors", {}).items()}
        self.state.data["last_tick"] = summary
        self.state.save()
        log("tick", **summary)
        return summary


def main() -> int:
    bot = Bot()
    log("start", dry_run=bot.dry_run, commit8=bot.commit8,
        commit8_valid=bot.commit8_valid, has_key=bool(bot.api_key),
        expiry=expiry_date().isoformat())
    if not bot.commit8_valid and not bot.dry_run:
        log("live_orders_refused", reason="RACE_COMMIT8 unset or not 8 hex chars")
    run_once = os.environ.get("ONCE", "") == "1"
    poll = max(30, env_int("POLL_INTERVAL_SEC", 300))
    while True:
        try:
            bot.tick()
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log("tick_error", error=str(exc)[:400])
        if run_once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
