"""The .env file as a JSON file for Azure App Settings (az ... appsettings set).

Usage::

    python tools/env_to_appsettings.py                    # .env → a JSON file outside the repo
    python tools/env_to_appsettings.py --env other.env --out C:/temp/settings.json

Then, with your own Azure login::

    az functionapp config appsettings set -g <resource-group> -n mdm-pipeline-api --settings @<the JSON file>

The JSON holds secrets: it is written outside the repo (the system temp folder
unless ``--out``), and only key names are printed, never values. Keys that
must not go to Azure are left out and listed with the reason: Azure's own
settings (AzureWebJobs*, FUNCTIONS_*, WEBSITE_*), local-only switches (ENV,
MOCK_EXTERNAL_CALLS), corporate-network settings (proxies, SSL_CERT_FILE,
REQUESTS_CA_BUNDLE) and values that are a local Windows path or localhost.
``--include KEY`` keeps a key that would be left out.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

#: Key → why it stays local.
SKIP_KEYS = {
    "ENV": "local-only switch",
    "MOCK_EXTERNAL_CALLS": "local-only switch",
    "SSL_CERT_FILE": "corporate network only",
    "REQUESTS_CA_BUNDLE": "corporate network only",
    "CURL_CA_BUNDLE": "corporate network only",
    "HTTP_PROXY": "corporate network only",
    "HTTPS_PROXY": "corporate network only",
    "NO_PROXY": "corporate network only",
}
SKIP_PREFIXES = {
    "AzureWebJobs": "set by Azure",
    "FUNCTIONS_": "set by Azure",
    "WEBSITE_": "set by Azure",
}
_WINDOWS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_LOCALHOST_RE = re.compile(r"localhost|127\.0\.0\.1|UseDevelopmentStorage", re.IGNORECASE)


def why_skipped(key: str, value: str) -> str | None:
    """Why *key* stays local, None to send it to Azure."""
    if key.upper() in SKIP_KEYS:
        return SKIP_KEYS[key.upper()]
    for prefix, why in SKIP_PREFIXES.items():
        if key.upper().startswith(prefix.upper()):
            return why
    if _WINDOWS_PATH_RE.match(value or ""):
        return "a local Windows path"
    if _LOCALHOST_RE.search(value or ""):
        return "points to this machine"
    return None


def split(
    values: dict[str, str | None], include: set[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """``(sent, skipped)``: the settings for Azure, and key → reason for the rest.
    A key with no value is skipped."""
    sent, skipped = {}, {}
    for key, value in values.items():
        if value is None or value == "":
            skipped[key] = "no value"
            continue
        why = None if key in include else why_skipped(key, value)
        if why:
            skipped[key] = why
        else:
            sent[key] = value
    return sent, skipped


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--env", default=str(_ROOT / ".env"))
    ap.add_argument("--out", default=None, help="The JSON file (default: the system temp folder).")
    ap.add_argument(
        "--include", action="append", default=[], help="Send this key even if it would be left out."
    )
    args = ap.parse_args()

    from dotenv import dotenv_values

    env = Path(args.env)
    if not env.is_file():
        raise SystemExit(f"No such file: {env}")
    sent, skipped = split(dotenv_values(env), set(args.include))
    out = (
        Path(args.out)
        if args.out
        else Path(tempfile.gettempdir()) / f"appsettings_{date.today():%Y%m%d}.json"
    )
    if _ROOT in out.resolve().parents:
        raise SystemExit(
            f"{out} is inside the repo; the file holds secrets. Choose a path outside it."
        )
    out.write_text(
        json.dumps(
            [{"name": k, "value": v, "slotSetting": False} for k, v in sent.items()], indent=1
        ),
        encoding="utf-8",
    )

    print(f"Sent to Azure ({len(sent)} keys, values not shown):")
    for key in sent:
        print(f"  {key}")
    print(f"Left out ({len(skipped)} keys):")
    for key, why in skipped.items():
        print(f"  {key}: {why}")
    print(f"\nWrote {out}  (holds secrets: delete it after the upload)")
    print(
        f'Next: az functionapp config appsettings set -g <resource-group> -n mdm-pipeline-api --settings "@{out}"'
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
