# Personal multi-model controller ("Plurilog-like") — Arena result, 2026-11-02

**How this was produced.** Evidence packet: `packet.md`. Round 1 (independent, fresh contexts): Codex (GPT family, implementation engineer), `agy` on Gemini 3.8 Flash (Gemini family, reliability reviewer), Claude (primary, cost/workflow reviewer, written before reading the others). Rounds 2–3 were *sequential* critique (everyone saw earlier answers), not independent. Raw outputs: `r1/ r2/ r3/`. Model agreement is not evidence; claims below are tagged.

## 1. Recommendation (and the strongest reason to reject it)

Build **Approach A: a small sequential CLI controller** — `agy -p` (Gemini Flash) drafts → a different-provider reviewer (**Codex by default**, Claude Code for writing/reasoning-heavy tasks) returns a **schema-validated JSON verdict bound to a hash of the reviewed artifacts** → at most one correction and one re-review → final result + artifacts. Do **not** clone Plurilog's UI. Treat Toddle's GPT-browser step as **user-started, file-queue ("pull") handoff in v2**, never automatic dispatch.

Strongest reason to reject: it rests on three *subscription-automation* assumptions I could not verify from primary sources (below): unattended `claude -p` on a Pro plan, `agy -p` terms/limits on the Google plan, and Plus quota under repeated `codex exec`. If any one bills overage or is throttled for automation, the "no extra spend" premise fails and the design shrinks to manual cross-checks.

Premise challenge — what needs investigation vs. what doesn't:
- **Needs no investigation:** a shared transcript + user-chosen speaking order (all Plurilog's *documented* pattern) is a design principle; so is generate→review→correct with a verdict. Your workflow is a two-stage CI-style gate, not a group chat.
- **Cannot be learned from public pages:** model versions, API-vs-consumer backing, context-passing format, memory internals, whether "review" is structured. Public pages disclose none of it. I did **not** test an authorized Plurilog session (sign-in required; not done). Not worth chasing for this design.
- **Worth investigating (done/partly done here):** entitlements, headless behavior, latency, the Toddle gap.

## 2. Verified subscription-access table

| Provider | Client | Auth | Included usage | Tools | Restrictions / risk | Evidence (fetched 2026-11-02) |
|---|---|---|---|---|---|---|
| ChatGPT Plus ($20) | Codex CLI (`codex exec`) | "Sign in with ChatGPT" = subscription; API key = usage billing | Shared with ChatGPT Work; Plus ≈ 15–160 local msgs/5h on GPT-6.1 Sol, 350–3000 on Luna, plus weekly limits (estimates, not fixed); credits optional | Local files/shell; read-only sandbox flag | Pro has no 5h limit, Plus does; GPT-5.5 retired from ChatGPT-sign-in Codex on 2026-10-14 | OpenAI Codex docs: developers.openai.com/codex/pricing, /auth, /noninteractive. **Observed:** phone `codex-termux` "Logged in using ChatGPT"; headless call OK (needs `--skip-git-repo-check` outside a repo) |
| Claude (Pro-class) | Claude Code (`claude -p`) | claude.ai login (observed `authMethod: claude.ai`) | 5-hour + weekly limits; "usage credits" billed at API rates only if enabled | Configurable; `--tools ''` for closed review | `--bare` mode ignores the subscription (needs API key); a leftover `ANTHROPIC_API_KEY` would switch to per-token billing; blog claim of a separate headless credit pool from 2026-06-15 = **UNVERIFIED**, not in primary docs | code.claude.com/docs/en/headless; support.claude.com/en/articles/11145838. **Observed:** headless call OK, ~4.5s trivial |
| Google AI (Pro-class) | Antigravity CLI `agy` 1.2.17 | Google login | Separate weekly + 5h pools: Gemini Flash 100%; Gemini 4 Argon weekly 18% (nearly spent); Claude+GPT models pool 97% | `-p`, `--mode plan`, `--output-format json`, `--json-schema`, `/usage` via `-p` | Exact plan tier **not shown** by the CLI; retirement of hosted Gemini CLI on 2026-06-18 and weekly caps come from secondary news/blogs; `agy` serves Claude/GPT-OSS models from the Google pool — terms/limits for that **unverified** | `agy --help`, `agy models`, `agy changelog`, `agy -p "/usage"` (local); secondary: letsdatascience.com, dev.to Antigravity review |
| ChatGPT built-in browser | Web/desktop ChatGPT, not a CLI | Plus | Shares Plus quota | Browser + Desktop Commander (user's AGENTS.md) | **No documented API to start it from a script** | AGENTS.md (user-supplied); no OpenAI doc found for programmatic dispatch |

Not verified: your actual plan tiers (only that logins work), account-level overage/auto-reload settings, laptop behavior.

## 3. Architectures compared

| | A: CLI | B: browser UIs | C: hybrid |
|---|---|---|---|
| Pays | Plus / Claude / Google plans (quota) | same plans, via web UI | A + B for Toddle |
| Unattended | Documented (`codex exec`, `claude -p`); `agy -p` observed | Not documented as supported; CAPTCHA/session risk (INFERRED) | A unattended, B user-started |
| Extra charges | Only if overage/credits/API key enabled | none known | as A |
| Recovery | Exit codes, timeouts, state file | brittle DOM/session | as A |
| Context/memory | Files + compact JSON handoff | copy/paste or automation | files |
| 4 GB / phone | One process at a time; phone has 11 GB total RAM (observed) | needs full browser | as A |
| Verdict | **Choose** | Reject as controller | **Choose only as the Toddle exception (v2)** |

Existing lightweight projects: **not evaluated** (no time-boxed repo survey done). The controller is ~small enough that adopting a framework likely costs more than it saves — INFERRED, untested. Cloning Plurilog's UI: skip; your terminal/mobile-chat entry point is a queue, not a panel.

## 4. Controller design

- **Process:** one Python script, sequential, SQLite (or JSONL) task state, one directory per task (`brief.md`, `draft/`, `evidence/`, `reviews/`, `final/`). Persist state *before* each subprocess.
- **States:** `queued → drafting → reviewing → correcting → rereviewing → done`; side states `waiting_for_user`, `quota_blocked`, `failed`.
- **Adapters (one function each, isolating flag churn):** `agy -p … --model gemini-3.8-flash-high --mode plan --output-format json`; `codex-termux --no-daemon exec --skip-git-repo-check -s read-only -o OUT -`; `claude -p … --tools '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands`. Start every run by *refusing* if `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` are set.
- **Routing:** worker = Gemini Flash (never Argon unless asked; its weekly pool is at 18%). Reviewer = Codex by default; Claude when the task is writing/reasoning-heavy or Codex quota is low; an `agy`-hosted Claude/GPT reviewer only as quota overflow, flagged "unverified terms". Pre-check `agy -p "/usage"` before choosing; never retry quota/auth failures.
- **Handoff:** JSON envelope `{task, acceptance_criteria, constraints, artifact_paths, evidence_paths, claims_and_uncertainties}` + files. The reviewer gets artifacts and criteria, not the worker's persuasion (independence).
- **Verdict (Codex + agy + Claude converged):** reviewer returns JSON with `schema_version, task_id, review_id, artifact_manifest_sha256, verdict ∈ {approve, request_changes, escalate}, findings[], checks[]`. Controller rejects malformed output or a hash that doesn't match the current manifest; any later edit invalidates approval. Transport failures are controller states, not verdicts. (I withdrew my earlier "parse a verdict token" idea.)
- **Isolation:** reviewers read-only; only the worker writes, into a per-task snapshot directory (agy's concern: a crash mid-write corrupts state). A copied directory is enough; git worktrees optional.
- **Loop bounds:** draft → review → one correction → one re-review. Escalate to you on unresolved consequential findings, conflicting requirements, schema violations, or exhausted budget. Never auto-approve.
- **Timeouts/retries:** provisional **300s** stage deadline (a config choice, not a benchmark); one retry for transient transport failures (observed `agy` startup "Eligibility check failed … context deadline exceeded"; identical retry succeeded); zero retries for quota/auth; after a timeout, reconcile artifacts before rerun.
- **Review text is data:** a draft or web page containing the word "approve" must not influence the verdict.

## 5. Worked example — "Compare two phone chargers on Noon"

1. `ctl run "compare X vs Y on Noon, 65W, under EGP 1500, cite listing URLs"` → task dir created, state `drafting`.
2. `agy` Flash drafts `draft/comparison.md` + `evidence/urls.txt` (Gemini quota 100%, so Flash).
3. Controller builds manifest + hash; Codex (`-s read-only`) receives task, criteria, draft, evidence. Returns `request_changes`: price for Y is from a stale listing; one wattage claim has no source.
4. Worker (Flash) gets only the findings, writes a corrected draft; new manifest hash.
5. Codex re-reviews: `approve`, `checks`: URLs present, prices re-read.
6. Controller writes `final/comparison.md` with review JSONs and logs; prints one result plus paths. If step 5 had failed → `escalate` to you with both versions.

## 6. Minimal implementation plan

**v0 (an evening):** script with the 3 adapters, task dir, JSON verdict validation, hash binding, one-correction loop, API-key refusal, `/usage` pre-check. Terminal only.
**v1:** queue + a mobile entry (Termux shortcut or chat via your existing route) and a notification on `escalate`.
**v2 (only after tests):** Toddle pull handoff — controller writes a packet to a queue dir; a ChatGPT session you open reads it via Desktop Commander, uses the built-in browser, and writes results back. Requirements: explicit queue authorization, atomic claim/result files, prompt-injection resistance (queue contents are *data*), revision binding, tested with both children, login/MFA recovery, Plus-limit behavior. It does **not** give controller-initiated access to GPT's browser; you still open and instruct the session.
**Later, only if justified:** Claude reviewer routing, parallelism on the phone, a panel UI.

## 7. Validation plan (what proves it works)

| Claim | Test | Pass |
|---|---|---|
| Subscription auth, no API billing | Run each adapter with API-key vars unset; check each provider's usage page before/after | Usage moves on the plan, no credit/API charge |
| Unattended `claude -p` on Pro | 20 sequential calls over a day; note throttling/credit prompts | No overage, no interactive prompt |
| Overage off | Check ChatGPT credits, Claude usage-credits/auto-reload, Google AI credits settings | All off/zero |
| Tool execution | Reviewer lists a file in `evidence/` it was only given by path | Correct contents returned |
| Context transfer | Reviewer cites a unique token from the draft | Token matches |
| Hash binding | Alter one artifact after review | Controller rejects stale approval |
| Recovery | Kill a subprocess mid-run; unset login; exhaust a mock quota; block network | Correct state, no duplicate rerun, user notified |
| Latency | 10 runs per adapter, small and 20 KB prompts, sequential | Real distribution replaces the 300s guess |
| Memory | `free -m` during runs on phone and laptop | Stays under budget |
| Toddle pull (v2) | Dummy packet → ChatGPT session → result file | Atomic, authorized, no duplicate |

## 8. What the run measured and where it went wrong (honest ledger)

- **Measured (uncontended, phone, trivial prompt):** codex 8–9s, agy-flash 11.5s, claude 4.4–4.6s (with MCP/slash commands off). The earlier 75s `claude` figure and ~2-minute Codex/agy times came from overlapped runs and a 19 KB prompt; reviewers used the 75s number, so their latency arguments are weaker than they sounded, but their provisional 300s timeout still stands.
- `agy` failed once at startup on a network call; identical retry worked (one allowed retry used).
- `agy`'s round-2 answer cited a file path (`arena-plurilog/AGENTS.md`) that does not exist; I did not treat it as evidence.
- My own early `claude -p` test was malformed (stray argument); rerun correctly.
- Retracted by their authors: "browser integration impossible", "Toddle needs cookie injection", fixed 90/120s deadlines, "shared conversations are easy", "token-parse verdicts".
- **Remaining disagreement:** workspace isolation — `agy` calls it a v0 requirement; Codex treats it as secondary. Resolved above by requiring a snapshot directory (cheap), not git worktrees.

## 9. Blocking questions (only these)

1. ~~Which exact tiers do you hold?~~ **Answered by the user (2026-11-02): all three are the $20 tier** (ChatGPT Plus, Claude Pro, Google AI Pro). Consequence: no tier has the 5x/20x headroom, so quota-awareness is a v0 requirement. Claude Pro is probably the tightest pool (INFERRED), so Claude stays a sparing reviewer; Codex stays the default.
2. Are overage/credits/auto-reload switched off on all three accounts? I cannot see that from here.
3. Do you accept that Toddle through GPT's browser stays user-started in v2?
