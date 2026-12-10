import unittest
from unittest.mock import Mock, patch

import frappe

from microsynth.microsynth.report.accounts_receivable_microsynth.accounts_receivable_microsynth import (
    execute as accounts_receivable,
)
from microsynth.microsynth.report.employee_entries_and_exits.employee_entries_and_exits import (
    execute as employee_entries,
)
from microsynth.microsynth.report.expired_credits.expired_credits import get_data as expired_credits_data
from microsynth.microsynth.report.invoice_summary.invoice_summary import get_data as invoice_data
from microsynth.microsynth.report.label_manager.label_manager import get_data as label_manager_data
from microsynth.microsynth.report.label_usage.label_usage import get_data as label_usage_data
from microsynth.microsynth.report.promo_credit_monitoring.promo_credit_monitoring import (
    PROMO_CAMPAIGNS,
    get_data as promo_data,
)
from microsynth.microsynth.report.purchase_document_overview.purchase_document_overview import (
    execute as purchase_overview,
)
from microsynth.microsynth.report.sales_document_overview.sales_document_overview import (
    execute as sales_overview,
)
from microsynth.microsynth.report.shipping_item_usage.shipping_item_usage import (
    execute as shipping_usage,
)
from microsynth.qms.report.revision_required.revision_required import get_data as revision_data


class TestReportValidationMessages(unittest.TestCase):
    def test_label_manager_web_order_id_format(self):
        for web_order_id in ('L4953895', '123456', '12345678', '１２３４５６７', '1234567\n', 1234567):
            with self.subTest(web_order_id=web_order_id):
                database = Mock()
                with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
                    self.assertEqual(label_manager_data({'web_order_id': web_order_id}), [])
                    message.assert_called_once_with('Web Order ID must consist of exactly 7 digits.')
                    database.sql.assert_not_called()

        database = Mock()
        database.sql.return_value = []
        with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
            self.assertEqual(label_manager_data({'web_order_id': '0123456'}), [])
            database.sql.assert_called_once()
            message.assert_not_called()

    def test_invalid_document_ids(self):
        for report in (purchase_overview, sales_overview):
            with self.subTest(report=report.__module__), patch('frappe.msgprint') as message:
                columns, rows = report({'document_id': 'List 4'})
                self.assertTrue(columns)
                self.assertEqual(rows, [])
                message.assert_called_once()

    def test_invalid_barcode_ranges(self):
        for report in (label_manager_data, label_usage_data):
            for first, last in [('1', '22'), ('A1', 'B1'), ('A1', 'A22')]:
                with self.subTest(report=report.__module__, first=first, last=last):
                    with patch('frappe.msgprint') as message:
                        self.assertEqual(report({'from_barcode': first, 'to_barcode': last}), [])
                        message.assert_called_once()

    def test_reversed_label_manager_barcode_range(self):
        for filters in (
            {'from_barcode': '30650129', 'to_barcode': '30292820'},
            {'from_barcode': 'AB123', 'to_barcode': 'AB120'},
        ):
            with self.subTest(filters=filters):
                database = Mock()
                with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
                    self.assertEqual(label_manager_data(filters), [])
                    message.assert_called_once()
                    database.sql.assert_not_called()

    def test_incomplete_label_manager_barcode_range(self):
        for first, last in [('MY', 'MY'), ('MY', 'MY01'), ('MY01', 'MY'), (' ', ' ')]:
            with self.subTest(first=first, last=last):
                database = Mock()
                with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
                    self.assertEqual(label_manager_data({'from_barcode': first, 'to_barcode': last}), [])
                    message.assert_called_once_with('From Barcode and To Barcode must contain a number.')
                    database.sql.assert_not_called()

    def test_valid_label_manager_barcode_range(self):
        for first, last, expected in (
            ('01', '02', '"01","02"'),
            ('MY01', 'MY02', '"MY01","MY02"'),
        ):
            with self.subTest(first=first, last=last):
                database = Mock()
                database.sql.return_value = []
                with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
                    self.assertEqual(label_manager_data({'from_barcode': first, 'to_barcode': last}), [])
                    self.assertIn(f'`label_id` IN ({expected})', database.sql.call_args.args[0])
                    message.assert_not_called()

    def test_invalid_campaign_filters(self):
        campaign = next(iter(PROMO_CAMPAIGNS))
        for filters in ({}, {'promo_campaign': 'unknown'}, {'promo_campaign': campaign}):
            with self.subTest(filters=filters), patch('frappe.msgprint') as message:
                self.assertEqual(promo_data(filters), [])
                message.assert_called_once()

    def test_missing_campaign_credit_item(self):
        filters = {'promo_campaign': next(iter(PROMO_CAMPAIGNS)),
                   'from_date': '2026-01-01', 'to_date': '2026-01-31'}
        with patch('frappe.msgprint') as message, patch('frappe.get_value', return_value=None):
            self.assertEqual(promo_data(filters), [])
            message.assert_called_once()

    def test_invalid_shipping_dates(self):
        for filters in ({}, {'from_date': '2026-02-01', 'to_date': '2026-01-01'}):
            with self.subTest(filters=filters), patch('frappe.msgprint') as message:
                self.assertEqual(shipping_usage(filters), ([], []))
                message.assert_called_once()

    def test_missing_employee_filters(self):
        translate = 'microsynth.microsynth.report.employee_entries_and_exits.employee_entries_and_exits._'
        with patch(translate, side_effect=lambda text: text):
            for filters in ({}, {'company': 'Test'}):
                with self.subTest(filters=filters), patch('frappe.msgprint') as message:
                    columns, rows = employee_entries(filters)
                    self.assertTrue(columns)
                    self.assertEqual(rows, [])
                    message.assert_called_once()

    def test_invoice_currency_mismatch(self):
        database = Mock()
        database.sql.return_value = [
            {'currency': 'EUR', 'sales_invoice': 'A'},
            {'currency': 'CHF', 'sales_invoice': 'B'},
        ]
        with patch.object(frappe.local, 'db', database, create=True), patch('frappe.msgprint') as message:
            self.assertEqual(invoice_data({'from_date': '2026-01-01', 'to_date': '2026-01-31'}), [])
            message.assert_called_once()

    def test_receivable_currency_mismatch(self):
        columns = [{'fieldname': 'currency'}]
        rows = [{'currency': 'EUR', 'voucher_no': 'A'}, {'currency': 'CHF', 'voucher_no': 'B'}]
        report = Mock()
        report.run.return_value = (columns, rows, None, None, None, False)
        with patch('microsynth.microsynth.report.accounts_receivable_microsynth.accounts_receivable_microsynth.ReceivablePayableReport', return_value=report), \
                patch('frappe.msgprint') as message:
            self.assertEqual(accounts_receivable({}), (columns, []))
            message.assert_called_once()

    def test_missing_expired_credit_item(self):
        database = Mock()
        database.sql.return_value = [frappe._dict(name='CA-1')]
        with patch.object(frappe.local, 'db', database, create=True), \
                patch('frappe.get_value', return_value=None), patch('frappe.msgprint') as message:
            self.assertEqual(expired_credits_data({'expiry_date_before': '2026-01-01'}), [])
            message.assert_called_once()
            database.sql.assert_called_once()

    def test_duplicate_revision_drafts(self):
        database = Mock()
        database.sql.return_value = [{'name': 'QM-1'}]
        with patch.object(frappe.local, 'db', database, create=True), \
                patch('frappe.get_all', return_value=[{}, {}]), patch('frappe.msgprint') as message:
            self.assertEqual(revision_data({}), [])
            message.assert_called_once()


if __name__ == '__main__':
    unittest.main()