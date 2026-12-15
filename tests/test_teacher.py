from uuid import uuid4
import unittest

from group_intelligence.teacher import GroqTeacher


class FakeRepository:
    def __init__(self):
        self.group_id = uuid4()
        self.jobs = [{
            "id": 1, "group_id": self.group_id,
            "prompt": "Ты сегодня придёшь?", "reply": "Да, буду вечером.",
            "contributor_key": "author-a", "prompt_author_key": "author-b",
        }]
        self.saved = []
        self.observations = []
        self.finished = []
        self.failed = []

    def claim_teacher_jobs(self, limit=30):
        return self.jobs[:limit]

    def save_teacher_observations(self, group_id, observations, source_count):
        self.observations.append((group_id, observations, source_count))

    def add_teacher_learned_replies(self, group_id, examples):
        self.saved.extend(examples)
        return len(examples)

    def finish_teacher_jobs(self, ids):
        self.finished.extend(ids)

    def fail_teacher_jobs(self, ids, error):
        self.failed.append((ids, error))


class StubTeacher(GroqTeacher):
    def _complete(self, messages, *, temperature=0.2):
        return {
            "observations": ["Участники договариваются о встрече."],
            "examples": [{
                "prompt": "Ты сегодня придёшь?",
                "reply": "Да, буду вечером.",
                "variants": ["Да, вечером подойду.", "Ага, буду к вечеру."],
            }],
        }


class GroqTeacherTests(unittest.TestCase):
    def test_teacher_processes_reply_pairs_and_saves_diverse_variants(self):
        repo = FakeRepository()
        teacher = StubTeacher(repo, api_key="test")
        self.assertEqual(teacher.process_once(), 1)
        self.assertEqual(len(repo.saved), 3)
        self.assertEqual(len({reply for _prompt, reply, _intent, _author, _parent_author in repo.saved}), 3)
        self.assertEqual(repo.observations[0][1], ["Участники договариваются о встрече."])
        self.assertEqual(repo.finished, [1])
        self.assertEqual(repo.failed, [])

    def test_teacher_rejects_examples_not_grounded_in_batch(self):
        repo = FakeRepository()

        class HallucinatingTeacher(StubTeacher):
            def _complete(self, messages, *, temperature=0.2):
                return {"observations": [], "examples": [{
                    "prompt": "Несуществующий вопрос", "reply": "Выдуманный ответ",
                    "variants": ["Ещё один выдуманный ответ"],
                }]}

        teacher = HallucinatingTeacher(repo, api_key="test")
        self.assertEqual(teacher.process_once(), 1)
        self.assertEqual(repo.saved, [])
        self.assertEqual(repo.finished, [1])

    def test_teacher_is_disabled_without_api_key(self):
        repo = FakeRepository()
        teacher = GroqTeacher(repo, api_key="")
        self.assertFalse(teacher.enabled)
        self.assertEqual(teacher.process_once(), 0)


if __name__ == "__main__":
    unittest.main()
