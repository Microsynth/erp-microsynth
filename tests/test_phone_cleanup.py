import ast
import contextlib
import csv
import io
from pathlib import Path
import re
import sqlite3
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
FRAPPE_UTILS = ROOT.parent / "frappe/frappe/utils/__init__.py"


def load_validator():
    tree = ast.parse(FRAPPE_UTILS.read_text())
    nodes = [node for node in tree.body
             if (isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "PHONE_NUMBER_PATTERN"
                         for target in node.targets))
             or (isinstance(node, ast.FunctionDef) and node.name == "validate_phone_number")]
    namespace = {"re": re}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(FRAPPE_UTILS), "exec"), namespace)
    return namespace["validate_phone_number"]


class TestPhoneCleanup(unittest.TestCase):
    def setUp(self):
        self.validator = load_validator()
        utils = ModuleType("frappe.utils")
        utils.validate_phone_number = self.validator
        self.modules = patch.dict(sys.modules, {"frappe.utils": utils})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.frappe = Mock()
        tree = ast.parse((ROOT / "microsynth/microsynth/migration.py").read_text())
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"get_phone_validation_reason", "clean_phone_number", "clean_all_phone_numbers"}]
        namespace = {"frappe": self.frappe}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "migration.py", "exec"), namespace)
        self.clean = namespace["clean_phone_number"]
        self.audit = namespace["clean_all_phone_numbers"]

    def test_reason_explains_actual_validator_rejection(self):
        cases = [
            ("+33 00 33 4 76 51 44 30", ["length 23 exceeds 20", "internal spaces"]),
            ("123/456", ["disallowed characters", "'/' (U+002F)"]),
            ("+41\t71\t1234567", ["disallowed characters", "U+0009"]),
            ("+41\u00a071\u00a01234567", ["disallowed characters", "U+00A0"]),
            ("   ", ["empty after trimming"]),
            ("+41 (0)71 123 45 67 89", ["length 22 exceeds 20", "Parentheses"]),
            ("123456789012345678901/", ["length 22 exceeds 20", "disallowed characters"]),
        ]
        for number, expected in cases:
            with self.subTest(number=number):
                self.assertFalse(self.validator(number))
                cleaned, reason = self.clean(number)
                self.assertIn("Frappe validator:", reason)
                for text in expected:
                    self.assertIn(text, reason)

    def test_all_phone_csv_rows_keep_validator_reason(self):
        for mode in ("manual", "dry_run", "live", "warning", "error"):
            with self.subTest(mode=mode):
                self.frappe.reset_mock(side_effect=True)
                record = self.configure_records()
                if mode == "manual":
                    record["phone"] = "+33 00 33 4 76 51 44 30"
                elif mode == "warning":
                    self.frappe.db.get_value.return_value = "CHANGED"
                elif mode == "error":
                    self.frappe.db.set_value.side_effect = RuntimeError("DB failure")
                result, output = self.run_audit(dry_run=mode == "dry_run")
                rows = [row for row in csv.DictReader(io.StringIO(output), delimiter=";")
                        if row["Original Phone"]]
                self.assertEqual(len(rows), 1)
                self.assertIn("Frappe validator:", rows[0]["Reason"])

    def test_valid_numbers_are_unchanged(self):
        for number in ["+41 (0)71 123 45 67", "0041711234567", "123/45".replace("/", "-"), " 123 "]:
            with self.subTest(number=number):
                self.assertTrue(self.validator(number))
                self.assertEqual(self.clean(number)[0], number)

    def test_formatting_can_be_removed_without_changing_digits(self):
        for number in ["+41\t71\t1234567", "+41\u00a071\u00a01234567"]:
            with self.subTest(number=number):
                self.assertFalse(self.validator(number))
                cleaned, reason = self.clean(number)
                self.assertIsNotNone(cleaned, reason)
                self.assertTrue(self.validator(cleaned))
                self.assertEqual(re.sub(r"[^\S ]", " ", number).strip(), cleaned)

    def test_reported_long_numbers_are_not_concatenated(self):
        numbers = [
            "+33 00 33 4 76 51 44 30", "+43 1 5 93 93 - 41974",
            "081 410 08 48 081 410 08 48", "+372 7374866 53887983",
            "061 267 03 74 061 267 03 74", "044 6358527 044 635 85 27",
            "032 718 23 60 032 718 23 60", "021 6925907 021 692 59 07",
            "0446358517 044 635 85 17", "0446327169 044 632 71 69",
            "+41 6355477 076 480 67 13", "+372 53 468 360 737 4339",
            "0223045376 0223055376", "078 9356507 078 935 65 07",
            "+43 0043 0512 9003 70801", "0041 071 058 228 88 48",
            "0052 55 5747 3800 5249", "+43 0043 1 40160 33276",
            "+49 0049-6221-42-32 42", "+39 0039 06 7259 4234",
            "+49 0049 6221 42 32 42", "+49 201 723 4286 4299",
            "83 41 47 688  83 41 47 665", "+49 0431  880 4529   -1603",
            "+49 06131  39 20053  -23575", "+49 201 723 4386  84434",
            "061 265 23 97 265 23 97", "021 3140741 021 314 07 41",
            "+41 71 123 45 67 89 01", "0041-71-123-45-67-89-01",
        ]
        for number in numbers:
            with self.subTest(number=number):
                self.assertFalse(self.validator(number))
                cleaned, reason = self.clean(number)
                self.assertIsNone(cleaned)
                self.assertIn("joining digit groups", reason)

    def test_unsafe_report_entry_is_manual_and_never_written(self):
        record = self.configure_records()
        record["phone"] = "0223045376 0223055376"
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["manual"], 1)
        self.assertEqual(result["cleanable"], 0)
        self.assertIn('"MANUAL"', output)
        self.assertNotIn('"CLEAN"', output)
        self.frappe.db.set_value.assert_not_called()

    def test_ambiguous_numbers_are_never_cleaned(self):
        for number in ["+41 (0)71 123 45 67 89", "123/456", "123 ext 45", "123;456",
                       "123\n456", "++41\t123", "41+123\t456", "9" * 21, "   ", 123]:
            with self.subTest(number=number):
                self.assertIsNone(self.clean(number)[0])

    def configure_records(self, doctype="Contact Phone"):
        field = SimpleNamespace(fieldtype="Data", options="Phone", fieldname="phone", label="Phone")
        self.frappe.get_meta.side_effect = lambda name: SimpleNamespace(
            name=name, fields=[field], istable=name == "Contact Phone")
        self.frappe.db.sql.return_value = [{"name": "CONTACT-1", "customer_status": "Enabled",
                            "contact_classification": "Buyer"}]
        original = "+41\t71\t1234567"
        record = dict(name="ROW-1", phone=original, parent="CONTACT-1", parenttype="Contact",
                      parentfield="phone_nos", idx=2, is_primary_phone=1, is_primary_mobile_no=1)
        self.frappe.get_all.side_effect = lambda name, **kwargs: [record] if name == doctype else []
        self.frappe.db.get_value.return_value = original
        return record

    def run_audit(self, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = self.audit(**kwargs)
        return result, output.getvalue()

    def test_default_dry_run_has_no_database_writes(self):
        self.configure_records()
        result, output = self.run_audit()
        self.assertEqual(result["cleanable"], 1)
        self.assertEqual(result["updated"], 0)
        self.assertIn("WOULD CLEAN", output)
        self.frappe.db.set_value.assert_not_called()
        self.frappe.db.savepoint.assert_not_called()
        self.frappe.db.commit.assert_not_called()

    def test_live_updates_child_and_matching_primary_caches(self):
        self.configure_records()
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["updated"], 1)
        for doctype, name, field in [("Contact Phone", "ROW-1", "phone"),
                                     ("Contact", "CONTACT-1", "phone"),
                                     ("Contact", "CONTACT-1", "mobile_no")]:
            self.frappe.db.set_value.assert_any_call(doctype, name, field, "+41 71 1234567")
        self.frappe.db.commit.assert_called_once()

    def test_warning_identifies_parent_and_original(self):
        record = self.configure_records()
        record["phone"] = "+41 (0)71 123 45 67 89"
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["manual"], 1)
        rows = list(csv.DictReader(io.StringIO(output), delimiter=";"))
        manual = next(row for row in rows if row["Status"] == "MANUAL")
        self.assertEqual(manual["Contact"], "CONTACT-1")
        self.assertEqual(manual["Field"], "phone")
        self.assertEqual(manual["Original Phone"], record["phone"])
        self.assertIn("Parentheses", manual["Reason"])
        for text in ["Contact Phone", "ROW-1", "phone_nos", "row 2", "original="]:
            self.assertNotIn(text, output)
        self.frappe.db.set_value.assert_not_called()

    def test_csv_round_trip_preserves_special_characters(self):
        record = self.configure_records()
        record["phone"] = '00123; "456"\n789'
        result, output = self.run_audit()
        rows = list(csv.reader(io.StringIO(output), delimiter=";"))
        self.assertTrue(all(len(row) == 8 for row in rows))
        self.assertEqual(rows[0], ["Status", "Contact", "Field", "Original Phone", "Cleaned Phone", "Reason",
                       "Customer Status", "Contact Classification"])
        manual = next(row for row in rows if row[0] == "MANUAL")
        self.assertEqual(manual[3], record["phone"])
        self.assertEqual(rows[-1][0], "SUMMARY")

    def test_contact_details_are_included_for_parent_and_child_rows(self):
        for doctype in ("Contact", "Contact Phone"):
            with self.subTest(doctype=doctype):
                record = self.configure_records(doctype)
                if doctype == "Contact":
                    record["name"] = "CONTACT-1"
                result, output = self.run_audit()
                rows = list(csv.DictReader(io.StringIO(output), delimiter=";"))
                phone_row = next(row for row in rows if row["Original Phone"])
                self.assertEqual(phone_row["Customer Status"], "Enabled")
                self.assertEqual(phone_row["Contact Classification"], "Buyer")
                for row in rows:
                    if not row["Contact"]:
                        self.assertEqual(row["Customer Status"], "")
                        self.assertEqual(row["Contact Classification"], "")

    def test_failed_cache_update_rolls_back_child(self):
        self.configure_records()
        self.frappe.db.set_value.side_effect = [None, RuntimeError("DB failure")]
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["failed"], 1)
        self.frappe.db.rollback.assert_called_once_with(save_point="phone_cleanup")

    def test_concurrent_change_is_not_overwritten(self):
        self.configure_records()
        self.frappe.db.get_value.return_value = "NEW NUMBER"
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["failed"], 1)
        self.frappe.db.set_value.assert_not_called()

    def test_only_contact_fields_and_child_rows_are_scanned(self):
        self.configure_records()
        result, output = self.run_audit()
        self.assertEqual(result["cleanable"], 1)
        calls = self.frappe.get_all.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["Contact", "Contact Phone"])
        self.assertEqual(calls[0].kwargs["filters"], {"name": ["in", ["CONTACT-1"]]})
        self.assertEqual(calls[1].kwargs["filters"], {
            "parent": ["in", ["CONTACT-1"]], "parenttype": "Contact", "parentfield": "phone_nos"})

    def test_valid_whitespace_does_not_trigger_updates(self):
        record = self.configure_records()
        record["phone"] = "  +41 71 123 45 67  "
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["invalid"], 0)
        self.frappe.db.set_value.assert_not_called()
        self.frappe.db.savepoint.assert_not_called()

    def test_no_eligible_contacts_means_no_record_scan_or_writes(self):
        self.configure_records()
        self.frappe.db.sql.return_value = []
        result, output = self.run_audit(dry_run=False)
        self.assertEqual(result["checked"], 0)
        self.frappe.get_all.assert_not_called()
        self.frappe.db.set_value.assert_not_called()
        self.frappe.db.commit.assert_not_called()

    def test_eligibility_query_excludes_disabled_and_unlinked_contacts(self):
        self.configure_records()
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript("""
            CREATE TABLE `tabContact` (name TEXT, status TEXT);
            CREATE TABLE `tabCustomer` (name TEXT, disabled INTEGER);
            CREATE TABLE `tabDynamic Link` (parent TEXT, parenttype TEXT, parentfield TEXT,
                                           link_doctype TEXT, link_name TEXT);
            INSERT INTO `tabCustomer` VALUES ('ENABLED', 0), ('DISABLED', 1);
            INSERT INTO `tabContact` VALUES ('CONTACT-1', 'Passive'), ('OFF', 'Disabled'),
                ('DISABLED-CUSTOMER', 'Open'), ('UNLINKED', 'Open'), ('WRONG-TYPE', 'Open');
            INSERT INTO `tabDynamic Link` VALUES
                ('CONTACT-1', 'Contact', 'links', 'Customer', 'ENABLED'),
                ('CONTACT-1', 'Contact', 'links', 'Customer', 'DISABLED'),
                ('CONTACT-1', 'Contact', 'links', 'Customer', 'ENABLED'),
                ('OFF', 'Contact', 'links', 'Customer', 'ENABLED'),
                ('DISABLED-CUSTOMER', 'Contact', 'links', 'Customer', 'DISABLED'),
                ('WRONG-TYPE', 'Address', 'links', 'Customer', 'ENABLED');
            ALTER TABLE `tabContact` ADD COLUMN customer_status TEXT;
            ALTER TABLE `tabContact` ADD COLUMN contact_classification TEXT;
        """)
        self.frappe.db.sql.side_effect = lambda query, **kwargs: [
            {"name": row[0]} for row in connection.execute(query)]
        result, output = self.run_audit()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(self.frappe.get_all.call_args_list[0].kwargs["filters"],
                         {"name": ["in", ["CONTACT-1"]]})


if __name__ == "__main__":
    unittest.main()