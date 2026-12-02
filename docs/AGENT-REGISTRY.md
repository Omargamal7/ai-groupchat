# Agent registry — v2 foundation (experimental)

AI Group Chat retains the three native CLI adapters for existing conversations.
Phase 1 added passive local executable discovery and manually selected, text-only ACP
reviewers. Phase 2 extends the same opt-in registry to the main conversation lineup.
No new agent is enabled by default.

## Local inventory

Settings → Local agent discovery (preview) lists known ACP, RPC and CLI profiles.
Discovery only resolves executable paths. It does not launch agents, install packages,
read credentials, authenticate, fetch catalogs, or infer that an executable works.
A detected executable may be an incompatible shim.

Known ACP profiles include Codex, Claude, Antigravity, Gemini CLI, Goose, OpenCode,
Kimi and Kilo. Native Codex app-server, Pi RPC, ORI, OpenRouter CLI, DeepSeek Harness,
Hermes and Gemini API are inventory-only in this slice.

## Explicit reviewer opt-in

Optional ACP reviewers are off by default, and never enter automatic reviewer selection.
To enable one, the local operator may create a private file named agents.json under
AI_GROUPCHAT_HOME (default ~/.ai-groupchat), then restart the server.

Example (replace the model with the exact current model reported by the live ACP session):

~~~json
{
  "reviewers": {
    "acp-claude": {
      "enabled": true,
      "trust_local_mode": true,
      "billing_confirmed": true,
      "model": "EXACT_CURRENT_MODEL_ID"
    }
  }
}
~~~

Supported manual reviewer IDs: acp-codex, acp-claude, acp-agy, acp-gemini.
Unknown or multi-provider identities are not eligible for independent verification; selected multi-provider chat routes are described below. No arbitrary commands or environment variables
are accepted from the browser or this registry file. Keep the file private (chmod 600).
The configuration is loaded at startup.

The explicit confirmations mean that the operator has inspected and trusts the
local executable and its restricted mode, and accepts the billing route configured
in that agent. They are **not** proof of authentication, a free quota, subscription
billing, or OS sandboxing. An ACP plan/chat mode is not a security boundary by itself;
the client additionally refuses permission/tool requests and aborts reported tool calls.
No MCP servers are injected. The ACP process uses an empty workspace when the
application's manual verifier invokes it. The backend removes common API-key/token
environment variables but cannot prevent the local agent from loading its own stored
credentials and tools. Do not activate an agent whose behavior has not been validated.

Select the registered reviewer using Verify's menu. The same known provider family as
the author is rejected. The exact live model must match the configured model; otherwise
the review escalates without a prompt or native fallback. The existing kernel still
verifies structured verdicts and manifest binding. Actual family identity depends
on the trusted local agent configuration, not a cryptographic attestation.
The Stop button cancels the ACP RPC wait and terminates the process group.
The backend creates a fresh session for each probe/call; no persistent session reuse yet.

## Optional ACP chat participants

Set "chat_enabled": true alongside the four existing reviewer approval fields in
agents.json, then restart the server. The approved profile appears in the lineup,
initially switched off. Tap it to enable it for the current thread. Speaking order and
enablement persist per thread; revoked approvals are removed from the active lineup
without deleting historical messages. Address it by its full ID (for example,
@acp-claude). Mentioning an unavailable ACP ID fails without calling native agents.

ACP chat preview constraints:

- The operator-pinned model is checked against the live session and cannot be
  overridden from the UI. Reported mode or model changes abort the call.
- Text only, fresh scratch workspace, no new attachments, no injected MCP servers,
  no tool execution and no LAN-originated ACP turns. Historical attachment objects
  are omitted; text already present in chat or memo remains available as context.
- Full access and enabled ACP participants are mutually exclusive.
- Turns containing ACP participants are serialized, even if parallel native chat
  is selected; this avoids starting many ACP processes on constrained devices.
- Streaming drafts, Stop, retry and per-thread persistence work through the existing
  application. Native blind testing, summarization and model-catalog controls remain
  unchanged. Optional ACP replies may be reviewed explicitly; same known family
  is excluded. ACP replies never automatically trigger native verification, and
  threads with enabled ACP agents or prior ACP messages do not run background native
  memo generation.
- Selected multi-provider chat routes are supported below; arbitrary executable registration and independent review for unknown model families remain disabled.

The live protocol claims remain trust assumptions, not an OS-level confinement or
proof that a provider is free. Keep subscriptions and API routes separate.

## Explicit free and API routes

The following local operator-approved profiles can participate in text-only chat:

| Profile | Pool | Exact model syntax |
|---|---|---|
| acp-opencode-free | free | openrouter/vendor/model:free |
| acp-opencode-deepseek | deepseek | deepseek/model |
| acp-opencode-openrouter | openrouter | openrouter/vendor/model |
| acp-ori-free | free | openrouter/vendor/model:free |
| acp-ori-openrouter | openrouter | openrouter/vendor/model |

Use the same approval fields above, add "pool" with the exact pool name and
"chat_enabled": true. The ACP model must be advertised, and a model selection
response must confirm the exact ID before prompt submission. The ORI profiles
invoke its OpenCode harness using the pinned model, not the upstream default.
Existing local OpenCode credentials can take precedence over ORI's credential.
No key is copied or stored by AI Group Chat.

The free route checks the public OpenRouter catalog on each invocation; all
advertised price fields must be zero. Missing data, nonzero prices, unavailable
models and model negotiation failures stop execution. A detected quota/rate-limit
failure triggers a shared, process-local 60-second cooldown. This is not a
remaining-quota meter or a price guarantee for arbitrary local provider overrides.
No alternate or paid model is selected automatically. The workspace's Free models
only shortcut selects one approved free profile and switches other participants off.
Explicit native actions such as blind testing and summarization remain separate.
Multi-provider profiles cannot independently verify yet.

API pools may be billed. Authentication, billing account and model aliases are
controlled by the local agent, not authenticated by ACP. Plan mode plus the client
guard is not an OS sandbox. Only trust known local configurations; the public
pricing catalog does not prove that an arbitrary local proxy actually honors it.

## Next slices

1. Add authenticated account identity, usage tracking and provider quota/budget management.
2. Add native Goose and Kilo model/provider negotiation after validating their installed protocol variants.
3. Add persistent sessions and controlled Team MCP delegation.
4. Add a resource-aware multi-host executor only after local reliability is proven.

Do not activate all agents at startup. On a constrained device use lazy initialization,
bounded concurrency and idle eviction. Keep the current native paths as compatibility
fallbacks for existing chats, not silent billing fallbacks for explicitly selected ACP tasks.

## Provider groups and individual free models

The registered OpenRouter free pool now contains ten independently selectable
model profiles, with stable IDs and exact model pins. The original
acp-opencode-free ID remains compatible with the historical pinned route.
New profiles are individually approved in the local registry and switched off
by default in each conversation. The catalog is a snapshot; pricing and exact
availability are rechecked before every free inference.

Workspace → Models (or Settings → Discover models) opens the local model
catalog. The scan is an explicit, handshake-only operation for supported ACP
agents or Pi's list-models command; it does not send prompts or expose
credentials. Results are grouped by provider and marked Free only when their
exact OpenRouter model ID matches the live zero-price catalog. An available
registered route may use a different harness than the one being scanned.
Discovery alone does not activate an agent or prove authentication. Kiro and
unsupported transports remain inventory-only. Pi's own RPC execution is not
yet integrated.

The new conversation dialog provides a Free-only selection preset, and the
workspace provides an exact free-model dropdown. These are selection presets,
not an account-level spending cap. Free ACP routes retain their fail-closed
pricing, mode and model checks. An independent verifier cannot be selected
inside the free-only team preset until independent provider identity is known.

## Global Agent Manager (adding and revoking routes without editing source)

Routes can be managed at runtime without editing application code:

- **WebUI:** Open **Workspace → Models** (or **Settings → Local agents**), scan an installed ACP harness, and click **Approve route** on any discovered model from a scannable approvable harness (`acp-opencode`, `acp-codex`, `acp-claude`, `acp-agy`, `acp-gemini`, `acp-goose`, `acp-kilo`, `rpc-pi`). Non-scannable harnesses (`acp-ori-free`, `acp-ori-openrouter`) can be approved via `POST /api/agents/approve` or `agents.json`. Click **Revoke** to remove a route while preserving historical messages.
- **HTTP API:**
  - `GET /api/agents` returns the normalized catalog (`route_id`, `harness`, `transport`, `provider`, `model`, `host`, `price_class`, `status`, `auth_status`, `inference_tested`, `health`, `last_probe_at`, `capabilities`, `custom`).
  - `POST /api/agents/approve` persists a route atomically into `~/.ai-groupchat/agents.json` (validating route ID, known harness, and pool/model constraints).
  - `POST /api/agents/revoke` removes a registered route atomically and updates the active panel without deleting chat history.
- **Manual `agents.json`:** Add an entry under `"reviewers"` with `"enabled": true`, `"trust_local_mode": true`, `"billing_confirmed": true`, `"harness"`, `"name"`, `"pool"`, `"model"`, and `"chat_enabled": true`. Remaining discovery-only harnesses (such as `rpc-codex`, `acp-kimi`, `cli-kiro`, `cli-dsh`, `cli-gemini-api`) stay discovery-only until their P2 adapters land.
