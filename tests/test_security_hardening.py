"""Local security regressions. Never use real providers or the live server."""
import json
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

from tests.test_http_e2e import _ServerTestBase

ROOT = Path(__file__).resolve().parents[1]


class TagCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


@unittest.skipUnless(shutil.which("node"), "Node.js required to execute the actual JS renderer")
class MarkdownSecurityTests(unittest.TestCase):
    def render(self, text):
        source = (ROOT / "aigc/interfaces/web/index.html").read_text()
        code = source[source.index("function esc("):source.index("/* ---------- messages ---------- */")]
        result = subprocess.run(["node", "-e", code + "\nconsole.log(JSON.stringify(md(JSON.parse(process.argv[1]))));",
                                 json.dumps(text)], capture_output=True, text=True, check=True)
        parser = TagCollector()
        parser.feed(json.loads(result.stdout))
        return parser.tags

    def test_nested_url_cannot_create_html_attributes(self):
        # Inert marker, no executable script or network requests.
        tags = self.render("[docs](https://a.example/(https://b.example/x/onclick=MARKER)")
        anchors = [a for t, a in tags if t == "a"]
        self.assertEqual(len(anchors), 1)
        self.assertEqual(set(anchors[0]), {"href", "target", "rel"})
        self.assertTrue(anchors[0]["href"].startswith("https://a.example/"))

    def test_escaped_text_and_safe_links(self):
        tags = self.render('<img src=x> **bold** `<script>` [site](https://example.com/?a=1&b=2) https://example.org/')
        self.assertFalse(any(t in ("img", "script") for t, _ in tags))
        self.assertEqual([a["href"] for t, a in tags if t == "a"],
                         ["https://example.com/?a=1&b=2", "https://example.org/"])
        self.assertTrue(any(t == "strong" for t, _ in tags))
        self.assertTrue(any(t == "code" for t, _ in tags))


class SecurityHTTPTests(_ServerTestBase):
    def test_csp_disallows_inline_handlers(self):
        _, headers, _ = self._raw_req("GET", "/index.html")
        policy = headers["content-security-policy"]
        script = next(p for p in policy.split(";") if p.strip().startswith("script-src"))
        self.assertNotIn("'unsafe-inline'", script)
        self.assertIn("'sha256-", script)

    def test_unicode_download_filename(self):
        from urllib.parse import quote
        name = "درس 🧪.txt"
        status, _, body = self._raw_req("POST", "/api/upload", b"sample",
            {"X-Token": self.token, "Content-Type": "text/plain", "X-Filename": quote(name)})
        self.assertEqual(status, 200)
        obj = json.loads(body)
        # Upload shape is checked against the actual endpoint below.
        attachment = obj.get("attachment", obj)
        status, headers, data = self._raw_req("GET",
            "/api/file?chat=" + self.app.chat.id + "&id=" + attachment["id"], headers={"X-Token": self.token})
        self.assertEqual(status, 200)
        self.assertEqual(data, b"sample")
        self.assertIn("filename*=UTF-8''" + quote(name), headers["content-disposition"])

    def test_unrelated_substrings_do_not_release_private_memory(self):
        from aigc import config
        from aigc.intelligence.memory.shared import memory_block, MEM_STATE
        config.MEMORY_PATH.write_text("## ALWAYS\nGeneral note\n## KIDS\nPRIVATE_SENTINEL", encoding="utf-8")
        cfg = dict(memory_keywords=["son", "exam", "مدرسة"], memory_on=True)
        old = MEM_STATE["kids"]
        try:
            MEM_STATE["kids"] = "auto"
            def read(text):
                return memory_block(cfg, [{"role":"user", "kind":"msg","text":text}], "user")
            self.assertNotIn("PRIVATE_SENTINEL", read("season example"))
            self.assertIn("PRIVATE_SENTINEL", read("my son has an exam"))
            self.assertIn("PRIVATE_SENTINEL", read("هذه مدرسة"))
            MEM_STATE["kids"] = "off"
            self.assertNotIn("PRIVATE_SENTINEL", read("my son"))
            MEM_STATE["kids"] = "on"
            self.assertIn("PRIVATE_SENTINEL", read("unrelated"))
        finally:
            MEM_STATE["kids"] = old
