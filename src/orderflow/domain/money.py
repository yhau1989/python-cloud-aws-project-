"""Money handling.

Floats are never used for currency. ``Decimal`` is quantised to the currency's
exponent at construction time, and currencies cannot be mixed by accident.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from orderflow.domain.enums import Currency
from orderflow.domain.errors import ValidationError

EXPONENTS: dict[Currency, Decimal] = {
    Currency.USD: Decimal("0.01"),
    Currency.EUR: Decimal("0.01"),
    Currency.COP: Decimal("1"),
}


@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal
    currency: Currency

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise TypeError("Money.amount must be a Decimal")
        quant = EXPONENTS[self.currency]
        object.__setattr__(self, "amount", self.amount.quantize(quant, ROUND_HALF_EVEN))
        if self.amount < 0:
            raise ValidationError("amount must not be negative", amount=str(self.amount))

    def __add__(self, other: Money) -> Money:
        self._assert_same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __mul__(self, factor: int) -> Money:
        if not isinstance(factor, int):
            raise TypeError("Money only supports integer multiplication")
        if factor < 0:
            raise ValidationError("quantity must not be negative")
        return Money(self.amount * factor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._assert_same_currency(other)
        if other.amount > self.amount:
            raise ValidationError("resulting amount would be negative")
        return Money(self.amount - other.amount, self.currency)

    def _assert_same_currency(self, other: Money) -> None:
        if self.currency is not other.currency:
            raise ValidationError(
                "currency mismatch", left=self.currency.value, right=other.currency.value
            )

    @classmethod
    def zero(cls, currency: Currency = Currency.USD) -> Money:
        return cls(Decimal("0"), currency)

    def to_str(self) -> str:
        return str(self.amount)

    @classmethod
    def parse(cls, raw: str, currency: Currency) -> Money:
        try:
            return cls(Decimal(raw), currency)
        except ArithmeticError as exc:  # decimal.InvalidOperation lives here
            raise ValidationError("invalid decimal amount", raw=raw) from exc
