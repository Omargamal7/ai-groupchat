# Architecture — AI Group Chat v1.8

AI Group Chat v1.8 splits the original `groupchat.py` monolith into a modular, Python 3.9+ standard-library-only `aigc/` package and introduces an isolated orchestration and independent verification kernel.

## Package Layout & Dependency DAG

```
groupchat.py                  # Thin CLI entrypoint & backward-compatible re-export facade
aigc/
├── config.py                 # Leaf constants, paths, config loading, AIGC_ORCHESTRATION flag
├── storage/                  # Thread JSON, upload handling, blindtest persistence
├── intelligence/memory/      # Shared memory.md loading & keyword gating; suggested notes (proposals.py)
├── execution/                # Workspace snapshot diffing (changed-files notes)
├── adapters/                 # CLI runners (codex, gemini/agy, claude), capabilities, model catalog
├── chat/                     # Prompt builder & App turn/verification orchestration
├── interfaces/web/           # Stdlib HTTP server (server.py) & single-file Web UI (index.html)
├── core/                     # Independent orchestration kernel (stdlib + core/verification only)
│   ├── contracts.py          # Pure dataclasses & typing.Protocol contracts
│   ├── budget.py             # Global 4-call / 900s deadline & 2-call re-review reserve
│   ├── state_machine.py      # Strict 10-state execution transitions
│   ├── router.py             # Task classification, risk/uncertainty, cooldowns, candidate choice
│   ├── experience.py         # Append-only 0o600 JSONL store & Beta-Binomial LCB scoring
│   ├── trace.py              # Redacted ExecutionTrace & 0o700/0o600 TraceStore (pruned >200)
│   └── orchestrator.py       # Explicit Verify & selective Auto verification loop
└── verification/             # Separated deterministic & independent AI verification
    ├── verdicts.py           # Strict 5-field ReviewVerdict schema & raw_decode parser
    ├── validators.py         # Composable deterministic checks (non_empty, not_pass, max_length, balanced_code_fences)
    ├── manifests.py          # Canonical SHA-256 artifact & validation binding
    └── reviewers.py          # Anti-injection DATA-<hex> review_prompt & IndependentReviewer
```

### Strict Kernel Isolation

`aigc/core/*` and `aigc/verification/*` depend **only** on Python 3.9+ stdlib and `aigc.core` / `aigc.verification`. They contain **zero** imports from `aigc.chat`, `aigc.interfaces`, `aigc.adapters`, `aigc.storage`, or `aigc.config`. All cross-layer interaction passes through `typing.Protocol` interfaces and stdlib dataclasses defined in `aigc/core/contracts.py` (`ExecutionBackend`, `RouterContract`, `ReviewerContract`, `ExperienceStore`, `VerificationCheck`).

## Separated Verification & Artifact Binding

Verification strictly separates deterministic checks from independent AI review:

1. **Deterministic Checks (`aigc/verification/validators.py`)**:
   - Composable `VerificationCheck` checks (`non_empty`, `not_pass`, `max_length`, `balanced_code_fences`) run via `run_deterministic_checks(...)`, producing a `DeterministicReport` with per-check `CheckResult` evidence.
   - An AI approval verdict is rejected if `DeterministicReport.passed` is `False`.
2. **Canonical Manifest Binding (`aigc/verification/manifests.py`)**:
   - `build_manifest(...)` computes `artifact_manifest_sha256` using null-byte-delimited SHA-256 over canonical JSON of `task`, `criteria`, `draft`, workspace artifacts (`ARTIFACT_LIMIT = 512 KiB`, max 50 files, symlinks/special files rejected), and the `DeterministicReport`.
   - `verify_artifact_binding(...)` ensures any post-review modification to the draft, task, criteria, or workspace invalidates prior verification.
3. **Independent AI Review (`aigc/verification/reviewers.py`, `verdicts.py`)**:
   - Explicit Verify always enforces `reviewer != worker`.
   - `review_prompt(...)` wraps untrusted draft/artifact material inside a random `DATA-<hex>` / `END-DATA-<hex>` fence with an anti-injection preamble, tools-disabled wording, deterministic check results, and the strict 5-field JSON verdict schema (`schema_version`, `artifact_manifest_sha256`, `verdict`, `findings`, `checks`).
   - `parse_verdict(...)` locates JSON via `JSONDecoder.raw_decode` and validates exact schema keys, `schema_version == 1`, matching `artifact_manifest_sha256`, bounded findings (`<= 30`), non-empty `checks`, and verdict/finding consistency (`approve` forbids blocking findings; `request_changes` / `escalate` require at least one blocking finding).

## Global Budget & Re-Review Reserve

`aigc/core/budget.py` enforces a global ceiling across every model call in an orchestration run (`Budget(max_calls=4, total_timeout=900)`):
- Every model invocation (classification if model-based, drafting, review, correction, re-review) must call `budget.reserve(step_label)` and stays bounded by `budget.remaining()`.
- Before entering `correcting` after `request_changes`, `Orchestrator` checks `budget.can_afford(2)` so a correction call is never spent unless budget remains for an independent re-review; otherwise it escalates/blocks cleanly (`Blocked`).

## Read-Only Capability Enforcement

Read-only execution is enforced through real CLI flags and capability inspection in `aigc/adapters/capabilities.py` (`provider_capabilities(aid, role, cfg, panel)`), rather than prompt instructions:
- **Codex (`gpt`)**: `--sandbox read-only` (and `--output-schema` support).
- **Claude (`claude`)**: `--permission-mode dontAsk --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --tools <whitelist_or_empty>`.
- **Gemini (`gemini` / `agy`)**: binary resolution + verified `agent.md` under `AGY_AGENTS_DIR` with read-only `tools:` frontmatter whitelist + runtime stream guard (`init.agent` and `step_update.tool_name`).
- Any path where `full=True`, binary is missing, or preconditions fail yields `read_only_enforced=False` and is rejected by both `Router.choose` and `AdapterExecutionBackend.invoke(..., require_read_only=True)`.
- Provider `usage` and `model_version` are extracted into `meta` when reported by the CLI.

## Opt-in Domain Checks

Besides the four default deterministic checks, `aigc/verification/validators.py` ships three checks that run only when named in the `domain_checks` config list (`py_compile`, `ast_valid`, `json_valid`; default `[]`). With the list empty, behavior is identical to before. They inspect closed fenced blocks of their language plus artifacts with a matching suffix (`.py` / `.json`) that carry `content`, using the stdlib only:
- **`py_compile`**: writes each snippet into a throwaway `tempfile.TemporaryDirectory()` and compiles it in a child `python -I` with a minimal environment, no stdin, and a timeout. It never executes the snippet.
- **`ast_valid`**: parses in-process (so a top-level `return` passes where `py_compile` fails). Constructed in code, it can also reject named calls (`eval`, `os.system`) and top-level imports (`subprocess`); the config switch uses no deny-lists.
- **`json_valid`**: strict parse (`NaN`/`Infinity` rejected) plus an optional schema subset: `type`, `enum`, `required`, `properties`, `additionalProperties`, `items`. Other keywords are ignored.

Failure semantics: a reply with nothing of the check's language returns `passed=True, executed=False`, so it can never fail an unrelated reply. More than 8 sources or any source over 512 KiB fails. A `py_compile` timeout fails the reply; failing to start the child interpreter reports `passed=True, executed=False`. The orchestrator is built per request, so a `POST /api/config` change applies to the next verification without a restart.

## State Machine

`aigc/core/state_machine.py` enforces strict transitions across 10 states:
- Active: `queued`, `assessing`, `drafting`, `checking`, `reviewing`, `correcting`, `rereviewing`
- Terminal: `delivered`, `escalated`, `blocked`
- `queued -> assessing -> drafting|reviewing|blocked`; `checking` gates entry to `reviewing`/`rereviewing`/`delivered`; `correcting` may only re-enter `checking` (once, followed by `rereviewing`) or terminate in `escalated`/`blocked`.

## Experience Scoring & Redacted Traces

- **Experience (`aigc/core/experience.py`)**: Appends 23-field records to `~/.ai-groupchat/experience.jsonl` (`0o600`). `score_candidates(...)` excludes `delivered_unreviewed` from quality ratios, keeps candidates with `< 3` reviewed samples neutral at `0.50`, and applies Beta-Binomial shrinkage (`alpha0=2.0, beta0=2.0`) plus a conservative Lower Confidence Bound (`lcb`). `record_feedback(trace_id, "up"|"down")` atomically updates feedback.
- **Execution Traces (`aigc/core/trace.py`)**: `TraceStore` stores `ExecutionTrace` JSON files under `~/.ai-groupchat/traces/` (`0o700` dir, `0o600` files, pruned beyond 200 traces). `redact_text(...)` strips tokens/API keys/auth headers, and traces store `task_sha256` and diagnostic summaries without retaining raw prompt or draft bodies.

## Upstream Provenance

Provenance, commit hashes, SHA-256 digests, and licenses for local reference controllers (`arena-plurilog/ctl.py`, `orchestrator/orctl.py`) and pinned submodules under `imports/` (`AionUi`, `goose`, `hermes-agent`, `orchestration-research`) are recorded in `upstream.lock`.

## ACP / Goose ExecutionBackend

`aigc/adapters/acp.py` implements `ExecutionBackend` for any Agent Client Protocol agent over stdio, plus `goose_acp_backend()` for `goose acp`. It lives entirely in the adapters layer: `aigc/core/` and `aigc/verification/` are unchanged, and the Router and Orchestrator use it as-is (see `tests/test_acp_backend.py`). The experimental agent registry exposes passive discovery in Settings, local opt-in text-only ACP participants and manual ACP verification. The three native identities remain supported; arbitrary multi-provider agents remain inventory-only. See [Agent registry](AGENT-REGISTRY.md).

- **Text only.** Each `invoke()` starts one agent subprocess (own process group, stderr drained) and runs `initialize` (no `fs`/`terminal` capabilities), `session/new` (no MCP servers), `session/set_mode` to the read-only mode, `session/prompt`, then deletes the session and stops the process. Tool use is never granted.
- **Runtime guard.** Every `session/request_permission` is rejected, other agent requests (`fs/*`, `terminal/*`) get JSON-RPC `-32601`, and the first `tool_call` update aborts the run (`aborted` set, text discarded, process killed). A wall-clock timeout sends `session/cancel` and kills the process group.
- **Read-only is not assumed.** The kernel passes `require_read_only=True` for every worker, corrector and reviewer, and `Router.choose` drops any agent without `read_only_enforced`. This backend claims it only when the operator vouched for the agent's underlying provider (`trusted_providers`, default empty; `"*"` trusts any), the live session advertises the read-only mode (`chat` for Goose), and the mode switch is confirmed. Otherwise `capabilities()` returns `read_only_enforced=False` with a reason, and `invoke(..., require_read_only=True)` raises `Blocked`.
- **Why Goose defaults to "not enforced".** Goose's `chat` mode ("no tool calls") limits Goose's own extensions. When its provider is itself a tool-using agent (for example `claude-acp`), Goose has no `chat` mapping for it, so chat mode does not confine that agent. Only list providers that call a model API directly.
- **Handshake only for capabilities.** `capabilities()` runs a cached (5 minute) handshake with no model call; `probe()` returns what the agent reported.
- **Not implemented:** attachments, `output_schema`, streaming to the UI, and `usage` (ACP only reports context size).

## Offline Evaluation Harness

`aigc/evaluation/` is a stdlib-only, read-only analysis package. The kernel never imports it, and the app imports only its read-only loaders (`sources.py`, for memory suggestions). Nothing under `aigc/core/` or `aigc/verification/` changed, and it never writes to `~/.ai-groupchat`. Run it with `python -m aigc.evaluation {report,benchmark,snapshot,export-inspect}`.

- **`report`**: calibration (do the recorded `difficulty` / `uncertainty` / `risk` levels predict outcomes?) and a chronological replay of the Beta-Binomial scoring over `experience.jsonl`, joined with `traces/`. Files are read with their own tolerant reader (no `Experience` / `TraceStore`, whose constructors `mkdir`/`chmod`); symlinks, oversized files and malformed lines are skipped.
- **Parity, not copies.** The replay reads the priors, `z`, `min_samples` and the success rule from `aigc.core.experience` and is tested against the real `score_candidates`.
- **What the data can show.** Each row records the outcome only of the agent that ran, so the replay scores how well a prior *predicts* that agent's next outcome (Brier / log-loss). `z` and `min_samples` only reorder candidates and cannot be evaluated from this data.
- **Sufficiency gate.** A prior change is suggested only with at least 30 reviewed outcomes per role, and only if the prior chosen on the first 70% beats the defaults on the held-out 30% by a clear margin (paired t >= 2). Otherwise the report says to keep the defaults. Nothing is ever applied.
- **`benchmark`**: runs the real `assess()` over 36 generic tasks and compares it with (a) a golden snapshot, which changes only when a rule or threshold changes (regenerate deliberately with `snapshot --write`), and (b) intended labels, which are the author's judgment, so misses are listed for review rather than failed. Traces keep only `task_sha256`, so text-based rules cannot be re-run on historical tasks.
- **`export-inspect`**: writes the benchmark as an Inspect-AI-style JSONL dataset. `inspect_ai` is not installed or imported, and the field names are unverified.

## Memory Suggestions

`aigc/intelligence/memory/proposals.py` turns verification history into suggested `memory.md` notes. Nothing is written until the user accepts one. It is deterministic (no model calls) and stdlib-only.

- **Sources.** `experience.jsonl` rows carry no text, so the finding text comes from the `traces/` file each row points to. Both are read with `aigc.evaluation.sources`, which never creates or chmods anything. Rows whose trace was pruned (`TraceStore` keeps 200) are skipped and counted.
- **Kinds.** Blocking findings from a run's first verdict are grouped by the word-set similarity of their `issue` (Jaccard >= 0.5, never the `location`) and counted once per trace. There are three kinds:
  - *Verified fix*: the kernel corrected the draft, and the fix passed re-review and the deterministic checks with no 👎.
  - *Confirmed issue*: 2 or more reviews, at least one 👍, none 👎.
  - *Rejected pattern*: 2 or more reviews marked 👎, none 👍.

  Mixed or unrated groups produce nothing. Verification started from the app always supplies a draft, which turns correction off, so verified fixes only come from kernel runs that write their own draft.
- **Storage.** `GET /api/memory/proposals` recomputes the proposals on every call and writes nothing. `POST /api/memory/proposals` (`{id, action: accept|reject, text?}`) records the decision's word set in `memory_decisions.json` (0o600, atomic write). Neither accepted nor rejected suggestions come back, even after their earliest trace is pruned.
- **Insertion.** An accepted note is sanitized: one line, no control or format characters, no leading `#`, `>` or list marker, and at most 300 characters. It is added as `- note` under a `### Learned` sub-heading at the end of the ALWAYS section, using the same section rules as `split_memory()`, so a trailing `## KIDS` can't swallow it. The write is atomic, and it is refused if `memory.md` would go over 20,000 characters. The Web UI won't add a note while the memory textarea has unsaved edits, because saving that stale text would erase the note.

## Intended Future Extension Points

No speculative stub modules exist in v1.8. Future integrations are intended to attach cleanly to existing contracts:
- **New Model/Tool Backends**: Implement `ExecutionBackend` (`aigc/core/contracts.py`) to add new local or API-backed providers without altering `aigc/core/` or `aigc/verification/`.
- **Custom Validators**: Implement `VerificationCheck` (`name`, `run(text, artifacts) -> CheckResult`) and pass into `Orchestrator(..., validators=...)` for domain-specific deterministic gates (e.g., syntax/lint/schema checks).
- **Custom Routers / Policy Engines**: Implement `RouterContract` for adaptive routing or cost-aware policies.
- **External Pull Workflows (e.g., Toddle Pull Handoff)**: Future scheduled/pull workflows can feed tasks and read-only artifacts into `Orchestrator.run(...)` or `App` handlers while keeping external network I/O outside `aigc/core/`.
