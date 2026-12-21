# -*- coding: utf-8 -*-
# Copyright (c) 2024, Microsynth, libracore and contributors and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import frappe
from frappe import _
from frappe.core.doctype.communication.email import make
from frappe.model.document import Document
from frappe.utils import add_months, cint, formatdate, get_url_to_form, getdate, nowdate

from microsynth.qms.doctype.competency_assignment.competency_assignment import (
	_get_passed_training_courses,
	update_competency_assignments_for_trainee,
)


class QMTrainingCourse(Document):
	def before_insert(self):
		# Courses created without the form (e.g. via API) get the proposed expiry date as well.
		if not self.expiry_date:
			self.expiry_date = _get_default_expiry_date(self.training_template, self.date, self.end_date)

	def before_submit(self):
		if len(self.participants or []) == 0:
			frappe.throw(_("Please add at least one participant before submitting."))
		missing = _get_missing_participant_outcomes(self.participants)
		if missing:
			frappe.throw(
				_("Please set an Outcome for all participants before submitting. Missing Outcome: {0}").format(", ".join(missing)),
				title=_("Missing participant outcomes"),
			)
		trainer_error = _is_missing_trainer(self)
		if trainer_error:
			frappe.throw(_(trainer_error), title=_("Missing trainer"))

	def on_submit(self):
		if not self.training_template:
			return

		passed_users = {
			participant.user
			for participant in (self.participants or [])
			if participant.user and participant.outcome == "Passed"
		}
		for user in sorted(passed_users):
			update_competency_assignments_for_trainee(user, self.doctype, self.name)


def _get_default_expiry_date(training_template, date, end_date=None):
	"""
	Return the last training day (end_date, otherwise date) plus the validity period of the template,
	or None if the template has no validity period (unique training that remains valid indefinitely).
	"""
	last_training_day = end_date or date
	if not training_template or not last_training_day:
		return None
	validity_months = cint(frappe.db.get_value("QM Training Template", training_template, "validity_months"))
	if validity_months <= 0:
		return None
	return add_months(getdate(last_training_day), validity_months)


@frappe.whitelist()
def get_default_expiry_date(training_template, date, end_date=None):
	"""Return the proposed Expiry Date for the QM Training Course form (see _get_default_expiry_date)."""
	if training_template and not frappe.has_permission("QM Training Template", "read", training_template):
		raise frappe.PermissionError
	return _get_default_expiry_date(training_template, date, end_date)


def _is_missing_trainer(course):
	if not getattr(course, "int_ext", None):
		return "Trainer type is required."
	if course.int_ext == "Internal":
		if not getattr(course, "internal_trainer", None):
			return "Please select an Internal Trainer before submitting."
		return None
	if course.int_ext == "External":
		if not getattr(course, "external_trainer", None):
			return "Please enter an External Trainer before submitting."
		return None
	return "Please select a valid Trainer type before submitting."


def _get_missing_participant_outcomes(participants):
	missing = []
	for participant in participants or []:
		if getattr(participant, "outcome", None) not in (None, ""):
			continue
		user = getattr(participant, "user", None)
		if user:
			missing.append(user)
			continue
		idx = getattr(participant, "idx", None)
		missing.append(f"Row {idx}" if idx else "Unnamed participant")
	return missing


@frappe.whitelist()
def get_proposed_participants(training_template, docname=None):
	"""Return readable employees with outstanding competencies for this template."""
	if docname:
		course = frappe.get_doc("QM Training Course", docname)
		course.check_permission("write")
		if course.docstatus != 0:
			frappe.throw(_("Participants can only be proposed for a draft QM Training Course."))
		if course.training_template != training_template:
			frappe.throw(_("The Training Template has changed. Please reload the QM Training Course."))
	elif not frappe.has_permission("QM Training Course", "create"):
		frappe.throw(_("Not permitted to create a QM Training Course."), frappe.PermissionError)

	if not training_template:
		return []
	frappe.get_doc("QM Training Template", training_template).check_permission("read")

	training_links = frappe.get_all(
		"QM Training Template Link",
		filters={
			"parenttype": "Competency",
			"parentfield": "trainings",
			"training_template": training_template,
		},
		fields=["parent"],
	)
	competency_names = sorted({row.parent for row in training_links})
	if not competency_names:
		return []

	assignments = frappe.get_all(
		"Competency Assignment",
		filters={
			"parenttype": "Staff Profile",
			"parentfield": "competencies",
			"competency": ["in", competency_names],
		},
		fields=["parent", "status"],
	)
	# Include empty statuses as well as Planned; only Achieved is excluded.
	profile_names = sorted({row.parent for row in assignments if row.status != "Achieved"})
	if not profile_names:
		return []

	profiles = frappe.get_list(
		"Staff Profile",
		filters={"name": ["in", profile_names], "docstatus": ["!=", 2]},
		fields=["employee", "status"],
		limit_page_length=0,
	)
	employee_names = sorted({row.employee for row in profiles if row.employee and row.status != "Cancelled"})
	if not employee_names:
		return []

	employees = frappe.get_list(
		"Employee",
		filters={"name": ["in", employee_names], "user_id": ["is", "set"]},
		fields=["name", "employee_name", "user_id"],
		order_by="employee_name asc, name asc",
		limit_page_length=0,
	)
	participants = []
	seen_users = set()
	for employee in employees:
		if not employee.user_id or employee.user_id in seen_users:
			continue
		seen_users.add(employee.user_id)
		participants.append({
			"employee": employee.name,
			"employee_name": employee.employee_name,
			"user": employee.user_id,
		})
	# The form excludes current participants, including unsaved additions/removals.
	return participants


def _get_passed_participants(course_names):
	"""Return (parent, user) of all participants with outcome Passed in the given QM Training Courses."""
	if not course_names:
		return []
	return frappe.get_all(
		"QM Training Course Participant",
		filters={
			"parent": ["in", course_names],
			"parenttype": "QM Training Course",
			"parentfield": "participants",
			"outcome": "Passed",
			"user": ["is", "set"],
		},
		fields=["parent", "user"],
	)


def reset_competencies_for_expired_training_courses():
	"""
	Set Achieved Competency Assignments to Planned if the QM Training Course of a linked QM Training Template
	expired and the employee has no other valid passed QM Training Course for this template.
	"""
	expired_courses = frappe.get_all(
		"QM Training Course",
		filters={"docstatus": 1, "expiry_date": ["<", nowdate()], "training_template": ["is", "set"]},
		fields=["name", "training_template", "expiry_date"],
		order_by="expiry_date desc",
	)
	courses_by_name = {course.name: course for course in expired_courses}
	# Only the latest expired course per user and template is relevant for the explanatory comment.
	latest_expired_course = {}
	for participant in _get_passed_participants(list(courses_by_name)):
		course = courses_by_name[participant.parent]
		user_and_template = (participant.user, course.training_template)
		if user_and_template not in latest_expired_course or getdate(course.expiry_date) > getdate(latest_expired_course[user_and_template].expiry_date):
			latest_expired_course[user_and_template] = course

	for (user, template), course in sorted(latest_expired_course.items()):
		# Another passed course that is still valid keeps the Competencies Achieved.
		if _get_passed_training_courses(user, template):
			continue
		employee = frappe.db.get_value("Employee", {"user_id": user}, "name")
		if employee:
			_reset_achieved_assignments(employee, course)


def _reset_achieved_assignments(employee, course):
	"""
	Set all Achieved assignments of the employee's current Staff Profiles (Draft, To Sign, Valid) to Planned
	if their Competency (any version) links the template of the expired course, and comment on each profile.
	"""
	template_links = frappe.get_all(
		"QM Training Template Link",
		filters={"parenttype": "Competency", "parentfield": "trainings", "training_template": course.training_template},
		fields=["parent"],
	)
	competency_names = sorted({row.parent for row in template_links if row.parent})
	if not competency_names:
		return
	profiles = frappe.get_all(
		"Staff Profile",
		filters={"employee": employee, "docstatus": ["!=", 2]},
		fields=["name", "status"],
	)
	profile_names = [row.name for row in profiles if row.status not in ("Archived", "Cancelled")]
	if not profile_names:
		return
	assignments = frappe.get_all(
		"Competency Assignment",
		filters={
			"parenttype": "Staff Profile",
			"parentfield": "competencies",
			"parent": ["in", profile_names],
			"competency": ["in", competency_names],
			"status": "Achieved",
		},
		fields=["name", "parent", "competency", "competency_title"],
	)
	for assignment in assignments:
		frappe.db.set_value(
			"Competency Assignment",
			assignment.name,
			{"status": "Planned", "competency_achieved_on": None},
			update_modified=False,
		)
		frappe.get_doc("Staff Profile", assignment.parent).add_comment(
			"Comment",
			_(
				"Competency {0} ({1}) was automatically set to Planned because the QM Training Course {2} for QM Training Template {3} "
				"expired on {4}. A new QM Training Course with outcome Passed is required."
			).format(
				assignment.competency,
				assignment.competency_title or assignment.competency,
				course.name,
				course.training_template,
				formatdate(course.expiry_date),
			),
		)


def notify_expiring_training_courses(months=2):
	"""
	Notify passed participants once if their QM Training Course expires within the given number of months
	and no other passed QM Training Course for the same template is valid for longer.
	"""
	today = getdate(nowdate())
	courses = frappe.get_all(
		"QM Training Course",
		filters={
			"docstatus": 1,
			"expiry_date": ["between", [today, add_months(today, months)]],
			"training_template": ["is", "set"],
		},
		fields=["name", "training_template", "topic", "expiry_date"],
	)
	courses_by_name = {course.name: course for course in courses}
	for participant in _get_passed_participants(list(courses_by_name)):
		course = courses_by_name[participant.parent]
		user = participant.user
		courses_valid_longer = [
			other for other in _get_passed_training_courses(user, course.training_template)
			if other.get("name") != course.name
			and (not other.get("expiry_date") or getdate(other.get("expiry_date")) > getdate(course.expiry_date))
		]
		if courses_valid_longer or not frappe.db.get_value("User", user, "enabled"):
			continue
		subject = f"Your QM Training Course {course.name} expires on {formatdate(course.expiry_date)}"
		# The job runs daily during the whole notice period; an existing Communication means already notified.
		if frappe.db.exists("Communication", {
			"reference_doctype": "QM Training Course",
			"reference_name": course.name,
			"recipients": ["like", f"%{user}%"],
			"subject": subject,
		}):
			continue
		first_name = frappe.db.get_value("User", user, "first_name") or user
		url = get_url_to_form("QM Training Course", course.name)
		# TODO: Use an Email Template instead of hardcoding the email content
		make(
			doctype="QM Training Course",
			name=course.name,
			recipients=user,
			sender="qm@microsynth.ch",
			sender_full_name="QAU",
			subject=subject,
			content=(
				f"Dear {first_name},<br><br>the validity of your QM Training Course <a href={url}>{course.name}</a> "
				f"({course.topic}, QM Training Template {course.training_template}) expires on {formatdate(course.expiry_date)}. "
				"Please complete a new QM Training Course for this QM Training Template before this date. "
				"Otherwise, the Competencies requiring this training will be set to Planned."
			),
			send_email=True,
		)


# TODO: Create the daily cronjob on the production server (see docstring below).
def check_training_course_validity():
	"""
	Reset Competencies of expired QM Training Courses and notify participants two months before expiry.

	Should be run by a daily cronjob in the early morning:
	45 4 * * * cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.qms.doctype.qm_training_course.qm_training_course.check_training_course_validity

	bench execute microsynth.qms.doctype.qm_training_course.qm_training_course.check_training_course_validity
	"""
	reset_competencies_for_expired_training_courses()
	frappe.db.commit()
	notify_expiring_training_courses()
	frappe.db.commit()
