"""Tests for the LLM summarisation layer and its offline fallback."""

import json
import os
import unittest
from unittest import mock

from tasks import summarization


ARTICLE = (
    "Rust 1.80 shipped a new range pattern syntax and stabilised lazy cell. "
    "The release also improves the borrow checker diagnostics and reduces "
    "compile times for large workspaces. Maintainers say the next release "
    "will focus on async closures. Rust remains one of the most loved "
    "programming languages in developer surveys."
)


class ParseJsonTest(unittest.TestCase):
    def test_parses_plain_json(self):
        self.assertEqual(
            summarization.parse_json_object('{"summary": "hi"}'), {"summary": "hi"}
        )

    def test_parses_fenced_json(self):
        raw = '```json\n{"summary": "hi", "tags": ["rust"]}\n```'
        self.assertEqual(
            summarization.parse_json_object(raw),
            {"summary": "hi", "tags": ["rust"]},
        )

    def test_parses_json_wrapped_in_prose(self):
        raw = 'Here you go:\n{"summary": "hi"}\nHope that helps!'
        self.assertEqual(summarization.parse_json_object(raw), {"summary": "hi"})

    def test_rejects_garbage(self):
        self.assertIsNone(summarization.parse_json_object("not json"))
        self.assertIsNone(summarization.parse_json_object(""))


class SummariseTest(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("GEMINI_API_KEY", None)
        mock.patch.object(summarization, "REQUEST_ATTEMPTS", 1).start()
        self.addCleanup(mock.patch.stopall)

    def test_falls_back_to_extractive_without_api_key(self):
        result = summarization.summarise(ARTICLE, title="Rust 1.80")
        self.assertEqual(result["method"], "extractive")
        self.assertTrue(result["summary"])
        self.assertTrue(result["tags"])
        self.assertGreater(result["word_count"], 0)
        self.assertEqual(result["reading_time_minutes"], 1)

    def test_empty_content(self):
        result = summarization.summarise("", title="Nothing")
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["method"], "none")

    def test_uses_gemini_when_configured(self):
        payload = {"summary": "Rust 1.80 adds range patterns.", "tags": ["Rust", "iOS"]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with mock.patch.object(
                summarization, "_generate", return_value=json.dumps(payload)
            ):
                result = summarization.summarise(ARTICLE, title="Rust 1.80")
        self.assertEqual(result["method"], "gemini")
        self.assertEqual(result["summary"], payload["summary"])
        self.assertEqual(result["tags"], ["rust", "ios"])

    def test_bad_model_output_falls_back(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with mock.patch.object(summarization, "_generate", return_value="oops"):
                result = summarization.summarise(ARTICLE)
        self.assertEqual(result["method"], "extractive")

    def test_model_exception_falls_back(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with mock.patch.object(
                summarization, "_generate", side_effect=RuntimeError("boom")
            ):
                result = summarization.summarise(ARTICLE)
        self.assertEqual(result["method"], "extractive")
        self.assertTrue(result["summary"])


if __name__ == "__main__":
    unittest.main()
