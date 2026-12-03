import io
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pathlib import Path

from bson import ObjectId
from fastapi import HTTPException
from starlette.datastructures import Headers

import main


class FakeCursor:
    def __init__(self, items):
        self.items = items

    def sort(self, *_args):
        return self

    async def to_list(self, length=None):
        return self.items[:length] if length else self.items

    def __aiter__(self):
        self.index = 0
        return self

    async def __anext__(self):
        if self.index >= len(self.items):
            raise StopAsyncIteration
        item = self.items[self.index]
        self.index += 1
        return item


class FakeCollection:
    def __init__(self, items=None):
        self.items = items or []

    @staticmethod
    def matches(item, query):
        for key, value in query.items():
            actual = item.get(key)
            if isinstance(value, dict) and "$in" in value:
                if actual not in value["$in"]:
                    return False
            elif actual != value:
                return False
        return True

    async def find_one(self, query, *_args):
        return next((item for item in self.items if self.matches(item, query)), None)

    async def insert_one(self, item):
        item["_id"] = ObjectId()
        self.items.append(item)
        return SimpleNamespace(inserted_id=item["_id"])

    async def replace_one(self, query, item):
        existing = await self.find_one(query)
        if existing:
            item["_id"] = existing["_id"]
            self.items[self.items.index(existing)] = item
        return SimpleNamespace()

    async def update_one(self, query, update):
        item = await self.find_one(query)
        if item:
            item.update(update.get("$set", {}))
        return SimpleNamespace(modified_count=1 if item else 0)

    def find(self, query, *_args):
        return FakeCursor([item for item in self.items if self.matches(item, query)])


class FakeUpload:
    filename = "answer.png"
    content_type = "image/png"

    async def read(self):
        return b"handwritten image"


class FakeRequest:
    def __init__(self, form):
        self.form_data = form

    async def form(self):
        return self.form_data


class FeedbackWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_collections = {
            name: getattr(main, name)
            for name in ("users", "classes", "subjects", "assignments", "submissions")
        }
        main.users = FakeCollection()
        main.classes = FakeCollection()
        main.subjects = FakeCollection()
        main.assignments = FakeCollection()
        main.submissions = FakeCollection()
        self.teacher = {"_id": ObjectId(), "name": "Teacher", "role": "teacher"}
        self.student = {
            "_id": ObjectId(),
            "name": "Student",
            "role": "student",
            "grade": "1",
            "class_section": "A",
            "class_id": ObjectId(),
            "teacher_id": self.teacher["_id"],
        }

    async def asyncTearDown(self):
        for name, collection in self.original_collections.items():
            setattr(main, name, collection)

    async def test_teacher_signup_without_subject_and_owned_subject_assignment(self):
        await main.signup(
            main.SignupRequest(
                name="Teacher One",
                email="teacher@example.org",
                password="password123",
            ),
            "teacher",
        )
        self.assertEqual(main.users.items[0]["subject"], "")

        class_record = {
            "_id": self.student["class_id"],
            "grade": "1",
            "section": "A",
            "teacher_id": self.teacher["_id"],
        }
        main.classes.items.append(class_record)
        subject = await main.create_teacher_subject(
            main.SubjectRequest(name="Science"),
            self.teacher,
        )
        assignment = main.AssignmentRequest(
            title="Science assignment",
            subject_id=subject["id"],
            grade="1",
            class_section="A",
            due_date="2026-12-01",
        )
        document = await main.assignment_document(assignment, self.teacher)
        self.assertEqual(document["subject_id"], ObjectId(subject["id"]))
        self.assertEqual(document["teacher_id"], self.teacher["_id"])

        other_teacher = {"_id": ObjectId(), "name": "Other", "role": "teacher"}
        with self.assertRaises(HTTPException) as raised:
            await main.assignment_document(assignment, other_teacher)
        self.assertEqual(raised.exception.status_code, 400)

    async def test_ai_grading_then_teacher_approval_is_visible_to_student(self):
        assignment = {
            "_id": ObjectId(),
            "teacher_id": self.teacher["_id"],
            "title": "Science assignment",
            "instructions": "Answer the question",
            "assignment_content": "What is water?",
            "grade": "1",
            "class_section": "A",
            "due_date": "2026-12-01",
        }
        main.assignments.items.append(assignment)
        with (
            patch.object(main, "assignment_visibility_query", return_value={}),
            patch.object(
                main,
                "grade_text",
                new=AsyncMock(return_value={
                    "score": 72,
                    "feedback": "AI feedback",
                    "questions": [],
                }),
            ),
        ):
            pending = await main.student_submit(
                str(assignment["_id"]),
                file=None,
                files=[],
                answer_text="Student answer",
                user=self.student,
            )
        self.assertEqual(pending["status"], "AI_GRADED_PENDING_REVIEW")
        self.assertEqual(pending["feedback_status"], "PENDING_REVIEW")
        self.assertEqual(pending["score"], 72)
        self.assertEqual(pending["ai_feedback"], "AI feedback")
        self.assertEqual(pending["teacher_score"], None)

        with (
            patch.object(main, "teacher_assignment", new=AsyncMock(return_value=assignment)),
            patch.object(main, "assignment_student_allowed", new=AsyncMock(return_value=True)),
        ):
            with self.assertRaises(HTTPException) as raised:
                await main.review_submission(
                    pending["id"],
                    main.ReviewRequest(teacher_score=91, teacher_feedback="Confirmed feedback"),
                    self.student,
                )
            self.assertEqual(raised.exception.status_code, 403)

            approved = await main.review_submission(
                pending["id"],
                main.ReviewRequest(teacher_score=91, teacher_feedback="Confirmed feedback"),
                self.teacher,
            )

        self.assertEqual(approved["status"], "TEACHER_APPROVED")
        self.assertEqual(approved["feedback_status"], "REVIEWED")
        self.assertEqual(approved["score"], 91)
        self.assertEqual(approved["feedback"], "Confirmed feedback")
        self.assertEqual(approved["ai_score"], 72)
        self.assertEqual(approved["ai_feedback"], "AI feedback")

        with patch.object(main, "assignment_visibility_query", return_value={}):
            visible = await main.student_submissions(self.student)
        self.assertEqual(visible["submissions"][0]["score"], 91)
        self.assertEqual(visible["submissions"][0]["teacher_feedback"], "Confirmed feedback")
        self.assertEqual(visible["submissions"][0]["ai_feedback"], "AI feedback")
        with patch.object(main, "assignment_visibility_query", return_value={}):
            with self.assertRaises(HTTPException) as raised:
                await main.student_submit(
                    str(assignment["_id"]),
                    file=None,
                    files=[],
                    answer_text="Changed answer",
                    user=self.student,
                )
        self.assertEqual(raised.exception.status_code, 409)

    async def test_uploaded_handwriting_is_ocr_extracted_before_question_grading(self):
        assignment = {
            "_id": ObjectId(),
            "teacher_id": self.teacher["_id"],
            "title": "Science assignment",
            "assignment_content": "What is photosynthesis?",
            "grade": "1",
            "class_section": "A",
            "due_date": "2026-12-01",
        }
        main.assignments.items.append(assignment)
        ocr_result = SimpleNamespace(json={"res": {"rec_texts": ["Plants use sunlight to make food."]}})
        grader = AsyncMock(return_value={
            "score": 80,
            "feedback": "Good answer; include the role of carbon dioxide and water.",
            "questions": [],
        })
        with (
            patch.object(main, "assignment_visibility_query", return_value={}),
            patch.object(main, "get_ocr_engine", return_value=SimpleNamespace(predict=lambda _path: [ocr_result])),
            patch.object(main, "grade_text", new=grader),
            tempfile.TemporaryDirectory() as upload_dir,
            patch.object(main, "UPLOAD_DIR", Path(upload_dir)),
        ):
            submission = await main.student_submit(
                str(assignment["_id"]),
                file=None,
                files=[FakeUpload()],
                answer_text="",
                user=self.student,
            )

        self.assertEqual(submission["ocr_text"], "Plants use sunlight to make food.")
        grader.assert_awaited_once_with(
            "Plants use sunlight to make food.",
            "What is photosynthesis?",
        )
        self.assertEqual(submission["score"], 80)

    async def test_assignment_instructions_alone_are_not_a_question(self):
        request = FakeRequest({
            "title": "Science assignment",
            "instructions": "Complete this work.",
            "subject_id": str(ObjectId()),
            "grade": "1",
            "class_section": "A",
            "due_date": "2026-12-01",
        })
        with patch.object(main, "assignment_document", new=AsyncMock()) as create_document:
            with self.assertRaises(HTTPException) as raised:
                await main.assignment_form(request, self.teacher)

        self.assertEqual(raised.exception.status_code, 422)
        create_document.assert_not_awaited()

    async def test_teacher_question_file_is_saved_and_ocr_text_is_preserved(self):
        question_file = main.FormUploadFile(
            file=io.BytesIO(b"original question image"),
            filename="question.png",
            headers=Headers({"content-type": "image/png"}),
        )
        request = FakeRequest({
            "title": "Science assignment",
            "subject_id": str(ObjectId()),
            "grade": "1",
            "class_section": "A",
            "due_date": "2026-12-01",
            "assignment_file": question_file,
        })
        with (
            patch.object(main, "assignment_document", new=AsyncMock(return_value={})),
            patch.object(main, "extract_assignment_question", return_value="What is photosynthesis?"),
        ):
            _, document = await main.assignment_form(request, self.teacher)

        self.assertEqual(document["question_text"], "What is photosynthesis?")
        self.assertEqual(bytes(document["assignment_file"]["data"]), b"original question image")


if __name__ == "__main__":
    unittest.main()
