"""Read the to-push CSVs and clean their values."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from pathlib import Path
from typing import Optional

import pandas as pd

log = logging.getLogger(__name__)


def read_csv(path: Path) -> pd.DataFrame:
    """All columns as text, empty cells stay "" (nothing silently converted). Lines where
    every cell is empty (e.g. blank rows left by Excel) are dropped and counted."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    blank = df.apply(lambda col: col.str.strip() == "").all(axis=1)
    if blank.any():
        log.info("%s: %d blank line(s) skipped", Path(path).name, int(blank.sum()))
    return df[~blank]


TRUE_WORDS, FALSE_WORDS = {"true", "t", "1", "yes", "y"}, {"false", "f", "0", "no", "n"}


def same_value(db_value, csv_value: str) -> bool:
    """Is the value the DB filled the one the CSV gives? Booleans in any spelling
    (TRUE / True / t / 1), anything else as trimmed case-insensitive text."""
    db_text, csv_text = normalize_name(db_value), normalize_name(csv_value)
    for words in (TRUE_WORDS, FALSE_WORDS):
        if csv_text in words:
            return db_text in words
    return db_text == csv_text


def clean_text(value) -> Optional[str]:
    """Trim and single-space; empty -> None (NULL)."""
    s = " ".join(str(value).split())
    return s or None


def normalize_name(value) -> str:
    """Key used to compare names: trimmed, single-spaced, case-insensitive."""
    return " ".join(str(value or "").split()).casefold()


def to_uuid_text(value: str, column: str) -> str:
    """Canonical lower-case UUID text; error if it is not a UUID."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError(f"column {column}: {value!r} is not a UUID") from e


DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y")   # ISO, or day first; never month first


def to_date(value: str, column: str) -> dt.date:
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"column {column}: {value!r} is not YYYY-MM-DD or DD-MM-YYYY")
