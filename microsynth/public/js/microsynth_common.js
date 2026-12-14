/* common functions */

function get_system_user_query(exclude_user) {
    return function() {
        const filters = {};
        if (exclude_user) {
            filters.exclude_user = exclude_user;
        }
        return {
            query: 'microsynth.qms.queries.system_user_query',
            filters: filters
        };
    };
}

// naming series automation
function prepare_naming_series(frm) {
    locals.naming_series_map = null;
    // cache naming series
    frappe.call({
        'method': 'microsynth.microsynth.naming_series.get_naming_series',
        'args': {
            'doctype': (frm.doc.doctype === "Sales Invoice" && frm.doc.is_return === 1) ? "Credit Note" : frm.doc.doctype
        },
        'callback': function (r) {
            locals.naming_series_map = r.message;
        }
    });
    if (!frm.doc.__islocal) {
        // lock company on saved records (prevent change due to naming series)
        cur_frm.set_df_property('company', 'read_only', 1);
    }
}

function set_naming_series(frm) {
    if (locals.naming_series_map) {
        cur_frm.set_value("naming_series", locals.naming_series_map[frm.doc.company]);
    } else {
        setTimeout(() => { set_naming_series(frm); }, 1000);
    }
}

// mark navbar in specific colour
window.onload = async function () {
    await sleep(1000);
    var navbars = document.getElementsByClassName("navbar");
    if (navbars.length > 0) {
        if (window.location.hostname.includes("erp-test")
            || (window.location.hostname.includes("erp2025"))
            || (window.location.hostname.includes("localhost"))
            || (window.location.hostname.includes("192.0.0.90"))) {
            navbars[0].style.backgroundColor = "#e65023";
        }
    }
}


function sleep(milliseconds) {
   return new Promise(resolve => setTimeout(resolve, milliseconds));
}

function hide_quotation_create_buttons_on_customer_dashboards() {
    const form_dashboard = frappe.ui?.form?.Dashboard;
    if (!form_dashboard || form_dashboard.prototype.microsynth_quotation_button_patched) {
        return;
    }
    const after_refresh = form_dashboard.prototype.after_refresh;
    form_dashboard.prototype.after_refresh = function () {
        after_refresh.call(this);
        if (["Contact", "Customer"].includes(this.frm.doctype)) {
            this.links_area.body
                .find('.btn-new[data-doctype="Quotation"]')
                .addClass("hidden");
        }
    };
    form_dashboard.prototype.microsynth_quotation_button_patched = true;
}
hide_quotation_create_buttons_on_customer_dashboards();

// hide chart buttons on reports
function hide_chart_buttons() {
    setTimeout(function() {
        frappe.query_report.page.remove_inner_button( __("Set Chart") );
        frappe.query_report.page.remove_inner_button( __("Hide Chart") );
    }, 500);
}

// hide column filters on reports
function hide_column_filters() {
    let container = document.getElementsByClassName("page-content");
    const hide_column_filter_style = document.createElement("style");
    hide_column_filter_style.innerHTML = `
        .dt-header .dt-row[data-is-filter] {
          display: none !important;
        }
    `
    for (let i = 0; i < container.length; i++) {
        container[i].appendChild(hide_column_filter_style);
    }
}

function hide_in_words() {
    // remove in words (because customisation and setting both do not apply)
    cur_frm.set_df_property('in_words', 'hidden', 1);
    cur_frm.set_df_property('base_in_words', 'hidden', 1);
    // this all does not work on base_in_words :-( last resort
    $("[data-fieldname='base_in_words']").hide();
}

// access protection: disable removing attachments
function access_protection() {
    // disable all attachments
    var styleSheet = document.createElement("style");
    styleSheet.innerText = ".attachment-row .remove-btn { display: none !important; }";
    document.head.appendChild(styleSheet);
}

// this function voids the above access protection
function remove_access_protection() {
    $('style').remove();
}


function force_cancel(dt, dn) {
    frappe.confirm(
        __("Are you sure that you want to set this draft directly to the cancelled state?"),
        function () {
            // yes
            frappe.call({
                'method': 'microsynth.microsynth.utils.force_cancel',
                'args': {
                    'dt': dt,
                    'dn': dn
                },
                callback: function(r){
                    cur_frm.reload_doc();
                }
            });
        },
        function () {
            // no: do nothing
        }
    );
}

// this is embedded in doctype_list.js functions to clear all filters
function clear_filters() {
    var standard_filters = {};
    var fields = frappe.meta.docfield_list[cur_list.meta.name];
    for (var i = 0; i < fields.length; i++) {
        if (fields[i].in_standard_filter === 1) {
            standard_filters[fields[i].fieldname] = '';
        }
    }
    frappe.set_route("List", cur_list.meta.name, standard_filters);
}

function fetch_accounting_notes(frm) {
    frappe.call({
        'method': 'microsynth.microsynth.doctype.accounting_note.accounting_note.get_accounting_notes_html',
        'args': {
            'reference_name': frm.doc.name
        },
        'callback': function (response) {
            frm.dashboard.add_comment(response.message, 'yellow', true);
        }
    });
}

// this is a handler function that prevents anything from being dropped on a form
function stop_drop(event) {
    event.stopImmediatePropagation();
}
