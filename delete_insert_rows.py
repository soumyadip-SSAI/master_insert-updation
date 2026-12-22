"""Apply an action file to one master table: delete rows by id, update rows by id, insert rows, from ONE CSV with an
`action` column (delete / update / insert).

Dry run is the default: everything really runs inside ONE transaction (checks, DELETE, UPDATE, INSERT, RETURNING) and
is then rolled back. With --execute the same transaction is committed.

    python delete_insert_rows.py --file <dir>/1_master_survey_vendor_upc.csv --expected-delete 11 --expected-insert 11
    python delete_insert_rows.py --file <dir>/1_master_upc_project.csv --expected-update 25
    python delete_insert_rows.py --file ... --execute
    ... --env-file ~/dhms-db-export-dic-prod/.env

Table: --table, else the file name without a leading "<n>_", a trailing " <n>" and ".csv"
(1_master_survey_vendor_upc.csv / "6_master_survey_vendor_upc 1.csv" -> master_survey_vendor_upc).
Columns `action`, `changed_columns`, `ref_upc` are notes and never sent as such.

Order: deletes, then updates, then inserts.
delete rows  need an id. Every id must be in the table, and every other filled CSV cell (not created_at /
             updated_at) must equal the DB value, else the run stops: the CSV must describe the row it deletes.
             Rows in other tables that point at a deleted id (foreign keys) are counted first; any found -> stop
             (a RESTRICT key would refuse the DELETE, a CASCADE / SET NULL key would change other tables silently).
update rows  need an id and `changed_columns` (comma-separated). Only those columns are compared and sent (an empty
             cell = NULL); updated_at = now() when the table has it. The id must be in the table and the key columns
             (KEYS below) in the CSV must equal the DB row, else the run stops. A listed column already equal to the
             CSV is left alone (counted as unchanged).
insert rows  have no id. The filled cells are inserted; the DB fills id / created_at / updated_at. A row whose key
             is already in the table (after the deletes / updates), or twice in the CSV, stops the run.
The run stops when the CSV counts are not exactly --expected-delete / --expected-update / --expected-insert
(default 0 each).

Each run writes push_reports/<UTC stamp>_delete_insert_<table>_<dry_run|execute>/: run.log, <table>_deleted.csv
(full DB rows before the DELETE = backup), <table>_before_update.csv (full DB rows before the UPDATE = backup),
<table>_changes.csv (id, column, old, new) and <table>_inserted.csv (rows the INSERT returned, with the new ids).
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import text

from vendor_push.config import load_config
from vendor_push.db import get_engine

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("delete_insert_rows")

NOTE_COLUMNS = {"action", "changed_columns", "ref_upc"}
SYSTEM_COLUMNS = {"id", "created_at", "updated_at"}
KEYS = {
    "master_survey_vendor_upc": ("vendor_id", "upc_project_id"),
    "master_survey_vendor_piu": ("vendor_id", "piu_id"),
    "master_survey_vendor_ro": ("vendor_id", "region_id"),
    "master_survey_vendor_zone": ("vendor_id", "zone_id"),
    "master_project_state": ("project_id", "state_id"),
    "master_piu_region": ("piu_id", "region_id"),
    "master_piu_zone": ("piu_id", "zone_id", "source_system"),
    "master_upc_project": ("upc",),
}
REF_TIMEOUT = "60s"                      # per foreign-key count; a timeout stops the run (nothing written)
DELETE_TYPES = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}


def setup_logging(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(run_dir / "run.log")):
        h.setFormatter(fmt)
        root.addHandler(h)


def read_csv(path: Path) -> pd.DataFrame:
    try:
        df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except UnicodeDecodeError:
        df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="cp1252")
    df.columns = [str(c).strip() for c in df.columns]
    df = df.apply(lambda s: s.str.strip())
    return df[(df != "").any(axis=1)].reset_index(drop=True)


def same(db_value, csv_value: str) -> bool:
    """DB value vs CSV text: numbers by value, booleans by meaning, dates / text as text (case-insensitive)."""
    if db_value is None:
        return csv_value == ""
    if isinstance(db_value, bool):
        return csv_value.lower() in (("true", "t", "1", "yes") if db_value else ("false", "f", "0", "no"))
    a, b = str(db_value).strip(), csv_value.strip()
    try:
        return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)))
    except ValueError:
        pass
    if isinstance(db_value, (dt.date, dt.datetime)):
        return a[:len(b)] == b if re.fullmatch(r"\d{4}-\d{2}-\d{2}", b) else a == b
    return a.lower() == b.lower()


def norm_key(values) -> tuple:
    return tuple("" if v is None else str(v).strip().lower() for v in values)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", type=Path, required=True, help="CSV with an action column (delete / update / insert)")
    parser.add_argument("--table", help="Default: from the file name (leading '<n>_', trailing ' <n>', '.csv' removed)")
    parser.add_argument("--expected-delete", type=int, default=0, help="delete rows in the CSV (default 0)")
    parser.add_argument("--expected-update", type=int, default=0, help="update rows in the CSV (default 0)")
    parser.add_argument("--expected-insert", type=int, default=0, help="insert rows in the CSV (default 0)")
    parser.add_argument("--execute", action="store_true", help="Commit. Without this flag it is a dry run.")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env",
                        help="File with the DB_ settings (default: %(default)s)")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "push_reports",
                        help="Where the run folder goes (default: %(default)s)")
    args = parser.parse_args(argv)

    path = args.file.expanduser()
    table = args.table or re.sub(r"\s+\d+$", "", re.sub(r"^\d+_", "", path.stem)).strip()
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
        raise SystemExit(f"Bad table name: {table}")
    mode = "EXECUTE" if args.execute else "DRY RUN"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    run_dir = args.report_dir.expanduser() / f"{stamp}_delete_insert_{table}_{'execute' if args.execute else 'dry_run'}"
    setup_logging(run_dir)

    # ---- 1. the CSV, before any DB connection
    df = read_csv(path)
    if "action" not in df.columns or "id" not in df.columns:
        raise SystemExit(f"{path.name}: needs the columns id and action")
    df["action"] = df["action"].str.lower()
    bad = sorted(set(df["action"]) - {"delete", "update", "insert"})
    if bad:
        raise SystemExit(f"{path.name}: action must be delete, update or insert, found {bad}")
    deletes, updates, inserts = (df[df.action == a] for a in ("delete", "update", "insert"))
    for name, part in (("delete", deletes), ("update", updates)):
        if (part["id"] == "").any():
            raise SystemExit(f"{path.name}: {int((part['id'] == '').sum())} {name} row(s) without id")
    touched = pd.concat([deletes["id"], updates["id"]]).str.lower()
    if touched.duplicated().any():
        raise SystemExit(f"{path.name}: the same id twice among the delete / update rows")
    if (inserts["id"] != "").any():
        raise SystemExit(f"{path.name}: {int((inserts['id'] != '').sum())} insert row(s) with an id (the DB makes it)")
    data_cols = [c for c in df.columns if c not in NOTE_COLUMNS]
    keys = KEYS.get(table, ())
    upd_cols = {}
    if len(updates):
        if "changed_columns" not in df.columns:
            raise SystemExit(f"{path.name}: update rows need the column changed_columns")
        for rec in updates.to_dict("records"):
            listed = [c.strip() for c in rec["changed_columns"].split(",") if c.strip()]
            wrong = [c for c in listed if c not in data_cols or c in SYSTEM_COLUMNS]
            if not listed or wrong:
                raise SystemExit(f"{path.name}: update id {rec['id']}: changed_columns {rec['changed_columns']!r} "
                                 f"must name CSV data columns (not {sorted(SYSTEM_COLUMNS)}); bad: {wrong}")
            upd_cols[rec["id"].lower()] = listed
    log.info("Mode: %s | table %s | from %s", mode, table, path)
    log.info("CSV: %d delete, %d update, %d insert row(s) | expected %d / %d / %d | key: %s", len(deletes),
             len(updates), len(inserts), args.expected_delete, args.expected_update, args.expected_insert,
             ", ".join(keys) or "(none)")
    if not (len(deletes) == args.expected_delete and len(updates) == args.expected_update
            and len(inserts) == args.expected_insert):
        raise SystemExit("The CSV row counts are not the expected ones: nothing sent to the DB.")
    if keys and len(inserts):
        missing = [k for k in keys if k not in inserts.columns or (inserts[k] == "").any()]
        if missing:
            raise SystemExit(f"{path.name}: insert rows need the key column(s) {missing} filled")
        if inserts.assign(**{k: inserts[k].str.lower() for k in keys}).duplicated(subset=list(keys)).any():
            raise SystemExit(f"{path.name}: the same key ({', '.join(keys)}) twice among the insert rows")

    cfg = load_config(args.env_file.expanduser())
    schema = cfg.db_schema
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        raise SystemExit(f"Bad schema name: {schema}")
    log.info("DB: %s@%s:%s/%s schema %s", cfg.db_user, cfg.db_host, cfg.db_port, cfg.db_name, schema)
    qt = f'"{schema}"."{table}"'
    deleted_rows, before_rows, changes, inserted_rows = [], [], [], []
    unchanged = 0
    engine = get_engine(cfg)
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                cols = {r[0]: r[1] for r in conn.execute(text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = :s AND table_name = :t"), {"s": schema, "t": table})}
                if not cols:
                    raise ValueError(f"Table {schema}.{table} not found")
                unknown = [c for c in data_cols if c not in cols]
                if unknown:
                    raise ValueError(f"CSV column(s) not in {table}: {unknown}")
                rows_before = conn.execute(text(f"SELECT count(*) FROM {qt}")).scalar()

                # ---- 2. delete rows: exist, match the CSV, nothing else points at them
                ids = deletes["id"].str.lower().tolist()
                if ids:
                    db = {str(r["id"]).lower(): dict(r) for r in conn.execute(text(
                        f"SELECT * FROM {qt} WHERE id = ANY(CAST(:ids AS uuid[])) FOR UPDATE"),
                        {"ids": ids}).mappings()}
                    absent = [i for i in ids if i not in db]
                    if absent:
                        raise ValueError(f"{len(absent)} delete id(s) not in {table}: {absent}")
                    diffs = []
                    for rec in deletes.to_dict("records"):
                        row = db[rec["id"].lower()]
                        for c in data_cols:
                            if c in SYSTEM_COLUMNS or rec[c] == "":
                                continue
                            if not same(row[c], rec[c]):
                                diffs.append(f"{rec['id']} {c}: DB {row[c]} | CSV {rec[c]}")
                    if diffs:
                        raise ValueError(f"{len(diffs)} delete cell(s) differ from the DB row (wrong row?):\n  "
                                         + "\n  ".join(diffs[:30]))
                    log.info("Delete: %d id(s) found, every filled CSV cell equals the DB row", len(ids))
                    deleted_rows = [db[i] for i in ids]

                    fks = conn.execute(text(
                        "SELECT cl.relname AS tbl, ns.nspname AS sch, att.attname AS col, con.confdeltype AS del "
                        "FROM pg_constraint con "
                        "JOIN pg_class cl ON cl.oid = con.conrelid JOIN pg_namespace ns ON ns.oid = cl.relnamespace "
                        "JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1] "
                        "WHERE con.contype = 'f' AND con.confrelid = CAST(:t AS regclass) "
                        "AND array_length(con.conkey, 1) = 1 ORDER BY 1, 3"), {"t": f"{schema}.{table}"}).mappings().all()
                    refs, timeouts = [], []
                    for fk in fks:
                        sp = conn.begin_nested()
                        try:
                            conn.execute(text(f"SET LOCAL statement_timeout = '{REF_TIMEOUT}'"))
                            n = conn.execute(text(
                                f'SELECT count(*) FROM "{fk["sch"]}"."{fk["tbl"]}" '
                                f'WHERE "{fk["col"]}" = ANY(CAST(:ids AS uuid[]))'), {"ids": ids}).scalar()
                            sp.commit()
                        except Exception as e:                      # timeout (or other): keep going, then stop
                            sp.rollback()
                            timeouts.append(f"{fk['tbl']}.{fk['col']} ({type(e).__name__})")
                            continue
                        conn.execute(text("SET LOCAL statement_timeout = 0"))
                        if n:
                            refs.append(f"{fk['tbl']}.{fk['col']}: {n} row(s), ON DELETE "
                                        f"{DELETE_TYPES.get(fk['del'], fk['del'])}")
                    conn.execute(text("SET LOCAL statement_timeout = 0"))
                    log.info("Foreign keys to %s: %d checked, %d with rows pointing at the delete ids, %d not checked",
                             table, len(fks), len(refs), len(timeouts))
                    for r in refs:
                        log.info("  %s", r)
                    if refs or timeouts:
                        raise ValueError("Other rows point at the delete ids" + (f": {refs}" if refs else "")
                                         + (f"; not checked (timeout): {timeouts}" if timeouts else "")
                                         + " - delete / move those first")

                    res = conn.execute(text(f"DELETE FROM {qt} WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
                    if not res.rowcount == args.expected_delete:
                        raise ValueError(f"DELETE removed {res.rowcount}, expected {args.expected_delete}")
                    log.info("DELETE %s: %d row(s)", table, res.rowcount)

                # ---- 3. update rows: exist, key matches, only the changed_columns are sent
                uids = updates["id"].str.lower().tolist()
                if uids:
                    db = {str(r["id"]).lower(): dict(r) for r in conn.execute(text(
                        f"SELECT * FROM {qt} WHERE id = ANY(CAST(:ids AS uuid[])) FOR UPDATE"),
                        {"ids": uids}).mappings()}
                    absent = [i for i in uids if i not in db]
                    if absent:
                        raise ValueError(f"{len(absent)} update id(s) not in {table}: {absent}")
                    wrong = [f"{rec['id']} {k}: DB {db[rec['id'].lower()][k]} | CSV {rec[k]}"
                             for rec in updates.to_dict("records") for k in keys
                             if k in data_cols and not same(db[rec["id"].lower()][k], rec[k])]
                    if wrong:
                        raise ValueError(f"{len(wrong)} update key cell(s) differ from the DB row (wrong row?):\n  "
                                         + "\n  ".join(wrong[:30]))
                    touch = ", updated_at = now()" if "updated_at" in cols else ""
                    for rec in updates.to_dict("records"):
                        uid = rec["id"].lower()
                        row = db[uid]
                        diff = [c for c in upd_cols[uid] if not same(row[c], rec[c])]
                        if not diff:
                            unchanged += 1
                            continue
                        before_rows.append(row)
                        changes += [{"id": uid, "key": " | ".join(str(row[k]) for k in keys if k in row),
                                     "column": c, "old": row[c], "new": rec[c]} for c in diff]
                        sets = ", ".join(f'"{c}" = :{c}' for c in diff)
                        params = {c: (rec[c] if rec[c] != "" else None) for c in diff}
                        params["_id"] = uid
                        res = conn.execute(text(f"UPDATE {qt} SET {sets}{touch} WHERE id = CAST(:_id AS uuid)"),
                                           params)
                        if not res.rowcount == 1:
                            raise ValueError(f"UPDATE id {uid} touched {res.rowcount} rows")
                    after = {str(r["id"]).lower(): dict(r) for r in conn.execute(text(
                        f"SELECT * FROM {qt} WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": uids}).mappings()}
                    not_set = [f"{ch['id']} {ch['column']}: now {after[ch['id']][ch['column']]} | CSV {ch['new']}"
                               for ch in changes if not same(after[ch["id"]][ch["column"]], ch["new"])]
                    if not_set:                                     # e.g. a trigger overwrote the value
                        raise ValueError(f"{len(not_set)} updated cell(s) do not hold the CSV value after the UPDATE "
                                         "(trigger?):\n  " + "\n  ".join(not_set[:30]))
                    log.info("UPDATE %s: %d row(s) updated (%d cells), %d already equal | columns: %s", table,
                             len(before_rows), len(changes), unchanged,
                             ", ".join(sorted({ch["column"] for ch in changes})) or "-")

                # ---- 4. insert rows: key not in the table (after the deletes / updates)
                existing = set()
                if keys and len(inserts):
                    sel = ", ".join(f'CAST("{k}" AS text)' for k in keys)
                    existing = {norm_key(r) for r in conn.execute(text(f"SELECT {sel} FROM {qt}"))}
                for rec in inserts.to_dict("records"):
                    values = {c: rec[c] for c in data_cols if c not in SYSTEM_COLUMNS and rec[c] != ""}
                    if keys and norm_key(values[k] for k in keys) in existing:
                        raise ValueError(f"Insert key already in {table}: "
                                         + ", ".join(f"{k}={values[k]}" for k in keys))
                    names = ", ".join(f'"{c}"' for c in values)
                    marks = ", ".join(f":{c}" for c in values)
                    new = conn.execute(text(f"INSERT INTO {qt} ({names}) VALUES ({marks}) RETURNING *"),
                                       values).mappings().one()
                    inserted_rows.append(dict(new))
                if not len(inserted_rows) == args.expected_insert:
                    raise ValueError(f"INSERT added {len(inserted_rows)}, expected {args.expected_insert}")
                if len(inserts):
                    log.info("INSERT %s: %d row(s), columns sent: %s", table, len(inserted_rows),
                             ", ".join(c for c in data_cols if c not in SYSTEM_COLUMNS and (inserts[c] != "").any()))
                rows_after = conn.execute(text(f"SELECT count(*) FROM {qt}")).scalar()
                log.info("%s rows: %d -> %d", table, rows_before, rows_after)

                if args.execute:
                    trans.commit()
                else:
                    trans.rollback()
            except Exception as e:
                trans.rollback()
                log.error("%s", e)
                raise SystemExit(f"{mode} failed: rolled back, nothing saved.")
    finally:
        engine.dispose()

    for name, rows in (("deleted", deleted_rows), ("before_update", before_rows), ("changes", changes),
                       ("inserted", inserted_rows)):
        if rows:
            pd.DataFrame(rows).to_csv(run_dir / f"{table}_{name}.csv", index=False)
    if args.execute:
        log.info("COMMITTED. Backups: %s_deleted.csv / %s_before_update.csv (when written)", table, table)
    else:
        log.info("DRY RUN: rolled back, nothing saved. Add --execute to write.")
    log.info("Report folder: %s", run_dir)


if __name__ == "__main__":
    main()
