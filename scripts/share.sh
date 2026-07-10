#!/usr/bin/env bash
# Remote review access — expose the BUILT app (backend :8000, which already serves
# frontend/dist at / plus /api and /ws) through a free, stable Microsoft Dev Tunnels
# URL so an external reviewer can use the full app from anywhere on mobile data.
#
# The office LAN dev flow (scripts/run.sh, Vite :5173) is untouched. We tunnel :8000,
# never :5173 (the Vite 7 dev server has host-header/HMR constraints).
#
# Command syntax verified against the devtunnel CLI reference (Microsoft Learn, 2026-02):
#   https://learn.microsoft.com/azure/developer/dev-tunnels/cli-commands
#
# One-time host setup (free GitHub account):   devtunnel user login -g
#
# Usage:
#   ./scripts/share.sh              build-if-stale, verify backend, host the tunnel (Ctrl-C stops)
#   ./scripts/share.sh --no-build   skip the frontend rebuild
#   ./scripts/share.sh --status     report backend / dist / login / tunnel state, then exit
#   ./scripts/share.sh --quick      zero-account cloudflared fallback (URL rotates per run)
#   ./scripts/share.sh --recreate   delete + recreate the persistent tunnel (URL changes)
#
# The tunnel id is a memorable custom id (default "mcc-amplify"); Dev Tunnels does NOT
# put the id in the URL, but reusing the same persistent tunnel keeps the URL stable
# across restarts. Override the id with:  SHARE_TUNNEL_ID=your-unique-id ./scripts/share.sh

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
PORT=8000
ID_FILE="$ROOT/.devtunnel-id"
BUILD=1

c_red(){ printf '\033[31m%s\033[0m\n' "$*"; }
c_grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
c_ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }

backend_up(){
  curl -fsS --max-time 3 "http://localhost:$PORT/health"      >/dev/null 2>&1 ||
  curl -fsS --max-time 3 "http://localhost:$PORT/api/health"  >/dev/null 2>&1 ||
  curl -fsS --max-time 3 "http://localhost:$PORT/"            >/dev/null 2>&1
}

# true (exit 0) when any frontend source is newer than the built entrypoint, or dist is missing
dist_stale(){
  local dist="$ROOT/frontend/dist/index.html"
  [ -f "$dist" ] || return 0
  [ -n "$(find "$ROOT/frontend/src" "$ROOT/frontend/index.html" "$ROOT/frontend/package.json" \
            -newer "$dist" -print -quit 2>/dev/null)" ]
}

build_frontend(){
  c_ylw "Building frontend (dist stale or missing)…"
  ( cd "$ROOT/frontend" && npm run build ) || { c_red "npm run build failed."; exit 1; }
}

tunnel_id(){ echo "${SHARE_TUNNEL_ID:-$(cat "$ID_FILE" 2>/dev/null || echo mcc-amplify)}"; }

require_devtunnel(){
  command -v devtunnel >/dev/null 2>&1 || {
    c_red "devtunnel CLI not found. Install it, then: devtunnel user login -g"
    c_red "  https://learn.microsoft.com/azure/developer/dev-tunnels/get-started"
    exit 1; }
  # `devtunnel user show` exits 0 even when logged out, so parse its text.
  if devtunnel user show 2>&1 | grep -qiE 'not logged in|logged out|no user|anonymous'; then
    c_red "Not signed in to Dev Tunnels — creating a tunnel needs a (free) GitHub/Microsoft account."
    c_red "Run once, then rerun this script:"
    c_red "    devtunnel user login -g        # add -d for device-code login if no browser opens"
    exit 1
  fi
}

# Create the persistent tunnel + port + anonymous access if it doesn't exist yet.
ensure_tunnel(){
  local id="$1" out
  if devtunnel show "$id" >/dev/null 2>&1; then return 0; fi
  c_ylw "Creating persistent tunnel '$id' (first run)…"
  if ! out="$(devtunnel create "$id" -a --expiration 30d 2>&1)"; then
    printf '%s\n' "$out" >&2
    if printf '%s' "$out" | grep -qiE 'anonymous|unauthorized|not permitted|access scope|forbidden|login'; then
      c_red "Not signed in to Dev Tunnels — creation needs a (free) GitHub/Microsoft account."
      c_red "Run once, then rerun this script:   devtunnel user login -g"
    elif printf '%s' "$out" | grep -qiE 'already|exists|taken|conflict|in use'; then
      c_red "Tunnel id '$id' is taken. Rerun with a unique id:"
      c_red "    SHARE_TUNNEL_ID=your-unique-id ./scripts/share.sh"
    else
      c_red "Tunnel creation failed (see the service error above)."
    fi
    exit 1
  fi
  devtunnel set "$id" >/dev/null 2>&1 || true
  devtunnel port create -p "$PORT" --protocol http || { c_red "port create failed."; exit 1; }
  devtunnel access create "$id" --anonymous >/dev/null 2>&1 || true   # -a on create already grants this
  echo "$id" > "$ID_FILE"
  c_grn "Created tunnel '$id' (saved to .devtunnel-id)."
}

# ── arg parse ───────────────────────────────────────────────────────────────
MODE=host
for arg in "$@"; do
  case "$arg" in
    --no-build) BUILD=0 ;;
    --status)   MODE=status ;;
    --quick)    MODE=quick ;;
    --recreate) MODE=recreate ;;
    -h|--help)  sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) c_red "Unknown option: $arg (try --help)"; exit 1 ;;
  esac
done

case "$MODE" in
  status)
    echo "── share status ──"
    if backend_up; then c_grn "backend :$PORT      : up"; else c_red "backend :$PORT      : DOWN (start ./scripts/run.sh)"; fi
    if dist_stale; then c_ylw "frontend/dist     : STALE (will rebuild on host)"; else c_grn "frontend/dist     : fresh"; fi
    if command -v devtunnel >/dev/null 2>&1; then
      if devtunnel user show >/dev/null 2>&1; then c_grn "devtunnel login   : signed in"; else c_red "devtunnel login   : NOT signed in (devtunnel user login -g)"; fi
      id="$(tunnel_id)"
      echo "tunnel id         : $id"
      devtunnel show "$id" 2>/dev/null || c_ylw "tunnel            : not created yet (created on first host)"
    else
      c_red "devtunnel         : CLI not installed"
    fi
    ;;

  quick)
    command -v cloudflared >/dev/null 2>&1 || { c_red "cloudflared not installed (fallback mode). See https://developers.cloudflare.com/cloudflared/"; exit 1; }
    [ "$BUILD" -eq 1 ] && dist_stale && build_frontend
    backend_up || c_ylw "warning: backend not answering on :$PORT — start ./scripts/run.sh in another terminal."
    c_ylw "Quick tunnel (cloudflared) — URL rotates every run, no account. Ctrl-C stops."
    exec cloudflared tunnel --url "http://localhost:$PORT"
    ;;

  recreate)
    require_devtunnel
    id="$(tunnel_id)"
    c_ylw "Deleting tunnel '$id' (its URL will change on recreate)…"
    devtunnel delete "$id" >/dev/null 2>&1 || true
    rm -f "$ID_FILE"
    ensure_tunnel "$id"
    c_grn "Recreated. Run ./scripts/share.sh to host it."
    ;;

  host)
    require_devtunnel
    [ "$BUILD" -eq 1 ] && dist_stale && build_frontend
    backend_up || c_ylw "warning: backend not answering on :$PORT — start ./scripts/run.sh in another terminal."
    id="$(tunnel_id)"
    ensure_tunnel "$id"
    echo
    c_grn "Hosting the app on a public URL — copy the https://…devtunnels.ms URL printed below."
    c_ylw "Ctrl-C stops public access; the URL is preserved for next time. Share it only with the reviewer."
    echo
    exec devtunnel host "$id"
    ;;
esac
