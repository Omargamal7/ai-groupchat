# Conversation modes

New opens a choice of individual chat, group chat, or orchestrated workspace.
Individual and group chat share the established direct-turn engine. One enabled
participant is an individual chat; adding more creates a group. Existing
threads retain their previous behavior until explicitly configured. Workspace
→ Conversation mode changes the current thread without deleting messages.
Explicit mode selection resets Full access rather than implicitly inheriting
write permission.

Team settings persist with the thread: orchestrator, coordinator, executors,
optional verifier, adaptive/always-delegate policy, and editable role instructions.
The same selected agent may fill multiple non-verifier roles. The optional
verifier must have a known provider family distinct from the other roles.

Adaptive workflow:
1. Orchestrator returns a direct answer or proposes up to three tasks.
2. Coordinator assigns every task to exactly one allowed executor.
3. The deterministic dispatcher runs those assignments sequentially.
4. Orchestrator synthesizes the results.
5. If configured, verifier reviews the exact draft using its SHA-256 digest.
   Reject or malformed verdict prevents delivery; no automatic correction loop.
6. Final answer includes collapsed team activity; failure and Stop terminate the run.

Limits: at most seven model calls, up to 180 seconds per stage, a 600-second
dispatch deadline (agent startup/probe and cleanup may extend elapsed time).
No automatic model substitution, fallback, retries or background memo calls in
team mode. Selected models may consume their own quota. All stages use existing
native adapters or approved ACP routes. Native direct chats retain their
existing verification policy; direct-mode memo generation cannot use a disabled
participant.

Initial team mode is local text-only, with no attachments, Full access, project
writes, web or tool requests. Native adapter restrictions and ACP guards are
not a universal OS sandbox. Team stages receive bounded recent message text,
goal/steering and explicit role instructions, not shared memory or file paths.
Each stage gets its own fresh call; no persistent agent sessions, Team MCP,
parallel execution, reusable presets, distributed execution, or correction
loops yet. The optional review is a model judgment bound to the answer, not
proof that it is factually correct. Detailed activity is persisted in chat
metadata, not automatically forwarded to future agents.
