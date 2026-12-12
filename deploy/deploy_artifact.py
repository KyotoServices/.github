#!/usr/bin/env python3
"""Install or restore a plugin on the exact fleet approved in the runner inventory."""

import argparse
from contextlib import ExitStack, redirect_stdout
import glob
import hashlib
import importlib.util
import io
import json
from pathlib import Path, PurePosixPath
import re
import shlex

HERE = Path(__file__).resolve().parent
PRIVATE = HERE / "private"
FIELDS = ("host", "remote_dir", "log_path")


def load_library():
    # The private controller supplies the same panel, Redis and upload logic
    # as local deployments. Never fall back to the old public Docker helper.
    spec = importlib.util.spec_from_file_location("panel_deploy", PRIVATE / "kyoto_deploy.py")
    kd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kd)
    return kd


def targets_for(plugin, requested, inventory):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", plugin):
        raise ValueError("Invalid plugin name")
    approved = inventory[plugin]
    def keys(items):
        return sorted(tuple(t[k] for k in FIELDS) for t in items)
    if not approved or keys(approved) != keys(requested):
        raise ValueError("Release destinations differ from the installed inventory")
    seen = set()
    for t in approved:
        base = PurePosixPath(t["remote_dir"]).parent
        if (base.name in seen or t["remote_dir"] != str(base / "plugins")
                or t["log_path"] != str(base / "logs/latest.log")
                or not re.fullmatch(r"/var/lib/[a-z]+/volumes/[0-9a-f-]{36}", str(base))):
            raise ValueError("Duplicate or invalid volume in inventory")
        seen.add(base.name)
    return approved


def select_jar(pattern, plugin):
    jars = [Path(p) for p in glob.glob(pattern)
            if not p.endswith(("-plain.jar", "-sources.jar", "-javadoc.jar"))]
    if len(jars) != 1 or not re.fullmatch(re.escape(plugin) + r"-[A-Za-z0-9_.+-]+\.jar",
                                          jars[0].name, re.I):
        raise ValueError("Expected exactly one matching release jar")
    return jars[0]


def files(kd, ssh, target, plugin, mode, name="", checksum=""):
    args = shlex.join(["python3", "-I", "-", target["remote_dir"], plugin, mode, name, checksum])
    program = (HERE / "plugin_files.py").read_text(encoding="utf-8")
    # Avoid printing a copy of the helper and remote paths for each volume.
    with redirect_stdout(io.StringIO()):
        status, out, err = kd.run(ssh, args + " <<'PY'\n" + program + "\nPY", check=False)
    if status:
        raise RuntimeError(f"{mode} failed: {err.strip().splitlines()[-1:]}")
    return json.loads(out)


def check_hold(kd, control):
    kd.assert_deploy_not_held(control)
    status, out, _ = kd._redis_cli(control, "EXISTS " + kd.TEST_HOLD_KEY)
    if status or out.strip() != "0":
        raise RuntimeError("Deploy hold active or Redis unavailable")


def start(kd, ssh, t, plugin):
    directory, log = t["remote_dir"], t["log_path"]
    if not kd.is_server_running(ssh, directory):
        if t.get("skip_restart_if_stopped"):
            print("Stopped pool member remains staged until its next start")
            return
        raise RuntimeError("Target stopped unexpectedly")
    kd.restart_via_panel_or_docker(ssh, kd.extract_uuid(directory)[:8], directory,
                                   log_path=log, host=t["host"])
    marker = "Loaded plugin " if plugin == "kyotoproxy" else "Enabling "
    required = ["Done (", marker + plugin]
    if plugin == "CheatBreaker":
        required.extend(["Registered PacketEvents listener", "CheatBreaker enabled with"])
    if plugin == "kyotoproxy":
        required.append(r"\[version-gate\] ENABLED:")
    for line in required:
        if not kd.wait_for_log_match(ssh, log, line, line, timeout_seconds=180, poll_interval=3):
            raise RuntimeError(f"Missing startup marker: {line}")
    failures = f"Refusing to load plugin|Ambiguous plugin name|Error occurred while enabling {plugin}|Disabling {plugin}"
    kd.run(ssh, f"grep -aiEq {shlex.quote(failures)} {shlex.quote(log)}; test $? -eq 1")


def deploy(kd, targets, plugin, jar, *, rollback=False, inspect=False, from_sha256=None):
    name = jar.name if jar else ""
    checksum = hashlib.sha256(jar.read_bytes()).hexdigest() if jar else ""
    with ExitStack() as stack:
        control = kd.connect(kd.REDIS_HOST)
        stack.callback(control.close)
        clients = {}
        if not inspect:
            check_hold(kd, control)
            kd.scaler_pause(control, "plugin-release")
            stack.callback(kd.scaler_unpause, control)
        plans = []
        # Fail before any volume changes if credentials, an installed jar,
        # or a required rollback point are missing on any host.
        for t in targets:
            host = t["host"]
            if host not in clients:
                clients[host] = kd.connect(host)
                stack.callback(clients[host].close)
            ssh = clients[host]
            kd.extract_uuid(t["remote_dir"])
            if not t.get("skip_restart_if_stopped") and not kd.is_server_running(ssh, t["remote_dir"]):
                raise RuntimeError("Required target is stopped")
            info = files(kd, ssh, t, plugin, "inspect")
            print(f"{plugin}: {info['name']} {info['sha256']}")
            plans.append((t, info))
        if inspect:
            return
        if rollback:
            # A failed rollout may have stopped after any target. Never roll
            # an untouched machine back a second release.
            affected = [(t, info) for t, info in plans if info["sha256"] == from_sha256]
            if not affected:
                raise RuntimeError("No installed jar matches the rollback source")
            for t, _ in affected:
                files(kd, clients[t["host"]], t, plugin, "check-rollback")
            print(f"Restoring {len(affected)} of {len(plans)} targets with matching digest")
            plans = affected
        if jar:
            for t, _ in plans:
                check_hold(kd, control)
                host = t["host"]
                staged = f"{t['remote_dir']}/.{name}.pending"
                updated = kd.upload_file(clients[host], str(jar), staged)
                if updated is not clients[host]:
                    stack.callback(updated.close)
                    clients[host] = updated
                kd.run(updated, f"echo {shlex.quote(checksum + '  ' + staged)} | sha256sum -c -")
        for t, prior in plans:
            check_hold(kd, control)
            ssh = clients[t["host"]]
            files(kd, ssh, t, plugin, "verify", prior["name"], prior["sha256"])
            result = files(kd, ssh, t, plugin, "rollback" if rollback else "install", name, checksum)
            check_hold(kd, control)
            start(kd, ssh, t, plugin)
            files(kd, ssh, t, plugin, "verify", result["name"], result["sha256"])
            print(f"Verified {plugin} {result['sha256']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-name", required=True)
    parser.add_argument("--targets", required=True)
    parser.add_argument("--from-sha256", help="Installed release digest to roll back")
    parser.add_argument("--log-pattern", help="Accepted for workflow compatibility. Markers follow plugin type.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--artifact")
    action.add_argument("--rollback", action="store_true")
    action.add_argument("--inspect", action="store_true")
    args = parser.parse_args()
    if args.rollback and not re.fullmatch("[0-9a-f]{64}", args.from_sha256 or ""):
        parser.error("--rollback requires --from-sha256 for the release being reverted")
    inventory = json.loads((PRIVATE / "inventory.json").read_text(encoding="utf-8"))["plugins"]
    targets = targets_for(args.plugin_name, json.loads(args.targets), inventory)
    jar = select_jar(args.artifact, args.plugin_name) if args.artifact else None
    deploy(load_library(), targets, args.plugin_name, jar, rollback=args.rollback, inspect=args.inspect,
           from_sha256=args.from_sha256)


if __name__ == "__main__":
    main()
