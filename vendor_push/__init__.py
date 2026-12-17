"""Push new rows into the survey-vendor link tables of the prod DB.

Each table is a LinkTable (link_table.py) configured in its own module and
registered in PUSHERS. The source rows already carry the ids
(master_tables_to_push/<table>_to_push.csv); only the columns listed in
insert_columns are sent, everything else (id, created_at, ...) is filled by the DB.
"""

from .master_survey_vendor_piu import MASTER_SURVEY_VENDOR_PIU
from .master_survey_vendor_ro import MASTER_SURVEY_VENDOR_RO
from .master_survey_vendor_upc import MASTER_SURVEY_VENDOR_UPC

# push order: also the order used when no --table is given
PUSHERS = {
    p.table: p
    for p in (MASTER_SURVEY_VENDOR_PIU, MASTER_SURVEY_VENDOR_RO, MASTER_SURVEY_VENDOR_UPC)
}
