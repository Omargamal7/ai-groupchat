# Development handoff — 2026-12-09

## Baseline and quick takeover

Current functional baseline on `main`: `4cf517a` (+ pending docs commit updating
`HANDOFF.md` and `ROADMAP.md`), completing **Phases A, B, and C** on top of the
2026-12-04 baseline (P1 Global Agent Manager, P2 slices 2.0–2.3, custom CLI
seats, Team Presets, UI efficiency pass, and v1 cross-vendor diff review).
Verify `HEAD`, CI, and the live running server on takeover — a commit is not a
deployment.

**Verification baseline (isolated suite on `4cf517a`):**
- Python isolated regression suite: **390 tests ran, 389 passed, 1 skipped**
  (`LiveGooseHandshakeTests.test_handshake_only_no_model_call`, optional
  `AIGC_LIVE_ACP=1` handshake gate), **0 failures, 0 errors, 0
  `@unittest.expectedFailure` gates remaining**.
- Static checks: `python3 -m compileall -q aigc`, `git diff --check`, golden
  prompt/HTML checks (`tests/golden/prompts.json`), and Node syntax check on
  extracted `index.html` inline `<script>` all green.
- Android debug APK: `values-night/colors.xml` updated to `#050A14` / `#E4F7E8`
  dark splash colors (`c256840`); `gradle --no-daemon -p android assembleDebug`
  verified in the build environment (not yet reinstalled on `pong`).

**Landed commits since the previous baseline (Phases A–C):**
- `9d69223` — **Phase A1–A2 (Ticket 1):** Fixed P0 `/api/review/diff` crash and
  locking (`ReviewVerdict.to_dict()`, `chat.add()`), hardened
  `aigc/adapters/review_invoker.py` (`child_env()`, read-only/E2BIG `< 120 KiB`
  cap, subprocess-tree cancellation), and locked HTTP E2E gates.
- `c9daa17` — **Phase A3–A4 (Ticket 2):** Hardened `CodexRpcExecutionBackend`
  and `PiRpcExecutionBackend` (`child_env()` scrubbing, 4 KB buffered I/O,
  bounded `deque(maxlen=20)` stderr tail, 1-arg `on_failure`) and fixed custom
  `seat-*` exact `aid` handling across 6 paths.
- `7000f94` — **Phase A5 + B1–B3 & `UsageStore`:** Persistent thread-safe
  `CooldownState`, single-AI auto-verify fix, `verify_policy="manual"` default,
  `memo_model`, deterministic short-circuit before paid AI review, deterministic
  prompt-cache layout (dynamic turn state at tail) + deduplicated latest user
  request, single-spawn ACP probe cache, OpenRouter 5-minute TTL + per-model
  cooldowns, atomic `chats_index.json`, pure-kernel `UsageStore`, and 0
  `@unittest.expectedFailure` gates remaining.
- `c256840` — **Phase B4–B5 + B1 UI & Android dark splash:** Merged `o==c` team
  stage, `effort="low"` for JSON stages, async `auto-compose`, `UsageStore`
  wiring + `GET /api/usage`, manual verify + `memo_model` UI, and Android dark
  splash colors (`#050A14` / `#E4F7E8`, debug APK build verified).
- `96efbf9` — **Phase C1 + C2 backend:** `@all` leader-first ordering,
  Leader-Directed Dispatch (`dispatch_mode`), cross-round `discuss` queue
  draining, opt-in native CLI `--resume`, DAG Task Board (`depends_on`,
  `ThreadPoolExecutor(max_workers=2)`, Kahn cycle check), and `AskUserQuestion`
  pause/resume.
- `6509ba6` — **Phase C3 + C4 core:** Dynamic-tier recipes (`MODEL_TIERS`,
  `lead-worker-dynamic` with `handoff`), Hermes progressive Markdown skills
  loader (`~/.ai-groupchat/skills/*.md`), Turn 2+ attachment pointers,
  `Approve-Writes` isolated git worktree manager
  (`aigc/execution/workspaces.py`), and kernel-pure `PatchArtifact` cards
  (`aigc/verification/diff_review.py`).
- `4cf517a` — **Phase C2–C4 wiring & UI:** `Chat` persistence for
  `team_board`/`patches`, Workspace Board tab + `AskUserQuestion` answer flow
  (`/api/team/board`, `/api/team/board/answer`), dynamic recipe `auto_handoff`
  + `/api/skills`, `approve_writes` access tier + Patch Artifact Cards
  (`/api/patches`, `/api/patches/apply`, `/api/patches/reject`), and stdlib SSE
  `/api/events` + `EventSource` client.

**Scope note:** Security and privacy audits are tracked separately — focus on
feature/operations roadmap work and keep logins/API keys in secrets or
environment variables. Do not restart P1, P2 slices 2.0–2.3, or Phases A–C.

The HTTP handler rejects incomplete JSON bodies and uploads, invalid attachment
containers, and numeric overflow in round and message fields with HTTP 400.
Client disconnects during request handling and SSE streams exit quietly.

**2026-12-20, the Room (branch `shared-room`):** one shared thread for this app's participants and outside AIs, the
`aigc-room` command, and an Antigravity voice assistant that only delegates and logs. See [ROOM.md](ROOM.md).
`start_turn` gained `targets`, `meta` and `expect_chat`. Isolated suite: 470 tests ran, 469 passed, 1 skipped (the
optional live-ACP handshake), on Python 3.9 and 3.13. No live voice call or real inference was run, and no device has
been updated: after pulling, restart the idle server and run `bash room/install.sh`.

## What is implemented

| Area | Current state |
|---|---|
| Reliability & safety | Atomic writes (`chats_index.json`, chats, `agents.json`), corrupt-data recovery, `child_env()` secret scrubbing across all adapters/invokers, 4 KB buffered RPC I/O, bounded `deque(maxlen=20)` stderr tails, `state_lock`-guarded job release, HTTP validation, `flock`-serialized startup |
| Native chat & dispatch | GPT/Codex, Gemini/Antigravity, and Claude CLI adapters; `@all` leader-first, Leader-Directed Dispatch (`dispatch_mode`: `all` \| `leader`; the leader's prompt tail lists the exact `@` handles and says teammates only run when it @mentions them, `DELEGATE:` accepts full seat names with spaces/brackets/"and", and a leader that delegates to no one leaves a visible system note instead of a silent stop), cross-round `discuss` queue draining, opt-in CLI `--resume`, deterministic prompt-cache layout + deduplicated latest user request, Turn 2+ attachment pointers, streaming, retry, comparison, goal/steering |
| Verification & diff review | Pure-kernel verification + manifest binding, `verify_policy="manual"` default (with `auto`/`always` options), `memo_model`, deterministic short-circuit before paid AI review, single-AI auto-verify escalation fix, hardened cross-vendor Builder → Reviewer diff loop (`aigc/adapters/review_invoker.py`, `POST /api/review/diff`) |
| Registry & discovery | Normalized Global Agent Manager (`GET /api/agents`, `POST /api/agents/approve`, `POST /api/agents/revoke`), atomic `agents.json`, single-spawn ACP probe cache, Pi/Codex RPC model discovery, provider groups, Free tags, and free-only preset; discovery is not activation |
| Transport | ACP initialize/session/new, legacy and config-option mode negotiation, exact model switching, Pi RPC and hardened Codex app-server RPC, streaming, subprocess-tree cancellation, drift checks |
| Billing & telemetry | OpenCode/OpenRouter Free, DeepSeek API, OpenRouter API, ORI/OpenCode routes; 10 individual free model pins, 5-minute TTL zero-price catalog gate, per-model cooldowns, persistent thread-safe `CooldownState`, pure-kernel `UsageStore` (`usage.json`) + `GET /api/usage` |
| Team workflow & Task Board | Adaptive direct answer or planner/merged `o==c` coordinator → DAG Task Board (`depends_on`, `ThreadPoolExecutor(max_workers=2)`, Kahn cycle check) + `AskUserQuestion` pause/resume → synthesis → optional verifier; `effort="low"` for JSON stages; async `/api/team/auto-compose`; persisted `team_board` + `/api/team/board` and `/api/team/board/answer` |
| Seats, recipes & skills | Unlimited custom native CLI seats (`seat-{gpt,gemini,claude}-<name>`) keyed by exact `aid` across runners/skip/modes/UI; built-in & custom Team Presets plus dynamic-tier recipes (`MODEL_TIERS`, `lead-worker-dynamic` with `auto_handoff`); `planners-executors` group-chat preset (3 planners speak first, 3 executors after, explicit Full access via preset `access_mode`, `dispatch_mode`, `speak_order`; a thread with panel `speak_order: participants` always runs seats in turn, even when global `mode` is parallel); `startup_preset` config (`POST /api/config`) deploys a preset into a fresh thread on every server start; `arabic-transcriber` group-chat preset (GPT 6.3 Astra Scribe copies the attached page, Gemini 4 Neon XHigh Auditor checks every mark and letter against the image, Claude Opus 5.5 Judge rules on each fix, writes the final text and ends with `NEXT: DONE` or `NEXT: ANOTHER ROUND`; panel `repeat_until` makes the app run up to 2 more rounds in turn on ANOTHER ROUND and note each decision, a missing NEXT: line or the cap; no leader, `dispatch_mode: all`, `speak_order: participants`, web off; it must stay a group chat because orchestrated team turns refuse attachments and pass no images; panel `save_final` makes the app, not a model, save the final seat's `=== TRANSCRIPTION ===` byte-for-byte to `~/Downloads/<page image name>.md` once per turn, after the last round (L# labels stripped, never overwrites a different file), and post a word-level, NFC-compared diff against the Scribe's latest `=== DRAFT ===`, see `aigc/chat/final_output.py`; `arabic-transcriber-v1` keeps the earlier one-round order, Claude auditor and Gemini final, for side-by-side comparison); Hermes progressive Markdown skills loader (`~/.ai-groupchat/skills/*.md`, `$skill` / `/skill:` / triggers) + `GET /api/skills` |
| Workspaces & Approve-Writes | Explicit 3-tier access (`read_only` \| `approve_writes` \| `full`, fail-closed); `approve_writes` keeps `full: false`, stages edits in isolated git worktrees (`aigc/execution/workspaces.py`), emits kernel-pure `PatchArtifact` cards persisted per chat, and enforces constant-time + worktree `expected_sha256` checks on `/api/patches/apply` (or clean discard via `/api/patches/reject`) |
| Thread management | Fast atomic `chats_index.json` listing, single and batch delete (`/api/chats/delete`) with upload/trace and optional `agy` session cleanup |
| WebUI & Android | Stdlib SSE (`GET /api/events` + `EventSource` client with ETag `/api/state` fallback), responsive Workspace drawer with Board tab (`AskUserQuestion` resume), Patch Artifact cards, manual verify + `memo_model` controls, right Activity pane, inline `@` picker, compact composer (Skip/Stop/Queue), dark theme, keyboard shortcuts; Android night splash `#050A14` / `#E4F7E8` |

**New HTTP endpoints added in Phases B–C:**
- `GET /api/usage` — windowed `UsageStore` call/token/cooldown telemetry.
- `GET /api/team/board` / `POST /api/team/board/answer` — inspect DAG task board and resume paused `AskUserQuestion` tasks (`202 Accepted`).
- `GET /api/skills` — list discovered progressive Markdown skills metadata.
- `GET /api/patches` / `POST /api/patches/apply` / `POST /api/patches/reject` — list, fail-closed SHA-256 apply, or reject `Approve-Writes` `PatchArtifact` cards.
- `GET /api/events` — stdlib SSE stream (`ready`, `state`, `board`, `patch`, `activity`, `done`) with origin + token auth.

## Where to work

| File/module | Responsibility |
|---|---|
| `groupchat.py`, `launch.sh` | Entry point and localhost launch |
| `aigc/chat/app.py` | Turn lifecycle, dispatch/access modes, SSE event emission, team board/patch/usage wiring, cancellation, persistence |
| `aigc/chat/team.py` | Merged `o==c` coordinator, DAG task board (`depends_on`, `max_workers=2`), `AskUserQuestion` pause/resume, synthesis/verifier |
| `aigc/chat/prompts.py` | Cache-stable prompt construction (dynamic state & skills at tail), deduplicated user turn, Turn 2+ attachment pointers |
| `aigc/adapters/registry.py` | Profiles, model pins, local opt-in, passive discovery, and single-spawn probe cache |
| `aigc/adapters/acp.py` | ACP transport, session negotiation, guard, probe cache, subprocess lifetime |
| `aigc/adapters/{pi_rpc,codex_rpc}.py` | Hardened Pi RPC and Codex app-server JSON-RPC backends (env scrub, 4 KB buffered I/O, bounded stderr) |
| `aigc/adapters/review_invoker.py` | Sandboxed read-only CLI invoker for cross-vendor diff review (`child_env`, `< 120 KiB` cap, cancellation) |
| `aigc/adapters/free_pool.py` | OpenRouter zero-price catalog gate (5m TTL), per-model quota cooldowns |
| `aigc/adapters/{runner,catalog,capabilities,codex,claude,gemini}.py` | Native process execution, opt-in CLI `--resume`, provider capabilities, exact `seat-*` lookup |
| `aigc/core/` | Pure kernel: `budget.py` (`UsageStore`), `router.py` (`CooldownState`), `orchestrator.py`, `contracts.py`, `experience.py`, `trace.py` |
| `aigc/verification/` | Pure kernel: `diff_review.py` (`PatchArtifact` + diff review), `reviewers.py`, `manifests.py`, `validators.py`, `verdicts.py` |
| `aigc/execution/workspaces.py` | Workspace snapshot diffing and `Approve-Writes` isolated git worktree manager |
| `aigc/intelligence/skills.py` | Hermes progressive Markdown skills loader (`~/.ai-groupchat/skills/*.md`) |
| `aigc/storage/`, `aigc/config.py` | Chat/board/patch persistence, atomic `chats_index.json`, uploads, `MODEL_TIERS`, dynamic recipes, config |
| `aigc/interfaces/web/{server.py,index.html}` | HTTP API, stdlib SSE `/api/events`, and single-page WebUI |
| `android/app/src/main/res/values-night/colors.xml` | Android dark splash palette (`#050A14` / `#E4F7E8`) |
| `tests/test_*.py`, `tests/golden/prompts.json` | 390-test isolated suite (`audit_gates`, `diff_review`, `usage_telemetry`, `skills_loader`, `worktrees`, `prompts_golden`, `persistence_hardening`, `team_workflow`, `multi_seat`, `presets`, `http_e2e`, `workspace_layout`, RPC/ACP/free-pool/security) |
| `.github/workflows/` | Python regression and Android build CI |

Consult `ARCHITECTURE.md`, `AGENT-REGISTRY.md`, and `CONVERSATION-MODES.md` for
subsystem contracts. Imported upstream code is reference material, not a
dependency to merge wholesale.

## Explicit limitations / do not misrepresent

- **Isolated tests vs. live inference:** All 389 passing tests use deterministic
  fake CLIs/ACP and isolated `HOME`/`AI_GROUPCHAT_HOME`. The optional live-ACP
  handshake test (`AIGC_LIVE_ACP=1`) was skipped; **no real model inference or
  live provider smoke tests** were run during Phases A–C.
- **Transport & orchestration boundaries:** ACP routes remain local text-only,
  without new attachments, Full access, or injected Team MCP tools. Opt-in
  `--resume` applies only to supported native CLIs. Team DAG execution supports
  bounded parallelism (`max_workers=2`) and `AskUserQuestion` pause/resume, but
  has no automatic retry/correction loop or Team MCP injection yet.
- **Approve-Writes safety:** `approve_writes` keeps `full: false` and stages
  edits inside isolated git worktrees for explicit user Apply/Reject; it never
  auto-merges or pushes.
- **Verification & billing boundaries:** Verification and diff review remain
  model judgment bound to the draft/diff, not proof of truth; unknown or
  multi-provider routes cannot claim independent reviewer identity. A Free
  preset selects free-tagged routes (not an account spending cap); exact prices
  are rechecked on a 5-minute TTL with per-model cooldowns, without guarantees
  about arbitrary local provider overrides or ORI vs. OpenCode quota separation.
- **Remaining optional P2 adapters:** Kimi ACP (pending
  `kimi login --region global` on `pong`), Kiro, direct OpenRouter CLI, `dsh`,
  and Gemini API execution remain optional/pending. Installed binaries and model
  lists do not establish successful live inference.

## Deployment state and local runtime

**Commit != deployment:** Live devices (`pong` and laptop) have **NOT** been
pulled, restarted, or had the rebuilt Android APK installed for Phases A–C.

- **`pong` rollout note:** `pong` had uncommitted local Ticket 2 edits prior to
  this run. Because Ticket 2 (`c9daa17`) and Phases A–C are now on `origin/main`,
  verify the live server is idle and discard or stash those stale local Ticket 2
  changes on `pong` before running `git pull --ff-only origin main` and
  restarting the server. Reinstall the Android APK once built/signed for device
  use if testing the dark splash (`#050A14` / `#E4F7E8`).
- **Laptop rollout note:** Earlier checkout was older with dirty imported
  submodules; inspect it before updating.
- **Termux runtime:** The launcher uses `flock` (`util-linux`) to serialize
  startup per user and port. Pong repo: `~/ai-groupchat`; state defaults to
  `~/.ai-groupchat` (or `AI_GROUPCHAT_HOME`). Per-host `agents.json` is
  untracked; new routes stay off per thread unless explicitly selected. Server
  runs on `127.0.0.1:8765`. See `DEVICE-INVENTORY.md` for host/auth details.

## Definition of a successful takeover

Read this brief and the relevant tests, inspect the current tree and live server
state, implement the next small roadmap or operational slice, validate it
without spending model quota unless explicitly budgeted, and report test,
limitation, commit, and deployment state separately. Update this handoff when
functionality, test counts, deployment, or known blockers change.
