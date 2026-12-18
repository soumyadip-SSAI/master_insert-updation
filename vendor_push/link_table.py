"""Generic push for a link table whose source CSV already carries the ids.

prepare_rows (no DB): required columns present, ids are UUIDs, dates parse,
end date not before start date, no duplicate keys in the file. The name columns
(vendor_name, piu_name, ...) are optional: without one, only the id is checked.
Other CSV columns (e.g. id, created_at, is_active of a DB-table export) are not
sent; their values are kept for step 4.

push (inside the caller's transaction):
  1. every id exists in its master table, and the name in the CSV (when the CSV
     has that column) matches the master's name for that id (catches a wrong id
     pasted next to a name);
  2. rows whose key is already in the table are skipped;
  3. the rest are inserted, only insert_columns; RETURNING * shows what the DB
     filled itself (id, created_at, ...) and those `generated` columns must not
     come back NULL;
  4. a CSV column that is not sent but that the table has (e.g. is_active TRUE)
     must, where the CSV gives a value, equal what the DB filled.
Any problem raises, and the caller rolls the whole transaction back.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Optional

import pandas as pd
from sqlalchemy import MetaData, String, Table, cast, insert, select
from sqlalchemy.engine import Connection

from .source import clean_text, normalize_name, same_value, to_date, to_uuid_text

log = logging.getLogger(__name__)

LINE = "_line"          # CSV line number kept on each row for messages and reports
EXTRA = "_extra"        # {column: value} of the CSV columns that are not sent
MAX_ERRORS_SHOWN = 30


@dataclass(frozen=True)
class Ref:
    """An id column that must exist in a master table."""
    column: str                         # id column in the CSV and the target table
    master: str                         # master table whose `id` it is
    csv_name: Optional[str] = None      # CSV column that must match the master's name
    master_name: Optional[str] = None   # that name column in the master table


@dataclass
class PushResult:
    table: str
    source_rows: int
    existing: int = 0
    inserted: int = 0
    returned: list = field(default_factory=list)   # rows RETURNING * gave back (+ label cols)


def _raise_errors(title: str, errors: list) -> None:
    if errors:
        shown = "\n  ".join(errors[:MAX_ERRORS_SHOWN])
        more = f"\n  ... and {len(errors) - MAX_ERRORS_SHOWN} more" if len(errors) > MAX_ERRORS_SHOWN else ""
        raise ValueError(f"{title}: {len(errors)} problem(s)\n  {shown}{more}")


@dataclass(frozen=True)
class LinkTable:
    table: str                              # DB table; source is <table>_to_push.csv
    insert_columns: tuple                   # the only columns sent to the DB
    key_columns: tuple                      # identify a row already in the table
    refs: tuple                             # Ref per id column
    label_columns: tuple                    # readable columns for the log
    date_columns: tuple = ()                # optional dates (empty -> NULL)
    date_range: Optional[tuple] = None      # (start, end): end must not be before start
    generated: tuple = ("id", "created_at")  # must be filled by the DB

    @property
    def source_name(self) -> str:
        return self.source_file()

    def source_file(self, suffix: str = "") -> str:
        """<table>_to_push<suffix>.csv, e.g. suffix "2" -> <table>_to_push2.csv."""
        return f"{self.table}_to_push{suffix}.csv"

    @property
    def required_columns(self) -> list:
        cols = [*self.insert_columns, *self.key_columns, *(r.column for r in self.refs)]
        return list(dict.fromkeys(cols))     # keep order, drop repeats

    @property
    def read_columns(self) -> list:
        cols = [*self.required_columns, *(r.csv_name for r in self.refs if r.csv_name),
                *self.label_columns]
        return list(dict.fromkeys(cols))

    def key(self, row: dict) -> tuple:
        return tuple(normalize_name(row[c]) for c in self.key_columns)

    def label(self, row: dict) -> str:
        return " | ".join("" if row.get(c) is None else str(row[c]) for c in self.label_columns)

    # ---- no DB -------------------------------------------------------------
    def prepare_rows(self, df: pd.DataFrame, source_name: Optional[str] = None) -> list:
        source_name = source_name or self.source_name
        missing = [c for c in self.required_columns if c not in df.columns]
        if missing:
            raise ValueError(f"{source_name} is missing columns: {missing}")
        for r in self.refs:
            if r.csv_name and r.csv_name not in df.columns:
                log.warning("%s has no %s column: %s is only checked to exist in %s",
                            source_name, r.csv_name, r.column, r.master)
        read = [c for c in self.read_columns if c in df.columns]
        extra = [c for c in df.columns if c not in read]
        if extra:
            log.info("%s: columns not sent (the DB fills them; a value given is checked "
                     "against the DB's): %s", source_name, extra)

        rows, errors, seen = [], [], {}
        # CSV line = row index + 2 (header is line 1); read_csv keeps the index when it drops blank lines
        for line, rec in zip(df.index + 2, df[read + extra].to_dict("records")):
            row = {c: clean_text(rec[c]) for c in read}
            row[EXTRA] = {c: clean_text(rec[c]) for c in extra}
            row[LINE] = int(line)
            try:
                for c in (*self.key_columns, *(r.column for r in self.refs)):
                    if not row[c]:
                        raise ValueError(f"column {c} is empty")
                for r in self.refs:
                    row[r.column] = to_uuid_text(row[r.column], r.column)
                for c in self.date_columns:
                    if row[c]:
                        row[c] = to_date(row[c], c)
                if self.date_range:
                    s, e = self.date_range
                    if row[s] and row[e] and row[e] < row[s]:
                        raise ValueError(f"{e} {row[e]} is before {s} {row[s]}")
            except ValueError as e:
                errors.append(f"line {line}: {e} | {self.label(row)}")
                continue
            k = self.key(row)
            if k in seen:
                errors.append(f"line {line}: duplicate of line {seen[k]} | {self.label(row)}")
                continue
            seen[k] = line
            rows.append(row)

        _raise_errors(source_name, errors)
        log.info("%s: %d rows read, all valid", source_name, len(rows))
        return rows

    # ---- DB ----------------------------------------------------------------
    def _check_refs(self, conn: Connection, meta: MetaData, schema: str, rows: list) -> None:
        errors = []
        for ref in self.refs:
            master = Table(ref.master, meta, schema=schema, autoload_with=conn)
            cols = [cast(master.c.id, String).label("id")]
            if ref.master_name:
                cols.append(master.c[ref.master_name].label("name"))
            ids = sorted({r[ref.column] for r in rows})
            found = {str(rec.id).lower(): rec for rec in
                     conn.execute(select(*cols).where(cast(master.c.id, String).in_(ids)))}
            log.info("  %s: %d distinct ids, %d found in %s",
                     ref.column, len(ids), len(found), ref.master)
            for r in rows:
                rec = found.get(r[ref.column])
                if rec is None:
                    errors.append(f"line {r[LINE]}: {ref.column} {r[ref.column]} "
                                  f"not in {ref.master} | {self.label(r)}")
                elif (ref.master_name and ref.csv_name in r       # name column given in the CSV
                      and normalize_name(rec.name) != normalize_name(r[ref.csv_name])):
                    errors.append(f"line {r[LINE]}: {ref.csv_name} {r[ref.csv_name]!r} but "
                                  f"{ref.master}.{ref.master_name} is {rec.name!r} "
                                  f"for {ref.column} {r[ref.column]}")
        _raise_errors(f"{self.table} reference check", errors)

    @staticmethod
    def _coerce(table: Table, values: dict) -> dict:
        """UUID text -> uuid.UUID for uuid columns (dates are already date objects)."""
        out = {}
        for c, v in values.items():
            try:
                is_uuid = table.c[c].type.python_type is uuid.UUID
            except NotImplementedError:
                is_uuid = False
            out[c] = uuid.UUID(v) if is_uuid and isinstance(v, str) else v
        return out

    def push(self, conn: Connection, schema: str, rows: list) -> PushResult:
        """Check and insert inside the caller's transaction (caller commits / rolls back)."""
        res = PushResult(self.table, len(rows))
        meta = MetaData()
        table = Table(self.table, meta, schema=schema, autoload_with=conn)

        missing = [c for c in (*self.insert_columns, *self.generated) if c not in table.c]
        if missing:
            raise ValueError(f"{schema}.{self.table} has no column(s) {missing}")

        self._check_refs(conn, meta, schema, rows)

        existing = {tuple(normalize_name(v) for v in rec) for rec in conn.execute(
            select(*[cast(table.c[c], String) for c in self.key_columns]))}
        to_insert = []
        for r in rows:
            if self.key(r) in existing:
                log.info("  exists  | %s", self.label(r))
            else:
                log.info("  insert  | %s", self.label(r))
                to_insert.append(r)
        res.existing = len(rows) - len(to_insert)
        log.info("  already in %s.%s (skipped): %d | to insert: %d",
                 schema, self.table, res.existing, len(to_insert))

        stmt = insert(table).returning(*table.c)
        for r in to_insert:
            values = self._coerce(table, {c: r[c] for c in self.insert_columns})
            back = dict(conn.execute(stmt, values).mappings().one())
            empty = [c for c in self.generated if back.get(c) is None]
            if empty:
                raise ValueError(f"line {r[LINE]}: DB did not fill {empty} | {self.label(r)}")
            differs = [f"{c}: CSV {v!r}, DB {back[c]!r}" for c, v in r[EXTRA].items()
                       if v is not None and c in back and not same_value(back[c], v)]
            if differs:
                raise ValueError(f"line {r[LINE]}: the DB filled other values than the CSV gives "
                                 f"({'; '.join(differs)}) | {self.label(r)}")
            res.returned.append({LINE: r[LINE],
                                 **{c: r.get(c) for c in self.label_columns if c not in back},
                                 **back})
        res.inserted = len(to_insert)

        if res.returned:
            filled = [c for c in table.c.keys() if c not in self.insert_columns]
            for c in filled:
                vals = {str(x[c]) for x in res.returned}
                shown = sorted(vals)[0] if len(vals) == 1 else f"{len(vals)} distinct values"
                log.info("  DB filled %-20s %s", c, shown)
        return res
