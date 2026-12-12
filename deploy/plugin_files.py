"""Per-volume plugin swap. Runs on the game host, or in a temporary test directory."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply(directory, plugin, mode, name="", expected=""):
    root = Path(directory)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", plugin) or root.is_symlink():
        raise ValueError("Invalid plugin or directory")
    pattern = re.compile(re.escape(plugin) + r"(?:-[A-Za-z0-9_+.-]+)?\.jar", re.I)

    def installed():
        jars = [p for p in root.iterdir() if pattern.fullmatch(p.name)]
        if len(jars) != 1:
            raise RuntimeError(f"Expected one installed {plugin} jar, found {len(jars)}")
        return jars[0]

    current = installed()
    active = {"name": current.name, "sha256": digest(current)}
    if mode == "inspect":
        return active
    if mode == "verify":
        if active != {"name": name, "sha256": expected}:
            raise RuntimeError("Installed jar differs from intended artifact")
        return active

    state = root / (".release-" + plugin.lower())
    if state.is_symlink():
        raise ValueError("Invalid state directory")
    if mode in ("rollback", "check-rollback"):
        pointer = state / ("previous-" + active["sha256"] + ".json")
        if pointer.is_symlink() or not pointer.is_file():
            raise RuntimeError("No rollback record for the installed checksum")
        record = json.loads(pointer.read_text(encoding="utf-8"))
        if record["replaced_by"] != active:
            raise RuntimeError("Active jar changed since this deployment")
        name, expected = record["name"], record["sha256"]
        if not re.fullmatch("[0-9a-f]{64}", expected):
            raise ValueError("Invalid backup checksum")
        source = state / expected
    elif mode == "install":
        source = root / ("." + name + ".pending")
    else:
        raise ValueError("Unknown action")
    if not pattern.fullmatch(name) or digest(source) != expected:
        raise RuntimeError("Artifact name or checksum mismatch")
    candidate = {"name": name, "sha256": expected}
    if mode == "check-rollback":
        return candidate
    if active == candidate:
        if mode == "install":
            source.unlink()
        return active  # A retry must preserve the previous rollback point.

    state.mkdir(mode=0o700, exist_ok=True)
    backup = state / active["sha256"]
    tmp = state / uuid.uuid4().hex
    try:
        if not backup.exists():
            shutil.copy2(current, tmp)
            os.replace(tmp, backup)
        if digest(backup) != active["sha256"]:
            raise RuntimeError("Backup verification failed")
        # A failed swap must not overwrite the running build's rollback record.
        pointer = state / ("previous-" + expected + ".json")
        tmp.write_text(json.dumps(dict(active, replaced_by=candidate)), encoding="utf-8")
        os.replace(tmp, pointer)
        if mode == "rollback":
            shutil.copy2(source, tmp)
            source = tmp
        dest = root / name
        if current == dest:
            os.replace(source, dest)
        else:
            retired = state / ("retired-" + uuid.uuid4().hex)
            os.replace(current, retired)
            try:
                os.replace(source, dest)
            except BaseException:
                os.replace(retired, current)
                raise
            retired.unlink()
        remap = root / ".paper-remapped"
        if remap.is_dir() and not remap.is_symlink():
            for cached in remap.iterdir():
                if pattern.fullmatch(cached.name):
                    cached.unlink()
        return apply(directory, plugin, "verify", name, expected)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    print(json.dumps(apply(*sys.argv[1:])))
