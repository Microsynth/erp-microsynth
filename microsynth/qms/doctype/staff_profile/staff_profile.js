// Copyright (c) 2026, Microsynth
// For license information, please see license.txt

frappe.ui.form.on('Staff Profile', {
    setup: function(frm) {
        frm.fields_dict.competencies.grid.get_field('competency').get_query = function() {
            return {
                filters: {
                    status: 'Valid',
                    docstatus: 1
                }
            };
        };
    },

    refresh: function(frm) {
        bind_competency_instruction_grid_click(frm);
        sync_competency_instruction_buttons(frm);

        if (!frm.is_new() && frm.doc.docstatus === 0 && (!frm.doc.status || frm.doc.status === 'Draft') && frm.perm[0].write) {
            frm.add_custom_button(__('from Employee Department(s)'), function() {
                add_department_competencies(frm);
            }, __('Add Competencies'));
            frm.add_custom_button(__('from Staff Profile Template'), function() {
                prompt_template_competencies(frm);
            }, __('Add Competencies'));
        }
        if (frm.doc.docstatus === 1 && frm.doc.status !== "To Sign") {
            frm.page.clear_primary_action();
        }
        if (frm.doc.docstatus === 1 && frm.doc.status === "Valid") {
            frm.add_custom_button(__('New Version'), function() {
                create_new_version(frm);
            }, __('Create'));
        }
        if (frm.doc.docstatus === 1 && frm.doc.status === "To Sign") {
            show_signing_banner(frm);
            add_sign_button_if_allowed(frm);
        }
    },

    before_submit: function(frm) {
        if (frm.doc.confirm_valid_staff_profile_replacement) {
            delete frm.doc.confirm_valid_staff_profile_replacement;
            return;
        }
        frappe.validated = false;

        return new Promise((resolve, reject) => {
            frappe.call({
                'method': 'microsynth.qms.doctype.staff_profile.staff_profile.has_valid_staff_profile',
                'args': {
                    'employee': frm.doc.employee,
                    'current_name': frm.doc.name
                },
                'callback': function(response) {
                    const has_valid = response.message && response.message.has_valid;
                    if (!has_valid) {
                        frappe.validated = true;
                        resolve();
                        return;
                    }
                    frappe.confirm(
                        __('A valid Staff Profile already exists for this employee. If you continue, the previous valid profile will be archived when this one becomes valid. Continue?'),
                        function() {
                            frm.doc.confirm_valid_staff_profile_replacement = 1;
                            frappe.validated = true;
                            resolve();
                        },
                        function() {
                            frappe.msgprint(__('Submission cancelled.'));
                            reject();
                        }
                    );
                }
            });
        });
    }
});


function add_department_competencies(frm) {
    if (!frm.doc.employee) {
        frappe.msgprint(__('Please select an Employee first.'));
        return;
    }
    const employee = frm.doc.employee;
    frappe.call({
        'method': 'microsynth.qms.doctype.staff_profile.staff_profile.get_department_competencies',
        'args': { 'docname': frm.doc.name, 'employee': employee },
        'callback': function(response) {
            if (frm.doc.employee !== employee) {
                return;
            }
            const assigned = new Set((frm.doc.competencies || []).map(row => row.competency));
            const competencies = (response.message || []).filter(row => !assigned.has(row.name));
            if (!competencies.length) {
                frappe.msgprint(__('No additional valid competencies are available for this employee\'s departments.'));
                return;
            }
            const dialog = new frappe.ui.Dialog({
                title: __('Add Competencies from Employee Department(s)'),
                size: 'large',
                fields: [{ fieldname: 'competency_selection', fieldtype: 'HTML' }],
                primary_action_label: __('Add'),
                primary_action: function() {
                    if (frm.doc.employee !== employee || frm.doc.docstatus !== 0 || (frm.doc.status && frm.doc.status !== 'Draft')) {
                        frappe.msgprint(__('The Staff Profile has changed. Please reopen the competency selection.'));
                        dialog.hide();
                        return;
                    }
                    const existing = new Set((frm.doc.competencies || []).map(row => row.competency));
                    let added = false;
                    $list.find('input:checked').each(function() {
                        const competency = competencies[Number($(this).val())];
                        if (existing.has(competency.name)) {
                            return;
                        }
                        frm.add_child('competencies', {
                            competency: competency.name,
                            competency_title: competency.title,
                            status: 'Planned',
                            responsibility_role: 'Main'
                        });
                        existing.add(competency.name);
                        added = true;
                    });
                    if (added) {
                        frm.dirty();
                        frm.refresh_field('competencies');
                        sync_competency_instruction_buttons(frm);
                    }
                    dialog.hide();
                }
            });
            const $wrapper = dialog.fields_dict.competency_selection.$wrapper;
            const $actions = $('<div class="clearfix" style="margin-bottom: 12px;"></div>').appendTo($wrapper);
            const $list = $('<div style="max-height: 55vh; overflow-y: auto;"></div>').appendTo($wrapper);
            $('<button type="button" class="btn btn-default btn-sm"></button>')
                .text(__('Select all')).appendTo($actions)
                .on('click', () => $list.find('input').prop('checked', true));
            $('<button type="button" class="btn btn-default btn-sm" style="margin-left: 8px;"></button>')
                .text(__('Deselect all')).appendTo($actions)
                .on('click', () => $list.find('input').prop('checked', false));

            competencies.forEach((competency, index) => {
                const $label = $('<label style="display: flex; align-items: baseline; gap: 8px; padding: 8px; border-bottom: 1px solid #eee; font-weight: normal; cursor: pointer;"></label>')
                    .appendTo($list);
                $('<input type="checkbox">').val(index).appendTo($label);
                const $text = $('<span></span>').appendTo($label);
                $('<strong></strong>').text(competency.title || competency.name).appendTo($text);
                $('<small class="text-muted" style="display: block;"></small>').text(competency.name).appendTo($text);
            });
            dialog.show();
        }
    });
}


function prompt_template_competencies(frm) {
    frappe.prompt([
        {
            fieldname: 'template_name',
            fieldtype: 'Link',
            label: __('Staff Profile Template'),
            options: 'Staff Profile Template',
            reqd: 1,
            get_query: function() {
                return {
                    filters: {
                        disabled: 0
                    }
                };
            }
        }
    ], function(values) {
        if (!values.template_name) {
            return;
        }
        add_template_competencies(frm, values.template_name);
    }, __('Select Staff Profile Template'), __('Add Competencies'));
}


function add_template_competencies(frm, template_name) {
    if (!frm.doc.employee) {
        frappe.msgprint(__('Please select an Employee first.'));
        return;
    }
    const employee = frm.doc.employee;
    validate_staff_profile_template(template_name, function(validatedTemplateName) {
        frappe.call({
            'method': 'microsynth.qms.doctype.staff_profile.staff_profile.get_template_competencies',
            'args': {
                'docname': frm.doc.name,
                'template_name': validatedTemplateName
            },
            'callback': function(response) {
                if (frm.doc.employee !== employee || frm.doc.docstatus !== 0 || (frm.doc.status && frm.doc.status !== 'Draft')) {
                    frappe.msgprint(__('The Staff Profile has changed. Please reopen the template competency action.'));
                    return;
                }
                const data = response.message || {};
                const competencies = (data.competencies || []).filter(function(competency) {
                    return !((frm.doc.competencies || []).map(row => row.competency).includes(competency.competency));
                });
                let added = 0;

                competencies.forEach(function(competency) {
                    if (!competency.competency) {
                        return;
                    }

                    frm.add_child('competencies', competency);
                    added += 1;
                });
                if (!added) {
                    frappe.msgprint(
                        __('No additional valid competencies are available from Staff Profile Template {0}.', [data.template_title || data.template_name || template_name])
                    );
                    return;
                }
                frm.dirty();
                frm.refresh_field('competencies');
                sync_competency_instruction_buttons(frm);
            }
        });
    });
}


function validate_staff_profile_template(template_name, callback) {
    frappe.call({
        'method': 'microsynth.qms.doctype.staff_profile_template.staff_profile_template.validate_template_for_staff_profile',
        'args': {
            'template_name': template_name
        },
        'callback': function(response) {
            const result = response.message || {};
            if (!result.valid) {
                frappe.msgprint({
                    title: __('Invalid Competencies'),
                    message: result.message || __('This template has invalid competencies.'),
                    indicator: 'red'
                });
                return;
            }
            callback(template_name);
        }
    });
}


function bind_competency_instruction_grid_click(frm) {
    const grid = frm.fields_dict && frm.fields_dict.competencies && frm.fields_dict.competencies.grid;
    if (!grid) {
        return;
    }
    const $table = grid.wrapper || grid.grid_rows;
    if (!$table) {
        return;
    }
    grid.wrapper.off('click', '[data-fieldname="instruction"]');
    grid.wrapper.on('click', '[data-fieldname="instruction"]', function(event) {
        const $row = $(this).closest('.grid-row');
        const row_name = $row.attr('data-name');
        const row = row_name && grid.grid_rows_by_docname ? grid.grid_rows_by_docname[row_name] : null;
        if (!row || !row.doc) {
            return;
        }
        console.log('grid instruction click', row.doc.name);
        open_competency_instruction_dialog(frm, 'Competency Assignment', row.doc.name);
        event.preventDefault();
        event.stopPropagation();
    });
}


function open_competency_instruction_dialog(frm, cdt, cdn) {
    const row = locals[cdt] && locals[cdt][cdn];
    if (!row) {
        console.warn('Competency Assignment row not found', { cdt, cdn, frm: frm && frm.doc && frm.doc.name });
        return;
    }
    frappe.call({
        'method': 'microsynth.qms.doctype.competency_instruction.competency_instruction.has_submitted_instruction_for_assignment',
        'args': {
            'competency_assignment': row.name
        },
        'callback': function(response) {
            if (response.message) {
                frappe.msgprint({
                    title: __('Instruction already exists'),
                    message: __('A submitted Competency Instruction already exists for this Competency Assignment.'),
                    indicator: 'orange'
                });
                return;
            }
            // The server throws an explanatory message if the current user may not confirm this instruction.
            frappe.call({
                'method': 'microsynth.qms.doctype.competency_instruction.competency_instruction.check_instruction_authorization',
                'args': {
                    'competency_assignment': row.name
                },
                'callback': function(authorization) {
                    if (authorization.message) {
                        confirm_instruction_creation_if_optional(frm, row);
                    }
                }
            });
        }
    });
}


function confirm_instruction_creation_if_optional(frm, row) {
    get_on_the_job_instruction_requirement(row, function(requiresInstruction) {
        if (requiresInstruction) {
            show_instruction_prompt(frm.doc.employee || '', row, frm);
            return;
        }
        frappe.confirm(
            __('The linked Competency does not require an On-the-Job Instruction. Do you want to create a Competency Instruction anyway?'),
            function() {
                show_instruction_prompt(frm.doc.employee || '', row, frm);
            }
        );
    });
}


function get_on_the_job_instruction_requirement(row, callback) {
    if (!row || !row.competency) {
        callback(false);
        return;
    }
    if (row.requires_on_the_job_instruction === 0 || row.requires_on_the_job_instruction === 1) {
        callback(Boolean(row.requires_on_the_job_instruction));
        return;
    }
    frappe.call({
        'method': 'microsynth.qms.doctype.competency.competency.get_on_the_job_instruction_requirements',
        'args': {
            'competency_names': [row.competency]
        },
        'callback': function(response) {
            const requirements = response.message || {};
            row.requires_on_the_job_instruction = requirements[row.competency] ? 1 : 0;
            callback(Boolean(row.requires_on_the_job_instruction));
        }
    });
}


function refresh_competency_assignment_row(frm, assignment_name, fallback_instruction_name) {
    if (!frm || !assignment_name) {
        return;
    }
    frappe.call({
        'method': 'microsynth.qms.doctype.competency_instruction.competency_instruction.get_assignment_refresh_data',
        'args': {
            'competency_assignment': assignment_name
        },
        'callback': function(response) {
            const updated_row = response && response.message;
            const local_row = locals['Competency Assignment'] && locals['Competency Assignment'][assignment_name];
            if (!local_row) {
                return;
            }
            local_row.status = updated_row && updated_row.status ? updated_row.status : local_row.status;
            local_row.competency_instruction = (
                updated_row && updated_row.competency_instruction
            ) || fallback_instruction_name || local_row.competency_instruction || '';

            frm.refresh_field('competencies');
        }
    });
}


function show_instruction_prompt(trainee_default, row, frm) {
    frappe.call({
        'method': 'frappe.client.get',
        'args': {
            'doctype': 'Employee',
            'name': trainee_default || ''
        },
        'callback': function(response) {
            const trainee_name = (response && response.message && response.message.employee_name) || '';
            frappe.prompt([
                {
                    fieldname: 'instructor',
                    fieldtype: 'Link',
                    label: __('Instructor'),
                    options: 'User',
                    reqd: 1,
                    default: frappe.session.user,
                    read_only: 1
                },
                {
                    fieldname: 'date',
                    fieldtype: 'Date',
                    label: __('Date'),
                    reqd: 1,
                    default: frappe.datetime.get_today()
                },
                {
                    fieldtype: 'Column Break'
                },
                {
                    fieldname: 'trainee',
                    fieldtype: 'Link',
                    label: __('Trainee'),
                    options: 'Employee',
                    reqd: 1,
                    default: trainee_default,
                    read_only: 1
                },
                {
                    fieldname: 'trainee_name',
                    fieldtype: 'Data',
                    label: __('Trainee Name'),
                    read_only: 1,
                    default: trainee_name
                },
                {
                    fieldtype: 'Section Break'
                },
                {
                    // Must match INSTRUCTION_STATEMENT in competency_instruction.py, which is stored in the remarks.
                    fieldname: 'statement',
                    fieldtype: 'Small Text',
                    label: __('Statement'),
                    read_only: 1,
                    default: 'On-the-job instruction has been successfully completed. The practical competence for the specified activity has been assessed and achieved.'
                },
                {
                    fieldname: 'remarks',
                    fieldtype: 'Small Text',
                    label: __('Remarks')
                }
            ], function(values) {
                frappe.call({
                    'method': 'microsynth.qms.doctype.competency_instruction.competency_instruction.create_and_submit_instruction',
                    'args': {
                        'date': values.date,
                        'trainee': values.trainee,
                        'competency_assignment': row.name,
                        'remarks': values.remarks || ''
                    },
                    'callback': function(response) {
                        const name = response && response.message;
                        if (!name) {
                            frappe.msgprint({
                                title: __('Instruction could not be submitted'),
                                message: __('The server did not return a document name.'),
                                indicator: 'red'
                            });
                            return;
                        }
                        refresh_competency_assignment_row(frm, row.name, name);
                    }
                });
            }, __('Confirm Instruction'), __('Submit'));
        }
    });
}


function sync_competency_instruction_buttons(frm) {
    const rows = frm.doc.competencies || [];
    const competencyNames = [...new Set(rows.map(row => row.competency).filter(Boolean))];
    if (!competencyNames.length) {
        rows.forEach(row => {
            row.requires_on_the_job_instruction = 0;
            row.competency_instruction = row.competency_instruction || '';
        });
        frm.fields_dict.competencies.grid.refresh();
        return;
    }
    frappe.call({
        'method': 'microsynth.qms.doctype.competency.competency.get_on_the_job_instruction_requirements',
        'args': {
            'competency_names': competencyNames
        },
        'callback': function(response) {
            const requirements = response.message || {};
            rows.forEach(row => {
                row.requires_on_the_job_instruction = requirements[row.competency] ? 1 : 0;
            });
            rows.forEach(row => {
                if (!row.name) {
                    return;
                }
                frappe.call({
                    'method': 'microsynth.qms.doctype.competency_instruction.competency_instruction.get_linked_instruction_for_assignment',
                    'args': { 'competency_assignment': row.name },
                    'callback': function(link_response) {
                        const linked = link_response && link_response.message;
                        row.competency_instruction = linked || row.competency_instruction || '';
                    }
                });
            });
            frm.fields_dict.competencies.grid.refresh();
        }
    });
}


function show_signing_banner(frm) {
    let missing_signature = [];

    if (!frm.doc.employee_signed_on || !frm.doc.employee_user || !frm.doc.employee_signature) {
        missing_signature.push(__('Employee'));
    }
    if (!frm.doc.process_owner_signed_on || !frm.doc.process_owner || !frm.doc.process_owner_signature) {
        missing_signature.push(__('Process Owner'));
    }
    console.log('Missing signatures:', missing_signature);
    frm.dashboard.clear_comment();
    if (missing_signature.length > 0) {
        frm.dashboard.add_comment(
            __('<b>Missing signature:</b> ') + missing_signature.join(', '),
            'red',
            true
        );
    }
}


function add_sign_button_if_allowed(frm) {
    frappe.call({
        'method': 'microsynth.qms.doctype.staff_profile.staff_profile.get_signing_users',
        'args': {
            'employee': frm.doc.employee
        },
        'callback': function(response) {
            const data = response.message || {};
            const employee_user = data.employee_user;
            const process_owner = data.process_owner;
            const current_user = frappe.session.user;

            if (current_user === employee_user && !frm.doc.employee_signed_on) {
                frm.page.clear_primary_action();
                frm.page.set_primary_action(__('Sign'), function() {
                    sign_staff_profile(frm, 'employee');
                });
                return;
            }
            if (current_user === process_owner && !frm.doc.process_owner_signed_on) {
                frm.page.clear_primary_action();
                frm.page.set_primary_action(__('Sign'), function() {
                    sign_staff_profile(frm, 'process_owner');
                });
            }
        }
    });
}


function sign_staff_profile(frm, role) {
    frappe.prompt(
        [
            { fieldname: 'password', fieldtype: 'Password', label: __('Approval Password'), reqd: 1 }
        ],
        function(values) {
            frappe.call({
                'method': 'microsynth.qms.doctype.staff_profile.staff_profile.sign_staff_profile',
                'args': {
                    'docname': frm.doc.name,
                    'user': frappe.session.user,
                    'password': values.password,
                    'role': role
                },
                'callback': function(response) {
                    if (response.message) {
                        frm.reload_doc();
                    }
                }
            });
        },
        __('Please enter your approval password'),
        __('Sign')
    );
}


function create_new_version(frm) {
    frappe.call({
        'method': 'microsynth.qms.doctype.staff_profile.staff_profile.create_new_version',
        'args': {
            'docname': frm.doc.name
        },
        'callback': function(response) {
            if (response.message && response.message.name) {
                frappe.set_route('Form', 'Staff Profile', response.message.name);
            }
        }
    });
}
