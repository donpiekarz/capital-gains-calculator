"""Interactive Brokers Flex XML parser."""

from __future__ import annotations

from collections import defaultdict
import datetime
from decimal import Decimal, InvalidOperation
import logging
from typing import TYPE_CHECKING

from defusedxml import ElementTree as ET

from cgt_calc.const import TICKER_RENAMES
from cgt_calc.exceptions import ParsingError
from cgt_calc.model import ActionType, BrokerTransaction

from .base_parsers import BaseSingleFileParser

if TYPE_CHECKING:
    from pathlib import Path
    from typing import TextIO
    from xml.etree.ElementTree import Element


LOGGER = logging.getLogger(__name__)

_SUPPORTED_TRADE_TYPES = {"ExchTrade", "BookTrade", "FracShare"}
_TRADE_CANCEL_TYPE = "TradeCancel"
_DIVIDEND_POST_CODE = "Po"
_CASH_ASSET_CATEGORY = "CASH"


def _require_attr(element: Element, name: str, file_path: Path) -> str:
    """Return a required XML attribute or raise a parsing error."""
    value = element.attrib.get(name, "")
    if value == "":
        raise ParsingError(file_path, f"Missing '{name}' on <{element.tag}>")
    return value


def _optional_attr(element: Element, name: str) -> str | None:
    """Return optional XML attribute as None when empty."""
    value = element.attrib.get(name, "")
    return value or None


def _parse_date(
    value: str, file_path: Path, element: Element, attr_name: str
) -> datetime.date:
    """Parse a YYYY-MM-DD date attribute."""
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as err:
        raise ParsingError(
            file_path,
            f"Invalid date in <{element.tag}> '{attr_name}': {value!r}",
        ) from err


def _parse_decimal(
    value: str,
    file_path: Path,
    element: Element,
    attr_name: str,
) -> Decimal:
    """Parse a decimal XML attribute."""
    try:
        return Decimal(value.replace(",", ""))
    except InvalidOperation as err:
        raise ParsingError(
            file_path,
            f"Invalid decimal in <{element.tag}> '{attr_name}': {value!r}",
        ) from err


def _normalized_symbol(symbol: str | None) -> str | None:
    """Normalize ticker aliases used internally by the calculator."""
    if not symbol:
        return None
    return TICKER_RENAMES.get(symbol, symbol)


def _trade_action_from_buy_sell(value: str, file_path: Path) -> ActionType:
    """Translate IBKR buy/sell values into internal action types."""
    if value == "BUY":
        return ActionType.BUY
    if value == "SELL":
        return ActionType.SELL
    raise ParsingError(file_path, f"Unsupported buy/sell value: {value!r}")


def _dividend_date(element: Element, file_path: Path) -> datetime.date:
    """Resolve the best available dividend payment date."""
    raw_date = (
        _optional_attr(element, "payDate")
        or _optional_attr(element, "reportDate")
        or _optional_attr(element, "date")
    )
    if raw_date is None:
        raise ParsingError(
            file_path,
            f"Missing payment date fields on <{element.tag}>",
        )
    return _parse_date(raw_date, file_path, element, "payDate/reportDate/date")


class InteractiveBrokersXMLParser(BaseSingleFileParser):
    """Parser for Interactive Brokers Flex XML statements."""

    arg_name = "interactive-brokers-xml"
    pretty_name = "Interactive Brokers"
    format_name = "XML"

    @classmethod
    def read_transactions(
        cls, file: TextIO, file_path: Path
    ) -> list[BrokerTransaction]:
        """Read broker transactions from a Flex XML statement."""
        try:
            root = ET.parse(file).getroot()
        except ET.ParseError as err:
            raise ParsingError(file_path, f"Invalid XML: {err}") from err

        statement = root.find("./FlexStatements/FlexStatement")
        if statement is None:
            raise ParsingError(
                file_path,
                "Couldn't find FlexStatement element, is this an IBKR Flex XML file?",
            )

        transactions: list[BrokerTransaction] = []
        transactions.extend(
            cls._read_trade_transactions(statement.findall("./Trades/Trade"), file_path)
        )
        transactions.extend(
            cls._read_interest_transactions(
                statement.findall("./TierInterestDetails/TierInterestDetail"),
                file_path,
            )
        )
        transactions.extend(
            cls._read_dividend_transactions(
                statement.findall("./ChangeInDividendAccruals/ChangeInDividendAccrual"),
                file_path,
            )
        )

        corporate_actions = statement.findall("./CorporateActions/CorporateAction")
        if corporate_actions:
            LOGGER.info(
                "Ignoring %d Interactive Brokers XML corporate action entries",
                len(corporate_actions),
            )
        transfers = statement.findall("./Transfers/Transfer")
        if transfers:
            LOGGER.info(
                "Ignoring %d Interactive Brokers XML transfer entries without dates",
                len(transfers),
            )

        transactions.sort(key=lambda txn: txn.date)
        return transactions

    @classmethod
    def _read_trade_transactions(
        cls,
        trade_elements: list[Element],
        file_path: Path,
    ) -> list[BrokerTransaction]:
        """Parse trade transactions from the Trades section."""
        cancelled_trade_ids = {
            orig_trade_id
            for element in trade_elements
            if element.attrib.get("transactionType") == _TRADE_CANCEL_TYPE
            for orig_trade_id in [element.attrib.get("origTradeID", "")]
            if orig_trade_id
        }

        transactions: list[BrokerTransaction] = []
        skipped_cash_trades = 0
        for element in trade_elements:
            transaction_type = _require_attr(element, "transactionType", file_path)
            if transaction_type == _TRADE_CANCEL_TYPE:
                continue
            if element.attrib.get("assetCategory") == _CASH_ASSET_CATEGORY:
                skipped_cash_trades += 1
                continue
            if transaction_type not in _SUPPORTED_TRADE_TYPES:
                raise ParsingError(
                    file_path,
                    f"Unsupported trade transaction type: {transaction_type!r}",
                )
            if element.attrib.get("tradeID", "") in cancelled_trade_ids:
                continue

            transactions.append(cls._trade_transaction_from_element(element, file_path))

        if skipped_cash_trades:
            LOGGER.info(
                "Ignoring %d Interactive Brokers XML FX/cash trade entries",
                skipped_cash_trades,
            )
        return transactions

    @staticmethod
    def _trade_transaction_from_element(
        element: Element,
        file_path: Path,
    ) -> BrokerTransaction:
        """Build a broker transaction from a <Trade> element."""
        symbol = _normalized_symbol(_optional_attr(element, "symbol"))
        quantity = abs(
            _parse_decimal(
                _require_attr(element, "quantity", file_path),
                file_path,
                element,
                "quantity",
            )
        )
        fees = -_parse_decimal(
            _require_attr(element, "ibCommission", file_path),
            file_path,
            element,
            "ibCommission",
        )

        return BrokerTransaction(
            date=_parse_date(
                _require_attr(element, "tradeDate", file_path),
                file_path,
                element,
                "tradeDate",
            ),
            action=_trade_action_from_buy_sell(
                _require_attr(element, "buySell", file_path),
                file_path,
            ),
            symbol=symbol,
            description=_require_attr(element, "description", file_path),
            quantity=quantity,
            price=_parse_decimal(
                _require_attr(element, "tradePrice", file_path),
                file_path,
                element,
                "tradePrice",
            ),
            fees=fees,
            amount=_parse_decimal(
                _require_attr(element, "netCash", file_path),
                file_path,
                element,
                "netCash",
            ),
            currency=_require_attr(element, "currency", file_path),
            broker="Interactive Brokers",
            isin=_optional_attr(element, "isin"),
        )

    @staticmethod
    def _read_interest_transactions(
        interest_elements: list[Element],
        file_path: Path,
    ) -> list[BrokerTransaction]:
        """Parse tier interest entries as interest transactions."""
        transactions: list[BrokerTransaction] = []
        for element in interest_elements:
            amount = _parse_decimal(
                _require_attr(element, "totalInterest", file_path),
                file_path,
                element,
                "totalInterest",
            )
            if amount == 0:
                continue
            interest_type = _require_attr(element, "interestType", file_path)
            transactions.append(
                BrokerTransaction(
                    date=_parse_date(
                        _require_attr(element, "reportDate", file_path),
                        file_path,
                        element,
                        "reportDate",
                    ),
                    action=ActionType.INTEREST,
                    symbol=None,
                    description=interest_type,
                    quantity=None,
                    price=None,
                    fees=Decimal(0),
                    amount=amount,
                    currency=_require_attr(element, "currency", file_path),
                    broker="Interactive Brokers",
                )
            )
        return transactions

    @staticmethod
    def _read_dividend_transactions(
        dividend_elements: list[Element],
        file_path: Path,
    ) -> list[BrokerTransaction]:
        """Collapse dividend accrual entries into dividend and tax transactions."""
        grouped: dict[str, list[Element]] = defaultdict(list)
        for index, element in enumerate(dividend_elements):
            key = element.attrib.get("actionID") or f"row-{index}"
            grouped[key].append(element)

        transactions: list[BrokerTransaction] = []
        for group in grouped.values():
            posting_rows = [
                element
                for element in group
                if element.attrib.get("code") == _DIVIDEND_POST_CODE
            ]
            if not posting_rows:
                continue

            first = posting_rows[0]
            pay_date = _dividend_date(first, file_path)
            symbol = _normalized_symbol(_optional_attr(first, "symbol"))
            gross_amount = sum(
                _parse_decimal(
                    _require_attr(element, "grossAmount", file_path),
                    file_path,
                    element,
                    "grossAmount",
                )
                for element in posting_rows
            )
            tax_amount = sum(
                _parse_decimal(
                    _require_attr(element, "tax", file_path),
                    file_path,
                    element,
                    "tax",
                )
                for element in posting_rows
            )
            currency = _require_attr(first, "currency", file_path)
            description = _require_attr(first, "description", file_path)

            if gross_amount != 0:
                transactions.append(
                    BrokerTransaction(
                        date=pay_date,
                        action=ActionType.DIVIDEND,
                        symbol=symbol,
                        description=description,
                        quantity=None,
                        price=None,
                        fees=Decimal(0),
                        amount=gross_amount,
                        currency=currency,
                        broker="Interactive Brokers",
                        isin=_optional_attr(first, "isin"),
                    )
                )
            if tax_amount != 0:
                transactions.append(
                    BrokerTransaction(
                        date=pay_date,
                        action=ActionType.DIVIDEND_TAX,
                        symbol=symbol,
                        description=f"{description} Tax",
                        quantity=None,
                        price=None,
                        fees=Decimal(0),
                        amount=-tax_amount,
                        currency=currency,
                        broker="Interactive Brokers",
                        isin=_optional_attr(first, "isin"),
                    )
                )

        return transactions
