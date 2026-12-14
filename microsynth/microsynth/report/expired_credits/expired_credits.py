# Copyright (c) 2025, Microsynth, libracore and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import json
import traceback
import frappe
from frappe.utils import today
from microsynth.microsynth.credits import reverse_credit
from microsynth.microsynth.report.customer_credits.customer_credits import get_data as get_customer_credits


def get_columns():
    return [
        {"label": "Credit Account", "fieldname": "name", "fieldtype": "Link", "options": "Credit Account", "width": 100},
        {"label": "Account Name", "fieldname": "account_name", "fieldtype": "Data", "width": 230},
        {"label": "Type", "fieldname": "account_type", "fieldtype": "Data", "width": 100},
        {"label": "Customer", "fieldname": "customer", "fieldtype": "Link", "options": "Customer", "width": 80},
        {"label": "Customer Name", "fieldname": "customer_name", "fieldtype": "Data", "width": 220},
        {"label": "Contact", "fieldname": "contact_person", "fieldtype": "Link", "options": "Contact", "width": 80},
        {"label": "Company", "fieldname": "company", "fieldtype": "Link", "options": "Company", "width": 155},
        {"label": "Currency", "fieldname": "currency", "fieldtype": "Link", "options": "Currency", "width": 70},
        {"label": "Given amount", "fieldname": "given_amount", "fieldtype": "Currency", "options": "currency", "width": 100},
        {"label": "Remaining amount", "fieldname": "remaining_amount", "fieldtype": "Currency", "options": "currency", "width": 125},
        {"label": "Expiry Date", "fieldname": "expiry_date", "fieldtype": "Date", "width": 85},
        {"label": "Status", "fieldname": "status", "fieldtype": "Data", "width": 75},
        {"label": "Created by", "fieldname": "owner", "fieldtype": "Link", "options": "User", "width": 150},
        {"label": "Cancel", "fieldname": "cancel_action", "fieldtype": "HTML", "width": 65},
    ]


def get_data(filters):
    filters['expiry_date_before'] = filters.get("expiry_date_before") or today()
    company = filters.get("company")
    customer = filters.get("customer")
    contact_person = filters.get("contact_person")

    conditions = [
        "`account_type` = 'Enforced Credit'",
        "IFNULL(`expiry_date`, '9999-12-31') < %(expiry_date_before)s"
    ]
    if company:
        conditions.append("`company` = %(company)s")
    if customer:
        conditions.append("`customer` = %(customer)s")
    if contact_person:
        conditions.append("`contact_person` = %(contact_person)s")

    where_clause = " AND ".join(conditions)

    rows = frappe.db.sql(f"""
        SELECT
            `name`,
            `account_name`,
            `account_type`,
            `customer`,
            `customer_name`,
            `contact_person`,
            `company`,
            `currency`,
            `expiry_date`,
            `status`,
            `owner`
        FROM `tabCredit Account`
        WHERE {where_clause}
        ORDER BY `expiry_date` ASC
    """, filters, as_dict=True)

    if not rows:
        return []

    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    if not credit_item_code:
        frappe.msgprint("Please define a credit item in the Microsynth Settings.")
        return []

    credit_accounts = [row.name for row in rows]

    deposit_rows = frappe.db.sql(f"""
        SELECT
            `tabSales Invoice`.`credit_account`,
            SUM(`tabSales Invoice Item`.`net_amount`) AS `amount`
        FROM `tabSales Invoice`
        INNER JOIN `tabSales Invoice Item`
            ON `tabSales Invoice Item`.`parent` = `tabSales Invoice`.`name`
        WHERE
            `tabSales Invoice`.`docstatus` = 1
            AND `tabSales Invoice`.`credit_account` IN ({",".join(["%s"] * len(credit_accounts))})
            AND `tabSales Invoice Item`.`item_code` = %s
        GROUP BY `tabSales Invoice`.`credit_account`
    """, tuple(credit_accounts + [credit_item_code]), as_dict=True)
    given_map = {d.credit_account: d.amount for d in deposit_rows}

    allocation_rows = frappe.db.sql(f"""
        SELECT
            `deposit_invoice`.`credit_account`,
            SUM(
                IF(`tabSales Invoice`.`is_return` = 1, 1, -1)
                * `tabSales Invoice Customer Credit`.`allocated_amount`
            ) AS `amount`
        FROM `tabSales Invoice Customer Credit`
        INNER JOIN `tabSales Invoice`
            ON `tabSales Invoice Customer Credit`.`parent` = `tabSales Invoice`.`name`
        INNER JOIN `tabSales Invoice` AS `deposit_invoice`
            ON `deposit_invoice`.`name` = `tabSales Invoice Customer Credit`.`sales_invoice`
        WHERE
            `tabSales Invoice`.`docstatus` = 1
            AND `deposit_invoice`.`docstatus` = 1
            AND `deposit_invoice`.`credit_account` IN ({",".join(["%s"] * len(credit_accounts))})
        GROUP BY `deposit_invoice`.`credit_account`
    """, tuple(credit_accounts), as_dict=True)
    used_map = {a.credit_account: abs(a.amount or 0) for a in allocation_rows}

    data = []
    for r in rows:
        given_amount = given_map.get(r.name, 0) or 0
        used_amount = used_map.get(r.name, 0) or 0
        remaining_amount = given_amount - used_amount
        if remaining_amount > 0:
            data.append({
                "name": r.name,
                "account_name": r.account_name,
                "account_type": r.account_type,
                "customer": r.customer,
                "customer_name": r.customer_name,
                "contact_person": r.contact_person,
                "company": r.company,
                "currency": r.currency,
                "given_amount": given_amount,
                "remaining_amount": remaining_amount,
                "expiry_date": r.expiry_date,
                "status": r.status,
                "owner": r.owner,
                "cancel_action": (
                    "<button class='btn btn-danger btn-xs cancel-credit' "
                    f"data-ca='{r.name}' data-exp='{r.expiry_date}'>Cancel</button>"
                ),
            })
    return data


def execute(filters=None):
    if not filters:
        filters = {}
    columns = get_columns()
    data = get_data(filters)
    return columns, data


def get_outstanding_credit(sales_invoice_doc):
    """
    Helper function to get the outstanding credit amount for a given deposit Sales Invoice.
    """
    if not sales_invoice_doc.credit_account:
        frappe.throw("Sales Invoice does not have a linked Credit Account.")
    filters = {
        "credit_account": sales_invoice_doc.credit_account,
        "company": sales_invoice_doc.company,
        "customer": sales_invoice_doc.customer,
    }
    credit_data = get_customer_credits(filters)
    for row in credit_data:
        if row.get('sales_invoice') == sales_invoice_doc.name:
            return row.get('outstanding') or 0.0
    frappe.throw(f"Outstanding credit amount for Sales Invoice {sales_invoice_doc.name} not found.")


def cancel_internal_deposit_invoice(sales_invoice_id):
    """
    Create a partial Credit Note for the unspent portion of the given deposit
    Sales Invoice and create the reversing Journal Entry via reverse_credit.

    Logic:
    - determine the unspent credit based on the Sales Invoice outstanding_amount
    - if there is an unspent amount, call reverse_credit(sales_invoice, net_amount)
      which will create the Credit Note (partial return) and create a reversing JV
      referencing the original Sales Invoice.
    - returns a dict with result and any errors
    """
    result = {'sales_invoice': sales_invoice_id, 'credit_note': None, 'reversing_journal_entry': None, 'errors': []}
    try:
        sales_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice_id)
    except Exception as e:
        result['errors'].append(f"Sales Invoice not found: {e}")
        return result

    if sales_invoice_doc.docstatus != 1:
        result['errors'].append("Sales Invoice not submitted")
        return result

    already_returned = frappe.db.exists(
        "Sales Invoice",
        {"docstatus": 1, "is_return": 1, "return_against": sales_invoice_id}
    )
    if already_returned:
        result['errors'].append("Sales Invoice already returned; skipping duplicate cancellation")
        return result

    # Determine unspent credit.
    net_amount_to_return = get_outstanding_credit(sales_invoice_doc)
    if net_amount_to_return <= 0:
        result['errors'].append("No unspent credit to return")
        return result
    try:
        # Reuse existing logic in reverse_credit which creates a Credit Note for the
        # requested net_amount and creates the necessary reversing Journal Entry.
        credit_note_name = reverse_credit(sales_invoice_id, net_amount_to_return)
        result['credit_note'] = credit_note_name

        # Attempt to find the reversing Journal Entry created by reverse_credit
        jvs = frappe.get_all("Journal Entry",
                             filters={'user_remark': ("Reverse Credit for {0}".format(sales_invoice_id))},
                             fields=['name'])
        if jvs:
            # return the first found reversing JV name
            result['reversing_journal_entry'] = jvs[0]['name']
    except Exception as e:
        frappe.log_error(message=traceback.format_exc(), title="expired_credits.cancel_internal_deposit_invoice:reverse_credit_error")
        result['errors'].append(f"Failed to reverse credit for Sales Invoice {sales_invoice_id}: {e}")

    return result


@frappe.whitelist()
def cancel_credit_account(credit_account_id):
    """
    Cancel an Enforced Credit Account by creating Credit Notes for related deposit
    Sales Invoices and disabling the Credit Account.

    Steps:
    - validate Credit Account is Enforced Credit
    - find deposit Sales Invoices (credit item) linked to this Credit Account (submitted)
    - for each deposit Sales Invoice: call cancel_internal_deposit_invoice
    - set Credit Account status to 'Disabled'
    """
    try:
        credit_account_doc = frappe.get_doc("Credit Account", credit_account_id)
    except Exception as e:
        frappe.throw(f"Credit Account '{credit_account_id}' not found: {e}")

    if credit_account_doc.account_type != "Enforced Credit":
        frappe.throw("Only Enforced Credit Accounts can be cancelled via this method.")

    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    if not credit_item_code:
        frappe.throw("Please define a credit item in the Microsynth Settings.")

    # Find deposit Sales Invoices that belong to this Credit Account and contain the credit item
    sql = """
        SELECT DISTINCT si.name AS invoice_name
        FROM `tabSales Invoice` si
        JOIN `tabSales Invoice Item` sii ON sii.parent = si.name
        WHERE si.docstatus = 1
          AND si.credit_account = %s
          AND sii.item_code = %s
    """
    deposit_invoices = frappe.db.sql(sql, (credit_account_id, credit_item_code), as_dict=True)

    if deposit_invoices:
        invoice_names = tuple(row.get('invoice_name') for row in deposit_invoices if row.get('invoice_name'))
        returned_invoices = frappe.db.sql(
            """
            SELECT DISTINCT return_against AS invoice_name
            FROM `tabSales Invoice`
            WHERE docstatus = 1
              AND is_return = 1
              AND return_against IN ({})
            """.format(", ".join(["%s"] * len(invoice_names))),
            invoice_names,
            as_dict=True,
        ) if invoice_names else []
        returned_names = {row.get('invoice_name') for row in returned_invoices}
    else:
        returned_names = set()

    results = {'processed_invoices': [], 'skipped_invoices': [], 'errors': []}

    for invoice_row in deposit_invoices:
        invoice_name = invoice_row.get('invoice_name')
        if not invoice_name:
            continue
        if invoice_name in returned_names:
            results['skipped_invoices'].append({'sales_invoice': invoice_name, 'reason': 'already returned'})
            continue
        try:
            res = cancel_internal_deposit_invoice(invoice_name)
            if res.get('errors'):
                results['skipped_invoices'].append({'sales_invoice': invoice_name, 'reason': res.get('errors')[0] if res.get('errors') else 'skipped'})
            else:
                results['processed_invoices'].append({'sales_invoice': invoice_name, 'credit_note': res.get('credit_note')})
        except Exception as e:
            frappe.log_error(message=traceback.format_exc(), title="expired_credits.cancel_credit_account:process_invoice_error")
            results['errors'].append({invoice_name: str(e)})

    # After attempting to cancel related invoices, disable the Credit Account
    try:
        credit_account_doc.status = 'Disabled'
        credit_account_doc.save()
    except Exception as e:
        frappe.log_error(message=traceback.format_exc(), title="expired_credits.cancel_credit_account:disable_ca_error")
        results['errors'].append(f"Failed to disable Credit Account: {e}")

    return results


def cancel_promo_credit_accounts(credit_account_ids):
    """
    Cancel multiple promotional credit accounts.
    """
    if isinstance(credit_account_ids, str):
        credit_account_ids = json.loads(credit_account_ids)

    for ca_id in credit_account_ids:
        cancel_credit_account(ca_id)
