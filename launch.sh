#!/data/data/com.termux/files/usr/bin/bash
# AI Group Chat launcher for Termux.
# Starts the server if nothing answers on its port, waits until it is up, then opens the chat
# (with its access token) in the default browser.
#
#   launch.sh           start if needed, then open the chat   (Termux:Widget shortcut
#                       ~/.shortcuts/tasks/"AI Group Chat" runs this)
#   launch.sh --print   start if needed, then print the chat URL instead of opening it
#                       (the Android app runs this through Termux's RUN_COMMAND intent)
#
# It also brings Desktop Commander back: if its keep-alive loop (~/.termux/boot/10-dc-remote, started
# by Termux:Boot only at boot) isn't running because Termux was stopped, it starts that loop again.
#
# Optional overrides (used for testing): GC_PORT, AI_GROUPCHAT_HOME, GC_LOG, GC_NO_OPEN=1,
# GC_DC_LOOP (path of the Desktop Commander loop script; empty = don't touch it)

[ "$1" = "--print" ] && GC_NO_OPEN=1

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${AI_GROUPCHAT_HOME:-$HOME/.ai-groupchat}"
PORT="${GC_PORT:-8765}"
LOG="${GC_LOG:-$HOME/ai-groupchat.log}"
if [[ ! "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] || (( PORT > 65535 )); then
  echo "GC_PORT must be a port number from 1 to 65535." >&2
  exit 1
fi
BASE="http://127.0.0.1:$PORT"

probe() { curl -s -o /dev/null -m 3 "$BASE/"; }   # exit 0 = up, 7 = nothing listening

# Holding Termux's wake lock keeps its service running, so Android doesn't clear Termux
# (and the server with it) as an idle app.
termux-wake-lock 2>/dev/null

# Desktop Commander: restart its keep-alive loop if Termux was stopped since boot. The loop itself
# checks whether Desktop Commander is already running before starting it, so this never doubles it.
DC_LOOP="${GC_DC_LOOP-$HOME/.termux/boot/10-dc-remote}"
if [ -n "$DC_LOOP" ] && [ -f "$DC_LOOP" ] && ! pgrep -f "$DC_LOOP" >/dev/null 2>&1; then
  echo "$(date '+%F %T') launcher: Desktop Commander loop not running, starting it" >&2
  setsid nohup sh "$DC_LOOP" >/dev/null 2>&1 < /dev/null &
fi

# Serialize probe, startup and identity verification for this user's port.
umask 077
LOCK_DIR="$HOME/.ai-groupchat-launch"
mkdir -p -- "$LOCK_DIR" || exit 1
exec 9>"$LOCK_DIR/$PORT.lock" || exit 1
if ! flock -w 30 9; then
  echo "Could not acquire the AI Group Chat startup lock for port $PORT." >&2
  exit 1
fi

probe; rc=$?
if [ "$rc" -eq 7 ]; then
  echo "$(date '+%F %T') launcher: server down, starting it" >&2
  cd "$APP_DIR" || exit 1
  # Tighten existing logs before truncating them. New logs inherit the umask.
  if [ -e "$LOG" ]; then
    chmod 600 -- "$LOG" || exit 1
  fi
  AI_GROUPCHAT_HOME="$DATA_DIR" setsid nohup python3 groupchat.py --port "$PORT" --no-print-token \
    > "$LOG" 2>&1 < /dev/null 9>&- &
fi

up=0
for _ in $(seq 1 40); do probe && { up=1; break; }; sleep 0.25; done

if [ "$up" -ne 1 ]; then
  echo "AI Group Chat didn't start on port $PORT. See the private log at $LOG." >&2
  exit 1
fi

# Prove that the listener knows the private token before releasing it in a URL.
# Do not send the token in the proof request, and do not follow redirects.
URL="$(python3 - "$DATA_DIR/config.json" "$PORT" <<'PYPROOF'
import hashlib, hmac, http.client, json, secrets, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        token = json.load(f)["token"]
    port = int(sys.argv[2])
    nonce = secrets.token_hex(32)
    expected = hmac.new(token.encode(), ("AIGC-SERVER-v1:" + nonce).encode("ascii"),
                        hashlib.sha256).hexdigest()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/api/server-proof?nonce=" + nonce)
        response = conn.getresponse()
        proof = response.read(65).decode("ascii")
        if response.status != 200 or not hmac.compare_digest(proof, expected):
            raise ValueError("identity mismatch")
    finally:
        conn.close()
    print(f"http://127.0.0.1:{port}/?t={token}")
except Exception:
    print("Server identity could not be verified. Restart the trusted AI Group Chat server; no token was sent.", file=sys.stderr)
    sys.exit(1)
PYPROOF
)" || exit 1
exec 9>&-

if [ -n "$GC_NO_OPEN" ]; then
  echo "$URL"
else
  termux-open-url "$URL"
fi
