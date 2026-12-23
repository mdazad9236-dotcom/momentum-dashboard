import time
import gc
from concurrent.futures import ThreadPoolExecutor, as_completed

import yfinance as yf
import logging

from x10_engine import X10Engine
from angel_service import AngelOneService
from angel_instruments import AngelInstrumentManager
from analysis import TechnicalAnalyzer
from market_indices import INDEX_DEFINITIONS, build_index_snapshot

FALLBACK_STOCKS = [
    "IDEA", "SUZLON", "YESBANK", "NHPC", "IREDA", "IRFC", "RVNL", "SJVN",
    "IDFCFIRSTB", "IOC", "PNB", "CANBK", "BANKBARODA", "UCOBANK", "TRIDENT",
    "HFCL", "NBCC", "BEL", "BHEL", "GAIL", "SAIL", "JINDALSTEL", "IEX",
    "INOXWIND", "TATASTEEL", "POWERGRID", "NTPC", "ONGC", "COALINDIA",
]

FALLBACK_INDICES = {
    "NIFTY 50": "^NSEI",
    "BANK NIFTY": "^NSEBANK",
    "SENSEX": "^BSESN",
    "INDIA VIX": "^INDIAVIX",
}


class AngelScanner:
    """Memory-conscious X10 scanner: broker data first, safe market-data fallback second."""

    _quote_rotation_lock = __import__("threading").Lock()
    _quote_rotation_cursor = 0
    _yahoo_lock = __import__("threading").RLock()
    _yahoo_cache = {}
    _yahoo_cache_ttl = 1800
    _yahoo_cooldown_until = 0.0
    _yahoo_cooldown_seconds = 300

    @classmethod
    def _yahoo_is_cooling_down(cls):
        return time.time() < cls._yahoo_cooldown_until

    @classmethod
    def _activate_yahoo_cooldown(cls, reason):
        cls._yahoo_cooldown_until = max(cls._yahoo_cooldown_until, time.time() + cls._yahoo_cooldown_seconds)
        print(f"[YAHOO] Rate-limit/provider restriction detected; pausing requests for {cls._yahoo_cooldown_seconds}s: {reason}")

    @staticmethod
    def _is_yahoo_rate_limited(error):
        message = str(error or "").lower()
        return any(term in message for term in (
            "429", "too many requests", "rate limit", "rate limited",
            "crumb", "unauthorized", "forbidden", "http error 403",
        ))

    def __init__(self, batch_size=5, delay=0.05, max_workers=2):
        self.service = AngelOneService()
        self.instrument_manager = AngelInstrumentManager()
        self.x10_engine = X10Engine()
        self.batch_size = max(1, int(batch_size))
        self.delay = max(0.0, float(delay))
        self.max_workers = max(1, int(max_workers))
        import os
        # Four 50-token quote batches per scan by default; rotate through all NSE equities.
        # Fixed small rotating universe: 50 live quotes per scan.
        self.quote_universe_size = 50
        self.min_daily_volume = max(0, int(os.getenv("X10_MIN_DAILY_VOLUME", "10000")))

    @staticmethod
    def _opportunity_rank(item):
        """Phase 4 decision ranking: keep X10 dominant, then reward validated early setups."""
        x10 = float(item.get("x10_score", 0) or 0)
        early = float(item.get("early_momentum_score", 0) or 0)
        rr = float(item.get("risk_reward_value", 0) or 0)
        setup = str(item.get("setup_quality", "WEAK")).upper()
        stage = str(item.get("momentum_stage", "NOT EARLY")).upper()
        dont_chase = bool(item.get("dont_chase", False))
        signal = str(item.get("signal", "AVOID")).upper()

        # X10 remains the largest component. Early momentum is a modifier,
        # not a replacement for the existing X10 methodology.
        rank = x10 * 0.65
        rank += min(early, 100) * 0.20
        rank += min(max(rr, 0), 4) * 5.0

        if setup == "GOOD":
            rank += 6
        elif setup == "FAIR":
            rank += 2
        if stage == "EARLY ACCELERATION":
            rank += 5
        elif stage == "BUILDING MOMENTUM":
            rank += 2
        if signal == "STRONG BUY":
            rank += 15
        elif signal == "BUY":
            rank += 12
        else:
            rank -= 20
        if dont_chase:
            rank -= 18
        if rr < 1.5:
            rank -= 10
        if x10 < 60:
            rank -= 8
        return round(rank, 2)

    @classmethod
    def _rank_results(cls, results):
        """Attach a transparent decision rank and return best validated opportunities first."""
        ranked = []
        for item in results:
            item["opportunity_rank"] = cls._opportunity_rank(item)
            item["ranking_reason"] = cls._ranking_reason(item)
            ranked.append(item)
        ranked.sort(
            key=lambda item: (
                item.get("opportunity_rank", 0),
                item.get("x10_score", 0),
                item.get("early_momentum_score", 0),
                item.get("risk_reward_value", 0),
            ),
            reverse=True,
        )
        return ranked

    @classmethod
    def _qualified_shortlist(cls, results, limit=10):
        """Keep only actionable, non-chased setups with a complete plan and at least 1:2 R:R."""
        qualified = []
        for item in results:
            try:
                rr = float(item.get("risk_reward_value", item.get("risk_reward", 0)) or 0)
                entry = float(item.get("entry", 0) or 0)
                entry_low = float(item.get("entry_low", 0) or 0)
                entry_high = float(item.get("entry_high", 0) or 0)
                stop = float(item.get("stop_loss", 0) or 0)
                target = float(item.get("target_1", item.get("target", 0)) or 0)
                score = float(item.get("x10_score", 0) or 0)
            except (TypeError, ValueError):
                continue
            signal = str(item.get("signal", "")).upper()
            trend = str(item.get("trend", "")).lower()
            momentum = str(item.get("momentum", "")).lower()
            valid_plan = 0 < stop < entry and 0 < entry_low <= entry <= entry_high and target > entry
            if (
                signal in ("BUY", "STRONG BUY")
                and score >= 70
                and rr >= 2.0
                and valid_plan
                and not bool(item.get("dont_chase", False))
                and trend in ("bullish", "strong bullish")
                and momentum == "positive"
            ):
                qualified.append(item)
        return cls._rank_results(qualified)[:max(1, int(limit))]

    @staticmethod
    def _ranking_reason(item):
        reasons = []
        if float(item.get("x10_score", 0) or 0) >= 70:
            reasons.append("strong X10")
        stage = str(item.get("momentum_stage", "")).upper()
        if stage == "EARLY ACCELERATION":
            reasons.append("early acceleration")
        elif stage == "BUILDING MOMENTUM":
            reasons.append("building momentum")
        rr = float(item.get("risk_reward_value", 0) or 0)
        if rr >= 2:
            reasons.append("healthy R:R")
        elif rr >= 1.5:
            reasons.append("acceptable R:R")
        if not item.get("dont_chase", False):
            reasons.append("entry not extended")
        else:
            reasons.append("chase risk")
        return ", ".join(reasons[:4]) or "awaiting stronger validation"

    @classmethod
    def _select_quote_universe(cls, universe, limit):
        """Select a rotating slice so discovery is not biased to the first master-file rows."""
        ordered = sorted(
            (item for item in universe if isinstance(item, dict) and item.get("token")),
            key=lambda item: str(item.get("symbol", "")),
        )
        if not ordered:
            return []
        size = min(len(ordered), max(1, int(limit)))
        with cls._quote_rotation_lock:
            start = cls._quote_rotation_cursor % len(ordered)
            cls._quote_rotation_cursor = (start + size) % len(ordered)
            next_cursor = cls._quote_rotation_cursor
        if start + size <= len(ordered):
            selected = ordered[start:start + size]
        else:
            selected = ordered[start:] + ordered[:(start + size) % len(ordered)]
        print(f"[X10 UNIVERSE] Selected {len(selected)} of {len(ordered)} NSE equities (start={start}, next={next_cursor}).")
        return selected

    def analyze_stock(self, stock):
        symbol, token, name = stock.get("symbol"), stock.get("token"), stock.get("name", stock.get("symbol"))
        if not symbol or not token:
            return None
        started = time.time()
        dataframe = None
        analysis = None
        x10 = None
        try:
            dataframe = self.service.get_historical_dataframe(symbol, token, days=400, interval="ONE_DAY", exchange="NSE")
            if dataframe is None or dataframe.empty:
                return None
            analysis = TechnicalAnalyzer(dataframe).calculate()
            if not analysis:
                return None
            x10 = self.x10_engine.analyze({**analysis, "price": analysis.get("price", 0)})
            if not x10:
                return None
            return self._format_result(symbol, token, name, analysis, x10, started, "ANGEL ONE")
        except Exception as error:
            print(f"[STOCK] {symbol} ERROR: {error}")
            return None
        finally:
            dataframe = None
            analysis = None
            x10 = None

    def _format_result(self, symbol, token, name, analysis, x10, started, source):
        return {
            "symbol": symbol, "token": str(token or ""), "name": name, "price": analysis.get("price", 0),
            "technical_score": analysis.get("technical_score", 0), "x10_score": x10.get("x10_score", 0),
            "base_x10_score": x10.get("base_x10_score", 0),
            "success_probability": None,
            "probability_status": x10.get("probability_status", "NOT CALIBRATED - X10 SCORE IS NOT A WIN PROBABILITY"),
            "decision_status": x10.get("decision_status", "NOT ACTIONABLE"), "signal": x10.get("signal", "AVOID"),
            "early_momentum_score": x10.get("early_momentum_score", 0),
            "momentum_stage": x10.get("momentum_stage", "NOT EARLY"),
            "early_momentum_reasons": x10.get("early_momentum_reasons", []),
            "validation": x10.get("validation", []),
            "why_buy": x10.get("why_buy", ""), "why_not_buy": x10.get("why_not_buy", ""),
            "entry": x10.get("entry", 0), "entry_low": x10.get("entry_low", 0), "entry_high": x10.get("entry_high", 0),
            "stop_loss": x10.get("stop_loss", 0), "target": x10.get("target", 0),
            "target_1": x10.get("target_1", 0), "target_2": x10.get("target_2", 0),
            "risk": x10.get("risk", 0), "reward": x10.get("reward", 0),
            "risk_reward": x10.get("risk_reward", "1:0"), "risk_reward_value": x10.get("risk_reward_value", 0),
            "risk_reward_display": x10.get("risk_reward_display", x10.get("risk_reward", "1:0")),
            "trailing_stop": x10.get("trailing_stop", 0), "chase_price": x10.get("chase_price", 0),
            "dont_chase": x10.get("dont_chase", False), "setup_quality": x10.get("setup_quality", "WEAK"),
            "trend": analysis.get("trend", "Neutral"), "momentum": analysis.get("momentum", "Neutral"),
            "rsi": analysis.get("rsi", 0), "ema20": analysis.get("ema20", 0), "ema50": analysis.get("ema50", 0),
            "ema200": analysis.get("ema200", 0), "macd": analysis.get("macd", 0), "macd_signal": analysis.get("macd_signal", 0),
            "macd_histogram": analysis.get("macd_histogram", 0), "adx": analysis.get("adx", 0),
            "plus_di": analysis.get("plus_di", 0), "minus_di": analysis.get("minus_di", 0),
            "support": analysis.get("support", 0), "resistance": analysis.get("resistance", 0),
            "volume_ratio": analysis.get("volume_ratio", 0), "atr": analysis.get("atr", 0),
            "52_week_high": analysis.get("52_week_high", 0), "52_week_low": analysis.get("52_week_low", 0),
            "scan_time": round(time.time() - started, 2), "data_source": source,
        }

    def _analyze_batch(self, stocks):
        if not stocks:
            return []
        results = []
        # Keep historical API calls sequential; the service enforces a global
        # request interval and caches successful candle responses.
        for stock in stocks:
            try:
                result = self.analyze_stock(stock)
                if result:
                    results.append(result)
            except Exception as error:
                print(f"[BATCH] ERROR: {error}")
            if self.delay:
                time.sleep(self.delay)
        gc.collect()
        return results

    @classmethod
    def _yahoo_candidate(cls, symbol):
        cache_key = f"{symbol}.NS"
        try:
            with cls._yahoo_lock:
                cached = cls._yahoo_cache.get(cache_key)
                if cached and time.time() - cached["saved_at"] < cls._yahoo_cache_ttl:
                    return dict(cached["result"])
                if cls._yahoo_is_cooling_down():
                    wait_left = max(1, int(cls._yahoo_cooldown_until - time.time()))
                    print(f"[YAHOO] Skipping {symbol}; provider cooldown has {wait_left}s remaining.")
                    return None
                # yfinance sometimes logs HTTP 429/crumb failures and returns an
                # empty DataFrame instead of raising an exception. Capture those logs
                # so the shared Yahoo cooldown also activates in that case.
                provider_logs = []
                class _YahooLogCapture(logging.Handler):
                    def emit(self, record):
                        provider_logs.append(record.getMessage())
                capture = _YahooLogCapture()
                yahoo_loggers = [logging.getLogger("yfinance"), logging.getLogger("yfinance.base")]
                for logger in yahoo_loggers:
                    logger.addHandler(capture)
                try:
                    history = yf.Ticker(cache_key).history(period="1y", interval="1d", auto_adjust=False)
                finally:
                    for logger in yahoo_loggers:
                        logger.removeHandler(capture)
                blocked_log = next((message for message in provider_logs if cls._is_yahoo_rate_limited(message)), "")
                if blocked_log:
                    cls._activate_yahoo_cooldown(blocked_log)
                    return None
                if history is None or history.empty:
                    # An empty result without a rate-limit signal may mean no data,
                    # an invalid symbol, or another provider-side response.
                    return None
                analysis = TechnicalAnalyzer(history).calculate()
                if not analysis:
                    return None
                x10 = X10Engine().analyze({**analysis, "price": analysis.get("price", 0)})
                if not x10:
                    return None
                result = {
                    "symbol": symbol, "token": "", "name": symbol, "price": analysis.get("price", 0),
                    "technical_score": analysis.get("technical_score", 0), "x10_score": x10.get("x10_score", 0),
                    "base_x10_score": x10.get("base_x10_score", 0), "success_probability": None,
                    "probability_status": x10.get("probability_status", "NOT CALIBRATED - X10 SCORE IS NOT A WIN PROBABILITY"),
                    "decision_status": x10.get("decision_status", "NOT ACTIONABLE"),
                    "signal": x10.get("signal", "AVOID"), "early_momentum_score": x10.get("early_momentum_score", 0),
                    "momentum_stage": x10.get("momentum_stage", "NOT EARLY"),
                    "early_momentum_reasons": x10.get("early_momentum_reasons", []),
                    "validation": x10.get("validation", []), "why_buy": x10.get("why_buy", ""),
                    "why_not_buy": x10.get("why_not_buy", ""),
                    "entry": x10.get("entry", 0), "entry_low": x10.get("entry_low", 0), "entry_high": x10.get("entry_high", 0),
                    "stop_loss": x10.get("stop_loss", 0), "target": x10.get("target", 0),
                    "target_1": x10.get("target_1", 0), "target_2": x10.get("target_2", 0),
                    "risk": x10.get("risk", 0), "reward": x10.get("reward", 0),
                    "risk_reward": x10.get("risk_reward", "1:0"), "risk_reward_value": x10.get("risk_reward_value", 0),
                    "risk_reward_display": x10.get("risk_reward_display", x10.get("risk_reward", "1:0")),
                    "trailing_stop": x10.get("trailing_stop", 0), "chase_price": x10.get("chase_price", 0),
                    "dont_chase": x10.get("dont_chase", False), "setup_quality": x10.get("setup_quality", "WEAK"),
                    "trend": analysis.get("trend", "Neutral"), "momentum": analysis.get("momentum", "Neutral"),
                    "rsi": analysis.get("rsi", 0), "ema20": analysis.get("ema20", 0), "ema50": analysis.get("ema50", 0),
                    "ema200": analysis.get("ema200", 0), "macd": analysis.get("macd", 0), "macd_signal": analysis.get("macd_signal", 0),
                    "macd_histogram": analysis.get("macd_histogram", 0), "adx": analysis.get("adx", 0),
                    "plus_di": analysis.get("plus_di", 0), "minus_di": analysis.get("minus_di", 0),
                    "support": analysis.get("support", 0), "resistance": analysis.get("resistance", 0),
                    "volume_ratio": analysis.get("volume_ratio", 0), "atr": analysis.get("atr", 0),
                    "52_week_high": analysis.get("52_week_high", 0), "52_week_low": analysis.get("52_week_low", 0),
                    "scan_time": 0, "data_source": "YAHOO FALLBACK",
                }
                cls._yahoo_cache[cache_key] = {"saved_at": time.time(), "result": result}
                return result
        except Exception as error:
            if cls._is_yahoo_rate_limited(error):
                cls._activate_yahoo_cooldown(error)
            print(f"[FALLBACK] {symbol} ERROR: {error}")
            return None

    def _fallback_yfinance_scan(self, limit=10):
        symbols = FALLBACK_STOCKS[:max(1, int(limit))]
        results = []
        # Yahoo requests are deliberately sequential: parallel fallback calls can
        # amplify 429/crumb restrictions from a shared cloud IP.
        for symbol in symbols:
            if self._yahoo_is_cooling_down():
                break
            result = self._yahoo_candidate(symbol)
            if result:
                results.append(result)
        return self._qualified_shortlist(results, limit)

    def _get_index_snapshots(self):
        definitions = [{"name": name, **definition} for name, definition in INDEX_DEFINITIONS.items()]
        quote_result = self.service.get_quotes(definitions)
        quotes = {(str(q.get("exchange")), str(q.get("token", q.get("symbolToken", "")))): q for q in quote_result.get("quotes", [])} if quote_result.get("success") else {}
        snapshots = []
        for item in definitions:
            key = (item["exchange"], str(item["token"]))
            q = quotes.get(key, {})
            price = float(q.get("ltp", 0) or 0)
            close = float(q.get("close", 0) or 0)
            change = price - close if close else 0
            change_pct = change / close * 100 if close else 0
            high = float(q.get("high", 0) or 0)
            low = float(q.get("low", 0) or 0)
            support, resistance = low, high
            # Live quote high/low are sufficient here; avoid eight extra candle calls per refresh.
            if price > 0 and support <= 0:
                support = price * 0.99
            if price > 0 and resistance <= price:
                resistance = max(price * 1.01, high)
            snapshots.append(build_index_snapshot(item["name"], price, support, resistance, change, change_pct))

        if not any(float(item.get("price", 0) or 0) > 0 for item in snapshots):
            fallback = []
            for name, ticker in FALLBACK_INDICES.items():
                try:
                    history = yf.Ticker(ticker).history(period="1mo", interval="1d", auto_adjust=False)
                    if history is None or history.empty:
                        continue
                    closes = history["Close"].dropna()
                    highs = history["High"].dropna()
                    lows = history["Low"].dropna()
                    if closes.empty:
                        continue
                    price = float(closes.iloc[-1])
                    previous = float(closes.iloc[-2]) if len(closes) > 1 else price
                    change = price - previous
                    change_pct = change / previous * 100 if previous else 0
                    support = float(lows.tail(20).min()) if not lows.empty else price * 0.99
                    resistance = float(highs.tail(20).max()) if not highs.empty else price * 1.01
                    fallback.append(build_index_snapshot(name, price, support, resistance, change, change_pct))
                except Exception as error:
                    print(f"[INDEX-FALLBACK] {name} ERROR: {error}")
            if fallback:
                snapshots = fallback
        return snapshots

    def scan_market(self, limit=30, include_indices=True):
        start = time.time()
        requested_limit = max(1, int(limit))
        scan_limit = min(requested_limit, 10)

        login = self.service.login()
        if not login.get("success"):
            print("[X10] Angel login unavailable; using market-data fallback.")
            fallback_results = self._fallback_yfinance_scan(scan_limit)
            return {"success": True, "message": "Angel One unavailable; showing fallback market-data candidates.", "stocks": fallback_results, "top_opportunities": fallback_results[:5], "count": len(fallback_results), "scanned": len(fallback_results), "successful": len(fallback_results), "manual_count": 0, "time_seconds": round(time.time() - start, 2), "indices": self._get_index_snapshots() if include_indices else []}

        cache = self.instrument_manager.load_cache()
        if not cache.get("success"):
            print("[X10] Instrument master unavailable; using market-data fallback:", cache.get("message"))
            fallback_results = self._fallback_yfinance_scan(scan_limit)
            return {"success": True, "message": "Instrument master unavailable; showing fallback market-data candidates.", "stocks": fallback_results, "top_opportunities": fallback_results[:5], "count": len(fallback_results), "scanned": len(fallback_results), "successful": len(fallback_results), "manual_count": 0, "time_seconds": round(time.time() - start, 2), "indices": self._get_index_snapshots() if include_indices else []}

        universe = self.instrument_manager.get_nse_equities()
        quote_universe = self._select_quote_universe(universe, self.quote_universe_size)
        if not quote_universe:
            print("[X10] NSE equity universe is empty; using market-data fallback.")
            fallback_results = self._fallback_yfinance_scan(scan_limit)
            return {"success": True, "message": "NSE equity universe unavailable; showing fallback market-data candidates.", "stocks": fallback_results, "top_opportunities": fallback_results[:5], "count": len(fallback_results), "scanned": len(fallback_results), "successful": len(fallback_results), "manual_count": 0, "time_seconds": round(time.time() - start, 2), "indices": self._get_index_snapshots() if include_indices else []}
        quote_result = self.service.get_quotes(quote_universe)
        candidates = []
        if quote_result.get("success"):
            for q in quote_result.get("quotes", []):
                price = float(q.get("ltp", 0) or 0)
                if not (2 <= price <= 300):
                    continue
                volume = float(q.get("tradeVolume", q.get("tradevolume", q.get("volume", 0))) or 0)
                if volume < self.min_daily_volume:
                    continue
                q["name"] = q.get("name") or q.get("symbol", "")
                q["symbol"] = q.get("symbol") or q.get("tradingsymbol", "")
                candidates.append((volume, q))
        if not candidates:
            print("[X10] Angel quote scan returned no candidates:", quote_result.get("message", "no valid quotes"), "Using fallback market-data scan.")
            fallback_results = self._fallback_yfinance_scan(scan_limit)
            return {"success": True, "message": "Angel quote scan returned no candidates; showing fallback market-data candidates.", "stocks": fallback_results, "top_opportunities": fallback_results[:5], "count": len(fallback_results), "scanned": len(fallback_results), "successful": len(fallback_results), "manual_count": 0, "time_seconds": round(time.time() - start, 2), "indices": self._get_index_snapshots() if include_indices else []}

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        selected = [item for _, item in candidates[:scan_limit]]
        results = []
        for offset in range(0, len(selected), self.batch_size):
            results.extend(self._analyze_batch(selected[offset:offset + self.batch_size]))
            if self.delay:
                time.sleep(self.delay)
        results = self._rank_results(results)
        if not results:
            print("[X10] Angel One quotes were received but historical analysis produced no stocks; trying Yahoo fallback.")
            fallback_results = self._fallback_yfinance_scan(scan_limit)
            if fallback_results:
                return {"success": True, "message": "Angel One historical data unavailable; showing clearly labelled Yahoo fallback candidates.", "stocks": fallback_results, "top_opportunities": fallback_results[:5], "count": len(fallback_results), "scanned": len(selected), "successful": len(fallback_results), "manual_count": 0, "time_seconds": round(time.time() - start, 2), "indices": self._get_index_snapshots() if include_indices else []}
        top_results = self._qualified_shortlist(results, 10)
        actionable_symbols = {str(item.get("symbol", "")).upper() for item in top_results}
        watchlist_stocks = [
            item for item in results
            if str(item.get("symbol", "")).upper() not in actionable_symbols
        ][:50]
        no_opportunity = bool(results) and not bool(top_results)
        if no_opportunity:
            print("[X10] Analysis completed, but no stocks passed strict shortlist rules: score >=70, bullish trend, positive momentum, no chase and R:R >= 1:2.")

        analyzed_symbols = {str(item.get("symbol", "")).upper() for item in results}
        manual_stocks = []
        for _, q in candidates:
            symbol = str(q.get("symbol", "")).upper()
            if not symbol or symbol in analyzed_symbols:
                continue
            manual_stocks.append({"symbol": symbol, "token": str(q.get("token", q.get("symbolToken", ""))), "name": q.get("name") or symbol, "price": float(q.get("ltp", 0) or 0), "x10_score": -1, "signal": "MANUAL", "momentum": "Awaiting technical validation", "trend": "Awaiting technical validation", "setup_quality": "QUOTE VALIDATED", "risk_reward": "—", "manual_only": True, "data_source": "ANGEL ONE QUOTE"})
            if len(manual_stocks) >= 50:
                break

        indices = self._get_index_snapshots() if include_indices else []
        elapsed = round(time.time() - start, 2)
        gc.collect()
        return {
            "success": True, "count": len(top_results), "scanned": len(selected),
            "successful": len(top_results), "analysis_count": len(results),
            "no_opportunity": no_opportunity,
            "message": (
                "No opportunity available at present. The latest completed scan found no stock meeting all X10 entry, momentum, and 1:2 risk/reward rules."
                if no_opportunity else "X10 market scan completed."
            ),
            "manual_count": len(manual_stocks), "time_seconds": elapsed,
            "stocks": top_results, "watchlist_stocks": watchlist_stocks,
            "manual_stocks": manual_stocks,
            "top_opportunities": top_results, "indices": indices
        }
