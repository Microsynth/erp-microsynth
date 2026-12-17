import ast
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


UTILS = Path(__file__).resolve().parents[1] / "microsynth/microsynth/utils.py"


def load_functions(*names, frappe):
    tree = ast.parse(UTILS.read_text())
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    for node in nodes:
        node.decorator_list = []
    namespace = {"frappe": frappe, "_": lambda message: message}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(UTILS), "exec"), namespace)
    return namespace


class TestCancellationSql(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE `tabPurchase Order` (name TEXT, docstatus INTEGER, status TEXT);
            CREATE TABLE `tabNo Status` (name TEXT, docstatus INTEGER);
            CREATE TABLE `tabPurchase Order Item` (parent TEXT, parenttype TEXT, docstatus INTEGER);
        """)
        self.frappe = SimpleNamespace(
            db=SimpleNamespace(exists=lambda *args: True, sql=self.execute),
            get_meta=lambda doctype: SimpleNamespace(has_field=lambda field: False),
            throw=Mock(side_effect=ValueError),
        )
        self.cancel = load_functions("set_record_cancelled", frappe=self.frappe)["set_record_cancelled"]

    def execute(self, query, values):
        query = re.sub(r"%\((\w+)\)s", r":\1", query)
        return self.db.execute(query, values)

    def test_status_is_updated_for_draft_order(self):
        self.db.execute("INSERT INTO `tabPurchase Order` VALUES (?, 0, 'Draft')", ("PO-'2600867",))
        self.cancel("Purchase Order", "PO-'2600867", update_status=True)
        self.assertEqual(self.db.execute("SELECT docstatus, status FROM `tabPurchase Order`").fetchone(),
                         (2, "Cancelled"))

    def test_document_without_status(self):
        self.db.execute("INSERT INTO `tabNo Status` VALUES ('DOC-1', 0)")
        self.cancel("No Status", "DOC-1")
        self.assertEqual(self.db.execute("SELECT docstatus FROM `tabNo Status`").fetchone(), (2,))

    def test_child_updates_only_draft_rows_for_matching_parent_type(self):
        self.db.executemany("INSERT INTO `tabPurchase Order Item` VALUES (?, ?, ?)", [
            ("PO-1", "Purchase Order", 0),
            ("PO-1", "Purchase Order", 1),
            ("PO-1", "Other", 0),
            ("PO-2", "Purchase Order", 0),
        ])
        self.cancel("Purchase Order Item", "PO-1", key="parent", parent_dt="Purchase Order")
        self.assertEqual(self.db.execute("SELECT docstatus FROM `tabPurchase Order Item` ORDER BY rowid").fetchall(),
                         [(2,), (1,), (0,), (0,)])

    def test_submitted_order_is_not_changed(self):
        self.db.execute("INSERT INTO `tabPurchase Order` VALUES ('PO-1', 1, 'To Receive')")
        self.cancel("Purchase Order", "PO-1", update_status=True)
        self.assertEqual(self.db.execute("SELECT docstatus, status FROM `tabPurchase Order`").fetchone(),
                         (1, "To Receive"))

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(ValueError):
            self.cancel("Purchase Order Item", "PO-1", key="unknown", parent_dt="Purchase Order")

    def test_force_cancel_updates_parent_and_child_with_standard_columns(self):
        self.db.execute("INSERT INTO `tabPurchase Order` VALUES ('PO-1', 0, 'Draft')")
        self.db.execute("INSERT INTO `tabPurchase Order Item` VALUES ('PO-1', 'Purchase Order', 0)")
        self.frappe.db.savepoint = lambda name: self.db.execute(f"SAVEPOINT {name}")
        self.frappe.db.commit = self.db.commit
        self.frappe.db.rollback = lambda save_point: self.db.execute(f"ROLLBACK TO SAVEPOINT {save_point}")
        self.frappe.get_meta = lambda doctype: SimpleNamespace(
            has_field=lambda field: doctype == "Purchase Order" and field == "status",
            fields=[SimpleNamespace(fieldtype="Table", options="Purchase Order Item")],
        )
        self.frappe.get_user = lambda: SimpleNamespace(name="test@example.com")
        self.frappe.get_doc = Mock()
        namespace = load_functions("force_cancel", "set_record_cancelled", frappe=self.frappe)

        namespace["force_cancel"]("Purchase Order", "PO-1")

        self.assertEqual(self.db.execute("SELECT docstatus, status FROM `tabPurchase Order`").fetchone(),
                         (2, "Cancelled"))
        self.assertEqual(self.db.execute("SELECT docstatus FROM `tabPurchase Order Item`").fetchone(), (2,))
        self.frappe.get_doc.return_value.insert.assert_called_once_with(ignore_permissions=True)


class TestCancellationFailure(unittest.TestCase):
    def test_child_failure_rolls_back_cancellation_and_propagates(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE changes (value TEXT)")
        db.execute("INSERT INTO changes VALUES ('earlier work')")
        frappe = Mock()
        frappe.db.savepoint.side_effect = lambda name: db.execute(f"SAVEPOINT {name}")
        frappe.db.rollback.side_effect = lambda save_point: db.execute(f"ROLLBACK TO SAVEPOINT {save_point}")
        frappe.get_meta.return_value = SimpleNamespace(
            has_field=lambda field: True,
            fields=[SimpleNamespace(fieldtype="Table", options="Child")],
        )
        namespace = load_functions("force_cancel", frappe=frappe)

        def cancel_record(doctype, name, **kwargs):
            if doctype == "Child":
                raise RuntimeError("child update failed")
            db.execute("INSERT INTO changes VALUES ('parent cancelled')")

        namespace["set_record_cancelled"] = cancel_record
        with self.assertRaisesRegex(RuntimeError, "child update failed"):
            namespace["force_cancel"]("Purchase Order", "PO-1")

        self.assertEqual(db.execute("SELECT value FROM changes").fetchall(), [("earlier work",)])
        frappe.db.rollback.assert_called_once_with(save_point="force_cancel")
        frappe.log_error.assert_called_once()
        self.assertTrue(frappe.log_error.call_args.kwargs["defer_insert"])
        frappe.db.commit.assert_not_called()
        frappe.get_doc.assert_not_called()

    def test_success_updates_parent_and_child_and_creates_comment(self):
        frappe = Mock()
        frappe.get_meta.return_value = SimpleNamespace(
            has_field=lambda field: True,
            fields=[SimpleNamespace(fieldtype="Table", options="Purchase Order Item")],
        )
        frappe.get_user.return_value.name = "test@example.com"
        namespace = load_functions("force_cancel", frappe=frappe)
        namespace["set_record_cancelled"] = Mock()

        namespace["force_cancel"]("Purchase Order", "PO-1")

        self.assertEqual(namespace["set_record_cancelled"].call_count, 2)
        namespace["set_record_cancelled"].assert_any_call(
            "Purchase Order", "PO-1", update_status=True, key="name")
        namespace["set_record_cancelled"].assert_any_call(
            "Purchase Order Item", "PO-1", key="parent", parent_dt="Purchase Order")
        frappe.db.commit.assert_called_once()
        frappe.db.rollback.assert_not_called()
        frappe.get_doc.return_value.insert.assert_called_once_with(ignore_permissions=True)


if __name__ == "__main__":
    unittest.main()