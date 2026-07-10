#!/usr/bin/env bash
# Remote review access — expose the BUILT app (backend :8000, which already serves
# frontend/dist + /api + /ws) through a free Microsoft Dev Tunnels URL so an
# external reviewer can use the full app from anywhere on mobile data. LAN dev
# (scripts/run.sh, Vite :5173) is untouched; we tunnel :8000, never :5173.
# devtunnel CLI ref: https://learn.microsoft.com/azure/developer/dev-tunnels/cli-commands
#
# One-time host setup (free GitHub account):   devtunnel user login -g
#
# Default hosts the PERSISTENT tunnel — its URL stays the SAME across runs, reboots,
# and re-hosts (a reusable link the supervisor can bookmark). Falls back to a
# temporary tunnel automatically if the persistent setup can't complete.
# Use --temp to force a throwaway rotating URL instead.
#
# Usage:
#   ./scripts/share.sh             host the persistent tunnel (STABLE url) — default
#   ./scripts/share.sh --temp      host a temporary tunnel (rotating URL)
#   ./scripts/share.sh --no-build  skip the frontend rebuild
#   ./scripts/share.sh --status    report backend / dist / login / tunnel state, then exit
#   ./scripts/share.sh --quick     zero-account cloudflared fallback (rotating URL)
#   ./scripts/share.sh --recreate  delete the persistent tunnel + its saved id
# Override the persistent id:  SHARE_TUNNEL_ID=your-id ./scripts/share.sh

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
PORT=8000
ID_FILE="$ROOT/.devtunnel-id"
DEFAULT_TUNNEL_ID=mcc-amplify
BUILD=1
STABLE=1   # default: reuse the persistent tunnel for a STABLE url (--temp opts out)

c_red(){ printf '\033[31m%s\033[0m\n' "$*"; }
c_grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
c_ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }

usage(){ cat <<'EOF'
share.sh — expose the built app (:8000) over a free Microsoft Dev Tunnels URL for
an off-LAN reviewer. The LAN dev flow (scripts/run.sh, Vite :5173) is unaffected.

Usage:
  ./scripts/share.sh             host the persistent tunnel (STABLE url) — default
  ./scripts/share.sh --temp      host a temporary tunnel (rotating URL)
  ./scripts/share.sh --no-build  skip the frontend rebuild
  ./scripts/share.sh --status    report backend / dist / login / tunnel state, then exit
  ./scripts/share.sh --quick     zero-account cloudflared fallback (rotating URL)
  ./scripts/share.sh --recreate  delete the persistent tunnel + its saved id

One-time setup:  devtunnel user login -g   (add -d if no browser opens)
Override the persistent tunnel id:  SHARE_TUNNEL_ID=your-id ./scripts/share.sh
EOF
}

# Guard every devtunnel MANAGEMENT call against hangs: they can block on a hidden
# confirmation / license prompt or a slow network. `</dev/null` denies any prompt
# its stdin; `timeout` caps the wait. `devtunnel host` is intentionally NOT wrapped
# (it runs until Ctrl-C).
dt(){ timeout "$1" devtunnel "${@:2}" </dev/null; }

# `devtunnel user show` exits 0 even when signed out, so detect it by text.
devtunnel_signed_out(){ dt 15 user show 2>&1 | grep -qiE 'not logged in|logged out|no user|anonymous'; }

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

# Bulletproof: one command creates + hosts a temporary tunnel. URL rotates per run.
host_temp(){
  c_ylw "Hosting a TEMPORARY tunnel on :$PORT — the URL changes each run (re-send it each session)."
  c_grn "Copy the https://…devtunnels.ms URL printed below. Ctrl-C stops public access."
  echo; exec devtunnel host -p "$PORT" --allow-anonymous
}

# Try a persistent tunnel for a STABLE url. exec-hosts on success; returns non-zero
# to let the caller fall back to a temporary tunnel. All management calls are
# hang-guarded via dt(). Canonical create -> port create -> host flow, id explicit.
host_stable(){
  local id out
  # 1) Reuse a stored, still-existing persistent tunnel.
  if [ -f "$ID_FILE" ]; then
    id="$(cat "$ID_FILE")"
    if dt 15 show "$id" >/dev/null 2>&1; then
      dt 20 port create "$id" -p "$PORT" --protocol http >/dev/null 2>&1 || true  # ensure port; ignore "exists"
      c_grn "Hosting persistent tunnel '$id' (stable URL). Ctrl-C stops public access."
      echo; exec devtunnel host "$id"
    fi
    c_ylw "Stored tunnel '$id' is gone from the service — recreating."
    rm -f "$ID_FILE"
  fi

  # 2) Create a fresh persistent tunnel (clear any orphan first).
  id="${SHARE_TUNNEL_ID:-$DEFAULT_TUNNEL_ID}"
  c_ylw "Setting up persistent tunnel '$id' (stable URL)…"
  dt 20 delete "$id" >/dev/null 2>&1 || true
  if out="$(dt 30 create "$id" -a --expiration 30d 2>&1)" \
     && dt 20 port create "$id" -p "$PORT" --protocol http >/dev/null 2>&1; then
    echo "$id" > "$ID_FILE"
    c_grn "Persistent tunnel ready — this URL stays the same next time. Ctrl-C stops."
    echo; exec devtunnel host "$id"
  fi

  printf '%s\n' "$out" >&2
  if printf '%s' "$out" | grep -qiE 'anonymous|unauthorized|not permitted|access scope|login'; then
    c_red "Not signed in — run once:  devtunnel user login -g"; exit 1
  fi
  c_ylw "Persistent setup didn't complete — falling back to a temporary tunnel."
  return 1
}

# ── arg parse ───────────────────────────────────────────────────────────────
MODE=host
for arg in "$@"; do
  case "$arg" in
    --stable)   STABLE=1 ;;  # back-compat alias — stable is the default now (no-op)
    --temp)     STABLE=0 ;;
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
          id="$(cat "$ID_FILE")"
          show="$(dt 15 show "$id" 2>/dev/null)"
          if [ -n "$show" ]; then
            url="$(printf '%s' "$show" | grep -oiE 'https://[a-z0-9.-]+\.devtunnels\.ms' | head -1)"
            echo "stored tunnel  : $id (the default STABLE url)"
            [ -n "$url" ] && c_grn "public URL     : $url   ← same every run; give the reviewer this"
            printf '%s\n' "$show"
          else
            echo "stored tunnel  : $id"
            c_ylw "  (not on service — recreated on next host, which mints a NEW url)"
          fi
        else
          echo "stored tunnel  : none (created on the first ./scripts/share.sh run)"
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
    dt 20 delete "$id" >/dev/null 2>&1 || true
    rm -f "$ID_FILE"
    c_grn "Done. Run ./scripts/share.sh to create + host a fresh persistent tunnel."
    ;;

  host)
    require_devtunnel
    preflight
    if [ "$STABLE" = 1 ]; then
      host_stable || host_temp
    else
      host_temp
    fi
    ;;
esac
