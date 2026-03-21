"""Corporate exchanges preserve pooled cost through upstream's two passes."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from cgt_calc.currency_converter import CurrencyConverter
from cgt_calc.current_price_fetcher import CurrentPriceFetcher
from cgt_calc.exceptions import InvalidTransactionError
from cgt_calc.isin_converter import IsinConverter
from cgt_calc.main import CapitalGainsCalculator
from cgt_calc.model import ActionType, BrokerTransaction, CurrencyCode
from cgt_calc.report_view import EventKind, build_report_view
from cgt_calc.share_prices import SharePrices
from cgt_calc.spin_off_handler import SpinOffHandler
from tests.utils import report_text

if TYPE_CHECKING:
    from pathlib import Path


def _calculator() -> CapitalGainsCalculator:
    converter = CurrencyConverter(
        None,
        {
            date(2023, 1, 1): {"USD": Decimal(2)},
            date(2024, 6, 1): {"USD": Decimal(4)},
            date(2024, 6, 2): {"USD": Decimal(4)},
        },
    )
    return CapitalGainsCalculator(
        2024,
        converter,
        IsinConverter(),
        CurrentPriceFetcher(converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )


def _purchase() -> BrokerTransaction:
    return BrokerTransaction(
        date=date(2023, 1, 1),
        action=ActionType.BUY,
        symbol="OLD",
        description="Original holding",
        quantity=Decimal(10),
        price=Decimal(100),
        fees=Decimal(0),
        amount=Decimal(-1000),
        currency=CurrencyCode("USD"),
        broker="Interactive Brokers",
    )


def _exchange(source_quantity: str = "10", quantity: str = "20") -> BrokerTransaction:
    return BrokerTransaction(
        date=date(2024, 6, 1),
        action=ActionType.REORGANIZATION,
        symbol="NEW",
        description="Original shares exchanged for replacement shares",
        quantity=Decimal(quantity),
        price=None,
        fees=Decimal(0),
        amount=None,
        currency=CurrencyCode("USD"),
        broker="Interactive Brokers",
        source_symbol="OLD",
        source_quantity=Decimal(source_quantity),
    )


def test_reorganization_carries_original_gbp_cost_without_new_acquisition() -> None:
    """Changing the event's FX rate must not revalue the carried pool."""
    calculator = _calculator()
    report = calculator.calculate([_purchase(), _exchange()])

    assert calculator.portfolio["NEW"].quantity == Decimal(20)
    assert calculator.portfolio["NEW"].amount == Decimal(500)
    assert "OLD" not in calculator.portfolio
    assert date(2024, 6, 1) not in calculator.history.acquisition_list
    assert report.disposal_count == 0
    view = build_report_view(report)
    event = next(
        event
        for day in view.days
        for event in day.events
        if event.kind is EventKind.REORGANIZATION
    )
    assert event.symbol == "OLD"
    assert event.renamed_to == "NEW"
    assert event.cost == Decimal(500)
    assert event.pool_quantity == Decimal(20)
    assert event.pool_cost == Decimal(500)
    assert view.summary.acquisition_count == 0


def test_sale_of_replacement_shares_uses_carried_gbp_pool() -> None:
    """A later sale draws its cost from the original acquisition's GBP cost."""
    sale = BrokerTransaction(
        date=date(2024, 6, 2),
        action=ActionType.SELL,
        symbol="NEW",
        description="Sell replacement shares",
        quantity=Decimal(5),
        price=Decimal(40),
        fees=Decimal(0),
        amount=Decimal(200),
        currency=CurrencyCode("USD"),
        broker="Interactive Brokers",
    )
    calculator = _calculator()
    report = calculator.calculate([_purchase(), _exchange(), sale])

    assert report.disposal_count == 1
    assert report.allowable_costs == Decimal(125)
    assert report.capital_loss == Decimal(-75)
    assert calculator.portfolio["NEW"].quantity == Decimal(15)
    assert calculator.portfolio["NEW"].amount == Decimal(375)


def test_partial_reorganization_keeps_the_remaining_source_cost() -> None:
    """A partial tender moves only its proportion of the original pool."""
    calculator = _calculator()
    calculator.calculate([_purchase(), _exchange("4", "8")])

    assert calculator.portfolio["OLD"].quantity == Decimal(6)
    assert calculator.portfolio["OLD"].amount == Decimal(300)
    assert calculator.portfolio["NEW"].quantity == Decimal(8)
    assert calculator.portfolio["NEW"].amount == Decimal(200)


def test_reorganization_refuses_more_source_shares_than_are_held() -> None:
    """Missing source holdings must not create replacement shares."""
    with pytest.raises(InvalidTransactionError, match="more OLD than is held"):
        _calculator().calculate([_purchase(), _exchange("11", "22")])


def test_reorganization_report_describes_the_exchange(tmp_path: Path) -> None:
    """The PDF can render the new event and states the carried cost."""
    report = _calculator().calculate([_purchase(), _exchange()])

    text = report_text(report, tmp_path)

    assert "Share exchange: OLD to NEW" in text
    assert "carrying £500.00 of pooled cost" in text
    assert "NEW pool holds 20 units with cost £500.00" in text
