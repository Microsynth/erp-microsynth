# -*- coding: utf-8 -*-
# Copyright (c) 2022-2026, libracore (https://www.libracore.com) and contributors
# For license information, please see license.txt
#
# For more details, refer to https://github.com/Microsynth/erp-microsynth/
#

import os
import subprocess
import traceback
import json
import random
import datetime
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from facturx import generate_from_binary
try:            # factur-x v3.0 onwards
    from facturx import xml_check_xsd
except:         # factur-x before v3.0
    from facturx import check_facturx_xsd as xml_check_xsd

import frappe
from frappe import _
from frappe.utils.pdf import get_pdf
from frappe.utils.background_jobs import enqueue
from frappe.utils import cint, get_url_to_form, flt, getdate
from frappe.desk.form.load import get_attachments

from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as make_sales_invoice_from_so
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

from erpnextswiss.erpnextswiss.attach_pdf import save_and_attach, create_folder
from erpnextswiss.erpnextswiss.finance import get_exchange_rate
from erpnextswiss.erpnextswiss.zugferd.zugferd_xml import prepare_data as prepare_zugferd_data

from microsynth.microsynth.purchasing import create_pi_from_si
from microsynth.microsynth.taxes import find_dated_tax_template
from microsynth.microsynth.naming_series import get_naming_series
from microsynth.microsynth.utils import (
    get_physical_path,
    get_billing_address,
    get_alternative_account,
    get_alternative_income_account,
    get_alternative_intercompany_income_account,
    get_name,
    get_posting_datetime,
    replace_none,
    send_email_from_template,
    get_sql_list,
    get_customer_from_company,
    exact_copy_sales_invoice,
    get_email_ids,
    remove_link_tags
)
from microsynth.microsynth.credits import (
    allocate_credits,
    get_total_credit,
    get_credit_accounts,
    get_applicable_customer_credits,
    get_credit_account_balance,
    create_full_return
)
from microsynth.microsynth.jinja import get_destination_classification
from microsynth.microsynth.report.invoiceable_services.invoiceable_services import get_data as get_invoiceable_services


@frappe.whitelist()
def create_invoices(mode, company, customer, is_monthly_collective_run=False):
    """
    bench execute microsynth.microsynth.invoicing.create_invoices --kwargs "{ 'mode': 'Collective', 'company': 'Microsynth AG', 'customer': '40309', 'is_monthly_collective_run': True }"
    """
    kwargs={
        'mode': mode,
        'company': company,
        'customer': customer,
        'is_monthly_collective_run': is_monthly_collective_run
    }

    enqueue("microsynth.microsynth.invoicing.async_create_invoices",
        queue='long',
        timeout=15000,
        **kwargs)
    return {'result': _('Invoice creation started...')}


def print_invoices():
    """
    Print Sales Invoices for all Companies.
    Should be run by a weekly cronjob.

    bench execute microsynth.microsynth.invoicing.print_invoices
    """
    companies = frappe.db.get_all("Company", fields=['name'])
    for company in companies:
        async_create_invoices('Post', company['name'], None)


def get_tax_templates(delivery_notes):
    taxes = []
    for dn in delivery_notes:
        t = frappe.db.get_value("Delivery Note", dn, "taxes_and_charges")
        if t not in taxes:
            taxes.append(t)
    return taxes


def get_product_types(delivery_notes):
    product_types = set()
    for dn in delivery_notes:
        product_type = frappe.db.get_value('Delivery Note', dn, 'product_type')
        if product_type == 'Project':
            product_types.add(product_type)
        else:
            product_types.add('')
    return product_types


def make_collective_invoices(delivery_notes):
    """
    Make collective invoices from the given Delivery Notes. All documents must
    be for a single customer and from the same company.
    Considers customer credits if available.

    bench execute microsynth.microsynth.invoicing.make_collective_invoices --kwargs "{'delivery_notes': ['DN-BAL-23034973', 'DN-BAL-23114748'] }"
    """
    invoices = []

    if len(delivery_notes) > 0:

        customers = []
        companies = []
        for d in delivery_notes:
            cust = frappe.db.get_value("Delivery Note", d, "customer")
            if cust not in customers:
                customers.append(cust)
            comp = frappe.db.get_value("Delivery Note", d, "company")
            if comp not in companies:
                companies.append(comp)

        # validation:
        if len(set(customers)) != 1:
            frappe.log_error(message="The provided Delivery Notes do not have a single customer.\nDelivery Notes: {0}\nCustomers: {1}".format(delivery_notes, customers), title="invocing.make_collective_invoices")
            return invoices
        if len(set(companies)) != 1:
            frappe.log_error(message="The provided Delivery Notes are not from a single company.\nDelivery Notes: {0}\nCompanies: {1}".format(delivery_notes, companies), title="invocing.make_collective_invoices")
            return invoices

        customer = customers[0]
        company = companies[0]

        # check if there are multiple tax templates
        taxes = get_tax_templates(delivery_notes)
        product_types = get_product_types(delivery_notes)

        # create one invoice per tax template
        for tax in taxes:
            for product_type in product_types:
                filtered_dns = []
                for d in delivery_notes:
                    taxes_and_charges = frappe.db.get_value("Delivery Note", d, "taxes_and_charges")
                    d_product_type = frappe.db.get_value("Delivery Note", d, "product_type")
                    prod_type_fit = d_product_type == product_type or (d_product_type != 'Project' and product_type == '')
                    if taxes_and_charges == tax and prod_type_fit:
                        total = frappe.get_value("Delivery Note", d, "total")
                        if product_type == 'Project':
                            credit = get_total_credit(customer, company, 'Project')
                        else:
                            credit = get_total_credit(customer, company, 'Standard')
                        customer_credits = frappe.get_value("Customer", customer, "customer_credits")
                        if credit is not None and customer_credits == 'Credit Account':
                            # there is some credit - check if it is sufficient
                            if total <= credit:
                                filtered_dns.append(d)
                                credit = credit - total
                            else:
                                frappe.log_error(message="Delivery Note '{0}': \nInsufficient credit for customer {1}".format(d, customer), title="invocing.async_create_invoices")
                        else:
                            # there is no credit account
                            filtered_dns.append(d)

                if len(filtered_dns) > 0:
                    si = make_collective_invoice(filtered_dns)
                    if si:
                        invoices.append(si)
    return invoices


def make_carlo_erba_invoices(company):
    """
    run
    bench execute microsynth.microsynth.invoicing.make_carlo_erba_invoices --kwargs "{'company': 'Microsynth Seqlab GmbH'}"
    """
    all_invoiceable = get_invoiceable_services(filters={'company': company, 'customer': None})
    invoices = []
    for dn in all_invoiceable:
        if (dn.get('invoicing_method').upper() == "CARLO ERBA"
            and cint(dn.get('collective_billing')) == 0):  # Do not allow collective billing for Carlo Erba because the distributor must pass the invoices to the order customer individually

            si = make_invoice(dn.get('delivery_note'))
            invoices.append(si)
        else:
            continue

    return invoices


def fetch_sales_order_id(delivery_note_id):
    """
    Fetch the Sales Order ID from the Delivery Note. Throws an error if multiple or no Sales Orders are found.

    bench execute microsynth.microsynth.invoicing.fetch_sales_order --kwargs "{'delivery_note_id': 'DN-BAL-25001234'}"
    """
    dn_doc = frappe.get_doc("Delivery Note", delivery_note_id)
    sales_order_ids = set()
    for item in dn_doc.items:
        if item.against_sales_order:
            sales_order_ids.add(item.against_sales_order)

    if len(sales_order_ids) > 1:
        msg = f"Delivery Note '{delivery_note_id}': Multiple Sales Orders found: {', '.join(list(sales_order_ids))}"
        # frappe.log_error(message=msg, title="invoicing.fetch_sales_orders")
        frappe.throw(msg)
    elif len(sales_order_ids) == 1:
        so_id = next(iter(sales_order_ids))
        return so_id, dn_doc
    else:
        msg = f"Delivery Note '{delivery_note_id}': No Sales Order found.", "invoicing.async_create_invoices"
        # frappe.log_error(message=msg, title="invoicing.fetch_sales_orders")
        frappe.throw(msg)


def fetch_sales_order_credit_accounts(delivery_note_id):
    """
    Fetch the Credit Accounts linked on the Sales Order of the given Delivery Note.
    Throws an error if multiple or no Sales Orders are found.

    bench execute microsynth.microsynth.invoicing.fetch_sales_order_credit_accounts --kwargs "{'delivery_note_id': 'DN-BAL-25001234'}
    """
    sales_order_credit_accounts = []
    so_id, dn_doc = fetch_sales_order_id(delivery_note_id)
    credit_account_ids = get_credit_accounts(so_id)
    if credit_account_ids:
        # get applicable customer credits
        raw_customer_credits = get_applicable_customer_credits(dn_doc.customer, dn_doc.company, credit_account_ids)
        # filter for Active Credit Accounts avoiding duplicates
        sales_order_credit_accounts = list({
            entry.get('credit_account')
            for entry in raw_customer_credits
            if entry.get('credit_account_status') != 'Disabled'
        })
    return sales_order_credit_accounts


def async_create_invoices(mode, company, customer, is_monthly_collective_run=False):
    """
    TODO: Rename this function and all its calls since it is not asynchronous itself
    run
    bench execute microsynth.microsynth.invoicing.async_create_invoices --kwargs "{ 'mode': 'Electronic', 'company': 'Microsynth AG', 'customer': '1234' }"
    """
    # TODO: Refactor this function
    credit_account_cache = {}
    send_balance_warnings = datetime.today().weekday() == 1  # only on Tuesdays
    # # Not implemented exceptions to catch cases that are not yet developed
    # if company != "Microsynth AG":
    #     frappe.throw("Not implemented: async_create_invoices for company '{0}'".format(company))
    #     return
    if mode not in ["Post", "Electronic", "Collective", "CarloErba"]:
        frappe.throw("Not implemented: async_create_invoices for mode '{0}'".format(mode))
        return
    if is_monthly_collective_run and mode != "Collective":
        frappe.throw(f"async_create_invoices with is_monthly_collective_run=True can only be executed in mode 'Collective', not in mode '{mode}'")
        return

    # Standard processing
    if (mode in ["Post", "Electronic"]):
        # individual invoices
        if mode == "Electronic":
            all_invoiceable = get_invoiceable_services(filters={'company': company, 'customer': customer})
        else:
            # exclude punchout invoices, because punchout invoices must be send electronically
            all_invoiceable = get_invoiceable_services(filters={'company': company, 'customer': customer, 'exclude_punchout': 1})
        count = 0
        insufficient_credit_warnings = {}

        for dn in all_invoiceable:
            opened_sales_order = None
            try:
                # Check if Sales Order is Closed.
                so_id, dn_doc = fetch_sales_order_id(dn.get('delivery_note'))
                so_status = frappe.get_value("Sales Order", so_id, "status")
                if so_status == 'Closed':
                    if dn_doc.grand_total == 0:
                        # close the Delivery Note
                        dn_doc.update_status('Closed')
                        continue  # skip invoicing for Delivery Notes with grand total 0 that are linked to a Closed Sales Order.
                    allowed_items = ['0969', '0975']
                    # Check if Delivery Note contains Item 0969 or 0975 with a lower quantity than on the Sales Order,
                    # open the Sales Order before invoicing and close it again afterwards.
                    contains_allowed_item = False
                    dn_qty_allowed_item = None
                    for item in dn_doc.items:
                        if item.item_code in allowed_items:
                            contains_allowed_item = True
                            dn_qty_allowed_item = item.qty
                            break
                    if contains_allowed_item:
                        so_doc = frappe.get_doc("Sales Order", so_id)
                        for so_item in so_doc.items:
                            if so_item.item_code in allowed_items:
                                if so_item.qty > dn_qty_allowed_item:
                                    # reopen Sales Order
                                    so_doc.update_status('To Bill')
                                    opened_sales_order = so_doc.name
                                    break
                                else:
                                    reason = (
                                        f"Sales Order {so_id} is Closed and contains one of the items allowing invoicing anyway ({', '.join(allowed_items)}), "
                                        f"but invoicing is not permitted because the quantity of Item {so_item.item_code} in Delivery Note {dn_doc.name} "
                                        f"was not reduced compared to Sales Order {so_id} and it is therefore not clear why Sales Order {so_id} was Closed."
                                    )
                                    email_template = frappe.get_doc("Email Template", "Unable to invoice Delivery Note")
                                    rendered_subject = frappe.render_template(email_template.subject, {'delivery_note_id': dn_doc.name})
                                    rendered_message = frappe.render_template(email_template.response, {'delivery_note_id': dn_doc.name, 'reason': reason})
                                    send_email_from_template(email_template, rendered_message, rendered_subject)
                                    #frappe.log_error(message=f"{reason} Going to skip invoicing. Send an automatic email.", title="invoicing.async_create_invoices")
                    else:
                        # send and log an error and skip invoicing
                        reason = f"Sales Order {so_id} of Delivery Note {dn_doc.name} is Closed and the Delivery Note does not contain Item {' or '.join(allowed_items)} that would allow invoicing anyway."
                        email_template = frappe.get_doc("Email Template", "Unable to invoice Delivery Note")
                        rendered_subject = frappe.render_template(email_template.subject, {'delivery_note_id': dn_doc.name})
                        rendered_message = frappe.render_template(email_template.response, {'delivery_note_id': dn_doc.name, 'reason': reason})
                        send_email_from_template(email_template, rendered_message, rendered_subject)
                        #frappe.log_error(message=f"{reason} Going to skip invoicing. Send an automatic email.", title="invoicing.async_create_invoices")
                        continue

                # # TODO: implement for other export categories
                # if dn.region != "CH":
                #     continue

                # TODO: implement for other product types. Requires setting the income accounts.
                # if dn.product_type not in ["Oligos", "Labels", "Sequencing"]:
                #     continue
                delivery_note_id = dn.get('delivery_note')

                if cint(dn.get('is_punchout') == 1) and mode != "Electronic":  # should never be true anymore due to filtering out punchout Delivery Notes above
                    # All punchout invoices must be send electronically
                    frappe.log_error(message="Cannot invoice {0}: \nPunchout invoices must be send electronically".format(delivery_note_id), title="invoicing.async_create_invoices")
                    continue

                # process punchout orders separately
                if cint(dn.get('is_punchout') == 1):
                    si = make_punchout_invoice(delivery_note_id)
                    if si:
                        transmit_sales_invoice(si)
                    continue

                # If DN has Product Type Project, ensure there is no Active Project Credit Account for the Customer
                # that was omitted from the enabled_credit_accounts. If such exists, skip the whole DN.
                sales_order_credit_accounts = None
                if dn.get('product_type') == 'Project':
                    skip_dn = False
                    customer_active_accounts = frappe.get_all("Credit Account", filters={
                        'customer': dn.get('customer'),
                        'status': 'Active'
                    }, fields=['name'])
                    sales_order_credit_accounts = fetch_sales_order_credit_accounts(delivery_note_id)

                    for account in customer_active_accounts:
                        if account['name'] not in credit_account_cache:
                            credit_account_cache[account['name']] = frappe.get_doc("Credit Account", account['name'])
                        credit_account_doc = credit_account_cache[account['name']]
                        acc_ptypes = [pt.product_type for pt in credit_account_doc.product_types if getattr(pt, 'product_type', None)]
                        if 'Project' in acc_ptypes and account['name'] not in sales_order_credit_accounts:
                            reason = f"Delivery Note '{delivery_note_id}': Customer {dn.get('customer')} has an active Project Credit Account {account['name']} which is not included in the Sales Order credit accounts."
                            email_template = frappe.get_doc("Email Template", "Unable to invoice Delivery Note")
                            rendered_subject = frappe.render_template(email_template.subject, {'delivery_note_id': delivery_note_id})
                            rendered_message = frappe.render_template(email_template.response, {'delivery_note_id': delivery_note_id, 'reason': reason})
                            send_email_from_template(email_template, rendered_message, rendered_subject)
                            #frappe.log_error(message=f"{reason} Going to skip invoicing. Send an automatic email.", title="invoicing.async_create_invoices")
                            skip_dn = True
                            break
                    if skip_dn:
                        # do not invoice this Delivery Note
                        continue

                requires_balance_warning = frappe.get_value("Customer", dn.get('customer'), "customer_credits") == 'Credit Account'
                # Customers with customer_credits = "Credit Account" should receive an email if the credits are not sufficient to cover the invoice
                if requires_balance_warning:
                    credit = 0.0
                    if sales_order_credit_accounts is None:  # avoid fetching again
                        sales_order_credit_accounts = fetch_sales_order_credit_accounts(delivery_note_id)
                    # Get balance of all sales order credit accounts and store the sum in 'credit'
                    # Skip credit accounts that do not apply to this Delivery Notes product type and log an error
                    for credit_account_id in sales_order_credit_accounts:
                        if credit_account_id not in credit_account_cache:
                            credit_account_cache[credit_account_id] = frappe.get_doc("Credit Account", credit_account_id)
                        credit_account_doc = credit_account_cache[credit_account_id]
                        ca_product_types = [pt.product_type for pt in credit_account_doc.product_types if getattr(pt, 'product_type', None)]

                        if dn.get('product_type') and ca_product_types:
                            if dn.get('product_type') not in ca_product_types:
                                msg = f"WARNING: Delivery Note '{delivery_note_id}': Credit Account '{credit_account_id}' is not applicable for product type '{dn.get('product_type')}'. Please check manually."
                                frappe.log_error(message=msg, title="invoicing.async_create_invoices")
                            credit += get_credit_account_balance(credit_account_id)

                    total = frappe.get_value("Delivery Note", delivery_note_id, "total")
                    if total > credit:
                        if send_balance_warnings:
                            dn_customer = dn.get('customer')
                            if not dn_customer in insufficient_credit_warnings:
                                insufficient_credit_warnings[dn_customer] = {}
                            insufficient_credit_warnings[dn_customer][delivery_note_id] = {'total': total,
                                                                                    'currency': dn.get('currency'),
                                                                                    'credit': round(credit, 2),
                                                                                    'customer_name': dn.get('customer_name'),
                                                                                    'web_order_id': dn_doc.web_order_id,
                                                                                    'language': dn_doc.language}
                        continue

                # only process DN that are invoiced individually, not collective billing
                if cint(dn.get('collective_billing')) == 0:
                    if mode == "Post":
                        if dn.get('invoicing_method') == "Post":
                            si = make_invoice(delivery_note_id)
                            transmit_sales_invoice(si)
                            count += 1
                            # if count >= 20 and company != "Microsynth AG":
                            #     break
                    else:
                        # TODO process other invoicing methods

                        if dn.get('invoicing_method').upper() == "CARLO ERBA":
                            # do not process Carlo Erba invoices with electronic and Post invoices
                            continue

                        if dn.get('invoicing_method') not in ["Email", "Paynet", "ARIBA", "GEP", "Chorus"]:
                            continue

                        # TODO there seems to be an issue here: both branches ("Post"/ not "Post") do the same
                        if dn.get('invoicing_method') != "Post":
                            si = make_invoice(delivery_note_id)
                            transmit_sales_invoice(si)
                            count += 1

            except Exception as err:
                message = f"Cannot invoice {dn.get('delivery_note')}: \n{err}\n{traceback.format_exc()}"
                frappe.log_error(message=message, title="invoicing.async_create_invoices")
                #print(message)
            finally:
                if opened_sales_order:
                    # Close previously opened Sales Order
                    so_id, dn_doc = fetch_sales_order_id(dn.get('delivery_note'))
                    so_doc = frappe.get_doc("Sales Order", so_id)
                    so_doc.update_status('Closed')

        if send_balance_warnings:
            for dn_customer, warnings in insufficient_credit_warnings.items():  # should contain always one customer
                try:
                    if len(warnings) < 1:
                        continue
                    language = 'en'
                    dn_details = ""

                    for delivery_note, values in warnings.items():
                        currency = values['currency']
                        dn_details += f"""{f"Web Order ID {values['web_order_id']} / " if values['web_order_id'] else ''}{delivery_note}: {values['total']} {currency}<br>"""
                        customer_name = values['customer_name']
                        credit = values['credit']
                        language = values['language']  # This will take the language of the arbitrary last Delivery Note, but we do not support multiple languages at once.

                    if language == 'de':
                        email_template = frappe.get_doc("Email Template", "Aufgebrauchtes Guthaben")
                    elif language == 'en':
                        email_template = frappe.get_doc("Email Template", "Insufficient credit")
                    elif language == 'fr':
                        email_template = frappe.get_doc("Email Template", "Crédit utilisé")
                    else:
                        email_template = frappe.get_doc("Email Template", "Insufficient credit")

                    rendered_subject = frappe.render_template(email_template.subject, {'customer_id': dn_customer, 'company': company})
                    values_to_render = {
                        'customer_id': dn_customer,
                        'customer_name': customer_name,
                        'credit': credit,
                        'currency': currency,
                        'company': company,
                        'dn_details': dn_details
                    }
                    rendered_message = frappe.render_template(email_template.response, values_to_render)
                    send_email_from_template(email_template, rendered_message, rendered_subject)
                except Exception as e:
                    frappe.log_error(message=f"Unable to send an email about insufficient Customer Credits to Customer '{dn_customer}' due to the following error:\n{e}\n\n{warnings=}", title="invoicing.async_create_invoices")

    elif mode == "CarloErba":
        invoices = make_carlo_erba_invoices(company = company)
        transmit_carlo_erba_invoices(invoices)

    elif mode == "Collective":
        # colletive invoices
        all_invoiceable = get_invoiceable_services(filters={'company': company, 'customer': customer, 'collective_billing': 1})
        customers = []

        for dn in all_invoiceable:
            # TODO process other invoicing methods
            if dn.get('invoicing_method') not in  ["Email", "Post", "Intercompany", "Chorus", "X-Rechnung", "Peppol", "Scientist"]:
                frappe.log_error(message="Cannot invoice {0}: \nThe invoicing method '{1}' is not implemented for collective billing".format(dn.get('delivery_note'), dn.get('invoicing_method')), title="invoicing.async_create_invoices")
                continue

            if (cint(dn.get('collective_billing')) == 1 and
                (cint(dn.get('is_punchout')) != 1 or dn.get('customer') in ['57022', '57023'] ) and  # allow collective billing for IMP / IMBA despite punchout
                dn.get('customer') not in customers):
                customers.append(dn.get('customer'))

        # for each customer, create one invoice per tax template for all dns
        for c in customers:
            try:
                dns = []
                for dn in all_invoiceable:
                    if (cint(dn.get('collective_billing')) == 1 and
                        (cint(dn.get('is_punchout')) != 1 or c in ['57022', '57023'] ) and  # allow collective billing for IMP / IMBA despite punchout
                        dn.get('customer') == c):
                        if not is_monthly_collective_run and dn.get('order_customer_collective_billing') == 1:
                            # if this is not the monthly collective run, only include DNs that are not marked for order customer collective billing
                            continue
                        dns.append(dn.get('delivery_note'))

                invoices = make_collective_invoices(dns)
                for invoice in invoices:
                    transmit_sales_invoice(invoice)

            except Exception as err:
                msg = f"Cannot create collective invoice for customer {c}:\n {str(err)}\n{traceback.format_exc()}"
                frappe.log_error(message=msg, title="invoicing.async_create_invoices")
    else:
        frappe.throw("Unknown mode '{0}' for async_create_invoices".format(mode))

    return


def set_income_accounts(sales_invoice):
    """
    Sets the income account for each item of a sales invoice based on the original income account entry and the country.
    For the credit item, the alternative account is defined by the currency. Requires a sales invoice object as input.
    """
    if sales_invoice.shipping_address_name:
        address = sales_invoice.shipping_address_name
    else:
        address = sales_invoice.customer_address

    country = frappe.db.get_value("Address", address, "country")
    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    intercompany = {}
    for item in sales_invoice.items:
        if item.get('sales_order') and item.get('sales_order') not in intercompany:
            intercompany[item.get('sales_order')] = frappe.get_value("Sales Order", item.get('sales_order'), "is_intercompany")

        if item.item_code == credit_item_code:
            # credit item
            item.income_account = get_alternative_account(item.income_account, sales_invoice.currency)
        elif item.get('sales_order') and intercompany[item.get('sales_order')] == 1:
            item.income_account = get_alternative_intercompany_income_account(item.income_account, sales_invoice.customer)
        else:
            # all other items
            item.income_account = get_alternative_income_account(item.income_account, country)
    sales_invoice.save()


@frappe.whitelist()
def get_income_accounts(customer, address, currency, sales_invoice_items):
    if type(sales_invoice_items) == str:
        sales_invoice_items = json.loads(sales_invoice_items)

    country = frappe.db.get_value("Address", address, "country")
    credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
    income_accounts = []
    intercompany = {}
    for item in sales_invoice_items:
        if item.get('sales_order') and item.get('sales_order') not in intercompany:
            intercompany[item.get('sales_order')] = frappe.get_value("Sales Order", item.get('sales_order'), "is_intercompany")

        if item.get("item_code") == credit_item_code:
            # credit item
            income_accounts.append(get_alternative_account(item.get("income_account"), currency))
        elif item.get('sales_order') and intercompany[item.get('sales_order')] == 1:
            income_accounts.append(get_alternative_intercompany_income_account(item.get("income_account"), customer))
        else:
            # all other items
            income_accounts.append(get_alternative_income_account(item.get("income_account"), country))
    return income_accounts


def make_invoice(delivery_note):
    """
    Includes customer credits. Do not use for customer projects.

    run
    bench execute microsynth.microsynth.invoicing.make_invoice --kwargs "{'delivery_note':'DN-BAL-23106510'}"
    """
    sales_invoice_content = make_sales_invoice(delivery_note)
    # compile document
    sales_invoice = frappe.get_doc(sales_invoice_content)
    company = frappe.get_value("Delivery Note", delivery_note, "company")
    sales_invoice.naming_series = get_naming_series("Sales Invoice", company)
    if not sales_invoice.invoice_to:
        sales_invoice.invoice_to = frappe.get_value("Customer", sales_invoice.customer, "invoice_to") # replace contact with customer's invoice_to contact
    #sales_invoice.set_advances()    # get advances (customer credit)
    if sales_invoice.total > 0:
        sales_invoice = allocate_credits(sales_invoice)  # check and allocate open customer credits

    # force-set tax_id (intrastat!)
    if not sales_invoice.tax_id:
        sales_invoice.tax_id = frappe.get_value("Customer", sales_invoice.customer, "tax_id")

    sales_invoice.insert()
    # get time-true conversion rate (not from predecessor)
    sales_invoice.conversion_rate = get_exchange_rate(from_currency=sales_invoice.currency, company=sales_invoice.company, date=sales_invoice.posting_date)
    # set income accounts
    set_income_accounts(sales_invoice)
    customer_invoicing_method = frappe.get_value("Customer", sales_invoice.customer, "invoicing_method")
    if customer_invoicing_method == "Chorus":
        goodwill_days = 20
    else:
        goodwill_days = 5
    # for payment reminders: set goodwill period
    sales_invoice.exclude_from_payment_reminder_until = getdate(sales_invoice.due_date) + timedelta(days=goodwill_days)
    sales_invoice.submit()
    # in case of customer credit, this will be covered by the sales_invoice:on_submit hook

    frappe.db.commit()

    return sales_invoice.name


def make_invoices(delivery_notes):
    """
    Includes customer credits. Do not use for customer projects.
    Create an invoice for a delivery note. Returns the sales invoice IDs

    run
    bench execute microsynth.microsynth.invoicing.make_invoices --kwargs "{'delivery_notes': ['DN-BAL-23106510'] }"
    """
    sales_invoices = []
    for dn in delivery_notes:
        si = make_invoice(dn)
        sales_invoices.append(si)
    return sales_invoices


def make_punchout_invoice(delivery_note):
    """
    Create an invoice for a delivery note of a punchout order. Returns the sales invoice ID.

    run
    bench execute microsynth.microsynth.invoicing.make_punchout_invoice --kwargs "{'delivery_note':'DN-BAL-23112515'}"
    """

    delivery_note = frappe.get_doc("Delivery Note", delivery_note)

    # get Sales Order to fetch punchout data not saved to the delivery note
    # TODO: remove fetching sales order once all delivery notes have the punchout shop
    sales_orders = []
    for x in delivery_note.items:
        if x.against_sales_order is not None and x.against_sales_order not in sales_orders:
            sales_orders.append(x.against_sales_order)

    if len(sales_orders) == 1:
        sales_order = frappe.get_doc("Sales Order", sales_orders[0])
    else:
        frappe.log_error(message="The delivery note '{0}' originates from none or multiple sales orders".format(delivery_note.name), title="invoicing.make_punchout_invoice")
        return None

    # set the punchout shop
    if delivery_note.punchout_shop is not None:
        punchout_shop = frappe.get_doc("Punchout Shop", delivery_note.punchout_shop)
    elif sales_order.punchout_shop is not None:
        punchout_shop = frappe.get_doc("Punchout Shop", sales_order.punchout_shop)
    else:
        frappe.log_error(message="Cannot invoice delivery note '{0}': Punchout Shop is not defined".format(delivery_note.name), title="invoicing.make_punchout_invoice")
        return None

    sales_invoice_content = make_sales_invoice(delivery_note.name)

    # compile document
    sales_invoice = frappe.get_doc(sales_invoice_content)
    company = frappe.get_value("Delivery Note", delivery_note.name, "company")
    sales_invoice.naming_series = get_naming_series("Sales Invoice", company)

    if punchout_shop.has_static_billing_address and punchout_shop.billing_contact:
        sales_invoice.invoice_to = punchout_shop.billing_contact

    if punchout_shop.has_static_billing_address and punchout_shop.billing_address:
        sales_invoice.customer_address = punchout_shop.billing_address

    # force-set tax_id (intrastat!)
    if not sales_invoice.tax_id:
        sales_invoice.tax_id = frappe.get_value("Customer", sales_invoice.customer, "tax_id")

    sales_invoice.insert()
    # get time-true conversion rate (not from predecessor)
    sales_invoice.conversion_rate = get_exchange_rate(from_currency=sales_invoice.currency, company=sales_invoice.company, date=sales_invoice.posting_date)
    # set income accounts
    set_income_accounts(sales_invoice)
    customer_invoicing_method = frappe.get_value("Customer", sales_invoice.customer, "invoicing_method")
    if customer_invoicing_method == "Chorus":
        goodwill_days = 20
    else:
        goodwill_days = 5
    # for payment reminders: set goodwill period
    sales_invoice.exclude_from_payment_reminder_until = getdate(sales_invoice.due_date) + timedelta(days=goodwill_days)

    sales_invoice.submit()
    frappe.db.commit()

    return sales_invoice.name


def make_punchout_invoices(delivery_notes):
    """
    Create an invoice for each delivery note of a punchout order. Returns the sales invoice IDs.

    run
    bench execute microsynth.microsynth.invoicing.make_punchout_invoices --kwargs "{'delivery_notes': [ 'DN-BAL-23132369', 'DN-BAL-23129612' ] }"
    """
    sales_invoices = []
    for dn in delivery_notes:
        si = make_punchout_invoice(dn)
        sales_invoices.append(si)
    return sales_invoices


def append_delivery_note_to_invoice(delivery_note_name, sales_invoice_doc=None):
    """
    Append a DN while preserving the sum of document-level discounts.

    Net Total discounts are prorated by the amount actually mapped.
    Percentage discounts become fixed amounts so they cannot affect unrelated deliveries.
    """
    dn_doc = frappe.get_doc("Delivery Note", delivery_note_name)
    si_discount = flt(sales_invoice_doc.discount_amount) if sales_invoice_doc else 0
    si_basis = sales_invoice_doc.apply_discount_on if sales_invoice_doc else "Net Total"
    si_total = flt(sales_invoice_doc.total) if sales_invoice_doc else 0
    dn_discount = flt(dn_doc.discount_amount)

    if sales_invoice_doc and (dn_doc.company != sales_invoice_doc.company or dn_doc.currency != sales_invoice_doc.currency):
        frappe.throw(f"Cannot append Delivery Note {delivery_note_name}: company and currency must match the Sales Invoice.")
    if dn_discount and si_discount and dn_doc.apply_discount_on != si_basis:
        frappe.throw(f"Cannot append Delivery Note {delivery_note_name}: Additional Discounts on Net Total and Grand Total cannot be combined.")

    new_si_doc = make_sales_invoice(source_name=delivery_note_name, target_doc=sales_invoice_doc)
    mapped_total = flt(new_si_doc.total) - si_total
    if dn_discount:
        if flt(dn_doc.total) <= 0 or mapped_total < 0 or flt(mapped_total, 2) > flt(dn_doc.total, 2):
            frappe.throw(f"Cannot determine the Additional Discount for Delivery Note {delivery_note_name}: invalid mapped total.")
        if dn_doc.apply_discount_on not in ("Net Total", "Grand Total"):
            frappe.throw(f"Cannot determine the Additional Discount for Delivery Note {delivery_note_name}: missing or unsupported discount basis.")
        if dn_doc.apply_discount_on == "Grand Total" and flt(mapped_total, 2) != flt(dn_doc.total, 2):
            frappe.throw(f"Cannot partially invoice Delivery Note {delivery_note_name} with an Additional Discount on Grand Total in a collective invoice.")
        # prorates the Delivery Note’s discount when only part of the DN is being invoiced
        dn_discount *= min(mapped_total / flt(dn_doc.total), 1)

    if sales_invoice_doc:
        sales_invoice_doc.additional_discount_percentage = 0
    new_si_doc.apply_discount_on = si_basis if si_discount else dn_doc.apply_discount_on
    new_si_doc.discount_amount = flt(si_discount + dn_discount, new_si_doc.precision("discount_amount"))
    new_si_doc.calculate_taxes_and_totals()
    return new_si_doc


def make_collective_invoice(delivery_notes):
    """

    run
    bench execute microsynth.microsynth.invoicing.make_collective_invoice --kwargs "{'delivery_notes': ['DN-BAL-23106590', 'DN-BAL-23113391', 'DN-BAL-23114506', 'DN-BAL-23115682']}"
    """

    query = f"""
        SELECT DISTINCT `parent`
        FROM `tabDelivery Note Item`
        WHERE `parent` in ({get_sql_list(delivery_notes)})
        AND `item_code` = "1008"
        """

    manual_intercompany_delivery_notes = [ x['parent'] for x in frappe.db.sql(query, as_dict=True) ]

    cleaned_delivery_notes = []
    for dn in delivery_notes:
        if dn not in  manual_intercompany_delivery_notes:
            cleaned_delivery_notes.append(dn)

    if len(cleaned_delivery_notes) == 0:
        # frappe.log_error(message=f"No delivery note to invoice found:\n{delivery_notes}", title="invoicing.make_collective_invoice")
        return None

    # create invoice from first delivery note
    sales_invoice_content = append_delivery_note_to_invoice(cleaned_delivery_notes[0])
    if len(cleaned_delivery_notes) > 1:
        for i in range(1, len(cleaned_delivery_notes)):
            # append items from other delivery notes
            sales_invoice_content = append_delivery_note_to_invoice(cleaned_delivery_notes[i], sales_invoice_content)

    # compile document
    sales_invoice = frappe.get_doc(sales_invoice_content)
    if not sales_invoice.invoice_to:
        sales_invoice.invoice_to = frappe.get_value("Customer", sales_invoice.customer, "invoice_to") # replace contact with customer's invoice_to contact

    company = frappe.get_value("Delivery Note", cleaned_delivery_notes[0], "company")
    sales_invoice.naming_series = get_naming_series("Sales Invoice", company)

    # sales_invoice.set_advances()    # get advances (customer credit)
    # Do not allocate credits for collective invoices
    # if sales_invoice.total > 0:
    #     sales_invoice = allocate_credits(sales_invoice)  # check and allocate open customer credits

    # force-set tax_id (intrastat!)
    if not sales_invoice.tax_id:
        sales_invoice.tax_id = frappe.get_value("Customer", sales_invoice.customer, "tax_id")

    sales_invoice.insert()
    # get time-true conversion rate (not from predecessor)
    sales_invoice.conversion_rate = get_exchange_rate(from_currency=sales_invoice.currency, company=sales_invoice.company, date=sales_invoice.posting_date)
    # set income accounts
    set_income_accounts(sales_invoice)
    customer_invoicing_method = frappe.get_value("Customer", sales_invoice.customer, "invoicing_method")
    if customer_invoicing_method == "Chorus":
        goodwill_days = 20
    else:
        goodwill_days = 5
    # for payment reminders: set goodwill period
    sales_invoice.exclude_from_payment_reminder_until = getdate(sales_invoice.due_date) + timedelta(days=goodwill_days)

    sales_invoice.submit()

    # in case of customer credit, this will be covered by the sales_invoice:on_submit hook

    frappe.db.commit()

    return sales_invoice.name


def make_monthly_collective_invoice(company, customer, month):
    """
    Make monthly collective invoices. Considers customer credits if available.

    run
    bench execute microsynth.microsynth.invoicing.make_monthly_collective_invoice --kwargs "{'company': 'Microsynth AG', 'customer': 35581487, 'month': 4}"
    """

    all_invoiceable = get_invoiceable_services(filters={'company': company, 'customer': customer})

    dns = []
    for dn in all_invoiceable:
        if (dn.get('date').month == month
            and cint(dn.get('collective_billing')) == 1
            and cint(dn.get('is_punchout')) != 1
            and dn.get('customer') == str(customer) ):
                dns.append(dn.get('delivery_note'))

    invoices = make_collective_invoices(dns)

    return invoices


def make_monthly_collective_invoices(company, customers, months):
    """
    run
    bench execute microsynth.microsynth.invoicing.make_monthly_collective_invoices --kwargs "{ 'company': 'Microsynth AG', 'customers':['35581487', '35581488', '35581490'], 'months': [ 1, 2, 3 ] }"
    """

    sales_invoices = []
    for customer in customers:
        for month in months:
            invoices = make_monthly_collective_invoice(company, customer, month)
            sales_invoices.append(invoices)
    return sales_invoices


def get_microsynth_zugferd_xml(sales_invoice, verify=True):
    """
    Override functions for ZUGFeRD content (fiscal representation, item rewrite)

    With the override, tax_id/address or item positions can be replaced.
    """
    try:
        data = prepare_zugferd_data(sales_invoice)

        # conditionally replace contents
        sinv = frappe.get_doc("Sales Invoice", sales_invoice)
        destination = get_destination_classification(si=sales_invoice)

        if sinv.company == "Microsynth AG" and destination == "EU" and sinv.product_type in ['Oligos', 'Material']:
            # override for fiscal representation corresponding to sales invoice print format
            data['tax_id'] = "ATU57564157"
            data['company_address'] = {
                'address_line1': "Postfach 56",
                'address_line2': "",
                'pincode': "6961",
                'city': "Wolfurt",
                'country_code': "AT"
            }

        # TODO: include an option to replace oligo items (refer to create_dict_of_invoice_info_for_cxml

        xml = frappe.render_template('erpnextswiss/erpnextswiss/zugferd/en16931.html', data)

        # verify the generated xml
        if verify:
            try:
                if not xml_check_xsd(xml=xml.encode('utf-8')):
                    frappe.log_error(message=_("XML validation failed for {0}").format(sales_invoice), title="Microsynth ZUGFeRD")
                    return None
            except Exception as err:
                frappe.log_error(message="XML validation error ({2}): {0}\n{1}".format(err, xml, sales_invoice), title="Microsynth ZUGFeRD XSD validation")
        return xml
    except Exception as err:
        frappe.log_error(message="Failure during XML generation for {1}: {0}".format(err, sales_invoice), title="Microsynth ZUGFeRD")
        return None


def get_microsynth_zugferd_pdf(docname, verify=True, format=None, doc=None, doctype="Sales Invoice", no_letterhead=0):
    """
    Function to get ZUGFeRD PDF with Microsynth value override
    """
    xml = None
    try:
        html = frappe.get_print(doctype, docname, format, doc=doc, no_letterhead=no_letterhead)
        try:
            pdf = get_pdf(html, print_format=format)
        except:
            # this is a fallback to Frappe ERPNext that does not support dynamic print format options (such as smart shrinking)
            pdf = get_pdf(html)

        xml = get_microsynth_zugferd_xml(docname)

        if xml:
            facturx_pdf = generate_from_binary(pdf, xml.encode('utf-8'))  ## Unicode strings with encoding declaration are not supported. Please use bytes input or XML fragments without declaration.
            return facturx_pdf
        else:
            # failed to generate xml, fallback
            return get_pdf(html)
    except Exception as err:
        frappe.log_error(message="Unable to create zugferdPDF for {2}: {0}\n{1}".format(err, xml, docname), title="Microsynth ZUGFeRD")
        # fallback to normal pdf
        return get_pdf(html)


def create_pdf_attachment(sales_invoice):
    """
    Creates the PDF file for a given Sales Invoice name and attaches the file to the record in the ERP.

    run
    bench execute microsynth.microsynth.invoicing.create_pdf_attachment --kwargs "{'sales_invoice': 'SI-BAL-23002642-1'}"
    """
    doctype = "Sales Invoice"
    printformat = "Sales Invoice"
    name = sales_invoice
    no_letterhead = False

    frappe.local.lang = frappe.db.get_value("Sales Invoice", sales_invoice, "language")

    title = frappe.db.get_value(doctype, name, "title")

    doctype_folder = create_folder(doctype, "Home")
    title_folder = create_folder(title, doctype_folder)

    #filecontent = frappe.get_print(doctype, name, printformat, doc=doc, as_pdf = True, no_letterhead=no_letterhead)
    filecontent = get_microsynth_zugferd_pdf(sales_invoice, format=printformat, no_letterhead=no_letterhead)

    save_and_attach(
        content = filecontent,
        to_doctype = doctype,
        to_name = name,
        folder = title_folder,
        hashname = None,
        is_private = True
    )


def get_sales_order_list_and_delivery_note_list(sales_invoice):
    """creates a dict with two keys sales_orders/delivery_notes with value of a list of respective ids"""

    sales_order_list = []
    delivery_note_list = []

    for item in sales_invoice.items:
        if item.sales_order and item.sales_order not in sales_order_list:
            sales_order_list.append(item.sales_order)
        if item.delivery_note and item.delivery_note not in delivery_note_list:
            delivery_note_list.append(item.delivery_note)

    return {"sales_orders": sales_order_list, "delivery_notes": delivery_note_list}


def get_sales_order_id_and_delivery_note_id(sales_invoice):
    """returns one sales_order_id and one or no delivery_note_id"""

    sos_and_dns = get_sales_order_list_and_delivery_note_list(sales_invoice)
    sales_orders = sos_and_dns["sales_orders"]
    delivery_notes = sos_and_dns["delivery_notes"]
    if len(sales_orders) < 1:
        frappe.throw("no sales orders. case not known")
    elif len(sales_orders) > 1:
        frappe.throw("too many sales orders. case not implemented.")
    sales_order_id = sales_orders[0]

    delivery_note_id = ""
    if len(delivery_notes) < 1:
        # may happen, accept this case!
        #frappe.throw("no delivery note")
        pass
    elif len(delivery_notes) > 1:
        frappe.throw("too many delivery notes. case not implemented.")
    else:
        delivery_note_id = delivery_notes[0]

    return {"sales_order_id":sales_order_id, "delivery_note_id": delivery_note_id}


def get_address_dict(customer, contact, address, country_codes):
    postal_address = {}
    deliver_to = []

    if contact:
        name = get_name(contact)

        if name != "":
            deliver_to.append(get_name(contact))

        if contact.department:
            deliver_to.append(contact.department)

        if contact.institute:
            deliver_to.append(contact.institute)

        if contact.room:
            deliver_to.append(contact.room)

    postal_address["id"] = replace_none(address.customer_address_id)
    postal_address["name"] = address.overwrite_company or customer
    postal_address["company_division"] = contact.institute if contact else None
    postal_address["first_name"] = contact.first_name if contact and contact.first_name != "-" else None
    postal_address["last_name"] = contact.last_name if contact else None
    postal_address["deliver_to"] = deliver_to
    postal_address["street1"] = address.address_line1
    postal_address["street2"] = address.address_line2
    postal_address["pin"] = address.pincode
    postal_address["city"] = address.city
    postal_address["country_code"] = country_codes[address.country].upper()

    return postal_address


def create_position_list(sales_invoice, exclude_shipping):
    """
    Create a list of the invoice positions of a sales_invoice as a list of dictionaries.
    Accept a Sales Invoice document or its name.

    bench execute microsynth.microsynth.invoicing.create_position_list --kwargs "{'sales_invoice': 'SI-BAL-26026916', 'exclude_shipping': True}"
    """
    if isinstance(sales_invoice, str):
        sales_invoice = frappe.get_doc("Sales Invoice", sales_invoice)

    def load_position_records(doctype, names, name_field):
        names = list(dict.fromkeys(names))
        if not names:
            return {}, {}
        records = frappe.get_all(doctype, filters={'name': ['in', names]},
            fields=['name', 'web_id', name_field])
        records_by_name = {record['name']: record for record in records}
        for name in names:
            if name not in records_by_name:
                frappe.throw(f"{doctype} {name} not found", frappe.DoesNotExistError)
        item_rows = frappe.get_all(f"{doctype} Item",
            filters={'parent': ['in', names], 'parenttype': doctype, 'parentfield': 'items'},
            fields=['parent', 'item_code', 'qty'], order_by='idx asc')
        items_by_parent = {name: [] for name in names}
        for row in item_rows:
            items_by_parent[row['parent']].append(row)
        return records_by_name, items_by_parent

    oligos, oligo_items = load_position_records(
        'Oligo', [row.oligo for row in sales_invoice.oligos], 'oligo_name')
    samples, sample_items = load_position_records(
        'Sample', [row.sample for row in sales_invoice.samples], 'sample_name')
    item_details = {}

    for item in sales_invoice.items:
        item_details[item.item_code] = item

    positions = []
    number = 0
    used_items = {}

    tax_rate = sales_invoice.taxes[0].rate if len(sales_invoice.taxes)>0 else 0

    for o in sales_invoice.oligos:
        position = {}
        number += 1
        rate_total = 0
        oligo = oligos[o.oligo]

        for row in oligo_items[o.oligo]:
            if row['item_code'] in item_details:
                rate_total += row['qty'] * item_details[row['item_code']].rate

            if row['item_code'] not in used_items:
                used_items[row['item_code']] = row['qty']
            else:
                used_items[row['item_code']] = used_items[row['item_code']] + row['qty']

        position["number"] = number
        position["item"] = "{0}-{1}".format(sales_invoice.web_order_id, oligo['web_id'])
        position["description"] = oligo['oligo_name']
        position["quantity"] = 1
        position["uom"] = "Pcs"
        position["rate"] = rate_total
        position["amount"] = rate_total
        position["tax_rate"] = tax_rate if rate_total > 0 else 0
        position["tax_amount"] = tax_rate * rate_total / 100
        if position["amount"] > 0:
            positions.append(position)

    for s in sales_invoice.samples:
        position = {}
        number += 1
        rate_total = 0
        sample = samples[s.sample]

        for row in sample_items[s.sample]:
            if row['item_code'] in item_details:
                rate_total += row['qty'] * item_details[row['item_code']].rate

            if row['item_code'] not in used_items:
                used_items[row['item_code']] = row['qty']
            else:
                used_items[row['item_code']] = used_items[row['item_code']] + row['qty']

        position["number"] = number
        position["item"] = "{0}-{1}".format(sales_invoice.web_order_id, sample['web_id'])
        position["description"] = sample['sample_name']
        position["quantity"] = 1
        position["uom"] = "Pcs"
        position["rate"] = rate_total
        position["amount"] = rate_total
        position["tax_rate"] = tax_rate  if rate_total > 0 else 0
        position["tax_amount"] = tax_rate * rate_total / 100
        if position["amount"] > 0:
            positions.append(position)

    for n in sales_invoice.items:
        if n.item_group == "Shipping" and exclude_shipping:
            continue
        elif n.amount == 0:
            # exclude items without cost
            # TODO: This might conflict with PunchoutBuyerShops.ItemZeroPriceHandling or other webshop settings
            continue
        else:
            if n.item_code not in used_items:
                position = {}

                if number > 0:
                    number += 1
                    position["number"] = number
                else:
                    position["number"] = n.idx

                position["item"] = n.item_code
                position["description"] = n.item_name
                position["quantity"] = n.qty
                position["uom"] = n.stock_uom
                position["rate"] = n.rate
                position["amount"] = n.amount
                position["tax_rate"] = tax_rate if n.amount > 0 else 0
                position["tax_amount"] = tax_rate * n.amount / 100
                if position["amount"] > 0:
                    positions.append(position)

            elif n.qty > used_items[n.item_code]:
                # more items in positions than used in oligos and samples
                position = {}

                if number > 0:
                    number += 1
                    position["number"] = number
                else:
                    position["number"] = n.idx

                position["item"] = n.item_code
                position["description"] = n.item_name
                position["quantity"] = n.qty - used_items[n.item_code]
                position["rate"] = n.rate
                position["amount"] = n.amount
                position["tax_rate"] = tax_rate if n.amount > 0 else 0
                position["tax_amount"] = tax_rate * n.amount / 100
                if position["amount"] > 0:
                    positions.append(position)

    return positions


def get_shipping_item(items):
    for i in reversed(items):
        if i.item_group == "Shipping":
            print(i)
            return i.item_code


def create_country_name_to_code_dict():
    country_codes = {}
    country_query = frappe.get_all("Country", fields=['name', 'code'])
    for code_dict in country_query:
        country_codes[code_dict['name']] = code_dict['code']
    return country_codes


def create_dict_of_invoice_info_for_cxml(sales_invoice, mode):
    """ Doc string """

    shipping_address = frappe.get_doc("Address", sales_invoice.shipping_address_name)
    shipping_contact = frappe.get_doc("Contact", sales_invoice.shipping_contact or sales_invoice.contact_person)

    customer = frappe.get_doc("Customer", sales_invoice.customer)
    company_details = frappe.get_doc("Company", sales_invoice.company)
    company_address = frappe.get_doc("Address", sales_invoice.company_address)
    contact_person = frappe.get_doc("Contact", sales_invoice.contact_person)

    settings = frappe.get_doc("Microsynth Settings", "Microsynth Settings")

    punchout_shop = frappe.get_doc("Punchout Shop", sales_invoice.punchout_shop) if sales_invoice.is_punchout else None

    # define billing address
    if sales_invoice.is_punchout and punchout_shop.has_static_billing_address:
        billing_address = frappe.get_doc("Address", punchout_shop.billing_address)
        billing_contact = frappe.get_doc("Contact", punchout_shop.billing_contact)
    else:
        billing_address = frappe.get_doc("Address", sales_invoice.customer_address)
        billing_contact = frappe.get_doc("Contact", sales_invoice.invoice_to)

    # define shipping costs on header/item level
    if mode in ["ARIBA", "GEP"]:
        # shipping for Ariba (standard) is listed on header level, shipping for GEP is listed on item level
        if sales_invoice.is_punchout:
            shipping_as_item = punchout_shop.cxml_shipping_as_item
        elif mode == "GEP":
            shipping_as_item = True
        else:
            shipping_as_item = False
    elif mode == "Paynet":
        shipping_as_item = True
    else:
        shipping_as_item = True

    # calculate shipping costs on header level
    shipping_costs = 0
    if not shipping_as_item:
        for n in sales_invoice.items:
            if n.item_group == "Shipping":
                shipping_costs += n.amount

    # TODO Ariba IDs if not punchout --> customer.invoice_network_id, log an error if not set
    # TODO tax detail description: <Description xml:lang = "en">0.0% tax exempt</Description>
    # other data

    if mode == "ARIBA":
        sender_network_id = settings.ariba_id
    elif mode == "GEP" and sales_invoice.company == "Microsynth Seqlab GmbH":
        sender_network_id = "SEQLAB"
    elif mode == "GEP" and sales_invoice.is_punchout:
        sender_network_id = punchout_shop.supplier_network_id
    elif mode == "GEP":
        sender_network_id = "MICROSYNTH"
    elif mode == "Paynet":
        sender_network_id = settings.paynet_id
    else:
        sender_network_id = None

    # validate receiver ID
    if not(customer.invoice_network_id):
        frappe.throw("Customer '{0}' has no 'invoice_network_id'".format(customer.name))

    # validate external supplier id for listed receivers
    if customer.invoice_network_id in [ "41100000239079338" ] and not(customer.ext_supplier_id):
        frappe.throw("Customer '{0}' has no 'ext_supplier_id'".format(customer.name))

    # Supplier tax ID
    if "CHE" in company_details.tax_id and "MWST" not in company_details.tax_id.upper():
        supplier_tax_id = company_details.tax_id + " MWST"
    else:
        supplier_tax_id = company_details.tax_id

    # Fiscal representation
    if (sales_invoice.company == "Microsynth AG" and
            (sales_invoice.product_type in ["Oligos", "Material"])):
        from microsynth.microsynth.jinja import get_destination_classification
        destination = get_destination_classification(si=sales_invoice.name)

        if destination == "EU" :
            # overwrite company address and tax ID
            company_address = frappe.get_doc("Address", "Microsynth AG - Fiscal Representation")
            supplier_tax_id = "ATU57564157"

    bank_account = frappe.get_doc("Account", sales_invoice.debit_to)
    tax_rate = sales_invoice.taxes[0].rate if len(sales_invoice.taxes) > 0 else 0

    country_codes = create_country_name_to_code_dict()

    posting_timepoint = get_posting_datetime(sales_invoice)

    ship_to_address = get_address_dict(
        customer = sales_invoice.customer_name,
        contact = shipping_contact,
        address = shipping_address,
        country_codes = country_codes )

    bill_to_address = get_address_dict(
        customer = sales_invoice.customer_name,
        contact = billing_contact,
        address = billing_address,
        country_codes = country_codes )

    sender_address = get_address_dict(
        customer = company_details.company_name,
        contact = None,
        address = company_address,
        country_codes = country_codes )

    if sales_invoice.payment_terms_template:
        terms_template = frappe.get_doc("Payment Terms Template", sales_invoice.payment_terms_template)
    else:
        terms_template = frappe.get_doc("Payment Terms Template", customer.payment_terms)

    # create sets of strings for delivery_note and sales_order
    order_names = []
    delivery_note_names = []
    for n in sales_invoice.items:
        if n.delivery_note:
            if n.delivery_note not in delivery_note_names:
                delivery_note_names.append(n.delivery_note)
        if n.sales_order:
            if n.sales_order not in order_names:
                order_names.append(n.sales_order)

    delivery_note_dates = []
    for del_note in delivery_note_names:
        dn_date = frappe.db.get_value('Delivery Note', del_note, 'posting_date')
        dn_date_str = frappe.utils.get_datetime(dn_date).strftime('%Y%m%d')
        delivery_note_dates.append(dn_date_str)

    # order reference /
    if sales_invoice.is_punchout:
        order_reference = sales_invoice.po_no
    elif billing_contact.room and billing_contact.room.upper().strip().startswith("KST"):
        if (sales_invoice.po_no and
                (sales_invoice.po_no.startswith("4700") or
                 sales_invoice.po_no.startswith("4500"))):
            # Consider orders with purchase order number starting with 4700 or 4500 as orders with reference for UZH
            order_reference = sales_invoice.po_no
        else:
            # Special order reference for UZH
            order_reference = "{mail} / {cost_center} / {po}".format(
                mail = billing_contact.department,
                cost_center = billing_contact.room.replace("KST", "").strip(),
                po = sales_invoice.po_no)
    else:
        order_reference = sales_invoice.po_no

    # Customer id
    if sales_invoice.is_punchout and sales_invoice.punchout_shop == "EPFL":
        customer_id = 11309
    else:
        customer_id = customer.name

    raw_timestamp = datetime.now(tz=ZoneInfo('Europe/Zurich')).strftime("%Y-%m-%dT%H:%M:%S%z")
    timestamp = f"{raw_timestamp[:-2]}:{raw_timestamp[-2:]}"  # add a colon to fulfil ISO 8601
    raw_invoice_date = posting_timepoint.replace(tzinfo=ZoneInfo('Europe/Zurich')).strftime("%Y-%m-%dT%H:%M:%S%z")
    invoice_date = f"{raw_invoice_date[:-2]}:{raw_invoice_date[-2:]}"

    data = {'basics' : {'sender_network_id' :   sender_network_id,
                        'receiver_network_id':  customer.invoice_network_id,
                        'shared_secret':        settings.ariba_secret if mode == "ARIBA" else "",
                        'paynet_sender_pid':    settings.paynet_id,
                        'payload_id':           posting_timepoint.strftime("%Y%m%d%H%M%S") + str(random.randint(0, 10000000)) + "@microsynth.ch",
                        'transaction_id':       sales_invoice.name + "--" + datetime.now().strftime("%Y%m%d%H%M%S"),              # Transaction ID for yellowbill. Max 50 chars, no underscore '_'
                        'timestamp':            timestamp,
                        'supplier_id':          replace_none(customer.ext_supplier_id),
                        'customer_id':          customer_id,
                        'is_punchout':          sales_invoice.is_punchout,
                        'order_id':             replace_none(order_reference),
                        'currency':             sales_invoice.currency,
                        'invoice_id':           sales_invoice.name,
                        'invoice_date':         invoice_date,
                        'invoice_date_only':    posting_timepoint.strftime("%Y-%m-%d"),
                        'invoice_date_paynet':  posting_timepoint.strftime("%Y%m%d"),
                        'due_date':             sales_invoice.due_date.strftime("%Y-%m-%d"),
                        'pay_in_days':          terms_template.terms[0].credit_days,
                        'sales_order_id':       sales_invoice.items[0].sales_order,
                        'delivery_note_id':     sales_invoice.items[0].delivery_note,
                        'delivery_note_date_paynet':  "" # delivery_note.creation.strftime("%Y%m%d"),
                        },
            'cxml' : {},
            'yellowbill': {
                        'has_referenced_positions':
                                            (sales_invoice.is_punchout or
                                            (sales_invoice.po_no and
                                                (sales_invoice.po_no.startswith("4700") or      # Consider orders with purchase order number starting with 4700 or 4500 as orders with reference for UZH
                                                 sales_invoice.po_no.startswith("4500")))
                                            or False)
            },
            'remitTo' : {'name':            sales_invoice.company,
                        'street':           company_address.address_line1,
                        'pin':              company_address.pincode,
                        'city':             company_address.city,
                        'iso_country_code': country_codes[company_address.country].upper(),
                        'supplier_tax_id':  supplier_tax_id
                        },
            'billTo' : {'address':          bill_to_address
                        },
            'from' :    {'name':            company_details.company_name,
                        'street':           company_address.address_line1,
                        'pin':              company_address.pincode,
                        'city':             company_address.city,
                        'iso_country_code': country_codes[company_address.country].upper(),
                        'address':          sender_address,
                        'supplier_tax_id':  supplier_tax_id
                        },
            'soldTo' :  {'address':         bill_to_address
                        },
            'shipFrom' : {'name':           company_details.company_name,
                        'street':           company_address.address_line1,
                        'pin':              company_address.pincode,
                        'city':             company_address.city,
                        'iso_country_code': country_codes[company_address.country].upper()
                        },
            'shipTo' : {'address':          ship_to_address
                        },
            'contact':  {'full_name':       contact_person.full_name},
            'order':    {'names':           ", ".join(order_names)
                        },
            'delivery_note': {'names':      ", ".join(delivery_note_names),
                        'dates':            ", ".join(delivery_note_dates)
                        },
            'receivingBank' : {'swift_id':  bank_account.bic,
                        'bic':              bank_account.bic,
                        'iban_id':          bank_account.iban,
                        'account_name':     bank_account.company,
                        'account_id':       bank_account.iban,
                        'account_type':     'Checking',
                        'branch_name':      bank_account.bank_name + " " + bank_account.bank_branch_name if bank_account.bank_branch_name else bank_account.bank_name
                        },
            'extrinsic' : {'buyerVatId':                customer.tax_id,
                        'supplierVatId':                supplier_tax_id,
                        'supplierCommercialIdentifier': company_details.tax_id
                        },
            'positions': create_position_list(sales_invoice = sales_invoice, exclude_shipping = not shipping_as_item),
            'tax' :     {'amount' :         sales_invoice.total_taxes_and_charges,
                        'taxable_amount' :  sales_invoice.net_total,
                        'percent' :         tax_rate,
                        'taxPointDate' :    invoice_date,
                        'description' :     sales_invoice.taxes[0].description if len(sales_invoice.taxes)>0 else 0
                        },

            # shipping for Ariba is listed on header level, shipping for GEP is listed on item level
            'shippingTax' : {'taxable_amount':  shipping_costs,
                        'amount':               shipping_costs * tax_rate / 100,
                        'percent':              tax_rate,
                        'taxPointDate':         invoice_date,
                        'description' :         "{0}% shipping tax".format(tax_rate)
                        },
            'summary' : {'subtotal_amount' :        sales_invoice.net_total,
                        'shipping_amount' :         shipping_costs,
                        'gross_amount' :            sales_invoice.rounded_total or sales_invoice.grand_total,
                        'total_amount_without_tax': sales_invoice.net_total,
                        'net_amount' :              sales_invoice.rounded_total or sales_invoice.grand_total,
                        'due_amount' :              sales_invoice.rounded_total or sales_invoice.grand_total
                        }
            }
    return data


def escape_chars_for_xml(text):
    """
    Escape characters for ariba cXML
    """
    return text.replace("&", "&amp;")


def adjust_si_to_dn(dn_doc, si_doc, debug=False):
    """
    Adjust the items and quantities of the Sales Invoice to match the intercompany Delivery Note:
    1. Clear all oligos, samples, items from the Sales Invoice
    2. Copy all oligos, samples, items from the Delivery Note to the Sales Invoice
    3. Recalculate totals
    """
    default_cost_center = frappe.get_value("Company", si_doc.company, "cost_center")

    if debug:
        print(f"[adjust_si_to_dn] Start. DN={dn_doc.name}, SI={si_doc.name}")
        print(f"[adjust_si_to_dn] Default cost center for SI company {si_doc.company}: {default_cost_center}")
        print(f"[adjust_si_to_dn] DN totals before copy: {dn_doc.total}")
        print(f"[adjust_si_to_dn] SI totals before copy: {si_doc.total}")

    if len(dn_doc.oligos) > 0:
        if debug: print(f"[adjust_si_to_dn] Copying {len(dn_doc.oligos)} oligos ...")
        si_doc.oligos = []
        for dn_oligo in dn_doc.oligos:
            si_doc.append("oligos", {
                'oligo': dn_oligo.oligo
            })
    if len(dn_doc.samples) > 0:
        if debug: print(f"[adjust_si_to_dn] Copying {len(dn_doc.samples)} samples ...")
        si_doc.samples = []
        for dn_sample in dn_doc.samples:
            si_doc.append("samples", {
                'sample': dn_sample.sample
            })
    if len(dn_doc.items) > 0:
        so_id = dn_doc.po_no  # DN.po_no contains the SO ID
        if debug: print(f"[adjust_si_to_dn] Copying {len(dn_doc.items)} items ...")
        si_doc.items = []
        for dn_item in dn_doc.items:
            si_doc.append("items", {
                'item_code': dn_item.item_code,
                'item_name': dn_item.item_name,
                'qty': dn_item.qty,
                'rate': dn_item.rate,
                'sales_order': so_id,
                'cost_center': default_cost_center
            })
    # Recalculate totals after modification
    si_doc.calculate_taxes_and_totals()
    if debug:
        print(f"[adjust_si_to_dn] SI totals after copy: {si_doc.total}")
    return si_doc


def create_si_content_from_so(so_id, debug=False):
    """
    Create a Sales Invoice content from a Sales Order for the end customer.
    Adjust the items and quantities of the Sales Invoice to match the intercompany Delivery Note specified by the PO NO matching the Sales Order.

    This function is derived from [create_si_from_so] and resembles the function [make_sales_invoice_from_so], but does not insert or submit the document, only prepares the content.

    bench execute microsynth.microsynth.invoicing.create_si_content_from_so --kwargs "{'so_id': 'SO-WIE-26000732', 'debug': True}"
    """
    if debug:
        print(f"[create_si_from_so] Starting for SO {so_id}")
    si_content = make_sales_invoice_from_so(so_id)
    if isinstance(si_content, dict):
        if debug: print(f"[create_si_from_so] Sales Invoice content created as dict for SO {so_id}")
        end_customer_si = frappe.get_doc(si_content)
    else:
        if debug: print(f"[create_si_from_so] Sales Invoice content created as document for SO {so_id}")
        end_customer_si = si_content

    end_customer_si.naming_series = get_naming_series("Sales Invoice", end_customer_si.company)
    dns = frappe.get_all("Delivery Note", filters={'po_no': so_id, 'docstatus': 1}, fields=['name'])
    if debug:
        print(f"[create_si_from_so] Found {len(dns)} matching DNs for PO={so_id}")
    if len(dns) != 1:
        msg = f"There are {len(dns)} submitted Delivery Notes with PO {so_id}, but expected exactly one."
        frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
        if debug: print(f"[create_si_from_so] ERROR: {msg}")
        return None
    dn_doc = frappe.get_doc("Delivery Note", dns[0]['name'])

    if debug:
        print(f"[create_si_from_so] DN={dn_doc.name}, DN total={dn_doc.total}")
        print(f"[create_si_from_so] Initial SI total={end_customer_si.total}")

    discount_amount = frappe.db.get_value("Sales Order", so_id, "discount_amount") or 0
    # check item counts
    if (end_customer_si.get('oligos') and dn_doc.get('oligos') and len(end_customer_si.oligos) != len(dn_doc.oligos)) or \
        (end_customer_si.get('samples') and dn_doc.get('samples') and len(end_customer_si.samples) != len(dn_doc.samples)) or \
        (end_customer_si.get('items') and dn_doc.get('items') and len(end_customer_si.items) != len(dn_doc.items)):
        if debug:
            print("[create_si_from_so] Mismatch in row counts → adjusting SI to match DN")
        end_customer_si = adjust_si_to_dn(dn_doc, end_customer_si, debug=debug)
        if discount_amount > 0:
            frappe.log_error(message=f"Sales Order {so_id} has a discount amount of {discount_amount} and Oligos/Samples/Items counts do NOT match between SO and DN. "
                            f"This case is not implemented in create_si_content_from_so and might lead to an incorrect Sales Invoice total. "
                        f"Please check the created Sales Invoice carefully.", title="invoicing.create_si_content_from_so")
    elif discount_amount > 0:
        end_customer_si.additional_discount_percentage = 0
        end_customer_si.discount_amount = discount_amount
        end_customer_si.base_discount_amount = (
            end_customer_si.discount_amount * (end_customer_si.conversion_rate or 1)
        )
        end_customer_si.calculate_taxes_and_totals()  # necessary?
        # frappe.log_error(message=f"Sales Order {so_id} has a discount amount of {discount_amount} and Oligos/Samples/Items counts match between SO and DN. "
        #                  f"The discount amount is added to the Sales Invoice {end_customer_si.name}. Please check the created Sales Invoice carefully.",
        #                  title="invoicing.create_si_from_so")
    if debug:
        print(f"[create_si_from_so] SI total={end_customer_si.total}, DN total={dn_doc.total}")
    # safety check
    if flt(end_customer_si.total, 2) > flt(dn_doc.total, 2):
        frappe.log_error(
            message=f"Total (before discount) of Sales Invoice {end_customer_si.name} ({end_customer_si.total}) is greater than total (before discount) of Delivery Note {dn_doc.name} ({dn_doc.total}).",
            title="invoicing.transmit_sales_invoice"
        )
        if debug:
            print("[create_si_from_so] ERROR: SI total exceeds DN total")
        return None

    if flt(end_customer_si.total, 2) > 0:
        if debug: print("[create_si_from_so] Allocating customer credits…")
        end_customer_si = allocate_credits(end_customer_si)

    if not end_customer_si.tax_id:
        end_customer_si.tax_id = frappe.get_value("Customer", end_customer_si.customer, "tax_id")
    return end_customer_si


def merge_si_contents(source_si_content, target_si_content):
    """
    Merge the content of two Sales Invoices.
    The merging is done by appending the oligos, samples and items of the source SI content to the target SI content. The totals are then recalculated.
    This function does not insert or submit any document, only merges the content.
    """
    # load documents from content to be able to work with the child tables
    if isinstance(source_si_content, dict):
        source_si_doc = frappe.get_doc(source_si_content)
    else:
        source_si_doc = source_si_content

    if isinstance(target_si_content, dict):
        target_si_doc = frappe.get_doc(target_si_content)
    else:
        target_si_doc = target_si_content

    if source_si_doc.company != target_si_doc.company or source_si_doc.currency != target_si_doc.currency:
        frappe.throw("Cannot merge Sales Invoices with different companies or currencies.")
    if source_si_doc.discount_amount and target_si_doc.discount_amount and source_si_doc.apply_discount_on != target_si_doc.apply_discount_on:
        frappe.throw("Cannot combine Additional Discounts on Net Total and Grand Total.")
    if source_si_doc.discount_amount and not target_si_doc.discount_amount:
        target_si_doc.apply_discount_on = source_si_doc.apply_discount_on
    target_si_doc.additional_discount_percentage = 0

    # append Oligos
    if source_si_doc.get('oligos'):
        for oligo in source_si_doc.oligos:
            target_si_doc.append("oligos", {
                'oligo': oligo.oligo
            })
    # append Samples
    if source_si_doc.get('samples'):
        for sample in source_si_doc.samples:
            target_si_doc.append("samples", {
                'sample': sample.sample
            })
    # append Items
    if source_si_doc.get('items'):
        for item in source_si_doc.items:
            target_si_doc.append("items", {
                'item_code': item.item_code,
                'item_name': item.item_name,
                'qty': item.qty,
                'rate': item.rate,
                'sales_order': item.sales_order,
                'cost_center': item.cost_center
            })
    # check discount_amount
    if source_si_doc.discount_amount > 0:
        frappe.log_error(message=f"Source Sales Invoice has a discount amount of {source_si_doc.discount_amount}. "
                         f"The discount amount is added to the target Sales Invoice. "
                         f"Please check the created Sales Invoice carefully."
                         f"\n\n{source_si_doc.as_dict()}\n\n{target_si_doc.as_dict()}", title="invoicing.merge_si_contents")
        target_si_doc.discount_amount = (target_si_doc.discount_amount or 0) + source_si_doc.discount_amount
        target_si_doc.base_discount_amount = (
            target_si_doc.discount_amount * (target_si_doc.conversion_rate or 1)
        )
    # Recalculate totals after modification
    target_si_doc.calculate_taxes_and_totals()

    return target_si_doc


def create_si_from_sos_and_dns(sales_order_ids, customer, default_company, debug=False):
    """
    Create a collective invoice from all given SOs and append (sequencing/Label) Delivery Notes placed on the Customer.default_company
    create_si_from_sos_and_dns is derived from [create_si_from_so] and resembles the function [make_collective_invoice].

    bench execute microsynth.microsynth.invoicing.create_si_from_sos_and_dns --kwargs "{'sales_order_ids': ['SO-WIE-26000974', 'SO-WIE-26000927'], 'customer': '39976', 'default_company': 'Microsynth Austria GmbH', 'debug': True}"
    """
    try:
        if not sales_order_ids or len(sales_order_ids) == 0:
            frappe.throw("No sales order IDs provided.")

        dns = get_invoiceable_services(filters={'customer': customer, 'company': default_company})
        # TODO: If there are different Product Types on the SOs and DNs, the Product Type on the SI is set according to the last processed document (SO/DN)?

        # create invoice from first sales order
        sales_invoice_content = create_si_content_from_so(sales_order_ids[0], debug=debug)
        if not sales_invoice_content:
            msg = f"Could not create sales invoice content from first Sales Order {sales_order_ids[0]}."
            frappe.log_error(message=msg, title="invoicing.create_si_from_sos_and_dns")
            if debug: print(f"[create_si_from_sos_and_dns] ERROR: {msg}")
            return None
        if len(sales_order_ids) > 1:
            for i in range(1, len(sales_order_ids)):
                # append items from other sales orders
                new_sales_invoice_content = create_si_content_from_so(sales_order_ids[i], debug=debug)
                if new_sales_invoice_content:
                    sales_invoice_content = merge_si_contents(new_sales_invoice_content, sales_invoice_content)

        for dn in dns:
            # append items from delivery notes
            sales_invoice_content = append_delivery_note_to_invoice(dn.delivery_note, sales_invoice_content)

        if not sales_invoice_content:
            msg = f"Could not create sales invoice content from given Sales Orders {sales_order_ids} and Delivery Notes {[dn.delivery_note for dn in dns]}."
            frappe.log_error(message=msg, title="invoicing.create_si_from_sos_and_dns")
            if debug: print(f"[create_si_from_sos_and_dns] ERROR: {msg}")
            return None
        # compile document
        if isinstance(sales_invoice_content, dict):
            if debug: print(f"[create_si_from_sos_and_dns] Compiling sales invoice content from dict for SOs {sales_order_ids} and DNs {[dn.delivery_note for dn in dns]}")
            sales_invoice = frappe.get_doc(sales_invoice_content)
        else:
            if debug: print(f"[create_si_from_sos_and_dns] Sales invoice content already a document for SOs {sales_order_ids} and DNs {[dn.delivery_note for dn in dns]}")
            sales_invoice = sales_invoice_content
        if not sales_invoice:
            msg = f"Could not create sales invoice document from content {sales_invoice_content.as_dict()} for Sales Orders {sales_order_ids} and Delivery Notes {[dn.delivery_note for dn in dns]}."
            frappe.log_error(message=msg, title="invoicing.create_si_from_sos_and_dns")
            if debug: print(f"[create_si_from_sos_and_dns] ERROR: {msg}")
            return None
        if not sales_invoice.invoice_to:
            sales_invoice.invoice_to = frappe.get_value("Customer", sales_invoice.customer, "invoice_to")  # replace invoice to contact with customer's invoice_to contact

        sales_invoice.naming_series = get_naming_series("Sales Invoice", default_company)

        # force-set tax_id (intrastat!)
        if not sales_invoice.tax_id:
            sales_invoice.tax_id = frappe.get_value("Customer", sales_invoice.customer, "tax_id")
        sales_invoice.insert()
        if debug:
            print(f"[create_si_from_sos_and_dns] Inserted Sales Invoice {sales_invoice.name} from SOs {[so_id for so_id in sales_order_ids]} and DNs {[dn.delivery_note for dn in dns]}: {sales_invoice.as_dict()=}")
        set_income_accounts(sales_invoice)
        customer_invoicing_method = frappe.get_value("Customer", sales_invoice.customer, "invoicing_method")
        if customer_invoicing_method == "Chorus":
            goodwill_days = 20
        else:
            goodwill_days = 5
        # for payment reminders: set goodwill period
        sales_invoice.exclude_from_payment_reminder_until = getdate(sales_invoice.due_date) + timedelta(days=goodwill_days)
        if debug:
            print("[create_si_from_sos_and_dns] Final SI rows and their cost centers:")
            for it in sales_invoice.items:
                print(f"  - {it.item_code}: qty={it.qty}, rate={it.rate}, cost_center={it.cost_center}")
        sales_invoice.submit()
        if debug:
            print(f"[create_si_from_sos_and_dns] Created and submitted Sales Invoice {sales_invoice.name} from SOs {[so_id for so_id in sales_order_ids]} and DNs {[dn.delivery_note for dn in dns]}: {sales_invoice.as_dict()=}")
        return sales_invoice.name
    except Exception as e:
        msg = f"An error occurred while creating SI from SOs {sales_order_ids} and DNs {[dn.delivery_note for dn in dns]}: {str(e)}\n{traceback.format_exc()}"
        if debug: print(f"[create_si_from_sos_and_dns] ERROR: {msg}")
        frappe.log_error(message=msg, title="invoicing.create_si_from_sos_and_dns")
        return None


def create_si_from_so(so_id, debug=False):
    """
    In the dropshipment workflow: Create a Sales Invoice from a Sales Order for the end customer.
    Adjust the items and quantities of the Sales Invoice to match the intercompany Delivery Note specified by the PO NO matching the Sales Order.
    Applies the customer credits if available.
    Set the income accounts as well as the goodwill period for payment reminders.

    bench execute microsynth.microsynth.invoicing.create_si_from_so --kwargs "{'so_id': 'SO-GOE-26001675', 'debug': True}"
    """
    try:
        end_customer_si = create_si_content_from_so(so_id, debug=debug)
        if not end_customer_si:
            msg = f"Failed to create SI content from SO {so_id}."
            if debug: print(f"[create_si_from_so] ERROR: {msg}")
            frappe.log_error(message=msg, title="invoicing.create_si_from_so")
            return None

        if not end_customer_si.items:
            msg = f"Cannot create Sales Invoice from Sales Order {so_id} because there are no items to invoice."
            if debug: print(f"[create_si_from_so] ERROR: {msg}")
            frappe.log_error(message=msg, title="invoicing.create_si_from_so")
            return None

        if debug:
            print("[create_si_from_so] Inserting Sales Invoice (ignore_permissions=True)…")
        end_customer_si.insert(ignore_permissions=True)
        set_income_accounts(end_customer_si)

        customer_invoicing_method = frappe.get_value("Customer", end_customer_si.customer, "invoicing_method")
        if customer_invoicing_method == "Chorus":
            goodwill_days = 20
        else:
            goodwill_days = 5
        # for payment reminders: set goodwill period
        end_customer_si.exclude_from_payment_reminder_until = getdate(end_customer_si.due_date) + timedelta(days=goodwill_days)

        if debug:
            print("[create_si_from_so] Final SI rows and their cost centers:")
            for it in end_customer_si.items:
                print(f"  - {it.item_code}: qty={it.qty}, rate={it.rate}, cost_center={it.cost_center}")

        end_customer_si.submit()
        if debug:
            print(f"[create_si_from_so] Successfully submitted SI {end_customer_si.name}")
        return end_customer_si.name
    except Exception as e:
        msg = f"An error occurred while creating SI from SO {so_id}: {str(e)}\n{traceback.format_exc()}"
        if debug: print(f"[create_si_from_so] ERROR: {msg}")
        frappe.log_error(message=msg, title="invoicing.create_si_from_so")
        return None


def create_invoices_from_orders(so_ids):
    """
    Wrapper for create_si_from_so.

    run
    bench execute microsynth.microsynth.invoicing.create_invoices_from_orders --kwargs "{'so_ids': ['SO-LYO-25001531', 'SO-LYO-25001472']}"
    """
    for so_id in so_ids:
        create_si_from_so(so_id)


class SalesInvoicePdfError(Exception):
    pass


def get_sales_invoice_email_attachments(sales_invoice):
    invoice_file_name = f"{sales_invoice.name}.pdf"
    try:
        attachments = get_attachments("Sales Invoice", sales_invoice.name)
    except Exception as err:
        message = _(f"Unable to check attachments for Sales Invoice {sales_invoice.name}. Transmission was cancelled.")
        frappe.log_error(message=f"{message}\n{err}", title="invoicing.transmit_sales_invoice")
        raise SalesInvoicePdfError(message) from err

    def get_valid_invoice_file(files):
        for attachment in files:
            if attachment.get("file_name") != invoice_file_name or not attachment.get("name"):
                continue
            try:
                file_doc = frappe.get_doc("File", attachment["name"])
                content = file_doc.get_content()
                if isinstance(content, (bytes, bytearray)) and content.startswith(b"%PDF-"):
                    return attachment
            except Exception:
                continue
        return None

    valid_invoice_file = get_valid_invoice_file(attachments)
    if not valid_invoice_file:
        try:
            create_pdf_attachment(sales_invoice.name)
            attachments = get_attachments("Sales Invoice", sales_invoice.name)
            valid_invoice_file = get_valid_invoice_file(attachments)
        except Exception as err:
            message = _(f"Unable to generate a valid PDF for Sales Invoice {sales_invoice.name}. Transmission was cancelled.")
            frappe.log_error(message=f"{message}\n{err}", title="invoicing.transmit_sales_invoice")
            raise SalesInvoicePdfError(message) from err

    if not valid_invoice_file:
        message = _(f"Unable to find or generate the invoice PDF {invoice_file_name}. Transmission was cancelled.")
        frappe.log_error(message=message, title="invoicing.transmit_sales_invoice")
        raise SalesInvoicePdfError(message)

    email_attachments = [{"fid": valid_invoice_file["name"]}]
    for attachment in attachments:
        if attachment.get("name") == valid_invoice_file["name"] or attachment.get("file_name") == invoice_file_name:
            continue
        if attachment.get("name"):
            email_attachments.append({"fid": attachment["name"]})
    return email_attachments


@frappe.whitelist()
def transmit_sales_invoice(sales_invoice_id):
    """
    Check the invoicing method of the customer and punchout shop and transmit the invoice accordingly.

    run
    bench execute microsynth.microsynth.invoicing.transmit_sales_invoice --kwargs "{'sales_invoice_id': 'SI-BAL-23001808'}"
    """
    try:
        sales_invoice = frappe.get_doc("Sales Invoice", sales_invoice_id)

        if not sales_invoice:
            frappe.log_error(message=f"Sales Invoice '{sales_invoice_id}' not found", title="invoicing.transmit_sales_invoice")
            return

        customer = frappe.get_doc("Customer", sales_invoice.customer)

        if not customer:
            frappe.log_error(message=f"Customer '{sales_invoice.customer}' not found", title="invoicing.transmit_sales_invoice")
            return

        settings = frappe.get_doc("Microsynth Settings", "Microsynth Settings")

        punchout_billing_contact_id = None
        if sales_invoice.is_punchout and frappe.get_value("Punchout Shop", sales_invoice.punchout_shop, "has_static_billing_address"):
            punchout_billing_contact_id = frappe.get_value("Punchout Shop", sales_invoice.punchout_shop, "billing_contact")

        if punchout_billing_contact_id:
            invoice_contact = frappe.get_doc("Contact", punchout_billing_contact_id)
        elif sales_invoice.invoice_to:
            invoice_contact = frappe.get_doc("Contact", sales_invoice.invoice_to)
        elif customer.invoice_to:
            invoice_contact = frappe.get_doc("Contact", customer.invoice_to)
        else:
            frappe.log_error(message=f"Found no Invoice To Contact for Sales Invoice '{sales_invoice_id}'.", title="invoicing.transmit_sales_invoice")
            return

        # The invoice was already sent. Do not send again.
        if sales_invoice.invoice_sent_on:
            msg = f"Sales Invoice '{sales_invoice_id}' has Invoice sent on '{sales_invoice.invoice_sent_on}'. Going to not transmit it (again). Please check manually."
            print(msg)
            frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
            return

        # Do not send any invoice if the items are free of charge
        if sales_invoice.total == 0:
            return

        # Do not send single customer credit invoices for collective billing customers
        # this does not affect the dropshipment case since the customer is Microsynth France SAS (which has collective billing anyway) and not the end customer
        if cint(customer.collective_billing) and sales_invoice.net_total == 0:
            return

        # Determine transmission mode
        if sales_invoice.is_punchout and customer.invoicing_method != "Intercompany":
            if (sales_invoice.punchout_shop == "ROC-PENGEP" and sales_invoice.company == "Microsynth AG" ):
                mode = "Email"
            else:
                mode = frappe.get_value("Punchout Shop", sales_invoice.punchout_shop, "invoicing_method")
        else:
            if customer.invoicing_method == "Post":
                # Send all invoices with credit account per mail
                if sales_invoice.net_total == 0:
                    mode = "Email"
                else:
                    mode = "Post"
            elif customer.invoicing_method == "Email":
                mode = "Email"
            elif customer.invoicing_method == "ARIBA":
                mode = "EmailAdministration"
            elif customer.invoicing_method == "Paynet":
                mode = "Paynet"
            elif customer.invoicing_method == "GEP":
                mode = "EmailAdministration"
            elif customer.invoicing_method == "Chorus":
                mode = "EmailAdministration"
            elif customer.invoicing_method == "Peppol":
                mode = "EmailAdministration"
            elif customer.invoicing_method == "Intercompany":
                intercompany_customer = get_customer_from_company(sales_invoice.company)
                if intercompany_customer and intercompany_customer != sales_invoice.customer:
                    mode = "Intercompany"
                else:
                    mode = "EmailAdministration"
            else:
                mode = None

        print("Transmission mode for Sales Invoice '{0}': {1}".format(sales_invoice.name, mode))

        if mode in ["Email", "EmailAdministration"]:
            # send by mail
            # TODO check sales_invoice.invoice_to --> if it has a e-mail --> this is target-email

            if mode == "EmailAdministration":
                # send to internal recipient as long as upload is not automated
                recipient = "invoice.deb@microsynth.ch"
            else:
                recipient = invoice_contact.email_id

            if not recipient:
                email_template = frappe.get_doc("Email Template", "Missing email address to send Sales Invoice")
                rendered_subject = frappe.render_template(email_template.subject, {'sales_invoice_id': sales_invoice.name, 'contact_id': invoice_contact.name})
                if mode == "EmailAdministration" and recipient == "invoice.deb@microsynth.ch":
                    rendered_subject = f"{rendered_subject} - {customer.invoicing_method}"
                si_url_string = f"<a href={get_url_to_form('Sales Invoice', sales_invoice.name)}>{sales_invoice.name}</a>"
                rendered_content = frappe.render_template(email_template.response, {'sales_invoice_id': si_url_string, 'contact_id': invoice_contact.name})
                send_email_from_template(email_template, rendered_content, rendered_subject)
                #frappe.log_error(message=rendered_subject, title="Sending invoice email failed")
                return

            if sales_invoice.company == "Microsynth AG":
                destination = get_destination_classification(si = sales_invoice.name)

                if destination == "EU":
                    raw_footer =  frappe.get_value("Letter Head", "Microsynth AG Wolfurt", "footer")
                else:
                    raw_footer =  frappe.get_value("Letter Head", sales_invoice.company, "footer")
            else:
                raw_footer = frappe.get_value("Letter Head", sales_invoice.company, "footer")
            footer = remove_link_tags(raw_footer)

            attachments = get_sales_invoice_email_attachments(sales_invoice)
            frappe.db.commit()

            # TODO: If there is the credit item on the sales invoice, remove " for the services provided" from the message.
            # credit_item_code = frappe.get_value("Microsynth Settings", "Microsynth Settings", "credit_item")
            # has_credit_item = any(item.item_code == credit_item_code for item in sales_invoice.items)

            if sales_invoice.language == "de":
                subject = f"Ihre Rechnung {sales_invoice.name}"
                message = f"Sehr geehrte Microsynth Kundin, sehr geehrter Microsynth Kunde,<br><br>\
wir bedanken uns herzlich für Ihren Auftrag und Ihr Vertrauen in unsere Produkte und Dienstleistungen.<br>\
Beiliegend erhalten Sie die Rechnung mit der Nummer '{sales_invoice.name}' für die erbrachten Leistungen.<br>\
Sollten Sie weitere Fragen oder Unklarheiten haben, stehen wir Ihnen selbstverständlich gerne zur Verfügung.<br><br>\
Mit Freundlichen Grüssen<br>\
Ihr Administrations Team<br><br>{footer}"
            elif sales_invoice.language == "fr":
                subject = f"Votre Facture {sales_invoice.name}"
                message = f"Mesdames et Messieurs<br><br>\
Nous vous remercions vivement de votre commande et de votre confiance dans nos produits et services.<br><br>\
Vous trouverez ci-joint la facture avec le numéro '{sales_invoice.name}' pour les prestations fournies.<br>\
Si vous avez d'autres questions ou si vous avez des doutes, nous sommes bien sûr à votre disposition.<br><br>\
Avec nos meilleures salutations<br>\
Votre équipe d'administration<br><br>{footer}"
            else:
                subject = f"Your Invoice {sales_invoice.name}"
                message = f"Dear Microsynth customer,<br><br>\
Thank you very much for your order and your confidence in our products and services.<br><br>\
Enclosed you will find the invoice with the number '{sales_invoice.name}' for the services provided.<br>\
Should you have any further questions or uncertainties, please do not hesitate to contact us.<br><br>\
Kind regards<br>\
Your administration team<br><br>{footer}"

            frappe.sendmail(
                recipients = recipient,
                sender = "info@microsynth.ch",
                cc = "info@microsynth.ch",
                subject = subject,
                message = message,
                reference_doctype = "Sales Invoice",
                reference_name = sales_invoice.name,
                attachments = attachments
            )

        elif mode == "Post":
            create_pdf_attachment(sales_invoice.name)

            attachments = get_attachments("Sales Invoice", sales_invoice.name)
            if not attachments or len(attachments) == 0:
                msg = f"No attachment found for Sales Invoice '{sales_invoice.name}'. Cannot print invoice."
                frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
                frappe.throw(msg)
            fid = None
            for a in attachments:
                fid = a['name']
            if not fid:
                msg = f"No attachment found for Sales Invoice '{sales_invoice.name}'. Cannot print invoice."
                frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
                frappe.throw(msg)
            frappe.db.commit()

            # print the pdf with cups
            path = get_physical_path(fid)
            if not path:
                msg = f"Could not get physical path for attachment with file ID '{fid}' of Sales Invoice '{sales_invoice.name}'. Cannot print invoice."
                frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
                frappe.throw(msg)
            PRINTER = frappe.get_value("Microsynth Settings", "Microsynth Settings", "invoice_printer")
            command = ["lp", path, "-d" ] + PRINTER.split(" ")
            try:
                subprocess.run(command)
            except subprocess.CalledProcessError as e:
                frappe.log_error(message=f"Printing {sales_invoice_id} failed: {str(e)}", title="invoicing.transmit_sales_invoice")

        elif mode == "ARIBA":
            cxml_data = create_dict_of_invoice_info_for_cxml(sales_invoice, mode)
            cxml = frappe.render_template("microsynth/templates/includes/ariba_cxml.html", cxml_data)

            file_path = "{0}/{1}.xml".format(settings.ariba_cxml_export_path, sales_invoice.name)
            with open(file_path, mode='w') as file:
                file.write(escape_chars_for_xml(cxml))

            '''
            # attach to sales invoice
            folder = create_folder("ariba", "Home")
            # store EDI File

            f = save_file(
                "{0}.txt".format(sales_invoice.name),
                cxml,
                "Sales Invoice",
                sales_invoice.name,
                folder = '/home/libracore/Desktop',
                # folder=folder,
                is_private=True
            )
            '''

        elif mode == "Paynet":
            # Do not send any invoice if there is nothing to pay
            if sales_invoice.grand_total == 0:
                print("{0}: do not transmit because of 0 costs".format(sales_invoice.name))
                return

            # create Paynet cXML input data dict
            xml_data = create_dict_of_invoice_info_for_cxml(sales_invoice, mode)
            xml = frappe.render_template("microsynth/templates/includes/yellowbill_xml.html", xml_data)

            file_path = "{directory}/{biller_id}_{transaction_id}.xml".format(
                directory = settings.paynet_export_path,
                biller_id = xml_data['basics']['paynet_sender_pid'],
                transaction_id = xml_data['basics']['transaction_id'])

            with open(file_path, 'w') as file:
                file.write(xml)

            '''
            # TODO: comment in after development to save paynet file to filesystem

            # attach to sales invoice
            folder = create_folder("ariba", "Home")
            # store EDI File

            f = save_file(
                "{0}.txt".format(sales_invoice.name),
                cxml,
                "Sales Invoice",
                sales_invoice.name,
                folder=folder,
                is_private=True
            )
            '''

        elif mode == "GEP":
            cxml_data = create_dict_of_invoice_info_for_cxml(sales_invoice, mode)
            cxml = frappe.render_template("microsynth/templates/includes/ariba_cxml.html", cxml_data)

            file_path = "{0}/{1}.xml".format(settings.gep_cxml_export_path, sales_invoice.name)
            with open(file_path, mode='w') as file:
                file.write(cxml)
            '''
            # TODO: comment in after development to save gep file to filesystem

            # attach to sales invoice
            folder = create_folder("ariba", "Home")
            # store EDI File

            f = save_file(
                "{0}.txt".format(sales_invoice.name),
                cxml,
                "Sales Invoice",
                sales_invoice.name,
                folder=folder,
                is_private=True
            )
            '''

        elif mode == "Intercompany":
            # create and attach PDF
            create_pdf_attachment(sales_invoice.name)
            # trigger inter-company invoicing: create PI from SI (PI is submitted/open after this)
            purchase_invoice = create_pi_from_si(sales_invoice.name)

            # create journal entry to close original invoice against intercompany account
            create_intercompany_booking(sales_invoice)
            if purchase_invoice:
                create_intercompany_booking(purchase_invoice)
            else:
                frappe.log_error(message=f"Failed to create Purchase Invoice from Sales Invoice {sales_invoice.name} for intercompany transfer. No intercompany booking created on the purchase invoice side.", title="invoicing.transmit_sales_invoice")

            # create and transmit SI-LYO
            # find DN-BAL (po_no of DN-BAL should be ID of SO-LYO)
            delivery_note_ids = set()
            for item in sales_invoice.items:
                if item.delivery_note:
                    delivery_note_ids.add(item.delivery_note)

            # batch fetch Delivery Notes to avoid N+1 queries
            delivery_notes = {}
            if delivery_note_ids:
                dn_rows = frappe.get_all(
                    "Delivery Note",
                    filters={"name": ["in", list(delivery_note_ids)]},
                    fields=["name", "po_no"]
                )
                delivery_notes = {dn["name"]: dn for dn in dn_rows}

            # the po_nos are the purchase orders numbers of the original order placed by the end customer
            po_nos = set()
            for dn_id in delivery_note_ids:
                dn = delivery_notes.get(dn_id)
                po_no = ((dn.get("po_no") if dn else "") or "").strip()
                if not po_no:
                    frappe.log_error(message=f"Sales Invoice {sales_invoice_id}: Intercompany Delivery Note {dn_id} has no PO.", title="invoicing.transmit_sales_invoice")
                    continue
                if not po_no.startswith("SO-"):
                    frappe.log_error(message=f"Sales Invoice {sales_invoice_id}: PO '{po_no}' of intercompany Delivery Note {dn_id} seems to not be a Sales Order ID.", title="invoicing.transmit_sales_invoice")
                    continue
                if not frappe.db.exists("Sales Order", po_no):
                    frappe.log_error(message=f"Sales Invoice {sales_invoice_id}: Intercompany Delivery Note {dn_id} has PO '{po_no}', but there is no Sales Order '{po_no}'.", title="invoicing.transmit_sales_invoice")
                    continue
                po_nos.add(po_no)

            # batch fetch Sales Orders to avoid N+1 get_doc()
            sales_orders = {}
            if po_nos:
                so_rows = frappe.get_all(
                    "Sales Order",
                    filters={"name": ["in", list(po_nos)]},
                    fields=[
                        "name",
                        "docstatus",
                        "status",
                        "hold_invoice",
                        "customer"
                    ]
                )
                sales_orders = {so["name"]: so for so in so_rows}
                # batch fetch Credit Account child rows
                credit_account_rows = frappe.get_all(
                    "Credit Account Link",
                    filters={
                        "parent": ["in", list(po_nos)],
                        "parenttype": "Sales Order"
                    },
                    fields=[
                        "parent",
                        "name"
                    ]
                )
                # group child rows by Sales Order
                for row in credit_account_rows:
                    parent = row["parent"]
                    if "credit_accounts" not in sales_orders[parent]:
                        sales_orders[parent]["credit_accounts"] = []
                    sales_orders[parent]["credit_accounts"].append(row)
                # ensure every SO has key
                for so in sales_orders.values():
                    if "credit_accounts" not in so:
                        so["credit_accounts"] = []

            # collect customers for batch fetch
            customers = {so["customer"] for so in sales_orders.values()}

            # batch fetch Customers (collective_billing + default_company)
            customer_data = {}
            if customers:
                customer_rows = frappe.get_all(
                    "Customer",
                    filters={"name": ["in", list(customers)]},
                    fields=["name", "collective_billing", "default_company"]
                )
                customer_data = {c["name"]: c for c in customer_rows}

            # If end customer has collective billing, group po_nos by customer and create one SI per customer with multiple SOs if there are multiple po_nos for the same customer
            # Otherwise, create one SI per SO
            customer_so_ids = {}
            customer_collective_billing = {}
            single_invoicing_so_ids = set()
            skipped_so_ids = set()

            for so_id in po_nos:
                so_data = sales_orders.get(so_id)
                if not so_data:
                    skipped_so_ids.add(so_id)
                    continue

                # Check if the Sales Order with so_id has docstatus 1, is not closed and does not have hold_invoice set.
                # Otherwise send an email to aresponsible person, and skip creation of SI-LYO for this SO-LYO
                if so_data["docstatus"] != 1 or so_data["status"] == "Closed" or so_data["hold_invoice"]:
                    skipped_so_ids.add(so_id)
                    # TODO: Search valid version and use it instead?
                    email_template = frappe.get_doc("Email Template", "Unable to invoice Sales Order")
                    rendered_subject = frappe.render_template(email_template.subject, {'sales_order_id': so_id})
                    rendered_content = frappe.render_template(email_template.response, {'sales_invoice_id': sales_invoice.name, 'sales_order_id': so_id})
                    send_email_from_template(email_template, rendered_content, rendered_subject)
                    msg = f"Intercompany Sales Invoice {sales_invoice.name}: Sales Order {so_id} has status {so_data['status']}, docstatus {so_data['docstatus']} and hold_invoice = {so_data['hold_invoice']}. Unable to create a Sales Invoice.\n\nSend an email to {email_template.recipients}."
                    #frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
                    continue

                # Check if the SO-LYO has already been invoiced with an SI-LYO. If yes, skip creation of another SI-LYO for this SO-LYO and log an error.
                so_per_billed = frappe.get_value("Sales Order", so_id, "per_billed") or 0
                if so_per_billed > 0:
                    skipped_so_ids.add(so_id)
                    msg = f"Intercompany Sales Invoice {sales_invoice.name}: Sales Order {so_id} has already been (partially) billed ({so_per_billed}%). Not going to create another Sales Invoice for this Sales Order. Please check manually."
                    frappe.log_error(message=msg, title="invoicing.transmit_sales_invoice")
                    continue

                # Check if end customer of SO-LYO has collective billing.
                # If yes, group by customer and create one SI-LYO per customer with multiple SO-LYOs if there are multiple SO-LYOs for the same customer
                customer = so_data["customer"]

                if customer not in customer_collective_billing:
                    customer_collective_billing[customer] = customer_data.get(customer, {}).get("collective_billing")
                has_collective_billing = customer_collective_billing.get(customer)
                if has_collective_billing:
                    # check if there are any Credit Accounts on the Sales Order. If yes, add to single_invoicing_so_ids because there should be no credits on collective invoices.
                    if so_data.get("credit_accounts"):
                        single_invoicing_so_ids.add(so_id)
                        continue
                    if customer not in customer_so_ids:
                        customer_so_ids[customer] = []
                    customer_so_ids[customer].append(so_id)
                else:
                    single_invoicing_so_ids.add(so_id)

            for customer, so_ids in customer_so_ids.items():
                default_company = customer_data.get(customer, {}).get("default_company")
                si_id = create_si_from_sos_and_dns(so_ids, customer, default_company)
                if not si_id:
                    skipped_so_ids.update(so_ids)
                    continue
                # transmit SI-LYO
                transmit_sales_invoice(si_id)

            # iterate over the Sales Orders placed by the end customers without collective billing and create and transmit one SI-LYO per SO-LYO
            for so_id in single_invoicing_so_ids:
                # create SI-LYO from SO-LYO
                si_id = create_si_from_so(so_id)
                if not si_id:
                    skipped_so_ids.add(so_id)
                    continue
                # transmit SI-LYO
                transmit_sales_invoice(si_id)

            for so_id in po_nos:
                if so_id in skipped_so_ids:
                    continue
                # close SO-LYO (there will be no Delivery Note)
                so_doc = frappe.get_doc("Sales Order", so_id)
                so_doc.update_status("Closed")
        else:
            return
        # sales_invoice.invoice_sent_on = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # sales_invoice.save()
        frappe.db.set_value("Sales Invoice", sales_invoice.name, "invoice_sent_on", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), update_modified = False)
        frappe.db.set_value("Sales Invoice", sales_invoice.name, "invoicing_method", mode, update_modified = False)
        frappe.db.commit()

    except SalesInvoicePdfError as err:
        frappe.throw(str(err))
    except Exception as err:
        email_template = frappe.get_doc("Email Template", "Unable to transmit Sales Invoice")
        rendered_subject = frappe.render_template(email_template.subject, {'sales_invoice_id': sales_invoice_id})
        rendered_content = frappe.render_template(email_template.response, {'sales_invoice_id': sales_invoice_id, 'err': err})
        send_email_from_template(email_template, rendered_content, rendered_subject)
        frappe.log_error(message=f"Cannot transmit sales invoice {sales_invoice_id}:\n{err}\n{traceback.format_exc()}\n\n{rendered_content}",
                         title="invoicing.transmit_sales_invoice")
    return


def transmit_sales_invoices(sales_invoices):
    """
    Transmit multiple sales invoices with the `transmit_sales_invoice` function.

    run
    bench execute microsynth.microsynth.invoicing.transmit_sales_invoices --kwargs "{'sales_invoices': [ 'SI-BAL-23014018', 'SI-BAL-23014019' ]}"
    """
    for si in sales_invoices:
        transmit_sales_invoice(si)
    return


def transmit_sales_invoices_from_file(file):
    """
    Read a file with a list of Sales Invoice IDs and transmit the Sales Invoices with the `transmit_sales_invoice` function.

    run
    bench execute microsynth.microsynth.invoicing.transmit_sales_invoices_from_file --kwargs "{'file':'/mnt/erp_share/Invoices/invoices.txt'}"
    """
    print(file)
    invoices = []
    with open(file) as file:
        for line in file:
            invoices.append(line.strip())

    for si in invoices:
        transmit_sales_invoice(si)
    return


def retransmit_sales_invoices(sales_invoice_ids):
    """
    Delete the "Invoice sent on" date of the given Sales Invoices.
    Transmit them with the `transmit_sales_invoice` function.

    bench execute microsynth.microsynth.invoicing.retransmit_sales_invoices --kwargs "{'sales_invoice_ids': [ 'SI-BAL-24031809', 'SI-BAL-24038615' ]}"
    """
    for si in sales_invoice_ids:
        si_doc = frappe.get_doc("Sales Invoice", si)
        si_doc.invoice_sent_on = ''
        si_doc.save()
        transmit_sales_invoice(si)


def get_delivery_notes(sales_invoice):
    """
    run
    bench execute microsynth.microsynth.invoicing.get_delivery_notes --kwargs "{'sales_invoice': 'SI-GOE-23002450' }"
    """

    delivery_notes = []

    items = frappe.db.get_all("Sales Invoice Item",
        filters={'parent': sales_invoice },
        fields=['delivery_note'])

    for item in items:
        if item.delivery_note not in delivery_notes:
            delivery_notes.append(item.delivery_note)

    return delivery_notes


def pdf_export(sales_invoices, path):
    for sales_invoice in sales_invoices:
        #content_pdf = frappe.get_print(
        #    "Sales Invoice",
        #    sales_invoice,
        #    print_format="Sales Invoice",
        #    as_pdf=True)
        content_pdf = get_microsynth_zugferd_pdf(sales_invoice, format="Sales Invoice")
        file_name = "{0}/{1}.pdf".format(path, sales_invoice)
        with open(file_name, mode='wb') as file:
            file.write(content_pdf)


def pdf_export_delivery_notes(delivery_notes, path):
    for delivery_note in delivery_notes:
        content_pdf = frappe.get_print(
            "Delivery Note",
            delivery_note,
            print_format="Delivery Note",
            as_pdf=True)
        file_name = "{0}/{1}.pdf".format(path, delivery_note)
        with open(file_name, mode='wb') as file:
            file.write(content_pdf)


def get_address_data(address_type, customer_name, contact, address, order_reference, sales_invoice_name):
    """
    get address line for Carlo Erba invoicing
    """
    data = [
        address_type,                                                               # record_type(8)
        order_reference,                                                            # sales_order_number(8)
        sales_invoice_name,                                                         # invoice_number(8)
        contact.name,                                                               # customer_number(8)
        contact.designation if contact.designation else "",                         # titel(8)
        get_name(contact),                                                          # name(60)
        address.overwrite_company if address.overwrite_company else customer_name,  # adress1(60)
        contact.department if contact.department else "",                           # adress2(60)
        address.address_line1 if address.address_line1 else "",                     # adress3(51)
        (frappe.get_value("Country", address.country, "code")).upper(),             # country_code(2)
        address.pincode if address.pincode else "",                                 # postal_code(10)
        address.city if address.city else "",                                       # city(20)
        get_name(contact),                                                          # contact_person(24)
        contact.email_id if contact.email_id else "",                               # email(40)
        contact.phone if contact.phone else "",                                     # phone_number(20)
        "",                                                                         # fax_number(20)
    ]
    return data


def transmit_carlo_erba_invoices(sales_invoices):
    """
    run
    bench execute microsynth.microsynth.invoicing.transmit_carlo_erba_invoices --kwargs "{'sales_invoices': ['SI-GOE-23002450']}"
    """

    path = frappe.get_value("Microsynth Settings", "Microsynth Settings", "carlo_erba_export_path") + "/" + datetime.now().strftime("%Y-%m-%d__%H-%M")
    if not os.path.exists(path):
        os.mkdir(path)

    pdf_export(sales_invoices, path)

    for si in sales_invoices:
        delivery_notes = get_delivery_notes(si)
        pdf_export_delivery_notes(delivery_notes, path)

    lines = []

    for invoice_name in sales_invoices:
        si = frappe.get_doc("Sales Invoice", invoice_name)

        # Cliente (sold-to-party)
        # Billing address of the order customer
        order_customer_id = si.order_customer if si.order_customer else si.customer
        order_contact_id = frappe.db.get_value("Customer", order_customer_id, "invoice_to")

        order_customer = si.order_customer_display if si.order_customer_display else si.customer_name
        order_contact = frappe.get_doc("Contact", order_contact_id if order_contact_id else si.contact_person)
        order_address = get_billing_address(order_customer_id)

        # Acquiren (ship-to-party)
        shipping_customer = si.order_customer_display if si.order_customer_display else si.customer_name
        shipping_contact = frappe.get_doc("Contact", si.shipping_contact if si.shipping_contact else si.contact_person)
        shipping_address = frappe.get_doc("Address", si.shipping_address_name)

        # Billing (bill-to-party)
        # Billing address of Carlo Erba who needs to pay the invoice
        billing_customer = si.customer_name
        billing_contact = frappe.get_doc("Contact", si.invoice_to)
        billing_address = frappe.get_doc("Address", si.customer_address)

        # First delivery note
        delivery_note = si.items[0].delivery_note
        delivery_date = datetime.combine(
            frappe.get_value("Delivery Note", delivery_note, "posting_date"),
            (datetime.min + frappe.get_value("Delivery Note", delivery_note, "posting_time")).time())

        positions_count = 0
        for item in si.items:
            if item.amount == 0:
                continue
            else:
                positions_count += 1

        # Find Sales Order
        orders = []
        for item in si.items:
            if item.sales_order not in orders:
                orders.append(item.sales_order)

        if len(orders) == 1:
            order_name = orders[0]
        else:
            frappe.log_error(message="Cannot transmit invoice {0}: \nNone or multiple orders: {1}".format(invoice_name, orders), title="invoicing.transmit_carlo_erba_invoices")
            continue

        # Header
        header = [
            "Header",                                                                       # record_type(8)
            si.web_order_id or order_name,                                                  # sales_order_number(8)
            si.name,                                                                        # invoice_number(8)
            si.po_no if si.po_no else "",                                                   # customer_po_number(22)
            si.posting_date.strftime("%d.%m.%Y"),                                           # invoice_date(8)
            delivery_date.strftime("%d.%m.%Y"),                                             # shipping_date(8)    // use first Delivery Note
            si.customer,                                                                    # customer_number(8)
            shipping_contact.name,                                                          # shipping_number(8)
            billing_contact.name,                                                           # bill_to_number(8)
            delivery_note,                                                                  # delivery_number(30) // use first Delivery Note
            str(positions_count),                                                           # trailer_amount(8)   // number of positions?
            str(si.total),                                                                  # netto_amount(15)
            str(si.grand_total) ]                                                           # total_amount(15)

        lines.append(header)

        # Addresses
        # Sold-to-party
        client = get_address_data(
            address_type = "Cliente",
            customer_name = order_customer,
            contact = order_contact,
            address = order_address,
            order_reference = si.web_order_id or order_name,
            sales_invoice_name = si.name)

        # Ship-to-party
        shipping = get_address_data(
            address_type = "Acquiren",
            customer_name = shipping_customer,
            contact = shipping_contact,
            address = shipping_address,
            order_reference = si.web_order_id or order_name,
            sales_invoice_name = si.name)

        # bill-to-party
        billing = get_address_data(
            address_type = "Billing",
            customer_name = billing_customer,
            contact = billing_contact,
            address = billing_address,
            order_reference = si.web_order_id or order_name,
            sales_invoice_name = si.name)

        lines.append(client)
        lines.append(shipping)
        lines.append(billing)

        # Comments
                                                                                            # record_type(8)
                                                                                            # sales_order_number(8)
                                                                                            # invoice_number(8)
                                                                                            # comments(76)

        # Position
        i = 1
        for item in si.items:
            if item.amount == 0:
                continue
            position = [
                "Pos",                                                                      # record_type(8)
                si.web_order_id or order_name,                                              # sales_order_number(8)
                si.name,                                                                    # invoice_number(8)
                str(i),                                                                     # position_line(3)
                item.item_code,                                                             # kit_item(18)
                str(item.qty),                                                              # kit_quantity(17)
                str(item.rate),                                                             # list_price(17)
                "0",                                                                        # discount_percent(17)
                str(item.amount),                                                           # kit_price(17)
                "",                                                                         # serial_number(24)
                item.item_name,                                                             # description1(24)
                ""                                                                          # description2(24)
            ]
            lines.append(position)
            i += 1

        # Components
                                                                                            # record_type(8)
                                                                                            # sales_order_number(8)
                                                                                            # invoice_number(8)
                                                                                            # position_line(3)
                                                                                            # component_number(18)
                                                                                            # component_quantity(17)
                                                                                            # component_price(17)
                                                                                            # component_feature(12)
                                                                                            # description1(24)
                                                                                            # description2(24)

    text = "\r\n".join( [ "\t".join(line) for line in lines ] )

    file = open(path + "/export.txt", "w")
    file.write(text)
    file.close()

    for invoice_name in sales_invoices:
        frappe.db.set_value("Sales Invoice", invoice_name, "invoice_sent_on", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), update_modified = True)
        frappe.db.set_value("Sales Invoice", invoice_name, "invoicing_method", "Carlo ERBA", update_modified = False)

    return


def process_daily_invoices():
    """
    Executed by a Cron job every evening to transmit sales invoices electronically or via Post.

    for testing: run
    bench execute microsynth.microsynth.invoicing.process_daily_invoices
    """
    for company in frappe.db.get_all('Company', fields=['name']):
        for mode in ['Electronic']:
            async_create_invoices(mode, company['name'], None)


def process_collective_invoices_monthly(is_monthly_collective_run=True):
    """
    Executed by a cronjob at 16:35 on day 28-31 of each month to transmit collective sales invoices.

    bench execute microsynth.microsynth.invoicing.process_collective_invoices_monthly
    """
    def is_last_day_of_month(dt):
        todays_month = dt.month
        tomorrows_month = (dt + timedelta(days=1)).month
        return tomorrows_month != todays_month

    if is_last_day_of_month(datetime.now()):
        companies = frappe.get_all("Company", fields=['name'])
        for company in companies:
            create_invoices("Collective", company['name'], None, is_monthly_collective_run=is_monthly_collective_run)


def process_collective_intercompany_invoices():
    """
    bench execute microsynth.microsynth.invoicing.process_collective_intercompany_invoices
    """
    companies = frappe.get_all("Company")
    customers = frappe.get_all("Intercompany Settings Company", fields=['customer'])
    for company in companies:
        for customer in customers:
            # print(f"{company['name']} {customer['customer']}")
            create_invoices("Collective", company['name'], customer['customer'], is_monthly_collective_run=False)


def check_invoice_sent_on(days=0):
    """
    Find Unpaid Sales Invoices without an Invoice sent on date that are older than :param days
    and send an automatic email to the Administration. Status "Unpaid" implies docstatus 1 (Submitted).
    Should be run daily after 2:40 by a Cronjob.

    bench execute microsynth.microsynth.invoicing.check_invoice_sent_on
    """
    sql_query = f"""
        SELECT `name`, `title`, `posting_date`, `grand_total`, `currency`
        FROM `tabSales Invoice`
        WHERE `status` IN ("Unpaid", "Overdue")
            AND `docstatus` = 1
            AND (`invoice_sent_on` IS NULL OR `invoice_sent_on` = "")
            {f"AND `posting_date` < DATE_ADD(NOW(), INTERVAL -{days} DAY)" if days > 0 else ""}
        """
    invoices = frappe.db.sql(sql_query, as_dict=True)
    if len(invoices) > 0:
        si_details = ""
        for si in invoices:
            url_string = f"<a href={get_url_to_form('Sales Invoice', si['name'])}>{si['name']}</a>"
            si_details += f"{url_string} ({si['title']}) from {si['posting_date']}: {si['grand_total']} {si['currency']}<br>"

        email_template = frappe.get_doc("Email Template", "Missing Invoice sent on date")
        rendered_content = frappe.render_template(email_template.response, {'si_details': si_details})
        send_email_from_template(email_template, rendered_content)


def report_sales_invoice_drafts():
    """
    Check if there is at least one Sales Invoice in Draft status.
    If yes, report all Sales Invoices in Draft Status to the Administration.
    This function should be executed by a cronjob daily at 16:40 pm.

    bench execute microsynth.microsynth.invoicing.report_sales_invoice_drafts
    """
    sales_invoice_drafts = frappe.get_all("Sales Invoice", filters=[['docstatus', '=', '0']], fields=['name', 'title', 'owner'])
    if len(sales_invoice_drafts):
        si_draft_details = ""
        for si in sales_invoice_drafts:
            url = f"https://erp.microsynth.local/app/sales-invoice/{si['name']}"
            si_draft_details += f"<br><a href={url}>{si['name']}</a>: {si['title']}, created by {si['owner']}"

        email_template = frappe.get_doc("Email Template", "Sales Invoice Drafts to be submitted")
        rendered_content = frappe.render_template(email_template.response, {'si_draft_details': si_draft_details})
        send_email_from_template(email_template, rendered_content)


def get_intermediate_account(company, party_type, party):
    parties = frappe.get_all("Intercompany Settings Account", filters={'company': company, 'party_type': party_type, 'party': party}, fields=['account'])
    if len(parties) > 0:
        return parties[0]['account']
    else:
        return None


def create_intercompany_booking(invoice):
    """
    This function will record a journal entry in order to close the referenced invoice against the corresponding intercompany account

    ToDo: validate process when a intercompany invoice is cancelled or returned (!)

    """
    if not invoice or invoice.doctype not in ["Sales Invoice", "Purchase Invoice"]:
        frappe.log_error(message=f"Invalid argument: create_intercompany_booking called with invalid or missing invoice ({invoice}).", title="invoicing.create_intercompany_booking")
        return
    jv = frappe.get_doc({
        'doctype': "Journal Entry",
        'posting_date': invoice.posting_date,
        'voucher_type': "Journal Entry",
        'company': invoice.company,
        'user_remark': "Intercompany booking for {0}".format(invoice.name),
        'multi_currency': 1
    })

    if invoice.doctype == "Sales Invoice":
        intercompany_account = get_intermediate_account(invoice.company, "Customer", invoice.customer)
        if not intercompany_account:
            frappe.log_error(message=f"Unable to find intercompany account for {invoice.company} to {invoice.customer} for {invoice.name}.", title="invoicing.create_intercompany_booking")
            return
        if frappe.get_value("Account", intercompany_account, "account_currency") != \
            frappe.get_value("Account", invoice.debit_to, "account_currency"):
            frappe.log_error(message=f"Debtor and intercompany account currency does not match for {invoice.name}.", title="invoicing.create_intercompany_booking")
            return

        jv.append("accounts", {
            'account': intercompany_account,
            'debit_in_account_currency': invoice.outstanding_amount,
            'exchange_rate': invoice.conversion_rate if not cint(invoice.is_return) else 1,
            'cost_center': invoice.cost_center
        })
        jv.append("accounts", {
            'account': invoice.debit_to,
            'credit_in_account_currency': invoice.outstanding_amount,
            'exchange_rate': invoice.conversion_rate if not cint(invoice.is_return) else 1,
            'cost_center': invoice.cost_center,
            'party_type': "Customer",
            'party': invoice.customer,
            'reference_type': "Sales Invoice",
            'reference_name': invoice.name
        })

    elif invoice.doctype == "Purchase Invoice":
        intercompany_account = get_intermediate_account(invoice.company, "Supplier", invoice.supplier)
        if not intercompany_account:
            frappe.log_error(message=f"Unable to find intercompany account for {invoice.company} to {invoice.supplier} for {invoice.name}.", title="invoicing.create_intercompany_booking")
            return
        if frappe.get_value("Account", intercompany_account, "account_currency") != \
            frappe.get_value("Account", invoice.credit_to, "account_currency"):
            frappe.log_error(message=f"Creditor and intercompany account currency does not match for {invoice.name}.", title="invoicing.create_intercompany_booking")
            return

        jv.append("accounts", {
            'account': invoice.credit_to,
            'debit_in_account_currency': invoice.outstanding_amount,
            'exchange_rate': invoice.conversion_rate if not cint(invoice.is_return) else 1,
            'cost_center': invoice.cost_center,
            'party_type': "Supplier",
            'party': invoice.supplier,
            'reference_type': "Purchase Invoice",
            'reference_name': invoice.name
        })
        jv.append("accounts", {
            'account': intercompany_account,
            'credit_in_account_currency': invoice.outstanding_amount,
            'exchange_rate': invoice.conversion_rate if not cint(invoice.is_return) else 1,
            'cost_center': invoice.cost_center
        })

    else:
        frappe.log_error(message=f"Invalid argument: intercompany booking for doctype {invoice.doctype} ({invoice.name}).", title="invoicing.create_intercompany_booking")
        return
    jv.insert(ignore_permissions=True)
    jv.submit()

    return jv.name


@frappe.whitelist()
def download_invoice_pdf(si):
    frappe.log_error(message=f"Downloading PDF for Sales Invoice {si} - this function should be deprecated", title="invoicing.download_invoice_pdf")
    si_doc = frappe.get_doc("Sales Invoice", si)
    css = frappe.get_value('Print Format', 'Sales Invoice', 'css')
    raw_html = frappe.get_value('Print Format', 'Sales Invoice', 'html')
    css_html = f"<style>{css}</style>{raw_html}"
    rendered_html = frappe.render_template(css_html, {'doc': si_doc})
    content = frappe.render_template(
        'microsynth/templates/pages/print.html',
        {'html': rendered_html}
    )
    options = {
        'disable-smart-shrinking': ''
    }
    pdf = get_pdf(content, options)

    frappe.local.response.filename = f"{si}.pdf"
    frappe.local.response.filecontent = pdf
    frappe.local.response.type = "download"


@frappe.whitelist()
def download_microsynth_zugferd_pdf(sales_invoice_name, format=None, doc=None, no_letterhead=0, verify=True):
    frappe.local.response.filename = "{name}.pdf".format(name=sales_invoice_name.replace(" ", "-").replace("/", "-"))
    frappe.local.response.filecontent = get_microsynth_zugferd_pdf(sales_invoice_name, verify=verify, format=format, doc=doc, no_letterhead=no_letterhead)
    frappe.local.response.type = "download"
    return

@frappe.whitelist()
def download_microsynth_zugferd_xml(sales_invoice_name):
    frappe.local.response.filename = "{name}.xml".format(name=sales_invoice_name.replace(" ", "-").replace("/", "-"))
    frappe.local.response.filecontent = get_microsynth_zugferd_xml(sales_invoice_name)
    frappe.local.response.type = "download"
    return


def invoice_intercompany_oligos_without_other_invoice(dry_run=False):
    """
    Finds all Oligos linked on a submitted Sales Invoice with Invoicing Method 'Intercompany',
    but not linked on another submitted Sales Invoice with another Customer and any Invoicing Method.
    For those Oligos, finds the Sales Order with Company != 'Microsynth AG' on which they are linked
    and prints:
      1) Oligo.name
      2) Intercompany Sales Invoice.name
      3) Intercompany Sales Invoice.status
      4) Sales Order.name
      5) Sales Order.status
    Avoids db queries in loops by prefetching all relevant links and grouping in Python.

    bench execute microsynth.microsynth.invoicing.invoice_intercompany_oligos_without_other_invoice --kwargs "{'dry_run': True}"
    """
    # Step 1: Get all Oligo/SI pairs for submitted Intercompany SIs
    oligo_si_rows = frappe.db.sql('''
        SELECT
            `tabOligo Link`.`oligo` AS `oligo_name`,
            `tabSales Invoice`.`name` AS `si_name`,
            `tabSales Invoice`.`customer` AS `si_customer`,
            `tabSales Invoice`.`status` AS `si_status`
        FROM `tabOligo Link`
        INNER JOIN `tabSales Invoice` ON `tabOligo Link`.`parent` = `tabSales Invoice`.`name`
        WHERE `tabOligo Link`.`parenttype` = 'Sales Invoice'
          AND `tabSales Invoice`.`docstatus` = 1
          AND (`tabSales Invoice`.`invoicing_method` = 'Intercompany'
                OR (`tabSales Invoice`.`company` = 'Microsynth AG'
                    AND `tabSales Invoice`.`customer` IN (SELECT `customer` FROM `tabIntercompany Settings Company`))
              )
    ''', as_dict=True)
    if not oligo_si_rows:
        print("No submitted Intercompany Sales Invoices found.")
        return
    print(f"Found {len(oligo_si_rows)} Oligo/Sales Invoice links for submitted Intercompany Sales Invoices.")

    # Step 2: Get all Oligo/SI links for all submitted SIs (to check for other customers)
    all_oligo_si_links = frappe.db.sql('''
        SELECT
            `tabOligo Link`.`oligo` AS `oligo_name`,
            `tabSales Invoice`.`name` AS `si_name`,
            `tabSales Invoice`.`customer` AS `si_customer`,
            `tabSales Invoice`.`status` AS `si_status`
        FROM `tabOligo Link`
        INNER JOIN `tabSales Invoice` ON `tabOligo Link`.`parent` = `tabSales Invoice`.`name`
        WHERE `tabOligo Link`.`parenttype` = 'Sales Invoice'
          AND `tabSales Invoice`.`docstatus` = 1
    ''', as_dict=True)
    print(f"Found {len(all_oligo_si_links)} Oligo/Sales Invoice links for all submitted Sales Invoices.")
    # Build a mapping: oligo_name -> set of (si_name, si_customer, si_status)
    oligo_to_si_customers = {}
    for row in all_oligo_si_links:
        oligo = row['oligo_name']
        si_name = row['si_name']
        si_customer = row['si_customer']
        si_status = row['si_status']
        oligo_to_si_customers.setdefault(oligo, set()).add((si_name, si_customer, si_status))

    # Step 3: Get all Oligo/SO links for SOs with Company != 'Microsynth AG'
    oligo_so_rows = frappe.db.sql('''
        SELECT
            `tabOligo Link`.`oligo` AS `oligo_name`,
            `tabSales Order`.`name` AS `so_name`,
            `tabSales Order`.`company` AS `so_company`,
            `tabSales Order`.`status` AS `so_status`,
            `tabSales Order`.`customer` AS `so_customer`
        FROM `tabOligo Link`
        INNER JOIN `tabSales Order` ON `tabOligo Link`.`parent` = `tabSales Order`.`name`
        WHERE `tabOligo Link`.`parenttype` = 'Sales Order'
          AND `tabSales Order`.`company` != 'Microsynth AG'
          AND `tabSales Order`.`docstatus` = 1
          AND `tabSales Order`.`status` != 'Closed'
          AND `tabSales Order`.`hold_invoice` = 0
    ''', as_dict=True)
    print(f"Found {len(oligo_so_rows)} Oligo/Sales Order links for Sales Orders with Company != 'Microsynth AG'.")
    # Build a mapping: oligo_name -> list of so_name
    oligo_to_so = {}
    for row in oligo_so_rows:
        oligo_to_so.setdefault(row['oligo_name'], []).append((row['so_name'], row['so_status'], row['so_customer']))

    # Step 4: For each Intercompany SI Oligo, check if it is not on another SI with another customer
    so_customers_to_sos = {}
    print("Oligo;Intercompany Invoice;SI Status;Sales Order;SO Status;SO Customer")
    for row in oligo_si_rows:
        oligo = row['oligo_name']
        si_name = row['si_name']
        si_customer = row['si_customer']
        si_status = row['si_status']
        # Check if there is any other SI with a different customer for this oligo
        other_customer = False
        for (other_si, other_customer_name, _) in oligo_to_si_customers.get(oligo, set()):
            if other_si != si_name and other_customer_name != si_customer:
                other_customer = True
                break
        if other_customer:
            continue
        # Print for each SO with Company != 'Microsynth AG'
        for so_name, so_status, so_customer in oligo_to_so.get(oligo, []):
            print(f"{oligo};{si_name};{si_status};{so_name};{so_status};{so_customer}")
            so_customers_to_sos.setdefault(so_customer, set()).add(so_name)

    # Step 5: Bulk check if Customer has collective billing enabled. If yes, create one collective invoice per Customer using create_si_from_sos_and_dns. If no, use create_si_from_so.
    if not so_customers_to_sos:
        return
    # Bulk fetch collective_billing and default_company for all customers
    customer_list = list(so_customers_to_sos.keys())
    if not customer_list:
        return
    customer_fields = frappe.db.get_all(
        "Customer",
        filters={"name": ["in", customer_list]},
        fields=["name", "collective_billing", "default_company"],
    )
    customer_info = {row['name']: row for row in customer_fields}
    print("\n-----\nCreating invoices:\n")
    for customer, so_ids in so_customers_to_sos.items():
        so_ids = list(so_ids)
        info = customer_info.get(customer)
        if not info:
            print(f"Customer {customer} not found in Customer table.")
            continue
        if info.get('collective_billing') and len(so_ids) > 1:
            print(f"Creating collective invoice for Customer {customer} and the following Sales Orders: {so_ids}")
            try:
                if not dry_run:
                    si_id = create_si_from_sos_and_dns(so_ids, customer, info.get('default_company'))
                    if not si_id:
                        continue
                    transmit_sales_invoice(si_id)
                    for so_id in so_ids:
                        # close Sales Order (there will be no Delivery Note)
                        so_doc = frappe.get_doc("Sales Order", so_id)
                        so_doc.update_status("Closed")
            except Exception as e:
                print(f"Error creating collective invoice for {customer}: {traceback.format_exc()}\n{e}")
        else:
            for so_id in so_ids:
                print(f"Creating single invoice for Customer {customer} and Sales Order {so_id}")
                try:
                    if not dry_run:
                        si_id = create_si_from_so(so_id)
                        if not si_id:
                            continue
                        transmit_sales_invoice(si_id)
                        # close Sales Order (there will be no Delivery Note)
                        so_doc = frappe.get_doc("Sales Order", so_id)
                        so_doc.update_status("Closed")
                except Exception as e:
                    print(f"Error creating invoice for {customer}, Sales Order {so_id}: {traceback.format_exc()}\n{e}")


@frappe.whitelist()
def create_cn_and_invoice_draft(sales_invoice_id):
    """
    Creates and submits a credit note for the given Sales Invoice.
    Creates a new Sales Invoice with the exact_copy_sales_invoice function (docstatus = 0, inserted).
    Returns the name of the created Sales Invoice draft.

    If any linked Sales Orders are in status "Closed", they are temporarily reopened before
    creating the credit note / draft invoice and then closed again afterwards.
    """
    reopened_sales_orders = []
    closed_sales_orders = []

    try:
        original_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice_id)

        # Some invoice workflows require a closed Sales Order to be reopened before a
        # return draft is created, otherwise the linked order status blocks the operation.
        sales_order_ids = []
        for item in original_invoice_doc.items:
            if item.sales_order and item.sales_order not in sales_order_ids:
                sales_order_ids.append(item.sales_order)

        for sales_order_id in sales_order_ids:
            sales_order_doc = frappe.get_doc("Sales Order", sales_order_id)
            if sales_order_doc.docstatus == 1 and sales_order_doc.status == "Closed":
                sales_order_doc.update_status("To Bill")
                reopened_sales_orders.append(sales_order_id)

        credit_note_id = create_full_return(sales_invoice_id)
        try:
            invoice_draft_id = exact_copy_sales_invoice(sales_invoice_id)
        except frappe.DuplicateEntryError as e:
            # TODO: Avoid the Credit Note beeing already inserted before creating the draft invoice.
            msg = f"Please cancel Credit Note {credit_note_id}: Duplicate entry error while creating draft invoice for Sales Invoice {sales_invoice_id}: {str(e)}"
            frappe.log_error(message=msg, title="create_cn_and_invoice_draft")
            frappe.throw(msg)
        invoice_draft_doc = frappe.get_doc("Sales Invoice", invoice_draft_id)

        # Keep the copied item links/prices identical to the original invoice to avoid
        # re-pricing (e.g. losing quotation-based prices) when recalculating totals.
        item_fields_to_preserve = [
            "sales_order", "so_detail", "delivery_note", "dn_detail",
            "price_list_rate", "base_price_list_rate", "rate", "base_rate",
            "discount_percentage", "discount_amount", "margin_type",
            "margin_rate_or_amount", "rate_with_margin"
        ]
        # Iterate original and copied rows in lockstep so each draft row receives
        # the exact fields from its corresponding original row.
        for original_item, draft_item in zip(original_invoice_doc.items, invoice_draft_doc.items):
            for fieldname in item_fields_to_preserve:
                if hasattr(original_item, fieldname):
                    draft_item.set(fieldname, original_item.get(fieldname))

        invoice_draft_doc.prev_invoice_returned = 1
        invoice_draft_doc.calculate_taxes_and_totals()
        invoice_draft_doc.save()

        for sales_order_id in reopened_sales_orders:
            sales_order_doc = frappe.get_doc("Sales Order", sales_order_id)
            if sales_order_doc.docstatus == 1 and sales_order_doc.status != "Closed":
                sales_order_doc.update_status("Closed")
                closed_sales_orders.append(sales_order_id)

        reopened_list = ", ".join(reopened_sales_orders) if reopened_sales_orders else "none"
        closed_list = ", ".join(closed_sales_orders) if closed_sales_orders else "none"
        return {
            "success": True,
            "credit_note_id": credit_note_id,
            "invoice_draft_id": invoice_draft_id,
            "reopened_sales_orders": reopened_sales_orders,
            "closed_sales_orders": closed_sales_orders,
            "message": f"Credit note {credit_note_id} created and submitted, invoice draft {invoice_draft_id} created for Sales Invoice {sales_invoice_id}. Reopened Sales Orders: {reopened_list}. Closed Sales Orders: {closed_list}."
        }
    except Exception as e:
        for sales_order_id in reopened_sales_orders:
            try:
                sales_order_doc = frappe.get_doc("Sales Order", sales_order_id)
                if sales_order_doc.docstatus == 1 and sales_order_doc.status != "Closed":
                    sales_order_doc.update_status("Closed")
                    closed_sales_orders.append(sales_order_id)
            except Exception:
                pass

        reopened_list = ", ".join(reopened_sales_orders) if reopened_sales_orders else "none"
        closed_list = ", ".join(closed_sales_orders) if closed_sales_orders else "none"
        return {
            "success": False,
            "credit_note_id": None,
            "invoice_draft_id": None,
            "reopened_sales_orders": reopened_sales_orders,
            "closed_sales_orders": closed_sales_orders,
            "message": f"{str(e)} Reopened Sales Orders: {reopened_list}. Closed Sales Orders: {closed_list}."
        }


@frappe.whitelist()
def reopen_closed_sales_orders_for_invoice_save(sales_order_ids):
    """
    Temporarily reopen linked closed Sales Orders before saving a Sales Invoice draft.
    """
    if isinstance(sales_order_ids, str):
        try:
            sales_order_ids = json.loads(sales_order_ids)
        except Exception:
            sales_order_ids = [sales_order_ids]

    sales_order_ids = [so_id for so_id in sales_order_ids if so_id]
    reopened_sales_orders = []
    for sales_order_id in sales_order_ids:
        try:
            sales_order_doc = frappe.get_doc("Sales Order", sales_order_id)
            if sales_order_doc.docstatus == 1 and sales_order_doc.status == "Closed":
                sales_order_doc.update_status("To Bill")
                reopened_sales_orders.append(sales_order_id)
        except Exception:
            frappe.log_error(message=frappe.get_traceback(), title="Error reopening Sales Order")
            continue
    return {"reopened_sales_orders": reopened_sales_orders}


@frappe.whitelist()
def close_reopened_sales_orders_for_invoice_save(sales_order_ids):
    """
    Close previously reopened Sales Orders again after a Sales Invoice save.
    """
    if isinstance(sales_order_ids, str):
        try:
            sales_order_ids = json.loads(sales_order_ids)
        except Exception:
            sales_order_ids = [sales_order_ids]

    sales_order_ids = [so_id for so_id in sales_order_ids if so_id]
    closed_sales_orders = []
    for sales_order_id in sales_order_ids:
        try:
            sales_order_doc = frappe.get_doc("Sales Order", sales_order_id)
            if sales_order_doc.docstatus == 1 and sales_order_doc.status != "Closed":
                sales_order_doc.update_status("Closed")
                closed_sales_orders.append(sales_order_id)
        except Exception:
            frappe.log_error(message=frappe.get_traceback(), title="Error closing Sales Order")
            continue
    return {"closed_sales_orders": closed_sales_orders}


@frappe.whitelist()
def change_customer_company(sales_invoice_name, new_customer, new_company):
    """
    bench execute microsynth.microsynth.invoicing.change_customer_company --kwargs "{'sales_invoice_name': 'SI-GOE-23002450', 'new_customer': '8003', 'new_company': 'Microsynth Austria GmbH'}"
    """
    doc = frappe.get_doc("Sales Invoice", sales_invoice_name)

    if doc.docstatus != 0:
        frappe.throw(_("Only Draft Sales Invoices can be modified."))

    old_customer = doc.customer
    old_company = doc.company

    if old_customer == new_customer and old_company == new_company:
        return {
            "name": doc.name,
            "customer": doc.customer,
            "company": doc.company,
            "message": _("No changes needed, customer and company are the same.")
        }

    original_contact_person = doc.contact_person

    # Clear references to previous documents
    for item in doc.items:
        item.sales_order = ""
        item.so_detail = ""
        item.delivery_note = ""
        item.dn_detail = ""
        item.income_account = None
        item.expense_account = None

        if old_company != new_company:
            item.cost_center = None
            item.warehouse = None

    if old_company != new_company:
        doc.cost_center = None
        doc.debit_to = None

    # Set new values
    doc.customer = new_customer
    doc.company = new_company

    category = "Material" if doc.get('product_type') in ["Oligos", "Material"] else "Service"
    if doc.get('oligos') and len(doc.get('oligos')) > 0:
        category = "Material"

    taxes = find_dated_tax_template(
        company=doc.company,
        customer=doc.customer,
        shipping_address=doc.shipping_address_name,
        category=category,
        date=doc.posting_date
    )
    doc.taxes_and_charges = taxes
    tax_template = frappe.get_doc("Sales Taxes and Charges Template", taxes)
    doc.taxes = []
    for t in tax_template.taxes:
        doc.append("taxes", {
            'charge_type': t.charge_type,
            'account_head': t.account_head,
            'description': t.description,
            'cost_center': t.cost_center,
            'rate': t.rate,
        })
    # Restore contact person after potential overrides
    doc.contact_person = original_contact_person

    # Ensure mandatory taxes template exists
    if not doc.taxes_and_charges:
        frappe.throw(_("Unable to fetch required Sales Taxes and Charges Template after changing Customer/Company."))

    doc.save()

    if doc.contact_person and doc.contact_person != original_contact_person:
        frappe.log_error(message=f"Contact Person {original_contact_person} was overwritten to {doc.contact_person} when changing customer/company for Sales Invoice {sales_invoice_name}. Restoring original contact person.", title="invoicing.change_customer_company")
        doc.contact_person = original_contact_person
        doc.save()

    # Add comment (audit trail)
    doc.add_comment(
        "Comment",
        _("Customer/Company changed") +
        "<br>" +
        _("Customer") + f": {old_customer} → {new_customer}" +
        "<br>" +
        _("Company") + f": {old_company} → {new_company}"
    )

    return {
        "name": doc.name,
        "customer": doc.customer,
        "company": doc.company,
        "message": _("Customer and/or company updated successfully.")
    }


def check_and_attach_zugferd_pdf(sales_invoice_id):
    """
    Takes a Sales Invoice ID
    Checks if it has an Attachment with the name {sales_invoice_id}.pdf.
    If yes, removes the existing attachment.
    Creates the Microsynth ZugFeRD PDF for the Sales Invoice and attaches it to the Sales Invoice with the name {sales_invoice_id}.pdf.
    """
    sales_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice_id)
    # Create PDF and attach to Sales Invoice
    pdf_content = get_microsynth_zugferd_pdf(sales_invoice_id)
    if not pdf_content:
        frappe.throw(_("Failed to generate PDF for Sales Invoice."))
    # Check if there is already an attachment with the same name. If yes, remove it.
    existing_attachment = frappe.get_all("File", filters={"attached_to_doctype": "Sales Invoice", "attached_to_name": sales_invoice_doc.name, "file_name": f"{sales_invoice_doc.name}.pdf"})
    if existing_attachment:
        frappe.delete_doc("File", existing_attachment[0].name, ignore_permissions=True)
    attachment = frappe.get_doc({
        "doctype": "File",
        "file_name": f"{sales_invoice_doc.name}.pdf",
        "attached_to_doctype": "Sales Invoice",
        "attached_to_name": sales_invoice_doc.name,
        "content": pdf_content,
        "is_private": 1
    })
    attachment.insert()


@frappe.whitelist()
def prepare_email_sending(sales_invoice_id):
    """
    Prepares the sending of the given Sales Invoice by email:
    1) Checks if the Sales Invoice exists and is submitted. If not, throws an error.
    2) Checks if the Sales Invoice has an invoice_to contact. If not, throws an error.
    3) Create and attach the PDF of the Sales Invoice.
    4) Get the email ids of the invoice_to contact using utils.get_email_ids. If no email id is found, throws an error.
    Return:
    - number of attached files (frontend will show a warning and uncheck check_all_attachments if > 1)
    - list of email ids to which the invoice will be sent
    """
    sales_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice_id)
    if sales_invoice_doc.docstatus != 1:
        frappe.throw(_("Sales Invoice must be submitted to be sent by email."))
    if not sales_invoice_doc.invoice_to:
        frappe.throw(_("Sales Invoice must have an 'Invoice To' contact to be sent by email."))
    check_and_attach_zugferd_pdf(sales_invoice_id)
    # Get email ids of invoice_to contact
    email_ids = get_email_ids(sales_invoice_doc.invoice_to)
    if not email_ids:
        frappe.throw(f"Contact {sales_invoice_doc.invoice_to} does not have an email address. Please go to this Contact and add at least one email address. Email sending aborted.")
    attachment_count = frappe.db.count("File", filters={"attached_to_doctype": "Sales Invoice", "attached_to_name": sales_invoice_doc.name})
    return {
        "attachment_count": attachment_count,
        "email_ids": email_ids
    }
