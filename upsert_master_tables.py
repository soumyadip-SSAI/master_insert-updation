"""Update / insert master tables from CSV: a row with an id updates that DB row, a row without an id is inserted.

Dry run is the default: everything really runs inside ONE transaction (checks, UPDATEs, INSERTs, RETURNING) and is
then rolled back. With --execute the same transaction is committed, all tables or none.

    python upsert_master_tables.py --source-dir master_tables_to_push/master_upsert_2026-12-22            # dry run
    python upsert_master_tables.py --source-dir ... --table master_piu                                   # one table
    python upsert_master_tables.py --source-dir ... --execute                                            # write
    python upsert_master_tables.py --source-dir ... --env-file ~/dhms-db-export-dic-prod/.env

Sources: <source-dir>/<table>.csv for master_ae_ie, master_contractor, master_piu, master_piu_region,
master_piu_zone (a table without a CSV is left out). Pushed in that order. Rules: master_upsert/upsert.py.
A re-run after --execute should show every row unchanged and 0 to insert.

Each run writes push_reports/<UTC stamp>_upsert_<dry_run|execute>/: run.log and per table
  <table>_changes.csv        one line per changed cell (id, column, old, new)
  <table>_before_update.csv  the full DB rows before the update (backup)
  <table>_after_update.csv   the rows the UPDATE returned
  <table>_inserted.csv       the rows the INSERT returned, with the new ids (rolled back on a dry run)
  <table>_skipped.csv        CSV rows without id not inserted: their key is already in the table (existing_id)
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

import pandas as pd

from master_upsert.tables import TABLES
from master_upsert.upsert import prepare, push, read_source
from vendor_push.config import load_config
from vendor_push.db import get_engine

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("upsert_master_tables")


def setup_logging(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(run_dir / "run.log")):
        h.setFormatter(fmt)
        root.addHandler(h)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-dir", type=Path, required=True, help="Folder with <table>.csv")
    parser.add_argument("--table", action="append", choices=list(TABLES),
                        help="Table to push; repeat for several. Default: every table with a CSV.")
    parser.add_argument("--execute", action="store_true", help="Commit. Without this flag it is a dry run.")
    parser.add_argument("--add-columns", action="store_true",
                        help="Add a table's declared new columns (tables.py new_columns) the DB table lacks, in the "
                             "same transaction (a dry run rolls them back too).")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env",
                        help="File with the DB_ settings (default: %(default)s)")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "push_reports",
                        help="Where the run folder goes (default: %(default)s)")
    args = parser.parse_args(argv)

    source_dir = args.source_dir.expanduser()
    wanted = args.table or [t for t in TABLES if (source_dir / f"{t}.csv").is_file()]
    tables = [t for t in TABLES if t in wanted]                      # fixed push order
    if not tables:
        raise SystemExit(f"No <table>.csv for {', '.join(TABLES)} in {source_dir}")
    mode = "EXECUTE" if args.execute else "DRY RUN"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    run_dir = args.report_dir.expanduser() / f"{stamp}_upsert_{'execute' if args.execute else 'dry_run'}"
    setup_logging(run_dir)

    cfg = load_config(args.env_file.expanduser())
    log.info("Mode: %s | tables: %s | from %s", mode, ", ".join(tables), source_dir)
    log.info("DB: %s@%s:%s/%s schema %s", cfg.db_user, cfg.db_host, cfg.db_port, cfg.db_name, cfg.db_schema)

    # 1. read and check every CSV before touching the DB
    prepared = {}
    try:
        for t in tables:
            path = source_dir / f"{t}.csv"
            prepared[t] = prepare(TABLES[t], read_source(path), path.name)
    except (ValueError, FileNotFoundError) as e:
        log.error("%s", e)
        raise SystemExit("Source check failed, nothing sent to the DB.")

    # 2. one transaction for all tables: commit only if every table went through
    results = {}
    engine = get_engine(cfg)
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for t in tables:
                    log.info("---- %s", t)
                    results[t] = push(conn, cfg.db_schema, prepared[t], args.add_columns)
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

    # 3. summary + reports
    log.info("==== SUMMARY (%s)", mode)
    log.info("%-18s %6s %6s %9s %7s %6s %8s %7s %10s", "table", "csv", "id", "unchanged",
             "updated" if args.execute else "would_up", "cells", "inserted" if args.execute else "would_in",
             "skipped", "db_rows")
    for t, r in results.items():
        log.info("%-18s %6d %6d %9d %7d %6d %8d %7d %4d -> %d", t, r.csv_rows, r.id_rows, r.unchanged, r.updated,
                 len(r.changes), r.inserted, r.skipped, r.db_rows_before, r.db_rows_after)
        if r.not_in_csv:
            log.info("%-18s %d DB row(s) not in the CSV: left as they are", "", r.not_in_csv)
        for name, rows in (("changes", r.changes), ("before_update", r.before), ("after_update", r.after),
                           ("inserted", r.new_rows), ("skipped", r.skipped_rows)):
            if rows:
                pd.DataFrame(rows).to_csv(run_dir / f"{t}_{name}.csv", index=False)
    if args.execute:
        log.info("COMMITTED. Re-run without --execute: every row unchanged, 0 to insert.")
    else:
        log.info("DRY RUN: rolled back, nothing saved. Add --execute to write.")
    log.info("Report folder: %s", run_dir)


if __name__ == "__main__":
    main()
