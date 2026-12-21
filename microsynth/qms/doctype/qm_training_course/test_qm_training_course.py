# -*- coding: utf-8 -*-
# Copyright (c) 2024, Microsynth, libracore and contributors and Contributors
# See license.txt
from __future__ import unicode_literals

import unittest
from unittest.mock import Mock, patch

from frappe import _dict

from microsynth.qms.doctype.qm_training_course import qm_training_course


class TestQMTrainingCourseDefaultExpiryDate(unittest.TestCase):
	def setUp(self):
		frappe_patch = patch.object(qm_training_course, "frappe", Mock())
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)

	def expiry(self, validity_months, date="2026-03-15", end_date=None):
		qm_training_course.frappe.db.get_value.return_value = validity_months
		result = qm_training_course._get_default_expiry_date("QMTT-1", date, end_date)
		return str(result) if result else result

	def test_validity_period_is_added_to_training_date(self):
		self.assertEqual(self.expiry(12), "2027-03-15")

	def test_end_date_is_used_for_multi_day_trainings(self):
		self.assertEqual(self.expiry(6, end_date="2026-03-17"), "2026-09-17")

	def test_unique_training_has_no_expiry_date(self):
		self.assertIsNone(self.expiry(None))
		self.assertIsNone(self.expiry(0))

	def test_insert_keeps_manually_entered_expiry_date(self):
		course = _dict(training_template="QMTT-1", date="2026-03-15", end_date=None, expiry_date="2026-12-31")
		qm_training_course.QMTrainingCourse.before_insert(course)
		self.assertEqual(course.expiry_date, "2026-12-31")
		qm_training_course.frappe.db.get_value.assert_not_called()

	def test_insert_proposes_missing_expiry_date(self):
		course = _dict(training_template="QMTT-1", date="2026-03-15", end_date=None, expiry_date=None)
		qm_training_course.frappe.db.get_value.return_value = 12
		qm_training_course.QMTrainingCourse.before_insert(course)
		self.assertEqual(str(course.expiry_date), "2027-03-15")

	def test_form_endpoint_requires_template_read_permission(self):
		qm_training_course.frappe.has_permission.return_value = False
		qm_training_course.frappe.PermissionError = PermissionError
		with self.assertRaises(PermissionError):
			qm_training_course.get_default_expiry_date.__wrapped__("QMTT-1", "2026-03-15")


class TestQMTrainingCourseValidity(unittest.TestCase):
	def setUp(self):
		self.frappe = Mock()
		frappe_patch = patch.object(qm_training_course, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		translation_patch = patch.object(qm_training_course, "_", side_effect=lambda text: text)
		translation_patch.start()
		self.addCleanup(translation_patch.stop)
		for name, value in (("nowdate", "2025-12-01"), ("formatdate", "01.01.2026")):
			date_patch = patch.object(qm_training_course, name, return_value=value)
			date_patch.start()
			self.addCleanup(date_patch.stop)
		now_patch = patch("frappe.utils.nowdate", return_value="2025-12-01")
		now_patch.start()
		self.addCleanup(now_patch.stop)
		self.course = _dict(name="QMTC-1", training_template="QMTT-1", expiry_date="2026-01-01", topic="Topic")

	def test_achieved_assignments_are_set_to_planned_with_comment(self):
		self.frappe.get_all.side_effect = [
			[_dict(parent="COMP-1")],
			[_dict(name="SP-1", status="Valid"), _dict(name="SP-0", status="Archived")],
			[_dict(name="ROW-1", parent="SP-1", competency="COMP-1", competency_title="Title")],
		]
		profile = Mock()
		self.frappe.get_doc.return_value = profile
		qm_training_course._reset_achieved_assignments("EMP-1", self.course)

		assignment_filters = self.frappe.get_all.call_args_list[2].kwargs["filters"]
		self.assertEqual(assignment_filters["parent"], ["in", ["SP-1"]])
		self.assertEqual(assignment_filters["status"], "Achieved")
		self.frappe.db.set_value.assert_called_once_with(
			"Competency Assignment", "ROW-1", {"status": "Planned", "competency_achieved_on": None}, update_modified=False
		)
		self.assertIn("QMTC-1", profile.add_comment.call_args.args[1])

	def test_employee_with_other_valid_course_is_not_reset(self):
		self.frappe.get_all.return_value = [self.course]
		with patch.object(qm_training_course, "_get_passed_participants", return_value=[_dict(parent="QMTC-1", user="user")]), \
				patch.object(qm_training_course, "_get_passed_training_courses", return_value=[{"name": "QMTC-2"}]), \
				patch.object(qm_training_course, "_reset_achieved_assignments") as reset:
			qm_training_course.reset_competencies_for_expired_training_courses()
		reset.assert_not_called()

	def test_employee_without_valid_course_is_reset(self):
		self.frappe.get_all.return_value = [self.course]
		self.frappe.db.get_value.return_value = "EMP-1"
		with patch.object(qm_training_course, "_get_passed_participants", return_value=[_dict(parent="QMTC-1", user="user")]), \
				patch.object(qm_training_course, "_get_passed_training_courses", return_value=[]), \
				patch.object(qm_training_course, "_reset_achieved_assignments") as reset:
			qm_training_course.reset_competencies_for_expired_training_courses()
		reset.assert_called_once_with("EMP-1", self.course)

	def test_expiry_notification_is_sent_once(self):
		self.frappe.get_all.return_value = [self.course]
		self.frappe.db.get_value.return_value = 1
		self.frappe.db.exists.side_effect = [False, True]
		participants = [_dict(parent="QMTC-1", user="user")]
		with patch.object(qm_training_course, "_get_passed_participants", return_value=participants), \
				patch.object(qm_training_course, "_get_passed_training_courses", return_value=[{"name": "QMTC-1", "expiry_date": "2026-01-01"}]), \
				patch.object(qm_training_course, "get_url_to_form", return_value="url"), \
				patch.object(qm_training_course, "make") as make:
			qm_training_course.notify_expiring_training_courses()
			qm_training_course.notify_expiring_training_courses()
		make.assert_called_once()
		self.assertEqual(make.call_args.kwargs["recipients"], "user")
		self.assertEqual(make.call_args.kwargs["name"], "QMTC-1")

	def test_no_notification_if_newer_course_is_valid_longer(self):
		self.frappe.get_all.return_value = [self.course]
		participants = [_dict(parent="QMTC-1", user="user")]
		with patch.object(qm_training_course, "_get_passed_participants", return_value=participants), \
				patch.object(qm_training_course, "_get_passed_training_courses", return_value=[{"name": "QMTC-2", "expiry_date": "2028-01-01"}]), \
				patch.object(qm_training_course, "make") as make:
			qm_training_course.notify_expiring_training_courses()
		make.assert_not_called()
