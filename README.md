# Survey-vendor link tables: push to prod

`push_vendor_tables.py` inserts the rows of `master_tables_to_push/` into three prod tables.
Only the listed columns are sent; the DB fills the rest.

| Table | Source CSV | Columns sent | Filled by the DB | Row already there = |
|---|---|---|---|---|
| master_survey_vendor_piu | master_survey_vendor_piu_to_push.csv | vendor_id, piu_id | id, created_at | same vendor_id + piu_id |
| master_survey_vendor_ro | master_survey_vendor_ro_to_push.csv | vendor_id, region_id | id, created_at | same vendor_id + region_id |
| master_survey_vendor_upc | master_survey_vendor_upc_to_push.csv | vendor_id, upc_project_id, upc, contract_start_date, contract_end_date | id, created_at, is_active | same vendor_id + upc_project_id |

`master_tables_prod_db/` is the snapshot of the prod tables the to-push rows were built against.

**Other source files:** `--file-suffix 2` reads `<table>_to_push2.csv` instead (any suffix works), e.g.
`master_survey_vendor_piu_to_push2.csv` and `master_survey_vendor_upc_to_push2.csv`. Such a file may be in the
DB-table layout (`id, vendor_id, piu_id, created_at` / `... is_active`) without the name columns.

## What a run checks

1. **CSV (before any DB connection):**
   - blank lines (every cell empty) are skipped;
   - the id / key columns are present; the name columns are optional;
   - ids are UUIDs;
   - dates are YYYY-MM-DD or DD-MM-YYYY, and an empty date becomes NULL;
   - an end date is not before its start date;
   - no duplicate keys.
2. **DB (in one transaction for all three tables):**
   - every id exists in its master table: `master_survey_vendor`, `master_piu`, `master_region_zone` or `master_upc_project`;
   - the name in the CSV (vendor_name, piu_name, region_name, upc) matches the master's name for that id,
     when the CSV has that column (without it, only the id is checked);
   - rows already in the table are skipped;
   - the rest are inserted with `RETURNING *`, and `id` / `created_at` must come back filled;
   - a CSV column that isn't sent (`id`, `created_at`, `is_active`) must, where the CSV gives a value, equal what
     the DB filled (e.g. `is_active` TRUE).
3. **Dry run (the default):** rolled back. **`--execute`:** committed. Either way, any error rolls back all three tables.

Each run writes `push_reports/<UTC stamp>_<dry_run|execute>/`. It holds `run.log`, plus one `<table>.csv` per table with the rows the DB returned, including the new ids. On a dry run those ids were rolled back.

## Run (EC2)

```bash
cd ~/<repo>
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # first time only
# DB settings: fill .env from .env.example, or reuse another repo's .env with --env-file

.venv/bin/python push_vendor_tables.py --env-file ~/dhms-db-export-dic-prod/.env             # dry run
.venv/bin/python push_vendor_tables.py --env-file ~/dhms-db-export-dic-prod/.env --execute   # insert
.venv/bin/python push_vendor_tables.py --env-file ~/dhms-db-export-dic-prod/.env             # verify: 0 to insert
```

`--table master_survey_vendor_upc` runs one table (repeat the flag for several). `--source-dir` reads the CSVs from another folder.

## Code

- `push_vendor_tables.py`: the command line, the transaction and the summary.
- `vendor_push/link_table.py`: the `LinkTable` class (the checks, skipping existing rows, the insert).
- `vendor_push/master_survey_vendor_{piu,ro,upc}.py`: one module per table (columns, keys, id references).
- `vendor_push/config.py`, `db.py`, `source.py`: `.env` settings, DB engine, CSV reading and value cleaning.

To add a table, write a module with a `LinkTable` and register it in `vendor_push/__init__.py`.
