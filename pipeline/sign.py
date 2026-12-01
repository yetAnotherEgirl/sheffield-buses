#!/usr/bin/env python3
"""Sign the timetable database so the app can verify it came from this repo.

    python sign.py keygen
        Prints a new private key (put it in the repo secret DB_SIGNING_KEY)
        and its public key (paste it into the app's timetable_sync.dart).

    DB_SIGNING_KEY=... python sign.py sign sheffield-202612011500.sqlite.gz --meta meta.json --out-dir dist
        Writes <file>.sig (raw 64-byte Ed25519 signature over the file) and
        manifest.json, which is also signed (manifest.json.sig).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from nacl.signing import SigningKey


def keygen() -> None:
    sk = SigningKey.generate()
    print("private (DB_SIGNING_KEY secret):", base64.b64encode(bytes(sk)).decode())
    print("public  (app):                  ", base64.b64encode(bytes(sk.verify_key)).decode())


def sign(path: Path, meta_path: Path | None, out_dir: Path) -> None:
    key_b64 = os.environ.get("DB_SIGNING_KEY")
    if not key_b64:
        sys.exit("DB_SIGNING_KEY is not set")
    sk = SigningKey(base64.b64decode(key_b64))
    out_dir.mkdir(parents=True, exist_ok=True)
    data = path.read_bytes()
    target = out_dir / path.name
    if target.resolve() != path.resolve():
        shutil.copyfile(path, target)
    (out_dir / f"{path.name}.sig").write_bytes(sk.sign(data).signature)
    manifest = {
        "file": path.name,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        **(json.loads(meta_path.read_text()) if meta_path else {}),
    }
    body = json.dumps(manifest, indent=2, sort_keys=True).encode()
    (out_dir / "manifest.json").write_bytes(body)
    (out_dir / "manifest.json.sig").write_bytes(sk.sign(body).signature)
    print(json.dumps(manifest, indent=2, sort_keys=True))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("keygen")
    s = sub.add_parser("sign")
    s.add_argument("file", type=Path)
    s.add_argument("--meta", type=Path, help="JSON file merged into the manifest")
    s.add_argument("--out-dir", type=Path, default=Path("dist"))
    a = p.parse_args()
    if a.cmd == "keygen":
        keygen()
    else:
        sign(a.file, a.meta, a.out_dir)


if __name__ == "__main__":
    main()
