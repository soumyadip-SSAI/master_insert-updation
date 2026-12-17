"""Generic push for a link table whose source CSV already carries the ids.

prepare_rows (no DB): required columns present, ids are UUIDs, dates parse,
end date not before start date, no duplicate keys in the file.

push (inside the caller's transaction):
  1. every id exists in its master table, and the name in the CSV matches the
     master's name for that id (catches a wrong id pasted next to a name);
  2. rows whose key is already in the table are skipped;
  3. the rest are inserted, only insert_columns; RETURNING * shows what the DB
     filled itself (id, created_at, ...) and those `generated` columns must not
     come back NULL.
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

from .source import clean_text, normalize_name, to_date, to_uuid_text

log = logging.getLogger(__name__)

LINE = "_line"          # CSV line number kept on each row for messages and reports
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
        return f"{self.table}_to_push.csv"

    @property
    def read_columns(self) -> list:
        cols = [*self.insert_columns, *(r.csv_name for r in self.refs if r.csv_name),
                *self.label_columns]
        return list(dict.fromkeys(cols))     # keep order, drop repeats

    def key(self, row: dict) -> tuple:
        return tuple(normalize_name(row[c]) for c in self.key_columns)

    def label(self, row: dict) -> str:
        return " | ".join("" if row.get(c) is None else str(row[c]) for c in self.label_columns)

    # ---- no DB -------------------------------------------------------------
    def prepare_rows(self, df: pd.DataFrame) -> list:
        missing = [c for c in self.read_columns if c not in df.columns]
        if missing:
            raise ValueError(f"{self.source_name} is missing columns: {missing}")

        rows, errors, seen = [], [], {}
        for line, rec in enumerate(df[self.read_columns].to_dict("records"), start=2):
            row = {c: clean_text(v) for c, v in rec.items()}
            row[LINE] = line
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

        _raise_errors(self.source_name, errors)
        log.info("%s: %d rows read, all valid", self.source_name, len(rows))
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
                elif ref.master_name and normalize_name(rec.name) != normalize_name(r[ref.csv_name]):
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
            res.returned.append({LINE: r[LINE],
                                 **{c: r[c] for c in self.label_columns if c not in back},
                                 **back})
        res.inserted = len(to_insert)

        if res.returned:
            filled = [c for c in table.c.keys() if c not in self.insert_columns]
            for c in filled:
                vals = {str(x[c]) for x in res.returned}
                shown = sorted(vals)[0] if len(vals) == 1 else f"{len(vals)} distinct values"
                log.info("  DB filled %-20s %s", c, shown)
        return res
