# AI Group Chat — agent instructions

## Start here (read before modifying code)

1. Read [docs/HANDOFF.md](docs/HANDOFF.md) for the current baseline and open work.
2. Read [docs/ROADMAP.md](docs/ROADMAP.md) for priorities and acceptance gates.
3. Read only the relevant subsystem document/code/tests. Use [docs/DEVICE-INVENTORY.md](docs/DEVICE-INVENTORY.md) for host-specific work.
4. Check git status, branch, HEAD, origin/main and the actual running server independently. A commit is not a deployment.

**Scope boundary:** Security and privacy hardening tasks are tracked separately — do not spend turns on security audits, privacy hardening, or trust-boundary reviews unless explicitly asked. For any logins or API keys, use secrets or environment variables rather than committing them to Git. Verify claims against the current code and tests, not just documentation.

## Product intent

A lightweight, local-first, multi-agent chat and optional orchestration workspace. Users choose individual chat, group chat or role-based orchestration per thread and may switch without losing history. Do not force every request through a team. Agents are installed CLI/ACP/RPC/API routes, not synonymous with model families. Prefer existing local authentication, explicit provider/model identity and separate free/subscription/API pools. Discover, approve and execute are separate operations.

Keep the chat canvas quiet; group models by provider, keep Free tags and a free-only selection preset, move secondary controls into Workspace. Retain always-accessible Send and Stop. Do not make all models run simultaneously by default.

## Engineering rules

- Keep the standard-library Python 3.9-compatible server and existing single-page WebUI. Termux/ARM64 and a 4 GB Linux laptop are first-class targets. Add dependencies only with a measured reason.
- Extend registry, adapters and execution contracts; do not duplicate routing/verification kernels or merge vendored frameworks. Separate transport, model, provider/account identity, billing pool, capabilities and host.
- No automatic paid fallback or implicit Full access. Keep exact model pins and fail-closed free price gates.
- Bound calls, execution time, concurrency, retries and delegation. Stop must cancel actual subprocess trees, including during setup and verification. Keep explicit choices and failures visible.
- Preserve user history, data and working-tree modifications. Do not overwrite device-specific configuration or local auth stores. Keep logins and API keys in secrets/environment variables, never committed to Git.
- Native adapters and legacy threads must remain compatible. Use deterministic tests with fake CLIs/ACP and isolated HOME/data; no real inference by default. Real smoke tests require explicitly agreed route/budget. Discovery is not proof of login, paid entitlement or successful inference.
- Make small coherent commits and update documentation when behavior changes. Report tests, limitations, commit and deployment state separately. Never force-push. Push/merge/restart only within the user's authorized scope; check that the live server is idle before restarting. Avoid stale claims about GitHub CI or APK deployment.
- On pong, use Termux-local paths, ARM64 packages or the existing glibc runner as appropriate; use the established ui command for routine phone UI control. Do not casually modify global shell/auth configuration.

## Regression command

From the repository root:
~~~sh
T=$(mktemp -d)
mkdir -p "$T/home" "$T/data"
HOME="$T/home" AI_GROUPCHAT_HOME="$T/data" PYTHONDONTWRITEBYTECODE=1 \
  python3 -m unittest discover -s tests -t . -v
git diff --check
~~~

Use focused tests first. Node is needed for JavaScript checks. If HTML changes intentionally, review the change and update only the corresponding golden HTML byte count and SHA-256 in tests/golden/prompts.json. Never regenerate unrelated snapshots to hide regressions. Optional real ACP smoke tests are not equivalent to the isolated suite. See CI workflows for supported matrices.
