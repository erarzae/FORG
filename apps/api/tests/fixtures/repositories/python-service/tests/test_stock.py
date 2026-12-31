import unittest

from inventory import OutOfStockError, Stock


class StockTest(unittest.TestCase):
    def test_adding_and_removing(self) -> None:
        stock = Stock()
        stock.add("tea", 3)
        stock.remove("tea", 2)
        self.assertEqual(stock.level("tea"), 1)

    def test_removing_too_many(self) -> None:
        with self.assertRaises(OutOfStockError):
            Stock().remove("tea", 1)


if __name__ == "__main__":
    unittest.main()
