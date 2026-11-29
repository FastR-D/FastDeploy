import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tarfile
import unittest
import urllib.error
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

spec = importlib.util.spec_from_file_location("deploy_transport", Path(__file__).resolve().parents[1] / "scripts" / "transport.py")
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


class TransportDiagnosticsTests(unittest.TestCase):
    def test_success_reports_phase_without_subprocess_output(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            transport.run_stage("ssh_probe", [sys.executable, "-c", "print('private-host private-key')"], timeout=10)
        self.assertIn("stage=ssh_probe event=start timeout_seconds=10", output.getvalue())
        self.assertIn("stage=ssh_probe event=success elapsed_seconds=", output.getvalue())
        self.assertNotIn("private-host", output.getvalue())
        self.assertNotIn("private-key", output.getvalue())

    def test_failed_authentication_is_classified_without_secrets(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(transport.DeploymentFailure) as caught:
            transport.run_stage("upload", [sys.executable, "-c", "import sys; sys.exit('Permission denied (publickey) for private-user private-key')"], timeout=10)
        self.assertIn("reason=ssh_authentication_rejected exit_code=1", output.getvalue())
        self.assertIn("upload: ssh_authentication_rejected", str(caught.exception))
        self.assertNotIn("private-user", output.getvalue())
        self.assertNotIn("private-key", output.getvalue())

    def test_timeout_kills_subprocess_and_identifies_stage(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(transport.DeploymentFailure) as caught:
            transport.run_stage("upload", [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.05)
        self.assertIn("stage=upload event=timeout", output.getvalue())
        self.assertIn("timeout_seconds=0.05", output.getvalue())
        self.assertIn("upload: timeout", str(caught.exception))

    def test_start_failure_does_not_expose_command_or_path(self):
        output = io.StringIO()
        with patch.object(transport.subprocess, "Popen", side_effect=OSError("secret command path")):
            with contextlib.redirect_stdout(output), self.assertRaises(transport.DeploymentFailure) as caught:
                transport.run_stage("activate", ["secret-command"], timeout=10)
        self.assertNotIn("secret", output.getvalue() + str(caught.exception))
        self.assertIn("activate: process_start_failed", str(caught.exception))

    def test_cleanup_failure_preserves_original_failure(self):
        output = io.StringIO()
        calls = []

        def fail(stage, *_args, **_kwargs):
            calls.append(stage)
            raise transport.DeploymentFailure(stage + ": failure")

        with patch.object(transport, "run_stage", side_effect=fail), contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(transport.DeploymentFailure, "ssh_probe: failure"):
                transport.transfer([], "safe-path", Path("unused"), upload_timeout=600, activate_timeout=600)
        self.assertEqual(calls, ["ssh_probe", "cleanup"])
        self.assertIn("remote_cleanup_incomplete", output.getvalue())

    def test_transfer_stages_have_distinct_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.write_bytes(b"test")
            with patch.object(transport, "run_stage") as run:
                transport.transfer(["ssh"], "safe-path", archive, upload_timeout=600, activate_timeout=900)
        self.assertEqual([call.args[0] for call in run.call_args_list], ["ssh_probe", "upload", "activate", "cleanup"])
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [30, 600, 900, 30])
        self.assertIn("python3 -u", run.call_args_list[2].args[1][-1])

    def test_unknown_output_and_invalid_timeout_stay_private(self):
        self.assertEqual(transport.failure_kind("private host and application secret"), "command_failed")
        with patch.dict(os.environ, {"FASTDEPLOY_UPLOAD_TIMEOUT": "secret-value"}):
            with self.assertRaisesRegex(transport.DeploymentFailure, "configuration: invalid_timeout"):
                transport.timeout_setting("FASTDEPLOY_UPLOAD_TIMEOUT")

    def test_https_url_uses_encrypted_stdin_and_separate_download_stage(self):
        url = "https://example.blob.core.windows.net/artifact?sig=private-signature"
        calls = []

        def capture(stage, command, **kwargs):
            calls.append((stage, command))
            self.assertNotIn("private-signature", str(command))
            if stage == "download_artifact":
                self.assertEqual(json.load(kwargs["stdin"]), {"url": url})

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.write_bytes(b"test")
            with patch.object(transport, "run_stage", side_effect=capture):
                transport.transfer(["ssh"], "safe-path", archive, upload_timeout=600, activate_timeout=600, artifact_url=url)
        self.assertEqual([stage for stage, _ in calls], ["ssh_probe", "upload", "download_artifact", "activate", "cleanup"])

    def test_github_token_is_not_forwarded_to_artifact_storage(self):
        url = "https://example.blob.core.windows.net/artifact?sig=private-signature"
        listing = io.BytesIO(json.dumps({"artifacts": [{"id": 123, "name": "release-" + "a" * 40, "expired": False}]}).encode())
        redirect = urllib.error.HTTPError("https://api.github.com/artifact", 302, "redirect", {"Location": url}, None)
        output = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "private-token", "GITHUB_REPOSITORY": "example/repo", "GITHUB_RUN_ID": "123", "GITHUB_SHA": "a" * 40}):
            with patch.object(transport.urllib.request, "build_opener") as builder, contextlib.redirect_stdout(output):
                builder.return_value.open.side_effect = [listing, redirect]
                self.assertEqual(transport.artifact_url(), url)
                for call in builder.return_value.open.call_args_list:
                    self.assertTrue(call.args[0].full_url.startswith("https://api.github.com/"))
        self.assertIsNone(transport.NoRedirect().redirect_request(None, None, None, None, None, None))
        self.assertNotIn("private-token", output.getvalue())
        self.assertNotIn("private-signature", output.getvalue())

    def test_custom_artifact_name_is_respected(self):
        url = "https://example.blob.core.windows.net/artifact?sig=private-signature"
        listing = io.BytesIO(json.dumps({"artifacts": [{"id": 123, "name": "custom-release", "expired": False}]}).encode())
        redirect = urllib.error.HTTPError("https://api.github.com/artifact", 302, "redirect", {"Location": url}, None)
        with patch.dict(os.environ, {"GITHUB_TOKEN": "private-token", "GITHUB_REPOSITORY": "example/repo", "GITHUB_RUN_ID": "123", "GITHUB_SHA": "a" * 40, "ARTIFACT_NAME": "custom-release"}):
            with patch.object(transport.urllib.request, "build_opener") as builder, contextlib.redirect_stdout(io.StringIO()):
                builder.return_value.open.side_effect = [listing, redirect]
                self.assertEqual(transport.artifact_url(), url)

    def test_rollback_does_not_request_artifact_with_token_present(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "request.json").write_text('{"operation":"rollback"}')
            settings = {"BUNDLE_DIR": str(bundle), "SSH_HOST": "private-host", "SSH_USER": "private_user", "SSH_PORT": "22", "SSH_PRIVATE_KEY": "private-key", "SSH_KNOWN_HOSTS": "private-host-key", "GITHUB_TOKEN": "private-token"}
            with patch.dict(os.environ, settings), patch.object(transport, "artifact_url") as lookup, patch.object(transport, "transfer") as transfer, contextlib.redirect_stdout(io.StringIO()):
                transport.main()
                lookup.assert_not_called()
                self.assertIsNone(transfer.call_args.kwargs["artifact_url"])

    def test_https_bootstrap_omits_large_archive_and_contains_downloader(self):
        url = "https://example.blob.core.windows.net/artifact?sig=private-signature"
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "release.tar.gz").write_bytes(b"large archive")
            (bundle / "request.json").write_text("{}")
            (bundle / "remote.py").write_text("# reviewed remote activation")

            def inspect(_ssh, _remote, archive, **kwargs):
                self.assertEqual(kwargs["artifact_url"], url)
                with tarfile.open(archive, "r:gz") as contents:
                    self.assertEqual(set(contents.getnames()), {"request.json", "remote.py", "download-artifact.py"})
                    self.assertNotIn(b"private-signature", contents.extractfile("download-artifact.py").read())

            settings = {"BUNDLE_DIR": str(bundle), "SSH_HOST": "private-host", "SSH_USER": "private_user", "SSH_PORT": "22", "SSH_PRIVATE_KEY": "private-key", "SSH_KNOWN_HOSTS": "private-host-key", "GITHUB_TOKEN": "private-token"}
            with patch.dict(os.environ, settings), patch.object(transport, "artifact_url", return_value=url):
                with patch.object(transport, "transfer", side_effect=inspect) as transfer, contextlib.redirect_stdout(output):
                    transport.main()
                    transfer.assert_called_once()
        for private in ("private-host", "private-key", "private-token", "private-signature"):
            self.assertNotIn(private, output.getvalue())


class DeltaTransportTests(unittest.TestCase):
    def setUp(self):
        import test_deploy
        test_deploy.TransactionTests.setUp(self)
        (self.bundle / "request.json").write_text(json.dumps(self.request))
        self.bootstrap = self.home / "bootstrap.tar.gz"
        self.bootstrap.write_bytes(b"mock bootstrap")
        self.output = io.StringIO()

    def deployment(self, request=None, checker=None):
        import test_deploy
        return test_deploy.TransactionTests.deployment(self, request, checker)

    def transfer(self, **kwargs):
        with contextlib.redirect_stdout(self.output):
            transport.transfer(["ssh"], "safe-path", self.bootstrap,
                bundle=self.bundle, upload_timeout=600, activate_timeout=900, **kwargs)

    def test_delta_negotiation_failure_falls_back_to_private_https(self):
        calls = []
        url = "https://example.blob.core.windows.net/file?sig=private-signature"
        def run(stage, command, **kwargs):
            calls.append(stage)
            if stage == "delta_negotiate":
                self.assertEqual(json.load(kwargs["stdin"])["legacy_app"], "research")
                raise transport.DeploymentFailure("private-host private-key")
            if stage == "download_artifact":
                self.assertEqual(json.load(kwargs["stdin"]), {"url": url})
            self.assertNotIn("private-signature", str(command))
        with patch.object(transport, "run_stage", side_effect=run):
            self.transfer(artifact_url=url)
        self.assertEqual(calls, ["ssh_probe", "upload", "delta_negotiate", "delta_reset", "download_artifact", "activate", "cleanup"])
        self.assertIn("stage=delta event=fallback", self.output.getvalue())
        for secret in ("private-host", "private-key", "private-signature"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_upload_and_assembly_errors_fall_back_before_activation(self):
        for failed_stage in ("delta_upload", "delta_assemble"):
            calls = []
            def run(stage, command, **kwargs):
                calls.append(stage)
                if stage == "delta_negotiate":
                    hashes = json.load(kwargs["stdin"])["hashes"]
                    return json.dumps({"missing": hashes, "reused": 0}).encode()
                if stage == failed_stage:
                    raise transport.DeploymentFailure("private error")
                if stage == "full_upload":
                    with tarfile.open(fileobj=kwargs["stdin"], mode="r:gz") as archive:
                        self.assertEqual(archive.getnames(), ["release.tar.gz"])
                        self.assertEqual(archive.extractfile("release.tar.gz").read(), (self.bundle / "release.tar.gz").read_bytes())
            with self.subTest(stage=failed_stage), patch.object(transport, "run_stage", side_effect=run):
                self.transfer()
            self.assertEqual(calls[-4:], ["delta_reset", "full_upload", "activate", "cleanup"])

    def test_invalid_negotiation_responses_fall_back(self):
        for response in (b"private raw SSH banner", b'{"missing":["../escape"],"reused":0}',
                         b'{"missing":[],"reused":900}', b'{"missing":[],"reused":true}'):
            def run(stage, *_args, **_kwargs):
                if stage == "delta_negotiate":
                    return response
            with self.subTest(response=response), patch.object(transport, "run_stage", side_effect=run) as stages:
                self.transfer()
                self.assertIn("full_upload", [call.args[0] for call in stages.call_args_list])
            self.assertNotIn(response.decode(), self.output.getvalue())

    def test_https_failure_after_delta_failure_uses_full_ssh(self):
        def run(stage, *_args, **_kwargs):
            if stage in {"delta_negotiate", "download_artifact"}:
                raise transport.DeploymentFailure("failed")
        with patch.object(transport, "run_stage", side_effect=run) as stages:
            self.transfer(artifact_url="https://example.blob.core.windows.net/file")
        self.assertEqual([call.args[0] for call in stages.call_args_list][-4:],
                         ["download_artifact", "full_upload", "activate", "cleanup"])

    def test_failed_delta_reset_cannot_activate_partial_delta(self):
        def run(stage, *_args, **_kwargs):
            if stage in {"delta_negotiate", "delta_reset"}:
                raise transport.DeploymentFailure(stage + ": failed")
        with patch.object(transport, "run_stage", side_effect=run) as stages:
            with self.assertRaises(transport.DeploymentFailure):
                self.transfer()
        self.assertNotIn("activate", [call.args[0] for call in stages.call_args_list])
        self.assertEqual(stages.call_args_list[-1].args[0], "cleanup")

    def test_full_escape_hatch_skips_delta(self):
        with patch.dict(os.environ, {"FASTDEPLOY_TRANSPORT": "full"}), patch.object(transport, "run_stage") as stages:
            self.transfer(artifact_url="https://example.blob.core.windows.net/file")
        self.assertEqual([call.args[0] for call in stages.call_args_list],
                         ["ssh_probe", "upload", "download_artifact", "activate", "cleanup"])

    def test_activation_failure_does_not_retry_or_fallback(self):
        def run(stage, *_args, **kwargs):
            if stage == "delta_negotiate":
                hashes = json.load(kwargs["stdin"])["hashes"]
                return json.dumps({"missing": hashes, "reused": 0}).encode()
            if stage == "activate":
                raise transport.DeploymentFailure("activate: failed")
        with patch.object(transport, "run_stage", side_effect=run) as stages:
            with self.assertRaises(transport.DeploymentFailure):
                self.transfer()
        self.assertEqual([call.args[0] for call in stages.call_args_list],
                         ["ssh_probe", "upload", "delta_negotiate", "delta_upload", "delta_assemble", "activate", "cleanup"])
        self.assertNotIn("fallback", self.output.getvalue())

    def test_captured_json_stdout_is_separate_from_private_stderr(self):
        with contextlib.redirect_stdout(self.output):
            result = transport.run_stage("delta_negotiate", [sys.executable, "-c",
                'import sys, json; print("private-key", file=sys.stderr); print(json.dumps({"missing":[],"reused":0}))'],
                timeout=10, capture_output=True)
        self.assertEqual(json.loads(result), {"missing": [], "reused": 0})
        self.assertNotIn("private-key", self.output.getvalue())

    def test_real_local_transport_cold_changed_and_zero_change(self):
        import test_delta
        import shlex
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        for name in ("delta.py", "launch.py", "remote.py", "publication.py"):
            (self.bundle / name).write_bytes((scripts / name).read_bytes())
        files = {f"server/asset-{index}": (os.urandom(2048), 0o644) for index in range(100)}
        files["server/index.mjs"] = (b"// built artifact", 0o755)
        incoming = self.home / "incoming"
        real_run = transport.run_stage
        def run(stage, command, **kwargs):
            if stage == "activate":
                self.deployment().deploy(incoming)
            else:
                return real_run(stage, command, **kwargs)
        for iteration in range(3):
            if iteration == 1:
                files["server/asset-0"] = (os.urandom(2048), 0o644)
            manifest = test_delta.make_archive(self.bundle / "release.tar.gz", files)
            self.request["archive_sha256"] = manifest["archive_sha256"]
            self.request["run_id"] += 1
            (self.bundle / "request.json").write_text(json.dumps(self.request))
            with tarfile.open(self.bootstrap, "w:gz") as archive:
                for path in self.bundle.iterdir():
                    if path.name != "release.tar.gz":
                        archive.add(path, arcname=path.name)
            output = io.StringIO()
            with patch.dict(os.environ, {"HOME": str(self.home), "FASTDEPLOY_TRANSPORT": "delta"}), contextlib.redirect_stdout(output):
                with patch.object(transport, "run_stage", side_effect=run):
                    transport.transfer(["sh", "-c"], shlex.quote(str(incoming)), self.bootstrap,
                        bundle=self.bundle, upload_timeout=30, activate_timeout=30)
            self.assertNotIn("fallback", output.getvalue())
            self.assertIn(f"uploaded_blobs={[101, 1, 0][iteration]}", output.getvalue())
            self.assertIn(f"reused_blobs={[0, 100, 101][iteration]}", output.getvalue())
            self.assertEqual((self.dep.current / "server/asset-0").read_bytes(), files["server/asset-0"][0])
            self.assertEqual((self.dep.current / "server/index.mjs").stat().st_mode & 0o777, 0o755)
            self.assertFalse(incoming.exists())


if __name__ == "__main__":
    unittest.main()
