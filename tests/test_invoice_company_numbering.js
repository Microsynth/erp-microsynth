const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

let dialog;
let request;
let route;
let reloads = 0;
const context = {
    __: value => value,
    frappe: {
        ui: {
            form: { on() {} },
            Dialog: class {
                constructor(options) {
                    dialog = this;
                    this.options = options;
                    this.fields_dict = { warning_html: { $wrapper: { html() {} } } };
                }
                show() {}
                hide() {}
            }
        },
        call: options => { request = options; },
        set_route: (...args) => { route = args; },
        msgprint() {}
    }
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, "../microsynth/public/js/sales_invoice.js"), "utf8"), context);

const form = {
    doc: { name: "SI-GOE-26017518", company: "Microsynth Seqlab GmbH", customer: "CUSTOMER" },
    reload_doc() { reloads++; }
};
context.change_customer_company(form);
dialog.options.primary_action({ new_company: "Microsynth AG", new_customer: "CUSTOMER" });
assert.equal(request.args.sales_invoice_name, form.doc.name);
request.callback({ message: { name: "SI-BAL-26000001" } });
assert.deepStrictEqual(route, ["Form", "Sales Invoice", "SI-BAL-26000001"]);
assert.equal(reloads, 0);

request.callback({ message: { name: form.doc.name } });
assert.equal(reloads, 1);
console.log("PASS: invoice company change routes to the new name and reloads unchanged names");