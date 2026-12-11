# Copyright (c) 2023, Microsynth
# For license information, please see license.txt

import csv
import json
from datetime import datetime, timedelta

import frappe
from frappe.utils import flt
from microsynth.microsynth.report.pricing_configurator.pricing_configurator import set_rate, get_rate_or_none


PRICE_EPSILON = 0.0001
REFERENCE_PRICE_LIST_PREFIX = "Sales Prices"
REFERENCE_PRICE_LIST_CURRENCIES = ('CHF', 'EUR', 'PLN', 'SEK', 'USD')


@frappe.whitelist()
def get_price_list_rate(price_list_name, item_code, qty):
    """
    Return the currently valid rate for the highest min_qty not exceeding qty.

    Only Item Prices in the enabled Price List's currency are eligible. Return
    None if the Price List is missing/disabled or no matching Item Price exists.
    For the same min_qty, prefer the latest valid_from, then the newest record.

    bench execute microsynth.microsynth.pricing.get_price_list_rate --kwargs '{"price_list_name": "Sales Prices CHF", "item_code": "3000", "qty": 2000}'
    """
    prices = frappe.db.sql(
        """
        SELECT `item_price`.`price_list_rate`,
               `item_price`.`currency`
        FROM `tabItem Price` AS `item_price`
        WHERE `item_price`.`price_list` = %(price_list_name)s
            AND `item_price`.`item_code` = %(item_code)s
            AND `item_price`.`min_qty` <= %(qty)s
            AND (`item_price`.`valid_from` IS NULL OR `item_price`.`valid_from` <= CURDATE())
            AND (`item_price`.`valid_upto` IS NULL OR `item_price`.`valid_upto` >= CURDATE())
        ORDER BY `item_price`.`min_qty` DESC,
            `item_price`.`valid_from` DESC,
            `item_price`.`modified` DESC,
            `item_price`.`creation` DESC,
            `item_price`.`name` DESC
        LIMIT 1
        """,
        {
            "price_list_name": price_list_name,
            "item_code": item_code,
            "qty": qty
        },
        as_dict=True,
    )
    if prices:
        return { 'price_list_rate': prices[0]['price_list_rate'], 'currency': prices[0]['currency']}
    else:
        return None


def _reference_price_list_name(currency):
    return f"{REFERENCE_PRICE_LIST_PREFIX} {currency}"


def _item_group_uses_general_discount(item_group):
    return bool(item_group) and ("3.1" in item_group or "3.2" in item_group)


def _is_reference_price_list(price_list_name, reference_price_list=None):
    if not price_list_name or not price_list_name.startswith(REFERENCE_PRICE_LIST_PREFIX):
        return False
    if reference_price_list is None:
        reference_price_list = frappe.get_value("Price List", price_list_name, "reference_price_list")
    return not reference_price_list


def _get_referenced_price_lists(reference_price_list_name):
    """
    Return all enabled customer Price Lists that reference the given reference list.

    The result contains the Price List name and its general discount so callers
    can decide whether customer prices should be kept or recalculated.
    """
    return frappe.get_all(
        "Price List",
        filters={
            'reference_price_list': reference_price_list_name,
            'enabled': 1,
        },
        fields=['name', 'general_discount']
    )


def _decide_customer_rate(old_reference_rate, new_reference_rate, customer_rate, general_discount, uses_general_discount):
    """
    Decide whether a customer Item Price should be kept or recalculated.

    The decision compares the discount of the current customer rate against the
    previous reference rate with the Price List's general discount for item
    groups 3.1 and 3.2. If the item specific discount is better than the
    general discount and the current rate already sits at or below the new
    discounted target, the existing price is kept. Otherwise the price is
    recalculated from the new reference rate and the general discount. For all
    other item groups the customer rate is carried forward with the same item
    specific discount as before.
    """
    general_discount = flt(general_discount or 0)
    if uses_general_discount:
        target_rate = round(((100 - general_discount) / 100) * new_reference_rate, 4)

        if abs(old_reference_rate) < PRICE_EPSILON:
            return {
                'action': 'recalculate',
                'general_discount': general_discount,
                'general_discount_applicable': True,
                'item_discount': None,
                'new_customer_rate': target_rate,
                'reason': 'old reference rate is 0, fallback to general discount'
            }
        item_discount = ((old_reference_rate - customer_rate) / old_reference_rate) * 100
        has_better_item_discount = item_discount > general_discount + PRICE_EPSILON
        is_already_at_or_below_new_target = customer_rate <= target_rate + PRICE_EPSILON

        if has_better_item_discount and is_already_at_or_below_new_target:
            return {
                'action': 'keep',
                'general_discount': general_discount,
                'general_discount_applicable': True,
                'item_discount': item_discount,
                'new_customer_rate': customer_rate,
                'reason': 'item-specific discount is better than the general discount and remains at or below the new discounted reference price'
            }
        return {
            'action': 'recalculate',
            'general_discount': general_discount,
            'general_discount_applicable': True,
            'item_discount': item_discount,
            'new_customer_rate': target_rate,
            'reason': 'customer price should follow the new reference price and general discount'
        }

    if abs(old_reference_rate) < PRICE_EPSILON:
        return {
            'action': 'recalculate',
            'general_discount': None,
            'general_discount_applicable': False,
            'item_discount': None,
            'new_customer_rate': round(new_reference_rate, 4),
            'reason': 'item group does not use the general discount and old reference rate is 0'
        }

    item_discount = ((old_reference_rate - customer_rate) / old_reference_rate) * 100
    target_rate = round(((100 - item_discount) / 100) * new_reference_rate, 4)
    if abs(customer_rate - target_rate) < PRICE_EPSILON:
        return {
            'action': 'keep',
            'general_discount': None,
            'general_discount_applicable': False,
            'item_discount': item_discount,
            'new_customer_rate': customer_rate,
            'reason': 'item group does not use the general discount and the current rate already matches the carried-forward item-specific discount'
        }
    return {
        'action': 'recalculate',
        'general_discount': None,
        'general_discount_applicable': False,
        'item_discount': item_discount,
        'new_customer_rate': target_rate,
        'reason': 'item group does not use the general discount; customer price follows the carried-forward item-specific discount'
    }


def change_reference_and_customer_prices_from_csv(csv_file, dry_run=True, verbose=False):
    """
    Change reference prices and dependent customer prices from a CSV file.

    Key difference to change_rates_from_csv:
    change_reference_and_customer_prices_from_csv = keep better customer
    prices, update only the rest

    1. Item Code
    2. Min_qty
    3. current reference rate
    4. new reference rate
    5. currency

    sudo bench execute microsynth.microsynth.pricing.change_reference_and_customer_prices_from_csv --kwargs "{'csv_file': '/mnt/erp_share/Migration/price_adjustments/2026-12-11_FPS_services_Staffelpreise.csv', 'dry_run': True, 'verbose': True}" > /mnt/erp_share/Migration/price_adjustments/2026-12-11_FPS_services_Staffelpreise_dry_run.log
    """
    summary = {
        'reference_prices_processed': 0,
        'reference_prices_changed': 0,
        'customer_prices_changed': 0,
        'customer_prices_kept': 0,
        'customer_prices_skipped': 0,
    }

    with open(csv_file, 'r', newline='') as file:
        reader = csv.reader(file, delimiter=';')
        # Skip header row if present
        next(reader, None)  # Skip header row if present
        for line_number, row in enumerate(reader, start=1):
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) != 5:
                frappe.throw(f"Line {line_number} in '{csv_file}' must contain exactly 5 columns, got {len(row)}: {row}")
            if line_number == 1 and row[0].strip().lower() in {'item code', 'item_code'}:
                continue

            item_code = row[0].strip()
            try:
                min_qty = int(row[1])
                current_reference_rate = flt(row[2])
                new_reference_rate = flt(row[3])
                currency = row[4].strip().upper()
            except Exception as error:
                frappe.throw(f"Unable to parse line {line_number} in '{csv_file}': {error}. Row: {row}")

            reference_price_list_name = _reference_price_list_name(currency)
            if not _is_reference_price_list(reference_price_list_name):
                frappe.throw(f"'{reference_price_list_name}' is not a valid reference Price List.")

            item = frappe.get_doc("Item", item_code)
            if item.disabled:
                if verbose:
                    print(f"Item {item_code} is disabled. Going to continue.")
                summary['customer_prices_skipped'] += 1
                continue
            uses_general_discount = _item_group_uses_general_discount(item.item_group)

            current_erp_reference_rate = get_rate_or_none(item_code, reference_price_list_name, min_qty)
            if current_erp_reference_rate is None:
                frappe.throw(
                    f"No current reference rate found for Item {item_code} with min_qty {min_qty} on Price List '{reference_price_list_name}'."
                )
            if abs(flt(current_erp_reference_rate) - current_reference_rate) > PRICE_EPSILON:
                frappe.throw(
                    f"Current reference rate mismatch for Item {item_code}, min_qty {min_qty}, Price List '{reference_price_list_name}': "
                    f"ERP has {current_erp_reference_rate}, CSV has {current_reference_rate}."
                )
            if abs(current_reference_rate - new_reference_rate) < PRICE_EPSILON:
                if verbose:
                    print(
                        f"Item {item_code} on Price List '{reference_price_list_name}' already has the requested rate {new_reference_rate}."
                    )
                summary['customer_prices_skipped'] += 1
                continue

            referenced_price_lists = _get_referenced_price_lists(reference_price_list_name)
            summary['reference_prices_processed'] += 1

            if verbose:
                print(
                    f"Processing Item {item_code} on reference Price List {reference_price_list_name} "
                    f"with min_qty {min_qty}: {current_reference_rate} -> {new_reference_rate} "
                    f"for {len(referenced_price_lists)} dependent Price Lists."
                )
            for price_list in referenced_price_lists:
                customer_rate = get_rate_or_none(item_code, price_list['name'], min_qty)
                if customer_rate is None:
                    if verbose:
                        print(
                            f"No matching Item Price for Item {item_code} with min_qty {min_qty} on Price List {price_list['name']}. Going to continue."
                        )
                    continue
                decision = _decide_customer_rate(
                    old_reference_rate=current_reference_rate,
                    new_reference_rate=new_reference_rate,
                    customer_rate=customer_rate,
                    general_discount=price_list.get('general_discount'),
                    uses_general_discount=uses_general_discount,
                )
                if decision['action'] == 'keep':
                    summary['customer_prices_kept'] += 1
                    if verbose:
                        general_discount_str = "n/a" if not decision['general_discount_applicable'] else f"{decision['general_discount']:.2f} %"
                        print(
                            f"Keeping Item {item_code} with min_qty {min_qty} on Price List {price_list['name']} at {customer_rate} {currency} "
                            f"(item discount {decision['item_discount']:.2f} %, general discount {general_discount_str})."
                        )
                    continue
                if abs(customer_rate - decision['new_customer_rate']) < PRICE_EPSILON:
                    summary['customer_prices_kept'] += 1
                    if verbose:
                        print(
                            f"Item {item_code} on Price List {price_list['name']} already matches the target rate {decision['new_customer_rate']} {currency}."
                        )
                    continue
                if not dry_run:
                    set_rate(item_code, price_list['name'], min_qty, decision['new_customer_rate'])

                summary['customer_prices_changed'] += 1
                if verbose:
                    item_discount_str = "n/a" if decision['item_discount'] is None else f"{decision['item_discount']:.2f} %"
                    general_discount_str = "n/a" if not decision['general_discount_applicable'] else f"{decision['general_discount']:.2f} %"
                    print(
                        f"{'Would change' if dry_run else 'Changed'} Item {item_code} with min_qty {min_qty} on Price List {price_list['name']} "
                        f"from {customer_rate} to {decision['new_customer_rate']} {currency} "
                        f"(item discount {item_discount_str}, general discount {general_discount_str}, reason: {decision['reason']})."
                    )
            if not dry_run:
                set_rate(item_code, reference_price_list_name, min_qty, new_reference_rate)
            summary['reference_prices_changed'] += 1
            if verbose:
                print(
                    f"{'Would change' if dry_run else 'Changed'} reference Item Price for Item {item_code} on Price List {reference_price_list_name} "
                    f"from {current_reference_rate} to {new_reference_rate} {currency}."
                )
    print(
        f"{'Would change' if dry_run else 'Changed'} {summary['customer_prices_changed']} customer price(s) and "
        f"{summary['reference_prices_changed']} reference price(s), "
        f"kept {summary['customer_prices_kept']}, skipped {summary['customer_prices_skipped']}, "
        f"processed {summary['reference_prices_processed']} changed reference Item Price(s)."
    )
    return summary


def change_reference_rate(reference_price_list_name, item_code, min_qty, reference_rate, new_reference_rate, user):
    """
    Change the rate (price) of the given combination of Item Code and minimum quantity
    on each customer price list referring to the given reference price list.
    Thereby, the existing discounts are kept and the new rate is calculated
    by applying this calculated discount to the new reference rate.
    Exception: If the reference rate is 0, no discount can be computed and the general discount is used instead.
    """
    start_ts = datetime.now()
    negative_discount_warnings = ""
    try:
        reference_rate = float(reference_rate)
        new_reference_rate = float(new_reference_rate)
    except ValueError:
        msg = f"Cannot convert '{reference_rate}' or '{new_reference_rate}' to a float ({reference_price_list_name=}, {item_code=}, {min_qty=}). Going to return."
        print(msg)
        frappe.log_error(message=msg, title="pricing.change_reference_rate")
        return negative_discount_warnings

    current_reference_rate = get_rate_or_none(item_code, reference_price_list_name, min_qty)
    if current_reference_rate is None:
        msg = f"No reference rate found for {item_code=}, {reference_price_list_name=}, {min_qty=}. Going to return."
        print(msg)
        frappe.log_error(message=msg, title="pricing.change_reference_rate")
        return negative_discount_warnings

    if abs(reference_rate - new_reference_rate) < PRICE_EPSILON:
        #print(f"{reference_rate=} == {new_reference_rate=} -> nothing to do. Going to return.")
        return negative_discount_warnings

    if abs(current_reference_rate - reference_rate) > PRICE_EPSILON:
        msg = f"{current_reference_rate=} in the ERP is unequals given {reference_rate=} ({reference_price_list_name=}, {item_code=}, {min_qty=}). Going to return."
        print(msg)
        frappe.log_error(message=msg, title="pricing.change_reference_rate")
        return negative_discount_warnings

    if frappe.get_value('Item', item_code, 'disabled'):
        msg = f"Item {item_code} is disabled. Unable to change Item Prices with {min_qty=} for reference price list '{reference_price_list_name}'. Going to return."
        print(msg)
        frappe.log_error(message=msg, title="pricing.change_reference_rate")
        return negative_discount_warnings

    changes = "pricelist;old_rate;new_rate"
    counter = 0

    sql_query = """
        SELECT `name`
        FROM `tabPrice List`
        WHERE `reference_price_list` = '{reference_price_list_name}'
        AND `enabled` = 1
        ;""".format(reference_price_list_name=reference_price_list_name)

    price_lists = frappe.db.sql(sql_query, as_dict=True)

    for price_list in price_lists:
        customer_rate = get_rate_or_none(item_code, price_list['name'], min_qty)
        if customer_rate is None:
            # The combination of item_code and min_qty is not on the customer Price List. Happens.
            # Do not add the combination of item_code and min_qty to the customer Price List.
            continue

        if abs(reference_rate) < PRICE_EPSILON:  # reference_rate is too close to 0 to calculate the discount (division by 0 issue) -> apply General Discount
            #msg = f"Unable to change customer Price List rate for item {item_code} with {min_qty=} on Price List '{price_list['name']}' since {reference_rate=} is too close to 0 to divide by it for computing the current discount"
            #msg = f"WARNING: {reference_rate=} -> Customer Price List rate is set to 0"
            #frappe.log_error(message=msg, title='pricing.change_reference_rate')
            try:
                general_discount = frappe.get_value("Price List", price_list['name'], "general_discount")
                new_customer_rate = ((100 - general_discount) / 100) * new_reference_rate
                new_customer_rate = round(new_customer_rate, 4)
                set_rate(item_code, price_list['name'], min_qty, new_customer_rate)
            except Exception as e:
                msg = f"Got the following exception when trying to save a new customer rate for item {item_code} with minimum quantity {min_qty} on Price List '{price_list['name']}':\n{e}"
                print(msg)
                frappe.log_error(message=msg, title='pricing.change_reference_rate')
            else:
                changes += f"\n{price_list['name']};{customer_rate};{new_customer_rate}"
                counter += 1
            continue

        discount = (reference_rate - customer_rate) / reference_rate * 100

        if discount < 0:
            # "customer_price_list;reference_price_list;item_code;min_qty;customer_rate;reference_rate;discount"
            negative_discount_warnings += f"{price_list['name']};{reference_price_list_name};{item_code};{min_qty};{customer_rate};{reference_rate};{round(discount, 2)}\n"
            #msg = f"WARNING: {discount=} < 0 for item {item_code} with {min_qty=} on Price List '{price_list['name']}' -> new Customer Price List rate will be higher than reference Price List rate"
            #frappe.log_error(message=msg, title='pricing.change_reference_rate')
            discount = 0

        new_customer_rate = ((100 - discount) / 100) * new_reference_rate
        new_customer_rate = round(new_customer_rate, 4)
        try:
            set_rate(item_code, price_list['name'], min_qty, new_customer_rate)
        except Exception as e:
            msg = f"Got the following exception when trying to save the new customer rate {new_customer_rate} for item {item_code} with minimum quantity {min_qty} on Price List '{price_list['name']}':\n{e}"
            print(msg)
            frappe.log_error(message=msg, title='pricing.change_reference_rate')
        else:
            changes += f"\n{price_list['name']};{customer_rate};{new_customer_rate}"
            counter += 1

    # set the new reference rate on the reference price list
    set_rate(item_code, reference_price_list_name, min_qty, new_reference_rate)
    # log changes by creating a new Item Price Log
    end_ts = datetime.now()
    changes += f"\n\nChanged {counter}/{len(price_lists)} Price Lists referring to '{reference_price_list_name}' in {round((end_ts - start_ts).total_seconds(), 2)} seconds. If not all Price Lists are changed, the combination of item_code and min_qty was not on the customer Price List or see the Error Log in the ERP for all others."
    max_length = 65_000  # 65_500 is too large
    if len(changes) > max_length:
        msg = f"{len(changes)=} -> string is going to be truncated to {max_length} characters. Please revise architecture. ({user=}; {price_list['name']=}; {reference_price_list_name=}; {item_code=}; {min_qty=}; {customer_rate=}; {reference_rate=};)"
        print(msg)
        frappe.log_error(message=msg, title='pricing.change_reference_rate')
    item_price_log = frappe.get_doc({
        'doctype': 'Item Price Log',
        'price_list': reference_price_list_name,
        'item_code': item_code,
        'min_qty': min_qty,
        'original_rate': reference_rate,
        'new_rate': new_reference_rate,
        'user': user,
        'changes': changes[:max_length]
    })
    item_price_log.insert()
    return negative_discount_warnings


def change_single_customer_rates_from_csv(csv_file):
    """
    Change the customer rates for all entries in the given CSV file using the function set_rate.
    IMPORTANT: It is expected that the CSV file has a header and exactly the following columns in this order:
    Price List Name, Item Code, Item Name (only for human readability), Minimum Qty, Item Price ID, Current Rate, Currency, New Rate

    bench execute microsynth.microsynth.pricing.change_single_customer_rates_from_csv --kwargs "{'csv_file': '/mnt/erp_share/test.csv'}"
    """
    start_ts = datetime.now()
    error = False
    # Dry run only to check the CSV file (no changes)
    with open(csv_file, 'r') as file:
        print(f"Checking {csv_file} ...")
        csv_reader = csv.reader(file, delimiter=';')
        next(csv_reader)  # skip header
        total_lines = 0
        for line in csv_reader:
            if len(line) != 8:
                print(f"Expected line length 8 but was {len(line)} for the following line:\n{line}\n"
                      f"No Prices are changed. Please correct CSV file and restart. Going to return.")
                return
            try:
                price_list_name = line[0]
                item_code = line[1]  # keep as string since leading zeros are removed when converting it to an integer
                #item_name = line[2]  # only for human readability
                min_qty = int(line[3])
                item_price_id = line[4]
                current_rate = float(line[5])
                #currency = line[6]  # only for human readability
                new_rate = float(line[7])
            except Exception as error:
                print(f"The following exception occurred during type conversion of min_qty, reference_rate or new_reference_rate:"
                      f"\n{error}\n{line=}\nPlease correct CSV file.")
                error = True
                continue
            total_lines += 1

            if price_list_name.startswith(REFERENCE_PRICE_LIST_PREFIX):
                print(f"Got reference price list '{line[0]}'. To change a reference rate, please use the function 'change_rates_from_csv'.")
                error = True
                continue

            item_prices = frappe.get_all('Item Price',
                                filters={
                                'item_code': item_code,
                                'price_list': price_list_name,
                                'min_qty': min_qty
                                },
                                fields=['name', 'price_list_rate'])
            if len(item_prices) == 0:
                print(f"No Item Price found for {item_code=}, {price_list_name=}, {min_qty=}. Going to continue.")
                error = True
                continue
            elif len(item_prices) > 1:
                print(f"Multiple Item Prices found for {item_code=}, {price_list_name=}, {min_qty=}: {[ip['name'] for ip in item_prices]}. Going to continue.")
                error = True
                continue
            elif item_prices[0]['name'] != item_price_id:
                print(f"Item Price ID '{item_price_id}' does not match found Item Price ID '{item_prices[0]['name']}' for {item_code=}, {price_list_name=}, {min_qty=}.")
                error = True

            current_erp_rate = item_prices[0]['price_list_rate']

            if current_erp_rate is None:
                print(f"No reference rate found for {item_code=}, {price_list_name=}, {min_qty=}.")
                error = True
                continue

            if abs(current_rate - new_rate) < PRICE_EPSILON:
                print(f"WARNING: {current_rate=} == {new_rate=} -> nothing to do, please remove line from CSV.")
                error = True

            if abs(current_erp_rate - current_rate) > PRICE_EPSILON:
                print(f"{current_erp_rate=} in the ERP is unequals given {current_rate=} ({price_list_name=}, {item_code=}, {min_qty=}).")
                error = True

            if frappe.get_value('Item', item_code, 'disabled'):
                print(f"Item {item_code} is disabled. Unable to change Item Prices with {min_qty=} for price list '{price_list_name}'. Going to continue.")
                error = True
    if error:
        print("Errors or critical warnings found during checking the CSV file. No Prices are changed. Please correct CSV file and restart. Going to return.")
        return

    with open(csv_file, 'r') as file:
        print(f"Changing prices according to {csv_file} ...")
        csv_reader = csv.reader(file, delimiter=';')
        next(csv_reader)  # skip header
        line_counter = 0
        for line in csv_reader:
            price_list_name = line[0]
            item_code = line[1]  # keep as string since leading zeros are removed when converting it to an integer
            #item_name = line[2]  # only for human readability
            min_qty = int(line[3])
            item_price_id = line[4]
            current_rate = float(line[5])
            #currency = line[6]  # only for human readability
            new_rate = float(line[7])
            try:
                set_rate(item_code, price_list_name, min_qty, new_rate)
            except Exception as e:
                msg = f"Got the following exception when trying to save the new customer rate {new_rate} for item {item_code} with minimum quantity {min_qty} on Price List '{price_list_name}':\n{e}"
                print(msg)
            line_counter += 1
            print(f"Finished line {line_counter}/{total_lines}: {line}")

    elapsed_time = timedelta(seconds=(datetime.now() - start_ts).total_seconds())
    print(f"Finished after {elapsed_time} hh:mm:ss.")


def change_rates_from_csv(csv_file, user):
    """
    Change the reference rate and all dependent customer rates for all entries in the given CSV file
    using the function change_reference_rate.

    Key difference to change_reference_and_customer_prices_from_csv:
    This function recalculates every affected dependent customer price. It does
    not check whether a customer already has an individually better price that
    should be kept.

    In other words:
    change_rates_from_csv = force-update dependent customer prices
    change_reference_and_customer_prices_from_csv = keep better customer prices, update only the rest

    IMPORTANT: It is expected that the CSV file has a header and exactly the following columns in this order:
    Reference Price List Name, Item Code, Item Name, Minimum Qty, Current Rate, New Rate
    Outputs a CSV file with warnings about negative discounts to the given csv_file path appended by _warnings.csv

    run from bench
    bench execute microsynth.microsynth.pricing.change_rates_from_csv --kwargs "{'csv_file': '/mnt/erp_share/JPe/testprices.csv', 'user': 'firstname.lastname@microsynth.ch'}"
    """
    start_ts = datetime.now()
    # Dry run only to check the CSV file (no changes)
    with open(csv_file, 'r') as file:
        print(f"Checking {csv_file} ...")
        csv_reader = csv.reader(file, delimiter=';')
        next(csv_reader)  # skip header
        no_lines = 0
        for line in csv_reader:
            if len(line) != 6:
                print(f"Expected line length 6 but was {len(line)} for the following line:\n{line}\n"
                      f"No Prices are changed. Please correct CSV file and restart. Going to return.")
                return
            if line[0] not in tuple(_reference_price_list_name(currency) for currency in REFERENCE_PRICE_LIST_CURRENCIES):
                print(f"Got unknown reference price list '{line[0]}'. No Prices are changed. "
                      f"Please correct CSV file or add '{line[0]}' here in the code and restart. Going to return.")
                return
            try:
                min_qty = int(line[3])
                reference_rate = float(line[4])
                new_reference_rate = float(line[5])
            except Exception as error:
                print(f"The following exception occurred during type conversion of min_qty, reference_rate or new_reference_rate:\n{error}\n"
                      f"No Prices are changed. Please correct CSV file and restart. Going to return.")
                return
            no_lines += 1

    negative_discount_warnings = ""

    with open(csv_file, 'r') as file:
        print(f"Changing prices according to {csv_file} ...")
        csv_reader = csv.reader(file, delimiter=';')
        next(csv_reader)  # skip header
        line_counter = 0
        for line in csv_reader:
            reference_price_list_name = line[0]
            item_code = line[1]  # keep as string since leading zeros are removed when converting it to an integer
            # line[2] is Item name and only for human readability
            min_qty = int(line[3])
            reference_rate = float(line[4])
            new_reference_rate = float(line[5])
            warnings = change_reference_rate(reference_price_list_name, item_code, min_qty, reference_rate, new_reference_rate, user)
            negative_discount_warnings += warnings
            line_counter += 1
            print(f"Finished line {line_counter}/{no_lines}: {line}")

    if len(negative_discount_warnings) > 0:
        with open(csv_file + '_warnings.csv', 'w') as warnings_file:
            # header for a CSV file collecting warnings about negative discounts
            warnings_file.write("customer_price_list;reference_price_list;item_code;min_qty;customer_rate;reference_rate;discount\n")
            warnings_file.write(negative_discount_warnings)

    elapsed_time = timedelta(seconds=(datetime.now() - start_ts).total_seconds())
    print(f"Finished after {elapsed_time} hh:mm:ss.")


def change_rates_from_csv_files(user, file_paths):
    """
    Wrapper to call function change_rates_from_csv with multiple csv files.
    Don't forget to change the hard coded file path if necessary.

    run from bench
    bench execute microsynth.microsynth.pricing.change_rates_from_csv_files --kwargs "{'user': 'firstname.lastname@microsynth.ch', 'file_paths': ['/mnt/erp_share/price_adjustments/chf.csv', '/mnt/erp_share/price_adjustments/eur.csv']}"
    """
    if not frappe.db.exists("User", user):
        print(f"User '{user}' does not exist. Please check User and restart. Going to return.")
        return
    for file_path in file_paths:
        print(f"\n########## Start with {file_path} ...")
        change_rates_from_csv(file_path, user)


@frappe.whitelist()
def async_change_reference_rate(reference_price_list_name, item_code, min_qty, reference_rate, new_reference_rate, user):
    """
    Wrapper to call function change_reference_rate with a timeout > 120 seconds (here 360 seconds = 6 minutes).
    """
    frappe.enqueue(method=change_reference_rate, queue='long', timeout=360, is_async=True, job_name='change_reference_rate',
                   reference_price_list_name=reference_price_list_name,
                   item_code=item_code,
                   min_qty=min_qty,
                   reference_rate=reference_rate,
                   new_reference_rate=new_reference_rate,
                   user=user)


def merge_price_lists(filepath):
    """
    Merge four reference price list CSV files to create an overview CSV where the input CSV files originate from Report: Item Price -> Menu -> Export.

    bench execute microsynth.microsynth.pricing.merge_price_lists --kwargs "{'filepath': '/mnt/erp_share/JPe/prices'}"
    """
    merge = dict()
    for currency in ['SEK', 'USD', 'EUR', 'CHF']:
        with open(f"{filepath}/{currency}.csv", 'r') as file:
            csv_reader = csv.reader(file, delimiter=';')
            next(csv_reader)  # skip header
            for line in csv_reader:
                assert len(line) == 9, f"Line '{line}' is expected to have length 9, but has length {len(line)}."  # Sr,Name,Docstatus,Item Code,Minimum Qty,Item Name,Price List,Rate,Currency
                item_code_qty = (line[3], line[4])  # tuple of Item Code and Minimum Qty
                if item_code_qty not in merge:
                    merge[item_code_qty] = {'CHF': None, 'EUR': None, 'USD': None, 'SEK': None, 'item_name': line[5]}  # create new dict as value of the dict merge
                merge[item_code_qty][currency] = line[7]  # Rate

    with open(f"{filepath}/merge.csv", 'w') as outfile:  # write dict merge to an output CSV file
        outfile.write('Item Code;Minimum Qty;Item Name;Rate [CHF];Rate [EUR];Rate [USD];Rate [SEK]\n')  # header
        for key, value in merge.items():
            outfile.write(f'{key[0]};{key[1]};"{value["item_name"]}";{value["CHF"]};{value["EUR"]};{value["USD"]};{value["SEK"]}\n')


def find_credits_without_jv():
    """
    bench execute microsynth.microsynth.pricing.find_credits_without_jv
    """
    invoices = frappe.get_all('Sales Invoice', filters=[['total_customer_credit', '!=', 0], ['docstatus', '=', 1]], fields=['name'])
    counter = 0
    names = []
    sums = {'EUR': 0, 'USD': 0, 'CHF': 0}
    for invoice in invoices:
        #journal_entries_cancelled = frappe.get_all('Journal Entry', filters=[['user_remark', '=', f"Credit from {invoice['name']}"], ['docstatus', '=', 2]], fields=['name'])
        journal_entries_submitted = frappe.get_all('Journal Entry', filters=[['user_remark', '=', f"Credit from {invoice['name']}"], ['docstatus', '=', 1]], fields=['name'])
        if not journal_entries_submitted:  # journal_entries_cancelled and
            if counter == 0:
                print('Sales Invoice name\tposting_date\ttotal\tcurrency\tdocstatus')
            invoice_obj = frappe.get_doc('Sales Invoice', invoice['name'])
            print(f'{invoice_obj.name}{"  " if len(invoice_obj.name) < 17 else ""}\t{invoice_obj.posting_date}\t{invoice_obj.total}\t{invoice_obj.currency}\t\t{invoice_obj.docstatus}')
            counter += 1
            sums[invoice_obj.currency] += abs(invoice_obj.total)
            names.append(invoice_obj.name)
        else:
            # TODO: Check whether the Journal Entries sum up to the correct amount?
            continue

    print(f'Found {counter} submitted Sales Invoices with total_customer_credit != 0 and no submitted Journal Entry. {sums=}')


def find_item_price_duplicates(outfile):
    """
    List Item Prices with multiple occurrences on the same Price List, for the same Item and same Quantity.

    run
    bench execute microsynth.microsynth.pricing.find_item_price_duplicates --kwargs "{'outfile': '/mnt/erp_share/JPe/all_active_item_price_duplicates_2024-12-09.csv'}"
    """
    sql_query = """
        SELECT
            CONCAT(`item_code`, ":", `price_list`, ":", `min_qty`) AS `key`,
            `item_code`,
            `price_list`,
            `min_qty`,
            `modified`,
            `creation`,
            (SELECT `disabled` FROM `tabItem` WHERE `tabItem`.`name` = `tabItem Price`.`item_code`) AS `item_disabled`,
            (SELECT IF(`enabled`=0,1,0) FROM `tabPrice List` WHERE `tabPrice List`.`name` = `tabItem Price`.`price_list`) AS `price_list_disabled`,
            GROUP_CONCAT(`price_list_rate`) AS `rates`,
            GROUP_CONCAT(`modified`) AS `last_modified`,
            GROUP_CONCAT(`creation`) AS `creation`,
            GROUP_CONCAT(`name`) AS `item_price_names`
        FROM `tabItem Price`
        GROUP BY `key`
        HAVING COUNT(`name`) > 1;
    """
    duplicates = frappe.db.sql(sql_query, as_dict=True)
    print("query done")
    active_duplicates = []
    for d in duplicates:
        if not d.item_disabled and not d.price_list_disabled:
            active_duplicates.append(d)

    # duplicates_with_different_non_zero_rates = []
    # for ad in active_duplicates:
    #     rates = ad['rates'].split(',')
    #     # Find first rate != 0
    #     first_non_zero_rate = None
    #     for rate in rates:
    #         rate = round(float(rate), 4)
    #         if rate != 0:
    #             first_non_zero_rate = rate
    #     for rate in rates:
    #         rate = round(float(rate), 4)
    #         if first_non_zero_rate and rate != first_non_zero_rate and rate != 0:
    #             duplicates_with_different_non_zero_rates.append(ad)
    #             break

    grouped_by_price_lists = {}

    # for e in duplicates_with_different_non_zero_rates:
    for e in active_duplicates:
        if e['price_list'] not in grouped_by_price_lists:
            grouped_by_price_lists[e['price_list']] = [e]
        else:
            grouped_by_price_lists[e['price_list']].append(e)

    grouped_by_sales_managers = {}

    for price_list, items in grouped_by_price_lists.items():
        managers = frappe.db.sql(f"""
            SELECT
                GROUP_CONCAT(`account_manager`) AS `sales_managers`
            FROM `tabCustomer`
            WHERE `tabCustomer`.`default_price_list` = '{price_list}'
                AND `tabCustomer`.`disabled` = 0
            ;""", as_dict=True)
        if managers and len(managers) > 0 and 'sales_managers' in managers[0] and managers[0]['sales_managers'] and len(managers[0]['sales_managers']) > 0:
            users = managers[0]['sales_managers'].split(',')
            distinct_sales_managers = ', '.join(str(u) for u in set(users))
        else:
            distinct_sales_managers = "not the default Price List of any enabled Customer"
            #continue  # ELa decided to disable those Price Lists
        if not distinct_sales_managers in grouped_by_sales_managers:
            grouped_by_sales_managers[distinct_sales_managers] = {}
            grouped_by_sales_managers[distinct_sales_managers][price_list] = {}
        else:
            grouped_by_sales_managers[distinct_sales_managers][price_list] = {}

        for e in items:
            item_price_duplicates = []
            item_price_names = e['item_price_names'].split(',')
            for name in item_price_names:
                item_price = frappe.get_doc("Item Price", name)
                # append a tuple of creation date and a dictionary with details to output
                item_price_duplicates.append((item_price.creation, {
                        'item_name': item_price.item_name,
                        'min_qty': item_price.min_qty,
                        'name': item_price.name,
                        'delete': '',
                        'price_list_rate': item_price.price_list_rate,
                        'currency': item_price.currency,
                        'valid_from': item_price.valid_from,
                        'creation': item_price.creation,
                        'owner': item_price.owner,
                        'modified': item_price.modified,
                        'modified_by': item_price.modified_by
                    }))
            item_price_duplicates.sort()  # sort in-place by the creation date (first element of tuple) ascending (oldest first)
            all_other_by_administrator = True
            if item_price_duplicates[0][1]['price_list_rate'] == 0:  # check if rate of oldest (first) Item Price is 0
                for i in range(1, len(item_price_duplicates)):
                    if item_price_duplicates[i][1]['owner'] != 'Administrator':  # check if all other Item Prices are created by the Administrator
                        all_other_by_administrator = False
                        break
                if all_other_by_administrator:
                    for i in range(1, len(item_price_duplicates)):
                        item_price_duplicates[i][1]['delete'] = 'delete'
            grouped_by_sales_managers[distinct_sales_managers][price_list][e['item_code']] = item_price_duplicates

    if len(grouped_by_sales_managers) > 0:
        with open(outfile, mode='w') as file:
            file.write("Sales Manager;Price List;Item Code;Item Name;Minimum Quantity;Item Price ID;Delete?;Rate;Currency;Valid from date;Creation date;Creator;Last Modified date;Last Modified by\r\n")
            for sales_manager, price_lists in grouped_by_sales_managers.items():
                for price_list, items in price_lists.items():
                    for item_code, item_price_duplicates in items.items():
                        for item_price_details in item_price_duplicates:
                            e = item_price_details[-1]
                            file.write(f"{sales_manager};{price_list};{item_code};'{e['item_name']}';{e['min_qty']};{e['name']};{e['delete']};{e['price_list_rate']};{e['currency']};{e['valid_from']};{e['creation']};{e['owner']};{e['modified']};{e['modified_by']}\r\n")
                        file.write(";;;;;;;;;;;;\r\n")
                    file.write(";;;;;;;;;;;;\r\n")
                file.write(";;;;;;;;;;;;\r\n")
            file.write(";;;;;;;;;;;;\r\n")
    else:
        print(f"\nNo duplicates found. No file written. Going to return.")

    price_list_duplicates = []
    for price_list, duplicates in grouped_by_price_lists.items():
        price_list_duplicates.append((price_list, len(duplicates)))
    for my_tuple in sorted(price_list_duplicates, key=lambda x: x[1], reverse=True):
        print(f"Price List '{my_tuple[0]}' has {my_tuple[1]} Item Prices with the same Item Code and the same Qty more than once.")

    print(f"\nThere are {len(active_duplicates)} active duplicates (Item enabled and Price List enabled) on {len(grouped_by_price_lists)} different Price Lists.")


def delete_item_price_duplicates(price_list, dry_run=True):
    """
    If there are exact two Item Prices with the same Item Code, same Qty and same rate on the given Price List, delete one of them.

    delete_item_price_duplicates('Fr_Par_ENS', True)

    bench execute microsynth.microsynth.pricing.delete_item_price_duplicates --kwargs "{'price_list': 'Fr_Par_ENS', 'dry_run': True}"
    """
    sql_query = f"""
        SELECT
            CONCAT(`item_code`, ":", `min_qty`) AS `key`,
            `item_code`,
            `min_qty`,
            (SELECT `disabled` FROM `tabItem` WHERE `tabItem`.`name` = `tabItem Price`.`item_code`) AS `item_disabled`,
            GROUP_CONCAT(`name`) AS `item_price_names`
        FROM `tabItem Price`
        WHERE `tabItem Price`.`price_list` = '{price_list}'
        GROUP BY `key`
        HAVING COUNT(`name`) > 1;
    """
    duplicates = frappe.db.sql(sql_query, as_dict=True)
    print(f"{len(duplicates)=}")
    if len(duplicates) == 0:
        print(f"Found no duplicates on the given Price List '{price_list}'. Are they already deleted?")
    for dup in duplicates:
        item_price_names = dup['item_price_names'].split(',')
        if len(item_price_names) == 2:
            item_price_0 = frappe.get_doc("Item Price", item_price_names[0])
            item_price_1 = frappe.get_doc("Item Price", item_price_names[1])
            if item_price_0.price_list_rate == item_price_1.price_list_rate:
                details = f"Item Price {item_price_0.name} (Price List {item_price_0.price_list}, Item Code {item_price_0.item_code}, Qty {item_price_0.min_qty}, Rate {item_price_0.price_list_rate} {item_price_0.currency})"
                if not dry_run:
                    item_price_0.delete()
                    print(f"Deleted {details}.")
                else:
                    print(f"Would delete {details}.")
            else:
                print(f"Rates do not match: {len(item_price_names)=} for {dup=}")
        else:
            print(f"{len(item_price_names)=} for {dup=}")


def delete_item_price_duplicates_by_file(csv_file, dry_run=True):
    """
    Takes a CSV file and deletes the Item Prices that are marked as to be deleted in the CSV file.

    Expected header of csv_file:
    0:Sales Manager; 1:Price List; 2:Item Code; 3:Item Name; 4:Minimum Quantity; 5:Item Price ID; 6:Delete?; 7:Rate; 8:Currency; 9:Valid from date; 10:Creation date; 11:Creator; 12:Last Modified date; 13:Last Modified by

    bench execute microsynth.microsynth.pricing.delete_item_price_duplicates_by_file --kwargs "{'csv_file': '/mnt/erp_share/JPe/2024-07-24_all_active_item_price_duplicates_to_delete.csv', 'dry_run': True}"
    """
    import csv
    with open(csv_file) as file:
        print(f"Parsing '{csv_file}' ...")
        csv_reader = csv.reader(file, delimiter=";")
        next(csv_reader)  # skip header
        for line in csv_reader:
            if len(line) != 14:
                print(f"Line '{line}' has length {len(line)}, but expected length 14. Going to continue.")
                continue
            if line[6] == "delete":
                item_price_name = line[5]
                if not frappe.db.exists("Item Price", item_price_name):
                    print(f"Item Price {item_price_name} does not exist (anymore).")
                    continue
                item_price = frappe.get_doc("Item Price", item_price_name)
                details = f"Item Price {item_price.name} (Price List {item_price.price_list}, Item Code {item_price.item_code}, Qty {item_price.min_qty}, Rate {item_price.price_list_rate} {item_price.currency})"
                # check that there are at least two Item Prices with the same combination of Item Code, Qty and Price List
                sql_query = f"""
                    SELECT
                        `name`,
                        `price_list`,
                        `item_code`,
                        `min_qty`,
                        `price_list_rate`,
                        `currency`
                    FROM `tabItem Price`
                    WHERE `price_list` = '{item_price.price_list}'
                        AND `item_code` = '{item_price.item_code}'
                        AND `min_qty` = {item_price.min_qty}
                    ;"""
                duplicates = frappe.db.sql(sql_query, as_dict=True)
                if len(duplicates) < 2:
                    print(f"{details} seems to be the only Item Price with the given combination of Item Code and Qty. Going to NOT delete it.")
                    continue
                if not dry_run:
                    item_price.delete()
                    #frappe.db.commit()  # not necessary, the deletion is considered when query again
                    print(f"Deleted {details}.")
                else:
                    print(f"Would delete {details}.")


def delete_item_prices_of_disabled_items(disabled_items, verbose=False, dry_run=True):
    """
    Takes a list of Item Codes, checks if the Item is disabled and if yes, deletes all Item Prices of this Item.

    bench execute microsynth.microsynth.pricing.delete_item_prices_of_disabled_items --kwargs "{'disabled_items': ['30050', '30051'], 'verbose': False, 'dry_run': True}"
    """
    total_counter = 0
    for item_code in disabled_items:
        print(f"process item '{item_code}'...")
        counter = 0
        item = frappe.get_doc("Item", item_code)
        if not item.disabled:
            print(f"The given Item {item_code} is not yet disabled. Going to continue with the next Item.")
            continue
        item_prices = frappe.get_all("Item Price", filters={'item_code': item_code}, fields=['name'])
        for item_price in item_prices:
            if not dry_run:
                item_price_doc = frappe.get_doc("Item Price", item_price['name'])
                item_price_doc.delete()
            if verbose:
                print(f"Deleted Item Price {item_price['name']} of disabled Item {item_code}.")
            counter += 1
        frappe.db.commit()
        print(f"{'Would have deleted' if dry_run else 'Deleted'} {counter} Item Prices for disabled Item {item_code}: {item.item_name}.")
        total_counter += counter
    print(f"{'Would have deleted' if dry_run else 'Deleted'} {total_counter} Item Prices of disabled Items in total.")


def delete_item_prices_of_disabled_price_lists(verbose_level=2, dry_run=True):
    """
    Takes a list of Item Codes, checks if the Item is disabled and if yes, deletes all Item Prices of this Item.

    verbose_level (higher levels include all lower levels):
    0: only one summary line in total
    1: currently processed Price List
    2: number of deleted Item Prices per Price List
    3: every single deleted Item Price (not recommended)

    bench execute microsynth.microsynth.pricing.delete_item_prices_of_disabled_price_lists --kwargs "{'verbose_level': 2, 'dry_run': True}"
    """
    total_counter = 0
    disabled_price_lists = frappe.db.get_all("Price List", filters={'enabled': 0}, fields=['name', 'modified_by', 'modified', 'reference_price_list'])
    for i, pl in enumerate(disabled_price_lists):
        # exclude some Price Lists
        if "Sales" in pl['name'] or "Project" in pl['name'] or "Standard" in pl['name']:
            print(f"Going to skip Price List '{pl['name']}' ({i}/{len(disabled_price_lists)}).")
            continue
        if verbose_level > 0:
            print(f"{datetime.now()}: Processing disabled Price List '{pl['name']}' ({i}/{len(disabled_price_lists)}) ...")
        counter = 0
        item_prices = frappe.get_all("Item Price", filters={'price_list': pl['name']}, fields=['name'])
        for item_price in item_prices:
            if not dry_run:
                item_price_doc = frappe.get_doc("Item Price", item_price['name'])
                item_price_doc.delete()
            if verbose_level > 2:
                print(f"Deleted Item Price {item_price['name']} from disabled Price List '{pl['name']}'.")
            counter += 1
        frappe.db.commit()
        if verbose_level > 1:
            print(f"{'Would have deleted' if dry_run else 'Deleted'} {counter} Item Prices from disabled Price List '{pl['name']}'.")
        total_counter += counter
    print(f"\n{datetime.now()}: {'Would have deleted' if dry_run else 'Deleted'} {total_counter} Item Prices of disabled Price Lists in total.")


def delete_empty_disabled_price_lists(dry_run=True):
    """
    For each disabled Price List: Check that there are no Item Prices and
    that the Price List is not the Default Price List of any enabled Customer.
    Delete the empty disabled Price List.

    bench execute microsynth.microsynth.pricing.delete_empty_disabled_price_lists --kwargs "{'dry_run': True}"
    """
    counter = 0
    disabled_price_lists = frappe.db.get_all("Price List", filters={'enabled': 0}, fields=['name'])
    for dpl in disabled_price_lists:
        try:
            enabled_customers = frappe.db.get_all("Customer", filters={'disabled': 0, 'default_price_list': dpl['name']}, fields=['name'])
            if len(enabled_customers) > 0:
                print(f"Price List {dpl['name']} is used by the following {len(enabled_customers)} enabled Customer(s): {','.join(c['name'] for c in enabled_customers)}. Going to continue.")
                continue
            item_prices = frappe.get_all("Item Price", filters={'price_list': dpl['name']}, fields=['name'])
            if len(item_prices) > 0:
                print(f"Price List {dpl['name']} contains {len(item_prices)} Item Prices. Please delete them first. Going to continue.")
                continue
            price_list_doc = frappe.get_doc("Price List", dpl['name'])
            if not dry_run:
                price_list_doc.delete()
            print(f"{'Would have deleted' if dry_run else 'Deleted'} Price List '{dpl['name']}'.")
            counter += 1
        except Exception as e:
            print(f"Got the following exception when trying to delete Price List '{dpl['name']}': {e}")
    print(f"\n{'Would have deleted' if dry_run else 'Deleted'} {counter} Price Lists.")


def delete_redundant_staggered_prices(pricelists, item_code_length=5, dry_run=True):
    """
    Takes a list of Price Lists. For each Price List:
    1) Call function clean_price_list
    2) Find Item Prices with the same Item Code and rate
    3) For each group of Item Prices with the same Price List, Item Code and rate:
       Delete all Item Prices except the one with the smallest minimum quantity.

    bench execute microsynth.microsynth.pricing.delete_redundant_staggered_prices --kwargs "{'pricelists': ['Projects CHF', 'Projects EUR', 'Projects USD'], 'item_code_length': 5, 'dry_run': True}"
    """
    from microsynth.microsynth.report.pricing_configurator.pricing_configurator import clean_price_list
    print(f"decision;item_price_id;price_list;item_code;rate;min_qty")
    for pl in pricelists:
        clean_price_list(pl, None)
        sql_query = f"""
            SELECT
                CONCAT(`item_code`, ":", `price_list`, ":", `price_list_rate`) AS `key`,
                `item_code`,
                `price_list`,
                `price_list_rate`,
                GROUP_CONCAT(`min_qty`) AS `minimum_quantities`,
                GROUP_CONCAT(`name`) AS `item_price_names`
            FROM `tabItem Price`
            WHERE `price_list` = '{pl}'
            GROUP BY `key`
            HAVING COUNT(`name`) > 1;
            """
        code_rate_duplicates = frappe.db.sql(sql_query, as_dict=True)
        for group in code_rate_duplicates:
            if len(group['item_code']) != item_code_length:
                continue
            sql_query = f"""
            SELECT `name`,
                `item_code`,
                `price_list`,
                `price_list_rate`,
                `min_qty`
            FROM `tabItem Price`
            WHERE `price_list` = '{pl}'
                AND `item_code` = '{group['item_code']}'
                AND `price_list_rate` = {group['price_list_rate']}
            ORDER BY `min_qty` ASC;
            """
            ordered_duplicates = frappe.db.sql(sql_query, as_dict=True)
            if len(ordered_duplicates) > 0:
                item_price_to_keep = ordered_duplicates[0]
                #print(f"Going to keep Item Price {item_price_to_keep['name']} from Price List {item_price_to_keep['price_list']} with Item Code {item_price_to_keep['item_code']}, rate {item_price_to_keep['price_list_rate']} and minimum quantity {item_price_to_keep['min_qty']}.")
                print(f"keep;{item_price_to_keep['name']};{item_price_to_keep['price_list']};{item_price_to_keep['item_code']};{item_price_to_keep['price_list_rate']};{item_price_to_keep['min_qty']}")
            else:
                print(f"This should not happen: {group=} Going to continue")
                continue
            for item_price in ordered_duplicates:
                if item_price['name'] == item_price_to_keep['name']:
                    continue
                item_price_doc = frappe.get_doc("Item Price", item_price['name'])
                #base_string = f"Item Price {item_price_doc.name} from Price List {item_price_doc.price_list} with Item Code {item_price_doc.item_code}, rate {item_price_doc.price_list_rate} and minimum quantity {item_price_doc.min_qty}"
                if not dry_run:
                    item_price_doc.delete()
                #     print(f"Deleted {base_string}.")
                # else:
                #     print(f"Would have deleted {base_string}.")
                print(f"delete;{item_price_doc.name};{item_price_doc.price_list};{item_price_doc.item_code};{item_price_doc.price_list_rate};{item_price_doc.min_qty}")


def delete_item_prices(item_codes, price_lists_to_exclude, log_file_path, dry_run=True, verbose=False):
    """
    Delete all Item Prices from all Price Lists except price_lists_to_exclude.

    bench execute microsynth.microsynth.pricing.delete_item_prices --kwargs "{'item_codes': ['30000'], 'price_lists_to_exclude': ['Projects CHF', 'Projects EUR', 'Projects USD', 'Horizon Projects'], 'log_file_path': '/home/libracore/Desktop/2024-12-18_deleted_Item_prices.txt', 'dry_run': True, 'verbose': False}"
    """
    total_to_reach = len(frappe.get_all("Item Price", filters=[['item_code', 'IN', item_codes], ['price_list', 'NOT IN', price_lists_to_exclude]], fields=['name']))
    total_counter = 0
    with open(log_file_path, 'w') as outfile:
        for item_code in item_codes:
            # if frappe.get_value("Item", item_code, "disabled"):
            #     print(f"##### Item {item_code} is disabled. Going to continue with the next Item Code.")
            item_prices_to_delete = frappe.get_all("Item Price", filters=[['item_code', '=', item_code], ['price_list', 'NOT IN', price_lists_to_exclude]], fields=['name', 'price_list', 'item_code'])
            for item_price_to_delete in item_prices_to_delete:
                doc = frappe.get_doc("Item Price", item_price_to_delete['name'])
                base_string = f"Item Price {doc.name} from Price List {doc.price_list} for Item {doc.item_code} with min_qty {doc.min_qty} and rate {doc.price_list_rate}. ({(100 * total_counter / total_to_reach):.2f} %)"
                if dry_run:
                    if verbose:
                        print(f"Would delete {base_string}")
                else:
                    try:
                        doc.delete()
                    except Exception as err:
                        print(f"### Unable to delete {base_string}: {err}")
                    else:
                        if verbose:
                            print(f"Deleted {base_string}")
                outfile.write(f"{doc.as_dict()}\n")
                total_counter += 1
            if not dry_run:
                frappe.db.commit()
        total_counter_formatted = f"{total_counter:,}".replace(",", "'")
        print(f"{'Would have deleted' if dry_run else 'Deleted'} {total_counter_formatted} Item Prices in total.")


def delete_item_prices(item_price_names, blacklist_price_lists=None, item_code=None, min_qty=None, dry_run=False):
    """
    Delete Item Prices by their names.
    Optionally check that the Item Code and/or the Minimum Quantity match.
    If blacklist_price_lists is given, do not delete Item Prices that are on one of the blacklisted Price Lists.

    bench execute microsynth.microsynth.pricing.delete_item_prices --kwargs "{'item_price_names': ['b7c71209f3', '5cc7ecca51'], 'blacklist_price_lists': ['Contract Research Prices CHF', 'Contract Research Prices EUR', 'Contract Research Prices USD'], 'item_code': '30102', 'min_qty': 380, 'dry_run': True}"
    """
    total_count = len(item_price_names)
    print(f"Going to process {total_count} Item Prices ...")
    for i, item_price_name in enumerate(item_price_names):
        try:
            item_price = frappe.get_doc("Item Price", item_price_name)
        except Exception as e:
            print(f"Unable to load Item Price {item_price_name}: {e}. Going to continue.")
            continue
        if blacklist_price_lists and item_price.price_list in blacklist_price_lists:
            print(f"Item Price {item_price_name} is on the blacklisted Price List {item_price.price_list}. Going to skip.")
            continue
        if item_code and item_price.item_code != item_code:
            print(f"Item Price {item_price_name} has Item Code {item_price.item_code} which does not match the expected Item Code {item_code}. Going to skip.")
            continue
        if min_qty and item_price.min_qty != min_qty:
            print(f"Item Price {item_price_name} has Minimum Quantity {item_price.min_qty} which does not match the expected Minimum Quantity {min_qty}. Going to skip.")
            continue
        details = f"Item Price {item_price.name} (Price List '{item_price.price_list}', Item Code {item_price.item_code}, Minimum Qty {item_price.min_qty}, Rate {item_price.price_list_rate} {item_price.currency})"
        if not dry_run:
            try:
                item_price.delete()
            except Exception as e:
                print(f"Unable to delete {details}: {e}. Going to continue.")
                continue
        print(f"{i+1}/{total_count}: {'Would delete' if dry_run else 'Deleted'} {details}.")


def copy_prices_from_projects_to_reference(item_codes, dry_run=True, verbose=False):
    """
    Takes a list of Item Codes and copies the corresponding Item Prices from the Projects to the respective reference Price List.

    bench execute microsynth.microsynth.pricing.copy_prices_from_projects_to_reference --kwargs "{'item_codes': ['20005','20006','20007','20011','20012','20013','20014','20015','20040','20041','20042','20043','20044','30000','30013','30014','30043','30044','30075','30076','30080','30081','30082','30083','30085','30087','30088','30094','30098','30099','30105','30106','30107','30119','30120','30138','30303','30304','30340','30341','30342','30500','30505','30510','30515','30520','30525','30530','30535','30550','30555','30560','30565','30570','30575','30605','30610','30615','30620','30625','30650','30655','30660','30665','30700','30705','30707','30710','30715','30720','30750','30800','30810','30850','31000','31010','31020','31030'], 'dry_run': True, 'verbose': False}"
    """
    counter = {'CHF': 0, 'EUR': 0, 'USD': 0}
    for i, item_code in enumerate(item_codes):
        print(f"[{i}/{len(item_codes)}] Processing Item {item_code} ...")
        # check if Item is enabled
        if frappe.get_value("Item", item_code, "disabled"):
            print(f"Item {item_code} is disabled. Going to skip.")
            continue
        for currency in ['CHF', 'EUR', 'USD']:
            projects_price_list_name = 'Projects ' + currency
            reference_price_list_name = _reference_price_list_name(currency)
            item_prices = frappe.db.get_all("Item Price",
                                            filters=[['price_list', '=', projects_price_list_name], ['item_code', '=', item_code]],
                                            fields=['name', 'price_list_rate', 'min_qty', 'currency'])
            if len(item_prices) == 0:
                print(f"There is no Item Price for Item {item_code} on Price List {projects_price_list_name}.")
                continue
            for item_price in item_prices:
                if currency != item_price['currency']:
                    print(f"Currency mismatch for Item Price {item_price['name']}")
                    continue
                # check if Item Price already exist
                existing_item_prices = frappe.db.get_all("Item Price",
                                            filters=[['price_list', '=', reference_price_list_name], ['item_code', '=', item_code], ['min_qty', '=', item_price['min_qty']]],
                                            fields=['name', 'price_list_rate', 'min_qty', 'currency'])
                if len(existing_item_prices) > 0:
                    part = f"is already one Item Price" if len(existing_item_prices) == 1 else f"are already {len(existing_item_prices)} Item Prices"
                    print(f"There {part} on {reference_price_list_name} for Item {item_code} with Minimum Qty {item_price['min_qty']}. Going to skip Item {item_code}.")
                    continue
                # create new reference price
                new_item_price = frappe.get_doc({
                    'doctype': "Item Price",
                    'item_code': item_code,
                    'min_qty': item_price['min_qty'],
                    'price_list': reference_price_list_name,
                    'buying': 0,
                    'selling': 1,
                    'currency': item_price['currency'],
                    'price_list_rate': item_price['price_list_rate']
                })
                counter[currency] += 1
                if not dry_run:
                    new_item_price.insert()
                if verbose:
                    print(f"{'Would create' if dry_run else 'Created'} Item Price for Item Code {new_item_price.item_code} with minimum quantity {new_item_price.min_qty} and a rate of {new_item_price.price_list_rate} {new_item_price.currency} on the reference Price List {reference_price_list_name}. {counter=}")
        if not dry_run:
            frappe.db.commit()
    print(f"{'Would create' if dry_run else 'Created'} {counter} new Item Prices on the reference Price Lists.")


def max_percentage_diff(a, b):
    if a == b:
        return 0
    try:
        a_to_b = (abs(a - b) / b) * 100.0
        b_to_a = (abs(b - a) / a) * 100.0
        return max(a_to_b, b_to_a)  # make it symmetrical
    except ZeroDivisionError:
        return float('inf')


def group_price_lists(reference_price_list, tolerance_percentage=2.5, verbose_level=3):
    """
    Search for similar Price Lists that refer to the given reference Price List.

    Verbose levels (higher levels include all smaller levels except level 0):
    0: Hide all prints
    1: Print final groups
    2: Print Price List name that is currently checked
    3: Print groups for the recently checked Price List
    4: Print the first reason found why two Price Lists are not similar except missing Items
    5: Print Items for which there is no Item Price with the same minimim qty on both Price Lists compared

    Note: Our similarity here is not transitive: Example: Let tolerance_percentage = 3.0 and A, B and C Price Lists.
    If the rates of B are 2 % higher than the rates of A and the rates of C are 2 % higher than the rates of B,
    then A and B are similar and B and C are similar, but A and C are NOT similar. A Price List (here B) can therefore occur in more than one group.

    bench execute microsynth.microsynth.pricing.group_price_lists --kwargs "{'reference_price_list': 'Sales Prices CHF', 'tolerance_percentage': 2.0, 'verbose_level': 3}"
    """
    price_lists = frappe.db.get_all("Price List", filters={'enabled': 1, 'reference_price_list': reference_price_list}, fields=['name', 'general_discount'])
    groups = []
    my_fields = ['name', 'price_list', 'item_code', 'item_name', 'min_qty', 'price_list_rate', 'currency']
    already_checked = {}
    for i, base_price_list in enumerate(price_lists):
        if verbose_level > 1:
            print(f"Checking Price List '{base_price_list['name']}' ({i+1}/{len(price_lists)}) ...")
        group = [base_price_list['name']]
        already_checked[base_price_list['name']] = [base_price_list['name']]
        base_item_prices = frappe.db.get_all("Item Price", filters={'price_list': base_price_list['name']}, fields=my_fields)
        for price_list in price_lists:
            # avoid to compare a pair of Price Lists more than once
            if price_list['name'] in already_checked[base_price_list['name']]:
                continue
            already_checked[base_price_list['name']].append(price_list['name'])
            if price_list['name'] in already_checked and base_price_list['name'] in already_checked[price_list['name']]:
                continue
            if price_list['name'] in already_checked:
                already_checked[price_list['name']].append(base_price_list['name'])
            else:
                already_checked[price_list['name']] = [base_price_list['name']]
            # skip Price List if General Discount differs
            if abs(base_price_list['general_discount'] - price_list['general_discount']) > tolerance_percentage:
                if verbose_level > 3:
                    print(f"General Discount mismatch: {base_price_list['general_discount']} for '{base_price_list['name']}' vs {price_list['general_discount']} for '{price_list['name']}'")
                continue
            item_prices = frappe.db.get_all("Item Price", filters={'price_list': price_list['name']}, fields=my_fields)
            list_mismatch = False
            for bip in base_item_prices:
                rate_mismatch = False
                rate_match = False
                for ip in item_prices:
                    if bip['item_code'] == ip['item_code'] and bip['min_qty'] == ip['min_qty']:
                        # matching item -> compare rates
                        max_percentage_difference = max_percentage_diff(bip['price_list_rate'], ip['price_list_rate'])
                        if max_percentage_difference > tolerance_percentage:
                            # mismatching rates -> Price Lists differ
                            rate_mismatch = True
                            if verbose_level > 3:
                                print(f"Rate mismatch: Item {bip['item_code']}: {bip['item_name']} with Minimum Qty {bip['min_qty']} on Price List '{base_price_list['name']}' = {bip['price_list_rate']} {bip['currency']} differs by {max_percentage_difference:.2f} % from {ip['price_list_rate']} {ip['currency']} of Item {ip['item_code']}: {ip['item_name']} with Minimum Qty {ip['min_qty']} on Price List '{price_list['name']}'")
                        else:
                            rate_match = True
                        break
                if rate_mismatch:
                    list_mismatch = True
                    break
                elif rate_match:
                    continue
                else:
                    list_mismatch = True
                    if verbose_level > 4:
                        print(f"It seems that Item {bip['item_code']}: {bip['item_name']} with minimum quantity {bip['min_qty']} from Price List '{base_price_list['name']}' does not occur on Price List '{price_list['name']}'.")
                    break
            if list_mismatch:
                continue
            group.append(price_list['name'])
        if len(group) > 1:
            if verbose_level > 2:
                print(group)
            groups.append(group)

    if verbose_level > 0:
        print(f"\nThe rates of all Item Prices on the following Price Lists differ by less than {tolerance_percentage} %:")
        already_processed_pairs = set()
        for group in groups:
            if len(group) == 2 and frozenset(group) in already_processed_pairs:  # use sets to get rid of the order of elements
                # a frozenset is a build-in type, immutable and therefore hashable
                continue  # since the function max_percentage_diff makes our similarity symmetrical (A=B -> B=A), do not list a pair twice
            for i, pl in enumerate(group):
                all_sales_managers = frappe.db.get_all("Customer", filters={'disabled': 0, 'default_price_list': pl}, fields=['account_manager'])
                sales_manager_set = set([sm['account_manager'] for sm in all_sales_managers])
                if i == 0:
                    base_str = f"The rates of Item Prices on the following Price List(s) differ by less than {tolerance_percentage} % from the rates on Price List '{pl}'"
                    if len(sales_manager_set) > 0:
                        print(f"{base_str} (used by enabled Customer(s) of {', '.join(sales_manager_set)}):")
                    else:
                        print(f"{base_str} (used by no enabled Customer):")
                else:
                    if len(sales_manager_set) > 0:
                        print(f"Price List '{pl}' (used by enabled Customer(s) of {', '.join(sales_manager_set)})")
                    else:
                        print(f"Price List '{pl}' (used by no enabled Customer)")
            print("")
            if len(group) == 2:
                already_processed_pairs.add(frozenset([group[0], group[1]]))
    return groups


def group_all_price_lists():
    """
    bench execute microsynth.microsynth.pricing.group_all_price_lists
    """
    reference_price_lists = frappe.db.get_all("Price List", filters={'enabled': 1, 'reference_price_list': ''}, fields=['name'])
    for ref_pl in reference_price_lists:
        print(f"\nProcessing Price Lists referring to the reference Price List '{ref_pl['name']}' ...\n")
        group_price_lists(ref_pl['name'], verbose_level=1)


def percentage_discount(ref_rate, cust_rate):
    if ref_rate == cust_rate:
        return 0
    elif ref_rate == 0:
        return float('inf')
    return (ref_rate - cust_rate) / ref_rate * 100


def output_discounts(reference_price_list, min_discount=80, max_discount=100):
    """
    List all rate differences from min_discount to max_discount to the given reference_price_list with matching Item code and matching Minimum Qty.

    bench execute microsynth.microsynth.pricing.output_discounts --kwargs "{'reference_price_list': 'Sales Prices SEK', 'min_discount': 60, 'max_discount': 100}"
    """
    my_fields = ['name', 'price_list', 'item_code', 'item_name', 'min_qty', 'price_list_rate', 'currency']
    reference_item_prices = frappe.db.get_all("Item Price", filters={'price_list': reference_price_list}, fields=my_fields)
    price_lists = frappe.db.get_all("Price List", filters={'enabled': 1, 'reference_price_list': reference_price_list}, fields=['name'])
    print("Item Code;Item Name;Minimum Qty;Price List A;Rate A;Price List B;Rate B;Discount in %")
    for price_list in price_lists:
        if price_list['name'] == "Microsynth AG":  # skip the internal Price List
            continue
        item_prices = frappe.db.get_all("Item Price", filters={'price_list': price_list['name']}, fields=my_fields)
        for rip in reference_item_prices:
            for ip in item_prices:
                if rip['item_code'] == ip['item_code'] and rip['min_qty'] == ip['min_qty']:
                    # matching item -> compare rates
                    discount = percentage_discount(rip['price_list_rate'], ip['price_list_rate'])
                    if min_discount <= discount <= max_discount:
                        print(f"{rip['item_code']};{rip['item_name']};{rip['min_qty']};{reference_price_list};{rip['price_list_rate']} {rip['currency']};{price_list['name']};{ip['price_list_rate']} {ip['currency']};{discount:.2f}")
                    break


def _get_valid_item_prices_for_price_list(price_list_name):
    """
    Return the currently valid Item Prices of one Price List as a dict keyed by
    (item_code, min_qty). If multiple currently valid rows exist for the same key,
    the newest row in the sorted result wins.
    """
    rows = frappe.db.sql(
        """
        SELECT
            `tabItem Price`.`name` AS `item_price_name`,
            `tabItem Price`.`item_code`,
            `tabItem Price`.`item_name`,
            `tabItem Price`.`min_qty`,
            `tabItem Price`.`currency`,
            `tabItem Price`.`price_list_rate`,
            `tabItem Price`.`valid_from`,
            `tabItem Price`.`modified`,
            `tabItem Price`.`creation`
        FROM `tabItem Price`
        JOIN `tabItem`
            ON `tabItem`.`item_code` = `tabItem Price`.`item_code`
        WHERE `tabItem Price`.`price_list` = %s
          AND `tabItem`.`disabled` = 0
          AND (`tabItem Price`.`valid_from` IS NULL OR `tabItem Price`.`valid_from` <= CURDATE())
          AND (`tabItem Price`.`valid_upto` IS NULL OR `tabItem Price`.`valid_upto` >= CURDATE())
        ORDER BY
            `tabItem Price`.`item_code` ASC,
            `tabItem Price`.`min_qty` ASC,
            `tabItem Price`.`valid_from` ASC,
            `tabItem Price`.`modified` ASC,
            `tabItem Price`.`creation` ASC,
            `tabItem Price`.`name` ASC
        """,
        (price_list_name,),
        as_dict=True,
    )

    item_prices = {}
    for row in rows:
        item_prices[(row['item_code'], row['min_qty'])] = row
    return item_prices


def _get_enabled_customer_sales_managers_by_price_list(price_lists):
    """
    Return a mapping of Price List name to a comma-separated string of unique Sales Managers
    of enabled Customers using that Price List as default.
    """
    if not price_lists:
        return {}

    rows = frappe.db.sql(
        """
        SELECT
            `tabCustomer`.`default_price_list`,
            `tabCustomer`.`account_manager`
        FROM `tabCustomer`
                WHERE `tabCustomer`.`disabled` = 0
                    AND IFNULL(`tabCustomer`.`default_price_list`, '') != ''
                    AND `tabCustomer`.`default_price_list` IN %(price_lists)s
                    AND IFNULL(`tabCustomer`.`account_manager`, '') != ''
                ORDER BY `tabCustomer`.`default_price_list` ASC, `tabCustomer`.`account_manager` ASC
        """,
        {'price_lists': tuple(price_lists)},
        as_dict=True,
    )

    sales_managers_by_price_list = {price_list: set() for price_list in price_lists}
    for row in rows:
        sales_managers_by_price_list[row['default_price_list']].add(row['account_manager'])

    return {
        price_list: ', '.join(sorted(sales_managers))
        for price_list, sales_managers in sales_managers_by_price_list.items()
    }


def export_item_prices_higher_than_reference_to_csv(output_file_path, verbose=True):
    """
    Export all currently valid Item Prices on enabled Price Lists whose rate is higher than
    the matching rate on their reference Price List into a single CSV file.

    The export iterates over enabled Price Lists and caches each reference Price List only once.
    Matching is done on the exact tuple (reference_price_list, item_code, min_qty).

    bench execute microsynth.microsynth.pricing.export_item_prices_higher_than_reference_to_csv --kwargs "{'output_file_path': '/mnt/erp_share/price_list_rates_above_reference.csv', 'verbose': True}"
    """
    start_ts = datetime.now()
    total_rows = 0
    processed_price_lists = 0

    enabled_price_lists = frappe.get_all(
        "Price List",
        filters={"enabled": 1},
        fields=["name", "reference_price_list"],
        order_by="reference_price_list asc, name asc"
    )

    price_lists_by_reference = {}
    for price_list in enabled_price_lists:
        reference_price_list = price_list.get('reference_price_list')
        if not reference_price_list:
            continue
        if reference_price_list not in price_lists_by_reference:
            price_lists_by_reference[reference_price_list] = []
        price_lists_by_reference[reference_price_list].append(price_list['name'])

    total_price_lists_to_process = sum(len(price_lists) for price_lists in price_lists_by_reference.values())
    sales_managers_by_price_list = _get_enabled_customer_sales_managers_by_price_list(
        [price_list['name'] for price_list in enabled_price_lists if price_list.get('reference_price_list')]
    )

    with open(output_file_path, mode='w', newline='', encoding='utf-8-sig') as csv_file:
        writer = csv.writer(csv_file, delimiter=';', lineterminator='\n')
        writer.writerow([
            'item_price_name',
            'price_list',
            'reference_price_list',
            'item_code',
            'item_name',
            'min_qty',
            'current_rate',
            'reference_item_price_name',
            'currency',
            'reference_currency',
            'reference_rate',
            'rate_difference',
            'sales_managers'
        ])

        for reference_price_list, price_lists in price_lists_by_reference.items():
            reference_prices = _get_valid_item_prices_for_price_list(reference_price_list)
            if verbose:
                print(
                    f"Loaded {len(reference_prices)} current reference prices from '{reference_price_list}' "
                    f"for {len(price_lists)} Price Lists."
                )

            for price_list_name in price_lists:
                current_prices = _get_valid_item_prices_for_price_list(price_list_name)
                sales_managers = sales_managers_by_price_list.get(price_list_name, '')
                rows_to_write = []

                for key, current_price in current_prices.items():
                    reference_price = reference_prices.get(key)
                    if not reference_price:
                        continue
                    if current_price['price_list_rate'] <= reference_price['price_list_rate']:
                        continue

                    rows_to_write.append([
                        current_price['item_price_name'],
                        price_list_name,
                        reference_price_list,
                        current_price['item_code'],
                        current_price['item_name'],
                        current_price['min_qty'],
                        current_price['price_list_rate'],
                        current_price['currency'],
                        reference_price['item_price_name'],
                        reference_price['currency'],
                        reference_price['price_list_rate'],
                        reference_price['price_list_rate'] - current_price['price_list_rate'],
                        sales_managers
                    ])

                if rows_to_write:
                    writer.writerows(rows_to_write)
                    total_rows += len(rows_to_write)
                    rows_to_write = []

                processed_price_lists += 1
                if verbose:
                    print(
                        f"Processed Price List {processed_price_lists}/{total_price_lists_to_process}: '{price_list_name}'. "
                        f"{total_rows} rows written so far."
                    )

    elapsed_time = timedelta(seconds=(datetime.now() - start_ts).total_seconds())
    print(f"Wrote {total_rows} rows to '{output_file_path}' in {elapsed_time} hh:mm:ss.")


def disable_unused_price_lists(dry_run=True):
    """
    Disable all enabled Price Lists that are not the default Price List of any enabled Customer,
    that have a Reference Price List (are not Reference Price Lists themselve) and that have not 'Projects' in their name.

    bench execute microsynth.microsynth.pricing.disable_unused_price_lists --kwargs "{'dry_run': True}"
    """
    pl_counter = 0
    item_price_counter = 0
    price_lists = frappe.db.get_all("Price List", filters={'enabled': 1}, fields=['name', 'modified_by', 'modified', 'reference_price_list'])
    print(f"The following enabled Price Lists are not the default Price List of any enabled Customer:")
    for pl in price_lists:
        if (not pl['reference_price_list']) or ('Projects' in pl['name']) or ('Standard' in pl['name']):  # or (not 'Pricelist' in pl['name']) or (pl['modified_by'] != 'Administrator'):
            continue
        enabled_customers = frappe.db.get_all("Customer", filters={'default_price_list': pl['name'], 'disabled': 0}, fields=['name'])
        if len(enabled_customers) == 0:
            item_prices = frappe.db.get_all("Item Price", filters={'price_list': pl['name']}, fields=['name'])
            item_price_counter += len(item_prices)
            if not dry_run:
                price_list = frappe.get_doc("Price List", pl['name'])
                price_list.enabled = 0
                price_list.save()
            print(f"{'Disabled ' if not dry_run else ''}{pl['name']} last modified by {pl['modified_by']} on {pl['modified']}")
            pl_counter += 1
    print(f"Found {pl_counter} enabled Price Lists that are not the default Price List of any enabled Customer containing {item_price_counter} Item Prices in total.")


def compare_ref_to_project():
    """
    List Item Prices that are on a reference Price List but not on the corresponding Projects Price List.

    bench execute microsynth.microsynth.pricing.compare_ref_to_project
    """
    my_fields = ['name', 'price_list', 'item_code', 'item_name', 'min_qty']
    for currency in ['CHF', 'EUR', 'USD']:
        reference_prices = frappe.db.get_all("Item Price", filters={'price_list': _reference_price_list_name(currency)}, fields=my_fields)
        project_prices = frappe.db.get_all("Item Price", filters={'price_list': f"Projects {currency}"}, fields=my_fields)
        for ref_price in reference_prices:
            # ignore Item Prices of disabled Items
            if frappe.get_value("Item", ref_price['item_code'], 'disabled'):
                continue
            found = False
            for project_price in project_prices:
                if project_price['item_code'] == ref_price['item_code'] and project_price['min_qty'] == ref_price['min_qty']:
                    found = True
                    break
            if found:
                continue
            else:
                print(f"Item {ref_price['item_code']}: {ref_price['item_name']} with minimum Qty {ref_price['min_qty']} is on {_reference_price_list_name(currency)} but not on Projects {currency}.")


@frappe.whitelist()
def is_price_list_used(customer, price_list):
    """
    Check if the given Price List is the Default Price List of any enabled Customer except the given customer.

    bench execute microsynth.microsynth.pricing.is_price_list_used
    """
    enabled_customers = frappe.db.get_all("Customer", filters=[['default_price_list', '=', price_list], ['disabled', '=', 0], ['name', '!=', customer]], fields=['name'])
    return len(enabled_customers) > 0


@frappe.whitelist()
def disable_price_list(price_list):
    price_list_doc = frappe.get_doc("Price List", price_list)
    price_list_doc.enabled = 0
    price_list_doc.save()


old_reference_rates = {
    '6200': {
        'CHF':  69.00,
        'EUR':  57.50,
        'SEK': 603.75,
        'USD':  69.00
    },
    '6202': {
        'CHF': 218.75,
        'EUR': 182.31,
        'SEK':1914.26,
        'USD': 218.75
    },
    '6210': {
        'CHF':  86.25,
        'EUR':  71.88,
        'SEK': 754.74,
        'USD':  86.25
    },
    '6211': {
        'CHF': 181.25,
        'EUR': 151.06,
        'SEK':1586.13,
        'USD': 181.25
    },
    '6212': {
        'CHF': 275.00,
        'EUR': 229.19,
        'SEK':2406.50,
        'USD': 275.00
    }
}

def find_price_lists_differing_from_reference(items):
    """
    bench execute microsynth.microsynth.pricing.find_price_lists_differing_from_reference --kwargs "{'items': ['6200', '6202', '6210', '6211', '6212']}"
    """
    # TODO: Generalize by deleting the old reference rates
    affected_price_lists = dict()
    affected_sales_managers = set()
    for item in items:
        if not item in old_reference_rates:
            print(f"Old reference rates for Item {item} are unknown, going to skip.")
            continue
        for currency in ['USD', 'SEK', 'EUR', 'CHF']:
            if not currency in old_reference_rates[item]:
                print(f"Got no old reference rates for Item {item} and currency {currency}, going to skip.")
                continue
            old_reference_rate = old_reference_rates[item][currency]
            reference_price_list = _reference_price_list_name(currency)
            reference_rate = get_rate_or_none(item, reference_price_list, 1)
            if not reference_rate:
                print(f"Got no reference rate for Item {item} with min_qty 1 on reference Price List '{reference_price_list}', going to skip.")
                continue
            sql_query = f"""
                SELECT
                    `tabItem Price`.`name`,
                    `tabItem Price`.`item_code`,
                    `tabItem`.`item_group`,
                    `tabItem`.`stock_uom` AS `uom`,
                    `tabItem Price`.`item_name`,
                    `tabItem Price`.`min_qty`,
                    `tabItem Price`.`price_list_rate` AS `rate`,
                    `tabItem Price`.`currency`,
                    `tabItem Price`.`price_list`,
                    `tabCustomer`.`name` AS `customer_id`,
                    `tabCustomer`.`customer_name` AS `customer_name`,
                    `tabCustomer`.`account_manager` AS `account_manager`
                FROM `tabItem Price`
                LEFT JOIN `tabItem` ON `tabItem`.`item_code` = `tabItem Price`.`item_code`
                LEFT JOIN `tabCustomer` ON `tabCustomer`.`default_price_list` = `tabItem Price`.`price_list`
                WHERE `tabItem Price`.`reference_price_list` = "{reference_price_list}"
                    AND `tabItem Price`.`price_list_rate` != {reference_rate}
                    AND `tabItem Price`.`price_list_rate` != {old_reference_rate}
                    AND `tabItem Price`.`item_code` = "{item}"
                    AND `tabItem Price`.`currency` = "{currency}"
                    AND `tabItem`.`disabled` = 0
                    AND (`tabItem Price`.`valid_from` IS NULL OR `tabItem Price`.`valid_from` <= CURDATE())
                    AND (`tabItem Price`.`valid_upto` IS NULL OR `tabItem Price`.`valid_upto` >= CURDATE())
                    AND `tabCustomer`.`disabled` = 0
                ORDER BY `tabItem Price`.`price_list`;
                """
            data = frappe.db.sql(sql_query, as_dict=True)
            for d in data:
                if not d['price_list'] in affected_price_lists:
                    affected_price_lists[d['price_list']] = set()
                affected_price_lists[d['price_list']].add(d['account_manager'] or f"Customer '{d['customer_id']}' without a Sales Manager")
                affected_sales_managers.add(d['account_manager'] or f"Customer '{d['customer_id']}' without a Sales Manager")
    price_list_counter = 0
    print("\nprice_list;sales_managers")
    for price_list, sales_managers in affected_price_lists.items():
        print(f"{price_list};{','.join(sm for sm in sales_managers)}")
        price_list_counter += 1
    print(f"\n{price_list_counter=}")
    print(f"\nAffected Sales Managers: {'; '.join(sales_manager for sales_manager in affected_sales_managers)}")


def change_customer_prices(items, dry_run=True, verbose=True, price_lists_to_change_anyway=None):
    """
    Change Item Prices of the given Items on Customer Price Lists if their rate matches the old reference rate and differs from the current reference rate.

    bench execute microsynth.microsynth.pricing.change_customer_prices --kwargs "{'items': ['6200', '6202', '6210', '6211', '6212'], 'dry_run': True, 'verbose': False, 'price_lists_to_change_anyway': ['Ch_1234']}"
    """
    counter = 0
    standing_quotation_items = frappe.db.sql("""
        SELECT DISTINCT sq.price_list, sqi.item_code
        FROM `tabStanding Quotation` sq
        JOIN `tabStanding Quotation Item` sqi ON sqi.parent = sq.name
        WHERE sq.docstatus = 1
    """, as_dict=True)
    sq_map = {(d.price_list, d.item_code) for d in standing_quotation_items}

    for item in items:
        if not item in old_reference_rates:
            print(f"Old reference rates for Item {item} are unknown, going to skip.")
            continue
        for currency in ['USD', 'SEK', 'EUR', 'CHF']:
            if not currency in old_reference_rates[item]:
                print(f"Got no old reference rates for Item {item} and currency {currency}, going to skip.")
                continue
            old_reference_rate = old_reference_rates[item][currency]
            reference_price_list = _reference_price_list_name(currency)
            reference_rate = get_rate_or_none(item, reference_price_list, 1)
            if reference_rate is None:
                print(f"Got no reference rate for Item {item} with min_qty 1 on reference Price List '{reference_price_list}', going to skip.")
                continue
            sql_query = """
                SELECT
                    `tabItem Price`.`name`,
                    `tabItem Price`.`item_code`,
                    `tabItem Price`.`item_name`,
                    `tabItem Price`.`min_qty`,
                    `tabItem Price`.`price_list_rate` AS `rate`,
                    `tabItem Price`.`currency`,
                    `tabItem Price`.`price_list`
                FROM `tabItem Price`
                JOIN `tabItem` ON `tabItem`.`item_code` = `tabItem Price`.`item_code`
                JOIN `tabPrice List` ON `tabPrice List`.`name` = `tabItem Price`.`price_list`
                WHERE `tabItem Price`.`price_list_rate` != %s
                    AND ABS(`tabItem Price`.`price_list_rate` - %s) < %s
                    AND `tabItem Price`.`item_code` = %s
                    AND `tabItem Price`.`currency` = %s
                    AND `tabItem`.`disabled` = 0
                    AND `tabPrice List`.`enabled` = 1
                    AND `tabPrice List`.`reference_price_list` = %s
            """
            data = frappe.db.sql(
                sql_query,
                (reference_rate, old_reference_rate, item, currency, reference_price_list, PRICE_EPSILON),
                as_dict=True
            )
            for d in data:
                # check if there is a submitted Standing Quotation
                if (d['price_list'], item) in sq_map and (d['price_list'] not in price_lists_to_change_anyway):
                    print(f"There is a Standing Quotation Item with Item Code {item} for Price List '{d['price_list']}'. Not going to change the rate of Item Price {d['name']} from {d['rate']} {currency} to {reference_rate} {currency}.")
                    continue
                # no Standing Quotation -> change rate
                item_price_doc = frappe.get_doc("Item Price", d['name'])
                if item_price_doc.min_qty != 1:
                    print(f"Unable to change rate of Item Price {d['name']} on Price List {d['price_list']} because it has min_qty {item_price_doc.min_qty}.")
                    continue
                if not dry_run:
                    item_price_doc.price_list_rate = reference_rate
                    item_price_doc.save()
                counter += 1
                if verbose:
                    print(f"{'Would have changed' if dry_run else 'Changed'} rate of Item Price {d['name']} on Price List {d['price_list']} from {d['rate']} {currency} to {reference_rate} {currency}.")

    print(f"\nSuccessfully changed {counter} Item Price rates.")


def correct_reference_price_list_of_item_prices(dry_run=True, verbose=True):
    """
    Search all Item Prices whose field reference_price_list does not match
    the field reference_price_list on the Price List entered in Item.price_list.

    If verbose, print the differences.
    If not dry_run, update Item Price.reference_price_list accordingly.

    bench execute microsynth.microsynth.pricing.correct_reference_price_list_of_item_prices --kwargs "{'dry_run': True, 'verbose': True}"
    """
    print(f"Searching mismatches ...")
    mismatches = frappe.db.sql(
        """
        SELECT
            `tabItem Price`.`name`,
            `tabItem Price`.`price_list`,
            `tabItem Price`.`reference_price_list`,
            `tabPrice List`.`reference_price_list`
                AS `price_list_reference_price_list`
        FROM
            `tabItem Price`
        INNER JOIN
            `tabPrice List`
            ON `tabPrice List`.`name` = `tabItem Price`.`price_list`
        WHERE
            COALESCE(`tabItem Price`.`reference_price_list`, '')
            !=
            COALESCE(`tabPrice List`.`reference_price_list`, '')
        """,
        as_dict=True,
    )
    if not mismatches:
        print("No mismatched Item Prices found.")
        return 0

    print(f"Found {len(mismatches)} mismatches.")

    processed = 0

    for row in mismatches:
        if verbose:  # or REFERENCE_PRICE_LIST_PREFIX in row.price_list:
            print(
                f"[Item Price: {row.name}] "
                f"price_list={row.price_list} | "
                f"reference_price_list: "
                f"{row.reference_price_list!r} -> "
                f"{row.price_list_reference_price_list!r}"
            )
        if dry_run:
            processed += 1
            continue

        item_price_doc = frappe.get_doc("Item Price", row.name)

        # Defensive re-check in case data changed since query
        if item_price_doc.reference_price_list == row.price_list_reference_price_list:
            continue

        item_price_doc.reference_price_list = row.price_list_reference_price_list
        item_price_doc.save()
        processed += 1

    mode = "DRY RUN" if dry_run else "UPDATED"
    print(f"{mode}: {processed} Item Price record(s) processed.")
    return processed


def create_new_reference_prices(csv_file, mapping, dry_run=True, verbose=True):
    """
    Create new Item Prices from a CSV file and a mapping of columns.
    Args:
        csv_file (str): Path to the CSV file.
        mapping (dict): Mapping of field names to column indices, e.g.:
            {
                'item_code': 0,
                'min_qty': 1,  # optional, default 1 if not present
                'CHF': 2,
                'EUR': 3,
                'USD': 4,
                'SEK': 5,
                'PLN': 6
            }
        dry_run (bool): If True, do not actually create Item Prices, just print what would be done.
        verbose (bool): If True, print details.
    """
    currencies = [key for key in mapping.keys() if key not in ['item_code', 'min_qty']]
    created_counter = 0
    with open(csv_file, 'r', newline='') as file:
        reader = csv.reader(file, delimiter=';')
        header = next(reader, None)
        # Validate that all mapping indices exist in the header
        max_index = len(header) - 1 if header else -1
        for key, idx in mapping.items():
            if not isinstance(idx, int) or idx < 0 or idx > max_index:
                raise ValueError(f"Mapping for '{key}' points to invalid column index {idx} (header has {max_index+1} columns)")
        # Validate that all currency columns in mapping are valid currency codes
        valid_currencies = {'CHF', 'EUR', 'USD', 'SEK', 'PLN'}
        for currency in currencies:
            if currency not in valid_currencies:
                raise ValueError(f"Currency column '{currency}' in mapping is not a valid currency. Allowed: {valid_currencies}")

        # Use start=2 in enumerate to match the actual line number in the CSV file (including header as line 1)
        # This makes error messages easier to trace back to the original file.
        for row_num, row in enumerate(reader, start=2):
            try:
                item_code = row[mapping['item_code']].strip()
                min_qty = int(row[mapping['min_qty']].strip()) if 'min_qty' in mapping else 1
            except Exception as e:
                print(f"[Row {row_num}] Error reading item_code or min_qty: {e}. Skipping row.")
                continue
            for currency in currencies:
                if currency in mapping:
                    col_idx = mapping[currency]
                    try:
                        rate_str = row[col_idx].strip()
                        if not rate_str:
                            if verbose:
                                print(f"[Row {row_num}] No rate provided for {currency}, skipping.")
                            continue  # skip empty cells
                        rate = float(rate_str)
                    except Exception as e:
                        print(f"[Row {row_num}] Error reading rate for {currency}: {e}. Skipping.")
                        continue
                    price_list = _reference_price_list_name(currency)
                    if verbose:
                        print(f"[Row {row_num}] Would create Item Price: item_code={item_code}, min_qty={min_qty}, price_list={price_list}, rate={rate}")
                    if not dry_run:
                        try:
                            item_price_doc = frappe.get_doc({
                                'doctype': 'Item Price',
                                'item_code': item_code,
                                'min_qty': min_qty,
                                'price_list': price_list,
                                'price_list_rate': rate,
                                'currency': currency
                            })
                            item_price_doc.insert()
                            created_counter += 1
                        except Exception as e:
                            print(f"[Row {row_num}] Error creating Item Price for {item_code} ({currency}): {e}")
                        else:
                            if verbose:
                                print(f"[Row {row_num}] Created Item Price for {item_code} ({currency})")
    if verbose:
        print(f"{'Would create' if dry_run else 'Created'} {created_counter} Item Prices in total.")


def calculate_cross_rates():
    """
    This is a wrapper to calculate cross rates and inverted rates after fetching the ESTV exchange rates.

    This function should be executed by a cronjob around 10 Minutes after fetching ESTV rates:
    10 1 1 * * cd /home/frappe/frappe-bench && /usr/local/bin/bench --site erp.microsynth.local execute microsynth.microsynth.pricing.calculate_cross_rates

    bench execute microsynth.microsynth.pricing.calculate_cross_rates
    """
    from erpnextswiss.scripts.swiss_exchange_rates import add_inverted_rates, add_cross_rates

    add_inverted_rates(currencies=['EUR'])
    add_cross_rates(from_currency='USD', to_currency='EUR')
    add_cross_rates(from_currency='GBP', to_currency='EUR')
    add_cross_rates(from_currency='SEK', to_currency='EUR')
    add_cross_rates(from_currency='CZK', to_currency='EUR')
    add_cross_rates(from_currency='PLN', to_currency='EUR')


def change_item_prices_for_sales_manager(sales_manager, item_code, new_rate, currency, output_file_path, blacklist_price_lists=None, dry_run=False):
    """
    Safely change Item Prices for a given sales manager and item code across all their customers' price lists, with safety checks and logging for potential rollback.
    Returns a structured change log that can later be used for rollback.

    bench execute microsynth.microsynth.pricing.change_item_prices_for_sales_manager --kwargs "{'sales_manager': '...', 'item_code': '1234', 'new_rate': 1234.56, 'currency': 'EUR', 'output_file_path': '/path/to/output/file.json', 'blacklist_price_lists': ['Sales Prices EUR', 'Standard Oligo/Seq 10pct EUR'], 'dry_run': True}"
    """
    blacklist_price_lists = blacklist_price_lists or []

    result = {
        "timestamp": datetime.now().isoformat(),
        "sales_manager": sales_manager,
        "blacklist_price_lists": blacklist_price_lists,
        "item_code": item_code,
        "currency": currency,
        "new_rate": flt(new_rate),
        "dry_run": dry_run,
        "changes": [],
        "errors": [],
        "skipped": []
    }
    # Determine candidate price lists
    conditions = ""
    values = {
        "sales_manager": sales_manager
    }

    if blacklist_price_lists:
        conditions += """ AND `tabCustomer`.`default_price_list` NOT IN %(blacklist)s """
        values["blacklist"] = tuple(blacklist_price_lists)

    price_lists = frappe.db.sql("""
        SELECT DISTINCT
            `tabCustomer`.`default_price_list` AS `price_list`
        FROM `tabCustomer`
        INNER JOIN `tabPrice List`
            ON `tabPrice List`.`name` = `tabCustomer`.`default_price_list`
        WHERE
            `tabCustomer`.`disabled` = 0
            AND `tabPrice List`.`enabled` = 1
            AND `tabCustomer`.`account_manager` = %(sales_manager)s
            AND `tabCustomer`.`default_price_list` IS NOT NULL
            {conditions}
        ORDER BY `tabCustomer`.`default_price_list`
    """.format(conditions=conditions), values, as_dict=True)

    # Process each price list
    for row in price_lists:
        price_list = row.price_list
        # Ensure price list is exclusive to this manager
        foreign_customers = frappe.db.sql("""
            SELECT
                `name`,
                `customer_name`,
                `account_manager`,
                `territory`
            FROM `tabCustomer`
            WHERE
                `disabled` = 0
                AND `default_price_list` = %s
                AND IFNULL(`account_manager`, '') != %s
        """, (price_list, sales_manager), as_dict=True)

        if foreign_customers:
            result["errors"].append({
                "price_list": price_list,
                "reason": "shared_price_list",
                "customers": foreign_customers
            })
            continue

        item_prices = frappe.get_all(
            "Item Price",
            filters={
                "price_list": price_list,
                "item_code": item_code,
                "currency": currency
            },
            fields=[
                "name",
                "item_code",
                "item_name",
                "min_qty",
                "price_list_rate",
                "currency",
                "price_list",
                "modified"
            ],
            order_by="min_qty ASC"
        )
        for item_price in item_prices:
            current_rate = flt(item_price.price_list_rate)
            requested_rate = flt(new_rate)

            # Only allow lowering prices
            if current_rate < requested_rate:
                result["skipped"].append({
                    "price_list": price_list,
                    "item_price": item_price.name,
                    "reason": "current_rate_lower_than_requested",
                    "current_rate": current_rate,
                    "requested_rate": requested_rate
                })
                continue

            # Prepare change record for logging and later rollback
            change_record = {
                "item_price": item_price.name,
                "price_list": price_list,
                "item_code": item_code,
                "item_name": item_price.item_name,
                "min_qty": item_price.min_qty,
                "currency": currency,
                "old_rate": current_rate,
                "new_rate": requested_rate,
                "modified_before_change": item_price.modified
            }

            if not dry_run:
                # Update the Item Price with the new rate
                item_price_doc = frappe.get_doc("Item Price", item_price.name)
                item_price_doc.price_list_rate = requested_rate
                item_price_doc.save()

            result["changes"].append(change_record)

    if not dry_run:
        frappe.db.commit()
    # write change log to json file for potential rollback
    if not dry_run:
        with open(output_file_path, "w") as f:
            json.dump(result, f, indent=4, default=str)


def rollback_item_price_changes(change_log_json_file, dry_run=False):
    """
    Roll back changes created by function change_item_prices_for_sales_manager.

    Safety features:
    - verifies Item Price still exists
    - verifies identifying attributes still match
    - verifies current rate still matches expected changed rate
    - avoids overwriting unrelated later modifications

    bench execute microsynth.microsynth.pricing.rollback_item_price_changes --kwargs "{'change_log_json_file': '/path/to/change_log.json', 'dry_run': True}"
    """
    rollback_result = {
        "timestamp": datetime.now().isoformat(),
        "rolled_back": [],
        "errors": [],
        "skipped": [],
        "dry_run": dry_run
    }

    with open(change_log_json_file, "r") as f:
        change_log = json.load(f)

    for change in change_log.get("changes", []):
        item_price_name = change["item_price"]

        current = frappe.db.get_value(
            "Item Price",
            item_price_name,
            [
                "name",
                "item_code",
                "item_name",
                "price_list",
                "currency",
                "min_qty",
                "price_list_rate",
                "modified"
            ],
            as_dict=True
        )
        # Ensure Item Price still exists
        if not current:
            rollback_result["errors"].append({
                "item_price": item_price_name,
                "reason": "missing_item_price"
            })
            continue

        # Validate identifying attributes
        validation_errors = []

        if current.item_code != change["item_code"]:
            validation_errors.append({
                "field": "item_code",
                "expected": change["item_code"],
                "actual": current.item_code
            })

        if current.price_list != change["price_list"]:
            validation_errors.append({
                "field": "price_list",
                "expected": change["price_list"],
                "actual": current.price_list
            })

        if current.currency != change["currency"]:
            validation_errors.append({
                "field": "currency",
                "expected": change["currency"],
                "actual": current.currency
            })

        current_min_qty = flt(current.min_qty)
        expected_min_qty = flt(change.get("min_qty"))

        if current_min_qty != expected_min_qty:
            validation_errors.append({
                "field": "min_qty",
                "expected": expected_min_qty,
                "actual": current_min_qty
            })
        if validation_errors:
            rollback_result["errors"].append({
                "item_price": item_price_name,
                "reason": "identity_mismatch",
                "details": validation_errors
            })
            continue

        # Verify current rate still equals changed rate
        current_rate = flt(current.price_list_rate)
        expected_current_rate = flt(change["new_rate"])

        if current_rate != expected_current_rate:
            rollback_result["skipped"].append({
                "item_price": item_price_name,
                "reason": "rate_changed_after_original_update",
                "expected_rate": expected_current_rate,
                "actual_rate": current_rate
            })
            continue

        # Rollback
        if not dry_run:
            item_price_doc = frappe.get_doc("Item Price", item_price_name)
            item_price_doc.price_list_rate = flt(change["old_rate"])
            item_price_doc.save()

        rollback_result["rolled_back"].append({
            "item_price": item_price_name,
            "item_code": current.item_code,
            "item_name": current.item_name,
            "price_list": current.price_list,
            "currency": current.currency,
            "min_qty": current.min_qty,
            "restored_rate": flt(change["old_rate"]),
            "previous_rate": current_rate
        })

    if not dry_run:
        frappe.db.commit()

    return rollback_result
