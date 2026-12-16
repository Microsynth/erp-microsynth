const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const requests = [];
const messages = [];
let dialog;
let refreshes = 0;
const context = {
    __: value => value,
    frappe: {
        query_reports: {},
        query_report: { refresh: () => refreshes++ },
        call: options => requests.push(options),
        msgprint: message => messages.push(message),
        ui: {
            Dialog: class {
                constructor(options) {
                    dialog = this;
                    this.options = options;
                    this.fields_dict = { rate: { get_value: () => this.rate } };
                    this.rate = options.fields.find(field => field.fieldname === "rate").default;
                    this.hidden = false;
                }
                show() {}
                hide() { this.hidden = true; }
                submit() {
                    const rateField = this.options.fields.find(field => field.fieldname === "rate");
                    if (rateField.reqd && !this.rate) return;
                    const values = { item_code: "ITEM", price_list: "LIST", qty: 1 };
                    if (this.rate) values.rate = this.rate;
                    this.options.primary_action(values);
                }
            }
        }
    }
};

vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, "../microsynth/microsynth/report/pricing_configurator/pricing_configurator.js"), "utf8"), context);

context.edit_cell("ITEM", "LIST", 1, 10);
dialog.rate = 0;
dialog.submit();
assert.strictEqual(requests.length, 1);
assert.strictEqual(requests[0].args.rate, 0);
assert.strictEqual(dialog.hidden, true);
requests[0].callback();
assert.strictEqual(refreshes, 1);

context.edit_cell("ITEM", "LIST", 1, 10);
dialog.rate = null;
dialog.submit();
assert.strictEqual(requests.length, 1);
assert.strictEqual(dialog.hidden, false);
assert.strictEqual(messages.pop(), "Rate is required");

dialog.rate = 12.5;
dialog.submit();
assert.strictEqual(requests.length, 2);
assert.strictEqual(requests[1].args.rate, 12.5);
assert.strictEqual(dialog.hidden, true);

console.log("PASS: rate dialog accepts zero and positive rates, and rejects blank rates");