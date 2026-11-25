# November report on orchestrators and model testing

**19 November 2026 · Separated from `omargamal7/Begoodboy` on 2026-11-22**

> **Provenance:** Extracted from the orchestration and OpenRouter model-testing sections of `pending/consolidated-report.md` in `omargamal7/Begoodboy` (status as of 19 November 2026) when orchestration and model-evaluation work was separated into this repository on 2026-11-22. The study-HTML stages, pinned skills register, and design-guide checklists remain in `omargamal7/Begoodboy`.

The strongest local result is a Gemini → Codex handoff that produced and verified one real file. The phone also has four named OpenRouter models pinned plus the free router. A three-provider acceptance run, a scored lead-model comparison, a benchmarked free-specialist shortlist, and a verified Toddle source-intake handoff remain open.

**Jump to** [local runs](#what-ran-locally) · [OpenRouter pins](#openrouter-pins-and-test-outcomes) · [lead candidates](#lead-orchestrator-candidates) · [orchestration findings](#orchestration-findings) · [open work](#what-remains-open).

## Model tests and inventories

### What ran locally

| Date and evidence | What the run established | Scope |
| --- | --- | --- |
| 2 Nov · Arena design investigation | Codex, Gemini 3.8 Flash through `agy`, and Claude contributed independently. Later critique rounds ran sequentially. The retained Codex research headers identify `gpt-6.1-sol` and report reasoning effort `none`. | Participation in a design review. The recorded effort belongs to these sessions. |
| 2 Nov · repaired Arena controller | `gemini-3.8-flash-low` wrote `answer.json` containing `{"sum":42,"status":"ok"}`. A deterministic file check passed. Codex approved the matching file manifest on the first review. The state file says `done`. Two generation calls took **77.78 seconds** end to end. | One live two-provider task. The acceptance record names the Codex CLI and leaves its backend model and effort unspecified. The controller’s default `gemini-3.8-flash-high` is a separate configuration. |
| 2 Nov · controller tests | The repair notes record **19 offline tests passing** on both the local machine and Termux. The Claude adapter passed offline tests. The design report also records a standalone Claude CLI response. | A live Claude task through this repaired three-provider workflow still needs a receipt. |
| 18–19 Nov · OpenRouter on the phone | The 18 Nov session reported responses through Ori/Pi/OpenCode and a failed Inkling request. On 19 Nov the Pi settings confirmed the five pins below and Lightning as the default. | Settings verify configuration. The historical phone session supplies the request outcomes. The independent 20-request results have their own column below. |

The Arena evidence comes from `arena-plurilog/RESULT.md`, `arena-plurilog/REPAIR_NOTES.md`, research-session headers, and the 2 November run’s saved configuration, final artifact, manifest and verdict. The phone’s `~/.pi/agent/settings.json` supplied the selected model IDs and default. Its `~/.pi/agent/models-store.json` supplied the separate catalog snapshot. These were inspected without rerunning the models. The repair used `agy` 1.3.0, Codex 0.164.0 and Claude Code 2.1.307. Codex 0.167.2 belongs to the later inventory. [Arena handoff](../orchestration/agent-handoffs.md) · [Dated model inventory](../orchestration/model-comparison-prompt.txt)

### OpenRouter pins and test outcomes

TeamDay sent 282 requests across 16 free endpoints from 28 October through 6 November. It tested JSON, tool calls and coding, and distinguished an endpoint returning an answer from that answer passing its check. AY Automate’s 3 November test asked for one short reply in three sweeps. A phone launch, an external response check and a correct task result answer different questions. [TeamDay’s measured results and method](https://www.teamday.ai/blog/free-openrouter-models-benchmark-2026) · [AY Automate’s three-sweep test](https://www.ayautomate.com/blog/openrouter-free-models)

| Exact ID | Phone evidence | Published evidence and interpretation |
| --- | --- | --- |
| `nvidia/nemotron-3.5-lightning:free` | **Pinned, default.** The Ori and OpenCode widget entries select it. A response was reported on 18 Nov. | Responded to all 20 TeamDay requests, but passed 12. Its seven strict JSON checks failed. A working default for a quick response still needs validation for structured handoffs. |
| `nvidia/nemotron-3.5-super-vl:free` | **Pinned.** A phone response was reported. | Passed all 20 TeamDay requests. Image or school-PDF extraction accuracy was outside that benchmark. |
| `nvidia/nemotron-3-ultra-550b-a55b:free` | **Pinned.** A phone response was reported. | Also passed all 20. TeamDay measured 29 output tokens/s for Ultra and 106 for Super VL on its workload. A broader reasoning comparison remains open. |
| `cohere/north-mini-code:free` | **Pinned.** The 18 Nov session recorded that the coding route accepted the request. | Answered all 20 and passed 18, including 5 of 7 code cases. The educational HTML task still needs its own test. |
| `openrouter/free` | **Pinned.** A phone response was reported. | This is OpenRouter’s routing alias. Without the returned model ID, the underlying model for an individual reply is unknown. [OpenRouter’s routing description](https://openrouter.ai/collections/free-models/) |
| `thinkingmachines/inkling-2-small:free` | **Attempted, HTTP 403, omitted from pins.** The phone cache still lists it. | “Needs testing” in the earlier shortlist and the later 403 describe different times. Quality is unmeasured. TeamDay’s earlier Inkling tests used different IDs. |
| `google/gemma-4-31b-it:free`, `google/gemma-4-26b-a4b-it:free` | Both appeared in the phone cache. No local response was documented. | Both returned zero answers in 20 TeamDay attempts each because the upstream route returned 429. AY Automate likewise saw 429s. These observations establish access failures during those windows. |
| `dots-studio/dots-3-note-preview:free`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` | Cached. No local task result was located for either. | Dots passed 13 of 20 despite answering all 20. Nano passed each of the 17 requests it answered. Both answered all three of AY Automate’s short probes. |
| `recursive/flint-v1.0:free` | Cached. No local run was located. | AY Automate saw zero replies on 3 Nov. TeamDay observed recovery on 4 Nov and eight successful answers across its longer window. The dates explain the apparent disagreement. |

**Other entries in the phone’s model cache.** The 19 November read returned **19 named `:free` IDs and the routing alias**. For the nine IDs below, the reviewed phone records and the two cited benchmarks provide no completed task result. Each is a candidate for future evaluation.

| Provider | Exact IDs |
| --- | --- |
| Baidu, InclusionAI, Liquid | `baidu/ernie-5.5-flash-preview:free`, `inclusionai/ling-3.2-flash:free`, `liquid/lfm-3-1.7b:free` |
| Parallel, Particle AI | `parallel/decisions-fast:free`, `particle-ai/particle-1:free` |
| Perplexity | `perplexity/pplx-decider-flash-v1.3:free`, `perplexity/pplx-decider-v1.3:free` |
| Recraft, Respan | `recraft/recraft-v4.1-flash-v2:free`, `respan/span-01-lite:free` |

The independent November benchmark also covered seven IDs outside that phone snapshot: `liquid/lfm-2.5-2.6b:free`, `xingchen-agi/xing4.0-29b-a4b:free`, `nvidia/nemotron-3.5-content-safety:free`, `poolside/laguna-xs-2.1:free`, `poolside/laguna-s-2.1:free`, `thinkingmachines/inkling:free` and `thinkingmachines/inkling-small:free`. Some were withdrawn during the test. Keep their results attached to those exact versions. The phone cache is a dated observation, and free-route availability can change. [TeamDay’s endpoint history](https://www.teamday.ai/blog/free-openrouter-models-benchmark-2026) · [18 Nov OpenRouter API snapshot](../openrouter/free_models_2026-11-18.json)

### Lead-orchestrator candidates

The 14 November inventory recorded **17 Antigravity model/effort combinations** across six models and **ten Codex catalog entries**. Claude Code exposed five global effort flags. A scored comparison on the same three coordination tasks was not located. The research providers’ names on the three design reports also do not identify an underlying CLI model or effort level. [Original inventory and evaluation prompt](../orchestration/model-comparison-prompt.txt)

| Runtime | Model IDs | Effort or test evidence |
| --- | --- | --- |
| Antigravity | `gemini-4-argon`, `claude-opus-5-5`, `claude-sonnet-5-5` | Each listed low, medium and high. Leadership performance remains unmeasured. |
| Antigravity | `gemini-4-hydrogen` | Listed low, medium, high and xhigh. |
| Antigravity | `gemini-3.8-flash` | Listed low, medium and high. Low is the confirmed live Arena acceptance. High appears in the controller configuration. |
| Antigravity | `gpt-oss-120b` | Listed at medium. |
| Codex CLI cache | `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6.1-terra`, `gpt-6-sol`, `gpt-5.6-sol`, `gpt-5.6-terra` | Each listed low, medium, high, xhigh, max and ultra. `gpt-6.1-sol` appears in actual Arena research logs. The six effort settings have no comparative scores. |
| Codex CLI cache | `gpt-reserve`, `gpt-6-luna`, `gpt-5.6-luna`, `codex-auto-review` | Each listed low, medium, high, xhigh and max. Cache presence gives catalog evidence only. |
| Claude Code | `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5-1`, `claude-haiku-5-5` | Sonnet was the session’s self-reported active model on 14 Nov. The other names were reported conversationally. The `omargamal7/Begoodboy` 19 Nov skill commit credits Opus 5.5. Per-model support for the global low, medium, high, xhigh and max flags remains unverified. [Skill commit](https://github.com/Omargamal7/Begoodboy/commit/c459891d9f31125716d8e29b25e9d0a37bf1661d) |

**What would support a ranking.** The existing rubric gives planning and delegation 20% each, tool reliability 15%, state tracking, recovery, conflict resolution and long-horizon autonomy 10% each, and latency/token efficiency 5%. Give the finalists the same source-to-brief task, missing-source recovery and review dispute. Keep the model, effort, framework capabilities, permissions, evidence and elapsed time. The Codex `ultra` catalog description by itself establishes no performance gain. The free-specialist comparison has a separate remit: source extraction, explanation, HTML and review, with a preferred maximum of 12 pins. [Evaluation brief](../orchestration/model-evaluation.md)

## Orchestration findings

| Question | What the records support | What to use or verify |
| --- | --- | --- |
| Who writes and who reviews? | Arena’s measured route uses Gemini as worker and Codex as reviewer. The earlier Begoodboy plan assigns Claude to implementation and Codex to review. Orca proposes Gemini for research, Codex for implementation, Claude for review and independent verification. | Choose one writer per artifact and identify its independent reviewer. Record the actual route for each test. Only the two-provider Arena receipt above supports an end-to-end claim. |
| How is a verdict tied to a file? | The worker supplies a scoped brief, criteria, files, source evidence and uncertainties. A read-only reviewer checks a snapshot. Its structured verdict identifies the artifact manifest by SHA-256. | A changed artifact needs a fresh verdict. The controller permits one correction and one re-review, then escalates unresolved findings. An explicit file-content test or browser check identifies what was exercised. |
| How much isolation is needed? | Gemini favored workspace isolation immediately. Codex ranked it lower. The Arena design settled on a per-task snapshot directory. | Keep one writer on the mutable work and have the reviewer read the frozen version. The reviewer reads the frozen files. Access to other readable files on the host depends on the runtime. |
| Does a browser coordinate the agents? | Plurilog’s public material supported turn-taking. Its signed-in models, context transfer and memory remained unknown. The local controller was tested using CLIs. The AionUi investigation recommended Team Mode’s board and teammate messages. | Use the user-started browser for the Toddle intake when required. Its source packet and a full two-learner collection still need separate verification. Orca’s proposed runtime grants are unverified. |
| Were the latency reports contradictory? | The design notes distinguish short, uncontended CLI probes from overlapping and much larger prompts. The measured 77.78 s includes the actual two-call task, controller overhead and verification. | Keep request size, concurrency, role and checks with any timing comparison. |

Sources for these decisions are the [November Arena and Orca handoffs](../orchestration/agent-handoffs.md), the [model-evaluation brief](../orchestration/model-evaluation.md), and the dated local run records described above.

## What remains open

| Open question | Evidence that would close it |
| --- | --- |
| Does the repaired controller complete a three-provider task? | A live run with Claude participating, actual role/model receipts, a matching reviewed manifest and a deterministic artifact check. |
| Which coordinator and effort perform best? | The same three tasks and weighted rubric for each finalist, with calls, permissions, failures and elapsed time. A ranked result must identify whether the difference came from the model, CLI or framework. |
| Which free specialists deserve pins by task? | A dated free-route inventory and comparable extraction, explanation, HTML and review cases. Record first-try response, correctness, model returned and failure reason. Configuration and a single “OK” response alone cannot supply those scores. |
| Can the source intake feed the author reliably? | A full scoped two-learner Toddle run and, independently, a user-started browser packet handed to the controller with an attachment and a verified source page. |

Companion protocols for the free OpenRouter model evaluation live in [Prompt A (published evidence)](../openrouter/prompt_a.md), [Prompt B (matched live testing)](../openrouter/prompt_b.md), and the [2026-11-18 OpenRouter API snapshot](../openrouter/free_models_2026-11-18.json).
