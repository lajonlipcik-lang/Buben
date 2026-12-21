import json
import os
import unittest
from unittest.mock import patch

from group_intelligence.age_safety import assess_age_risk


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
    return {
        "choices": [
            {"message": {"content": json.dumps(result, ensure_ascii=False)}}
        ]
    }


class AssessAgeRiskTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_returns_none_without_api_key(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}), \
             patch("group_intelligence.age_safety.urllib.request.urlopen") as urlopen:
            self.assertIsNone(assess_age_risk(["I am in grade 8"]))
            urlopen.assert_not_called()

    def test_returns_none_for_empty_history(self):
        with patch("group_intelligence.age_safety.urllib.request.urlopen") as urlopen:
            self.assertIsNone(assess_age_risk([]))
            urlopen.assert_not_called()

    def test_normalizes_valid_classifier_response(self):
        result = {
            "under_18_likelihood": 0.97,
            "evidence_count": 3,
            "evidence": ["Repeated first-person school-grade references"],
            "needs_review": True,
        }
        with patch(
            "group_intelligence.age_safety.urllib.request.urlopen",
            return_value=_FakeResponse(_groq_response(result)),
        ):
            assessed = assess_age_risk(["I attend grade 8", "My school day starts at 8"])
        self.assertEqual(assessed["likelihood"], 0.97)
        self.assertEqual(assessed["evidence_count"], 3)
        self.assertTrue(assessed["needs_review"])

    def test_rejects_out_of_range_likelihood(self):
        result = {"under_18_likelihood": 1.5, "evidence_count": 3, "evidence": []}
        with patch(
            "group_intelligence.age_safety.urllib.request.urlopen",
            return_value=_FakeResponse(_groq_response(result)),
        ):
            self.assertIsNone(assess_age_risk(["history"]))

    def test_caps_evidence_count_and_evidence_text(self):
        result = {
            "under_18_likelihood": 0.99,
            "evidence_count": 100,
            "evidence": ["x" * 250] * 6,
        }
        with patch(
            "group_intelligence.age_safety.urllib.request.urlopen",
            return_value=_FakeResponse(_groq_response(result)),
        ):
            assessed = assess_age_risk(["history"])
        self.assertEqual(assessed["evidence_count"], 20)
        self.assertEqual(len(assessed["evidence"]), 4)
        self.assertEqual(len(assessed["evidence"][0]), 180)

    def test_handles_invalid_json_and_network_errors(self):
        with patch(
            "group_intelligence.age_safety.urllib.request.urlopen",
            return_value=_FakeResponse({"choices": []}),
        ):
            self.assertIsNone(assess_age_risk(["history"]))
        with patch(
            "group_intelligence.age_safety.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            self.assertIsNone(assess_age_risk(["history"]))


if __name__ == "__main__":
    unittest.main()
