import unittest
from unittest.mock import patch

from microsynth.qms.doctype.competency_assignment import competency_assignment


class TestQMDocumentRequirements(unittest.TestCase):
    def test_only_exact_submitted_signed_document_version_counts(self):
        records = [{"name": "TRAINING-2", "document_name": "SOP 1.1.01.001-02", "signed_on": "2026-10-30"}]
        with patch.object(competency_assignment.frappe, "get_all", return_value=records) as get_all:
            self.assertEqual(
                competency_assignment._get_signed_qm_training_records("employee@example.com", "SOP 1.1.01.001-02"),
                records,
            )

        self.assertIn(["document_name", "=", "SOP 1.1.01.001-02"], get_all.call_args.kwargs["filters"])
        self.assertIn(["docstatus", "=", 1], get_all.call_args.kwargs["filters"])
        self.assertIn(["signed_on", "is", "set"], get_all.call_args.kwargs["filters"])

    def test_missing_trainee_or_document_has_no_records(self):
        with patch.object(competency_assignment.frappe, "get_all") as get_all:
            self.assertEqual(competency_assignment._get_signed_qm_training_records(None, "SOP-02"), [])
            self.assertEqual(competency_assignment._get_signed_qm_training_records("employee@example.com", None), [])
        get_all.assert_not_called()


class TestTrainingCourseValidity(unittest.TestCase):
    def setUp(self):
        self.courses = [
            {"name": "EXPIRED", "expiry_date": "2026-01-01"},
            {"name": "VALID", "expiry_date": "2099-01-01"},
            {"name": "UNLIMITED", "expiry_date": None},
        ]
        self.participants = [{"parent": name} for name in ("EXPIRED", "VALID", "UNLIMITED")]
        today_patch = patch("frappe.utils.nowdate", return_value="2026-06-01")
        today_patch.start()
        self.addCleanup(today_patch.stop)

    def passed(self, **kwargs):
        with patch.object(competency_assignment.frappe, "get_all", side_effect=[self.courses, self.participants]):
            return [course["name"] for course in competency_assignment._get_passed_training_courses("user", "QMTT-1", **kwargs)]

    def test_expired_courses_do_not_count(self):
        self.assertEqual(self.passed(), ["VALID", "UNLIMITED"])

    def test_expired_courses_can_be_included_for_reporting(self):
        self.assertEqual(self.passed(include_expired=True), ["EXPIRED", "VALID", "UNLIMITED"])

    def test_course_is_valid_on_its_expiry_date(self):
        self.assertFalse(competency_assignment._is_training_course_expired({"expiry_date": "2026-01-01"}, "2026-01-01"))
        self.assertTrue(competency_assignment._is_training_course_expired({"expiry_date": "2026-01-01"}, "2026-01-02"))