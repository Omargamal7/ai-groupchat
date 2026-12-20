# The Room

One pinned direct-chat thread (`config.json` → `room_chat`) shared by this app's participants and by AIs outside it.

```
you ── speech ──> agy /voice live (agent: room-voice) ─┐
Claude Code / Codex / agy in another terminal ─────────┼─> aigc-room ──HTTP, loopback──> aigc/chat/room.py ──> GPT / Gemini / Claude / seats
Duet, Dot, ChatGPT, claude.ai via Desktop Commander ───┘                                        │
                                                                                                └─> the Room thread (the log)
```

## Pieces

| File | Job |
|---|---|
| `aigc/chat/room.py` | Guests, targets, `log`, `ask`, `answer`, `view`, `stop` |
| `room/aigc_room.py` | The `aigc-room` command (stdlib). Finds the server through `server.json`, checks it with `/api/server-proof` before sending the token |
| `room/agents/agy/room-voice/agent.md` | The voice assistant's instructions |
| `room/skills/aigc-room/SKILL.md` | How any AI should use the Room; `aigc-room guide` prints the same text |
| `room/install.sh` | Wrapper in `~/.local/bin`, agy agent, skill links |

## Endpoints

All need the token. The POST ones are local-only, like the app's other writes.

| Endpoint | Does |
|---|---|
| `GET /api/room?since=&last=` | Read. Never creates the Room |
| `POST /api/room/log` `{from, text}` | Add a guest message. No model call |
| `POST /api/room/ask` `{from, to, text}` | Start a turn for the named participants; returns `seq`. `409` with `busy: true` while another turn runs |
| `GET /api/room/answer?seq=` | Replies to that request, and `done` |
| `POST /api/room/open`, `/api/room/stop` | Show the Room; stop a reply running in it |

## Rules worth keeping

- **`ask` names its targets explicitly** (`start_turn(targets=…)`). `@mentions` inside the text never add anyone, so a
  relayed sentence can't spend another AI's quota.
- **A relayed request is a user message with `meta.via`.** The AI that gets it is told who passed it on and that the
  wording may come from speech. Guest messages are history, which every prompt already treats as untrusted data.
- **Guests can't use the user's name** or an app label.
- **One job at a time**, as everywhere else in the app. `aigc-room ask` waits its turn. CLIs started by the app get
  `AIGC_IN_TURN=1`, and `ask` refuses there because it would wait for its own turn to end.
- **`ask` opens the Room**, so the page shows what is running. `/api/send` carries the thread the page was showing and
  is refused if the Room was opened in between.
- **agy starts in Default mode, not Auto.** Auto runs commands in a sandbox without network, which can't reach the app.
  Settings are passed per session with `--settings`; `~/.gemini/antigravity-cli/settings.json` isn't touched.

## Checked, and not yet checked

Checked: the isolated suite (`tests/test_room.py`, fake CLIs); the page in Chrome at desktop and phone size; agy 1.6.1
loads the agent and accepts the exact `--agent`/`--settings` command.

Not yet checked, because they need a signed-in agy with a microphone: a live call, whether the permission rule
suppresses every prompt during it, Egyptian Arabic recognition, and live voice on Termux. Google's docs list no
supported languages and say voice mode might not be available on every account yet.
