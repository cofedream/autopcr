"""账号元数据读写（use_client=False）不初始化 SDK 客户端，且锁总能释放。"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from autopcr.module.accountmgr import Account, AccountData


class FakeClient:
    def __init__(self):
        self.config = None
        self.entered = False
        self.exited = False

    def set_config(self, config):
        self.config = config

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True


class AccountUseClientTests(unittest.IsolatedAsyncioTestCase):
    def _make_account(self, tmpdir, use_client):
        filename = os.path.join(tmpdir, "alias.json")
        with open(filename, "w") as f:
            f.write(AccountData().to_json())
        parent = SimpleNamespace(path=lambda account: filename)
        return Account(parent, "12345", "alias", use_client=use_client)

    async def test_metadata_only_enter_skips_client(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            account = self._make_account(tmpdir, use_client=False)
            with patch.object(
                Account,
                "get_client",
                side_effect=AssertionError("use_client=False 不应初始化客户端"),
            ):
                async with account as mgr:
                    self.assertIsNone(mgr.client)
                    mgr.data.config["changed"] = True
            self.assertFalse(account._lck.locked())
            with open(account._filename) as f:
                saved = AccountData.from_json(f.read())
            self.assertTrue(saved.config["changed"])

    async def test_enter_failure_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            account = self._make_account(tmpdir, use_client=True)

            async def fail(self):
                raise RuntimeError("尚无凭据")

            with patch.object(Account, "get_client", fail):
                with self.assertRaises(RuntimeError):
                    async with account:
                        pass
            self.assertFalse(account._lck.locked())
            self.assertFalse(account._lock_acquired)

    async def test_client_account_enters_exits_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            account = self._make_account(tmpdir, use_client=True)
            client = FakeClient()

            async def get_client(self):
                return client

            with patch.object(Account, "get_client", get_client):
                async with account as mgr:
                    self.assertIs(mgr.client, client)
                    self.assertTrue(account._lck.locked())
                    mgr.data.config["changed"] = True
            self.assertTrue(client.entered)
            self.assertTrue(client.exited)
            self.assertFalse(account._lck.locked())


if __name__ == "__main__":
    unittest.main()
