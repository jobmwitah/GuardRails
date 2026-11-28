"""Dev-only checks for the public market-feed instrument mapping.

No network calls: these only assert how broker roots are translated into the
Dukascopy instrument names used by the mobile chart.
"""

import unittest

import market_data


class InstrumentMappingTests(unittest.TestCase):
    def test_wti_roots_map_to_light_crude(self):
        for root in (
            "XTIUSD",
            "WTIUSD",
            "USOIL",
            "USCRUDE",
            "WTI",
            "CRUDE",
            "CRUDEOIL",
            "OIL",
        ):
            self.assertEqual(
                market_data.instrument(root), "LIGHT.CMD/USD", root
            )

    def test_brent_roots_map_to_brent_crude(self):
        for root in ("XBRUSD", "BRENTUSD", "UKOIL", "BRENT"):
            self.assertEqual(
                market_data.instrument(root), "BRENT.CMD/USD", root
            )

    def test_broker_suffix_is_ignored_for_oil(self):
        # The EA appends the account suffix at execution time; the chart feed
        # must still resolve the root.
        for raw in ("XTIUSD.m", "XTIUSD_0", "XTIUSD.cash", "USOIL.raw"):
            self.assertEqual(
                market_data.instrument(raw), "LIGHT.CMD/USD", raw
            )

    def test_existing_mappings_are_unchanged(self):
        self.assertEqual(market_data.instrument("EURUSD"), "EUR/USD")
        self.assertEqual(market_data.instrument("XAUUSD"), "XAU/USD")
        self.assertEqual(market_data.instrument("NAS100"), "USATECH.IDX/USD")


if __name__ == "__main__":
    unittest.main(verbosity=2)
