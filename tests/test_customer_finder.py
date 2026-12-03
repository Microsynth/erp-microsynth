import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


class TestCustomerFinder(unittest.TestCase):
    def test_address_with_apostrophe_is_bound_as_a_parameter(self):
        source = (Path(__file__).resolve().parents[1]
                  / 'microsynth/microsynth/report/customer_finder/customer_finder.py')
        tree = ast.parse(source.read_text())
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == 'get_data')
        sql = Mock(return_value=[])
        namespace = {
            'frappe': SimpleNamespace(db=SimpleNamespace(sql=sql)),
            'json': __import__('json'),
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), namespace)

        namespace['get_data']({'address_street': "46 allée d'italie"})

        query, values = sql.call_args.args
        self.assertIn('`tabAddress`.`address_line1` LIKE %(address_street)s', query)
        self.assertNotIn("46 allée d'italie", query)
        self.assertEqual(values, {'address_street': "%46 allée d'italie%"})
        self.assertTrue(sql.call_args.kwargs['as_dict'])


if __name__ == '__main__':
    unittest.main()