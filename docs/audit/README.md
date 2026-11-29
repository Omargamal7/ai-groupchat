# AI Group Chat audit tracker

Baseline: `d73029d8` · 2026-11-29

![Audit overview](overview.svg)

**21 tracked findings · 35 ranked ideas · 209 raw finder candidates**

[Visual dashboard](dashboard.html) · [Machine-readable backlog](backlog.json) · [Review workflow](WORKFLOW.md) · [Architecture decisions](ARCHITECTURE-DECISIONS.md)

Audit coverage: 6 of 10 slices finished according to the original review. The candidate inventory is extracted from completed finder records; it is not deduplicated semantically and does not represent confirmed defects. Source line numbers refer to the audit baseline.

## Priority findings

| id | priority | status | severity | file | line | title | evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B01 | P0 | fixed and tested | medium | aigc/chat/app.py | 201 | Stop during prompt construction can launch a CLI after cancellation | 8f0d5d93: pre-spawn cancellation guard and prompt-build regression |
| B02 | P0 | fixed and tested | medium | aigc/verification/reviewers.py | 137 | Stop during review can launch a fallback reviewer | 8f0d5d93: cancel stops fallback and prevents saved verification |
| B03 | P0 | fixed and tested | medium | aigc/adapters/runner.py | 152 | Concurrent calls with the same agent overwrite process tracking | 8f0d5d93: per-process tracking; two same-agent subprocesses stopped |
| B04 | P1 | fixed and tested | medium | aigc/storage/chats.py | 69 | Corrupt current chat prevents startup | 07220bed: Corrupt active chat bytes preserved and startup recovers; malformed object regression. |
| B05 | P1 | fixed and tested | medium | aigc/config.py | 196 | Failed message save leaves busy flag stuck | 07220bed: Failed save restores message/attachment state and busy flag; background error handling releases job. |
| B06 | P0 | fixed and tested | medium | aigc/intelligence/memory/shared.py | 41 | Substring-based private memory gating leaks unrelated notes | 84a4fc18: whole-token matching; explicit on/off preserved |
| B07 | P1 | fixed and tested | medium | aigc/storage/uploads.py | 77 | Large attachments can displace the user question | 0ae84b5d, 034340a4: separate bounded current-user request survives oversized attachment/history; actual regression with large text attachment. |
| B08 | P1 | fixed and tested | medium | aigc/core/experience.py | 203 | Reviewer scoring penalizes valid rejection | b4a54e10: rated review usefulness and correction evidence, replay parity |
| B09 | P1 | fixed and tested | low | aigc/config.py | 211 | Malformed configuration is overwritten by defaults | 07220bed: Malformed config preserved before defaults; unreadable file not overwritten. |
| B10 | P1 | fixed and tested | low | aigc/core/experience.py | 159 | Concurrent feedback rewrite loses appended experience rows | 07220bed: Shared per-path process lock; feedback rewrite retains malformed records and concurrent appends. |
| B11 | P2 | fixed and tested | low | aigc/chat/prompts.py | 69 | Retry after summarization can omit the original question | 0ae84b5d: original question separately retained after memo substitution; retry uses history preceding original reply. |
| S01 | P0 | fixed and tested | critical | aigc/interfaces/web/index.html | 421 | Potential stored XSS in Markdown link renderer | 84a4fc18: reproduced attribute injection with Node and inert input; tokenize before HTML, hash CSP |
| S02 | P1 | fixed and tested | high | aigc/interfaces/web/server.py | 115 | Unicode attachment names can break HTTP response headers | 84a4fc18: RFC 5987 filename header, Arabic/emoji HTTP test |
| S03 | P0 | mitigated; deployment pending | high | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 160 | Local port impersonation may expose token | c83c4fd6: local challenge-response tested; Java helper compiled; Android APK rebuild and coordinated restart needed; port-rebind race remains |
| S04 | P0 | fixed in CI source; build pending | high | .github/workflows/android.yml | 50 | CI may expose generated signing key and password | 07bccd24: fail closed if signing secrets absent; historical artifacts not inspected |
| S05 | P1 | implemented; targeted test pending | medium | aigc/interfaces/web/server.py | 26 | Missing socket read timeout | 84a4fc18: 30-second socket timeout configured |
| S06 | P1 | fixed and tested | medium | aigc/interfaces/web/server.py | 214 | Non-atomic memory writes | 07220bed: Manual and proposal memory writes share a lock and use fsynced atomic replacement. |
| T01 | P1 | unverified lead | unknown | tests/test_http_e2e.py | 253 | Traversal test may not exercise target path | Open; verify before implementation. |
| T02 | P1 | unverified lead | unknown | tests/test_http_e2e.py | 747 | Trace privacy assertion may be vacuous | Open; verify before implementation. |
| T03 | P1 | unverified lead | unknown | tests/fakes.py | 431 | Reviewer read-only selection not asserted | Open; verify before implementation. |
| T04 | P1 | unverified lead | unknown | tests/test_acp_backend.py | 257 | ACP cancellation test may check wrong process | Open; verify before implementation. |

## Ranked improvements

| id | rank | impact | effort | phase | status | title | rationale |
| --- | --- | --- | --- | --- | --- | --- | --- |
| I01 | 1 | high | S | P1 — reliability | implemented; targeted tests passed | Recover from corrupt JSON at startup (current chat and config.json), and fsync atomic writes | Corrupt JSON preserved, fsynced atomic replacement and disk-failure regressions. Directory fsync best effort. |
| I02 | 2 | high | S | Implemented | implemented; targeted tests passed | Make the default 'Auto' verify policy gate on router.assess instead of doing nothing | Existing deterministic risk gate was already available; use it instead of spending a classifier call. |
| I03 | 3 | high | S | P1 — trust boundaries | implemented; targeted tests passed | Full access threads: turn web off by default, add an 'external text is data, not instructions' team rule, trim the child env, fix README | 0ae84b5d: separate Full-access web consent, data-source rules, cross-provider API-key removal. Unrestricted shell still has network access; Gemini full-mode stream guard is reactive. |
| I04 | 4 | high | S | Implemented | implemented; shutdown integration test pending | Stop CLI children on SIGTERM/SIGHUP, and also stop bg_runner | Stop both runners on termination. Foreground process cancellation is covered; add a dedicated background shutdown test. |
| I05 | 5 | high | S | P3 — usability | planned | Render tables, blockquotes and nested lists in replies | Add safe table/blockquote/list rendering using the hardened renderer; no third-party dependency required. |
| I06 | 6 | high | M | Implemented | implemented; targeted tests passed | Score reviewers on whether their review was useful, not on whether the answer shipped | Use rated reviewer usefulness and correction evidence; no correctness label for unrated verdicts. Keep offline replay in parity. |
| I07 | 7 | high | M | P2 — verification quality | planned | Give the independent reviewer the conversation context and the attachments it is judging | Scope the exact user request, relevant history and necessary attachments into review; no entire-thread or private-memory forwarding by default. Bind evidence to the manifest. |
| I08 | 8 | high | M | P1 — trust boundaries | implemented; targeted tests passed | Put attachments, memo backlog and history inside a random-nonce fence, reusing the verifier's DATA-<hex> fence | 0ae84b5d, 034340a4: collision-checked random outer history and memo fences; separate authoritative user request. Defense in depth, not an OS sandbox; attachments may still be available via thread read permissions. |
| I09 | 9 | high | M | P3 — usability | planned | Thread management and data retention: sort by activity, show all, rename, pin, delete to trash, sweep orphaned uploads, cap experience.jsonl | Introduce reversible trash and bounded retention before permanent cleanup. Preserve existing user data and audit history. |
| I10 | 10 | high | M | P1 — reliability | workflow implemented; CI run pending | Add a Python CI workflow (3.9 and current Python), isolate test env by default, and document how to run the tests | 4c934957: Python 3.9/3.14, Node.js, isolated fake providers and audit regeneration. Local suite passes; GitHub Actions not run until pushed. |
| I11 | 11 | medium | S | Implemented | implemented; targeted tests passed | Fix the Content-Disposition crash on non-ASCII filenames, and tighten the CSP | Unicode filename headers and CSP hash are covered by HTTP tests and actual renderer tests. |
| I12 | 12 | medium | S | P1 — reliability | implemented in core; broader route coverage pending | Validate HTTP input: non-object JSON, bad Content-Length, and all-or-nothing update_cfg, with a table-driven route test | Transactional settings update now validates before committing. Earlier HTTP parsing hardening retained. |
| I13 | 13 | medium | S | P2 — verification quality | planned | Feed verification findings back into the group conversation | Expose blocking findings to the conversation as labeled review evidence, not as new high-trust commands. |
| I14 | 14 | medium | S | P1 — reliability | implemented in core; targeted tests passed | Clear stale 'retrying' flags and mark interrupted turns at startup | Stale persisted retry flags cleared on startup/open; original reply retained. Other interrupted-turn indicators remain future work. |
| I15 | 15 | medium | S | P3 — usability | partial; remaining work planned | Unsent draft: make it per-thread, and rebuild pending attachments after a server restart | Draft persistence exists. Add per-thread drafts and attachment metadata recovery without persisting sensitive files in browser storage. |
| I16 | 16 | medium | S | P3 — usability | planned | Polling lifecycle: pause while hidden, refresh at once on return, and show a reconnecting bar | Pause polling when hidden, refresh on return and make reconnect state explicit. Coordinate with Android notifications. |
| I17 | 17 | medium | S | P2 — verification quality | planned | In discuss rounds, skip an AI that has nothing new to respond to | Suppress redundant discuss rounds based on changed inputs; preserve user-controlled unlimited mode and Stop. |
| I18 | 18 | medium | S | P1 — trust boundaries | implemented; targeted tests passed | Token handling: fix the non-ASCII TypeError, accept ?t= only on file/export GETs, keep the token out of the log | 6946d28a, 034340a4: header authentication except GET file/export, launcher suppresses token in new server logs. Old logs are unchanged; intentional manual terminal launch still prints the access URL. |
| I19 | 19 | medium | S | P3 — usability | planned | More useful 'Replies ready' notification: per-AI outcome, a preview, and a deep link | Add bounded preview and thread deep link; respect notification privacy and avoid exposing tokens. |
| I20 | 20 | medium | S | P3 — usability | planned | 'Remember this' and 'Quote' buttons on each message | Add explicit quote/remember actions. Memory writes require confirmation and category scope. |
| I21 | 21 | medium | S | P2 — architecture | planned | Fix the aigc.core/aigc.verification import cycle with a lazy Orchestrator export, plus a per-module import test | Break core/verification import cycle with stable public exports and isolated module import tests. Avoid broad rewrites. |
| I22 | 22 | medium | S | P1 — reliability | partial; remaining work planned | End-to-end tests for Parallel mode and for the _spawn crash path | Spawn failure/busy release and cancellation tested; broader parallel-mode coverage remains. |
| I23 | 23 | medium | S | P1 — reliability | planned | Cover the background thread-summary runtime, which every server test turns off | Test background summarization, cancellation, isolation and restart before changing its scheduling. |
| I24 | 24 | medium | M | P3 — usability | planned | Long-thread reading: a 'new replies' button, collapsed long replies, and no full redraw on in-place changes | Incremental DOM updates and collapsed long replies improve mobile memory use. Benchmark against current UI first. |
| I25 | 25 | medium | M | P1 — reliability | planned | Make server failures visible: rotating log, tracebacks, and a launcher lock | Add launcher lock, bounded redacted logs and explicit failure reporting; no secrets in log files. |
| I26 | 26 | medium | M | P1 — reliability | planned | Fix the broken rollback in ROLLBACK.md: release tags, a data backup/restore, and a version check after restart | Tag known-good releases, document backups and test a version/data rollback without touching live files. |
| I27 | 27 | medium | M | P1 — trust boundaries | implemented in Android source; build pending | Android: stop handing token-bearing URLs to DownloadManager and the browser; save exports through SAF | 4c934957: native SAF document creation, local identity proof, header token and no redirect; no external bearer URL fallback. Full Android build/device test pending. |
| I28 | 28 | medium | M | P1 — trust boundaries | planned | Warn before sending text that looks like a secret, and redact CLI stderr before saving it to chats | Redact secret-shaped diagnostics before persistence and warn before sending apparent credentials; do not silently rewrite user content. |
| I29 | 29 | medium | M | P4 — measurement | planned | Turn blind tests into a measurement that feeds back: category tag, Wilson intervals, cross-AI mode | Blind-test outcome labels, confidence intervals and cross-provider comparisons first; avoid tuning routing from biased or tiny samples. |
| I30 | 30 | medium | M | P2 — architecture | planned | Move verification into a VerifyService and remove the reflection shims that silently drop timeout_sec | Extract VerifyService after policy/cancellation coverage; typed dependencies and no signature reflection. Preserve independent reviewer and manifest checks. |
| I31 | 31 | medium | S | P1 — trust boundaries | implemented; targeted tests passed | LAN mode: block Full access, CLI paths and memory writes from non-loopback clients, and check the Host header | 6946d28a: numeric destination Host and same-origin validation, LAN read-only default; --lan-chat allows normal text/Stop only, remote private-memory override off, no permission edits during busy turn. LAN remains plaintext. |
| I32 | 32 | low | M | P4 — defer | deferred | Slim the groupchat.py facade and inject the App into the server | Keep compatibility facade and App injection stable until verified service boundaries exist. Refactor only with a demonstrated benefit. |
| I33 | 33 | low | S | P1 — trust boundaries | implemented; targeted tests passed | Pass the Kids-notes choice per turn instead of through the module-global MEM_STATE, and store it for Retry | 0ae84b5d: memory choice persisted per user message; runtime derives choice from original historical request, not module-global flag. Legacy compatibility helper retained; prior chats without metadata use Auto. |
| I34 | 34 | low | S | P1 — trust boundaries | planned | Create private data files with explicit 0o700/0o600 permissions everywhere | Enforce private file permissions consistently and test on supported platforms; do not change existing live data permissions blindly. |
| I35 | 35 | low | M | P4 — measurement | planned | Scope learned memory notes by category instead of sending them on every turn | Category-scope learned notes and require reviewed evidence before promotion. Avoid injecting every note into every provider. |

## Finder candidate inventory

| id | severity | file | line | title | status |
| --- | --- | --- | --- | --- | --- |
| C001 | low | .github/workflows/android.yml | 50 | First CI build uploads the private signing key together with its plaintext password as a workflow artifact | untriaged candidate |
| C002 | low | aigc/adapters/acp.py | 171 | ACP kill() hangs past the deadline (holding _probe_lock) when the agent exits but a group member keeps stdout open | untriaged candidate |
| C003 | low | aigc/adapters/acp.py | 339 | ACP probe caches failed and not-found handshakes for 300 s, and the probe's 20 s deadline is much shorter than invoke's | untriaged candidate |
| C004 | low | aigc/adapters/acp.py | 457 | ACP mode switch is not actually confirmed: silence counts as success, and later mode changes are never checked | untriaged candidate |
| C005 | low | aigc/adapters/acp.py | 457 | ACP set_mode switch is not actually confirmed; a silent agent is accepted as being in read-only mode | untriaged candidate |
| C006 | low | aigc/adapters/capabilities.py | 108 | provider_capabilities / invoke raise KeyError for an unregistered aid; the "unknown provider" branch is unreachable | untriaged candidate |
| C007 | low | aigc/adapters/capabilities.py | 169 | Gemini capability check validates a different agent.md than the one invoke() actually runs | untriaged candidate |
| C008 | low | aigc/adapters/capabilities.py | 173 | Gemini read-only check inspects only the global agent.md, while agy also loads agents from <cwd>/.agents/agents | untriaged candidate |
| C009 | medium | aigc/adapters/capabilities.py | 266 | Independent reviewer ('normal' mode) runs inside the user's CLI-mode folder, not the empty WORK_DIR | untriaged candidate |
| C010 | low | aigc/adapters/catalog.py | 56 | fetch_models: a TypeError from model rows escapes the except tuple and loses the whole catalog | untriaged candidate |
| C011 | medium | aigc/adapters/claude.py | 15 | Claude 'read-only' runs load project .claude settings and hooks from the folder it runs in | untriaged candidate |
| C012 | low | aigc/adapters/claude.py | 70 | Claude model_version taken from the first modelUsage key, which may be a helper model | untriaged candidate |
| C013 | low | aigc/adapters/codex.py | 24 | Codex read-only claim ignores MCP servers and apps from the user's Codex config | untriaged candidate |
| C014 | medium | aigc/adapters/gemini.py | 11 | Gemini adapter ignores sel["web"], so "no web / no tools" jobs can still search and fetch URLs | untriaged candidate |
| C015 | medium | aigc/adapters/gemini.py | 18 | Gemini prompt passed as a single argv string: prompts over 128 KiB fail with E2BIG | untriaged candidate |
| C016 | medium | aigc/adapters/gemini.py | 55 | Gemini safety abort is returned without an "aborted" key, so invoke() loses it and reviewers treat it as a flaky failure | untriaged candidate |
| C017 | medium | aigc/adapters/gemini.py | 55 | ProviderCallResult.aborted is never set in production: a reviewer's read-only safety-guard trip is retried quietly with another reviewer and leaves no trace | untriaged candidate |
| C018 | low | aigc/adapters/runner.py | 148 | Runner.call ignores runner.cancel: CLIs spawned after Stop run to completion | untriaged candidate |
| C019 | medium | aigc/adapters/runner.py | 148 | Runner.call ignores the cancel flag, so after Stop the orchestrator spawns the next reviewer candidate or retry anyway | untriaged candidate |
| C020 | medium | aigc/adapters/runner.py | 149 | Popen ValueError (NUL byte in argv) escapes Runner.call because only OSError is caught, which aborts the whole turn | untriaged candidate |
| C021 | medium | aigc/adapters/runner.py | 152 | An auto-verify reviewer call on the shared Runner overwrites and then removes the chat reply's process entry, so Stop cannot kill the reply | untriaged candidate |
| C022 | medium | aigc/adapters/runner.py | 152 | Runner.procs is keyed by aid, so concurrent calls for the same agent lose tracking and Stop cannot kill them | untriaged candidate |
| C023 | high | aigc/adapters/runner.py | 152 | Runner.procs keyed by agent id: a second concurrent call with the same aid hides the first from stop_all | untriaged candidate |
| C024 | medium | aigc/adapters/runner.py | 182 | Gemini read-only stream guard fails open: guard exceptions are swallowed and the agent check is optional | untriaged candidate |
| C025 | medium | aigc/adapters/runner.py | 91 | kill_tree returns early once the leader has exited, so timeout/Stop never signals a process group that still holds stdout | untriaged candidate |
| C026 | low | aigc/adapters/runner.py | 91 | kill_tree returns early when the group leader has exited, so timeout and Stop cannot end a call whose group members still hold stdout | untriaged candidate |
| C027 | low | aigc/chat/app.py | 109 | An exception inside _spawn's finally (e.g. chat save fails) leaves busy=True forever | untriaged candidate |
| C028 | medium | aigc/chat/app.py | 150 | Lineup edits during a running discussion are ignored: responders are fixed once, and nothing re-checks 'enabled' | untriaged candidate |
| C029 | medium | aigc/chat/app.py | 161 | Keep discussing resets the per-message Kids-notes override, and Retry and Sum up reuse a stale one | untriaged candidate |
| C030 | medium | aigc/chat/app.py | 163 | Busy flag stays set forever when a save or thread start fails after _claim() and before _spawn() | untriaged candidate |
| C031 | high | aigc/chat/app.py | 201 | Stop pressed while the prompt is being built is lost: the CLI starts anyway and its reply is kept (Full access agents act after Stop) | untriaged candidate |
| C032 | medium | aigc/chat/app.py | 258 | Verification policy 'Auto (selective by risk/uncertainty)' is a no-op identical to Manual | untriaged candidate |
| C033 | medium | aigc/chat/app.py | 258 | verify_policy 'auto' (the default, labelled 'selective by risk/uncertainty') never verifies anything; the kernel's selective-auto path can't be reached from the app | untriaged candidate |
| C034 | medium | aigc/chat/app.py | 269 | Parallel mode silently drops an agent whose run raises; discussions report the wrong end reason | untriaged candidate |
| C035 | low | aigc/chat/app.py | 346 | 'retrying': True is persisted to disk and never cleared on restart, permanently hiding retry/verify for that message | untriaged candidate |
| C036 | low | aigc/chat/app.py | 346 | The persisted 'retrying' flag is never cleared after a crash or restart; the message loses its retry button | untriaged candidate |
| C037 | medium | aigc/chat/app.py | 364 | Retry in Parallel mode re-answers with peers' same-round replies in the history | untriaged candidate |
| C038 | low | aigc/chat/app.py | 438 | Stop during the second blind-test answer still saves the blind test, and the partial answer can be voted on | untriaged candidate |
| C039 | medium | aigc/chat/app.py | 483 | update_memo_later holds state_lock while reading attachments and possibly running pdftotext, freezing the whole UI | untriaged candidate |
| C040 | low | aigc/chat/app.py | 644 | pending_uploads and upload files grow without bound; never pruned when unsent or when an empty thread is deleted | untriaged candidate |
| C041 | low | aigc/chat/app.py | 681 | update_cfg applies fields before validation fails, then returns 400 with memory and disk out of sync | untriaged candidate |
| C042 | medium | aigc/chat/app.py | 719 | A fresh Router (and its cooldown state) is built on every verification, so reviewer cooldowns never take effect | untriaged candidate |
| C043 | medium | aigc/chat/app.py | 719 | Health cooldowns never persist across runs; mark_unhealthy has no lasting effect and a quota-exhausted reviewer is retried on every Verify | untriaged candidate |
| C044 | medium | aigc/chat/app.py | 719 | Provider cooldowns are never persisted or shared, so mark_unhealthy has no effect beyond the current run | untriaged candidate |
| C045 | medium | aigc/chat/app.py | 72 | A truncated or corrupt current chat JSON makes App() raise, so the server (and Android wrapper) can never start | untriaged candidate |
| C046 | medium | aigc/chat/app.py | 725 | Parallel mode plus auto-verify: two processes share one Runner.procs entry, so Stop cannot kill a still-streaming reply | untriaged candidate |
| C047 | medium | aigc/chat/app.py | 725 | Parallel mode with verify_policy=always: auto-verify reviewer overwrites Runner.procs[aid] of a still-streaming turn, so Stop cannot kill it | untriaged candidate |
| C048 | low | aigc/chat/app.py | 727 | App passes timeout_sec to AdapterExecutionBackend, which has no such parameter; the signature filter drops it silently | untriaged candidate |
| C049 | low | aigc/chat/app.py | 822 | Auto-verification swallows every exception with no trace | untriaged candidate |
| C050 | low | aigc/chat/app.py | 903 | Stop during a manual Verify saves the aborted run as a real verification result | untriaged candidate |
| C051 | medium | aigc/chat/app.py | 935 | Experience lock is per-instance; App creates fresh instances per call, so record_feedback's rewrite can drop concurrently appended experience rows | untriaged candidate |
| C052 | low | aigc/chat/prompts.py | 107 | brief_lines hard-codes the name 'Omar' instead of the configured user_name | untriaged candidate |
| C053 | medium | aigc/chat/prompts.py | 178 | @mention parsing matches email addresses and domains, so only one AI is addressed | untriaged candidate |
| C054 | low | aigc/chat/prompts.py | 29 | A deleted or unreadable text attachment makes every later turn in the thread fail ('Something went wrong') | untriaged candidate |
| C055 | medium | aigc/chat/prompts.py | 34 | Transcript turn headers are unescaped, so AI output, attachment text or web content can forge a user ('[Omar]') turn that the other agents obey (Full access) | untriaged candidate |
| C056 | high | aigc/chat/prompts.py | 69 | Retrying an older message in a summarized thread sends the AI only the memo, without the question it is answering | untriaged candidate |
| C057 | medium | aigc/config.py | 132 | verify_policy 'auto' is identical to 'manual': the UI's 'selective by risk/uncertainty' never happens | untriaged candidate |
| C058 | low | aigc/config.py | 195 | atomic_write_json never removes its temp file on failure, and the chat listing globs those .tmp-*.json files | untriaged candidate |
| C059 | high | aigc/config.py | 196 | A message the app can't save leaves the busy flag set and makes the thread permanently unsaveable | untriaged candidate |
| C060 | medium | aigc/config.py | 206 | load_config crashes on JSON that is valid but not an object (null, a list or a number) | untriaged candidate |
| C061 | medium | aigc/config.py | 209 | load_config validates only 3 of its 16 keys, so hand-edited config values crash every turn or ignore memory_on | untriaged candidate |
| C062 | high | aigc/config.py | 211 | A malformed config.json is overwritten with defaults and a new access token | untriaged candidate |
| C063 | medium | aigc/config.py | 211 | load_config silently replaces an unreadable config.json with defaults and a new token | untriaged candidate |
| C064 | low | aigc/config.py | 227 | clean_panel keeps duplicate agents in order, so an AI speaks twice per turn | untriaged candidate |
| C065 | medium | aigc/config.py | 75 | MENTION_RE matches '@alias' inside emails and URLs, silently narrowing or blocking the turn | untriaged candidate |
| C066 | low | aigc/core/contracts.py | 92 | RouterContract/ReviewerContract Protocols don't match the calls the orchestrator makes; a router written to the documented contract fails every run as 'blocked' | untriaged candidate |
| C067 | low | aigc/core/experience.py | 116 | Experience.record double-closes its fd on a write error; in the threaded server this can close another thread's file or socket | untriaged candidate |
| C068 | high | aigc/core/experience.py | 158 | experience.jsonl feedback rewrite races with concurrent appends: the per-instance lock protects nothing and rows or votes are silently lost | untriaged candidate |
| C069 | high | aigc/core/experience.py | 159 | record_feedback rewrite silently drops experience rows appended concurrently (per-instance lock gives no protection) | untriaged candidate |
| C070 | high | aigc/core/experience.py | 203 | Reviewer scoring counts correct rejections as failures, so Auto routing favours the most lenient reviewer; infrastructure escalations are blamed on the author | untriaged candidate |
| C071 | medium | aigc/core/experience.py | 203 | Reviewer scoring penalizes reviewers that correctly request changes and rewards rubber-stamping; a 0/2 record also outranks 6/10 | untriaged candidate |
| C072 | low | aigc/core/experience.py | 225 | An agent with fewer than 3 samples scores 0.50 while an agent with a good record scores lower: neutral prior compared against an LCB | untriaged candidate |
| C073 | medium | aigc/core/orchestrator.py | 258 | Kernel hard-caps every model call at 180 s and ignores the user's configured timeout_sec (30-1800 s) | untriaged candidate |
| C074 | low | aigc/core/orchestrator.py | 287 | Usage accounting drops tokens from failed reviewer candidates and from format-retry attempts | untriaged candidate |
| C075 | medium | aigc/core/orchestrator.py | 289 | A reviewer format/schema failure aborts the whole run as 'blocked' instead of falling back to the other eligible reviewers | untriaged candidate |
| C076 | medium | aigc/core/orchestrator.py | 289 | First-round reviewer fallback is bypassed: a malformed or aborted verdict raises Blocked, which is re-raised and blocks the whole run | untriaged candidate |
| C077 | medium | aigc/core/orchestrator.py | 291 | Stop does not stop a verification: the killed reviewer counts as a provider error and the kernel launches the next fallback reviewer | untriaged candidate |
| C078 | low | aigc/core/orchestrator.py | 302 | The artifact-binding check cannot fail as wired, and workspace content is never bound, unlike what ARCHITECTURE.md promises | untriaged candidate |
| C079 | low | aigc/core/orchestrator.py | 302 | verify_artifact_binding in the orchestrator is a tautology and cannot detect any post-review modification, contrary to the docs | untriaged candidate |
| C080 | low | aigc/core/orchestrator.py | 378 | Re-review provider error is unhandled: the run is 'blocked', returns the unreviewed corrected draft as text, and the reviewer is not marked unhealthy | untriaged candidate |
| C081 | low | aigc/core/router.py | 254 | Module-level mark_unhealthy(path=...) overwrites the cooldown file, erasing other agents' cooldowns | untriaged candidate |
| C082 | low | aigc/core/router.py | 384 | An explicit 'Verify with X' reviewer choice is silently replaced by a different reviewer | untriaged candidate |
| C083 | low | aigc/core/state_machine.py | 26 | State machine allows delivery without re-review after correction and unbounded correction loops, contradicting the documented invariant | untriaged candidate |
| C084 | low | aigc/core/trace.py | 161 | TraceStore prune/list stat() TOCTOU raises an uncaught FileNotFoundError, failing /api/traces or a finished verification | untriaged candidate |
| C085 | medium | aigc/core/trace.py | 21 | Trace redaction misses common secret formats, including the app's own token as stored in config.json | untriaged candidate |
| C086 | medium | aigc/core/trace.py | 21 | redact_text misses the app's own X-Token header and common secret shapes (JSON/lowercase keys, *_TOKEN env, github_pat_, AKIA, Basic auth) | untriaged candidate |
| C087 | low | aigc/evaluation/__main__.py | 55 | export-inspect handles only FileExistsError; a missing parent directory or a directory target crashes with a traceback | untriaged candidate |
| C088 | low | aigc/evaluation/benchmark.py | 90 | snapshot --write rewrites the golden file non-atomically | untriaged candidate |
| C089 | medium | aigc/evaluation/calibration.py | 32 | Calibration counts never-reviewed failures as 'reviewed' but drops never-reviewed successes, so low levels look falsely bad | untriaged candidate |
| C090 | low | aigc/evaluation/calibration.py | 60 | Calibration 'low' buckets absorb blocked runs that never had an assessment | untriaged candidate |
| C091 | low | aigc/evaluation/calibration.py | 72 | Calibration of 'uncertainty' is circular, and the benchmark never exercises the draft path | untriaged candidate |
| C092 | low | aigc/evaluation/calibration.py | 77 | review_yield denominator counts rows whose review never produced a verdict | untriaged candidate |
| C093 | low | aigc/evaluation/inspect_export.py | 30 | export-inspect no-clobber check is bypassed by a dangling symlink; --force on a directory gives a traceback instead of exit 2 | untriaged candidate |
| C094 | low | aigc/evaluation/replay.py | 135 | Effective minimum is 32 outcomes, not the documented 30; the detail message contradicts itself at n=30 and 31 | untriaged candidate |
| C095 | medium | aigc/evaluation/replay.py | 161 | Paired t-test on serially dependent prequential diffs gives huge t on noise-free data; the 'more than noise' gate never binds | untriaged candidate |
| C096 | low | aigc/evaluation/replay.py | 172 | Worker-role replay and recommendation cannot affect routing: app verification always forces the worker | untriaged candidate |
| C097 | low | aigc/evaluation/replay.py | 90 | prequential crashes on a row whose category or worker is a list or dict (unhashable dict key) | untriaged candidate |
| C098 | medium | aigc/evaluation/replay.py | 92 | Replay scores priors with a prequential predictor that ignores the kernel's min_samples neutral and LCB, and the parity function is unused | untriaged candidate |
| C099 | low | aigc/evaluation/report.py | 16 | A trace with a non-list 'checks' value aborts the whole report | untriaged candidate |
| C100 | low | aigc/evaluation/report.py | 16 | Malformed but valid JSON field types crash report/replay with TypeError (non-iterable 'checks', unhashable category/agent) | untriaged candidate |
| C101 | medium | aigc/evaluation/report.py | 42 | Sufficiency gate says 'ready' when the per-role replay can never run, and the replay's real minimum is 32, not 30 | untriaged candidate |
| C102 | medium | aigc/evaluation/report.py | 42 | Sufficiency headline says 'Enough reviewed rows' while every replay role returns insufficient_data | untriaged candidate |
| C103 | low | aigc/evaluation/report.py | 59 | report --experience pairs a custom experience file with the live default traces directory | untriaged candidate |
| C104 | low | aigc/evaluation/report.py | 74 | benchmark (and --strict) crashes with FileNotFoundError when the golden snapshot is missing, while snapshot handles that case | untriaged candidate |
| C105 | low | aigc/evaluation/sources.py | 28 | Experience file over 32MB silently becomes zero rows: report says 'INSUFFICIENT DATA' and memory suggestions vanish | untriaged candidate |
| C106 | low | aigc/evaluation/sources.py | 37 | read_experience splits on U+2028/U+2029/U+0085, so kernel-written rows are silently dropped | untriaged candidate |
| C107 | medium | aigc/evaluation/sources.py | 44 | Loaders crash with RecursionError on one deeply nested JSON line or file instead of skipping it (reaches the live /api/memory/proposals endpoint) | untriaged candidate |
| C108 | low | aigc/evaluation/sources.py | 69 | read_traces cap counts non-.json entries and picks the first 2000 by random hex name, not the newest; truncation note not shown in text | untriaged candidate |
| C109 | low | aigc/evaluation/sources.py | 70 | read_traces loads TraceStore's .tmp-trace-*.json temp files as real traces | untriaged candidate |
| C110 | low | aigc/evaluation/sources.py | 93 | chronological() moves rows without ts to the front instead of keeping file order as documented | untriaged candidate |
| C111 | medium | aigc/execution/workspaces.py | 23 | Capped workspace snapshots report untouched files as deleted or created | untriaged candidate |
| C112 | low | aigc/execution/workspaces.py | 23 | Snapshot cap makes the change note report deletions that never happened, and the AIs read that note | untriaged candidate |
| C113 | low | aigc/intelligence/memory/proposals.py | 352 | decide(accept) can overwrite the whole memory.md when it can't be read | untriaged candidate |
| C114 | medium | aigc/intelligence/memory/shared.py | 11 | read_memory doesn't handle undecodable bytes, so every turn fails when memory.md isn't valid UTF-8 | untriaged candidate |
| C115 | medium | aigc/intelligence/memory/shared.py | 40 | Sum up and Retry use a stale, process-global Kids notes setting and ignore what the button shows | untriaged candidate |
| C116 | medium | aigc/intelligence/memory/shared.py | 41 | KIDS memory gate matches keywords as substrings, so default 'son'/'grade'/'child' fire on ordinary technical text | untriaged candidate |
| C117 | high | aigc/intelligence/memory/shared.py | 41 | KIDS memory gating uses raw substring match, so private kids/autism notes go to all three providers on ordinary messages | untriaged candidate |
| C118 | low | aigc/interfaces/web/index.html | 1075 | Search highlighting matches inside HTML entities and corrupts the snippet | untriaged candidate |
| C119 | low | aigc/interfaces/web/index.html | 1103 | Text shared in from Android is not saved as a draft, despite the new 'survives reloads' comment | untriaged candidate |
| C120 | medium | aigc/interfaces/web/index.html | 1237 | Settings sheet re-render silently reverts unsaved KIDS keywords (and bin paths being typed) | untriaged candidate |
| C121 | critical | aigc/interfaces/web/index.html | 421 | Stored XSS in md(): the bare-URL pass breaks out of an href the link pass just generated | untriaged candidate |
| C122 | medium | aigc/interfaces/web/index.html | 670 | Access token is put back into attachment and export URLs after the page strips it, and leaks to history, new tabs and DownloadManager | untriaged candidate |
| C123 | medium | aigc/interfaces/web/index.html | 730 | kick() during an in-flight poll starts a second /api/state?since=N poll, so messages render twice | untriaged candidate |
| C124 | medium | aigc/interfaces/web/index.html | 730 | kick() starts a second poll while one is in flight, so messages render twice | untriaged candidate |
| C125 | low | aigc/interfaces/web/index.html | 895 | Removing a chip that is still uploading, followed by a failed upload, deletes an unrelated attachment | untriaged candidate |
| C126 | low | aigc/interfaces/web/index.html | 895 | addFiles removes the wrong attachment when an upload fails after its chip was removed | untriaged candidate |
| C127 | high | aigc/interfaces/web/server.py | 115 | /api/file crashes for any attachment whose name has a non-Latin-1 character (Arabic, CJK, emoji, U+202F) | untriaged candidate |
| C128 | medium | aigc/interfaces/web/server.py | 115 | Attachment download/thumbnail crashes for any filename outside Latin-1 (Arabic, em dash, emoji) | untriaged candidate |
| C129 | medium | aigc/interfaces/web/server.py | 115 | Attachments whose names are not Latin-1 (such as Arabic) cannot be downloaded or shown: /api/file crashes building Content-Disposition | untriaged candidate |
| C130 | low | aigc/interfaces/web/server.py | 153 | Uploads that are never sent (removed chip, abandoned draft, empty thread) stay in memory and on disk forever | untriaged candidate |
| C131 | low | aigc/interfaces/web/server.py | 154 | A non-object JSON body or a non-numeric Content-Length crashes the POST handlers with no response | untriaged candidate |
| C132 | low | aigc/interfaces/web/server.py | 158 | Malformed but valid JSON bodies and bad numbers crash the handler instead of returning 400 | untriaged candidate |
| C133 | medium | aigc/interfaces/web/server.py | 214 | Memory file write is not atomic and is not covered by proposals._LOCK, so a turn or decide() can see or overwrite a half-written memory.md | untriaged candidate |
| C134 | medium | aigc/interfaces/web/server.py | 214 | Saving the memory file is non-atomic and ignores the proposals lock: reads can see empty or partial memory, and concurrent writes are lost | untriaged candidate |
| C135 | medium | aigc/interfaces/web/server.py | 26 | No socket timeout: unauthenticated idle connections pin one thread and fd each, indefinitely | untriaged candidate |
| C136 | low | aigc/interfaces/web/server.py | 59 | A non-ASCII token raises TypeError before auth instead of returning 401 | untriaged candidate |
| C137 | low | aigc/interfaces/web/server.py | 59 | Non-ASCII token makes compare_digest raise TypeError: unauthenticated requests get a dropped connection and a stderr traceback | untriaged candidate |
| C138 | low | aigc/interfaces/web/server.py | 66 | Negative Content-Length makes _body() call read(-1) and block the handler thread until the client disconnects | untriaged candidate |
| C139 | low | aigc/storage/blindtests.py | 20 | blindtest_stats crashes on a malformed row and counts winner true as a vote | untriaged candidate |
| C140 | medium | aigc/storage/chats.py | 69 | A corrupt chat file crashes App startup and open_chat | untriaged candidate |
| C141 | high | aigc/storage/chats.py | 69 | A corrupt or empty chat JSON stops the server from starting (Chat.load does not guard its JSON parse) | untriaged candidate |
| C142 | medium | aigc/storage/uploads.py | 21 | sniff() rejects non-UTF-8 and >2 MB text, so those 'text/code files' reach the AIs as a bare path | untriaged candidate |
| C143 | low | aigc/storage/uploads.py | 57 | PDF text cache is written non-atomically and failures are never cached, so pdftotext runs again on every prompt build | untriaged candidate |
| C144 | medium | aigc/storage/uploads.py | 72 | describe_attachment lets I/O errors escape, so a missing or unwritable file breaks every turn in the thread | untriaged candidate |
| C145 | high | aigc/storage/uploads.py | 77 | Large text/PDF attachment pushes the user's whole message out of every later AI's history window | untriaged candidate |
| C146 | low | aigc/verification/manifests.py | 120 | verify_artifact_binding with validation=None takes validation from the manifest it is checking, so validation is self-attested | untriaged candidate |
| C147 | low | aigc/verification/manifests.py | 19 | A lone surrogate in task, criteria or draft crashes sha() and py_compile with UnicodeEncodeError | untriaged candidate |
| C148 | low | aigc/verification/manifests.py | 56 | Workspace manifest enumerates the whole tree before the 50-file cap, and its stat-then-read lets files exceed ARTIFACT_LIMIT | untriaged candidate |
| C149 | low | aigc/verification/manifests.py | 77 | The Sequence[Artifact] manifest trusts caller-supplied sha256 and bytes, so the reviewed content is not bound and negative sizes slip past the cap | untriaged candidate |
| C150 | low | aigc/verification/manifests.py | 78 | The Artifact-sequence manifest trusts the declared bytes and sha256 and never hashes the content the reviewer is shown | untriaged candidate |
| C151 | medium | aigc/verification/reviewers.py | 107 | The review prompt says 'Tools are disabled', but the Gemini reviewer runs with web search and URL fetch, and codex can still run commands | untriaged candidate |
| C152 | low | aigc/verification/reviewers.py | 131 | last_usage is overwritten on each format retry, so token and cost usage of earlier attempts is lost | untriaged candidate |
| C153 | medium | aigc/verification/reviewers.py | 135 | The aborted-to-Blocked branch never fires with the shipped backend, so a Gemini read-only safety stop fails over to another reviewer | untriaged candidate |
| C154 | high | aigc/verification/reviewers.py | 137 | A user Stop during review is treated as a reviewer failure, so the next reviewer CLI is launched and its approval is saved | untriaged candidate |
| C155 | low | aigc/verification/reviewers.py | 151 | A malformed reviewer reply raises Blocked, which stops the whole run and skips the other reviewer candidates, while a parser crash goes to fallback instead | untriaged candidate |
| C156 | low | aigc/verification/reviewers.py | 151 | An invalid-format reviewer reply raises Blocked, which turns the whole verification into 'blocked' with no failover to other reviewers | untriaged candidate |
| C157 | medium | aigc/verification/reviewers.py | 62 | The review prompt has no size limit, but Gemini receives it as one argv string, so long drafts fail with E2BIG | untriaged candidate |
| C158 | medium | aigc/verification/validators.py | 105 | The fence-opener regex rejects info strings and 4+ backtick fences, causing silent false passes and false failures | untriaged candidate |
| C159 | medium | aigc/verification/validators.py | 133 | Fence parser desync lets a correctly tagged ```python or ```json block skip the domain checks | untriaged candidate |
| C160 | medium | aigc/verification/validators.py | 139 | Fenced code inside an indented list item keeps its indentation, so py_compile and ast_valid fail correct Python and verification ends blocked | untriaged candidate |
| C161 | low | aigc/verification/validators.py | 308 | AstCheck parses up to 8 x 512 KiB of untrusted Python in the server process (about 260 MB RSS per snippet) | untriaged candidate |
| C162 | low | aigc/verification/validators.py | 71 | The default balanced_code_fences check counts fence lines inside 4-backtick or ~~~ blocks and fails valid markdown | untriaged candidate |
| C163 | medium | aigc/verification/verdicts.py | 61 | parse_verdict commits to the first JSON object that has an artifact_manifest_sha256 key, so a quoted or restated object overrides the reviewer's real verdict | untriaged candidate |
| C164 | low | aigc/verification/verdicts.py | 64 | RecursionError from raw_decode bypasses parse_verdict's ValueError handling and gets the reviewer marked unhealthy | untriaged candidate |
| C165 | medium | aigc/verification/verdicts.py | 65 | parse_verdict accepts the first JSON object that has the hash key, so an earlier approve beats a later verdict, and an earlier invalid object makes a later valid one unreachable | untriaged candidate |
| C166 | medium | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 148 | Back reloads stale chat history entries instead of leaving the app after any reconnect | untriaged candidate |
| C167 | high | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 160 | Any local app can squat 127.0.0.1:8765 and receive the access token (app and launcher only check that something answers) | untriaged candidate |
| C168 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 202 | Launch replies are not matched to requests: PendingIntent requestCode reuse across activity instances and no seq check in onLauncherResult | untriaged candidate |
| C169 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 231 | Termux replies are not matched to their request: a late reply cancels the newer request's timeout and allows a duplicate launch | untriaged candidate |
| C170 | high | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 245 | Permission round-trip leaves a blocking overlay over a chat that works | untriaged candidate |
| C171 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 370 | On Android 8-9, downloads throw without WRITE_EXTERNAL_STORAGE and send the token URL to the browser | untriaged candidate |
| C172 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 374 | Download fallback sends the token-bearing URL to an external app via implicit ACTION_VIEW | untriaged candidate |
| C173 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 419 | A share that cold-starts the app is re-uploaded when the activity is recreated (e.g. dark-mode switch) | untriaged candidate |
| C174 | medium | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 501 | Exported share target reads arbitrary file:// URIs with the app's own privileges (private prefs/WebView storage holding the token) | untriaged candidate |
| C175 | low | android/app/src/main/java/com/omargamal7/aigroupchat/MainActivity.java | 506 | A shared stream that never ends blocks the single io thread, so reconnect checks never run | untriaged candidate |
| C176 | low | android/app/src/main/java/com/omargamal7/aigroupchat/WaitService.java | 132 | WaitService reports 'The chat server stopped' on an auth (401) failure | untriaged candidate |
| C177 | medium | browser-workflow/install.sh | 1 | install.sh shebang #!/usr/bin/env bash fails on Termux, which has no /usr/bin/env | untriaged candidate |
| C178 | low | browser-workflow/install.sh | 1 | install.sh uses #!/usr/bin/env, which does not exist on Termux | untriaged candidate |
| C179 | low | browser-workflow/install.sh | 33 | install.sh silently skips skills when a real directory exists, and overwrites user-edited agent files without backup | untriaged candidate |
| C180 | medium | browser-workflow/install.sh | 33 | install.sh: ln -sfn onto an existing real skill directory nests the link inside it and keeps the stale copy | untriaged candidate |
| C181 | medium | launch.sh | 39 | launch.sh has no lock: concurrent runs both start groupchat.py, truncate the log and can split the token | untriaged candidate |
| C182 | low | launch.sh | 40 | launch.sh only (re)starts on rc 7; a wedged server is never replaced and its log tail (which can include the token URL) is shown in the app | untriaged candidate |
| C183 | low | make_icon.py | 10 | make_icon.py needs Pillow, which is not stdlib and not mentioned in the README setup, and crashes without RES_DIR | untriaged candidate |
| C184 | low | tests/fake_acp_agent.py | 98 | Fake ACP agent cannot emit a mode switch or tool_call_update, so two client guards are unreachable in tests | untriaged candidate |
| C185 | high | tests/fakes.py | 246 | Fake agy reports the requested agent as 'groupchat-normal' even when --agent is never passed, hiding a dropped read-only agent flag | untriaged candidate |
| C186 | low | tests/fakes.py | 402 | FakeRunners.set_sequence repeats the last outcome forever, so the 'sequence exhausted' guard is dead and extra reviewer calls go undetected | untriaged candidate |
| C187 | high | tests/fakes.py | 431 | Reviewer read-only/no-web selection is never asserted: FakeRunners.calls is recorded but no test reads it | untriaged candidate |
| C188 | low | tests/make_golden.py | 1 | make_golden.py cannot be run as a script: shebang and import both fail on Termux | untriaged candidate |
| C189 | high | tests/test_acp_backend.py | 257 | ACP cleanup/kill tests assert on the capability-probe process, not the invoked agent (vacuous) | untriaged candidate |
| C190 | medium | tests/test_acp_backend.py | 272 | Flaky: ACP 'agent exited' error sometimes lacks the stderr hint the tests assert on | untriaged candidate |
| C191 | low | tests/test_acp_backend.py | 341 | Router-exclusion ACP test only asserts status != delivered_unreviewed | untriaged candidate |
| C192 | low | tests/test_domain_checks.py | 188 | JsonValidCheck schema validation fails open beyond depth 32 and the test never covers it | untriaged candidate |
| C193 | low | tests/test_evaluation.py | 322 | Evaluation CLI tests leak a temp data dir per call | untriaged candidate |
| C194 | low | tests/test_evaluation.py | 337 | assertFalse(data['kernel_changed']) can never fail | untriaged candidate |
| C195 | medium | tests/test_http_e2e.py | 253 | E2E traversal-guard test passes even with the guard removed (target file does not exist) | untriaged candidate |
| C196 | medium | tests/test_http_e2e.py | 253 | The e2e '/api/file traversal' check cannot fail if the path guard is removed from the route | untriaged candidate |
| C197 | low | tests/test_http_e2e.py | 29 | _free_port releases the port before launch.sh binds it (TOCTOU), and cleanup silently no-ops if the command line stops matching | untriaged candidate |
| C198 | medium | tests/test_http_e2e.py | 376 | Logged argv of the fake CLIs is never asserted: retry model/effort overrides and Claude read-only flags are unchecked | untriaged candidate |
| C199 | low | tests/test_http_e2e.py | 478 | Health and model-catalog fake commands are only smoke-tested: /api/health is checked for 200 and the gemini and claude catalogs are never read | untriaged candidate |
| C200 | low | tests/test_http_e2e.py | 578 | Mid-stream cancel test proceeds silently when the draft never appears, so it can flake with a misleading failure | untriaged candidate |
| C201 | medium | tests/test_http_e2e.py | 61 | E2E server tests depend on ambient AIGC_ORCHESTRATION; rollback test scrubs it but the e2e base class does not | untriaged candidate |
| C202 | low | tests/test_http_e2e.py | 61 | setUp performs side effects without addCleanup, so a failing setUp leaks HOME/AI_GROUPCHAT_HOME and purged modules | untriaged candidate |
| C203 | medium | tests/test_http_e2e.py | 746 | Trace-privacy assertions at the end of the verify e2e test cannot fail | untriaged candidate |
| C204 | medium | tests/test_http_e2e.py | 747 | assertNotIn(raw_draft, serialized) can never fail because newlines are JSON-escaped | untriaged candidate |
| C205 | low | tests/test_http_e2e.py | 855 | UI feature tests are source-substring greps that pass with broken or dead JS | untriaged candidate |
| C206 | medium | tests/test_kernel.py | 45 | Kernel isolation / Python 3.9 guard test has large holes | untriaged candidate |
| C207 | low | tests/test_memory_proposals.py | 37 | memory-proposals _Base.setUp is not exception-safe and leaves process env pointed at a temp dir | untriaged candidate |
| C208 | low | tests/test_rollback.py | 99 | Rollback tests never cover the auto-verify gate, so removing it goes unnoticed | untriaged candidate |
| C209 | medium | tests/test_rollback.py | 99 | Rollback tests never exercise the main rollback effect: auto-verify under verify_policy 'always' with orchestration disabled | untriaged candidate |
