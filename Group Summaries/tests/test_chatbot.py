import unittest
from execution.chatbot import (
    _normalize_arabic,
    _expand_synonyms,
    _score_message,
    get_last_question,
    clear_chat_history,
)

class TestChatbot(unittest.TestCase):
    def test_normalize_arabic(self):
        self.assertEqual(_normalize_arabic("أحمد"), "احمد")

    def test_synonym_expansion(self):
        tokens = {"امتحان"}
        expanded = _expand_synonyms(tokens)
        self.assertIn("exam", expanded)

    def test_score_message(self):
        msg = {"text": "exam", "ts_epoch": 1700000000}
        query_tokens = {"exam"}
        score = _score_message(msg, query_tokens, 1700000000)
        self.assertGreater(score, 0.0)

if __name__ == "__main__":
    unittest.main()
