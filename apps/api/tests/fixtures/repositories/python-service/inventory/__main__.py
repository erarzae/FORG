from inventory.stock import Stock

stock = Stock()
stock.add("example", 1)
print("example:", stock.level("example"))
