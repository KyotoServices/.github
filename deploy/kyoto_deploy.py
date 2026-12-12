"""Release tree staging and recovery shared by the web and systemd jobs."""

from contextlib import closing
import glob
import json
import re
import time
import uuid

from deploy_artifact import PRIVATE, check_hold, load_library


def approved(kind, key, host):
    item = json.loads((PRIVATE / "inventory.json").read_text(encoding="utf-8"))[kind][key]
    if item["host"] != host:
        raise ValueError("Destination differs from the installed runner inventory")
    return item


def single(pattern):
    matches = glob.glob(pattern) if pattern else []
    if len(matches) != 1:
        raise ValueError("Expected exactly one release archive")
    return matches[0]


def swap(kd, ssh, source, dest, backup):
    # Preserve the live tree until staging has completed. If the second
    # rename fails, immediately put the original directory back.
    kd.run(ssh, f"""set -e
test -d {source} && test ! -L {source} || exit 1
test -d {dest} && test ! -L {dest} || exit 1
test ! -e {backup}
mv -T {dest} {backup}
if ! mv -T {source} {dest}; then mv -T {backup} {dest}; exit 1; fi""")


def release_tree(host, dest, local, prepare, verify):
    """Only existing reviewed installations are eligible for a release."""
    if not re.fullmatch(r"/(?:home|var/www)/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*", dest):
        raise ValueError("Invalid release path")
    kd = load_library()
    token = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex
    staging = dest + ".stage-" + token
    backup = dest + ".bak-" + token
    with closing(kd.connect(host)) as ssh:
        check_hold(kd, ssh)
        if local is None:
            _, out, _ = kd.run(ssh, f"ls -1d {dest}.bak-* 2>/dev/null | LC_ALL=C sort | tail -1")
            previous = out.strip()
            if not re.fullmatch(re.escape(dest) + r"\.bak-\d{8}-\d{6}(?:-[a-f0-9]{32})?", previous):
                raise RuntimeError("No valid release backup")
            kd.run(ssh, f"test -d {previous} && test ! -L {previous} && cp -a {previous} {staging}")
        else:
            kd.upload_dir(ssh, str(local), staging)
        prepare(kd, ssh, staging)
        check_hold(kd, ssh)
        swap(kd, ssh, staging, dest, backup)
        try:
            verify(kd, ssh)
        except Exception:
            print("Verification failed. Restoring the previous tree.")
            swap(kd, ssh, backup, dest, dest + ".failed-" + token)
            verify(kd, ssh)
            raise
        print("Verified release tree", dest)


def stable_pid(kd, ssh, unit):
    _, out, _ = kd.run(ssh, f"systemctl is-active --quiet {unit} && systemctl show -p MainPID --value {unit}")
    pid = int(out.strip())
    if pid <= 0:
        raise RuntimeError("Service has no active process")
    return pid
