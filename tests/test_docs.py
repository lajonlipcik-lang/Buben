import unittest

from scripts.make_docs import ROOT, render


class DocsTests(unittest.TestCase):
    def test_interfaces_md_matches_code(self):
        saved = (ROOT / "docs/interfaces.md").read_text(encoding="utf-8")
        self.assertEqual(saved, render())
        self.assertNotIn("{{", saved)
