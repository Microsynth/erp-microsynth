# -*- coding: utf-8 -*-
# Copyright (c) 2026, Microsynth
# See license.txt
from __future__ import unicode_literals

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from frappe import _dict

from microsynth.qms.doctype.staff_profile import staff_profile


class TestStaffProfile(unittest.TestCase):
	def setUp(self):
		self.frappe = Mock()
		self.frappe.bold.side_effect = lambda text: text
		self.frappe.throw.side_effect = ValueError
		frappe_patch = patch.object(staff_profile, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		translation_patch = patch.object(staff_profile, "_", side_effect=lambda text: text)
		translation_patch.start()
		self.addCleanup(translation_patch.stop)
		self.assignment = _dict(
			idx=1, competency="COMP-0001", competency_title="Old title", status="Achieved",
			competency_achieved_on="2025-01-01", competency_instruction="INSTRUCTION-1",
			responsibility_role="Main", level="Expert",
		)
		self.profile = SimpleNamespace(employee="EMP-1", competencies=[self.assignment])
		self.frappe.db.get_value.side_effect = lambda doctype, name, fields, **kwargs: (
			"employee@example.com" if doctype == "Employee" else
			"Updated title" if fields == "title" else {"status": "Invalid", "docstatus": 1}
		)
		self.versions = ("COMP-0001", 0, [
			(0, "COMP-0001", "Invalid", 1),
			(1, "COMP-0001-1", "Valid", 1),
			(2, "COMP-0001-2", "Valid", 1),
			(3, "COMP-0001-3", "Draft", 0),
			(4, "COMP-0001-4", "Valid", 2),
		])

	def test_invalid_assignment_uses_latest_valid_submitted_version(self):
		with patch.object(staff_profile, "get_versioned_documents", return_value=self.versions), \
				patch.object(staff_profile, "get_competency_requirement_details", return_value={"missing": ["New signature required"]}) as requirements:
			staff_profile._replace_invalid_competency_versions(self.profile)

		self.assertEqual(self.assignment.competency, "COMP-0001-2")
		self.assertEqual(self.assignment.competency_title, "Updated title")
		self.assertEqual(self.assignment.status, "Planned")
		self.assertIsNone(self.assignment.competency_achieved_on)
		self.assertEqual(self.assignment.competency_instruction, "")
		self.assertEqual(self.assignment.responsibility_role, "Main")
		self.assertEqual(self.assignment.level, "Expert")
		requirements.assert_called_once_with("COMP-0001-2", "employee@example.com", employee="EMP-1")

	def test_replacement_is_achieved_when_all_new_requirements_are_met(self):
		with patch.object(staff_profile, "get_versioned_documents", return_value=self.versions), \
				patch.object(staff_profile, "get_competency_requirement_details", return_value={"missing": []}), \
				patch.object(staff_profile, "now_datetime", return_value="2026-10-30"):
			staff_profile._replace_invalid_competency_versions(self.profile)
		self.assertEqual(self.assignment.status, "Achieved")
		self.assertEqual(self.assignment.competency_achieved_on, "2026-10-30")

	def test_valid_assignment_is_not_replaced_or_reset(self):
		self.frappe.db.get_value.return_value = {"status": "Valid", "docstatus": 1}
		self.frappe.db.get_value.side_effect = None
		with patch.object(staff_profile, "get_versioned_documents") as get_versions:
			staff_profile._replace_invalid_competency_versions(self.profile)
		get_versions.assert_not_called()
		self.assertEqual(self.assignment.competency, "COMP-0001")
		self.assertEqual(self.assignment.status, "Achieved")
		self.assertEqual(self.assignment.competency_achieved_on, "2025-01-01")

	def test_no_valid_replacement_retains_invalid_link_and_save_error(self):
		versions = ("COMP-0001", 0, [(0, "COMP-0001", "Invalid", 1), (1, "COMP-0001-1", "Draft", 0)])
		with patch.object(staff_profile, "get_versioned_documents", return_value=versions):
			staff_profile._replace_invalid_competency_versions(self.profile)
		self.assertEqual(self.assignment.competency, "COMP-0001")
		self.frappe.get_all.return_value = [{"name": "COMP-0001", "status": "Invalid", "docstatus": 1}]
		with self.assertRaises(ValueError):
			staff_profile._throw_if_invalid_competency_versions(self.profile.competencies)

	def test_new_version_refreshes_assignments_before_insert(self):
		current = Mock(docstatus=1, status="Valid", competencies=[])
		current.name = "STAFF-0001"
		new_doc = Mock()
		new_doc.name = "STAFF-0001-1"
		new_doc.competencies = [self.assignment]
		self.frappe.get_doc.return_value = current
		self.frappe.copy_doc.return_value = new_doc
		self.frappe.db.exists.return_value = False
		self.frappe.session.user = "hr@example.com"
		with patch.object(staff_profile, "get_versioned_documents", return_value=("STAFF-0001", 0, [])), \
				patch.object(staff_profile, "_carry_over_instructions") as carry_over, \
				patch.object(staff_profile, "_replace_invalid_competency_versions") as refresh:
			new_doc.insert.side_effect = lambda: refresh.assert_called_once_with(new_doc)
			result = staff_profile.create_new_version.__wrapped__(current.name)
		self.assertEqual(result, {"name": "STAFF-0001-1"})
		self.assertEqual(new_doc.status, "Draft")
		self.assertEqual(self.assignment.competency_instruction, "")
		new_doc.insert.assert_called_once_with()
		new_doc.db_set.assert_called_once_with("amended_from", "STAFF-0001", update_modified=False)
		carry_over.assert_called_once()


class FakeProfile:
	def __init__(self, rows):
		self.competencies = rows
		self.flags = _dict()
		self.save = Mock()
		self.insert = Mock()
		self.db_set = Mock()
		self.add_comment = Mock()

	def set(self, fieldname, value):
		setattr(self, fieldname, list(value))

	def append(self, fieldname, value):
		row = value if isinstance(value, _dict) else _dict(value)
		getattr(self, fieldname).append(row)
		return row


class TestResetCompetencies(unittest.TestCase):
	def setUp(self):
		self.frappe = Mock()
		self.frappe.throw.side_effect = ValueError
		self.frappe.get_roles.return_value = ["HR Manager"]
		self.frappe.session.user = "hr@example.com"
		self.frappe.db.get_value.return_value = "trainee@example.com"
		self.frappe.get_all.side_effect = [
			[_dict(name="QMTR-1")],
			[_dict(name="CIN-1")],
			[_dict(name="SP-1-1", docstatus=1), _dict(name="SP-1", docstatus=0)],
		]
		self.docs = {}

		def get_doc(doctype, name):
			doc = Mock(status="Confirmed", flags=_dict())
			doc.name = name
			self.docs[name] = doc
			return doc

		self.frappe.get_doc.side_effect = get_doc
		frappe_patch = patch.object(staff_profile, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		translation_patch = patch.object(staff_profile, "_", side_effect=lambda text: text)
		translation_patch.start()
		self.addCleanup(translation_patch.stop)

	def test_role_is_required(self):
		self.frappe.get_roles.return_value = ["HR User"]
		with self.assertRaises(ValueError):
			staff_profile.reset_competencies.__wrapped__("EMP-1")
		self.frappe.get_all.assert_not_called()

	def test_records_instructions_and_profiles_are_reset(self):
		with patch("microsynth.microsynth.utils.force_cancel") as force_cancel:
			result = staff_profile.reset_competencies.__wrapped__("EMP-1")

		self.assertEqual(result, {
			"QM Training Record": ["QMTR-1"],
			"Competency Instruction": ["CIN-1"],
			"Staff Profile": ["SP-1-1", "SP-1"],
		})
		self.docs["QMTR-1"].cancel.assert_called_once_with()
		self.assertEqual(self.docs["CIN-1"].status, "Invalidated")
		self.docs["CIN-1"].save.assert_called_once_with()
		self.docs["CIN-1"].cancel.assert_not_called()
		self.docs["SP-1-1"].add_comment.assert_called_once()
		self.docs["SP-1-1"].cancel.assert_called_once_with()
		self.docs["SP-1"].add_comment.assert_called_once()
		force_cancel.assert_called_once_with("Staff Profile", "SP-1")
		instruction_filters = self.frappe.get_all.call_args_list[1].kwargs["filters"]
		self.assertEqual(instruction_filters, {"trainee": "EMP-1", "docstatus": 1, "status": "Confirmed"})
		doctypes = [call.args[0] for call in self.frappe.get_all.call_args_list]
		self.assertNotIn("QM Training Course", doctypes)

	def test_employee_without_user_keeps_training_records(self):
		self.frappe.db.get_value.return_value = None
		self.frappe.get_all.side_effect = [[], []]
		with patch("microsynth.microsynth.utils.force_cancel"):
			result = staff_profile.reset_competencies.__wrapped__("EMP-1")
		self.assertEqual(result["QM Training Record"], [])
		self.assertEqual(self.frappe.get_all.call_args_list[0].args[0], "Competency Instruction")


class TestCompetencyVersionAssignment(unittest.TestCase):
	def setUp(self):
		self.frappe = Mock()
		self.frappe.db.get_value.return_value = "New title"
		frappe_patch = patch.object(staff_profile, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		translation_patch = patch.object(staff_profile, "_", side_effect=lambda text: text)
		translation_patch.start()
		self.addCleanup(translation_patch.stop)
		self.old_row = _dict(name="ROW-1", idx=1, competency="COMP-0001", status="Achieved",
			responsibility_role="Main", level="Expert", remarks="Remark", competency_instruction="CIN-1")
		self.other_row = _dict(name="ROW-2", idx=2, competency="COMP-0002", status="Achieved")

	def test_draft_rows_are_replaced_by_new_planned_rows_in_place(self):
		profile = FakeProfile([self.old_row, self.other_row])
		pairs = staff_profile._replace_competency_rows(profile, "COMP-0001-1", ["COMP-0001"])
		new_row = profile.competencies[0]
		self.assertEqual(pairs, [(self.old_row, new_row)])
		self.assertIsNone(new_row.name)
		self.assertEqual(new_row.competency, "COMP-0001-1")
		self.assertEqual(new_row.status, "Planned")
		self.assertEqual((new_row.responsibility_role, new_row.level, new_row.remarks), ("Main", "Expert", "Remark"))
		self.assertIs(profile.competencies[1], self.other_row)
		self.assertEqual([row.idx for row in profile.competencies], [1, 2])

	def test_draft_without_previous_version_is_left_unchanged(self):
		profile = FakeProfile([self.other_row])
		self.assertEqual(staff_profile._replace_competency_rows(profile, "COMP-0001-1", ["COMP-0001"]), [])
		self.assertEqual(profile.competencies, [self.other_row])

	def test_existing_draft_is_updated(self):
		profile = FakeProfile([self.old_row])
		self.frappe.get_doc.return_value = profile
		with patch.object(staff_profile, "_get_current_draft_staff_profile", return_value="SP-1"), \
				patch.object(staff_profile, "_carry_over_instructions", return_value=[]) as carry_over:
			staff_profile._assign_competency_version_to_employee("EMP-1", "COMP-0001-1", ["COMP-0001"])
		self.assertTrue(profile.flags.ignore_invalid_competency_versions)
		profile.save.assert_called_once_with(ignore_permissions=True)
		carry_over.assert_called_once_with("EMP-1", [(self.old_row, profile.competencies[0])])
		self.assertIn("COMP-0001", profile.add_comment.call_args.args[1])

	def test_new_draft_version_is_created_from_submitted_profile(self):
		source = FakeProfile([self.old_row, self.other_row])
		copied_row = _dict(self.old_row, name=None)
		copied_other = _dict(self.other_row, name=None)
		new_profile = FakeProfile([copied_row, copied_other])
		self.frappe.get_doc.return_value = source
		with patch.object(staff_profile, "_get_current_draft_staff_profile", return_value=None), \
				patch.object(staff_profile, "_get_current_submitted_staff_profile", return_value="SP-1"), \
				patch.object(staff_profile, "_build_new_staff_profile_version", return_value=new_profile), \
				patch.object(staff_profile, "_carry_over_instructions", return_value=["COMP-0001-1"]) as carry_over:
			staff_profile._assign_competency_version_to_employee("EMP-1", "COMP-0001-1", ["COMP-0001"])
		self.assertEqual(copied_row.competency, "COMP-0001-1")
		self.assertEqual(copied_row.status, "Planned")
		self.assertIsNone(copied_row.competency_achieved_on)
		self.assertEqual(copied_other.status, "Achieved")
		new_profile.insert.assert_called_once_with(ignore_permissions=True)
		new_profile.db_set.assert_called_once_with("amended_from", "SP-1", update_modified=False)
		self.assertEqual(len(carry_over.call_args.args[1]), 2)
		self.assertIn("A new Competency Instruction is required", new_profile.add_comment.call_args.args[1])

	def test_failure_for_one_employee_is_logged_and_rolled_back(self):
		self.frappe.get_all.side_effect = [
			[{"parent": "SP-1"}, {"parent": "SP-2"}],
			[{"employee": "EMP-1", "status": "Valid"}, {"employee": "EMP-2", "status": "Archived"}],
		]
		with patch.object(staff_profile, "get_versioned_documents", return_value=("COMP-0001", 1, [(0, "COMP-0001", "Invalid", 1), (1, "COMP-0001-1", "Valid", 1)])), \
				patch.object(staff_profile, "_assign_competency_version_to_employee", side_effect=RuntimeError) as assign:
			staff_profile.assign_new_competency_version("COMP-0001-1")
		assign.assert_called_once_with("EMP-1", "COMP-0001-1", ["COMP-0001"])
		self.frappe.db.rollback.assert_called_once_with(save_point="assign_competency_version")
		self.frappe.log_error.assert_called_once()

	def test_instructions_are_carried_over_unless_renewal_is_required(self):
		pairs = [
			(_dict(name="OLD-1", competency="COMP-1"), _dict(name="NEW-1", competency="COMP-1-1")),
			(_dict(name="OLD-2", competency="COMP-2"), _dict(name="NEW-2", competency="COMP-2-1")),
		]
		with patch.object(staff_profile, "get_linked_instruction_for_assignment", side_effect=["CIN-1", "CIN-2"]), \
				patch.object(staff_profile, "instruction_must_be_renewed", side_effect=[False, True]), \
				patch.object(staff_profile, "carry_over_instruction", return_value="CIN-3") as carry_over:
			self.assertEqual(staff_profile._carry_over_instructions("EMP-1", pairs), ["COMP-2-1"])
		carry_over.assert_called_once_with("CIN-1", "NEW-1")
		self.assertEqual(pairs[0][1].competency_instruction, "CIN-3")
