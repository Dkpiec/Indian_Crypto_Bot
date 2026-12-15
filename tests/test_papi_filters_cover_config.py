"""Guard the shipped exchange-filter file against regressions.

data/papi_filters.json is a SHIPPED source file (the papi gateway exposes no
public /exchangeInfo), not a runtime cache. The order layer needs tickSize to
price conditional/protective stops and stepSize/minQty to size orders, so a
stale copy silently disables protective stops and blocks LIMIT placement.

This test fails loudly if any pair in config.yaml is missing filters.
"""
import json
import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(REPO_ROOT, "config.yaml")
FILTERS = os.path.join(REPO_ROOT, "data", "papi_filters.json")


def _configured_pairs():
    with open(CONFIG, "r") as fh:
        return re.findall(r"- ([A-Z0-9]+)/USDT:USDT", fh.read())


class TestPapiFiltersCoverConfig(unittest.TestCase):
    def setUp(self):
        with open(FILTERS, "r") as fh:
            self.filters = json.load(fh)
        self.pairs = _configured_pairs()

    def test_config_has_pairs(self):
        self.assertTrue(self.pairs, "no pairs parsed from config.yaml")

    def test_filter_file_is_a_symbol_map(self):
        self.assertIsInstance(self.filters, dict)
        self.assertTrue(self.filters, "papi_filters.json is empty")

    def test_every_configured_pair_has_filters(self):
        missing = [
            p for p in self.pairs if f"{p}USDT" not in self.filters
        ]
        self.assertEqual(
            [], missing, f"symbols absent from papi_filters.json: {missing}"
        )

    def test_every_configured_pair_has_tick_and_step_size(self):
        """tickSize gates protective stops; stepSize/minQty gate order sizing."""
        for pair in self.pairs:
            entry = self.filters.get(f"{pair}USDT") or {}
            for key in ("tickSize", "stepSize", "minQty"):
                self.assertIn(
                    key, entry, f"{pair}USDT missing {key} in papi_filters.json"
                )
                self.assertNotIn(
                    str(entry[key]).strip(),
                    ("", "0", "0.00000000"),
                    f"{pair}USDT has empty {key}",
                )


if __name__ == "__main__":
    unittest.main()
