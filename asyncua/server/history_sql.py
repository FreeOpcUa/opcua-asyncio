from __future__ import annotations

import logging
import sqlite3
import string
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiosqlite

from asyncua import ua

from ..common.events import Event, select_clauses_from_evtype
from ..common.sql_injection import validate_table_name
from ..common.utils import Buffer
from ..ua.ua_binary import variant_from_binary, variant_to_binary
from ..ua.uatypes import _bytestring_identifier
from .history import HistoryStorageInterface, with_source_timestamp

if TYPE_CHECKING:
    from asyncua.common.node import Node

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _sql_timestamp(timestamp: datetime) -> str:
    return timestamp.isoformat(" ", timespec="microseconds")


class HistorySQLite(HistoryStorageInterface):
    """
    history backend which stores data values and object events in a SQLite database
    this backend is intended to only be accessed via OPC UA, therefore all UA Variants saved in
    the history database are in binary format (SQLite BLOBs)
    note that PARSE_DECLTYPES is active so certain data types (such as datetime) will not be BLOBs
    """

    def __init__(self, path: str = "history.db", max_history_data_response_size: int = 10000) -> None:
        self.max_history_data_response_size = max_history_data_response_size
        self.logger = logging.getLogger(__name__)
        self._datachanges_period: dict[ua.NodeId, tuple[timedelta | None, int]] = {}
        self._events_period: dict[ua.NodeId, timedelta | None] = {}
        self._db_file = path
        self._event_fields: dict[ua.NodeId, list[str]] = {}
        self._db: aiosqlite.Connection = None  # type: ignore[assignment]

    async def init(self) -> None:
        self._db = await aiosqlite.connect(self._db_file, detect_types=sqlite3.PARSE_DECLTYPES)

    async def stop(self) -> None:
        await self._db.close()
        self.logger.info("Historizing SQL connection closed")

    async def new_historized_node(self, node_id: ua.NodeId, period: timedelta | None, count: int = 0) -> None:
        table = self._get_table_name(node_id)
        self._datachanges_period[node_id] = period, count
        # create a table for the node which will store attributes of the DataValue object
        # note: Value/VariantType TEXT is only for human reading, the actual data is stored in VariantBinary column
        try:
            validate_table_name(table)
            await self._db.execute(
                f'CREATE TABLE "{table}" (_Id INTEGER PRIMARY KEY NOT NULL,'
                " ServerTimestamp TIMESTAMP,"
                " SourceTimestamp TIMESTAMP,"
                " StatusCode INTEGER,"
                " Value TEXT,"
                " VariantType TEXT,"
                " VariantBinary BLOB)",
                None,
            )
            await self._db.commit()
        except aiosqlite.Error as e:
            self.logger.info("Historizing SQL Table Creation Error for %s: %s", node_id, e)

    async def execute_sql_delete(self, condition: str, args: Iterable[Any], table: str, node_id: ua.NodeId) -> None:
        try:
            validate_table_name(table)
            await self._db.execute(f'DELETE FROM "{table}" WHERE {condition}', args)
            await self._db.commit()
        except aiosqlite.Error as e:
            self.logger.error("Historizing SQL Delete Old Data Error for %s: %s", node_id, e)

    async def save_node_value(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        table = self._get_table_name(node_id)
        datavalue = with_source_timestamp(datavalue)
        variant = datavalue.Value if datavalue.Value is not None else ua.Variant()
        # insert the data change into the database
        try:
            validate_table_name(table)
            await self._db.execute(
                f'INSERT INTO "{table}" VALUES (NULL, ?, ?, ?, ?, ?, ?)',
                (
                    None if datavalue.ServerTimestamp is None else _sql_timestamp(datavalue.ServerTimestamp),
                    _sql_timestamp(datavalue.SourceTimestamp),  # type: ignore[arg-type]
                    datavalue.StatusCode.value,  # type: ignore[union-attr]
                    str(variant.Value),
                    variant.VariantType.name,
                    sqlite3.Binary(variant_to_binary(variant)),
                ),
            )
            await self._db.commit()
        except aiosqlite.Error as e:
            self.logger.error("Historizing SQL Insert Error for %s: %s", node_id, e)
        # get this node's period from the period dict and calculate the limit
        period, count = self._datachanges_period[node_id]
        if period:
            # after the insert, if a period was specified delete all records older than period
            date_limit = datetime.now(UTC) - period
            validate_table_name(table)
            await self.execute_sql_delete("SourceTimestamp < ?", (_sql_timestamp(date_limit),), table, node_id)
        if count:
            # ensure that no more than count records are stored for the specified node
            validate_table_name(table)
            await self.execute_sql_delete(
                f'_Id IN (SELECT _Id FROM "{table}" ORDER BY SourceTimestamp, _Id '
                f'LIMIT MAX(0, (SELECT COUNT(*) FROM "{table}") - ?))',
                (count,),
                table,
                node_id,
            )

    async def read_node_history(
        self, node_id: ua.NodeId, start: datetime | None, end: datetime | None, nb_values: int
    ) -> tuple[list[ua.DataValue], datetime | None]:
        table = self._get_table_name(node_id)
        start_time, end_time, order, limit = self._get_bounds(start, end, nb_values)
        cont = None
        results = []
        # select values from the database; recreate UA Variant from binary
        try:
            validate_table_name(table)
            async with self._db.execute(
                f'SELECT * FROM "{table}" WHERE "SourceTimestamp" BETWEEN ? AND ? ORDER BY "_Id" {order} LIMIT ?',
                (
                    start_time,
                    end_time,
                    limit,
                ),
            ) as cursor:
                async for row in cursor:
                    # rebuild the data value object
                    dv = ua.DataValue(
                        variant_from_binary(Buffer(row[6])),
                        ServerTimestamp=row[1],
                        SourceTimestamp=row[2],
                        StatusCode=ua.StatusCode(row[3]),
                    )
                    results.append(dv)
        except aiosqlite.Error as e:
            self.logger.error("Historizing SQL Read Error for %s: %s", node_id, e)
        if len(results) > self.max_history_data_response_size:
            cont = results[self.max_history_data_response_size].SourceTimestamp
        results = results[: self.max_history_data_response_size]
        return results, cont

    async def new_historized_event(
        self, source_id: ua.NodeId, evtypes: list[Node], period: timedelta | None, count: int = 0
    ) -> None:
        # get all fields for the event type nodes
        ev_fields = await self._get_event_fields(evtypes)
        self._events_period[source_id] = period
        self._event_fields[source_id] = ev_fields
        table = self._get_table_name(source_id)
        columns = self._get_event_columns(ev_fields)
        # create a table for the event which will store fields generated by the source object's events
        # note that _Timestamp is for SQL query, _EventTypeName is for debugging, be careful not to create event
        # properties with these names
        try:
            validate_table_name(table)
            await self._db.execute(
                f'CREATE TABLE IF NOT EXISTS "{table}" '
                f"(_Id INTEGER PRIMARY KEY NOT NULL, _Timestamp TIMESTAMP, _EventTypeName TEXT, {columns})",
                None,
            )
            async with self._db.execute(f'PRAGMA table_info("{table}")') as cursor:
                existing_columns = {self._column_key(row[1]) async for row in cursor}
            for field in ev_fields:
                if self._column_key(field) not in existing_columns:
                    await self._db.execute(f'ALTER TABLE "{table}" ADD COLUMN {self._quote_identifier(field)} BLOB')
                    existing_columns.add(self._column_key(field))
            await self._db.commit()
        except aiosqlite.Error as e:
            self.logger.info("Historizing SQL Table Creation Error for events from %s: %s", source_id, e)

    async def save_event(self, event: Event) -> None:
        # Event has dynamic attributes (EventType, Time) set at runtime by
        # event_objects' generated subclasses; mypy can't see them on the base Event.
        table = self._get_table_name(event.emitting_node)
        columns, placeholders, evtup = self._format_event(event)
        event_type = event.EventType
        try:
            validate_table_name(table)
            await self._db.execute(
                f'INSERT INTO "{table}" ("_Id", "_Timestamp", "_EventTypeName", {columns}) '
                f"VALUES (NULL, ?, ?, {placeholders})",
                (_sql_timestamp(event.Time), str(event_type), *evtup),
            )
            await self._db.commit()
        except aiosqlite.Error as e:
            self.logger.error("Historizing SQL Insert Error for events from %s: %s", event.emitting_node, e)
        period = self._events_period[event.emitting_node]
        if period:
            date_limit = datetime.now(UTC) - period
            try:
                validate_table_name(table)
                await self._db.execute(f'DELETE FROM "{table}" WHERE "_Timestamp" < ?', (_sql_timestamp(date_limit),))
                await self._db.commit()
            except aiosqlite.Error as e:
                self.logger.error(
                    "Historizing SQL Delete Old Data Error for events from %s: %s", event.emitting_node, e
                )

    async def read_event_history(
        self,
        source_id: ua.NodeId,
        start: datetime | None,
        end: datetime | None,
        nb_values: int,
        evfilter: ua.EventFilter,
    ) -> tuple[list[Event], datetime | None]:
        table = self._get_table_name(source_id)
        start_time, end_time, order, limit = self._get_bounds(start, end, nb_values)
        clauses, clauses_str = self._get_select_clauses(source_id, evfilter)
        cont = None
        cont_timestamps = []
        results = []
        # select events from the database; SQL select clause is built from EventFilter and available fields
        try:
            validate_table_name(table)
            async with self._db.execute(
                f'SELECT "_Timestamp", {clauses_str} FROM "{table}" '
                f'WHERE "_Timestamp" BETWEEN ? AND ? ORDER BY "_Id" {order} LIMIT ?',
                (start_time, end_time, limit),
            ) as cursor:
                async for row in cursor:
                    fdict = {}
                    cont_timestamps.append(row[0])
                    for i, field in enumerate(row[1:]):
                        if field is not None:
                            fdict[clauses[i]] = variant_from_binary(Buffer(field))
                        else:
                            fdict[clauses[i]] = ua.Variant(None)
                    results.append(Event.from_field_dict(fdict))
        except aiosqlite.Error as e:
            self.logger.error("Historizing SQL Read Error events for node %s: %s", source_id, e)
        if len(results) > self.max_history_data_response_size:  # start > ua.get_win_epoch() and
            cont = cont_timestamps[self.max_history_data_response_size]
        results = results[: self.max_history_data_response_size]
        return results, cont

    def _get_table_name(self, node_id: ua.NodeId) -> str:
        """
        String and opaque identifiers are written as hex, because validate_table_name rejects quotes and spaces
        and SQLite compares table names without regard to ASCII case; the type letter keeps each kind apart
        """
        identifier = node_id.Identifier
        if node_id.NodeIdType == ua.NodeIdType.String:
            return f"{node_id.NamespaceIndex}_s={str(identifier).encode().hex()}"
        if node_id.NodeIdType == ua.NodeIdType.ByteString:
            return f"{node_id.NamespaceIndex}_b={_bytestring_identifier(identifier).hex()}"
        text = str(identifier)
        if node_id.NodeIdType == ua.NodeIdType.Guid:
            return f"{node_id.NamespaceIndex}_g={text}"
        return f"{node_id.NamespaceIndex}_{text}"

    async def _get_event_fields(self, evtypes: list[Node]) -> list[str]:
        """
        Get all fields from the event types that are to be historized
        Args:
            evtypes: List of event type nodes

        Returns: List of fields for all event types, named like the fields of the events that the
        history subscription delivers: the browse path joined with "/" (for example "AckedState/Id"),
        or the attribute name for clauses without a browse path (the ConditionId of conditions)
        """
        ev_fields = []
        for clause in await select_clauses_from_evtype(evtypes):
            ev_fields.append(self._select_clause_name(clause))
        return list(dict.fromkeys(ev_fields))

    @staticmethod
    def _select_clause_name(clause: ua.SimpleAttributeOperand) -> str:
        return Event.select_clause_name(clause)

    @staticmethod
    def _get_bounds(start: datetime | None, end: datetime | None, nb_values: int) -> tuple[str, str, str, int]:
        order = "ASC"
        if start is None or start == ua.get_win_epoch():
            order = "DESC"
            start = ua.get_win_epoch()
        if end is None or end == ua.get_win_epoch():
            end = datetime.now(UTC) + timedelta(days=1)
        if start < end:
            start_time = _sql_timestamp(start)
            end_time = _sql_timestamp(end)
        else:
            order = "DESC"
            start_time = _sql_timestamp(end)
            end_time = _sql_timestamp(start)
        if nb_values:
            limit = nb_values
        else:
            limit = -1  # in SQLite a LIMIT of -1 returns all results
        return start_time, end_time, order, limit

    def _format_event(self, event: Event) -> tuple[str, str, tuple[Any, ...]]:
        """
        Convert an event object triggered by the subscription into ordered lists for the SQL insert string

        Args:
            event: The event returned by the subscription

        Returns: List of event fields (SQL column names), List of '?' placeholders, Tuple of variant binaries
        """
        placeholders = []
        ev_variant_binaries = []
        ev_variant_dict = event.get_event_props_as_fields_dict()
        if event.select_clauses is not None:
            selected = {self._select_clause_name(clause) for clause in event.select_clauses}
            ev_variant_dict = {name: value for name, value in ev_variant_dict.items() if name in selected}
        names = list(ev_variant_dict.keys())
        names.sort()  # sort alphabetically since dict is not sorted
        columns: dict[str, str] = {}
        for name in names:
            key = self._column_key(name)
            if key not in columns or ev_variant_dict[columns[key]].Value is None:
                columns[key] = name
        names = list(columns.values())
        # split dict into two synchronized lists which will be converted to SQL strings
        # note that the variants are converted to binary objects for storing in SQL BLOB format
        for name in names:
            variant = ev_variant_dict[name]
            placeholders.append("?")
            ev_variant_binaries.append(sqlite3.Binary(variant_to_binary(variant)))
        return self._list_to_sql_str(names), self._list_to_sql_str(placeholders, False), tuple(ev_variant_binaries)

    def _get_event_columns(self, ev_fields: list[str]) -> str:
        fields = []
        columns = set()
        for field in ev_fields:
            if self._column_key(field) in columns:
                continue
            columns.add(self._column_key(field))
            fields.append(f"{self._quote_identifier(field)} BLOB")
        return self._list_to_sql_str(fields, False)

    @staticmethod
    def _column_key(name: str) -> str:
        """
        SQLite compares column names without regard to case, for ASCII letters only,
        so fields whose names differ only in ASCII case share one column
        """
        return name.translate(_ASCII_LOWER)

    def _get_select_clauses(self, source_id: ua.NodeId, evfilter: Any) -> tuple[list[str], str]:
        s_clauses = []
        for select_clause in evfilter.SelectClauses:
            try:
                s_clauses.append(self._select_clause_name(select_clause))
            except (AttributeError, ValueError):
                self.logger.warning(
                    "Historizing SQL OPC UA Select Clause Warning for node %s, Clause: %s:", source_id, select_clause
                )
        # remove select clauses that the event type doesn't have; SQL will error because the column doesn't exist
        clauses = [x for x in s_clauses if x in self._event_fields[source_id]]
        return clauses, self._list_to_sql_str(clauses)

    @staticmethod
    def _quote_identifier(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    @staticmethod
    def _list_to_sql_str(ls: list[str], quotes: bool = True) -> str:
        items = [HistorySQLite._quote_identifier(item) if quotes else str(item) for item in ls]
        return ", ".join(items)
