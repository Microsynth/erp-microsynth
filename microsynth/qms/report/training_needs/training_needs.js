// Copyright (c) 2026, Microsynth
// For license information, please see license.txt
/* eslint-disable */

frappe.query_reports["Training Needs"] = {
	"filters": [
		{
			"fieldname": "expiring_until",
			"label": __("Expiring until"),
			"fieldtype": "Date",
			"default": frappe.datetime.add_months(frappe.datetime.get_today(), 2),
			"reqd": 1
		},
		{
			"fieldname": "company",
			"label": __("Company"),
			"fieldtype": "Link",
			"options": "Company"
		},
		{
			"fieldname": "department",
			"label": __("Department"),
			"fieldtype": "Link",
			"options": "Department"
		},
		{
			"fieldname": "employee",
			"label": __("Employee"),
			"fieldtype": "Link",
			"options": "Employee"
		},
		{
			"fieldname": "training_template",
			"label": __("QM Training Template"),
			"fieldtype": "Link",
			"options": "QM Training Template"
		},
		{
			"fieldname": "show_valid",
			"label": __("Show valid trainings"),
			"fieldtype": "Check",
			"default": 0
		}
	],
	"formatter": function (value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (column.fieldname !== "training_status" || !data) {
			return value;
		}
		const colors = {
			"Missing": "red",
			"No User": "red",
			"Expired": "red",
			"Renewal Due": "orange",
			"Valid": "green"
		};
		return '<span style="color: ' + (colors[data.training_status] || "inherit") + ';">' + value + '</span>';
	}
};
