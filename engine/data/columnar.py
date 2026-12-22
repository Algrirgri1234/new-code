"""Finished days go from JSON lines to Parquet (columnar, zstd): about 5-10x smaller than gzip'd JSON for order
books, and research tools can read one column (say, the best bid) without parsing the rest.

Today's files stay plain JSON lines: appending one line is crash-safe, a Parquet file isn't until it's closed.
The conversion only deletes the JSON file after the Parquet file has been written, re-opened and its row count
checked against the number of good lines; if pyarrow isn't installed, days are gzip'd as before.

Run by the recorder in the background at low priority:  nice -n 15 python -m engine.data.columnar <file.jsonl>
"""
from __future__ import annotations

import json
import os
import sys
from typing import Iterator, List

BATCH = 50_000


def available() -> bool:
    try:
        import pyarrow  # noqa: F401
        import pyarrow.parquet  # noqa: F401
        return True
    except Exception:
        return False


def _good_lines(path: str) -> Iterator[dict]:
    with open(path) as f:
        for line in f:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue                          # torn line after a crash


def convert(path: str) -> int:
    """path.jsonl -> path.parquet. Returns the number of rows. Leaves no half-written file behind."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    out = path[:-len(".jsonl")] + ".parquet"
    tmp = out + ".tmp"
    writer, schema, rows = None, None, 0
    batch: List[dict] = []

    def flush():
        nonlocal writer, schema
        if not batch:
            return
        table = pa.Table.from_pylist(batch, schema=schema)
        if writer is None:
            schema = table.schema
            writer = pq.ParquetWriter(tmp, schema, compression="zstd")
        writer.write_table(table)
        batch.clear()

    try:
        for rec in _good_lines(path):
            batch.append(rec)
            rows += 1
            if len(batch) >= BATCH:
                flush()
        flush()
    finally:
        if writer is not None:
            writer.close()
    if rows == 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        os.remove(path)
        return 0
    if pq.ParquetFile(tmp).metadata.num_rows != rows:
        os.remove(tmp)
        raise RuntimeError(f"{path}: row count mismatch, kept the JSON file")
    os.replace(tmp, out)
    os.remove(path)
    return rows


def read(path: str) -> Iterator[dict]:
    """Rows of a Parquet file as dicts, a batch at a time (memory stays small)."""
    import pyarrow.parquet as pq
    f = pq.ParquetFile(path)
    for b in f.iter_batches(batch_size=BATCH):
        yield from b.to_pylist()


if __name__ == "__main__":
    for p in sys.argv[1:]:
        try:
            print(p, convert(p), flush=True)
        except Exception as e:                    # keep going with the other files; the JSON one is untouched
            print(p, "failed:", e, flush=True)
