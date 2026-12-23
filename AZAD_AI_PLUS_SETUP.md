# X10 provider recovery and AZAD AI PLUS setup

## Provider scheduling changes

The X10 stock scan is now scheduled before optional index refresh work. Index refreshes defer while a stock scan is active, and both workers use bounded waits for the shared Angel One provider slot. If the stock scan cannot acquire that slot within the configured wait, it attempts the independent Yahoo fallback rather than remaining stuck indefinitely.

Optional Render environment variable:

- `X10_PROVIDER_SCAN_WAIT_SECONDS`: seconds the stock scanner waits for the shared Angel One provider slot (default 25; minimum 10).

The Yahoo fallback classmethod decorator defect in `angel_scanner.py` is also corrected.

## AZAD AI PLUS configuration

The dashboard chat now has an authenticated `POST /api/ai-assistant` backend route. It uses the OpenAI Responses API server-side and includes a compact snapshot of available X10 stocks and indices. API credentials are never sent to the browser.

Add these environment variables in Render:

- `AZAD_AI_API_KEY`: OpenAI API key. Alternatively, the existing `OPENAI_API_KEY` can be used.
- `AZAD_AI_MODEL`: a model identifier enabled for the API key and compatible with the OpenAI Responses API.

The model is intentionally explicit rather than assuming that an arbitrary model name is available to the account. If either setting is missing, the endpoint returns a clear HTTP 503 configuration message.

## Verification after deployment

1. Sign in to the X10 dashboard.
2. Open `/api/scan` and confirm that `scan_stage` progresses beyond `waiting_for_provider`. A successful scan should populate `stocks` and update `last_success_at`.
3. Send a chat message through AZAD AI PLUS. The browser sends an authenticated POST request; opening the endpoint directly as a GET request is not a valid chat test.
4. If the AI request fails, check Render logs for the `[AZAD AI]` diagnostic and verify the model identifier and API key configuration.

These changes do not deploy the application, alter the X10 scoring engine, or merge any pull request.
