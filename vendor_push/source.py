"""Read the to-push CSVs and clean their values."""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path
from typing import Optional

import pandas as pd


def read_csv(path: Path) -> pd.DataFrame:
    # all columns as text, empty cells stay "" (nothing silently converted)
    return pd.read_csv(path, dtype=str, keep_default_na=False)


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
