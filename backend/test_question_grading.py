import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")

import feedback


class FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": json.dumps(self.content)}}]}


class FakeClient:
    def __init__(self, content):
        self.response = FakeResponse(content)
        self.payload = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, _url, **kwargs):
        self.payload = kwargs["json"]
        return self.response


class QuestionGradingTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_quality_cases_are_graded_against_teacher_question(self):
        question = "What is photosynthesis?"
        cases = [
            ("Photosynthesis is how plants use light to make food.", 100),
            ("Plants use sunlight to make food.", 65),
            ("It is when plants eat.", 25),
            ("The moon orbits Earth.", 0),
            ("Why did the plant get a job? It wanted to grow its career!", 0),
        ]

        for answer, expected_score in cases:
            with self.subTest(answer=answer):
                client = FakeClient({
                    "questions": [{
                        "question": question,
                        "answer": answer,
                        "correct_answer": "Plants use light energy to make sugars.",
                        "is_correct": expected_score == 100,
                        "feedback": "The score reflects the answer's correctness and relevance.",
                    }],
                    "score": expected_score,
                    "feedback": "Keep going; marks reflect how well the answer addresses the question.",
                })
                with patch.object(feedback.httpx, "AsyncClient", return_value=client):
                    result = await feedback.grade_text(answer, question)

                self.assertEqual(result["score"], expected_score)
                self.assertIn(question, client.payload["messages"][1]["content"])
                self.assertIn(answer, client.payload["messages"][1]["content"])
                system_prompt = client.payload["messages"][0]["content"].lower()
                self.assertIn("irrelevant, joke, or unrelated", system_prompt)
                self.assertIn("never award full marks", system_prompt)


if __name__ == "__main__":
    unittest.main()
