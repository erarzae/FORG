"""Stock levels by product name."""


class OutOfStockError(ValueError):
    """More was requested than there is."""


class Stock:
    def __init__(self) -> None:
        self._levels: dict[str, int] = {}

    def level(self, product: str) -> int:
        return self._levels.get(product, 0)

    def add(self, product: str, count: int) -> None:
        if count <= 0:
            raise ValueError("The count must be positive.")
        self._levels[product] = self.level(product) + count

    def remove(self, product: str, count: int) -> None:
        if count > self.level(product):
            raise OutOfStockError(product)
        self._levels[product] = self.level(product) - count
