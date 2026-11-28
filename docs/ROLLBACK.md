# Rollback Guide — AI Group Chat v1.8

AI Group Chat v1.8 gates orchestration and independent verification behind a runtime feature flag so you can disable v1.8 verification immediately without losing normal group chat functionality, or roll back the repository cleanly.

## 1. Runtime Rollback (Zero Code Changes)

Disabling orchestration causes `POST /api/verify` to return HTTP `503` (`{"error": "orchestration disabled"}`), while all existing chat features (`/api/send`, `/api/discuss`, `/api/summary`, `/api/retry`, `/api/compare`, `/api/state`, uploads, search, exports, and Android integration) continue operating normally.

### Option A: Environment Variable Override (Immediate, Highest Precedence)

Set `AIGC_ORCHESTRATION=0` (accepted falsy values, case-insensitive: `0`, `false`, `off`, `no`) before launching the server:

```bash
AIGC_ORCHESTRATION=0 python3 ~/ai-groupchat/groupchat.py
```

Or with `launch.sh`:

```bash
AIGC_ORCHESTRATION=0 bash ~/ai-groupchat/launch.sh
```

Remove `AIGC_ORCHESTRATION` (or set `AIGC_ORCHESTRATION=1`) to re-enable.

### Option B: Persistent Config Flag (`config.json`)

Set `"orchestration_enabled": false` in `~/.ai-groupchat/config.json` (or toggle **Enable independent verification & orchestration** off in **Settings**):

```json
{
  "orchestration_enabled": false,
  "verify_policy": "auto"
}
```

Note: `AIGC_ORCHESTRATION` in the environment overrides `config.json`.

### Verifying Runtime Rollback

1. `GET /api/config` (with `X-Token`) reports `"orchestration_enabled": false`.
2. `POST /api/verify` (with `X-Token`) returns HTTP `503` with `{"error": "orchestration disabled"}`.
3. `POST /api/send` and `GET /api/state` return HTTP `200` and normal AI replies continue working.

## 2. Git Rollback (Code Revert)

If you need to revert the codebase itself to v1.7.0 (`main` or `foundation-v1.8`):

1. Stop the running server cleanly (e.g. `Ctrl+C` or kill the `groupchat.py` process).
2. Switch back to the pre-v1.8 branch:
   ```bash
   cd ~/ai-groupchat
   git checkout main
   ```
   *(Or `git checkout foundation-v1.8` if reverting to the v1.8 foundation commit.)*
3. Restart via `bash ~/ai-groupchat/launch.sh` or `python3 ~/ai-groupchat/groupchat.py`.

Your existing chat threads (`~/.ai-groupchat/chats/`), uploads, memory, and `config.json` remain compatible with v1.7.0 (unknown config keys are safely ignored by v1.7.0).
