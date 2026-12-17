"""master_survey_vendor_upc: insert vendor_id, upc_project_id, upc,
contract_start_date, contract_end_date (id, created_at, is_active by the DB).

Source master_tables_to_push/master_survey_vendor_upc_to_push.csv:
    vendor_name, vendor_id, upc, upc_project_id, contract_start_date, contract_end_date
vendor_id must be in master_survey_vendor (with that vendor_name), upc_project_id
in master_upc_project (with that upc). Dates YYYY-MM-DD (or DD-MM-YYYY); empty ->
NULL; end not before start. A UPC can have several vendors: a row already in the
table means the same vendor_id + upc_project_id, and is skipped (dates not compared).
"""

from .link_table import LinkTable, Ref

MASTER_SURVEY_VENDOR_UPC = LinkTable(
    table="master_survey_vendor_upc",
    insert_columns=("vendor_id", "upc_project_id", "upc",
                    "contract_start_date", "contract_end_date"),
    key_columns=("vendor_id", "upc_project_id"),
    refs=(
        Ref("vendor_id", "master_survey_vendor", "vendor_name", "vendor_name"),
        Ref("upc_project_id", "master_upc_project", "upc", "upc"),
    ),
    label_columns=("vendor_name", "upc", "contract_start_date", "contract_end_date"),
    date_columns=("contract_start_date", "contract_end_date"),
    date_range=("contract_start_date", "contract_end_date"),
)
