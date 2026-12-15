import ast
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
import unittest


class AttrDict(dict):
    __getattr__ = dict.__getitem__


class TestStockOverviewReorder(unittest.TestCase):
    def setUp(self):
        report_path = (Path(__file__).resolve().parents[1]
                       / 'microsynth/microsynth/report/stock_overview/stock_overview.py')
        report_tree = ast.parse(report_path.read_text())
        report_functions = [node for node in report_tree.body
                            if isinstance(node, ast.FunctionDef) and node.name in {'get_columns', 'get_data'}]
        self.connection = None
        report_namespace = {
            'frappe': SimpleNamespace(db=SimpleNamespace(sql=self.sql)),
            'flt': lambda value: float(value or 0),
        }
        exec(compile(ast.Module(body=report_functions, type_ignores=[]), str(report_path), 'exec'), report_namespace)
        self.report = SimpleNamespace(**report_namespace)

        purchasing_path = (Path(__file__).resolve().parents[1]
                           / 'microsynth/microsynth/purchasing.py')
        purchasing_tree = ast.parse(purchasing_path.read_text())
        comment_function = next(node for node in purchasing_tree.body
                                if isinstance(node, ast.FunctionDef)
                                and node.name == '_build_stock_overview_material_request_comment')
        purchasing_namespace = {'flt': lambda value: float(value or 0)}
        exec(compile(ast.Module(body=[comment_function], type_ignores=[]), str(purchasing_path), 'exec'),
             purchasing_namespace)
        self.build_comment = purchasing_namespace[comment_function.name]

    def sql(self, query, values, as_dict):
        if self.connection is not None:
            query = re.sub(
                r'DATE_SUB\(CURDATE\(\),\s*INTERVAL\s+(\d+)\s+DAY\)',
                lambda match: f"DATE('now', '-{match.group(1)} days')",
                query,
                flags=re.IGNORECASE,
            )
            query = query.replace('CURDATE()', "DATE('now')").replace('%%', '%')
            return [AttrDict(row) for row in self.connection.execute(query, values)]
        return [AttrDict(row) for row in self.rows]

    def get_row(self, *, usage=30, safety=5, lead_time=10, min_order=30,
                actual=10, requested=2, ordered=4):
        self.rows = [{
            'item_code': 'ITEM-1', 'item_name': 'Item 1', 'material_code': 'MAT-1',
            'stock_uom': 'g', 'actual_qty': actual, 'requested_qty': requested,
            'ordered_qty': ordered, 'safety_stock': safety, 'lead_time_days': lead_time,
            'min_order_qty': min_order, 'stock_usage_3m': usage,
        }]
        return self.report.get_data({'company': 'Test Company'})[0]

    def test_recent_issue_query_excludes_stock_corrections(self):
        self.connection = sqlite3.connect(':memory:')
        self.addCleanup(self.connection.close)
        self.connection.row_factory = sqlite3.Row
        self.connection.create_function('GREATEST', -1, max)
        self.connection.executescript('''
            CREATE TABLE `tabItem` (name TEXT, item_code TEXT, item_name TEXT, material_code TEXT,
                stock_uom TEXT, safety_stock REAL, lead_time_days INTEGER, min_order_qty REAL, disabled INTEGER);
            CREATE TABLE `tabBin` (item_code TEXT, warehouse TEXT, actual_qty REAL);
            CREATE TABLE `tabWarehouse` (name TEXT, company TEXT);
            CREATE TABLE `tabMaterial Request` (name TEXT, docstatus INTEGER, status TEXT);
            CREATE TABLE `tabMaterial Request Item` (parent TEXT, item_code TEXT, warehouse TEXT,
                qty REAL, conversion_factor REAL, ordered_qty REAL);
            CREATE TABLE `tabPurchase Order` (name TEXT, docstatus INTEGER);
            CREATE TABLE `tabPurchase Order Item` (parent TEXT, item_code TEXT, warehouse TEXT,
                qty REAL, conversion_factor REAL, received_qty REAL);
            CREATE TABLE `tabStock Entry` (name TEXT, docstatus INTEGER, stock_entry_type TEXT,
                remarks TEXT, posting_date TEXT);
            CREATE TABLE `tabStock Entry Detail` (parent TEXT, item_code TEXT, s_warehouse TEXT, transfer_qty REAL);
            INSERT INTO `tabItem` VALUES ('item', 'item', 'Item', 'MAT', 'g', 0, 0, 0, 0);
            INSERT INTO `tabWarehouse` VALUES ('warehouse', 'Company');
            INSERT INTO `tabBin` VALUES ('item', 'warehouse', 0);
            INSERT INTO `tabStock Entry` VALUES
                ('today', 1, 'Material Issue', NULL, DATE('now')),
                ('boundary', 1, 'Material Issue', NULL, DATE('now', '-89 days')),
                ('old', 1, 'Material Issue', NULL, DATE('now', '-90 days')),
                ('future', 1, 'Material Issue', NULL, DATE('now', '+1 day')),
                ('draft', 0, 'Material Issue', NULL, DATE('now')),
                ('receipt', 1, 'Material Receipt', NULL, DATE('now')),
                ('correction', 1, 'Material Issue', 'Stock correction via Correct Stock: adjustment', DATE('now')),
                ('other warehouse', 1, 'Material Issue', NULL, DATE('now'));
            INSERT INTO `tabStock Entry Detail` VALUES
                ('today', 'item', 'warehouse', 3.2),
                ('boundary', 'item', 'warehouse', 2.4),
                ('old', 'item', 'warehouse', 100),
                ('future', 'item', 'warehouse', 100),
                ('draft', 'item', 'warehouse', 100),
                ('receipt', 'item', 'warehouse', 100),
                ('correction', 'item', 'warehouse', 100),
                ('other warehouse', 'item', 'other', 100);
        ''')

        row = self.report.get_data({})[0]
        self.assertAlmostEqual(row.stock_usage_3m, 5.6)
        self.assertAlmostEqual(row.to_order, 5.6)

    def test_minimum_order_quantity_is_a_floor_on_positive_need(self):
        row = self.get_row()
        self.assertAlmostEqual(row.calculated_need, 22.3333333333)
        self.assertEqual(row.to_order, 30)

        no_need = self.get_row(usage=0, safety=0, lead_time=10, min_order=30,
                               actual=50, requested=0, ordered=0)
        self.assertEqual(no_need.calculated_need, 0)
        self.assertEqual(no_need.to_order, 0)

        need_above_minimum = self.get_row(usage=90, safety=5, lead_time=10, min_order=30,
                                          actual=10, requested=2, ordered=4)
        self.assertGreater(need_above_minimum.to_order, 30)


if __name__ == '__main__':
    unittest.main()