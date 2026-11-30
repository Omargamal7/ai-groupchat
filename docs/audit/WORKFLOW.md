# Audit continuation

- The original audit ran against d73029d8. Six slices finished; web, platform, tests-http and tests-unit need completion.
- Keep raw conversations, private journals, temporary scripts and credentials outside Git. The tracker contains sanitized task metadata only.
- Use backlog IDs, not shifting line numbers, to track work. Update backlog.json and run python3 docs/audit/render.py after each verified fix.
- Verify P0 findings locally using isolated fixtures and fake CLIs before changing code. Reproduce before patching, run a regression test afterward, then commit narrowly.
- The original workflow is retained as workflow.template.js with machine-specific paths replaced. It is an inert template, not an active Claude workflow. Set the two paths to the current checkout and a private scratch directory, and confirm the revision and scope before a future run.
- Avoid launching the original all-slice verification fan-out: it previously exhausted quota. Resume only specific missing slices or targeted high-priority claims, and reuse completed structured findings. Do not launch paid agents without a defined budget.
- Never touch the live server or real user data during tests. Use tests/fakes.py isolated_env and a temporary home. Preserve Python 3.9+ standard-library compatibility and kernel/provider separation.
