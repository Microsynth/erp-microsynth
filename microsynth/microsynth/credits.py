# Copyright (c) 2021-2025, Microsynth, libracore and contributors
# License: GNU General Public License v3. See license.txt

import json
import base64
from datetime import date, datetime, timedelta
import frappe
from frappe import _
from frappe.utils import nowdate, getdate, add_days, formatdate
from frappe.utils.data import today
from frappe.utils import flt, cint, get_link_to_form
from erpnext.accounts.doctype.sales_invoice.sales_invoice import (SalesInvoice, make_sales_return)
from microsynth.microsynth.naming_series import get_naming_series
from microsynth.microsynth.utils import (get_alternative_account,
                                         get_alternative_income_account,
                                         send_email_from_template,
                                         has_webshop_service)
from microsynth.microsynth.doctype.credit_account.credit_account import create_credit_account
from microsynth.microsynth.report.customer_credits.customer_credits import (
    build_transactions_with_running_balance,
    get_data as get_customer_credits
)


def get_available_credits(customer, company, credit_type):
    """
    Wrapper around get_customer_credits / customer_credits.get_data to return only available credits for a customer, company and credit_type. Excludes unpaid deposits.
    Returns the complete entry line of the customer credit report.
    """
    customer_credits = get_customer_credits({'customer': customer, 'company': company, 'credit_type': credit_type, 'exclude_unpaid_deposits': True})
    return customer_credits


## TODO: replace this function with a has_credit_account function that checks if there is at least one credit account for the customer
@frappe.whitelist()
def has_credits(customer, credit_type=None):
    """
    Called in customer.js
    """
    # get all companies
    companies = frappe.get_all("Company", fields=['name'])
    # loop through the companies and call get_available_credits
    for company in companies:
        available_credits = get_available_credits(customer, company['name'], credit_type)
        if len(available_credits) > 0:
            return True
    return False


#TODO: drop this function once the print format does not need total credit anymore
def get_total_credit(customer, company, credit_type):
    """
    Return the total credit amount available to a customer for the specified company and credit_type. Returns None if there is no credit account.

    Run
    bench execute microsynth.microsynth.credits.get_total_credit --kwargs "{ 'customer': '1194', 'company': 'Microsynth AG', 'credit_type': 'Project' }"
    """
    available_credits = get_available_credits(customer, company, credit_type)

    if len(available_credits) == 0:
        return None

    total = 0
    for credit in available_credits:
        if not 'outstanding' in credit:
            continue
        total = total + credit['outstanding']
    return total


def get_applicable_customer_credits(customer, company, credit_accounts):
    """
    Return the customer credits for the specified credit accounts. Excludes unpaid deposits.
    Run
    bench execute microsynth.microsynth.credits.get_applicable_customer_credits --kwargs "{ 'customer': '12636', 'company': 'Microsynth AG', 'credit_accounts': [ 'CA-000129', 'CA-001061', 'CA-001239' ] }"
    """
    raw_customer_credits = get_customer_credits({'customer': customer, 'company': company, 'credit_accounts': credit_accounts, 'exclude_unpaid_deposits': True})

    applicable_credits = []

    for credit in raw_customer_credits:
        if 'outstanding' in credit and flt(credit['outstanding']) >= 0.01:
            if credit['credit_account'] in credit_accounts:
                applicable_credits.append(credit)

    def get_account_type_priority(account_type):
        # Priority for allocation: Enforced Credit -> Legacy -> Standard/other
        priority = {
            'Enforced Credit': 0,
            'Legacy': 1,
            'Standard': 2
        }
        return priority.get(account_type, 2)

    applicable_credits.sort(
        key=lambda credit: (
            get_account_type_priority(credit.get('account_type')),
            credit.get('date') or date.min,
            credit.get('creation') or datetime.min,
        )
    )

    return applicable_credits


def get_credit_account_balance(credit_account_id):
    """
    Get the current balance of the given Credit Account.
    """
    credit_account_doc = frappe.get_doc("Credit Account", credit_account_id)
    filters = {
        'credit_account': credit_account_id,
        'company': credit_account_doc.company,
        'customer': credit_account_doc.customer,
        'exclude_unpaid_deposits': True
    }
    transactions = build_transactions_with_running_balance(filters)

    current_balance = transactions[-1].get('balance') if len(transactions) > 0 else 0.0

    return round(current_balance, 2)


def get_credit_accounts(sales_order_id):
    """
    Return the credit accounts defined in the Sales Order.

    Run
    bench execute microsynth.microsynth.credits.get_credit_accounts --kwargs "{ 'sales_order_id': 'SO-BAL-25043861' }"
    """
    credit_accounts = frappe.get_all("Credit Account Link",
                                        filters={'parent': sales_order_id, 'parenttype': 'Sales Order'},
                                        fields=['credit_account'],
                                        order_by='idx asc')

    return [ account['credit_account'] for account in credit_accounts ]


def allocate_credits(sales_invoice_doc):
    """
    Allocate the matching customer credit (Project / non-Project) to the given Sales Invoice.
    """
    if frappe.get_value("Customer", sales_invoice_doc.customer, "customer_credits") == 'blocked':
        return sales_invoice_doc

    # get list of applicable credit accounts
    if sales_invoice_doc.get('override_credit_accounts'):
        credit_account_ids = [entry.credit_account for entry in sales_invoice_doc.override_credit_accounts]
    else:
        sales_order_ids = set()
        for item in  sales_invoice_doc.items:
            if item.sales_order:
                sales_order_ids.add(item.sales_order)

        if len(sales_order_ids) == 0:
            return sales_invoice_doc
        if len(sales_order_ids) > 1:
            frappe.throw(f"Cannot allocate credits for Sales Invoice '{sales_invoice_doc.name}': Multiple Sales Orders found:\n{', '.join(list(sales_order_ids))}", "Allocate Credits Error")

        credit_account_ids = get_credit_accounts(sales_order_ids.pop())

    # get applicable customer credits
    raw_customer_credits = get_applicable_customer_credits(sales_invoice_doc.customer, sales_invoice_doc.company, credit_account_ids)
    # ensure to only alllocate Active Credit Accounts
    customer_credits = [
        credit
        for credit in raw_customer_credits
        if credit.get('credit_account_status') != 'Disabled'
    ]
    # # total_customer_credit is needed only for the print format --> refactor later
    # total_customer_credit = get_total_credit(sales_invoice_doc.customer, sales_invoice_doc.company, credit_type)

    if len(customer_credits) > 0:
        if hasattr(sales_invoice_doc, 'customer_credits') and sales_invoice_doc.customer_credits and len(sales_invoice_doc.customer_credits) > 0:
            for credit_entry in sales_invoice_doc.customer_credits:
                # Substract allocated amount of credit_entry from Additional Discount Amount before deleting already existing credit entries
                sales_invoice_doc.discount_amount -= credit_entry.allocated_amount
                if sales_invoice_doc.discount_amount < 0:
                    frappe.log_error(message=f"Negative Additional Discount Amount on Sales Invoice '{sales_invoice_doc.name}'", title="credits.allocate_credits")
            # Delete already existing customer credit entries on the Sales Invoice
            sales_invoice_doc.customer_credits = []
            sales_invoice_doc.save()
        invoice_amount = sales_invoice_doc.net_total
        allocated_amount = 0

        for credit in customer_credits:       # customer_credits is sorted by the get_applicable_customer_credits function
            if credit.currency != sales_invoice_doc.currency:
                frappe.throw("The currency of Sales Invoice '{0}' does not match the currency of the credit account. Cannot allocate credits.".format(sales_invoice_doc.name))

            if credit['outstanding'] <= invoice_amount:
                # outstanding invoice amount greater or equal this credit
                sales_invoice_doc.append('customer_credits', {
                    'sales_invoice': credit['sales_invoice'],
                    'credit_amount': credit['outstanding'],
                    'allocated_amount': credit['outstanding']
                })
                allocated_amount += credit['outstanding']
                invoice_amount -= credit['outstanding']
            else:
                # this credit is sufficient to cover the whole invoice
                sales_invoice_doc.append('customer_credits', {
                    'sales_invoice': credit['sales_invoice'],
                    'credit_amount': credit['outstanding'],
                    'allocated_amount': invoice_amount
                })
                allocated_amount += invoice_amount
                invoice_amount -= invoice_amount
            if invoice_amount == 0:
                break
        # allocate discount
        if allocated_amount > 0:
            initial_discount = (sales_invoice_doc.discount_amount or 0)
            sales_invoice_doc.apply_discount_on = "Net Total"
            sales_invoice_doc.additional_discount_percentage = 0
            sales_invoice_doc.discount_amount = initial_discount + allocated_amount
            sales_invoice_doc.total_customer_credit = allocated_amount

        if len(credit_account_ids) == 1:
            total_customer_credit = get_credit_account_balance(credit_account_ids[0])
            sales_invoice_doc.remaining_customer_credit = total_customer_credit - allocated_amount
        # TODO: change Print Format to handle null values of remaining_customer_credit
        # TODO: change Print Format to not show remaining customer credits anymore, because if multiple credit accounts are used, this value is not correct.
    return sales_invoice_doc


@frappe.whitelist()
def allocate_credits_to_invoice(sales_invoice):
    """
    Allocate customer credits to a sales invoice.

    run
    bench execute microsynth.microsynth.credits.allocate_credits_to_invoice --kwargs "{'sales_invoice': 'SI-BAL-23000538'}"
    """
    sales_invoice = frappe.get_doc("Sales Invoice", sales_invoice)
    allocate_credits(sales_invoice)
    sales_invoice.save()


def book_credit(sales_invoice, credit_item=None, event=None):
    """
    Create Journal Entries for booking the credits of a sales invoice from the credit account to the income account.

    bench execute microsynth.microsynth.credits.book_credit --kwargs "{'sales_invoice': 'SI-BAL-23000538'}"
    """
    if type(sales_invoice) == str:
        sales_invoice = frappe.get_doc("Sales Invoice", sales_invoice)
    if not sales_invoice or not sales_invoice.total_customer_credit or sales_invoice.total_customer_credit <= 0:  # if this invoice has no applied customer credit, skip
        return None
    if not credit_item:
        credit_item = frappe.get_doc("Item", frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item"))

    if sales_invoice.shipping_address_name:
        country = frappe.get_value("Address", sales_invoice.shipping_address_name, "country")
    else:
        country = frappe.get_value("Address", sales_invoice.customer_address, "country")

    credit_account = None
    for d in credit_item.item_defaults:
        if d.company == sales_invoice.company:
            credit_account = get_alternative_account(d.income_account, sales_invoice.currency)
    if not credit_account:
        frappe.throw("Please define an income account for the credit item {0}".format(credit_item.name))

    income_account = get_alternative_income_account(sales_invoice.items[0].income_account, country)
    if not income_account:
        frappe.throw("Please define a default income account for {0}".format(sales_invoice.company))

    base_credit_total = sales_invoice.total_customer_credit * sales_invoice.conversion_rate
    cost_center = frappe.db.get_value("Company", sales_invoice.company, "cost_center")
    multi_currency = sales_invoice.currency != frappe.get_value("Account", income_account, "account_currency")

    jv = frappe.get_doc({
        'doctype': 'Journal Entry',
        'posting_date': sales_invoice.posting_date,
        'company': sales_invoice.company,
        'accounts': [
            # Take from the credit account e.g. '2020 - Anzahlungen von Kunden EUR - BAL'
            {
                'account': credit_account if not cint(sales_invoice.is_return) else income_account,  # invert for credit note,
                'debit_in_account_currency': sales_invoice.total_customer_credit if not cint(sales_invoice.is_return) else base_credit_total,
                'exchange_rate': sales_invoice.conversion_rate if not cint(sales_invoice.is_return) else 1,
                'cost_center': cost_center
            },
            # put into income account e.g. '3300 - 3.1 DNA-Oligosynthese Ausland - BAL'
            {
                'account': income_account if not cint(sales_invoice.is_return) else credit_account,  # invert for credit note,
                'credit_in_account_currency': base_credit_total if not cint(sales_invoice.is_return) else sales_invoice.total_customer_credit,
                'exchange_rate': 1 if not cint(sales_invoice.is_return) else sales_invoice.conversion_rate,
                'cost_center': cost_center
            }
        ],
        'user_remark': "Credit from {0}".format(sales_invoice.name),
        'multi_currency': 1 if multi_currency else 0
    })
    jv.insert(ignore_permissions=True)
    # frappe.throw(income_account)
    jv.submit()
    # frappe.db.commit()
    return jv.name


def book_promo_credit_sales_invoice(sales_invoice_id, company, promo_item_code="AC-6600"):
    """
    sudo bench execute microsynth.microsynth.credits.book_promo_credit_sales_invoice --kwargs "{'sales_invoice_id': 'SI-BAL-26012901', 'company': 'Microsynth Seqlab GmbH', 'promo_item_code': 'AC-6601'}"
    """
    si_doc = frappe.get_doc("Sales Invoice", sales_invoice_id)
    # fetch Item used for advertising/promo/marketing
    promo_item = frappe.get_doc("Item", promo_item_code)

    expense_account = None
    for entry in promo_item.item_defaults:
        if entry.company == company:
            expense_account = entry.expense_account
            break

    if not expense_account:
        frappe.log_error(
            title="credits.book_promo_credit_sales_invoice",
            message=f"Item {promo_item_code} has no Default Expense Account for company {company}. "
            f"Unable to create a Journal Entry for Sales Invoice {sales_invoice_id} automatically."
        )
        return sales_invoice_id
    # create Journal Entry
    base_amount = si_doc.outstanding_amount * si_doc.conversion_rate

    jv = frappe.get_doc({
        'doctype': 'Journal Entry',
        'company': company,
        'posting_date': datetime.now(),
        'accounts': [
            {
                'account': si_doc.debit_to,
                'credit_in_account_currency': si_doc.outstanding_amount,
                'exchange_rate': si_doc.conversion_rate,
                'credit': base_amount,
                'party_type': "Customer",
                'party': si_doc.customer,
                'reference_type': "Sales Invoice",
                'reference_name': si_doc.name,
                'cost_center': si_doc.items[0].cost_center
            },
            {
                'account': expense_account,
                'debit_in_account_currency': base_amount,
                'exchange_rate': si_doc.conversion_rate,
                'debit': base_amount,
                'cost_center': si_doc.items[0].cost_center
            }
        ],
        'multi_currency': 1,
        'user_remark': "promotional credit"
    })
    jv.insert(ignore_permissions=True)
    jv.submit()
    return jv.name


@frappe.whitelist()
def create_promotion_credit_account(account_name, customer_id, company, webshop_account,
                                    currency, product_types, expiry_date, description,
                                    amount, override_item_name=None):
    """
    Create a new Enforced (Promotion) Credit Account for the given webshop_account (Contact ID) with the given name, description, company and product types.

    bench execute microsynth.microsynth.credits.create_promotion_credit_account --kwargs "{'account_name': 'Test', 'customer_id': '8003', 'company': 'Microsynth AG', 'webshop_account': '215856', 'currency': 'CHF', 'product_types': ['Oligos', 'Sequencing'], 'expiry_date': '2025-12-31', 'description': 'some description', 'amount': 123.45 }"
    """
    from microsynth.microsynth.webshop import create_deposit_invoice  # avoid circular import, because create_deposit_invoice also imports functions from credits.py

    if isinstance(product_types, str):
        product_types = json.loads(product_types)

    # Create the Credit Account
    credit_account_name = create_credit_account(
        account_name=account_name,
        account_type="Enforced Credit",
        customer_id=customer_id,
        company=company,
        currency=currency,
        contact_id=webshop_account,
        product_types=product_types,
        product_types_locked=1,
        expiry_date=expiry_date,
        description=description,
        ignore_permissions=True
    )
    # Create deposit Sales Invoice
    response = create_deposit_invoice(
        webshop_account,
        credit_account_name,
        amount,
        currency,
        override_item_name,
        company,
        customer_id,
        customer_order_number="",
        ignore_permissions=True,
        transmit_invoice=False,
        allow_recharge=False
    )
    if not response['success']:
        frappe.throw(response.get('message'))

    sales_invoice_id = response.get('reference')
    book_promo_credit_sales_invoice(sales_invoice_id, company)
    return sales_invoice_id


def validate_invoice_credit_account(sales_invoice, credit_item, event=None):
    """
    Check that the Sales Invoice has a valid credit_account set.
    """
    for item in sales_invoice.items:
        if item.item_code == credit_item:
            # check that the sales invoice has a valid credit_account set
            if not sales_invoice.credit_account:
                frappe.throw("Please set a valid Credit Account.")
            else:
                credit_account_doc = frappe.get_doc("Credit Account", sales_invoice.credit_account)
                if credit_account_doc.company != sales_invoice.company:
                    frappe.throw(f"Sales Invoice has Company '{sales_invoice.company}', but the selected Credit Account {sales_invoice.credit_account} has Company '{credit_account_doc.company}'.")
                if credit_account_doc.currency != sales_invoice.currency:
                    frappe.throw(f"Sales Invoice has currency '{sales_invoice.currency}', but the selected Credit Account {sales_invoice.credit_account} has currency '{credit_account_doc.currency}'.")
                # if credit_account_doc.customer != sales_invoice.customer:
                #     frappe.throw(f"Sales Invoice has Customer '{sales_invoice.customer}', but the selected Credit Account {sales_invoice.credit_account} has Customer '{credit_account_doc.customer}'.")
            return


def sales_invoice_on_submit(sales_invoice, event=None):
    """
    Wrapper that is called on_submit of a Sales Invoice, see hooks.py
    """
    credit_item = frappe.get_doc("Item",
        frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item"))
    validate_invoice_credit_account(sales_invoice, credit_item, event)
    book_credit(sales_invoice, credit_item, event)


def reverse_credit(sales_invoice, net_amount):
    """
    Reverse previously booked credit for a sales invoice.

    bench execute microsynth.microsynth.credits.reverse_credit --kwargs "{'sales_invoice': 'SI-BAL-25025600', 'net_amount': 50.0}"
    """
    credit_note_doc = frappe.get_doc(make_sales_return(sales_invoice))
    credit_note_doc.naming_series = get_naming_series("Credit Note", credit_note_doc.company)
    if len(credit_note_doc.items) != 1:
        frappe.throw(f"Cannot reverse credit for Sales Invoice {sales_invoice}: Return Sales Invoice has multiple items", "credits.reverse_credit")

    if credit_note_doc.items[0].qty != -1:
        frappe.throw(f"Cannot reverse credit for Sales Invoice {sales_invoice}: Return Sales Invoice item has quantity different from -1", "credits.reverse_credit")

    credit_note_doc.items[0].rate = net_amount
    credit_note_doc.update_outstanding_for_self = 0
    # TODO: check entries in customer credit table of the credit_note_doc
    credit_note_doc.invoice_sent_on = None
    credit_note_doc.insert()
    credit_note_doc.submit()

    sales_invoice_outstanding = frappe.get_value("Sales Invoice", sales_invoice, "outstanding_amount")

    if sales_invoice_outstanding == 0:
        return credit_note_doc.name

    if sales_invoice_outstanding > 0:
        frappe.throw(f"Cannot reverse credit for Sales Invoice {sales_invoice}: Outstanding amount greater than zero", "credits.reverse_credit")

    # fetch original journal entry
    jvs = frappe.get_all("Journal Entry",
        filters={
            'docstatus': 1,
            'reference_type': "Sales Invoice",
            'reference_name': sales_invoice},
        fields=['name'])

    if len(jvs) != 1:
        frappe.throw(f"Cannot reverse credit for Sales Invoice {sales_invoice}: {len(jvs)} Journal Entries found", "credits.reverse_credit")

    original_jv = frappe.get_doc("Journal Entry", jvs[0].name)

    for entry in original_jv.accounts:
        if entry.debit > 0:
            expense_account = entry.account
            break

    jv = frappe.get_doc({
        'doctype': 'Journal Entry',
        'posting_date': credit_note_doc.posting_date,
        'company': credit_note_doc.company,
        'accounts': [
            # Take from the debtor account e.g. '1102 - Debitoren EUR - BAL'
            {
                'account': credit_note_doc.debit_to,
                'debit_in_account_currency': sales_invoice_outstanding * -1,
                'exchange_rate': credit_note_doc.conversion_rate,
                'cost_center': credit_note_doc.items[0].cost_center,
                'party_type': "Customer",
                'party': credit_note_doc.customer,
                'reference_type': "Sales Invoice",
                'reference_name': sales_invoice
            },
            # put into expense account e.g. '6600 - Werbung Allgemein - BAL'
            {
                'account': expense_account,
                'credit_in_account_currency': sales_invoice_outstanding * credit_note_doc.conversion_rate * -1,
                'exchange_rate': 1 ,
                'cost_center': credit_note_doc.items[0].cost_center
            }
        ],
        'user_remark': f"Reverse Credit for {sales_invoice}",
        'multi_currency': 1
    })
    jv.insert()
    jv.submit()

    return credit_note_doc.name


def cancel_credit_journal_entry(sales_invoice, event=None):
    """
    Cancel the journal entry used for booking credits from the credit account with the book_credit function

    bench execute microsynth.microsynth.credits.cancel_credit_journal_entry --kwargs "{'sales_invoice': 'SI-BAL-23006789'}"
    """
    if type(sales_invoice) == str:
        sales_invoice = frappe.get_doc("Sales Invoice", sales_invoice)

    if flt(sales_invoice.total_customer_credit) <= 0:            # if this invoice has no applied customer credit, skip
        return None

    journal_entries = frappe.get_all("Journal Entry",
        filters={'user_remark': "Credit from {0}".format(sales_invoice.name)},
        fields=['name'])

    if len(journal_entries) != 1:
        msg = "Cannot cancel credit Journal Entry for Sales Invoice {0}:\nNone or multiple Journal Entries found".format(sales_invoice.name)
        frappe.log_error(message=msg, title="credits.cancel_credit_journal_entry")
        print(msg)
        return None

    journal_entry = frappe.get_doc("Journal Entry", journal_entries[0].name)
    journal_entry.cancel()

    return journal_entry.name


@frappe.whitelist()
def get_linked_customer_credit_bookings(sales_invoice):
    """
    Return linked customer credit booking records

    bench execute microsynth.microsynth.credits.get_linked_customer_credit_bookings --kwargs "{'sales_invoice': 'SI-BAL-23006789'}"
    """
    if type(sales_invoice) == SalesInvoice:
        sales_invoice = sales_invoice.name

    journal_entries = frappe.get_all("Journal Entry",
        filters={
            'user_remark': "Credit from {0}".format(sales_invoice),
            'docstatus': 1
        },
        fields=['name'])

    if len(journal_entries) > 0:
        links = []
        for jv in journal_entries:
            links.append(get_link_to_form("Journal Entry", jv['name']))

        html = frappe.render_template('microsynth/templates/includes/credit_booking_links.html', {'links': ", ".join(links)})

        return {'journal_entries': journal_entries, 'links': links, 'html': html}
    else:
        return None


@frappe.whitelist()
def close_invoice_against_expense(sales_invoice, account):
    sinv = frappe.get_doc("Sales Invoice", sales_invoice)
    debit_currency = frappe.get_cached_value("Account", account, "account_currency")
    credit_currency = frappe.get_cached_value("Account", sinv.debit_to, "account_currency")

    jv = frappe.get_doc({
        'doctype': 'Journal Entry',
        'company': sinv.company,
        'posting_date': datetime.now(),
        'accounts': [
            {
                'account': account,
                'debit_in_account_currency': (sinv.conversion_rate or 1) * sinv.outstanding_amount,
                'account_currency': debit_currency,
                'cost_center': sinv.items[0].cost_center
            },
            {
                'account': sinv.debit_to,
                'credit_in_account_currency': sinv.outstanding_amount,
                'exchange_rate': sinv.conversion_rate,
                'account_currency': credit_currency,
                'cost_center': sinv.items[0].cost_center,
                'party_type': "Customer",
                'party': sinv.customer,
                'reference_type': "Sales Invoice",
                'reference_name': sales_invoice
            }
        ],
        'user_remark': "Close against expense account {0}".format(sales_invoice),
        'multi_currency': 0 if credit_currency == debit_currency else 1
    })
    jv.insert(ignore_permissions=True)
    jv.submit()
    frappe.db.commit()
    return jv.name


@frappe.whitelist()
def create_full_return(sales_invoice):
    credit_note = frappe.get_doc(make_sales_return(sales_invoice))
    credit_note.naming_series = get_naming_series("Credit Note", credit_note.company)
    credit_note.remaining_customer_credit = None
    credit_note.insert()
    credit_note.submit()
    frappe.db.commit()
    return credit_note.name


def get_customer_credit_transactions(currency, date, company="Microsynth AG"):
    """
    Debug function to find customer credit transactions per day

    run
    bench execute microsynth.microsynth.credits.get_customer_credit_transactions --kwargs "{'currency': 'EUR', 'date': '2023-06-15'}"
    """
    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    if not credit_item_code:
        frappe.throw("Please define a credit item in the Microsynth Settings.")
    results = []
    for d in frappe.db.sql("""
        SELECT
            `raw`.`type` AS `type`,
            `raw`.`date` AS `date`,
            `raw`.`customer` AS `customer`,
            `raw`.`customer_name` AS `customer_name`,
            `raw`.`sales_invoice` AS `sales_invoice`,
            `raw`.`net_amount` AS `net_amount`,
            `raw`.`product_type` AS `product_type`,
            `raw`.`status` AS `status`,
            `raw`.`reference` AS `reference`,
            `raw`.`currency` AS `currency`
        FROM (
            SELECT
                "Credit" AS `type`,
                `tabSales Invoice`.`posting_date` AS `date`,
                `tabSales Invoice`.`customer` AS `customer`,
                `tabSales Invoice`.`customer_name` AS `customer_name`,
                `tabSales Invoice`.`name` AS `sales_invoice`,
                SUM(`tabSales Invoice Item`.`net_amount`) AS `net_amount`,
                `tabSales Invoice`.`product_type` AS `product_type`,
                `tabSales Invoice`.`status` AS `status`,
                `tabSales Invoice Item`.`name` AS `reference`,
                `tabSales Invoice`.`currency` AS `currency`
            FROM `tabSales Invoice Item`
            LEFT JOIN `tabSales Invoice` ON `tabSales Invoice Item`.`parent` = `tabSales Invoice`.`name`
            WHERE
                `tabSales Invoice`.`docstatus` = 1
                AND `tabSales Invoice Item`.`item_code` = "{credit_item_code}"
                AND `tabSales Invoice`.`company` = '{company}'
                AND `tabSales Invoice`.`posting_date` = "{date}"
                AND `tabSales Invoice`.`currency` = '{currency}'
            GROUP BY `tabSales Invoice`.`name`

            UNION SELECT
                "Allocation" AS `type`,
                `tabSales Invoice`.`posting_date` AS `date`,
                `tabSales Invoice`.`customer` AS `customer`,
                `tabSales Invoice`.`customer_name` AS `customer_name`,
                `tabSales Invoice`.`name` AS `sales_invoice`,
                ( IF (`tabSales Invoice`.`is_return` = 1, 1, -1) * `tabSales Invoice Customer Credit`.`allocated_amount`) AS `net_amount`,
                `tabSales Invoice`.`product_type` AS `product_type`,
                `tabSales Invoice`.`status` AS `status`,
                `tabSales Invoice Customer Credit`.`sales_invoice` AS `reference`,
                `tabSales Invoice`.`currency` AS `currency`
            FROM `tabSales Invoice Customer Credit`
            LEFT JOIN `tabSales Invoice` ON `tabSales Invoice Customer Credit`.`parent` = `tabSales Invoice`.`name`
            WHERE
                `tabSales Invoice`.`docstatus` = 1
                AND `tabSales Invoice`.`company` = '{company}'
                AND `tabSales Invoice`.`posting_date` = "{date}"
                AND `tabSales Invoice`.`currency` = '{currency}'
        ) AS `raw`
        WHERE `raw`.`net_amount` != 0
        ORDER BY `raw`.`date` DESC, `raw`.`sales_invoice` DESC;""".format(credit_item_code=credit_item_code, currency=currency, date=date, company=company), as_dict=True):
        results.append("{0}|{1}|{2}|{3}|{4}|{5}|{6}|{7}|{8}|{9}".format(d['type'],
            d['date'],
            d['customer'],
            d['customer_name'],
            d['sales_invoice'],
            d['net_amount'],
            d['product_type'],
            d['status'],
            d['reference'],
            d['currency']))
    return results


def get_total_credit_difference(company, currency, account, to_date):
    """
    Returns the difference between the Outstanding sum from the Customer Credits report and the Closing Balance in the General Ledger.

    bench execute microsynth.microsynth.credits.get_total_credit_difference --kwargs "{'company': 'Microsynth AG', 'currency': 'CHF', 'account': '2010 - Anzahlungen von Kunden CHF - BAL', 'to_date': '2024-09-23'}"
    """
    def get_closing(company, account, to_date):
        from erpnext.accounts.report.general_ledger.general_ledger import get_gl_entries, initialize_gle_map, get_accountwise_gle
        gl_filters=frappe._dict({'company': company, 'from_date': to_date, 'to_date': to_date, 'account': account})
        gl_entries = get_gl_entries(gl_filters)
        gle_map = initialize_gle_map(gl_entries, gl_filters)
        totals, _ = get_accountwise_gle(gl_filters, gl_entries, gle_map)
        closing = totals.get('closing')
        return closing.get('debit_in_account_currency') - closing.get('credit_in_account_currency')

    if isinstance(to_date, str):
        to_date = datetime.strptime(to_date, "%Y-%m-%d").date()
    credit_filters=frappe._dict({'company': company, 'to_date': to_date, 'currency': currency})
    customer_credits = get_customer_credits(credit_filters)
    total_outstanding = 0
    for credit in customer_credits:
        total_outstanding += credit['outstanding']
    gl_closing = get_closing(company, account, to_date)
    diff = gl_closing + total_outstanding
    return diff


def daterange(from_date: date, to_date: date):
    days = int((to_date - from_date).days)
    for n in range(days):
        yield from_date + timedelta(n)


def print_total_credit_differences(company, currency, account, from_date, to_date):
    """
    Calls get_total_credit_difference for each day from the given date till today and prints the results.

    bench execute microsynth.microsynth.credits.print_total_credit_differences --kwargs "{'company': 'Microsynth AG', 'currency': 'EUR', 'account': '2020 - Anzahlungen von Kunden EUR - BAL', 'from_date': '2023-12-31', 'to_date': '2024-09-25'}"
    """
    from_date = datetime.strptime(from_date, "%Y-%m-%d").date()
    to_date = datetime.strptime(to_date, "%Y-%m-%d").date()
    for single_date in daterange(from_date, to_date):
        diff = get_total_credit_difference(company, currency, account, single_date)
        diff_str = f"{diff:,.2f}".replace(",", "'")
        print(f"{single_date.strftime('%d.%m.%Y')}: {diff_str} {currency}")


def get_and_check_diff(company, currency, account, my_date, previous_diff):
    diff = get_total_credit_difference(company, currency, account, my_date)
    if abs(diff - previous_diff) >= 0.01:
        credit_transactions = get_customer_credit_transactions(currency, my_date, company)
        diff_str = f"{diff:,.2f}".replace(",", "'")
        print(f"\n{company}, {currency}, {account}: {my_date.strftime('%d.%m.%Y')}: {diff_str} {currency}")
        if len(credit_transactions) > 0 and my_date != date(2023, 12, 31):
            print(f"Transactions from {my_date.strftime('%d.%m.%Y')}:")
            for transaction in credit_transactions:
                print(transaction)
    return diff


def check_credit_balance(from_date, to_date=None):
    """
    bench execute microsynth.microsynth.credits.check_credit_balance --kwargs "{'from_date': '2023-12-31', 'to_date': '2024-10-15'}"
    """
    from_date = datetime.strptime(from_date, '%Y-%m-%d').date()
    if to_date is None:
        to_date = datetime.today().date()
    elif type(to_date) == str:
        to_date = datetime.strptime(to_date, '%Y-%m-%d').date()
    # get Credit Item from Microsynth Settings
    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    credit_item = frappe.get_doc("Item", credit_item_code)
    # iterate over item_defaults
    for default in credit_item.item_defaults:
        previous_diff = 0
        company = default.company
        account = default.income_account
        currency = frappe.get_value("Account", account, "account_currency")
        print(f"\n{company=}; {account=}; {currency=}")
        for single_date in daterange(from_date, to_date):
            diff = get_and_check_diff(company, currency, account, single_date, previous_diff)
            previous_diff = diff
        for currency in ['USD', 'EUR', 'CHF']:
            alternative_account = get_alternative_account(account, currency)
            if alternative_account != account:
                print(f"\n{company=}; {alternative_account=}; {currency=}")
                previous_diff = 0
                for single_date in daterange(from_date, to_date):
                    diff = get_and_check_diff(company, currency, alternative_account, single_date, previous_diff)
                    previous_diff = diff


def report_credit_balance_diff():
    """
    Should be run by a daily cronjob in the evening:
    25 16 * * * cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.microsynth.credits.report_credit_balance_diff

    bench execute microsynth.microsynth.credits.report_credit_balance_diff
    """
    # get Credit Item from Microsynth Settings
    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    credit_item = frappe.get_doc("Item", credit_item_code)
    diffs = []
    # iterate over item_defaults
    for default in credit_item.item_defaults:
        company = default.company
        account = default.income_account
        currency = frappe.get_value("Account", account, "account_currency")
        diff = get_total_credit_difference(company, currency, account, today())
        if abs(diff) >= 0.01:
            diffs.append(f"{company}: Account {account}: {diff:.2f} {currency}")
        for currency in ['USD', 'EUR', 'CHF']:
            alternative_account = get_alternative_account(account, currency)
            if alternative_account != account:
                diff = get_total_credit_difference(company, currency, alternative_account, today())
                if abs(diff) >= 0.01:
                    diffs.append(f"{company}: Account {alternative_account}: {diff:.2f} {currency}<br/>")

    if len(diffs) > 0:
        email_template = frappe.get_doc("Email Template", "Credit Balance Difference")
        details = ""
        for diff in diffs:
            details += diff + "<br/>"
        rendered_content = frappe.render_template(email_template.response, {'details': details})
        send_email_from_template(email_template, rendered_content)


@frappe.whitelist()
def get_available_credit_accounts(company, currency, customer=None, product_types=None, account_type=None):
    """
    Returns active, non-expired Credit Accounts for the given company, currency, and customer.
    Returns an empty list if no customer has been selected yet.
    If product_types is provided, it filters by them.
    If a Credit Account has no Product Types, it is returned even when product_types is given.

    bench execute microsynth.microsynth.credits.get_available_credit_accounts --kwargs "{'company': 'Microsynth Austria GmbH', 'currency': 'EUR', 'customer': '840931', 'product_types': ['Oligos', 'Project']}"
    """
    if not customer:
        return []

    today = nowdate()
    if product_types:
        if isinstance(product_types, str):
            product_types = json.loads(product_types)
    else:
        product_types = []

    conditions = [
        "`tabCredit Account`.`company` = %(company)s",
        "`tabCredit Account`.`currency` = %(currency)s",
        "`tabCredit Account`.`customer` = %(customer)s",
        "`tabCredit Account`.`status` = 'Active'",
        "(`tabCredit Account`.`expiry_date` IS NULL OR `tabCredit Account`.`expiry_date` = '' OR `tabCredit Account`.`expiry_date` >= %(today)s)"
    ]
    # Apply special filter only if product_types provided
    if product_types:
        # Match product types OR include accounts with no product types at all
        conditions.append(
            "(`tabProduct Type Link`.`product_type` IN %(product_types)s "
            "OR `tabProduct Type Link`.`product_type` IS NULL)"
        )
    if account_type:
        conditions.append("`tabCredit Account`.`account_type` = %(account_type)s")

    where_clause = " AND ".join(conditions)

    query = f"""
        SELECT
            `tabCredit Account`.`name`,
            `tabCredit Account`.`account_name`,
            `tabCredit Account`.`account_type`,
            `tabCredit Account`.`company`,
            `tabCredit Account`.`currency`,
            `tabCredit Account`.`customer`,
            `tabCredit Account`.`expiry_date`,
            GROUP_CONCAT(`tabProduct Type Link`.`product_type`
                         ORDER BY `tabProduct Type Link`.`product_type`
                         SEPARATOR ', ') AS `product_types`
        FROM `tabCredit Account`
        LEFT JOIN `tabProduct Type Link`
            ON `tabProduct Type Link`.`parent` = `tabCredit Account`.`name`
            AND `tabProduct Type Link`.`parenttype` = 'Credit Account'
            AND `tabProduct Type Link`.`parentfield` = 'product_types'
        WHERE {where_clause}
        GROUP BY
            `tabCredit Account`.`name`,
            `tabCredit Account`.`account_name`,
            `tabCredit Account`.`account_type`,
            `tabCredit Account`.`expiry_date`
        ORDER BY
            `tabCredit Account`.`account_type`,
            `tabCredit Account`.`expiry_date`,
            `tabCredit Account`.`creation`
    """
    return frappe.db.sql(
        query,
        {
            "company": company,
            "currency": currency,
            "customer": customer,
            "today": today,
            "product_types": tuple(product_types) if product_types else None,
            "account_type": account_type
        },
        as_dict=True,
    )


@frappe.whitelist()
def change_si_credit_accounts(sales_invoice, new_credit_accounts):
    """
    Creates a Credit Note for the given Sales Invoice and a new Sales Invoice with updated Credit Accounts.

    Steps:
    1. Validate and load target accounts.
    2. Create and submit Credit Note (full refund).
    3. Duplicate Sales Invoice.
    4. Adjust customer if different.
    5. Update override_credit_accounts.
    6. Call credit allocation logic.
    7. Return new Sales Invoice name.
    """
    if isinstance(new_credit_accounts, str):
        new_credit_accounts = json.loads(new_credit_accounts)

    si_doc = frappe.get_doc("Sales Invoice", sales_invoice)
    if si_doc.docstatus != 1 or si_doc.is_return:
        frappe.throw(_("You can only change Credit Accounts for submitted, non-return Sales Invoices."))

    # Load Credit Account docs and check consistency
    credit_accounts = [frappe.get_doc("Credit Account", acc) for acc in new_credit_accounts]
    if not credit_accounts:
        frappe.throw(_("No Credit Accounts selected."))

    # Validate all accounts
    for acc in credit_accounts:
        if acc.status != "Active":
            frappe.throw(_("Credit Account {0} is not active.").format(acc.name))
        if acc.company != si_doc.company or acc.currency != si_doc.currency:
            frappe.throw(_("Credit Account {0} does not match Company or Currency.").format(acc.name))
        if acc.expiry_date and getdate(acc.expiry_date) < getdate():
            frappe.throw(_("Credit Account {0} is expired.").format(acc.name))

    # Ensure all selected accounts share same customer
    customers = {acc.customer for acc in credit_accounts if acc.customer}
    new_customer = customers.pop() if customers else None
    if len(customers) > 0:
        frappe.throw(_("Selected Credit Accounts must all belong to the same Customer."))

    # Create and submit Credit Note
    credit_note_doc = frappe.get_doc(make_sales_return(sales_invoice))
    credit_note_doc.naming_series = get_naming_series("Credit Note", credit_note_doc.company)
    credit_note_doc.flags.ignore_permissions = True
    credit_note_doc.insert()
    credit_note_doc.submit()

    user = frappe.get_user()

    # Create new Sales Invoice by copying
    new_si = frappe.get_doc(si_doc.as_dict())
    new_si.name = None
    new_si.docstatus = 0
    new_si.set_posting_time = 1
    new_si.invoice_sent_on = None
    new_si.creation = datetime.now()
    new_si.owner = user.name
    new_si.exported_to_abacus = 0                                          # reset abacus export flag
    new_si.is_return = 0
    new_si.return_against = None
    new_si.customer_credits = []
    new_si.remaining_customer_credit = None
    new_si.credit_account = None
    new_si.discount_amount =  si_doc.discount_amount - si_doc.total_customer_credit     # reset the discount amount
    # TODO: Set the no_copy flag for fields customer_credits and credit_account on DocType Sales Invoice?
    # TODO: check date and payment due date

    # Adjust customer if different
    if new_customer and new_customer != si_doc.customer:
        new_si.customer = new_customer
        new_si.customer_name = frappe.db.get_value("Customer", new_customer, "customer_name")
        # Remove linkages that reference previous customer
        for item in new_si.items:
            item.sales_order = None
            item.so_detail = None
            item.delivery_note = None
            item.dn_detail = None

    # Reset override_credit_accounts
    new_si.set("override_credit_accounts", [])
    for acc in credit_accounts:
        new_si.append("override_credit_accounts", {"credit_account": acc.name})

    # Save and run credit allocation logic
    new_si.insert()
    allocate_credits(new_si)
    new_si.save()
    frappe.db.commit()
    return new_si.name


@frappe.whitelist()
def create_so_and_deposit_invoice(quotation_id, credit_account):
    """
    Creates a Sales Order from a Quotation and then creates
    a deposit Sales Invoice from that Sales Order.
    Returns the created Sales Invoice ID.

    bench execute microsynth.microsynth.credits.create_so_and_deposit_invoice --kwargs "{'quotation_id': 'QTN-25010001', 'credit_account': 'CA-000001'}"
    """
    from erpnext.selling.doctype.quotation.quotation import make_sales_order
    from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

    try:
        # 1. Create Sales Order from Quotation
        so = make_sales_order(quotation_id)
        so.transaction_date = today()
        so.delivery_date = today()
        so.product_type = "Service"
        so.flags.ignore_permissions = True
        so.insert()
        so.submit()

        # 2. Create Sales Invoice from Sales Order
        si = make_sales_invoice(so.name)
        si.posting_date = today()
        si.product_type = "Service"
        si.credit_account = credit_account
        si.flags.ignore_permissions = True
        si.insert()
        si.submit()

        return {"sales_invoice": si.name}

    except Exception as e:
        frappe.log_error(message=frappe.get_traceback(), title="create_so_and_deposit_invoice")
        raise e


def get_promo_credit_amount(delivery_note_doc, promo_credit_settings):
    credit_item = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    item_name = promo_credit_settings.credit_item_name
    promo_credit_limit = promo_credit_settings.limit
    credit_percentage = promo_credit_settings.credit_percentage
    contact_person = delivery_note_doc.contact_person
    # Get all submitted Sales Invoices with contact_person, credit_item and item_name and sum up their net_total
    already_given_promo_credit_total = frappe.db.sql("""
        SELECT SUM(`tabSales Invoice`.`net_total`)
        FROM `tabSales Invoice`
        WHERE `tabSales Invoice`.`docstatus` = 1
            AND `tabSales Invoice`.`contact_person` = %s
            AND EXISTS (
                SELECT 1
                FROM `tabSales Invoice Item`
                WHERE `tabSales Invoice Item`.`parent` = `tabSales Invoice`.`name`
                    AND `tabSales Invoice Item`.`item_code` = %s
                    AND `tabSales Invoice Item`.`item_name` = %s
            )
    """, (contact_person, credit_item, item_name))[0][0] or 0
    # give max credit_percentage of the delivery note net total as promo credit, but do not exceed the promo credit limit
    return min(promo_credit_limit - already_given_promo_credit_total, delivery_note_doc.net_total * (credit_percentage / 100))


def fetch_delivery_note_order_date(delivery_note_doc):
    """
    Fetch the order date of the Sales Order linked to the given Delivery Note.
    If there are none or multiple Sales Orders linked, return None.
    """
    sales_order_ids = set()
    for item in delivery_note_doc.items:
        if item.against_sales_order:
            sales_order_ids.add(item.against_sales_order)
    if len(sales_order_ids) == 1:
        return frappe.get_value("Sales Order", sales_order_ids.pop(), "transaction_date")
    else:
        msg = f"Delivery Note {delivery_note_doc.name} has {len(sales_order_ids)} linked Sales Orders. Cannot determine order date for promo credit conditions check."
        frappe.log_error(message=msg, title="fetch_delivery_note_order_date")
        print(msg)
        return None


def check_promo_conditions(delivery_note_doc, promo_credit_settings):
    if delivery_note_doc.docstatus != 1:
        return (False, 0)
    order_date = fetch_delivery_note_order_date(delivery_note_doc)
    if not order_date or not promo_credit_settings.from_date or not promo_credit_settings.to_date or order_date < getdate(promo_credit_settings.from_date) or order_date > getdate(promo_credit_settings.to_date):
        return (False, 0)
    if delivery_note_doc.product_type not in [p.product_type for p in promo_credit_settings.dn_product_types]:
        return (False, 0)
    if delivery_note_doc.grand_total <= 0:
        return (False, 0)
    if len(delivery_note_doc.items) != 1:
        return (False, 0)
    item = delivery_note_doc.items[0]
    if item.item_code not in [i.item for i in promo_credit_settings.items]:
        return (False, 0)
    sales_manager = frappe.get_value("Customer", delivery_note_doc.customer, "account_manager")
    if not sales_manager:
        return (False, 0)
    if not sales_manager in [s.user for s in promo_credit_settings.sales_managers]:
        return (False, 0)
    if not delivery_note_doc.company:
        return (False, 0)
    if not delivery_note_doc.contact_person:
        return (False, 0)
    company_currency = frappe.get_value("Company", delivery_note_doc.company, "default_currency")
    if not company_currency or company_currency != promo_credit_settings.currency:
        return (False, 0)
    promo_credit_amount = get_promo_credit_amount(delivery_note_doc, promo_credit_settings)
    if promo_credit_amount <= 0:
        return (False, 0)
    return (True, promo_credit_amount)


def create_promo_credit(delivery_note_doc, promo_credit_amount, promo_credit_settings):
    from microsynth.microsynth.webshop import create_deposit_invoice
    if promo_credit_amount < 0.01:
        return None

    if 'Oligos' in [p.product_type for p in promo_credit_settings.ca_product_types]:
        has_InvoiceByDefaultCompany = has_webshop_service(delivery_note_doc.customer, "InvoiceByDefaultCompany")
        company = delivery_note_doc.company if has_InvoiceByDefaultCompany else "Microsynth AG"
    else:
        company = delivery_note_doc.company

    existing_credit_account = frappe.db.get_value("Credit Account",
        filters={
            "account_type": "Enforced Credit",
            "company": company,
            "customer": delivery_note_doc.customer,
            "contact_person": delivery_note_doc.contact_person,
            "currency": delivery_note_doc.currency,
            "status": "Active",
            "expiry_date": (">=", nowdate())
        }
    )
    # set the expiry date to today plus the validity period defined in the promo_credit_settings
    expiry_in_days = promo_credit_settings.expiry_in_days
    new_expiry_date = getdate(add_days(nowdate(), expiry_in_days))

    if existing_credit_account:
        credit_account_name = existing_credit_account
        credit_account_doc = frappe.get_doc("Credit Account", credit_account_name)
        # adjust expiry date if the current expiry date is before new_expiry_date
        if not credit_account_doc.expiry_date or getdate(credit_account_doc.expiry_date) < new_expiry_date:
            credit_account_doc.expiry_date = new_expiry_date
            credit_account_doc.save(ignore_permissions=True)
    else:
        credit_account_name = create_credit_account(
            account_name=promo_credit_settings.credit_account_name,
            account_type="Enforced Credit",
            customer_id=delivery_note_doc.customer,
            company=company,
            currency=delivery_note_doc.currency,
            contact_id=delivery_note_doc.contact_person,
            product_types=[pt.product_type for pt in promo_credit_settings.ca_product_types],
            product_types_locked=1,
            expiry_date=new_expiry_date,
            description=promo_credit_settings.credit_account_description,
            ignore_permissions=True
        )
    result = create_deposit_invoice(
        webshop_account=delivery_note_doc.contact_person,
        account_id=credit_account_name,
        amount=promo_credit_amount,
        currency=delivery_note_doc.currency,
        description=promo_credit_settings.credit_item_name,
        company=company,
        customer=delivery_note_doc.customer,
        customer_order_number=delivery_note_doc.name,  # TODO: What to provide as po_no for the deposit invoice? It is mandatory, but could be e.g. an empty string.
        ignore_permissions=True,
        transmit_invoice=False,
        allow_recharge=True
    )
    if result.get("success"):
        sales_invoice_id = result.get("reference")
        book_promo_credit_sales_invoice(
            sales_invoice_id,
            company,
            promo_credit_settings.expense_account_item,
        )
        return sales_invoice_id
    else:
        msg = f"Failed to create deposit invoice for promotional credit for Delivery Note {delivery_note_doc.name}: {result.get('internal_message')}"
        frappe.log_error(message=msg, title="create_promo_credit")
        print(msg)
        return None


def check_and_create_promo_credit(delivery_note):
    """
    bench execute microsynth.microsynth.credits.check_and_create_promo_credit --kwargs "{'delivery_note': 'DN-GOE-26003858'}"
    """
    from frappe.model.document import Document
    if isinstance(delivery_note, Document):
        dn_doc = delivery_note
    elif isinstance(delivery_note, str):
        dn_doc = frappe.get_doc("Delivery Note", delivery_note)
    elif isinstance(delivery_note, dict) and delivery_note.get("name"):
        dn_doc = frappe.get_doc("Delivery Note", delivery_note.get("name"))
    else:
        raise ValueError("Invalid argument for delivery_note. Must be a Document, name, or dict with 'name'.")

    promo_credit_settings = frappe.get_doc("Promo Credit Settings", "Promo Credit Settings")
    promo_conditions_met, promo_credit_amount = check_promo_conditions(dn_doc, promo_credit_settings)
    if promo_conditions_met:
        sales_invoice_id = create_promo_credit(dn_doc, promo_credit_amount, promo_credit_settings)
        if sales_invoice_id:
            # Notify the contact person using an Email Template
            email_template = frappe.get_doc("Email Template", "Oligo Bonus Credit available")
            rendered_content = frappe.render_template(email_template.response, {
                'full_name': dn_doc.contact_display,
                'order_id': dn_doc.web_order_id or dn_doc.name,
                'promo_credit_amount': f"{promo_credit_amount:.2f}",
                'currency': dn_doc.currency,
                'expiry_date': formatdate(add_days(nowdate(), promo_credit_settings.expiry_in_days), "dd.MM.yyyy")
            })
            recipient_email = frappe.get_value("Contact", dn_doc.contact_person, "email_id")
            if not recipient_email:
                msg = f"Contact Person {dn_doc.contact_person} for Delivery Note {dn_doc.name} has no email address. Cannot send promo credit notification email."
                frappe.log_error(message=msg, title="check_and_create_promo_credit")
                print(msg)
            else:
                #print(f"Sending promo credit notification email to {recipient_email} for Delivery Note {dn_doc.name} and Sales Invoice {sales_invoice_id}:\n{rendered_content}")
                send_email_from_template(email_template, rendered_content, recipients=recipient_email)
            return {
                "success": True,
                "message": f"Promotional credit of {promo_credit_amount:.2f} {dn_doc.currency} created with Sales Invoice {sales_invoice_id}."
            }
        else:
            return {
                "success": False,
                "message": f"Failed to create promotional credits for Delivery Note {dn_doc.name}."
            }
    else:
        return {
            "success": False,
            "message": f"Delivery Note {dn_doc.name} does not meet the conditions for receiving a promotional credit."
        }


def check_and_create_promo_credits(delivery_notes):
    """
    Checks and creates promotional credits for a list of Delivery Notes.
    Returns a summary of the results.

    bench execute microsynth.microsynth.credits.check_and_create_promo_credits --kwargs "{'delivery_notes': ['DN-GOE-26006645', 'DN-GOE-26006655', 'DN-GOE-26006817', 'DN-GOE-26006900', 'DN-GOE-26006910', 'DN-GOE-26006915', 'DN-GOE-26006967', 'DN-GOE-26006968', 'DN-GOE-26006978', 'DN-GOE-26007055', 'DN-GOE-26007056', 'DN-GOE-26007126', 'DN-GOE-26007127', 'DN-GOE-26007129', 'DN-GOE-26007130', 'DN-GOE-26007133', 'DN-GOE-26007196', 'DN-GOE-26007197', 'DN-GOE-26007271', 'DN-GOE-26007273', 'DN-GOE-26007401']}"
    """
    results = []
    for dn in delivery_notes:
        try:
            result = check_and_create_promo_credit(dn)
            results.append({
                "delivery_note": dn,
                "success": result.get("success"),
                "message": result.get("message")
            })
        except Exception as e:
            frappe.log_error(message=frappe.get_traceback(), title="check_and_create_promo_credits")
            results.append({
                "delivery_note": dn,
                "success": False,
                "message": f"Error processing Delivery Note {dn}: {str(e)}"
            })
    return results


def delivery_note_on_submit(delivery_note, event):
    try:
        if delivery_note.product_type != "Labels":
            return
        check_and_create_promo_credit(delivery_note)
    except Exception as e:
        frappe.log_error(message=frappe.get_traceback(), title="delivery_note_on_submit")
        print(f"Error in delivery_note_on_submit for Delivery Note {delivery_note.name}: {str(e)}")


def get_credit_accounts_for_balance_warning():
    """
    Fetch Credit Accounts that have balance warning enabled and all required data to evaluate/send warnings.

    bench execute microsynth.microsynth.credits.get_credit_accounts_for_balance_warning
    """
    return frappe.db.sql(
        """
        SELECT
            `tabCredit Account`.`name`,
            `tabCredit Account`.`account_name`,
            `tabCredit Account`.`company`,
            `tabCredit Account`.`currency`,
            `tabCredit Account`.`customer`,
            `tabCredit Account`.`contact_person`,
            `tabCredit Account`.`threshold`,
            `tabCredit Account`.`low_balance_warning`,
            `tabCredit Account`.`last_notification_sent`
        FROM `tabCredit Account`
        WHERE
            `tabCredit Account`.`status` = 'Active'
            AND `tabCredit Account`.`low_balance_warning` IN ('Daily', 'Weekly', 'Monthly')
            AND COALESCE(`tabCredit Account`.`threshold`, 0) > 0
            AND (
                `tabCredit Account`.`expiry_date` IS NULL
                OR `tabCredit Account`.`expiry_date` = ''
                OR `tabCredit Account`.`expiry_date` >= %(today)s
            )
        ORDER BY `tabCredit Account`.`name` ASC
        """,
        {"today": nowdate()},
        as_dict=True,
    )


def get_credit_account_forecast_balance(credit_account_id, debug=False):
    """
    Return forecast balance for a Credit Account.
    Forecast = current balance - unbilled Sales Orders + unpaid deposit invoices.

    bench execute microsynth.microsynth.credits.get_credit_account_forecast_balance --kwargs "{'credit_account_id': 'CA-000990', 'debug': True}"
    """
    from microsynth.microsynth.api.webshop.credit_account import get_open_sales_orders, get_unpaid_deposit_invoices

    current_balance = get_credit_account_balance(credit_account_id)
    open_sales_orders = get_open_sales_orders(credit_account_id)
    unpaid_deposit_invoices = get_unpaid_deposit_invoices(credit_account_id)

    total_open_sales_order_amount = sum(flt(entry.get("unbilled_amount")) for entry in open_sales_orders)
    total_unpaid_deposit_amount = sum(flt(entry.get("unbilled_amount")) for entry in unpaid_deposit_invoices)

    forecast_balance = current_balance - total_open_sales_order_amount + total_unpaid_deposit_amount
    if debug:
        print(f"Credit Account ID: {credit_account_id}")
        print(f"Current Balance: {current_balance}")
        print(f"Total Open Sales Order Amount: {total_open_sales_order_amount}")
        print(f"Total Unpaid Deposit Amount: {total_unpaid_deposit_amount}")
        print(f"Forecast Balance: {forecast_balance}")
    return round(forecast_balance, 2)


def is_balance_warning_due(credit_account):
    """
    Return True if the warning cadence is due based on low_balance_warning and last_notification_sent.

    bench execute microsynth.microsynth.credits.is_balance_warning_due --kwargs "{'credit_account': {'name': 'CA-000990', 'low_balance_warning': 'Weekly', 'last_notification_sent': '2024-09-20'}}"
    """
    last_notification_sent = credit_account.get("last_notification_sent")
    if not last_notification_sent:
        return True

    warning_frequency_days = {
        "Daily": 1,
        "Weekly": 7,
        "Monthly": 30,
    }
    days_until_next_warning = warning_frequency_days.get(credit_account.get("low_balance_warning"), 0)
    if days_until_next_warning <= 0:
        return False

    last_sent_date = getdate(last_notification_sent)
    if not last_sent_date:
        return True

    return (getdate(nowdate()) - last_sent_date).days >= days_until_next_warning


def should_send_balance_warning(credit_account, forecast_balance):
    """
    Return True if a warning should be sent for the given Credit Account and forecast balance.

    bench execute microsynth.microsynth.credits.should_send_balance_warning --kwargs "{'credit_account': {'name': 'CA-000990', 'threshold': 100}, 'forecast_balance': 50}"
    """
    threshold = flt(credit_account.get("threshold"))
    if forecast_balance >= threshold:
        return False
    return True


def send_credit_account_balance_warning(credit_account, forecast_balance, email_template_name):
    """
    Send a low balance warning to the Credit Account contact and update last_notification_sent.

    bench execute microsynth.microsynth.credits.send_credit_account_balance_warning --kwargs "{'credit_account': {'name': 'CA-000990', 'account_name': 'Test Account', 'company': 'Microsynth AG', 'currency': 'CHF', 'customer': '840931', 'contact_person': '103039', 'threshold': 100}, 'forecast_balance': 50}"
    """
    recipient = frappe.get_value("Contact", credit_account.get("contact_person"), "email_id")
    if not recipient:
        frappe.log_error(
            message=f"Could not send low balance warning for Credit Account '{credit_account.get('name')}': "
            f"Contact '{credit_account.get('contact_person')}' has no email_id.",
            title="credits.send_credit_account_balance_warning",
        )
        return False

    email_template = frappe.get_doc("Email Template", email_template_name)
    context = {
        "credit_account_id": credit_account.get("name"),
        "credit_account_name": credit_account.get("account_name"),
        "threshold": flt(credit_account.get("threshold")),
        "forecast_balance": flt(forecast_balance),
        "currency": credit_account.get("currency"),
        "company": credit_account.get("company"),
        "customer": credit_account.get("customer"),
        "contact": credit_account.get("contact_person"),
    }
    rendered_subject = frappe.render_template(email_template.subject, context)
    rendered_content = frappe.render_template(email_template.response, context)

    attachments = None
    try:
        from microsynth.microsynth.api.webshop.credit_account import get_balance_sheet_pdf

        balance_sheet_pdf = get_balance_sheet_pdf(credit_account.get("name"))
        if balance_sheet_pdf.get("success") and balance_sheet_pdf.get("file"):
            file_data = balance_sheet_pdf.get("file") or {}
            encoded_content = file_data.get("content_base64")
            if encoded_content:
                attachments = [{
                    "fname": file_data.get("file_name") or f"Balance_Sheet_{credit_account.get('name')}.pdf",
                    "fcontent": base64.b64decode(encoded_content),
                }]
    except Exception:
        frappe.log_error(message=frappe.get_traceback(), title="credits.send_credit_account_balance_warning.attach_balance_sheet")

    send_email_from_template(
        email_template,
        rendered_content,
        rendered_subject=rendered_subject,
        recipients=recipient,
        attachments=attachments,
    )

    frappe.db.set_value("Credit Account", credit_account.get("name"), "last_notification_sent", datetime.now())
    return True


def report_credit_account_low_balance_warnings(email_template_name="Credit Account Low Balance Warning"):
    """
    Check active Credit Accounts with warning settings and notify the account contact when forecast balance is below threshold.

    Forecast includes open Sales Orders and unpaid deposit invoices.

    Should be run by a daily cronjob, e.g.:
    30 6 * * * cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.microsynth.credits.report_credit_account_low_balance_warnings

    sudo bench execute microsynth.microsynth.credits.report_credit_account_low_balance_warnings
    """
    credit_accounts = get_credit_accounts_for_balance_warning()
    sent = []
    skipped = []

    for credit_account in credit_accounts:
        try:
            if not is_balance_warning_due(credit_account):
                skipped.append({
                    "credit_account": credit_account.get("name"),
                    "reason": "frequency not due",
                })
                continue

            forecast_balance = get_credit_account_forecast_balance(credit_account.get("name"))
            if not should_send_balance_warning(credit_account, forecast_balance):
                skipped.append({
                    "credit_account": credit_account.get("name"),
                    "reason": "threshold not reached",
                    "forecast_balance": forecast_balance,
                })
                continue

            warning_sent = send_credit_account_balance_warning(
                credit_account,
                forecast_balance,
                email_template_name=email_template_name,
            )
            if warning_sent:
                sent.append({
                    "credit_account": credit_account.get("name"),
                    "forecast_balance": forecast_balance,
                    "threshold": flt(credit_account.get("threshold")),
                    "currency": credit_account.get("currency"),
                })
            else:
                skipped.append({
                    "credit_account": credit_account.get("name"),
                    "reason": "warning email could not be sent",
                    "forecast_balance": forecast_balance,
                })
        except Exception as err:
            msg = f"Error while processing Credit Account '{credit_account.get('name')}': {err}"
            frappe.log_error(message=f"{msg}\n\n{frappe.get_traceback()}", title="credits.report_credit_account_low_balance_warnings")
            skipped.append({
                "credit_account": credit_account.get("name"),
                "reason": str(err),
            })

    if len(sent) > 0:
        frappe.db.commit()

    return {
        "success": True,
        "checked": len(credit_accounts),
        "sent": len(sent),
        "skipped": len(skipped),
        "sent_accounts": sent,
        "skipped_accounts": skipped,
    }
