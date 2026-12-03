# Copyright (c) 2025, Microsynth
# For license information, please see license.txt

from __future__ import unicode_literals
import json
import frappe
from frappe import _
from microsynth.qms.report.users_by_process.users_by_process import get_users


def get_columns(mode=None):
    columns = [
        {"label": _("Request"), "fieldname": "material_request", "fieldtype": "Dynamic Link", "options": "request_type", "width": 115},
        {"label": _("Request Date"), "fieldname": "transaction_date", "fieldtype": "Date", "width": 100}
    ]
    if mode == "All Material Requests":
        columns += [
            {"label": _("Receipt Date"), "fieldname": "receipt_date", "fieldtype": "Date", "width": 100},
            {"label": _("TAT (d)"), "fieldname": "turnaround_time", "fieldtype": "Int", "width": 75},
        ]
    else:
        columns += [
            {"label": _("Required By"), "fieldname": "schedule_date", "fieldtype": "Date", "width": 100}
        ]
    columns += [
        {"label": _("Item"), "fieldname": "item_code", "fieldtype": "Link", "options": "Item", "width": 250},
        #{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 200},
        {"label": _("Qty"), "fieldname": "qty", "fieldtype": "Int", "width": 45},
        {"label": _("Unit"), "fieldname": "uom", "fieldtype": "Data", "width": 60},
    ]
    if mode != "To Order":
        columns += [
            {"label": _("Ordered Qty"), "fieldname": "ordered_qty", "fieldtype": "Int", "width": 50},
            {"label": _("Purchase Order"), "fieldname": "purchase_order", "fieldtype": "Link", "options": "Purchase Order", "width": 110},
            {"label": _("Received Qty"), "fieldname": "received_qty", "fieldtype": "Int", "width": 50},
            {"label": _("Pur. Receipt"), "fieldname": "receipt", "fieldtype": "Link", "options": "Purchase Receipt", "width": 110},
        ]
    columns += [
        {"label": _("Amount"), "fieldname": "amount", "fieldtype": "Currency", "options": "currency", "width": 110},
        {"label": _("Supplier"), "fieldname": "supplier", "fieldtype": "Link", "options": "Supplier", "width": 85},
        {"label": _("Supplier Name"), "fieldname": "supplier_name", "fieldtype": "Data", "width": 150},
        {"label": _("Supplier Item Code"), "fieldname": "supplier_part_no", "fieldtype": "Data", "width": 120},
        {"label": _("Requested By"), "fieldname": "requested_by", "fieldtype": "Link", "options": "User", "width": 90},
        {"label": _("Comment"), "fieldname": "comment", "fieldtype": "Data", "width": 500, "align": "left"},
        {"label": _("QM Process"), "fieldname": "qm_processes", "fieldtype": "Data", "width": 400, "align": "left"}
    ]
    return columns


def get_data(filters):
    mode = filters.get("mode") if filters else None
    conditions = ""
    item_request_conditions = ""

    # Get users assigned to selected QM Process(es)
    user_qm_mapping = {}
    user_filter_clause = ""
    if filters and filters.get("qm_process"):
        # Wrap single process into a list if needed
        qm_processes = [filters.get("qm_process")]
        companies = [filters.get("company")]
        matched_users = get_users(qm_processes=qm_processes, companies=companies)
        users = [u.user_name for u in matched_users]
        if users:
            filters["users"] = users
            user_filter_clause = " AND IFNULL(`tabMaterial Request`.`requested_by`, `tabMaterial Request`.`owner`) IN %(users)s"
        else:
            return []  # No users match QM Process

        # Build user -> QM Process list mapping
        if matched_users:
            user_qm_mapping = {}

            qm_user_rows = frappe.db.sql("""
                SELECT parent AS user, qm_process
                FROM `tabQM User Process Assignment`
                WHERE parent IN %(users)s
            """, {"users": users}, as_dict=True)

            for row in qm_user_rows:
                user_qm_mapping.setdefault(row.user, []).append(row.qm_process)
        conditions += user_filter_clause

    if filters and filters.get("supplier"):
        conditions += " AND `tabItem Supplier`.`supplier` = %(supplier)s"
        item_request_conditions += " AND `tabItem Request`.`supplier` = %(supplier)s"
    if filters and filters.get("from_date"):
        conditions += " AND `tabMaterial Request`.`transaction_date` >= %(from_date)s"
    if filters and filters.get("to_date"):
        conditions += " AND `tabMaterial Request`.`transaction_date` <= %(to_date)s"
    if filters and filters.get("company"):
        conditions += " AND `tabMaterial Request`.`company` = %(company)s"
        item_request_conditions += " AND `tabItem Request`.`company` = %(company)s"
    if filters and filters.get("item_name"):
        conditions += " AND IFNULL(`tabMaterial Request Item`.`item_name`, '') LIKE CONCAT('%%', %(item_name)s, '%%')"
        item_request_conditions += " AND IFNULL(`tabItem Request`.`item_name`, '') LIKE CONCAT('%%', %(item_name)s, '%%')"
    if filters and filters.get("item_code"):
        conditions += " AND `tabMaterial Request Item`.`item_code` = %(item_code)s"
        # Item Requests are not linked to an Item until they are converted.
        item_request_conditions += " AND 1 = 0"
    if filters and filters.get("purchase_order"):
        conditions += """
            AND EXISTS (
                SELECT 1
                FROM `tabPurchase Order Item`
                WHERE
                    `tabPurchase Order Item`.`docstatus` = 1
                    AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    AND `tabPurchase Order Item`.`parent` = %(purchase_order)s
            )
        """
        # Item Requests are not linked to Purchase Orders.
        item_request_conditions += " AND 1 = 0"
    if filters and filters.get("supplier_item_code"):
        conditions += " AND IFNULL(`tabItem Supplier`.`supplier_part_no`, '') LIKE CONCAT('%%', %(supplier_item_code)s, '%%')"
        item_request_conditions += " AND IFNULL(`tabItem Request`.`supplier_part_no`, '') LIKE CONCAT('%%', %(supplier_item_code)s, '%%')"
    if filters and filters.get("comment"):
        conditions += " AND IFNULL(`tabMaterial Request`.`comment`, '') LIKE CONCAT('%%', %(comment)s, '%%')"
        item_request_conditions += " AND IFNULL(`tabItem Request`.`comment`, '') LIKE CONCAT('%%', %(comment)s, '%%')"
    if filters and filters.get("requested_by"):
        conditions += " AND IFNULL(`tabMaterial Request`.`requested_by`, `tabMaterial Request`.`owner`) = %(requested_by)s"
        item_request_conditions += " AND `tabItem Request`.`owner` = %(requested_by)s"

    if mode == "All Material Requests":
        data = frappe.db.sql(f"""
            SELECT
                `tabMaterial Request`.`name` AS `material_request`,
                'Material Request' AS `request_type`,
                `tabMaterial Request`.`docstatus` AS `material_request_docstatus`,
                `tabMaterial Request`.`transaction_date`,
                `pr_receipts`.`receipt_date`,
                DATEDIFF(`pr_receipts`.`receipt_date`, `tabMaterial Request`.`transaction_date`) AS `turnaround_time`,
                `tabMaterial Request Item`.`schedule_date`,
                `tabMaterial Request Item`.`item_code`,
                `tabMaterial Request Item`.`item_name`,
                `tabMaterial Request Item`.`qty`,
                `tabMaterial Request Item`.`uom`,
                `tabMaterial Request Item`.`name` AS `material_request_item`,
                (
                    SELECT IFNULL(SUM(`tabPurchase Order Item`.`qty`), 0)
                    FROM `tabPurchase Order Item`
                    WHERE
                        `tabPurchase Order Item`.`docstatus` = 1
                        AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                ) AS `ordered_qty`,
                IFNULL(`pr_receipts`.`received_qty`, 0) AS `received_qty`,
                `pr_receipts`.`receipt` AS `receipt`,
                (
                    SELECT `tabPurchase Order Item`.`parent`
                    FROM `tabPurchase Order Item`
                    WHERE
                        `tabPurchase Order Item`.`docstatus` = 1
                        AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    ORDER BY `tabPurchase Order Item`.`creation` DESC
                    LIMIT 1
                ) AS `purchase_order`,
                IFNULL(`tabMaterial Request Item`.`supplier`, `tabItem Supplier`.`supplier`) AS `supplier`,
                IFNULL(`tabMaterial Request Item`.`supplier_name`, `tabSupplier`.`supplier_name`) AS `supplier_name`,
                `tabItem Supplier`.`supplier_part_no`,
                `tabMaterial Request Item`.`item_request_currency` AS `currency`,
                CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM `tabPurchase Order Item`
                        WHERE
                            `tabPurchase Order Item`.`docstatus` = 1
                            AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    )
                    THEN (
                        SELECT IFNULL(SUM(`tabPurchase Order Item`.`amount`), 0)
                        FROM `tabPurchase Order Item`
                        WHERE
                            `tabPurchase Order Item`.`docstatus` = 1
                            AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    )
                    ELSE IFNULL(`tabMaterial Request Item`.`amount`, (IFNULL(`tabMaterial Request Item`.`qty`, 0) * IFNULL(`tabMaterial Request Item`.`rate`, 0)))
                END AS `amount`,
                IFNULL(`tabMaterial Request`.`requested_by`, `tabMaterial Request`.`owner`) AS `requested_by`,
                `tabMaterial Request`.`comment` AS `comment`
            FROM
                `tabMaterial Request Item`
            LEFT JOIN `tabMaterial Request`
                ON `tabMaterial Request Item`.`parent` = `tabMaterial Request`.`name`
            LEFT JOIN (
                SELECT
                    `tabPurchase Receipt Item`.`material_request_item`,
                    `tabPurchase Receipt Item`.`parent` AS `receipt`,
                    `tabPurchase Receipt`.`posting_date` AS `receipt_date`,
                    SUM(`tabPurchase Receipt Item`.`qty`) AS `received_qty`
                FROM `tabPurchase Receipt Item`
                INNER JOIN `tabPurchase Receipt`
                    ON `tabPurchase Receipt`.`name` = `tabPurchase Receipt Item`.`parent`
                WHERE
                    `tabPurchase Receipt Item`.`docstatus` = 1
                    AND `tabPurchase Receipt`.`docstatus` = 1
                    AND IFNULL(`tabPurchase Receipt Item`.`material_request_item`, '') != ''
                GROUP BY
                    `tabPurchase Receipt Item`.`material_request_item`,
                    `tabPurchase Receipt`.`posting_date`,
                    `tabPurchase Receipt Item`.`parent`
            ) AS `pr_receipts`
                ON `pr_receipts`.`material_request_item` = `tabMaterial Request Item`.`name`
            LEFT JOIN `tabItem Supplier`
                ON `tabItem Supplier`.`parent` = `tabMaterial Request Item`.`item_code`
                AND `tabItem Supplier`.`parenttype` = 'Item'
                AND (
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') = ''
                            AND `tabItem Supplier`.`idx` = 1
                        )
                    OR
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') != ''
                            AND `tabItem Supplier`.`supplier` = `tabMaterial Request Item`.`supplier`
                        )
                )
            LEFT JOIN `tabSupplier`
                ON `tabItem Supplier`.`supplier` = `tabSupplier`.`name`
            WHERE
                `tabMaterial Request`.`material_request_type` = 'Purchase'
                AND `tabMaterial Request`.`docstatus` < 2
                AND `tabMaterial Request`.`status` != 'Stopped'
                {conditions}
            ORDER BY `tabMaterial Request`.`transaction_date`, `pr_receipts`.`receipt_date`, `tabMaterial Request Item`.`supplier` ASC
        """, filters, as_dict=True)
    elif mode == "To Receive":
        data = frappe.db.sql(f"""
            SELECT *
            FROM (
                SELECT
                    `tabMaterial Request`.`name` AS `material_request`,
                    'Material Request' AS `request_type`,
                    `tabMaterial Request`.`docstatus` AS `material_request_docstatus`,
                    `tabMaterial Request`.`transaction_date`,
                    `tabMaterial Request Item`.`schedule_date`,
                    `tabMaterial Request Item`.`item_code`,
                    `tabMaterial Request Item`.`item_name`,
                    `tabMaterial Request Item`.`qty`,
                    `tabMaterial Request Item`.`uom`,
                    `tabMaterial Request Item`.`name` AS `material_request_item`,
                    (
                        SELECT IFNULL(SUM(`tabPurchase Order Item`.`qty`), 0)
                        FROM `tabPurchase Order Item`
                        WHERE
                            `tabPurchase Order Item`.`docstatus` = 1
                            AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    ) AS `ordered_qty`,
                    (
                        SELECT IFNULL(SUM(`tabPurchase Receipt Item`.`qty`), 0)
                        FROM `tabPurchase Receipt Item`
                        WHERE
                            `tabPurchase Receipt Item`.`docstatus` = 1
                            AND `tabPurchase Receipt Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    ) AS `received_qty`,
                    (
                        SELECT `tabPurchase Receipt Item`.`parent`
                        FROM `tabPurchase Receipt Item`
                        WHERE
                            `tabPurchase Receipt Item`.`docstatus` = 1
                            AND `tabPurchase Receipt Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                        ORDER BY `tabPurchase Receipt Item`.`creation` DESC
                        LIMIT 1
                    ) AS `receipt`,
                    (
                        SELECT `tabPurchase Order Item`.`parent`
                        FROM `tabPurchase Order Item`
                        WHERE
                            `tabPurchase Order Item`.`docstatus` = 1
                            AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                        ORDER BY `tabPurchase Order Item`.`creation` DESC
                        LIMIT 1
                    ) AS `purchase_order`,
                    IFNULL(`tabMaterial Request Item`.`supplier`, `tabItem Supplier`.`supplier`) AS `supplier`,
                    IFNULL(`tabMaterial Request Item`.`supplier_name`, `tabSupplier`.`supplier_name`) AS `supplier_name`,
                    `tabItem Supplier`.`supplier_part_no`,
                    `tabMaterial Request Item`.`item_request_currency` AS `currency`,
                    (
                        SELECT IFNULL(SUM(`tabPurchase Order Item`.`amount`), 0)
                        FROM `tabPurchase Order Item`
                        WHERE
                            `tabPurchase Order Item`.`docstatus` = 1
                            AND `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                    ) AS `amount`,
                    IFNULL(`tabMaterial Request`.`requested_by`, `tabMaterial Request`.`owner`) AS `requested_by`,
                    `tabMaterial Request`.`comment` AS `comment`
                FROM
                    `tabMaterial Request Item`
                LEFT JOIN `tabMaterial Request`
                    ON `tabMaterial Request Item`.`parent` = `tabMaterial Request`.`name`
                LEFT JOIN `tabItem Supplier`
                    ON `tabItem Supplier`.`parent` = `tabMaterial Request Item`.`item_code`
                    AND `tabItem Supplier`.`parenttype` = 'Item'
                    AND (
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') = ''
                            AND `tabItem Supplier`.`idx` = 1
                        )
                    OR
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') != ''
                            AND `tabItem Supplier`.`supplier` = `tabMaterial Request Item`.`supplier`
                        )
                )
                LEFT JOIN `tabSupplier`
                    ON `tabItem Supplier`.`supplier` = `tabSupplier`.`name`
                WHERE
                    `tabMaterial Request`.`material_request_type` = 'Purchase'
                    AND `tabMaterial Request`.`docstatus` < 2
                    AND `tabMaterial Request`.`status` != 'Stopped'
                    {conditions}
            ) AS `raw`
            WHERE
                `raw`.`received_qty` < `raw`.`qty`
                AND `raw`.`ordered_qty` > 0
            ORDER BY
                `raw`.`transaction_date`, `raw`.`schedule_date`, `raw`.`supplier` ASC;
            """, filters, as_dict=True)
    elif mode == "To Order":
        data = frappe.db.sql(f"""
            SELECT
                `tabMaterial Request`.`name` AS `material_request`,
                'Material Request' AS `request_type`,
                `tabMaterial Request`.`docstatus` AS `material_request_docstatus`,
                `tabMaterial Request`.`transaction_date`,
                `tabMaterial Request Item`.`schedule_date`,
                `tabMaterial Request Item`.`item_code`,
                `tabMaterial Request Item`.`item_name`,
                (`tabMaterial Request Item`.`qty` - IFNULL(SUM(`tabPurchase Order Item`.`qty`), 0)) AS `qty`,
                `tabMaterial Request Item`.`uom`,
                `tabMaterial Request Item`.`name` AS `material_request_item`,
                `tabMaterial Request Item`.`rate`,
                `tabMaterial Request Item`.`item_request_currency` AS `currency`,
                (
                    IFNULL(`tabMaterial Request Item`.`amount`, (IFNULL(`tabMaterial Request Item`.`qty`, 0) * IFNULL(`tabMaterial Request Item`.`rate`, 0)))
                    *
                    (
                        (`tabMaterial Request Item`.`qty` - IFNULL(SUM(`tabPurchase Order Item`.`qty`), 0))
                        / NULLIF(`tabMaterial Request Item`.`qty`, 0)
                    )
                ) AS `amount`,
                IFNULL(`tabMaterial Request Item`.`supplier`, `tabItem Supplier`.`supplier`) AS `supplier`,
                IFNULL(`tabMaterial Request Item`.`supplier_name`, `tabSupplier`.`supplier_name`) AS `supplier_name`,
                `tabItem Supplier`.`supplier_part_no`,
                IFNULL(`tabMaterial Request`.`requested_by`, `tabMaterial Request`.`owner`) AS `requested_by`,
                `tabMaterial Request`.`comment` AS `comment`
            FROM
                `tabMaterial Request Item`
            LEFT JOIN `tabMaterial Request`
                ON `tabMaterial Request Item`.`parent` = `tabMaterial Request`.`name`
            LEFT JOIN `tabItem Supplier`
                ON `tabItem Supplier`.`parent` = `tabMaterial Request Item`.`item_code`
                AND `tabItem Supplier`.`parenttype` = 'Item'
                AND (
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') = ''
                            AND `tabItem Supplier`.`idx` = 1
                        )
                    OR
                        (
                            IFNULL(`tabMaterial Request Item`.`supplier`, '') != ''
                            AND `tabItem Supplier`.`supplier` = `tabMaterial Request Item`.`supplier`
                        )
                )
            LEFT JOIN `tabSupplier`
                ON `tabItem Supplier`.`supplier` = `tabSupplier`.`name`
            LEFT JOIN `tabPurchase Order Item`
                ON `tabPurchase Order Item`.`material_request_item` = `tabMaterial Request Item`.`name`
                AND `tabPurchase Order Item`.`docstatus` = 1
            WHERE
                `tabMaterial Request`.`material_request_type` = 'Purchase'
                AND `tabMaterial Request`.`docstatus` < 2
                AND `tabMaterial Request`.`status` != 'Stopped'
                {conditions}
            GROUP BY
                `tabMaterial Request Item`.`name`
            HAVING
                qty > 0

            UNION

            SELECT
                `tabItem Request`.`name` AS `material_request`,
                'Item Request' AS `request_type`,
                1 AS `material_request_docstatus`,
                DATE(`tabItem Request`.`creation`) AS transaction_date,
                `tabItem Request`.`schedule_date`,
                '-' AS `item_code`,
                `tabItem Request`.`item_name`,
                `tabItem Request`.`qty`,
                `tabItem Request`.`uom`,
                NULL AS `material_request_item`,
                `tabItem Request`.`rate`,
                `tabItem Request`.`currency`,
                (IFNULL(`tabItem Request`.`qty`, 0) * IFNULL(`tabItem Request`.`rate`, 0)) AS `amount`,
                `tabItem Request`.`supplier`,
                `tabItem Request`.`supplier_name`,
                `tabItem Request`.`supplier_part_no`,
                `tabItem Request`.`owner` AS `requested_by`,
                `tabItem Request`.`comment` AS `comment`
            FROM
                `tabItem Request`
            WHERE
                `tabItem Request`.`docstatus` = 1
                AND `tabItem Request`.`status` = 'Pending'
                {item_request_conditions}
            ORDER BY
                `schedule_date`, `transaction_date`, `supplier` ASC
        """, filters, as_dict=True)
    else:
        frappe.msgprint(_("Invalid mode"))
        return []

    for row in data:
        user = row.get("requested_by")
        processes = user_qm_mapping.get(user, [])
        row["qm_processes"] = ", ".join(sorted(set(processes))) if processes else ""

    return data


def execute(filters=None):
    mode = filters.get("mode") if filters else None
    columns = get_columns(mode)
    data = get_data(filters)
    return columns, data


@frappe.whitelist()
def create_item_request(data):
    # data is JSON string, parse it
    data = json.loads(data)

    required_fields = ['item_name', 'supplier_name', 'company', 'qty', 'stock_uom', 'expense_account']
    for field in required_fields:
        if not data.get(field):
            frappe.throw(f"Required parameter missing: {field}")

    ir = frappe.new_doc("Item Request")
    ir.item_name = data.get('item_name').strip()
    ir.qty = data.get('qty') or 1
    ir.supplier_part_no = data.get('supplier_part_no').strip() if data.get('supplier_part_no') else None
    ir.supplier = data.get('supplier').strip() if data.get('supplier') else None
    ir.supplier_name = data.get('supplier_name').strip()
    ir.uom = data.get('purchase_uom') or data.get('stock_uom')
    ir.rate = data.get('rate')
    ir.currency = data.get('currency')  # TODO: How to avoid that it is set to CHF by default if it is not in data?
    ir.conversion_factor = data.get('conversion_factor')
    ir.stock_uom = data.get('stock_uom')
    ir.pack_size = data.get('pack_size')
    ir.pack_uom = data.get('pack_uom')
    ir.company = data.get('company')
    ir.expense_account = data.get('expense_account')
    ir.schedule_date = data.get('schedule_date')
    ir.has_batch_no = data.get('has_batch_no', 0)
    ir.comment = data.get('comment')
    ir.status = "Pending"
    ir.material_code = data.get('material_code')
    ir.insert()
    ir.submit()
    return ir.name
