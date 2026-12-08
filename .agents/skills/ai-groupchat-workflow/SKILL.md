---
name: ai-groupchat-workflow
description: Multi-agent sprint execution workflow, 4-role squad ownership, 4-step anti-waste micro-loop, ticket prompt template, and local verification gates for Omargamal7/ai-groupchat.
---

# Multi-Agent Team & Execution Workflow for `Omargamal7/ai-groupchat`

Executing Phases A, B, and C works best by treating native CLI subscriptions as a **4-role engineering squad** running short, test-gated sprints.

> **Golden Rule (Order of Operations):** Run **Sprint 1 (P0/P1 safety fixes)** and **Sprint 2 (quota-leak fixes)** using direct, single-owner CLI sessions first. Do **not** run unpatched `ai-groupchat` in full-room mode to build Phase A/B—otherwise `verify_policy="auto"` and volatile prompt-head state will burn monthly quotas while you are fixing them. Once Sprint 2 merges, switch to **dogfooding patched `ai-groupchat`** to build Phase C.

## Before Starting Any Ticket

Cross-check live repository state (some Sprint 1/2 items may already be merged or partially landed on `main`):

1. Read `docs/HANDOFF.md` and `docs/ROADMAP.md` for the current baseline and open gates.
2. Enforce `AGENTS.md` non-negotiable invariants:
   - **Zero API-Key Leakage:** Every subprocess spawned by `Runner`, `AcpExecutionBackend`, `CodexRpcExecutionBackend`, `PiRpcExecutionBackend`, or `review_invoker.py` must sanitize `env` via `child_env()`.
   - **Kernel Purity:** `aigc/core/` and `aigc/verification/` must never import `aigc.adapters`, `aigc.config`, `aigc.chat`, or `aigc.interfaces`.
   - **Custom Seat (`seat-*`) Safety:** Map through `config.base_cli(aid)` only for binary/runner lookup; key process metadata, `skip()`, modes, and pickers by exact `aid`.
   - **Subprocess I/O & Locks:** No 1-byte `os.read(fd, 1)` loops; retain bounded `stderr` (`deque(maxlen=20)`); hold `self.state_lock` when calling `self._release_job()`.
   - **Quota Conservation:** Keep dynamic state at prompt tail (no volatile head nonces/timestamps), never duplicate the latest user request, short-circuit before paid AI review when deterministic checks fail, force `effort="low"` for routing/planning/auto-compose JSON calls, and keep `-p` CLI args `< 120 KiB`.
3. Check `tests/test_audit_gates.py` (`@unittest.expectedFailure` gates turn into unexpected successes once fixed—remove the decorator on the corresponding ticket to lock the fix permanently).

---

## 1. Recommended 4-Role AI Team Roster

| Role | Assigned CLI | Recommended Tier / Effort | Primary Ownership | Write Scope |
| :--- | :--- | :--- | :--- | :--- |
| **1. Core & Adapter Builder** | **OpenAI Codex CLI** | Balanced / Medium (High only for RPC/locking) | Subprocess adapters (`codex_rpc.py`, `pi_rpc.py`, `acp.py`, `review_invoker.py`, `runner.py`, `capabilities.py`, `free_pool.py`) + isolated fake-CLI tests | Isolated `git worktree` per ticket |
| **2. Architect & Cross-Reviewer** | **Claude Code CLI** | Sonnet for wiring; Opus **only** for Phase C design & P0 diff reviews | Core contracts & orchestration (`contracts.py`, `app.py`, `orchestrator.py`, `router.py`, `team.py`) + cross-vendor diff review of Codex/Gemini patches | Main integration branch / review worktree |
| **3. UI, Prompts & Mobile Builder** | **Gemini CLI (`agy`)** | Pro/Fast (Low effort for boilerplate) | Web frontend (`index.html`, `server.py` SSE), `prompts.py` + `tests/golden/prompts.json`, Android/Termux polish (`values-night/colors.xml`) | Isolated `git worktree` per ticket |
| **4. Utility & Docs Offloader** | **OpenRouter `:free`** (or Haiku/Flash) | Fast / `:free` | Commit messages, `docs/HANDOFF.md` & `docs/ROADMAP.md` updates, changelog notes, summarizing long test logs | Docs-only or read-only |

---

## 2. The 4-Step Anti-Waste Micro-Loop (Per Commit)

Run every ticket (`A1`–`C4`) through this loop to avoid wandering repo scans or spending quota reviewing broken patches:

1. **Scoped Brief (0 extra AI calls):** Hand the assigned builder *only* the exact file paths and matching ticket specification. Tell it not to scan unrelated directories.
2. **Worktree Build + Fake-CLI Test (1 builder session):** Edit files in an isolated worktree (`git worktree add ../wt-<id> -b <branch>`) and add/update deterministic unit tests using `tests/fakes.py` (never invoke real paid CLIs in tests).
3. **Zero-Token Local Verification Gate (0 AI calls):** Run local checks before any AI reviews the diff:
   ```bash
   python3 -m compileall -q aigc
   git diff --check
   T=$(mktemp -d) && mkdir -p "$T/home" "$T/data"
   HOME="$T/home" AI_GROUPCHAT_HOME="$T/data" PYTHONDONTWRITEBYTECODE=1 pytest -q
   ```
   Before merging a ticket, run the full regression suite:
   ```bash
   T=$(mktemp -d) && mkdir -p "$T/home" "$T/data"
   HOME="$T/home" AI_GROUPCHAT_HOME="$T/data" PYTHONDONTWRITEBYTECODE=1 \
     python3 -m unittest discover -s tests -t . -v
   ```
   When touching `android/`:
   ```bash
   gradle --no-daemon -p android assembleDebug
   ```
   *If any local test fails, send the traceback straight back to the builder—never spend a second vendor's quota reviewing broken code.*
4. **Cross-Vendor Diff Review (Optional — P0/P1 & Concurrency Only):** Have a *different* vendor review `git diff main...HEAD` in read-only mode (e.g., Claude reviews Codex's RPC/env changes; Codex reviews Claude's `app.py` locking changes). Skip AI review for trivial UI/config fixes once tests are green.

---

## 3. Parallel Sprint Execution Plan

Using `git worktree`, run **up to 2 builders in parallel** whenever file ownership does not overlap.

### Sprint 1 — Stop Crashes, Billing Leaks & Seat Bugs (Phase A)
*Goal: Make every adapter safe, fix silent crashes, and unlock multi-seat testing.*
*Mode: Direct CLI sessions (1–2 terminals / worktrees).*

| Lane | Tickets | Owner | Files Touched | Cross-Reviewer |
| :--- | :--- | :--- | :--- | :--- |
| **Lane 1 (Core)** | **A1** (`/api/review/diff` double-crash & lock) + **A5** (persistent `CooldownState` & single-AI escalation) | **Claude** | `contracts.py`, `app.py`, `orchestrator.py`, `router.py` | Codex (diff only) |
| **Lane 2 (Adapters)** | **A2** (`review_invoker.py` read-only/E2BIG) + **A3** (`PiRpc`/`CodexRpc` `on_failure`, `child_env`, 4 KB reads) | **Codex** | `review_invoker.py`, `diff_review.py`, `pi_rpc.py`, `codex_rpc.py`, `registry.py` | Claude (diff only) |
| **Lane 3 (Seats — Sequential after A1/A3 merge)** | **A4** (custom `seat-*` across 6 paths) | **Codex** + **Gemini** (`index.html` snippet) | `capabilities.py`, `runner.py`, `team.py`, `index.html` | Claude |

**Sprint 1 Exit Gate:** All P0 tests pass (`test_diff_review.py`, `test_pi_rpc.py`, `test_codex_rpc.py`, `test_multi_seat.py`, `test_security_hardening.py`) and **Review Diff** works end-to-end.

### Sprint 2 — Cut Monthly Quota Burn by ~67% & Speed Up Termux (Phase B)
*Goal: Restore KV prefix caching, stop auto-verify bloat, and remove ACP/polling/storage lag.*
*Mode: Direct CLI sessions; merge B1–B2 before B4.*

| Lane | Tickets | Owner | Files Touched | Special Check |
| :--- | :--- | :--- | :--- | :--- |
| **Lane 1 (Quota Core)** | **B1** (`verify_policy="manual"`, `memo_model`, det short-circuit) + **B4** (Team `o==c` merge, low-effort JSON, async `auto-compose`) | **Claude** | `config.py`, `router.py`, `orchestrator.py`, `app.py`, `team.py` | Verify zero forbidden imports in `aigc/core` |
| **Lane 2 (Prompts & Golden)** | **B2** (thread-scoped cache boundary, deduplicate latest prompt, `user_name`, clear orphan `steering`) | **Gemini** | `prompts.py`, `tests/golden/prompts.json`, `make_golden.py` | Regenerate & inspect `prompts.json` diff intentionally |
| **Lane 3 (Runtime Speed)** | **B3** (single-spawn ACP probe cache, OpenRouter 5m TTL + per-model cooldown, `chats_index.json`) + **B5** (`usage.json` telemetry) | **Codex** | `acp.py`, `registry.py`, `free_pool.py`, `storage/chats.py`, `core/budget.py` | Benchmark `list_chats()` & fake ACP spawn count (`== 1`) |

**Sprint 2 Exit Gate:** Full `pytest` / `unittest` green; 10-turn simulated chat consumes ≤20 calls; ACP invokes spawn exactly once; Termux memory stays flat.

### Sprint 3 — Dogfood Upgrade: Smarter Dispatch & Task Board (Phase C1–C2)
*Goal: Run patched `ai-groupchat` (with Leader-Directed Dispatch + `manual` verify) to design and coordinate the new team UX.*

| Lane | Tickets | Owner | Files Touched |
| :--- | :--- | :--- | :--- |
| **Lane 1 (Dispatch & Resume)** | **C1** (Leader-Directed Dispatch, `@all` leader-first, mid-turn queue draining between rounds, opt-in CLI `--resume`) | **Claude** | `app.py`, `claude.py`, `codex.py`, `gemini.py` |
| **Lane 2 (Task Board DAG)** | **C2** (`team.py` DAG `depends_on`, `ThreadPoolExecutor(max_workers=2)`, `AskUserQuestion` pause/resume + Board tab UI) | **Codex** (backend) + **Gemini** (Board UI tab) | `team.py`, `app.py`, `index.html`, `test_team_workflow.py` |

### Sprint 4 — Recipes, Skills, Approve-Writes & Stdlib SSE (Phase C3–C4)
*Goal: Complete the orchestration layer without adding external dependencies.*

| Lane | Tickets | Owner | Files Touched |
| :--- | :--- | :--- | :--- |
| **Lane 1 (Recipes + Skills)** | **C3** (Dynamic-tier Recipes + Lead/Worker auto-handoff) + **Hermes** (`~/.ai-groupchat/skills/*.md` progressive loader & Turn 2+ attachment pointers) | **Claude** | `config.py`, `prompts.py`, `app.py`, `test_presets.py` |
| **Lane 2 (Worktrees + SSE)** | **C4** (`Approve-Writes` worktree tier, typed Patch Artifact Cards, `GET /api/events` stdlib SSE replacing 1 Hz polling + Android dark splash fix) | **Codex** (`server.py`, worktrees) + **Gemini** (`index.html`, Android XML) | `server.py`, `execution/workspaces.py`, `diff_review.py`, `index.html`, `values-night/colors.xml` |

---

## 4. Reusable Ticket Prompt Template

Keep prompts tight and deterministic so builders do not burn tokens scanning unrelated directories:

```text
TASK: Implement ticket [TICKET ID — e.g., A3] on branch [BRANCH NAME].

SCOPE (edit ONLY these files unless a test file is needed):
- [path/to/file1.py]
- [path/to/file2.py]
- [tests/test_target.py]

SPECIFICATION:
[Paste the exact Before/After section from before_and_after_fixes.md]

CONSTRAINTS:
1. Python 3.9+ stdlib ONLY (zero new pip dependencies).
2. Respect architecture boundaries: aigc/core and aigc/verification must not import adapters/interfaces/chat.
3. Add or update unit tests using tests/fakes.py (no real CLI calls in tests).
4. Run `pytest -q [tests/test_target.py]` and `git diff --check` before replying.
5. Reply concisely with: (a) files changed, (b) test output summary, (c) any edge cases noticed.
```

---

## 5. Quota-Safe Solo Dev Cadence

- **Pick 1–2 tickets per session** (~15–30 minutes each).
- **Split work across vendors simultaneously** to spread load across separate 5-hour/weekly quota windows (e.g., Codex handles `A2+A3`, Claude handles `A1+A5`, Gemini handles `B2`).
- **Commit and run tests after every single ticket**—small commits make rollbacks trivial and keep cross-vendor review diffs small (≤200 lines).
- **Use `:free` / Haiku / Flash** for updating `docs/HANDOFF.md` and `docs/ROADMAP.md` at the end of each sprint.
