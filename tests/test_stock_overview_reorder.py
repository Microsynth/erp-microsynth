import ast
from pathlib import Path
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
        self.queries = []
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
        self.queries.append(query)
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
        self.get_row()
        query = self.queries[0]
        self.assertIn("stock_entry_type` = 'Material Issue'", query)
        self.assertIn("NOT LIKE 'Stock correction via Correct Stock%", query)
        self.assertIn('INTERVAL 89 DAY', query)
        self.assertIn('SUM(ABS(`tabStock Entry Detail`.`transfer_qty`))', query)
        self.assertNotIn('DATEDIFF(MAX(', query)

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

    def test_comment_explains_usage_safety_stock_minimum_and_final_qty(self):
        row = self.get_row()
        comment = self.build_comment(row, 23)
        self.assertIn('Stock usage in the last 3 months: 30 g', comment)
        self.assertIn('safety stock: 5 g', comment)
        self.assertIn('minimum order quantity: 30 g', comment)
        self.assertIn('Requested quantity: 23 g', comment)


if __name__ == '__main__':
    unittest.main()