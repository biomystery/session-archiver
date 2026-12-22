import tempfile
import unittest
from pathlib import Path
from unittest import mock

from session_archiver import config as config_mod


class TestZeroConfig(unittest.TestCase):
    def test_detect_falls_back_to_home(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(config_mod.detect_archive_base(Path(td)),
                             Path(td) / "AI-Session-Archive")

    def test_detect_prefers_cloud_folder(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "OneDrive").mkdir()
            self.assertEqual(config_mod.detect_archive_base(Path(td)),
                             Path(td) / "OneDrive" / "AI-Session-Archive")

    def test_missing_config_uses_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config_mod.load(Path(td) / "nope.toml")
            self.assertTrue(cfg.machine)
            self.assertIsNotNone(cfg.onedrive)
            self.assertIsNotNone(cfg.archive_repo)

    def test_explicit_empty_still_disables(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            p.write_text('[paths]\nonedrive = ""\narchive_repo = ""\n')
            cfg = config_mod.load(p)
            self.assertIsNone(cfg.onedrive)
            self.assertIsNone(cfg.archive_repo)


    def test_keep_raw_default_on_for_local_folder_and_can_disable(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            p.write_text(f'[paths]\nonedrive = "{td}/archive"\n')
            cfg = config_mod.load(p)
            self.assertTrue(cfg.keep_raw)
            self.assertIsNotNone(cfg.raw_dir)
            p.write_text(f'[paths]\nonedrive = "{td}/archive"\n[options]\nkeep_raw = false\n')
            cfg = config_mod.load(p)
            self.assertFalse(cfg.keep_raw)
            self.assertIsNone(cfg.raw_dir)          # no Tier 0 raw backup
            self.assertIsNotNone(cfg.norm_dir)      # norm/index/markdown unaffected
            self.assertIsNotNone(cfg.index_db)

    def test_keep_raw_defaults_off_in_cloud_folder(self):
        # Raw is unredacted: a synced cloud archive folder must not get it
        # unless the user explicitly opts in.
        cloud = Path.home() / "OneDrive" / "AI-Session-Archive"
        self.assertTrue(config_mod.is_cloud_path(cloud))
        self.assertTrue(config_mod.is_cloud_path(
            Path.home() / "Library" / "CloudStorage" / "OneDrive-Personal" / "AI-Session-Archive"))
        self.assertTrue(config_mod.is_cloud_path(
            Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "AI-Session-Archive"))
        self.assertFalse(config_mod.is_cloud_path(Path.home() / "AI-Session-Archive"))
        self.assertFalse(config_mod.is_cloud_path(None))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            # auto-detected cloud folder (no onedrive key): raw defaults off
            with mock.patch.object(config_mod, "detect_archive_base", return_value=cloud):
                cfg = config_mod.load(p)
            self.assertFalse(cfg.keep_raw)
            self.assertIsNone(cfg.raw_dir)
            # explicit opt-in wins
            p.write_text("[options]\nkeep_raw = true\n")
            with mock.patch.object(config_mod, "detect_archive_base", return_value=cloud):
                cfg = config_mod.load(p)
            self.assertTrue(cfg.keep_raw)
            self.assertIsNotNone(cfg.raw_dir)
            # pre-existing config with an explicitly chosen cloud folder and
            # no keep_raw key keeps the old behavior (doctor warns instead)
            p.write_text(f'[paths]\nonedrive = "{cloud}"\n')
            cfg = config_mod.load(p)
            self.assertTrue(cfg.keep_raw)

    def test_init_defaults_raw_off_for_cloud_folder(self):
        from session_archiver import cli
        cloud = Path.home() / "OneDrive" / "AI-Session-Archive"
        with tempfile.TemporaryDirectory() as td:
            class Args:  # minimal argparse stand-in
                config = str(Path(td) / "config.toml")
                force = False
                onedrive = None
                machine = None
                profile = "personal"
                no_raw = False
                raw = False
            with mock.patch.object(config_mod, "detect_archive_base", return_value=cloud):
                self.assertEqual(cli.cmd_init(Args()), 0)
            self.assertIn("keep_raw = false", Path(Args.config).read_text())
            Args.raw = True
            Args.force = True
            with mock.patch.object(config_mod, "detect_archive_base", return_value=cloud):
                self.assertEqual(cli.cmd_init(Args()), 0)
            self.assertIn("keep_raw = true", Path(Args.config).read_text())


if __name__ == "__main__":
    unittest.main()
