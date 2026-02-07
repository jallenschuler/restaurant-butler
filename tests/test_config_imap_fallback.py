import os
import tempfile
import unittest
from unittest.mock import patch

from src.config import load_config


class TestConfigImapFallback(unittest.TestCase):
    def _write_min_config(self, directory: str) -> str:
        path = os.path.join(directory, "config.yaml")
        with open(path, "w") as f:
            f.write(
                "restaurants: []\n"
                "notifications:\n"
                "  email:\n"
                "    enabled: false\n"
            )
        return path

    def test_imap_falls_back_to_smtp_when_empty_strings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._write_min_config(td)

            env = {
                "OPENTABLE_EMAIL": "user@example.com",
                "SMTP_EMAIL": "smtp-inbox@example.com",
                "SMTP_PASSWORD": "app-password",
                # Common pattern: placeholders present but empty, which should not override fallback
                "IMAP_HOST": "",
                "IMAP_USER": "",
                "IMAP_PASSWORD": "",
            }

            with patch.dict(os.environ, env, clear=False), patch("src.config.load_dotenv"):
                cfg = load_config(config_path=cfg_path)

            self.assertEqual(cfg.credentials.imap_host, "imap.gmail.com")
            self.assertEqual(cfg.credentials.imap_user, "smtp-inbox@example.com")
            self.assertEqual(cfg.credentials.imap_password, "app-password")

    def test_imap_overrides_are_respected_when_non_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._write_min_config(td)

            env = {
                "OPENTABLE_EMAIL": "user@example.com",
                "SMTP_EMAIL": "smtp-inbox@example.com",
                "SMTP_PASSWORD": "app-password",
                "IMAP_HOST": "imap.example.com",
                "IMAP_USER": "imap-user@example.com",
                "IMAP_PASSWORD": "imap-password",
            }

            with patch.dict(os.environ, env, clear=False), patch("src.config.load_dotenv"):
                cfg = load_config(config_path=cfg_path)

            self.assertEqual(cfg.credentials.imap_host, "imap.example.com")
            self.assertEqual(cfg.credentials.imap_user, "imap-user@example.com")
            self.assertEqual(cfg.credentials.imap_password, "imap-password")

