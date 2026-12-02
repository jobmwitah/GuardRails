"""Account persistence tests for provisioner-owned lifecycle state."""

import unittest
from unittest.mock import patch

import main


class PersistAccountTests(unittest.TestCase):
    def _account(self, status):
        acc = main.AccountState(login="26899785")
        acc.platform = "mt5"
        acc.instance_status = status
        return acc

    def test_report_adopts_a_running_instance_from_the_database(self):
        acc = self._account("provisioning")
        row = {
            "instance_status": "running",
            "instance_dir": "/opt/guardrails/mt5/26899785",
            "provision_error": "",
        }
        with patch.object(main.db, "get_account", return_value=row), \
                patch.object(main.db, "upsert_account") as upsert:
            main.persist_account(acc)
        self.assertEqual(acc.instance_status, "running")
        self.assertEqual(upsert.call_args.args[11], "running")

    def test_report_keeps_provisioning_while_the_provisioner_is_working(self):
        acc = self._account("provisioning")
        row = {
            "instance_status": "provisioning",
            "instance_dir": "/opt/guardrails/mt5/26899785",
            "provision_error": "",
        }
        with patch.object(main.db, "get_account", return_value=row), \
                patch.object(main.db, "upsert_account") as upsert:
            main.persist_account(acc)
        self.assertEqual(acc.instance_status, "provisioning")
        self.assertEqual(upsert.call_args.args[11], "provisioning")

    def test_ctrader_accounts_keep_their_own_status(self):
        acc = main.AccountState(login="ctrader:49790140")
        acc.platform = "ctrader"
        acc.instance_status = "external"
        with patch.object(main.db, "get_account") as get_account, \
                patch.object(main.db, "upsert_account") as upsert:
            main.persist_account(acc)
        get_account.assert_not_called()
        self.assertEqual(upsert.call_args.args[11], "external")


if __name__ == "__main__":
    unittest.main()
