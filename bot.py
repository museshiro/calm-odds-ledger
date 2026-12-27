"""Calm Odds Ledger - live prediction-market paper bot for predicted.gg.

Race: predicted-predictions-week-01 (make.fun). Scoring is annualized
MPPM(gamma=10) over UTC day splits, so variance is punished hard and a
steady small return beats a lottery ticket. The strategy therefore:

* Scores contracts instead of taking binary signals. A contract earns
  points for sitting in the favourite band (price 0.72-0.94, where the
  favourite-longshot bias and time decay both lean our way), for deep
  24h volume, and for a calm recent tape; it loses points for every
  cent of spread we would have to cross. Price is a probability, so an
  entry only happens when the score says the edge clears the spread
  cost with room to spare - otherwise the bot happily does nothing.
* Sizes by worst case, not by conviction: the loss if a contract
  resolves against us is capped per position, total exposure is capped
  near 7% of equity, and at most six contracts are held at once.
* Keeps its brakes in code, outside the scoring model: a daily loss
  brake and a daily profit lock both flatten the book and halt entries
  for the rest of the UTC day, every position has a take-profit and a
  stop, and everything is flattened well before the race deadline.

Prices come from Polymarket's public Gamma/CLOB APIs (predicted.gg
serves no quotes). Orders go to https://api.predicted.gg with
asset_class="prediction" and client_order_id "mf1.<commit8>.<n>".
The API key is read from CT_API_KEY and never written to disk here.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB_BOOKS = "https://clob.polymarket.com/books"
USER_AGENT = "calm-odds-ledger/1.0"
DEADLINE = datetime.fromisoformat(
    os.environ.get("RACE_DEADLINE", "2027-01-02T23:47:00+00:00")
).timestamp()

# --- risk envelope (the brakes live here, not in the scorer) ---
MAX_POSITIONS = 6
MAX_EXPOSURE_USD = 7_500.0
MAX_NOTIONAL_USD = 1_200.0
MAX_LOSS_PER_POSITION_USD = 260.0
MIN_ORDER_USD = 250.0
MAX_ENTRIES_PER_DAY = 4
# Venue fees measured live ~0.77% of notional per order, so a round trip
# costs ~1.5% plus spread: take-profit must clear that, and the daily
# brakes must sit wider than one day's entry fees + spread marks.
DAILY_LOSS_BRAKE_USD = -160.0
DAILY_PROFIT_LOCK_USD = 140.0
TAKE_PROFIT = 0.04           # price points above entry
TAKE_PROFIT_CEILING = 0.97   # or this absolute price, whichever first
STOP_LOSS = 0.07             # price points below entry
FLATTEN_BEFORE_DEADLINE_SEC = 6 * 3600
EXIT_COOLDOWN_SEC = 6 * 3600
POLL_SEC = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "120")))

# --- entry band ---
PRICE_FLOOR, PRICE_CEILING = 0.72, 0.94
MAX_SPREAD = 0.03
MIN_VOLUME_24H = 20_000.0
SCORE_THRESHOLD = 42.0
UNIVERSE_REFRESH_SEC = 6 * 3600


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


def http_json(url: str, *, key: str | None = None, payload=None, timeout=25,
              attempts=None):
    data = None if payload is None else json.dumps(payload).encode()
    # gzip matters: uncompressed instrument pages die mid-body (~32KB in).
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "gzip"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    # predicted.gg drops connections mid-body now and then; retry reads
    # freely and writes once (the client_order_id is unchanged, so a
    # retried order cannot double-fill under a new id).
    if attempts is None:
        attempts = 4 if data is None else 2
    last_exc: Exception | None = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"request failed after {attempts} tries: {last_exc}")


def predicted_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg names a Polymarket side <SLUG>_<SIDE>.POLYMARKET (<=64 chars)."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


class Ledger:
    """Persistent bot state: order counter, entries, brakes, cooldowns."""

    def __init__(self, path: str):
        self.path = path
        self.data = {
            "seq": 0, "fills": 0, "entries": {}, "cooldown_until": {},
            "day": "", "day_start_equity": None, "entries_today": 0,
            "halted_day": "", "universe": [], "universe_at": 0,
            "tokens": {}, "peak_equity": 0.0,
        }
        try:
            with open(path) as fh:
                self.data.update(json.load(fh))
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars")
        state_path = os.environ.get("BOT_STATE", "state-pred01.json")
        self.ledger = Ledger(state_path)
        self.tape: dict[str, deque[float]] = {}

    # ---------- predicted.gg ----------
    def account(self) -> dict:
        return http_json(f"{API_BASE}/v1/account", key=self.key)

    def positions(self) -> dict[str, dict]:
        doc = http_json(f"{API_BASE}/v1/positions", key=self.key)
        out = {}
        for item in doc.get("items", []):  # live shape is {"items": [...]}
            out[str(item["symbol"])] = item
        return out

    def place(self, order: dict) -> dict:
        self.ledger.data["seq"] += 1
        order["client_order_id"] = f"mf1.{self.commit8}.{self.ledger.data['seq']}"
        accepted = http_json(f"{API_BASE}/v1/orders", key=self.key, payload=order)
        self.ledger.data["fills"] += 1
        self.ledger.save()
        return accepted

    def sell_all(self, symbol: str, qty_text: str, why: str) -> None:
        try:
            self.place({"symbol": symbol, "asset_class": "prediction",
                        "side": "sell", "type": "market", "qty": qty_text,
                        "time_in_force": "gtc"})
            log(f"SELL {qty_text} {symbol} ({why})")
        except Exception as exc:  # refused orders must not kill the loop
            log(f"sell refused {symbol} ({why}): {exc}")
        self.ledger.data["entries"].pop(symbol, None)
        self.ledger.data["cooldown_until"][symbol] = time.time() + EXIT_COOLDOWN_SEC
        self.ledger.save()

    # ---------- Polymarket prices ----------
    def books(self, tokens: list[str]) -> dict[str, tuple[float, float]]:
        if not tokens:
            return {}
        out = {}
        # Chunked: one giant books response keeps dying mid-body
        # (IncompleteRead every cycle from 19:16 WIB 27 Dec 2026).
        docs = []
        for i in range(0, len(tokens), 5):
            chunk = tokens[i:i + 5]
            try:
                # Read-only POST: retry freely, and a dead chunk only
                # loses those prices this cycle, never the whole cycle.
                docs += http_json(CLOB_BOOKS, attempts=4,
                                  payload=[{"token_id": t} for t in chunk])
            except Exception as exc:
                log(f"books chunk skipped ({len(chunk)} tokens): {exc}")
        for doc in docs:
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                out[doc["asset_id"]] = (max(bids), min(asks))
        return out

    def gamma_markets(self, pages: int = 5) -> list[dict]:
        markets = []
        for page in range(pages):
            url = (f"{GAMMA}?active=true&closed=false&order=volume24hr"
                   f"&ascending=false&limit=100&offset={page * 100}")
            batch = http_json(url)
            markets.extend(batch)
            if len(batch) < 100:
                break
        return markets

    @staticmethod
    def market_tokens(market: dict) -> list[str]:
        tokens = market.get("positionIds" if market.get("version") == "v2"
                            else "clobTokenIds") or []
        if isinstance(tokens, str):
            tokens = json.loads(tokens)
        return [str(t) for t in tokens]

    # ---------- universe & scoring ----------
    def refresh_universe(self) -> None:
        """Open YES contracts on predicted.gg that we can price on Polymarket."""
        listed, cursor = [], ""
        while True:
            # Small pages: big instrument pages keep dying mid-body.
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=100"
            if cursor:
                path += "&cursor=" + urllib.parse.quote(cursor, safe="")
            page = http_json(f"{API_BASE}{path}", key=self.key)
            listed += [i["symbol"] for i in page.get("items", [])
                       if i.get("tradable") and not i.get("close_only")
                       and i["symbol"].endswith(".POLYMARKET")]
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                break
        wanted = set(listed)
        universe = []
        for market in self.gamma_markets():
            tokens = self.market_tokens(market)
            if not market.get("slug") or len(tokens) != 2:
                continue
            ends = market.get("endDate") or ""
            try:
                ends_at = datetime.fromisoformat(ends.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            # Resolution must land after the race: we trade the drift, not the coin flip.
            if ends_at < DEADLINE + 2 * 86400:
                continue
            # Both sides: the favourite often sits on NO of a longshot question.
            for side, idx in (("YES", 0), ("NO", 1)):
                symbol = predicted_symbol(market["slug"], side, tokens[idx])
                if symbol not in wanted:
                    continue
                universe.append({
                    "symbol": symbol, "token": tokens[idx],
                    "volume": float(market.get("volume24hr") or 0.0),
                    "ends_at": ends_at,
                    "question": f"{side}: " + str(market.get("question") or "")[:86],
                })
        self.ledger.data["universe"] = universe
        self.ledger.data["tokens"].update({u["symbol"]: u["token"] for u in universe})
        self.ledger.data["universe_at"] = time.time()
        self.ledger.save()
        log(f"universe refreshed: {len(universe)} priceable contracts")

    def score(self, cand: dict, bid: float, ask: float) -> float:
        """0-100. The model scores; the brakes decide. No score, no trade."""
        mid = (bid + ask) / 2.0
        spread = ask - bid
        if not (PRICE_FLOOR <= mid <= PRICE_CEILING) or spread > MAX_SPREAD:
            return 0.0
        if cand["volume"] < MIN_VOLUME_24H:
            return 0.0
        # Favourite band sweet spot around 0.85: decay helps, tail risk is capped.
        band = 40.0 * math.exp(-((mid - 0.85) ** 2) / (2 * 0.07 ** 2))
        liquidity = 25.0 * min(1.0, math.log10(cand["volume"] / MIN_VOLUME_24H + 1) / 1.5)
        spread_cost = 18.0 * (spread / MAX_SPREAD)  # break-even first: edge must clear this
        tape = list(self.tape.get(cand["symbol"], ()))
        calm = 10.0
        if len(tape) >= 6:
            moves = [abs(b - a) for a, b in zip(tape, tape[1:])]
            calm = max(0.0, 10.0 - 400.0 * (sum(moves) / len(moves)))
        return band + liquidity + calm - spread_cost

    # ---------- one cycle ----------
    def cycle(self) -> None:
        now = time.time()
        acct = self.account()
        equity = float(acct.get("equity") or 0.0)
        long_value = float(acct.get("long_market_value") or 0.0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        positions = self.positions()
        held = {s: p for s, p in positions.items() if float(p.get("qty") or 0) > 0}

        # Fail-safe (week01 lesson): account shows exposure but the parser
        # sees nothing -> trust neither, place no orders this cycle.
        if long_value > 100.0 and not held:
            log(f"WARN long_market_value={long_value:.2f} but positions empty; skipping cycle")
            return

        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        d = self.ledger.data
        if d["day"] != day:
            d.update(day=day, day_start_equity=equity, entries_today=0)
        d["peak_equity"] = max(d["peak_equity"], equity)
        day_pnl = equity - float(d["day_start_equity"] or equity)

        if now - d["universe_at"] > UNIVERSE_REFRESH_SEC or not d["universe"]:
            self.refresh_universe()
        universe = {u["symbol"]: u for u in d["universe"]}
        tokens = {s: d["tokens"][s] for s in set(universe) | set(held) if s in d["tokens"]}
        books = self.books(list(tokens.values()))
        price = {}
        for symbol, token in tokens.items():
            if token in books:
                bid, ask = books[token]
                price[symbol] = (bid, ask, (bid + ask) / 2.0)
                self.tape.setdefault(symbol, deque(maxlen=40)).append((bid + ask) / 2.0)

        flattening = now >= DEADLINE - FLATTEN_BEFORE_DEADLINE_SEC
        brake = day_pnl <= DAILY_LOSS_BRAKE_USD or day_pnl >= DAILY_PROFIT_LOCK_USD
        if brake and d["halted_day"] != day:
            log(f"daily brake: day_pnl={day_pnl:+.2f}; flattening and halting entries today")
            d["halted_day"] = day

        # --- exits first, always ---
        for symbol, pos in list(held.items()):
            entry = d["entries"].get(symbol, {})
            entry_price = float(entry.get("price") or 0.0)
            qty_text = str(pos.get("qty") or "0")
            if flattening:
                self.sell_all(symbol, qty_text, "pre-deadline flatten")
                continue
            if brake:
                self.sell_all(symbol, qty_text, "daily brake")
                continue
            if symbol not in price or entry_price <= 0:
                continue
            mid = price[symbol][2]
            age_h = (now - float(entry.get("at") or now)) / 3600.0
            if mid >= entry_price + TAKE_PROFIT or mid >= TAKE_PROFIT_CEILING:
                self.sell_all(symbol, qty_text, f"take-profit {entry_price:.3f}->{mid:.3f}")
            elif mid <= entry_price - STOP_LOSS:
                self.sell_all(symbol, qty_text, f"stop-loss {entry_price:.3f}->{mid:.3f}")
            elif (d["fills"] < 12 and now > DEADLINE - 3.5 * 86400 and age_h > 30
                  and abs(mid - entry_price) < 0.02):
                # Race gate needs >=10 fills; rotate a stale flat position.
                self.sell_all(symbol, qty_text, "stale rotation for fill gate")
        held = {s: p for s, p in self.positions().items() if float(p.get("qty") or 0) > 0}

        # --- entries, only if every brake is clear ---
        exposure = sum(float(p.get("market_value") or 0.0) for p in held.values())
        log(f"equity={equity:.2f} day_pnl={day_pnl:+.2f} held={len(held)} "
            f"exposure={exposure:.0f} fills={d['fills']}")
        if flattening or brake or d["halted_day"] == day:
            self.ledger.save()
            return
        if len(held) >= MAX_POSITIONS or d["entries_today"] >= MAX_ENTRIES_PER_DAY:
            self.ledger.save()
            return

        ranked = []
        for symbol, cand in universe.items():
            if symbol in held or symbol not in price:
                continue
            if d["cooldown_until"].get(symbol, 0) > now:
                continue
            bid, ask, _ = price[symbol]
            s = self.score(cand, bid, ask)
            if s >= SCORE_THRESHOLD:
                ranked.append((s, symbol, bid, ask))
        ranked.sort(reverse=True)

        for s, symbol, bid, ask in ranked:
            if len(held) >= MAX_POSITIONS or d["entries_today"] >= MAX_ENTRIES_PER_DAY:
                break
            mid = (bid + ask) / 2.0
            # Size by worst case: loss at resolution stays under the cap.
            by_risk = MAX_LOSS_PER_POSITION_USD * mid / max(1e-9, 1.0 - mid)
            notional = min(MAX_NOTIONAL_USD, by_risk, MAX_EXPOSURE_USD - exposure)
            if notional < MIN_ORDER_USD:
                continue
            try:
                self.place({"symbol": symbol, "asset_class": "prediction",
                            "side": "buy", "type": "market",
                            "notional": f"{notional:.2f}", "time_in_force": "gtc"})
            except Exception as exc:
                log(f"buy refused {symbol}: {exc}")
                continue
            d["entries"][symbol] = {"price": mid, "at": now, "notional": notional}
            d["entries_today"] += 1
            exposure += notional
            held[symbol] = {}
            log(f"BUY ${notional:.0f} {symbol} mid={mid:.3f} score={s:.0f}")
            self.ledger.save()
        self.ledger.save()

    def run(self) -> int:
        log(f"Calm Odds Ledger live; deadline={datetime.fromtimestamp(DEADLINE, timezone.utc)} "
            f"poll={POLL_SEC}s commit8={self.commit8}")
        while time.time() < DEADLINE + 1800:
            try:
                self.cycle()
            except Exception as exc:
                log(f"cycle error (retry next poll): {exc}")
            if os.environ.get("ONCE") == "1":
                return 0
            time.sleep(POLL_SEC)
        log("race window over; bot stopping")
        return 0


if __name__ == "__main__":
    sys.exit(Bot().run())
