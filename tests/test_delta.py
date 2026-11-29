import copy
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import delta
import test_deploy


def make_archive(path, files, extras=()):
    with tarfile.open(path, "w:gz") as archive:
        for name, (data, mode) in files.items():
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), mode
            archive.addfile(member, io.BytesIO(data))
        for member in extras:
            archive.addfile(member)
    return delta.index_archive(path)


def unpack_delta(archive, incoming):
    incoming.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as package:
        for member in package:
            target = incoming / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(package.extractfile(member).read())


class DeltaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.archive = self.home / "release.tar.gz"
        self.blobs = self.home / "ci-releases/.blobs"
        self.files = {f"dist/asset-{index}": (f"asset {index}".encode(), 0o644) for index in range(100)}
        self.files["bin/app"] = (b"#!/bin/sh\nexit 0\n", 0o755)

    def negotiate(self, manifest):
        return delta.missing({"legacy_app": "ppt", "hashes": [entry["sha256"] for entry in manifest["entries"]
                              if entry["type"] == "file"]}, self.home)

    def assemble(self, manifest, missing, name):
        incoming = self.home / (name + "-incoming")
        archive = self.home / (name + "-delta.tar.gz")
        delta.build_delta_archive(self.archive, manifest, missing, archive)
        unpack_delta(archive, incoming)
        destination = self.home / name
        delta.ingest_and_assemble(incoming, destination, self.blobs)
        return destination

    def test_index_determinism_modes_links_and_unique_blobs(self):
        self.files["dist/duplicate"] = self.files["dist/asset-0"]
        directory = tarfile.TarInfo("dist")
        directory.type, directory.mode = tarfile.DIRTYPE, 0o751
        link = tarfile.TarInfo("bin/link")
        link.type, link.linkname = tarfile.SYMTYPE, "app"
        manifest = make_archive(self.archive, self.files, [link, directory])
        self.assertEqual(manifest, delta.index_archive(self.archive))
        self.assertEqual(manifest["archive_sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual([entry["path"] for entry in manifest["entries"]], sorted(entry["path"] for entry in manifest["entries"]))
        result = self.negotiate(manifest)
        self.assertEqual(len(result["missing"]), 101)
        destination = self.assemble(manifest, result["missing"], "release")
        self.assertEqual(os.readlink(destination / "bin/link"), "app")
        self.assertEqual((destination / "dist").stat().st_mode & 0o777, 0o751)
        self.assertEqual((destination / "dist/duplicate").stat().st_ino, (destination / "dist/asset-0").stat().st_ino)

    def test_archive_rejects_traversal_private_paths_devices_and_link_attacks(self):
        cases = [(name, tarfile.REGTYPE, "") for name in
                 ["../outside", "/outside", "dist/../../outside", "dist/.env.secret", ".fastdeploy/runtime.json", "dist/.ssh/key"]]
        cases += [("dist/evil", kind, target) for kind, target in
                  [(tarfile.SYMTYPE, "../../outside"), (tarfile.SYMTYPE, "/outside"),
                   (tarfile.LNKTYPE, "dist/asset-0"), (tarfile.CHRTYPE, ""),
                   (tarfile.BLKTYPE, ""), (tarfile.FIFOTYPE, "")]]
        for name, kind, link in cases:
            with self.subTest(name=name, kind=kind):
                member = tarfile.TarInfo(name)
                member.type, member.linkname = kind, link
                with self.assertRaises(ValueError):
                    make_archive(self.archive, {}, [member])
        parent = tarfile.TarInfo("dist/link")
        parent.type, parent.linkname = tarfile.SYMTYPE, "other"
        with self.assertRaises(ValueError):
            make_archive(self.archive, {"dist/link/child": (b"bad", 0o644)}, [parent])
        with self.assertRaises(ValueError):
            make_archive(self.archive, {"dist/file": (b"bad", 0o644)}, [tarfile.TarInfo("dist/file")])

    def test_symlink_chain_cannot_escape_or_cycle(self):
        for target in ("../../outside", "b"):
            a, b = tarfile.TarInfo("dist/a"), tarfile.TarInfo("dist/b")
            a.type = b.type = tarfile.SYMTYPE
            a.linkname, b.linkname = "b", target
            with self.assertRaises(ValueError):
                make_archive(self.archive, {}, [a, b])

    def test_cold_warm_and_zero_change_transfers(self):
        manifest = make_archive(self.archive, self.files)
        cold = self.negotiate(manifest)
        self.assertEqual((cold["reused"], len(cold["missing"])), (0, 101))
        self.assemble(manifest, cold["missing"], "first")
        self.files["dist/asset-7"] = (b"changed", 0o644)
        updated = make_archive(self.archive, self.files)
        warm = self.negotiate(updated)
        self.assertGreaterEqual(warm["reused"] / 101, .95)
        self.assertEqual(len(warm["missing"]), 1)
        second = self.assemble(updated, warm["missing"], "second")
        self.assertEqual((second / "dist/asset-7").read_bytes(), b"changed")
        unchanged = self.negotiate(updated)
        self.assertEqual(unchanged, {"missing": [], "reused": 101})
        self.assemble(updated, [], "third")
        with tarfile.open(self.home / "third-delta.tar.gz") as archive:
            self.assertEqual(archive.getnames(), ["delta-manifest.json"])

    def test_cold_start_seeds_legacy_and_manifest_releases(self):
        for with_manifest in (False, True):
            with self.subTest(with_manifest=with_manifest):
                manifest = make_archive(self.archive, self.files)
                current = self.home / "ci-releases/ppt/current"
                current.mkdir(parents=True, exist_ok=True)
                for path, (data, mode) in self.files.items():
                    target = current / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    target.chmod(mode)
                if with_manifest:
                    (current / ".fastdeploy").mkdir()
                    (current / ".fastdeploy/delta-manifest.json").write_text(json.dumps(manifest))
                result = self.negotiate(manifest)
                self.assertEqual(result, {"missing": [], "reused": 101})
                entry = next(entry for entry in manifest["entries"] if entry["path"] == "dist/asset-0")
                self.assertEqual((current / entry["path"]).stat().st_ino, delta.blob_path(self.blobs, entry["sha256"]).stat().st_ino)
                self.assertEqual((current / "bin/app").stat().st_mode & 0o777, 0o755)
                shutil.rmtree(self.blobs)

    def test_seed_manifest_does_not_trust_stale_hashes_or_follow_links(self):
        manifest = make_archive(self.archive, {"dist/file": (b"original", 0o644)})
        current = self.home / "ci-releases/ppt/current"
        (current / ".fastdeploy").mkdir(parents=True)
        (current / ".fastdeploy/delta-manifest.json").write_text(json.dumps(manifest))
        (current / "dist").mkdir()
        (current / "dist/file").write_bytes(b"modified")
        self.assertEqual(self.negotiate(manifest)["reused"], 0)
        (current / "dist/file").unlink()
        outside = self.home / "outside"
        outside.write_bytes(b"original")
        (current / "dist/file").symlink_to(outside)
        self.assertEqual(self.negotiate(manifest)["reused"], 0)

    def test_legacy_seed_reuses_pnpm_store_without_reading_private_or_linked_directories(self):
        current = self.home / "ci-releases/ppt/current"
        dependency = current / "node_modules/.pnpm/pkg@1/node_modules/pkg/index.js"
        dependency.parent.mkdir(parents=True)
        dependency.write_bytes(b"unchanged dependency")
        dependency.chmod(0o644)
        private = current / ".fastdeploy/runtime.json"
        private.parent.mkdir()
        private.write_bytes(b"private runtime")
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "index.js").write_bytes(b"linked dependency")
        (dependency.parent.parent / "linked").symlink_to(outside, target_is_directory=True)
        hashes = [hashlib.sha256(value).hexdigest() for value in
                  (b"unchanged dependency", b"private runtime", b"linked dependency")]
        result = delta.missing({"legacy_app": "ppt", "hashes": hashes}, self.home)
        self.assertEqual(result, {"missing": sorted(hashes[1:]), "reused": 1})
        self.assertEqual(dependency.stat().st_ino, delta.blob_path(self.blobs, hashes[0]).stat().st_ino)

    def test_cli_validates_hashes_and_never_echoes_untrusted_input(self):
        for value in ("a" * 64, "A" * 64, "../private-secret", "f" * 63):
            result = subprocess.run([sys.executable, str(ROOT / "scripts/delta.py"), "missing"],
                input=json.dumps({"legacy_app": "ppt", "hashes": [value]}),
                env=dict(os.environ, HOME=str(self.home)), capture_output=True, text=True)
            if value == "a" * 64:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"missing": [value], "reused": 0})
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(value, result.stdout + result.stderr)
        with self.assertRaises(ValueError):
            delta.missing({"legacy_app": "../escape", "hashes": []}, self.home)

    def test_corrupt_uploaded_and_cached_blobs_are_rejected(self):
        manifest = make_archive(self.archive, {"dist/file": (b"original", 0o644)})
        digest = manifest["entries"][0]["sha256"]
        incoming = self.home / "incoming"
        (incoming / "blobs").mkdir(parents=True)
        (incoming / "delta-manifest.json").write_text(json.dumps(manifest))
        (incoming / "blobs" / digest).write_bytes(b"corrupt!")
        with self.assertRaisesRegex(ValueError, "checksum"):
            delta.ingest_and_assemble(incoming, self.home / "rejected", self.blobs)
        self.assertFalse(delta.blob_path(self.blobs, digest).exists())
        (incoming / "blobs" / digest).write_bytes(b"original")
        delta.ingest_and_assemble(incoming, self.home / "first", self.blobs)
        (self.home / "first/dist/file").write_bytes(b"modified")
        (incoming / "blobs" / digest).unlink()
        self.assertEqual(self.negotiate(manifest)["missing"], [digest])
        with self.assertRaisesRegex(ValueError, "corrupt"):
            delta.ingest_and_assemble(incoming, self.home / "second", self.blobs)

    def test_permissions_hardlinks_copies_and_cross_filesystem(self):
        files = {"bin/app": (b"same", 0o755), "dist/asset": (b"same", 0o644)}
        manifest = make_archive(self.archive, files)
        first = self.assemble(manifest, self.negotiate(manifest)["missing"], "first")
        digest = manifest["entries"][0]["sha256"]
        blob = delta.blob_path(self.blobs, digest)
        self.assertEqual(blob.stat().st_mode & 0o777, 0o644)
        self.assertEqual(blob.stat().st_ino, (first / "dist/asset").stat().st_ino)
        self.assertNotEqual(blob.stat().st_ino, (first / "bin/app").stat().st_ino)
        self.assertEqual((first / "bin/app").stat().st_mode & 0o777, 0o755)
        with patch.object(delta.os, "link", side_effect=OSError(errno.EXDEV, "cross device")):
            second = self.assemble(manifest, [], "second")
        for path, (_, mode) in files.items():
            self.assertEqual((second / path).stat().st_mode & 0o777, mode)
            self.assertEqual((second / path).read_bytes(), b"same")
        self.assertEqual(self.blobs.stat().st_mode & 0o777, 0o700)

    def test_manifest_validation_precedes_ingest_and_destination_writes(self):
        manifest = make_archive(self.archive, {"dist/file": (b"data", 0o644)})
        incoming = self.home / "incoming"
        incoming.mkdir()
        for mutate in (lambda m: m["entries"][0].update(path="../outside"),
                       lambda m: m["entries"][0].update(size=-1),
                       lambda m: m["entries"][0].update(mode=0o4755),
                       lambda m: m.update(schema="bad")):
            changed = copy.deepcopy(manifest)
            mutate(changed)
            (incoming / "delta-manifest.json").write_text(json.dumps(changed))
            with self.assertRaises(ValueError):
                delta.ingest_and_assemble(incoming, self.home / "out", self.blobs)
            self.assertFalse((self.home / "out").exists())
        (incoming / "delta-manifest.json").write_text(json.dumps(manifest))
        for options in ({"expected_sha256": "a" * 64}, {"allowed_roots": ["bin"]}, {"max_expanded_bytes": 1}):
            with self.assertRaises(ValueError):
                delta.ingest_and_assemble(incoming, self.home / "out", self.blobs, **options)

    def test_symlink_blob_and_prefix_are_never_trusted(self):
        manifest = make_archive(self.archive, {"dist/file": (b"data", 0o644)})
        digest = manifest["entries"][0]["sha256"]
        blob = delta.blob_path(self.blobs, digest)
        blob.parent.mkdir(parents=True)
        outside = self.home / "outside"
        outside.write_bytes(b"data")
        blob.symlink_to(outside)
        self.assertEqual(self.negotiate(manifest)["missing"], [digest])
        blob.unlink()
        blob.parent.rmdir()
        blob.parent.symlink_to(self.home)
        with self.assertRaises(ValueError):
            self.negotiate(manifest)
        self.assertEqual(outside.read_bytes(), b"data")

    def test_uploaded_size_mismatch_and_missing_blobs_fail_before_assembly(self):
        manifest = make_archive(self.archive, {"dist/file": (b"data", 0o644)})
        digest = manifest["entries"][0]["sha256"]
        incoming = self.home / "incoming"
        (incoming / "blobs").mkdir(parents=True)
        (incoming / "delta-manifest.json").write_text(json.dumps(manifest))
        uploaded = incoming / "blobs" / digest
        uploaded.write_bytes(b"longer than declared")
        with self.assertRaisesRegex(ValueError, "size"):
            delta.ingest_and_assemble(incoming, self.home / "out", self.blobs)
        uploaded.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            delta.ingest_and_assemble(incoming, self.home / "out", self.blobs)
        self.assertFalse((self.home / "out").exists())

    def test_gc_preserves_active_retained_copied_and_recent_blobs(self):
        manifest = make_archive(self.archive, {"bin/app": (b"executable", 0o755), "dist/asset": (b"asset", 0o644)})
        first = self.assemble(manifest, self.negotiate(manifest)["missing"], "retained")
        second = self.assemble(manifest, [], "active")
        old = time.time() - 8 * 86400
        for entry in manifest["entries"]:
            os.utime(delta.blob_path(self.blobs, entry["sha256"]), (old, old))
        orphan = self.blobs / "aa" / ("a" * 64)
        orphan.parent.mkdir()
        orphan.write_bytes(b"old orphan")
        os.utime(orphan, (old, old))
        recent = orphan.with_name("a" * 63 + "b")
        recent.write_bytes(b"new orphan")
        symlink = orphan.with_name("a" * 63 + "c")
        symlink.symlink_to(recent)
        self.assertEqual(delta.gc_blobs(self.blobs), 1)
        self.assertFalse(orphan.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(symlink.is_symlink())
        shutil.rmtree(second)
        self.assertEqual(delta.gc_blobs(self.blobs), 0)
        shutil.rmtree(first)
        self.assertEqual(delta.gc_blobs(self.blobs), 2)


class DeltaDeploymentTests(unittest.TestCase):
    setUp = test_deploy.TransactionTests.setUp
    deployment = test_deploy.TransactionTests.deployment

    def make_delta(self):
        manifest = delta.index_archive(self.bundle / "release.tar.gz")
        archive = self.home / "delta.tar.gz"
        delta.build_delta_archive(self.bundle / "release.tar.gz", manifest,
                                  [entry["sha256"] for entry in manifest["entries"] if entry["type"] == "file"], archive)
        unpack_delta(archive, self.bundle)
        (self.bundle / "release.tar.gz").unlink()
        return manifest

    def test_deploy_idempotency_and_manual_rollback(self):
        self.make_delta()
        self.dep.deploy(self.bundle)
        active = json.loads(self.dep.active.read_text())
        self.assertEqual((self.dep.current / "server/index.mjs").read_text(), "// built artifact")
        self.assertTrue((self.dep.current / ".fastdeploy/delta-manifest.json").is_file())
        self.dep.deploy(self.bundle)
        self.assertEqual(self.controller.restarts, 1)
        request = copy.deepcopy(self.request)
        request["run_id"] += 1
        self.deployment(request).rollback(active["release"])
        self.assertEqual(self.dep.current.resolve(), self.original)

    def test_failed_delta_activation_restores_previous_release(self):
        self.make_delta()
        self.dep.deploy(self.bundle)
        previous = self.dep.current.resolve()
        request = copy.deepcopy(self.request)
        request["run_id"] += 1
        calls = []
        def health(_url):
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("failed readiness")
        with self.assertRaises(RuntimeError):
            self.deployment(request, health).deploy(self.bundle)
        self.assertEqual(self.dep.current.resolve(), previous)
        self.assertFalse(self.dep.transaction.exists())

    def test_archive_identity_mismatch_does_not_activate(self):
        self.make_delta()
        self.request["archive_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.dep.deploy(self.bundle)
        self.assertEqual(self.controller.restarts, 0)
        self.assertEqual(self.dep.current.resolve(), self.original)

    def test_preassembled_release_is_verified_and_consumed(self):
        self.make_delta()
        prepared = self.bundle / ".delta-release"
        delta.ingest_and_assemble(self.bundle, prepared, self.home / "ci-releases/.blobs")
        inode = (prepared / "server/index.mjs").stat().st_ino
        self.dep.deploy(self.bundle)
        self.assertFalse(prepared.exists())
        self.assertEqual((self.dep.current / "server/index.mjs").stat().st_ino, inode)

    def test_gc_failure_never_fails_healthy_deploy(self):
        self.make_delta()
        with patch.object(delta, "gc_blobs", side_effect=OSError("unavailable")):
            self.dep.deploy(self.bundle)
        self.assertTrue(self.dep.active.is_file())

    def test_prepared_tampering_cannot_reach_activation(self):
        manifest = self.make_delta()
        prepared = self.bundle / ".delta-release"
        blobs = self.home / "ci-releases/.blobs"
        delta.ingest_and_assemble(self.bundle, prepared, blobs)
        (prepared / "unexpected").write_bytes(b"not in manifest")
        with self.assertRaisesRegex(ValueError, "unexpected prepared"):
            delta.ingest_and_assemble(self.bundle, self.home / "out", blobs, prepared=prepared)
        (prepared / "unexpected").unlink()
        file = prepared / "server/index.mjs"
        file.write_bytes(b"corrupt payload")
        with self.assertRaisesRegex(ValueError, "checksum"):
            delta.ingest_and_assemble(self.bundle, self.home / "out", blobs, prepared=prepared)
        self.assertEqual(self.controller.restarts, 0)
        self.assertEqual(manifest["archive_sha256"], self.request["archive_sha256"])

    def test_prepared_release_cross_filesystem_reassembles(self):
        self.make_delta()
        prepared = self.bundle / ".delta-release"
        blobs = self.home / "ci-releases/.blobs"
        delta.ingest_and_assemble(self.bundle, prepared, blobs)
        with patch.object(delta.os, "rename", side_effect=OSError(errno.EXDEV, "cross device")):
            self.dep.deploy(self.bundle)
        self.assertEqual((self.dep.current / "server/index.mjs").read_text(), "// built artifact")


if __name__ == "__main__":
    unittest.main()
