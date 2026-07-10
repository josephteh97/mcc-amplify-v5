#!/usr/bin/env bash
# Remote review access — expose the BUILT app (backend :8000, which already serves
# frontend/dist at / plus /api and /ws) through a free Microsoft Dev Tunnels URL so
# an external reviewer can use the full app from anywhere on mobile data.
#
# The office LAN dev flow (scripts/run.sh, Vite :5173) is untouched. We tunnel :8000,
# never :5173. Command syntax per the devtunnel CLI reference (Microsoft Learn 2026-02):
#   https://learn.microsoft.com/azure/developer/dev-tunnels/cli-commands
#
# One-time host setup (free GitHub account):   devtunnel user login -g
#
# Usage:
#   ./scripts/share.sh              build-if-stale, verify backend, host the tunnel (Ctrl-C stops)
#   ./scripts/share.sh --no-build   skip the frontend rebuild
#   ./scripts/share.sh --status     report backend / dist / login / tunnel state, then exit
#   ./scripts/share.sh --quick      zero-account cloudflared fallback (rotating URL)
#   ./scripts/share.sh --recreate   drop the persistent tunnel and rebuild it next run
#
# Preference: a persistent tunnel gives a STABLE url reused across restarts. If that
# setup can't complete, the script falls back to a TEMPORARY tunnel that always works
# but whose url changes each run. Override the persistent id:
#   SHARE_TUNNEL_ID=your-unique-id ./scripts/share.sh

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
PORT=8000
ID_FILE="$ROOT/.devtunnel-id"
DEFAULT_TUNNEL_ID=mcc-amplify
BUILD=1

c_red(){ printf '\033[31m%s\033[0m\n' "$*"; }
c_grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
c_ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }

usage(){ cat <<'EOF'
share.sh — expose the built app (:8000) over a free Microsoft Dev Tunnels URL for
an off-LAN reviewer. The LAN dev flow (scripts/run.sh, Vite :5173) is unaffected.

Usage:
  ./scripts/share.sh              build-if-stale, verify backend, host the tunnel (Ctrl-C stops)
  ./scripts/share.sh --no-build   skip the frontend rebuild
  ./scripts/share.sh --status     report backend / dist / login / tunnel state, then exit
  ./scripts/share.sh --quick      zero-account cloudflared fallback (rotating URL)
  ./scripts/share.sh --recreate   drop the persistent tunnel and rebuild it next run

One-time setup:  devtunnel user login -g   (add -d if no browser opens)
Override the persistent tunnel id:  SHARE_TUNNEL_ID=your-unique-id ./scripts/share.sh
EOF
}

# `devtunnel user show` exits 0 even when signed out, so detect it by text.
devtunnel_signed_out(){ devtunnel user show 2>&1 | grep -qiE 'not logged in|logged out|no user|anonymous'; }

backend_up(){
  curl -fsS --max-time 3 "http://localhost:$PORT/health"     >/dev/null 2>&1 ||
  curl -fsS --max-time 3 "http://localhost:$PORT/api/health" >/dev/null 2>&1 ||
  curl -fsS --max-time 3 "http://localhost:$PORT/"           >/dev/null 2>&1
}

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

require_devtunnel(){
  command -v devtunnel >/dev/null 2>&1 || {
    c_red "devtunnel CLI not found. Install it, then: devtunnel user login -g"
    c_red "  https://learn.microsoft.com/azure/developer/dev-tunnels/get-started"; exit 1; }
  if devtunnel_signed_out; then
    c_red "Not signed in to Dev Tunnels — creating a tunnel needs a (free) GitHub/Microsoft account."
    c_red "Run once, then rerun:   devtunnel user login -g    (add -d if no browser opens)"; exit 1; fi
}

preflight(){
  [ "$BUILD" -eq 1 ] && dist_stale && build_frontend
  backend_up || c_ylw "warning: backend not answering on :$PORT — start ./scripts/run.sh in another terminal, or the URL will load nothing."
}

# Host the app. Prefer a persistent tunnel (stable url); fall back to a temporary
# tunnel (rotating url) that always works. Uses the canonical create -> port create
# (last-used) -> host flow — no `devtunnel set`, which breaks the last-used context.
host_tunnel(){
  local id out
  # 1) Reuse a stored, still-existing persistent tunnel.
  if [ -f "$ID_FILE" ]; then
    id="$(cat "$ID_FILE")"
    if devtunnel show "$id" >/dev/null 2>&1; then
      devtunnel port create -p "$PORT" --protocol http >/dev/null 2>&1 || true  # ensure port; ignore "exists"
      c_grn "Hosting persistent tunnel '$id' (stable URL). Ctrl-C stops public access."
      echo; exec devtunnel host "$id"
    fi
    c_ylw "Stored tunnel '$id' is gone from the service — recreating."
    rm -f "$ID_FILE"
  fi

  # 2) Create a fresh persistent tunnel for a stable URL (clear any orphan first).
  id="${SHARE_TUNNEL_ID:-$DEFAULT_TUNNEL_ID}"
  c_ylw "Setting up persistent tunnel '$id' (stable URL)…"
  devtunnel delete "$id" >/dev/null 2>&1 || true
  if out="$(devtunnel create "$id" -a --expiration 30d 2>&1)" \
     && devtunnel port create -p "$PORT" --protocol http >/dev/null 2>&1; then
    echo "$id" > "$ID_FILE"
    c_grn "Persistent tunnel ready — this URL stays the same next time. Ctrl-C stops."
    echo; exec devtunnel host   # host the last-used tunnel (the one just created)
  fi

  printf '%s\n' "$out" >&2
  if printf '%s' "$out" | grep -qiE 'anonymous|unauthorized|not permitted|access scope|login'; then
    c_red "Not signed in — run once:  devtunnel user login -g"; exit 1
  fi

  # 3) Bulletproof fallback: one-command temporary tunnel (url rotates per run).
  c_ylw "Persistent setup didn't complete — hosting a TEMPORARY tunnel instead (URL changes each run)."
  c_grn "Copy the https://…devtunnels.ms URL printed below. Ctrl-C stops."
  echo; exec devtunnel host -p "$PORT" --allow-anonymous
}

# ── arg parse ───────────────────────────────────────────────────────────────
MODE=host
for arg in "$@"; do
  case "$arg" in
    --no-build) BUILD=0 ;;
    --status)   MODE=status ;;
    --quick)    MODE=quick ;;
    --recreate) MODE=recreate ;;
    -h|--help)  usage; exit 0 ;;
    *) c_red "Unknown option: $arg (try --help)"; exit 1 ;;
  esac
done

case "$MODE" in
  status)
    echo "── share status ──"
    if backend_up; then c_grn "backend :$PORT   : up"; else c_red "backend :$PORT   : DOWN (start ./scripts/run.sh)"; fi
    if dist_stale; then c_ylw "frontend/dist  : STALE (rebuilds on host)"; else c_grn "frontend/dist  : fresh"; fi
    if command -v devtunnel >/dev/null 2>&1; then
      if devtunnel_signed_out; then
        c_red "devtunnel      : NOT signed in (devtunnel user login -g)"
      else
        c_grn "devtunnel      : signed in"
        if [ -f "$ID_FILE" ]; then
          id="$(cat "$ID_FILE")"; echo "stored tunnel  : $id"; devtunnel show "$id" 2>/dev/null || c_ylw "  (not on service — recreated on next host)"
        else
          echo "stored tunnel  : none yet (created on first host)"
        fi
      fi
    else
      c_red "devtunnel      : CLI not installed"
    fi
    ;;

  quick)
    command -v cloudflared >/dev/null 2>&1 || { c_red "cloudflared not installed (fallback mode). https://developers.cloudflare.com/cloudflared/"; exit 1; }
    preflight
    c_ylw "Quick tunnel (cloudflared) — URL rotates every run, no account. Ctrl-C stops."
    exec cloudflared tunnel --url "http://localhost:$PORT"
    ;;

  recreate)
    require_devtunnel
    id="${SHARE_TUNNEL_ID:-$(cat "$ID_FILE" 2>/dev/null || echo "$DEFAULT_TUNNEL_ID")}"
    c_ylw "Deleting persistent tunnel '$id'…"
    devtunnel delete "$id" >/dev/null 2>&1 || true
    rm -f "$ID_FILE"
    c_grn "Done. Run ./scripts/share.sh to create + host a fresh tunnel."
    ;;

  host)
    require_devtunnel
    preflight
    host_tunnel
    ;;
esac
