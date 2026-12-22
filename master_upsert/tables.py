"""The master tables the upsert handles, in push order (a PIU before its zone / region links)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Ref:
    column: str          # column of this table holding an id
    table: str           # master table that id must exist in


@dataclass(frozen=True)
class UpsertTable:
    table: str                       # DB table, also the CSV name (<table>.csv)
    key: tuple[str, ...]             # what makes a row unique besides its id: a new row whose key is already in the
                                     # table is skipped (reported), and keys must be unique in the CSV
    refs: tuple[Ref, ...] = ()       # id columns checked against their master table


TABLES = {
    t.table: t for t in (
        UpsertTable("master_ae_ie", ("ae_ie_name",)),
        UpsertTable("master_contractor", ("contractor_name",)),
        UpsertTable("master_piu", ("piu_name",)),
        UpsertTable("master_piu_region", ("piu_id", "region_id"),
                    (Ref("piu_id", "master_piu"), Ref("region_id", "master_region_zone"))),
        UpsertTable("master_piu_zone", ("piu_id", "zone_id", "source_system"),
                    (Ref("piu_id", "master_piu"), Ref("zone_id", "master_zone"))),
    )
}

# Never sent from the CSV: the id of an updated row is only its WHERE key; the DB (or the tool) fills id /
# created_at / updated_at of a new row, and updated_at of an updated row is set to now()
SYSTEM_COLUMNS = ("id", "created_at", "updated_at")
