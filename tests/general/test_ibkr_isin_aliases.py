"""Tests for ISIN symbol normalization."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from cgt_calc.isin_converter import IsinConverter
from cgt_calc.model import ActionType, BrokerTransaction, CurrencyCode, Isin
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
        currency=CurrencyCode("EUR"),
        broker="Interactive Brokers",
        isin=Isin("DE0005933931"),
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


@pytest.mark.parametrize("raw_symbol", ["IFRE", "IS3U"])
@pytest.mark.parametrize("raw_first", [False, True])
def test_france_fund_aliases_normalize_across_xml_and_raw(
    raw_symbol: str, *, raw_first: bool
) -> None:
    """A RAW row without an ISIN joins both Flex listings in either order."""
    converter = IsinConverter()
    isin = Isin("IE00BP3QZJ36")
    xml_rows = [_transaction("IFRE"), _transaction("IS3U")]
    for row in xml_rows:
        row.isin = isin
        row.description = "ISHARES MSCI FRANCE"
    raw_row = BrokerTransaction(
        date=date(2021, 1, 1),
        action=ActionType.BUY,
        symbol=raw_symbol,
        description="Manual opening holding",
        quantity=Decimal(1),
        price=Decimal(100),
        fees=Decimal(1),
        amount=Decimal(-101),
        currency=CurrencyCode("EUR"),
        broker="RAW",
    )
    transactions = [raw_row, *xml_rows] if raw_first else [*xml_rows, raw_row]

    converter.add_from_transactions(transactions)

    assert [row.symbol for row in transactions] == ["ISFR"] * 3
    assert converter.transaction_symbols[isin] == {"ISFR"}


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
        currency=CurrencyCode("PLN"),
        broker="Interactive Brokers",
        isin=Isin("PLLOTOS00025"),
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
        currency=CurrencyCode("PLN"),
        broker="Interactive Brokers",
        isin=Isin("PLPKN0000018"),
        source_symbol="LTSw",
        source_quantity=Decimal(130),
        source_isin=Isin("PLLOTOS00025"),
    )

    converter.add_from_transaction(original)
    converter.add_from_transaction(reorganization)

    assert reorganization.source_symbol == "LTS"
    assert converter.transaction_symbols[Isin("PLLOTOS00025")] == {"LTS"}
