"""Local-only checks for systemd and site release decisions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import deploy_service
import deploy_web
import kyoto_deploy as release


class HealthTests(unittest.TestCase):
    def test_prerendered_routes_do_not_shadow_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").touch()
            (root / "history").mkdir()
            (root / "history/index.html").touch()
            self.assertEqual(root, deploy_web.web_root(root, False))

    def test_api_requires_expected_status_and_body(self):
        self.assertTrue(deploy_service.api_ready('{"success":false,"error":"expired"}\n401\n'))
        for reply in ['Not Found\n404', 'Not authorized\n401', '{"success":false}\n500',
                      '[]\n401', '{"success":true}\n401', '']:
            self.assertFalse(deploy_service.api_ready(reply))

    @patch.object(deploy_service.time, "sleep")
    def test_crash_loop_fails(self, sleep):
        kd = Mock()
        kd.run.side_effect = [(0, "101", ""), (0, '{"success":false}\n401', ""), (0, "102", "")]
        with self.assertRaises(RuntimeError):
            deploy_service.verify_service(kd, Mock(), "example", dict(port=1))

    def test_web_rejects_partial_or_ambiguous_ssr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").touch()
            self.assertEqual(root, deploy_web.web_root(root, False))
            with self.assertRaises(ValueError):
                deploy_web.web_root(root, True)
            (root / "index.html").unlink()
            for name in ["one", "two"]:
                bundle = root / name
                (bundle / "server").mkdir(parents=True)
                (bundle / "server/server.mjs").touch()
                (bundle / "browser").mkdir()
                (bundle / "browser/index.csr.html").touch()
                if name == "one":
                    self.assertEqual(bundle, deploy_web.web_root(root, True))
            with self.assertRaises(ValueError):
                deploy_web.web_root(root, True)

    def test_missing_readiness_marker_fails(self):
        kd = Mock()
        kd.log_offset.return_value = 1
        kd.run.return_value = (0, "12", "")
        kd.wait_for_log_since.return_value = []
        with self.assertRaises(RuntimeError):
            deploy_service.verify_service(kd, Mock(), "example", dict(log="/log"))

    def test_unexpected_destination_is_rejected_before_connect(self):
        for dest in ["/", "/home/a/../../data", "/var/www/some;action", "relative"]:
            with self.assertRaises(ValueError):
                release.release_tree("host", dest, None, Mock(), Mock())


@patch.object(release, "check_hold")
@patch.object(release, "load_library")
class SwapTests(unittest.TestCase):
    def test_failed_health_reinstates_original_and_fails_job(self, library, hold):
        fake = library.return_value
        verify = Mock(side_effect=[RuntimeError("unhealthy"), None])
        with patch.object(release, "swap") as swap:
            with self.assertRaisesRegex(RuntimeError, "unhealthy"):
                release.release_tree("host", "/var/www/site", "build", Mock(), verify)
        first, second = swap.call_args_list
        self.assertEqual(first.args[-1], second.args[2])
        self.assertEqual(first.args[3], second.args[3])
        self.assertEqual(verify.call_count, 2)
        fake.upload_dir.assert_called_once()

    def test_upload_failure_keeps_running_tree(self, library, hold):
        library.return_value.upload_dir.side_effect = OSError()
        with patch.object(release, "swap") as swap, self.assertRaises(OSError):
            release.release_tree("host", "/var/www/site", "build", Mock(), Mock())
        swap.assert_not_called()

    def test_directory_rollback_stages_a_copy(self, library, hold):
        kd = library.return_value
        kd.run.return_value = (0, "/var/www/site.bak-20000101-120000\n", "")
        with patch.object(release, "swap") as swap:
            release.release_tree("host", "/var/www/site", None, Mock(), Mock())
        self.assertIn("cp -a /var/www/site.bak-", kd.run.call_args.args[-1])
        self.assertIn(".stage-", swap.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
