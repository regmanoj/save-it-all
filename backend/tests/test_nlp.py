"""Unit tests for the dependency-free NLP helpers."""

import unittest

import nlp


ARTICLE = """The James Webb Space Telescope has spotted the earliest known galaxy,
astronomers announced on Thursday. The galaxy, named JADES-GS-z14-0, formed just
290 million years after the Big Bang. Its light travelled for more than thirteen
billion years to reach the telescope's mirrors. Researchers say the discovery
challenges models of how quickly galaxies assembled in the early universe. The
telescope will keep observing the same patch of sky to find even older galaxies.
Galaxy formation remains one of the biggest open questions in astronomy."""


class NormaliseTagsTest(unittest.TestCase):
    def test_normalises_and_deduplicates(self):
        self.assertEqual(
            nlp.normalise_tags(["#AI", "Machine Learning", "ai", "  "]),
            ["ai", "machine-learning"],
        )

    def test_accepts_a_single_string(self):
        self.assertEqual(nlp.normalise_tags("Read Later"), ["read-later"])

    def test_drops_stopwords_and_numbers(self):
        self.assertEqual(nlp.normalise_tags(["the", "42", "privacy"]), ["privacy"])

    def test_respects_limit(self):
        tags = [f"tag{index}" for index in range(20)]
        self.assertEqual(len(nlp.normalise_tags(tags, limit=3)), 3)


class ExtractiveSummaryTest(unittest.TestCase):
    def test_returns_readable_summary(self):
        summary = nlp.extractive_summary(ARTICLE, title="Webb telescope", max_sentences=2)
        self.assertTrue(summary)
        self.assertIn("galaxy", summary.lower())
        self.assertLessEqual(summary.count("."), 3)

    def test_empty_text(self):
        self.assertEqual(nlp.extractive_summary("   "), "")

    def test_short_text_is_returned_as_is(self):
        self.assertEqual(nlp.extractive_summary("Too short."), "Too short.")

    def test_respects_max_chars(self):
        summary = nlp.extractive_summary(ARTICLE, max_sentences=3, max_chars=80)
        self.assertLessEqual(len(summary), 81)

    def test_reading_time(self):
        self.assertEqual(nlp.reading_time_minutes(""), 0)
        self.assertEqual(nlp.reading_time_minutes("word " * 10), 1)
        self.assertEqual(nlp.reading_time_minutes("word " * 900), 5)


class KeywordTest(unittest.TestCase):
    def test_extracts_relevant_keywords(self):
        keywords = nlp.extract_keywords(ARTICLE, limit=5)
        self.assertTrue(keywords)
        joined = " ".join(keywords)
        self.assertIn("galaxy", joined)

    def test_ignores_stopwords_only_text(self):
        self.assertEqual(nlp.extract_keywords("the and of to"), [])


class ContentTypeTest(unittest.TestCase):
    def test_detects_video(self):
        self.assertEqual(
            nlp.detect_content_type("https://www.youtube.com/watch?v=abc"), "video"
        )

    def test_detects_tweet(self):
        self.assertEqual(nlp.detect_content_type("https://x.com/user/status/1"), "tweet")

    def test_detects_document(self):
        self.assertEqual(
            nlp.detect_content_type("https://example.com/paper.pdf"), "document"
        )

    def test_defaults_to_article(self):
        self.assertEqual(nlp.detect_content_type("https://example.com/post"), "article")

    def test_explicit_note_wins(self):
        self.assertEqual(
            nlp.detect_content_type("", content_type="note", save_type="note"), "note"
        )


if __name__ == "__main__":
    unittest.main()
