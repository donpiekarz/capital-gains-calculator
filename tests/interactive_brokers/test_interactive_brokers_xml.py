"""Tests for the Interactive Brokers Flex XML parser."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging
from pathlib import Path

import pytest

from cgt_calc.currency_converter import CurrencyConverter
from cgt_calc.current_price_fetcher import CurrentPriceFetcher
from cgt_calc.exceptions import InvalidTransactionError
from cgt_calc.isin_converter import IsinConverter
from cgt_calc.main import CapitalGainsCalculator
from cgt_calc.model import ActionType
from cgt_calc.parsers.interactivebrokers_xml import InteractiveBrokersXMLParser
from cgt_calc.share_prices import SharePrices
from cgt_calc.spin_off_handler import SpinOffHandler


def test_flex_statement_parses_supported_sections() -> None:
    """Trades, interest, and dividend accruals should map to broker transactions."""
    xml_file = (
        Path("tests") / "interactive_brokers" / "data" / "test_flex_statement.xml"
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 9
    assert not any(txn.symbol == "GBP.USD" for txn in transactions)

    rebooked_buy = next(
        txn
        for txn in transactions
        if txn.symbol == "EXS1d" and txn.action == ActionType.BUY
    )
    assert rebooked_buy.date == date(2025, 1, 15)
    assert rebooked_buy.quantity == Decimal(8)
    assert rebooked_buy.price == Decimal("115.98")
    assert rebooked_buy.fees == Decimal(0)
    assert rebooked_buy.amount == Decimal("-927.84")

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


def test_transfer_rows_without_identifiers_warn_and_skip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """IBKR XML transfer rows without identifiers should warn and be skipped."""
    xml_file = tmp_path / "unidentified-transfers.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2025-01-01"
      toDate="2025-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Transfers>
        <Transfer
          currency="PLN"
          fxRateToBase="0.1966"
          company="--"
          account="29 2490 1015 0000 0000 0018 9895"
          accountName=""
          deliveringBroker="0000"
          quantity="3900"
          transferPrice="0"
          positionAmount="6009.9"
          positionAmountInBase="1181.54634"
        />
      </Transfers>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert transactions == []
    assert "Skipping Interactive Brokers XML transfer entry because missing symbol, ISIN, and date/reportDate/tradeDate fields" in caplog.text
    assert '<Transfer currency="PLN"' in caplog.text
    assert 'quantity="3900"' in caplog.text


def test_interdepot_transfer_rows_are_ignored_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """InterDepot transfers should be skipped with an explicit per-row warning."""
    xml_file = tmp_path / "interdepot-transfers.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2025-01-01"
      toDate="2025-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Transfers>
        <Transfer
          currency="CHF"
          fxRateToBase="0.88287"
          company="--"
          account="U3452251"
          accountName=""
          deliveringBroker="InterDepot"
          quantity="-40"
          transferPrice="0"
          positionAmount="-2026.44"
          positionAmountInBase="-1789.0830828"
        />
        <Transfer
          currency="EUR"
          fxRateToBase="0.8379"
          company="--"
          account="U3452251"
          accountName=""
          deliveringBroker="InterDepot"
          quantity="40"
          transferPrice="0"
          positionAmount="2204"
          positionAmountInBase="1846.7316"
        />
      </Transfers>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert transactions == []
    assert caplog.text.count("Skipping Interactive Brokers XML transfer entry because internal custody/currency move from InterDepot") == 2
    assert 'quantity="-40"' in caplog.text
    assert 'quantity="40"' in caplog.text


def test_identifiable_transfer_rows_warn_and_skip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Identifiable IBKR transfer rows should warn and be skipped without aborting."""
    xml_file = tmp_path / "identified-transfers.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2025-01-01"
      toDate="2025-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Transfers>
        <Transfer
          currency="USD"
          symbol="BB"
          reportDate="2025-02-12"
          fxRateToBase="0.80362"
          company="BLACKBERRY LTD"
          account="CS-847717-36"
          accountName=""
          deliveringBroker="5046"
          quantity="7209.46"
          transferPrice="0"
          positionAmount="8929.997629"
          positionAmountInBase="7176.68609403"
        />
      </Transfers>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert transactions == []
    assert "Skipping Interactive Brokers XML transfer entry because transfer parsing is not supported yet" in caplog.text
    assert 'symbol="BB"' in caplog.text
    assert 'quantity="7209.46"' in caplog.text


def test_trade_cancel_rebook_keeps_replacement_transaction(tmp_path: Path) -> None:
    """TradeCancel rows should remove the canceled transaction, not its replacement."""
    xml_file = tmp_path / "trade-cancel-rebook.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2021-01-01"
      toDate="2024-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Trades>
        <Trade
          accountId="U3452251"
          currency="CHF"
          assetCategory="STK"
          subCategory="ETF"
          symbol="DAXEXz"
          description="ISHARES CORE DAX DE EUR ACC"
          securityID="DE0005933931"
          securityIDType="ISIN"
          isin="DE0005933931"
          tradeID="baseline-buy"
          transactionID="baseline-buy-transaction"
          reportDate="2021-01-07"
          tradeDate="2021-01-07"
          transactionType="ExchTrade"
          quantity="1"
          tradePrice="129.4"
          proceeds="-129.4"
          ibCommission="-3.88"
          netCash="-133.28"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="EUR"
          assetCategory="STK"
          subCategory="ETF"
          symbol="EXS1d"
          description="ISHARES CORE DAX DE EUR ACC"
          securityID="DE0005933931"
          securityIDType="ISIN"
          isin="DE0005933931"
          tradeID="rebooked-buy"
          transactionID="cancelled-transaction"
          reportDate="2021-02-01"
          tradeDate="2021-02-01"
          transactionType="ExchTrade"
          quantity="8"
          tradePrice="115.98"
          proceeds="-927.84"
          ibCommission="-1.25"
          netCash="-929.09"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="EUR"
          assetCategory="STK"
          subCategory="ETF"
          symbol="EXS1d"
          description="ISHARES CORE DAX DE EUR ACC"
          securityID="DE0005933931"
          securityIDType="ISIN"
          isin="DE0005933931"
          reportDate="2021-02-02"
          tradeDate="2021-02-01"
          transactionType="TradeCancel"
          quantity="-8"
          tradePrice="115.98"
          proceeds="927.84"
          ibCommission="0"
          netCash="927.84"
          buySell="BUY (Ca.)"
          origTradeID="rebooked-buy"
          origTransactionID="cancelled-transaction"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="EUR"
          assetCategory="STK"
          subCategory="ETF"
          symbol="EXS1d"
          description="ISHARES CORE DAX DE EUR ACC"
          securityID="DE0005933931"
          securityIDType="ISIN"
          isin="DE0005933931"
          tradeID="rebooked-buy"
          transactionID="replacement-transaction"
          reportDate="2021-02-02"
          tradeDate="2021-02-01"
          transactionType="ExchTrade"
          quantity="8"
          tradePrice="115.98"
          proceeds="-927.84"
          ibCommission="0"
          netCash="-927.84"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="EUR"
          assetCategory="STK"
          subCategory="ETF"
          symbol="DAXEXz"
          description="ISHARES CORE DAX DE EUR ACC"
          securityID="DE0005933931"
          securityIDType="ISIN"
          isin="DE0005933931"
          tradeID="final-sale"
          transactionID="sale-transaction"
          reportDate="2024-02-15"
          tradeDate="2024-02-15"
          transactionType="ExchTrade"
          quantity="-9"
          tradePrice="142.7"
          proceeds="1284.3"
          ibCommission="-2.81"
          netCash="1281.49"
          buySell="SELL"
          levelOfDetail="EXECUTION"
        />
      </Trades>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 3
    corrected_buy = next(
        txn
        for txn in transactions
        if txn.symbol == "EXS1d" and txn.action == ActionType.BUY
    )
    assert corrected_buy.amount == Decimal("-927.84")
    assert corrected_buy.fees == Decimal(0)

    currency_converter = CurrencyConverter(
        None,
        {
            date(2021, 1, 7): {"CHF": Decimal(1)},
            date(2021, 2, 1): {"EUR": Decimal(1)},
            date(2024, 2, 15): {"EUR": Decimal(1)},
        },
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    calculator.prepare_history(transactions)
    assert not calculator.portfolio
    report = calculator.calculate_capital_gain()

    assert all(entry.quantity == 0 for entry in report.portfolio)


def test_trade_taxes_are_included_in_fees_for_taxed_buys(tmp_path: Path) -> None:
    """IBKR trade taxes such as UK stamp duty should feed acquisition cost basis."""
    xml_file = tmp_path / "taxed-buy.xml"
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
      <Trades>
        <Trade
          accountId="U3452251"
          currency="GBP"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="OCDO"
          description="OCADO GROUP PLC"
          securityID="GB00B3MBS747"
          securityIDType="ISIN"
          isin="GB00B3MBS747"
          tradeID="trade-1"
          reportDate="2021-06-04"
          tradeDate="2021-06-04"
          transactionType="ExchTrade"
          quantity="100"
          tradePrice="18.785"
          proceeds="-1878.5"
          taxes="-9.3925"
          ibCommission="-1.17"
          netCash="-1889.0625"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
      </Trades>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 1
    taxed_buy = transactions[0]
    assert taxed_buy.fees == Decimal("10.5625")
    assert taxed_buy.amount == Decimal("-1889.0625")

    currency_converter = CurrencyConverter(
        None, {date(2021, 6, 18): {"USD": Decimal(1)}}
    )
    calculator = CapitalGainsCalculator(
        2021,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    calculator.prepare_history(transactions)


def test_closing_sale_without_prior_buy_raises_error(
    tmp_path: Path,
) -> None:
    """A sell-only history should fail instead of inferring an opening pool."""
    xml_file = tmp_path / "opening-position-sale.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2025-01-01"
      toDate="2025-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Trades>
        <Trade
          accountId="U3452251"
          currency="PLN"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="CIG"
          description="CIGAMES"
          securityID="PLCTINT00018"
          securityIDType="ISIN"
          isin="PLCTINT00018"
          tradeID="sell-1"
          transactionID="sell-1-transaction"
          reportDate="2025-06-25"
          tradeDate="2025-06-25"
          transactionType="ExchTrade"
          quantity="-1000"
          tradePrice="2.21"
          proceeds="2210"
          cost="-1541"
          ibCommission="0"
          netCash="2210"
          buySell="SELL"
          openCloseIndicator="C"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="PLN"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="CIG"
          description="CIGAMES"
          securityID="PLCTINT00018"
          securityIDType="ISIN"
          isin="PLCTINT00018"
          tradeID="sell-2"
          transactionID="sell-2-transaction"
          reportDate="2025-06-25"
          tradeDate="2025-06-25"
          transactionType="ExchTrade"
          quantity="-2900"
          tradePrice="2.21"
          proceeds="6409"
          cost="-4468.9"
          ibCommission="0"
          netCash="6409"
          buySell="SELL"
          openCloseIndicator="C"
          levelOfDetail="EXECUTION"
        />
      </Trades>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert [txn.broker_cost for txn in transactions] == [
        Decimal(1541),
        Decimal("4468.9"),
    ]

    currency_converter = CurrencyConverter(
        None,
        {
            date(2025, 6, 25): {"PLN": Decimal(1)},
        },
    )
    calculator = CapitalGainsCalculator(
        2025,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    with pytest.raises(InvalidTransactionError, match="missing the opening trade"):
        calculator.prepare_history(transactions)


def test_option_trade_prices_are_scaled_by_contract_multiplier(
    tmp_path: Path,
) -> None:
    """IBKR option prices are quoted per share and must be multiplied by contract size."""
    xml_file = tmp_path / "option-buy.xml"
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
      <Trades>
        <Trade
          accountId="U3452251"
          currency="USD"
          assetCategory="OPT"
          subCategory="C"
          symbol="INTC  230120C00100000"
          description="INTC 20JAN23 100.0 C"
          tradeID="trade-1"
          multiplier="100"
          strike="100"
          reportDate="2021-06-18"
          expiry="2023-01-20"
          tradeDate="2021-06-18"
          transactionType="ExchTrade"
          quantity="4"
          tradePrice="1.15"
          proceeds="-460"
          taxes="0"
          ibCommission="-1.6312"
          netCash="-461.6312"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
      </Trades>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    assert len(transactions) == 1
    option_buy = transactions[0]
    assert option_buy.quantity == 4
    assert option_buy.price == 115
    assert option_buy.fees == Decimal("1.6312")
    assert option_buy.amount == Decimal("-461.6312")

    currency_converter = CurrencyConverter(
        None, {date(2021, 6, 18): {"USD": Decimal(1)}}
    )
    calculator = CapitalGainsCalculator(
        2021,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    calculator.prepare_history(transactions)


def test_corporate_actions_support_share_reorganization(tmp_path: Path) -> None:
    """Corporate action chains should create holdings before same-day frac-share sells."""
    xml_file = tmp_path / "corporate-actions.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2020-01-01"
      toDate="2020-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Trades>
        <Trade
          accountId="U3452251"
          currency="USD"
          fxRateToBase="0.76208"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="MCK"
          description="MCKESSON CORP"
          securityID="US58155Q1031"
          securityIDType="ISIN"
          isin="US58155Q1031"
          tradeID="buy-mck"
          reportDate="2020-03-06"
          tradeDate="2020-03-06"
          transactionType="ExchTrade"
          quantity="3"
          tradePrice="140.22"
          proceeds="-420.66"
          ibCommission="-0.35085725"
          netCash="-421.01085725"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="USD"
          fxRateToBase="0.81431"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="CHNG"
          description="CHANGE HEALTHCARE INC"
          securityID="US15912K1007"
          securityIDType="ISIN"
          isin="US15912K1007"
          reportDate="2020-03-13"
          tradeDate="2020-03-13"
          transactionType="FracShare"
          quantity="-0.2258"
          tradePrice="10.4344"
          proceeds="2.35608752"
          ibCommission="0"
          netCash="2.35608752"
          buySell="SELL"
          levelOfDetail="EXECUTION"
        />
      </Trades>
      <CorporateActions>
        <CorporateAction
          accountId="U3452251"
          currency="USD"
          symbol="MCK"
          description="MCK tendered"
          reportDate="2020-03-09"
          dateTime="2020-03-09;194500"
          quantity="-3"
          value="0"
          proceeds="0"
          amount="0"
          type="TO"
          actionID="86862641"
          isin="US58155Q1031"
        />
        <CorporateAction
          accountId="U3452251"
          currency="USD"
          symbol="MCK.ODD"
          description="MCK odd lot received"
          reportDate="2020-03-09"
          dateTime="2020-03-09;194500"
          quantity="3"
          value="0"
          proceeds="0"
          amount="0"
          type="TO"
          actionID="86862641"
          isin="US581990ODD3"
        />
        <CorporateAction
          accountId="U3452251"
          currency="USD"
          symbol="CHNG"
          description="CHNG received in merger"
          reportDate="2020-03-13"
          dateTime="2020-03-12;202500"
          quantity="34.2258"
          value="369.63864"
          proceeds="0"
          amount="0"
          type="TC"
          actionID="86923946"
          isin="US15912K1007"
        />
        <CorporateAction
          accountId="U3452251"
          currency="USD"
          symbol="MCK.ODD"
          description="MCK odd lot surrendered"
          reportDate="2020-03-13"
          dateTime="2020-03-12;202500"
          quantity="-3"
          value="-346.022838"
          proceeds="0"
          amount="0"
          type="TC"
          actionID="86923946"
          isin="US581990ODD3"
        />
      </CorporateActions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)

    reorganizations = [
        txn for txn in transactions if txn.action == ActionType.REORGANIZATION
    ]
    assert len(reorganizations) == 2

    currency_converter = CurrencyConverter(
        None,
        {
            date(2020, 3, 6): {"USD": Decimal(1)},
            date(2020, 3, 9): {"USD": Decimal(1)},
            date(2020, 3, 13): {"USD": Decimal(1)},
        },
    )
    calculator = CapitalGainsCalculator(
        2020,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    calculator.prepare_history(transactions)
    report = calculator.calculate_capital_gain()

    portfolio = {entry.symbol: entry for entry in report.portfolio}
    assert "MCK" not in portfolio
    assert "MCK.ODD" not in portfolio
    assert portfolio["CHNG"].quantity == Decimal(34)


def test_corporate_action_source_aliases_normalize_before_reorganization(
    tmp_path: Path,
) -> None:
    """Corporate action source aliases should resolve to the owned ISIN symbol."""
    xml_file = tmp_path / "corporate-actions-alias.xml"
    xml_file.write_text(
        """
<FlexQueryResponse queryName="Trades" type="AF">
  <FlexStatements count="1">
    <FlexStatement
      accountId="U3452251"
      fromDate="2022-01-01"
      toDate="2022-12-31"
      period=""
      whenGenerated="2026-03-21;114531"
    >
      <Trades>
        <Trade
          accountId="U3452251"
          currency="PLN"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="LTS"
          description="GRUPA LOTOS SA"
          securityID="PLLOTOS00025"
          securityIDType="ISIN"
          isin="PLLOTOS00025"
          tradeID="buy-lts"
          reportDate="2022-01-03"
          tradeDate="2022-01-03"
          transactionType="ExchTrade"
          quantity="130"
          tradePrice="30"
          proceeds="-3900"
          ibCommission="-1"
          netCash="-3901"
          buySell="BUY"
          levelOfDetail="EXECUTION"
        />
        <Trade
          accountId="U3452251"
          currency="PLN"
          assetCategory="STK"
          subCategory="COMMON"
          symbol="PKN"
          description="POLSKI KONCERN NAFTOWY ORLEN"
          securityID="PLPKN0000018"
          securityIDType="ISIN"
          isin="PLPKN0000018"
          reportDate="2022-08-12"
          tradeDate="2022-08-12"
          transactionType="FracShare"
          quantity="-0.75"
          tradePrice="73.4884"
          proceeds="55.1163"
          ibCommission="0"
          netCash="55.1163"
          buySell="SELL"
          levelOfDetail="EXECUTION"
        />
      </Trades>
      <CorporateActions>
        <CorporateAction
          accountId="U3452251"
          currency="PLN"
          symbol="LTSw"
          description="LTS merged into PKN"
          reportDate="2022-08-12"
          dateTime="2022-08-01;202500"
          quantity="-130"
          value="-10270"
          proceeds="0"
          amount="0"
          type="TC"
          actionID="110444212"
          isin="PLLOTOS00025"
        />
        <CorporateAction
          accountId="U3452251"
          currency="PLN"
          symbol="PKN"
          description="LTS merged into PKN"
          reportDate="2022-08-12"
          dateTime="2022-08-01;202500"
          quantity="139.75"
          value="10103.925"
          proceeds="0"
          amount="0"
          type="TC"
          actionID="110444212"
          isin="PLPKN0000018"
        />
      </CorporateActions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
""".strip(),
        encoding="utf-8",
    )

    transactions = InteractiveBrokersXMLParser().load_from_file(xml_file)
    reorganization = next(
        txn for txn in transactions if txn.action == ActionType.REORGANIZATION
    )
    assert reorganization.source_symbol == "LTSw"
    assert reorganization.source_isin == "PLLOTOS00025"

    currency_converter = CurrencyConverter(
        None,
        {
            date(2022, 1, 3): {"PLN": Decimal(1)},
            date(2022, 8, 12): {"PLN": Decimal(1)},
        },
    )
    calculator = CapitalGainsCalculator(
        2022,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )

    calculator.prepare_history(transactions)
    report = calculator.calculate_capital_gain()

    portfolio = {entry.symbol: entry for entry in report.portfolio}
    assert "LTS" not in portfolio
    assert portfolio["PKN"].quantity == Decimal(139)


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
