"""Bazel smoke test: the hermetic Python 3.13 toolchain starts and runs unittest."""

import sys
import unittest


class PythonToolchainSmoke(unittest.TestCase):
    def test_interpreter_version_is_pinned(self):
        self.assertEqual(sys.version_info[:2], (3, 13))


if __name__ == "__main__":
    unittest.main()
