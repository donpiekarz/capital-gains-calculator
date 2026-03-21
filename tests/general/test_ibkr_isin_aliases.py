"""Tests for ISIN symbol normalization."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from cgt_calc.isin_converter import IsinConverter
from cgt_calc.model import ActionType, Isin
from cgt_calc.parsers.interactivebrokers_xml import InteractiveBrokersXMLTransaction


def _transaction(symbol: str) -> InteractiveBrokersXMLTransaction:
    return InteractiveBrokersXMLTransaction(
        date=date(2021, 1, 1),
        action=ActionType.BUY,
        symbol=symbol,
        description="ISHARES CORE DAX UCITS ETF D",
        quantity=Decimal(1),
        price=Decimal(100),
        fees=Decimal(1),
        amount=Decimal(-101),
        currency="EUR",
        broker="Interactive Brokers",
        isin="DE0005933931",
    )


def test_add_from_transaction_normalizes_later_alias_to_existing_symbol() -> None:
    """Later ticker aliases should be rewritten to the existing ISIN symbol."""
    converter = IsinConverter()

    original = _transaction("DAXEXz")
    alias = _transaction("EXS1d")

    converter.add_from_transaction(original)
    converter.add_from_transaction(alias)

    assert original.symbol == "DAXEXz"
    assert alias.symbol == "DAXEXz"
    assert converter.transaction_symbols[Isin("DE0005933931")] == {"DAXEXz"}


def test_add_from_transaction_normalizes_reorganization_source_alias() -> None:
    """Reorganization source aliases should be rewritten from known ISIN mappings."""
    converter = IsinConverter()

    original = InteractiveBrokersXMLTransaction(
        date=date(2022, 1, 3),
        action=ActionType.BUY,
        symbol="LTS",
        description="GRUPA LOTOS SA",
        quantity=Decimal(130),
        price=Decimal(30),
        fees=Decimal(1),
        amount=Decimal(-3901),
        currency="PLN",
        broker="Interactive Brokers",
        isin="PLLOTOS00025",
    )
    reorganization = InteractiveBrokersXMLTransaction(
        date=date(2022, 8, 12),
        action=ActionType.REORGANIZATION,
        symbol="PKN",
        description="LTS merged into PKN",
        quantity=Decimal("139.75"),
        price=None,
        fees=Decimal(0),
        amount=None,
        currency="PLN",
        broker="Interactive Brokers",
        isin="PLPKN0000018",
        source_symbol="LTSw",
        source_quantity=Decimal(130),
        source_isin="PLLOTOS00025",
    )

    converter.add_from_transaction(original)
    converter.add_from_transaction(reorganization)

    assert reorganization.source_symbol == "LTS"
    assert converter.transaction_symbols[Isin("PLLOTOS00025")] == {"LTS"}
