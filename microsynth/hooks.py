# -*- coding: utf-8 -*-
from __future__ import unicode_literals
from . import __version__ as app_version

app_name = "microsynth"
app_title = "Microsynth"
app_publisher = "Microsynth, libracore and contributors"
app_description = "Microsynth ERP Applications"
app_icon = "octicon octicon-file-directory"
app_color = "grey"
app_email = "info@microsynth.ch"
app_license = "AGPL"

welcome_email_subject = "Activate your new Micosynth ERP account"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = "/assets/microsynth/css/microsynth_common.css"
app_include_js = [
    "microsynth.bundle.js",
    "assets/microsynth/js/microsynth_common.js"
]

# include js, css files in header of web template
# web_include_css = "/assets/microsynth/css/microsynth.css"
# web_include_js = "/assets/microsynth/js/microsynth.js"

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
    "Address" :           "public/js/address.js",
    "AT VAT Declaration": "public/js/at_vat_declaration.js",
    "Contact" :           "public/js/contact.js",
    "Customer" :          "public/js/customer.js",
    "Delivery Note":      "public/js/delivery_note.js",
    "Employee":           "public/js/employee.js",
    "File":               "public/js/file.js",
    "Item Group":         "public/js/item_group.js",
    "Item Price":         "public/js/item_price.js",
    "Item":               "public/js/item.js",
    "Job Applicant":      "public/js/job_applicant.js",
    "Job Offer":          "public/js/job_offer.js",
    "Journal Entry":      "public/js/journal_entry.js",
    "Material Request":   "public/js/material_request.js",
    "Payment Entry":      "public/js/payment_entry.js",
    "Payment Proposal":   "public/js/payment_proposal.js",
    "Payment Reminder":   "public/js/payment_reminder.js",
    "Price List" :        "public/js/price_list.js",
    "Purchase Invoice":   "public/js/purchase_invoice.js",
    "Purchase Order":     "public/js/purchase_order.js",
    "Purchase Receipt":   "public/js/purchase_receipt.js",
    "Quotation":          "public/js/quotation.js",
    "Sales Invoice":      "public/js/sales_invoice.js",
    "Sales Order":        "public/js/sales_order.js",
    "Standing Quotation": "public/js/standing_quotation.js",
    "Supplier":           "public/js/supplier.js",
    "User":               "public/js/user.js",
    "Supplier Quotation": "public/js/supplier_quotation.js"
}
# include js in doctype lists
doctype_list_js = {
    "Contact" : "public/js/contact_list.js",
    "Customer" : "public/js/customer_list.js",
    "Quotation" : "public/js/quotation_list.js",
    "Delivery Note" : "public/js/delivery_note_list.js",
    "Purchase Invoice": "public/js/purchase_invoice_list.js",
    "Sales Invoice" : "public/js/sales_invoice_list.js",
    "Sales Order" : "public/js/sales_order_list.js",
    "Supplier": "public/js/supplier_list.js",
    "Material Request": "public/js/material_request_list.js",
    "File" : "public/js/file_list.js",
}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# extend Jinja environment
jinja = {
    "methods": [
        "microsynth.microsynth.jinja.get_price_list_rate",
        "microsynth.microsynth.jinja.get_destination_classification",
        "microsynth.microsynth.portfolio.get_yearly_order_sum",
        "microsynth.microsynth.portfolio.get_sales_volume",
        "microsynth.microsynth.portfolio.get_sales_qty",
        "microsynth.microsynth.portfolio.get_product_type",
        "microsynth.qms.doctype.qm_training_record.qm_training_record.get_training_records",
        "microsynth.qms.doctype.qm_review.qm_review.get_qm_reviews",
        "microsynth.qms.doctype.qm_document.qm_document.get_valid_appendices",
        "microsynth.qms.doctype.qm_nonconformity.qm_nonconformity.get_corrections",
        "microsynth.qms.doctype.qm_nonconformity.qm_nonconformity.get_corrective_actions",
        "microsynth.qms.doctype.qm_nonconformity.qm_nonconformity.get_effectiveness_checks",
        "microsynth.qms.doctype.qm_nonconformity.qm_nonconformity.get_qm_changes",
        "microsynth.qms.doctype.qm_nonconformity.qm_nonconformity.get_nc_attachments",
        "microsynth.qms.doctype.qm_change.qm_change.get_cc_impact_assessments",
        "microsynth.qms.doctype.qm_change.qm_change.get_cc_actions",
        "microsynth.qms.doctype.qm_change.qm_change.get_cc_effectiveness_checks",
        "microsynth.qms.doctype.qm_change.qm_change.get_qm_decisions",
        "microsynth.qms.doctype.qm_change.qm_change.get_cc_attachments",
        "microsynth.microsynth.utils.get_yearly_order_volume",
        "microsynth.microsynth.payment_reminder.get_html_message",
        "microsynth.microsynth.utils.fetch_quotation",
        "microsynth.microsynth.jinja.xml_normalize",
        "microsynth.microsynth.purchasing.get_customer_id_from_supplier",
        "microsynth.microsynth.payment_reminder.get_all_outstanding_invoices",
        "microsynth.microsynth.utils.get_webshop_services",
        "microsynth.microsynth.webshop.get_transactions",
        "microsynth.microsynth.utils.fetch_intercompany_dns_for_sos"
    ]
}

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
#	"Role": "home_page"
# }

# Website user home page (by function)
# get_website_user_home_page = "microsynth.utils.get_home_page"

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Installation
# ------------

# before_install = "microsynth.install.before_install"
# after_install = "microsynth.install.after_install"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "microsynth.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
#	}
# }
doc_events = {
    "Customer": {
        "validate": "microsynth.microsynth.shipping.validate_customer_shipping_items"
    },
    "Contact": {
        "after_insert": "microsynth.microsynth.marketing.lock_contact"
    },
    "Payment Reminder": {
        "after_insert": "microsynth.microsynth.payment_reminder.extend_values",
        "on_submit": "microsynth.microsynth.payment_reminder.transmit_payment_reminder"
    },
    "Standing Quotation": {
        "validate": "microsynth.microsynth.shipping.validate_standing_qtn_shipping_currencies"
    },
    "Quotation": {
        "before_save": "microsynth.microsynth.taxes.quotation_before_save",
        "validate": "microsynth.microsynth.quotation.validate_quotation",
        "on_submit": "microsynth.microsynth.quotation.quotation_on_submit"
    },
    "Sales Order": {
        "before_save": "microsynth.microsynth.taxes.sales_order_before_save",
        "validate": "microsynth.microsynth.utils.validate_sales_order",
        "on_submit": "microsynth.microsynth.utils.sales_order_on_submit",
        "before_cancel": "microsynth.microsynth.utils.sales_order_before_cancel"
    },
    "Delivery Note": {
        "before_save": "microsynth.microsynth.taxes.set_alternative_tax_template",
        "on_submit": "microsynth.microsynth.credits.delivery_note_on_submit",
    },
    "Purchase Order": {
        "validate": "microsynth.microsynth.purchasing.validate_purchase_order",
        "before_save": "microsynth.microsynth.purchasing.purchase_order_before_save"
    },
    "Material Request": {
        "validate": "microsynth.microsynth.purchasing.validate_material_request"
    },
    "Sales Invoice": {
        "before_save": "microsynth.microsynth.taxes.set_alternative_tax_template",
        "on_submit": "microsynth.microsynth.credits.sales_invoice_on_submit",
        "on_cancel": "microsynth.microsynth.credits.cancel_credit_journal_entry"
    },
    "Communication": {
        "after_insert": "microsynth.microsynth.email_handler.communication_on_insert"
    },
    "Supplier": {
        "before_save": "microsynth.microsynth.purchasing.set_default_payable_accounts"
    },
    "Purchase Invoice": {
        "before_save": "microsynth.microsynth.purchasing.set_purchase_invoice_title",
        "validate": "microsynth.microsynth.purchasing.validate_purchase_invoice"
        #"on_submit": "microsynth.microsynth.purchasing.reset_in_approval"
    },
    "Payment Proposal":{
        "after_insert": "microsynth.microsynth.purchasing.payment_proposal_after_insert"
    },
    "Item": {
        "before_save": "microsynth.microsynth.utils.item_before_save",
    },
    "Purchase Receipt": {
        "on_submit": "microsynth.microsynth.purchasing.purchase_receipt_before_submit"
    },
    "Job Opening": {
        "autoname": "microsynth.microsynth.hr.hr_autoname"
    },
    "Job Applicant": {
        "autoname": "microsynth.microsynth.hr.hr_autoname"
    },
    "Employee": {
        "before_save": "microsynth.microsynth.hr.employee_before_save"
    }
    #"Abacus Export File": {
    #    "on_submit": "microsynth.microsynth.doctype.abacus_export_file_addition.abacus_export_file_addition.save_abacus_export_file"
    #}
}


# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"microsynth.tasks.all"
# 	],
# 	"daily": [
# 		"microsynth.tasks.daily"
# 	],
# 	"hourly": [
# 		"microsynth.tasks.hourly"
# 	],
# 	"weekly": [
# 		"microsynth.tasks.weekly"
# 	]
# 	"monthly": [
# 		"microsynth.tasks.monthly"
# 	]
# }
scheduler_events = {
    "hourly": [
        # Do NOT use the scheduler events. Use a cronjob instead to keep all tasks at the same place.

        # "microsynth.microsynth.slims.sync",
        # "microsynth.microsynth.batch_invoice_processing.process_files"
        # "microsynth.microsynth.seqblatt.check_sales_order_completion"
    ],
    "daily": [
        # "microsynth.qms.doctype.qm_document.qm_document.check_update_validity"
    ]
}

# Testing
# -------

# before_tests = "microsynth.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "microsynth.event.get_events"
# }
override_whitelisted_methods = {
    "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice": "microsynth.microsynth.delivery_note.make_sales_invoice",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
    "Contact": "microsynth.microsynth.dashboard.contact_dashboard.get_data",
    "Customer": "microsynth.microsynth.dashboard.customer_dashboard.get_data",
	"Quotation": "microsynth.microsynth.dashboard.quotation_dashboard.get_data",
	"Sales Order": "microsynth.microsynth.dashboard.sales_order_dashboard.get_data",
    "Delivery Note": "microsynth.microsynth.dashboard.delivery_note_dashboard.get_data",
    "Sales Invoice": "microsynth.microsynth.dashboard.sales_invoice_dashboard.get_data",
    "Material Request": "microsynth.microsynth.dashboard.material_request_dashboard.get_data",
    "Supplier Quotation": "microsynth.microsynth.dashboard.supplier_quotation_dashboard.get_data",
    "Purchase Order": "microsynth.microsynth.dashboard.purchase_order_dashboard.get_data",
    "Purchase Receipt": "microsynth.microsynth.dashboard.purchase_receipt_dashboard.get_data",
    "Purchase Invoice": "microsynth.microsynth.dashboard.purchase_invoice_dashboard.get_data",
    "Item": "microsynth.microsynth.dashboard.item_dashboard.get_data"
}

# hook for migrate cleanup tasks
after_migrate = [
    'microsynth.microsynth.updater.cleanup_languages',
    'microsynth.microsynth.updater.disable_hot_config_in_dev'
]
