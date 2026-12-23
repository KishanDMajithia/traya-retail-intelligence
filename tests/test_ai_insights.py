"""Tests for the AI summary. No API key or internet needed: Gemini is mocked.

Run from the project folder:

    python -m unittest discover tests
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai_insights  # noqa: E402
from analytics import analyze  # noqa: E402

RESULT = analyze(pd.read_excel(ROOT / "data" / "traya_input.xlsx", sheet_name="Traya Hair Care", header=4))
FACTS = ai_insights.build_facts(RESULT)


class AiSummaryTests(unittest.TestCase):

    def test_facts_are_small_and_rounded(self):
        self.assertLessEqual(len(FACTS["outlets_needing_action"]), 5)
        self.assertRegex(FACTS["network"]["conversion"], r"^\d+\.\d%$")

    def test_no_key_uses_rule_based_summary(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            summary = ai_insights.generate_summary(RESULT)
        self.assertEqual(summary["source"], "rule-based")
        self.assertTrue(summary["bullets"])

    def test_rule_based_summary_passes_number_check(self):
        bullets = ai_insights.rule_based_summary(FACTS)
        self.assertEqual(ai_insights.unsupported_numbers(bullets, FACTS), [])

    def test_ai_text_with_real_numbers_is_accepted(self):
        top = FACTS["outlets_needing_action"][0]
        reply = (f"- {top['outlet']} needs action: conversion {top['conversion']} "
                 f"vs peer {top['peer_conversion']}.\n"
                 f"- Network conversion was {FACTS['network']['conversion']}.")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}), \
                mock.patch.object(ai_insights, "call_gemini", return_value=reply):
            summary = ai_insights.generate_summary(RESULT)
        self.assertEqual(summary["source"], "gemini")
        self.assertEqual(len(summary["bullets"]), 2)

    def test_ai_text_with_made_up_number_is_rejected(self):
        reply = "- Conversion jumped to 97.3% this week."
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}), \
                mock.patch.object(ai_insights, "call_gemini", return_value=reply):
            summary = ai_insights.generate_summary(RESULT)
        self.assertEqual(summary["source"], "rule-based")
        self.assertIn("97.3", summary["note"])

    def test_failed_call_falls_back(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}), \
                mock.patch.object(ai_insights, "call_gemini", side_effect=TimeoutError):
            summary = ai_insights.generate_summary(RESULT)
        self.assertEqual(summary["source"], "rule-based")

    def test_http_error_shows_status_and_hides_key(self):
        import io, urllib.error
        body = b'{"error": {"code": 404, "status": "NOT_FOUND", "message": "models/x is not found. key=SECRET"}}'
        err = urllib.error.HTTPError("url", 404, "Not Found", {}, io.BytesIO(body))
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "SECRET"}), \
                mock.patch.object(ai_insights, "call_gemini", side_effect=err):
            summary = ai_insights.generate_summary(RESULT)
        self.assertIn("HTTP 404 NOT_FOUND", summary["note"])
        self.assertNotIn("SECRET", summary["note"])

    def test_busy_model_retries_then_uses_backup_model(self):
        import io, urllib.error
        top = FACTS["outlets_needing_action"][0]
        good = f"- {top['outlet']} needs action: conversion {top['conversion']}."

        def busy():
            return urllib.error.HTTPError("url", 503, "Unavailable", {}, io.BytesIO(
                b'{"error": {"status": "UNAVAILABLE", "message": "high demand"}}'))

        calls = []

        def fake_call(facts, key, model):
            calls.append(model)
            if model == "gemini-3.5-flash":
                raise busy()
            return good

        env = {"GEMINI_API_KEY": "test", "GEMINI_MODEL": "gemini-3.5-flash",
               "GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite", "GEMINI_RETRIES": "3"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ai_insights, "call_gemini", side_effect=fake_call), \
                mock.patch.object(ai_insights.time, "sleep"):
            summary = ai_insights.generate_summary(RESULT)
        self.assertEqual(calls, ["gemini-3.5-flash"] * 3 + ["gemini-3.1-flash-lite"])
        self.assertEqual(summary["source"], "gemini")
        self.assertEqual(summary["model"], "gemini-3.1-flash-lite")


if __name__ == "__main__":
    unittest.main()
