# Device inventory — observed 2026-11-30

This is a sanitized snapshot, not an authentication database. Paths are
relative to each host's home. Recheck versions, installed executables and
actual health before using them. Never include keys, OAuth tokens, identity
claims, device IDs, IP addresses, auth file contents or private chat data.

## Hosts

- **Pong:** Nothing Phone 2, Android/Termux ARM64, rooted; existing glibc runner
  and Debian environment. Latest verified WebUI deployment; repo ~/ai-groupchat,
  loopback port 8765. New CLIs live under ~/.local/bin and isolated packages under
  ~/.local/share/aigc-cli-install. Preserve existing installed CLIs and configs.
- **Laptop:** MacBookAir6,2, x86-64 Manjaro/Linux, approximately 4 GB RAM.
  Earlier local checkout was older than pong with dirty imported submodules;
  inspect before updating. Native Linux supports more harnesses, but disk and RAM
  are constrained. Direct SSH from phone timed out during last migration attempt.

## CLI and protocol matrix

| Harness | Pong | Laptop (last observed) | Integration notes |
|---|---|---|---|
| Codex / codex-acp | 0.172.0 / 2.6.0 | Same versions | Native app-server handshake succeeded on both; ACP bridge failed on pong, succeeded on laptop |
| Claude Code / Claude Agent ACP | 2.1.307 actual launcher / 0.107.0 | 2.1.332 / 0.107.0 | ACP session and plan mode ACK both; avoid conflicting npm shims |
| Antigravity (agy) | 1.5.20 | 1.5.18 | Native ACP session works both |
| Gemini CLI | 0.68.0 | 0.68.0 | ACP session and plan ACK both |
| Goose | 1.59.0 | 1.57.0 | ACP session/chat mode ACK both; execution route not yet activated |
| OpenCode | 1.19.5 earlier audit | 2.3.0 | ACP catalog 380 on pong; live DeepSeek Flash and Nemotron Lightning free smoke passed; Gemma free timed out |
| Pi | 1.5.2 | Not confirmed on PATH | Pong RPC get_state succeeded; 366 discovered models, ten zero-price OpenRouter matches; own execution adapter pending |
| Kimi Code | 2.8.1 newly installed | 2.7.2 | Laptop ACP session/plan ACK succeeded; pong ACP handshake failed, managed login pending |
| Kilo Code | 7.8.40 ARM64 + glibc runner | 7.8.32 | Pong ACP catalog 400 models after install; laptop session/new previously timed out; auth not configured on pong |
| ORI | 0.17.1, repaired glibc launcher | 0.17.5-alpha | Phone auth resolution exit 0; laptop ORI/OpenCode free Nemotron smoke passed; phone ORI inference not verified |
| OpenRouter CLI | 1.0.2 package incompatible x86-64 binary, no working launcher | 1.0.2 | Use existing OpenCode/ORI routes on ARM64; do not claim native CLI installed |
| DeepSeek Harness (dsh) | 0.2.2-rc.5 installed | Present | Version/help works; full runtime/adapter not tested |
| Gemini API CLI | 0.5.0 verified ARM64 release digest | Present | Version works; key/config required; execution adapter pending |
| Kiro CLI | Not found | Not found | Inventory only |
| Hermes | Not confirmed installed | Wrapper only, executable not confirmed | Reference source available; no live runtime validated |
| AionUi | 2.2.2 installed | 2.2.2 installed | Reference Team MCP/ACP architecture; no active WebUI verified |
| OpenBot | Not verified | 0.77.0-1 desktop | Reference only; no integration validated |

## Authentication and routing

- Phone OpenCode already has OpenRouter and DeepSeek API provider entries.
  Pi has an existing OpenRouter API entry; ORI resolves a stored credential.
  Presence or resolution alone is not proof of quota or account equivalence.
- Phone Kimi managed OAuth needs supported device-code login:
  kimi login --region global (user completes provider authorization).
- Phone Kilo has no configured credentials; use its supported auth login
  workflow. Gemini API requires the user's supported key configuration.
- Cross-device credential reuse was not completed: SSH timed out and execution
  environment blocked attempted local API credential reuse. Existing auth was
  left unchanged. Do not bypass those controls or transfer secret material
  through the repo/chat. Use supported provider login/configuration instead.
- Laptop OpenCode provider entries were observed for openrouter, opencode,
  deepseek and anthropic. Kimi uses managed OAuth. ORI's precise account and
  quota were not independently established. Do not assume separate allowances.

## Live tests versus catalog results

DeepSeek Flash and Nemotron 3.5 Lightning Free returned exact short responses
on pong through OpenCode. ORI-wrapped Nemotron Free worked on laptop. The ten
OpenRouter free IDs matched the live public zero-price catalog and ACP advertised
choices when registered; only the mentioned models have successful live smoke
evidence. Catalogs change. All pricing and model checks must be revalidated
before inference. No blanket authorization to spend API/subscription quota or
activate all routes follows from this inventory.
