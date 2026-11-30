"""Individual model pins and explicit catalog discovery without inference."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from aigc.adapters.registry import AgentRegistry, FREE_PINS
from tests.test_acp_backend import AcpBackendCase
from tests.test_http_e2e import _ServerTestBase

class ModelPinTests(unittest.TestCase):
    def test_independent_routes_and_legacy_id(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"agents.json"
            common=dict(enabled=True,chat_enabled=True,trust_local_mode=True,billing_confirmed=True,pool="free")
            path.write_text(json.dumps({"reviewers":{k:dict(common,model=v) for k,v in FREE_PINS.items()}}))
            r=AgentRegistry(path)
            self.assertEqual(len(r.chat_ids()),10)
            self.assertEqual(len(set(r.approved.values())),10)
            self.assertEqual(len(set(r.profiles[k].name for k in r.chat_ids())),10)
            self.assertEqual(r.reviewer_ids(),[])
            for key in r.chat_ids():
                b=r.backend(key,None)
                self.assertEqual(b.expected_model,FREE_PINS[key])
                self.assertTrue(b.select_model)
            raw=json.loads(path.read_text())
            raw["reviewers"]["acp-or-gemma-31b"]["model"]=FREE_PINS["acp-or-gemma-26b"]
            path.write_text(json.dumps(raw))
            self.assertNotIn("acp-or-gemma-31b",AgentRegistry(path).chat_ids())

class ScanTests(AcpBackendCase):
    def test_discover_advertised_models_without_prompt_or_switch(self):
        b=self.backend(models=["fake-model-1","openrouter/google/gemma-4-31b-it:free"])
        data=b.discover_models()
        self.assertEqual({m["id"] for m in data["models"]},{"fake-model-1","openrouter/google/gemma-4-31b-it:free"})
        self.assertFalse(self.received("session/prompt"))
        self.assertFalse(self.received("session/set_config_option"))

class ScanHttpTests(_ServerTestBase):
    def test_catalog_api_only_known_ids(self):
        status,_,_=self._api_post("/api/agents/models",{"agent":"sh -c malicious"},token=self.token)
        self.assertEqual(status,400)
        with patch.object(self.app.agent_registry,"discover_models",return_value={"models":[],"agent":"rpc-pi"}) as scan:
            status,_,r=self._api_post("/api/agents/models",{"agent":"rpc-pi"},token=self.token)
            self.assertEqual(status,200,r)
            scan.assert_called_once_with("rpc-pi")
