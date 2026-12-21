# -*- coding: utf-8 -*-
# Copyright (c) 2026, Microsynth
# For license information, please see license.txt

from __future__ import unicode_literals

import csv
from datetime import datetime

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, nowdate, now_datetime

from microsynth.qms.doctype.competency_assignment.competency_assignment import (
    _get_submitted_competency_instructions,
    get_competency_requirement_details,
    update_competency_assignments_for_trainee,
)
from microsynth.qms.doctype.competency_instruction.competency_instruction import (
    carry_over_instruction,
    get_linked_instruction_for_assignment,
    instruction_must_be_renewed,
)
from microsynth.qms.doctype.staff_profile_template.staff_profile_template import (
    _get_validated_staff_profile_template,
    get_staff_profile_template_competency_values,
)
from microsynth.qms.signing import sign as signing_sign
from microsynth.qms.versioning import get_newer_active_versions, get_next_suffix, get_versioned_documents, insert_new_version


class StaffProfile(Document):
    def validate(self):
        # Automatic updates may leave other outdated rows untouched until their new version is submitted.
        if not self.flags.ignore_invalid_competency_versions:
            _throw_if_invalid_competency_versions(self.competencies)

    def before_submit(self):
        self.status = "To Sign"
        if self.employee:
            existing = has_valid_staff_profile(self.employee, self.name).get("name")
            if existing:
                if not getattr(self, "confirm_valid_staff_profile_replacement", None):
                    frappe.throw(
                        _(
                            "A valid Staff Profile already exists for this employee: {0}. "
                            "Please confirm that this profile should replace the existing valid version before submitting."
                        ).format(frappe.bold(existing)),
                        title=_("Existing valid Staff Profile"),
                    )

    def on_submit(self):
        self.status = "To Sign"
        self.save()
        _update_achieved_competencies_for_staff_profile(self)
        frappe.db.commit()

    def on_cancel(self):
        self.status = "Cancelled"
        self.db_set("status", "Cancelled", update_modified=False)
        frappe.db.commit()


def _is_draft_staff_profile(profile):
    return profile.docstatus == 0 and profile.status in (None, "", "Draft")


def _get_staff_profile_template_details_for_employee(employee):
    if not employee:
        return {}

    employee_doc = frappe.get_doc("Employee", employee)
    employee_doc.check_permission("read")

    job_applicant_name = employee_doc.get("job_applicant")
    if not job_applicant_name:
        return {}
    try:
        job_applicant = frappe.get_doc("Job Applicant", job_applicant_name)
        job_applicant.check_permission("read")

        job_opening_name = job_applicant.get("job_title")
        if not job_opening_name:
            return {}

        job_opening = frappe.get_doc("Job Opening", job_opening_name)
        job_opening.check_permission("read")

        template_name = job_opening.get("staff_profile_template")
        if not template_name:
            return {}

        template = frappe.get_doc("Staff Profile Template", template_name)
        template.check_permission("read")
    except (frappe.DoesNotExistError, frappe.PermissionError):
        return {}

    if getattr(template, "disabled", False):
        return {}

    return {
        "template_name": template.name,
        "template_title": template.get("template_title") or template.name,
    }


def _get_writable_draft_staff_profile(docname):
    profile = frappe.get_doc("Staff Profile", docname)
    profile.check_permission("write")
    if not _is_draft_staff_profile(profile):
        frappe.throw(_("Template competencies can only be added to a saved Staff Profile draft."))
    return profile


@frappe.whitelist()
def get_department_competencies(docname, employee=None):
    """Return readable, valid competencies for a saved draft's employee departments."""
    profile = _get_writable_draft_staff_profile(docname)

    # Use the current form value if the employee has been changed without saving.
    employee = employee or profile.employee
    if not employee:
        return []

    employee_doc = frappe.get_doc("Employee", employee)
    employee_doc.check_permission("read")
    departments = {row.department for row in employee_doc.get("additional_departments") or [] if row.department}
    if employee_doc.department:
        departments.add(employee_doc.department)
    if not departments:
        return []

    department_links = frappe.get_all(
        "Department Link",
        filters={
            "parenttype": "Competency",
            "parentfield": "departments",
            "department": ["in", sorted(departments)],
        },
        fields=["parent"],
    )
    competency_names = sorted({row.parent for row in department_links})
    if not competency_names:
        return []

    # get_list applies Competency permissions; get_all would bypass them.
    # The client excludes its current assignments, including unsaved changes.
    return frappe.get_list(
        "Competency",
        filters={"name": ["in", competency_names], "status": "Valid", "docstatus": 1},
        fields=["name", "title"],
        order_by="title asc, name asc",
        limit_page_length=0,
    )


@frappe.whitelist()
def get_linked_staff_profile_template(docname, employee=None):
    profile = _get_writable_draft_staff_profile(docname)

    employee = employee or profile.employee
    if not employee:
        return {}

    return _get_staff_profile_template_details_for_employee(employee)


@frappe.whitelist()
def get_template_competencies(docname, template_name=None):
    profile = _get_writable_draft_staff_profile(docname)

    if not template_name:
        frappe.throw(_("Please select a Staff Profile Template."))

    template = _get_validated_staff_profile_template(template_name)
    existing_competencies = {
        row.get("competency")
        for row in (profile.get("competencies") or [])
        if row.get("competency")
    }
    competencies = [
        row for row in get_staff_profile_template_competency_values(template)
        if row.get("competency") and row.get("competency") not in existing_competencies
    ]
    return {
        "template_name": template.name,
        "template_title": template.get("template_title") or template.name,
        "competencies": competencies,
    }


@frappe.whitelist()
def get_process_owner_for_employee(employee):
    """Return the process owner for an employee based on user process assignments."""
    if not employee:
        return None

    employee_user = frappe.db.get_value("Employee", employee, "user_id")
    if not employee_user:
        return None

    user_settings_name = frappe.db.get_value("User Settings", {"user": employee_user}, "name")
    if not user_settings_name:
        return None

    assignments = frappe.db.get_all(
        "QM User Process Assignment",
        filters={"parent": user_settings_name},
        fields=["company", "qm_process"],
    )
    owner_users = set()
    for assignment in assignments:
        owners = frappe.db.get_all(
            "QM Process Owner",
            filters={
                "qm_process": assignment.get("qm_process"),
                "company": assignment.get("company"),
            },
            fields=["process_owner"],
        )
        for owner in owners:
            owner_users.add(owner.get("process_owner"))

    if not owner_users:
        return None

    return sorted(owner_users)[0]


@frappe.whitelist()
def get_signing_users(employee):
    employee_user = None
    if employee:
        employee_user = frappe.db.get_value("Employee", employee, "user_id")

    return {
        "employee_user": employee_user,
        "process_owner": get_process_owner_for_employee(employee),
    }


@frappe.whitelist()
def has_valid_staff_profile(employee, current_name=None):
    if not employee:
        return {"has_valid": False}

    filters = {
        "employee": employee,
        "status": "Valid",
        "docstatus": 1,
    }
    if current_name:
        filters["name"] = ["!=", current_name]

    valid_profile = frappe.db.exists("Staff Profile", filters)
    return {"has_valid": bool(valid_profile), "name": valid_profile}


@frappe.whitelist()
def create_new_version(docname):
    if not docname:
        frappe.throw(_("Missing Staff Profile name."))

    current_doc = frappe.get_doc("Staff Profile", docname)
    if current_doc.docstatus != 1 or current_doc.status != "Valid":
        frappe.throw(
            _("A new Staff Profile version can only be created from a submitted profile in status Valid.")
        )
    new_doc = _build_new_staff_profile_version(current_doc)
    source_rows = list(current_doc.competencies or [])
    insert_new_version(new_doc, current_doc.name)
    # copy_doc keeps the row order, so source and new rows can be paired by position.
    _carry_over_instructions(new_doc.employee, zip(source_rows, new_doc.competencies or []))
    frappe.db.commit()
    return {"name": new_doc.name}


def _build_new_staff_profile_version(current_doc):
    """
    Return an unsaved draft copy of current_doc named as its next version (e.g. SP-26.0001-2); insert it with insert_new_version.
    Signatures and instruction links are reset; invalid Competency versions are replaced by their latest Valid version.
    """
    docname = current_doc.name
    base_name, current_suffix, available_versions = get_versioned_documents("Staff Profile", docname)
    newer_versions = get_newer_active_versions(available_versions, current_suffix)

    if newer_versions:
        frappe.throw(
            _(
                "Cannot create a new version for Staff Profile {0}. A newer non-cancelled version already exists: {1}. "
                "Only the latest Staff Profile version may be used as the source for the next draft. "
                "Cancelled newer versions are ignored, but active newer versions still block creating another draft. "
                "Please continue from the newest active version instead."
            ).format(frappe.bold(docname), ", ".join(frappe.bold(name) for name in newer_versions)),
            title=_("Newer Version Exists"),
        )
    next_suffix = get_next_suffix(available_versions, current_suffix)
    if next_suffix > 99:
        frappe.throw(
            _("Cannot create a new version for Staff Profile {0} because the version suffix would exceed 99.").format(
                frappe.bold(docname)
            ),
            title=_("Version Limit Reached"),
        )
    new_name = "{0}-{1}".format(base_name, next_suffix)
    if frappe.db.exists("Staff Profile", new_name):
        frappe.throw(
            _("Cannot create a new version because the target Staff Profile name {0} already exists.").format(
                frappe.bold(new_name)
            ),
            title=_("Duplicate Version Name"),
        )
    new_doc = frappe.copy_doc(current_doc)
    _copy_assignments_without_instruction_links(getattr(new_doc, "competencies", None) or [])
    new_doc.name = new_name
    new_doc.docstatus = 0
    new_doc.status = "Draft"
    new_doc.employee_signed_on = None
    new_doc.employee_user = None
    new_doc.employee_signature = None
    new_doc.process_owner_signed_on = None
    new_doc.process_owner = None
    new_doc.process_owner_signature = None
    new_doc.owner = frappe.session.user
    new_doc.creation = None
    new_doc.modified = None
    new_doc.modified_by = None
    new_doc.flags.name_set = True
    _replace_invalid_competency_versions(new_doc)
    return new_doc


def _get_source_instruction(source_row, employee):
    """
    Return the Competency Instruction to copy for source_row: the one linked to the row itself or,
    as fallback, the newest submitted instruction of this employee for the same Competency version.
    """
    linked_instruction = get_linked_instruction_for_assignment(source_row.name) if source_row.name else None
    if linked_instruction:
        return linked_instruction
    instructions = _get_submitted_competency_instructions(source_row.competency, employee)
    if not instructions:
        return None
    return max(instructions, key=lambda row: (str(row.get("date") or ""), row.get("name") or "")).get("name")


def _carry_over_instructions(employee, row_pairs):
    """
    Copy the instruction of each source row to its target row on a new or updated Staff Profile.

    :param row_pairs: iterable of (source_row, target_row); target rows must already be saved (have a name)
    :return: Competencies of target rows that need a new instruction because instruction-relevant requirements changed
    """
    competencies_requiring_new_instruction = []
    for source_row, target_row in row_pairs:
        if not source_row.competency or not target_row.competency or not target_row.name:
            continue
        source_instruction = _get_source_instruction(source_row, employee)
        if not source_instruction:
            continue
        if instruction_must_be_renewed(source_row.competency, target_row.competency):
            competencies_requiring_new_instruction.append(target_row.competency)
            continue
        copied_instruction = carry_over_instruction(source_instruction, target_row.name)
        if copied_instruction:
            target_row.competency_instruction = copied_instruction
    return competencies_requiring_new_instruction


def _get_current_draft_staff_profile(employee):
    """Return the name of the newest Staff Profile draft of the employee, if any."""
    drafts = frappe.get_all(
        "Staff Profile",
        filters={"employee": employee, "docstatus": 0},
        fields=["name", "status"],
        order_by="creation desc",
    )
    return next((row.get("name") for row in drafts if row.get("status") in (None, "", "Draft")), None)


def _get_current_submitted_staff_profile(employee):
    """Return the newest submitted Staff Profile in status Valid or To Sign (a To Sign profile usually supersedes the Valid one)."""
    profiles = frappe.get_all(
        "Staff Profile",
        filters={"employee": employee, "docstatus": 1, "status": ["in", ["Valid", "To Sign"]]},
        fields=["name"],
        order_by="creation desc",
        limit=1,
    )
    return profiles[0].get("name") if profiles else None


def assign_new_competency_version(competency_name):
    """
    Assign a newly submitted Competency version as Planned to all employees whose current Staff Profiles
    contain a previous version. The current draft is updated or if not existent, a new draft version is created.

    Called from Competency.on_submit after the previous versions were set to Invalid.
    """
    _base_name, current_suffix, versions = get_versioned_documents("Competency", competency_name)
    previous_versions = [name for suffix, name, status, docstatus in versions if suffix < current_suffix]
    if not previous_versions:
        return
    assignments_of_previous_versions = frappe.get_all(
        "Competency Assignment",
        filters={
            "parenttype": "Staff Profile",
            "parentfield": "competencies",
            "competency": ["in", previous_versions],
        },
        fields=["parent"],
    )
    profile_names = sorted({row.get("parent") for row in assignments_of_previous_versions if row.get("parent")})
    if not profile_names:
        return
    profiles = frappe.get_all(
        "Staff Profile",
        filters={"name": ["in", profile_names], "docstatus": ["!=", 2]},
        fields=["employee", "status"],
    )
    # Archived profiles are history; only Draft, To Sign and Valid profiles count as current.
    employees = sorted({
        row.get("employee") for row in profiles
        if row.get("employee") and row.get("status") not in ("Archived", "Cancelled")
    })
    for employee in employees:
        # A failure for one employee must neither block the others nor the Competency submit.
        frappe.db.savepoint("assign_competency_version")
        try:
            _assign_competency_version_to_employee(employee, competency_name, previous_versions)
        except Exception:
            frappe.db.rollback(save_point="assign_competency_version")
            frappe.log_error(
                title="Competency version assignment failed",
                message=f"Competency: {competency_name}\nEmployee: {employee}\n{frappe.get_traceback()}",
            )


def _assign_competency_version_to_employee(employee, competency_name, previous_versions):
    """
    Put competency_name instead of its previous versions into the current Staff Profile draft of the employee.

    - Existing draft: only the rows of previous versions are replaced; a draft without such rows is left unchanged.
    - No draft: a new draft version of the newest submitted profile is created (a new Job Profile).
    Afterwards, instructions are carried over where allowed and a comment is added to the draft.
    """
    draft_name = _get_current_draft_staff_profile(employee)
    if draft_name:
        profile = frappe.get_doc("Staff Profile", draft_name)
        # Only the replaced rows are paired, so instructions are only carried over for them.
        row_pairs = _replace_competency_rows(profile, competency_name, previous_versions)
        if not row_pairs:
            return
        # Other rows may still link Invalid versions whose successor is not submitted yet.
        profile.flags.ignore_invalid_competency_versions = True
        profile.save(ignore_permissions=True)
    else:
        source_name = _get_current_submitted_staff_profile(employee)
        if not source_name:
            return
        source = frappe.get_doc("Staff Profile", source_name)
        source_rows = list(source.competencies or [])
        profile = _build_new_staff_profile_version(source)
        # All rows are paired because every row of a new Job Profile needs its instruction carried over.
        row_pairs = list(zip(source_rows, profile.competencies or []))
        title = frappe.db.get_value("Competency", competency_name, "title")
        for source_row, target_row in row_pairs:
            if source_row.competency in previous_versions:
                target_row.competency = competency_name
                target_row.competency_title = title
                target_row.status = "Planned"
                target_row.competency_achieved_on = None
                target_row.competency_instruction = ""
        profile.flags.ignore_invalid_competency_versions = True
        insert_new_version(profile, source_name, ignore_permissions=True)
        profile.add_comment(
            "Comment",
            _("Automatically created from Staff Profile {0} because the new Competency version {1} was submitted.").format(
                source_name, competency_name
            ),
        )

    replaced_row_pairs = [
        (source_row, target_row) for source_row, target_row in row_pairs
        if target_row.competency == competency_name and source_row.competency in previous_versions
    ]
    competencies_requiring_new_instruction = _carry_over_instructions(employee, row_pairs)
    message = _("Competency {0} was replaced by the new version {1} with status Planned.").format(
        ", ".join(sorted({source_row.competency for source_row, target_row in replaced_row_pairs})), competency_name
    )
    if competency_name in competencies_requiring_new_instruction:
        message += " " + _(
            "A new Competency Instruction is required because the Prerequisite Types, the linked QM Documents or the linked Trainings changed."
        )
    profile.add_comment("Comment", message)


def _replace_competency_rows(profile, competency_name, previous_versions):
    """
    Replace rows of previous versions in profile by new Planned rows of competency_name (keeping role, level, remarks).

    New rows instead of edited rows are needed because instructions are linked to the row name and would
    otherwise count as evidence for the new version. The new rows get their names when the profile is saved.

    :return: list of (old_row, new_row); empty if the profile contains no previous version
    """
    original_rows = list(profile.competencies or [])
    if not any(row.competency in previous_versions for row in original_rows):
        return []
    title = frappe.db.get_value("Competency", competency_name, "title")
    row_pairs = []
    # Rebuild the table to keep the original row order.
    profile.set("competencies", [])
    for row in original_rows:
        if row.competency not in previous_versions:
            profile.append("competencies", row)
            continue
        new_row = profile.append("competencies", {
            "competency": competency_name,
            "competency_title": title,
            "status": "Planned",
            "responsibility_role": row.responsibility_role,
            "level": row.level,
            "remarks": row.remarks,
        })
        row_pairs.append((row, new_row))
    for idx, row in enumerate(profile.competencies, start=1):
        row.idx = idx
    return row_pairs


RESET_COMPETENCIES_ROLES = ("QAU", "HR Manager")


@frappe.whitelist()
def reset_competencies(employee):
    """
    Irreversibly reset all competency evidence of an Employee:
    cancel the submitted QM Training Records of the linked User, set Confirmed Competency Instructions
    to Invalidated and comment and cancel all Staff Profiles. QM Training Courses are not changed.

    :return: names of the changed documents per doctype
    """
    if not set(frappe.get_roles()) & set(RESET_COMPETENCIES_ROLES):
        frappe.throw(_("Only users with the role QAU or HR Manager may reset competencies."), frappe.PermissionError)
    if not employee or not frappe.db.exists("Employee", employee):
        frappe.throw(_("Employee {0} does not exist.").format(employee))
    # Imported locally like in qm_document.py to avoid loading the large utils module on every import.
    from microsynth.microsynth.utils import force_cancel

    reason = _("Reset Competencies of Employee {0} by {1}.").format(employee, frappe.session.user)
    result = {"QM Training Record": [], "Competency Instruction": [], "Staff Profile": []}

    user = frappe.db.get_value("Employee", employee, "user_id")
    if user:
        for record in frappe.get_all("QM Training Record", filters={"trainee": user, "docstatus": 1}, fields=["name"]):
            record_doc = frappe.get_doc("QM Training Record", record.name)
            record_doc.flags.ignore_permissions = True
            record_doc.cancel()
            result["QM Training Record"].append(record_doc.name)

    instructions = frappe.get_all(
        "Competency Instruction",
        filters={"trainee": employee, "docstatus": 1, "status": "Confirmed"},
        fields=["name"],
    )
    for instruction in instructions:
        instruction_doc = frappe.get_doc("Competency Instruction", instruction.name)
        instruction_doc.status = "Invalidated"
        instruction_doc.flags.ignore_permissions = True
        # Saving a submitted document with track_changes creates the Version entry.
        instruction_doc.save()
        result["Competency Instruction"].append(instruction_doc.name)

    # Newest first, so newer versions are cancelled before the versions they were created from.
    profiles = frappe.get_all(
        "Staff Profile",
        filters={"employee": employee, "docstatus": ["<", 2]},
        fields=["name", "docstatus"],
        order_by="creation desc",
    )
    for profile in profiles:
        profile_doc = frappe.get_doc("Staff Profile", profile.name)
        profile_doc.add_comment("Comment", reason)
        if profile.docstatus == 1:
            profile_doc.flags.ignore_permissions = True
            profile_doc.cancel()
        else:
            # Drafts cannot be cancelled regularly.
            force_cancel("Staff Profile", profile.name)
        result["Staff Profile"].append(profile.name)

    frappe.get_doc("Employee", employee).add_comment(
        "Comment",
        reason + " " + _("Cancelled QM Training Records: {0}. Invalidated Competency Instructions: {1}. Cancelled Staff Profiles: {2}.").format(
            ", ".join(result["QM Training Record"]) or "-",
            ", ".join(result["Competency Instruction"]) or "-",
            ", ".join(result["Staff Profile"]) or "-",
        ),
    )
    frappe.db.commit()
    return result


@frappe.whitelist()
def sign_staff_profile(docname, user, password, role):
    if not docname or not user or not password or not role:
        frappe.throw(_("Missing required sign parameters."))

    doc = frappe.get_doc("Staff Profile", docname)
    if doc.status != "To Sign":
        frappe.throw(_("This Staff Profile is not awaiting signature."))

    employee_user = frappe.db.get_value("Employee", doc.employee, "user_id") if doc.employee else None
    process_owner = get_process_owner_for_employee(doc.employee)

    if role == "employee":
        if not employee_user:
            frappe.throw(_("No employee user is linked to this Employee."))
        if user != employee_user:
            frappe.throw(_("Only the employee can sign as employee."))
        target_field = "employee_signature"
    elif role == "process_owner":
        if not process_owner:
            frappe.throw(_("No process owner could be determined for this employee."))
        if user != process_owner:
            frappe.throw(_("Only the process owner may sign as process owner."))
        target_field = "process_owner_signature"
    else:
        frappe.throw(_("Invalid sign role."))

    signing_success = signing_sign(
        "Staff Profile",
        docname,
        user,
        password,
        target_field=target_field,
        submit=False,
    )
    if not signing_success:
        frappe.throw(_("Signing failed."))

    doc = frappe.get_doc("Staff Profile", docname)
    if role == "employee":
        doc.employee_user = user
        doc.employee_signed_on = nowdate()
    else:
        doc.process_owner = user
        doc.process_owner_signed_on = nowdate()

    if doc.employee_signed_on and doc.process_owner_signed_on:
        doc.status = "Valid"
        doc.valid_since = nowdate()
        archive_previous_valid_profiles(doc.employee, docname)

    doc.save(ignore_permissions=True)
    frappe.db.commit()
    return True


def archive_previous_valid_profiles(employee, current_name):
    if not employee:
        return

    valid_profiles = frappe.db.get_all(
        "Staff Profile",
        filters={
            "employee": employee,
            "status": "Valid",
            "docstatus": 1,
            "name": ["!=" , current_name],
        },
        fields=["name"],
    )
    for profile in valid_profiles:
        frappe.db.set_value("Staff Profile", profile.get("name"), "status", "Archived", update_modified=False)


def _get_invalid_competency_assignments(assignments):
    competency_names = []
    for row in assignments or []:
        competency_name = row.get("competency")
        if competency_name and competency_name not in competency_names:
            competency_names.append(competency_name)

    competencies_by_name = {}
    if competency_names:
        competency_docs = frappe.get_all(
            "Competency",
            filters={"name": ["in", competency_names]},
            fields=["name", "title", "status", "docstatus"],
        )
        competencies_by_name = {doc.get("name"): doc for doc in competency_docs}

    invalid_rows = []
    for row in assignments or []:
        competency_name = row.get("competency")
        competency_doc = competencies_by_name.get(competency_name)

        if not competency_name:
            invalid_rows.append({
                "row": row.idx,
                "competency": _("not set"),
                "reason": _("No Competency is selected in this row."),
            })
            continue

        if not competency_doc:
            invalid_rows.append({
                "row": row.idx,
                "competency": competency_name,
                "reason": _("The linked Competency does not exist or is no longer accessible."),
            })
            continue

        competency_status = competency_doc.get("status") or _("not set")
        competency_docstatus = cint(competency_doc.get("docstatus"))
        if competency_docstatus != 1 or competency_doc.get("status") != "Valid":
            reason_parts = []
            if competency_docstatus != 1:
                reason_parts.append(
                    _("document status is {0} instead of Submitted (1)").format(frappe.bold(str(competency_docstatus)))
                )
            if competency_doc.get("status") != "Valid":
                reason_parts.append(
                    _("status is {0} instead of Valid").format(frappe.bold(competency_status))
                )
            invalid_rows.append({
                "row": row.idx,
                "competency": competency_name,
                "reason": "; ".join(reason_parts),
            })
    return invalid_rows


def _throw_if_invalid_competency_versions(assignments):
    invalid_rows = _get_invalid_competency_assignments(assignments)
    if not invalid_rows:
        return

    details = "<br>".join(
        _("Row {0}: Competency {1} is invalid because {2}.").format(
            frappe.bold(row.get("row")),
            frappe.bold(row.get("competency")),
            row.get("reason"),
        )
        for row in invalid_rows
    )
    frappe.throw(
        _(
            "This Staff Profile contains at least one invalid Competency version and therefore cannot be saved or submitted.<br><br>{0}<br><br>"
            "Please replace every invalid Competency with a submitted Competency in status Valid before continuing."
        ).format(details),
        title=_("Invalid Competency Version"),
    )


def _update_achieved_competencies_for_staff_profile(staff_profile):
    if not getattr(staff_profile, "employee", None):
        return

    trainee = frappe.db.get_value("Employee", staff_profile.employee, "user_id")
    if not trainee:
        return

    update_competency_assignments_for_trainee(trainee)


def _copy_assignments_without_instruction_links(assignments):
    if not assignments:
        return assignments

    for assignment in assignments:
        if getattr(assignment, "competency_instruction", None):
            assignment.competency_instruction = ""
    return assignments


def _replace_invalid_competency_versions(staff_profile):
    trainee = None
    if staff_profile.employee:
        trainee = frappe.db.get_value("Employee", staff_profile.employee, "user_id")

    for assignment in staff_profile.competencies or []:
        if not assignment.competency:
            continue
        current_version = frappe.db.get_value(
            "Competency", assignment.competency, ["status", "docstatus"], as_dict=True
        )
        if current_version and current_version.get("status") == "Valid" and current_version.get("docstatus") == 1:
            continue
        _, _, versions = get_versioned_documents("Competency", assignment.competency)
        valid_versions = [version for version in versions if version[2] == "Valid" and version[3] == 1]
        if not valid_versions:
            continue

        replacement = max(valid_versions, key=lambda version: version[0])[1]
        assignment.competency = replacement
        assignment.competency_title = frappe.db.get_value("Competency", replacement, "title")
        assignment.status = "Planned"
        assignment.competency_achieved_on = None
        assignment.competency_instruction = ""
        requirements = get_competency_requirement_details(replacement, trainee, employee=staff_profile.employee)
        if not requirements["missing"]:
            assignment.status = "Achieved"
            assignment.competency_achieved_on = now_datetime()


def _clean_legacy_import_value(value):
    if value is None:
        return ""
    cleaned = str(value).replace("\x00", "").replace("\ufeff", "").replace("\r", "").replace("\n", " ")
    cleaned = cleaned.replace("\v", "").replace("\f", "")
    return cleaned.strip()


def build_legacy_competency_description(title, legacy_description):
    title = _clean_legacy_import_value(title)
    legacy_description = _clean_legacy_import_value(legacy_description)

    if len(title) <= 140:
        return legacy_description or title

    description = f"Aufgabe: {title}"
    if legacy_description:
        description = f"{description}\n\n{legacy_description}"
    return description


def merge_legacy_competency_descriptions(existing_description, new_description):
    existing_description = (existing_description or "").strip()
    new_description = (new_description or "").strip()

    if not existing_description:
        return new_description
    if not new_description:
        return existing_description
    if existing_description == new_description:
        return existing_description

    parts = []
    for description in (existing_description, new_description):
        if not description:
            continue
        if description not in parts:
            parts.append(description)
    return "\n\n".join(parts)


def aggregate_legacy_competency_rows(rows):
    aggregated = {}
    for row in rows or []:
        title = _clean_legacy_import_value(row.get("title"))
        if not title:
            continue

        existing = aggregated.setdefault(
            title,
            {
                "title": title,
                "description": "",
                "department_names": [],
                "scope_name": "",
                "entries": [],
            },
        )
        department_names = [department for department in (row.get("department_names") or []) if department]
        existing["department_names"] = [
            department
            for department in dict.fromkeys(existing["department_names"] + department_names)
            if department
        ]
        description = _clean_legacy_import_value(row.get("description"))
        existing["description"] = merge_legacy_competency_descriptions(existing["description"], description)

        if not existing["scope_name"] and row.get("scope_name"):
            existing["scope_name"] = _clean_legacy_import_value(row.get("scope_name"))

        existing["entries"].append(row)
    return aggregated


def normalize_legacy_visa(value):
    cleaned = _clean_legacy_import_value(value)
    if not cleaned:
        return ""
    if len(cleaned) == 3:
        return cleaned[:2].upper() + cleaned[2:]
    return cleaned


def normalize_legacy_date(value):
    cleaned = _clean_legacy_import_value(value)
    if not cleaned:
        return None
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def split_competency_departments(value):
    cleaned = _clean_legacy_import_value(value)
    if not cleaned:
        return []
    return [part.strip() for part in cleaned.split("\\") if part and part.strip()]


def _make_qms_doc(doctype, name=None, values=None):
    if values is None and isinstance(name, dict):
        values = name
        name = None
    values = values or {}

    if doctype == "Competency":
        from microsynth.qms.doctype.competency.competency import Competency as Controller
        if name:
            return Controller(doctype, {"name": name})
        return Controller({"doctype": doctype, **values})
    if doctype == "Staff Profile":
        from microsynth.qms.doctype.staff_profile.staff_profile import StaffProfile as Controller
        if name:
            return Controller(doctype, {"name": name})
        return Controller({"doctype": doctype, **values})
    if doctype == "Competency Instruction":
        from microsynth.qms.doctype.competency_instruction.competency_instruction import CompetencyInstruction as Controller
        if name:
            return Controller(doctype, {"name": name})
        return Controller({"doctype": doctype, **values})
    if name:
        return frappe.get_doc(doctype, name)
    return frappe.get_doc({"doctype": doctype, **values})


@frappe.whitelist()
def import_staff_profiles_from_legacy_competency_export(file_path, expected_line_length=10, dry_run=True, verbose=True):
    """
    Import a legacy FileMaker competency export into draft Staff Profiles and submitted Competency Instructions.

    The source file uses semicolon-separated columns in fixed positions, not names. The last data columns are:
    0: Prozess (ignored)
    1: Department ERP
    2: NameVorname (ignored)
    3: Kürzel - Visa
    4: Bereich - Scope
    5: Aufgabe - Title
    6: Anmerkungen - Description
    7: Kompetenz Datum
    8: Kompetenz Visum
    9: Competence - Role

    bench execute microsynth.qms.doctype.staff_profile.staff_profile.import_staff_profiles_from_legacy_competency_export --kwargs "{'file_path': '/mnt/erp_share/Migration/Kompetenzen_Schulungen/Mitarbeiter_für ERP_bearbeitet_CSc16.10.26.csv', 'dry_run': True, 'verbose': True}"
    """
    if not file_path:
        frappe.throw(_("Missing CSV/TSV file path."))

    imported_profiles = []
    imported_instructions = []
    imported_competencies = []

    def warn(message, row=None, row_number=None):
        details = []
        if row_number is not None:
            details.append(f"row_number={row_number}")
        if row is not None:
            details.append(f"row={row}")
        suffix = f" | {' | '.join(details)}" if details else ""
        print(f"WARNING: {message}{suffix}")

    def ensure_competency(title, description, department_names, scope_name=None):
        title = _clean_legacy_import_value(title)
        title_for_storage = title
        if len(title_for_storage) > 140:
            title_for_storage = f"{title_for_storage[:137]}..."
        legacy_description = _clean_legacy_import_value(description)
        if not title:
            return None
        description_text = build_legacy_competency_description(title, legacy_description)
        department_names = [department for department in (department_names or []) if department]

        existing_name = frappe.db.exists("Competency", {"title": title_for_storage})
        if existing_name:
            competency = _make_qms_doc("Competency", existing_name)
            linked_departments = {row.department for row in (competency.departments or []) if row.department}
            changed = False
            for department in department_names:
                if department not in linked_departments:
                    competency.append("departments", {"department": department})
                    linked_departments.add(department)
                    changed = True

            merged_description = merge_legacy_competency_descriptions(
                competency.description,
                description_text,
            )
            if merged_description != _clean_legacy_import_value(competency.description):
                competency.description = merged_description
                changed = True

            if not any(row.competency_prerequisite == "On-the-Job Instruction" for row in (competency.prerequisite_types or [])):
                competency.append("prerequisite_types", {"competency_prerequisite": "On-the-Job Instruction"})
                changed = True
            if changed and competency.docstatus == 0:
                competency.save(ignore_permissions=True)
                competency.submit()
            elif changed and competency.docstatus == 1:
                competency.save(ignore_permissions=True)
            return competency.name

        scope_value = None
        if scope_name:
            scope_name = _clean_legacy_import_value(scope_name)
            if scope_name:
                if not frappe.db.exists("Competency Scope", scope_name):
                    scope_doc = frappe.get_doc({"doctype": "Competency Scope", "scope": scope_name})
                    scope_doc.insert(ignore_permissions=True)
                scope_value = scope_name

        competency = _make_qms_doc("Competency", {
            "title": title_for_storage,
            "description": description_text,
            "scope": scope_value,
            "prerequisite_types": [{"competency_prerequisite": "On-the-Job Instruction"}],
        })
        for department in department_names:
            competency.append("departments", {"department": department})
        competency.insert(ignore_permissions=True)
        competency.submit()
        return competency.name

    def ensure_profile_draft(employee_name):
        existing_name = frappe.db.get_value(
            "Staff Profile",
            {
                "employee": employee_name,
                "docstatus": 0,
            },
            "name",
        )
        if existing_name:
            return _make_qms_doc("Staff Profile", existing_name)

        profile = _make_qms_doc("Staff Profile", {
            "employee": employee_name,
            "status": "Draft",
        })
        profile.insert(ignore_permissions=True)
        return profile

    parsed_rows = []
    with open(file_path, newline="") as source_file:
        csv_reader = csv.reader((line.replace("\0", "") for line in source_file), delimiter=";")
        first_row = True
        for row_number, row in enumerate(csv_reader, start=1):
            if not row:
                continue
            if first_row:
                first_row = False
                if any(_clean_legacy_import_value(value).lower().startswith("prozess") or _clean_legacy_import_value(value).lower().startswith("department") for value in row[:3]):
                    continue

            try:
                if len(row) < expected_line_length:
                    warn(f"Skipping row because it has {len(row)} cells and expected {expected_line_length}.", row=row, row_number=row_number)
                    continue

                department_text = row[1]
                visa_value = normalize_legacy_visa(row[3])
                scope_name = _clean_legacy_import_value(row[4])
                title = _clean_legacy_import_value(row[5])
                description = _clean_legacy_import_value(row[6])
                competency_date = normalize_legacy_date(row[7])
                instruction_visa = _clean_legacy_import_value(row[8])
                role_value = _clean_legacy_import_value(row[9]).title()
                department_names = split_competency_departments(department_text)

                if not department_names:
                    warn("Skipping row due to missing Department ERP value.", row=row, row_number=row_number)
                    continue
                if not visa_value:
                    warn("Skipping row due to missing employee visa.", row=row, row_number=row_number)
                    continue
                if not title:
                    warn("Skipping row due to missing competency title.", row=row, row_number=row_number)
                    continue
                if role_value not in ("Main", "Substitute"):
                    warn(f"Skipping row due to invalid Competence - Role '{role_value}'.", row=row, row_number=row_number)
                    continue

                if not competency_date or not instruction_visa:
                    warn(
                        "Row imported without creating a Competency Instruction because the competency date or visa is missing.",
                        row=row,
                        row_number=row_number,
                    )

                missing_departments = [department for department in department_names if not frappe.db.exists("Department", department)]
                if missing_departments:
                    warn(f"Skipping row because the Department(s) do not exist: {', '.join(missing_departments)}.", row=row, row_number=row_number)
                    continue

                employee_name = frappe.db.get_value("Employee", {"visa": visa_value})
                if not employee_name:
                    employee_matches = frappe.get_all("Employee", filters={"visa": ["like", f"%{visa_value}%"]}, fields=["name", "visa"])
                    if len(employee_matches) != 1:
                        warn(f"Skipping row because no unique Employee matches the visa '{visa_value}'.", row=row, row_number=row_number)
                        continue
                    employee_name = employee_matches[0].get("name")

                parsed_rows.append({
                    "title": title,
                    "description": description,
                    "department_names": department_names,
                    "scope_name": scope_name,
                    "employee_name": employee_name,
                    "role_value": role_value,
                    "competency_date": competency_date,
                    "instruction_visa": instruction_visa,
                    "row_number": row_number,
                    "row": row,
                })
            except Exception as exc:
                warn(f"Error importing row: {exc}", row=row, row_number=row_number)
                continue

    aggregated_rows = aggregate_legacy_competency_rows(parsed_rows)
    for title, aggregated in aggregated_rows.items():
        competency_name = ensure_competency(
            aggregated["title"],
            aggregated["description"],
            aggregated["department_names"],
            aggregated["scope_name"],
        )
        if not competency_name:
            warn("Skipping competency because it could not be created.", row=aggregated["entries"][0].get("row"), row_number=aggregated["entries"][0].get("row_number"))
            continue

        for entry in aggregated["entries"]:
            employee_name = entry["employee_name"]
            role_value = entry["role_value"]
            competency_date = entry["competency_date"]
            instruction_visa = entry["instruction_visa"]

            profile = ensure_profile_draft(employee_name)
            assignment_exists = False
            assignment_name = None
            for assignment in profile.competencies or []:
                if assignment.competency == competency_name and assignment.responsibility_role == role_value:
                    assignment_exists = True
                    assignment_name = assignment.name
                    break

            if not assignment_exists:
                profile.append("competencies", {
                    "competency": competency_name,
                    "responsibility_role": role_value,
                    "status": "Planned",
                })
                profile.save(ignore_permissions=True)
                assignment_name = profile.competencies[-1].name

            if not assignment_name:
                warn("Skipping row because the Staff Profile assignment could not be created.", row=entry["row"], row_number=entry["row_number"])
                continue

            if competency_date and instruction_visa:
                instruction_doc = _make_qms_doc("Competency Instruction", {
                    "instructor": frappe.session.user or "Administrator",
                    "date": competency_date,
                    "trainee": employee_name,
                    "competency_assignment": assignment_name,
                    "remarks": instruction_visa,
                })
                instruction_doc.flags.ignore_instructor_authorization = True
                instruction_doc.insert(ignore_permissions=True)
                instruction_doc.submit()
                imported_instructions.append(instruction_doc.name)

            imported_profiles.append(profile.name)
            imported_competencies.append(competency_name)
            if verbose:
                print(f"INFO: imported row {entry['row_number']}: {entry['row']}")

    if verbose:
        print(f"INFO: imported {len(imported_profiles)} Staff Profiles, {len(imported_instructions)} Competency Instructions and {len(imported_competencies)} Competencies.")

    return {
        "profiles": imported_profiles,
        "instructions": imported_instructions,
        "competencies": imported_competencies,
    }
