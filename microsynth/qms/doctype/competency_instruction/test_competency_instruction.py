# -*- coding: utf-8 -*-
# Copyright (c) 2026, Microsynth, libracore and contributors and Contributors
# See license.txt
from __future__ import unicode_literals

import unittest
from unittest.mock import Mock, patch

from frappe import _dict

from microsynth.qms.doctype.competency_instruction import competency_instruction


class TestInstructionAuthorization(unittest.TestCase):
	def setUp(self):
		self.frappe = Mock()
		self.frappe.bold.side_effect = lambda text: text
		self.frappe.throw.side_effect = ValueError
		frappe_patch = patch.object(competency_instruction, "frappe", self.frappe)
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		translation_patch = patch.object(competency_instruction, "_", side_effect=lambda text: text)
		translation_patch.start()
		self.addCleanup(translation_patch.stop)

		self.competency = _dict(departments=[_dict(department="Lab")], qualified_assessors=[])
		self.users = {"pv@example.com": "EMP-PV", "assessor@example.com": "EMP-AS", "other@example.com": "EMP-OTHER"}
		self.supervisor = "EMP-PV"
		# Responsible Persons per Department; Lab-Sub is a descendant of Lab.
		self.responsible = {"Lab-Sub": {"EMP-PV"}}
		self.frappe.get_doc.side_effect = lambda doctype, name: self.competency
		self.frappe.db.get_value.side_effect = self.get_value
		self.frappe.get_all.side_effect = self.get_all

	def get_value(self, doctype, name, fieldname, as_dict=False):
		if doctype == "Employee" and isinstance(name, dict):
			return self.users.get(name["user_id"])
		if doctype == "Employee" and fieldname == "reports_to":
			return self.supervisor
		if doctype == "Department":
			return {"Lab": _dict(lft=1, rgt=4), "Lab-Sub": _dict(lft=2, rgt=3)}.get(name)
		raise AssertionError((doctype, name, fieldname))

	def get_all(self, doctype, filters=None, fields=None, limit=None):
		if doctype == "Department":
			return [_dict(name="Lab-Sub")] if filters["lft"] == [">", 1] else []
		if doctype == "Employee Link":
			departments = filters["parent"][1]
			return [_dict(name="ROW")] if any(filters["employee"] in self.responsible.get(d, set()) for d in departments) else []
		raise AssertionError(doctype)

	def errors(self, user):
		return competency_instruction.get_instruction_authorization_errors("COMP-1", "EMP-TRAINEE", user)

	def test_supervisor_responsible_for_sub_department_is_authorized(self):
		self.assertEqual(self.errors("pv@example.com"), [])

	def test_supervisor_without_responsibility_is_rejected_with_both_reasons(self):
		self.responsible = {"Other": {"EMP-PV"}}
		errors = self.errors("pv@example.com")
		self.assertEqual(len(errors), 2)
		self.assertIn("not a Responsible Person", errors[0])
		self.assertIn("no Additional Qualified Assessor", errors[1])

	def test_qualified_assessor_is_authorized(self):
		self.competency.qualified_assessors = [_dict(employee="EMP-AS")]
		self.assertEqual(self.errors("assessor@example.com"), [])

	def test_other_user_is_rejected(self):
		self.competency.qualified_assessors = [_dict(employee="EMP-AS")]
		errors = self.errors("other@example.com")
		self.assertIn("not the supervisor", errors[0])
		self.assertIn("not listed as an Additional Qualified Assessor", errors[1])

	def test_missing_supervisor_is_explained(self):
		self.supervisor = None
		self.assertIn("No supervisor (Reports to)", self.errors("pv@example.com")[0])

	def test_user_without_employee_gets_single_reason(self):
		self.competency.qualified_assessors = [_dict(employee="EMP-AS")]
		errors = self.errors("unknown@example.com")
		self.assertEqual(len(errors), 1)
		self.assertIn("No Employee is linked to your user", errors[0])
		with self.assertRaises(ValueError):
			competency_instruction._throw_if_not_authorized("COMP-1", "EMP-TRAINEE", "unknown@example.com")
		message = self.frappe.throw.call_args.args[0]
		self.assertEqual(message.count("No Employee is linked to your user"), 1)
		self.assertIn("Additional Qualified Assessor", message)

	def test_rejection_message_explains_both_rules(self):
		with self.assertRaises(ValueError):
			competency_instruction._throw_if_not_authorized("COMP-1", "EMP-TRAINEE", "other@example.com")
		message = self.frappe.throw.call_args.args[0]
		self.assertIn("supervisor (Reports to)", message)
		self.assertIn("Additional Qualified Assessor", message)


class TestInstructionRenewal(unittest.TestCase):
	def setUp(self):
		self.docs = {
			"COMP-1": self.competency(["On-the-Job Instruction", "QM Document"], ["SOP 1.1.01.001-01"], []),
			"COMP-1-1": self.competency(["QM Document", "On-the-Job Instruction"], ["SOP 1.1.01.001-02"], []),
		}
		frappe_patch = patch.object(competency_instruction, "frappe", Mock())
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		competency_instruction.frappe.get_doc.side_effect = lambda doctype, name: self.docs[name]

	@staticmethod
	def competency(prerequisites, documents, trainings):
		return _dict(
			prerequisite_types=[_dict(competency_prerequisite=value) for value in prerequisites],
			qm_documents=[_dict(qm_document=value) for value in documents],
			trainings=[_dict(training_template=value) for value in trainings],
		)

	def renewed(self):
		return competency_instruction.instruction_must_be_renewed("COMP-1", "COMP-1-1")

	def test_same_competency_never_requires_renewal(self):
		self.assertFalse(competency_instruction.instruction_must_be_renewed("COMP-1", "COMP-1"))

	def test_qm_document_version_change_only_is_carried_over(self):
		self.assertFalse(self.renewed())

	def test_changed_prerequisite_types_require_renewal(self):
		self.docs["COMP-1-1"].prerequisite_types.append(_dict(competency_prerequisite="Training"))
		self.docs["COMP-1-1"].trainings.append(_dict(training_template="QMTT-0001"))
		self.assertTrue(self.renewed())

	def test_changed_qm_documents_require_renewal(self):
		self.docs["COMP-1-1"].qm_documents.append(_dict(qm_document="FORM 1.1.0001-01"))
		self.assertTrue(self.renewed())

	def test_changed_trainings_require_renewal(self):
		self.docs["COMP-1"].trainings.append(_dict(training_template="QMTT-0001"))
		self.docs["COMP-1-1"].trainings.append(_dict(training_template="QMTT-0002"))
		self.assertTrue(self.renewed())


class TestInstructionCarryOver(unittest.TestCase):
	def setUp(self):
		frappe_patch = patch.object(competency_instruction, "frappe", Mock())
		frappe_patch.start()
		self.addCleanup(frappe_patch.stop)
		patch_ = patch.object(competency_instruction, "_", side_effect=lambda text: text)
		patch_.start()
		self.addCleanup(patch_.stop)
		self.source = _dict(name="CIN-1", docstatus=1, status="Confirmed", instructor="pv@example.com",
			date="2026-01-01", trainee="EMP-1", remarks="Remark")
		self.new_doc = Mock()
		self.new_doc.name = "CIN-2"
		competency_instruction.frappe.get_doc.side_effect = lambda value, name=None: self.source if name else self.new_doc

	def test_copy_is_submitted_without_authorization_check_and_linked(self):
		with patch.object(competency_instruction, "has_submitted_instruction_for_assignment", return_value=False), \
				patch.object(competency_instruction, "_update_assignment_instruction_link") as link:
			self.assertEqual(competency_instruction.carry_over_instruction("CIN-1", "ROW-2"), "CIN-2")
		values = competency_instruction.frappe.get_doc.call_args_list[-1].args[0]
		self.assertEqual(values["instructor"], "pv@example.com")
		self.assertEqual(values["date"], "2026-01-01")
		self.assertEqual(values["competency_assignment"], "ROW-2")
		self.assertTrue(self.new_doc.flags.ignore_instructor_authorization)
		self.new_doc.submit.assert_called_once_with()
		link.assert_called_once_with("ROW-2", "CIN-2")

	def test_cancelled_source_is_not_copied(self):
		self.source.docstatus = 2
		with patch.object(competency_instruction, "has_submitted_instruction_for_assignment", return_value=False):
			self.assertIsNone(competency_instruction.carry_over_instruction("CIN-1", "ROW-2"))
		self.new_doc.submit.assert_not_called()


class TestInstructionSubmit(unittest.TestCase):
	def test_remarks_start_with_statement(self):
		with patch.object(competency_instruction, "frappe", Mock()) as frappe, \
				patch.object(competency_instruction, "has_submitted_instruction_for_assignment", return_value=False), \
				patch.object(competency_instruction, "_update_assignment_instruction_link"):
			competency_instruction.create_and_submit_instruction.__wrapped__("2026-12-18", "EMP-1", "ROW-1", " Extra remark ")
			competency_instruction.create_and_submit_instruction.__wrapped__("2026-12-18", "EMP-1", "ROW-1")
		remarks = [call.args[0]["remarks"] for call in frappe.get_doc.call_args_list]
		self.assertEqual(remarks, [
			competency_instruction.INSTRUCTION_STATEMENT + "\n\nExtra remark",
			competency_instruction.INSTRUCTION_STATEMENT,
		])
	def test_instructor_must_be_current_user(self):
		doc = Mock(instructor="someone@example.com", flags=_dict())
		with patch.object(competency_instruction, "frappe", Mock()) as frappe, \
				patch.object(competency_instruction, "_", side_effect=lambda text: text):
			frappe.session.user = "pv@example.com"
			frappe.throw.side_effect = ValueError
			with self.assertRaises(ValueError):
				competency_instruction.CompetencyInstruction.before_submit(doc)

	def test_authorization_check_is_skipped_for_carry_over(self):
		doc = Mock(instructor="someone@example.com", flags=_dict(ignore_instructor_authorization=True))
		with patch.object(competency_instruction, "_throw_if_not_authorized") as check:
			competency_instruction.CompetencyInstruction.before_submit(doc)
		check.assert_not_called()
