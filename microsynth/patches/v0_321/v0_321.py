import frappe


def execute():
    prerequisite_types = (
        "On-the-Job Instruction",
        "QM Document",
        "Training",
    )

    if not frappe.db.exists("DocType", "Competency Prerequisite Type"):
        print("Competency Prerequisite Type DocType does not exist! Cannot create prerequisite types.")
        return

    for prerequisite_type in prerequisite_types:
        if not frappe.db.exists("Competency Prerequisite Type", prerequisite_type):
            frappe.get_doc({
                "doctype": "Competency Prerequisite Type",
                "prerequisite_type": prerequisite_type,
            }).insert(ignore_permissions=True)
