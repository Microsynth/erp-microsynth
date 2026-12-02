/* Custom script extension for Sales Invoice */
frappe.ui.form.on('Sales Invoice', {
    refresh(frm) {
        locals.prevdoc_checked = false;
        prepare_naming_series(frm);  // common function

        if (frm.doc.docstatus == 0 && frm.doc.items && frm.doc.items[0].item_code == '6100') {
            cur_frm.set_df_property('credit_account', 'read_only', false);
        } else {
            cur_frm.set_df_property('credit_account', 'read_only', true);
        }

        // remove Menu > Email
        var target ="span[data-label='" + __("Email") + "']";
        $(target).parent().parent().remove();

        // disable keyboard shortcut CTRL + E if document is not valid
        //if (frm.doc.docstatus != 1) {  // TODO: comment in as soon as setting custom shortcut works (see below)
        frappe.ui.keys.off("ctrl+e");
        //}

        frappe.ui.keys.add_shortcut({
            'shortcut': 'ctrl+e',
            'action': function() {
                open_mail_dialog(frm)
            },
            'description': __('Custom Email shortcut')
        });

        if (frm.doc.docstatus == 0 && frm.doc.items) {
            const has_prevdocs = (frm.doc.items || []).some(item => item.sales_order || item.delivery_note);
            if (has_prevdocs) {
                frm.set_df_property('customer', 'read_only', true);
                frm.set_df_property('contact_person', 'read_only', true);
                frm.add_custom_button(__("Change Customer / Company"), function() {
                    change_customer_company(frm);
                });
            }
            frm.set_df_property('web_order_id', 'read_only', true);
        }

        if (frm.doc.docstatus == 1) {
            // Custom email dialog
            frm.add_custom_button(__("Email"), function() {
                open_mail_dialog(frm);
            }, __("Create"));

            if (!frm.doc.is_return && frm.doc.outstanding_amount > 0) {
                frm.add_custom_button(__("Credit Note + Changed Invoice"), function() {
                    create_cn_and_invoice_draft(frm);
                }, __("Create"));
            }
        }
        if (!frm.doc.__islocal) {
            frm.add_custom_button(__("Accounting Note"), function() {
                create_accounting_note(frm);
            }, __("Create"));
        }

        if (!frm.doc.__islocal && frm.doc.docstatus == 1) {
            frm.add_custom_button(__("Download"), function() {
                var w = window.open(
                    frappe.urllib.get_full_url("/api/method/microsynth.microsynth.invoicing.download_microsynth_zugferd_pdf"
                            + "?sales_invoice_name=" + encodeURIComponent(frm.doc.name)
                            + "&format=Sales Invoice")
                );
                if (!w) {
                    frappe.msgprint(__("Please enable pop-ups")); return;
                }
            });
        }

        if (frm.doc.docstatus == 0 && frm.doc.net_total > 0 && !frm.doc.__islocal) {
            frappe.db.get_value('Customer', frm.doc.customer, 'customer_credits')
            .then(r => {
                if (r.message.customer_credits != 'blocked'){
                    frm.add_custom_button(__("Allocate credit"), function() {
                        allocate_credits(frm);
                    });
                }
            })
        };
        if ((frm.doc.docstatus == 0) && (frm.doc.total_customer_credit > 0)) {
            frm.add_custom_button(__("Clear credit"), function() {
                clear_credits(frm);
            });
        }
        if (frm.doc.docstatus > 0) {
            frm.add_custom_button(__("Clone"), function() {
                clone(frm);
            });
        };
        if ((frm.doc.docstatus == 1) && (frm.doc.outstanding_amount > 0)) {
            frm.add_custom_button(__("Against Expense Account"), function() {
                close_against_expense(frm);
            }, __("Close"));
        };
        if (frm.doc.__islocal) {
            get_exchange_rate(frm);

            cur_frm.set_value("invoice_sent_on", null );        // fresh document cannot be sent out (in case duplicate, ... reset)
        }
        if ((frm.doc.docstatus === 1) && (!frm.doc.is_return) && (!frm.doc.invoice_sent_on)) {
            frm.add_custom_button(__("Transmit"), function() {
                transmit_invoice(frm);
            });
        }
        if (frm.doc.docstatus === 1) {
            frm.add_custom_button(__("ZUGFeRD XML"), function() {
                download_zugferd_xml(frm);
            });
        }
        if (!frm.doc.__islocal) {
            fetch_accounting_notes(frm);
        }

        // if (frm.doc.docstatus === 2 && frm.doc.web_order_id) {
        //     frm.add_custom_button(__("Search valid version"), function() {
        //         frappe.set_route("List", "Sales Invoice", {"web_order_id": frm.doc.web_order_id, "docstatus": 1});
        //     });
        // }

        if (!frm.doc.__islocal) {
            frm.add_custom_button("Related Documents", function () {
                if (frm.doc.is_return) {
                    frappe.set_route("query-report", "Sales Document Overview", {
                        "web_order_id": frm.doc.web_order_id || ""
                    });
                }
                else {
                    frappe.set_route("query-report", "Sales Document Overview", {
                        "web_order_id": frm.doc.web_order_id || "",
                        "document_id": frm.doc.name
                    });
                }
            }, __("View"));
        }

        if (
            frm.doc.docstatus === 1 &&
            !frm.doc.is_return &&
            frm.doc.total_customer_credit > 0
        ) {
            frm.add_custom_button(__("Change Credit Accounts"), function() {
                //frappe.msgprint(__("Coming soon"));
                open_change_credit_accounts_dialog(frm);
            });
        }

        hide_in_words();

        if (frm.doc.amended_from && frm.doc.docstatus == 0) {
            // lock company and naming series fields to prevent changes
            frm.set_df_property("company", "read_only", true);
            frm.set_df_property("naming_series", "read_only", true);
        }

        var time_out = 500;
        if (frm.doc.items)
        {
           time_out += frm.doc.items.length * 100;
        }

        if (frm.doc.__islocal) {
            setTimeout(function () {
                check_prevdoc_rates(cur_frm);
            }, time_out);
        }
        // Clear Customer Credits on this invoice if it has just been duplicated from another invoice
        if (frm.doc.__islocal && frm.doc.amended_from == null && frm.doc.total_customer_credit != 0) {
            clear_credits(frm);
        }

        // Allow to create only full credit notes with custom function if a customer credit has been applied.
        if ((frm.doc.docstatus === 1) && (frm.doc.is_return === 0) && (frm.doc.total_customer_credit > 0)) {
            setTimeout(function() {
                cur_frm.remove_custom_button(__("Return / Credit Note"), __("Create"));
                cur_frm.add_custom_button(__("Full Return / Credit Note"), function() {
                    full_return(cur_frm);
                }, __("Create"))
            }, 500);
        }
        // clean up the create menu (obsolete functions in the current process landscape)
        setTimeout(function() {
            cur_frm.remove_custom_button(__("Delivery"), __("Create"));
            cur_frm.remove_custom_button(__("Maintenance Schedule"), __("Create"));
            cur_frm.remove_custom_button(__("Subscription"), __("Create"));
        }, 500);

        // allow force cancel
        if ((!frm.doc.__islocal) && (frm.doc.docstatus === 0)) {
            frm.add_custom_button(__("Force Cancel"), function() {
                force_cancel(cur_frm.doc.doctype, cur_frm.doc.name);
            });
        }

        // prepare for company validation
        if (frm.doc.docstatus === 0) {
            cache_company_key(frm);
        }

        // in case of customer credit bookings, display links in the customer credit section
        if ((frm.doc.docstatus === 1) && (frm.doc.total_customer_credit > 0)) {
            display_customer_credit_bookings(frm);
        } else {
            // reset form html, in case of opening the form after a previous credit
            cur_frm.set_df_property('customer_credit_booking_html', 'options', "<div></div>");
        }

        // link intercompany invoice
        if (!frm.doc.__islocal && frm.doc.docstatus == 1 && (frm.doc.po_no || "").startsWith('SO-')) {
            has_intercompany_orders(frm).then(response => {
                if (response.message){
                    frm.dashboard.add_comment("Please also see " + response.message, 'green', true);
                }
            });
        }
    },
    company(frm) {
        set_naming_series(frm);                 // common function

        cache_company_key(frm);                 // prepare for company validation
    },
    before_save(frm) {
        set_income_accounts(frm);
        // set goodwill period to 5 days
        cur_frm.set_value("exclude_from_payment_reminder_until", frappe.datetime.add_days(frm.doc.due_date, 5));
        const sales_order_ids = [...new Set((frm.doc.items || []).filter(row => row.sales_order).map(row => row.sales_order))];
        if (sales_order_ids.length) {
            frappe.call({
                'method': 'microsynth.microsynth.invoicing.reopen_closed_sales_orders_for_invoice_save',
                'args': {
                    'sales_order_ids': sales_order_ids,
                    'sales_invoice_name': frm.doc.name || ''
                },
                'async': false,
                'callback': function(r) {
                    const reopened = (r.message && r.message.reopened_sales_orders) || [];
                    frm._reopened_sales_orders = reopened;
                }
            });
        } else {
            delete frm._reopened_sales_orders;
        }
    },
    after_save(frm) {
        if (!frm._reopened_sales_orders || !frm._reopened_sales_orders.length) {
            return;
        }
        frappe.call({
            'method': 'microsynth.microsynth.invoicing.close_reopened_sales_orders_for_invoice_save',
            'args': {
                'sales_order_ids': frm._reopened_sales_orders
            },
            'callback': function(r) {
                const closed = (r.message && r.message.closed_sales_orders) || frm._reopened_sales_orders;
                frappe.show_alert({
                    message: __('Re-opened and closed again Sales Orders: {0}', [closed.join(', ')]),
                    indicator: 'blue'
                });
            }
        });
        delete frm._reopened_sales_orders;
    },
    is_return(frm) {
        prepare_naming_series(frm);
        setTimeout(() => { set_naming_series(frm); }, 1000);
    },
    posting_date(frm) {
        get_exchange_rate(frm);
    },
    validate(frm) {
        if (!locals.prevdoc_checked && frm.doc.__islocal) {
            frappe.msgprint( __("Please be patient, prices are being checked..."), __("Validation") );
            frappe.validated=false;
        }
        validate_credit_item_not_using_credits(frm);

        validate_company_references(frm);

        frm.doc.items.forEach(function(row) {
            frappe.call({
                'method': 'frappe.client.get_value',
                'args': {
                    'doctype': 'Item',
                    'filters': { 'item_code': row.item_code },
                    'fieldname': ['sales_status']
                },
                'async': false,
                'callback': function(r) {
                    if (r.message) {
                        let status = r.message.sales_status;
                        if (status === "In Preparation" || status === "Discontinued") {
                            frappe.msgprint({
                                'title': __('Check to replace Item'),
                                'message': __('Warning: Item <b>{0}</b> has sales status <b>{1}</b>.', [row.item_code, status]),
                                'indicator': 'orange'
                            });
                        }
                    }
                }
            });
        });
        // block item 6100 on sales invoices together with other items
        let restricted_item = "6100";
        let item_codes = frm.doc.items.map(item => item.item_code);

        if (item_codes.includes(restricted_item) && item_codes.length > 1) {
            frappe.validated=false;
            frappe.throw(__("Item 6100 must be the only item in the Sales Invoice."));
        }
        // block Product Type NGS
        if (frm.doc.product_type === "NGS") {
            frappe.throw(__("Product Type NGS is deprecated. Please use Genetic Analysis instead."))
        }
    },
    before_submit: function(frm) {
        // Prevent default submit until user accepts or rejects changes
        return new Promise((resolve, reject) => {
            frappe.call({
                'method': 'frappe.client.get',
                'args': {
                    'doctype': 'Intercompany Settings'
                },
                'callback': function(res) {
                    const settings = res.message;
                    if (!settings || !settings.companies) return resolve();
                    const invoice_customer = frm.doc.customer;
                    const invoice_company = frm.doc.company;
                    const is_intercompany = settings.companies.some(entry => entry.customer === invoice_customer);
                    if (!is_intercompany) return resolve(); // Not an intercompany transaction → continue as normal
                    // Fetch Item 1008 with item_defaults
                    frappe.call({
                        'method': 'frappe.client.get',
                        'args': {
                            'doctype': 'Item',
                            'name': '1008'
                        },
                        'callback': function(item_res) {
                            const item = item_res.message;
                            if (!item || !item.item_defaults) return resolve();

                            const defaults = item.item_defaults.find(d => d.company === invoice_company);
                            if (!defaults) return resolve();

                            const reference_income_account = defaults.income_account;
                            const reference_expense_account = defaults.expense_account;

                            // Check all items for mismatched accounts
                            let mismatched_items = [];
                            frm.doc.items.forEach(row => {
                                const income_mismatch = row.income_account !== reference_income_account;
                                const expense_mismatch = row.expense_account && row.expense_account !== reference_expense_account;
                                if (income_mismatch || expense_mismatch) {
                                    mismatched_items.push({
                                        'idx': row.idx,
                                        'item_code': row.item_code,
                                        'original_income': row.income_account,
                                        'original_expense': row.expense_account || '',
                                    });
                                }
                            });
                            if (mismatched_items.length === 0) {
                                return resolve(); // No issues, continue with submit
                            }
                            // Show confirmation dialog
                            const message = `<strong>Intercompany invoice</strong> detected, but some Item Accounts differ from the defaults of Item 1008 for Company ${invoice_company}.<br><br>
                                Do you want to <strong>update all Income/Expense Accounts</strong> to match those defaults<strong>?</strong><br><br>
                                The Accounts will be changed to:<br>
                                <ul>
                                <li>Income Account: <code>${reference_income_account}</code></li>
                                <li>Expense Account: <code>${reference_expense_account || '—'}</code></li>
                                </ul>
                                <strong>Affected Items:</strong>
                                <table class="table table-bordered">
                                    <thead>
                                        <tr>
                                            <th>Row</th>
                                            <th>Item Code</th>
                                            <th>Current Income Account</th>
                                            <th>Current Expense Account</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        ${mismatched_items.map(i => `
                                            <tr>
                                                <td>${i.idx}</td>
                                                <td>${i.item_code}</td>
                                                <td>${i.original_income}</td>
                                                <td>${i.original_expense}</td>
                                            </tr>
                                        `).join('')}
                                    </tbody>
                                </table>
                                If you choose <strong>No</strong>, the Sales Invoice will be submitted with the current Accounts <strong>at your own risk</strong>.`;

                            frappe.confirm(
                                message,
                                () => {
                                    // User accepts: update accounts
                                    frm.doc.items.forEach(row => {
                                    row.income_account = reference_income_account;
                                    if (reference_expense_account) {
                                        row.expense_account = reference_expense_account;
                                    }
                                    });
                                frm.save('Submit').catch(err => {
                                    console.error("Save & Submit failed:", err);
                                    frappe.msgprint(__('Submit failed. See console for details.'));
                                    reject();
                                });
                                },
                                () => {
                                    // User rejects: continue with original submit
                                    resolve();
                                }
                            );

                            // Force wider confirm dialog
                            setTimeout(() => {
                                const modals = document.getElementsByClassName('modal-dialog');
                                if (modals.length > 0) {
                                    modals[modals.length - 1].style.width = '800px';
                                }
                            }, 200);
                        }
                    });
                }
            });
        });
    }
});


frappe.ui.form.on('Sales Invoice Item', {
    qty(frm, cdt, cdn) {
        fetch_price_list_rate(frm, cdt, cdn);
    }
});


function has_intercompany_orders(frm) {
    return frappe.call({
        "method": "microsynth.microsynth.utils.has_intercompany_orders",
        "args": {
            "po_no": frm.doc.po_no || null
        }
    });
}


function clear_credits(frm) {
    cur_frm.clear_table("customer_credits");
    cur_frm.set_value("discount_amount", frm.doc.discount_amount - frm.doc.total_customer_credit);
    cur_frm.set_value("total_customer_credit", 0);
    cur_frm.set_value("remaining_customer_credit", 0);
    frappe.show_alert("Customer credits were cleared. Please check invoice and discount percentage before allocating customer credits again.");
}


function clone(frm) {
    frappe.call({
        'method': "microsynth.microsynth.utils.exact_copy_sales_invoice",
        'args': {
            'sales_invoice': frm.doc.name
        },
        'callback': function(r)
        {
            frappe.set_route("Form", "Sales Invoice", r.message)
        }
    });
}


function full_return(frm) {
    frappe.confirm('Are you sure you want to create a <b>submitted</b> Return / Credit Note against<br>' + frm.doc.name + '?',
    () => {
        frappe.call({
            'method': "microsynth.microsynth.credits.create_full_return",
            'args': {
                'sales_invoice': frm.doc.name
            },
            'freeze': true,
            'freeze_message': __("Creating full credit note..."),
            'callback': function(r)
            {
                cur_frm.reload_doc();
                frappe.show_alert( __("A Return has been created. Please create a new Invoice.") );
            }
        })
    }, () => {
        frappe.show_alert('Did not create a Return / Credit Note');
    });
}


function create_cn_and_invoice_draft(frm) {
    // Calls a server method that creates and submits a credit note,
    // creates a new Sales Invoice with the exact_copy_sales_invoice function (docstatus = 0, inserted) and returns its name.
    // Opens the new Sales invoice.
    frappe.call({
        'method': "microsynth.microsynth.invoicing.create_cn_and_invoice_draft",
        'args': {
            'sales_invoice_id': frm.doc.name
        },
        'freeze': true,
        'freeze_message': __("Creating credit note and new invoice draft..."),
        'callback': function(r) {
            if (r.message && r.message.success && r.message.invoice_draft_id) {
                frappe.set_route("Form", "Sales Invoice", r.message.invoice_draft_id);
            } else if (r.message && !r.message.success && r.message.message) {
                frappe.msgprint(__(r.message.message), __("Error"));
            } else {
                frappe.msgprint(__("An unknown error occurred while creating the Credit Note and new Sales Invoice Draft. Please contact IT App."), __("Error"));
            }
        }
    });
}

// function allocate_credits(frm) {
//     if (!contains_credit_item(frm)) {
//         frappe.call({
//             'method': "microsynth.microsynth.credits.allocate_credits_to_invoice",
//             'args': {
//                 'sales_invoice': frm.doc.name
//             },
//             'callback': function(r)
//             {
//                 cur_frm.reload_doc();
//                 frappe.show_alert( __("allocated credits") );
//             }
//         });
//     } else {
//         frappe.msgprint( __("Please do not apply a customer credit to create a new customer credit"), __("Allocate credits") );
//     }
// }

function allocate_credits(frm) {
    if (!contains_credit_item(frm)) {
        // Show a dialog that shows available Credit Accounts
        frappe.call({
                'method': "microsynth.microsynth.credits.get_available_credit_accounts",
                'args': {
                    'company': frm.doc.company,
                    'currency': frm.doc.currency,
                    'customer': frm.doc.customer
                },
                callback: function(r) {
                    if (r.exc) return;
                    const available_accounts = r.message || [];

                    let html_table = `
                        <div style="max-height: 250px; overflow-y: auto; margin-top: 10px;">
                        <table class="table table-bordered table-sm">
                            <thead>
                                <tr>
                                    <th style="width: 5%; text-align:center;">${__("Select")}</th>
                                    <th style="width: 25%;">${__("Credit Account")}</th>
                                    <th style="width: 35%;">${__("Account Name")}</th>
                                    <th style="width: 20%;">${__("Account Type")}</th>
                                </tr>
                            </thead>
                            <tbody>
                    `;
                    if (available_accounts.length === 0) {
                        html_table += `
                            <tr><td colspan="4" class="text-center text-muted">${__("No active Credit Accounts found")}</td></tr>
                        `;
                    } else {
                        available_accounts.forEach(acc => {
                            html_table += `
                                <tr>
                                    <td style="text-align:center;">
                                        <input type="checkbox" class="credit-account-checkbox" value="${acc.name}">
                                    </td>
                                    <td>${frappe.utils.escape_html(acc.name)}</td>
                                    <td>${frappe.utils.escape_html(acc.account_name || "")}</td>
                                    <td>${frappe.utils.escape_html(acc.account_type || "")}</td>
                                </tr>
                            `;
                        });
                    }
                    html_table += `
                            </tbody>
                        </table>
                        </div>
                    `;
                    const d = new frappe.ui.Dialog({
                        title: __("Select Credit Account to deduct from"),
                        fields: [
                            {
                                fieldtype: "HTML",
                                fieldname: "intro_html",
                                options: `
                                    <p>${__(
                                        "Select one Credit Account to deduct from. This selection overrides the Credit Accounts on the Sales Order intended to deduct from."
                                    )}</p>`
                            },
                            { fieldtype: "HTML", fieldname: "accounts_table", options: html_table },
                        ],
                        primary_action_label: __("Select"),
                        primary_action(values) {
                            // Collect selected Credit Accounts
                            const selected_accounts = [];
                            $(d.$wrapper)
                                .find(".credit-account-checkbox:checked")
                                .each(function() {
                                    selected_accounts.push($(this).val());
                                });
                            if (values.manual_credit_account) {
                                selected_accounts.push(values.manual_credit_account);
                            }
                            if (selected_accounts.length == 0) {
                                frappe.msgprint(__("Please select or enter at least one Credit Account."));
                                return;
                            }
                            // Enter selected Credit account (only one) into Sales Invoice.override_credit_accounts
                            // The field Sales Invoice.override_credit_accounts has Type "Table" and Options "Credit Account Link".
                            // The DocType "Credit Account Link" has a Link field credit_account with Options "Credit Account".
                            frm.clear_table("override_credit_accounts");
                            selected_accounts.forEach(acc_name => {
                                let row = frm.add_child("override_credit_accounts");
                                row.credit_account = acc_name;
                            });
                            frm.refresh_field("override_credit_accounts");

                            cur_frm.save().then(() => {
                                frappe.call({
                                    'method': "microsynth.microsynth.credits.allocate_credits_to_invoice",
                                    'args': {
                                        'sales_invoice': frm.doc.name
                                    },
                                    'async': true,
                                    'freeze': true,
                                    'freeze_message': __("Processing..."),
                                    'callback': function(r)
                                    {
                                        cur_frm.reload_doc();
                                        frappe.show_alert( __("allocated credits") );
                                    }
                                });
                                d.hide();
                            });
                        },
                        secondary_action_label: __("Close"),
                        secondary_action() {
                            return;
                        }
                    });
                    d.show();
                }
            });
    } else {
        frappe.msgprint( __("Please do not apply a customer credit to create a new customer credit"), __("Allocate credits") );
    }
}


function set_income_accounts(frm) {
    frappe.call({
        'method': "microsynth.microsynth.invoicing.get_income_accounts",
        'args': {
            'customer': frm.doc.customer,
            'address': frm.doc.shipping_address_name || frm.doc.customer_address,
            'currency': frm.doc.currency,
            'sales_invoice_items': frm.doc.items
        },
        'async': false,
        'callback': function(r)
        {
            var income_accounts = r.message;
            for (var i = 0; i < cur_frm.doc.items.length; i++) {
                frappe.model.set_value("Sales Invoice Item", cur_frm.doc.items[i].name, "income_account", income_accounts[i]);
            }
        }
    });
}


function close_against_expense(frm) {
    frappe.prompt([
            {
                'fieldname': 'account',
                'fieldtype': 'Link',
                'label': __('Account'),
                'options': 'Account',
                'reqd': 1,
                'get_query': function() {
                    return {
                        filters: {
                            'account_type': 'Expense Account',
                            'company': frm.doc.company
                        }
                    }
                },
                'description': __("Create a Journal Entry and close this receivable position against an expense account")
            }
        ],
        function(values){
            frappe.call({
                'method': "microsynth.microsynth.credits.close_invoice_against_expense",
                'args': {
                    'sales_invoice': frm.doc.name,
                    'account': values.account
                },
                'callback': function(r)
                {
                    cur_frm.reload_doc();
                }
            });
        },
        __('Close Invoice Against Expense Account'),
        __('OK')
    )
}


function get_exchange_rate(frm) {
    if (frm.doc.is_return === 0) {
        frappe.call({
            'method': 'erpnextswiss.erpnextswiss.finance.get_exchange_rate',
            'args': {
                'from_currency': frm.doc.currency,
                'company': frm.doc.company,
                'transaction_date': frm.doc.posting_date
            },
            'callback': function(response) {
                cur_frm.set_value("conversion_rate", response.message);
            }
        });
    }
}


function transmit_invoice(frm) {
    frappe.call({
        'method': 'microsynth.microsynth.invoicing.transmit_sales_invoice',
        'args': {
            'sales_invoice_id': frm.doc.name
        },
        'callback': function(response) {
            cur_frm.reload_doc();
        }
    });
}


// call zugferd to create and download xml
function download_zugferd_xml(frm) {
    var url = "/api/method/microsynth.microsynth.invoicing.download_microsynth_zugferd_xml"
        + "?sales_invoice_name=" + encodeURIComponent(frm.doc.name);
    var w = window.open( frappe.urllib.get_full_url(url) );
    if (!w) {
        frappe.msgprint(__("Please enable pop-ups"));
        return;
    }
}


function check_prevdoc_rates(frm) {
    var dn_details = [];
    if (frm.doc.items)
    {
        for (var i = 0; i < frm.doc.items.length; i++) {
            dn_details.push(frm.doc.items[i].dn_detail);
        }
        frappe.call({
            'method': 'microsynth.microsynth.utils.fetch_price_list_rates_from_prevdoc',
            'args': {
                'prevdoc_doctype': "Delivery Note",
                'prev_items': dn_details
            },
            'callback': function(response) {
                var prevdoc_price_list_rates = response.message;
                for (var i = 0; i < cur_frm.doc.items.length; i++) {
                    if(prevdoc_price_list_rates[i] != null) {
                        frappe.model.set_value(cur_frm.doc.items[i].doctype, cur_frm.doc.items[i].name, "price_list_rate", prevdoc_price_list_rates[i]);
                    }
                }
                locals.prevdoc_checked = true;
            }
        });
    } else {
        locals.prevdoc_checked = true;
    }
}


function open_mail_dialog(frm){
    if (frm.doc.docstatus != 1) {
        frappe.show_alert(__('Cannot email invoice because it is not submitted.'));
    } else if (!frm.doc.invoice_to){
        frappe.show_alert(__('Please enter an Invoice To Contact with a valid email address before opening the mail dialog.'));
    } else {
        frappe.call({
            'method': 'microsynth.microsynth.invoicing.prepare_email_sending',
            'args': {
                'sales_invoice_id': frm.doc.name
            },
            'freeze': true,
            'freeze_message': __("Preparing email..."),
            'callback': function(response) {
                if (response.message){
                    // refresh the document to get the newly attached PDF before opening the mail dialog
                    cur_frm.reload_doc();
                    setTimeout(() => {
                        if (response.message.attachment_count > 1) {
                            frappe.show_alert(__('Multiple attachments found. Please check the attachments before sending.'));
                        }
                        new frappe.erpnextswiss.MailComposer({
                            'doc': cur_frm.doc,
                            'frm': cur_frm,
                            'subject': __("Sales Invoice") + " " + cur_frm.doc.name,
                            'recipients': response.message.email_ids,
                            'cc': "info@microsynth.ch",
                            'attach_document_print': false,
                            'txt': "",
                            'check_all_attachments': response.message.attachment_count == 1,
                            'replace_template': true
                        });
                        // note: once the mail is sent, a communication record is created and this will trigger setting the invoice_sent_on (see hooks.py, doc_events Communication on_insert)
                    }, 1000);
                } else {
                    frappe.show_alert(__('Unexpected error: could not prepare email sending. Please contact IT App.'));
                }
            }
        });
    }
}

function validate_credit_item_not_using_credits(frm) {
    // this function checks that the customer credit item is not paid using a credit
    if ((!frm.doc.is_return) && (frm.doc.total_customer_credit > 0)) {
        // document is not a return and has a customer credit applied
        if (contains_credit_item(frm)) {
            // found a customer credit: not allowed!
            frappe.msgprint( __("Please do not apply a customer credit to create a new customer credit"), __("Validaton") );
            frappe.validated = false;
        }
    }
}

function validate_company_references(frm) {
    if (locals.company_key) {
        let suffix = " - " + locals.company_key;
        // verify income & expense accounts, cost center and warehouse
        if (frm.doc.items) {
            for (let i = 0; i < frm.doc.items.length; i++) {
                if ((frm.doc.items[i].income_account) && (!frm.doc.items[i].income_account.endsWith(suffix))) {
                    frappe.msgprint( __("Invalid income account: {0} does not belong to ").replace("{0}", frm.doc.items[i].income_account) + frm.doc.company, __("Company Validaton") );
                    frappe.validated = false;
                }
                if ((frm.doc.items[i].expense_account) && (!frm.doc.items[i].expense_account.endsWith(suffix))) {
                    frappe.msgprint( __("Invalid expense account: {0} does not belong to ").replace("{0}", frm.doc.items[i].expense_account) + frm.doc.company, __("Company Validaton") );
                    frappe.validated = false;
                }
                if ((frm.doc.items[i].cost_center) && (!frm.doc.items[i].cost_center.endsWith(suffix))) {
                    frappe.msgprint( __("Invalid cost center: {0} does not belong to ").replace("{0}", frm.doc.items[i].cost_center) + frm.doc.company, __("Company Validaton") );
                    frappe.validated = false;
                }
                if ((frm.doc.items[i].warehouse) && (!frm.doc.items[i].warehouse.endsWith(suffix))) {
                    frappe.msgprint( __("Invalid warehouse: {0} does not belong to ").replace("{0}", frm.doc.items[i].warehouse) + frm.doc.company, __("Company Validaton") );
                    frappe.validated = false;
                }
            }
        }

        // verify taxes and charges
        if ((frm.doc.taxes_and_charges) && (!frm.doc.taxes_and_charges.endsWith(suffix))) {
            frappe.msgprint( __("Invalid taxes and charges template: {0} does not belong to ").replace("{0}", frm.doc.taxes_and_charges) + frm.doc.company, __("Company Validaton") );
            frappe.validated = false;
        }
        if (frm.doc.taxes) {
            for (let i = 0; i < frm.doc.taxes.length; i++) {
                if (!frm.doc.taxes[i].account_head.endsWith(suffix)) {
                    frappe.msgprint( __("Invalid tax account: {0} does not belong to ").replace("{0}", frm.doc.taxes[i].account_head) + frm.doc.company, __("Company Validaton") );
                    frappe.validated = false;
                }
            }
        }
        // verify debtor
        if ((frm.doc.debit_to) && (!frm.doc.debit_to.endsWith(suffix))) {
            frappe.msgprint( __("Invalid debit to account {0}: does not belong to ").replace("{0}", frm.doc.debit_to) + frm.doc.company, __("Company Validaton") );
            frappe.validated = false;
        }
    } else {
        console.log("Company reference validation not possible: company key missing (this should not happen)");
    }
}

function contains_credit_item(frm) {
    for (var i = 0; i < (frm.doc.items || []).length; i++) {
        if (frm.doc.items[i].item_code === "6100") {
            return true;
        }
    }
    return false;
}

function create_accounting_note(frm) {
    if (cur_frm.is_dirty()) {
        frappe.msgprint( __("Please save your unsaved changes first."), __(Information) );
    } else {
        frappe.call({
            'method': 'microsynth.microsynth.report.accounting_note_overview.accounting_note_overview.create_accounting_note',
            'args': {
                'date': frappe.datetime.get_today(),
                'note': frm.doc.customer_name,
                'reference_doctype': frm.doc.doctype,
                'reference_name': frm.doc.name,
                'amount': frm.doc.grand_total,
                'account': frm.doc.debit_to,
                'currency': frm.doc.currency
            },
            'callback': function (r) {
                var doc = r.message;
                frappe.model.sync(doc);
                frappe.set_route("Form", doc.doctype, doc.name);
            }
        });
    }
}

function cache_company_key(frm) {
    if (frm.doc.company) {
        frappe.call({
            'method': "frappe.client.get",
            'args': {
                'doctype': 'Company',
                'name': frm.doc.company
            },
            'callback': function(r)
            {
                locals.company_key = r.message.abbr;
            }
        });
    }
}

function display_customer_credit_bookings(frm) {
    frappe.call({
        'method': 'microsynth.microsynth.credits.get_linked_customer_credit_bookings',
        'args': {
            'sales_invoice': frm.doc.name
        },
        'callback': function (r) {
            if (r.message) {
                let html = r.message.html;
                cur_frm.set_df_property('customer_credit_booking_html', 'options', html);
            } else {
                cur_frm.set_df_property('customer_credit_booking_html', 'options', "<div></div>");
            }
        }
    });
}

function open_change_credit_accounts_dialog(frm) {
    frappe.call({
        'method': "microsynth.microsynth.credits.get_available_credit_accounts",
        'args': {
            'company': frm.doc.company,
            'currency': frm.doc.currency,
            'customer': frm.doc.customer
        },
        callback: function(r) {
            if (r.exc) return;
            const available_accounts = r.message || [];

            let html_table = `
                <div style="max-height: 250px; overflow-y: auto; margin-top: 10px;">
                <table class="table table-bordered table-sm">
                    <thead>
                        <tr>
                            <th style="width: 5%; text-align:center;">${__("Select")}</th>
                            <th style="width: 25%;">${__("Credit Account")}</th>
                            <th style="width: 35%;">${__("Account Name")}</th>
                            <th style="width: 20%;">${__("Account Type")}</th>
                        </tr>
                    </thead>
                    <tbody>
            `;
            if (available_accounts.length === 0) {
                html_table += `
                    <tr><td colspan="4" class="text-center text-muted">${__("No active Credit Accounts found")}</td></tr>
                `;
            } else {
                available_accounts.forEach(acc => {
                    html_table += `
                        <tr>
                            <td style="text-align:center;">
                                <input type="checkbox" class="credit-account-checkbox" value="${acc.name}">
                            </td>
                            <td>${frappe.utils.escape_html(acc.name)}</td>
                            <td>${frappe.utils.escape_html(acc.account_name || "")}</td>
                            <td>${frappe.utils.escape_html(acc.account_type || "")}</td>
                        </tr>
                    `;
                });
            }
            html_table += `
                    </tbody>
                </table>
                </div>
            `;
            const d = new frappe.ui.Dialog({
                title: __("Other Credit Account"),
                fields: [
                    {
                        fieldtype: "HTML",
                        fieldname: "intro_html",
                        options: `
                            <p>${__(
                                "Select another Credit Account to return this Sales Invoice by a Credit Note and create a new Sales Invoice."
                            )}</p>`
                    },
                    { fieldtype: "HTML", fieldname: "accounts_table", options: html_table },
                    { fieldtype: "Section Break" },
                    {
                        fieldtype: "Link",
                        fieldname: "manual_credit_account",
                        label: __("Unlisted Credit Account"),
                        options: "Credit Account",
                        get_query: () => ({
                            filters: {
                                company: frm.doc.company,
                                currency: frm.doc.currency,
                                status: "Active"
                            }
                        }),
                        description: __("Optionally specify another Active Credit Account of the same Company and currency.")
                    }
                ],
                primary_action_label: __("Select"),
                primary_action(values) {
                    // Collect selected Credit Accounts
                    const selected_accounts = [];
                    $(d.$wrapper)
                        .find(".credit-account-checkbox:checked")
                        .each(function() {
                            selected_accounts.push($(this).val());
                        });

                    if (values.manual_credit_account) {
                        selected_accounts.push(values.manual_credit_account);
                    }

                    if (selected_accounts.length === 0) {
                        frappe.msgprint(__("Please select or enter at least one Credit Account."));
                        return;
                    }

                    frappe.call({
                        method: "microsynth.microsynth.credits.change_si_credit_accounts",
                        args: {
                            sales_invoice: frm.doc.name,
                            new_credit_accounts: selected_accounts
                        },
                        freeze: true,
                        freeze_message: __("Processing..."),
                        callback: function(r) {
                            if (!r.exc && r.message) {
                                frappe.show_alert({
                                    message: __("New Sales Invoice created: {0}", [
                                        `<a href="/app/sales-invoice/${r.message}" target="_blank">${r.message}</a>`
                                    ]),
                                    indicator: "green"
                                });
                                frappe.set_route("Form", "Sales Invoice", r.message);
                            }
                        }
                    });
                    d.hide();
                },
                secondary_action_label: __("Close"),
                secondary_action() {
                    return;
                }
            });
            d.show();
        }
    });
}


function change_customer_company(frm) {
    // Show a dialog with a warning "Warning: Changing the Customer and/or Company will remove all references to previous documents (Sales Orders, Delivery Notes). Do you want to continue?"
    // and a field to select a new Customer and a new Company (pre-filled with current values, but changeable). The dialog has two buttons "Yes, change" and "No, keep current Customer and Company".
    // If confirmed:
    // Remove references to Delivery Notes and Sales Orders from items: frm.doc.items.forEach(item => { item.sales_order = null; item.delivery_note = null; });
    // Reset Contact Person to original value (avoid system overrides)
    // Add a comment to the Sales Invoice documenting the change (with old and new Customer and Company)
    const current_customer = frm.doc.customer;
    const current_company = frm.doc.company;

    const dialog = new frappe.ui.Dialog({
        'title': __('Change Customer / Company'),
        'fields': [
            { 'fieldtype': 'HTML', 'fieldname': 'warning_html' },
            {
                'label': __('Customer'),
                'fieldname': 'new_customer',
                'fieldtype': 'Link',
                'options': 'Customer',
                'default': current_customer,
                'reqd': 1,
                'get_query': function() {
                    return {
                        filters: {
                            'disabled': 0
                        }
                    }
                }
            },
            {
                'label': __('Company'),
                'fieldname': 'new_company',
                'fieldtype': 'Link',
                'options': 'Company',
                'default': current_company,
                'reqd': 1
            }
        ],
        'primary_action_label': __('Yes, change'),
        'primary_action'(values) {
            if (
                values.new_customer === current_customer &&
                values.new_company === current_company
            ) {
                frappe.msgprint(__('No changes made.'));
                return;
            }
            dialog.hide();

            const update_invoice = (sales_invoice_name) => {
                frappe.call({
                    'method': 'microsynth.microsynth.invoicing.change_customer_company',
                    'args': {
                        'sales_invoice_name': sales_invoice_name,
                        'new_customer': values.new_customer,
                        'new_company': values.new_company
                    },
                    'freeze': true,
                    'freeze_message': __('Updating...'),
                    'callback': function (r) {
                        if (!r.exc) {
                            if (r.message && r.message.name && r.message.name !== frm.doc.name) {
                                frappe.set_route('Form', 'Sales Invoice', r.message.name);
                            } else {
                                frm.reload_doc();
                            }
                        }
                    }
                });
            };

            if (frm.doc.__islocal) {
                frm.save(null, function (r) {
                    if (r.exc) return;
                    const saved_invoice = r.docs && r.docs[0];
                    if (!saved_invoice || !saved_invoice.name) {
                        frappe.msgprint(__('Could not determine the saved Sales Invoice name.'));
                        return;
                    }
                    update_invoice(saved_invoice.name);
                });
            } else {
                update_invoice(frm.doc.name);
            }
        },
        'secondary_action_label': __('No'),
        'secondary_action'() {
            return;
        }
    });

    dialog.fields_dict.warning_html.$wrapper.html(`
        <div class="alert alert-warning">
            <strong>${__('Warning')}:</strong><br>
            ${__('Changing the Customer and/or Company will remove all references to previous documents (Sales Orders, Delivery Notes). Changing the Company will change the document identifier. Do you want to continue?')}
        </div>
    `);

    dialog.show();
}
