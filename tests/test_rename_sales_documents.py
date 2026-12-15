import ast
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]


class TestRenameSalesDocuments(unittest.TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.get_all.side_effect = [
            [{"name": "BAD-ORDER", "company": "Company A"}],
            [
                {"name": "DN-INVOICE", "company": "Company A", "is_return": 0},
                {"name": "DN-RETURN", "company": "Company A", "is_return": 1},
            ],
        ]
        self.get_series = Mock(side_effect=lambda doctype, company: {
            "Sales Order": "SO-A-.YY.######",
            "Sales Invoice": "SI-A-.YY.######",
            "Credit Note": "CN-A-.YY.######",
        }[doctype])
        self.make_autoname = Mock(side_effect=["SO-A-26000001", "SI-A-26000001", "CN-A-26000001"])
        naming = ModuleType("frappe.model.naming")
        naming.make_autoname = self.make_autoname
        self.modules = patch.dict(sys.modules, {"frappe.model.naming": naming})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        path = ROOT / "microsynth/microsynth/migration.py"
        tree = ast.parse(path.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == "rename_sales_orders_and_sales_invoices")
        namespace = {"frappe": self.frappe, "get_naming_series": self.get_series}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
        self.rename = namespace[function.name]

    def test_preview_selects_documents_without_allocating_names(self):
        self.assertEqual(self.rename(), 3)
        self.frappe.get_all.assert_has_calls([
            call("Sales Order", filters={"name": ["not like", "SO-%"]},
                 fields=["name", "company"], order_by="name"),
            call("Sales Invoice", filters={"name": ["like", "DN-%"]},
                 fields=["name", "company", "is_return"], order_by="name"),
        ])
        self.make_autoname.assert_not_called()
        self.frappe.rename_doc.assert_not_called()

    def test_live_run_allocates_series_and_forces_renames(self):
        self.assertEqual(self.rename(dry_run=False), 3)
        self.make_autoname.assert_has_calls([
            call("SO-A-.YY.######"), call("SI-A-.YY.######"), call("CN-A-.YY.######"),
        ])
        self.frappe.rename_doc.assert_has_calls([
            call("Sales Order", "BAD-ORDER", "SO-A-26000001", force=True),
            call("Sales Invoice", "DN-INVOICE", "SI-A-26000001", force=True),
            call("Sales Invoice", "DN-RETURN", "CN-A-26000001", force=True),
        ])

    def test_missing_company_stops_before_allocating_or_renaming(self):
        self.frappe.get_all.side_effect = [
            [{"name": "BAD-ORDER", "company": "Company A"}],
            [{"name": "DN-INVOICE", "company": None, "is_return": 0}],
        ]
        with self.assertRaisesRegex(ValueError, "DN-INVOICE.*no company"):
            self.rename(dry_run=False)
        self.make_autoname.assert_not_called()
        self.frappe.rename_doc.assert_not_called()


if __name__ == "__main__":
    unittest.main()