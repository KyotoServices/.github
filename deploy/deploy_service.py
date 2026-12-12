"""Stage, swap and verify an installDist archive for an approved service."""

import argparse
import json
from pathlib import Path, PurePosixPath
import shlex
import tarfile
import tempfile
import time

import kyoto_deploy as release


def api_ready(response):
    try:
        body, code = response.strip().rsplit("\n", 1)
        return code == "401" and json.loads(body).get("success") is False
    except (ValueError, AttributeError):
        return False


def verify_service(kd, ssh, name, service):
    log = service.get("log")
    if log:
        offset = kd.log_offset(ssh, log)
        if offset <= 0:
            raise RuntimeError("Cannot establish an absolute log baseline")
    kd.restart_service(ssh, name)
    pid = release.stable_pid(kd, ssh, name)
    if log:
        for pattern in ["KyotoBot ready", "Provisioned [1-9][0-9]* rank role",
                        "Reconciling [1-9][0-9]* linked Discord member"]:
            if not kd.wait_for_log_since(ssh, log, offset, pattern, pattern, timeout_seconds=180):
                raise RuntimeError("Missing post-start integration marker")
    else:
        endpoint = f"http://127.0.0.1:{service['port']}/api/auth/session"
        for _ in range(30):
            rc, body, _ = kd.run(ssh, f"curl -sS --max-time 4 -w '\\n%{{http_code}}' {endpoint}", check=False)
            if not rc and api_ready(body):
                break
            time.sleep(3)
        else:
            raise RuntimeError("Missing API unauthenticated session response")
    time.sleep(5)
    if release.stable_pid(kd, ssh, name) != pid:
        raise RuntimeError("Process restarted during the health check")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("host", "service-name", "inner-dir", "extract-dir"):
        parser.add_argument("--" + key, required=True)
    # Health endpoints and log patterns are pinned in the installed controller.
    for key in ("artifact", "app-dir", "http-check", "log-path", "log-ready"):
        parser.add_argument("--" + key)
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    name = args.service_name
    service = release.approved("services", name, args.host)
    dest = args.app_dir or str(PurePosixPath(args.extract_dir, args.inner_dir))
    if dest != service["dest"] or name != args.inner_dir:
        parser.error("Service destination differs from the approved install")

    def prepare(kd, ssh, stage):
        launcher = shlex.quote(f"{stage}/bin/{name}")
        kd.run(ssh, f"test -s {launcher} && test -d {stage}/lib && chmod +x {launcher}")

    def verify(kd, ssh):
        verify_service(kd, ssh, name, service)

    if args.rollback:
        return release.release_tree(args.host, dest, None, prepare, verify)
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(release.single(args.artifact), "r:gz") as archive:
            if any(not (item.isfile() or item.isdir()) for item in archive.getmembers()):
                raise ValueError("Expected regular files and directories only")
            archive.extractall(tmp, filter="data")
        source = Path(tmp, args.inner_dir)
        if not (source / "bin" / name).is_file() or not list((source / "lib").glob("*.jar")):
            raise ValueError("Missing installDist launcher or libraries")
        release.release_tree(args.host, dest, source, prepare, verify)


if __name__ == "__main__":
    main()
