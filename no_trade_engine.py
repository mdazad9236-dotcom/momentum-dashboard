"""Independent X10 trade-eligibility and capital-protection gate.

This module does not change X10 scoring or generate orders. It evaluates an
already-analysed candidate and returns an explainable TRADE / WAIT / NO TRADE
decision. Missing critical evidence is treated conservatively.
"""
from datetime import datetime, timezone
import math
import os


DEFAULTS = {
    "max_daily_data_age_days": 4,
    "max_intraday_quote_age_seconds": 300,
    "min_average_traded_value": 5_000_000,
    "min_risk_reward": 1.5,
    "preferred_risk_reward": 2.0,
    "min_volume_ratio": 0.70,
    "strong_volume_ratio": 1.20,
    "trade_score": 80,
    "wait_score": 65,
}


def _number(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _timestamp(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Accept Unix seconds and milliseconds.
        stamp = float(value)
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        return datetime.fromtimestamp(stamp, tz=timezone.utc)
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class NoTradeEngine:
    """Apply hard safety gates first, then a transparent 100-point quality score."""

    def __init__(self, config=None):
        self.config = dict(DEFAULTS)
        self.config.update(config or {})
        # Render environment overrides are optional; defaults remain deterministic.
        self.config["min_average_traded_value"] = _number(
            os.getenv("X10_NO_TRADE_MIN_TURNOVER"),
            self.config["min_average_traded_value"],
        )

    def evaluate(self, stock, market_context=None, now=None):
        stock = stock if isinstance(stock, dict) else {}
        market_context = market_context if isinstance(market_context, dict) else {}
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now = now.astimezone(timezone.utc)

        hard_reasons = []
        warnings = []
        checks = {}
        points = {
            "trend": 0, "momentum": 0, "liquidity": 0, "volume": 0,
            "market": 0, "risk_reward": 0, "entry": 0,
        }

        # 1) Data freshness: daily candles may legitimately be several days old
        # over weekends/holidays. Intraday quote timestamps use a strict 5-min gate.
        quote_stamp = _timestamp(stock.get("quote_timestamp"))
        candle_stamp = _timestamp(stock.get("data_timestamp"))
        if quote_stamp:
            quote_age = max(0.0, (now - quote_stamp).total_seconds())
            checks["quote_age_seconds"] = round(quote_age, 1)
            if quote_age > float(self.config["max_intraday_quote_age_seconds"]):
                hard_reasons.append("STALE_INTRADAY_QUOTE")
        elif candle_stamp:
            candle_age_days = max(0.0, (now - candle_stamp).total_seconds() / 86400.0)
            checks["daily_data_age_days"] = round(candle_age_days, 2)
            if candle_age_days > float(self.config["max_daily_data_age_days"]):
                hard_reasons.append("STALE_MARKET_DATA")
        else:
            hard_reasons.append("MISSING_DATA_TIMESTAMP")
        checks["data_timestamp_valid"] = bool(quote_stamp or candle_stamp)

        # 2) Liquidity: use average traded value rather than share price alone.
        price = _number(stock.get("price"), 0.0) or 0.0
        average_volume = _number(stock.get("average_volume"))
        avg_turnover = _number(stock.get("average_traded_value"))
        if avg_turnover is None and average_volume is not None and price > 0:
            avg_turnover = average_volume * price
        if avg_turnover is None or avg_turnover <= 0:
            warnings.append("LIQUIDITY_DATA_UNAVAILABLE")
        else:
            checks["average_traded_value"] = round(avg_turnover, 2)
            if avg_turnover < float(self.config["min_average_traded_value"]):
                hard_reasons.append("WEAK_LIQUIDITY")
            else:
                points["liquidity"] = 15

        # 3) Chasing: current price must remain within the engine's planned zone.
        entry_low = _number(stock.get("entry_low"))
        entry_high = _number(stock.get("entry_high"))
        chase_price = _number(stock.get("chase_price"))
        dont_chase = bool(stock.get("dont_chase"))
        if price <= 0 or entry_low is None or entry_high is None or entry_low <= 0 or entry_high < entry_low:
            hard_reasons.append("INVALID_ENTRY_ZONE")
        elif dont_chase or (chase_price is not None and chase_price > 0 and price > chase_price):
            hard_reasons.append("PRICE_CHASING")
        elif price > entry_high:
            warnings.append("PRICE_ABOVE_ENTRY_ZONE")
        else:
            points["entry"] = 10

        # 4) Risk/reward and executable stop/target levels.
        rr = _number(stock.get("risk_reward_value"))
        if rr is None:
            rr = _number(stock.get("risk_reward"))
        stop = _number(stock.get("stop_loss"), 0.0) or 0.0
        target = _number(stock.get("target_1", stock.get("target")), 0.0) or 0.0
        entry = _number(stock.get("entry"), 0.0) or 0.0
        if rr is None or rr <= 0 or entry <= stop or stop <= 0 or target <= entry:
            hard_reasons.append("INVALID_RISK_PLAN")
        elif rr < float(self.config["min_risk_reward"]):
            hard_reasons.append("POOR_RISK_REWARD")
        elif rr < float(self.config["preferred_risk_reward"]):
            warnings.append("RISK_REWARD_BELOW_PREFERRED")
            points["risk_reward"] = 8
        else:
            points["risk_reward"] = 15
        checks["risk_reward"] = round(rr, 2) if rr is not None else None

        # 5) Trend conflict: use independent trend, EMA structure and MACD evidence.
        trend = str(stock.get("trend", "")).strip().lower()
        ema20 = _number(stock.get("ema20"))
        ema50 = _number(stock.get("ema50"))
        ema200 = _number(stock.get("ema200"))
        macd_hist = _number(stock.get("macd_histogram"))
        bearish_stack = ema20 is not None and ema50 is not None and ema20 < ema50
        below_long_term = price > 0 and ema200 is not None and price < ema200
        macd_bearish = macd_hist is not None and macd_hist < 0
        bullish_label = "bull" in trend or "positive" in trend
        bearish_label = "bear" in trend or "negative" in trend
        conflict = (bullish_label and (bearish_stack or macd_bearish)) or (
            bearish_label and not (bearish_stack or macd_bearish)
        )
        if conflict:
            hard_reasons.append("CONFLICTING_TREND_SIGNALS")
        elif (bearish_label and bearish_stack and macd_bearish) or (bearish_stack and below_long_term and macd_bearish):
            hard_reasons.append("BEARISH_TREND_STRUCTURE")
        elif bullish_label and not bearish_stack and not below_long_term:
            points["trend"] = 20
        elif not bearish_stack and not below_long_term:
            warnings.append("TREND_NOT_FULLY_CONFIRMED")
            points["trend"] = 10
        else:
            points["trend"] = 5

        # 6) Momentum and volume confirmation.
        momentum = str(stock.get("momentum", "")).strip().lower()
        rsi = _number(stock.get("rsi"))
        if ("positive" in momentum or "bull" in momentum) and (rsi is None or 50 <= rsi <= 72):
            points["momentum"] = 15
        elif rsi is not None and rsi > 75:
            warnings.append("MOMENTUM_OVEREXTENDED")
            points["momentum"] = 3
        else:
            warnings.append("WEAK_MOMENTUM")
            points["momentum"] = 5

        volume_ratio = _number(stock.get("volume_ratio"))
        if volume_ratio is None:
            warnings.append("VOLUME_DATA_UNAVAILABLE")
        elif volume_ratio < float(self.config["min_volume_ratio"]):
            warnings.append("WEAK_VOLUME_CONFIRMATION")
            points["volume"] = 3
        elif volume_ratio >= float(self.config["strong_volume_ratio"]):
            points["volume"] = 15
        else:
            points["volume"] = 8

        # 7) Broad market filter. A bearish NIFTY 50 blocks fresh long entries.
        nifty = next((
            item for item in market_context.get("indices", [])
            if isinstance(item, dict) and str(item.get("name", "")).upper() == "NIFTY 50"
        ), None)
        market_bias = str((nifty or {}).get("bias", market_context.get("market_bias", "UNKNOWN"))).upper()
        checks["market_bias"] = market_bias
        if market_bias == "BEARISH":
            hard_reasons.append("MARKET_WEAKNESS")
        elif market_bias == "BULLISH":
            points["market"] = 10
        else:
            warnings.append("MARKET_BIAS_UNCONFIRMED")
            points["market"] = 5

        score = sum(points.values())
        if hard_reasons:
            decision = "NO TRADE"
            next_action = "Reject this setup; wait for fresh data or a newly validated entry."
        elif warnings or score < int(self.config["trade_score"]):
            decision = "WAIT"
            next_action = "Keep on watch; reassess only after the listed conditions improve."
        else:
            decision = "TRADE"
            next_action = "Eligible for a manual trade review; this is not an order instruction."

        reason_codes = list(dict.fromkeys(hard_reasons))
        warning_codes = list(dict.fromkeys(warnings))
        return {
            "trade_decision": decision,
            "trade_eligible": decision == "TRADE",
            "no_trade_score": max(0, min(100, int(score))),
            "no_trade_reasons": reason_codes,
            "no_trade_warnings": warning_codes,
            "no_trade_checks": checks,
            "no_trade_score_breakdown": points,
            "no_trade_next_action": next_action,
        }
