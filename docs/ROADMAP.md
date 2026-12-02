# Current development roadmap

Updated 2026-12-02.
The goal is a modular, lightweight local agent workbench, not another full
framework merged into the application. Preserve optional orchestration.
Security and privacy tasks are handled separately; use secrets/env for any
logins or API keys.

| Priority | Deliverable | Acceptance gate |
|---|---|---|
| P1 (Done) | Global Agent Manager | Discover installed CLIs/ACP/RPC/local endpoints on explicit scan; list version, transport, provider/model, auth status, price class and health separately; approve/register individual routes with local configuration; revoke cleanly; model catalog and Free preset work across all modes |
| P2 | Local execution adapters | Validate Kimi login/ACP on pong; negotiate Kilo and Goose; integrate Pi RPC with tools disabled, exact model confirmation and cancellation; repair/verify Codex ACP on pong or use native RPC; support ORI, DeepSeek Harness, Gemini API and other proven transports where useful; add each adapter only with its own test gates |
| P3 | Account/budget identity | Provider/account/credential-source metadata (using secrets/env for keys); actual usage and rate limits where available; separate subscription/free/API pools; durable per-thread billing policy, budget limits and explicit fallback opt-in; no same-pool double-counting or false independent-review claims |
| P4 | Team workflow expansion | Optional coordinator/scheduler and reusable role presets; persistent sessions only when supported; validated task dependencies, bounded parallelism, cancellation and retry/correction/reverification loops; Team MCP injection only under explicit tool and workspace configuration; clean activity UI and final-answer synthesis |
| P5 | Multi-host execution | Laptop/pong discovery, resource-aware scheduling and explicit host/route selection; lazy process startup, bounded RAM/concurrency, reconnect/cleanup; read-only status by default |
| P6 | Verification and usability | Review relevant context/artifacts, stronger evidence and correction feedback, per-thread drafts, incremental DOM updates, accessible model/role pickers, retention/trash and controlled memory learning; evaluate via held-out fake/offline replay before changing routing priors |

P1 is implemented; P2 (Local execution adapters) is the next feature.
Do not expand scope into P4–P6 before the corresponding interfaces and gates
are ready. Use existing kernel contracts, avoid large framework imports.

## P1 suggested slices

1. Introduce a normalized catalog entry: stable route ID, display name, harness,
   transport, provider, exact model ID, host, price class, capability claims,
   observed health and last probe timestamp. Keep stable historical authors.
2. Separate passive inventory, explicit bounded discovery, operator approval,
   authentication status and execution. Model aliases are not account identity.
3. Persist approvals locally using atomic files and explicit command validation
   for custom local executables. Keep logins and API keys in secrets/env rather
   than Git.
4. Make the Agent Manager global: provider groups, model search, Free filter,
   explicit route approval/revocation and direct link to conversation selection.
   Distinguish missing, found, discovered, approved, authenticated and inference-tested.
5. Test malformed catalogs, unknown executable IDs, revoked selections, failed
   saves, simultaneous scan/cancel, pricing failures and absence of hidden
   fallback. Validate the actual browser layout on mobile and desktop.
6. Document how to add a route without editing application source; leave
   unvalidated harnesses discovery-only until P2.

## Operating constraints

All phases require isolated regression tests and incremental commits. Preserve
native chat and user history. Explicitly report live inference vs mocked results,
account cost implications, device-specific approvals and deployment status.
