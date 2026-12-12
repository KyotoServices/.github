"""Ship a complete static or server-rendered web application."""

import argparse
from pathlib import Path, PurePosixPath
import re
import tempfile
import time
import zipfile

import kyoto_deploy as release


def web_root(root, ssr):
    expected = ["browser/index.csr.html", "server/server.mjs"] if ssr else ["index.html"]
    # Static prerendered routes each contain index.html. Never promote one
    # route to the site root just because the real root was omitted.
    if all((root / name).is_file() for name in expected):
        return root
    contents = list(root.iterdir())
    if len(contents) == 1 and all((contents[0] / name).is_file() for name in expected):
        return contents[0]
    raise ValueError("Release archive is incomplete or ambiguous for this site")


def deploy(args, site, source):
    unit = site.get("unit")
    domain = args.domain

    def prepare(kd, ssh, stage):
        files = ["browser/index.csr.html", "server/server.mjs"] if unit else ["index.html"]
        for name in files:
            kd.run(ssh, f"test -s {stage}/{name}")
        kd.run(ssh, f"nginx -t && chmod -R a+rX {stage}")

    def verify(kd, ssh):
        if unit:
            kd.restart_service(ssh, unit)
            pid = release.stable_pid(kd, ssh, unit)
            for _ in range(30):
                code, _, _ = kd.run(ssh, f"set -o pipefail; curl -fsS --max-time 5 -H 'Host: {domain}' "
                                     f"http://127.0.0.1:{site['port']}/ | grep 'ng-server-context' >/dev/null",
                                     check=False)
                if not code:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("SSR did not become ready")
        kd.run(ssh, "nginx -t && systemctl reload nginx")
        marker = "ng-server-context" if unit else "<html"
        kd.run(ssh, f"set -o pipefail; curl -fsSL --max-time 15 --resolve {domain}:443:127.0.0.1 "
                    f"https://{domain}/ | grep -i '{marker}' >/dev/null")
        if unit and release.stable_pid(kd, ssh, unit) != pid:
            raise RuntimeError("SSR process restarted during verification")

    release.release_tree(args.host, args.web_dir, source, prepare, verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--web-dir", required=True)
    parser.add_argument("--artifact")
    parser.add_argument("--domain")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    site = release.approved("sites", args.web_dir, args.host)
    actual = PurePosixPath(args.web_dir).name
    args.domain = args.domain or actual
    if args.domain != actual or not re.fullmatch("[A-Za-z0-9.-]+", actual):
        parser.error("Domain differs from the installed site")
    if args.rollback:
        return deploy(args, site, None)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(release.single(args.artifact)) as archive:
            for name in archive.namelist():
                if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or "\\" in name:
                    raise ValueError("Unexpected archive path")
            archive.extractall(tmp)
        deploy(args, site, web_root(Path(tmp), bool(site.get("unit"))))


if __name__ == "__main__":
    main()
