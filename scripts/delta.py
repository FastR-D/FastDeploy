#!/usr/bin/env python3
"""Content-addressed release transport. Standard library only.

Blobs are normalized to 0644. Never chmod a release hardlink: other modes use
copies, with private reference links keeping those blobs alive during GC.
"""
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time

SCHEMA = "fastdeploy.delta.v1"
MAX_ENTRIES = 200000
MAX_MANIFEST_BYTES = 64 * 1024**2
DEFAULT_ROOTS = ["server", "dist", "node_modules", "package.json", "package-lock.json"]


def valid_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid blob hash")
    return value


def safe_path(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("unsafe archive path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("unsafe archive path")
    if any(part in {".git", ".ssh", ".fastdeploy"} or part == ".env"
           or part.startswith(".env.") for part in path.parts):
        raise ValueError("archive contains private configuration")
    return path


def sha256_file(path):
    # Do not follow a blob/file symlink, including when checking a cache hit.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("blob is not a regular file")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_manifest(manifest, allowed_roots=None, max_expanded_bytes=8 * 1024**3):
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise ValueError("invalid delta schema")
    valid_hash(manifest.get("archive_sha256"))
    entries = manifest.get("entries")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError("too many archive entries")
    paths, total, sizes = {}, 0, {}
    for entry in entries:
        path = safe_path(entry["path"])
        if str(path) != entry["path"] or path in paths:
            raise ValueError("duplicate or noncanonical archive path")
        if allowed_roots is not None and path.parts[0] not in allowed_roots:
            raise ValueError("file outside application artifact allowlist")
        kind = entry["type"]
        if kind not in {"file", "dir", "symlink"}:
            raise ValueError("unsupported file type")
        if kind != "symlink":
            mode = entry["mode"]
            if type(mode) is not int or not 0 <= mode <= 0o777:
                raise ValueError("invalid file mode")
        if kind == "file":
            digest, size = valid_hash(entry["sha256"]), entry["size"]
            if type(size) is not int or size < 0 or sizes.get(digest, size) != size:
                raise ValueError("invalid file size")
            sizes[digest] = size
            total += size
        paths[path] = entry
    if total > max_expanded_bytes:
        raise ValueError("archive exceeds expanded size limit")
    for path, entry in paths.items():
        if any(parent in paths and paths[parent]["type"] != "dir" for parent in path.parents):
            raise ValueError("archive entry beneath a non-directory")
        if entry["type"] == "symlink":
            link = entry["linkname"]
            if not isinstance(link, str) or not link or "\0" in link or PurePosixPath(link).is_absolute():
                raise ValueError("unsafe symlink target")
            # Resolve link chains lexically before creating any filesystem links.
            pending = list(path.parent.parts) + list(PurePosixPath(link).parts)
            resolved, visited = [], {path}
            while pending:
                part = pending.pop(0)
                if part == "..":
                    if not resolved:
                        raise ValueError("symlink escapes release")
                    resolved.pop()
                    continue
                resolved.append(part)
                target = PurePosixPath(*resolved)
                other = paths.get(target)
                if other and other["type"] == "symlink":
                    if target in visited:
                        raise ValueError("symlink cycle")
                    visited.add(target)
                    target_link = other["linkname"]
                    if not isinstance(target_link, str) or not target_link or "\0" in target_link or PurePosixPath(target_link).is_absolute():
                        raise ValueError("unsafe symlink target")
                    resolved.pop()
                    pending = list(PurePosixPath(target_link).parts) + pending
            if not resolved:
                raise ValueError("symlink targets release metadata root")
            safe_path(str(PurePosixPath(*resolved)))
            if allowed_roots is not None and resolved[0] not in allowed_roots:
                raise ValueError("symlink outside application artifact allowlist")
    return manifest


def read_manifest(path, **kwargs):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("delta manifest too large")
    return validate_manifest(json.loads(raw), **kwargs)


def index_archive(archive_path):
    entries = []
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            path = str(safe_path(member.name))
            entry = {"path": path}
            if member.isfile():
                digest = hashlib.sha256()
                with archive.extractfile(member) as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
                entry.update(type="file", mode=member.mode & 0o777, size=member.size, sha256=digest.hexdigest())
            elif member.isdir():
                entry.update(type="dir", mode=member.mode & 0o777)
            elif member.issym():
                entry.update(type="symlink", linkname=member.linkname)
            else:
                raise ValueError("unsupported file type")
            entries.append(entry)
            if len(entries) > MAX_ENTRIES:
                raise ValueError("too many archive entries")
    return validate_manifest({"schema": SCHEMA, "archive_sha256": sha256_file(archive_path),
                              "entries": sorted(entries, key=lambda entry: entry["path"])})


def build_delta_archive(release_archive, manifest, missing_hashes, out_path):
    validate_manifest(manifest)
    missing = {valid_hash(value) for value in missing_hashes}
    files = {entry["path"]: entry for entry in manifest["entries"] if entry["type"] == "file"}
    if not missing <= {entry["sha256"] for entry in files.values()}:
        raise ValueError("unknown requested blob")
    if sha256_file(release_archive) != manifest["archive_sha256"]:
        raise ValueError("archive checksum mismatch")
    with tarfile.open(out_path, "w:gz") as output:
        raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        info = tarfile.TarInfo("delta-manifest.json")
        info.size, info.mode = len(raw), 0o600
        output.addfile(info, io.BytesIO(raw))
        if not missing:
            return
        with tarfile.open(release_archive, "r:gz") as archive:
            for member in archive:
                entry = files.get(str(PurePosixPath(member.name)))
                if not member.isfile() or not entry or entry["sha256"] not in missing:
                    continue
                info = tarfile.TarInfo("blobs/" + entry["sha256"])
                info.size, info.mode = member.size, 0o600
                with archive.extractfile(member) as source:
                    output.addfile(info, source)
                missing.remove(entry["sha256"])
                if not missing:
                    break
        if missing:
            raise ValueError("archive missing required blobs")


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("unsafe blob directory")
    path.chmod(0o700)


@contextmanager
def blob_lock(blob_root):
    private_directory(blob_root)
    fd = os.open(blob_root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def blob_path(blob_root, digest):
    valid_hash(digest)
    prefix = blob_root / digest[:2]
    if prefix.is_symlink():
        raise ValueError("unsafe blob directory")
    return prefix / digest


def valid_blob(path, digest):
    try:
        mode = path.lstat().st_mode
        return stat.S_ISREG(mode) and stat.S_IMODE(mode) in {0o444, 0o644} and sha256_file(path) == digest
    except (OSError, ValueError):
        return False


def store_blob(source, blob_root, digest, *, seed=False):
    """Verify before atomic publication; never change an existing release inode."""
    target = blob_path(blob_root, digest)
    private_directory(target.parent)
    if not stat.S_ISREG(source.lstat().st_mode):
        raise ValueError("blob is not a regular file")
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".incoming-")
    temporary = Path(name)
    os.close(fd)
    try:
        if seed and source.stat().st_mode & 0o777 == 0o644:
            temporary.unlink()
            try:
                os.link(source, temporary)
            except OSError:
                shutil.copyfile(source, temporary)
                temporary.chmod(0o644)
        else:
            shutil.copyfile(source, temporary)
            temporary.chmod(0o644)
        if sha256_file(temporary) != digest:
            raise ValueError("blob checksum mismatch")
        if valid_blob(target, digest):
            return
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def physical_file(root, path):
    target = root.joinpath(*safe_path(path).parts)
    if any(parent.is_symlink() for parent in target.parents if parent != root and root in parent.parents):
        raise ValueError("symlink parent")
    if not stat.S_ISREG(target.lstat().st_mode):
        raise ValueError("not a regular file")
    return target


def seed_current(current, blob_root, wanted):
    if not current.is_dir() or not wanted:
        return
    root = current.resolve()
    manifest_path = root / ".fastdeploy/delta-manifest.json"
    try:
        manifest = read_manifest(manifest_path)
    except (OSError, ValueError, KeyError, TypeError):
        manifest = None
    if manifest is not None:
        candidates = ((entry["path"], entry["sha256"]) for entry in manifest["entries"]
                      if entry["type"] == "file" and entry["sha256"] in wanted)
    else:
        def scan():
            for parent, directories, files in os.walk(root, followlinks=False):
                # pnpm's physical dependency files live in this hidden directory.
                # Keep skipping private metadata and all directory symlinks.
                directories[:] = [name for name in directories if (not name.startswith(".") or name == ".pnpm")
                                  and not (Path(parent) / name).is_symlink()]
                for name in files:
                    yield str((Path(parent) / name).relative_to(root)), None
        candidates = scan()
    for path, digest in candidates:
        try:
            source = physical_file(root, path)
            digest = digest or sha256_file(source)
            if digest in wanted:
                store_blob(source, blob_root, digest, seed=True)
                wanted.remove(digest)
        except (OSError, ValueError):
            continue
        if not wanted:
            break


def missing(request, home=None):
    legacy = request["legacy_app"]
    if not isinstance(legacy, str) or not re.fullmatch(r"[a-z]+", legacy):
        raise ValueError("invalid legacy app")
    hashes = request["hashes"]
    if not isinstance(hashes, list) or len(hashes) > MAX_ENTRIES:
        raise ValueError("invalid hash list")
    hashes = sorted({valid_hash(value) for value in hashes})
    releases = Path(home or Path.home()) / "ci-releases"
    blob_root = releases / ".blobs"
    with blob_lock(blob_root):
        wanted = {digest for digest in hashes if not valid_blob(blob_path(blob_root, digest), digest)}
        seed_current(releases / legacy / "current", blob_root, wanted)
    return {"missing": sorted(wanted), "reused": len(hashes) - len(wanted)}


def _verify_tree(root, manifest):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid prepared release")
    directories = {PurePosixPath(".fastdeploy"), PurePosixPath(".fastdeploy/blob-refs")}
    for entry in manifest["entries"]:
        path = PurePosixPath(entry["path"])
        directories.update(parent for parent in path.parents if parent.parts)
        if entry["type"] == "dir":
            directories.add(path)
    for path in directories:
        if not stat.S_ISDIR((root / path).lstat().st_mode):
            raise ValueError("invalid prepared directory")
    allowed = {str(path) for path in directories} | {entry["path"] for entry in manifest["entries"]}
    allowed.add(".fastdeploy/delta-manifest.json")
    hashes = {entry["sha256"] for entry in manifest["entries"] if entry["type"] == "file"}
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(parent) / name
            relative = str(path.relative_to(root))
            if relative.startswith(".fastdeploy/blob-refs/") and name in hashes and stat.S_ISREG(path.lstat().st_mode):
                continue
            if relative not in allowed:
                raise ValueError("unexpected prepared entry")
    metadata = root / ".fastdeploy/delta-manifest.json"
    if not stat.S_ISREG(metadata.lstat().st_mode):
        raise ValueError("invalid prepared metadata")
    if read_manifest(metadata) != manifest:
        raise ValueError("prepared manifest mismatch")
    for entry in manifest["entries"]:
        target = root / entry["path"]
        if entry["type"] == "file":
            physical_file(root, entry["path"])
            if target.stat().st_size != entry["size"] or sha256_file(target) != entry["sha256"]:
                raise ValueError("prepared file checksum mismatch")
            if stat.S_IMODE(target.stat().st_mode) != entry["mode"]:
                raise ValueError("prepared file mode mismatch")
        elif entry["type"] == "dir":
            if stat.S_IMODE(target.stat().st_mode) != entry["mode"]:
                raise ValueError("prepared directory mode mismatch")
        elif not target.is_symlink() or os.readlink(target) != entry["linkname"]:
            raise ValueError("invalid prepared symlink")


def ingest_and_assemble(incoming, destination, blob_root=None, *, expected_sha256=None,
                        allowed_roots=None, max_expanded_bytes=8 * 1024**3, prepared=None):
    incoming, destination = Path(incoming), Path(destination)
    blob_root = Path(blob_root or Path.home() / "ci-releases/.blobs")
    manifest = read_manifest(incoming / "delta-manifest.json", allowed_roots=allowed_roots,
                             max_expanded_bytes=max_expanded_bytes)
    if expected_sha256 is not None and manifest["archive_sha256"] != expected_sha256:
        raise ValueError("archive checksum mismatch")
    if prepared is not None and Path(prepared).exists():
        prepared = Path(prepared)
        _verify_tree(prepared, manifest)
        # Both directories are private and on the deployment user's filesystem.
        if destination.exists():
            destination.rmdir()  # Only an empty destination may be replaced.
        try:
            os.rename(prepared, destination)
            return manifest
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            # Incoming and retained releases can live on different filesystems.
            # Reassemble using the same verified blobs and mode-aware copy path.
    files = {entry["sha256"]: entry for entry in manifest["entries"] if entry["type"] == "file"}
    with blob_lock(blob_root):
        uploads = incoming / "blobs"
        if uploads.is_symlink():
            raise ValueError("unsafe upload directory")
        if uploads.exists():
            for source in sorted(uploads.iterdir()):
                digest = valid_hash(source.name)
                if digest not in files:
                    raise ValueError("unexpected uploaded blob")
                if source.lstat().st_size != files[digest]["size"]:
                    raise ValueError("uploaded blob size mismatch")
                store_blob(source, blob_root, digest)
        for digest, entry in files.items():
            blob = blob_path(blob_root, digest)
            if not valid_blob(blob, digest) or blob.stat().st_size != entry["size"]:
                raise ValueError("missing or corrupt blob")
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.is_symlink() or any(destination.iterdir()):
            raise ValueError("destination must be an empty physical directory")
        settings = destination / ".fastdeploy"
        settings.mkdir(mode=0o700)
        references = settings / "blob-refs"
        references.mkdir(mode=0o700)
        for entry in manifest["entries"]:
            target = destination / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if entry["type"] == "dir":
                target.mkdir(exist_ok=True, mode=0o700)
            elif entry["type"] == "file":
                blob = blob_path(blob_root, entry["sha256"])
                linked = False
                if stat.S_IMODE(blob.stat().st_mode) == entry["mode"]:
                    try:
                        os.link(blob, target)
                        linked = True
                    except OSError:
                        pass
                if not linked:
                    shutil.copyfile(blob, target)
                    target.chmod(entry["mode"])
                    reference = references / entry["sha256"]
                    if not reference.exists():
                        try:
                            os.link(blob, reference)
                        except OSError:
                            pass  # Cross-filesystem copies do not depend on the blob.
                if target.stat().st_size != entry["size"]:
                    raise ValueError("assembled file size mismatch")
        # No writes through archive symlinks; create them only after all files.
        for entry in manifest["entries"]:
            if entry["type"] == "symlink":
                (destination / entry["path"]).symlink_to(entry["linkname"])
        (settings / "delta-manifest.json").write_text(json.dumps(manifest, sort_keys=True))
        (settings / "delta-manifest.json").chmod(0o600)
        for entry in sorted(manifest["entries"], key=lambda entry: entry["path"].count("/"), reverse=True):
            if entry["type"] == "dir":
                (destination / entry["path"]).chmod(entry["mode"])
    return manifest


def gc_blobs(blob_root, max_age_seconds=7 * 86400):
    blob_root = Path(blob_root)
    cutoff, removed = time.time() - max_age_seconds, 0
    with blob_lock(blob_root):
        for prefix in blob_root.iterdir():
            if not re.fullmatch(r"[0-9a-f]{2}", prefix.name) or not stat.S_ISDIR(prefix.lstat().st_mode):
                continue
            for blob in prefix.iterdir():
                if not re.fullmatch(r"[0-9a-f]{64}", blob.name) or blob.name[:2] != prefix.name:
                    continue
                info = blob.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mtime < cutoff:
                    blob.unlink()
                    removed += 1
    return removed


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["missing"]:
        print(json.dumps(missing(json.load(sys.stdin))))
    elif len(sys.argv) == 3 and sys.argv[1] == "assemble":
        incoming = Path(sys.argv[2])
        request = json.loads((incoming / "request.json").read_text())
        profile = request["profile"]
        ingest_and_assemble(incoming, incoming / ".delta-release",
                            expected_sha256=request["archive_sha256"],
                            allowed_roots=profile.get("artifact_roots") or DEFAULT_ROOTS,
                            max_expanded_bytes=profile.get("max_expanded_bytes", 2 * 1024**3))
    else:
        raise ValueError("invalid delta command")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("delta: verification_failed")
