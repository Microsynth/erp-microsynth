# -*- coding: utf-8 -*-
# Copyright (c) 2023, libracore (https://www.libracore.com) and contributors
# For license information, please see license.txt

from datetime import datetime
import frappe
from frappe.model.mapper import get_mapped_doc
from erpnextswiss.erpnextswiss.finance import get_exchange_rate
from microsynth.microsynth.utils import validate_contact_customer_consistency


@frappe.whitelist()
def make_quotation(contact_name):
    """
    bench execute microsynth.microsynth.quotation.make_quotation --kwargs "{'contact_name': '1234'}"
    """
    doc = get_mapped_doc(
        "Contact",
        contact_name,
        {"Contact": { "doctype": "Quotation"}})

    contact = frappe.get_doc('Contact', contact_name)
    if len(contact.links) != 1:
        msg = f"WARNING: Contact.links has length {len(contact.links)} for Contact {contact_name} "\
            f"and Quotation {doc.name}. Took contact.links[0].link_name for Quotation.party_name "\
            f"but might be wrong. Please check Contact {contact_name} and Quotation {doc.name}."
        frappe.log_error(message=msg, title='microsynth.quotation.make_quotation')

    doc.contact_person = contact_name
    doc.contact_display = contact.full_name
    doc.contact_email = contact.email_id
    doc.contact_mobile = ""

    customer = frappe.get_doc("Customer", contact.links[0].link_name)
    doc.party_name = customer.name

    doc.company = customer.default_company
    doc.territory = customer.territory
    doc.currency = customer.default_currency
    doc.selling_price_list = customer.default_price_list
    doc.conversion_rate = get_exchange_rate(from_currency=doc.currency,
                                            company=doc.company,
                                            date=datetime.today().date())
    doc.sales_manager = customer.account_manager
    invoice_to = customer.invoice_to
    doc.customer_address = frappe.get_value('Contact', invoice_to, 'address')
    # Use preferred shipping address from Webshop Address if available
    shipping_contact = None
    if frappe.db.exists('Webshop Address', contact_name):
        webshop_address = frappe.get_doc("Webshop Address", contact_name)
        if webshop_address and webshop_address.addresses:
            for addr in webshop_address.addresses:
                if addr.is_default_shipping:
                    shipping_contact = addr.contact
                    break
    doc.shipping_address_name = frappe.get_value('Contact', shipping_contact or doc.contact_person, 'address')
    # Prevent inserting Contact.source or Address.source to the Quotation.source field
    doc.source = None
    doc.quotation_type = None
    return doc


@frappe.whitelist()
def link_quotation_to_order(sales_order, quotation):
    """
    Check if the given Sales Order and Quotation matches.
    If the given Sales Order is submitted, cancel & amend it.
    Link the Quotation to the Sales Order Items.
    Return the name of the (new) Sales Order.
    If the Sales Manager of the Quotation belongs to Contract Research,
    set Sales Order.sales_channel to "Contract Research" else set it to "Sales".

    bench execute microsynth.microsynth.quotation.link_quotation_to_order --kwargs "{'sales_order': 'SO-WIE-24001533-3', 'quotation': 'QTN-2402702'}"
    """
    qtn = frappe.get_doc("Quotation", quotation)
    sales_order_doc = frappe.get_doc("Sales Order", sales_order)
    # check that the Quotation is submitted
    if qtn.docstatus == 0:
        frappe.throw(f"Unable to link Quotation {quotation} in Draft status. Please check to submit it first.")
    if qtn.docstatus > 1:
        frappe.throw(f"Unable to link cancelled Quotation {quotation}.")
    # check that the Quotation belongs to the same Customer than the Sales Order
    if qtn.party_name != sales_order_doc.customer:
        frappe.throw(f"Quotation {quotation} belongs to Customer {qtn.party_name} but Sales Order {sales_order} belongs to Customer {sales_order_doc.customer}. Unable to link.")
    # check that the Quotation belongs to the same Contact than the Sales Order
    if not qtn.customer_web_access and qtn.contact_person != sales_order_doc.contact_person:
        frappe.throw(f"Quotation {quotation} belongs to Contact {qtn.contact_person} but Sales Order {sales_order} belongs to Contact {sales_order_doc.contact_person}. Unable to link.")
    # check that all Sales Order Items are on the Quotation
    for so_itm in sales_order_doc.items:
        found = False
        for qtn_itm in qtn.items:
            if so_itm.item_code == qtn_itm.item_code and so_itm.qty >= qtn_itm.qty:
                found = True
                break
        if not found:
            frappe.throw(f"Item {so_itm.item_code} is not on Quotation {quotation} or the Quantity on the Quotation is higher. Unable to link.")
    created_new_order = False
    if sales_order_doc.docstatus > 1:
        frappe.throw(f"Sales Order {sales_order} is cancelled. Unable to link.")
        return None  # to satisfy linter
    if sales_order_doc.docstatus == 1:
        sales_order_doc.cancel()
        sales_order_doc_dict = sales_order_doc.as_dict()
        del sales_order_doc_dict["name"]
        del sales_order_doc_dict["creation"]
        del sales_order_doc_dict["modified"]
        del sales_order_doc_dict["modified_by"]
        del sales_order_doc_dict["owner"]
        new_so = frappe.get_doc(sales_order_doc_dict)
        new_so.docstatus = 0
        new_so.amended_from = sales_order_doc.name
        so_doc = new_so
        created_new_order = True
    else:  # Draft
        so_doc = sales_order_doc
    if created_new_order:
        so_doc.insert()
        try:
            # Add a comment about cancel reason
            new_comment = frappe.get_doc({
                'doctype': 'Comment',
                'comment_type': "Comment",
                'subject': sales_order_doc.name,
                'content': f"Cancelled to link Quotation {quotation}, see the new Sales Order {so_doc.name}",
                'reference_doctype': "Sales Order",
                'status': "Linked",
                'reference_name': sales_order_doc.name
            })
            new_comment.insert(ignore_permissions=True)
        except Exception as err:
            frappe.log_error(message=err, title="quotation.link_quotation_to_order")

    sales_channel = "Contract Research" if _sales_manager_is_contract_research(qtn.sales_manager) else "Sales"
    so_doc.sales_channel = sales_channel

    # write the Quotation ID into the field Sales Order Item.prevdoc_docname
    for item in so_doc.items:
        item.prevdoc_docname = quotation
        item.quotation_item = find_quotation_item(qtn, item)
        # Rates are taken from the Quotation
        for qtn_itm in qtn.items:
            if item.item_code == qtn_itm.item_code and item.qty >= qtn_itm.qty:
                item.rate = qtn_itm.rate
                item.parent = so_doc.name
                break
        item.save()

    # Preserve the overall discount configuration from the Quotation.
    so_doc.additional_discount_percentage = qtn.additional_discount_percentage or 0
    so_doc.discount_amount = qtn.discount_amount or 0
    so_doc.base_discount_amount = qtn.base_discount_amount or 0

    so_doc.save()  # necessary to update item amount, order total etc.
    return so_doc.name


def validate_item_sales_status(doc, event=None):
    """
    Validate that no Items in the Quotation are In Preparation or Discontinued.
    This function checks each item in the Quotation and raises an error if any item is found with
    a sales status of "In Preparation" or "Discontinued". The error message lists all such items.
    """
    invalid_items = []

    for item in doc.items:
        sales_status = frappe.get_value("Item", item.item_code, "sales_status")
        if sales_status in ["In Preparation", "Discontinued"]:
            invalid_items.append((item.item_code, item.item_name, sales_status))

    if invalid_items:
        # Build HTML table
        html = """
        <p>The following Items cannot be added to this Quotation:</p>
        <table class="table table-bordered">
            <thead>
                <tr>
                    <th>Item</th>
                    <th>Sales Status</th>
                </tr>
            </thead>
            <tbody>
        """
        for item_code, item_name, status in invalid_items:
            html += f"<tr><td>{item_code}: {item_name}</td><td>{status}</td></tr>"

        html += """
            </tbody>
        </table>
        <p><b>Please remove or replace these items.</b></p>
        """
        frappe.throw(html, title="Invalid Items")


def validate_default_company(doc, event=None):
    if getattr(doc, "amended_from", None):
        predecessor_company = frappe.db.get_value("Quotation", doc.amended_from, "company")
        if predecessor_company:
            doc.company = predecessor_company
            return

    if not doc.customer or not doc.company:
        frappe.throw("Customer and Company must be set.")

    if doc.shipping_address_name:
        shipping_country = frappe.get_value("Address", doc.shipping_address_name, "country")
        if shipping_country and shipping_country not in {"Switzerland", "Germany", "Austria", "France", "Liechtenstein"}:
            product_type = doc.get("product_type") or getattr(doc, "product_type", None)

            if product_type == "Oligos" and doc.company != "Microsynth AG":
                frappe.throw(
                    f"<b>Oligo</b> Quotations for shipping country <b>{shipping_country}</b> must be issued by <b>Microsynth AG</b>."
                )

    customer = frappe.get_doc("Customer", doc.customer)

    if not customer.default_company:
        frappe.throw(f"Customer {doc.customer} has no Default Company set.")

    has_invoice_by_default_company = any(
        row.webshop_service == "InvoiceByDefaultCompany"
        for row in customer.webshop_service or []
    )
    if has_invoice_by_default_company:
        if doc.company != customer.default_company:
            frappe.throw(f"Customer {doc.customer} requires Quotations to be issued by its Default Company {customer.default_company}.")


def validate_special_production(doc):
    production_notes = (doc.production_notes or "").strip()

    if doc.special_production and not production_notes:
        frappe.throw("<b>Production Notes</b> must be provided when <b>Special Production</b> is enabled.")

    if production_notes and not doc.special_production:
        frappe.throw("Please enable <b>Special Production</b> when <b>Production Notes</b> are provided.")


def validate_quotation(doc, event=None):
    """
    Validate Quotation before saving.
    """
    validate_item_sales_status(doc, event)
    validate_default_company(doc, event)
    validate_special_production(doc)
    validate_contact_customer_consistency(doc, event)


def get_contract_research_sales_managers():
    """Return the set of Sales Managers assigned to QM process 1.4 Contract Research."""
    contract_research_user_settings = frappe.db.get_all(
        "QM User Process Assignment",
        filters={"qm_process": "1.4 Contract Research"},
        fields=["parent"],
    )
    parent_ids = {
        row.get("parent")
        for row in (contract_research_user_settings or [])
        if row.get("parent")
    }
    if not parent_ids:
        return set()

    user_settings = frappe.db.get_all(
        "User Settings",
        filters=[["name", "in", list(parent_ids)]],
        fields=["user"],
    )
    return {row.get("user") for row in user_settings if row.get("user")}


def resolve_sales_channel_from_sales_manager(sales_manager, contract_research_sales_managers=None):
    """Return the proper sales channel for a sales manager, defaulting to Sales."""
    if not sales_manager:
        return "Sales"

    if contract_research_sales_managers is None:
        contract_research_sales_managers = get_contract_research_sales_managers()

    return "Contract Research" if sales_manager in contract_research_sales_managers else "Sales"


def _sales_manager_is_contract_research(sales_manager, contract_research_sales_managers=None):
    """Return True if the sales manager is assigned to QM process 1.4 Contract Research."""
    return resolve_sales_channel_from_sales_manager(sales_manager, contract_research_sales_managers) == "Contract Research"


def set_sales_order_sales_channel(sales_order_doc):
    """Ensure linked CR quotations classify the order regardless of their stored channel."""
    quotation_names = sorted({
        item.prevdoc_docname for item in sales_order_doc.items if item.prevdoc_docname
    })
    if not quotation_names:
        return

    quotations = frappe.db.get_all(
        "Quotation",
        filters={"name": ["in", quotation_names]},
        fields=["sales_manager"],
    )
    contract_research_sales_managers = get_contract_research_sales_managers()
    if any(
        resolve_sales_channel_from_sales_manager(
            quotation.get("sales_manager"), contract_research_sales_managers
        ) == "Contract Research"
        for quotation in quotations
    ):
        sales_order_doc.sales_channel = "Contract Research"


def quotation_on_submit(doc, event=None):
    """
    Check if the Sales Manager is part of QM Process "1.4 Contract Research" according to "QM User Process Assignment".
    If yes, set the field sales_channel to "Contract Research", else to "Sales".
    """
    sales_channel = "Contract Research" if _sales_manager_is_contract_research(doc.sales_manager) else "Sales"
    if doc.sales_channel != sales_channel:
        doc.sales_channel = sales_channel
        doc.db_set("sales_channel", sales_channel)


@frappe.whitelist()
def make_sales_order(source_name, target_doc=None):
    """
    Wrapper for erpnext.selling.doctype.quotation.quotation.make_sales_order.
    Quotations may be ordered multiple times, so already ordered items are kept with their full quantity.
    """
    from unittest.mock import patch
    from erpnext.selling.doctype.quotation.quotation import make_sales_order as core_make_sales_order

    # core subtracts already ordered quantities and drops fully ordered rows
    with patch("erpnext.selling.doctype.quotation.quotation.get_ordered_items", return_value={}):
        return core_make_sales_order(source_name, target_doc)


@frappe.whitelist()
def get_sales_orders_linked_to_quotation(quotation_name):
    return frappe.db.sql("""
        SELECT `tabSales Order`.`name`,
            `tabSales Order`.`web_order_id`,
            `tabSales Order`.`po_no`,
            `tabSales Order`.`status`
        FROM `tabSales Order`
        JOIN `tabSales Order Item` ON `tabSales Order Item`.`parent` = `tabSales Order`.`name`
        WHERE `tabSales Order Item`.`prevdoc_docname` = %s
        GROUP BY `tabSales Order`.`name`
        ORDER BY `tabSales Order`.`transaction_date` DESC
    """, quotation_name, as_dict=True)


def find_quotation_item(quotation, item):
    candidates = [
        row for row in quotation.items
        if row.item_code == item.item_code and (not row.uom or not item.uom or row.uom == item.uom)
    ]
    for row in candidates:
        if row.name == item.quotation_item:
            return row.name
    return candidates[0].name if len(candidates) == 1 else None


def link_sales_order_items_to_quotation(quotation, items):
    for item in items:
        if item.prevdoc_docname == quotation.name:
            item.quotation_item = find_quotation_item(quotation, item)