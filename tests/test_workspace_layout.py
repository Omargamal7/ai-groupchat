"""Workspace drawer structure and composer availability."""
from html.parser import HTMLParser
from pathlib import Path
import unittest

class Layout(HTMLParser):
    VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    def __init__(self):
        super().__init__()
        self.stack=[]
        self.ids={}
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        key=attrs.get("id")
        if key:
            self.ids.setdefault(key,[]).append(tuple(x[1] for x in self.stack if x[1]))
        if tag not in self.VOID:self.stack.append((tag,key))
    def handle_endtag(self,tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                del self.stack[i:];break

class WorkspaceLayoutTests(unittest.TestCase):
    def test_workspace_owns_controls_and_composer_keeps_stop(self):
        path=Path(__file__).resolve().parents[1]/"aigc/interfaces/web/index.html"
        html=path.read_text()
        tree=Layout();tree.feed(html)
        for key in ("lineup","brief","goalIn","verifyBtn","reviewDiffBtn","sumBtn","discussBtn","cmpBtn","kidsBtn","chats","freeOnly","setBtn"):
            self.assertEqual(len(tree.ids[key]),1,key)
            self.assertIn("workspaceRoot",tree.ids[key][0],key)
        for key in ("sendBtn","skipBtn","stopBtn","input","clipBtn","workspaceBtn"):
            self.assertEqual(len(tree.ids[key]),1,key)
            self.assertNotIn("workspaceRoot",tree.ids[key][0],key)
        self.assertIn('["workspaceRoot", closeWorkspace]',html)
        self.assertIn('id="workspaceRoot" inert aria-hidden="true"',html)
