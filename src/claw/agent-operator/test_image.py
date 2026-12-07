# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""The image: the test stage copies the whole tree, so only this catches a module left out."""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


class ImageTest(unittest.TestCase):
    def test_every_operator_module_is_copied_into_the_image(self):
        with open(os.path.join(HERE, "..", "Dockerfile")) as fh:
            copied = set(re.findall(r"agent-operator/([\w.-]+)", fh.read()))
        modules = {f for f in os.listdir(HERE)
                   if f.endswith((".py", ".j2")) and not f.startswith("test") and f != "testlib.py"}
        self.assertEqual(modules - copied, set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
