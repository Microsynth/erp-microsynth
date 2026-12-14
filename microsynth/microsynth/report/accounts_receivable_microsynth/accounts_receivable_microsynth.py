# Copyright (c) 2023-2026, Microsynth, libracore and contributors and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import frappe
from frappe import _
from erpnext.accounts.report.accounts_receivable.accounts_receivable import ReceivablePayableReport

def execute(filters=None):
    columns, data = [], []

    # raw data
    args = {
        "account_type": "Receivable",
        "party_type": "Customer",
        "naming_by": ["Selling Settings", "cust_master_name"],
        "party": [filters.get("customer")] if filters.get("customer") else []
    }
    columns, data, unused, chart, unused2, skip_total_row = ReceivablePayableReport(filters).run(args)

    if len(data) == 0:
        return columns, data

    currency = data[0]['currency']
    for d in data:
        if d.get('currency') and d['currency'] != currency:
            frappe.msgprint("Currency differs for {0}: ".format(d['voucher_no']))
            return columns, []

    # extend columns
    new_columns = []
    column_widths = {
        'posting_date': 110,
        'party': 100,
        'voucher_no': 160,
        'invoiced_amount': 140,
        'age': 100
    }
    for c in columns:
        # skip range columns
        if c['fieldname'].startswith("range") \
            or c['fieldname'] == "customer_primary_contact" \
            or c['fieldname'] == "voucher_type" \
            or c['fieldname'] == "due_date":
            continue
        # skip currency column
        if c['fieldname'] == "currency":
            continue

        # insert external debtor number
        if c['fieldname'] == "party":
            new_columns.append({
                'fieldtype': 'Data',
                'fieldname': 'ext_customer',
                'label': "Ext. Debtor",
                'width': 100
            })

        # insert contact id
        if c['fieldname'] == "voucher_no":
            new_columns.append({
                'fieldtype': 'Data',
                'fieldname': 'contact_person',
                'label': "Contact Person",
                'width': 90
            })

        if c['fieldname'] in column_widths:
            c['width'] = column_widths[c['fieldname']]
        new_columns.append(c)

    target_order = ['posting_date', 'ext_customer', 'party', 'contact_person', 'voucher_no', 'invoiced', 'paid',
        'credit_note', 'outstanding', 'po_no', 'territory', 'customer_group', 'remarks', 'age']
    sorted_columns = []
    for t in target_order:
        for c in new_columns:
            if c['fieldname'] == t:
                sorted_columns.append(c)

    sorted_columns.append({
        'fieldtype': 'Currency',
        'fieldname': 'doc_outstanding',
        'label': "Outstanding in Document Currency",
        'options': "doc_currency",
        'width': 140
    })

    # extend data
    for d in data:
        d['ext_customer'] = frappe.get_cached_value("Customer", d['party'], 'ext_debitor_number')
        if d['voucher_type'] == "Sales Invoice":
            d['contact_person'] = frappe.get_value("Sales Invoice", d['voucher_no'], 'contact_person')

    # group by external debtor number or customer if there is no external debtor number
    external_debtors = []
    individual_customers = []
    output = []
    overall_totals = {
        'invoiced': 0,
        'paid': 0,
        'credit_note': 0,
        'outstanding': 0,
        'doc_outstanding': 0,
        'doc_currency': None
    }

    doc_currency = frappe.get_value("Account", filters.get("party_account"), 'account_currency') if filters.get("party_account") else None

    for d in data:
        if d['ext_customer'] and d['ext_customer'] not in external_debtors:
            external_debtors.append(d['ext_customer'])

        if not(d['ext_customer']) and d['party'] not in individual_customers:
            individual_customers.append(d['party'])

        # in case of specific account, collect document outstanding amount
        if filters.get("party_account") and d.get("voucher_no"):
            d['doc_outstanding'] = get_foreign_currency_outstanding(
                docname=d.get("voucher_no"),
                account=filters.get("party_account"),
                date=filters.get("report_date"),
                party=d["party"]
            )
            d['doc_currency'] = doc_currency

    # group by external debtor number
    for c in sorted(external_debtors or []):
        customer_totals = {
            'invoiced': 0,
            'paid': 0,
            'credit_note': 0,
            'outstanding': 0,
            'doc_outstanding': 0,
            'doc_currency': None
        }

        for d in data:
            customer = d['ext_customer']
            if customer == c:
                output.append(d)

                customer_totals['invoiced'] += d['invoiced']
                customer_totals['paid'] += d['paid']
                customer_totals['credit_note'] += d['credit_note']
                customer_totals['outstanding'] += d['outstanding']
                customer_totals['doc_outstanding'] += d.get('doc_outstanding') or 0
                customer_totals['doc_currency'] = d.get("doc_currency")

                overall_totals['invoiced'] += d['invoiced']
                overall_totals['paid'] += d['paid']
                overall_totals['credit_note'] += d['credit_note']
                overall_totals['outstanding'] += d['outstanding']
                overall_totals['doc_outstanding'] += d.get('doc_outstanding') or 0
                overall_totals['doc_currency'] = d.get('doc_currency')

        output.append({
            'ext_customer': "<b>{0}</b>".format(c),
            'invoiced': customer_totals['invoiced'],
            'paid': customer_totals['paid'],
            'credit_note': customer_totals['credit_note'],
            'outstanding': customer_totals['outstanding'],
            'doc_outstanding': customer_totals.get('doc_outstanding') if customer_totals.get('doc_currency') else None,
            'doc_currency': customer_totals.get('doc_currency'),
            'currency': currency
        })

    # group by customer if there is no external debtor number
    for c in sorted(individual_customers or []):
        customer_totals = {
            'invoiced': 0,
            'paid': 0,
            'credit_note': 0,
            'outstanding': 0,
            'doc_outstanding': 0,
            'doc_currency': None
        }
        for d in data:
            customer = d['party'] if 'party' in d else d['customer_name']
            if customer == c:
                output.append(d)
                customer_totals['invoiced'] += d['invoiced']
                customer_totals['paid'] += d['paid']
                customer_totals['credit_note'] += d['credit_note']
                customer_totals['outstanding'] += d['outstanding']
                customer_totals['doc_outstanding'] += d.get('doc_outstanding') or 0
                customer_totals['doc_currency'] = d.get('doc_currency')

                overall_totals['invoiced'] += d['invoiced']
                overall_totals['paid'] += d['paid']
                overall_totals['credit_note'] += d['credit_note']
                overall_totals['outstanding'] += d['outstanding']
                overall_totals['doc_outstanding'] += d.get('doc_outstanding') or 0
                overall_totals['doc_currency'] = d.get('doc_currency')

        output.append({
            'party': "<b>{0}</b>".format(c),
            'invoiced': customer_totals['invoiced'],
            'paid': customer_totals['paid'],
            'credit_note': customer_totals['credit_note'],
            'outstanding': customer_totals['outstanding'],
            'doc_outstanding': customer_totals.get('doc_outstanding') if customer_totals.get('doc_currency') else None,
            'doc_currency': customer_totals.get('doc_currency'),
            'currency': currency
        })

    # overall total
    output.append({
        'party': "<b>{0}</b>".format(_("Total")),
        'invoiced': overall_totals['invoiced'],
        'paid': overall_totals['paid'],
        'credit_note': overall_totals['credit_note'],
        'outstanding': overall_totals['outstanding'],
        'doc_outstanding': overall_totals['doc_outstanding'] if overall_totals.get('doc_currency') else None,
        'doc_currency': overall_totals.get('doc_currency'),
        'currency': currency
    })

    return sorted_columns, output #sorted(data, key= lambda x: x['ext_customer'] or "" )

def get_foreign_currency_outstanding(docname, account, date, party):
    #sql_query = """
    #    SELECT IFNULL((SUM(`debit_in_account_currency`) - SUM(`credit_in_account_currency`)), 0) AS `outstanding`
    #    FROM `tabGL Entry`
    #    WHERE
    #        (`voucher_no` = "{docname}" OR `against_voucher` = "{docname}")
    #        AND `account` = "{account}"
    #        AND `party` = "{party}"
    #        AND `posting_date` <= "{date}";
    #    """.format(docname=docname, account=account, date=date, party=party)

    sql_query = """
        SELECT IFNULL((SUM(`debit_in_account_currency`) - SUM(`credit_in_account_currency`)), 0) AS `outstanding`
        FROM `tabGL Entry`
        WHERE
            (`voucher_no` IN (
                SELECT `voucher_no`
                FROM `tabGL Entry`
                WHERE `debit` > 0 AND `voucher_no` = "{docname}" AND `account` = "{account}"
                UNION SELECT `against_voucher`
                FROM `tabGL Entry`
                WHERE `credit` > 0 AND `voucher_no` = "{docname}" AND `account` = "{account}"
            ) OR `against_voucher` IN (
                SELECT `voucher_no`
                FROM `tabGL Entry`
                WHERE `debit` > 0 AND `voucher_no` = "{docname}" AND `account` = "{account}"
                UNION SELECT `against_voucher`
                FROM `tabGL Entry`
                WHERE `credit` > 0 AND `voucher_no` = "{docname}" AND `account` = "{account}"
            ))
            AND `account` = "{account}"
            AND `party` = "{party}"
            AND `posting_date` <= "{date}";
        """.format(docname=docname, account=account, date=date, party=party)

    return frappe.db.sql(sql_query, as_dict=True)[0]['outstanding']
