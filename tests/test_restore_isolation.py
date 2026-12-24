from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'rebuild_restored_index.py'


def load_guard(*, optimize=0, routes='Iface Destination Gateway\n'):
    tree = ast.parse(SCRIPT.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'validate_isolation')
    path = Mock()
    path.return_value.read_text.return_value = routes
    namespace = {'os': os, 'socket': socket, 'Path': path}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(SCRIPT), 'exec', optimize=optimize), namespace)  # noqa: S102
    return namespace['validate_isolation'], path


class IsolationGuardTests(unittest.TestCase):
    def test_explicit_guard_is_required_before_network_reads(self):
        guard, path = load_guard()
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, 'explicit isolated guard'):
            guard()
        path.assert_not_called()

    def test_loopback_only_namespace_is_accepted(self):
        guard, _path = load_guard()
        with patch.dict(os.environ, {'ISOLATED_RESTORE': '1'}, clear=True), patch.object(socket, 'if_nameindex', return_value=[(1, 'lo')]):
            guard()

    def test_non_default_route_interface_is_rejected(self):
        guard, path = load_guard()
        with (
            patch.dict(os.environ, {'ISOLATED_RESTORE': '1'}, clear=True),
            patch.object(socket, 'if_nameindex', return_value=[(1, 'lo'), (2, 'eth0')]),
            self.assertRaisesRegex(RuntimeError, 'non-loopback'),
        ):
            guard()
        path.assert_not_called()

    def test_default_or_malformed_routes_are_rejected(self):
        for routes in ('Iface Destination Gateway\nlo 00000000 00000000\n', 'Iface Destination Gateway\nmalformed\n'):
            with self.subTest(routes=routes):
                guard, _path = load_guard(routes=routes)
                with (
                    patch.dict(os.environ, {'ISOLATED_RESTORE': '1'}, clear=True),
                    patch.object(socket, 'if_nameindex', return_value=[(1, 'lo')]),
                    self.assertRaisesRegex(RuntimeError, 'default route forbidden'),
                ):
                    guard()

    def test_optimized_bytecode_rejects_before_environment_reads(self):
        guard, path = load_guard(optimize=2)
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, 'optimized Python is forbidden'):
            guard()
        path.assert_not_called()

    def test_python_O_subprocess_is_rejected(self):
        code = '''import ast,sys
p=sys.argv[1]
tree=ast.parse(open(p).read())
f=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='validate_isolation')
ns={}
exec(compile(ast.Module(body=[f],type_ignores=[]),p,'exec'),ns)
try:
    ns['validate_isolation']()
except RuntimeError as exc:
    if 'optimized Python is forbidden' in str(exc):
        print('optimized_execution_rejected')
        sys.exit(0)
sys.exit(1)
'''
        result = subprocess.run([sys.executable, '-O', '-c', code, str(SCRIPT)], capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'optimized_execution_rejected')

    def test_guard_runs_before_client_construction(self):
        tree = ast.parse(SCRIPT.read_text())
        main = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'main')
        self.assertIsInstance(main.body[0], ast.Expr)
        self.assertIsInstance(main.body[0].value, ast.Call)
        self.assertEqual(main.body[0].value.func.id, 'validate_isolation')


if __name__ == '__main__':
    unittest.main()
