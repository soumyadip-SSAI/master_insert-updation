"""Push the to-push CSVs into master_survey_vendor_piu / _ro / _upc.

Dry run is the default: everything really runs inside ONE transaction (checks,
INSERTs, RETURNING) and is then rolled back. With --execute the same transaction
is committed, all tables or none.

    python push_vendor_tables.py                                    # dry run, all 3 tables
    python push_vendor_tables.py --table master_survey_vendor_upc   # dry run, one table
    python push_vendor_tables.py --execute                          # really insert
    python push_vendor_tables.py --env-file ~/dhms-db-export-dic-prod/.env
    python push_vendor_tables.py --file-suffix 2 --table master_survey_vendor_piu
                                                    # reads master_survey_vendor_piu_to_push2.csv

Sources: master_tables_to_push/<table>_to_push<suffix>.csv (suffix from --file-suffix,
default none). Blank lines are skipped. Only these columns are sent:
    master_survey_vendor_piu  vendor_id, piu_id
    master_survey_vendor_ro   vendor_id, region_id
    master_survey_vendor_upc  vendor_id, upc_project_id, upc, contract_start_date, contract_end_date
the DB fills the rest (id, created_at, is_active ...). The name columns (vendor_name,
piu_name, region_name) are optional: when given they must match the master tables.
Other columns (e.g. id / created_at / is_active of a DB-table export) are not sent; a
value given there must equal what the DB fills (is_active TRUE). Rows already in the table
(same vendor_id + piu_id / region_id / upc_project_id) are skipped, so a re-run
after --execute should show 0 to insert.

Each run writes push_reports/<UTC stamp>_<dry_run|execute>/: run.log, and
<table>.csv with the rows the DB returned (on a dry run those ids were rolled back).
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

import pandas as pd

from vendor_push import PUSHERS
from vendor_push.config import load_config
from vendor_push.db import get_engine
from vendor_push.source import read_csv

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("push_vendor_tables")


def setup_logging(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(run_dir / "run.log")):
        h.setFormatter(fmt)
        root.addHandler(h)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table", action="append", choices=list(PUSHERS),
                        help="Table to push; repeat for several. Default: all 3.")
    parser.add_argument("--execute", action="store_true",
                        help="Commit the inserts. Without this flag it is a dry run.")
    parser.add_argument("--source-dir", type=Path, default=ROOT / "master_tables_to_push",
                        help="Folder with <table>_to_push.csv (default: %(default)s)")
    parser.add_argument("--file-suffix", default="",
                        help="Read <table>_to_push<suffix>.csv, e.g. 2 -> <table>_to_push2.csv "
                             "(default: no suffix)")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env",
                        help="File with the DB_ settings (default: %(default)s)")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "push_reports",
                        help="Where the run folder goes (default: %(default)s)")
    args = parser.parse_args()

    tables = [t for t in PUSHERS if t in (args.table or PUSHERS)]   # fixed push order
    mode = "EXECUTE" if args.execute else "DRY RUN"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    run_dir = args.report_dir.expanduser() / f"{stamp}_{'execute' if args.execute else 'dry_run'}"
    setup_logging(run_dir)

    cfg = load_config(args.env_file.expanduser())
    log.info("Mode: %s | tables: %s | files: %s", mode, ", ".join(tables),
             ", ".join(PUSHERS[t].source_file(args.file_suffix) for t in tables))
    log.info("DB: %s@%s:%s/%s schema %s", cfg.db_user, cfg.db_host, cfg.db_port,
             cfg.db_name, cfg.db_schema)

    # 1. read and validate every CSV before touching the DB
    prepared = {}
    try:
        for t in tables:
            path = args.source_dir.expanduser() / PUSHERS[t].source_file(args.file_suffix)
            log.info("---- %s <- %s", t, path)
            prepared[t] = PUSHERS[t].prepare_rows(read_csv(path), path.name)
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
                    log.info("---- %s: checking and inserting", t)
                    results[t] = PUSHERS[t].push(conn, cfg.db_schema, prepared[t])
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
    log.info("%-26s %8s %10s %10s", "table", "csv_rows", "in_db_skip",
             "inserted" if args.execute else "would_ins")
    for t, r in results.items():
        log.info("%-26s %8d %10d %10d", t, r.source_rows, r.existing, r.inserted)
        if r.returned:
            pd.DataFrame(r.returned).to_csv(run_dir / f"{t}.csv", index=False)
    if args.execute:
        log.info("COMMITTED. Re-run without --execute: every table should show 0 to insert.")
    else:
        log.info("DRY RUN: rolled back, nothing saved. Add --execute to insert.")
    log.info("Report folder: %s", run_dir)


if __name__ == "__main__":
    main()
