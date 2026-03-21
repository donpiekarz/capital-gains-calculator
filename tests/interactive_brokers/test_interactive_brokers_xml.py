"""Tests for the Interactive Brokers Flex XML parser."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from cgt_calc.model import ActionType
from cgt_calc.parsers.interactivebrokers_xml import InteractiveBrokersXMLParser


def test_flex_statement_parses_supported_sections() -> None:
    """Trades, interest, and dividend accruals should map to broker transactions."""
    xml_file = (
        Path("tests") / "interactive_brokers" / "data" / "test_flex_statement.xml"
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 8
    assert not any(txn.symbol == "EXS1d" for txn in transactions)
    assert not any(txn.symbol == "GBP.USD" for txn in transactions)

    frac_sale = next(txn for txn in transactions if txn.symbol == "PKN")
    assert frac_sale.date == date(2022, 8, 12)
    assert frac_sale.action == ActionType.SELL
    assert frac_sale.quantity == Decimal("0.75")
    assert frac_sale.price == Decimal("73.4884")
    assert frac_sale.amount == Decimal("55.1163")
    assert frac_sale.fees == Decimal(0)
    assert frac_sale.currency == "PLN"

    debit_interest = next(
        txn for txn in transactions if txn.description == "Debit Interest"
    )
    assert debit_interest.action == ActionType.INTEREST
    assert debit_interest.date == date(2024, 2, 16)
    assert debit_interest.amount == Decimal("-1.8")
    assert debit_interest.symbol is None

    equity_buy = next(txn for txn in transactions if txn.symbol == "IWDE")
    assert equity_buy.date == date(2025, 1, 10)
    assert equity_buy.action == ActionType.BUY
    assert equity_buy.quantity == Decimal(2)
    assert equity_buy.price == Decimal("100.50")
    assert equity_buy.fees == Decimal("1.25")
    assert equity_buy.amount == Decimal("-202.25")
    assert equity_buy.currency == "EUR"
    assert equity_buy.isin == "IE00B4L5Y983"

    option_expiry = next(
        txn for txn in transactions if txn.symbol == "INTC  250117C00045000"
    )
    assert option_expiry.action == ActionType.SELL
    assert option_expiry.quantity == Decimal(4)
    assert option_expiry.price == Decimal(0)
    assert option_expiry.amount == Decimal(0)
    assert option_expiry.currency == "USD"

    credit_interest = next(
        txn for txn in transactions if txn.description == "Credit Interest"
    )
    assert credit_interest.action == ActionType.INTEREST
    assert credit_interest.date == date(2025, 2, 1)
    assert credit_interest.amount == Decimal("0.57")

    acp_dividend = next(
        txn
        for txn in transactions
        if txn.symbol == "ACP" and txn.action == ActionType.DIVIDEND
    )
    assert acp_dividend.date == date(2025, 3, 10)
    assert acp_dividend.amount == Decimal("60.2")
    assert acp_dividend.currency == "PLN"

    acp_tax = next(
        txn
        for txn in transactions
        if txn.symbol == "ACP" and txn.action == ActionType.DIVIDEND_TAX
    )
    assert acp_tax.date == date(2025, 3, 10)
    assert acp_tax.amount == Decimal("-11.44")

    isf_dividend = next(
        txn
        for txn in transactions
        if txn.symbol == "ISF" and txn.action == ActionType.DIVIDEND
    )
    assert isf_dividend.date == date(2025, 3, 15)
    assert isf_dividend.amount == Decimal("5.00")
    assert isf_dividend.currency == "GBP"


def test_dividend_without_pay_date_falls_back_to_report_date(tmp_path: Path) -> None:
    """Some IBKR accrual rows omit payDate and need a reportDate fallback."""
    xml_file = tmp_path / "missing-paydate.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2021-01-01"
      toDate="2021-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <ChangeInDividendAccruals>
        <ChangeInDividendAccrual
          accountId="U3452251"
          currency="USD"
          symbol="AAPL"
          description="APPLE INC"
          reportDate="2021-05-07"
          date="2021-04-27"
          exDate="2021-04-28"
          grossAmount="2.2"
          netAmount="1.87"
          tax="0.33"
          code="Po"
          actionID="div-1"
        />
        <ChangeInDividendAccrual
          accountId="U3452251"
          currency="USD"
          symbol="AAPL"
          description="APPLE INC"
          reportDate="2021-05-10"
          date="2021-04-27"
          exDate="2021-04-28"
          grossAmount="-2.2"
          netAmount="-1.87"
          tax="-0.33"
          code="Re"
          actionID="div-1"
        />
      </ChangeInDividendAccruals>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 2
    assert transactions[0].date == date(2021, 5, 7)
    assert transactions[0].action == ActionType.DIVIDEND
    assert transactions[1].date == date(2021, 5, 7)
    assert transactions[1].action == ActionType.DIVIDEND_TAX
    assert transactions[1].amount == Decimal("-0.33")


def test_real_trades_xml_smoke() -> None:
    """The real workspace sample should parse when available locally."""
    xml_file = Path("Trades.xml")
    if not xml_file.is_file():
        pytest.skip("Local Trades.xml sample is not available in this workspace")

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert transactions
    assert any(txn.action == ActionType.BUY for txn in transactions)
    assert any(txn.action == ActionType.SELL for txn in transactions)
    assert any(txn.action == ActionType.DIVIDEND for txn in transactions)
    assert any(txn.action == ActionType.INTEREST for txn in transactions)
