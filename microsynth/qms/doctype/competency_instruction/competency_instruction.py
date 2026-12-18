# -*- coding: utf-8 -*-
# Copyright (c) 2026, Microsynth
# For license information, please see license.txt

from __future__ import unicode_literals

import frappe
from frappe import _
from frappe.model.document import Document

from microsynth.qms.doctype.competency_assignment.competency_assignment import update_competency_assignments_for_trainee
from microsynth.qms.versioning import split_versioned_name

# Shown in the Confirm Instruction dialog (staff_profile.js) and stored in the remarks; keep both texts identical.
INSTRUCTION_STATEMENT = (
	"On-the-job instruction has been successfully completed. "
	"The practical competence for the specified activity has been assessed and achieved."
)


class CompetencyInstruction(Document):

	def validate(self):
		if not self.competency_assignment:
			frappe.throw("Competency Assignment is required. Please only use the button <b>Confirm Instruction</b> to create a new Competency Instruction.")

	def before_submit(self):
		"""Only the supervisor/Responsible Person or an Additional Qualified Assessor may confirm an instruction themselves."""
		# Automatic carry-overs and legacy imports copy instructions that were already authorized.
		if self.flags.ignore_instructor_authorization:
			return
		if self.instructor != frappe.session.user:
			frappe.throw(
				_("The Instructor of a Competency Instruction must be the user confirming it ({0}).").format(frappe.session.user),
				title=_("Invalid Instructor"),
			)
		assignment, trainee_employee = _get_assignment_context(self.competency_assignment)
		if trainee_employee != self.trainee:
			frappe.throw(
				_("The Trainee {0} does not match the Employee {1} of the Staff Profile.").format(self.trainee, trainee_employee),
				title=_("Invalid Trainee"),
			)
		_throw_if_not_authorized(assignment.competency, trainee_employee, frappe.session.user)

	def on_submit(self):
		if not self.trainee:
			return

		trainee_user = frappe.db.get_value("Employee", self.trainee, "user_id")
		if not trainee_user:
			return

		update_competency_assignments_for_trainee(trainee_user)

	def on_cancel(self):
		_clear_draft_assignment_links_for_instruction(self.name)


def _update_assignment_instruction_link(assignment_name, instruction_name):
	if not assignment_name:
		return

	assignment = frappe.get_doc("Competency Assignment", assignment_name)
	assignment.competency_instruction = instruction_name or ""
	if not instruction_name:
		assignment.status = "Planned"
	assignment.db_update()


def _clear_draft_assignment_links_for_instruction(instruction_name):
	if not instruction_name:
		return

	draft_staff_profiles = frappe.get_all(
		"Staff Profile",
		filters={
			"docstatus": 0,
			"status": ["in", ["", "Draft"]],
		},
		fields=["name"],
	)
	if not draft_staff_profiles:
		return

	draft_profile_names = [row.get("name") for row in draft_staff_profiles if row.get("name")]
	if not draft_profile_names:
		return

	linked_assignments = frappe.get_all(
		"Competency Assignment",
		filters={
			"parenttype": "Staff Profile",
			"parent": ["in", draft_profile_names],
			"competency_instruction": instruction_name,
		},
		fields=["name"],
	)
	for assignment in linked_assignments:
		_update_assignment_instruction_link(assignment.get("name"), "")


@frappe.whitelist()
def has_submitted_instruction_for_assignment(competency_assignment):
	if not competency_assignment:
		return False
	return frappe.db.exists("Competency Instruction", {
		"competency_assignment": competency_assignment,
		"docstatus": 1
	})


@frappe.whitelist()
def get_linked_instruction_for_assignment(competency_assignment):
	if not competency_assignment:
		return None
	return frappe.db.get_value("Competency Instruction", {
		"competency_assignment": competency_assignment,
		"docstatus": 1
	}, "name")


@frappe.whitelist()
def get_staff_profile_parent_for_assignment(competency_assignment):
	if not competency_assignment:
		return None
	assignment = frappe.get_doc("Competency Assignment", competency_assignment)
	if not assignment:
		return None
	if assignment.parenttype == "Staff Profile":
		return assignment.parent
	return None


@frappe.whitelist()
def get_assignment_refresh_data(competency_assignment):
	if not competency_assignment:
		return {}
	assignment = frappe.get_doc("Competency Assignment", competency_assignment)
	if not assignment:
		return {}
	if assignment.parenttype and assignment.parent:
		parent = frappe.get_doc(assignment.parenttype, assignment.parent)
		parent.check_permission("read")
	return {
		"status": assignment.status,
		"competency_instruction": assignment.competency_instruction,
	}


def _get_assignment_context(competency_assignment):
	"""Return the Competency Assignment and the Employee (trainee) of its Staff Profile; requires read permission on the profile."""
	assignment = frappe.get_doc("Competency Assignment", competency_assignment)
	if assignment.parenttype != "Staff Profile" or not assignment.parent:
		frappe.throw(_("The Competency Assignment {0} does not belong to a Staff Profile.").format(competency_assignment))
	frappe.get_doc("Staff Profile", assignment.parent).check_permission("read")
	return assignment, frappe.db.get_value("Staff Profile", assignment.parent, "employee")


def _get_departments_with_descendants(departments):
	"""Return the given Departments and all their Sub-Departments (nested set: descendants lie within lft/rgt of the parent)."""
	result = set(departments)
	for department in departments:
		bounds = frappe.db.get_value("Department", department, ["lft", "rgt"], as_dict=True)
		if not bounds or bounds.get("lft") is None or bounds.get("rgt") is None:
			continue
		descendants = frappe.get_all(
			"Department",
			filters={"lft": [">", bounds.get("lft")], "rgt": ["<", bounds.get("rgt")]},
			fields=["name"],
		)
		result.update(row.get("name") for row in descendants)
	return result


def _is_responsible_person(employee, departments):
	"""Return True if employee is listed in the Responsible Persons table of at least one of the departments."""
	if not employee or not departments:
		return False
	return bool(frappe.get_all(
		"Employee Link",
		filters={
			"parenttype": "Department",
			"parentfield": "responsible",
			"parent": ["in", sorted(departments)],
			"employee": employee,
		},
		fields=["name"],
		limit=1,
	))


def get_instruction_authorization_errors(competency_name, trainee_employee, user):
	"""
	Check whether user may confirm an instruction of competency_name for trainee_employee.

	:return: [] if authorized; [reason] if user has no Employee at all;
		otherwise [supervisor_reason, assessor_reason], matching the two allowed roles in the error message
	"""
	user_employee = frappe.db.get_value("Employee", {"user_id": user}, "name") if user else None
	if not user_employee:
		return [_("No Employee is linked to your user {0}, so you can neither be identified as the supervisor (Reports to) nor as an Additional Qualified Assessor.").format(user)]

	competency = frappe.get_doc("Competency", competency_name)
	supervisor = frappe.db.get_value("Employee", trainee_employee, "reports_to") if trainee_employee else None
	linked_departments = sorted({row.department for row in (competency.departments or []) if row.department})

	# Role 1: supervisor of the trainee who is also Responsible Person of a (Sub-)Department of the Competency.
	if not supervisor:
		supervisor_error = _("No supervisor (Reports to) is set for Employee {0}.").format(trainee_employee)
	elif user_employee != supervisor:
		supervisor_error = _("You are not the supervisor (Reports to) of Employee {0}. The supervisor is {1}.").format(trainee_employee, supervisor)
	elif not linked_departments:
		supervisor_error = _("You are the supervisor (Reports to) of Employee {0}, but Competency {1} has no linked Department.").format(trainee_employee, competency_name)
	elif not _is_responsible_person(supervisor, _get_departments_with_descendants(linked_departments)):
		supervisor_error = _(
			"You are the supervisor (Reports to) of Employee {0}, but you are not a Responsible Person of any Department "
			"linked to Competency {1} ({2}) or of one of their Sub-Departments."
		).format(trainee_employee, competency_name, ", ".join(linked_departments))
	else:
		return []

	# Role 2: Additional Qualified Assessor entered on the Competency.
	assessors = {row.employee for row in (competency.get("qualified_assessors") or []) if row.employee}
	if not assessors:
		assessor_error = _("Competency {0} has no Additional Qualified Assessor.").format(competency_name)
	elif user_employee not in assessors:
		assessor_error = _("You are not listed as an Additional Qualified Assessor of Competency {0}.").format(competency_name)
	else:
		return []
	return [supervisor_error, assessor_error]


def _throw_if_not_authorized(competency_name, trainee_employee, user):
	"""Throw an explanatory error listing both allowed roles unless user may confirm the instruction."""
	errors = get_instruction_authorization_errors(competency_name, trainee_employee, user)
	if not errors:
		return
	supervisor_rule = _(
		"<b>The supervisor (Reports to) of the Employee</b>, if this person is also a Responsible Person of at least one "
		"Department linked to the Competency or of one of their Sub-Departments."
	)
	assessor_rule = _("<b>An Additional Qualified Assessor</b> entered on the Competency.")
	if len(errors) == 1:
		rules = "<ol><li>{0}</li><li>{1}</li></ol>{2}".format(supervisor_rule, assessor_rule, errors[0])
	else:
		rules = "<ol><li>{0}<br>{1}</li><li>{2}<br>{3}</li></ol>".format(supervisor_rule, errors[0], assessor_rule, errors[1])
	frappe.throw(
		_(
			"You are not allowed to confirm the Competency Instruction for Competency {0} and Employee {1}.<br><br>"
			"A Competency Instruction can only be confirmed by one of the following persons:{2}"
		).format(frappe.bold(competency_name), frappe.bold(trainee_employee), rules),
		title=_("Not Allowed to Confirm Instruction"),
	)


@frappe.whitelist()
def check_instruction_authorization(competency_assignment):
	"""Called by the Confirm Instruction button before the dialog opens; throws if the current user is not authorized."""
	assignment, trainee_employee = _get_assignment_context(competency_assignment)
	_throw_if_not_authorized(assignment.competency, trainee_employee, frappe.session.user)
	return True


def instruction_must_be_renewed(previous_competency, new_competency):
	"""
	Return True if an instruction given for previous_competency cannot be reused for new_competency, i.e. if
	the prerequisite types, the linked QM Documents (compared without version suffix) or the linked trainings differ.
	"""
	if previous_competency == new_competency:
		return False
	previous = frappe.get_doc("Competency", previous_competency)
	new = frappe.get_doc("Competency", new_competency)

	def prerequisite_types(doc):
		return sorted({row.competency_prerequisite for row in (doc.prerequisite_types or []) if row.competency_prerequisite})

	def qm_document_bases(doc):
		return sorted(split_versioned_name(row.qm_document)[0] for row in (doc.qm_documents or []) if row.qm_document)

	def training_templates(doc):
		return sorted({row.training_template for row in (doc.trainings or []) if row.training_template})

	return (
		prerequisite_types(previous) != prerequisite_types(new)
		or qm_document_bases(previous) != qm_document_bases(new)
		or training_templates(previous) != training_templates(new)
	)


def carry_over_instruction(source_instruction, target_assignment):
	"""
	Submit a copy of source_instruction (same instructor, date, trainee, remarks) for target_assignment and link it.

	:return: name of the new Competency Instruction, or None if target_assignment already has one or the source is not usable
	"""
	if not source_instruction or not target_assignment or has_submitted_instruction_for_assignment(target_assignment):
		return None
	source = frappe.get_doc("Competency Instruction", source_instruction)
	if source.docstatus != 1 or source.status == "Invalidated":
		return None
	doc = frappe.get_doc({
		"doctype": "Competency Instruction",
		"instructor": source.instructor,
		"date": source.date,
		"trainee": source.trainee,
		"competency_assignment": target_assignment,
		"remarks": source.remarks or "",
	})
	doc.flags.ignore_instructor_authorization = True
	doc.insert(ignore_permissions=True)
	doc.submit()
	doc.add_comment(
		"Comment",
		_("Automatically carried over from Competency Instruction {0} because the instruction-relevant Competency requirements did not change.").format(source.name),
	)
	_update_assignment_instruction_link(target_assignment, doc.name)
	return doc.name


@frappe.whitelist()
def create_and_submit_instruction(date, trainee, competency_assignment, remarks=None):
	"""
	Create and submit an instruction with the current user as Instructor; authorization is checked in before_submit.
	The remarks start with the confirmed INSTRUCTION_STATEMENT, followed by the optional remarks of the dialog.
	"""
	if not date or not trainee or not competency_assignment:
		frappe.throw("Date, trainee and competency assignment are required.")

	if has_submitted_instruction_for_assignment(competency_assignment):
		frappe.throw("A submitted Competency Instruction already exists for this Competency Assignment.")

	doc = frappe.get_doc({
		"doctype": "Competency Instruction",
		"instructor": frappe.session.user,
		"date": date,
		"trainee": trainee,
		"competency_assignment": competency_assignment,
		"remarks": "\n\n".join(text for text in (INSTRUCTION_STATEMENT, (remarks or "").strip()) if text),
	})
	doc.insert(ignore_permissions=True)
	doc.submit()

	_update_assignment_instruction_link(competency_assignment, doc.name)
	return doc.name
