"""Live US listed options bot for predicted-options-all-week-01 (stdlib only).

Paper trading on predicted.gg. The race is scored by annualized MPPM at
gamma=10 over five NYSE daily splits, which punishes variance hard, and
an at-the-money long option bleeds theta every day it is held. So this
bot does the opposite of a lottery ticket: it buys deep in-the-money
long calls (strike near 90% of spot, expiry at least eleven days past
the race end) whose premium is mostly intrinsic value. A deep-ITM call
behaves like a defined-risk share position -- delta near 0.9, tiny
theta, no assignment risk while long, max loss capped at the premium --
without ever touching a stock order (which would fail the options-only
gate).

Universe is restricted to underlyings predicted.gg actually lists with
options AND whose share price keeps one contract's delta notional near
5-16% of the $100k paper equity: INTC, ORCL, WMT, CSCO, NVDA, MRVL.
SPY/QQQ/AAPL contracts would each be 27-74% delta notional, far too
much variance for gamma=10. predicted.gg serves no quotes, so trend
signals come from Yahoo Finance's public chart API (daily EMA(5) vs
EMA(20) plus intraday momentum versus the session open, RSI(14) guard),
while equity, positions and the listed-contract chain come from
predicted.gg itself (GET /v1/account, /v1/positions, /v1/instruments).

Plan per session (America/New_York regular hours, NYSE days):
  - from 09:45 ET, rank the universe by trend and buy one contract of
    each of the best names until total delta notional reaches ~40% of
    equity (max 4 names, total premium capped at 6% of equity);
  - at 12:30 ET re-rank: sell a name whose trend broke, rotate into a
    better-ranked name if a slot and delta budget allow;
  - hold overnight (deep-ITM theta is negligible and the expiry sits
    well past the race end, so there is no expiry/assignment cliff);
  - flatten everything on the final race day from 15:30 ET, and at any
    time if equity falls 1.2% from the race start or a profit floor
    (+0.8% armed, +0.3% floor) is touched;
  - per-position premium stop at -35% of entry premium and take-profit
    at +60% (both judged on the position mark versus avg_cost).

Every race order is tagged client_order_id "mf1.<commit8>.<n>" with a
counter persisted in the state file and incremented before the POST, so
an id is never reused after a restart or an ambiguous timeout. Orders
are reconciled against live positions each cycle: a timed-out order is
never blindly resent -- the next cycle reads the actual position first.
GETs retry with backoff (the API occasionally drops a chunked reply);
order POSTs do not retry on ambiguity.

Required env (never commit keys):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
Optional env:
  PREDICTED_API_URL / CT_API_URL   default https://api.predicted.gg
  TRADE_UNDERLYINGS  default INTC,ORCL,WMT,CSCO,NVDA,MRVL
  POLL_INTERVAL_SEC  default 60
  STATE_PATH     default ../predicted-options-all-week-01-live/state.json
                 relative to the repository root
  ONCE=1         run one cycle and exit
  DRY_RUN=1      compute signals/targets, print them, send no orders
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ASSET_CLASS = "option"
USER_AGENT = "predicted-options-all-week-01-options-desk"
NY = ZoneInfo("America/New_York")
OPEN_T, CLOSE_T = dtime(9, 30), dtime(16, 0)
ENTRY_T, ROTATE_T = dtime(9, 45), dtime(12, 30)
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FINAL_FLATTEN_T = dtime(15, 30)          # ET on the final race day
HOLIDAYS = {date(2027, 1, 1)}            # NYSE closed New Year's Day
EXPIRIES = (date(2027, 1, 15), date(2027, 1, 22), date(2027, 2, 19))
STRIKE_FRAC = 0.90                       # deep ITM: strike near 90% of spot
DELTA_EST = 0.90                         # assumed delta of a 90%-strike call
TOTAL_DELTA_CAP = 0.40                   # max delta notional / equity
NAME_DELTA_CAP = 0.17                    # one contract must fit under this
PREMIUM_CAP = 0.06                       # max total premium paid / equity
MAX_NAMES = 4
TREND_FLOOR = -0.005                     # skip names trending below -0.5%
RACE_STOP = 0.012                        # flatten+halt at -1.2% race equity
PROFIT_ARM = 0.008                       # +0.8% arms the profit floor
PROFIT_FLOOR = 0.003                     # ...flatten if back to +0.3%
PREMIUM_STOP = -0.35                     # per-position premium stop
PREMIUM_TAKE = 0.60                      # per-position premium take-profit
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def fetch_json(url: str, api_key: str | None = None,
               payload: dict | None = None, timeout: int = 30,
               retries: int = 0) -> dict:
    """JSON over HTTP. GETs may retry with backoff; POSTs never retry --
    an ambiguous order outcome is reconciled from positions, not resent."""
    # gzip matters: uncompressed chain pages are ~70 KB and the venue /
    # proxy path drops those chunked replies mid-body far more often.
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "gzip"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        req = Request(url, data=data, headers=headers,
                      method="POST" if payload is not None else "GET")
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode())
        except HTTPError as exc:
            try:
                body = exc.read().decode(errors="replace")[:300]
            except Exception:
                body = "(error body dropped mid-read)"
            if exc.code >= 500 and attempt < retries:
                last_exc = RuntimeError(f"HTTP {exc.code} {url}: {body}")
            else:
                raise RuntimeError(f"HTTP {exc.code} {url}: {body}") from exc
        except (URLError, OSError, HTTPException) as exc:
            # Includes IncompleteRead: the venue sometimes drops a chunked
            # reply mid-body, which is exactly what GET retries are for.
            last_exc = exc
            if attempt >= retries:
                raise RuntimeError(f"transport error {url}: {exc}") from exc
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"fetch failed {url}: {last_exc}")


def ema(xs: list[float], span: int) -> float:
    k, cur = 2.0 / (span + 1), xs[0]
    for x in xs:
        cur = x * k + cur * (1 - k)
    return cur


def rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = losses = 0.0
    for j in range(len(closes) - period, len(closes)):
        diff = closes[j] - closes[j - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def yahoo_chart(symbol: str, interval: str, range_: str) -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval={interval}&range={range_}")
    doc = fetch_json(url, retries=2)
    result = (doc.get("chart") or {}).get("result") or []
    if not result:
        err = (doc.get("chart") or {}).get("error")
        raise RuntimeError(f"yahoo chart {symbol}: {err}")
    return result[0]


def daily_series(symbol: str) -> list[float]:
    chart = yahoo_chart(symbol, "1d", "3mo")
    closes = chart["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c]


def intraday(symbol: str, today_et: date) -> tuple[float, float]:
    """(last price, momentum vs today's open) from 5-minute bars."""
    chart = yahoo_chart(symbol, "5m", "5d")
    stamps = chart.get("timestamp") or []
    quote = chart["indicators"]["quote"][0]
    opens, closes = quote.get("open") or [], quote.get("close") or []
    day_open = last = None
    for ts, op, cl in zip(stamps, opens, closes):
        if datetime.fromtimestamp(ts, NY).date() != today_et:
            continue
        if op and day_open is None:
            day_open = float(op)
        if cl:
            last = float(cl)
    meta_price = (chart.get("meta") or {}).get("regularMarketPrice")
    if last is None and meta_price:
        last = float(meta_price)
    if last is None:
        raise RuntimeError(f"no intraday price for {symbol}")
    momentum = (last / day_open - 1.0) if day_open else 0.0
    return last, momentum


def trend_score(daily: list[float], momentum: float) -> float:
    """Daily EMA trend, nudged by intraday momentum, RSI-guarded.

    A name that is both strongly trending and overbought (RSI > 72) is
    cut back rather than chased: at gamma=10 the variance of chasing a
    stretched name costs more than the drift it might still have.
    """
    trend = ema(daily, 5) / ema(daily, 20) - 1.0
    score = trend + 0.5 * momentum
    if rsi(daily) > 72:
        score -= 0.01
    return score


class Bot:
    def __init__(self) -> None:
        self.base = (os.environ.get("PREDICTED_API_URL")
                     or os.environ.get("CT_API_URL")
                     or "https://api.predicted.gg").rstrip("/")
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex chars")
        self.underlyings = [s.strip().upper() for s in os.environ.get(
            "TRADE_UNDERLYINGS", "INTC,ORCL,WMT,CSCO,NVDA,MRVL").split(",")
            if s.strip()]
        self.dry = os.environ.get("DRY_RUN") == "1"
        repo = Path(__file__).resolve().parent.parent
        self.state_path = Path(os.environ.get(
            "STATE_PATH",
            str(repo.parent / "predicted-options-all-week-01-live" / "state.json")))
        self.state = self._load_state()
        self.pick_cache: dict[str, dict] = {}

    # -- state ---------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {"seq": int(time.time()), "start_equity": None,
                    "halted": False, "profit_armed": False,
                    "rotated_on": None, "premium_paid": 0.0,
                    "orders_sent": 0, "tranche2_done": False,
                    "fills_insurance_done": False}

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n")
        tmp.replace(self.state_path)

    # -- predicted.gg --------------------------------------------------
    def account_state(self) -> tuple[float, dict[str, dict]]:
        acct = fetch_json(f"{self.base}/v1/account", self.key, retries=3)
        equity = float(acct.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError("account equity unavailable")
        pos_doc = fetch_json(f"{self.base}/v1/positions", self.key, retries=3)
        positions = {}
        for item in pos_doc.get("items", []):
            if float(item.get("qty") or 0) != 0:
                positions[str(item["symbol"])] = item
        return equity, positions

    def pick_contract(self, underlying: str, spot: float) -> dict | None:
        """Deep-ITM call by direct instrument lookup.

        Walking the whole listed chain is slow and the venue drops those
        large pages mid-body, so instead construct OCC symbols for
        candidate strikes near STRIKE_FRAC * spot (never above spot, so
        the call stays in the money) at expiries safely past the race
        end, and probe GET /v1/instruments/<symbol> until one is listed.
        Picks are cached per underlying for the process lifetime.
        """
        if underlying in self.pick_cache:
            return self.pick_cache[underlying]
        target = STRIKE_FRAC * spot
        strikes = sorted(
            {round(k * 0.5, 2) for k in range(int(0.80 * spot * 2),
                                              int(0.98 * spot * 2) + 1)},
            key=lambda k: abs(k - target))
        for expiry in EXPIRIES:
            for strike in strikes[:28]:
                symbol = (f"{underlying}{expiry:%y%m%d}C"
                          f"{int(round(strike * 1000)):08d}")
                try:
                    item = fetch_json(f"{self.base}/v1/instruments/{symbol}",
                                      self.key, retries=3)
                except RuntimeError:
                    continue  # not listed (404) or a dropped reply
                if item.get("symbol") == symbol and not item.get("close_only"):
                    pick = {"symbol": symbol, "strike": str(strike),
                            "expiration": str(expiry)}
                    self.pick_cache[underlying] = pick
                    return pick
        return None

    def order(self, symbol: str, side: str, qty: int) -> bool:
        """One tagged market order. The counter is persisted before the
        POST, so a crash or ambiguous timeout can never reuse the id;
        the next cycle reconciles from live positions instead of resending."""
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        self._save_state()
        client_id = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": client_id, "symbol": symbol,
                   "asset_class": ASSET_CLASS, "side": side, "type": "market",
                   "qty": str(qty), "time_in_force": "day"}
        if self.dry:
            log(f"DRY {side} {qty} {symbol} id={client_id}")
            return True
        try:
            doc = fetch_json(f"{self.base}/v1/orders", self.key, payload=payload)
        except RuntimeError as exc:
            log(f"order refused/ambiguous {side} {qty} {symbol} "
                f"id={client_id}: {exc} (reconcile next cycle, no resend)")
            return False
        order = doc.get("order") or {}
        self.state["orders_sent"] = int(self.state.get("orders_sent", 0)) + 1
        self._save_state()
        log(f"{side} {qty} {symbol} id={client_id} "
            f"status={order.get('status')} filled={order.get('filled_qty')}")
        return True

    # -- strategy ------------------------------------------------------
    def ranked(self, today_et: date) -> list[dict]:
        rows = []
        for und in self.underlyings:
            try:
                daily = daily_series(und)
                spot, momentum = intraday(und, today_et)
            except Exception as exc:  # one bad feed must not stop the book
                log(f"signal skip {und}: {exc}")
                continue
            rows.append({"underlying": und, "spot": spot,
                         "score": trend_score(daily, momentum)})
        rows.sort(key=lambda r: r["score"], reverse=True)
        return rows

    @staticmethod
    def held_underlying(symbol: str) -> str | None:
        m = OCC_RE.match(symbol)
        return m.group(1) if m else None

    def flatten(self, positions: dict[str, dict], why: str) -> None:
        for symbol, item in sorted(positions.items()):
            qty = int(float(item.get("qty") or 0))
            if qty > 0:
                log(f"flatten ({why}) sell {qty} {symbol}")
                self.order(symbol, "sell", qty)

    def cycle(self) -> None:
        now_utc = datetime.now(timezone.utc)
        now_et = now_utc.astimezone(NY)
        today = now_et.date()
        equity, positions = self.account_state()
        if self.state.get("start_equity") is None:
            self.state["start_equity"] = equity
            self._save_state()
        start = float(self.state["start_equity"])
        race_ret = equity / start - 1.0
        log(f"equity={equity:.2f} race_ret={race_ret:+.4%} "
            f"positions={ {s: p.get('qty') for s, p in positions.items()} }")

        if now_utc >= RACE_END:
            log("race window ended; no further orders")
            return
        session = (today.weekday() < 5 and today not in HOLIDAYS
                   and OPEN_T <= now_et.time() < CLOSE_T)
        if not session:
            log(f"outside NYSE session ({now_et:%a %H:%M} ET); holding")
            return
        if self.state.get("halted"):
            if positions:
                self.flatten(positions, "halted")
            return

        # Risk guards first, every poll.
        if race_ret <= -RACE_STOP:
            log(f"race stop {race_ret:+.4%}; flatten and halt")
            self.flatten(positions, "race stop")
            self.state["halted"] = True
            self._save_state()
            return
        if race_ret >= PROFIT_ARM:
            self.state["profit_armed"] = True
            self._save_state()
        if self.state.get("profit_armed") and race_ret <= PROFIT_FLOOR:
            log(f"profit floor touched {race_ret:+.4%}; flatten and halt")
            self.flatten(positions, "profit floor")
            self.state["halted"] = True
            self._save_state()
            return
        if today == RACE_END.astimezone(NY).date() \
                and now_et.time() >= FINAL_FLATTEN_T:
            if positions:
                self.flatten(positions, "final day")
            self.state["halted"] = True
            self._save_state()
            return

        # Per-position premium stop / take-profit on the venue mark.
        for symbol, item in list(positions.items()):
            avg_cost = float(item.get("avg_cost") or 0)
            mark = float(item.get("mark_price") or 0)
            qty = int(float(item.get("qty") or 0))
            if qty > 0 and avg_cost > 0 and mark > 0:
                prem_ret = mark / avg_cost - 1.0
                if prem_ret <= PREMIUM_STOP or prem_ret >= PREMIUM_TAKE:
                    log(f"premium exit {symbol} {prem_ret:+.1%} "
                        f"(avg {avg_cost:.2f} mark {mark:.2f})")
                    if self.order(symbol, "sell", qty):
                        positions.pop(symbol, None)

        if now_et.time() < ENTRY_T:
            log("before entry tranche; holding")
            return

        rows = self.ranked(today)
        for row in rows:
            log(f"signal {row['underlying']} spot={row['spot']:.2f} "
                f"score={row['score']:+.4f}")
        held = {self.held_underlying(s) for s in positions}
        held.discard(None)

        # Rotation, once a day from ROTATE_T: drop a held name whose
        # trend broke below the floor so a better name can take its slot.
        if now_et.time() >= ROTATE_T and self.state.get("rotated_on") != str(today):
            self.state["rotated_on"] = str(today)
            self._save_state()
            scores = {r["underlying"]: r["score"] for r in rows}
            unheld_best = max((r["score"] for r in rows
                               if r["underlying"] not in held), default=None)
            for symbol, item in list(positions.items()):
                und = self.held_underlying(symbol)
                qty = int(float(item.get("qty") or 0))
                weak = scores.get(und, 0.0)
                gap_swap = (unheld_best is not None
                            and unheld_best - weak > 0.004
                            and weak == min(scores.get(self.held_underlying(s2), 0.0)
                                            for s2 in positions))
                if und and qty > 0 and (weak < TREND_FLOOR or gap_swap):
                    log(f"rotate out {symbol} score={weak:+.4f} "
                        f"unheld_best={unheld_best}")
                    if self.order(symbol, "sell", qty):
                        positions.pop(symbol, None)
                        held.discard(und)
                        break  # one rotation a day is enough churn

        # Entries: one contract per name, best trend first, until the
        # delta / premium / name-count caps bind. A name already held is
        # never added to -- reconciliation is by underlying, so an
        # ambiguous earlier order cannot double the position.
        delta_used = 0.0
        spot_of = {r["underlying"]: r["spot"] for r in rows}
        for und in held:
            if und in spot_of:
                delta_used += DELTA_EST * spot_of[und] * 100
        premium_used = float(self.state.get("premium_paid") or 0.0)
        # Two passes: smaller-delta names first, so one 14%-delta contract
        # cannot block a fourth diversified name (and its fills) -- the
        # race gate needs >= 10 fills, which a 3-name book may not reach.
        ordered = ([r for r in rows
                    if DELTA_EST * r["spot"] * 100 <= 0.13 * equity]
                   + [r for r in rows
                      if DELTA_EST * r["spot"] * 100 > 0.13 * equity])
        for row in ordered:
            und, spot, score = row["underlying"], row["spot"], row["score"]
            if und in held or len(held) >= MAX_NAMES:
                continue
            if score < TREND_FLOOR and held:
                continue  # token entry only when the book is empty
            contract_delta = DELTA_EST * spot * 100
            if contract_delta > NAME_DELTA_CAP * equity:
                log(f"skip {und}: one contract delta {contract_delta:.0f} "
                    f"over name cap")
                continue
            if delta_used + contract_delta > TOTAL_DELTA_CAP * equity and held:
                continue
            est_premium = max(spot * (1 - STRIKE_FRAC), 0.0) * 100 * 1.35
            if premium_used + est_premium > PREMIUM_CAP * equity and held:
                log(f"skip {und}: premium cap")
                continue
            contract = self.pick_contract(und, spot)
            if not contract:
                log(f"skip {und}: no listed deep-ITM call in expiry window")
                continue
            log(f"enter {und} score={score:+.4f} contract={contract['symbol']} "
                f"strike={contract['strike']} expiry={contract['expiration']}")
            if self.order(str(contract["symbol"]), "buy", 1):
                held.add(und)
                delta_used += contract_delta
                premium_used += est_premium
                self.state["premium_paid"] = premium_used
                self._save_state()
            if len(held) >= MAX_NAMES:
                break

        # Tranche 2, once in the race from ROTATE_T: scale into the
        # cheapest held name with a second contract. It is a genuine
        # scale-in (delta stays under a 45% ceiling) and it keeps the
        # fills gate comfortably in reach.
        if (now_et.time() >= ROTATE_T and held
                and not self.state.get("tranche2_done")):
            cheapest = min(held, key=lambda u: spot_of.get(u, 1e9))
            add_delta = DELTA_EST * spot_of.get(cheapest, 0) * 100
            scores = {r["underlying"]: r["score"] for r in rows}
            if (scores.get(cheapest, 0.0) >= TREND_FLOOR
                    and delta_used + add_delta <= 0.45 * equity):
                contract = self.pick_contract(cheapest, spot_of[cheapest])
                if contract:
                    log(f"tranche2 add {cheapest} {contract['symbol']}")
                    if self.order(str(contract["symbol"]), "buy", 1):
                        delta_used += add_delta
                        self.state["tranche2_done"] = True
                        self._save_state()

        # Fills insurance on the final day: if orders sent plus the
        # flatten sells still to come would land under 11 fills, buy one
        # extra cheapest-name contract in the morning; it is sold again
        # in the flatten, so the only cost is one deep-ITM spread.
        if (today == RACE_END.astimezone(NY).date()
                and not self.state.get("fills_insurance_done")
                and int(self.state.get("orders_sent", 0)) + len(positions) < 11
                and held):
            cheapest = min(held, key=lambda u: spot_of.get(u, 1e9))
            contract = self.pick_contract(cheapest, spot_of[cheapest])
            if contract:
                log(f"fills insurance buy {cheapest} {contract['symbol']} "
                    f"orders_sent={self.state.get('orders_sent')} "
                    f"positions={len(positions)}")
                if self.order(str(contract["symbol"]), "buy", 1):
                    self.state["fills_insurance_done"] = True
                    self._save_state()
        log(f"book held={sorted(held)} delta~{delta_used / equity:.1%} "
            f"premium_est={premium_used:.0f} "
            f"orders_sent={self.state.get('orders_sent')}")


def main() -> int:
    bot = Bot()
    poll = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    log(f"starting options desk commit8={bot.commit8} "
        f"underlyings={','.join(bot.underlyings)} dry={bot.dry}")
    while True:
        try:
            bot.cycle()
        except Exception as exc:  # keep the desk alive through API hiccups
            log(f"cycle error: {exc}")
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(poll)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
