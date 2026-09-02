#!/usr/bin/env python3
"""Per-layer uncompressed vs gzip size of a local image.

    python3 docker/layer-sizes.py impostarr:latest

`docker images` reports uncompressed bytes. A registry stores each layer
gzipped and a pull transfers that, so this is the number that matters for
"how much does a source edit re-push". Saves the image to a temp dir
(needs the image's uncompressed size in free space), gzips each layer at
level 6, and prints both against the history line that created it.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tarfile
import tempfile


class _Counter:
    n = 0

    def write(self, b: bytes) -> None:
        self.n += len(b)


def _load_json(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def _gzip_size(path: str) -> int:
    counter = _Counter()
    with open(path, "rb") as f, gzip.GzipFile(fileobj=counter, mode="wb", compresslevel=6) as z:
        while chunk := f.read(1 << 20):
            z.write(chunk)
    return counter.n


def main(image: str) -> None:
    with tempfile.TemporaryDirectory() as d:
        tar_path = os.path.join(d, "img.tar")
        subprocess.run(["docker", "save", image, "-o", tar_path], check=True)
        with tarfile.open(tar_path) as t:
            t.extractall(d, filter="data")

        def blob(digest: str) -> str:
            return os.path.join(d, "blobs", "sha256", digest.split(":")[1])

        index = _load_json(os.path.join(d, "index.json"))
        manifest = _load_json(blob(index["manifests"][0]["digest"]))
        if manifest.get("manifests"):  # nested index (multi-platform save)
            manifest = _load_json(blob(manifest["manifests"][0]["digest"]))
        config = _load_json(blob(manifest["config"]["digest"]))
        history = [h for h in config["history"] if not h.get("empty_layer")]
        layers = [blob(layer["digest"]) for layer in manifest["layers"]]

        total_u = total_c = 0
        print(f"{'uncompressed':>12} {'gzip':>10} {'ratio':>6}  created by")
        for h, path in zip(history, layers):
            u = os.path.getsize(path)
            c = _gzip_size(path)
            total_u += u
            total_c += c
            created_by = h.get("created_by", "").replace("/bin/sh -c ", "")
            print(f"{u / 1e6:10.1f}MB {c / 1e6:8.1f}MB {c / u if u else 0:6.2f}  {created_by[:70]}")
        print(
            f"{total_u / 1e6:10.1f}MB {total_c / 1e6:8.1f}MB {total_c / total_u:6.2f}"
            f"  TOTAL ({len(layers)} layers)"
        )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
