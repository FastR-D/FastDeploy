#!/usr/bin/env python3
"""FastDeploy transport with bounded, secret-free phase diagnostics."""
import os
import json
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
import time
import uuid
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class DeploymentFailure(RuntimeError):
    """Only fixed diagnostic labels and numeric metadata may reach CI output."""


def report(stage, event, **fields):
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"[fastdeploy] stage={stage} event={event} {detail}".rstrip(), flush=True)


def failure_kind(output):
    """Classify output without echoing commands, paths, application data or secrets."""
    patterns = {
        "permission denied": "ssh_authentication_rejected",
        "host key verification failed": "ssh_host_key_rejected",
        "remote host identification has changed": "ssh_host_key_rejected",
        "connection timed out": "ssh_connection_timeout",
        "connection refused": "ssh_connection_refused",
        "could not resolve hostname": "ssh_dns_failed",
        "connection reset": "ssh_connection_interrupted",
        "broken pipe": "ssh_connection_interrupted",
        "no space left on device": "remote_disk_full",
        "another deployment holds the project lock": "remote_deployment_locked",
        "legacy poller still owns this project": "remote_legacy_poller_active",
        "required shared data directory is missing": "remote_data_directory_missing",
        "application readiness check failed": "remote_health_check_failed",
        "release directory exists": "remote_release_already_exists",
        "same run id has different release content": "remote_release_identity_conflict",
        "workflow predates the last deployment": "remote_stale_run",
        "fastdeploy failed;": "remote_activation_failed",
        "artifact_download: timeout": "artifact_download_timeout",
        "artifact_download: checksum_mismatch": "artifact_checksum_mismatch",
        "artifact_download: invalid_archive": "artifact_archive_invalid",
        "artifact_download: network_failed": "artifact_download_failed",
    }
    lowered = output.lower()
    return next((kind for text, kind in patterns.items() if text in lowered), "command_failed")


def run_stage(stage, command, *, timeout, stdin=None, capture_output=False):
    started = time.monotonic()
    report(stage, "start", timeout_seconds=timeout)
    # Keep arbitrary SSH/application output private, bounded when reading, and ephemeral.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as response:
        try:
            process = subprocess.Popen(command, stdin=stdin,
                                       stdout=response if capture_output else output, stderr=output)
        except OSError as error:
            report(stage, "failed", reason="process_start_failed", elapsed_seconds=0)
            raise DeploymentFailure(f"{stage}: process_start_failed") from error
        while True:
            elapsed = time.monotonic() - started
            remaining = timeout - elapsed
            if remaining <= 0:
                process.kill()
                process.wait()
                report(stage, "timeout", elapsed_seconds=round(elapsed, 1), timeout_seconds=timeout)
                raise DeploymentFailure(f"{stage}: timeout after {timeout} seconds")
            try:
                code = process.wait(timeout=min(15, remaining))
                break
            except subprocess.TimeoutExpired:
                report(stage, "running", elapsed_seconds=round(time.monotonic() - started, 1), timeout_seconds=timeout)
        elapsed = round(time.monotonic() - started, 1)
        if code:
            output.seek(0, os.SEEK_END)
            output.seek(max(0, output.tell() - 65536))
            reason = failure_kind(output.read().decode("utf-8", errors="replace"))
            report(stage, "failed", reason=reason, exit_code=code, elapsed_seconds=elapsed)
            raise DeploymentFailure(f"{stage}: {reason} (exit {code})")
        report(stage, "success", elapsed_seconds=elapsed)
        if capture_output:
            response.seek(0)
            data = response.read(16 * 1024**2 + 1)
            if len(data) > 16 * 1024**2:
                raise DeploymentFailure(f"{stage}: response_too_large")
            return data


def transfer_delta(ssh, remote, bundle, *, timeout):
    import delta

    release = bundle / "release.tar.gz"
    report("delta_index", "start")
    manifest = delta.index_archive(release)
    request = json.loads((bundle / "request.json").read_text())
    if manifest["archive_sha256"] != request["archive_sha256"]:
        raise DeploymentFailure("delta_index: archive_checksum_mismatch")
    files = [entry for entry in manifest["entries"] if entry["type"] == "file"]
    hashes = sorted({entry["sha256"] for entry in files})
    report("delta_index", "success", total_files=len(files), unique_blobs=len(hashes))
    with tempfile.TemporaryFile() as payload:
        payload.write(json.dumps({"legacy_app": request["profile"]["legacy_app"], "hashes": hashes}).encode())
        payload.seek(0)
        response = run_stage("delta_negotiate", ssh + [f"python3 -u {remote}/delta.py missing"],
                             stdin=payload, timeout=timeout, capture_output=True)
    negotiated = json.loads(response)
    missing = negotiated["missing"]
    if (not isinstance(missing, list) or any(not isinstance(value, str) for value in missing)
            or len(set(missing)) != len(missing) or not set(missing) <= set(hashes)
            or type(negotiated.get("reused")) is not int
            or negotiated["reused"] != len(hashes) - len(missing)):
        raise DeploymentFailure("delta_negotiate: invalid_response")
    with tempfile.TemporaryDirectory(prefix="fastdeploy-delta-") as directory:
        delta_archive = Path(directory) / "delta.tar.gz"
        delta.build_delta_archive(release, manifest, missing, delta_archive)
        with delta_archive.open("rb") as stream:
            run_stage("delta_upload", ssh + [f"tar -xzf - -C {remote}"], stdin=stream, timeout=timeout)
        # Assemble in the private incoming directory, before remote.py can switch
        # current or restart services. Any verification/assembly error can fall back.
        run_stage("delta_assemble", ssh + [f"python3 -u {remote}/delta.py assemble {remote}"], timeout=timeout)
        uploaded_bytes = delta_archive.stat().st_size
        report("delta_upload", "metrics", total_files=len(files), reused_blobs=len(hashes) - len(missing),
               uploaded_blobs=len(missing), uploaded_bytes=uploaded_bytes,
               saved_bytes=max(0, release.stat().st_size - uploaded_bytes))


def upload_release(ssh, remote, release, *, timeout):
    with tempfile.TemporaryFile() as payload:
        with tarfile.open(fileobj=payload, mode="w:gz") as package:
            package.add(release, arcname="release.tar.gz")
        payload.seek(0)
        run_stage("full_upload", ssh + [f"tar -xzf - -C {remote}"], stdin=payload, timeout=timeout)


def transfer(ssh, remote, archive, *, upload_timeout, activate_timeout, artifact_url=None, bundle=None):
    try:
        run_stage("ssh_probe", ssh + ["true"], timeout=30)
        with archive.open("rb") as stream:
            run_stage("upload", ssh + [f"umask 077; mkdir -p {remote} && tar -xzf - -C {remote}"],
                      stdin=stream, timeout=upload_timeout)
        release = Path(bundle) / "release.tar.gz" if bundle is not None else None
        use_delta = release is not None and release.is_file() and os.environ.get("FASTDEPLOY_TRANSPORT") != "full"
        delta_ready = False
        if use_delta:
            try:
                transfer_delta(ssh, remote, Path(bundle), timeout=upload_timeout)
                delta_ready = True
            except Exception:
                # Parser/SSH errors may contain private data. Never echo exceptions.
                report("delta", "fallback", reason="delta_failed")
                run_stage("delta_reset", ssh + [f"rm -rf -- {remote}/delta-manifest.json {remote}/blobs {remote}/.delta-release"],
                          timeout=30)
        if artifact_url and not delta_ready:
            # The short-lived URL travels over encrypted stdin, never argv or CI output.
            with tempfile.TemporaryFile() as payload:
                payload.write(json.dumps({"url": artifact_url}).encode())
                payload.seek(0)
                try:
                    run_stage("download_artifact", ssh + [f"python3 -u {remote}/download-artifact.py {remote}"],
                              stdin=payload, timeout=upload_timeout)
                except DeploymentFailure:
                    if release is None or not release.is_file():
                        raise
                    report("download_artifact", "fallback", reason="artifact_failed")
                    upload_release(ssh, remote, release, timeout=upload_timeout)
        elif use_delta and not delta_ready:
            upload_release(ssh, remote, release, timeout=upload_timeout)
        run_stage("activate", ssh + [f"python3 -u {remote}/remote.py {remote}"], timeout=activate_timeout)
    finally:
        try:
            run_stage("cleanup", ssh + [f"rm -rf -- {remote}"], timeout=30)
        except DeploymentFailure:
            # A cleanup failure must not obscure the failed phase or a healthy deployment.
            report("cleanup", "warning", reason="remote_cleanup_incomplete")


def timeout_setting(name):
    value = os.environ.get(name, "600")
    if not value.isdigit() or not 30 <= int(value) <= 900:
        raise DeploymentFailure("configuration: invalid_timeout")
    return int(value)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def artifact_url():
    """Exchange the job token for a temporary, read-only artifact download URL."""
    repository = os.environ["GITHUB_REPOSITORY"]
    run = os.environ["GITHUB_RUN_ID"]
    sha = os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not run.isdigit() or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise DeploymentFailure("artifact_url: invalid_release_identity")
    headers = {"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
               "Accept": "application/vnd.github+json", "User-Agent": "FastDeploy"}
    opener = urllib.request.build_opener(NoRedirect())
    base = f"https://api.github.com/repos/{repository}/actions"
    report("artifact_url", "start")
    try:
        with opener.open(urllib.request.Request(f"{base}/runs/{run}/artifacts?per_page=100", headers=headers), timeout=30) as response:
            artifacts = json.load(response)["artifacts"]
        artifact = next((item for item in artifacts if item["name"] == os.environ.get("ARTIFACT_NAME", f"release-{sha}") and not item["expired"]), None)
        if not artifact:
            raise DeploymentFailure("artifact_url: artifact_not_found")
        try:
            opener.open(urllib.request.Request(f"{base}/artifacts/{int(artifact['id'])}/zip", headers=headers), timeout=30)
        except urllib.error.HTTPError as response:
            if response.code != 302:
                raise DeploymentFailure(f"artifact_url: api_status_{response.code}") from None
            url = response.headers["Location"]
        else:
            raise DeploymentFailure("artifact_url: unexpected_response")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password or not (parsed.hostname or "").endswith((".blob.core.windows.net", ".actions.githubusercontent.com")):
            raise DeploymentFailure("artifact_url: untrusted_download_origin")
    except DeploymentFailure:
        raise
    except Exception as error:
        raise DeploymentFailure("artifact_url: request_failed") from error
    report("artifact_url", "success")
    return url


def main():
    os.umask(0o077)
    bundle = Path(os.environ["BUNDLE_DIR"])
    host, user, port = (os.environ[name] for name in ("SSH_HOST", "SSH_USER", "SSH_PORT"))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]*", host):
        raise DeploymentFailure("configuration: invalid_ssh_host")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        raise DeploymentFailure("configuration: invalid_ssh_user")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise DeploymentFailure("configuration: invalid_ssh_port")
    if not os.environ["SSH_PRIVATE_KEY"].strip() or not os.environ["SSH_KNOWN_HOSTS"].strip():
        raise DeploymentFailure("configuration: ssh_credentials_missing")
    upload_timeout = timeout_setting("FASTDEPLOY_UPLOAD_TIMEOUT")
    activate_timeout = timeout_setting("FASTDEPLOY_ACTIVATE_TIMEOUT")
    has_release = (bundle / "release.tar.gz").is_file()
    use_delta = has_release and os.environ.get("FASTDEPLOY_TRANSPORT") != "full"
    url = None
    if os.environ.get("GITHUB_TOKEN") and has_release:
        try:
            url = artifact_url()
        except DeploymentFailure:
            report("artifact_url", "fallback", reason="artifact_url_unavailable")
    with tempfile.TemporaryDirectory(prefix="fastdeploy-ssh-") as directory:
        root = Path(directory)
        (root / "key").write_text(os.environ["SSH_PRIVATE_KEY"] + "\n")
        (root / "known_hosts").write_text(os.environ["SSH_KNOWN_HOSTS"] + "\n")
        config = root / "config"
        config.write_text(
            f"Host fastrd\n  HostName {host}\n  User {user}\n  Port {port}\n"
            f"  IdentityFile {root}/key\n  UserKnownHostsFile {root}/known_hosts\n"
            "  GlobalKnownHostsFile /dev/null\n  StrictHostKeyChecking yes\n"
            "  IdentitiesOnly yes\n  BatchMode yes\n  ConnectTimeout 15\n"
            "  ServerAliveInterval 15\n  ServerAliveCountMax 4\n"
            "  ForwardAgent no\n  LogLevel ERROR\n"
        )
        ssh = ["ssh", "-F", str(config), "fastrd"]
        incoming = ".local/state/fastdeploy/incoming/" + uuid.uuid4().hex
        remote = shlex.quote(incoming)
        archive = root / "bundle.tar.gz"
        report("package", "start")
        with tarfile.open(archive, "w:gz") as tar:
            for path in sorted(bundle.iterdir()):
                if not path.is_file() or path.is_symlink():
                    raise DeploymentFailure("package: invalid_bundle_entry")
                if path.name != "release.tar.gz" or not (url or use_delta):
                    tar.add(path, arcname=path.name)
            if (url or use_delta) and not (bundle / "download-artifact.py").exists():
                tar.add(Path(__file__).with_name("deploy-artifact.py"), arcname="download-artifact.py")
        report("package", "success", bytes=archive.stat().st_size,
               transport="delta" if use_delta else "https_artifact" if url else "ssh_bundle")
        transfer(ssh, remote, archive, upload_timeout=upload_timeout, activate_timeout=activate_timeout,
                 artifact_url=url, bundle=bundle)
        report("deploy", "success")


if __name__ == "__main__":
    try:
        main()
    except DeploymentFailure as error:
        raise SystemExit(f"FastDeploy: {error}")
    except Exception as error:
        # Exception messages and tracebacks may contain credentials or commands.
        report("deploy", "failed", reason="unexpected_error", error_type=type(error).__name__)
        raise SystemExit("FastDeploy: unexpected_error; private output withheld")
