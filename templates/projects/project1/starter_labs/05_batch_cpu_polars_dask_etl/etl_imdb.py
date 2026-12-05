#!/usr/bin/env python3
"""Standalone Polars + Dask ETL pipeline for IMDb reviews.

Reads raw CSV from $STORAGE_ROOT/datasets/nlp/imdb/train.csv, cleans text and
derives deterministic features with Polars LazyFrame, stages Parquet to
user-scoped scratch, atomically promotes to $WORKSPACE/data/imdb_clean.parquet,
and verifies a Dask DataFrame aggregation round-trip.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import dask.dataframe as dd
import polars as pl


EXPECTED_COLUMNS = [
    "review_id",
    "review_clean",
    "sentiment",
    "label",
    "char_len",
    "word_count",
    "split",
]


def resolve_paths() -> tuple[Path, Path, Path]:
    """Resolve raw CSV, user-scoped scratch staging, and workspace output."""
    workspace = Path(os.environ.get("WORKSPACE", os.environ.get("HOME", ".")))
    user = os.environ.get("USER", f"uid{os.getuid()}")
    storage_root = Path(os.environ.get("STORAGE_ROOT", "/mnt/storage"))

    raw_csv = storage_root / "datasets" / "nlp" / "imdb" / "train.csv"
    scratch_root = storage_root / "scratch" / user / "m05_etl"
    try:
        scratch_root.mkdir(parents=True, exist_ok=True)
        probe = scratch_root / ".write_probe"
        probe.touch()
        probe.unlink()
    except OSError:
        scratch_root = workspace / "scratch" / "m05_etl"
        scratch_root.mkdir(parents=True, exist_ok=True)

    output_parquet = workspace / "data" / "imdb_clean.parquet"
    output_parquet.parent.mkdir(parents=True, exist_ok=True)
    return raw_csv, scratch_root, output_parquet


def run_polars_etl(raw_csv: Path, staged_parquet: Path) -> pl.DataFrame:
    """Scan CSV lazily with Polars, clean text, and write staged Parquet."""
    assert raw_csv.exists(), f"Raw dataset not found: {raw_csv}"

    # Deterministic 80/20 split: row_idx % 5 == 0 guarantees >= 1 val row even on 5 rows.
    lf = (
        pl.scan_csv(raw_csv)
        .with_row_index("review_id")
        .with_columns(
            pl.col("review")
            .str.replace_all(r"(?i)<br\s*/?>", " ")
            .str.replace_all(r"\s+", " ")
            .str.strip_chars()
            .alias("review_clean"),
            pl.col("sentiment").str.strip_chars().str.to_lowercase().alias("sentiment"),
        )
        .with_columns(
            pl.when(pl.col("sentiment") == "positive")
            .then(1)
            .otherwise(0)
            .cast(pl.Int64)
            .alias("label"),
            pl.col("review_clean").str.len_chars().cast(pl.Int64).alias("char_len"),
            pl.col("review_clean")
            .str.split(" ")
            .list.len()
            .cast(pl.Int64)
            .alias("word_count"),
            pl.when((pl.col("review_id") % 5) == 0)
            .then(pl.lit("val"))
            .otherwise(pl.lit("train"))
            .alias("split"),
        )
        .select(EXPECTED_COLUMNS)
    )

    df = lf.collect()
    assert df.columns == EXPECTED_COLUMNS, f"Unexpected schema: {df.columns}"
    assert df.height >= 5, f"Expected at least 5 rows, got {df.height}"
    assert df.filter(pl.col("split") == "val").height >= 1, "Expected >= 1 val row"
    assert df.filter(pl.col("split") == "train").height >= 1, "Expected >= 1 train row"

    df.write_parquet(staged_parquet)
    return df


def promote_atomically(staged_parquet: Path, output_parquet: Path) -> None:
    """Copy staged Parquet to a temp file in the target dir, then os.replace."""
    tmp_target = output_parquet.with_suffix(".parquet.tmp")
    shutil.copy2(staged_parquet, tmp_target)
    os.replace(tmp_target, output_parquet)


def verify_dask_roundtrip(output_parquet: Path) -> None:
    """Read promoted Parquet with Dask DataFrame and run grouped aggregations."""
    ddf = dd.read_parquet(output_parquet)
    assert list(ddf.columns) == EXPECTED_COLUMNS, f"Dask schema mismatch: {list(ddf.columns)}"

    summary = (
        ddf.groupby(["split", "sentiment"])
        .agg({"review_id": "count", "word_count": "mean", "char_len": "mean"})
        .compute()
    )
    assert len(summary) >= 2, "Expected grouped summary across splits/sentiments"
    print("Dask aggregation summary:")
    print(summary.to_string())


def main() -> None:
    raw_csv, scratch_root, output_parquet = resolve_paths()
    staged_parquet = scratch_root / "imdb_clean_staged.parquet"

    print(f"Raw CSV       : {raw_csv}")
    print(f"Scratch stage : {staged_parquet}")
    print(f"Target output : {output_parquet}")

    df = run_polars_etl(raw_csv, staged_parquet)
    promote_atomically(staged_parquet, output_parquet)
    verify_dask_roundtrip(output_parquet)
    print(f"ETL complete: {df.height} rows promoted to {output_parquet}")


if __name__ == "__main__":
    main()
