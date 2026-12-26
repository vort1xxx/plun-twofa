"""Offline regression for 2FA's existing calls through plun's official v2 API.

Run inside plun (or with its root on PYTHONPATH). All requests and code
values are synthetic, so no account, Telegram, or Playerok access is needed.
"""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_twofa import PACKAGE, ROOT, SECRET, handlers, load, logic, storage

try:
    import requests
    from playerokapi.account import Account
    from playerokapi.enums import ItemDealDirections, ItemDealStatuses
    from playerokapi.official import API_GRAPHQL_URL
except ImportError:
    Account = None


@unittest.skipIf(Account is None, "plun with official Playerok API is required")
class OfficialApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for name, value in (("ROOT", Path(temp.name)),):
            patcher = patch.object(storage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("ItemDealDirections", ItemDealDirections),
                            ("ItemDealStatuses", ItemDealStatuses),
                            ("generate_code", Mock(return_value=("123456", 30)))):
            patcher = patch.object(handlers, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.account = Account(api_key="plk_offline_twofa_fixture", cookies="token=legacy_fixture")
        self.addCleanup(self.account._official.close)
        self.account.id = "seller"
        self.bot = SimpleNamespace(account=self.account)
        self.config = logic.validate_config({"auto_issue": True, "mappings": [
            {"item_id": "item", "item_name": "Fixture item", "label": "Fixture", "secret": SECRET}
        ]})
        storage.save_config(self.config)
        self.item = {"__typename": "MyItem", "id": "item", "name": "Fixture item", "user": {"id": "seller"}}
        self.deal = {"id": "deal", "status": "PAID", "direction": "OUT", "item": self.item,
                     "user": {"id": "buyer"}}
        self.requests = []
        self.account._official.session.request = Mock(side_effect=self.reply)
        self.event = SimpleNamespace(deal=SimpleNamespace(id="deal", status=ItemDealStatuses.PAID,
            direction=ItemDealDirections.OUT, item=SimpleNamespace(id="item", name="Fixture item"),
            user=SimpleNamespace(id="buyer")), chat=SimpleNamespace(id="chat"))

    def reply(self, method, url, **kwargs):
        self.assertEqual((method, url), ("POST", API_GRAPHQL_URL))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer plk_offline_twofa_fixture")
        self.assertNotIn("Cookie", kwargs["headers"])
        self.assertFalse(kwargs["allow_redirects"])
        query = kwargs["json"]
        operation = query["operationName"]
        self.assertIn(operation, query["query"])
        self.assertNotIn("extensions", query)
        self.requests.append(query)
        data = {"item": self.item, "deal": self.deal,
                "createChatMessage": {"id": "sent", "text": "synthetic"},
                "updateDeal": dict(self.deal, status="SENT")}
        result = requests.Response()
        result.status_code = 200
        result.url = API_GRAPHQL_URL
        result._content = json.dumps({"data": {operation: data[operation]}}).encode()
        return result

    def test_paid_event_checks_deal_then_sends_and_marks(self):
        handlers.register_deal(self.bot, self.event)
        self.assertEqual([x["operationName"] for x in self.requests], ["deal", "createChatMessage", "updateDeal"])
        self.assertEqual(self.requests[1]["variables"]["input"]["chatId"], "chat")
        self.assertIn("123456", self.requests[1]["variables"]["input"]["text"])
        self.assertEqual(self.requests[2]["variables"]["input"], {"id": "deal", "status": "SENT"})
        self.assertTrue(storage.get_state()["deals"]["deal"]["issued"])

    def test_refunded_deal_never_sends_code_or_changes_status(self):
        self.deal["status"] = "ROLLED_BACK"
        handlers.register_deal(self.bot, self.event)
        self.assertEqual([x["operationName"] for x in self.requests], ["deal", "createChatMessage"])
        self.assertNotIn("123456", self.requests[1]["variables"]["input"]["text"])
        self.assertFalse(storage.get_state()["deals"]["deal"]["issued"])

    def test_api_unavailable_never_marks_and_never_uses_legacy_cookie(self):
        self.account._official.session.request.side_effect = requests.Timeout("fixture")
        with self.assertRaises(Exception):
            handlers.register_deal(self.bot, self.event)
        self.account._official.session.request.assert_called_once()
        self.assertFalse(storage.get_state()["deals"]["deal"]["issued"])
        self.assertFalse(self.account.cookies)

    def test_item_resolution_uses_same_api_for_id_and_slug(self):
        def module(name, **values):
            result = ModuleType(name)
            result.__dict__.update(values)
            return result
        overrides = {
            "settings": module("settings", Settings=SimpleNamespace()),
            "tgbot.helpful": module("tgbot.helpful", do_auth=Mock()),
            "plbot.playerokbot": module("plbot.playerokbot", get_playerok_bot=lambda: self.bot),
            PACKAGE + ".tgbot": module(PACKAGE + ".tgbot", __path__=[str(ROOT / "tgbot")]),
        }
        with patch.dict(sys.modules, overrides):
            ui = load("tgbot.handlers", "tgbot/handlers.py")
            self.assertEqual(asyncio.run(ui.resolve_item("item")).id, "item")
            self.assertEqual(asyncio.run(ui.resolve_item("https://playerok.com/products/fixture-item")).name, "Fixture item")
            self.item["user"]["id"] = "foreign"
            self.assertIsNone(asyncio.run(ui.resolve_item("item")))
        self.assertEqual([x["operationName"] for x in self.requests], ["item", "item", "item"])
        self.assertEqual(self.requests[0]["variables"]["id"], "item")
        self.assertEqual(self.requests[1]["variables"]["slug"], "fixture-item")


if __name__ == "__main__":
    unittest.main()
