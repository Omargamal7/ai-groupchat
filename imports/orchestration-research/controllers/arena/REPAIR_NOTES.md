# Arena controller repair — 2 November 2026

Installed at `/data/data/com.termux/files/home/arena-plurilog/ctl.py`.
The existing task archive and Arena skill are preserved.

## Use

```sh
cd ~/arena-plurilog
python3 ctl.py selftest
python3 ctl.py run 'Research the requested topic and cite the evidence.'
python3 ctl.py run 'Create the requested files.' --mode execute
python3 ctl.py run 'Task' --reviewer claude
python3 ctl.py resume TASK_ID
```

The default reviewer is Codex. Research mode permits read-only investigation;
execute mode requests file creation in that task's workspace. Final files are
under `tasks/TASK_ID/final/artifacts/`; `final/result.md` holds the final answer.

Optional `--check 'shell command'` runs an explicit user-provided check in the
workspace. The controller never extracts and executes a check from model output.
No configured check means static review only, not a claim that code was tested.

## Budgets and recovery

- Default: four generation attempts per task, including all transport and JSON-format retries.
- Default: one 600-second deadline per invocation, including auth, quota checks,
  generation, review, and validation. Cleanup can take up to two additional seconds.
- `--timeout 180` is the default individual-command ceiling. A command also receives
  at most the remaining overall time.
- `--max-calls`, `--total-timeout`, `--transport-retries 0`, and `--format-retries 0`
  can make a trial stricter.
- Resume retains the lifetime call count and existing draft/review checkpoints.
  It starts a new wall-clock window of the originally configured duration. It does
  not grant new generation calls or change account/billing settings.
- Concurrent runs of the same task are rejected. Interrupted invocations record
  `interrupted`; unexpected termination can leave a stale phase, but the OS lock
  releases and resume can use completed checkpoints.
- Older tasks without `config.json` remain readable but cannot be resumed by this version.

## What approval covers

Each revision has a frozen artifact copy and a manifest containing the task,
criteria, draft, file hashes, and configured validation result. The reviewer must
return a complete, strictly checked verdict. Codex also receives a JSON Schema.
An approval is rejected when deterministic validation failed, or when the draft,
workspace, or snapshot no longer matches the reviewed revision.

Review packets include artifact contents. Files are limited to 50 / 512 KiB per
task; symlinks and special files are rejected. Binary files receive hash/metadata
coverage, not an implied visual review. Reviewer working directories are empty
to avoid loading configuration generated with an artifact. Codex retains its
read-only tool access; this is not isolation from all other readable host files.

## Authentication and quota

The controller checks the selected reviewer's active subscription login and
rejects known API-key/provider environment overrides. Claude review disables
settings discovery, tools, and auto-discovered MCP servers. It does not use
`--bare`, which would omit subscription login.

The `agy` quota query uses the same bounded process-group runner as generation.
It accepts explicit Flash rows or a generic shared Gemini pool; unrelated Argon
rows alone do not determine Flash availability. An unknown report format blocks
the run. `--skip-quota-check` remains an explicit override, not a billing guarantee.

These checks do not inspect or change overage, auto-reload, or vendor-side billing
settings, and do not establish all behavior of the third-party `agy` service.

## Observability

`log.txt` contains JSON records with elapsed time, first output, stdout/stderr byte
counts, and outcome. First output includes CLI startup text; it is not necessarily
the first model token. Captured stdout/stderr is bounded at 2 MiB. The controller
does not impose a general memory limit on the underlying CLI process.

## Validation

The offline regression suite uses fake CLI executables and makes no real model
requests. It covers invalid verdicts, file changes, a correction cycle, call and
time limits, pipe-holding descendants, output limits, both reviewer adapters,
credential overrides, interruption, and resume.

All 19 offline tests passed locally and on Termux (phone suite: 4.489 seconds).

Live phone acceptance passed on 2 November 2026:

- Task: `20261102-155252-08389d1d`.
- Gemini `gemini-3.8-flash-low` created `answer.json` containing exactly
  `{"sum":42,"status":"ok"}`.
- The explicit deterministic file-content check passed.
- Codex approved the matching file manifest on the first review.
- Two generation calls, no correction or retry; total process runtime 77.78 seconds.
- Recorded steps: Codex auth 0.214s; quota lookup 8.694s; Gemini work 31.469s;
  deterministic check 0.073s; Codex review 37.114s.
- Trial limits: four maximum generation calls, 360 seconds overall, 150 seconds per
  command; transport and output-format retries disabled.

This is one successful workload, not a general latency benchmark. The Claude
adapter passed offline tests; its live model generation was not part of this trial.

Installed CLI versions observed during repair: agy 1.3.0, Codex 0.164.0,
Claude Code 2.1.307. The pre-repair files are backed up at
`~/arena-plurilog/backups/pre-v02-20261102T135206Z/`.

Relevant official documentation checked during review:

- https://learn.chatgpt.com/docs/non-interactive-mode
- https://code.claude.com/docs/en/headless
- https://code.claude.com/docs/en/authentication

## Current scope

Gemini-first drafting/research/execution and Codex-or-Claude review are implemented.
Reviewer choice is still explicit, not intelligent routing. Cross-task memory,
the mobile entry point, and the user-started ChatGPT/Toddle bridge remain later work.
