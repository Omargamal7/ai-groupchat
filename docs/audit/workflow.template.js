export const meta = {
  name: 'aigc-full-review',
  description: 'Review all ai-groupchat project code for bugs (adversarially verified) and propose ranked improvements',
  phases: [
    { title: 'Find', detail: '10 code slices x 2 lenses, then an integration pass per slice' },
    { title: 'Verify', detail: 'refute-by-reading + reproduce per finding; tie-breaker on a split' },
    { title: 'Ideas', detail: '5 angles propose grounded features and improvements' },
    { title: 'Rank', detail: 'critic checks ideas against the code, merges and ranks' },
  ],
}

const REPO = '/REPLACE/WITH/ABSOLUTE/REPO/PATH'
const SCRATCH = '/REPLACE/WITH/PRIVATE/SCRATCH/PATH'

const CONTEXT = `PROJECT: AI Group Chat. Repo: ${REPO} (record the current git revision before running).
A single-user web app: a stdlib Python HTTP server (aigc/interfaces/web/server.py; default bind 127.0.0.1:8765, optional --host 0.0.0.0 for LAN) with a single-file UI (aigc/interfaces/web/index.html). It drives three AI CLIs as subprocesses in one group chat (codex = GPT, agy = Gemini, claude = Claude). An orchestration kernel (aigc/core) routes work and runs independent verification (aigc/verification). Data lives in $AI_GROUPCHAT_HOME (default ~/.ai-groupchat): config.json (holds the access token), chats/, uploads/, memory.md, experience.jsonl, traces/, memory_decisions.json. Auth is an X-Token header or a ?t= query param. An Android WebView wrapper app (android/) starts it through Termux. Architecture: docs/ARCHITECTURE.md. User docs: README.md.
RUNTIME: Termux on a rooted Android phone. Python 3.14 is installed, but the code must stay Python 3.9-syntax compatible and standard-library only. Termux has no /usr/bin/env. The Bash tool's grep wrapper can fail with "unknown option '-G'": search with the Grep tool, rg, or Python instead. Always import aigc.core before aigc.verification (known circular import).

HARD RULES (breaking any of these is a failure):
1. Read-only review. Never create, edit, move or delete files inside the repo. Never run git commands that change state (status, log, show, diff and blame are fine).
2. Never touch the user's live server on 127.0.0.1:8765 (no requests, no kill, no binding that port) and never read or write ~/.ai-groupchat (private chats and the access token).
3. aigc.config computes its data paths at import time, and App()/server startup also writes support files under $HOME. Before importing aigc in any script, point AI_GROUPCHAT_HOME and HOME at fresh temp dirs under your scratch folder, or use tests/fakes.py isolated_env()/load_isolated_groupchat(), which isolates both.
4. Never run the real AI CLIs (codex, agy, gemini, claude, goose): they spend the user's plan limits. tests/fakes.py has fakes.
5. Scratch files only under ${SCRATCH}/<your label>/. Don't run the whole test suite; single test modules are fine.
6. Don't print secrets.

ALREADY KNOWN (not new defects): experience.jsonl rows carry no text and traces keep only task_sha256; app-initiated Verify always supplies a draft, so the kernel never corrects it (allow_correction defaults to not has_existing_draft); the ACP/Goose backend is not wired into the UI; the aigc.core/aigc.verification circular import; Inspect export field names are unverified; tests/golden pins index.html's hash on purpose; AGENT_IDS is hard-coded to gpt/gemini/claude.`

const SLICES = [
  { key: 'core', title: 'Orchestration kernel (aigc/core)', lenses: ['correctness', 'security'],
    files: ['aigc/core/__init__.py (79)', 'aigc/core/contracts.py (184)', 'aigc/core/budget.py (53)', 'aigc/core/state_machine.py (71)', 'aigc/core/router.py (404)', 'aigc/core/experience.py (279)', 'aigc/core/trace.py (170)', 'aigc/core/orchestrator.py (503)'],
    focus: 'Budget/deadline accounting and the re-review reserve; state machine transitions; router assess()/choose() and cooldown persistence; Beta-Binomial LCB scoring; experience.jsonl append and the feedback rewrite (atomicity, races with concurrent appends); trace redaction completeness (secrets that slip through) and pruning; orchestrator control flow (escalation, correction, re-review, artifact binding, exception paths).' },
  { key: 'verification', title: 'Verification (aigc/verification)', lenses: ['correctness', 'security'],
    files: ['aigc/verification/__init__.py (60)', 'aigc/verification/verdicts.py (119)', 'aigc/verification/manifests.py (135)', 'aigc/verification/reviewers.py (154)', 'aigc/verification/validators.py (451)'],
    focus: 'Verdict parsing (raw_decode scanning: can draft text or attacker-controlled content smuggle an approving verdict?); manifest hashing, canonicalization and artifact binding; validators: fenced-code extraction, the py_compile child process sandbox (env, cwd, timeout, temp dir cleanup), ast/json checks, size caps; reviewer prompt anti-injection (DATA-<hex> fencing).' },
  { key: 'adapters', title: 'CLI and ACP adapters (aigc/adapters)', lenses: ['correctness', 'security'],
    files: ['aigc/adapters/__init__.py (43)', 'aigc/adapters/runner.py (245)', 'aigc/adapters/codex.py (89)', 'aigc/adapters/gemini.py (67)', 'aigc/adapters/claude.py (83)', 'aigc/adapters/catalog.py (94)', 'aigc/adapters/capabilities.py (297)', 'aigc/adapters/acp.py (541)'],
    focus: 'Subprocess spawning and argument construction for the codex/agy/claude CLIs; environment passing (child_env); timeouts, cancellation and kill_tree (process groups on Android); output parsing (JSON lines, partial output); read-only capability claims; the ACP JSON-RPC client (framing, ids, timeouts, permission requests, session cwd, shutdown); model catalog parsing.' },
  { key: 'chat', title: 'Chat application core (aigc/chat)', lenses: ['correctness', 'security'],
    files: ['aigc/chat/__init__.py (32)', 'aigc/chat/app.py (1032)', 'aigc/chat/prompts.py (184)'],
    focus: 'App state (busy, _claim, stop, job); threading with state_lock/verify_lock and background runners; turn flows (reply, discuss rounds, summary, retry, compare/blind test, vote); history windowing and memo summarization; config update validation (update_cfg) and panel updates; verification integration (verify_message, _auto_verify_message, verify_feedback); attachments; prompt construction (memory block, history truncation, team rules).' },
  { key: 'web', title: 'HTTP server and web UI (aigc/interfaces/web)', lenses: ['correctness', 'security'],
    files: ['aigc/interfaces/web/server.py (326)', 'aigc/interfaces/web/index.html (1325)'],
    focus: 'Handler: auth on every /api route, token comparison, body size limits and parsing, upload handling, query params, file download headers (Content-Disposition), content types, CSP. UI JavaScript: XSS (innerHTML, the md() renderer fed untrusted AI text, attachment and chat names), the token in URLs, polling/state sync races, error handling, the settings sheet and the memory suggestions UI.' },
  { key: 'storage', title: 'Config, storage, memory and the groupchat.py facade', lenses: ['correctness', 'security'],
    files: ['aigc/config.py (256)', 'aigc/storage/__init__.py (25)', 'aigc/storage/chats.py (134)', 'aigc/storage/uploads.py (82)', 'aigc/storage/blindtests.py (35)', 'aigc/execution/workspaces.py (73)', 'aigc/intelligence/memory/shared.py (47)', 'aigc/intelligence/memory/proposals.py (357)', 'groupchat.py (234)'],
    focus: 'Config load/save and defaults, token generation; chat JSON persistence (atomic writes, ids, path safety, search); uploads (sniffing, size limits, path traversal, PDF text extraction); blind test stats; workspace snapshot diffing; shared memory gating (ALWAYS/KIDS); memory suggestions (distill, insert_note, sanitize_note, decide, the decisions file); the groupchat.py re-export facade.' },
  { key: 'evaluation', title: 'Offline evaluation harness (aigc/evaluation)', lenses: ['correctness', 'security'],
    files: ['aigc/evaluation/__init__.py (5)', 'aigc/evaluation/__main__.py (64)', 'aigc/evaluation/sources.py (93)', 'aigc/evaluation/calibration.py (97)', 'aigc/evaluation/replay.py (178)', 'aigc/evaluation/benchmark.py (91)', 'aigc/evaluation/report.py (122)', 'aigc/evaluation/inspect_export.py (33)', 'aigc/evaluation/data/assess_cases.json (411)', 'aigc/evaluation/data/assess_golden.json (264)'],
    focus: 'Statistics correctness (calibration buckets, Brier/log-loss, the paired t-test, the 70/30 held-out split, sufficiency gates); replay parity with aigc.core.experience scoring; loader safety limits; CLI behavior and exit codes; export correctness.' },
  { key: 'platform', title: 'Android app, launcher and tooling', lenses: ['correctness', 'security'],
    files: ['android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java (630)', 'android/app/src/main/java/com/omargamal7/aigroupchat/WaitService.java (172)', 'android/app/src/main/java/com/omargamal7/aigroupchat/TermuxResultReceiver.java (19)', 'android/app/src/main/AndroidManifest.xml (57)', 'android/app/src/main/res/xml/network_security_config.xml (8)', 'android/app/build.gradle (47)', 'android/build.gradle (3)', 'android/settings.gradle (18)', '.github/workflows/android.yml (80)', 'launch.sh (63)', 'make_icon.py (64)', 'browser-workflow/install.sh (86)'],
    focus: 'WebView settings and JavaScript bridges; Termux RUN_COMMAND intents and permissions; exported components; service/activity lifecycle and threading; cleartext/network security config; token exposure (logs, intents, URLs); launch.sh process management, quoting, pid/port handling; the CI workflow; install.sh safety (symlinks, overwriting user files).' },
  { key: 'tests-http', title: 'Test suite part 1: fakes, HTTP e2e, golden, rollback', lenses: ['testcorrect', 'testreliable'],
    files: ['tests/fakes.py (472)', 'tests/fake_acp_agent.py (139)', 'tests/make_golden.py (295)', 'tests/test_http_e2e.py (957)', 'tests/test_prompts_golden.py (206)', 'tests/test_rollback.py (156)'],
    focus: 'Do these tests really guard what they claim? Fakes vs real CLI/ACP behavior, the isolated_env module reloading, server threads and ports, golden generation.' },
  { key: 'tests-unit', title: 'Test suite part 2: kernel, ACP, evaluation, memory, checks, verdicts', lenses: ['testcorrect', 'testreliable'],
    files: ['tests/test_kernel.py (726)', 'tests/test_acp_backend.py (360)', 'tests/test_evaluation.py (356)', 'tests/test_memory_proposals.py (319)', 'tests/test_domain_checks.py (277)', 'tests/test_verdicts.py (263)'],
    focus: 'Do these tests really guard what they claim? Vacuous assertions, assertions checked against the code under test instead of an independent expectation, statistical tests with fragile seeds, untested critical branches in the modules they cover.' },
]

const LENSES = {
  correctness: { name: 'correctness', desc: "Logic errors and wrong results: unhandled edge cases (empty, None, malformed, unicode, huge input); error paths that crash or silently swallow important failures; state that gets out of sync; off-by-one and boundary mistakes; wrong defaults; Python 3.9 incompatibilities (syntax or APIs newer than 3.9) and non-stdlib imports; behavior that contradicts README.md, docs/ARCHITECTURE.md or the code's own docstrings and comments." },
  security: { name: 'security, concurrency and robustness', desc: 'Auth bypass; token leakage (logs, URLs, Referer, error messages); path traversal; XSS (untrusted text reaching innerHTML); command or argument injection into subprocesses; unsafe file permissions; non-atomic writes that can corrupt or lose data; races between threads or concurrent HTTP requests (check what each lock actually protects); resource leaks (processes, fds, temp files); unbounded memory or disk growth; denial of service from large inputs; prompt-injection paths where untrusted content gains authority; Termux/Android pitfalls (no /usr/bin/env, process groups, signals, storage paths).' },
  testcorrect: { name: 'test correctness', desc: "Tests that pass vacuously or assert the wrong thing (assertions that can never fail, wrong expected values, swallowed exceptions, expectations computed by the code under test); fakes that diverge from the real CLI or ACP behavior in ways that hide bugs; critical behaviors no test exercises at all." },
  testreliable: { name: 'test reliability', desc: "Flaky or environment-dependent tests: timing and sleeps, port allocation races, threads and servers not joined, shared global state across tests (module reloading in isolated_env, os.environ, cwd), leaked processes or temp dirs, order dependence, platform assumptions (Termux paths, /usr/bin/env), and anything that could touch the user's real ~/.ai-groupchat." },
}

const ANGLES = [
  { key: 'daily-use', title: 'daily use',
    desc: 'Features that would make daily use better for the single owner (default user name Omar), who runs GPT, Gemini and Claude side by side from an Android phone (Termux plus the WebView app): composing, reading long threads, comparing answers, search, attachments, shared memory, notifications, mobile robustness. Read index.html and aigc/chat/app.py to see what exists today.' },
  { key: 'multi-ai', title: 'multi-AI collaboration quality',
    desc: 'Improvements to the collaboration itself: routing (aigc/core/router.py, experience scoring), independent verification (orchestrator, reviewers, validators, domain checks), the experience/feedback loop, memory suggestions (aigc/intelligence/memory/proposals.py), discuss rounds, summaries, blind tests. What would make the combined answers measurably better or cheaper?' },
  { key: 'reliability', title: 'reliability, operations and performance',
    desc: 'Running on a phone: startup and restart, crash recovery, long-running subprocesses, battery and CPU, data growth (chats, uploads, traces, experience.jsonl), backup/export/import, upgrades and rollback (docs/ROLLBACK.md), logging and observability, the Android wrapper app and launch.sh.' },
  { key: 'engineering', title: 'code health and testing',
    desc: 'Architecture and coupling (for example app.py size, the groupchat.py facade, the aigc.core/aigc.verification circular import), test gaps on critical paths, CI (.github/workflows/android.yml only builds the Android app; nothing runs the Python tests), linting/typing, keeping the Python 3.9 guarantee honest, developer workflow.' },
  { key: 'security', title: 'security and privacy hardening',
    desc: 'Defense in depth beyond outright bugs: token handling (query-string tokens, rotation), LAN mode (--host 0.0.0.0), CSP and XSS defense, secrets in chats/traces/uploads, prompt-injection boundaries (memory.md, attachments, web content the AIs read), file permissions, the Android app permissions and WebView settings.' },
]

const FINDINGS = {
  type: 'object',
  properties: {
    findings: { type: 'array', items: { type: 'object', properties: {
      title: { type: 'string' },
      file: { type: 'string' },
      line: { type: 'integer' },
      category: { type: 'string', enum: ['correctness', 'security', 'concurrency', 'robustness', 'data-loss', 'compat', 'ui', 'test-quality', 'docs-mismatch'] },
      severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
      description: { type: 'string' },
      trigger: { type: 'string' },
      suggested_fix: { type: 'string' },
      confidence: { type: 'string', enum: ['high', 'medium', 'low'] },
    }, required: ['title', 'file', 'line', 'category', 'severity', 'description', 'trigger', 'suggested_fix', 'confidence'] } },
    more_leads: { type: 'array', items: { type: 'string' } },
  },
  required: ['findings'],
}

const VERDICT = {
  type: 'object',
  properties: {
    real: { type: 'boolean' },
    severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low', 'none'] },
    reproduced: { type: 'string', enum: ['yes', 'no', 'not_attempted'] },
    evidence: { type: 'string' },
    fix: { type: 'string' },
  },
  required: ['real', 'severity', 'reproduced', 'evidence'],
}

const IDEAS = {
  type: 'object',
  properties: {
    suggestions: { type: 'array', items: { type: 'object', properties: {
      title: { type: 'string' },
      kind: { type: 'string', enum: ['feature', 'improvement', 'hardening', 'testing', 'architecture', 'performance'] },
      description: { type: 'string' },
      grounding: { type: 'string' },
      not_already_built: { type: 'string' },
      effort: { type: 'string', enum: ['S', 'M', 'L'] },
      impact: { type: 'string', enum: ['high', 'medium', 'low'] },
    }, required: ['title', 'kind', 'description', 'grounding', 'not_already_built', 'effort', 'impact'] } },
  },
  required: ['suggestions'],
}

const RANKED = {
  type: 'object',
  properties: {
    ranked: { type: 'array', items: { type: 'object', properties: {
      rank: { type: 'integer' },
      title: { type: 'string' },
      kind: { type: 'string' },
      description: { type: 'string' },
      why: { type: 'string' },
      grounding: { type: 'string' },
      effort: { type: 'string', enum: ['S', 'M', 'L'] },
      impact: { type: 'string', enum: ['high', 'medium', 'low'] },
      from_angles: { type: 'array', items: { type: 'string' } },
    }, required: ['rank', 'title', 'kind', 'description', 'why', 'grounding', 'effort', 'impact'] } },
    dropped: { type: 'array', items: { type: 'object', properties: {
      title: { type: 'string' },
      reason: { type: 'string' },
    }, required: ['title', 'reason'] } },
  },
  required: ['ranked', 'dropped'],
}

function fileList(slice) {
  return slice.files.map(f => '- ' + f).join('\n')
}

function finderPrompt(slice, lens) {
  return `${CONTEXT}

TASK: find real defects in the slice "${slice.title}" through the ${LENSES[lens].name} lens.
Files, paths relative to ${REPO} (read each one in full; open other files only to confirm a bug path):
${fileList(slice)}
What matters in this slice: ${slice.focus}
Lens: ${LENSES[lens].desc}

Report only concrete, defensible defects. For each: the exact repo-relative file and line, the input or state that triggers it, and the wrong outcome. Depth over breadth: at most 10 findings, most severe first. Include uncertain ones with confidence "low"; a separate verifier will try to refute every finding. Anything else you noticed but did not report goes in more_leads as one line each. Do not report style, naming, missing docs, or the ALREADY KNOWN items.`
}

function round2Prompt(slice, found) {
  const seen = found.map(f => `- ${f.file}:${f.line} ${f.title}`).join('\n') || '- (none)'
  return `${CONTEXT}

TASK: a second, independent pass over the slice "${slice.title}" with an integration-and-contracts lens.
Files, paths relative to ${REPO}:
${fileList(slice)}
Already reported for this slice (do NOT repeat these or close variants):
${seen}

Find NEW defects at the boundaries: how other modules call this code and how it calls them. Look for wrong assumptions about types, None, exceptions and return shapes; config keys that are read but never written (or the reverse); docs that promise behavior the code doesn't have; ordering and lifecycle assumptions; errors lost across threads. At most 6 findings. For each: the exact repo-relative file and line, the triggering input or state, the wrong outcome, and your confidence. Other things you noticed go in more_leads.`
}

function tracePrompt(claim, tag) {
  return `${CONTEXT}

TASK: try to REFUTE this claimed defect by reading the code.
Claim (JSON): ${claim}

Trace the real code path: who calls it, which inputs can actually reach it in this app, guards elsewhere that prevent it, defaults and config. If the claim is wrong, overstated, already handled, or unreachable, return real=false and say exactly why with file:line references. If it is real, return real=true with the severity it actually deserves for this deployment (single user; server on 127.0.0.1 by default; optional LAN mode) and the precise trigger. If you remain genuinely uncertain, return real=false. Set reproduced to "not_attempted" (you are only reading). Scratch folder if you need one: ${SCRATCH}/${tag}/`
}

function reproPrompt(claim, tag) {
  return `${CONTEXT}

TASK: try to REPRODUCE this claimed defect empirically.
Claim (JSON): ${claim}

Write a minimal script under ${SCRATCH}/${tag}/ that imports the real code from ${REPO} (insert it on sys.path; follow HARD RULE 3 before importing aigc), drives the exact trigger, and checks the outcome. Run it. For browser JavaScript you may extract the function from index.html into node with small stubs. For Java/Android or anything else that cannot run here, do the most faithful static check you can and set reproduced to "not_attempted".
Return real=true only if your run shows the wrong outcome, or (when nothing can run) the static evidence is unambiguous. Put the command you ran and the key output lines in evidence. Severity = what it deserves for this deployment (single user; 127.0.0.1 by default; optional LAN mode).`
}

function tiePrompt(claim, votes, tag) {
  return `${CONTEXT}

TASK: break a tie. Independent verifiers disagree (or one failed) about this claimed defect.
Claim (JSON): ${claim}
Verdicts so far (JSON): ${JSON.stringify(votes)}

Read the code yourself, re-run or extend their checks if useful (scratch: ${SCRATCH}/${tag}/), and decide. Weigh practical impact for this deployment (single user; 127.0.0.1 by default; optional LAN mode). If still uncertain, return real=false.`
}

function ideaPrompt(a) {
  return `${CONTEXT}

TASK: propose improvements from the "${a.title}" angle. ${a.desc}

Rules: ground every suggestion in the actual code: cite the files and functions that motivate it, and CHECK the code and README.md to confirm it isn't already built (say what you checked in not_already_built). Prefer concrete, scoped suggestions over generic advice ("add tests" is too vague; "add an e2e test for X, because Y is untested" is good). Give effort (S: under half a day, M: one or two days, L: more) and impact. 4 to 8 suggestions, best first. This is a review only: change nothing.`
}

function rankPrompt(all) {
  return `${CONTEXT}

TASK: you are the critic for improvement suggestions written by 5 independent reviewers (JSON below).
1. Spot-check each suggestion against the code in ${REPO}: drop any that is already implemented or rests on a misreading, and give the reason in dropped.
2. Merge duplicates and near-duplicates (keep the best wording; union the grounding and the from_angles).
3. Rank the rest by value to this single-user, phone-hosted app: impact first, then effort (quick wins higher).
Return every surviving suggestion, ranked, each with a one-line "why". Change nothing in the repo.

Suggestions (JSON):
${JSON.stringify(all)}`
}

const SEV = { none: -1, low: 0, medium: 1, high: 2, critical: 3 }
const SEV_NAME = ['low', 'medium', 'high', 'critical']

function sevOf(v) {
  return SEV[v.severity] !== undefined ? SEV[v.severity] : 0
}

function medianSeverity(vs) {
  const xs = vs.map(sevOf).filter(x => x >= 0).sort((a, b) => a - b)
  if (!xs.length) return 'low'
  return SEV_NAME[xs[Math.floor((xs.length - 1) / 2)]]
}

function words(s) {
  return new Set(String(s || '').toLowerCase().match(/[a-z0-9_]{3,}/g) || [])
}

function jacc(a, b) {
  if (!a.size || !b.size) return 0
  let i = 0
  for (const x of a) if (b.has(x)) i++
  return i / (a.size + b.size - i)
}

function dedup(list) {
  const out = []
  for (const f of list) {
    const w = words(f.title + ' ' + f.description)
    const dup = out.find(g => g.file === f.file && Math.abs((g.line || 0) - (f.line || 0)) <= 3 && jacc(g._w, w) >= 0.35)
    if (dup) {
      dup.also_reported_by = (dup.also_reported_by || []).concat([f.lens])
      if (sevOf(f) > sevOf(dup)) dup.severity = f.severity
      continue
    }
    out.push(Object.assign({}, f, { _w: w }))
  }
  return out.map(f => {
    const g = Object.assign({}, f)
    delete g._w
    return g
  })
}

async function verifyFinding(f, sliceKey, i) {
  const tag = `${sliceKey}-${i}`
  const claim = JSON.stringify({ title: f.title, file: f.file, line: f.line, category: f.category, severity: f.severity, description: f.description, trigger: f.trigger, suggested_fix: f.suggested_fix })
  const first = await parallel([
    () => agent(tracePrompt(claim, tag + '-t'), { label: `refute:${tag}`, phase: 'Verify', schema: VERDICT, effort: 'high' }),
    () => agent(reproPrompt(claim, tag + '-r'), { label: `repro:${tag}`, phase: 'Verify', schema: VERDICT, effort: 'high' }),
  ])
  const names = ['refute', 'repro']
  const votes = first.map((v, k) => (v ? Object.assign({}, v, { by: names[k] }) : null)).filter(Boolean)
  const yes = votes.filter(v => v.real).length
  if (votes.length < 2 || yes === 1) {
    const t = await agent(tiePrompt(claim, votes, tag + '-x'), { label: `tiebreak:${tag}`, phase: 'Verify', schema: VERDICT })
    if (t) votes.push(Object.assign({}, t, { by: 'tiebreak' }))
  }
  const real = votes.filter(v => v.real)
  const confirmed = votes.length > 0 && real.length * 2 > votes.length
  return Object.assign({}, f, {
    id: tag,
    confirmed,
    final_severity: confirmed ? medianSeverity(real) : 'none',
    votes: votes.map(v => ({ by: v.by, real: v.real, severity: v.severity, reproduced: v.reproduced, evidence: v.evidence, fix: v.fix || '' })),
  })
}

async function findStage(slice) {
  const per = await parallel(slice.lenses.map(l => () =>
    agent(finderPrompt(slice, l), { label: `find:${slice.key}:${l}`, phase: 'Find', schema: FINDINGS, effort: 'high' })
      .then(r => ({ findings: ((r && r.findings) || []).map(f => Object.assign({}, f, { lens: l })), leads: (r && r.more_leads) || [] }))))
  const ok = per.filter(Boolean)
  if (ok.length < slice.lenses.length) log(`${slice.key}: ${slice.lenses.length - ok.length} finder(s) failed`)
  return { found: ok.flatMap(x => x.findings), leads: ok.flatMap(x => x.leads) }
}

async function round2Stage(prev, slice) {
  const r2 = await agent(round2Prompt(slice, prev.found), { label: `find2:${slice.key}`, phase: 'Find', schema: FINDINGS, effort: 'high' })
  const extra = ((r2 && r2.findings) || []).map(f => Object.assign({}, f, { lens: 'integration' }))
  const all = prev.found.concat(extra)
  const deduped = dedup(all)
  log(`${slice.key}: ${deduped.length} findings to verify (${all.length} raw, ${all.length - deduped.length} merged as duplicates)`)
  return { raw: all.length, found: deduped, leads: prev.leads.concat((r2 && r2.more_leads) || []) }
}

async function verifyStage(prev, slice) {
  const results = (await parallel(prev.found.map((f, i) => () => verifyFinding(f, slice.key, i)))).filter(Boolean)
  const lost = prev.found.length - results.length
  const confirmed = results.filter(r => r.confirmed)
  log(`${slice.key}: ${confirmed.length} of ${results.length} confirmed${lost ? `, ${lost} could not be verified` : ''}`)
  return {
    slice: slice.key,
    title: slice.title,
    raw: prev.raw,
    verified: results.length,
    unverified: lost,
    confirmed,
    refuted: results.filter(r => !r.confirmed).map(r => ({ title: r.title, file: r.file, line: r.line, severity: r.severity, votes: r.votes.map(v => ({ by: v.by, real: v.real, evidence: v.evidence })) })),
    leads: prev.leads,
  }
}

async function ideasFlow() {
  const per = await parallel(ANGLES.map(a => () =>
    agent(ideaPrompt(a), { label: `ideas:${a.key}`, phase: 'Ideas', schema: IDEAS, effort: 'high' })
      .then(r => ((r && r.suggestions) || []).map(s => Object.assign({}, s, { angle: a.key })))))
  const ok = per.filter(Boolean)
  const all = ok.flat()
  log(`ideas: ${all.length} suggestions from ${ok.length} of ${ANGLES.length} angles`)
  if (!all.length) return { ranked: [], dropped: [], raw: [] }
  const ranked = await agent(rankPrompt(all), { label: 'rank-ideas', phase: 'Rank', schema: RANKED, effort: 'high' })
  return ranked ? Object.assign({}, ranked, { raw_count: all.length }) : { ranked: [], dropped: [], raw: all }
}

phase('Find')
log('Reviewing 10 slices (~16k lines of project code). Vendored imports/ (38k third-party files) is out of scope.')
const both = await parallel([
  () => pipeline(SLICES, findStage, round2Stage, verifyStage),
  () => ideasFlow(),
])
const bugs = (both[0] || []).filter(Boolean)
const missing = SLICES.length - bugs.length
if (missing) log(`${missing} slice(s) did not finish their pipeline`)
return { bugs, ideas: both[1] }
