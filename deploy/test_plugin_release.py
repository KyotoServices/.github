"""Offline rehearsal. No SSH connections or running services."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

import deploy_artifact as release
import plugin_files as jars


def sha(value):
    return hashlib.sha256(value).hexdigest()


def target():
    base = "/var/lib/pelican/volumes/" + str(uuid.uuid4())
    return dict(host="fixture", remote_dir=base + "/plugins", log_path=base + "/logs/latest.log")


class SwapTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.old = self.root / "Plugin-1.jar"
        self.old.write_bytes(b"old")

    def install(self, name="Plugin-2.jar", digest=None):
        (self.root / ("." + name + ".pending")).write_bytes(b"new")
        return jars.apply(self.root, "Plugin", "install", name, digest or sha(b"new"))

    def test_different_name_retry_and_restore(self):
        cache = self.root / ".paper-remapped"
        cache.mkdir()
        (cache / "Plugin-1.jar").touch()
        (cache / "PluginExtra-1.jar").touch()
        for _ in range(2):
            self.install()
        self.assertEqual([p.name for p in cache.iterdir()], ["PluginExtra-1.jar"])
        self.assertFalse(self.old.exists())
        jars.apply(self.root, "Plugin", "rollback")
        self.assertEqual(list(self.root.glob("*.jar")), [self.old])
        self.assertEqual(self.old.read_bytes(), b"old")

    def test_same_name_and_case_change(self):
        for name in [self.old.name, "plugin-3.jar"]:
            self.install(name)
            jars.apply(self.root, "Plugin", "rollback")
            self.assertEqual(self.old.read_bytes(), b"old")

    def test_changed_active_blocks_restore(self):
        self.install()
        (self.root / "Plugin-2.jar").write_bytes(b"other")
        with self.assertRaises(RuntimeError):
            jars.apply(self.root, "Plugin", "rollback")

    def test_corrupt_backup_blocks_restore(self):
        self.install()
        (self.root / ".release-plugin" / sha(b"old")).write_bytes(b"corrupt")
        with self.assertRaises(RuntimeError):
            jars.apply(self.root, "Plugin", "check-rollback")
        self.assertEqual((self.root / "Plugin-2.jar").read_bytes(), b"new")

    def test_failed_move_recovers_original(self):
        move = os.replace
        def fail(src, dst):
            if str(src).endswith(".pending"):
                raise OSError("simulated rename failure")
            move(src, dst)
        with patch.object(os, "replace", side_effect=fail), self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.old.read_bytes(), b"old")

    def test_bad_upload_or_duplicate_preserves_original(self):
        with self.assertRaises(RuntimeError):
            self.install(digest="bad")
        (self.root / "PLUGIN.jar").touch()
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(self.old.read_bytes(), b"old")

    def test_reject_other_plugin_in_record(self):
        self.install()
        path = self.root / ".release-plugin" / ("previous-" + sha(b"new") + ".json")
        record = json.loads(path.read_text())
        record["name"] = "AnotherPlugin.jar"
        path.write_text(json.dumps(record))
        with self.assertRaises(RuntimeError):
            jars.apply(self.root, "Plugin", "rollback")

    def test_ambiguous_assets(self):
        (self.root / "Plugin-2.jar").touch()
        with self.assertRaises(ValueError):
            release.select_jar(str(self.root / "*.jar"), "Plugin")


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.kd = Mock()
        self.kd.assert_deploy_not_held = Mock()
        self.kd.TEST_HOLD_KEY = "test"
        self.kd.extract_uuid.side_effect = lambda path: path.split("/")[-2]
        self.kd._redis_cli.return_value = (0, "0", "")
        self.kd.is_server_running.return_value = True
        self.kd.wait_for_log_match.return_value = True
        self.t = target()

    def test_inventory_mismatch_and_duplicate(self):
        approved = [self.t, target()]
        self.assertEqual(approved, release.targets_for("Plugin", approved[::-1], {"Plugin": approved}))
        for requested in [[self.t], [self.t, self.t]]:
            with self.assertRaises(ValueError):
                release.targets_for("Plugin", requested, {"Plugin": approved})

    def test_hold_blocks_before_pause(self):
        for reply in [(0, "1", ""), (1, "", ""), (0, "ERR", "")]:
            self.kd._redis_cli.return_value = reply
            with self.assertRaises(RuntimeError):
                release.deploy(self.kd, [self.t], "Plugin", None, rollback=True)
        self.kd.scaler_pause.assert_not_called()
        self.kd.upload_file.assert_not_called()

    def test_stopped_pool_target_stays_stopped(self):
        self.kd.is_server_running.return_value = False
        release.start(self.kd, Mock(), dict(self.t, skip_restart_if_stopped=True), "Plugin")
        with self.assertRaises(RuntimeError):
            release.start(self.kd, Mock(), self.t, "Plugin")
        self.kd.restart_via_panel_or_docker.assert_not_called()

    def test_partial_rollback_only_changes_matching_target(self):
        old = dict(name="Plugin-1.jar", sha256=sha(b"old"))
        new = dict(name="Plugin-2.jar", sha256=sha(b"new"))
        with patch.object(release, "files", side_effect=[new, old, old, new, old, old]) as calls:
            release.deploy(self.kd, [self.t, target()], "Plugin", None,
                           rollback=True, from_sha256=new["sha256"])
        self.assertEqual([c.args[2] for c in calls.call_args_list if c.args[4] == "rollback"], [self.t])
        self.kd.restart_via_panel_or_docker.assert_called_once()
        self.kd.scaler_unpause.assert_called_once()

    def test_missing_backup_fails_before_restart(self):
        active = dict(name="Plugin-2.jar", sha256=sha(b"new"))
        with patch.object(release, "files", side_effect=[active, active, active, RuntimeError()]):
            with self.assertRaises(RuntimeError):
                release.deploy(self.kd, [self.t, target()], "Plugin", None,
                               rollback=True, from_sha256=active["sha256"])
        self.kd.restart_via_panel_or_docker.assert_not_called()
        self.kd.scaler_unpause.assert_called_once()

    def test_missing_listener_is_failure(self):
        self.kd.wait_for_log_match.side_effect = [True, True, False]
        with self.assertRaises(RuntimeError):
            release.start(self.kd, Mock(), self.t, "CheatBreaker")


if __name__ == "__main__":
    unittest.main()
