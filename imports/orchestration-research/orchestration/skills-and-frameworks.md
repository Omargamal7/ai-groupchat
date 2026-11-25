# Orchestrator skills and frameworks

| Component | Role and evidence |
|---|---|
| [ORCTL control-unit skill](../controllers/orctl/skills/control-unit/SKILL.md) | The prototype sends a Gemini first pass to an independent reviewer and permits one correction. Its [compact policy](../controllers/orctl/skills/control-unit/CORE.md) is injected into prompts. The research copy uses synthetic school-routing aliases. |
| [Arena controller](../controllers/arena/REPAIR_NOTES.md) | Binds the verdict to a SHA-256 manifest. Its November 2 worker used Flash Low. The default in the source is Flash High. |
| [Claude Code Arena](https://github.com/Jakeschincariol/arena-skill/tree/df07b8e518e10cdecd8cd7712d9958b6f396250e/skills/arena) | Upstream tournament skill for comparing competing answers. The local two-provider file trial used the separate Arena controller above. |
| [Agent Army](https://github.com/OneWave-AI/claude-skills/blob/b2267d9171af4f56848d82992381b20b89b44056/agent-army/SKILL.md) | Two-layer parallel delegation. A synced skill was located on pong. No trial score was established. |
| [AionUi](https://github.com/Omargamal7/AionUi) and [aionrs](https://github.com/iOfficeAI/aionrs) | The AionUi troubleshooting skill was present on pong. Team Mode and the Rust CLI are research candidates. The saved run does not rank them. |
| [Study workflow skill register](https://github.com/Omargamal7/Begoodboy/blob/131e0ec23fb3f65a8eb8c48a855739cba2916f2a/.claude/THIRD_PARTY_SKILLS.md) | Exact upstream commits and licences for the seven delegated study-page skills. The [pipeline](https://github.com/Omargamal7/Begoodboy/blob/131e0ec23fb3f65a8eb8c48a855739cba2916f2a/.claude/skills/study-page-pipeline/SKILL.md) assigns planning, testing, review and publication. |
| [AI Group Chat](https://github.com/Omargamal7/ai-groupchat/blob/96627c4d6c42495ed7f7cd1c4752063018fff961/README.md) | Its blind-test mode compares two model or effort settings in randomized order. A vote measures preference for that prompt. |

## What the historical runs establish

On October 29 the ORCTL database recorded a standalone Claude review probe returning REVISE in 10.85 seconds. Two ordinary Claude reviews timed out. The database also contained one approved Gemini-first job with Codex as reviewer.

On November 2 the separate Arena controller produced the exact requested JSON and Codex approved its manifest. The [saved verdict](../evidence/arena-2026-11-02/reviews/review-1.json) explains that the reviewer's shell check was blocked. It assessed the supplied file contents and the controller's deterministic check. A live three-provider run and a scored lead-model comparison remain open.
