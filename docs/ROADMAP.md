# Current development roadmap

Updated 2026-12-09 (post-`4cf517a` — Phases A, B, and C implemented and verified
in the isolated regression suite: 390 tests ran, 389 passed, 1 optional live-ACP
skip, 0 failures, 0 expected failures; Android debug APK build verified).
The goal is a modular, lightweight local agent workbench, not another full
framework merged into the application. Preserve optional orchestration.
Security and privacy tasks are handled separately; use secrets/env for any
logins or API keys.

## Phase A–C sprint acceptance gates (verified in isolated suite)

| Phase | Deliverable | Acceptance gate status |
|---|---|---|
| **Phase A (A1–A5) — Done** (`9d69223`, `c9daa17`, `7000f94`) | Crash fixes, adapter hardening & `seat-*` safety | **Verified (isolated suite):** P0 `/api/review/diff` crash & locking fixed (`ReviewVerdict.to_dict()`, `chat.add()`); `review_invoker.py` hardened (`child_env()`, read-only/E2BIG `< 120 KiB` cap, cancellation); `CodexRpc`/`PiRpc` env scrub, 4 KB buffered I/O, bounded `deque(maxlen=20)` stderr tail, and 1-arg `on_failure`; custom `seat-*` keyed by exact `aid` across 6 paths; persistent thread-safe `CooldownState` + single-AI auto-verify escalation fix; 0 `@unittest.expectedFailure` gates left |
| **Phase B (B1–B5) — Done** (`7000f94`, `c256840`) | Quota conservation, Termux speed & telemetry | **Verified (isolated suite + debug APK):** `verify_policy="manual"` default, `memo_model`, deterministic short-circuit before paid AI review; deterministic prompt-cache layout (dynamic state at tail) + deduplicated latest user request + updated golden snapshots; single-spawn ACP probe cache, OpenRouter 5-minute TTL + per-model cooldowns, atomic `chats_index.json`; merged `o==c` team stage, `effort="low"` for JSON stages, async `auto-compose`; pure-kernel `UsageStore` (`usage.json`) + `GET /api/usage`; manual verify + `memo_model` UI; Android dark splash (`#050A14` / `#E4F7E8`, `assembleDebug` verified) |
| **Phase C (C1–C4) — Done** (`96efbf9`, `6509ba6`, `4cf517a`) | Dispatch, DAG board, recipes/skills, Approve-Writes & SSE | **Verified (isolated suite):** C1 Leader-Directed Dispatch (`dispatch_mode`), `@all` leader-first, cross-round `discuss` queue draining, opt-in native CLI `--resume`; C2 DAG Task Board (`depends_on`, `ThreadPoolExecutor(max_workers=2)`, Kahn cycle check) + `AskUserQuestion` pause/resume + Workspace Board tab (`/api/team/board`, `/api/team/board/answer`); C3 dynamic-tier recipes (`MODEL_TIERS`, `lead-worker-dynamic` with `auto_handoff`), Hermes progressive Markdown skills loader (`~/.ai-groupchat/skills/*.md`, `GET /api/skills`), Turn 2+ attachment pointers; C4 `approve_writes` access tier with isolated git worktrees (`aigc/execution/workspaces.py`), kernel-pure `PatchArtifact` cards (`/api/patches`, `/api/patches/apply`, `/api/patches/reject` with fail-closed SHA-256 check), stdlib SSE (`GET /api/events` + `EventSource` client) |

## Long-term roadmap (P1–P6)

| Priority | Deliverable | Acceptance gate |
|---|---|---|
| **Builder → reviewer (Done)** | Cross-vendor diff review loop + hardening | Shipped v1 + Phase A1–A2 hardening (`9d69223`): read-only cross-vendor reviewer with inline diff (`< 120 KiB` cap, tools forbidden, `child_env()`), third-vendor fallback, Stop subprocess-tree cancellation, never auto-merges or pushes; deterministic fake-CLI & E2E tests green |
| P1 (Done) | Global Agent Manager | Discover installed CLIs/ACP/RPC/local endpoints on explicit scan; list version, transport, provider/model, auth status, price class and health separately; approve/register individual routes with local configuration; revoke cleanly; model catalog and Free preset work across all modes |
| P2 (Partly done) | Local execution adapters | Done: slices 2.0–2.3 (Pi RPC, Goose/Kilo ACP, hardened Codex app-server RPC). Remaining: Kimi (pending `kimi login --region global` on pong), Kiro, direct OpenRouter CLI, `dsh`, Gemini API. Add each remaining adapter only with its own isolated test gates |
| P3 (Partly done) | Account/budget identity | Done (Phase B5/B3): pure-kernel `UsageStore` (`usage.json`, `GET /api/usage`), persistent `CooldownState`, per-model free-pool cooldowns + 5m TTL. Remaining: provider/account/credential-source metadata, durable per-thread billing policy & budget limits, explicit fallback opt-in, no same-pool double-counting |
| P4 (Partly done) | Team workflow expansion | Done (Phase B4/C1–C4): merged `o==c` stage, Leader-Directed Dispatch, opt-in CLI `--resume`, dynamic-tier recipes (`lead-worker-dynamic`), validated DAG `depends_on` with bounded parallelism (`max_workers=2`), `AskUserQuestion` pause/resume + Workspace Board tab, `Approve-Writes` isolated worktrees + `PatchArtifact` cards, stdlib SSE. Remaining: automatic retry/correction/reverification loop and opt-in Team MCP injection under explicit workspace configuration |
| P5 (Open) | Multi-host execution | Laptop/pong discovery, resource-aware scheduling and explicit host/route selection; lazy process startup, bounded RAM/concurrency, reconnect/cleanup; read-only status by default |
| P6 (Partly done) | Verification and usability | Done: incremental streaming, stdlib SSE + ETag fallback, Activity + Board panes, Patch Artifact cards, manual verify + `memo_model` UI, inline `@` mention picker, progressive skills loader, Turn 2+ attachment pointers, keyboard shortcuts, per-agent Skip, Android dark splash. Remaining: richer artifact evidence & correction feedback, per-thread drafts, accessible model/role pickers, retention/trash, and controlled memory learning evaluated via held-out offline replay before changing routing priors |

## Open operational, deployment & real-smoke follow-ups

- **Live device deployment (pending — commit != deployment):**
  - `pong`: inspect running server (must be idle), stash or discard stale local
    uncommitted Ticket 2 edits prior to `git pull --ff-only origin main`,
    restart the Termux server, and reinstall the Android APK if deploying the
    dark splash update (`#050A14` / `#E4F7E8`).
  - Laptop: inspect dirty imported submodules before pulling `origin/main`.
- **Live-ACP & real-CLI smoke tests (pending explicit budget/host run):**
  - The isolated suite skips `LiveGooseHandshakeTests.test_handshake_only_no_model_call`
    (`AIGC_LIVE_ACP=1`) and performs zero real model inference. Run live
    handshake checks and explicitly budgeted real-CLI smoke tests on `pong` /
    laptop before claiming live-inference verification for new routes or modes.
- **Next feature work:** Do not expand scope into remaining P3–P6 slices before
  the corresponding interfaces and gates are ready; use existing kernel
  contracts and avoid external framework imports.

## Review loop suggested slices (v1 + Phase A1–A2 shipped)

1. Pick the reviewer from the builder's vendor: GPT → Gemini or Claude, and so on;
   seats map to their base CLI (`config.base_cli`). Same-vendor review is never
   reported as independent.
2. Pass the diff inline and forbid tools. Tested manually on pong: `agy --mode plan`
   with a diff file path hangs waiting for file-read permission, while
   `agy --output-format text --print-timeout 120s -p "...Do NOT run any tools. $DIFF"`
   works; run Codex reviews as `exec -s read-only --ephemeral --skip-git-repo-check`.
3. Bound diff size (`< 120 KiB` CLI arg safety), call count and time; Stop cancels
   the reviewer subprocess tree.
4. Use the third vendor only on reviewer failure or an explicit disagreement.
5. Show findings in the thread; the user decides whether to apply them. No
   automatic fixes, merges or pushes.
6. Tests: fake CLIs for each vendor pair, oversize diff, reviewer failure → fallback,
   Stop mid-review, and no call when no other vendor is available.

## Operating constraints

All phases require isolated regression tests and incremental commits. Preserve
native chat and user history. Explicitly report live inference vs mocked results,
account cost implications, device-specific approvals and deployment status.
