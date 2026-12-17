# Copyright (c) 2026, Microsynth
# For license information, please see license.txt

import datetime
import unittest
from unittest.mock import patch

from microsynth.qms.report.training_needs import training_needs


class TestTrainingNeeds(unittest.TestCase):
	def setUp(self):
		today_patch = patch("frappe.utils.nowdate", return_value="2026-06-01")
		today_patch.start()
		self.addCleanup(today_patch.stop)
		self.expiring_until = datetime.date(2026, 8, 1)

	def status(self, courses, user="user"):
		with patch.object(training_needs, "_get_passed_training_courses", return_value=courses):
			return training_needs.get_training_status(user, "QMTT-1", self.expiring_until)

	def test_missing_and_no_user(self):
		self.assertEqual(self.status([])["training_status"], "Missing")
		self.assertEqual(self.status([], user=None)["training_status"], "No User")

	def test_expired_uses_latest_expired_course(self):
		result = self.status([
			{"name": "OLD", "date": "2024-01-01", "expiry_date": "2025-01-01"},
			{"name": "NEWER", "date": "2025-01-01", "expiry_date": "2026-01-01"},
		])
		self.assertEqual((result["training_status"], result["training_course"]), ("Expired", "NEWER"))

	def test_renewal_due_until_selected_date(self):
		result = self.status([{"name": "SOON", "date": "2025-07-01", "expiry_date": "2026-08-01"}])
		self.assertEqual(result["training_status"], "Renewal Due")

	def test_valid_after_selected_date(self):
		result = self.status([{"name": "LATER", "date": "2025-07-01", "expiry_date": "2026-08-02"}])
		self.assertEqual(result["training_status"], "Valid")

	def test_longest_valid_course_wins(self):
		result = self.status([
			{"name": "SOON", "date": "2025-07-01", "expiry_date": "2026-07-01"},
			{"name": "UNLIMITED", "date": "2025-01-01", "expiry_date": None},
		])
		self.assertEqual((result["training_status"], result["training_course"]), ("Valid", "UNLIMITED"))
