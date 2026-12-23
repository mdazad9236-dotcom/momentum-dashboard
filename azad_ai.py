"""AZAD AI PLUS conversational endpoint.

Uses the OpenAI Responses API server-side. API credentials are never returned
to the browser. Market context is read from the existing X10 in-memory snapshot.
"""
from __future__ import annotations

import os
import requests
from flask import jsonify, request, session


def _extract_output_text(payload):
    if isinstance(payload, dict) and payload.get("output_text"):
        return str(payload["output_text"]).strip()
    parts = []
    for item in (payload.get("output") or []) if isinstance(payload, dict) else []:
        for content in (item.get("content") or []) if isinstance(item, dict) else []:
            if isinstance(content, dict) and content.get("text"):
                parts.append(str(content["text"]))
    return "\n".join(parts).strip()


def _compact_market_context(snapshot):
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    stocks = []
    for stock in (snapshot.get("stocks") or [])[:10]:
        if not isinstance(stock, dict):
            continue
        stocks.append({
            key: stock.get(key) for key in (
                "symbol", "name", "price", "x10_score", "signal", "trend",
                "momentum", "entry_low", "entry_high", "stop_loss",
                "target_1", "target_2", "risk_reward", "data_source"
            ) if stock.get(key) is not None
        })
    indices = []
    for item in (snapshot.get("indices") or [])[:6]:
        if not isinstance(item, dict):
            continue
        indices.append({
            key: item.get(key) for key in (
                "name", "price", "change", "change_percent", "bias",
                "support", "resistance"
            ) if item.get(key) is not None
        })
    return {
        "scanner_stage": snapshot.get("scan_stage", "unknown"),
        "scanner_refreshing": bool(snapshot.get("refreshing")),
        "scanner_last_error": snapshot.get("last_error"),
        "stocks": stocks,
        "indices": indices,
    }


def register_azad_ai_routes(flask_app, snapshot_provider):
    if "azad_ai_assistant" in flask_app.view_functions:
        return

    @flask_app.route("/api/ai-assistant", methods=["POST"], endpoint="azad_ai_assistant")
    def azad_ai_assistant():
        if session.get("authenticated") is not True:
            return jsonify({"success": False, "message": "Authentication required."}), 401

        body = request.get_json(silent=True) or {}
        message = str(body.get("message") or "").strip()
        if not message:
            return jsonify({"success": False, "message": "Please enter a question."}), 400
        if len(message) > 2000:
            return jsonify({"success": False, "message": "Question is too long. Maximum 2,000 characters."}), 413

        api_key = os.getenv("AZAD_AI_API_KEY") or os.getenv("OPENAI_API_KEY")
        model = os.getenv("AZAD_AI_MODEL")
        if not api_key or not model:
            missing = []
            if not api_key:
                missing.append("AZAD_AI_API_KEY or OPENAI_API_KEY")
            if not model:
                missing.append("AZAD_AI_MODEL")
            return jsonify({
                "success": False,
                "message": "AZAD AI PLUS is not configured. Add " + " and ".join(missing) + " in Render environment variables."
            }), 503

        try:
            market_context = _compact_market_context(snapshot_provider())
        except Exception as error:
            print("[AZAD AI] Market context unavailable:", error)
            market_context = {"message": "Live X10 market snapshot is currently unavailable."}

        instructions = (
            "You are AZAD AI PLUS, the user's market-analysis assistant inside the X10 dashboard. "
            "Use the supplied X10 snapshot when relevant, distinguish live data from unavailable or stale data, "
            "and never invent prices, indicators, news, or provider status. If market data is empty or stale, "
            "say so clearly and do not manufacture stock picks. Explain risk, entry, stop-loss and exits when "
            "the data supports them. Do not promise returns or present predictions as certainty. "
            "This is educational decision support, not personalized guaranteed financial advice."
        )
        prompt = (
            f"Current X10 market context (JSON):\n{market_context}\n\n"
            f"User question:\n{message}"
        )
        try:
            response = requests.post(
                "https://api.openai.com/v1/responses",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "instructions": instructions,
                    "input": prompt,
                },
                timeout=(8, 45),
            )
            try:
                payload = response.json()
            except Exception:
                payload = {"error": {"message": response.text[:500]}}
            if not response.ok:
                detail = ((payload.get("error") or {}).get("message")
                          if isinstance(payload, dict) else None)
                print(f"[AZAD AI] Provider returned HTTP {response.status_code}: {detail or 'no detail'}")
                return jsonify({
                    "success": False,
                    "message": "AI provider request failed (HTTP " + str(response.status_code) + "). Check AZAD_AI_MODEL and provider credentials in Render."
                }), 502
            answer = _extract_output_text(payload)
            if not answer:
                return jsonify({"success": False, "message": "AI provider returned an empty answer."}), 502
            return jsonify({"success": True, "answer": answer, "model": model})
        except requests.Timeout:
            return jsonify({"success": False, "message": "AZAD AI PLUS timed out while contacting the AI provider. Please try again."}), 504
        except requests.RequestException as error:
            print("[AZAD AI] Network error:", error)
            return jsonify({"success": False, "message": "AZAD AI PLUS could not connect to its AI provider."}), 502
        except Exception as error:
            print("[AZAD AI] Unexpected error:", error)
            return jsonify({"success": False, "message": "AZAD AI PLUS encountered an internal error."}), 500
