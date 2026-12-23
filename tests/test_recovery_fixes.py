import inspect
import os
import unittest
from unittest.mock import patch

from flask import Flask

from azad_ai import register_azad_ai_routes
from angel_scanner import AngelScanner


class FakeOpenAIResponse:
    ok = True
    status_code = 200

    @staticmethod
    def json():
        return {"output_text": "Test answer from AZAD AI PLUS."}


class RecoveryFixTests(unittest.TestCase):
    def make_app(self):
        app = Flask(__name__)
        app.secret_key = "test-secret"
        register_azad_ai_routes(app, lambda: {
            "stocks": [{"symbol": "TEST", "x10_score": 82}],
            "indices": [],
            "scan_stage": "completed",
        })
        return app

    def test_ai_endpoint_requires_login(self):
        response = self.make_app().test_client().post(
            "/api/ai-assistant", json={"message": "Analyse the market"}
        )
        self.assertEqual(response.status_code, 401)

    def test_ai_endpoint_reports_missing_configuration(self):
        app = self.make_app()
        client = app.test_client()
        with client.session_transaction() as session:
            session["authenticated"] = True
        with patch.dict(os.environ, {}, clear=True):
            response = client.post(
                "/api/ai-assistant", json={"message": "Analyse the market"}
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("AZAD_AI_MODEL", response.get_json()["message"])

    def test_ai_endpoint_returns_provider_answer(self):
        app = self.make_app()
        client = app.test_client()
        with client.session_transaction() as session:
            session["authenticated"] = True
        with patch.dict(os.environ, {
            "AZAD_AI_API_KEY": "test-key",
            "AZAD_AI_MODEL": "test-model",
        }):
            with patch("azad_ai.requests.post", return_value=FakeOpenAIResponse()):
                response = client.post(
                    "/api/ai-assistant", json={"message": "Analyse the market"}
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["answer"], "Test answer from AZAD AI PLUS.")

    def test_yahoo_candidate_is_a_single_classmethod(self):
        bound = AngelScanner._yahoo_candidate
        self.assertTrue(inspect.ismethod(bound))
        self.assertTrue(inspect.isfunction(bound.__func__))


if __name__ == "__main__":
    unittest.main()
