"""Check both README entry points and their shared download instructions."""
import re
import unittest
from pathlib import Path

import _root  # noqa: F401


ROOT = Path(__file__).resolve().parent.parent
RELEASES = "https://github.com/JINXPIL/Moodle-Offline/releases/latest"


class ReadmeTest(unittest.TestCase):
    def setUp(self):
        self.ru = (ROOT / "README.md").read_text(encoding="utf-8")
        self.en = (ROOT / "README.en.md").read_text(encoding="utf-8")

    def test_language_switch_is_at_the_top(self):
        self.assertIn("**Русский** · [English](README.en.md)", "\n".join(self.ru.splitlines()[:8]))
        self.assertIn("[Русский](README.md) · **English**", "\n".join(self.en.splitlines()[:8]))

    def test_downloads_are_easy_to_find_and_match(self):
        for guide in (self.ru, self.en):
            with self.subTest(language=guide[:60]):
                self.assertIn(RELEASES, "\n".join(guide.splitlines()[:10]))
                for asset in ("MoodleOffline.exe", "MoodleOffline.apk", "MoodleOffline-linux-x86_64"):
                    self.assertIn(f"`{asset}`", guide)

    def test_local_links_and_images_exist(self):
        for guide in (self.ru, self.en):
            for target in re.findall(r"!?\[[^\]]*\]\(([^)#\s]+)(?:#[^)]*)?\)", guide):
                if not re.match(r"[a-z]+://|mailto:", target):
                    with self.subTest(target=target):
                        self.assertTrue((ROOT / target).is_file())

    def test_english_guide_and_examples(self):
        cyr = sum("а" <= c.lower() <= "я" or c.lower() == "ё" for c in self.en)
        lat = sum(c.isascii() and c.isalpha() for c in self.en)
        self.assertLess(cyr, 0.06 * (cyr + lat))
        secret = re.compile(r"sesskey=|MoodleSession=\S{6,}|Bearer\s+[A-Za-z0-9_-]{16,}|password\s*=\s*\S{4,}|api[_-]?key\s*=\s*\S{8,}", re.I)
        self.assertIsNone(secret.search(self.ru))
        self.assertIsNone(secret.search(self.en))


if __name__ == "__main__":
    unittest.main()
