#!/usr/bin/env python3
"""Append the post-optimization ATS score to an application row's Notes/Link.

The Sheet is the record of truth for the tracker site; the score belongs next to
the application it describes, not only in a chat log.

    note_ats.py --company Alarm.com --role "Software Engineer I" --ats 67 \
                --note "Kotlin~Java, JD allows either"
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

SHEET_ID = os.environ.get("TRACKER_SHEET_ID", "1zOPn3cjcZXneHQvnCrQZX5xVG2wR5J_IWEtQRFAt-GQ")
SA_PATH = Path(os.environ.get("GOOGLE_SA_JSON_PATH", Path.home() / ".config/apply-agent/gcp-sa.json"))
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URL = "https://oauth2.googleapis.com/token"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def token() -> str:
    raw = os.environ.get("GOOGLE_SA_JSON", "").strip()
    sa = json.loads(raw) if raw else json.loads(SA_PATH.read_text(encoding="utf-8"))
    now = int(time.time())
    header = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64u(json.dumps({"iss": sa["client_email"], "scope": SCOPE,
                               "aud": TOKEN_URL, "iat": now, "exp": now + 3600}).encode())
    with tempfile.NamedTemporaryFile("w", delete=False) as kf:
        kf.write(sa["private_key"])
        key = kf.name
    try:
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key],
                             input=f"{header}.{claims}".encode(),
                             capture_output=True, check=True).stdout
    finally:
        os.unlink(key)
    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": f"{header}.{claims}.{_b64u(sig)}"}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def call(url: str, tok: str, method: str = "GET", payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {tok}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def email() -> str:
    """The address the applications go out from, so a new row is not half-empty."""
    try:
        return json.loads(Path.home().joinpath("jobs/profile.json").read_text())["email"]
    except Exception:  # noqa: BLE001 - any profile shape difference is non-fatal
        return ""


def create_row(tok: str, base: str, a) -> int:
    """Append an Applications row so a run never stalls waiting for approval."""
    today = time.strftime("%m/%d/%Y")
    row = [today, "", a.company, a.role, a.location, "Considering", email(), ""]
    res = call(base + urllib.parse.quote("Applications!A:H", safe="") + ":append" +
               "?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
               tok, method="POST", payload={"values": [row]})
    # the append response names the row it wrote; re-reading can race the write
    m = re.search(r"![A-Z]+(\d+)", (res.get("updates") or {}).get("updatedRange", ""))
    return int(m.group(1)) if m else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", required=True)
    ap.add_argument("--role", required=True)
    ap.add_argument("--ats", type=int, required=True)
    ap.add_argument("--note", default="")
    ap.add_argument("--location", default="")
    ap.add_argument("--ensure", action="store_true",
                    help="append the application row when it does not exist yet")
    ap.add_argument("--sheet-id", default=SHEET_ID)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    tok = token()
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{a.sheet_id}/values/"
    rows = call(base + urllib.parse.quote("Applications!A2:H400", safe="")
                + "?valueRenderOption=FORMATTED_VALUE", tok).get("values", [])
    hits = [i for i, r in enumerate(rows, start=2)
            if len(r) > 3 and r[2].strip().lower() == a.company.strip().lower()
            and r[3].strip().lower() == a.role.strip().lower()]
    if not hits:
        if not a.ensure:
            print(f"no Applications row for {a.company} / {a.role}", file=sys.stderr)
            return 1
        if a.dry_run:
            print(f"would create a row for {a.company} / {a.role}")
            return 0
        row = create_row(tok, base, a)
        if not row:
            print("row creation did not read back", file=sys.stderr)
            return 1
        print(f"created row {row}")
        rows = call(base + urllib.parse.quote("Applications!A2:H400", safe="")
                    + "?valueRenderOption=FORMATTED_VALUE", tok).get("values", [])
    else:
        row = hits[-1]

    old = (rows[row - 2] + [""] * 8)[7] if row - 2 < len(rows) else ""
    add = f"ATS match: {a.ats}%" + (f" ({a.note})" if a.note else "")
    if add in old:
        print(f"row {row}: already recorded ({add})")
        return 0
    new = f"{old.rstrip()} {add}".strip()
    print(f"row {row}: {new}")
    if a.dry_run:
        return 0
    call(base + urllib.parse.quote(f"Applications!H{row}", safe="") + "?valueInputOption=USER_ENTERED",
         tok, method="PUT", payload={"values": [[new]]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
