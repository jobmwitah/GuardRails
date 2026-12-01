"""Mobile history net-P/L merge tests.

Broker history stores one row per closing deal and is net of swap and
commission; a bot trade is one row per position. The mobile endpoint must use
the broker total so the app's Net P/L matches the broker statement.
"""

import unittest

import main


class BrokerNetMergeTests(unittest.TestCase):
    def test_bot_trade_uses_summed_broker_net(self):
        bot_trades = [
            {"ticket": "639015436", "profit": -32.40},
            {"ticket": "638869898", "profit": 17.48},
        ]
        broker_rows = [
            {"position_id": "639015436", "profit": -30.15, "source": "broker_bot"},
            {"position_id": "639015436", "profit": -13.75, "source": "broker_bot"},
            {"position_id": "638869898", "profit": 17.48, "source": "broker_bot"},
        ]

        main._apply_broker_net(bot_trades, broker_rows)

        self.assertAlmostEqual(bot_trades[0]["profit"], -43.90)
        self.assertAlmostEqual(bot_trades[1]["profit"], 17.48)

    def test_manual_rows_do_not_override_bot_profit(self):
        bot_trades = [{"ticket": "55", "profit": 10.0}]
        broker_rows = [
            {"position_id": "55", "profit": 9.0, "source": "broker"},
        ]

        main._apply_broker_net(bot_trades, broker_rows)

        self.assertAlmostEqual(bot_trades[0]["profit"], 10.0)

    def test_trade_without_broker_rows_keeps_ea_profit(self):
        bot_trades = [{"ticket": "77", "profit": -5.0}]
        broker_rows = [
            {"position_id": "88", "profit": -1.0, "source": "broker_bot"},
        ]

        main._apply_broker_net(bot_trades, broker_rows)

        self.assertAlmostEqual(bot_trades[0]["profit"], -5.0)


if __name__ == "__main__":
    unittest.main()
