# Orchestration & Model Evaluation Research

Research prompts, handoff rules, dated model inventories, and test reports for multi-agent CLI orchestration (Agent Arena, Plurilog, AionUi / Orca) and free OpenRouter specialist model evaluation.

Separated from `omargamal7/Begoodboy` (`pending/`) on 2026-11-22 so orchestration and model-selection work can evolve independently of study-HTML authoring and learner design guides (which remain in `omargamal7/Begoodboy`).

Start with the **[November 2026 orchestration and models report](reports/november-2026-orchestration-and-models.md)** for local run receipts, OpenRouter pin evidence, lead-orchestrator candidates, and open verification work.

## November 22 additions

- [Orchestrator skills, framework sources and test evidence](orchestration/skills-and-frameworks.md)
- [Arena implementation and design report](controllers/arena/RESULT.md) and [Gemini-first ORCTL prototype](controllers/orctl/README.md)
- [Original Arena acceptance run](evidence/arena-2026-11-02) and [offline verification](evidence/arena-2026-11-02/verification.json)
- [Phone CLI model inventory and Pi pins](orchestration/cli-inventory-2026-11-22.json) and [November 22 OpenRouter catalog](openrouter/free_models_2026-11-22.json). A catalog entry establishes listing. A successful task requires its own result.

## Directory index

| Path | Purpose |
| --- | --- |
| [`orchestration/agent-handoffs.md`](orchestration/agent-handoffs.md) | Arena, Plurilog, and AionUi/Orca roles, SHA-256 verdict binding, 4-hop study-page handoff table, and Toddle intake acceptance criteria. |
| [`orchestration/model-comparison-prompt.txt`](orchestration/model-comparison-prompt.txt) | Dated (14 Nov 2026) CLI model/effort inventory and weighted scoring prompt for comparing lead orchestrators. |
| [`orchestration/model-evaluation.md`](orchestration/model-evaluation.md) | Lead-orchestrator rubric, 3-task head-to-head comparison sketch, and free-specialist evaluation brief. |
| [`openrouter/prompt_a.md`](openrouter/prompt_a.md) | Phase 1 published-evidence research prompt for selecting the smallest defensible set of free OpenRouter pins (hard cap 12, ≤8 finalists). |
| [`openrouter/prompt_b.md`](openrouter/prompt_b.md) | Phase 2 matched live-testing protocol (`T1`–`T8`, Step 0 quota budget, sequential caller rule, client compatibility matrix, failure taxonomy). |
| [`openrouter/free_models_2026-11-18.json`](openrouter/free_models_2026-11-18.json) | Raw snapshot (`2026-11-18T13:40Z`) of `openrouter.ai/api/v1/models?output_modalities=all` (`24` `:free` IDs plus `openrouter/free`). |
| [`reports/november-2026-orchestration-and-models.md`](reports/november-2026-orchestration-and-models.md) | Consolidated November 2026 findings on local controller runs, OpenRouter pins, lead-orchestrator candidates, and orchestration decisions. |

## Open work

Migrated from `omargamal7/Begoodboy` (`pending/README.md`, status checked 19 November 2026):

| Task | What already exists | What would close it |
| --- | --- | --- |
| Verify the three-provider Arena run | The design report exists. The repaired controller passed 19 offline tests and a live Gemini → Codex file task in about 78 seconds. | Run a small file task through the controller with Claude participating. Keep the independent verdict, manifest match and final file check. [Arena and Orca handoffs](orchestration/agent-handoffs.md) |
| Verify the Toddle source handoff | The homework skill was saved and a focused one-learner check succeeded. Earlier two-learner dashboard checks covered only part of the workflow. | Verify the full two-learner collection and, separately, the user-started browser → Arena handoff. Record the sections checked, attachment or file/page references and any gaps. [Toddle intake](orchestration/agent-handoffs.md#toddle-source-intake) |
| Compare lead orchestrators | The dated prompt contains the inventory, scoring weights and requested outputs. | Run the same three tasks on the finalists and publish the supported ranking with evidence for each score. [Original comparison prompt](orchestration/model-comparison-prompt.txt) · [Evaluation brief](orchestration/model-evaluation.md) |
| Select specialist free models | Five phone pins are verified. The report distinguishes local attempts, published benchmark results and catalog-only candidates. | Compare the free routes on source extraction, explanation, HTML and review (and execute the matched live-testing protocol), then record the justified shortlist. [Model evidence](reports/november-2026-orchestration-and-models.md#openrouter-pins-and-test-outcomes) · [Prompt A](openrouter/prompt_a.md) · [Prompt B](openrouter/prompt_b.md) |
