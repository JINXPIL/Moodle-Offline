import unittest

import _root  # noqa: F401
from scripts import update_release_history as history


def release(tag, *, body="A new feature", assets=(), draft=False, prerelease=False):
    return {
        "tag_name": tag,
        "published_at": "2026-12-09T14:00:00Z",
        "body": body,
        "assets": [{"name": name, "state": "uploaded"} for name in assets],
        "draft": draft,
        "prerelease": prerelease,
    }


class ReleaseHistoryTest(unittest.TestCase):
    def test_selects_public_stable_releases_after_manual_history(self):
        rows = history.published_releases([
            release("v1.35.1"), release("v1.39.9"), release("v1.39.10"),
            release("v1.40.0", draft=True), release("v1.41.0", prerelease=True),
        ])
        self.assertEqual([row["tag_name"] for row in rows], ["v1.39.10", "v1.39.9"])

    def test_edited_release_and_new_package_replace_the_existing_row(self):
        name = "MoodleOffline-macos-arm64.zip"
        repo = "JINXPIL/Moodle-Offline"
        original = "Intro\n\n" + history.START + "\n" + history.END + "\n\n## 1.35.1 — archive\n"
        for language in ("ru", "en"):
            with self.subTest(language=language):
                before = history.release_section([release("v1.39.4", assets=[name])], repo, language)
                after = history.release_section([
                    release("v1.39.4", body="Fixed | export", assets=[name, name + ".sha256"]),
                ], repo, language)
                self.assertIn("0/8", before)
                self.assertIn("macOS Apple Silicon", before)
                self.assertIn("1/8", after)
                self.assertNotIn("macOS Apple Silicon", after)
                first = history.replace_section(original, before)
                updated = history.replace_section(first, after)
                self.assertIn(r"Fixed \| export", updated)
                self.assertEqual(updated.count("releases/tag/v1.39.4"), 1)
                self.assertTrue(updated.endswith("## 1.35.1 — archive\n"))
                self.assertEqual(history.replace_section(updated, after), updated)


if __name__ == "__main__":
    unittest.main()
