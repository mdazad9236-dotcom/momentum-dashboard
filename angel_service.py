import os
import threading
import time
import sys
from datetime import datetime, timedelta

import pandas as pd
import pyotp
from SmartApi import SmartConnect


class AngelOneService:
    # Share one authenticated SmartConnect session across all service instances
    # in the Flask process. The app runs index refresh and X10 scan workers in
    # separate threads; creating separate Angel sessions from those workers can
    # trigger Angel One's login-rate limit.
    _session_lock = threading.RLock()
    _shared_api = None
    _shared_logged_in = False
    _shared_client_code = None
    _quote_cooldown_until = 0.0
    _quote_cooldown_lock = threading.RLock()
    _provider_block_seconds = 300
    _rate_limit_cooldown_seconds = 90

    @staticmethod
    def _provider_block_duration(message, error_code=""):
        text = str(message or "").lower()
        code = str(error_code or "").upper()
        if code == "AB1021" or "too many requests" in text or "429" in text or "rate limit" in text or "rate exceeded" in text:
            return AngelOneService._rate_limit_cooldown_seconds
        if "403" in text or "access denied" in text or "exceeding access rate" in text or "forbidden" in text:
            return AngelOneService._provider_block_seconds
        return 0

    @classmethod
    def _activate_quote_cooldown(cls, seconds, reason):
        if seconds <= 0:
            return
        with cls._quote_cooldown_lock:
            cls._quote_cooldown_until = max(cls._quote_cooldown_until, time.time() + seconds)
        print(f"[ANGEL QUOTES] Provider cooldown activated for {seconds}s: {reason}")

    def __init__(self):
        self.api_key = os.getenv("ANGEL_API_KEY")
        self.client_code = os.getenv("ANGEL_CLIENT_CODE")
        self.password = os.getenv("ANGEL_PASSWORD")
        self.totp_secret = os.getenv("ANGEL_TOTP_SECRET")
        self.smart_api = None
        self.logged_in = False
        # app.py creates the Flask application before instantiating this service.
        # Register Chart AI, Phase 1, and chart resilience at that point without
        # exposing any provider key to the browser.
        try:
            app_module = sys.modules.get("app")
            flask_app = getattr(app_module, "app", None)
            if flask_app is not None:
                from chart_ai import register_chart_ai_routes
                register_chart_ai_routes(flask_app)
                from phase1_core import register_phase1_routes
                register_phase1_routes(flask_app)
                from chart_resilience import register_chart_resilience, install_fetch_resilience_script
                register_chart_resilience(flask_app)
                if not flask_app.config.get("X10_CHART_RESILIENCE_HTML_HOOK"):
                    flask_app.config["X10_CHART_RESILIENCE_HTML_HOOK"] = True
                    flask_app.after_request(lambda response: install_fetch_resilience_script(flask_app, response))
        except Exception as error:
            print("STARTUP ROUTE REGISTRATION WARNING:", error)

    def login(self):
        with AngelOneService._session_lock:
            if (
                AngelOneService._shared_logged_in
                and AngelOneService._shared_api is not None
                and AngelOneService._shared_client_code == self.client_code
            ):
                self.smart_api = AngelOneService._shared_api
                self.logged_in = True
                return {"success": True, "message": "Angel One shared session already active."}

            missing = [
                name for name, value in (
                    ("ANGEL_API_KEY", self.api_key),
                    ("ANGEL_CLIENT_CODE", self.client_code),
                    ("ANGEL_PASSWORD", self.password),
                    ("ANGEL_TOTP_SECRET", self.totp_secret),
                ) if not value
            ]
            if missing:
                return {"success": False, "message": "Missing Angel One environment variables: " + ", ".join(missing)}

            last_error = None
            for attempt in range(1, 3):
                try:
                    self.smart_api = SmartConnect(api_key=self.api_key)
                    self.smart_api.timeout = 20
                    response = self.smart_api.generateSession(
                        self.client_code,
                        self.password,
                        pyotp.TOTP(self.totp_secret).now(),
                    )
                    if response and response.get("status"):
                        AngelOneService._shared_api = self.smart_api
                        AngelOneService._shared_logged_in = True
                        AngelOneService._shared_client_code = self.client_code
                        self.logged_in = True
                        return {"success": True, "message": "Angel One login successful."}

                    message = (response or {}).get("message", "Angel One login failed.")
                    last_error = message
                    if "access denied" in str(message).lower() or "rate" in str(message).lower():
                        if attempt < 2:
                            time.sleep(3)
                            continue
                    break
                except Exception as error:
                    last_error = str(error)
                    if "access denied" in last_error.lower() or "rate" in last_error.lower():
                        if attempt < 2:
                            time.sleep(3)
                            continue
                    break

            self.smart_api = None
            self.logged_in = False
            AngelOneService._shared_api = None
            AngelOneService._shared_logged_in = False
            return {"success": False, "message": f"Angel One login error: {last_error or 'login failed.'}"}

    @staticmethod
    def _is_session_expired(message, error_code=""):
        text = str(message or "").lower()
        code = str(error_code or "").upper()
        return (
            code in ("AB1010", "AB1004")
            or any(term in text for term in (
                "token expired", "invalid token", "session expired",
                "jwt expired", "invalid session", "unauthorized",
            ))
        )

    def _call_with_session_recovery(self, method_name, *args, **kwargs):
        """Retry a provider call once after an explicit expired/invalid-session response."""
        method = getattr(self.smart_api, method_name)
        try:
            response = method(*args, **kwargs)
        except Exception as error:
            if not self._is_session_expired(error):
                raise
            response = {"status": False, "message": str(error), "errorcode": ""}
        if response and response.get("status"):
            return response
        message = (response or {}).get("message", "")
        error_code = (response or {}).get("errorcode", "")
        if not self._is_session_expired(message, error_code):
            return response

        with AngelOneService._session_lock:
            if AngelOneService._shared_api is self.smart_api:
                AngelOneService._shared_api = None
                AngelOneService._shared_logged_in = False
                AngelOneService._shared_client_code = None
            self.smart_api = None
            self.logged_in = False
        login_result = self.login()
        if not login_result.get("success"):
            return {
                "status": False,
                "message": "Angel One session expired and re-login failed: "
                           + login_result.get("message", "unknown login error"),
                "errorcode": error_code,
            }
        try:
            return getattr(self.smart_api, method_name)(*args, **kwargs)
        except Exception as error:
            return {"status": False, "message": str(error), "errorcode": ""}

    def get_market_data_service(self):
        login_result = self.login()
        if not login_result.get("success"):
            return login_result
        return {"success": True, "service": self}

    def get_quotes(self, instruments):
        """Fetch quotes in provider-sized batches and report partial/total failures accurately."""
        if time.time() < AngelOneService._quote_cooldown_until:
            wait_left = max(1, int(AngelOneService._quote_cooldown_until - time.time()))
            return {"success": False, "message": f"Angel One quote API cooling down after provider restriction ({wait_left}s).", "quotes": [], "failed_batches": 0}
        login_result = self.login()
        if not login_result.get("success"):
            return {"success": False, "message": login_result.get("message", "Angel One login failed."), "quotes": [], "failed_batches": 0}
        if not instruments:
            return {"success": True, "message": "No instruments requested.", "quotes": [], "failed_batches": 0}
        grouped, lookup = {}, {}
        for item in instruments:
            if not isinstance(item, dict):
                continue
            exchange = str(item.get("exchange", "NSE")).upper().strip()
            token = str(item.get("token", "")).strip()
            if token:
                grouped.setdefault(exchange, [])
                if token not in grouped[exchange]:
                    grouped[exchange].append(token)
                lookup[(exchange, token)] = item
        if not grouped:
            return {"success": False, "message": "No valid instrument tokens were supplied.", "quotes": [], "failed_batches": 0}
        quotes, errors, total_batches = [], [], 0
        try:
            with AngelOneService._quote_lock:
                for exchange, tokens in grouped.items():
                    for offset in range(0, len(tokens), 50):
                        total_batches += 1
                        try:
                            response = self._call_with_session_recovery(
                                "getMarketData", "FULL", {exchange: tokens[offset:offset + 50]}
                            )
                            if not response or not response.get("status"):
                                message = (response or {}).get("message", "Unknown market-data error.")
                                error_code = (response or {}).get("errorcode", "")
                                cooldown = AngelOneService._provider_block_duration(message, error_code)
                                if cooldown:
                                    AngelOneService._activate_quote_cooldown(cooldown, f"{message} ({error_code})")
                                errors.append(f"{exchange} batch {total_batches}: {message}")
                                if cooldown:
                                    break
                                continue
                            fetched = (response.get("data") or {}).get("fetched") or []
                            for quote in fetched:
                                token = str(quote.get("symbolToken", quote.get("symboltoken", "")))
                                if token:
                                    quotes.append({**lookup.get((exchange, token), {}), **quote, "token": token, "exchange": exchange})
                        except Exception as error:
                            cooldown = AngelOneService._provider_block_duration(error)
                            if cooldown:
                                AngelOneService._activate_quote_cooldown(cooldown, error)
                            errors.append(f"{exchange} batch {total_batches}: {error}")
                            if cooldown:
                                break
                    if time.time() < AngelOneService._quote_cooldown_until:
                        break
            if quotes:
                message = ""
                if errors:
                    message = f"Partial quote response: {len(quotes)} quotes received; {len(errors)} batch(es) failed."
                    print("[ANGEL QUOTES]", message, "|", " | ".join(errors[:3]))
                return {"success": True, "message": message, "quotes": quotes, "requested": sum(len(tokens) for tokens in grouped.values()), "received": len(quotes), "failed_batches": len(errors)}
            message = "Angel One returned no quotes."
            if errors:
                message += " " + " | ".join(errors[:3])
            return {"success": False, "message": message, "quotes": [], "requested": sum(len(tokens) for tokens in grouped.values()), "received": 0, "failed_batches": len(errors) or total_batches}
        except Exception as error:
            return {"success": False, "message": str(error), "quotes": [], "failed_batches": len(errors) + 1}

    def get_quote(self, symbol, token, exchange="NSE"):
        result = self.get_quotes([{"symbol": symbol, "token": token, "exchange": exchange}])
        row = result.get("quotes", [{}])[0] if result.get("quotes") else {}
        return {"success": bool(result.get("success") and row), "symbol": symbol, "token": str(token), "exchange": exchange, "data": {"fetched": [row] if row else []}, "message": result.get("message", "")}

    def get_ltp(self, exchange, tradingsymbol, symboltoken):
        result = self.get_quote(tradingsymbol, symboltoken, exchange)
        fetched = (result.get("data") or {}).get("fetched") or []
        if not result.get("success") or not fetched:
            return {"success": False, "message": result.get("message", "No LTP data returned by Angel One."), "data": result}
        return {"success": True, "exchange": exchange, "tradingsymbol": tradingsymbol, "symboltoken": str(symboltoken), "ltp": fetched[0].get("ltp", 0), "data": fetched[0]}

    # Serialize and cache candle requests to avoid Angel One AB1021 rate limits.
    _quote_lock = threading.RLock()
    _history_lock = threading.RLock()
    _history_cache = {}
    _history_cache_ttl = 1800
    _history_next_request_at = 0.0
    _history_cooldown_until = 0.0
    _history_min_interval = 1.6
    _history_max_days = {"ONE_MINUTE": 30, "THREE_MINUTE": 60, "FIVE_MINUTE": 100, "TEN_MINUTE": 100, "FIFTEEN_MINUTE": 200, "THIRTY_MINUTE": 200, "ONE_HOUR": 400, "ONE_DAY": 2000}

    def get_historical_data(self, symbol, token, days=200, interval="ONE_DAY", exchange="NSE"):
        login_result = self.login()
        if not login_result.get("success"):
            return {"success": False, "message": login_result.get("message", "Angel One login failed."), "data": []}

        interval_key = str(interval).upper()
        max_days = AngelOneService._history_max_days.get(interval_key, 120)
        requested_days = max(1, min(int(days), max_days))
        cache_key = (str(exchange), str(token), interval_key, requested_days)
        now = time.time()
        with AngelOneService._history_lock:
            cached = AngelOneService._history_cache.get(cache_key)
            if cached and now - cached["saved_at"] < AngelOneService._history_cache_ttl:
                return dict(cached["result"])
            if now < AngelOneService._history_cooldown_until:
                wait_left = round(AngelOneService._history_cooldown_until - now)
                return {"success": False, "message": f"Angel One historical API cooling down after rate limit ({wait_left}s).", "data": []}

            wait_for = AngelOneService._history_next_request_at - now
            if wait_for > 0:
                time.sleep(wait_for)
            try:
                from zoneinfo import ZoneInfo
                to_date = datetime.now(ZoneInfo("Asia/Kolkata"))
            except Exception:
                to_date = datetime.now()
            from_date = to_date - timedelta(days=requested_days)
            try:
                response = self._call_with_session_recovery("getCandleData", {
                    "exchange": exchange, "symboltoken": str(token), "interval": interval,
                    "fromdate": from_date.strftime("%Y-%m-%d %H:%M"),
                    "todate": to_date.strftime("%Y-%m-%d %H:%M")
                })
                AngelOneService._history_next_request_at = time.time() + AngelOneService._history_min_interval
                if not response or not response.get("status"):
                    message = (response or {}).get("message", "Historical data request failed.")
                    error_code = str((response or {}).get("errorcode", ""))
                    cooldown = AngelOneService._provider_block_duration(message, error_code)
                    if cooldown:
                        AngelOneService._history_cooldown_until = max(AngelOneService._history_cooldown_until, time.time() + cooldown)
                        print(f"[ANGEL HISTORY] Provider restriction for {symbol}; pausing candle requests for {cooldown} seconds: {message}")
                    return {"success": False, "message": message, "data": [], "errorcode": error_code}
                candles = response.get("data") or []
                result = {
                    "success": bool(candles), "symbol": symbol, "token": str(token),
                    "interval": interval, "count": len(candles), "data": candles,
                    "message": "" if candles else "No historical candles found."
                }
                if result["success"]:
                    AngelOneService._history_cache[cache_key] = {"saved_at": time.time(), "result": result}
                    if len(AngelOneService._history_cache) > 500:
                        oldest = sorted(AngelOneService._history_cache.items(), key=lambda item: item[1]["saved_at"])[:100]
                        for old_key, _ in oldest:
                            AngelOneService._history_cache.pop(old_key, None)
                return result
            except Exception as error:
                AngelOneService._history_next_request_at = time.time() + AngelOneService._history_min_interval
                message = str(error)
                cooldown = AngelOneService._provider_block_duration(message)
                if cooldown:
                    AngelOneService._history_cooldown_until = max(AngelOneService._history_cooldown_until, time.time() + cooldown)
                    print(f"[ANGEL HISTORY] Provider restriction for {symbol}; pausing candle requests for {cooldown} seconds: {message}")
                return {"success": False, "message": f"Historical data request failed: {message}", "data": []}

    def get_historical_dataframe(self, symbol, token, days=100, interval="ONE_DAY", exchange="NSE"):
        result = self.get_historical_data(symbol, token, days, interval, exchange)
        if not result.get("success"):
            return None
        try:
            df = pd.DataFrame(result["data"], columns=["Datetime", "Open", "High", "Low", "Close", "Volume"])
            df["Datetime"] = pd.to_datetime(df["Datetime"])
            for column in ["Open", "High", "Low", "Close", "Volume"]:
                df[column] = pd.to_numeric(df[column], errors="coerce")
            df = df.dropna(subset=["Open", "High", "Low", "Close"])
            df = df.set_index("Datetime").sort_index()
            return df[~df.index.duplicated(keep="last")]
        except Exception as error:
            print("Historical dataframe error:", error)
            return None
