import unittest
import tempfile
from pathlib import Path

from messages.app import recruiter_keyword_fallback, should_react_to_unanswered
from messages.recruiter_answers import RecruiterAnswers
from messages.llm import ENGLISH_TRANSLATION_POLICY, SALARY_NEGOTIATION_POLICY


class RecruiterReplyPolicyTest(unittest.TestCase):
    def test_shared_policies_cover_english_and_insistent_recruiter(self):
        self.assertIn("while he is speaking", ENGLISH_TRANSLATION_POLICY)
        self.assertIn("avoids", SALARY_NEGOTIATION_POLICY)
        self.assertIn("without\nany increase", SALARY_NEGOTIATION_POLICY)

    def test_english_level_fallback_does_not_assume_vacancy_requirement(self):
        for message in ("What is your English level?", "Какой у вас уровень английского?"):
            with self.subTest(message=message):
                result = recruiter_keyword_fallback(message, [])
                self.assertTrue(not result or "translator" not in result["reply"].lower())
                self.assertTrue(not result or "перевод" not in result["reply"].lower())

    def test_fallback_asks_about_budget_without_disclosing_expectation(self):
        result = recruiter_keyword_fallback(
            "What are your salary expectations?", [{"question": "salary", "answer": "$3000"}],
        )
        self.assertNotIn("3000", result["reply"])
        self.assertIn("budget", result["reply"])
        self.assertIn("lower salary", result["reply"])

    def test_no_confirmed_details_are_not_answered(self) -> None:
        result = recruiter_keyword_fallback("Есть опыт presales?", [])
        self.assertIsNone(result)

    def test_unknown_question_stays_silent_but_acknowledgment_can_get_reaction(self) -> None:
        plan = {"reply": "", "should_reply": False, "should_react": True}
        self.assertFalse(should_react_to_unanswered(plan, "Есть опыт AWS?", "Какой опыт AWS?"))
        self.assertFalse(should_react_to_unanswered(plan, "Есть опыт AWS?", ""))
        self.assertTrue(should_react_to_unanswered(plan, "Спасибо!", ""))
        self.assertFalse(should_react_to_unanswered(plan, "Да, давайте в 14:00. Пришлите пожалуйста почту вашу - скину инвайт", ""))
        self.assertFalse(should_react_to_unanswered(plan, "Yes, 2pm works. Please send your email", ""))

    def test_missing_aws_fact_does_not_create_an_experience_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile.yaml"
            profile.write_text("values: {}\n", encoding="utf-8")
            self.assertEqual(RecruiterAnswers(profile).match("How many AWS years?"), [])

    def test_negative_aws_fact_is_not_replaced_with_positive_experience(self) -> None:
        result = recruiter_keyword_fallback(
            "Have you worked with AWS?",
            [{"question": "AWS commercial experience", "answer": "I have never used AWS."}],
        )
        self.assertIsNone(result)

    def test_fallback_does_not_send_source_commentary_from_saved_answers(self) -> None:
        result = recruiter_keyword_fallback(
            "Какая зарплата и когда можете приступить?",
            [
                {"question": "salary", "answer": "В резюме не указана зарплата"},
                {"question": "date available", "answer": "с понедельника"},
            ],
        )
        self.assertEqual(result["reply"], "Приступить к проекту могу с понедельника.")

    def test_aws_fallback_keeps_known_fact_and_omits_unknown_details(self) -> None:
        result = recruiter_keyword_fallback(
            "How many years of AWS experience do you have, and what tasks did you do?",
            [{"question": "AWS commercial experience", "answer": "AWS is in the backend stack"}],
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["reply"], "AWS is part of my backend stack.")
        self.assertTrue(result["reply"].startswith("AWS"))
        for unwanted in ("profile", "can't", "cannot", "don't know", "20 years"):
            self.assertNotIn(unwanted, result["reply"].casefold())


if __name__ == "__main__":
    unittest.main()
