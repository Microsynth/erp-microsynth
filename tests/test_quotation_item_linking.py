import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]


def load_matcher():
    path = ROOT / 'microsynth/microsynth/quotation.py'
    tree = ast.parse(path.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {'find_quotation_item', 'link_sales_order_items_to_quotation'}]
    namespace = {}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace['link_sales_order_items_to_quotation']


def load_function(relative_path, name, namespace):
    path = ROOT / relative_path
    tree = ast.parse(path.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == name)
    function.decorator_list = []
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[name]


def item(code, name=None, quotation='QTN-1', reference=None, uom='Nos'):
    return SimpleNamespace(item_code=code, name=name, prevdoc_docname=quotation,
                           quotation_item=reference, uom=uom)


class TestQuotationItemLinking(unittest.TestCase):
    def setUp(self):
        self.link = load_matcher()

    def test_links_matching_rows_and_split_order_quantities(self):
        quotation = SimpleNamespace(name='QTN-1', items=[item('A', 'row-a'), item('B', 'row-b')])
        order_items = [item('A'), item('A'), item('B'), item('C')]
        self.link(quotation, order_items)
        self.assertEqual([row.quotation_item for row in order_items],
                         ['row-a', 'row-a', 'row-b', None])

    def test_ambiguous_rows_are_not_guessed(self):
        quotation = SimpleNamespace(name='QTN-1', items=[item('A', 'row-a'), item('A', 'row-b')])
        order_items = [item('A'), item('A', reference='row-b'), item('A', reference='old-row')]
        self.link(quotation, order_items)
        self.assertEqual([row.quotation_item for row in order_items], [None, 'row-b', None])

    def test_respects_quotation_and_units(self):
        quotation = SimpleNamespace(name='QTN-1', items=[item('A', 'row-a', uom='Kg')])
        order_items = [item('A', uom='Nos'), item('A', uom='Kg'),
                       item('A', quotation='OTHER', reference='other-row')]
        self.link(quotation, order_items)
        self.assertEqual([row.quotation_item for row in order_items], [None, 'row-a', 'other-row'])


class TestHistoricalRepair(unittest.TestCase):
    def setUp(self):
        self.quotation = SimpleNamespace(name='QTN-1', docstatus=1, status='Partially Ordered',
                                         items=[item('A', 'row-a'), item('B', 'row-b'),
                                                item('B', 'row-c')], set_status=Mock())
        self.order_items = [item('A', 'order-a'), item('B', 'order-b'),
                            item('A', 'order-c', reference='existing')]
        for row in self.order_items:
            row.parent = 'SO-1'
        self.frappe = Mock()
        self.frappe.get_doc.return_value = self.quotation
        self.frappe.get_all.return_value = self.order_items
        self.repair = load_function(
            'microsynth/microsynth/migration.py', 'repair_quotation_item_links',
            {'frappe': self.frappe, 'cint': int, 'link_sales_order_items_to_quotation': load_matcher()})

    def test_preview_does_not_write_and_keeps_ambiguous_rows(self):
        result = self.repair('QTN-1')
        self.assertFalse(result['applied'])
        self.assertEqual(result['changes'][0]['quotation_item'], 'row-a')
        self.assertEqual(result['unresolved'][0]['sales_order_item'], 'order-b')
        self.assertEqual(self.order_items[2].quotation_item, 'existing')
        self.frappe.db.set_value.assert_not_called()
        self.quotation.set_status.assert_not_called()

    def test_apply_updates_only_blank_unambiguous_links_and_status(self):
        result = self.repair('QTN-1', apply_changes=1)
        self.assertTrue(result['applied'])
        self.frappe.db.set_value.assert_called_once_with('Sales Order Item', 'order-a',
                                                          'quotation_item', 'row-a')
        self.quotation.set_status.assert_called_once_with(update=True)

    def test_batch_defaults_to_preview_and_forwards_apply(self):
        self.frappe.get_all.return_value = ['QTN-1', 'QTN-2']
        repair_one = Mock(side_effect=lambda quotation, apply: (quotation, apply))
        batch = load_function(
            'microsynth/microsynth/migration.py', 'repair_partially_ordered_quotation_item_links',
            {'frappe': self.frappe, 'repair_quotation_item_links': repair_one})
        self.assertEqual(batch(), [('QTN-1', 0), ('QTN-2', 0)])
        self.assertEqual(batch(apply_changes=1), [('QTN-1', 1), ('QTN-2', 1)])
        self.frappe.get_all.assert_called_with(
            'Quotation', filters={'docstatus': 1, 'status': 'Partially Ordered'},
            pluck='name', order_by='name')


class TestOrderWorkflowIntegration(unittest.TestCase):
    def test_manual_link_saves_row_references(self):
        quotation = SimpleNamespace(name='QTN-1', docstatus=1, party_name='customer',
                                    customer_web_access=0, contact_person='contact',
                                    sales_manager=None, items=[item('A', 'row-a')],
                                    additional_discount_percentage=0, discount_amount=0,
                                    base_discount_amount=0)
        quotation.items[0].qty = 1
        quotation.items[0].rate = 25
        order_item = item('A', 'order-a', quotation=None)
        order_item.qty = 1
        order_item.save = Mock()
        order = SimpleNamespace(name='SO-1', docstatus=0, customer='customer',
                                contact_person='contact', items=[order_item], save=Mock())
        frappe = Mock()
        frappe.get_doc.side_effect = [quotation, order]
        matcher = load_matcher()
        link = load_function('microsynth/microsynth/quotation.py', 'link_quotation_to_order',
                     {'frappe': frappe,
                      'find_quotation_item': matcher.__globals__['find_quotation_item'],
                              '_sales_manager_is_contract_research': lambda manager: False})
        self.assertEqual(link('SO-1', 'QTN-1'), 'SO-1')
        self.assertEqual(order_item.quotation_item, 'row-a')
        order_item.save.assert_called_once()
        order.save.assert_called_once()

    def test_webshop_links_rows_before_submitting(self):
        path = ROOT / 'microsynth/microsynth/webshop.py'
        tree = ast.parse(path.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'place_order')
        calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
        link = next(node for node in calls if isinstance(node.func, ast.Name)
                    and node.func.id == 'find_quotation_item')
        submit = next(node for node in calls if isinstance(node.func, ast.Attribute)
                      and isinstance(node.func.value, ast.Name) and node.func.value.id == 'so_doc'
                      and node.func.attr == 'submit')
        self.assertLess(link.lineno, submit.lineno)


if __name__ == '__main__':
    unittest.main()