#!/usr/bin/env python3
"""
csv_to_xlsx.py — Convert a CSV file into a cleaned, formatted .xlsx workbook.

Features
--------
- Reads CSV (auto-detects delimiter, handles common encoding issues)
- Cleans/normalizes data:
    * Strips whitespace from string cells and column headers
    * Normalizes missing-value tokens ("", "NA", "N/A", "null", "None", etc.) to real NaN
    * Optionally fills missing values with a user-supplied placeholder
    * Parses date-like columns into real datetime values
    * Renames columns via a simple "old:new,old2:new2" mapping
    * Drops fully-empty rows/columns
- Exports to .xlsx with openpyxl, auto-sized columns and a bold header row
- CLI flags for input/output paths and all cleaning options
- Logging to stderr (and optionally to a log file) with clear error messages

Usage
-----
    python csv_to_xlsx.py input.csv -o output.xlsx
    python csv_to_xlsx.py data.csv --rename "old_name:New Name,id:ID"
    python csv_to_xlsx.py data.csv --date-columns "created_at,updated_at"
    python csv_to_xlsx.py data.csv --fill-na "N/A" --drop-empty-rows
    python csv_to_xlsx.py data.csv --sheet-name "Report" --log-file run.log -v

Exit codes: 0 on success, 1 on any handled error (bad file, parse error, etc.)
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional

import pandas as pd
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

# ----------------------------------------------------------------------------
# Logging
# ----------------------------------------------------------------------------

logger = logging.getLogger("csv_to_xlsx")

# Tokens that should be treated as "missing" in addition to pandas' defaults.
EXTRA_NA_VALUES = ["", "NA", "N/A", "n/a", "null", "NULL", "None", "none", "-", "--"]


def setup_logging(verbose: bool, log_file: Optional[str]) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    handlers = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, mode="a", encoding="utf-8"))
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)


# ----------------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------------

def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a CSV file into a cleaned .xlsx workbook.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input", help="Path to the input CSV file")
    parser.add_argument(
        "-o", "--output",
        help="Path to the output .xlsx file (default: same name as input, .xlsx extension)",
    )
    parser.add_argument(
        "--sheet-name", default="Sheet1", help="Name of the Excel worksheet (default: Sheet1)"
    )
    parser.add_argument(
        "--delimiter", default=None,
        help="CSV delimiter. If omitted, it is auto-detected.",
    )
    parser.add_argument(
        "--encoding", default="utf-8",
        help="Text encoding of the input CSV (default: utf-8). Falls back to latin-1 on decode errors.",
    )
    parser.add_argument(
        "--rename", default=None,
        help='Column rename map, e.g. "old1:new1,old2:new2"',
    )
    parser.add_argument(
        "--date-columns", default=None,
        help="Comma-separated list of column names to parse as dates, e.g. \"created_at,updated_at\"",
    )
    parser.add_argument(
        "--date-format", default=None,
        help="Explicit strptime-style format for date columns (e.g. %%Y-%%m-%%d). "
             "If omitted, pandas infers the format per column.",
    )
    parser.add_argument(
        "--fill-na", default=None,
        help="Value to fill missing cells with (default: leave as blank).",
    )
    parser.add_argument(
        "--drop-empty-rows", action="store_true",
        help="Drop rows where every cell is missing.",
    )
    parser.add_argument(
        "--drop-empty-columns", action="store_true",
        help="Drop columns where every cell is missing.",
    )
    parser.add_argument(
        "--strip-whitespace", dest="strip_whitespace", action="store_true", default=True,
        help="Strip leading/trailing whitespace from string cells and headers (default: on).",
    )
    parser.add_argument(
        "--no-strip-whitespace", dest="strip_whitespace", action="store_false",
        help="Disable whitespace stripping.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable debug-level logging."
    )
    parser.add_argument(
        "--log-file", default=None, help="Optional path to also write logs to a file."
    )
    return parser.parse_args(argv)


# ----------------------------------------------------------------------------
# Core logic
# ----------------------------------------------------------------------------

def detect_delimiter(sample_path: Path, encoding: str) -> str:
    """Sniff the delimiter from the first few lines of the file."""
    import csv as _csv

    with open(sample_path, "r", encoding=encoding, errors="replace") as f:
        sample = f.read(4096)
    try:
        dialect = _csv.Sniffer().sniff(sample, delimiters=",;\t|")
        return dialect.delimiter
    except _csv.Error:
        logger.debug("Delimiter sniffing failed; defaulting to ','")
        return ","


def read_csv_robust(path: Path, delimiter: Optional[str], encoding: str) -> pd.DataFrame:
    """Read a CSV file, retrying with a fallback encoding if needed."""
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    if path.stat().st_size == 0:
        raise ValueError(f"Input file is empty: {path}")

    delim = delimiter or detect_delimiter(path, encoding)
    logger.debug("Using delimiter %r", delim)

    encodings_to_try = [encoding] + (["latin-1"] if encoding.lower() != "latin-1" else [])
    last_err: Optional[Exception] = None
    for enc in encodings_to_try:
        try:
            df = pd.read_csv(
                path,
                sep=delim,
                encoding=enc,
                na_values=EXTRA_NA_VALUES,
                keep_default_na=True,
                engine="python",
            )
            if enc != encoding:
                logger.warning("Fell back to '%s' encoding after decode errors with '%s'", enc, encoding)
            return df
        except UnicodeDecodeError as e:
            last_err = e
            logger.debug("Encoding '%s' failed: %s", enc, e)
            continue
        except pd.errors.ParserError as e:
            raise ValueError(f"Failed to parse CSV (bad formatting?): {e}") from e
        except pd.errors.EmptyDataError as e:
            raise ValueError(f"CSV has no columns / no data: {e}") from e
    raise ValueError(f"Could not decode file with any of {encodings_to_try}: {last_err}")


def clean_dataframe(
    df: pd.DataFrame,
    rename_map: Optional[dict],
    date_columns: Optional[list],
    date_format: Optional[str],
    fill_na: Optional[str],
    drop_empty_rows: bool,
    drop_empty_columns: bool,
    strip_whitespace: bool,
) -> pd.DataFrame:
    df = df.copy()

    # Strip whitespace from headers always (cheap, safe, avoids "id " vs "id" bugs)
    df.columns = [str(c).strip() for c in df.columns]

    if strip_whitespace:
        for col in df.columns:
            if df[col].apply(lambda v: isinstance(v, str)).any():
                df[col] = df[col].apply(lambda v: v.strip() if isinstance(v, str) else v)
        logger.debug("Stripped whitespace from string columns")

    if rename_map:
        missing = [c for c in rename_map if c not in df.columns]
        if missing:
            logger.warning("Rename requested for columns not found in file: %s", missing)
        df = df.rename(columns=rename_map)
        logger.info("Renamed columns: %s", rename_map)

    if date_columns:
        for col in date_columns:
            if col not in df.columns:
                logger.warning("Date column '%s' not found in file; skipping", col)
                continue
            try:
                df[col] = pd.to_datetime(df[col], format=date_format, errors="coerce")
                n_bad = df[col].isna().sum()
                if n_bad:
                    logger.warning("Column '%s': %d values could not be parsed as dates", col, n_bad)
                logger.info("Parsed column '%s' as dates", col)
            except Exception as e:
                logger.error("Failed to parse dates in column '%s': %s", col, e)

    if drop_empty_rows:
        before = len(df)
        df = df.dropna(how="all")
        logger.info("Dropped %d fully-empty rows", before - len(df))

    if drop_empty_columns:
        before = df.shape[1]
        df = df.dropna(axis=1, how="all")
        logger.info("Dropped %d fully-empty columns", before - df.shape[1])

    if fill_na is not None:
        df = df.fillna(fill_na)
        logger.info("Filled missing values with %r", fill_na)

    return df


def write_xlsx(df: pd.DataFrame, output_path: Path, sheet_name: str) -> None:
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False)
        ws = writer.sheets[sheet_name]

        # Bold header row
        for cell in ws[1]:
            cell.font = Font(bold=True)

        # Auto-size columns based on content (rough heuristic, capped width)
        for i, col in enumerate(df.columns, start=1):
            max_len = max(
                [len(str(col))] + [len(str(v)) for v in df[col].astype(str).head(500)]
            )
            ws.column_dimensions[get_column_letter(i)].width = min(max_len + 2, 60)

        ws.freeze_panes = "A2"


def parse_rename_arg(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    mapping = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if ":" not in pair:
            raise ValueError(f"Invalid --rename entry (expected old:new): {pair!r}")
        old, new = pair.split(":", 1)
        mapping[old.strip()] = new.strip()
    return mapping


def parse_list_arg(raw: Optional[str]) -> Optional[list]:
    if not raw:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

def main(argv=None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose, args.log_file)

    input_path = Path(args.input)
    output_path = Path(args.output) if args.output else input_path.with_suffix(".xlsx")

    try:
        rename_map = parse_rename_arg(args.rename)
        date_columns = parse_list_arg(args.date_columns)
    except ValueError as e:
        logger.error("Argument error: %s", e)
        return 1

    logger.info("Reading CSV: %s", input_path)
    try:
        df = read_csv_robust(input_path, args.delimiter, args.encoding)
    except FileNotFoundError as e:
        logger.error("%s", e)
        return 1
    except ValueError as e:
        logger.error("Could not read CSV: %s", e)
        return 1
    except Exception as e:
        logger.error("Unexpected error reading CSV: %s", e)
        return 1

    logger.info("Loaded %d rows x %d columns", *df.shape)

    try:
        df = clean_dataframe(
            df,
            rename_map=rename_map,
            date_columns=date_columns,
            date_format=args.date_format,
            fill_na=args.fill_na,
            drop_empty_rows=args.drop_empty_rows,
            drop_empty_columns=args.drop_empty_columns,
            strip_whitespace=args.strip_whitespace,
        )
    except Exception as e:
        logger.error("Error while cleaning data: %s", e)
        return 1

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        write_xlsx(df, output_path, args.sheet_name)
    except PermissionError as e:
        logger.error("Permission denied writing to %s: %s", output_path, e)
        return 1
    except Exception as e:
        logger.error("Failed to write Excel file: %s", e)
        return 1

    logger.info("Wrote %d rows x %d columns to %s", df.shape[0], df.shape[1], output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())