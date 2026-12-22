import unittest
from datetime import datetime, timezone

from no_trade_engine import NoTradeEngine


class NoTradeEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        self.engine = NoTradeEngine()
        self.stock = {
            "symbol": "TEST",
            "price": 100,
            "entry": 100,
            "entry_low": 99,
            "entry_high": 100,
            "chase_price": 102,
            "dont_chase": False,
            "stop_loss": 96,
            "target_1": 109,
            "risk_reward_value": 2.25,
            "data_timestamp": "2026-12-22T09:30:00+00:00",
            "average_volume": 100000,
            "average_traded_value": 10000000,
            "trend": "Strong Bullish",
            "momentum": "Positive",
            "ema20": 99,
            "ema50": 97,
            "ema200": 90,
            "macd_histogram": 0.5,
            "rsi": 61,
            "volume_ratio": 1.5,
        }
        self.market = {"indices": [{"name": "NIFTY 50", "bias": "BULLISH"}]}

    def test_qualified_setup_is_trade_eligible(self):
        result = self.engine.evaluate(self.stock, self.market, self.now)
        self.assertEqual(result["trade_decision"], "TRADE")
        self.assertTrue(result["trade_eligible"])

    def test_stale_data_is_hard_rejection(self):
        stock = dict(self.stock, data_timestamp="2026-12-15T09:30:00+00:00")
        result = self.engine.evaluate(stock, self.market, self.now)
        self.assertEqual(result["trade_decision"], "NO TRADE")
        self.assertIn("STALE_MARKET_DATA", result["no_trade_reasons"])

    def test_weak_liquidity_is_hard_rejection(self):
        stock = dict(self.stock, average_traded_value=1000000)
        result = self.engine.evaluate(stock, self.market, self.now)
        self.assertIn("WEAK_LIQUIDITY", result["no_trade_reasons"])

    def test_chasing_is_hard_rejection(self):
        stock = dict(self.stock, price=104, dont_chase=True)
        result = self.engine.evaluate(stock, self.market, self.now)
        self.assertIn("PRICE_CHASING", result["no_trade_reasons"])

    def test_poor_risk_reward_is_hard_rejection(self):
        stock = dict(self.stock, risk_reward_value=1.2)
        result = self.engine.evaluate(stock, self.market, self.now)
        self.assertIn("POOR_RISK_REWARD", result["no_trade_reasons"])

    def test_bearish_market_is_hard_rejection(self):
        market = {"indices": [{"name": "NIFTY 50", "bias": "BEARISH"}]}
        result = self.engine.evaluate(self.stock, market, self.now)
        self.assertIn("MARKET_WEAKNESS", result["no_trade_reasons"])

    def test_conflicting_trend_is_hard_rejection(self):
        stock = dict(self.stock, ema20=95, ema50=97, macd_histogram=-0.5)
        result = self.engine.evaluate(stock, self.market, self.now)
        self.assertIn("CONFLICTING_TREND_SIGNALS", result["no_trade_reasons"])


if __name__ == "__main__":
    unittest.main()
