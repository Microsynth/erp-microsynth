import frappe


def execute():
    prerequisite_types = (
        "On-the-Job Instruction",
        "QM Document",
        "Training",
    )

    for prerequisite_type in prerequisite_types:
        if not frappe.db.exists("Competency Prerequisite Type", prerequisite_type):
            frappe.get_doc({
                "doctype": "Competency Prerequisite Type",
                "prerequisite_type": prerequisite_type,
            }).insert(ignore_permissions=True)