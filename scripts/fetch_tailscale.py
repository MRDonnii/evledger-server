#!/usr/bin/env python3
"""Download the official Tailscale static binaries for the image (build time only).

Pinned version, SHA-256 checked against the values below (taken from
https://pkgs.tailscale.com/stable/<file>.sha256). To update: change VERSION and
both checksums together.

Usage: fetch_tailscale.py <arch> <dest-dir>   arch: amd64 | arm64 (aarch64 ok)
"""
from __future__ import annotations

import hashlib
import io
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "1.106.4"
SHA256 = {
    "amd64": "b2ed0c7b6109669d690ceef57e9112a0fc24f45c5cafacdc2ae999a91d1050f1",
    "arm64": "60f9338104b1fef6cb1a9bfc2343ada46af245f31ec725851df267b8fa4d987d",
}
ALIASES = {"x86_64": "amd64", "aarch64": "arm64", "arm64/v8": "arm64"}


def main() -> int:
    arch = ALIASES.get(sys.argv[1], sys.argv[1])
    dest = Path(sys.argv[2])
    if arch not in SHA256:
        print(f"Tailscale: unsupported arch {arch!r}", file=sys.stderr)
        return 2
    name = f"tailscale_{VERSION}_{arch}.tgz"
    data = urllib.request.urlopen(f"https://pkgs.tailscale.com/stable/{name}", timeout=120).read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != SHA256[arch]:
        print(f"Tailscale: checksum mismatch for {name}: {digest}", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for binary in ("tailscale", "tailscaled"):
            member = tf.getmember(f"tailscale_{VERSION}_{arch}/{binary}")
            src = tf.extractfile(member)
            assert src is not None
            out = dest / binary
            out.write_bytes(src.read())
            out.chmod(0o755)
    print(f"Tailscale {VERSION} ({arch}) OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
