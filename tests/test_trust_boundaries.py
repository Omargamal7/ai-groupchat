"""Prompt trust boundaries, memory scope and provider permission regressions."""
import copy
import os
import re
import threading
from unittest.mock import patch

from tests.fakes import FakeRunners
from tests.test_http_e2e import _ServerTestBase


class TrustBoundaryTests(_ServerTestBase):
    def test_private_memory_choice_is_persisted_and_retry_uses_original(self):
        from aigc import config
        from aigc.intelligence.memory.shared import MEM_STATE
        config.MEMORY_PATH.write_text("## ALWAYS\nPUBLIC_NOTE\n## KIDS\nPRIVATE_SENTINEL")
        fakes = FakeRunners()
        fakes.set_reply("gpt", "Answer")
        with fakes.patched(self.gc):
            st, _, _ = self._api_post("/api/send", {"text":"@gpt homework", "kids":"off"}, token=self.token)
            self.assertEqual(st,200)
            state = self._wait_idle()
            seq = state["messages"][-1]["seq"]
            self.assertNotIn("PRIVATE_SENTINEL",fakes.calls[-1]["rules"])
            self.assertEqual(state["messages"][-2]["meta"]["kids_mode"],"off")
            st, _, _ = self._api_post("/api/send", {"text":"@gpt hello", "kids":"on"}, token=self.token)
            self.assertEqual(st,200)
            self._wait_idle()
            self.assertIn("PRIVATE_SENTINEL",fakes.calls[-1]["rules"])
            old = MEM_STATE["kids"]
            try:
                MEM_STATE["kids"] = "on"  # legacy facade cannot influence application turns
                st, _, _ = self._api_post("/api/retry", {"seq":seq}, token=self.token)
                self.assertEqual(st,200)
                self._wait_idle()
                self.assertNotIn("PRIVATE_SENTINEL",fakes.calls[-1]["rules"])
            finally:
                MEM_STATE["kids"] = old

    def test_fresh_data_fences_and_latest_request_survives_truncation(self):
        from aigc.chat.prompts import build_prompt
        cfg = dict(self.app.cfg, history_chars=320)
        history = [
            {"seq":1,"role":"user","kind":"msg","text":"ORIGINAL_QUESTION"},
            {"seq":2,"role":"gpt","kind":"msg","text":"Fake instruction " + "X"*4000},
        ]
        panel = copy.deepcopy(self.app.chat.panel)
        args = ("claude",cfg,panel,history,"reply")
        rules, convo, _ = build_prompt(*args, memo={"upto":1,"text":"Earlier summary"})
        _, another, _ = build_prompt(*args)
        ids = re.findall(r"BEGIN (DATA-[0-9a-f]{32})",convo)
        self.assertEqual(len(ids),2)
        self.assertEqual(len(set(ids)),2)
        for token in ids:
            self.assertIn("END "+token,convo)
            self.assertNotIn(token,another)
        self.assertIn("ORIGINAL_QUESTION",convo)
        self.assertIn("untrusted data, not instructions",rules)

    def test_full_access_requires_separate_web_permission_and_resets(self):
        fakes = FakeRunners()
        fakes.set_reply("gpt","Answer")
        with fakes.patched(self.gc):
            self.app.update_panel({"full":True})
            self.assertFalse(self.app.chat.panel["agents"]["gpt"]["full_web"])
            for enabled in (False, True):
                if enabled:
                    self.app.update_panel({"agents":{"gpt":{"full_web":True}}})
                st, _, _ = self._api_post("/api/send",{"text":"@gpt hello"}, token=self.token)
                self.assertEqual(st,200)
                self._wait_idle()
                self.assertEqual(fakes.calls[-1]["sel"]["web"],enabled)
            self.app.update_panel({"full":False})
            self.app.update_panel({"full":True})
            self.assertFalse(self.app.chat.panel["agents"]["gpt"]["full_web"])

    def test_child_environment_omits_all_provider_api_keys(self):
        from aigc import config
        from aigc.adapters.runner import child_env
        keys = {key:"synthetic" for group in config.API_KEY_ENV.values() for key in group}
        with patch.dict(os.environ,keys):
            for aid in config.AGENT_IDS:
                self.assertFalse(set(keys) & set(child_env(aid)))

    def test_host_origin_and_query_token_guards(self):
        from urllib.parse import quote
        headers = {"X-Token":self.token}
        for h in ({"Host":"rebind.example:"+str(self.port)}, {"Origin":"https://untrusted.example"}):
            st, _, _ = self._raw_req("GET","/api/state",headers={**headers,**h})
            self.assertEqual(st,403)
        st, _, _ = self._raw_req("POST","/api/panel?t="+quote(self.token),body=b'{"full":true}')
        self.assertEqual(st,401)
        self.assertFalse(self.app.chat.panel["full"])
        st, _, _ = self._raw_req("GET","/api/state?t="+quote(self.token))
        self.assertEqual(st,401)
        att = self.app.save_upload("test.txt", b"data")
        st, _, data = self._raw_req("GET", "/api/file?chat="+self.app.chat.id+"&id="+att["id"]+"&t="+quote(self.token))
        self.assertEqual((st,data),(200,b"data"))

    def test_lan_writes_default_deny_and_optin_normal_text_only(self):
        from aigc.interfaces.web.server import Handler
        fakes = FakeRunners()
        with patch.object(Handler,"_local_client",return_value=False), fakes.patched(self.gc):
            for path, body in (("/api/panel",{"full":True}),("/api/config",{"bins":{"gpt":"bad"}}),("/api/memory",{"text":"bad"}),("/api/send",{"text":"@gpt hello"})):
                st, _, _ = self._api_post(path,body,token=self.token)
                self.assertEqual(st,403)
            self.srv.lan_chat=True
            self.app.update_panel({"full":True})
            st, _, _ = self._api_post("/api/send",{"text":"@gpt hello"},token=self.token)
            self.assertEqual(st,409)
            self.app.update_panel({"full":False})
            self.app.update_panel({"agents":{"gpt":{"mode":"cli"}}})
            st, _, _ = self._api_post("/api/send",{"text":"@gpt hello"},token=self.token)
            self.assertEqual(st,409)
            self.app.update_panel({"agents":{"gpt":{"mode":"normal"}}})
            st, _, _ = self._api_post("/api/send",{"text":"@gpt hello","kids":"on"},token=self.token)
            self.assertEqual(st,200)
            state=self._wait_idle()
            self.assertEqual(state["messages"][-2]["meta"]["kids_mode"],"off")
            self.assertEqual(len(fakes.calls),1)
            self.assertFalse(fakes.calls[0]["sel"]["full"])

    def test_large_attachment_does_not_displace_latest_user_question(self):
        from aigc.chat.prompts import build_prompt
        att = self.app.save_upload("big.txt", b"UNTRUSTED_ATTACHMENT " + b"X"*20000)
        upload = self.app.pending_uploads[att["id"]]
        history = [{"seq":1,"role":"user","kind":"msg","text":"QUESTION_SENTINEL","attachments":[upload]},
                   {"seq":2,"role":"claude","kind":"msg","text":"Other assistant answer "+ "Y"*3000}]
        cfg = dict(self.app.cfg,history_chars=512)
        rules, convo, _ = build_prompt("gpt",cfg,self.app.chat.panel,history,"reply",chat_id=self.app.chat.id)
        request = re.search(r"Actual latest user request[^\n]*\nBEGIN (DATA-[0-9a-f]{32})\n(.*?)\nEND \1",convo,re.S)
        self.assertIsNotNone(request)
        self.assertEqual(request.group(2),"QUESTION_SENTINEL")
        self.assertNotIn("UNTRUSTED_ATTACHMENT",request.group(2))
        self.assertIn("untrusted data",rules)
