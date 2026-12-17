"""master_survey_vendor_piu: insert vendor_id, piu_id (id, created_at by the DB).

Source master_tables_to_push/master_survey_vendor_piu_to_push.csv:
    vendor_name, vendor_id, piu_name, piu_id
vendor_id must be in master_survey_vendor (with that vendor_name), piu_id in
master_piu (with that piu_name). A row already in the table (same vendor_id +
piu_id) is skipped.
"""

from .link_table import LinkTable, Ref

MASTER_SURVEY_VENDOR_PIU = LinkTable(
    table="master_survey_vendor_piu",
    insert_columns=("vendor_id", "piu_id"),
    key_columns=("vendor_id", "piu_id"),
    refs=(
        Ref("vendor_id", "master_survey_vendor", "vendor_name", "vendor_name"),
        Ref("piu_id", "master_piu", "piu_name", "piu_name"),
    ),
    label_columns=("vendor_name", "piu_name"),
)
