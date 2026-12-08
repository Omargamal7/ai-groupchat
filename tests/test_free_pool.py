"""Exact-model selection, fail-closed free price checks and API pool separation."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc.adapters import free_pool
from aigc.adapters.registry import AgentRegistry, AgentProfile
from aigc.adapters.acp import AcpExecutionBackend, ANY_PROVIDER
from aigc.core.budget import Blocked
from aigc.core.contracts import ProviderCallRequest
from tests.test_acp_backend import AcpBackendCase

FREE = "openrouter/google/gemma-4-31b-it:free"
FREE_ALT = "openrouter/nvidia/nemotron-3.5-lightning:free"
PAID = "deepseek/deepseek-flash"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        free_pool.clear_cache()
        free_pool.clear_cooldowns()

    def tearDown(self):
        free_pool.clear_cache()
        free_pool.clear_cooldowns()

    @staticmethod
    def _mock_response(rows):
        class Response(io.BytesIO):
            def geturl(self):
                return free_pool.URL

        return Response(json.dumps({"data": rows}).encode())

    def test_only_exact_free_ids_with_zero_price(self):
        row = {"id": FREE[len("openrouter/"):], "pricing":{"prompt":"0","completion":"0","request":"0"}}
        self.assertTrue(free_pool.is_free_row(row,row["id"]))
        for pricing in [{"prompt":"0"},{"prompt":"0","completion":"0.00001"},
                        {"prompt":"0","completion":"0","request":"0.01"},
                        {"prompt":"bad","completion":"0"}]:
            self.assertFalse(free_pool.is_free_row(dict(row,pricing=pricing),row["id"]))
        self.assertFalse(free_pool.valid_id("openrouter/openrouter/free"))
        self.assertFalse(free_pool.valid_id(PAID))

    def test_catalog_failure_and_quota_cooldown(self):
        with patch.object(free_pool,"cooldown",0):
            with patch.object(free_pool.urllib.request,"urlopen",side_effect=OSError):
                with self.assertRaises(Blocked): free_pool.check_free_model(FREE)
            free_pool.record_failure("429 rate limit")
            with patch.object(free_pool.urllib.request,"urlopen",side_effect=AssertionError("must not request")):
                with self.assertRaises(Blocked): free_pool.check_free_model(FREE)

    def test_catalog_exact_price_match(self):
        row={"id":FREE[len("openrouter/"):],"pricing":{"prompt":"0","completion":"0"}}
        with patch.object(free_pool,"cooldown",0),patch.object(free_pool.urllib.request,"urlopen",return_value=self._mock_response([row])):
            free_pool.check_free_model(FREE)

    def test_fetch_free_ids_cached_within_five_minute_ttl(self):
        rows = [
            {"id": FREE[len("openrouter/"):], "pricing": {"prompt": "0", "completion": "0"}},
            {"id": FREE_ALT[len("openrouter/"):], "pricing": {"prompt": "0", "completion": "0"}},
        ]
        clock = [1000.0]
        calls = []

        def fake_urlopen(_req, timeout=8):
            calls.append(timeout)
            return self._mock_response(rows)

        with patch.object(free_pool.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(free_pool.urllib.request, "urlopen", side_effect=fake_urlopen):
            first = free_pool.fetch_free_ids()
            clock[0] += 120.0
            second = free_pool.fetch_free_ids()
            self.assertEqual(first, {FREE, FREE_ALT})
            self.assertEqual(second, {FREE, FREE_ALT})
            self.assertEqual(len(calls), 1, "expected cached catalog hit within 300s TTL")

            # Explicit force_refresh bypasses cache.
            free_pool.fetch_free_ids(force_refresh=True)
            self.assertEqual(len(calls), 2)

            # Advancing past 300s TTL triggers a fresh fetch.
            clock[0] += free_pool.CATALOG_TTL_SEC + 1.0
            free_pool.fetch_free_ids()
            self.assertEqual(len(calls), 3)

    def test_per_model_cooldown_isolation_and_1arg_compat(self):
        rows = [
            {"id": FREE[len("openrouter/"):], "pricing": {"prompt": "0", "completion": "0"}},
            {"id": FREE_ALT[len("openrouter/"):], "pricing": {"prompt": "0", "completion": "0"}},
        ]
        with patch.object(free_pool.urllib.request, "urlopen", side_effect=lambda *a, **kw: self._mock_response(rows)):
            free_pool.record_failure("429 Too Many Requests", model=FREE)
            self.assertEqual(free_pool.cooldown, 0.0)
            self.assertTrue(free_pool.is_cooling_down(FREE))
            self.assertFalse(free_pool.is_cooling_down(FREE_ALT))
            with self.assertRaises(Blocked):
                free_pool.check_free_model(FREE)
            # Sibling free model must remain usable despite FREE's 429 cooldown.
            free_pool.check_free_model(FREE_ALT)

            # Backward-compatible 1-arg record_failure(error) still cools down globally.
            free_pool.clear_cooldowns()
            free_pool.record_failure("HTTP 429 quota exceeded")
            self.assertGreater(free_pool.cooldown, 0.0)
            with self.assertRaises(Blocked):
                free_pool.check_free_model(FREE_ALT)

    def test_registry_on_failure_closure_is_1arg_and_model_scoped(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "agents.json"
            base = dict(enabled=True, chat_enabled=True, trust_local_mode=True, billing_confirmed=True)
            p.write_text(json.dumps({"reviewers": {
                "acp-opencode-free": dict(base, pool="free", model=FREE_ALT),
                "acp-or-gemma-31b": dict(base, pool="free", model=FREE),
                "rpc-pi-free": dict(base, harness="rpc-pi", name="Pi Free", pool="free", model=FREE),
            }}))
            r = AgentRegistry(p)
            pi_backend = r.backend("rpc-pi-free", None)
            acp_backend = r.backend("acp-opencode-free", None)
            self.assertIsNotNone(pi_backend.on_failure)
            self.assertIsNotNone(acp_backend.on_failure)
            # Calling 1-arg on_failure on Pi free route cools down only FREE, not FREE_ALT.
            pi_backend.on_failure("429 rate limit")
            self.assertTrue(free_pool.is_cooling_down(FREE))
            self.assertFalse(free_pool.is_cooling_down(FREE_ALT))

    def test_pool_activation_requires_matching_pin_and_opt_in(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"agents.json"
            base=dict(enabled=True,chat_enabled=True,trust_local_mode=True,billing_confirmed=True)
            p.write_text(json.dumps({"reviewers":{
                "acp-opencode-free":dict(base,pool="free",model=FREE),
                "acp-opencode-deepseek":dict(base,pool="deepseek",model=PAID),
                "acp-opencode-openrouter":dict(base,pool="openrouter",model="openrouter/openai/gpt-5"),
                "acp-ori-free":dict(base,pool="free",model=FREE),
            }}))
            r=AgentRegistry(p)
            self.assertEqual(set(r.chat_ids()),{"acp-opencode-free","acp-opencode-deepseek","acp-opencode-openrouter","acp-ori-free"})
            self.assertEqual(r.reviewer_ids(),[])
            b=r.backend("acp-ori-free",None)
            self.assertEqual(b.command[1:],["opencode","--model",FREE[len("openrouter/"):],"--","acp"])
            self.assertTrue(b.select_model)
            p.write_text(json.dumps({"reviewers":{"acp-opencode-free":dict(base,pool="free",model=PAID)}}))
            self.assertEqual(AgentRegistry(p).chat_ids(),[])


class SelectionTests(AcpBackendCase):
    def test_switch_to_exact_advertised_model_before_prompt(self):
        b=self.backend(current_model=PAID,models=[PAID,FREE],config_mode=True)
        b.select_model=True;b.expected_model=FREE
        checked=[]
        b.pre_prompt=lambda m:checked.append(m)
        r=b.invoke(self.request())
        self.assertTrue(r.ok,r.error)
        self.assertEqual(r.model_version,FREE)
        self.assertEqual(checked,[FREE])
        self.assertTrue(all(x["params"]["value"]==FREE for x in self.received("session/set_config_option") if x["params"]["configId"]=="model"))

    def test_missing_or_unconfirmed_model_blocks(self):
        for opts in [dict(models=[PAID]),dict(models=[PAID,FREE],reject_model=True)]:
            b=self.backend(current_model=PAID,config_mode=True,**opts)
            b.select_model=True;b.expected_model=FREE
            self.assertFalse(b.capabilities("fake","worker").read_only_enforced)
        self.assertFalse(self.received("session/prompt"))

    def test_price_gate_blocks_before_prompt(self):
        b=self.backend(current_model=PAID,models=[PAID,FREE])
        b.select_model=True;b.expected_model=FREE
        def deny(_):
            raise Blocked("free route unavailable")
        b.pre_prompt=deny
        with self.assertRaises(Blocked):b.invoke(self.request())
        self.assertFalse(self.received("session/prompt"))
