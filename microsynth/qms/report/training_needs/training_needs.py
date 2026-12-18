# Copyright (c) 2026, Microsynth
# For license information, please see license.txt

from __future__ import unicode_literals

import frappe
from frappe import _
from frappe.utils import add_months, getdate, nowdate

from microsynth.qms.doctype.competency_assignment.competency_assignment import (
	_get_passed_training_courses,
	_is_training_course_expired,
)

DEFAULT_EXPIRING_UNTIL_MONTHS = 2


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"label": _("Employee"), "fieldname": "employee", "fieldtype": "Link", "options": "Employee", "width": 110},
		{"label": _("Employee Name"), "fieldname": "employee_name", "fieldtype": "Data", "width": 160},
		{"label": _("Staff Profile"), "fieldname": "staff_profile", "fieldtype": "Link", "options": "Staff Profile", "width": 120},
		{"label": _("Staff Profile Status"), "fieldname": "staff_profile_status", "fieldtype": "Data", "width": 90},
		{"label": _("Competency"), "fieldname": "competency", "fieldtype": "Link", "options": "Competency", "width": 110},
		{"label": _("Competency Title"), "fieldname": "competency_title", "fieldtype": "Data", "width": 200},
		{"label": _("QM Training Template"), "fieldname": "training_template", "fieldtype": "Link", "options": "QM Training Template", "width": 110},
		{"label": _("Topic"), "fieldname": "topic", "fieldtype": "Data", "width": 200},
		{"label": _("Last Passed QM Training Course"), "fieldname": "training_course", "fieldtype": "Link", "options": "QM Training Course", "width": 140},
		{"label": _("Course Date"), "fieldname": "course_date", "fieldtype": "Date", "width": 95},
		{"label": _("Expiry Date"), "fieldname": "expiry_date", "fieldtype": "Date", "width": 95},
		{"label": _("Training Status"), "fieldname": "training_status", "fieldtype": "Data", "width": 110},
	]


def get_data(filters):
	"""
	Return one row per employee, current Staff Profile, assigned Competency and linked QM Training Template.
	Trainings expiring on or before filters.expiring_until are Renewal Due; Valid ones are hidden unless filters.show_valid is set.
	"""
	conditions = []
	values = {}
	for fieldname in ("company", "department"):
		if filters.get(fieldname):
			conditions.append(f"employee.{fieldname} = %({fieldname})s")
			values[fieldname] = filters.get(fieldname)
	if filters.get("employee"):
		conditions.append("profile.employee = %(employee)s")
		values["employee"] = filters.get("employee")
	if filters.get("training_template"):
		conditions.append("training.training_template = %(training_template)s")
		values["training_template"] = filters.get("training_template")
	conditions_sql = "".join(f" AND {condition}" for condition in conditions)

	rows = frappe.db.sql(f"""
		SELECT
			profile.employee,
			employee.employee_name,
			employee.user_id,
			profile.name AS staff_profile,
			profile.status AS staff_profile_status,
			assignment.competency,
			assignment.competency_title,
			training.training_template,
			template.topic
		FROM `tabStaff Profile` profile
		INNER JOIN `tabEmployee` employee ON employee.name = profile.employee
		INNER JOIN `tabCompetency Assignment` assignment
			ON assignment.parent = profile.name
			AND assignment.parenttype = 'Staff Profile'
			AND assignment.parentfield = 'competencies'
		INNER JOIN `tabQM Training Template Link` training
			ON training.parent = assignment.competency
			AND training.parenttype = 'Competency'
			AND training.parentfield = 'trainings'
		LEFT JOIN `tabQM Training Template` template ON template.name = training.training_template
		WHERE profile.docstatus < 2
			AND IFNULL(profile.status, '') NOT IN ('Archived', 'Cancelled')
			AND employee.status = 'Active'
			{conditions_sql}
		ORDER BY employee.employee_name, profile.employee, profile.name, assignment.idx, training.idx
	""", values=values, as_dict=True)

	expiring_until = getdate(filters.get("expiring_until") or add_months(getdate(nowdate()), DEFAULT_EXPIRING_UNTIL_MONTHS))
	# The same user and template can appear in several profiles and competencies.
	status_by_user_and_template = {}
	data = []
	for row in rows:
		user_and_template = (row.user_id, row.training_template)
		if user_and_template not in status_by_user_and_template:
			status_by_user_and_template[user_and_template] = get_training_status(row.user_id, row.training_template, expiring_until)
		row.update(status_by_user_and_template[user_and_template])
		if row.training_status == "Valid" and not filters.get("show_valid"):
			continue
		row.pop("user_id", None)
		data.append(row)
	return data


def get_training_status(user, training_template, expiring_until):
	"""
	Return the training status of user for training_template and the course it is based on:

	- No User: the employee has no user, so course participation cannot be checked
	- Missing: the user never passed a course of this template
	- Expired: all passed courses are expired (the latest expired course is shown)
	- Renewal Due: the longest valid course expires on or before expiring_until
	- Valid: otherwise (the longest valid course is shown)
	"""
	if not user:
		return {"training_status": "No User", "training_course": None, "course_date": None, "expiry_date": None}
	courses = _get_passed_training_courses(user, training_template, include_expired=True)
	if not courses:
		return {"training_status": "Missing", "training_course": None, "course_date": None, "expiry_date": None}

	valid_courses = [course for course in courses if not _is_training_course_expired(course)]
	if valid_courses:
		# Courses without expiry date never expire.
		course = max(valid_courses, key=lambda c: (c.get("expiry_date") is None, getdate(c.get("expiry_date") or c.get("date"))))
		expiry_date = course.get("expiry_date")
		status = "Renewal Due" if expiry_date and getdate(expiry_date) <= expiring_until else "Valid"
	else:
		course = max(courses, key=lambda c: getdate(c.get("expiry_date")))
		status = "Expired"
	return {
		"training_status": status,
		"training_course": course.get("name"),
		"course_date": course.get("date"),
		"expiry_date": course.get("expiry_date"),
	}
