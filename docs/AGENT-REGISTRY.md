# Agent registry — v2 foundation (experimental)

AI Group Chat continues to use the three existing native CLI adapters for normal chat.
The first v2 slice introduces passive local executable discovery and manually selected,
text-only ACP reviewers through the existing independent verification kernel.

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
Unknown or multi-provider identities are discovery-only until model/provider identity
and quota accounting can be enforced. No arbitrary commands or environment variables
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

## Next slices

1. Generalize the main chat lineup and history identities to dynamic registry profiles.
2. Negotiate live model/effort settings and structured streaming events.
3. Build authenticated provider/quota identity, exact free model selection and no-paid-fallback routing.
4. Add persistent sessions and controlled Team MCP delegation.
5. Add a resource-aware multi-host executor only after local reliability is proven.

Do not activate all agents at startup. On a constrained device use lazy initialization,
bounded concurrency and idle eviction. Keep the current native paths as compatibility
fallbacks for existing chats, not silent billing fallbacks for explicitly selected ACP tasks.
