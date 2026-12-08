"""Domain tests: the aggregate is where the money and the invariants live."""

from __future__ import annotations

from decimal import Decimal

import pytest

from orderflow.domain.enums import Currency, OrderStatus
from orderflow.domain.errors import ConflictError, ValidationError
from orderflow.domain.money import Money
from orderflow.domain.order import Order, OrderLine


def money(value: str, currency: Currency = Currency.USD) -> Money:
    return Money(Decimal(value), currency)


class TestMoney:
    def test_quantises_to_currency_exponent(self) -> None:
        assert money("10.005").to_str() == "10.00"
        assert money("10.006").to_str() == "10.01"

    def test_cop_has_no_decimals(self) -> None:
        assert money("1500.6", Currency.COP).to_str() == "1501"

    def test_rejects_negative(self) -> None:
        with pytest.raises(ValidationError):
            money("-1")

    def test_rejects_float_construction(self) -> None:
        with pytest.raises(TypeError):
            Money(10.5, Currency.USD)  # type: ignore[arg-type]

    def test_addition_requires_same_currency(self) -> None:
        with pytest.raises(ValidationError):
            money("10") + money("10", Currency.EUR)

    def test_multiplication_is_integer_only(self) -> None:
        assert (money("2.50") * 4).to_str() == "10.00"
        with pytest.raises(TypeError):
            money("2.50") * 1.5  # type: ignore[operator]

    def test_subtraction_cannot_go_negative(self) -> None:
        with pytest.raises(ValidationError):
            money("5.00") - money("6.00")

    def test_parse_rejects_garbage(self) -> None:
        with pytest.raises(ValidationError):
            Money.parse("not-a-number", Currency.USD)


class TestOrderLine:
    def test_subtotal(self) -> None:
        line = OrderLine(sku="SKU-1", quantity=3, unit_price=money("19.99"))
        assert line.subtotal.to_str() == "59.97"

    @pytest.mark.parametrize("quantity", [0, -1, 10_001])
    def test_quantity_bounds(self, quantity: int) -> None:
        with pytest.raises(ValidationError):
            OrderLine(sku="SKU-1", quantity=quantity, unit_price=money("1.00"))

    def test_sku_bounds(self) -> None:
        with pytest.raises(ValidationError):
            OrderLine(sku="", quantity=1, unit_price=money("1.00"))
        with pytest.raises(ValidationError):
            OrderLine(sku="X" * 65, quantity=1, unit_price=money("1.00"))

    def test_record_round_trip_keeps_decimal_precision(self) -> None:
        line = OrderLine(sku="SKU-9", quantity=2, unit_price=money("0.10"))
        restored = OrderLine.from_record(line.to_record())
        assert restored.subtotal.to_str() == "0.20"


class TestOrderTotal:
    def test_sums_lines(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        order.add_line("SKU-1", 2, money("10.00"))
        order.add_line("SKU-2", 1, money("5.50"))
        assert order.total.to_str() == "25.50"

    def test_empty_order_is_zero(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        assert order.total.to_str() == "0.00"

    def test_rejects_line_in_another_currency(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        with pytest.raises(ValidationError):
            order.add_line("SKU-1", 1, money("10.00", Currency.EUR))


class TestOrderTransitions:
    def test_happy_path(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        order.add_line("SKU-1", 1, money("1.00"))
        order.transition_to(OrderStatus.PLACED)
        order.transition_to(OrderStatus.RESERVED)
        order.transition_to(OrderStatus.SHIPPED)
        assert order.status is OrderStatus.SHIPPED

    def test_cannot_place_empty_order(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        with pytest.raises(ConflictError):
            order.transition_to(OrderStatus.PLACED)

    @pytest.mark.parametrize(
        ("start", "target"),
        [
            (OrderStatus.DRAFT, OrderStatus.SHIPPED),
            (OrderStatus.PLACED, OrderStatus.DRAFT),
            (OrderStatus.SHIPPED, OrderStatus.CANCELLED),
            (OrderStatus.CANCELLED, OrderStatus.PLACED),
        ],
    )
    def test_illegal_transitions_are_rejected(
        self, start: OrderStatus, target: OrderStatus
    ) -> None:
        order = Order(customer_id="c1", currency=Currency.USD, status=start)
        with pytest.raises(ConflictError):
            order.transition_to(target)

    def test_version_bumps_on_every_mutation(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD)
        assert order.version == 0
        order.add_line("SKU-1", 1, money("1.00"))
        assert order.version == 1
        order.transition_to(OrderStatus.PLACED)
        assert order.version == 2

    def test_lines_only_in_draft(self) -> None:
        order = Order(customer_id="c1", currency=Currency.USD, status=OrderStatus.PLACED)
        with pytest.raises(ConflictError):
            order.add_line("SKU-1", 1, money("1.00"))


class TestOrderSerialisation:
    def test_record_round_trip(self) -> None:
        order = Order(customer_id="c-42", currency=Currency.EUR)
        order.add_line("SKU-1", 3, Money(Decimal("12.34"), Currency.EUR))
        order.transition_to(OrderStatus.PLACED)

        restored = Order.from_record(order.to_record())

        assert restored.order_id == order.order_id
        assert restored.customer_id == "c-42"
        assert restored.status is OrderStatus.PLACED
        assert restored.total.to_str() == "37.02"
        assert restored.version == order.version

    def test_record_uses_composite_keys(self) -> None:
        order = Order(customer_id="c-42", currency=Currency.USD)
        record = order.to_record()
        assert record["pk"] == f"ORDER#{order.order_id}"
        assert record["sk"] == "META"
