# Development handoff — 2026-11-30

## Baseline and quick takeover

Last functional release: d6a7421b (24 commits beyond d73029d8).
This release was pushed to origin/main, and the phone server was restarted and
returned HTTP 200 with the model catalog and ten approved free routes. Local
device installation work followed without changing tracked code. Verify HEAD,
CI and the running process on takeover; documentation commits may be newer.

Last full isolated regression run at that functional baseline: 229 tests,
228 passed, one optional live ACP test skipped, zero failures. This does not
establish that every live agent, browser interaction or Android build works.
GitHub Actions at d6a7421b: Android app workflow succeeded; Python 3.14 regression job succeeded, Python 3.9 job failed during actions/setup-python@v5 before running tests (run 46339028522). Fix the CI environment and verify Python 3.9 runtime. The new Android APK has not been installed or end-to-end tested.

**First next feature: global Agent Manager.** See ROADMAP.md. The existing
catalog discovers models but does not let users safely register arbitrary new
agents/routes, approve discovered models or manage providers from the UI.
Do not mistake inventory entries for execution adapters.

The HTTP handler rejects incomplete JSON bodies and uploads, invalid attachment
containers, and numeric overflow in round and message fields with HTTP 400.
Client disconnects during request handling exit quietly.

## What is implemented

| Area | Current state |
|---|---|
| Reliability/security | Atomic writes, corrupt-data recovery, cancellation, Markdown/CSP hardening, loopback server proof, LAN policy, signing artifact protection, safer Android downloads; see audit backlog for residual gaps |
| Native chat | GPT/Codex, Gemini/Antigravity and Claude CLI adapters; legacy history, attachments, streaming, retry, discussion, comparison, goal/steering and explicit Full access |
| Verification | Existing independent verification kernel with manifest binding, adaptive Auto/Manual/Always policy and feedback-based scoring |
| Registry | Known local executable profiles, explicit local approval file, dynamic ACP chat participants and optional single-family ACP reviewers |
| Transport | ACP initialize/session/new, legacy and config-option mode negotiation, exact model switching for supported routes, streaming, cancellation, drift checks |
| Billing routes | OpenCode/OpenRouter Free, DeepSeek API, OpenRouter API, ORI/OpenCode routes; ten individual free model pins, live zero-price catalog gate, process-local 60-second quota cooldown |
| Discovery | Workspace → Models, ACP handshake catalog or Pi list-models, provider groups, search, Free tags and free-only selection preset; discovery is not activation |
| Conversation modes | Individual/group direct engine or optional orchestrated team; per-thread mode/roles/instructions, mode switching preserves history |
| Team workflow | Adaptive direct answer or planner → coordinator → sequential executors → synthesis → optional independent verifier; up to three tasks/seven calls; bounded dispatch deadline, no fallback; collapsed activity |
| UI | Responsive left Workspace drawer, quiet chat canvas, compact composer, Stop always available, provider groups, New dialog with mode/participant/role selection |

## Where to work

| File/module | Responsibility |
|---|---|
| groupchat.py, launch.sh | Entry point and trusted localhost launch |
| aigc/chat/app.py | Turn lifecycle, thread settings, routing to native/ACP/team, cancellation and persistence |
| aigc/chat/team.py | Bounded planner/coordinator/executor/synthesis/verifier state flow |
| aigc/chat/prompts.py | Prompt construction and context handling |
| aigc/adapters/registry.py | Profiles, model pins, local opt-in, passive discovery and explicit model scans |
| aigc/adapters/acp.py | ACP transport, session negotiation, guard, subprocess lifetime |
| aigc/adapters/free_pool.py | Exact zero-price OpenRouter catalog gate, quota cooldown |
| aigc/adapters/{runner,catalog,capabilities,codex,claude,gemini}.py | Native process execution, provider capabilities and model discovery |
| aigc/core/ | Existing kernel, routing, contracts, budgeting, experience, traces |
| aigc/verification/ | Reviewers, manifests, verdict validation |
| aigc/storage/, aigc/config.py | Chat, uploads, config and persistence |
| aigc/interfaces/web/{server.py,index.html} | HTTP API and WebUI |
| tests/test_{agent_registry,acp_backend,acp_chat,free_pool,model_catalog,team_workflow,workspace_layout,http_e2e}.py | Primary integration/regression coverage |
| docs/audit/ | Sanitized 21-priority backlog, 35 ideas, 209 raw candidate leads, dashboard and workflow |
| .github/workflows/ | Python regression and Android build |

Consult ARCHITECTURE.md, AGENT-REGISTRY.md and CONVERSATION-MODES.md for
subsystem contracts. The original audit roadmap predates the v2 work and is not
the current execution order. Imported upstream code is reference material,
not a dependency to merge wholesale.

## Explicit limitations / do not misrepresent

- ACP and team preview are local text-only, without new attachments, Full access,
  injected MCP tools or project write execution. Plan/chat mode and client
  guards are not OS confinement. Team stages use fresh calls; no persistent
  sessions, automatic correction loop, parallel executors or Team MCP yet.
- Team verification is model judgment bound to the draft, not proof of truth.
  Unknown/multi-provider routes cannot claim independent reviewer identity.
- A Free preset selects free-tagged routes; it is not an account spending cap.
  Exact prices are rechecked before free calls; no guarantee about arbitrary
  local provider overrides. Do not assume ORI and OpenCode have independent
  quotas or that ORI's credential takes precedence.
- Native account authentication, actual quota/usage and model aliases are not
  cryptographically attested. No general-purpose provider manager or custom
  agent creation UI exists yet.
- Pi's RPC execution, Kilo/Goose/Kimi execution profiles, Kiro, direct
  OpenRouter CLI and Gemini API execution are not integrated into chat.
  Installed binaries and model lists do not establish successful inference.
- The laptop checkout was older with dirty imported submodules; inspect it
  before updating. Pong is the latest previously validated deployment host.
- Residual security concerns: launcher startup rollback, broader secret redaction and
  permissions, historical signing artifacts, weak audit test leads, incomplete
  Android end-to-end validation. See audit backlog; do not treat all leads as bugs.

## Local runtime

The Termux launcher uses `flock` (provided by `util-linux`) to serialize startup
per user and port. Startup logs are private and the launcher does not echo their
contents on failure.

Pong repo: ~/ai-groupchat; state defaults to ~/.ai-groupchat (or AI_GROUPCHAT_HOME).
The private agents.json is per-host, not tracked. Current phone registry has
ten individual OpenRouter free routes plus the approved DeepSeek route;
new routes are off per thread unless explicitly selected. Server is on
127.0.0.1:8765; authenticate through the launcher rather than publishing tokens.
Device details and authentication gaps are in DEVICE-INVENTORY.md.

## Definition of a successful takeover

Read this brief and the relevant tests, inspect the current tree, implement the
next small roadmap slice, validate it without spending model quota, and report
exact results. Update this handoff when functionality, test counts, deployment
or known blockers change. Do not assume that installing a CLI has integrated it.
