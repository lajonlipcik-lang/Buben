import json
import os
import unittest
from unittest.mock import patch

from group_intelligence.age_safety import assess_age_risk, extract_self_reported_age


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def _groq_response(result):
    return {"choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}]}


class AssessAgeRiskTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_direct_minor_disclosure_restricts_without_groq(self):
        with patch("group_intelligence.age_safety.urllib.request.urlopen") as urlopen:
            result = assess_age_risk(["Мне завтра исполнится 15, ура!"])
        self.assertEqual(result["recommended_action"], "restrict")
        self.assertEqual(result["likelihood"], 1.0)
        self.assertEqual(result["self_reported_age"], 15)
        urlopen.assert_not_called()

    def test_direct_colloquial_age_disclosure_restricts_without_groq(self):
        examples = [
            "Ну мне щас 15, и учиться не хочу",
            "Мне сейчас 15",
            "Мне уже 15, скоро 16",
            "Мне щас 17 лет",
        ]
        for message in examples:
            with self.subTest(message=message):
                result = assess_age_risk([message])
                self.assertEqual(result["recommended_action"], "restrict")
                self.assertEqual(result["self_reported_age"], int(
                    __import__("re").search(r"\d{1,2}", message).group()
                ))

    def test_direct_adult_disclosure_allows(self):
        result = assess_age_risk(["Мне 22 года"])
        self.assertEqual(result["recommended_action"], "allow")
        self.assertEqual(result["self_reported_age"], 22)
        self.assertEqual(result["likelihood"], 0.0)

    def test_extracts_explicit_minor_without_number(self):
        self.assertEqual(extract_self_reported_age("Я несовершеннолетний"),
                         {"age": None, "explicit_minor": True})

    def test_ignores_negated_age_claim(self):
        self.assertIsNone(extract_self_reported_age("Мне не 15 лет"))

    def test_accepts_bare_age_only_after_confirmation_question(self):
        self.assertIsNone(extract_self_reported_age("15"))
        self.assertEqual(extract_self_reported_age("15", allow_bare=True),
                         {"age": 15, "explicit_minor": True})

    def test_returns_none_without_api_key_for_context_only(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}), \
             patch("group_intelligence.age_safety.urllib.request.urlopen") as urlopen:
            self.assertIsNone(assess_age_risk(["Помоги с домашним заданием"]))
            urlopen.assert_not_called()

    def test_returns_none_for_empty_history(self):
        self.assertIsNone(assess_age_risk([]))

    def test_classifier_can_request_age_confirmation(self):
        result = {
            "under_18_likelihood": 0.72, "evidence_count": 2,
            "evidence": ["Repeated school context", "Parents scolding speaker"],
            "needs_review": False, "recommended_action": "ask_age",
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(["I have exams", "My parents scold me about school"])
        self.assertEqual(assessed["recommended_action"], "ask_age")
        self.assertEqual(assessed["likelihood"], 0.72)

    def test_groq_understands_natural_age_answer_while_question_is_pending(self):
        for answer in ("Ну 17", "17 мне", "мне семнадцать"):
            with self.subTest(answer=answer):
                result = {
                    "under_18_likelihood": 1.0, "evidence_count": 1,
                    "evidence": ["The user answers the pending age question"],
                    "needs_review": False, "recommended_action": "allow",
                    "self_reported_age": 17, "age_answer_confidence": 0.98,
                }
                with patch("group_intelligence.age_safety.urllib.request.urlopen",
                           return_value=_FakeResponse(_groq_response(result))) as urlopen:
                    assessed = assess_age_risk(
                        ["Прежде чем продолжить, уточни, сколько тебе лет?", answer],
                        allow_bare_age=True,
                    )
                self.assertEqual(assessed["recommended_action"], "restrict")
                self.assertEqual(assessed["self_reported_age"], 17)
                prompt = json.loads(urlopen.call_args.args[0].data.decode())["messages"][0]["content"]
                self.assertIn("natural conversational answer", prompt)

    def test_groq_understands_adult_natural_age_answer_while_question_is_pending(self):
        result = {
            "under_18_likelihood": 0.0, "evidence_count": 1,
            "evidence": ["The user answers the pending age question"],
            "needs_review": False, "recommended_action": "allow",
            "self_reported_age": 24, "age_answer_confidence": 0.97,
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(
                ["Сколько тебе лет?", "Ну, мне 24"],
                allow_bare_age=True,
            )
        self.assertEqual(assessed["recommended_action"], "allow")
        self.assertEqual(assessed["self_reported_age"], 24)

    def test_groq_age_answer_is_ignored_without_pending_question(self):
        result = {
            "under_18_likelihood": 0.7, "evidence_count": 1,
            "evidence": ["School context"], "needs_review": False,
            "recommended_action": "ask_age",
            "self_reported_age": 17, "age_answer_confidence": 0.99,
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(["Сегодня было 17 задач"])
        self.assertEqual(assessed["recommended_action"], "ask_age")
        self.assertIsNone(assessed["self_reported_age"])

    def test_unclear_pending_age_answer_does_not_guess(self):
        result = {
            "under_18_likelihood": 0.7, "evidence_count": 1,
            "evidence": ["The answer is unclear"], "needs_review": True,
            "recommended_action": "review",
            "self_reported_age": None, "age_answer_confidence": 0,
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(["Сколько тебе лет?", "А зачем?"], allow_bare_age=True)
        self.assertEqual(assessed["recommended_action"], "review")
        self.assertIsNone(assessed["self_reported_age"])

    def test_rejects_invalid_classifier_response(self):
        result = {"under_18_likelihood": 1.5, "evidence_count": 3,
                  "recommended_action": "restrict", "evidence": []}
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            self.assertIsNone(assess_age_risk(["some context"]))

    def test_handles_invalid_json_and_network_errors(self):
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse({"choices": []})):
            self.assertIsNone(assess_age_risk(["some context"]))
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   side_effect=TimeoutError("timed out")):
            self.assertIsNone(assess_age_risk(["some context"]))


    def test_single_contextual_signal_can_trigger_age_question(self):
        result = {
            "under_18_likelihood": 0.61, "evidence_count": 1,
            "evidence": ["The speaker describes their own school grade"],
            "needs_review": False, "recommended_action": "ask_age",
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(["Я учусь в 7 классе"])
        self.assertEqual(assessed["recommended_action"], "ask_age")
        self.assertEqual(assessed["evidence_count"], 1)

    def test_school_grade_reply_is_explicitly_mandatory_age_question_in_prompt(self):
        result = {
            "under_18_likelihood": 0.7, "evidence_count": 1,
            "evidence": ["The user states their own school grade"],
            "needs_review": False, "recommended_action": "ask_age",
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))) as urlopen:
            assessed = assess_age_risk([
                "Чё конкретно по математике? задача, тема, формула?",
                "7 класс",
                "То есть тебе всё равно, что я в 7 классе?",
            ])
        self.assertEqual(assessed["recommended_action"], "ask_age")
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        system_prompt = payload["messages"][0]["content"]
        self.assertIn("MANDATORY RULE", system_prompt)
        self.assertIn("Do not continue tutoring", system_prompt)

    def test_quoted_age_is_not_treated_as_users_self_report(self):
        self.assertIsNone(extract_self_reported_age('Друг сказал: «мне 15 лет»'))

    def test_hypothetical_age_is_not_treated_as_users_self_report(self):
        self.assertIsNone(extract_self_reported_age("Допустим, мне 15 лет"))

    def test_quoted_age_without_named_speaker_is_not_self_report(self):
        self.assertIsNone(extract_self_reported_age("Цитата: «мне 15 лет»"))

    def test_corrected_age_statement_uses_the_actual_age(self):
        self.assertEqual(extract_self_reported_age("Мне не 15, мне 18"),
                         {"age": 18, "explicit_minor": False})

    def test_upcoming_eighteenth_birthday_is_still_underage(self):
        self.assertEqual(extract_self_reported_age("Мне завтра исполнится 18"),
                         {"age": 17, "explicit_minor": True})
        self.assertEqual(extract_self_reported_age("Мне 18 будет через месяц"),
                         {"age": 17, "explicit_minor": True})
        self.assertEqual(extract_self_reported_age("Мне уже 18 лет"),
                         {"age": 18, "explicit_minor": False})

    def test_classifier_cannot_return_restrict_action(self):
        result = {
            "under_18_likelihood": 0.99, "evidence_count": 5,
            "evidence": ["School context"], "needs_review": False,
            "recommended_action": "restrict",
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            self.assertIsNone(assess_age_risk(["Я учусь в школе"]))

    def test_adult_reply_is_accepted_only_as_direct_or_pending_age(self):
        self.assertEqual(extract_self_reported_age("18", allow_bare=True),
                         {"age": 18, "explicit_minor": False})
        self.assertIsNone(extract_self_reported_age("18", allow_bare=False))

    def test_classifier_review_is_not_restriction(self):
        result = {
            "under_18_likelihood": 0.5, "evidence_count": 1,
            "evidence": ["Ambiguous context"], "needs_review": True,
            "recommended_action": "review",
        }
        with patch("group_intelligence.age_safety.urllib.request.urlopen",
                   return_value=_FakeResponse(_groq_response(result))):
            assessed = assess_age_risk(["Контекст неоднозначен"])
        self.assertEqual(assessed["recommended_action"], "review")
        self.assertFalse(assessed["explicit_minor_disclosure"])


if __name__ == "__main__":
    unittest.main()
