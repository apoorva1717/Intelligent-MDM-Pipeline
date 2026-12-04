"""Run an XLSX through dedup clustering, offline.

Does exactly what ``POST /api/dedup/file`` does (the same ``_parse_xlsx`` /
``_rows_to_dedup_rows`` / ``_build_dedup_xlsx`` helpers, the same
``cluster_blocks``) without standing up the API, so a dedup run can be
recorded once and replayed from the command line. The counterpart of
``scripts/run_batch.py`` for enrichment.

Usage::

    # record: a model call is made for every question not yet recorded
    python scripts/run_dedup.py in.xlsx --out out.xlsx --json out.json \
        --cache-dir logs/baseline/dedup_cache

    # replay: no model call; an unrecorded question stops the run
    python scripts/run_dedup.py in.xlsx --out out.xlsx --json out.json \
        --cache-dir logs/baseline/dedup_cache --replay
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("input", help="Input XLSX (the /enrich/file output columns).")
    ap.add_argument("--out", required=True, help="Output dedup XLSX.")
    ap.add_argument("--json", dest="json_out", help="Dump the full response as JSON.")
    ap.add_argument("--cache-dir", default=None,
                    help="Record/replay directory (DEDUP_FIXTURE_CACHE_DIR).")
    ap.add_argument("--replay", action="store_true",
                    help="Replay only: an unrecorded model call fails the run.")
    args = ap.parse_args()

    if args.replay and not args.cache_dir:
        ap.error("--replay needs --cache-dir")
    # Set before the app modules read their settings.
    if args.cache_dir:
        os.environ["DEDUP_FIXTURE_CACHE_DIR"] = args.cache_dir
        os.environ["DEDUP_FIXTURE_CACHE_MODE"] = "replay" if args.replay else "record"

    from api.routes import (
        _build_dedup_xlsx,
        _dedup_run_metadata,
        _get_dedup_llm,
        _parse_xlsx,
        _rows_to_dedup_rows,
    )
    from config import get_settings
    from dedup.adjudicator import cluster_blocks

    contents = Path(args.input).read_bytes()
    headers, row_dicts = _parse_xlsx(contents)
    rows = _rows_to_dedup_rows(row_dicts)
    settings = get_settings()
    llm = _get_dedup_llm(settings)

    async def _run():
        try:
            return await cluster_blocks(rows, llm, settings=settings)
        finally:
            aclose = getattr(llm, "aclose", None)
            if callable(aclose):
                await aclose()

    response = asyncio.run(_run())

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(
        _build_dedup_xlsx(headers, row_dicts, rows, response, source_contents=contents)
    )
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(response.model_dump(mode="json"), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    print(f"{len(rows)} rows -> {out}")
    if hasattr(llm, "hits"):
        print(f"cache: {llm.hits} hits, {llm.misses} misses")
    for key, value in _dedup_run_metadata(response):
        print(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
