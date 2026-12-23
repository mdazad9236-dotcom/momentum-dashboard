import unittest

from angel_scanner import AngelScanner


def candidate(symbol, rr=2.0, signal="BUY", score=75, trend="Bullish",
              momentum="Positive", dont_chase=False):
    return {
        "symbol": symbol,
        "signal": signal,
        "x10_score": score,
        "risk_reward_value": rr,
        "entry": 100.0,
        "entry_low": 98.0,
        "entry_high": 100.0,
        "stop_loss": 95.0,
        "target_1": 110.0,
        "dont_chase": dont_chase,
        "trend": trend,
        "momentum": momentum,
    }


class X10ShortlistTests(unittest.TestCase):
    def test_only_strictly_qualified_setups_are_returned(self):
        rows = [
            candidate("PASS"),
            candidate("LOW_RR", rr=1.9),
            candidate("WEAK_SCORE", score=69),
            candidate("WAIT", signal="WAIT"),
            candidate("CHASE", dont_chase=True),
            candidate("BEARISH", trend="Bearish"),
            candidate("NO_MOMENTUM", momentum="Neutral"),
        ]
        result = AngelScanner._qualified_shortlist(rows, 10)
        self.assertEqual([item["symbol"] for item in result], ["PASS"])

    def test_shortlist_is_capped_at_ten(self):
        rows = [candidate(f"STOCK{i:02d}") for i in range(15)]
        result = AngelScanner._qualified_shortlist(rows, 10)
        self.assertEqual(len(result), 10)

    def test_invalid_trade_levels_are_rejected(self):
        row = candidate("INVALID")
        row["stop_loss"] = 101.0
        result = AngelScanner._qualified_shortlist([row], 10)
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
