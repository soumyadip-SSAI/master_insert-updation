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


# Master tables: update by id, insert without id (`upsert_master_tables.py`)

For `master_ae_ie`, `master_contractor`, `master_piu`, `master_piu_region`, `master_piu_zone` and `master_upc_project`,
in that order.
The source is a folder of `<table>.csv` files in the DB-table layout (e.g. `master_tables_to_push/master_upsert_2026-12-22/`).
A table without a CSV there is left out; `--table` picks tables.

| CSV row | What happens |
|---|---|
| `id` given | That DB row gets the CSV value of every column that differs; `updated_at = now()`. Columns not in the CSV are left alone. An id that is not in the table stops the run. |
| `id` empty | Inserted with the CSV columns that have a value; the DB fills `id`, `created_at`, `updated_at`. If its key is already in the table it is skipped (listed in `<table>_skipped.csv` with `existing_id`). |

- **Keys:** `ae_ie_name`, `contractor_name`, `piu_name`, `piu_id + region_id`, `piu_id + zone_id + source_system`, `upc`
  (trimmed, single-spaced, case-insensitive). A key twice in one CSV is an error.
- **Compared by column type:** booleans in any spelling (`True` / `t` / `1`), UUIDs in any case, numbers as numbers,
  dates as dates (CSV `YYYY-MM-DD`, `DD-MM-YYYY` or `DD/MM/YYYY`, never month first), text trimmed and
  single-spaced (empty = NULL). A case change in text counts as a change. `created_at` / `updated_at` in the CSV are
  never sent. Every CSV value that does not fit its DB column type is listed, then the run stops.
- **Not sent:** `master_upc_project` `raw_data`, `datalake_synced_at`, `is_dl_mapped`, `is_clean_data` (kept by the
  datalake sync).
- **New columns:** a CSV column the DB table lacks stops the run. Columns declared in `tables.py` `new_columns`
  (`master_upc_project.pavement_type varchar`) are added, nullable with no default, when the run has `--add-columns`,
  inside the same transaction (a dry run rolls the column back too).
- **References:** `piu_id` must be in `master_piu`, `region_id` in `master_region_zone`, `zone_id` in `master_zone`;
  `master_upc_project` also `state_id` (`master_state`), `contractor_id`, `ae_ie_id`, `nsv/dams/das_zone_id`.
- **One transaction** for all tables. A dry run (the default) rolls back; `--execute` commits. Any error rolls back
  everything.
- **Reports** go to `push_reports/<UTC stamp>_upsert_<dry_run|execute>/`. That holds `run.log`, and per table
  `_changes.csv` (one line per changed cell), `_before_update.csv` (a backup of the DB rows), `_after_update.csv`,
  `_inserted.csv` (the new ids) and `_skipped.csv`.

```bash
cd ~/master_insert-updation && git pull
PY=~/dhms-db-export-dic-prod/venv/bin/python; ENV=~/dhms-db-export-dic-prod/.env
SRC=master_tables_to_push/master_upsert_2026-12-22
$PY upsert_master_tables.py --source-dir $SRC --env-file $ENV              # dry run
$PY upsert_master_tables.py --source-dir $SRC --env-file $ENV --execute    # write
$PY upsert_master_tables.py --source-dir $SRC --env-file $ENV              # verify: 0 updates, 0 inserts
```
After `--execute`, the verify run lists the rows it just inserted as *skipped*, because their key is now in the table.

`master_upc_project` (2026-12-22: 935 updated, 975 inserted, new column `pavement_type`):
```bash
SRC=master_tables_to_push/master_upc_project_2026-12-22
$PY upsert_master_tables.py --source-dir $SRC --env-file $ENV --table master_upc_project --add-columns
```


# Delete, then insert, from an `action` file (`delete_insert_rows.py`)

One CSV per table, in the DB-table layout plus an `action` column (`delete` / `insert`). The notes columns
`action`, `changed_columns`, `ref_upc` are never sent. The table comes from the file name without a leading `<n>_`
(`1_master_survey_vendor_upc.csv` -> `master_survey_vendor_upc`), or `--table`.

| CSV row | What happens |
|---|---|
| `delete` (id given) | The id must be in the table, and every other filled cell (not `created_at` / `updated_at`) must equal the DB row, so the CSV really describes the row it deletes. Rows of other tables that point at the id (foreign keys) are counted first: any found (or a count that times out) stops the run. Then `DELETE` by id. |
| `insert` (id empty) | The filled cells are inserted; the DB fills `id`, `created_at`, `updated_at`. A key already in the table after the deletes (`vendor_id + upc_project_id`, `project_id + state_id`, `upc`, ...) or twice in the CSV stops the run. |

- Deletes run first, then inserts, in **one transaction**. `--expected-delete` / `--expected-insert` are required:
  any other count stops the run. Dry run by default (rolled back); `--execute` commits.
- Reports: `push_reports/<UTC stamp>_delete_insert_<table>_<dry_run|execute>/` with `run.log`,
  `<table>_deleted.csv` (the full DB rows before the delete = backup) and `<table>_inserted.csv` (the new ids).

2026-12-22, duplicate N/04003/2004/PB (id 2695c021) -> N/04003/02004/PB (id 6b92231e), one file at a time, in order:
```bash
SRC=master_tables_to_push/master_delete_insert_2026-12-22_pb2004
$PY delete_insert_rows.py --file $SRC/1_master_survey_vendor_upc.csv --expected-delete 11 --expected-insert 11 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/2_master_project_state.csv --expected-delete 1 --expected-insert 0 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/3_master_upc_project.csv --expected-delete 1 --expected-insert 0 --env-file $ENV
```
(each first as a dry run, then again with `--execute`).

**Updates (`action` = `update`, since 2026-12-23):** the row needs its `id` and `changed_columns` (comma-separated).
Only those columns are compared and sent (empty cell = NULL, `updated_at = now()` when the table has it); the key
columns in the CSV (`upc`, `vendor_id + upc_project_id`, ...) must equal the DB row; a column already equal is left
alone. After the UPDATE every sent cell must hold the CSV value (a trigger that overwrites it stops the run).
Order in one run: deletes, updates, inserts. `--expected-delete / --expected-update / --expected-insert` default to 0
and must equal the CSV counts. Reports add `<table>_before_update.csv` (backup) and `<table>_changes.csv`.
A trailing ` 1` in the file name is ignored (`"6_master_survey_vendor_upc 1.csv"` -> `master_survey_vendor_upc`).

2026-12-23 batch (`master_tables_to_push/master_updates_2026-12-23/`), one file at a time, dry run then `--execute`:
```bash
SRC=master_tables_to_push/master_updates_2026-12-23
$PY delete_insert_rows.py --file $SRC/1_master_upc_project.csv --expected-update 25 --env-file $ENV         # nsv_zone_id -> E
$PY delete_insert_rows.py --file $SRC/2_master_piu_region.csv --expected-insert 12 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/3_master_piu_zone.csv --expected-insert 36 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/4_master_survey_vendor_piu.csv --expected-insert 14 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/5_master_survey_vendor_zone.csv --expected-insert 1 --env-file $ENV
$PY delete_insert_rows.py --file $SRC/6_master_survey_vendor_upc.csv --expected-update 1 --expected-insert 1494 --env-file $ENV
```
