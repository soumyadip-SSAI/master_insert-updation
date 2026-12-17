"""master_survey_vendor_ro: insert vendor_id, region_id (id, created_at by the DB).

Source master_tables_to_push/master_survey_vendor_ro_to_push.csv:
    vendor_name, vendor_id, region_name, region_id
vendor_id must be in master_survey_vendor (with that vendor_name), region_id in
master_region_zone (with that region_name). A row already in the table (same
vendor_id + region_id) is skipped.
"""

from .link_table import LinkTable, Ref

MASTER_SURVEY_VENDOR_RO = LinkTable(
    table="master_survey_vendor_ro",
    insert_columns=("vendor_id", "region_id"),
    key_columns=("vendor_id", "region_id"),
    refs=(
        Ref("vendor_id", "master_survey_vendor", "vendor_name", "vendor_name"),
        Ref("region_id", "master_region_zone", "region_name", "region_name"),
    ),
    label_columns=("vendor_name", "region_name"),
)
