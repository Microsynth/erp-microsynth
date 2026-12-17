/* Custom script extension for Item */

frappe.ui.form.on('Item', {
    refresh(frm) {
        if (frm.doc.__islocal) {
            cur_frm.set_value('is_stock_item', false);
            cur_frm.set_value('include_item_in_manufacturing', false);
        }
        if (frm.doc.__islocal && frm.doc.item_group && frm.doc.item_group == 'Purchasing') {
            cur_frm.set_value('is_stock_item', true);
        }

        // Only show button for Item Group "Purchasing"
        if (frm.doc.item_group === "Purchasing") {
            frm.add_custom_button(__("Add"), function () {
                show_add_location_dialog(frm);
            }, __("Location"));
            frm.add_custom_button(__("Delete"), function () {
                show_delete_location_dialog(frm);
            }, __("Location"));

            if (!frm.doc.__islocal) {
                frm.add_custom_button(__("Purchase History"), function () {
                    frappe.set_route("query-report", "Material Request Overview", {
                        mode: "All Material Requests",
                        item_code: frm.doc.name
                    });
                }, __("View"));
            }

            if (frappe.user.has_role('Purchase Manager') || frappe.user.has_role('Purchase User')) {
                frm.add_custom_button(__("Add/Edit Price"), function () {
                    add_edit_purchasing_price(frm);
                });
            }
        }

        // Show "Correct Stock" button only for non-disabled stock items and users with Stock User role
        if (
            !frm.doc.__islocal &&
            frm.doc.disabled === 0 &&
            frm.doc.is_stock_item &&
            frappe.user.has_role("Stock User")
        ) {
            frm.add_custom_button("Correct Stock", () => {
                open_correct_stock_dialog(frm);
            });
        }

        const storage_locations = frm.doc.storage_locations || [];
        const supplier_item_codes = (frm.doc.supplier_items || [])
            .map(row => row.supplier_part_no)
            .filter(code => code);

        // Also clear the previous locations when the last assignment was removed.
        frm.dashboard.clear_comment();
        if (storage_locations.length || supplier_item_codes.length) {

            const supplierCodesText = supplier_item_codes.length
                ? `<br><b>Supplier Item Code${supplier_item_codes.length > 1 ? "s" : ""}:</b> ${supplier_item_codes.join(", ")}`
                : "";

            if (!storage_locations.length) {
                frm.dashboard.add_comment(supplierCodesText.slice(4), 'green', true);
                return;
            }

            const location_promises = storage_locations.map(row => {
                return frappe.call({
                    method: "microsynth.microsynth.purchasing.get_location_path_string",
                    args: { location_name: row.location },
                });
            });

            // Wait for all calls to finish
            Promise.all(location_promises).then(results => {
                const paths = results
                    .map(r => r.message)
                    .filter(p => p); // remove empty

                if (!paths.length) return;

                const text = `<b>Storage Location${paths.length > 1 ? "s" : ""}:</b><br>${paths.join("<br>")}${supplierCodesText}`;

                // Add permanent green dashboard comment
                frm.dashboard.add_comment(text, 'green', true);
            });
        }

        if (!frm.doc.__islocal) {
            frm.add_custom_button(__("Link with other Item"), function () {
                frappe.prompt(
                    [
                        {
                            label: "Item to link",
                            fieldname: "item_to_link",
                            fieldtype: "Link",
                            options: "Item",
                            reqd: 1
                        }
                    ],
                    function (data) {
                        frappe.call({
                            'method': "microsynth.microsynth.purchasing.link_items_symmetrically",
                            'args': {
                                'item_a': frm.doc.name,
                                'item_b': data.item_to_link
                            },
                            'callback': function (r) {
                                frm.reload_doc();
                                frappe.msgprint(__("Items linked successfully."));
                            }
                        });
                    },
                    __("Select Item to Link"),
                    __("Link")
                );
            });
        }
    },
    validate(frm) {
        // Only when trying to disable an existing item
        if (!frm.doc.__islocal && frm.doc.disabled && !frm.doc.__checked_open_docs) {
            (async function () {
                const item_code = frm.doc.name;

                const getOpenDocsHtml = (docs) =>
                    docs.map(doc =>
                        `<li>${doc.doctype} <a href="${doc.url}" target="_blank">${doc.name}</a></li>`
                    ).join("");

                const result = await frappe.call({
                    'method': "microsynth.microsynth.utils.get_open_documents_for_item",
                    'args': { item_code },
                    'freeze': true,
                    'freeze_message': "Checking open documents ..."
                });
                const open_docs_by_type = result.message || {};
                const open_docs = Object.entries(open_docs_by_type)
                    .flatMap(([doctype, docs]) =>
                        docs.map(doc => ({ ...doc, doctype }))
                    );
                if (open_docs.length > 0) {
                    const openDocsHtml = getOpenDocsHtml(open_docs);
                    const dialog = new frappe.ui.Dialog({
                        'title': __("Open documents with Item") + " " + item_code,
                        'indicator': "orange",
                        'fields': [{
                            'fieldtype': "HTML",
                            'fieldname': "message",
                            'options': `
                                <div>
                                    ${__("This Item is used in open sales documents and should <b>not</b> be <b>disabled</b>.")}
                                    <br>
                                    ${__("Please set the Item to Sales Status <b>Discontinued</b> instead.")}
                                    <br><br>
                                    ${__("Please check to complete or close the open sales documents:")}
                                    <br><br>
                                    <ul>${openDocsHtml}</ul>
                                </div>
                            `
                        }],
                        'primary_action_label': __("Set to Discontinued"),
                        'secondary_action_label': __("Cancel")
                    });
                    dialog.set_primary_action(__("Set to Discontinued"), async function () {
                        frm.set_value("sales_status", "Discontinued");
                        frm.set_value("disabled", 0);
                        frm.doc.__checked_open_docs = true;
                        await frm.save();
                        dialog.hide();
                    });
                    dialog.set_secondary_action(() => dialog.hide());
                    dialog.show();
                    frappe.validated = false;
                    return;
                }
                // No open docs → allow disabling
                frm.doc.__checked_open_docs = true;
                frm.save();
            })();
            frappe.validated = false;
        }
        // Prevent pack_uom == stock_uom if pack_size != 1
        if (frm.doc.pack_uom && frm.doc.stock_uom && frm.doc.pack_uom === frm.doc.stock_uom && frm.doc.pack_size != 1) {
            frappe.msgprint(__("Pack UOM cannot be the same as Stock UOM if Pack Size is not 1."));
            frappe.validated = false;
        }
        // Prevent multiple lines for the same supplier in Item Supplier table
        if (frm.doc.supplier_items) {
            const seenSuppliers = new Set();
            for (const row of frm.doc.supplier_items) {
                if (seenSuppliers.has(row.supplier)) {
                    frappe.msgprint(__("Supplier {0} is listed multiple times in the Supplier Items table. Please keep only one entry per supplier.", [row.supplier]));
                    frappe.validated = false;
                    break;
                }
                seenSuppliers.add(row.supplier);
            }
        }
    },
    has_batch_no(frm) {
        if (!frm.doc.has_batch_no) {
            frm.set_value('batch_type', '');
        }
    }
});


function add_edit_purchasing_price(frm) {
    // Fetches default_price_list from Supplier from supplier_items table (expected exactly one with Item Supplier.substitute_status empty or Verified)
    // Checks if there are already any Item Prices for this Item on the fetched Price List with any minimum qty (show them)
    // Asks to add or update an Item Price (default min_qty = 1)
    // Calls a backend function that does the operation with ignore_permission=True
    if (!frm.doc.name) {
        frappe.msgprint(__("Please save the Item first."));
        return;
    }
    frappe.call({
        'method': "microsynth.microsynth.purchasing.get_purchasing_price_context",
        'args': {
            'item_code': frm.doc.name
        },
        'freeze': true,
        'callback': function (r) {
            const price_context = r.message;
            if (!price_context || !price_context.price_list) {
                frappe.msgprint(
                    __("Could not uniquely determine a Supplier Price List for this Item. Please check the Supplier Items table and the Price List of the linked Supplier(s).")
                );
                return;
            }
            let existing_html = `
                <div class="form-group">
                    <label class="control-label">
                        ${__("Existing Prices")}
                    </label>
            `;
            if (price_context.existing_prices.length) {
                // Right align all headers and data in table
                existing_html += `
                    <table class="table table-sm" style="margin-top: 4px;">
                        <thead>
                            <tr>
                                <th style="padding-left: 0; text-align: right;">
                                    ${__("Min Qty")}
                                </th>
                                <th style="padding-left: 0; text-align: right;">
                                    ${__("Unit")}
                                </th>
                                <th style="padding-left: 0; text-align: right;">
                                    ${__("Price per Unit")}
                                </th>
                                <th style="padding-left: 0; text-align: right;">
                                    ${__("Currency")}
                                </th>
                            </tr>
                        </thead>
                        <tbody>
                `;
                price_context.existing_prices.forEach(row => {
                    existing_html += `
                        <tr>
                            <td style="padding-left: 0; text-align: right;">
                                ${frappe.format(row.min_qty, { fieldtype: "Float" })}
                            </td>
                            <td style="padding-left: 0; text-align: right;">
                                ${row.uom || ""}
                            </td>
                            <td style="padding-left: 0; text-align: right;">
                                <strong>
                                    ${frappe.format(row.price_list_rate, {
                                        fieldtype: "Float",
                                        precision: 2,
                                    })}
                                </strong>
                            </td>
                            <td style="padding-left: 0; text-align: right;">
                                ${price_context.currency}
                            </td>
                        </tr>
                    `;
                });
                existing_html += `
                        </tbody>
                    </table>
                `;
            } else {
                existing_html += `
                    <div class="text-muted small" style="margin-top: 4px;">
                        ${__(
                            "No existing Item Prices for Supplier <b>{0}</b> in Price List <b>{1}</b>.",
                            [
                                price_context.supplier,
                                price_context.price_list
                            ]
                        )}
                    </div>
                `;
            }
            existing_html += `</div>`;

            // Compute conversion info: If purchase_uom and stock_uom differ, display conversion text
            let conversion_info = '';
            if (frm.doc.purchase_uom && frm.doc.stock_uom && frm.doc.purchase_uom !== frm.doc.stock_uom) {
                let cf = 1;
                for (const uom of frm.doc.uoms || []) {
                    if (uom.uom === frm.doc.purchase_uom) {
                        cf = uom.conversion_factor;
                        break;
                    }
                }
                let stock_uom = frm.doc.stock_uom || "";
                let plural = stock_uom.toLowerCase().endsWith("s") || cf <= 1 ? "" : "s";
                conversion_info = __(
                    '1 {0} = {1} {2}{3}',
                    [
                        frm.doc.purchase_uom,
                        cf,
                        stock_uom,
                        plural
                    ]
                );
            }

            const dialog = new frappe.ui.Dialog({
                'title': __("Add / Edit Purchasing Price"),
                'fields': [
                    {
                        fieldname: "price_list",
                        fieldtype: "Data",
                        label: __("Price List"),
                        read_only: 1,
                        default: price_context.price_list
                    },
                    {
                        fieldtype: "Column Break"
                    },
                    {
                        fieldname: "conversion_info",
                        fieldtype: "Data",
                        label: __("Conversion Info"),
                        read_only: 1,
                        default: conversion_info  // If purchase_uom and purchase_uom != stock_uom, show conversion from purchase_uom to stock_uom: e.g. "1 box = 10 pieces", else ""
                    },
                    {
                        fieldtype: "Section Break"
                    },
                    {
                        fieldname: "existing_prices",
                        fieldtype: "HTML",
                        label: __("Existing Prices"),
                        options: existing_html
                    },
                    {
                        fieldtype: "Section Break"
                    },
                    {
                        fieldname: "min_qty",
                        fieldtype: "Int",
                        label: __("Minimum Quantity"),
                        reqd: 1,
                        default: 1
                    },
                    {
                        fieldname: "price_list_rate",
                        fieldtype: "Currency",
                        label: __("Price per Unit"),
                        reqd: 1
                    },
                    {
                        fieldtype: "Column Break"
                    },
                    {
                        fieldname: "uom",
                        fieldtype: "Data",
                        label: __("Unit"),
                        reqd: 1,
                        default: frm.doc.purchase_uom || frm.doc.stock_uom
                    },
                    {
                        fieldname: "currency",
                        fieldtype: "Data",
                        label: __("Currency"),
                        read_only: 1,
                        default: price_context.currency
                    }

                ],
                'primary_action_label': __("Save"),
                primary_action(values) {
                    frappe.call({
                        'method': "microsynth.microsynth.purchasing.add_or_update_item_price",
                        'args': {
                            'item_code': frm.doc.name,
                            'price_list': price_context.price_list,
                            'min_qty': values.min_qty,
                            'uom': values.uom,
                            'price_list_rate': values.price_list_rate
                        },
                        'freeze': true,
                        'callback': function () {
                            dialog.hide();
                            frappe.show_alert(
                                __("Purchasing price saved successfully"),
                                5
                            );
                        }
                    });
                }
            });
            dialog.show();
        }
    });
}


function show_add_location_dialog(frm) {
    const d = new frappe.ui.Dialog({
        'title': __("Add a Storage Location"),
        'fields': [
            {
                label: __("Subsidiary"),
                fieldname: "subsidiary",
                fieldtype: "Link",
                options: "Location",
                reqd: true,
                get_query: () => ({
                    filters: {
                        parent_location: ["in", ["", null]]
                    }
                }),
                default: "Balgach",
                onchange: () => {
                    // Auto-clear dependents
                    d.set_value("floor", "");
                    d.set_value("room", "");
                    d.set_value("destination", "");
                    d.set_value("rack", "");
                    refresh_field_states(d);
                }
            },
            {
                label: __("Floor"),
                fieldname: "floor",
                fieldtype: "Link",
                options: "Location",
                reqd: true,
                get_query: () => {
                    return d.get_value("subsidiary")
                        ? { filters: { parent_location: d.get_value("subsidiary") } }
                        : {};
                },
                onchange: () => {
                    d.set_value("room", "");
                    d.set_value("destination", "");
                    d.set_value("rack", "");
                    refresh_field_states(d);
                }
            },
            {
                label: __("Room"),
                fieldname: "room",
                fieldtype: "Link",
                options: "Location",
                reqd: true,
                get_query: () => {
                    return d.get_value("floor")
                        ? { filters: { parent_location: d.get_value("floor") } }
                        : {};
                },
                onchange: () => {
                    d.set_value("destination", "");
                    d.set_value("rack", "");
                    refresh_field_states(d);
                }
            },
            {
                label: __("Destination"),
                fieldname: "destination",
                fieldtype: "Link",
                options: "Location",
                reqd: false,
                get_query: () => {
                    return d.get_value("room")
                        ? { filters: { parent_location: d.get_value("room") } }
                        : {};
                },
                onchange: () => {
                    d.set_value("rack", "");
                    refresh_field_states(d);
                }
            },
            {
                label: __("Fridge Rack"),
                fieldname: "rack",
                fieldtype: "Link",
                options: "Location",
                reqd: false,
                get_query: () => {
                    return d.get_value("destination")
                        ? { filters: { parent_location: d.get_value("destination") } }
                        : {};
                }
            },
        ],
        'primary_action_label': __("Save"),
        primary_action(values) {
            // Determine the most specific selected location
            let chosen =
                values.rack ||
                values.destination ||
                values.room ||
                values.floor ||
                values.subsidiary;

            if (!chosen) {
                frappe.msgprint(__("No location selected"));
                return;
            }

            frappe.call({
                'method': "microsynth.microsynth.purchasing.add_location_to_item",
                'args': {
                    'item': frm.doc.name,
                    'location': chosen
                },
                'callback': function (r) {
                    if (!r.exc) {
                        frm.reload_doc();
                        d.hide();
                        frappe.msgprint(__("Location added to this item."));
                    }
                }
            });
        }
    });
    d.show();

    // Initialize states: disable child fields at start
    refresh_field_states(d);
}


async function show_delete_location_dialog(frm) {
    const locations = [...new Set((frm.doc.storage_locations || []).map(row => row.location).filter(Boolean))];
    if (!locations.length) {
        frappe.msgprint(__("No storage locations assigned to this Item."));
        return;
    }

    const results = await Promise.all(locations.map(location => frappe.call({
        method: "microsynth.microsynth.purchasing.get_location_path_string",
        args: { location_name: location }
    })));

    const dialog = new frappe.ui.Dialog({
        title: __("Select Storage Locations To Delete"),
        fields: locations.map((location, index) => ({
            fieldname: `location_${index}`,
            fieldtype: "Check",
            label: frappe.utils.escape_html(results[index].message || location),
            default: 0
        })),
        primary_action_label: __("Delete"),
        primary_action(values) {
            const selected = locations.filter((location, index) => values[`location_${index}`]);
            if (!selected.length) {
                dialog.hide();
                return;
            }
            dialog.disable_primary_action();
            frappe.call({
                method: "microsynth.microsynth.purchasing.delete_locations_from_item",
                args: { item: frm.doc.name, locations: selected },
                freeze: true,
                callback(r) {
                    if (!r.exc) {
                        dialog.hide();
                        frm.reload_doc();
                        frappe.show_alert(__("Storage location assignments deleted."), 5);
                    }
                },
                always() {
                    dialog.enable_primary_action();
                }
            });
        }
    });
    dialog.show();
}


function refresh_field_states(d) {
    // Retrieve values
    const subsidiary = d.get_value("subsidiary");
    const floor = d.get_value("floor");
    const room = d.get_value("room");
    const destination = d.get_value("destination");

    // Enable/disable based on hierarchy
    d.get_field("floor").df.read_only = !subsidiary;
    d.get_field("room").df.read_only = !floor;
    d.get_field("destination").df.read_only = !room;
    d.get_field("rack").df.read_only = !destination;

    d.refresh();
}


async function open_correct_stock_dialog(frm) {
    var batch_request_seq = 0;
    var batch_warehouse;
    const FLOAT_PRECISION = cint(frappe.defaults.get_default("float_precision")) || 2;

    var d = new frappe.ui.Dialog({
        'title': __("Correct Stock"),
        'size': 'extra-large',
        'fields': [
            {
                fieldname: "warehouse",
                fieldtype: "Link",
                options: "Warehouse",
                label: __("Warehouse"),
                reqd: 1,
                default: "Stores - BAL", // TODO: derive from user
                onchange: () => load_batches()
            },
            {
                fieldtype: "Column Break"
            },
            {
                fieldname: "stock_uom",
                fieldtype: "Data",
                label: __("Stock UOM"),
                read_only: 1,
                default: frm.doc.stock_uom
            },
            {
                fieldtype: "Section Break"
            },
            {
                fieldname: "batch_table",
                fieldtype: "Table",
                label: __("Batches"),
                reqd: 1,
                // Important for ERPNext v12 reliability:
                // Do NOT use in_place_edit here.
                // Let users add/edit rows through the normal row editor.
                fields: [
                    {
                        fieldname: "batch_no",
                        fieldtype: "Data",
                        label: __("Batch"),
                        in_list_view: 1,
                        columns: 3,
                        reqd: 1
                    },
                    {
                        fieldname: "manufacturing_date",
                        fieldtype: "Date",
                        label: __("Manufacturing Date"),
                        in_list_view: 1,
                        columns: 2
                    },
                    {
                        fieldname: "expiry_date",
                        fieldtype: "Date",
                        label: __("Expiry Date"),
                        in_list_view: 1,
                        columns: 2
                    },
                    {
                        fieldname: "current_qty",
                        fieldtype: "Float",
                        precision: FLOAT_PRECISION,
                        label: __("Current Qty"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 1
                    },
                    {
                        fieldname: "new_qty",
                        fieldtype: "Float",
                        precision: FLOAT_PRECISION,
                        label: __("New Qty"),
                        in_list_view: 1,
                        columns: 2,
                        reqd: 1
                    }
                ],
                data: []
            }
        ],
        'primary_action_label': __("Submit"),
        'primary_action': function() {
            var values = d.get_values();
            if (!values) {
                return;
            }
            var warehouse = values.warehouse;
            var raw_rows = values.batch_table || [];

            if (!warehouse) {
                frappe.msgprint({
                    title: __("Error"),
                    indicator: "red",
                    message: __("Please select a warehouse.")
                });
                return;
            }
            var rows = [];
            var invalid_batches = [];
            var incomplete_rows = [];
            var duplicate_batches = [];
            var seen_batches = {};

            function has_value(value) {
                return value !== null && value !== undefined && value !== "";
            }

            for (var i = 0; i < raw_rows.length; i++) {
                var row = raw_rows[i] || {};
                var row_no = row.idx || i + 1;
                var batch_no = String(row.batch_no || "").trim();
                var raw_new_qty = row.new_qty;
                var has_any_value =
                    has_value(row.batch_no) ||
                    has_value(row.manufacturing_date) ||
                    has_value(row.expiry_date) ||
                    has_value(row.current_qty) ||
                    has_value(row.new_qty);
                // Ignore completely empty rows.
                if (!has_any_value) {
                    continue;
                }
                if (!batch_no) {
                    incomplete_rows.push(row_no);
                    continue;
                }
                var parsed_new_qty = flt(raw_new_qty, FLOAT_PRECISION);
                if (
                    raw_new_qty === null ||
                    raw_new_qty === undefined ||
                    raw_new_qty === "" ||
                    isNaN(parsed_new_qty)
                ) {
                    invalid_batches.push(batch_no);
                    continue;
                }
                if (seen_batches[batch_no]) {
                    if (duplicate_batches.indexOf(batch_no) === -1) {
                        duplicate_batches.push(batch_no);
                    }
                    continue;
                }
                seen_batches[batch_no] = true;

                rows.push({
                    'batch_no': batch_no,
                    'manufacturing_date': row.manufacturing_date || null,
                    'expiry_date': row.expiry_date || null,
                    'current_qty': flt(row.current_qty, FLOAT_PRECISION),
                    'new_qty': parsed_new_qty
                });
            }
            if (incomplete_rows.length) {
                frappe.msgprint({
                    title: __("Incomplete Row"),
                    indicator: "red",
                    message: __(
                        "Please enter a Batch for row(s): {0}",
                        [incomplete_rows.join(", ")]
                    )
                });
                return;
            }
            if (invalid_batches.length) {
                frappe.msgprint({
                    title: __("Invalid Quantity"),
                    indicator: "red",
                    message: __(
                        "Please enter a valid New Qty for batch(es): {0}",
                        [invalid_batches.join(", ")]
                    )
                });
                return;
            }
            if (duplicate_batches.length) {
                frappe.msgprint({
                    title: __("Duplicate Batch"),
                    indicator: "red",
                    message: __(
                        "Duplicate batch row(s): {0}",
                        [duplicate_batches.join(", ")]
                    )
                });
                return;
            }
            if (!rows.length) {
                frappe.msgprint({
                    title: __("No Rows"),
                    indicator: "orange",
                    message: __("Please enter at least one batch row.")
                });
                return;
            }
            d.disable_primary_action();

            frappe.call({
                'method': "microsynth.microsynth.stock.correct_stock",
                'args': {
                    'item_code': frm.doc.name,
                    'warehouse': warehouse,
                    'rows': rows
                },
                'freeze': true,
                'freeze_message': __("Correcting stock..."),
                'callback': function(r) {
                    d.enable_primary_action();
                    if (r.exc) {
                        frappe.msgprint({
                            title: __("Error"),
                            indicator: "red",
                            message: __("Error correcting stock.")
                        });
                        return;
                    }
                    if (!r.message) {
                        frappe.msgprint({
                            title: __("Error"),
                            indicator: "red",
                            message: __("No response from server.")
                        });
                        return;
                    }
                    if (!r.message.success) {
                        frappe.msgprint({
                            title: __("No Changes"),
                            indicator: "orange",
                            message: __(
                                r.message.message || "No stock changes were applied."
                            )
                        });
                        return;
                    }
                    d.hide();
                    const stock_entries = [
                        r.message.issue_stock_entry,
                        r.message.receipt_stock_entry
                    ].filter(Boolean);
                    const success_message = __(
                        "{0} batch(es) corrected.",
                        [r.message.changed_batches || 0]
                    );
                    const confirmation = new frappe.ui.Dialog({
                        title: __("Success"),
                        indicator: "green",
                        fields: [{
                            fieldtype: "HTML",
                            fieldname: "result",
                            options: `<p>${frappe.utils.escape_html(success_message)}</p>` +
                                stock_entries.map(name =>
                                    `<p><a href="/app/stock-entry/${encodeURIComponent(name)}">${frappe.utils.escape_html(name)}</a></p>`
                                ).join("")
                        }],
                        primary_action_label: __("Close"),
                        primary_action() {
                            confirmation.hide();
                        }
                    });
                    confirmation.show();
                    frm.reload_doc();
                },
                error: function() {
                    d.enable_primary_action();
                    frappe.msgprint({
                        title: __("Server Error"),
                        indicator: "red",
                        message: __("An unexpected error occurred.")
                    });
                }
            });
        }
    });

    function load_batches() {
        var warehouse = d.get_value("warehouse");
        if (warehouse === batch_warehouse) {
            return;
        }
        batch_warehouse = warehouse;
        var request_id = ++batch_request_seq;
        if (!warehouse) {
            return;
        }
        frappe.call({
            'method': "microsynth.microsynth.stock.get_batches_with_qty",
            'args': {
                'item_code': frm.doc.name,
                'warehouse': warehouse
            },
            'callback': function(r) {
                if (request_id !== batch_request_seq) {
                    return;
                }
                var rows = (r.message || []).map(function(row) {
                    return {
                        batch_no: row.batch_no,
                        manufacturing_date: row.manufacturing_date,
                        expiry_date: row.expiry_date,
                        current_qty: flt(row.current_qty, FLOAT_PRECISION),
                        new_qty: flt(row.current_qty, FLOAT_PRECISION)
                    };
                });
                var table_field = d.fields_dict.batch_table;
                var existing_rows = table_field.df.data || [];
                rows = rows.map(function(row, index) {
                    var existing_row = existing_rows[index];
                    if (!existing_row) {
                        return row;
                    }
                    Object.assign(existing_row, row);
                    return existing_row;
                });
                existing_rows.splice(0, existing_rows.length, ...rows);
                table_field.df.data = existing_rows;

                if (table_field.grid) {
                    table_field.grid.refresh();
                }
            },
            error: function() {
                if (request_id === batch_request_seq) {
                    batch_warehouse = undefined;
                }
            }
        });
    }
    d.show();
    d.$wrapper
        .find(".modal-dialog")
        .css("width", "900px");

    d.onhide = function() {
        batch_request_seq = 0;
    };
    load_batches();
}
