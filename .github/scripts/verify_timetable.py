#!/usr/bin/env python3
"""Check a timetable manifest pair and the file it names, exactly as the app does.

    python verify_timetable.py DIR [--manifest-name manifest.json] [--file-only]

DIR holds manifest.json and manifest.json.sig (or the names given), plus the
file the manifest names and its .sig, unless --manifest-only. The checks match
app/lib/data/timetable_sync.dart: the Ed25519 signature of the manifest, the
file's size and SHA-256 against the manifest, the file's own signature, and
that it gunzips to an SQLite database. The public key is read from
app/lib/config.dart (timetablePublicKeyB64), so a DB_SIGNING_KEY secret that
does not match the app is caught before anything is published.

Prints the manifest's "file" on success; exits 1 with a reason otherwise.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

CONFIG = Path(__file__).resolve().parents[2] / "app" / "lib" / "config.dart"


def public_key(config: Path) -> VerifyKey:
    m = re.search(r"timetablePublicKeyB64\s*=\s*'([A-Za-z0-9+/=]+)'", config.read_text())
    if not m:
        sys.exit(f"no timetablePublicKeyB64 in {config}")
    return VerifyKey(base64.b64decode(m.group(1)))


def check(d: Path, key: VerifyKey, manifest_name: str, manifest_only: bool) -> str:
    body = (d / manifest_name).read_bytes()
    try:
        key.verify(body, (d / f"{manifest_name}.sig").read_bytes())
    except (BadSignatureError, ValueError) as e:
        raise ValueError(f"{manifest_name}: signature does not verify ({e})")
    manifest = json.loads(body)
    name = manifest.get("file")
    if not isinstance(name, str) or not name or "/" in name or ".." in name:
        raise ValueError(f"{manifest_name}: unexpected file name {name!r}")
    if manifest_only:
        return name
    data = (d / name).read_bytes()
    if len(data) != manifest.get("size"):
        raise ValueError(f"{name}: {len(data)} bytes, manifest says {manifest.get('size')}")
    if hashlib.sha256(data).hexdigest() != manifest.get("sha256"):
        raise ValueError(f"{name}: SHA-256 does not match the manifest")
    try:
        key.verify(data, (d / f"{name}.sig").read_bytes())
    except (BadSignatureError, ValueError) as e:
        raise ValueError(f"{name}: signature does not verify ({e})")
    try:
        head = gzip.decompress(data)[:16]
    except (OSError, EOFError) as e:
        raise ValueError(f"{name}: not a gzip file ({e})")
    if not head.startswith(b"SQLite format 3"):
        raise ValueError(f"{name}: not an SQLite database")
    return name


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("dir", type=Path)
    p.add_argument("--manifest-name", default="manifest.json")
    p.add_argument("--manifest-only", action="store_true", help="check only the manifest's signature")
    p.add_argument("--config", type=Path, default=CONFIG, help="Dart file holding timetablePublicKeyB64")
    a = p.parse_args()
    try:
        print(check(a.dir, public_key(a.config), a.manifest_name, a.manifest_only))
    except (ValueError, OSError) as e:
        print(f"verify_timetable: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
