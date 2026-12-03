"""Daily resets follow the 5 PM New York FX market close."""

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import main


def utc(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


class TradingDayTests(unittest.TestCase):
    def test_us_winter_close_is_1am_nairobi(self):
        # 17:00 EST = 22:00 UTC = 01:00 EAT the next day.
        self.assertEqual(main.trading_day_str(utc(2026, 12, 3, 21, 59)), "2026-12-03")
        self.assertEqual(main.trading_day_str(utc(2026, 12, 3, 22, 0)), "2026-12-04")

    def test_us_summer_close_is_midnight_nairobi(self):
        # 17:00 EDT = 21:00 UTC = 00:00 EAT the next day.
        self.assertEqual(main.trading_day_str(utc(2026, 7, 15, 20, 59)), "2026-07-15")
        self.assertEqual(main.trading_day_str(utc(2026, 7, 15, 21, 0)), "2026-07-16")

    def test_dst_start_keeps_the_new_york_close(self):
        # DST begins 2026-03-08. The close after a loss on the 7th is 17:00 EDT.
        self.assertEqual(
            main.next_daily_reset_utc(utc(2026, 3, 7, 23, 0)),
            datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc),
        )

    def test_dst_end_keeps_the_new_york_close(self):
        # DST ends 2026-11-01. The close after a loss on the 31st is 17:00 EST.
        self.assertEqual(
            main.next_daily_reset_utc(utc(2026, 10, 31, 23, 0)),
            datetime(2026, 11, 1, 22, 0, tzinfo=timezone.utc),
        )


class NextResetTests(unittest.TestCase):
    def test_next_close_later_the_same_day(self):
        self.assertEqual(
            main.next_daily_reset_utc(utc(2026, 12, 3, 12, 0)),
            datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc),
        )

    def test_next_close_after_the_boundary(self):
        self.assertEqual(
            main.next_daily_reset_utc(utc(2026, 12, 3, 23, 0)),
            datetime(2026, 12, 4, 22, 0, tzinfo=timezone.utc),
        )


class MaybeResetDayTests(unittest.TestCase):
    def test_rollover_clears_state_and_queues_unblock(self):
        acc = main.AccountState(login="26899785")
        acc.last_reset_date = "2026-12-03"
        acc.daily_loss_count = main.MAX_LOSSES_PER_DAY
        acc.rule_state.already_blocked = True
        acc.rule_state.day_start_balance = 1000.0
        acc.loss_limit_alerted = True
        with patch.object(main, "today_str", return_value="2026-12-04"), \
                patch.object(main, "persist_account") as persist:
            main.maybe_reset_day(acc)
        self.assertEqual(acc.last_reset_date, "2026-12-04")
        self.assertEqual(acc.daily_loss_count, 0)
        self.assertFalse(acc.rule_state.already_blocked)
        self.assertEqual(acc.rule_state.day_start_balance, 0)
        self.assertFalse(acc.loss_limit_alerted)
        self.assertIn("UNBLOCK", acc.queue)
        persist.assert_called_once_with(acc)

    def test_same_trading_day_leaves_state_alone(self):
        acc = main.AccountState(login="26899785")
        acc.last_reset_date = "2026-12-04"
        acc.daily_loss_count = 1
        with patch.object(main, "today_str", return_value="2026-12-04"), \
                patch.object(main, "persist_account") as persist:
            main.maybe_reset_day(acc)
        self.assertEqual(acc.daily_loss_count, 1)
        self.assertEqual(acc.queue, [])
        persist.assert_not_called()


class RemovalLockTests(unittest.TestCase):
    def test_lock_clears_when_the_trading_day_changes(self):
        acc = main.AccountState(login="26899785")
        acc.last_loss_time = utc(2026, 12, 3, 12, 0)
        with patch.object(main, "today_str", return_value="2026-12-03"):
            self.assertTrue(main.is_in_losing_period(acc))
        with patch.object(main, "today_str", return_value="2026-12-04"):
            self.assertFalse(main.is_in_losing_period(acc))

    def test_unlock_time_is_the_next_close_in_eat(self):
        acc = main.AccountState(login="26899785")
        acc.last_loss_time = utc(2026, 12, 3, 12, 0)
        with patch.object(main, "today_str", return_value="2026-12-03"):
            self.assertEqual(
                main.removal_unlocks_at(acc),
                "2026-12-04 01:00 EAT (next market close)",
            )


if __name__ == "__main__":
    unittest.main()
