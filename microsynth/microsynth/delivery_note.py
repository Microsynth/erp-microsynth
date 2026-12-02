import frappe
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice as map_sales_invoice

from microsynth.microsynth.naming_series import get_naming_series


@frappe.whitelist()
def make_sales_invoice(source_name, target_doc=None, args=None):
    invoice = map_sales_invoice(source_name, target_doc, args)
    doctype = "Credit Note" if invoice.is_return else "Sales Invoice"
    invoice.naming_series = get_naming_series(doctype, invoice.company)
    return invoice