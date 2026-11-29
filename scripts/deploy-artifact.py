#!/usr/bin/env python3
"""Download the original CI artifact privately, then verify its release checksum."""
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile

MAX_ARCHIVE_BYTES = 512 * 1024 * 1024


def archive_limit(expected):
    # PPT ships reviewed font/resource packages for the Bun render worker.
    return 2 * 1024**3 if expected.get("repository") == "FastR-D/FastPPT" else MAX_ARCHIVE_BYTES


class ArtifactFailure(RuntimeError):
    pass


def unpack(archive, destination, expected):
    with zipfile.ZipFile(archive) as package:
        files = package.infolist()
        if len(files) != 2 or {file.filename for file in files} != {"release.tar.gz", "manifest.json"}:
            raise ArtifactFailure("invalid_archive")
        if package.getinfo("manifest.json").file_size > 65536 or package.getinfo("release.tar.gz").file_size > archive_limit(expected):
            raise ArtifactFailure("invalid_archive")
        manifest = json.loads(package.read("manifest.json"))
        if any(manifest.get(key) != expected[key] for key in ("repository", "sha", "archive_sha256")):
            raise ArtifactFailure("checksum_mismatch")
        partial = destination / ".release.tar.gz.part"
        try:
            digest = hashlib.sha256()
            with package.open("release.tar.gz") as source, partial.open("xb") as output:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    output.write(chunk)
            if digest.hexdigest() != expected["archive_sha256"]:
                raise ArtifactFailure("checksum_mismatch")
            os.replace(partial, destination / "release.tar.gz")
        finally:
            partial.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    destination = Path(sys.argv[1]).resolve()
    expected = json.loads((destination / "request.json").read_text())
    url = json.load(sys.stdin)["url"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or not (parsed.hostname or "").endswith((".blob.core.windows.net", ".actions.githubusercontent.com")):
        raise ArtifactFailure("invalid_download_origin")
    limit = archive_limit(expected)
    with tempfile.TemporaryFile() as archive:
        total = 0
        expected_size = None
        last_error = "network_failed"
        for attempt in range(6):
            headers = {}
            if total > 0:
                headers["Range"] = f"bytes={total}-"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as response:
                    status = getattr(response, "status", 200)
                    if total > 0 and status == 200:
                        # Server ignored Range header; restart from byte 0.
                        archive.seek(0)
                        archive.truncate(0)
                        total = 0
                    if expected_size is None:
                        cl = response.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            expected_size = total + int(cl)
                            if expected_size > limit:
                                raise ArtifactFailure("invalid_archive")
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > limit:
                            raise ArtifactFailure("invalid_archive")
                        archive.write(chunk)
                if expected_size is None or total >= expected_size:
                    break
                last_error = "network_failed"
            except ArtifactFailure:
                raise
            except (TimeoutError, socket.timeout):
                last_error = "timeout"
            except OSError:
                last_error = "network_failed"
            if attempt == 5:
                raise ArtifactFailure(last_error) from None
            time.sleep(min(2 * (attempt + 1), 10))
        archive.seek(0)
        unpack(archive, destination, expected)


if __name__ == "__main__":
    try:
        main()
    except ArtifactFailure as error:
        raise SystemExit(f"artifact_download: {error}")
    except Exception:
        raise SystemExit("artifact_download: invalid_archive")
