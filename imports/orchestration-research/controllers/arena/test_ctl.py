"""Offline regressions. Fake CLI executables ensure no real model/auth calls occur."""
import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import ctl


def valid(key="a" * 64, verdict="approve"):
    return {"schema_version": 1, "artifact_manifest_sha256": key, "verdict": verdict,
            "findings": [] if verdict == "approve" else [{"severity": "blocking", "location": "answer.json",
                "issue": "Wrong sum", "fix": "Set sum to 42"}], "checks": ["Read and compared answer.json"]}


class VerdictTests(unittest.TestCase):
    def test_valid_nested_json(self):
        v = valid(verdict="request_changes")
        self.assertEqual(ctl.parse_verdict("noise {} ```json\n" + json.dumps(v) + "\n```", "a"*64), v)

    def test_rejects_original_audit_cases(self):
        variants = []
        v = valid(); del v["schema_version"]; del v["checks"]; variants.append(v)
        v = valid(); v["schema_version"] = 999; variants.append(v)
        v = valid(verdict="request_changes"); v["findings"] = [{"severity": "blocking"}]; variants.append(v)
        for v in variants:
            with self.subTest(v=v), self.assertRaises(ValueError):
                ctl.parse_verdict(json.dumps(v), "a"*64)

    def test_rejects_wrong_hash_empty_checks_and_blocking_approval(self):
        variants = []
        v = valid(); v["artifact_manifest_sha256"] = "b"*64; variants.append(v)
        v = valid(); v["checks"] = []; variants.append(v)
        v = valid(); v["findings"] = valid(verdict="request_changes")["findings"]; variants.append(v)
        v = valid(); v["schema_version"] = True; variants.append(v)
        v = valid(); v["verdict"] = []; variants.append(v)
        v = valid(verdict="request_changes"); v["findings"][0]["severity"] = "Blocking"; variants.append(v)
        for v in variants:
            with self.subTest(v=v), self.assertRaises(ValueError):
                ctl.parse_verdict(json.dumps(v), "a"*64)


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log = io.StringIO()

    def test_timeout_kills_pipe_holding_descendant(self):
        code = "import os,time; p=os.fork(); print(p,flush=True); time.sleep(20) if p==0 else None"
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            ctl.run_cmd([sys.executable, "-c", code], None, .25, self.log)
        self.assertLess(time.monotonic()-start, 2.5)
        self.assertIn('"outcome":"timeout"', self.log.getvalue())

    def test_closed_pipes_do_not_escape_deadline(self):
        code = "import os,time; os.close(1); os.close(2); time.sleep(20)"
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            ctl.run_cmd([sys.executable, "-c", code], None, .2, self.log)
        self.assertLess(time.monotonic()-start, 2.5)

    def test_output_is_bounded(self):
        with self.assertRaisesRegex(ctl.Blocked, "output exceeds"):
            ctl.run_cmd([sys.executable, "-c", "print('x'*100000)"], None, 2, self.log, output_limit=1000)

    def test_retry_uses_global_call_budget(self):
        b = ctl.Budget(self.root, 0, 1, 5)
        with self.assertRaisesRegex(ctl.Blocked, "generation budget exhausted"):
            ctl.call([sys.executable, "-c", "import time; time.sleep(3)"], None, .1, self.log,
                     budget=b, cwd=self.root, label="fixture", retries=1)
        self.assertEqual(b.calls, 1)

    def test_total_deadline_bounds_individual_command(self):
        b = ctl.Budget(self.root, 0, 2, .15)
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            ctl.run_cmd([sys.executable, "-c", "import time; time.sleep(3)"], None, 30, self.log, budget=b)
        self.assertLess(time.monotonic()-start, 1)


FAKE = r'''
import json, pathlib, re, sys, os
name=pathlib.Path(sys.argv[0]).name
a=sys.argv[1:]
if name=='agy' and a==['-p','/usage']:
    print('Gemini Models\tFive Hour Limit Remaining\t75%\t2026')
elif name=='codex-termux' and a==['login','status']:
    print('Logged in using ChatGPT',file=sys.stderr)
elif name=='claude' and 'auth' in a and 'status' in a:
    print(json.dumps({'loggedIn':True,'authMethod':'claude.ai'}))
elif name=='agy':
    prompt=a[a.index('-p')+1]
    value=41 if os.getenv('FAKE_REJECT_ONCE') and 'Correct the prior' not in prompt else 42
    pathlib.Path('answer.json').write_text(json.dumps({'sum':value,'status':'ok'}))
    print('Created answer.json; sum = '+str(value))
else:
    prompt=sys.stdin.read()
    if name=='codex-termux':
        schema=json.loads(pathlib.Path(a[a.index('--output-schema')+1]).read_text())
        key=schema['properties']['artifact_manifest_sha256']['enum'][0]
    else:
        key=re.search(r'"artifact_manifest_sha256":"([a-f0-9]{64})"',prompt).group(1)
    if name=='codex-termux':
        artifact_dir=pathlib.Path(re.search(r'Artifacts are at: ([^\n]+)',prompt).group(1))
        answer=json.loads((artifact_dir/'answer.json').read_text())
    else:
        answer={'sum':42}
    good=answer['sum']==42
    v={'schema_version':1,'artifact_manifest_sha256':key,'verdict':'approve' if good else 'request_changes',
       'findings':[] if good else [{'severity':'blocking','location':'answer.json','issue':'Sum is wrong','fix':'Set sum to 42'}],
       'checks':['Read answer.json and compared sum with 42']}
    if name=='codex-termux':
        pathlib.Path(a[a.index('-o')+1]).write_text(json.dumps(v))
    print(json.dumps(v))
'''


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"; self.bin.mkdir()
        for name in ("agy", "codex-termux", "claude"):
            p = self.bin / name
            p.write_text("#!" + sys.executable + "\n" + FAKE)
            p.chmod(0o700)
        env = dict(os.environ, PATH=str(self.bin)+os.pathsep+os.environ.get("PATH", ""))
        for k in ctl.FORBIDDEN_ENV:
            env.pop(k, None)
        self.env = patch.dict(os.environ, env, clear=True); self.env.start(); self.addCleanup(self.env.stop)
        self.root_patch = patch.object(ctl, "ROOT", self.root / "tasks")
        self.root_patch.start(); self.addCleanup(self.root_patch.stop)
        self.args = argparse.Namespace(cmd="run", task="Write answer.json with sum 42 and status ok.",
            reviewer="codex", criteria="File must contain the requested values.", mode="execute",
            worker_model=ctl.WORKER_MODEL, timeout=3, total_timeout=20, max_calls=4,
            transport_retries=0, format_retries=0, skip_quota_check=False,
            check=sys.executable + " -c \"import json; assert json.load(open('answer.json'))['sum']==42\"")

    def run_task(self, args=None):
        with contextlib.redirect_stdout(io.StringIO()):
            result = ctl.run(args or self.args)
        d = next(ctl.ROOT.iterdir())
        return result, d, json.loads((d / "state.json").read_text())

    def test_complete_with_real_files_and_two_calls(self):
        result, d, state = self.run_task()
        self.assertIsNone(result)
        self.assertEqual(state["state"], "done")
        self.assertEqual(state["generation_calls"], 2)
        self.assertEqual(json.loads((d / "final/artifacts/answer.json").read_text())["sum"], 42)
        m = json.loads((d / "final/manifest.json").read_text())
        self.assertTrue(m["validation"]["executed"])
        self.assertTrue(m["validation"]["passed"])

    def test_failed_check_gets_one_correction_and_rereview(self):
        with patch.dict(os.environ, {"FAKE_REJECT_ONCE": "1"}):
            _, d, state = self.run_task()
        self.assertEqual(state["state"], "done")
        self.assertEqual(state["generation_calls"], 4)
        self.assertFalse(json.loads((d / "revisions/1/manifest.json").read_text())["validation"]["passed"])

    def test_global_cap_blocks_extra_review(self):
        self.args.max_calls = 3
        with patch.dict(os.environ, {"FAKE_REJECT_ONCE": "1"}):
            _, _, state = self.run_task()
        self.assertEqual(state["state"], "blocked")
        self.assertEqual(state["generation_calls"], 3)

    def test_claude_adapter(self):
        self.args.reviewer = "claude"
        _, _, state = self.run_task()
        self.assertEqual(state["state"], "done")

    def test_interrupt_and_resume_do_not_repeat_draft(self):
        with patch.object(ctl, "get_verdict", side_effect=KeyboardInterrupt):
            _, d, state = self.run_task()
        self.assertEqual(state["state"], "interrupted")
        self.assertEqual(state["generation_calls"], 1)
        _, _, state = self.run_task(argparse.Namespace(cmd="resume", task_id=d.name))
        self.assertEqual(state["state"], "done")
        self.assertEqual(state["generation_calls"], 2)

    def test_changed_artifact_cannot_keep_approval(self):
        original = ctl.get_verdict
        def mutate(*args, **kwargs):
            v = original(*args, **kwargs)
            (args[0] / "workspace/answer.json").write_text('{"sum":0}')
            return v
        with patch.object(ctl, "get_verdict", side_effect=mutate):
            _, _, state = self.run_task()
        self.assertEqual(state["state"], "blocked")
        self.assertIn("approval invalidated", state["reason"])

    def test_resume_rejects_changed_draft(self):
        with patch.object(ctl, "get_verdict", side_effect=KeyboardInterrupt):
            _, d, _ = self.run_task()
        (d / 'draft/draft-1.md').write_text('Changed after snapshot')
        _, _, state = self.run_task(argparse.Namespace(cmd='resume', task_id=d.name))
        self.assertEqual(state['state'], 'blocked')
        self.assertIn('draft changed', state['reason'])

    def test_api_override_blocks_before_any_generation(self):
        with patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "test-fixture"}):
            _, _, state = self.run_task()
        self.assertEqual(state["state"], "blocked")
        self.assertEqual(state["generation_calls"], 0)


class ManifestAndQuotaTests(unittest.TestCase):
    def test_quota_rejects_unknown_format_and_selects_flash(self):
        self.assertEqual(ctl.parse_usage("garbage"), ([], []))
        text = "Gemini 4 Argon Weekly Limit Remaining 1%\nGemini 3.8 Flash Weekly Limit Remaining 75%"
        seen, low = ctl.parse_usage(text)
        self.assertEqual(len(seen), 1); self.assertFalse(low)
        self.assertTrue(ctl.parse_usage("Gemini Models Five Hour Limit Remaining 5%")[1])

    def test_manifest_changes_with_file_bytes(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t); (p/'a.txt').write_text('first'); a=ctl.artifact_manifest(p)
            (p/'a.txt').write_text('other'); b=ctl.artifact_manifest(p)
            self.assertNotEqual(a,b)

    def test_manifest_rejects_symlink_and_large_file(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t); (p/'link').symlink_to('/etc/passwd')
            with self.assertRaisesRegex(ctl.Blocked,'symlink'): ctl.artifact_manifest(p)
            (p/'link').unlink(); (p/'large').write_bytes(b'x'*(ctl.ARTIFACT_LIMIT+1))
            with self.assertRaisesRegex(ctl.Blocked,'limit'): ctl.artifact_manifest(p)


if __name__ == '__main__':
    unittest.main()
