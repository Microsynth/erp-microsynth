try {
    cur_frm.dashboard.add_transactions([
        {
            'label': 'Lifecycle',
            'items': ['Employee Onboarding']
        },
        {
            'label': 'Training',
            'items': ['Staff Profile']
        }
    ]);
} catch { /* do nothing */ }

function get_visa_from_name(frm) {
    const first_name = (frm.doc.first_name || '').trim();
    const last_name = (frm.doc.last_name || '').trim();

    if (!first_name || !last_name) {
        return '';
    }

    return first_name.slice(0, 1) + last_name.slice(0, 2);
}

function set_default_visa(frm) {
    const visa_from_name = get_visa_from_name(frm);
    if (!visa_from_name) {
        return;
    }

    const current_visa = (frm.doc.visa || '').trim();
    const last_auto_visa = (frm._last_auto_visa || '').trim();
    const can_autofill = !current_visa || (last_auto_visa && current_visa === last_auto_visa);

    if (!can_autofill) {
        return;
    }

    frm._last_auto_visa = visa_from_name;

    if (current_visa !== visa_from_name) {
        frm.set_value('visa', visa_from_name);
    }
}

function get_emergency_contact_values(frm) {
    return {
        emergency_contact: frm.doc.person_to_be_contacted || '',
        emergency_phone: frm.doc.emergency_phone_number || '',
        emergency_relation: frm.doc.relation || ''
    };
}

function show_emergency_contact_dialog(frm) {
    const values = get_emergency_contact_values(frm);
    const dialog = new frappe.ui.Dialog({
        title: __('Edit Emergency Contact'),
        fields: [
            {
                fieldtype: 'Data',
                fieldname: 'emergency_contact',
                label: __('Emergency Contact'),
                reqd: 1,
                default: values.emergency_contact
            },
            {
                fieldtype: 'Data',
                fieldname: 'emergency_phone',
                label: __('Emergency Phone'),
                reqd: 1,
                default: values.emergency_phone
            },
            {
                fieldtype: 'Data',
                fieldname: 'emergency_relation',
                label: __('Relation'),
                default: values.emergency_relation
            }
        ],
        primary_action_label: __('Save'),
        primary_action(dialog_values) {
            frappe.call({
                method: 'microsynth.microsynth.hr.update_employee_emergency_contact',
                args: {
                    employee: frm.doc.name,
                    emergency_contact: dialog_values.emergency_contact,
                    emergency_phone: dialog_values.emergency_phone,
                    emergency_relation: dialog_values.emergency_relation
                },
                freeze: true,
                freeze_message: __('Saving emergency contact...'),
                callback() {
                    dialog.hide();
                    frm.reload_doc();
                    frappe.show_alert({
                        message: __('Emergency contact updated.'),
                        indicator: 'green'
                    });
                }
            });
        }
    });
    dialog.show();
}

function confirm_reset_competencies(frm) {
    const employee = frappe.utils.escape_html(frm.doc.employee_name || frm.doc.name) + ' (' + frappe.utils.escape_html(frm.doc.name) + ')';
    const user = frm.doc.user_id
        ? __('of the user {0}', [frappe.utils.escape_html(frm.doc.user_id)])
        : __('(none, because no user is linked)');
    frappe.confirm(
        __('This will reset all competencies of {0}:', [employee])
        + '<ul>'
        + '<li>' + __('Cancel all submitted QM Training Records {0}.', [user]) + '</li>'
        + '<li>' + __('Set all Competency Instructions in status Confirmed with this Employee as trainee to Invalidated.') + '</li>'
        + '<li>' + __('Add a comment to and cancel all Staff Profiles of this Employee.') + '</li>'
        + '</ul>'
        + __('QM Training Courses are not changed.') + '<br><br>'
        + '<b>' + __('This cannot be undone. Are you sure you want to irreversibly reset the competencies?') + '</b>',
        () => {
            frappe.call({
                method: 'microsynth.qms.doctype.staff_profile.staff_profile.reset_competencies',
                args: { employee: frm.doc.name },
                freeze: true,
                freeze_message: __('Resetting competencies...'),
                callback(r) {
                    const result = r.message || {};
                    frappe.msgprint({
                        title: __('Competencies reset'),
                        indicator: 'green',
                        message: __('Cancelled QM Training Records: {0}<br>Invalidated Competency Instructions: {1}<br>Cancelled Staff Profiles: {2}', [
                            (result['QM Training Record'] || []).length,
                            (result['Competency Instruction'] || []).length,
                            (result['Staff Profile'] || []).length
                        ])
                    });
                    frm.reload_doc();
                }
            });
        }
    );
}

frappe.ui.form.on('Employee', {
    onload(frm) {
        frm._last_auto_visa = '';
        set_default_visa(frm);
    },
    refresh(frm) {
        if (frm.is_new()) {
            return;
        }

        frm.add_custom_button(__('Edit Emergency Contact'), () => {
            show_emergency_contact_dialog(frm);
        });

        if (frappe.user.has_role(['QAU', 'HR Manager'])) {
            frm.add_custom_button(__('Reset Competencies'), () => {
                confirm_reset_competencies(frm);
            }).removeClass('btn-default').addClass('btn-danger');
        }
    },
    first_name(frm) {
        set_default_visa(frm);
    },
    last_name(frm) {
        set_default_visa(frm);
    },
    visa(frm) {
        const current_visa = (frm.doc.visa || '').trim();
        const last_auto_visa = (frm._last_auto_visa || '').trim();

        if (current_visa && current_visa !== last_auto_visa) {
            frm._last_auto_visa = '';
        }
    },
    before_save(frm) {
        set_default_visa(frm);
    }
});
