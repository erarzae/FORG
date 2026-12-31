import unittest

from greeter.names import clean_name


class NamesTest(unittest.TestCase):
    def test_whitespace(self) -> None:
        self.assertEqual(clean_name("  Ada   L "), "Ada L")

    def test_empty(self) -> None:
        with self.assertRaises(ValueError):
            clean_name("  ")
