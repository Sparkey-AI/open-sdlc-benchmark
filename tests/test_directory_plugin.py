"""Tests of directory/claude, the folder the Claude directory listing is built from.

The directory accepts only text, data and image files there, and reviews every change of its text. So the
folder has no scripts and nothing in it that would need refreshing.
"""

import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FOLDER = ROOT / "directory" / "claude"
FULL_PLUGIN = ROOT / "plugins" / "sdlc-benchmark"
ACCEPTED = {".md", ".txt", ".json", ".yaml", ".yml", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"}

# What must not be in the Markdown files, with one example each that the pattern has to catch.
FORBIDDEN = {
    "a generated-section marker or comment": (r"<!--", "<!-- date-floor:start -->"),
    "a date or month": (r"\b\d{4}-\d{2}", "edition 2026-12-26"),
    "a percentage": (r"\d\s?%", "83.6% merged"),
    "a figure of two digits or more": (r"(?<![\w.])\d{2,}(?!th\b)|\d,\d{3}", "1,251 repositories"),
    "a figure with a unit": (r"(?<![\w.])\d+(\.\d+)?\s?(h|hours?|days?|lines|repositories|pull requests)\b", "5.72 h"),
    "a fenced code block": (r"^\s*(```|~~~)", "```bash"),
    "an indented code block": (r"(?:\A|\n\n)(?: {4}|\t)\S", "text\n\n    run this"),
    "a variable": (r"\$\{?\w", "$TOKEN"),
    "a character code": (r"&#?\w+;", "&#39;"),
    "a command-line option": (r"(?<![\w-])--[a-z]", "--plan"),
    "an address outside a [text](target) link": (r"(?<!\]\()https?://", "see https://sparkey.ai/"),
}


def files():
    return sorted(p for p in FOLDER.rglob("*") if not p.is_dir())


class DirectoryPluginTest(unittest.TestCase):
    def test_only_accepted_file_types(self):
        self.assertTrue(files())
        for path in files():
            with self.subTest(path.relative_to(ROOT)):
                self.assertFalse(path.is_symlink())
                # .mcp.json has the suffix .json; a name without a suffix, such as LICENSE, is not accepted.
                self.assertIn(path.suffix.lower(), ACCEPTED)
                self.assertFalse(path.stat().st_mode & 0o111, "executable")

    def test_text_has_nothing_that_goes_stale_or_is_refused(self):
        for path in (p for p in files() if p.suffix == ".md"):
            text = path.read_text(encoding="utf-8")
            for what, (pattern, _) in FORBIDDEN.items():
                with self.subTest(f"{path.relative_to(ROOT)}: {what}"):
                    found = re.search(pattern, text, re.M)
                    self.assertIsNone(found, found and text[found.start():found.start() + 60])

    def test_the_patterns_catch_their_examples(self):
        for what, (pattern, example) in FORBIDDEN.items():
            with self.subTest(what):
                self.assertRegex(example, re.compile(pattern, re.M))

    def test_manifest_is_an_update_of_the_same_plugin(self):
        mine, full = (json.loads((folder / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
                      for folder in (FOLDER, FULL_PLUGIN))
        for field in ("name", "displayName", "author", "homepage", "repository", "license", "documentationUrl",
                      "supportUrl", "privacyPolicyUrl", "termsOfServiceUrl", "icon"):
            self.assertEqual(mine[field], full[field], field)
        self.assertTrue((FOLDER / mine["icon"]).is_file())
        self.assertNotRegex(mine["description"], r"\d|https?://")

    def test_server_is_the_same_and_takes_no_credential(self):
        mine, full = (json.loads((folder / ".mcp.json").read_text(encoding="utf-8")) for folder in (FOLDER, FULL_PLUGIN))
        self.assertEqual(mine, full)
        for server in mine["mcpServers"].values():
            self.assertEqual(set(server), {"type", "url"})


if __name__ == "__main__":
    unittest.main()
