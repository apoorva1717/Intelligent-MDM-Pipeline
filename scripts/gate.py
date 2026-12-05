"""The golden gate: replay the two baseline runs offline and diff the results.

A refactor must leave both outputs exactly as recorded::

    python scripts/gate.py

* Enrichment — the tricky-100 workbook through ``scripts/run_batch.py``,
  frozen, against the recordings in ``tests/fixtures``.
* Dedup — the enriched stress-200 workbook through ``scripts/run_dedup.py``,
  replay only, against ``tests/fixtures/dedup_golden``.
* Deterministic — the issue audit, consolidation and scoring through
  ``scripts/run_deterministic.py``. No model or web call, so no recordings:
  its inputs include the enriched tricky-100 and the deduplicated stress-200,
  committed in ``tests/golden/deterministic``.

The inputs and the expected results are in ``tests/golden``. The recordings
are not committed: the gate runs on a machine that has them.

It fails (exit 1) when a result differs from ``expected.json``, when a
recording is missing (a refactor sends the same requests, so a miss means a
prompt or a request changed), or when anything reached the network. No model
or web call is made and no secret is needed.

A deliberate behaviour change re-records the baseline, with live calls for
whatever is not yet recorded, and commits the new files with the change::

    python scripts/gate.py --record

The settings the baseline was recorded under are in ``tests/golden/gate.env``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "golden"
#: The local recordings (git-ignored). Enrichment reads every namespace under
#: the evidence cache; dedup has its own folder of model answers.
EVIDENCE_CACHE = ROOT / "tests" / "fixtures"
DEDUP_CACHE = EVIDENCE_CACHE / "dedup_golden"

#: Stamped with the time of the run, so never equal between two runs.
VOLATILE_KEYS = {"retrieved_at"}

#: Batch-summary counters that must be zero in a frozen enrichment run.
MUST_BE_ZERO = (
    "evidence_frozen_misses",
    "evidence_network_calls",
    "sol_live_calls",
    "sol_calls_failed",
)

MAX_SHOWN = 15


def _gate_env(record: bool) -> dict[str, str]:
    env = dict(os.environ)
    for line in (GOLDEN / "gate.env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    # A failed Wikidata lookup is recorded too, so the replay has no miss.
    env["WIKIDATA_RECORD_UNAVAILABLE"] = "true" if record else "false"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(script: str, args: list[str], env: dict[str, str]) -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
        raise SystemExit(f"{script} failed (exit {proc.returncode}):\n{tail}")


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _flatten(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flatten(item, f"{path}[{index}]")
    else:
        yield path, value


def _diff(expected, actual) -> list[str]:
    a, b = dict(_flatten(_strip(expected))), dict(_flatten(_strip(actual)))
    return [
        f"{key}: expected {a.get(key, '<absent>')!r}, got {b.get(key, '<absent>')!r}"
        for key in sorted(set(a) | set(b))
        if a.get(key, "<absent>") != b.get(key, "<absent>")
    ]


def _report(name: str, problems: list[str]) -> bool:
    if not problems:
        print(f"PASS  {name}")
        return True
    print(f"FAIL  {name}: {len(problems)} difference(s)")
    for line in problems[:MAX_SHOWN]:
        print(f"      {line[:300]}")
    if len(problems) > MAX_SHOWN:
        print(f"      ... and {len(problems) - MAX_SHOWN} more")
    return False


def _enrichment(tmp: Path, env: dict[str, str], *, frozen: bool) -> dict:
    out = tmp / "enrichment.json"
    args = [
        str(GOLDEN / "enrichment" / "tricky_100_pre.xlsx"),
        "--cache-dir",
        str(EVIDENCE_CACHE),
        "--out",
        str(tmp / "enrichment.xlsx"),
        "--json",
        str(out),
        "--trace-out",
        str(tmp / "enrichment_trace.jsonl"),
    ]
    if frozen:
        args.append("--frozen")
    else:
        # The Sol deployment rate-limits above one call at a time.
        args += ["--concurrency", "1"]
    _run("run_batch.py", args, env)
    return json.loads(out.read_text(encoding="utf-8"))


def _dedup(tmp: Path, env: dict[str, str], *, replay: bool) -> dict:
    out = tmp / "dedup.json"
    args = [
        str(GOLDEN / "dedup" / "stress_200_enriched.xlsx"),
        "--cache-dir",
        str(DEDUP_CACHE),
        "--out",
        str(tmp / "dedup.xlsx"),
        "--json",
        str(out),
    ]
    if replay:
        args.append("--replay")
    _run("run_dedup.py", args, env)
    return json.loads(out.read_text(encoding="utf-8"))


def _deterministic(tmp: Path, env: dict[str, str]) -> dict:
    out = tmp / "deterministic.json"
    _run("run_deterministic.py", ["--json", str(out)], env)
    return json.loads(out.read_text(encoding="utf-8"))


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--record",
        action="store_true",
        help="Re-record the baseline (live calls for anything not "
        "yet recorded), then check that it replays.",
    )
    ap.add_argument(
        "--only", choices=("enrichment", "dedup", "deterministic"), help="Run one of the sets."
    )
    args = ap.parse_args()

    enrichment_expected = GOLDEN / "enrichment" / "expected.json"
    dedup_expected = GOLDEN / "dedup" / "expected.json"
    deterministic_dir = GOLDEN / "deterministic"
    deterministic_expected = deterministic_dir / "expected.json"
    runs = {args.only} if args.only else {"enrichment", "dedup", "deterministic"}
    ok = True

    with tempfile.TemporaryDirectory(prefix="gate_") as tmp_name:
        tmp = Path(tmp_name)

        if args.record:
            env = _gate_env(record=True)
            if "enrichment" in runs:
                _enrichment(tmp, env, frozen=False)
                _write(enrichment_expected, _enrichment(tmp, env, frozen=True))
                print(f"recorded {enrichment_expected.relative_to(ROOT)}")
                # The deterministic set audits this run's enriched output.
                shutil.copyfile(
                    tmp / "enrichment.xlsx", deterministic_dir / "tricky_100_enriched.xlsx"
                )
            if "dedup" in runs:
                _dedup(tmp, env, replay=False)
                _write(dedup_expected, _dedup(tmp, env, replay=True))
                print(f"recorded {dedup_expected.relative_to(ROOT)}")
                # ...and consolidates and scores this run's dedup output.
                shutil.copyfile(tmp / "dedup.xlsx", deterministic_dir / "stress_200_dedup.xlsx")
            if "deterministic" in runs or "enrichment" in runs or "dedup" in runs:
                _write(deterministic_expected, _deterministic(tmp, env))
                print(f"recorded {deterministic_expected.relative_to(ROOT)}")

        env = _gate_env(record=False)

        if "enrichment" in runs:
            actual = _enrichment(tmp, env, frozen=True)
            expected = json.loads(enrichment_expected.read_text(encoding="utf-8"))
            problems = [
                f"summary.{key} is {actual['summary'].get(key)!r}, must be 0"
                for key in MUST_BE_ZERO
                if actual["summary"].get(key)
            ]
            problems += _diff(expected["results"], actual["results"])
            ok &= _report(f"enrichment  tricky-100, {len(actual['results'])} records", problems)

        if "dedup" in runs:
            actual = _dedup(tmp, env, replay=True)
            expected = json.loads(dedup_expected.read_text(encoding="utf-8"))
            ok &= _report(
                f"dedup       stress 200, {len(actual.get('rows', []))} rows",
                _diff(expected, actual),
            )

        if "deterministic" in runs:
            actual = _deterministic(tmp, env)
            expected = json.loads(deterministic_expected.read_text(encoding="utf-8"))
            ok &= _report("issues, consolidation, scoring (deterministic)", _diff(expected, actual))

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
