# -*- coding: utf-8 -*-
# Copyright (c) 2024-2026, Microsynth
# For license information, please see license.txt
# For more details, refer to https://github.com/Microsynth/erp-microsynth/

import json
import csv
import math
import re
import traceback
from datetime import datetime

import frappe
from frappe import _
from frappe.desk.form.assign_to import add, clear
from frappe.core.doctype.communication.email import make
from frappe.utils import add_days, get_url_to_form, flt, getdate, now_datetime
from frappe.utils.data import today
from frappe.utils.password import get_decrypted_password
from frappe.core.doctype.user.user import test_password_strength
from erpnext.stock.doctype.batch.batch import get_batches
from erpnext.stock.get_item_details import get_item_details
from erpnextswiss.erpnextswiss.finance import get_exchange_rate
from microsynth.microsynth.utils import user_has_role
from microsynth.microsynth.taxes import find_purchase_tax_template
from microsynth.microsynth.naming_series import get_next_purchasing_item_id
from microsynth.microsynth.utils import send_email_from_template
from microsynth.microsynth.report.material_request_overview.material_request_overview import get_data as get_requested_items

SUPPORTED_BUYING_CURRENCIES = ['CHF', 'EUR', 'USD', 'GBP']


def create_pi_from_si(sales_invoice):
    """
    Create a purchase invoice for an internal company from a sales invoice

    bench execute microsynth.microsynth.purchasing.create_pi_from_si  --kwargs "{'sales_invoice': 'SI-BAL-24017171'}"
    """
    si = frappe.get_doc("Sales Invoice", sales_invoice)
    # create matching purchase invoice
    pi_company = frappe.get_all("Intercompany Settings Company", filters={'customer': si.customer}, fields=['company'])
    if len(pi_company) == 0:
        frappe.log_error(message=f"Company for customer {si.customer} is not available, but was requested in the intercompany invoicing of {sales_invoice}. Please check the Intercompany Settings.", title="purchasing.create_pi_from_si")
        return None
    else:
        pi_company = pi_company[0]['company']
    if not frappe.db.exists("Company", pi_company):
        frappe.log_error(message=f"Company {pi_company} is not available, but was requested in the intercompany invoicing of {sales_invoice}.", title="purchasing.create_pi_from_si")
        return None
    suppliers = frappe.get_all("Supplier", filters={'supplier_name': si.company}, fields=['name'])
    if suppliers and len(suppliers) == 1:
        if len(suppliers) > 1:
            frappe.log_error(message=f"Found {len(suppliers)} Supplier for Company {si.company} on Sales Invoice {si.name}. Going to take the first one.", title="purchasing.create_pi_from_si")
        pi_supplier = suppliers[0]['name']
    else:
        frappe.log_error(message=f"Found no Supplier for Company {si.company} on Sales Invoice {si.name}. Going to return.", title="purchasing.create_pi_from_si")
        return None
    pi_cost_center = frappe.get_value("Company", pi_company, "cost_center")
    # find tax template based on sales invoice taxes
    pi_tax_template = find_purchase_tax_template(si.taxes_and_charges, pi_company)
    if not pi_tax_template:
        frappe.log_error(message=f"Cannot create purchase invoice, because no purchase tax template was found for {sales_invoice}. Going to return.", title="purchasing.create_pi_from_si")
        return None

    expense_account = frappe.get_all("Intercompany Settings Supplier",
                                        filters={
                                            'supplier': pi_supplier,
                                            'product_type': si.product_type,
                                            'company': pi_company},
                                        fields=['expense_account'])

    if len(expense_account) == 0 or not expense_account[0]['expense_account']:
        product_type_info = f"product type '{si.product_type}'" if si.product_type else "no product type"
        frappe.log_error(message=f"Sales Invoice {sales_invoice}: No expense account was found for supplier {pi_supplier} and {product_type_info} for company {pi_company}. Using company default settings. Go and configure Intercompany Settings.", title="purchasing.create_pi_from_si")
        expense_account = frappe.get_value("Company", pi_company, "default_expense_account")
    else:
        expense_account = expense_account[0]['expense_account']

    # create new purchase invoice
    new_pi = frappe.get_doc({
        'doctype': 'Purchase Invoice',
        'company': pi_company,
        'supplier': pi_supplier,
        'bill_no': si.name,
        'bill_date': si.posting_date,
        'due_date': si.due_date,
        'project': si.project,
        'cost_center': pi_cost_center,
        'currency': si.currency,
        'apply_discount_on': si.apply_discount_on,
        'additional_discount_percentage': si.additional_discount_percentage,
        'discount_amount': si.discount_amount,
        'taxes_and_charges': pi_tax_template,
        'disable_rounded_total': 1
    })
    # add item positions
    for i in si.items:
        new_pi.append('items', {
            'item_code': i.item_code,
            'item_name': i.item_name,
            'qty': i.qty,
            'description': i.description,
            'rate': i.rate,
            'cost_center': pi_cost_center,
            'expense_account': expense_account
        })
    # apply taxes
    if pi_tax_template:
        pi_tax_details = frappe.get_doc("Purchase Taxes and Charges Template", pi_tax_template)
        for t in pi_tax_details.taxes:
            new_pi.append('taxes', {
                'charge_type': t.charge_type,
                'account_head': t.account_head,
                'description': t.description,
                'rate': t.rate
            })
    # insert
    new_pi.insert()
    new_pi.submit()

    # Link attachment of sales invoice (duplication record of tabFile)
    # Get the list of attachments linked to the Sales Invoice
    attachments = frappe.get_all('File', filters={'attached_to_doctype': 'Sales Invoice', 'attached_to_name': sales_invoice})

    # Loop through the attachments and add them to the Purchase Invoice
    for attachment in attachments:
        file_record = frappe.get_doc('File', attachment['name'])
        new_file = frappe.get_doc({
            'doctype': 'File',
            'file_name': file_record.file_name,
            'file_url': file_record.file_url,
            'attached_to_doctype': 'Purchase Invoice',
            'attached_to_name': new_pi.name,
            'is_private': file_record.is_private
        })
        new_file.insert(ignore_permissions=True)
    # new_pi.save()
    return new_pi


def compute_total_quantity_by_item(material_request_rows):
    """Compute total qty per item_code from the list of material-request rows."""
    totals = {}
    for row in material_request_rows:
        key = row.get('item_code') or '-'
        totals[key] = totals.get(key, 0.0) + flt(row.get('qty') or 0)
    return totals


def select_quotation_for_item(item_code, consolidated_total_qty, supplier_doc, currency, today_date, original_rate, company, requested_uom=None):
    """Select cheapest valid Supplier Quotation Item or fallback to price list rate.

    Returns a dict: {
        'supplier_quotation': name or None,
        'supplier_quotation_item': name or None,
        'rate': float,
        'external_reference': str or None,
        'warnings': [str]
    }
    """
    selection = {
        'supplier_quotation': None,
        'supplier_quotation_item': None,
        'rate': original_rate,  # use original MR rate as default
        'external_reference': None,
        'warnings': []
    }

    # Query Supplier Quotation Items
    supplier_quotation_rows = frappe.db.sql(
        """
        SELECT
            `tabSupplier Quotation`.`name` AS `supplier_quotation`,
            `tabSupplier Quotation`.`external_reference` AS `external_reference`,
            `tabSupplier Quotation Item`.`name` AS `supplier_quotation_item`,
            `tabSupplier Quotation Item`.`uom` AS `uom`,
            IFNULL(`tabSupplier Quotation Item`.`qty`, 0) AS `min_qty`,
            IFNULL(`tabSupplier Quotation Item`.`rate`, 0) AS `rate`,
            IFNULL(`tabSupplier Quotation`.`valid_from`, '1900-01-01') AS `valid_from`,
            IFNULL(`tabSupplier Quotation`.`valid_till`, '9999-12-31') AS `valid_till`
        FROM `tabSupplier Quotation Item`
        JOIN `tabSupplier Quotation` ON `tabSupplier Quotation Item`.`parent` = `tabSupplier Quotation`.`name`
        WHERE `tabSupplier Quotation`.`docstatus` = 1
            AND `tabSupplier Quotation`.`supplier` = %s
            AND `tabSupplier Quotation`.`company` = %s
            AND `tabSupplier Quotation Item`.`item_code` = %s
            AND `tabSupplier Quotation`.`currency` = %s
        ORDER BY `tabSupplier Quotation Item`.`rate` ASC
        """,
        (supplier_doc.name, company, item_code, currency), as_dict=True
    )

    valid_quotation_items = []
    expired_quotation_items = []
    for sq_row in (supplier_quotation_rows or []):
        try:
            valid_from_date = getdate(sq_row.get('valid_from'))
            valid_till_date = getdate(sq_row.get('valid_till'))
        except Exception:
            valid_from_date = None
            valid_till_date = None
        is_valid_now = True
        if valid_from_date and valid_from_date > today_date:
            is_valid_now = False
        if valid_till_date and valid_till_date < today_date:
            is_valid_now = False
        if is_valid_now:
            valid_quotation_items.append(sq_row)
        else:
            expired_quotation_items.append(sq_row)

    quote_candidates = valid_quotation_items
    requested_uom_value = (requested_uom or '').strip()
    if requested_uom_value:
        quote_candidates = []
        mismatching_uoms = set()
        for item in valid_quotation_items:
            quote_uom = (item.get('uom') or '').strip()
            if quote_uom == requested_uom_value:
                quote_candidates.append(item)
            else:
                mismatching_uoms.add(quote_uom or '<empty>')

        if valid_quotation_items and not quote_candidates:
            selection['warnings'].append(
                f"Item {item_code}: found valid Supplier Quotations with incompatible UOM ({', '.join(sorted(mismatching_uoms))}); requested UOM is '{requested_uom_value}'."
            )

    if quote_candidates:
        for item in quote_candidates:
            selection['rate'] = flt(item.get('rate') or selection['rate'])
            selection['supplier_quotation'] = item.get('supplier_quotation')
            selection['supplier_quotation_item'] = item.get('supplier_quotation_item')
            selection['external_reference'] = item.get('external_reference')
            if flt(item.get('min_qty') or 0) > consolidated_total_qty:
                selection['warnings'].append(
                    f"Item {item_code}: chosen Supplier Quotation {item.get('supplier_quotation')} requires minimum quantity {item.get('min_qty')}, consolidated qty {consolidated_total_qty}."
                )
            else:
                break
    else:
        if expired_quotation_items:
            selection['warnings'].append(
                f"Item {item_code}: found Supplier Quotations but none are currently valid."
            )
        # Fallback: if the supplier price list already contains the requested currency, use that exact rate and do not convert it.
        exact_currency_rate = None
        if supplier_doc.default_price_list:
            item_price_filters = {
                "item_code": item_code,
                "price_list": supplier_doc.default_price_list,
                "currency": currency,
            }
            exact_currency_rate = frappe.db.get_value(
                "Item Price",
                item_price_filters,
                "price_list_rate"
            )
        if exact_currency_rate is not None:
            selection['rate'] = flt(exact_currency_rate)
        else:
            if supplier_doc.default_currency != currency:
                conversion_rate = get_exchange_rate(from_currency=supplier_doc.default_currency, to_currency=currency, company=company, date=today_date)
            else:
                conversion_rate = 1

            item_details = get_item_details({
                "item_code": item_code,
                "qty": consolidated_total_qty,
                "price_list": supplier_doc.default_price_list,
                "supplier": supplier_doc.name,
                "company": company,
                "buying": 1,
                "currency": currency,
                "conversion_rate": conversion_rate,
                "doctype": "Purchase Order",
            })
            if item_details and item_details.get("price_list_rate") is not None:
                selection['rate'] = flt(item_details.get("price_list_rate"))
            else:
                selection['warnings'].append(
                    f"Item {item_code}: no valid Item Price found in price list {supplier_doc.default_price_list}."
                )
    return selection


def create_po_document_for_items(material_request_rows, total_quantity_by_item_code, supplier_doc, company, currency):
    """Create a Purchase Order document and append PO items for each material request row.

    Returns: (po_doc, used_supplier_quotations, purchase_warnings)
    """
    order_contact_doc = frappe.get_doc('Contact', supplier_doc.order_contact) if supplier_doc.order_contact else None
    po_doc = frappe.get_doc({
        'doctype': 'Purchase Order',
        'supplier': supplier_doc.name,
        'contact_person': supplier_doc.order_contact,
        'contact_display': order_contact_doc.get('full_name') if supplier_doc.order_contact else None,
        'contact_email': order_contact_doc.get('email_id') if supplier_doc.order_contact else None,
        'company': company,
        'currency': currency,
        'buying_price_list': supplier_doc.default_price_list
    })

    today_date = getdate(today())
    used_supplier_quotations = []
    purchase_warnings = []
    quotation_choice_cache = {}

    # Ensure rows are sorted by item_code so identical items are consecutive
    rows_sorted = sorted(material_request_rows, key=lambda r: (r.get('item_code') or ''))

    for original_row in rows_sorted:
        original_item_code = original_row.get('item_code')
        item_code_key = original_item_code or '-'
        requested_uom = original_row.get('uom')
        quotation_choice_key = (item_code_key, requested_uom or '')
        consolidated_total_qty = flt(total_quantity_by_item_code.get(item_code_key, 0.0))
        original_rate = flt(original_row.get('rate') or 0.0)
        requested_schedule_date = getdate(original_row.get('schedule_date') or today_date)
        schedule_date = requested_schedule_date if requested_schedule_date >= today_date else today_date

        # reuse cached selection or compute it
        if quotation_choice_key in quotation_choice_cache:
            selection = quotation_choice_cache[quotation_choice_key]
            if selection.get('external_reference'):
                used_supplier_quotations.append(
                    f"{selection.get('supplier_quotation')} ({selection.get('external_reference')})"
                )
            if selection.get('warnings'):
                purchase_warnings.extend(selection.get('warnings'))
        else:
            selection = select_quotation_for_item(
                item_code_key, consolidated_total_qty, supplier_doc, currency, today_date, original_rate, company, requested_uom=requested_uom
            )
            quotation_choice_cache[quotation_choice_key] = selection
            if selection.get('external_reference'):
                used_supplier_quotations.append(
                    f"{selection.get('supplier_quotation')} ({selection.get('external_reference')})"
                )
            elif selection.get('supplier_quotation'):
                purchase_warnings.append(
                    f"Found supplier quotation {selection.get('supplier_quotation')} that does not have an external reference."
                )

            if selection.get('warnings'):
                purchase_warnings.extend(selection.get('warnings'))

        # UOM & conversion checks
        chosen_item_stock_uom = None
        chosen_item_purchase_uom = None
        chosen_item_conversion_factor = 1
        if original_item_code and frappe.db.exists('Item', original_item_code):
            try:
                item_document = frappe.get_doc('Item', original_item_code)
                chosen_item_stock_uom = item_document.get('stock_uom') or None
                chosen_item_purchase_uom = original_row.get('uom') or chosen_item_stock_uom       # Material Request has Item.purchase_uom as default value
                if chosen_item_purchase_uom and chosen_item_stock_uom and chosen_item_purchase_uom != chosen_item_stock_uom:
                    conv = frappe.db.get_value(
                        'UOM Conversion Detail',
                        {'parent': original_item_code, 'uom': chosen_item_purchase_uom},
                        'conversion_factor'
                    )
                    if conv:
                        chosen_item_conversion_factor = flt(conv)
                    else:
                        purchase_warnings.append(
                            f"Item {item_code_key}: missing UOM conversion from {chosen_item_purchase_uom} to {chosen_item_stock_uom} on Item record. Please verify UOM conversions."
                        )
            except Exception as err:
                purchase_warnings.append(f"Unable to fetch Item {original_item_code} for UOM checks: {err}")

        # warn on conversion factor issues
        if chosen_item_purchase_uom and chosen_item_stock_uom and chosen_item_purchase_uom != chosen_item_stock_uom:
            if not chosen_item_conversion_factor or chosen_item_conversion_factor <= 0 or chosen_item_conversion_factor == 1:
                purchase_warnings.append(
                    f"Item {item_code_key}: invalid or missing conversion factor '{chosen_item_conversion_factor}' between purchase UOM '{chosen_item_purchase_uom}' and stock UOM '{chosen_item_stock_uom}'."
                )

        # build PO item row
        po_item_row = {
            'item_code': original_item_code,
            'item_name': original_row.get('item_name'),
            'schedule_date': schedule_date,
            'qty': flt(original_row.get('qty') or 0),
            'rate': flt(selection.get('rate') or original_rate),
            'uom': chosen_item_purchase_uom or original_row.get('uom'),
            'stock_uom': chosen_item_stock_uom,
            'conversion_factor': chosen_item_conversion_factor,
            'material_request': original_row.get('material_request'),
            'material_request_item': original_row.get('material_request_item'),
            'external_quotation_reference': selection.get('external_reference')
        }
        # set supplier quotation link only once because the core validation checks that a purchase order does not have multiple items (same item code) linked against the same quotation.
        already_used_sq_item = quotation_choice_cache[quotation_choice_key].get('sq_item_used')
        if not already_used_sq_item:
            po_item_row.update({
                'supplier_quotation': selection.get('supplier_quotation'),
                'supplier_quotation_item': selection.get('supplier_quotation_item')
            })
            quotation_choice_cache[quotation_choice_key]['sq_item_used'] = True

        po_doc.append('items', po_item_row)

    return po_doc, used_supplier_quotations, purchase_warnings


@frappe.whitelist(methods=["POST"])
def create_po_from_open_mr(filters):
    """
    create_po_from_open_mr
    """
    if type(filters) == str:
        filters = json.loads(filters)
    items = get_requested_items(filters)
    currencies = {item.get('currency') for item in items if item.get('currency') is not None}
    supplier_doc = frappe.get_doc('Supplier', filters.get('supplier'))
    company = filters.get('company')

    draft_material_requests = []
    for item in items:
        if item.get('request_type') != 'Material Request':
            continue
        try:
            is_draft = int(item.get('material_request_docstatus')) == 0
        except (TypeError, ValueError):
            is_draft = False
        if is_draft and item.get('material_request'):
            draft_material_requests.append(item.get('material_request'))

    unique_draft_material_requests = sorted(set(draft_material_requests))
    if unique_draft_material_requests:
        links = [
            f'<li><a href="{get_url_to_form("Material Request", mr_name)}" target="_blank">{mr_name}</a></li>'
            for mr_name in unique_draft_material_requests
        ]
        frappe.throw(
            f"Create Purchase Order is not possible, due to <b>{len(unique_draft_material_requests)} Draft</b> "
            f"Material Request(s) for Supplier <b>{supplier_doc.name}</b>:<br>"
            f"<ul>{''.join(links)}</ul>Please:<ol><li>Check the Draft Material Request(s)</li><li>Submit, Stop or Force Cancel them</li><li>Try again</li></ol>",
            _("Draft Material Requests Selected")
        )

    if len(currencies) > 1:
        frappe.throw(
            _("The selected Material Requests contain items with different currencies ({0}). Please create separate Purchase Orders for each currency.").format(
                ", ".join(currencies)
            )
        )
    elif len(currencies) == 1:
        currency = currencies.pop() or supplier_doc.default_currency
        if currency != supplier_doc.default_currency:
            frappe.throw(
                f"The selected Supplier has default currency {supplier_doc.default_currency}, but the Material Requests are in {currency}. Unable to create Purchase Order.",
                "Currency Mismatch"
            )
    else:
        currency = supplier_doc.default_currency

    # Check for existing Draft POs and exit if there are some drafts
    existing_po_drafts = frappe.get_all(
        'Purchase Order',
        filters={
            'supplier': supplier_doc.name,
            'company': company,
            'docstatus': 0
        },
        fields=['name']
    )
    if existing_po_drafts:
        links = [
            f'<li><a href="{get_url_to_form("Purchase Order", po["name"])}" target="_blank">{po["name"]}</a></li>'
            for po in existing_po_drafts
        ]
        frappe.throw(
            f"There are the following existing Purchase Order Drafts for the Supplier "
            f"{supplier_doc.name} and Company {company}:"
            f"<ul>{''.join(links)}</ul>"
            f"Please review them before creating a new Purchase Order."
        )

    # Consolidate totals and create PO
    total_quantity_by_item_code = compute_total_quantity_by_item(items)
    po_doc, used_supplier_quotations, purchase_warnings = create_po_document_for_items(
        items, total_quantity_by_item_code, supplier_doc, company, currency
    )

    # add inbound freight item
    last_schedule_date = getdate(today())
    if po_doc.items:
        try:
            last_schedule_date = getdate(po_doc.items[-1].schedule_date or today())
        except Exception:
            last_schedule_date = getdate(today())
    po_doc.append('items', {
        'item_code': get_inbound_freight_item(),
        'item_name': 'Inbound Freight',
        'qty': 1,
        'rate': 0.0,
        'schedule_date': last_schedule_date,
    })
    # taxes
    po_doc.taxes_and_charges = get_purchase_tax_template(po_doc.supplier, company or 'Microsynth AG')
    if po_doc.taxes_and_charges:
        taxes_template = frappe.get_doc("Purchase Taxes and Charges Template", po_doc.taxes_and_charges)
        for tax_row in taxes_template.taxes:
            po_doc.append("taxes", tax_row)
    po_doc.insert()

    # Deduplicate lists
    unique_used_supplier_quotations = list(dict.fromkeys(used_supplier_quotations))
    unique_purchase_warnings = list(dict.fromkeys(purchase_warnings))

    if unique_purchase_warnings:
        # TODO: How to best show warnings to user on the UI side?
        frappe.log_error(message=f"Created Purchase Order {po_doc.name} from Material Requests. Used Supplier Quotations: {unique_used_supplier_quotations}. Warnings: {unique_purchase_warnings}", title="purchasing.create_po_from_open_mr")
    return po_doc.name


def fetch_assignee(dt, dn):
    assignees = frappe.db.sql(f"""SELECT `owner`
        FROM `tabToDo`
        WHERE `reference_type`= '{dt}'
            AND `reference_name`= '{dn}'
            AND `status`='Open'
        ;""", as_dict=True)
    if len(assignees) > 0:
        return assignees[0]['owner']
    return None


def is_already_assigned(dt, dn):
    if fetch_assignee(dt, dn):
        return True
    else:
        return False


@frappe.whitelist(methods=["POST"])
def book_as_deposit(purchase_invoice_id):
    """
    bench execute microsynth.microsynth.purchasing.assign_purchase_invoices --kwargs "{'purchase_invoice_id': 'PI-2500612'}"
    """
    pi_doc = frappe.get_doc("Purchase Invoice", purchase_invoice_id)
    if not pi_doc.has_permission('read'):
        frappe.throw( _("Not permitted"), frappe.PermissionError)
    jv = frappe.get_doc({
        'doctype': 'Journal Entry',
        'posting_date': datetime.now(),
        'company': pi_doc.company,
        'user_remark': 'Transfer posting as a deposit for later deduction from an purchase invoice',
        'accounts': [
            {
                'account': pi_doc.credit_to,
                'account_currency': pi_doc.currency,
                'credit_in_account_currency': abs(pi_doc.grand_total),
                'cost_center': pi_doc.items[0].cost_center,
                'reference_type': 'Purchase Invoice',
                'reference_name': pi_doc.name,
                'party_type': 'Supplier',
                'party': pi_doc.supplier
            },
            # TODO: How to set balance (Account Balance)?
            {
                'account': pi_doc.credit_to,
                'account_currency': pi_doc.currency,
                'debit_in_account_currency': abs(pi_doc.grand_total),
                'cost_center': pi_doc.items[0].cost_center,
                'party_type': 'Supplier',
                'party': pi_doc.supplier,
                'is_advance': 'Yes'
            }
        ]
    })
    jv.insert(ignore_permissions=True)
    jv.submit()
    # frappe.db.commit()
    return jv.name


@frappe.whitelist(methods=["POST"])
def create_approval_request(assign_to, dt, dn):
    if not assign_to:
        frappe.throw(f"Please set an Approver before sending the {dt} {dn} for approval.")

    if not is_already_assigned(dt, dn):
        if assign_to == frappe.session.user and not user_has_role(frappe.session.user, "Accounts Manager"):
            frappe.throw(f"You are not allowed to assign the {dt} {dn} to yourself. Please choose another Approver.")
        # create an Assignment without an Email
        add({
            'doctype': dt,
            'name': dn,
            'assign_to': [assign_to],
            'description': f'Please check the {dt} {dn} in the <a href="https://erp.microsynth.local/app/approval-manager">Approval Manager</a>.',
            'notify': False  # Send email
        })
        # create an Email without a direct link to the Document itself
        make(
            recipients = assign_to,
            sender = frappe.session.user,
            subject = f"Approval Request for {dt} {dn}",
            content = f'Please check the {dt} {dn} in the <a href="https://erp.microsynth.local/app/approval-manager">Approval Manager</a> and approve or reject it.',
            send_email = True
        )
        if dt == "Purchase Invoice":
            purchase_invoice = frappe.get_doc(dt, dn)
            purchase_invoice.approver = assign_to
            purchase_invoice.in_approval = 1
            purchase_invoice.save()
        return True
    else:
        return False


@frappe.whitelist(methods=["POST"])
def reassign_purchase_invoice(assign_to, dt, dn):
    if not is_already_assigned(dt, dn):
        frappe.throw(f"{dt} {dn} is not already assigned. Unable to reassign.")
        return False
    assignee = fetch_assignee(dt, dn)
    approver = frappe.get_value(dt, dn, "approver")
    if assignee != approver:
        frappe.throw(f"{dt} {dn} has Approver '{approver}', but is assigned to '{assignee}'. Unable to reassign.")
        return False
    # clear assignment
    clear(dt, dn)
    # create new assignment and notify new Approver
    if create_approval_request(assign_to, dt, dn):
        # notify original Approver about reassignment
        make(
                recipients = approver,
                sender = frappe.session.user,
                subject = f"{dt} {dn} was reassigned",
                content = f"{dt} {dn} was originally assigned to you, but {frappe.session.user} reassigned it to {assign_to}.",
                send_email = True
            )
        return True
    return False


def reset_in_approval(purchase_invoice, event):
    if type(purchase_invoice) == str:
        purchase_invoice = frappe.get_doc("Purchase Invoice", purchase_invoice)
    purchase_invoice.in_approval = 0
    purchase_invoice.save()


def assign_purchase_invoices():
    """
    Get all Draft Purchase Invoices with an approver.
    Assign those that are not yet assigned to the specified approver.

    Should be executed daily by a cronjob.

    bench execute microsynth.microsynth.purchasing.assign_purchase_invoices
    """
    sql_query = """
        SELECT `tabPurchase Invoice`.`name`,
            `tabPurchase Invoice`.`approver`
        FROM `tabPurchase Invoice`
        WHERE `tabPurchase Invoice`.`docstatus` = 0
            AND `tabPurchase Invoice`.`approver` IS NOT NULL;
        """
    purchase_invoices = frappe.db.sql(sql_query, as_dict=True)
    for pi in purchase_invoices:
        assigned = create_approval_request(pi['approver'], "Purchase Invoice", pi['name'])
        if assigned:
            print(f"Assigned {pi['name']} to {pi['approver']}.")


def fetch_billing_address(supplier_id):
    """
    Returns the primary billing address of a supplier specified by its id.

    bench execute "microsynth.microsynth.purchasing.fetch_billing_address" --kwargs "{'supplier_id': 'S-00001'}"
    """
    addresses = frappe.db.sql(f"""
        SELECT
            `tabAddress`.`name`,
            `tabAddress`.`address_type`,
            `tabAddress`.`overwrite_company`,
            `tabAddress`.`address_line1`,
            `tabAddress`.`address_line2`,
            `tabAddress`.`pincode`,
            `tabAddress`.`city`,
            `tabAddress`.`country`,
            `tabAddress`.`is_shipping_address`,
            `tabAddress`.`is_primary_address`
        FROM `tabDynamic Link`
        LEFT JOIN `tabAddress` ON `tabAddress`.`name` = `tabDynamic Link`.`parent`
        WHERE `tabDynamic Link`.`parenttype` = "Address"
            AND `tabDynamic Link`.`link_doctype` = "Supplier"
            AND `tabDynamic Link`.`link_name` = "{supplier_id}"
            AND (`tabAddress`.`is_primary_address` = 1)
        ;""", as_dict=True)

    if len(addresses) == 1:
        return addresses[0]
    else:
        return None # frappe.throw(f"Found {len(addresses)} billing addresses for Supplier '{supplier_id}'", "fetch_billing_address")


def set_purchase_invoice_title(purchase_invoice, event):
    """
    Set the title of the given Purchase Invoice to the Supplier Name if present
    """
    if type(purchase_invoice) == str:
        purchase_invoice = frappe.get_doc("Purchase Invoice", purchase_invoice)
    if purchase_invoice.supplier_name and purchase_invoice.title != purchase_invoice.supplier_name:
        purchase_invoice.title = purchase_invoice.supplier_name
    # Do not save since function is called in before_save server hook


def set_default_payable_accounts(supplier, event):
    """
    Set the default payable accounts for the given supplier.

    bench execute microsynth.microsynth.purchasing.set_default_payable_accounts --kwargs "{'supplier': 'S-00001'}"
    """
    if type(supplier) == str:
        supplier = frappe.get_doc("Supplier", supplier)
    companies = frappe.get_all("Company", fields = ['name', 'default_currency'])

    # allow to set specific debtor accounts for intercompany customers
    intercompany_suppliers = set()
    for s in frappe.get_all("Intercompany Settings Supplier", fields = ['supplier']):
        intercompany_suppliers.add(s['supplier'])

    if supplier.name in intercompany_suppliers or supplier.supplier_name in ['Microsynth Seqlab GmbH', 'Microsynth Austria GmbH', 'Microsynth France SAS']:  # TODO remove fallback to supplier_name once they are all entered in the supplier settings
        return

    for company in companies:
        #print(f"Processing {company['name']} ...")
        if company['name'] == "Microsynth Seqlab GmbH":
            account = "1600 - Verb. aus Lieferungen und Leistungen - GOE"
        elif company['name'] == "Microsynth France SAS":
            account = "4010000 - Fournisseurs - LYO"  # TODO check this account!
        elif company['name'] == "Microsynth AG":
            if supplier.default_currency and supplier.default_currency == "EUR":
                account = "2005 - Kreditoren EUR - BAL"
            elif supplier.default_currency and supplier.default_currency == "USD":
                account = "2003 - Kreditoren USD - BAL"
            else:
                account = "2000 - Kreditoren - BAL"
        elif company['name'] == "Microsynth Austria GmbH":
            billing_address = fetch_billing_address(supplier.name)
            if not billing_address:
                continue
            country = billing_address['country']
            country_doc = frappe.get_doc("Country", country)
            if country_doc.name == "Austria":
                account = "3300 - Lieferverbindlichkeiten Inland - WIE"
            elif country_doc.eu:
                account = "3360 - Lieferverbindlichkeiten EU - WIE"
            else:
                account = "3370 - Lieferverbindlichkeiten sonstiges Ausland - WIE"
        else:
            continue
        if not frappe.db.exists("Account", account):
            msg = f"Account '{account}' does not exist. Please check if it was renamed."
            frappe.log_error(message=msg, title="set_default_payable_accounts")
            frappe.throw(msg)
            continue
        entry_exists = False
        for a in supplier.accounts:
            if a.company == company['name']:
                # update
                a.account = account
                entry_exists = True
                break
        if not entry_exists:
            # create new account entry
            entry = {
                'company': company['name'],
                'account': account
                # set_default_payable_accounts should not set the default_tax_template.
                # An algorithm cannot be defined to set the default value. (requires classification of the supplier)
            }
            supplier.append("accounts", entry)
            #print(f"appended {entry=}")
    # Do not save since function is called in before_save server hook


def set_and_save_default_payable_accounts(supplier):
    if type(supplier) == str:
        supplier = frappe.get_doc("Supplier", supplier)
    supplier.save()
    #frappe.db.commit()


def remove_control_characters(input_string):
    """
    Removes all control characters (ASCII 0-31 and 127-159) and returns the cleaned string.
    """
    return re.sub(r'[\x00-\x1F\x7F-\x9F]', '', input_string)


COMPANY_CITY_MAPPING = {
    'Microsynth AG': 'Balgach',
    'Microsynth Seqlab GmbH': 'Göttingen',
    'Microsynth Austria GmbH': 'Wien',
    'Microsynth France SAS': 'Lyon'
}

FLOOR_MAPPING_PER_COMPANY = {
    'Microsynth AG': {
        '10': 'Ground Floor',
        '11': '1st Floor',
        '12': '2nd Floor',
        '13': '3rd Floor',
        '14': '4th Floor'
    },
    'Microsynth Seqlab GmbH': {
        '00': 'Ground Floor Seqlab',
        '01': '1st Floor Seqlab',
        '02': '2nd Floor Seqlab'
    }
}


def get_or_create_single_location(location_name, parent_location, is_group=True):
    """
    Helper: Get or create a single Location under the given parent.
    Returns the Location name.
    """
    existing = frappe.db.exists("Location", {"location_name": location_name, "parent_location": parent_location})
    if existing:
        # ensure correct group flag
        if frappe.db.get_value("Location", existing, "is_group") != int(is_group):
            frappe.db.set_value("Location", existing, "is_group", int(is_group))
        return existing

    loc = frappe.get_doc({
        "doctype": "Location",
        "location_name": location_name,
        "parent_location": parent_location,
        "is_group": 1 if is_group else 0
    })
    loc.insert()
    frappe.db.commit()
    return loc.name


def get_or_create_location(floor, room, destination, fridge_rack, company='Microsynth AG', explicit_floor_and_room=False):
    """
    Returns the final Location document (creates any missing lower-level locations).

    Hierarchy: All Locations → CITY → FLOOR → ROOM → DESTINATION → FRIDGE_RACK

    - 'All Locations', city, floor, and room must already exist.
    - Room lookup matches 'floor-room-*' exactly (e.g. '11-03-' for floor=11, room=03).
    - Creates missing DESTINATION or FRIDGE_RACK if necessary.
    """
    FLOOR_MAPPING = FLOOR_MAPPING_PER_COMPANY[company]
    city = COMPANY_CITY_MAPPING.get(company)
    if not city:
        frappe.throw(f"Unknown company mapping for {company}")

    # City
    city_location = frappe.db.exists("Location", {"location_name": city})
    if not city_location:
        frappe.throw(f"City location '{city}' not found under 'All Locations'.")
    if not floor:
        return frappe.get_doc("Location", city)

    # Floor
    if explicit_floor_and_room:
        floor_name = floor
    else:
        if not floor in FLOOR_MAPPING:
            frappe.throw(f"Got unknown floor '{floor}'.")
        floor_name = FLOOR_MAPPING.get(str(floor), '')
    floor_location = frappe.db.exists("Location", {"location_name": floor_name, "parent_location": city_location})
    if not floor_location:
        frappe.throw(f"Floor '{floor_name}' not found under city '{city}'.")
    if not room:
        return frappe.get_doc("Location", floor_name)

    if explicit_floor_and_room:
        # Room - direct match
        room_doc = frappe.db.sql("""
            SELECT `name`
            FROM `tabLocation`
            WHERE `parent_location` = %s
            AND `location_name` = %s
        """, (floor_location, room), as_dict=True)
    else:
        # Room - exact structured match
        floor_str = str(floor).strip()
        room_str = str(room).strip()

        # Validate that floor and room are exactly two digits
        if not (floor_str.isdigit() and len(floor_str) == 2):
            frappe.throw(f"Invalid floor '{floor}': must be exactly two digits (e.g. '10', '11').")
        if not (room_str.isdigit() and len(room_str) == 2) and room_str != '14c':
            frappe.throw(f"Invalid room '{room}': must be exactly two digits (e.g. '03', '20').")

        if company == 'Microsynth Seqlab GmbH':
            pattern = f"{floor_str}.{room_str}%"
        else:
            pattern = f"{floor_str}-{room_str}%"

        room_doc = frappe.db.sql("""
            SELECT `name`
            FROM `tabLocation`
            WHERE `parent_location` = %s
            AND `location_name` LIKE %s
        """, (floor_location, pattern), as_dict=True)

    if len(room_doc) == 0:
        frappe.throw(f"No room matching pattern '{pattern}' found under floor '{floor_name}' in '{city}'.")
    elif len(room_doc) > 1:
        frappe.throw(f"Multiple rooms matching pattern '{pattern}' found under floor '{floor_name}' in '{city}'.")

    room_location = room_doc[0].name
    parent_location = room_location

    # Optional deeper levels (Destination, Fridge Rack)
    for i, level_name in enumerate([destination, fridge_rack]):
        if not level_name:
            continue
        level_name = str(level_name).strip()
        is_last = (i == 1 or not fridge_rack)  # last if fridge_rack is None or this is fridge_rack
        # ensure parent is a group before adding children
        parent_doc = frappe.get_doc("Location", parent_location)
        if not parent_doc.is_group:
            parent_doc.is_group = 1
            parent_doc.save()
        # create or fetch the child
        parent_location = get_or_create_single_location(
            level_name,
            parent_location,
            is_group=not is_last
        )
    # Return final location
    final_doc = frappe.get_doc("Location", parent_location)
    return final_doc


def import_locations(input_filepath):
    """
    Imports Locations from a given CSV file. The CSV file should have the following columns:
    company, floor, room, destination, fridge_rack

    bench execute microsynth.microsynth.purchasing.import_locations --kwargs "{'input_filepath': '/mnt/erp_share/JPe/2026-06-12_Fridges_Freezers.csv'}"
    """
    with open(input_filepath) as file:
        print(f"INFO: Parsing Locations from '{input_filepath}' ...")
        csv_reader = csv.reader((l.replace('\0', '') for l in file), delimiter=";")  # replace NULL bytes (throwing an error)
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != 5:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length 5. Going to continue.")
                continue
            company = line[0].strip()
            floor = line[1].strip()
            room = line[2].strip()
            destination = line[3].strip()
            fridge_rack = line[4].strip()
            fridge_rack = None if fridge_rack.lower() in ['none', 'null', 'na', 'n/a', ''] else fridge_rack  # normalize empty values to None
            try:
                location_doc = get_or_create_location(floor, room, destination, fridge_rack, company, explicit_floor_and_room=True)
                print(f"Successfully processed location for floor '{floor}', room '{room}', destination '{destination}', fridge rack '{fridge_rack}' in company '{company}'. Final location: '{location_doc.name}'")
            except Exception as e:
                print(f"ERROR processing location for floor '{floor}', room '{room}', destination '{destination}', fridge rack '{fridge_rack}' in company '{company}': {e}. Going to continue.")
    print("Finished processing locations.")


def import_supplier_items(input_filepath, output_filepath, supplier_mapping_file, company='Microsynth AG', expected_line_length=43, update_existing_items=False):
    """
    Seqlab:
    bench execute microsynth.microsynth.purchasing.import_supplier_items --kwargs "{'input_filepath': '/mnt/erp_share/JPe/2026-01-15_Lieferantenartikel_Seqlab.csv', 'output_filepath': '/mnt/erp_share/JPe/2025-11-27_DEV_supplier_item_mapping_Seqlab.txt', 'supplier_mapping_file': '/mnt/erp_share/JPe/2025-11-27_2_supplier_mapping_Seqlab_DEV-ERP.txt', 'company': 'Microsynth Seqlab GmbH', 'update_existing_items': False}"

    AG:
    bench execute microsynth.microsynth.purchasing.import_supplier_items --kwargs "{'input_filepath': '/mnt/erp_share/Migration/Purchasing/2025-12-01_Lieferantenartikel_Microsynth_AG.csv', 'output_filepath': '/mnt/erp_share/Migration/Purchasing/2025-12-01_supplier_item_mapping_Microsynth_AG.txt', 'supplier_mapping_file': '/mnt/erp_share/Migration/Purchasing/2025-12-01_supplier_mapping_Microsynth_AG.txt', 'company': 'Microsynth AG', 'update_existing_items': True}"
    """
    # TODO: Refactor code
    known_uoms = [uom['name'] for uom in frappe.get_all("UOM", fields=['name'])]
    supplier_mapping = {}
    with open(supplier_mapping_file) as sm_file:
        print(f"INFO: Parsing Supplier Mapping from '{supplier_mapping_file}' ...")
        csv_reader = csv.reader((l.replace('\0', '') for l in sm_file), delimiter=";")  # replace NULL bytes (throwing an error)
        for line in csv_reader:
            if len(line) != 2:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length 2. Going to continue.")
                continue
            supplier_id = line[0]
            index = line[1]
            if index in supplier_mapping:
                print(f"ERROR: Supplier Index {index} was already mapped to {supplier_mapping[index]} but should now be mapped to {supplier_id}. Going to continue.")
            supplier_mapping[index] = supplier_id
    total_counter = 0
    imported_counter = 0
    with open(input_filepath) as file:
        print(f"INFO: Parsing Supplier Items from '{input_filepath}' ...")
        csv_reader = csv.reader((l.replace('\0', '') for l in file), delimiter=";")  # replace NULL bytes (throwing an error)
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != expected_line_length:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length {expected_line_length}. Going to continue.")
                continue
            total_counter += 1
            # parse values
            supplier_index = line[0].strip()  # remove leading and trailing whitespaces
            #auftraggeber = line[1].strip()
            #lk = line[2].strip()  # Lagerkontrolle -> all Items get "Maintain Stock"
            internal_code = line[3].strip()  # if given, Item should have "Maintain Stock"
            supplier_item_id = line[4].strip()
            item_name = remove_control_characters(line[5].strip().replace('\n', ' ').replace('  ', ' '))  # replace newlines and double spaces
            unit_size = line[6].strip()  # "Einheit besteht aus", e.g. 4 for Item "Oxidizer 4 x4.0 L"
            currency = line[7].strip()
            supplier_quote = line[8].strip()
            #list_price = line[9].strip()
            purchase_price = line[10].strip()
            #customer_discount = line[11].strip()
            #content_quantity = line[12].strip()  # "Inhaltsmenge_Angabe" -> split into pack_size and pack_uom
            #item_group = line[13].strip()
            #group = line[14].strip()
            account = line[15].strip()
            #storage_location = line[16].strip()  # "Lagerort" -> split into floor, room, destination, fridge_rack
            #annual_consumption_budget = line[17].strip()
            #order_quantity_6mt = line[18].strip()
            safety_stock = line[19].strip()  # "Schwellenwert"
            shelf_life_in_years  = line[20].strip()  # Haltbarkeit
            #process_critical = line[21].strip()
            #quality_control = line[22].strip()
            #quality_list = line[23].strip()
            #subgroup = line[24].strip()
            #time_limit = line[25].strip()
            #quantity_supplier = line[26].strip()
            material_code = line[27]  # Kurzname
            item_id = line[28].strip()  # Datensatznummer
            # line[29]..line[32]: order quantities 2021..2024
            # last_order_date = line[33].strip()
            to_import = line[34].strip().lower()  # Export ERP (Ja/nein)
            purchase_uom = line[35].strip()
            stock_uom = line[36].strip()
            pack_uom = line[37].strip()
            pack_size = line[38].strip()
            floor = line[39].strip()
            room = line[40].strip()
            destination = line[41].strip()
            fridge_rack = line[42].strip()

            if to_import not in ['ja', 'nein']:
                print(f"ERROR: Item with Index {item_id} has invalid value '{to_import}' in column 'Export ERP'. Going to continue with the next supplier item.")
                continue
            if to_import == 'nein':
                continue
            # check if item was ordered from 2021 to 2025
            # try:
            #     ordered_2021_2025 = sum([int(line[29].strip() or 0), int(line[30].strip() or 0), int(line[31].strip() or 0), int(line[32].strip() or 0)])
            # except ValueError as err:
            #     print(f"ERROR: Item with Index {item_id} has the following non-integer order quantities: {line[29:33]} ({err}). Going to continue with the next supplier item.")
            #     continue
            # if ordered_2021_2025 == 0 and not line[33].strip() and not internal_code:
            #     # do not import Items that were not ordered from 2021 to 2024 and have no "EAN"
            #     print(f"INFO: Item with Index {item_id} was not ordered from 2021 to 2024 and has no 'EAN'. Going to continue with the next supplier item.")
            #     continue

            if not item_name:
                print(f"ERROR: Item with Index {item_id} has no Item name. Going to continue with the next supplier item.")
                continue
            if not item_id:
                print(f"ERROR: Item '{item_name}' has no Index (Datensatznummer). Going to continue with the next supplier item.")
                continue
            if not supplier_index:
                print(f"ERROR: Item with Index {item_id} ('{item_name}') has no Supplier Index. Going to continue with the next supplier item.")
                continue
            if account:
                accounts = frappe.get_all("Account", filters={'account_number': account, 'company': company}, fields=['name'])
                if len(accounts) != 1:
                    print(f"ERROR: There are {len(accounts)} Accounts with Account Number '{account}' for Company {company}: {','.join(a['name'] for a in accounts)}. Unable to import Item '{item_name}' with Index {item_id}. Going to continue with the next supplier item.")
                    continue
                else:
                    account_name = accounts[0]['name']  # TODO: Should this be the Default Expense Account in the Item Defaults table on the Item?
            else:
                print(f"ERROR: No account number given for Item with Index {item_id} ('{item_name}'). Going to continue with the next supplier item.")
                continue

            if purchase_uom in ['ul', 'ug', 'umol']:
                purchase_uom = purchase_uom.replace('u', 'µ')  # replace micro symbol
            if stock_uom in ['ul', 'ug', 'umol']:
                stock_uom = stock_uom.replace('u', 'µ')  # replace micro symbol
            if pack_uom in ['ul', 'ug', 'umol']:
                pack_uom = pack_uom.replace('u', 'µ')  # replace micro symbol
            if purchase_uom and purchase_uom not in known_uoms:
                print(f"ERROR: Item with Index {item_id} has unknown Purchase UOM '{purchase_uom}'. Going to continue with the next supplier item.")
                continue
            if stock_uom and stock_uom not in known_uoms:
                print(f"ERROR: Item with Index {item_id} has unknown Stock UOM '{stock_uom}'. Going to continue with the next supplier item.")
                continue
            if pack_uom == 'Units':
                pack_uom = 'Reaction Units'
            if pack_uom and pack_uom not in known_uoms:
                print(f"ERROR: Item with Index {item_id} has unknown Pack UOM '{pack_uom}'. Going to continue with the next supplier item.")
                continue
            if purchase_uom and stock_uom and purchase_uom != stock_uom:
                if not unit_size:
                    print(f"ERROR: Item with Index {item_id} has different Purchase UOM '{purchase_uom}' and Stock UOM '{stock_uom}', but no Unit Size given. Going to continue with the next supplier item.")
                    continue
                try:
                    unit_size = float(unit_size)
                except Exception as err:
                    print(f"ERROR: Item with Index {item_id} ('{item_name}'): Unable to convert {unit_size=} to a float ({err}). Going to continue with the next supplier item.")
                    continue
                if unit_size <= 0:
                    print(f"ERROR: Item with Index {item_id} ('{item_name}'): Invalid {unit_size=} <= 0. Going to continue with the next supplier item.")
                    continue

            if currency == "£":
                currency = "GBP"
            if purchase_price:
                try:
                    purchase_price = float(purchase_price)
                except Exception as err:
                    print(f"ERROR: Item with Index {item_id} ('{item_name}'): Unable to convert {purchase_price=} to a float ({err}). Going to continue with the next supplier item.")
                    continue
            if pack_size:
                try:
                    pack_size = float(pack_size)
                except Exception as err:
                    print(f"ERROR: Item with Index {item_id} ('{item_name}'): Unable to convert {pack_size=} to a float ({err}). Going to continue with the next supplier item.")
                    continue
            if pack_uom and not pack_size or pack_size and not pack_uom:
                print(f"WARNING: Got Pack Size '{pack_size}' but Pack UOM '{pack_uom}' for Item with Index {item_id} ('{item_name}').")
            if pack_uom and pack_size and pack_size != 1.0 and pack_uom in (stock_uom, purchase_uom):
                print(f"WARNING: Pack UOM {pack_uom} equals stock UOM {stock_uom} or purchase UOM {purchase_uom}, but Pack Size is {pack_size} for Item with Index {item_id} ('{item_name}').")
            try:
                location = get_or_create_location(floor, room, destination, fridge_rack, company=company)
            except Exception as err:
                print(f"ERROR: Item with Index {item_id} ('{item_name}'): Unable to get or create Location for {floor=}, {room=}, {destination=}, {fridge_rack=} ({err}). Going to continue with the next supplier item.")
                continue

            if len(item_name) > 140:
                print(f"WARNING: Item name '{item_name}' has {len(item_name)} characters. Going to shorten it to 140 characters.")

            shelf_life_in_days = None
            if shelf_life_in_years:
                try:
                    shelf_life_in_years = float(shelf_life_in_years)
                    shelf_life_in_days = int(shelf_life_in_years * 365)
                except Exception as err:
                    print(f"ERROR: Unable to convert {shelf_life_in_years=} into days ({err}).")

            if safety_stock:
                try:
                    safety_stock = float(safety_stock)
                except Exception as err:
                    print(f"ERROR: Item {item_id}: Unable to convert {safety_stock=} to a float.")

            if internal_code:
                item_code = f"P00{int(internal_code):0{4}d}"
            else:
                item_code = f"P01{int(item_id):0{4}d}"

            if frappe.db.exists("Item", item_code):
                existing_item_doc = frappe.get_doc("Item", item_code)
                existing_item_name = existing_item_doc.item_name
                if not update_existing_items:
                    if internal_code:
                        print(f"ERROR: Item with internal code {internal_code} and Supplier {supplier_index} already exists as Item {item_code} ('{existing_item_name}'). Going to skip import of Item with Index {item_id} ('{item_name}').")
                        continue
                    else:
                        print(f"ERROR: Item with 'Datensatznummer' {item_id} ('{item_name}') and Supplier {supplier_index} already exists as Item {item_code} ('{existing_item_name}'). Going to skip import.")
                        continue
                else:
                    # Update existing item fields as necessary
                    if stock_uom and existing_item_doc.stock_uom != stock_uom:
                        existing_item_doc.stock_uom = stock_uom
                        try:
                            existing_item_doc.save()
                        except Exception as err:
                            print(f"WARNING: Unable to update stock_uom of existing Item {item_code} for Item with Index {item_id} ('{item_name}'): {err}. Trying to update all other fields.")
                        finally:
                            existing_item_doc = frappe.get_doc("Item", item_code)  # re-fetch to avoid error "document has been modified after you have opened it"
                    if existing_item_doc.item_name != item_name:
                        existing_item_doc.item_name = item_name[:140]
                    if pack_size and existing_item_doc.pack_size != pack_size:
                        existing_item_doc.pack_size = pack_size
                    if pack_uom and existing_item_doc.pack_uom != pack_uom:
                        existing_item_doc.pack_uom = pack_uom
                    if purchase_uom and existing_item_doc.purchase_uom != purchase_uom:
                        existing_item_doc.purchase_uom = purchase_uom
                        if purchase_uom and stock_uom and purchase_uom != stock_uom and unit_size:
                            # add UOM conversion
                            existing_item_doc.append("uoms", {
                                'uom': purchase_uom,
                                'conversion_factor': unit_size
                            })
                    if existing_item_doc.description != item_name:
                        existing_item_doc.description = item_name
                    if existing_item_doc.shelf_life_in_days != shelf_life_in_days:
                        existing_item_doc.shelf_life_in_days = shelf_life_in_days
                    if safety_stock and existing_item_doc.safety_stock != safety_stock:
                        existing_item_doc.safety_stock = safety_stock
                    if material_code and existing_item_doc.material_code != material_code:
                        existing_item_doc.material_code = material_code
                    if supplier_quote and not existing_item_doc.internal_note:
                        existing_item_doc.internal_note = f"Supplier Quotation ID: {supplier_quote}"
                    if location and location.name:
                        # Check if location.name is already in Table MultiSelect field existing_item_doc.storage_locations with Options "Location Link".
                        # If not, add it. DocType "Location Link" has a Link field "location".
                        existing_locations = [row.location for row in existing_item_doc.get("storage_locations") or [] ]
                        # Add only if not present
                        if location.name not in existing_locations:
                            existing_item_doc.append("storage_locations", {
                                "location": location.name
                            })
                    # Check if there is already a matching Item Price. If not, create one
                    if purchase_price and currency and currency in SUPPORTED_BUYING_CURRENCIES:
                        existing_item_prices = frappe.get_all("Item Price", filters={
                                                        'item_code': item_code,
                                                        'price_list': f"Standard Buying {currency}",
                                                        'currency': currency,
                                                        'buying': 1
                                                    }, fields=['name'])
                        if len(existing_item_prices) == 0:
                            price_list_name = f"Standard Buying {currency}"
                            item_price = frappe.get_doc({
                                'doctype': "Item Price",
                                'item_code': item_code,
                                'price_list': price_list_name,
                                'price_list_rate': purchase_price,
                                'currency': currency,
                                # 'reference': supplier_quote,       # gets deleted on insert
                                # 'reference_name': supplier_quote,  # gets deleted on insert
                                'buying': 1
                            })
                            try:
                                item_price.insert()
                            except Exception as err:
                                print(f"ERROR: Unable to insert Price List Rate for Item with Index {item_id} ('{item_name}') in Price List '{price_list_name}' ({err}).")
                    try:
                        existing_item_doc.save()
                    except Exception as err:
                        print(f"ERROR: Unable to update existing Item {item_code} for Item with Index {item_id} ('{item_name}') ({err}). Going to continue with the next supplier item.")
                        continue
                    if not currency:
                        print(f"ERROR: Item with Index {item_id} ('{item_name}') has no currency. Unable to create an Item Price.")
                        continue
                    imported_counter += 1
                    print(f"INFO: Successfully updated existing Item '{existing_item_doc.item_name}' ({existing_item_doc.name}).")
                    if imported_counter % 1000 == 0:
                        frappe.db.commit()
                    continue

            item = frappe.get_doc({
                'doctype': "Item",
                'item_code': item_code,
                'item_name': item_name[:140],
                'item_group': 'Purchasing',
                'stock_uom': stock_uom or 'Pcs',
                'pack_size': pack_size or 1,
                'pack_uom': pack_uom or 'Pcs',
                'purchase_uom': purchase_uom or stock_uom or 'Pcs',
                'is_stock_item': 1,
                'description': item_name,
                'shelf_life_in_days': shelf_life_in_days,
                'safety_stock': safety_stock or 0.0,
                'is_purchase_item': 1,
                'is_sales_item': 0,
                'material_code': material_code or None,
                'internal_note': f"Supplier Quotation ID: {supplier_quote}" if supplier_quote else None
            })
            if location and location.name:
                # Add Location location.name to Table MultiSelect storage_locations
                item.append("storage_locations", {
                    "location": location.name
                })
            if supplier_index not in supplier_mapping:
                # Search for an existing Supplier with the supplier_index as external creditor number?
                existing_suppliers = frappe.get_all("Supplier", filters={'ext_creditor_id': supplier_index}, fields=['name'])
                if len(existing_suppliers) == 1:
                    print(f"WARNING: Found no Supplier with Index {supplier_index} in the supplier mapping file, but found one Supplier {existing_suppliers[0]['name']} with the same external creditor number. Going to use this Supplier for Item with Index {item_id} ({item.item_name}).")
                    supplier_mapping[supplier_index] = existing_suppliers[0]['name']
                elif len(existing_suppliers) > 1:
                    print(f"WARNING: Found no Supplier with Index {supplier_index} in the supplier mapping file, but found {len(existing_suppliers)} Suppliers with the same external creditor number. Unable to link a Supplier on Item with Index {item_id} ({item.item_name}).")
                else:
                    print(f"WARNING: Found no Supplier with Index {supplier_index}. Unable to link a Supplier on Item with Index {item_id} ({item.item_name}).")
            if supplier_index in supplier_mapping:
                item.append("supplier_items", {
                    'supplier': supplier_mapping[supplier_index],
                    'supplier_part_no': supplier_item_id,
                    'substitute_status': ''
                })
                if account:
                    item.item_defaults = []
                    item.append("item_defaults", {
                        'company': company,
                        'expense_account': account_name,
                        'default_supplier': supplier_mapping[supplier_index]
                    })
            if purchase_uom and stock_uom and purchase_uom != stock_uom and unit_size:
                # add UOM conversion
                item.append("uoms", {
                    'uom': purchase_uom,
                    'conversion_factor': unit_size
                })
            try:
                item.insert()
            except Exception as err:
                print(f"ERROR: Unable to insert Item with Index {item_id} ('{item_name}') ({err}). Going to continue with the next supplier item.")
                continue
            imported_counter += 1

            if purchase_price:
                if currency in SUPPORTED_BUYING_CURRENCIES:
                    # add it to the Price List "Standard Buying ..."
                    price_list_name = f"Standard Buying {currency}"
                    item_price = frappe.get_doc({
                        'doctype': "Item Price",
                        'item_code': item.item_code,
                        'price_list': price_list_name,
                        'price_list_rate': purchase_price,
                        'currency': currency,
                        # 'reference': supplier_quote,       # gets deleted on insert
                        # 'reference_name': supplier_quote,  # gets deleted on insert
                        'buying': 1
                    })
                    try:
                        item_price.insert()
                    except Exception as err:
                        print(f"ERROR: Unable to insert Price List Rate for Item with Index {item_id} ('{item_name}') in Price List '{price_list_name}' ({err}).")
                else:
                    print(f"ERROR: Item with Index {item_id} ('{item_name}'): Currency '{currency}' is not supported. Going to skip the creation of an Item Price.")

            # write mapping of ERP Item ID to FM Index (Datensatznummer) to a file
            with open(output_filepath, 'a') as txt_file:
                txt_file.write(f"{item.name};{item_id}\n")
            print(f"INFO: Successfully imported Item '{item.item_name}' ({item.name}).")
            if imported_counter % 1000 == 0:
                frappe.db.commit()
        print(f"INFO: Successfully imported {imported_counter}/{total_counter} Items.")


def import_suppliers(input_filepath, output_filepath, our_company='Microsynth AG', expected_line_length=41, update_countries=False, add_ext_creditor_id=False):
    """
    Seqlab:
    bench execute microsynth.microsynth.purchasing.import_suppliers --kwargs "{'input_filepath': '/mnt/erp_share/JPe/Supplier/20241105_Lieferantenexport_Seqlab.csv', 'output_filepath': '/mnt/erp_share/JPe/2025-11-27_2_supplier_mapping_Seqlab_DEV-ERP.txt', 'our_company': 'Microsynth Seqlab GmbH'}"

    AG:
    bench execute microsynth.microsynth.purchasing.import_suppliers --kwargs "{'input_filepath': '/mnt/erp_share/Migration/Purchasing/2025-12-01_Lieferanten_Adressen_Microsynth_AG.csv', 'output_filepath': '/mnt/erp_share/Migration/Purchasing/2025-12-01_supplier_mapping_Microsynth_AG.txt', 'our_company': 'Microsynth AG'}"
    """
    country_code_mapping = {'UK': 'United Kingdom'}
    payment_terms_mapping = {
        '10': '10 days net',
        '20': '20 days net',
        '30': '30 days net'
    }
    total_counter = 0
    imported_counter = 0
    with open(input_filepath) as file:
        print(f"INFO: Parsing Suppliers from '{input_filepath}' ...")
        csv_reader = csv.reader((l.replace('\0', '') for l in file), delimiter=";")  # replace NULL bytes (throwing an error)
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != expected_line_length:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length {expected_line_length}. Going to continue.")
                continue
            total_counter += 1
            # parse values
            ext_customer_id = line[0].strip()  # remove leading and trailing whitespaces
            salutation = line[1].strip()
            first_name = line[2].strip()
            last_name = line[3].strip()
            company = line[4].strip()
            company_addition = line[5].strip()
            post_box = line[6].strip()
            address_line1 = line[7].strip()
            country_code = line[8].strip().upper()
            pincode = line[9].strip()
            city = line[10].strip()
            phone = line[11].strip() + line[12].strip()
            email = line[13].strip()
            web_url = line[14].strip()
            web_username = line[15].strip()
            web_pwd = line[16].strip()
            supplier_tax_id = line[17].strip()
            skonto = line[18].strip()  # imported as text into "Supplier Details"
            payment_days = str(line[19].strip())
            currency = line[20].strip()
            reliability = line[21].strip()  # imported as text into "Supplier Details"
            phone_note = line[22].strip()  # imported as text into "Supplier Details"
            notes = line[23].strip()  # imported as text into "Supplier Details"
            bic = line[24].strip()
            iban = line[25].strip()
            #bank_name = line[26].strip()  # do not import
            contact_person_1 = line[27].strip()
            email_1 = line[28].strip()
            notes_1 = line[29].strip()
            contact_person_2 = line[30].strip()
            email_2 = line[31].strip()
            notes_2 = line[32].strip()
            contact_person_3 = line[33].strip()
            email_3 = line[34].strip()
            notes_3 = line[35].strip()
            discount = line[36].strip()  # imported as text into "Supplier Details"
            threshold = line[37].strip()  # imported as text into "Supplier Details"
            small_qty_surcharge = line[38].strip()  # imported as text into "Supplier Details"
            transportation_costs = line[39].strip()  # imported as text into "Supplier Details"
            ext_creditor_number = line[40].strip()
            #print(f"INFO: Processing Supplier with Index {ext_creditor_number} (external creditor number) ...")

            # combine/edit some values
            if company_addition and company:
                company = f"{company} - {company_addition}"
            elif company_addition:
                company = company_addition
            company = company.replace('\n', ' ').replace('\r', '')
            details = ""
            if reliability:
                details += f"Zuverlässigkeit: {reliability}\n"
            if phone_note:
                details += f"Phone Note: {phone_note}\n"
            if notes:
                details += f"Notes: {notes}"
            if discount:
                details += f"\nKundenrabatt: {discount}"
            if skonto:
                details += f"\nSkonto: {skonto}"
            if threshold:
                details += f"\nKleinmengenzuschlag bis Bestellwert {threshold}"
            if small_qty_surcharge:
                details += f"\nKleinmengenzuschlag (Betrag): {small_qty_surcharge}"
            if transportation_costs:
                details += f"\nTransportkosten: {transportation_costs}"

            if post_box and not "Postfach" in post_box:
                post_box = f"Postfach {post_box}"
            if currency == '£':
                currency = 'GBP'

            # check some values
            if salutation:
                if salutation == 'Frau':
                    salutation = 'Ms.'
                elif salutation == 'Herr':
                    salutation = 'Mr.'
                if salutation not in ('Ms.', 'Mr.'):
                    print(f"WARNING: Salutation '{salutation}' is not in the list of allowed salutations ('Frau', 'Herr', 'Ms.', 'Mr.'), going to ignore salutation of {ext_creditor_number}.")
                    salutation = None
            if country_code not in country_code_mapping:
                countries = frappe.get_all("Country", filters={'code': country_code}, fields=['name'])
                if len(countries) == 0:
                    print(f"ERROR: Unknown country code '{country_code}', going to skip {ext_creditor_number}.")
                    continue
                elif len(countries) > 1:
                    print(f"ERROR: Found the following {len(countries)} Countries for country code '{country_code}' in the ERP, going to skip {ext_creditor_number}: {countries}")
                    continue
                else:
                    country = countries[0]['name']
                    country_code_mapping[country_code] = country
            if payment_days not in payment_terms_mapping:
                print(f"ERROR: There exists no Payment Terms Template for '{payment_days}', going to skip {ext_creditor_number}.")
                continue
            if len(address_line1) > 140:
                print(f"ERROR: Column 'Strasse' has {len(address_line1)} > 140 characters, going to skip {ext_creditor_number}.")
                continue
            if not company:
                print(f"ERROR: Column 'Firma' is mandatory, going to skip {ext_creditor_number}.")
                continue
            if currency not in SUPPORTED_BUYING_CURRENCIES:
                print(f"WARNING: There is no Standard Buying Price List in Currency '{currency}'. Not going to set a default Price List for {ext_creditor_number}.")
            existing_suppliers = frappe.get_all("Supplier", filters=[['supplier_name', '=', company]], fields=['name', 'ext_creditor_id'])
            if existing_suppliers and (not (update_countries or add_ext_creditor_id)) and len(existing_suppliers) > 0:
                # TODO: Try to update existing Supplier?
                print(f"ERROR: There exists already {len(existing_suppliers)} Supplier {','.join(s['name'] for s in existing_suppliers)} with the Supplier Name '{company}' and it has the External Creditor ID {','.join((s['ext_creditor_id'] or 'None') for s in existing_suppliers)}. Going to skip {ext_creditor_number}.")
                if len(existing_suppliers) == 1:
                    # write mapping of existing ERP Supplier ID to FM Index to a file
                    with open(output_filepath, 'a') as txt_file:
                        txt_file.write(f"{existing_suppliers[0]['name']};{ext_creditor_number}\n")
                continue

            if add_ext_creditor_id:
                suppliers = frappe.get_all("Supplier", filters=[['supplier_name', '=', company]], fields=['name'])
                if len(suppliers) != 1:
                    print(f"ERROR: Found {len(suppliers)} Suppliers with Supplier Name '{company}', going to skip {ext_creditor_number}.")
                    continue
                supplier_doc = frappe.get_doc("Supplier", suppliers[0]['name'])
                if supplier_doc.ext_creditor_id and supplier_doc.ext_creditor_id != ext_creditor_number:
                    print(f"ERROR: Supplier {supplier_doc.name} has External Creditor ID {supplier_doc.ext_creditor_id}, but should now be {ext_creditor_number}. Going to skip.")
                    continue
                elif supplier_doc.ext_creditor_id and supplier_doc.ext_creditor_id == ext_creditor_number:
                    print(f"ERROR: Supplier {supplier_doc.name} already has External Creditor ID {supplier_doc.ext_creditor_id}. Going to skip.")
                    continue
                supplier_doc.ext_creditor_id = ext_creditor_number
                supplier_doc.save()
                print(f"INFO: Supplier {supplier_doc.name}: Added External Creditor ID {ext_creditor_number}.")
                continue

            if update_countries:
                suppliers = frappe.get_all("Supplier", filters=[['supplier_name', '=', company]], fields=['name'])
                if len(suppliers) != 1:
                    print(f"ERROR: Found {len(suppliers)} with Supplier Name '{company}', going to skip {ext_creditor_number}.")
                    continue
                supplier_doc = frappe.get_doc("Supplier", suppliers[0]['name'])
                old_country = supplier_doc.country
                supplier_doc.country = country_code_mapping[country_code]
                supplier_doc.save()
                print(f"INFO: Supplier {supplier_doc.name} (Index {ext_creditor_number}): Changed country from {old_country} to {supplier_doc.country}.")
                continue

            if not web_url.startswith('http'):
                web_url = f'https://{web_url}'

            new_supplier = frappe.get_doc({
                'doctype': 'Supplier',
                'supplier_name': company,
                'supplier_group': 'All Supplier Groups',  # TODO?
                'website': web_url,
                'tax_id': supplier_tax_id,
                'default_currency': currency,
                'default_price_list': f'Standard Buying {currency}' if currency in SUPPORTED_BUYING_CURRENCIES else None,
                'payment_terms': payment_terms_mapping[payment_days],
                'bic': bic,
                'iban': iban,
                'supplier_details': details,
                'country': country_code_mapping[country_code]
            })
            new_supplier.insert()
            new_supplier.append("supplier_shops", {
                'company': our_company,
                'webshop_url': web_url,
                'customer_id': ext_customer_id,
                'username': web_username,
                'password': web_pwd
            })
            imported_counter += 1

            # write mapping of ERP Supplier ID to FM Index to a file
            with open(output_filepath, 'a') as txt_file:
                txt_file.write(f"{new_supplier.name};{ext_creditor_number}\n")

            if (address_line1 or post_box) and city and country_code and country_code in country_code_mapping:
                address_title = f"{company} - {address_line1 or post_box}"
                if len(address_title) > 100:
                    print(f"ERROR: The Address Title '{address_title}' is too long, unable to create any Address or Contact for {ext_creditor_number}. Please shorten 'Strasse' or 'Firma' so that they sum up to less than 98 characters.")
                    continue
                new_address = frappe.get_doc({
                    'doctype': 'Address',
                    'address_title': address_title,
                    'is_primary_address': 1,
                    'address_type': 'Billing',
                    'address_line1': address_line1 or post_box,
                    'country': country_code_mapping[country_code],
                    'pincode': pincode,
                    'city': city
                })
                try:
                    new_address.insert()
                except Exception as err:
                    print(f"ERROR: Unable to insert an Address for Supplier with Index {ext_creditor_number}, skipping: {err}")
                else:
                    new_address.append("links", {
                        'link_doctype': 'Supplier',
                        'link_name': new_supplier.name
                    })
                    new_address.save()
                new_supplier.save()  # necessary to trigger set_default_payable_accounts (if country is Austria)
            elif city or pincode or address_line1 or post_box:
                print(f"WARNING: Ort, PLZ, Strasse or Postfach given, but missing required information (Land and Ort and Strasse or Postfach) to create an address for Supplier with Index {ext_creditor_number}.")

            if first_name or last_name or phone or email:
                if not (first_name or last_name or company):
                    print(f"WARNING: Got no first name, no second name and no company for Supplier with Index {ext_creditor_number}. Unable to import a Contact, going to continue.")
                    continue
                new_contact = frappe.get_doc({
                    'doctype': 'Contact',
                    'first_name': first_name or last_name or company,
                    'last_name': last_name if first_name else None,
                    'salutation': salutation
                })
                try:
                    new_contact.insert()
                except Exception as err:
                    print(f"ERROR: Unable to insert a Contact for Supplier with Index {ext_creditor_number}, skipping: {err}")
                else:
                    new_contact.append("links", {
                        'link_doctype': 'Supplier',
                        'link_name': new_supplier.name
                    })
                    if phone:
                        new_contact.append("phone_nos", {
                            'phone': phone,
                            'is_primary_phone': 1
                        })
                    if email:
                        new_contact.append("email_ids", {
                            'email_id': email,
                            'is_primary': 1
                        })
                    new_contact.save()

            create_and_fill_contact(new_supplier.name, 1, contact_person_1, email_1, notes_1, ext_creditor_number)
            create_and_fill_contact(new_supplier.name, 2, contact_person_2, email_2, notes_2, ext_creditor_number)
            create_and_fill_contact(new_supplier.name, 3, contact_person_3, email_3, notes_3, ext_creditor_number)
            print(f"INFO: Successfully imported Supplier '{new_supplier.supplier_name}' ({new_supplier.name}).")
        print(f"INFO: Successfully imported {imported_counter}/{total_counter} Suppliers.")


def create_and_fill_contact(supplier_id, idx, first_name, email, notes, ext_creditor_number, last_name=None):
    if first_name:
        if last_name:
            new_contact = frappe.get_doc({
                'doctype': 'Contact',
                'first_name': first_name,
                'last_name': last_name
            })
        else:
            new_contact = frappe.get_doc({
                'doctype': 'Contact',
                'first_name': first_name
            })
        new_contact.append("links", {
            'link_doctype': 'Supplier',
            'link_name': supplier_id
        })
        if email:
            new_contact.append("email_ids", {
                'email_id': email,
                'is_primary': 1
            })
        try:
            new_contact.insert()
        except Exception as err:
            print(f"ERROR: Got the following error while trying to insert 'Ansprechpartner {idx}' of Supplier with Index {ext_creditor_number}: {err}")
            return
        if notes:
            if not frappe.db.exists("Contact", new_contact.name):
                frappe.throw(f"Contact '{new_contact.name}' does not exist.")
            new_comment = frappe.get_doc({
                'doctype': 'Comment',
                'comment_type': "Comment",
                'subject': new_contact.name,
                'content': notes,
                'reference_doctype': "Contact",
                'status': "Linked",
                'reference_name': new_contact.name
            })
            new_comment.insert(ignore_permissions=True)
    elif email:
        print(f"WARNING: Got the Email {idx} '{email}' for Supplier with Index {ext_creditor_number}, but no corresponding Contact name ('Ansprechpartner {idx}' required). Unable to create a Contact.")
    elif notes:
        print(f"WARNING: Got the Notes {idx} '{notes}' for Supplier with Index {ext_creditor_number}, but no corresponding Contact name ('Ansprechpartner {idx}' required). Unable to create a Contact.")


def validate_purchase_invoice(doc, event):
    validate_unique_bill_no(doc)
    return


def validate_unique_bill_no(doc):
    if type(doc) == str:
        doc = json.load(doc)

    # validate unique exstance of bill_no
    if doc.get("bill_no") and doc.get('supplier'):
        same_bill_nos = frappe.get_all("Purchase Invoice",
            filters=[
                ['supplier', '=', doc.get('supplier')],
                ['bill_no', '=', doc.get('bill_no')],
                ['docstatus', '<', 2]
            ],
            fields=['name']
        )
        for pinv in same_bill_nos:
            if pinv['name'] != doc.get('name'):
                frappe.throw("The supplier invoice number '{0}' is already recorded in {1}.<br><br>No changes were saved.".format(doc.get("bill_no"), pinv['name']) )
    return


@frappe.whitelist(methods=["POST"])
def supplier_change_fetches(supplier_id, company):
    """
    bench execute microsynth.microsynth.purchasing.supplier_change_fetches --kwargs "{'supplier_id': 'S-00003', 'company': 'Microsynth AG'}"
    """
    supplier_doc = frappe.get_doc("Supplier", supplier_id)
    expense_account = ""
    cost_center = ""
    if supplier_doc.default_item:
        item_doc = frappe.get_doc("Item", supplier_doc.default_item)
        for item_default in item_doc.item_defaults:
            if item_default.company == company:
                expense_account = item_default.expense_account
                cost_center = item_default.buying_cost_center or frappe.get_value("Company", company, "cost_center")
                break
    default_tax_template = ""
    for row in supplier_doc.accounts:
        if row.company == company:
            default_tax_template = row.default_tax_template
            break
    if (not default_tax_template) and company:
        # fetch company specific default Purchase Taxes and Charges Template
        tax_templates = frappe.get_all("Purchase Taxes and Charges Template", filters={'company': company, 'is_default': 1}, fields=['name'])
        if len(tax_templates) == 1:
            default_tax_template = tax_templates[0]['name']
        else:
            frappe.log_error(message=f"There are {len(tax_templates)} default Purchase Taxes and Charges Templates for Company {company}.", title="purchasing.supplier_change_fetches")
    return {'taxes_and_charges': default_tax_template,
            'payment_terms_template': supplier_doc.payment_terms,
            'default_item_code': supplier_doc.default_item,
            'default_item_name': supplier_doc.item_name,
            'expense_account': expense_account,
            'cost_center': cost_center,
            'default_approver': supplier_doc.default_approver}


@frappe.whitelist(methods=["POST"])
def decrypt_access_password(cdn):
    """
    Decrypt access password
    """
    
    # check access permission: only provide decrypted password if the session has access to the document (note: API available)
    supplier = frappe.get_value("Supplier Shop", cdn, 'parent')
    if not frappe.has_permission('Supplier', 'read', supplier):
        frappe.throw( _("Not permitted"), frappe.PermissionError)
        
    password = get_decrypted_password("Supplier Shop", cdn, "password", False)
    if not password:
        return {'password': password, 'warning': "Please set a password and save the Supplier before using the button 'Copy password'."}
    strength = test_password_strength(new_password=password)
    if 'microsynth' in password.lower() or not strength['feedback']['password_policy_validation_passed']:
        return {'password': password, 'warning': f"The password does not match our security policy. Please change it to a strong password. Please do not use the company name inside the password. {strength['feedback']['warning'] or ''}"}
    else:
        return {'password': password, 'warning': None}


@frappe.whitelist(methods=["POST"])
def check_supplier_shop_password(password):
    """
    bench execute microsynth.microsynth.purchasing.check_supplier_shop_password --kwargs "{'new_password': 'microsynth-1'}"
    """
    # check strength
    strength = test_password_strength(new_password=password)
    if 'microsynth' in password.lower() or not strength['feedback']['password_policy_validation_passed']:
        return {'error': _("The new password does not match the security policy. Please try again with a strong password. Please do not use the company name inside the password.") + " " + (strength['feedback']['warning'] or "")}
    else:
        return {'success': True}


def mark_purchase_invoice_as_proposed(purchase_invoice):
    """
    bench execute microsynth.microsynth.purchasing.mark_purchase_invoice_as_proposed --kwargs "{'purchase_invoice':'PI-2601134'}"
    """
    pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
    pi.is_proposed = True
    pi.save()
    print(f"Set {pi.name} to 'is proposed'")


def mark_purchase_invoices_as_proposed(payment_proposal_id):
    """
    bench execute microsynth.microsynth.purchasing.mark_purchase_invoices_as_proposed --kwargs "{'payment_proposal_id':'e9b1a13027'}"
    """
    payment_proposal = frappe.get_doc("Payment Proposal", payment_proposal_id)
    for i in payment_proposal.purchase_invoices:
        mark_purchase_invoice_as_proposed(i.purchase_invoice)


def mark_purchase_invoices_of_payment_propsals_as_proposed(payment_proposal_ids):
    """
    bench execute microsynth.microsynth.purchasing.mark_purchase_invoices_of_payment_propsals_as_proposed --kwargs "{'payment_proposal_ids':['e9b1a13027', 'e9b1a13027']}"
    """
    for pp_id in payment_proposal_ids:
        print(f"Process Payment Proposal {pp_id}")
        mark_purchase_invoices_as_proposed(pp_id)


@frappe.whitelist(methods=["POST"])
def get_set_batch_items(purchase_receipt):
    purchase_receipt_doc = frappe.get_doc("Purchase Receipt", purchase_receipt)
    batch_items = []
    warnings = []
    for item in purchase_receipt_doc.items:
        if item.item_code == "P020000":  # skip inbound freight item
            continue
        item_doc = frappe.get_doc("Item", item.item_code)
        batch_no = item.batch_no
        success = True
        if not item_doc.has_batch_no:
            try:
                item_doc.has_batch_no = 1
                item_doc.save()
            except Exception as err:
                warnings.append(f"Unable to set 'Has Batch No' on Item {item.item_code}: {err}")
                success = False
        elif item_doc.has_batch_no and item_doc.batch_type == "Generic":
            batch_no = f"[NA]-{item.item_code}"
        if success:
            batch_items.append({
                "idx": item.idx,
                "item_code": item.item_code,
                "item_name": item.item_name,
                "supplier_part_no": item.supplier_part_no,
                "qty": item.qty,
                "batch_id": batch_no,
                "batch_expiry": ""
            })
    return batch_items, warnings


@frappe.whitelist(methods=["POST"])
def create_batches_and_assign(purchase_receipt, batch_data):
    batch_data = json.loads(batch_data) if isinstance(batch_data, str) else batch_data
    purchase_receipt_doc = frappe.get_doc("Purchase Receipt", purchase_receipt)

    for row in batch_data:
        batch_no = row.get('batch_id').strip() if row.get('batch_id') else None
        if not batch_no:
            frappe.throw(f"Missing Batch ID in row {row['idx']}. Please provide a Batch ID and try again.")
        item_code = row['item_code']
        # Check if Batch with batch_no already exists for item_code, if yes use it, if not create and use it
        existing_batch_nos = frappe.db.get_all(
                "Batch",
                filters={"batch_id": batch_no, "item": item_code},
                fields=["name"]
            )
        if len(existing_batch_nos) > 1:
            frappe.throw(f"Found {len(existing_batch_nos)} Batches with batch ID '{batch_no}' for Item '{item_code}'. Batch IDs must be unique per Item. Please check your data and try again.")
        existing_batch_no = existing_batch_nos[0]['name'] if len(existing_batch_nos) == 1 else None

        if batch_no and not existing_batch_no:
            batch = frappe.new_doc("Batch")
            batch.batch_id = batch_no
            batch.item = item_code
            if row.get('batch_expiry'):
                batch.expiry_date = row['batch_expiry']
            batch.insert()
            existing_batch_no = batch.name

        for item in purchase_receipt_doc.items:
            if str(item.idx) == str(row['idx']):
                item.batch_no = existing_batch_no

    purchase_receipt_doc.save()


def import_supplier_prices(price_list_name, currency, column_assignment, input_filepath, expected_line_length=4, create_new_items=False, supplier_id=None, dry_run=True, verbose=False):
    """
    Import supplier prices from a CSV file into a specified price list.
    min_qty is optional and defaults to 1 if not provided.
    If create_new_items is set to True, new Items will be created for supplier part numbers that do not exist yet in the ERP.
    The column_assignment parameter expects a JSON string with the column index for supplier_part_no, item_name, rate and optionally min_qty.

    bench execute microsynth.microsynth.purchasing.import_supplier_prices --kwargs "{'price_list_name': 'Standard Buying EUR', 'currency': 'EUR', 'column_assignment': {'supplier_part_no': 1, 'item_name': 1, 'rate': 4, 'min_qty': 3}, 'input_filepath': '/mnt/erp_share/JPe/2026-02-01_Azenta_Sonderpreise.csv', 'expected_line_length': 5, 'create_new_items': False, 'supplier_id': 'S-01502', 'dry_run': True}"
    """
    if type(column_assignment) == str:
        column_assignment = json.loads(column_assignment)
    if not 'supplier_part_no' in column_assignment or not 'rate' in column_assignment:
        print("ERROR: Please provide the column index of supplier_part_no and rate in the column_assignment.")
        return
    if not frappe.db.exists('Price List', price_list_name):
        if dry_run:
            print(f"INFO: Would create enabled Buying Price List '{price_list_name}' with Currency {currency}.")
        else:
            price_list_doc = frappe.get_doc({
                'doctype': 'Price List',
                'price_list_name': price_list_name,
                'buying': 1,
                'selling': 0,
                'enabled': 1,
                'currency': currency
            }).insert()
            print(f"INFO: Created enabled Buying Price List '{price_list_doc.name}' with Currency {currency}.")
    else:
        print(f"Price List '{price_list_name}' already exists. Going to extend it.")
    with open(input_filepath) as file:
        print(f"INFO: Parsing Supplier prices from '{input_filepath}' ...")
        csv_reader = csv.reader(file, delimiter=";")
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != expected_line_length:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length {expected_line_length}. Going to continue.")
                continue
            supplier_part_no = line[int(column_assignment.get('supplier_part_no'))].strip()
            item_name = line[int(column_assignment.get('item_name'))].strip()
            rate = float(line[int(column_assignment.get('rate'))].strip().replace('’', ''))
            min_qty = int(line[int(column_assignment.get('min_qty'))].strip()) if 'min_qty' in column_assignment else 1
            # try to find Item according to Supplier Part Number
            item_codes = frappe.get_all(
                "Item Supplier",
                filters={"supplier": supplier_id, "supplier_part_no": supplier_part_no} if supplier_id else {"supplier_part_no": supplier_part_no},
                fields=["parent"],  # 'parent' is the Item code
                distinct=True
            )
            # Extract the item codes from result
            item_code_list = [row["parent"] for row in item_codes]
            if len(item_code_list) == 0:
                if create_new_items:
                    if not dry_run:
                        item = frappe.get_doc({
                            'doctype': 'Item',
                            'item_code': get_next_purchasing_item_id(),
                            'item_name': item_name[:140],
                            'item_group': 'Purchasing',
                            'stock_uom': 'Pcs',
                            'is_stock_item': 1,
                            'description': item_name,
                            'is_purchase_item': 1,
                            'is_sales_item': 0,
                        })
                        if supplier_id:
                            item.append('supplier_items', {
                                'supplier': supplier_id,
                                'supplier_part_no': supplier_part_no,
                                'substitute_status': ''
                            })
                        item.insert()
                        item_code = item.item_code
                        print(f"INFO: Created the new Item {item_code} for the given Supplier Part Number '{supplier_part_no}' ({item_name[:140]})")
                    else:
                        print(f"INFO: Would create a new Item for the given Supplier Part Number '{supplier_part_no}' ({item_name[:140]})")
                else:
                    if verbose:
                        print(f"ERROR: Found no Item for the given Supplier Part Number '{supplier_part_no}' and {create_new_items=}. Going to continue.")
                    continue
            elif len(item_code_list) > 1:
                print(f"ERROR: Found the following {len(item_code_list)} Items for the given Supplier Part Number '{supplier_part_no}': {item_code_list}. Going to continue.")
                continue
            elif len(item_code_list) == 1:
                item_code = item_code_list[0]
            # check if Item Price already exists
            existing_item_prices = frappe.get_all(
                "Item Price",
                filters={
                    "item_code": item_code,
                    "price_list": price_list_name,
                    "min_qty": min_qty,
                    "currency": currency
                },
                fields=["name", "price_list_rate"]
            )
            if len(existing_item_prices) == 0:
                if dry_run:
                    print(f"INFO: Would create an Item Price with the following properties for Supplier Part Number {supplier_part_no}: {item_code=}, {price_list_name=}, {min_qty=}, {rate=}, {currency=}")
                else:
                    item_price_doc = frappe.get_doc({
                        'doctype': 'Item Price',
                        'item_code': item_code,
                        'min_qty': min_qty,
                        'price_list': price_list_name,
                        'buying': 0,
                        'selling': 1,
                        'currency': currency,
                        'price_list_rate': rate
                    })
                    item_price_doc.insert()
                    print(f"INFO: Created Item Price {item_price_doc.name} with the following properties: {item_code=}, {price_list_name=}, {min_qty=}, {rate=}, {currency=}")
            elif len(existing_item_prices) == 1 and abs(existing_item_prices[0]['price_list_rate'] - rate) > 0.01:
                if dry_run:
                    print(f"INFO: Would update existing Item Price {existing_item_prices[0]['name']} for {item_code} with Supplier Part Number {supplier_part_no} on Price List {price_list_name} from {existing_item_prices[0]['price_list_rate']} to new Rate {rate} {currency}.")
                else:
                    item_price_doc = frappe.get_doc("Item Price", existing_item_prices[0]['name'])
                    item_price_doc.price_list_rate = rate
                    item_price_doc.save()
                    print(f"INFO: Updated existing Item Price {item_price_doc.name} for {item_code} with Supplier Part Number {supplier_part_no} on Price List {price_list_name} from {existing_item_prices[0]['price_list_rate']} to new Rate {rate} {currency}.")
            elif len(existing_item_prices) == 1:
                print(f"INFO: Item Price {existing_item_prices[0]['name']} for {item_code} with Supplier Part Number {supplier_part_no} on Price List {price_list_name} already has the correct Rate {rate} {currency}. Going to continue.")
            else:
                print(f"ERROR: Found the following {len(existing_item_prices)} Item Prices for Item '{item_code}' with Supplier Part Number {supplier_part_no} in Price List '{price_list_name}': {', '.join(ip['name'] for ip in existing_item_prices)}. Going to continue.")
                continue
    print("INFO: Finished processing supplier prices.")


def get_customer_id_from_supplier(supplier_id, company):
    """
    bench execute microsynth.microsynth.purchasing.get_customer_id_from_supplier --kwargs "{'supplier_id': 'S-00631', 'company': 'Microsynth Seqlab GmbH'}"
    """
    supplier_doc = frappe.get_doc("Supplier", supplier_id)

    for shop in supplier_doc.supplier_shops:
        if shop.company == company:
            return shop.customer_id
    return None


def payment_proposal_after_insert(payment_proposal, event):
    update_required = False
    for p in payment_proposal.purchase_invoices:

        if p.grand_total != p.amount:
            query = """
                SELECT `reference_type`, `reference_name`
                FROM `tabPurchase Invoice Advance`
                WHERE `parent` = %(purchase_invoice)s
                AND `reference_type` = "Journal Entry"
                """
            advances = frappe.db.sql(query, { "purchase_invoice": p.purchase_invoice }, as_dict=True)

            if len(advances) > 0:
                for a in advances:
                    jv_query = """
                        SELECT
                            `tabJournal Entry Account`.`reference_name`,
                            `tabPurchase Invoice`.`bill_no`
                        FROM `tabJournal Entry Account`
                        LEFT JOIN `tabPurchase Invoice` ON `tabPurchase Invoice`.`name` = `tabJournal Entry Account`.`reference_name`
                        WHERE `tabJournal Entry Account`.`parent` = %(journal_entry)s
                        AND `tabJournal Entry Account`.`reference_name` <> %(purchase_invoice)s
                        AND `tabJournal Entry Account`.`reference_type` = "Purchase Invoice"
                        """
                    references = frappe.db.sql(jv_query, {"journal_entry": a.get('reference_name'), "purchase_invoice": p.purchase_invoice}, as_dict=True)
                    if len(references) > 0:
                        p.external_reference = p.external_reference + "," + ",".join( [r.get("bill_no") for r in (references or []) ] )
                        update_required = True

    if update_required:
        payment_proposal.save()


@frappe.whitelist(methods=["POST"])
def has_available_advances(purchase_invoice_id):
    """
    Returns true if there are advances available for the given Purchase Invoice ID or the given Purchase Invoice ID is an advance itself.

    bench execute microsynth.microsynth.purchasing.has_available_advances --kwargs "{'purchase_invoice_id': 'PI-2500770'}"
    """
    try:
        pi = frappe.get_doc("Purchase Invoice", purchase_invoice_id)

        advances = pi.get_advance_entries()

        return len(advances) > 0

    except Exception as err:
        frappe.log_error(message=f"{err}\n\n{frappe.get_traceback()}", title="purchasing.has_available_advances")
        return False


@frappe.whitelist(methods=["POST"])
def get_purchasing_items(item_name_part=None, material_code=None, supplier_name=None, supplier_part_no=None, company=None):
    """
    bench execute microsynth.microsynth.purchasing.get_purchasing_items --kwargs "{'supplier_part_no': '78205.10', 'company': 'Microsynth AG'}"
    """
    # List to build WHERE clause conditions
    filters = []
    values = {'company': company}

    # Filter: partial match on item_name
    if item_name_part:
        filters.append('`tabItem`.`item_name` LIKE %(item_name_part)s')
        values['item_name_part'] = f'%{item_name_part}%'

    # Filter: partial match on material_code
    if material_code:
        filters.append('`tabItem`.`material_code` LIKE %(material_code)s')
        values['material_code'] = f'%{material_code}%'

    # Filter: partial match on supplier_name
    if supplier_name:
        filters.append('`tabSupplier`.`supplier_name` LIKE %(supplier_name)s')
        values['supplier_name'] = f'%{supplier_name}%'

    # Filter: partial match on supplier_part_no
    if supplier_part_no:
        supplier_part_no = supplier_part_no.strip()
        filters.append('`tabItem Supplier`.`supplier_part_no` LIKE %(supplier_part_no)s')
        values['supplier_part_no'] = f'%{supplier_part_no}%'

    # Only include active items from 'Purchasing' item group
    filters.append('`tabItem`.`item_group` = "Purchasing"')
    filters.append('`tabItem`.`disabled` = 0')

    # Combine all WHERE conditions
    where_clause = ' AND '.join(filters)

    # SQL query joins Item with Supplier and Item Supplier tables
    # Aggregates supplier data per item (MIN used to get the first entry per group)
    query = f"""
        SELECT DISTINCT
            `tabItem`.`name`,
            `tabItem`.`item_name`,
            `tabItem`.`pack_size`,
            `tabItem`.`pack_uom`,
            `tabItem`.`stock_uom`,
            `tabItem`.`purchase_uom`,
            `tabItem`.`lead_time_days`,
            ROUND(`tabItem`.`last_purchase_rate`, 2) AS `last_purchase_rate`,
            CASE
                WHEN `tabItem`.`stock_uom` IS NOT NULL
                    AND `tabItem`.`purchase_uom` IS NOT NULL
                    AND `tabItem`.`stock_uom` <> `tabItem`.`purchase_uom`
                THEN (
                    SELECT `tabUOM Conversion Detail`.`conversion_factor`
                    FROM `tabUOM Conversion Detail`
                    WHERE
                        `tabUOM Conversion Detail`.`parent` = `tabItem`.`name`
                        AND `tabUOM Conversion Detail`.`uom` = `tabItem`.`purchase_uom`
                    LIMIT 1
                )
                ELSE 1
            END AS `conversion_factor`,
            `tabItem`.`material_code`,
            `tabItem Supplier`.`supplier` AS `supplier`,
            `tabSupplier`.`supplier_name` AS `supplier_name`,
            CASE
                WHEN %(company)s IS NOT NULL AND EXISTS (
                    SELECT 1
                    FROM `tabItem Default` d
                    WHERE
                        d.parent = `tabItem`.`name`
                        AND d.default_supplier = `tabItem Supplier`.`supplier`
                        AND (d.company = %(company)s OR d.company IS NULL)
                )
                THEN 1
                ELSE 0
            END AS `is_default_supplier_for_company`,
            `tabItem Supplier`.`supplier_part_no` AS `supplier_part_no`,
            `tabItem Supplier`.`substitute_status` AS `substitute_status`,
            last_po.`last_order_date` AS `last_order_date`
        FROM `tabItem`
        LEFT JOIN `tabItem Supplier` ON `tabItem Supplier`.`parent` = `tabItem`.`name`
        LEFT JOIN `tabSupplier` ON `tabSupplier`.`name` = `tabItem Supplier`.`supplier`
        LEFT JOIN (
            SELECT
                poi.item_code,
                MAX(po.transaction_date) AS `last_order_date`
            FROM `tabPurchase Order Item` poi
            INNER JOIN `tabPurchase Order` po
                ON po.name = poi.parent
            WHERE po.docstatus = 1
            GROUP BY poi.item_code
        ) last_po
            ON last_po.item_code = `tabItem`.`name`
        WHERE {where_clause}
        ORDER BY `is_default_supplier_for_company` DESC, `tabItem`.`name` ASC, `tabItem Supplier`.`supplier` ASC
        LIMIT 10
    """
    items = frappe.db.sql(query, values, as_dict=True)
    return items


def send_material_request_owner_emails(doc, event=None):
    """
    Send emails to each Material Request owner listing items received on this Purchase Receipt.
    Priority for effective owner:
      1. Material Request.requested_by
      2. Item Request.owner
      3. Material Request.owner
    """
    owner_map = {}

    # Collect unique material requests from items
    material_requests = list({item.material_request for item in doc.items if item.material_request})
    if not material_requests:
        return

    # Fetch Material Requests and their requested_by + owner
    mr_owners = frappe.get_all('Material Request',
        filters={'name': ['in', material_requests]},
        fields=['name', 'requested_by', 'owner'])
    mr_owner_map = {mr.name: {'requested_by': mr.requested_by, 'owner': mr.owner} for mr in mr_owners}

    # Fetch Item Requests linked to those Material Requests
    item_requests = frappe.get_all('Item Request',
        filters={'material_request': ['in', material_requests]},
        fields=['material_request', 'owner'])

    # Build Item Request owner map: Material Request → Item Request Owner
    item_request_owner_map = {ir.material_request: ir.owner for ir in item_requests}

    # Determine effective owner using priority: requested_by → Item Request.owner → MR.owner
    effective_owner_map = {}
    for mr in material_requests:
        mr_info = mr_owner_map.get(mr, {})
        requested_by = mr_info.get('requested_by')
        mr_owner = mr_info.get('owner')
        item_request_owner = item_request_owner_map.get(mr)
        # Priority: requested_by > item_request_owner > mr_owner
        effective_owner_map[mr] = requested_by or item_request_owner or mr_owner

    # Group items by effective owner
    for item in doc.items:
        mr = item.material_request
        if not mr:
            continue
        owner = effective_owner_map.get(mr)
        if not owner:
            continue
        if owner not in owner_map:
            owner_map[owner] = []
        owner_map[owner].append(item)

    # Send email to each effective owner
    for mr_owner, items in owner_map.items():
        if doc.owner == mr_owner:
            # Skip sending email to the owner of the Purchase Receipt
            continue
        user = frappe.get_doc("User", mr_owner)
        email = user.email or mr_owner
        subject = f"Items Received for Your Request(s) - Purchase Receipt {doc.name}"
        message = f"<p>Dear {user.full_name or mr_owner},</p>"
        message += f"<p>The following items from your Item or Material Request(s) have been received in Purchase Receipt <a href='{get_url_to_form('Purchase Receipt', doc.name)}'>{doc.name}</a>:</p><ul>"
        for i in items:
            message += f"<li><b>{i.item_name or '-'}</b> ({i.item_code or '-'}) - Quantity: {i.qty}</li>"
        message += "</ul><p>Best regards,<br>Your ERP System</p>"

        # Send email
        make(
            recipients=[email],
            sender=frappe.session.user,
            subject=subject,
            content=message,
            send_email=True
        )


def validate_supplier_orderable(item_code, supplier):
    """Prevent ordering discontinued or blocked Item/Supplier combinations."""
    if not item_code or not supplier:
        return
    supplier_rows = frappe.get_all(
        "Item Supplier",
        filters={"parent": item_code, "parenttype": "Item", "supplier": supplier},
        fields=["substitute_status"]
    )
    for row in supplier_rows:
        substitute_status = row.get("substitute_status")
        if substitute_status in ("Discontinued", "Blocked"):
            frappe.throw(
                _(f"Item {item_code} cannot be ordered from Supplier {supplier}: Substitute Status is {substitute_status}. Please select another supplier or contact the Purchasing department."),
                _("Ordering not allowed")
            )


def validate_purchasing_substitute_status(doc, event=None):
    """Apply the ordering restriction to requests and orders, including direct edits."""
    if doc.doctype == "Material Request" and doc.material_request_type != "Purchase":
        return
    for row in doc.items:
        supplier = doc.supplier if doc.doctype == "Purchase Order" else row.get("supplier")
        validate_supplier_orderable(row.item_code, supplier)


def validate_purchase_order(doc, event=None):
    validate_purchasing_substitute_status(doc)


def validate_material_request(doc, event=None):
    validate_purchasing_substitute_status(doc)


@frappe.whitelist(methods=["POST"])
def create_material_request(item_code, qty, schedule_date, company, item_name=None, rate=0, currency=None, comment=None, supplier=None, requested_by=None):
    if not (item_code and qty and schedule_date and company):
        frappe.throw("Required parameters missing")
    mr = frappe.new_doc("Material Request")
    mr.material_request_type = "Purchase"
    mr.transaction_date = today()
    mr.schedule_date = schedule_date
    mr.company = company
    mr.comment = comment
    mr.requested_by = requested_by
    if not supplier:
        # get default supplier from Item and its default currency
        supplier_currency = None
        item_doc = frappe.get_doc("Item", item_code)
        if len(item_doc.supplier_items) == 1:
            entry = item_doc.supplier_items[0]
            supplier = entry.supplier
            supplier_currency = frappe.get_value("Supplier", supplier, "default_currency")
        elif len(item_doc.supplier_items) > 1:
            for entry in item_doc.supplier_items:
                if not entry.substitute_status or (entry.substitute_status and entry.substitute_status == "Verified"):
                    supplier = entry.supplier
                    supplier_currency = frappe.get_value("Supplier", supplier, "default_currency")
                    break
            if not supplier:
                entry = next((row for row in item_doc.supplier_items
                              if row.substitute_status not in ("Discontinued", "Blocked")),
                             item_doc.supplier_items[0])
                supplier = entry.supplier
                supplier_currency = frappe.get_value("Supplier", supplier, "default_currency")
                frappe.log_error(message=f"Item {item_code} has multiple suppliers but none marked as 'Verified' or without a status. Using supplier {supplier}.", title="purchasing.create_material_request")
        else:
            frappe.throw(f"Item {item_code} is not assigned to any Supplier, unable to create a Material Request. Please contact the purchasing department.")
    else:
        supplier_currency = frappe.get_value("Supplier", supplier, "default_currency")

    validate_supplier_orderable(item_code, supplier)

    if (not currency or not rate) and supplier_currency:
        currency = supplier_currency
    elif supplier and supplier_currency and currency and supplier_currency != currency:
        frappe.throw(f"Currency mismatch: Item {item_code} belongs to Supplier {supplier} with currency {supplier_currency} and cannot be purchased in currency {currency}.")
    elif not currency:
        currency = frappe.get_value("Company", company, "default_currency")

    if not rate:
        supplier_doc = frappe.get_doc("Supplier", supplier)
        item_doc = frappe.get_doc("Item", item_code)
        requested_uom = item_doc.purchase_uom or item_doc.stock_uom
        quotation_selection = select_quotation_for_item(
            item_code=item_code,
            consolidated_total_qty=flt(qty),
            supplier_doc=supplier_doc,
            currency=currency,
            today_date=getdate(today()),
            original_rate=0,
            company=company,
            requested_uom=requested_uom
        )
        rate = flt(quotation_selection.get("rate") or 0)

    mr.append("items", {
        "item_code": item_code,
        "item_name": item_name,
        "supplier": supplier,
        "qty": qty,
        "schedule_date": schedule_date,
        "rate": rate,
        "item_request_currency": currency
    })
    mr.insert()
    mr.submit()
    return mr.name


def _get_first_verified_supplier(item_code):
    suppliers = frappe.get_all(
        "Item Supplier",
        filters={
            "parent": item_code,
            "parenttype": "Item",
            "substitute_status": "Verified"
        },
        fields=["supplier", "idx"],
        order_by="idx ASC"
    )
    for row in suppliers:
        if row.get("supplier"):
            return row.get("supplier")
    return None


def _build_stock_overview_material_request_comment(row, qty):
    stock_uom = row.get("stock_uom") or "stock units"

    def format_qty(value):
        quantity = flt(value)
        return str(int(quantity)) if quantity.is_integer() else str(quantity)

    stock_usage = flt(row.get("stock_usage_3m"))
    lead_time_days = flt(row.get("lead_time_days"))
    lead_time_demand = (stock_usage / 90) * lead_time_days
    safety_stock = flt(row.get("safety_stock"))
    target_qty = stock_usage + lead_time_demand + safety_stock
    actual_qty = flt(row.get("actual_qty"))
    requested_qty = flt(row.get("requested_qty"))
    ordered_qty = flt(row.get("ordered_qty"))
    covered_qty = actual_qty + requested_qty + ordered_qty
    min_order_qty = flt(row.get("min_order_qty"))
    calculated_need = max(target_qty - covered_qty, 0)
    recommended_qty = max(calculated_need, min_order_qty) if calculated_need > 0 else 0
    recommendation_calculation = (
        f"max({format_qty(calculated_need)}, {format_qty(min_order_qty)}) = {format_qty(recommended_qty)}"
        if calculated_need > 0 else "0 because calculated need is not positive"
    )

    return "\n".join([
        "Automatically created from Stock Overview.",
        "",
        "Values used and where they come from (quantities in Item's Stock Unit):",
        f"Stock Usage (3m): {format_qty(stock_usage)} {stock_uom} [Stock Entries of type 'Material Issue' from the last 90 days; stock corrections excluded]",
        f"Lead Time [d]: {format_qty(lead_time_days)} days [Item: Lead Time in days]",
        f"Safety Stock: {format_qty(safety_stock)} {stock_uom} [Item: Safety Stock]",
        f"Actual Qty: {format_qty(actual_qty)} {stock_uom} [current stock balance]",
        f"Requested Qty: {format_qty(requested_qty)} {stock_uom} [from Pending Material Requests]",
        f"Ordered Qty: {format_qty(ordered_qty)} {stock_uom} [from Purchase Orders to receive]",
        f"Min. Order Qty: {format_qty(min_order_qty)} {stock_uom} [Item: Minimum Order Qty]",
        "",
        "Calculation (quantities in Item's Stock Unit):",
        f"Lead-Time Demand = Stock Usage (3m) / 90 days * Lead Time [d] = {format_qty(stock_usage)} / 90 * {format_qty(lead_time_days)} days = {format_qty(lead_time_demand)} {stock_uom}",
        f"Target stock level = Stock Usage (3m) + Lead-Time Demand + Safety Stock = {format_qty(stock_usage)} + {format_qty(lead_time_demand)} + {format_qty(safety_stock)} = {format_qty(target_qty)} {stock_uom}",
        f"Already covered = Actual Qty + Requested Qty + Ordered Qty = {format_qty(actual_qty)} + {format_qty(requested_qty)} + {format_qty(ordered_qty)} = {format_qty(covered_qty)} {stock_uom}",
        f"Calculated need = max(target quantity - already covered, 0) = max({format_qty(target_qty)} - {format_qty(covered_qty)}, 0) = {format_qty(calculated_need)} {stock_uom}",
        f"To Order (3 months) = max(calculated need, Min. Order Qty) when need is positive; otherwise 0 = {recommendation_calculation} {stock_uom}",
        f"Material Request quantity = To Order (3 months) rounded up to a whole stock unit = {format_qty(qty)} {stock_uom}",
    ])


def _create_material_request_draft(item_code, qty, schedule_date, company, supplier, requested_by, comment):
    if not (item_code and qty and schedule_date and company and supplier):
        frappe.throw("Required parameters missing for Material Request draft creation")

    supplier_doc = frappe.get_doc("Supplier", supplier)
    supplier_currency = supplier_doc.default_currency
    currency = supplier_currency or frappe.get_value("Company", company, "default_currency")
    item_doc = frappe.get_doc("Item", item_code)
    item_name = item_doc.item_name
    requested_uom = item_doc.purchase_uom or item_doc.stock_uom
    quotation_selection = select_quotation_for_item(
        item_code=item_code,
        consolidated_total_qty=flt(qty),
        supplier_doc=supplier_doc,
        currency=currency,
        today_date=getdate(today()),
        original_rate=0,
        company=company,
        requested_uom=requested_uom
    )
    rate = flt(quotation_selection.get("rate") or 0)

    mr = frappe.new_doc("Material Request")
    mr.material_request_type = "Purchase"
    mr.transaction_date = today()
    mr.schedule_date = schedule_date
    mr.company = company
    mr.comment = comment
    mr.requested_by = requested_by
    mr.append("items", {
        "item_code": item_code,
        "item_name": item_name,
        "supplier": supplier,
        "qty": qty,
        "schedule_date": schedule_date,
        "rate": rate,
        "item_request_currency": currency
    })
    mr.insert()
    return mr.name


def create_material_request_drafts_from_stock_overview(company="Microsynth AG", required_by_days=14, dry_run=False):
    """
    Create draft Material Requests from Stock Overview rows.

    Scope:
    - Only items present in "Oligo Modifier Stock"
    - Only items with at least one Verified Item Supplier
    - Qty is the rounded-up replenishment need, subject to Item minimum order quantity
    - One Material Request Draft per qualifying row

    Cron job example (execution weekly on Wednesday at 03:35):
    # Create Material Request Drafts from Stock Overview
    35 3 * * 3 cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.microsynth.purchasing.create_material_request_drafts_from_stock_overview

    Run manually:
    bench execute microsynth.microsynth.purchasing.create_material_request_drafts_from_stock_overview --kwargs "{'company': 'Microsynth AG', 'required_by_days': 14, 'dry_run': True}"
    """
    from microsynth.microsynth.report.stock_overview.stock_overview import get_data as get_stock_overview_data
    from microsynth.microsynth.report.oligo_modifier_stock.oligo_modifier_stock import get_data as get_oligo_modifier_stock_data

    requested_by = "Administrator"
    schedule_date = add_days(today(), required_by_days)

    previous_user = frappe.session.user
    if previous_user != requested_by:
        frappe.set_user(requested_by)
    try:
        stock_rows = get_stock_overview_data({"company": company}) or []
        oligo_modifier_rows = get_oligo_modifier_stock_data({"mode": "Filled Locations"}) or []
        oligo_item_codes = {row.get("item_code") for row in oligo_modifier_rows if row.get("item_code")}
        created = []
        planned = []
        skipped = []

        for row in stock_rows:
            item_code = row.get("item_code")
            if not item_code:
                skipped.append({"item_code": None, "reason": "missing_item_code"})
                continue

            if item_code not in oligo_item_codes:
                #skipped.append({"item_code": item_code, "reason": "not_in_oligo_modifier_stock"})
                continue

            to_order = flt(row.get("to_order"))
            if to_order <= 0:
                #skipped.append({"item_code": item_code, "reason": "non_positive_to_order", "to_order": to_order})
                continue

            qty = int(math.ceil(to_order))
            if qty <= 0:
                skipped.append({"item_code": item_code, "reason": "rounded_qty_non_positive", "to_order": to_order})
                continue

            supplier = _get_first_verified_supplier(item_code)
            if not supplier:
                skipped.append({"item_code": item_code, "reason": "no_verified_supplier"})
                continue

            if dry_run:
                planned.append({
                    "item_code": item_code,
                    "qty": qty,
                    "supplier": supplier,
                    "schedule_date": str(schedule_date),
                    "company": company,
                    "comment": _build_stock_overview_material_request_comment(row, qty)
                })
                continue

            mr_name = _create_material_request_draft(
                item_code=item_code,
                qty=qty,
                schedule_date=schedule_date,
                company=company,
                supplier=supplier,
                requested_by=requested_by,
                comment=_build_stock_overview_material_request_comment(row, qty)
            )
            created.append({"material_request": mr_name, "item_code": item_code, "qty": qty, "supplier": supplier})

        summary = {
            "company": company,
            "requested_by": requested_by,
            "schedule_date": str(schedule_date),
            "dry_run": dry_run,
            "source_rows": len(stock_rows),
            "oligo_items": len(oligo_item_codes),
            "created_count": len(created),
            "planned_count": len(planned),
            "skipped_count": len(skipped),
            "created": created,
            "planned": planned,
            "skipped": skipped
        }
        frappe.log_error(message=json.dumps(summary, indent=2), title="purchasing.create_material_request_drafts_from_stock_overview")
        return summary
    finally:
        if frappe.session.user != previous_user:
            frappe.set_user(previous_user)


@frappe.whitelist(methods=["POST"])
def create_mr_from_item_request(item_request_id, item):
    """
    Create a Material Request from an Item Request.
    Link the created Material Request on the Item Request.
    Set the status of the Item Request to 'Done'.
    """
    try:
        item = frappe._dict(json.loads(item))
        mr_id = create_material_request(item.item_code, item.qty, item.schedule_date, item.company, item_name=item.item_name, rate=item.rate, currency=item.currency, comment=item.comment, supplier=item.supplier, requested_by=item.requested_by)
        # Link back to Item Request
        ir = frappe.get_doc('Item Request', item_request_id)
        ir.material_request = mr_id
        ir.material_request_item = item.item_code
        ir.status = 'Done'
        ir.save()
        return mr_id
    except Exception as err:
        frappe.log_error(message=f"{err}\n\n{frappe.get_traceback()}", title="purchasing.create_mr_from_item_request")
        frappe.throw(f"Error creating Material Request from Item Request {item_request_id}: {err}")


@frappe.whitelist(methods=["POST"])
def check_unbatched_items(item_codes):
    """
    Returns a list of item codes where:
    - has_batch_no = 0
    - AND they were never submitted on a Purchase Receipt
    """
    if isinstance(item_codes, str):
        try:
            item_codes = json.loads(item_codes)
        except json.JSONDecodeError:
            frappe.throw("Invalid item_codes format. Must be JSON list.")

    items_to_confirm = []

    for item_code in item_codes:
        if not item_code:
            continue  # skip empty item codes

        # Use get_value instead of get_doc to avoid DoesNotExistError
        has_batch_no = frappe.db.get_value("Item", item_code, "has_batch_no")

        if has_batch_no is None:
            # Item does not exist — optionally skip or log
            frappe.log_error(message=f"Item not found: {item_code}", title="Batch Validation")
            continue  # or raise exception if strict

        if has_batch_no:
            continue  # batching already enabled, skip

        # Check if it was ever submitted
        submitted = frappe.db.exists({
            "doctype": "Purchase Receipt Item",
            "item_code": item_code,
            "docstatus": 1
        })

        if not submitted:
            items_to_confirm.append(item_code)

    return items_to_confirm


@frappe.whitelist(methods=["POST"])
def get_inbound_freight_item():
    """
    Returns the Item Code for the Inbound Freight Item.
    """
    item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "inbound_freight_item")
    if not item_code:
        frappe.throw("No Inbound Freight Item found. Please set it in the Microsynth Settings.")
    return item_code


@frappe.whitelist(methods=["POST"])
def get_purchase_tax_template(supplier, company, category="Material"):
    """
    Get the purchase tax template for a specific supplier and company.

    Fallback Algorithm:
    * Assumption: use for materials because it's in the long process with material requests
    * check first if there is a setting on the supplier
    * else use tax matrix
       * Material/Service <- Item.is_stock_item (use first item, validate the item group?)

    TODO: see also batch_invoice_processing.create_invoice (settings --> Batch Invoice Process Settings)

    bench execute microsynth.microsynth.purchasing.get_purchase_tax_template --kwargs "{'supplier': 'S-01460', 'company': 'Microsynth AG'}"
    """
    tax_templates = frappe.get_all("Party Account",
        filters={
            'parent': supplier,
            'parenttype': "Supplier",
            'company': company
        },
        fields=['name', 'default_tax_template']
    )
    if len(tax_templates) > 0 and tax_templates[0]['default_tax_template']:
        return tax_templates[0]['default_tax_template']
    else:
        # get the country of the supplier
        supplier_country = frappe.get_value("Supplier", supplier, "country")
        if frappe.get_value("Country", supplier_country, "eu"):
            eu_pattern = """ OR `country` = "EU" """
        else:
            eu_pattern = ""
        tax_matrix_entries = frappe.db.sql("""SELECT `purchase_taxes_templates`
            FROM `tabTax Matrix Entry`
            WHERE `company` = "{company}"
                AND (`country` = "{country}" OR `country` = "%" {eu_pattern})
                AND `category` = "{category}"
            ORDER BY `idx` ASC;""".format(
            company=company, country=supplier_country, category=category, eu_pattern=eu_pattern),
            as_dict=True)
        if len(tax_matrix_entries) > 0:
            return tax_matrix_entries[0]['purchase_taxes_templates']
        # print(f"DEBUG: No purchase tax template found for Supplier {supplier} in Country {supplier_country}: {eu_pattern=}, {tax_matrix_entries=}, {category=}.")
    return None

@frappe.whitelist(methods=["POST"])
def check_po_item_prices(purchase_order_name):
    """
    Return suggested item prices to add or update based on PO data.
    """
    po = frappe.get_doc("Purchase Order", purchase_order_name)
    precision = int(frappe.db.get_single_value("System Settings", "currency_precision") or 2)

    if not po.buying_price_list:
        return {"status": "no_price_list"}

    price_list = po.buying_price_list
    price_list_currency = frappe.db.get_value("Price List", price_list, "currency")
    if price_list_currency != po.currency:
        return {
            "status": "currency_mismatch",
            "price_list_currency": price_list_currency,
        }

    add_list, update_list = [], []

    for item in po.items:
        if not item.item_code:
            continue
        if item.item_code == "P020000":  # skip Inbound Freight Item
            continue

        item_uom = (item.uom or "").strip() or frappe.db.get_value("Item", item.item_code, "purchase_uom") or frappe.db.get_value("Item", item.item_code, "stock_uom")

        # Fetch all existing prices for this Item, UOM and Price List
        price_filters = [
            ["price_list", "=", price_list],
            ["item_code", "=", item.item_code],
            ["min_qty", "<=", item.qty],
        ]
        if item_uom:
            price_filters.append(["uom", "=", item_uom])

        item_prices = frappe.get_all(
            "Item Price",
            filters=price_filters,
            fields=["name", "min_qty", "uom", "price_list_rate"],
            order_by="min_qty desc",
        )

        if not item_prices:
            # Suggest to add a new Item Price
            add_list.append({
                "item_code": item.item_code,
                "item_name": item.item_name,
                "uom": item_uom,
                "min_qty": 1,
                "current_rate": None,
                "rate": flt(item.rate, precision),
            })
            continue

        current_price = item_prices[0]

        diff = abs(flt(current_price.price_list_rate - item.rate, precision))
        if diff > 0.01:
            current_rate = flt(current_price.price_list_rate, precision)
            new_rate = flt(item.rate, precision)
            rate_diff_pct = ((new_rate - current_rate) / current_rate * 100) if current_rate else 0
            update_list.append({
                "item_code": item.item_code,
                "item_name": item.item_name,
                "uom": current_price.get("uom") or item_uom,
                "min_qty": current_price.min_qty,
                "current_rate": current_rate,
                "rate": new_rate,
                "rate_diff_pct": flt(rate_diff_pct, 2)
            })

    return {"status": "ok", "adds": add_list, "updates": update_list}


@frappe.whitelist(methods=["POST"])
def apply_item_price_changes(price_list, adds, updates):
    """
    Apply user-approved Add and Update operations on Item Prices.
    """
    adds = json.loads(adds)
    updates = json.loads(updates)

    price_list_doc = frappe.get_doc("Price List", price_list)

    if not price_list_doc.enabled:
        frappe.throw(f"The selected Price List {price_list} is disabled. Unable to add or update Item Prices.")

    if not price_list_doc.buying:
        frappe.throw(f"The selected Price List {price_list} is not configured for buying/purchasing. Unable to add or update Item Prices.")

    for entry in adds:
        doc = frappe.new_doc("Item Price")
        doc.item_code = entry["item_code"]
        doc.price_list = price_list
        doc.min_qty = flt(entry["min_qty"])
        doc.uom = entry.get("uom") or frappe.db.get_value("Item", entry["item_code"], "purchase_uom") or frappe.db.get_value("Item", entry["item_code"], "stock_uom")
        doc.price_list_rate = flt(entry["rate"])
        doc.selling = 0
        doc.buying = 1
        doc.save(ignore_permissions=True)

    for entry in updates:
        filters = {
            "price_list": price_list,
            "item_code": entry["item_code"],
            "min_qty": entry["min_qty"]
        }
        if entry.get("uom"):
            filters["uom"] = entry["uom"]
        ip = frappe.get_all(
            "Item Price",
            filters=filters,
            limit=1,
        )
        if ip:
            doc = frappe.get_doc("Item Price", ip[0].name)
            doc.price_list_rate = flt(entry["rate"])
            if entry.get("uom"):
                doc.uom = entry["uom"]
            doc.save(ignore_permissions=True)

    frappe.db.commit()
    return {"status": "done"}


@frappe.whitelist(methods=["POST"])
def get_location_path_string(location_name):
    """
    Return the human-readable Location path for a given Location.

    Skips the root "All Locations".
    Maps the second-level node to its code (BAL, GOE, LYO, WIE).
    Other levels are kept as their Location name.

    bench execute microsynth.microsynth.purchasing.get_location_path_string --kwargs "{'location_name': 'Balgach'}"
    """
    # Map second-level location nodes to abbreviations
    SECOND_LEVEL_MAP = {
        "Balgach": "BAL",
        "Göttingen": "GOE",
        "Lyon": "LYO",
        "Wien": "WIE",
    }

    if not location_name:
        return ""

    cache = frappe.cache()

    # Try cache first
    cache_key = f"location_path::{location_name}"
    cached = cache.get_value(cache_key)
    if cached:
        return cached

    # Get the Location doc
    loc = frappe.get_doc("Location", location_name)

    # Get the full tree path (List of ancestor names)
    # This includes the root "All Locations"
    ancestors = frappe.get_all(
        "Location",
        filters={"lft": ["<=", loc.lft], "rgt": [">=", loc.rgt]},
        fields=["name"],
        order_by="lft asc"
    )
    # Extract as list of names
    path = [a["name"] for a in ancestors]

    # Remove the top-level root
    if path and path[0] == "All Locations":
        path = path[1:]

    if not path:
        return ""

    # Map second level if applicable
    if len(path) >= 1:
        first = path[0]
        path[0] = SECOND_LEVEL_MAP.get(first, first)

    path_str = " / ".join(path)

    # Store in cache
    cache.set_value(cache_key, path_str)

    return path_str


@frappe.whitelist(methods=["POST"])
def add_location_to_item(item, location):
    """
    Adds a row to the Table MultiSelect 'storage_locations' using child DocType 'Location Link'.
    """
    if not item or not location:
        return

    doc = frappe.get_doc("Item", item)

    # Check if location already exists
    existing = {row.location for row in doc.get("storage_locations")}
    if location in existing:
        return

    doc.append("storage_locations", {"location": location})
    doc.save(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def delete_locations_from_item(item, locations):
    """Remove selected Item assignments without deleting the Location documents."""
    if isinstance(locations, str):
        locations = json.loads(locations)
    if not isinstance(locations, list) or any(not isinstance(location, str) for location in locations):
        frappe.throw(_("Locations must be a list of Location names."))
    if not locations:
        return

    doc = frappe.get_doc("Item", item)
    doc.check_permission("read")
    selected = set(locations)
    rows = doc.get("storage_locations") or []
    remaining = [row for row in rows if row.location not in selected]
    if len(remaining) != len(rows):
        doc.set("storage_locations", remaining)
        doc.save(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def check_existing_supplier(supplier_name):
    supplier = frappe.db.get_value("Supplier", {"supplier_name": supplier_name}, "name")
    return {
        "exists": bool(supplier),
        "supplier": supplier
    }


@frappe.whitelist(methods=["POST"])
def create_supplier(data):
    # ensure JSON string is converted to dict
    if isinstance(data, str):
        data = json.loads(data)
    data = frappe._dict(data)

    # Duplicate check at creation time
    existing = frappe.db.get_value("Supplier", {"supplier_name": data.supplier_name}, "name")
    if existing:
        frappe.throw(f"A Supplier with this name already exists: <b>{existing}</b>")

    default_price_list = None
    if frappe.db.exists("Price List", f"Standard Buying {data.billing_currency}"):
        default_price_list = f"Standard Buying {data.billing_currency}"

    supplier = frappe.get_doc({
        "doctype": "Supplier",
        "supplier_name": data.supplier_name,
        "country": data.country,
        "tax_id": data.get("tax_id"),
        "default_currency": data.billing_currency,
        "default_price_list": default_price_list
    })
    if data.get("webshop_url"):
        supplier.append("supplier_shops", {
            "company": data.get("webshop_company"),
            "webshop_url": data.get("webshop_url")
        })
    supplier.insert()

    address = frappe.get_doc({
        "doctype": "Address",
        "address_title": supplier.supplier_name,
        "address_line1": data.address_line1,
        "address_line2": data.get("address_line2"),
        "city": data.city,
        "pincode": data.get("postal_code"),
        "country": data.country,
        "is_primary_address": 1,
        "links": [{
            "link_doctype": "Supplier",
            "link_name": supplier.name,
            "link_title": supplier.supplier_name
        }]
    })
    address.insert()

    contact = frappe.get_doc({
        "doctype": "Contact",
        "first_name": data.first_name,
        "last_name": data.get("last_name"),
        "salutation": data.get("salutation"),
        "designation": data.get("title"),
        "address": address.name,
        "is_primary_contact": 1,
        "email_ids": [{
            "email_id": data.email,
            "is_primary": 1
        }],
        "phone_nos": [{
            "phone": data.get("phone"),
            "is_primary_phone": 1
        }],
        "links": [{
            "link_doctype": "Supplier",
            "link_name": supplier.name,
            "link_title": supplier.supplier_name
        }]
    })
    contact.insert()

    if frappe.get_meta("Supplier").has_field("order_contact"):
        frappe.db.set_value("Supplier", supplier.name, "order_contact", contact.name)

    frappe.db.commit()

    return {
        "supplier": supplier.name,
        "address": address.name,
        "contact": contact.name
    }


@frappe.whitelist(methods=["POST"])
def link_items_symmetrically(item_a, item_b):
    """
    Create symmetric links:
       A → B and B → A in child table Item.linked_items avoiding duplicates.
    """
    if item_a == item_b:
        frappe.throw("Cannot link an item with itself.")

    # Fetch both items
    doc_a = frappe.get_doc("Item", item_a)
    doc_b = frappe.get_doc("Item", item_b)

    # Helper to add a link if missing
    def add_link_if_missing(item_doc, other_item):
        exists = any(row.item == other_item for row in item_doc.get("linked_items"))
        if not exists:
            new_row = item_doc.append("linked_items", {})
            new_row.item = other_item
            # item_name, pack_size, pack_uom auto-populate via fetch_from
            item_doc.save(ignore_permissions=True)

    # Add A → B and B → A
    add_link_if_missing(doc_a, item_b)
    add_link_if_missing(doc_b, item_a)

    frappe.db.commit()
    return True


@frappe.whitelist(methods=["POST"])
def get_items_using_supplier(supplier):
    """
    Returns list of enabled Items that have this supplier in the Item Supplier table.

    bench execute microsynth.microsynth.purchasing.get_items_using_supplier --kwargs "{'supplier': 'S-00015'}"
    """
    return frappe.db.sql("""
        SELECT
            `tabItem`.`name`,
            `tabItem`.`item_name`,
            `tabItem`.`stock_uom`,
            `tabItem Supplier`.`supplier_part_no`
        FROM `tabItem Supplier`
        LEFT JOIN `tabItem` ON `tabItem`.`name` = `tabItem Supplier`.`parent`
        WHERE
            `tabItem Supplier`.`supplier` = %(supplier)s
            AND `tabItem`.`disabled` = 0
    """, {"supplier": supplier}, as_dict=True)


@frappe.whitelist(methods=["POST"])
def get_open_purchase_invoices(supplier):
    """
    Return open submitted Purchase Invoices of a supplier that may still land on future Payment Proposals.

    bench execute microsynth.microsynth.purchasing.get_open_purchase_invoices --kwargs "{'supplier': 'S-00015'}"
    """
    return frappe.db.sql(
        """
        SELECT
            `tabPurchase Invoice`.`name`,
            `tabPurchase Invoice`.`bill_no`,
            `tabPurchase Invoice`.`posting_date`,
            `tabPurchase Invoice`.`due_date`,
            `tabPurchase Invoice`.`currency`,
            `tabPurchase Invoice`.`outstanding_amount`
        FROM `tabPurchase Invoice`
        WHERE
            `tabPurchase Invoice`.`supplier` = %(supplier)s
            AND `tabPurchase Invoice`.`docstatus` = 1
            AND `tabPurchase Invoice`.`outstanding_amount` > 0
            AND IFNULL(`tabPurchase Invoice`.`is_proposed`, 0) = 0
        ORDER BY
            `tabPurchase Invoice`.`due_date` ASC,
            `tabPurchase Invoice`.`name` ASC
        """,
        {"supplier": supplier},
        as_dict=True,
    )


@frappe.whitelist(methods=["POST"])
def exclude_purchase_invoices_from_future_payment_proposals(purchase_invoices):
    """
    Set is_proposed = 1 for a list of Purchase Invoices to exclude them from future Payment Proposals.

    bench execute microsynth.microsynth.purchasing.exclude_purchase_invoices_from_future_payment_proposals --kwargs "{'purchase_invoices': ['PINV-0001', 'PINV-0002']}"
    """
    if isinstance(purchase_invoices, str):
        try:
            purchase_invoices = json.loads(purchase_invoices)
        except Exception:
            purchase_invoices = [purchase_invoices]

    if not isinstance(purchase_invoices, list):
        purchase_invoices = [purchase_invoices]

    purchase_invoices = [
        purchase_invoice.strip()
        for purchase_invoice in purchase_invoices
        if isinstance(purchase_invoice, str) and purchase_invoice.strip()
    ]

    if not purchase_invoices:
        return {"updated_count": 0, "updated_invoices": []}

    purchase_invoices_to_update = frappe.db.sql(
        """
        SELECT
            `tabPurchase Invoice`.`name`
        FROM `tabPurchase Invoice`
        WHERE
            `tabPurchase Invoice`.`name` IN %(purchase_invoices)s
            AND `tabPurchase Invoice`.`docstatus` = 1
            AND `tabPurchase Invoice`.`outstanding_amount` > 0
            AND IFNULL(`tabPurchase Invoice`.`is_proposed`, 0) = 0
        """,
        {"purchase_invoices": tuple(purchase_invoices)},
        as_dict=True,
    )
    purchase_invoices_to_update = [row["name"] for row in purchase_invoices_to_update]

    for purchase_invoice in purchase_invoices_to_update:
        mark_purchase_invoice_as_proposed(purchase_invoice)

    return {
        "updated_count": len(purchase_invoices_to_update),
        "updated_invoices": purchase_invoices_to_update,
    }


@frappe.whitelist(methods=["POST"])
def get_purchasing_price_context(item_code):
    """
    Returns the purchasing price context for the given Item Code.
    If there is exactly one supplier with a default price list, returns:
    - price_list
    - supplier
    - currency
    - existing_prices (list of dicts with min_qty and price_list_rate)
    Otherwise, returns None for price_list and supplier, and empty list for existing_prices.

    bench execute microsynth.microsynth.purchasing.get_purchasing_price_context --kwargs "{'item_code': 'P007494'}"
    """
    supplier_rows = frappe.db.sql(
        """
        SELECT
            `tabItem Supplier`.`supplier`,
            `tabSupplier`.`default_price_list`
        FROM
            `tabItem Supplier`
        INNER JOIN
            `tabSupplier`
            ON `tabSupplier`.`name` = `tabItem Supplier`.`supplier`
        WHERE
            `tabItem Supplier`.`parent` = %s
            AND `tabSupplier`.`default_price_list` IS NOT NULL
            AND `tabSupplier`.`default_price_list` != ''
        """,
        (item_code,),
        as_dict=True,
    )
    contexts = {
        (row.supplier, row.default_price_list)
        for row in supplier_rows
    }
    if len(contexts) != 1:
        return {
            "price_list": None,
            "supplier": None,
            "existing_prices": [],
            "currency": None,
        }
    supplier, price_list = contexts.pop()

    currency = frappe.db.get_value(
        "Price List",
        price_list,
        "currency"
    )
    existing_prices = frappe.db.sql(
        """
        SELECT
            `tabItem Price`.`min_qty`,
            `tabItem Price`.`uom`,
            `tabItem Price`.`price_list_rate`
        FROM
            `tabItem Price`
        WHERE
            `tabItem Price`.`item_code` = %s
            AND `tabItem Price`.`price_list` = %s
        ORDER BY
            `tabItem Price`.`min_qty`
        """,
        (item_code, price_list),
        as_dict=True,
    )
    return {
        "price_list": price_list,
        "supplier": supplier,
        "currency": currency,
        "existing_prices": existing_prices,
    }


@frappe.whitelist(methods=["POST"])
def add_or_update_item_price(item_code, price_list, min_qty, uom, price_list_rate):
    """
    Add or update an Item Price with:
    - Explicit min_qty
    - Explicit uom
    - Explicit price_list_rate
    - buying = 1 enforced
    """
    min_qty = int(min_qty)
    price_list_rate = float(price_list_rate)

    existing_name = frappe.db.get_value(
        "Item Price",
        {
            "item_code": item_code,
            "price_list": price_list,
            "min_qty": min_qty,
            "uom": uom
        },
        "name",
    )
    if existing_name:
        doc = frappe.get_doc("Item Price", existing_name)
    else:
        doc = frappe.new_doc("Item Price")
        doc.item_code = item_code
        doc.price_list = price_list
        doc.min_qty = min_qty
        doc.uom = uom

    doc.price_list_rate = price_list_rate
    doc.buying = 1
    doc.flags.ignore_permissions = True
    doc.save()
    frappe.db.commit()


def change_item_uom_and_has_batch_no(item_code, expected_current_stock_uom=None, new_stock_uom=None, expected_current_has_batch_no=None, new_has_batch_no=None, batch_type=None, dry_run=False, verbose=False):
    """
    One-time migration script to change Item.stock_uom and/or Item.has_batch_no.

    Supports changing either or both fields. Internally determines the target state:
    - target_stock_uom = new_stock_uom or current stock_uom
    - target_has_batch_no = new_has_batch_no or current has_batch_no

    Process overview:

    * Validate input and Item:
        - Must be a non-disabled Stock Item without serial numbers
        - Skip if already in target configuration
        - Prevent re-run if a temporary renamed item (x<item_code>) exists

    * Collect stock from tabBin:
        - One Bin per (Item, Warehouse)
        - Ignore zero quantities, error on negative stock
        - Resolve batch-wise quantities if applicable
        - If enabling batching, assign/generate placeholder batches ([NA]-<item_code>)

    * If no stock exists:
        - If open Material Requests or Purchase Orders exist → skip (manual handling required)
        - Otherwise:
            - Directly update has_batch_no
            - Direct stock_uom change may still fail if historical transactions exist

    * For existing stock:
        - Ensure all referenced batches exist (create missing ones if needed)

        1. Create Material Issue:
            - Remove all stock per warehouse (and batch if applicable)
            - Uses current stock_uom

        2. Rename old Item:
            - Rename to temporary code "x<item_code>"
            - Disable old item

        3. Create new Item:
            - Copy from old item
            - Restore original item_code
            - Apply target_stock_uom and target_has_batch_no
            - Adjust UOM table accordingly

        4. Update Batch records:
            - Reassign existing batches to new Item

        5. Create Material Receipt:
            - Recreate stock per warehouse (and batch if applicable)
            - Uses target_stock_uom

        6. Move Item Prices:
            - Reassign from old item to new item
            - Adjust UOM if necessary

    Notes / Limitations:
        - UOM conversion_factor is assumed to be 1 (no automatic conversion)
        - Placeholder batches ([NA]-<item_code>) may group stock artificially
        - Only supports single-company items (based on warehouses)

    sudo bench execute microsynth.microsynth.purchasing.change_item_uom_and_has_batch_no --kwargs "{'item_code': 'P013471', 'new_has_batch_no': 1, 'dry_run': False, 'verbose': True}"
    """
    def log(msg):
        if verbose:
            print(msg)

    frappe.only_for("System Manager")

    if not item_code:
        frappe.throw("item_code is required.")

    posting_dt = now_datetime()

    # 1. Load & validate Item
    item_doc = frappe.get_doc("Item", item_code)

    if item_doc.disabled:
        print(f"ERROR: Item {item_code} is disabled. Skipping.")
        return

    if batch_type is not None and item_doc.batch_type != batch_type and not dry_run:
        item_doc.batch_type = batch_type
        item_doc.save()
        item_doc = frappe.get_doc("Item", item_code)

    target_stock_uom = new_stock_uom or item_doc.stock_uom
    target_has_batch_no = new_has_batch_no if new_has_batch_no is not None else item_doc.has_batch_no

    if expected_current_stock_uom and item_doc.stock_uom != expected_current_stock_uom:
        if item_doc.stock_uom and target_stock_uom and item_doc.stock_uom == target_stock_uom:
            print(f"WARNING: Item {item_code} has stock_uom {item_doc.stock_uom} equals {target_stock_uom=}, but expected Item to have stock_uom {expected_current_stock_uom}.")
        else:
            print(f"ERROR: Item {item_code} has stock_uom {item_doc.stock_uom}, expected {expected_current_stock_uom}, target_stock_uom={target_stock_uom}. Skipping.")
            return

    if expected_current_has_batch_no is not None and item_doc.has_batch_no != expected_current_has_batch_no:
        if item_doc.has_batch_no == target_has_batch_no:
            print(f"WARNING: Item {item_code} has has_batch_no {item_doc.has_batch_no} equals target_has_batch_no={target_has_batch_no}, but expected Item to have has_batch_no {expected_current_has_batch_no}.")
        else:
            print(f"ERROR: Item {item_code} has has_batch_no {item_doc.has_batch_no}, expected {expected_current_has_batch_no}, target_has_batch_no={target_has_batch_no}. Skipping.")
            return

    if target_stock_uom == item_doc.stock_uom and target_has_batch_no == item_doc.has_batch_no:
        print(f"Item {item_code}: No changes necessary. Skipping.")
        return

    if not item_doc.is_stock_item:
        print(f"ERROR: Item {item_code} has not 'Maintain Stock' (is_stock_item) set. Only Stock Items can be migrated. Skipping.")
        return

    if item_doc.stock_uom == target_stock_uom and item_doc.has_batch_no == target_has_batch_no:
        print(f"WARNING: Item {item_code} already uses the target configuration stock_uom={target_stock_uom}, has_batch_no={target_has_batch_no}. Skipping.")
        return

    if target_stock_uom and not frappe.db.exists("UOM", target_stock_uom):
        frappe.throw(f"UOM {target_stock_uom} does not exist.")

    if item_doc.has_serial_no:
        frappe.throw("Serial-numbered items are NOT supported by this migration script.")

    existing_migrated_items = frappe.db.get_all("Item", filters=[["name", "like", f"x{item_code}%"]], fields=["name"], order_by="name desc")
    if existing_migrated_items:
        if len(existing_migrated_items) == 1 and existing_migrated_items[0]['name'] == f"x{item_code}":
            temp_item_code = f"x{item_code}-1"
        elif len(existing_migrated_items) > 1 and existing_migrated_items[0]['name'].startswith(f"x{item_code}-") and existing_migrated_items[0]['name'].split('-')[1].isdigit():
            temp_item_code = f"x{item_code}-{int(existing_migrated_items[0]['name'].split('-')[-1])+1}"
        else:
            log(f"ERROR: Found {len(existing_migrated_items)} existing migrated items with unexpected names for {item_code}: {[i['name'] for i in existing_migrated_items]}. Please resolve manually. Skipping.")
            return
        log(f"WARNING: Found {len(existing_migrated_items)} migrated item(s) for {item_code}: {[i['name'] for i in existing_migrated_items]}. Renaming to {temp_item_code} to avoid conflicts.")
    else:
        temp_item_code = f"x{item_code}"

    log(f"Item {item_code} validated (current has_batch_no={item_doc.has_batch_no}, target_has_batch_no={target_has_batch_no}, stock_uom={item_doc.stock_uom}, target_stock_uom={target_stock_uom})")

    # 2. Collect stock data
    stock_rows = []
    affected_batches = set()

    bins = frappe.get_all("Bin", filters=[['item_code', '=', item_code]], fields=['name', 'item_code', 'warehouse', 'actual_qty', 'valuation_rate'])
    log(f"Found {len(bins)} Bin entries for Item {item_code}.")

    for b in bins:
        if b['actual_qty'] < 0:
            frappe.throw(f"Negative stock {b['actual_qty']} for Item {item_code} in Warehouse {b['warehouse']}")
        if not b['actual_qty']:
            continue  # skip zero stock
        batches = get_batches(item_code=b['item_code'], warehouse=b['warehouse'], qty=b['actual_qty'], throw=False)
        if not batches:
            # insert item record without batch reference
            stock_rows.append({
                "warehouse": b['warehouse'],
                "batch_no": None,
                "qty": b['actual_qty'],
                "valuation_rate": b['valuation_rate']
            })
        else:
            affected_batches.update({bat['batch_id'] for bat in batches})
            for bat in batches:
                if bat['qty'] > 0:
                    # insert item with bat['qty'], bat['batch_id']
                    stock_rows.append({
                        "warehouse": b['warehouse'],
                        "batch_no": bat['batch_id'] if target_has_batch_no else None,
                        "qty": bat['qty'],
                        "valuation_rate": b['valuation_rate']
                    })

    if not stock_rows:
        # Check for non-Cancelled Material Requests and Purchase Orders
        material_requests = frappe.get_all("Material Request Item", filters=[["item_code", "=", item_code], ["docstatus", "<", 2]], fields=["name"])
        purchase_orders = frappe.get_all("Purchase Order Item", filters=[["item_code", "=", item_code], ["docstatus", "<", 2], ['qty', '>', 0]], fields=["name"])
        if material_requests or purchase_orders:
            print(f"ERROR: No stock exists for Item {item_code}, but there are {len(material_requests)} Material Request Items and {len(purchase_orders)} Purchase Order Items. Please solve manually. Skipping.")
            return
        log("No stock exists. Safe direct UOM/has_batch_no change.")
        if not dry_run:
            item_doc.stock_uom = target_stock_uom
            if target_has_batch_no is not None:
                item_doc.has_batch_no = target_has_batch_no
            item_doc.save()
            frappe.db.commit()
        return

    log(f"Collected {len(stock_rows)} stock row(s) for Item {item_code} across {len(set(r['warehouse'] for r in stock_rows))} warehouse(s) and {len(affected_batches)} batch(es).")

    # 3. Material Issue per company (remove old stock)
    log("Preparing Material Issue")

    companies = set()
    company_issue_map = {}

    for r in stock_rows:
        company = frappe.db.get_value("Warehouse", r["warehouse"], "company")
        if not company:
            frappe.throw(f"Warehouse {r['warehouse']} has no company")
        companies.add(company)

    if not dry_run:
        for company in companies:  # TODO: create a mapping of companies to issues to use it in the receipt step
            frappe.flags.warehouse_account_map = None  # avoid cache issues with multiple companies and warehouses
            issue = frappe.new_doc("Stock Entry")
            issue.stock_entry_type = "Material Issue"
            issue.company = company
            issue.posting_date = posting_dt.date()
            issue.posting_time = posting_dt.time()
            issue.remarks = f"UOM migration issue for {item_code}"

            for r in stock_rows:  # stock_rows are created using tabBin and tabBatch
                row_company = frappe.db.get_value("Warehouse", r["warehouse"], "company")
                if not row_company:
                    frappe.throw(f"Warehouse {r['warehouse']} has no company")
                if row_company != company:
                    continue  # skip rows not belonging to the current company loop
                cost_center = frappe.db.get_value("Company", company, "cost_center")
                log(f"Using company {company} and cost center {cost_center} for warehouse {r['warehouse']} to issue {r['qty']} {item_doc.stock_uom} {item_code} with batch {r.get('batch_no')}.")
                issue.append("items", {
                    "item_code": item_code,
                    "qty": r["qty"],
                    "s_warehouse": r["warehouse"],
                    "cost_center": cost_center,  # seems to be mandatory
                    "batch_no": r.get("batch_no"),
                    "uom": item_doc.stock_uom,
                    "conversion_factor": 1  # valuation shall be done by integrated mechanism
                })
            issue.insert()
            issue.submit()
            company_issue_map[company] = issue

    # 4. Rename & disable old item
    old_item_code = item_code
    log(f"Renaming Item {old_item_code} → {temp_item_code}")

    if not dry_run:
        frappe.rename_doc(
            "Item",
            old_item_code,
            temp_item_code,
            merge=False,
            ignore_permissions=True
        )
        old_item = frappe.get_doc("Item", temp_item_code)
        old_item.disabled = 1
        old_item.add_comment(
            "Comment",
            f"Disabled due to Stock UOM / `has_batch_no` migration from {item_doc.stock_uom} to {target_stock_uom} and/or `has_batch_no` change, see new Item {old_item_code}"
        )
        old_item.save()

    # 5. Create new item with new Stock UOM
    log(f"Creating new Item {old_item_code} with new Stock UOM {target_stock_uom} and has_batch_no={target_has_batch_no}")
    if not dry_run:
        old_item = frappe.get_doc("Item", temp_item_code)
        new_item = frappe.copy_doc(old_item)
        new_item.name = old_item_code
        new_item.item_code = old_item_code
        new_item.stock_uom = target_stock_uom
        if old_item.stock_uom == old_item.purchase_uom and target_stock_uom != old_item.stock_uom:
            new_item.purchase_uom = target_stock_uom  # keep them in sync if they were identical before, otherwise keep original purchase_uom
        new_item.has_batch_no = target_has_batch_no
        new_item.disabled = 0
        new_item.end_of_life = None
        new_item.barcode = []
        new_item.uoms = []
        for uom_row in old_item.get("uoms"):
            new_item.append("uoms", {
                "uom": uom_row.uom if uom_row.uom != old_item.stock_uom else target_stock_uom,
                "conversion_factor": uom_row.conversion_factor
            })
        new_item.insert(ignore_permissions=True)

        # Update affected Batch records to point to new Item
        for batch_id in affected_batches:
            log(f"Updating Batch {batch_id} to point to new Item {old_item_code}")
            frappe.db.set_value("Batch", batch_id, "item", old_item_code)
        frappe.db.commit()  # necessary according to Lars

    # 6. Material Receipt per company (restore stock)
    log("Preparing Material Receipt")
    if not dry_run:
        for company in companies:
            frappe.flags.warehouse_account_map = None  # avoid cache issues with multiple companies and warehouses
            receipt = frappe.new_doc("Stock Entry")
            receipt.stock_entry_type = "Material Receipt"
            receipt.company = company
            receipt.posting_date = posting_dt.date()
            receipt.posting_time = posting_dt.time()
            receipt.remarks = f"UOM migration receipt for {old_item_code}"
            issue = company_issue_map[company]

            for r in issue.items:  # base this on the issued material according to Lars
                row_company = frappe.db.get_value("Warehouse", r.s_warehouse, "company")
                if not row_company:
                    frappe.throw(f"Warehouse {r.s_warehouse} has no company")
                if row_company != company:
                    continue  # skip rows not belonging to the current company loop
                if target_has_batch_no:
                    batch_no = r.get("batch_no") or f"[NA]-{item_code}"
                    if batch_no and not frappe.db.exists("Batch", batch_no):
                        log(f"Creating missing Batch '{batch_no}'.")
                        batch_doc = frappe.get_doc({
                            "doctype": "Batch",
                            "batch_id": batch_no,
                            "item": item_code
                        })
                        batch_doc.insert(ignore_permissions=True)
                else:
                    batch_no = None
                receipt.append("items", {
                    "item_code": item_code,
                    "qty": r.get("qty"),
                    "t_warehouse": r.get("s_warehouse"),
                    "cost_center": r.get("cost_center"),
                    "batch_no": batch_no,
                    "uom": target_stock_uom,
                    "conversion_factor": 1,
                    "basic_rate": r.get("basic_rate") or 0.01
                })
            receipt.insert()
            receipt.submit()

    # 7. Move Item Prices from old to new item
    log("Move Item Prices from old to new item")
    item_prices = frappe.get_all(
        "Item Price",
        filters={"item_code": temp_item_code},
        fields=["*"]
    )
    for ip in item_prices:
        log(f" - Moving Item Price {ip.name} for Price List {ip.price_list}, rate {ip.price_list_rate}, min_qty {ip.min_qty}, UOM {ip.uom} from Item {temp_item_code} to {old_item_code}")
        if not dry_run:
            ip_doc = frappe.get_doc("Item Price", ip.name)
            ip_doc.item_code = old_item_code
            if ip_doc.uom == item_doc.stock_uom:
                ip_doc.uom = target_stock_uom
            try:
                ip_doc.save()
            except Exception as e:
                print(f"ERROR: Failed to save Item Price {ip_doc.name}: {e}")

    if not dry_run:
        frappe.db.commit()
        print(f"Item {old_item_code}: UOM/Batch migration completed successfully")


def change_item_uoms_and_has_batch_nos(input_filepath, expected_line_length=11, dry_run=True, verbose=True):
    """
    Batch processing for change_item_uom_and_has_batch_no using a CSV file with columns:
    item_code	item_name	 purchase_uom 	 conversion_factor 	stock_uom	new_stock_uom	 pack_size    	 pack_uom       	has_batch_no	new_has_batch_no	batch_type

    sudo bench execute microsynth.microsynth.purchasing.change_item_uoms_and_has_batch_nos --kwargs "{'input_filepath': '/mnt/erp_share/JPe/2026-05-07_Sanger_items_to_change.csv', 'dry_run': True, 'verbose': True}"
    sudo bench execute microsynth.microsynth.purchasing.change_item_uoms_and_has_batch_nos --kwargs "{'input_filepath': '/mnt/erp_share/JPe/2026-06-05_Oligo_items_to_change.csv', 'dry_run': True, 'verbose': True}"
    """
    with open(input_filepath, newline='', encoding='utf-8') as file:
        print(f"INFO: Update Items from '{input_filepath}' ...")
        csv_reader = csv.reader((l.replace('\0', '') for l in file), delimiter=";")  # replace NULL bytes (throwing an error)
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != expected_line_length:
                print(f"ERROR: Line '{line}' has length {len(line)}, but expected length {expected_line_length}. Going to continue.")
                continue
            item_code = line[0].strip()
            stock_uom = line[4].strip()
            new_stock_uom = line[5].strip() or None
            has_batch_no = line[8].strip()
            val = line[9].strip()
            new_has_batch_no = int(val) if val else None
            batch_type = line[10].strip() or None

            if new_stock_uom == "Carton":
                new_stock_uom = "Box"  # rename since Carton should only be used for purchase_uom, not stock_uom

            if verbose:
                print(f"\nProcessing Item {item_code}:")
            if (not new_stock_uom or new_stock_uom == stock_uom) and (new_has_batch_no is None or new_has_batch_no == has_batch_no) and not batch_type:
                if verbose:
                    print("No changes specified. Skipping.")
                continue
            if new_has_batch_no == 0 and batch_type in ("Generic", "Standard"):
                print(f"ERROR: Input conflict: Cannot set has_batch_no to 0 while batch_type is {batch_type}. Skipping.")
                continue
            try:
                change_item_uom_and_has_batch_no(
                    item_code=item_code,
                    expected_current_stock_uom=stock_uom,
                    new_stock_uom=new_stock_uom,
                    expected_current_has_batch_no=int(has_batch_no) if has_batch_no else None,
                    new_has_batch_no=new_has_batch_no,
                    batch_type=batch_type,
                    dry_run=dry_run,
                    verbose=verbose
                )
            except Exception as e:
                print(f"ERROR processing Item {item_code}: {e}: {traceback.format_exc()}")
                continue


def merge_duplicate_purchasing_items(dry_run=True):
    """
    Find and merge duplicate purchasing Items based on:
    supplier_part_no + supplier + supplier_name

    Newer Item is merged into older Item.
    Items with more than one Item Supplier are skipped.

    bench execute microsynth.microsynth.purchasing.merge_duplicate_purchasing_items --kwargs "{'dry_run': True}"
    """
    duplicates = frappe.db.sql("""
        SELECT
            `tabItem`.`name` AS `item_code`,
            `tabItem`.`creation` AS `creation`,
            `tabItem Supplier`.`supplier` AS `supplier`,
            `tabSupplier`.`supplier_name` AS `supplier_name`,
            `tabItem Supplier`.`supplier_part_no` AS `supplier_part_no`,
            `tabItem`.`stock_uom` AS `stock_uom`,
            `tabItem`.`is_stock_item` AS `is_stock_item`,
            `tabItem`.`has_serial_no` AS `has_serial_no`,
            `tabItem`.`has_batch_no` AS `has_batch_no`
        FROM `tabItem Supplier`
        INNER JOIN `tabItem`
            ON `tabItem`.`name` = `tabItem Supplier`.`parent`
        INNER JOIN `tabSupplier`
            ON `tabSupplier`.`name` = `tabItem Supplier`.`supplier`
        WHERE
            `tabItem`.`disabled` = 0
            AND `tabItem Supplier`.`supplier_part_no` IS NOT NULL
            AND `tabItem Supplier`.`supplier_part_no` != ''
            AND (
                `tabItem Supplier`.`supplier`,
                `tabSupplier`.`supplier_name`,
                `tabItem Supplier`.`supplier_part_no`
            ) IN (
                SELECT
                    `tabItem Supplier`.`supplier`,
                    `tabSupplier`.`supplier_name`,
                    `tabItem Supplier`.`supplier_part_no`
                FROM `tabItem Supplier`
                INNER JOIN `tabSupplier`
                    ON `tabSupplier`.`name` = `tabItem Supplier`.`supplier`
                WHERE
                    `tabItem Supplier`.`supplier_part_no` IS NOT NULL
                    AND `tabItem Supplier`.`supplier_part_no` != ''
                GROUP BY
                    `tabItem Supplier`.`supplier`,
                    `tabSupplier`.`supplier_name`,
                    `tabItem Supplier`.`supplier_part_no`
                HAVING
                    COUNT(DISTINCT `tabItem Supplier`.`parent`) >= 2
            )
        ORDER BY
            `tabItem Supplier`.`supplier_part_no`,
            `tabSupplier`.`supplier_name`,
            `tabItem`.`creation` ASC
    """, as_dict=True)

    if not duplicates:
        print("No duplicate purchasing items found.")
        return

    # Group by (supplier, supplier_name, supplier_part_no)
    groups = {}
    for row in duplicates:
        key = (
            row["supplier"],
            row["supplier_name"],
            row["supplier_part_no"],
        )
        groups.setdefault(key, []).append(row)

    for key, items in groups.items():
        _, supplier_name, supplier_part_no = key

        # Sort by creation (oldest first)
        items = sorted(items, key=lambda x: x["creation"])

        # Safety check: max 1 Item Supplier per Item
        skip_group = False
        for item in items:
            supplier_count = frappe.db.count(
                "Item Supplier",
                filters={"parent": item["item_code"]}
            )
            if supplier_count > 1:
                print(f"ERROR: Item '{item['item_code']}' has {supplier_count} Item Suppliers. "
                    f"Skipping merge for supplier_part_no='{supplier_part_no}' "
                    f"(Supplier='{supplier_name}')")
                skip_group = True
                break

        if skip_group:
            continue
        target_item = items[0]["item_code"]

        for row in items[1:]:
            source_item = row["item_code"]

            # Validate compatibility
            target_row = items[0]
            mismatch_fields = []
            for field in (
                "stock_uom",
                "is_stock_item",
                "has_serial_no",
                "has_batch_no",
            ):
                if row[field] != target_row[field]:
                    mismatch_fields.append(
                        f"{field}: '{row[field]}' != '{target_row[field]}'"
                    )
            if mismatch_fields:
                print(
                    f"ERROR: Cannot merge Item '{source_item}' INTO '{target_item}'. "
                    f"Incompatible fields: {', '.join(mismatch_fields)}"
                )
                continue

            message = (
                f"Merging Item '{source_item}' INTO '{target_item}' "
                f"(Supplier: {supplier_name}, Part No: {supplier_part_no})"
            )
            if dry_run:
                print("[DRY RUN] " + message)
            else:
                print(message)
                frappe.rename_doc(
                    "Item",
                    source_item,
                    target_item,
                    merge=True,
                    force=True
                )
    if dry_run:
        print("Dry run completed. No Items were merged.")
    else:
        print("Duplicate purchasing item merge completed.")


def fix_item_default_warehouses(dry_run=True):
    """
    Fix Item Default.default_warehouse where the warehouse company
    does not match Item Default.company.

    Warehouse chosen: "Stores - {Company.abbr}"

    :param dry_run: If True, only print intended changes

    bench execute microsynth.microsynth.purchasing.fix_item_default_warehouses --kwargs "{'dry_run': True}"
    """
    print("Starting Item Default warehouse check")
    print("Dry run:", dry_run)
    print("-" * 60)

    # Fetch company abbreviations once
    companies = frappe.get_all(
        "Company",
        fields=["name", "abbr"]
    )
    company_abbr_map = {c.name: c.abbr for c in companies}

    # Fetch enabled Purchasing items
    raw_items = frappe.get_all(
        "Item",
        filters={
            "disabled": 0,
            "item_group": "Purchasing"
        },
        fields=["name"]
    )
    items = [i["name"] for i in raw_items]
    print(f"Found {len(items)} enabled Purchasing items")

    if not items:
        print("Nothing to do")
        return

    # Fetch all relevant Item Defaults
    item_defaults = frappe.get_all(
        "Item Default",
        filters={
            "parent": ["in", items]
        },
        fields=["name", "parent", "company", "default_warehouse"]
    )
    print(f"Found {len(item_defaults)} Item Default records")
    print("-" * 60)
    fixes = 0

    for d in item_defaults:
        if not d.default_warehouse:
            continue
        # Get warehouse company
        wh_company = frappe.db.get_value(
            "Warehouse",
            d.default_warehouse,
            "company"
        )
        if not wh_company:
            raise Exception(
                f"Warehouse '{d.default_warehouse}' has no company set"
            )
        # Compare companies
        if wh_company == d.company:
            continue

        # Determine correct warehouse
        abbr = company_abbr_map.get(d.company)
        if not abbr:
            raise Exception(
                f"No abbreviation found for company '{d.company}'"
            )
        target_warehouse = f"Stores - {abbr}"

        if not frappe.db.exists("Warehouse", target_warehouse):
            raise Exception(f"Expected warehouse '{target_warehouse}' does not exist")

        print(
            f"Item: {d.parent} | "
            f"Item Default: {d.name} | "
            f"Company: {d.company} | "
            f"Warehouse: {d.default_warehouse} -> {target_warehouse}"
        )
        if not dry_run:
            frappe.db.set_value(
                "Item Default",
                d.name,
                "default_warehouse",
                target_warehouse
            )
        fixes += 1

    print("-" * 60)
    print(f"Total Item Defaults {'to be fixed' if dry_run else 'fixed'}: {fixes}")
    print("Done.")


def purchase_order_before_save(doc, event):
    has_material_request = False

    for item in doc.items:
        if item.material_request:
            has_material_request = True
            break

    if not has_material_request:
        frappe.throw("This Purchase Order is <b>not</b> linked to any Material Request. Please go to the <b>Material Request Overview</b> and ensure to create the Purchase Order from there using the <b>Create Purchase Order</b> button.")


def report_purchase_receipt_drafts(company="Microsynth AG"):
    """
    Check if there is at least one Purchase Receipt in Draft status.
    If yes, report all Purchase Receipts in Draft Status to the Purchasing department.
    This function is executed by a cronjob each friday at 5:42 am.

    # Notify Purchasing department about Purchase Receipt Drafts
    42 5 * * 5 cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.microsynth.purchasing.report_purchase_receipt_drafts --kwargs "{'company': 'Microsynth AG'}"

    bench execute microsynth.microsynth.purchasing.report_purchase_receipt_drafts --kwargs "{'company': 'Microsynth AG'}"
    """
    purchase_receipt_drafts = frappe.get_all("Purchase Receipt", filters=[['docstatus', '=', '0'], ['company', '=', company]], fields=['name', 'title', 'creation', 'owner'])
    if len(purchase_receipt_drafts):
        pr_draft_details = ""
        for pr in purchase_receipt_drafts:
            url = f"https://erp.microsynth.local/app/purchase-receipt/{pr['name']}"
            pr_draft_details += f"<br><a href={url}>{pr['name']}</a>: {pr['title']}, created {pr['creation']} by {pr['owner']}"

        email_template = frappe.get_doc("Email Template", "Purchase Receipt Drafts to be submitted")
        rendered_content = frappe.render_template(email_template.response, {'pr_draft_details': pr_draft_details})
        send_email_from_template(email_template, rendered_content)


def backfill_item_price_uom(dry_run=True, verbose=True):
    """
    Populate missing UOM in Item Price records using:
    - purchase_uom (preferred)
    - stock_uom (fallback)

    Only considers Items in Item Group "Purchasing".

    :param dry_run: If True, no changes are written to DB
    :param verbose: If True, prints detailed output

    bench execute microsynth.microsynth.purchasing.backfill_item_price_uom --kwargs "{'dry_run': True, 'verbose': True}"
    """
    # Step 1: Get all relevant Items
    items = frappe.get_all(
        "Item",
        filters={"item_group": "Purchasing"},
        fields=["name", "purchase_uom", "stock_uom"]
    )
    if verbose:
        print(f"Found {len(items)} items in 'Purchasing' group")

    updated = 0
    skipped = 0

    for item in items:
        uom = item.purchase_uom or item.stock_uom

        if not uom:
            if verbose:
                print(f"[SKIP] Item {item.name}: no purchase_uom and no stock_uom")
            skipped += 1
            continue

        # Step 2: Find Item Prices without UOM
        prices = frappe.get_all(
            "Item Price",
            filters={
                "item_code": item.name,
                "uom": ["in", ["", None]]
            },
            fields=["name", "price_list", "min_qty", "price_list_rate", "item_code", "currency"]
        )
        if not prices:
            if verbose:
                print(f"[SKIP] Item {item.name}: no Item Price records with missing UOM")
            skipped += 1
            continue

        for price in prices:
            if verbose:
                print(f"[UPDATE] Item Price {price.name} of Item {price.item_code} with rate {price.price_list_rate} {price.currency} and min qty {price.min_qty}: set uom = {uom}")
            if not dry_run:
                frappe.db.set_value("Item Price", price.name, "uom", uom)
            updated += 1

    if not dry_run:
        frappe.db.commit()

    print("---- Summary ----")
    print(f"Updated Item Prices: {updated}")
    print(f"Skipped Items: {skipped}")
    print(f"Dry Run: {dry_run}")


def purchase_receipt_before_submit(doc, event):
    """
    Prevent submitting a Purchase Receipt that leads to total Item quantity higher than the Item quantity on the linked Purchase Order.
    """
    for item in doc.items:
        if not item.purchase_order or not item.item_code:
            continue

        po_qty = frappe.db.get_value(
            "Purchase Order Item",
            {
                "parent": item.purchase_order,
                "item_code": item.item_code
            },
            "qty"
        ) or 0

        # Sum of already submitted Purchase Receipts for this PO Item
        already_received_qty = frappe.db.sql(
            """
            SELECT
                SUM(`tabPurchase Receipt Item`.`received_qty`)
            FROM
                `tabPurchase Receipt Item`
            JOIN
                `tabPurchase Receipt`
                ON `tabPurchase Receipt`.`name` = `tabPurchase Receipt Item`.`parent`
            WHERE
                `tabPurchase Receipt Item`.`purchase_order` = %s
                AND `tabPurchase Receipt Item`.`item_code` = %s
                AND `tabPurchase Receipt`.`docstatus` = 1
                AND `tabPurchase Receipt`.`name` != %s
            """,
            (item.purchase_order, item.item_code, doc.name)
        )[0][0] or 0

        # Total received qty if this receipt is submitted
        total_received = already_received_qty + item.received_qty

        if total_received > po_qty:
            frappe.throw(
                f"Cannot submit Purchase Receipt {doc.name} because it would lead to total received quantity {total_received} higher than ordered quantity {po_qty} for Item {item.item_code} in Purchase Order {item.purchase_order}. Please use the button <b>View > Related Documents</b> to check."
            )
