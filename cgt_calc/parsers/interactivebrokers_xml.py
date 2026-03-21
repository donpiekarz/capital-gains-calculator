"""Interactive Brokers Flex XML parser."""

from __future__ import annotations

from collections import defaultdict
import datetime
from decimal import Decimal, InvalidOperation
import logging
from typing import TYPE_CHECKING

from defusedxml import ElementTree as ET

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
_OPTION_ASSET_CATEGORY = "OPT"
_SUPPORTED_CORPORATE_ACTION_TYPES = {"TO", "TC"}
_CORPORATE_ACTION_GROUP_SIZE = 2
_IGNORED_TRANSFER_BROKERS = {"InterDepot"}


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
    """Read a ticker; the shared loader applies dated ticker renames."""
    return symbol or None


def _element_xml(element: Element) -> str:
    """Serialize an XML element for actionable parse errors."""
    return ET.tostring(element, encoding="unicode").strip()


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


def _transaction_sort_key(
    transaction: BrokerTransaction,
) -> tuple[datetime.date, int, str]:
    """Sort transactions so cash funding/acquisitions happen before disposals."""
    action_priority = {
        ActionType.TRANSFER: 0,
        ActionType.REORGANIZATION: 1,
        ActionType.BUY: 2,
        ActionType.STOCK_ACTIVITY: 2,
        ActionType.SPIN_OFF: 2,
        ActionType.STOCK_SPLIT: 2,
        ActionType.REINVEST_SHARES: 2,
        ActionType.SELL: 3,
        ActionType.CASH_MERGER: 3,
        ActionType.FULL_REDEMPTION: 3,
        ActionType.FEE: 4,
        ActionType.DIVIDEND: 4,
        ActionType.DIVIDEND_TAX: 4,
        ActionType.INTEREST: 4,
    }
    return (
        transaction.date,
        action_priority.get(transaction.action, 5),
        transaction.description,
    )


class InteractiveBrokersXMLTransaction(BrokerTransaction):
    """A Flex row whose ISIN identifies its exported ticker aliases."""


class InteractiveBrokersXMLParser(BaseSingleFileParser):
    """Parser for Interactive Brokers Flex XML statements."""

    arg_name = "interactive-brokers-xml"
    pretty_name = "Interactive Brokers"
    format_name = "XML"

    @classmethod
    def recognise(cls, text: str, file_path: Path) -> list[str]:  # noqa: ARG003
        """Recognise a Flex statement without treating other XML as IBKR data."""
        return [cls.arg_name] if "<FlexQueryResponse" in text else []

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
        transactions.extend(
            cls._read_corporate_action_transactions(
                statement.findall("./CorporateActions/CorporateAction"),
                file_path,
            )
        )
        transfers = statement.findall("./Transfers/Transfer")
        if transfers:
            ignored_transfers = [
                element
                for element in transfers
                if _optional_attr(element, "deliveringBroker")
                in _IGNORED_TRANSFER_BROKERS
            ]
            if ignored_transfers:
                ignored_brokers = sorted(
                    {
                        broker
                        for element in ignored_transfers
                        if (broker := _optional_attr(element, "deliveringBroker"))
                    }
                )
                LOGGER.warning(
                    "Ignoring %d Interactive Brokers XML transfer entr%s from %s "
                    "because they appear to be internal custody/currency moves "
                    "without enough detail to map safely to taxable trades",
                    len(ignored_transfers),
                    "y" if len(ignored_transfers) == 1 else "ies",
                    ", ".join(ignored_brokers),
                )
            transfers = [
                element for element in transfers if element not in ignored_transfers
            ]
        if transfers:
            unidentified_transfers = [
                element
                for element in transfers
                if not any(
                    _optional_attr(element, attr_name)
                    for attr_name in ("symbol", "isin", "date", "reportDate", "tradeDate")
                )
            ]
            if unidentified_transfers:
                failed_row = _element_xml(unidentified_transfers[0])
                raise ParsingError(
                    file_path,
                    "Interactive Brokers XML transfer entries are present but "
                    "cannot be identified because they do not include symbol, "
                    "ISIN, or date fields. Failed row:\n"
                    f"{failed_row}",
                )
            raise ParsingError(
                file_path,
                "Interactive Brokers XML transfer entries are not supported yet",
            )

        transactions.sort(key=_transaction_sort_key)
        return transactions

    @classmethod
    def _read_trade_transactions(
        cls,
        trade_elements: list[Element],
        file_path: Path,
    ) -> list[BrokerTransaction]:
        """Parse trade transactions from the Trades section."""
        cancelled_transaction_ids: set[str] = set()
        cancelled_trade_id_counts: defaultdict[str, int] = defaultdict(int)
        for element in trade_elements:
            if element.attrib.get("transactionType") != _TRADE_CANCEL_TYPE:
                continue

            orig_transaction_id = element.attrib.get("origTransactionID", "")
            if orig_transaction_id and orig_transaction_id != "0":
                cancelled_transaction_ids.add(orig_transaction_id)
                continue

            orig_trade_id = element.attrib.get("origTradeID", "")
            if orig_trade_id:
                cancelled_trade_id_counts[orig_trade_id] += 1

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
            transaction_id = element.attrib.get("transactionID", "")
            if transaction_id and transaction_id in cancelled_transaction_ids:
                continue

            trade_id = element.attrib.get("tradeID", "")
            if trade_id and cancelled_trade_id_counts[trade_id] > 0:
                cancelled_trade_id_counts[trade_id] -= 1
                continue

            transactions.append(cls._trade_transaction_from_element(element, file_path))

        if skipped_cash_trades:
            LOGGER.info(
                "Ignoring %d Interactive Brokers XML FX/cash trade entries",
                skipped_cash_trades,
            )
        return transactions

    @staticmethod
    def _read_corporate_action_transactions(
        action_elements: list[Element],
        file_path: Path,
    ) -> list[BrokerTransaction]:
        """Parse corporate action pairs into non-taxable reorganizations."""
        grouped: dict[str, list[Element]] = defaultdict(list)
        for index, element in enumerate(action_elements):
            key = element.attrib.get("actionID") or f"row-{index}"
            grouped[key].append(element)

        return [
            InteractiveBrokersXMLParser._corporate_action_transaction_from_group(
                group,
                file_path,
            )
            for group in grouped.values()
        ]

    @staticmethod
    def _corporate_action_transaction_from_group(
        group: list[Element],
        file_path: Path,
    ) -> BrokerTransaction:
        """Convert a two-row corporate action exchange into a reorganization."""
        if len(group) != _CORPORATE_ACTION_GROUP_SIZE:
            raise ParsingError(
                file_path,
                "Unsupported Interactive Brokers corporate action group size: "
                f"{len(group)}",
            )

        action_types = {_require_attr(element, "type", file_path) for element in group}
        unsupported_types = action_types - _SUPPORTED_CORPORATE_ACTION_TYPES
        if unsupported_types:
            raise ParsingError(
                file_path,
                "Unsupported Interactive Brokers corporate action type(s): "
                f"{sorted(unsupported_types)}",
            )

        positive_rows = []
        negative_rows = []
        for element in group:
            quantity = _parse_decimal(
                _require_attr(element, "quantity", file_path),
                file_path,
                element,
                "quantity",
            )
            if quantity > 0:
                positive_rows.append((element, quantity))
            elif quantity < 0:
                negative_rows.append((element, -quantity))
            else:
                raise ParsingError(
                    file_path,
                    "Corporate action quantity cannot be zero",
                )

        if len(positive_rows) != 1 or len(negative_rows) != 1:
            raise ParsingError(
                file_path,
                "Corporate action group must contain exactly one incoming and "
                "one outgoing row",
            )

        destination_row, destination_quantity = positive_rows[0]
        source_row, source_quantity = negative_rows[0]

        for element in group:
            amount = _parse_decimal(
                _require_attr(element, "amount", file_path),
                file_path,
                element,
                "amount",
            )
            proceeds = _parse_decimal(
                _require_attr(element, "proceeds", file_path),
                file_path,
                element,
                "proceeds",
            )
            if amount != 0 or proceeds != 0:
                raise ParsingError(
                    file_path,
                    "Corporate action rows with cash consideration are not "
                    "supported yet",
                )

        return InteractiveBrokersXMLTransaction(
            date=_parse_date(
                _require_attr(destination_row, "reportDate", file_path),
                file_path,
                destination_row,
                "reportDate",
            ),
            action=ActionType.REORGANIZATION,
            symbol=_normalized_symbol(_optional_attr(destination_row, "symbol")),
            description=_require_attr(destination_row, "description", file_path),
            quantity=destination_quantity,
            price=None,
            fees=Decimal(0),
            amount=None,
            currency=_require_attr(destination_row, "currency", file_path),
            broker="Interactive Brokers",
            isin=_optional_attr(destination_row, "isin"),
            source_symbol=_normalized_symbol(_optional_attr(source_row, "symbol")),
            source_quantity=source_quantity,
            source_isin=_optional_attr(source_row, "isin"),
        )

    @staticmethod
    def _trade_transaction_from_element(
        element: Element,
        file_path: Path,
    ) -> BrokerTransaction:
        """Build a broker transaction from a <Trade> element."""
        asset_category = _require_attr(element, "assetCategory", file_path)
        action = _trade_action_from_buy_sell(
            _require_attr(element, "buySell", file_path),
            file_path,
        )
        symbol = _normalized_symbol(_optional_attr(element, "symbol"))
        quantity = abs(
            _parse_decimal(
                _require_attr(element, "quantity", file_path),
                file_path,
                element,
                "quantity",
            )
        )
        commission = _parse_decimal(
            _require_attr(element, "ibCommission", file_path),
            file_path,
            element,
            "ibCommission",
        )
        taxes = Decimal(0)
        taxes_raw = _optional_attr(element, "taxes")
        if taxes_raw is not None:
            taxes = _parse_decimal(
                taxes_raw,
                file_path,
                element,
                "taxes",
            )
        fees = -(commission + taxes)
        price = _parse_decimal(
            _require_attr(element, "tradePrice", file_path),
            file_path,
            element,
            "tradePrice",
        )
        if asset_category == _OPTION_ASSET_CATEGORY:
            multiplier_raw = _optional_attr(element, "multiplier")
            if multiplier_raw is not None:
                multiplier = _parse_decimal(
                    multiplier_raw,
                    file_path,
                    element,
                    "multiplier",
                )
                price *= multiplier
        broker_cost = None
        cost_raw = _optional_attr(element, "cost")
        if cost_raw is not None:
            broker_cost = abs(
                _parse_decimal(
                    cost_raw,
                    file_path,
                    element,
                    "cost",
                )
            )

        return InteractiveBrokersXMLTransaction(
            date=_parse_date(
                _require_attr(element, "tradeDate", file_path),
                file_path,
                element,
                "tradeDate",
            ),
            action=action,
            symbol=symbol,
            description=_require_attr(element, "description", file_path),
            quantity=quantity,
            price=price,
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
            broker_cost=broker_cost,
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
                InteractiveBrokersXMLTransaction(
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
                    InteractiveBrokersXMLTransaction(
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
                    InteractiveBrokersXMLTransaction(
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
