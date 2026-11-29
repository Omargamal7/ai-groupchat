# Architecture decisions and next implementation phases

## Decision

Retain the modular, standard-library Python application and independent kernel. The installed app is a small local chat orchestrator, not a generic multi-agent framework. Existing interfaces already support routing, budget enforcement, manifest-bound verification, experience replay, memory proposals and ACP. Do not merge the vendored frameworks into the runtime or replace the kernel without a measured failure case.

Use the audit tracker as the source of truth: every one of the 35 ranked ideas has a disposition, rationale and phase. The 209 recovered finder candidates are leads, not 209 proven bugs.

## Implementation sequence

| Phase | Main objective | Gate before moving on |
|---|---|---|
| P0 | Deploy the verified security/cancellation patch set safely | Backup data; run regression tests; restart trusted server before rebuilding/installing native client; confirm signing secrets exist |
| P1 | Persistence, trust boundaries, and regression coverage | Fault-injection tests for corrupt files and failed writes; atomic durable storage; isolation; explicit Full-access web consent; secure Android downloads and LAN policy |
| P2 | Verification quality and service boundaries | Relevant history and artifacts bound to review; deterministic checks; no unauthorized fallback after Stop; explicit typed VerifyService; independent reviewers |
| P3 | Mobile usability and lifecycle | Per-thread drafts, recovery, tables, polling, notifications and incremental UI; benchmark RAM and latency on Termux |
| P4 | Measurement before learning or expansion | Sufficient rated outcomes, held-out replay, blind comparisons and a defined cost budget; scope learned memory |
| Deferred | Broad facade rewrites or importing full frameworks | Only when a test or measured bottleneck justifies them |

## Design constraints

- **No architecture rewrite:** use the existing ExecutionBackend, RouterContract, VerificationCheck and experience interfaces. ACP/Goose remains opt-in until UI integration, provider trust and cancellation are tested.
- **No quota-heavy verifier fan-out:** the existing risk assessment runs locally. Auto can use a reviewer for eligible high-risk/uncertain replies; Manual remains the no-automatic-review option.
- **Review quality is not approval rate:** rated usefulness and a verified correction are proxy signals, not proof that a reviewer is objectively correct. Keep unrated cases neutral and measure before changing priors.
- **Context privacy:** whole-word private-memory gating is an immediate mitigation, not complete intent recognition. Per-turn private-memory choice and separate nonce-fenced current requests are implemented in 0ae84b5d. Reviewer context remains a P2 task; prompt fences do not prevent a model from misinterpreting data or replace tool isolation.
- **Deployment security:** the local HMAC proof prevents an unrelated port listener from simply receiving the launch URL. It does not eliminate an adversarial port-rebind race or replace authenticated transport. Old running server lacks proof; restart it first. Full Android APK integration requires build and on-device validation. Existing historical signing artifacts need a separate access review, not automatic deletion or signing key rotation.
- **Storage first:** corrupt chat/config recovery, failed-save busy recovery, concurrent experience feedback writes and atomic memory writes are implemented in 07220bed with isolated fault-injection tests. The experience lock serializes instances within a process; cross-process writers are not supported by that lock. Keep backups private, and do not migrate or delete live chat data automatically.
- **Keep the project auditable:** atomic commits; fake provider tests; no raw transcripts or private runtime data in Git. Update backlog.json, regenerate dashboard and keep unverified candidates distinct.

## Remaining architecture evaluations

See the [ranked improvements table](README.md#ranked-improvements) for all 35 dispositions and individual rationale. Trust-boundary work is implemented in 0ae84b5d, 6946d28a, 4c934957 and 034340a4. Native Android build, live provider compatibility, GitHub CI and deployment remain unvalidated. Next: P1 deployment readiness and residual regression/security items (launcher locking/rollback, secret warnings/redaction, private permissions and outstanding test leads), then P2 context-aware verification. Do not rerun the original costly audit.
