from dataclasses import replace
import unittest

from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import PythonRuntime


class PythonCompatibilityContractTests(unittest.TestCase):
    def test_accepts_minimum_and_future_matching_abi(self):
        for version, abi in (("3.12.11", "cp312"), ("3.14.7", "cp314"), ("3.15.0", "cp315"), ("4.0.0", "cp40")):
            with self.subTest(version=version):
                runtime = PythonRuntime("cpython", version, abi, "runtime/python/bin/python3", True, False)
                runtime.validate()

    def test_rejects_older_mismatched_or_nonisolated_identity(self):
        runtime = PythonRuntime("cpython", "3.14.7", "cp314", "runtime/python/bin/python3", True, False)
        for changes in ({"version": "3.11.9", "abi": "cp311"}, {"abi": "cp312"},
                        {"abi": "cp314t"}, {"version": "3.15.0rc1"}, {"isolated": False},
                        {"implementation": "pypy"}, {"user_site_enabled": True},
                        {"version": "03.14.7", "abi": "cp0314"}, {"version": "3.14.07"}):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                replace(runtime, **changes).validate()
