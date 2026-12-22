# X10 No-Trade Engine

The No-Trade Engine is a separate decision gate. It does not change the X10 score,
scanner ranking, Angel One authentication, Yahoo fallback, or place orders.

## Decisions

- **TRADE** — all hard checks pass, no unresolved warnings, and the safety score is at least 80/100. This means eligible for manual review, not an instruction to buy.
- **WAIT** — no hard rejection, but evidence is incomplete or setup quality is below the trade threshold.
- **NO TRADE** — one or more hard safety gates fail.

## Hard rejection rules

| Code | Initial rule |
|---|---|
| `STALE_INTRADAY_QUOTE` | Quote timestamp older than 5 minutes |
| `STALE_MARKET_DATA` | Daily candle timestamp older than 4 calendar days |
| `MISSING_DATA_TIMESTAMP` | No usable source timestamp |
| `WEAK_LIQUIDITY` | Average traded value below ₹50 lakh |
| `PRICE_CHASING` | X10 marks the setup as don't-chase or price exceeds its chase threshold |
| `INVALID_ENTRY_ZONE` | Entry zone is missing or invalid |
| `POOR_RISK_REWARD` | Risk/reward below 1:1.5 |
| `INVALID_RISK_PLAN` | Stop-loss, entry, or target levels are invalid |
| `CONFLICTING_TREND_SIGNALS` | Trend label conflicts with EMA/MACD evidence |
| `BEARISH_TREND_STRUCTURE` | Multiple bearish trend checks align |
| `MARKET_WEAKNESS` | NIFTY 50 bias is BEARISH |

A risk/reward between 1:1.5 and 1:2 is a warning and produces WAIT rather than TRADE.
Unknown market bias, missing liquidity evidence, weak volume, or an entry above the
planned entry zone also prevent a TRADE decision.

## Score (100 points)

Trend 20, momentum 15, liquidity 15, volume 15, market 10, risk/reward 15,
and entry quality 10. A score cannot override a hard rejection or warning.

## Configuration

The average traded-value threshold defaults to ₹50,00,000 and can be changed with
the Render environment variable `X10_NO_TRADE_MIN_TURNOVER` (numeric rupee value).
The daily-candle age and intraday quote-age limits are defined in
`no_trade_engine.py`.

## Data contract

The scanner supplies `data_timestamp`, `data_interval`, `average_volume`,
and `average_traded_value`. The app attaches the current NIFTY 50 bias and
publishes `trade_decision`, `trade_eligible`, `no_trade_score`,
`no_trade_reasons`, `no_trade_warnings`, and `no_trade_next_action`.

Daily candle timestamps are deliberately treated differently from intraday quote
timestamps. The current scanner uses daily candles; do not label them as live
intraday quotes.
