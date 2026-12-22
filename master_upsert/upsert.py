"""Update rows that have an id, insert rows that have none: one master table, inside the caller's transaction.

CSV (every column as text; blank lines skipped):
  id given   the DB row with that id gets the CSV values of every column that differs (a column the CSV does not
             have is left alone); updated_at = now(). An id that is not in the table stops the run.
  id empty   a new row: the CSV columns with a value are inserted; the DB fills id / created_at / updated_at (the
             tool fills them when the column has no default). A new row whose key (UpsertTable.key) is already in
             the table is skipped and reported, never inserted twice.
Values are compared by column type: booleans in any spelling (True / t / 1), UUIDs in any case, numbers as numbers,
dates as dates (CSV YYYY-MM-DD, DD-MM-YYYY or DD/MM/YYYY - never month first - sent as YYYY-MM-DD), text trimmed and
single-spaced (empty = NULL). created_at / updated_at and UpsertTable.skip columns from the CSV are never sent.
A CSV column the DB table lacks stops the run, unless it is one of the table's declared new_columns and the run
is given add_columns (--add-columns): then it is added (nullable, no default) in the same transaction first.
"""

from __future__ import annotations

import datetime as dt
import decimal
import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd
from sqlalchemy import text

from .tables import SYSTEM_COLUMNS, UpsertTable

log = logging.getLogger(__name__)

TRUE_WORDS, FALSE_WORDS = {"true", "t", "1", "yes", "y"}, {"false", "f", "0", "no", "n"}
NUMBER_TYPES = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}


def read_source(path: Path) -> pd.DataFrame:
    """All columns as text, empty cells stay ''. UTF-8 (BOM or not), else Windows-1252 (Excel 'CSV'). Lines where
    every cell is empty are dropped."""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    df.columns = [str(c).strip() for c in df.columns]
    blank = df.apply(lambda col: col.str.strip() == "").all(axis=1)
    if blank.any():
        log.info("%s: %d blank line(s) skipped", Path(path).name, int(blank.sum()))
    return df[~blank].reset_index(drop=True)


def clean_text(value) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    s = " ".join(str(value).split())
    return s or None


def to_value(value, data_type: str, column: str):
    """CSV text or DB value -> comparable / sendable Python value for a column of this data_type."""
    if isinstance(value, bool):
        return value
    s = clean_text(value)
    if s is None:
        return None
    if data_type == "boolean":
        if s.casefold() in TRUE_WORDS:
            return True
        if s.casefold() in FALSE_WORDS:
            return False
        raise ValueError(f"column {column}: {value!r} is not a boolean")
    if data_type == "uuid":
        try:
            return str(uuid.UUID(s))
        except ValueError as e:
            raise ValueError(f"column {column}: {value!r} is not a UUID") from e
    if data_type == "date":
        return to_date(value, s, column)
    if data_type.startswith("timestamp"):
        if isinstance(value, dt.datetime):
            return value
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T].*)?", s):
            return pd.Timestamp(s).to_pydatetime()
        raise ValueError(f"column {column}: {value!r} is not an ISO timestamp (YYYY-MM-DD ...)")
    if data_type in NUMBER_TYPES:
        try:
            return decimal.Decimal(s).normalize()
        except decimal.InvalidOperation as e:
            raise ValueError(f"column {column}: {value!r} is not a number") from e
    return s


DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y")      # ISO, or day first; never month first


def to_date(value, text_value: str, column: str) -> dt.date:
    """A date column: a DB date as is; CSV text YYYY-MM-DD, DD-MM-YYYY or DD/MM/YYYY (a time part is dropped)."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    head = text_value.split(" ")[0].split("T")[0]
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(head, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"column {column}: {value!r} is not YYYY-MM-DD, DD-MM-YYYY or DD/MM/YYYY")


def key_text(values) -> tuple:
    """Key used to find a row already in the table: trimmed, single-spaced, case-insensitive."""
    return tuple((clean_text(v) or "").casefold() for v in values)


@dataclass
class Prepared:
    """A CSV split into rows to update (id given) and rows to insert (no id)."""
    table: UpsertTable
    source: str
    columns: list                 # CSV columns sent (not id / created_at / updated_at)
    updates: list                 # dicts with 'id'
    inserts: list                 # dicts


@dataclass
class Result:
    csv_rows: int = 0
    id_rows: int = 0
    unchanged: int = 0
    updated: int = 0
    inserted: int = 0
    skipped: int = 0
    db_rows_before: int = 0
    db_rows_after: int = 0
    not_in_csv: int = 0
    changes: list = field(default_factory=list)       # one dict per changed cell: id, column, old, new
    before: list = field(default_factory=list)        # full rows before the update (backup)
    after: list = field(default_factory=list)         # full rows the UPDATE returned
    new_rows: list = field(default_factory=list)      # full rows the INSERT returned
    skipped_rows: list = field(default_factory=list)  # CSV rows not inserted: key already in the table


def prepare(table: UpsertTable, df: pd.DataFrame, source: str) -> Prepared:
    """CSV checks before any DB connection: id / key columns present, ids are UUIDs and unique, keys filled and
    unique (case-insensitive)."""
    missing = [c for c in ("id", *table.key) if c not in df.columns]
    if missing:
        raise ValueError(f"{source}: missing column(s) {missing}")
    skipped = [c for c in df.columns if c in table.skip]
    if skipped:
        log.info("%s: column(s) %s are not sent (kept by the DB)", source, ", ".join(skipped))
    columns = [c for c in df.columns if c not in SYSTEM_COLUMNS and c not in table.skip]
    updates, inserts, ids, keys = [], [], set(), {}
    for i, rec in enumerate(df.to_dict("records")):
        line = i + 2                                  # header = line 1
        row = {c: rec[c] for c in columns}
        empty_key = [c for c in table.key if clean_text(rec[c]) is None]
        if empty_key:
            raise ValueError(f"{source} line {line}: empty {empty_key}")
        k = key_text(rec[c] for c in table.key)
        if k in keys:
            raise ValueError(f"{source} line {line}: same {'+'.join(table.key)} as line {keys[k]}: "
                             f"{[rec[c] for c in table.key]}")
        keys[k] = line
        raw_id = clean_text(rec["id"])
        if raw_id is None:
            inserts.append(row)
            continue
        row["id"] = to_value(raw_id, "uuid", "id")
        if row["id"] in ids:
            raise ValueError(f"{source} line {line}: id {row['id']} twice")
        ids.add(row["id"])
        updates.append(row)
    log.info("%s: %d rows | id given (update if changed) %d | no id (insert) %d | columns sent: %s",
             source, len(df), len(updates), len(inserts), ", ".join(columns))
    return Prepared(table, source, columns, updates, inserts)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def column_info(conn, schema: str, table: str) -> dict:
    """{column: (data_type, column_default, size)} of the DB table; error if the table does not exist.
    size: (precision, scale) of a numeric(p,s), the length of a varchar(n) / char(n), else None."""
    rows = conn.execute(text(
        "SELECT column_name, data_type, column_default, numeric_precision, numeric_scale, character_maximum_length "
        "FROM information_schema.columns "
        "WHERE table_schema = :s AND table_name = :t ORDER BY ordinal_position"), {"s": schema, "t": table}).all()
    if not rows:
        raise ValueError(f"table {schema}.{table} not found")
    out = {}
    for name, data_type, default, precision, scale, max_len in rows:
        size = None
        if data_type == "numeric" and precision is not None:
            size = (int(precision), int(scale or 0))
        elif max_len is not None:
            size = int(max_len)
        out[name] = (data_type, default, size)
    return out


def check_size(value, data_type: str, size, column: str) -> None:
    """A converted value must fit numeric(p,s) (rounded to s places, below 10^(p-s)) or varchar(n)."""
    if value is None or size is None:
        return
    if data_type == "numeric":
        precision, scale = size
        rounded = value.quantize(decimal.Decimal(1).scaleb(-scale), rounding=decimal.ROUND_HALF_UP)
        if abs(rounded) >= decimal.Decimal(10) ** (precision - scale):
            raise ValueError(f"column {column}: {value} is too large for numeric({precision},{scale}) "
                             f"(must be below {10 ** (precision - scale)})")
    elif isinstance(value, str) and len(value) > size:
        raise ValueError(f"column {column}: text of {len(value)} characters, the column holds {size}")


def _ids_in(conn, schema: str, table: str, ids) -> set:
    if not ids:
        return set()
    rows = conn.execute(text(f"SELECT id::text FROM {_q(schema)}.{_q(table)} WHERE id::text = ANY(:ids)"),
                        {"ids": sorted(ids)}).all()
    return {r[0] for r in rows}


def _plain(row) -> dict:
    """A DB row as a dict of CSV-friendly values (for the reports)."""
    out = {}
    for k, v in dict(row).items():
        if isinstance(v, uuid.UUID):
            v = str(v)
        elif isinstance(v, (dt.datetime, dt.date)):
            v = v.isoformat()
        out[k] = v
    return out


def push(conn, schema: str, p: Prepared, add_columns: bool = False) -> Result:
    """Updates, then inserts, for one table on an open connection (the caller commits or rolls back).
    add_columns: first add the table's declared new_columns that the DB table lacks (same transaction)."""
    t = p.table
    info = column_info(conn, schema, t.table)
    declared = dict(t.new_columns)
    to_add = [c for c in p.columns if c not in info and c in declared]
    if to_add and add_columns:
        for c in to_add:
            log.info("%s: ADD COLUMN %s %s (nullable, no default)", t.table, c, declared[c])
            conn.execute(text(f"ALTER TABLE {_q(schema)}.{_q(t.table)} ADD COLUMN {_q(c)} {declared[c]}"))
        info = column_info(conn, schema, t.table)
    elif to_add:
        raise ValueError(f"{t.table}: CSV column(s) {to_add} not in the DB table yet: run with --add-columns "
                         f"to add them ({', '.join(f'{c} {declared[c]}' for c in to_add)})")
    unknown = [c for c in p.columns if c not in info]
    if unknown:
        raise ValueError(f"{t.table}: CSV column(s) {unknown} not in the DB table")
    types = {c: info[c][0] for c in info}
    tbl = f"{_q(schema)}.{_q(t.table)}"
    res = Result(csv_rows=len(p.updates) + len(p.inserts), id_rows=len(p.updates))

    # every CSV value must fit its DB column type: list all that don't (not only the first) and stop
    # (and fit its size: numeric(p,s), varchar(n))
    bad = []
    for r in p.updates + p.inserts:
        for c in p.columns:
            where = f"{' / '.join(str(r[k]) for k in t.key)}: {c} = {str(r[c])[:60]!r}"
            try:
                value = to_value(r[c], types[c], c)
            except ValueError:
                bad.append(f"{where} ({types[c]})")
                continue
            try:
                check_size(value, types[c], info[c][2], c)
            except ValueError as e:
                bad.append(f"{where} ({str(e).split(': ', 1)[1]})")
    if bad:
        for b in bad[:60]:
            log.error("  %s", b)
        raise ValueError(f"{t.table}: {len(bad)} CSV value(s) do not fit their DB column type / size (listed above)")

    db = {str(r["id"]): dict(r) for r in conn.execute(text(f"SELECT * FROM {tbl}")).mappings()}
    res.db_rows_before = len(db)
    res.not_in_csv = len(set(db) - {r["id"] for r in p.updates})

    # --- 1. rows with an id: every id must exist; send only the columns that differ ---
    missing = [r["id"] for r in p.updates if r["id"] not in db]
    if missing:
        raise ValueError(f"{t.table}: {len(missing)} id(s) of the CSV not in the table, e.g. {missing[:5]}")
    planned = []
    for r in p.updates:
        old = db[r["id"]]
        diff = {}
        for c in p.columns:
            new_v, old_v = to_value(r[c], types[c], c), to_value(old[c], types[c], c)
            if new_v != old_v:
                diff[c] = new_v
                res.changes.append({"id": r["id"], "column": c, "old": old[c], "new": new_v})
        if diff:
            planned.append((r["id"], diff))
    res.unchanged = len(p.updates) - len(planned)

    # --- 2. new rows: skip a key already in the table (after the updates above) ---
    changed = dict(planned)
    final_keys = {}
    for rid, row in db.items():                     # every row's key after the updates
        merged = dict(row, **changed.get(rid, {}))
        k = key_text(merged[c] for c in t.key)
        other = final_keys.setdefault(k, rid)
        if other != rid and (rid in changed or other in changed):   # an update must not make a key twice
            raise ValueError(f"{t.table}: after the update, rows {other} and {rid} have the same "
                             f"{'+'.join(t.key)} {[merged[c] for c in t.key]}")
    to_insert = []
    for r in p.inserts:
        hit = final_keys.get(key_text(r[c] for c in t.key))
        if hit:
            res.skipped_rows.append(dict(r, existing_id=hit))
            continue
        to_insert.append(r)
    res.skipped = len(res.skipped_rows)

    # --- 3. id references (new rows + changed id columns) must exist in their master table ---
    for ref in t.refs:
        want = {to_value(r[ref.column], "uuid", ref.column) for r in to_insert if clean_text(r[ref.column])}
        want |= {d[ref.column] for _, d in planned if d.get(ref.column)}
        absent = sorted(want - _ids_in(conn, schema, ref.table, want))
        if absent:
            raise ValueError(f"{t.table}.{ref.column}: {len(absent)} id(s) not in {ref.table}, e.g. {absent[:5]}")

    # --- 4. write ---
    for rid, diff in planned:
        sets = [f"{_q(c)} = :{'v' + str(i)}" for i, c in enumerate(diff)]
        params = {f"v{i}": v for i, v in enumerate(diff.values())}
        if "updated_at" in info:
            sets.append('"updated_at" = now()')
        params["_id"] = rid
        res.before.append(_plain(db[rid]))
        row = conn.execute(text(f"UPDATE {tbl} SET {', '.join(sets)} WHERE id::text = :_id RETURNING *"),
                           params).mappings().one()
        res.after.append(_plain(row))
    res.updated = len(planned)

    for r in to_insert:
        values = {c: to_value(r[c], types[c], c) for c in p.columns}
        values = {c: v for c, v in values.items() if v is not None}
        cols, exprs, params = [], [], {}
        for i, (c, v) in enumerate(values.items()):
            cols.append(_q(c))
            exprs.append(f":v{i}")
            params[f"v{i}"] = v
        if "id" in info and info["id"][1] is None:           # no DB default: the tool makes the id
            cols.append('"id"')
            exprs.append(":_new_id")
            params["_new_id"] = str(uuid.uuid4())
        for c in ("created_at", "updated_at"):
            if c in info and info[c][1] is None:
                cols.append(_q(c))
                exprs.append("now()")
        row = conn.execute(text(f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({', '.join(exprs)}) RETURNING *"),
                           params).mappings().one()
        if row["id"] is None:
            raise ValueError(f"{t.table}: inserted row came back without an id")
        res.new_rows.append(_plain(row))
    res.inserted = len(res.new_rows)
    res.db_rows_after = conn.execute(text(f"SELECT count(*) FROM {tbl}")).scalar_one()
    if res.db_rows_after != res.db_rows_before + res.inserted:
        raise ValueError(f"{t.table}: {res.db_rows_after} rows after, expected {res.db_rows_before} + {res.inserted}")
    log.info("%s: unchanged %d | updated %d (%d cells) | inserted %d | skipped (key already in table) %d | "
             "rows %d -> %d", t.table, res.unchanged, res.updated, len(res.changes), res.inserted, res.skipped,
             res.db_rows_before, res.db_rows_after)
    return res
