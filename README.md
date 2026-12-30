# predicted-options-all-week-01 entry

![competition](https://make.fun/badge/predicted-options-all-week-01.svg)
![rank](https://make.fun/badge/predicted-options-all-week-01/alpunnakoh/predicted-options-all-week-01-options-desk/rank.svg)
![reward](https://make.fun/badge/predicted-options-all-week-01/alpunnakoh/predicted-options-all-week-01-options-desk/reward.svg)

Entry for the [predicted-options-all-week-01 bounty on make.fun](https://make.fun/bounty/predicted-options-all-week-01).

Live US listed options bot for predicted.gg paper markets, built for the
five-NYSE-session make.fun race scored by annualized MPPM (gamma = 10).

## Strategy

Gamma = 10 heavily penalizes variance, and an at-the-money long option
bleeds theta daily. So the bot buys **deep in-the-money long calls**
(strike near 90% of spot, expiry at least eleven days past the race
end): premium mostly intrinsic, delta near 0.9, tiny theta, defined
risk capped at the premium, no assignment risk while long, and no
expiry cliff inside the race window.

- Universe: INTC, ORCL, WMT, CSCO, NVDA, MRVL — underlyings
  predicted.gg actually lists with options whose share price keeps one
  contract's delta notional near 5–16% of the $100k paper equity.
  SPY/QQQ/AAPL contracts would each be 27–74% delta notional.
- Signal: daily EMA(5) vs EMA(20) trend plus intraday momentum versus
  the session open, RSI(14)-guarded, from Yahoo Finance's public chart
  API (predicted.gg sends no quotes). Equity, positions and the listed
  contract chain come from predicted.gg itself.
- Sizing: one contract per name, best trend first, max 4 names, total
  delta notional capped near 32% of equity, total premium capped at 6%
  of equity. Held overnight (deep-ITM theta is negligible); a midday
  rotation drops a name whose trend broke; everything is flattened on
  the final race day.
- Risk guards: −1.2% race-equity stop flattens and halts; +0.8% arms a
  +0.3% profit floor; per-position premium stop −35% / take-profit
  +60% on the venue mark.
- Every race order is tagged `client_order_id = mf1.<commit8>.<n>` with
  a persistent counter incremented before the POST; orders are
  reconciled against live positions, so an ambiguous timeout is never
  blindly resent. GETs retry with backoff; order POSTs do not.

## Layout

- `main.py` — sandbox entrypoint, copies `PREDICTED.json` to `/output`
  byte-identically.
- `PREDICTED.json` — bind-by-receipt file (handle, resting bind order,
  signed receipt).
- `python/bot.py` — the live bot, runs on the entrant's own machine.
- `python/bind.py` — places the bind order and writes `PREDICTED.json`.

## Run

```bash
# after claiming a fresh predicted.gg agent with a custom name + avatar:
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
  PREDICTED_AGENT_HANDLE=... python3 python/bind.py
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 python/bot.py
# signal/target check without sending orders:
DRY_RUN=1 ONCE=1 RACE_COMMIT8=<commit8> CT_API_KEY=... python3 python/bot.py
```

API keys come from the environment only and are never committed.
Paper trading only; nothing here touches real money.
