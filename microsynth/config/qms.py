from __future__ import unicode_literals
from frappe import _

def get_data():
    return [
        {
            "label": _("Document Management"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Document",
                       "label": _("Document"),
                       "description": _("Document")
                    },
                    {
                        "type": "report",
                        "name": "Releasable Documents",
                        "label": _("Releasable Documents"),
                        "doctype": "QM Document",
                        "is_query_report": True
                    },
                    {
                        "type": "report",
                        "name": "Training Confirmations",
                        "label": _("Training Confirmations"),
                        "doctype": "QM Training Record",
                        "is_query_report": True
                    },
                    {
                        "type": "report",
                        "name": "Revision Required",
                        "label": _("Revision Required"),
                        "doctype": "QM Document",
                        "is_query_report": True
                    },
                    {
                       "type": "doctype",
                       "name": "QM Review",
                       "label": _("Review"),
                       "description": _("Review")
                    },
                    {
                       "type": "doctype",
                       "name": "QM Revision",
                       "label": _("Revision"),
                       "description": _("Revision")
                    }
            ]
        },
        {
            "label": _("Nonconformities"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Nonconformity",
                       "label": _("Nonconformity"),
                       "description": _("QM Nonconformity")
                    },
                    {
                        "type": "report",
                        "name": "Pending Nonconformities",
                        "label": _("Pending Nonconformities"),
                        "doctype": "QM Nonconformity",
                        "is_query_report": True
                    }
            ]
        },
                {
            "label": _("Change Control"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Change",
                       "label": _("Change"),
                       "description": _("QM Change")
                    }
            ]
        },
        {
            "label": _("Instruments"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Instrument",
                       "label": _("Instrument"),
                       "description": _("Instrument")
                    },
                    {
                        "type": "report",
                        "name": "Instrument Compliance Due",
                        "label": _("Instrument Compliance Due"),
                        "doctype": "QM Instrument",
                        "is_query_report": True
                    },
                    {
                        "type": "doctype",
                        "name": "QM Log Book",
                        "label": _("Log Book entries"),
                        "description": _("Log Book entries")
                    },
                    {
                        "type": "report",
                        "name": "Log Book Review Required",
                        "label": _("Log Book Review Required"),
                        "doctype": "QM Log Book",
                        "is_query_report": True
                    }
            ]
        },
        {
            "label": _("Computerised Systems"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Computerised System",
                       "label": _("Computerised System"),
                       "description": _("Computerised System")
                    },
                    {
                        "type": "report",
                        "name": "Computerised System QMF",
                        "label": _("Computerised System QMF"),
                        "doctype": "QM Computerised System",
                        "is_query_report": True
                    },
                    {
                        "type": "doctype",
                        "name": "QM Log Book",
                        "label": _("Log Book entries"),
                        "description": _("Log Book entries")
                    },
                    {
                        "type": "report",
                        "name": "Audit Trail Review Due",
                        "label": _("Audit Trail Review Due"),
                        "doctype": "QM Computerised System",
                        "is_query_report": True
                    }
            ]
        },
        {
            "label": _("Analytical Procedures"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "QM Analytical Procedure",
                       "label": _("Analytical Procedure"),
                       "description": _("Analytical Procedure")
                    },
                    {
                       "type": "doctype",
                       "name": "QM Study",
                       "label": _("QM Study"),
                       "description": _("QM Study")
                    },
                    {
                        "type": "report",
                        "name": "Test Methods 17025",
                        "label": _("Test Methods 17025"),
                        "doctype": "QM Analytical Procedure",
                        "is_query_report": True
                    },
            ]
        },
        {
            "label": _("Complaints"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "Contact Note",
                       "label": _("Contact Notes"),
                       "description": _("Contact Note")
                    }
            ]
        },
        {
            "label": _("Training"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                        "type": "doctype",
                        "name": "QM Training Template",
                        "label": _("Training Template"),
                        "description": _("Training Template")
                    },
                    {
                       "type": "doctype",
                       "name": "QM Training Course",
                       "label": _("Training Course"),
                       "description": _("Training Course")
                    }
            ]
        },
        {
            "label": _("Competencies & Staff Profiles"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                    {
                       "type": "doctype",
                       "name": "Competency",
                       "label": _("Competency"),
                       "description": _("Competency")
                    },
                    {
                        "type": "doctype",
                        "name": "Competency Scope",
                        "label": _("Competency Scope"),
                        "description": _("Competency Scope")
                    },
                    {
                        "type": "doctype",
                        "name": "Staff Profile Template",
                        "label": _("Staff Profile Template"),
                        "description": _("Staff Profile Template")
                    },
                    {
                       "type": "doctype",
                       "name": "Staff Profile",
                       "label": _("Staff Profile"),
                       "description": _("Staff Profile")
                    },
                    {
                        "type": "report",
                        "name": "Competency Matrix",
                        "label": _("Competency Matrix"),
                        "description": _("Competency Matrix"),
                        "is_query_report": True
                    },
                    {
                        "type": "report",
                        "name": "Training Needs",
                        "label": _("Training Needs"),
                        "description": _("Training Needs"),
                        "is_query_report": True
                    }
            ]
        },
        {
            "label": _("Settings"),
            "icon": "octicon octicon-file-submodule",
            "items": [
                {
                   "type": "doctype",
                   "name": "Signature",
                   "label": _("Signature"),
                   "description": _("Signature")
                },
                {
                   "type": "doctype",
                   "name": "User Settings",
                   "label": _("User Settings"),
                   "description": _("User Settings")
                },
                {
                   "type": "doctype",
                   "name": "QM Process",
                   "label": _("QM Process"),
                   "description": _("QM Process")
                }
            ]
        }
    ]
