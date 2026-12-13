#!/usr/bin/env bash
# Run one application inside the viewable container: real Chrome on a virtual
# display, served over noVNC, optionally tunnelled to a public https URL with
# the FOSS `cloudflared` so the captcha can be solved from a phone.
#
#   ./scripts/view.sh <url> --out out/acme [--no-tunnel] [-- extra run.py flags]
#
# Everything is local, free and open source. If cloudflared is missing, install
# it (`brew install cloudflared`) or pass --no-tunnel and use localhost:6080.
set -euo pipefail

cd "$(dirname "$0")/.."
IMAGE="${IMAGE:-apply-agent-view}"
PORT="${VIEW_PORT:-6080}"
TUNNEL=cloudflared

ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --no-tunnel) TUNNEL=none ;;
        --tunnel) TUNNEL="$2"; shift ;;
        --) shift; ARGS+=("$@"); break ;;
        *) ARGS+=("$1") ;;
    esac
    shift
done

URL="${ARGS[0]:-}"
if [ -z "$URL" ]; then
    echo "usage: $0 <application-url> --out out/<name> [--no-tunnel] [-- run.py flags]" >&2
    exit 2
fi
[ -f answers/profile.json ] || { echo "missing answers/profile.json (copy the template)" >&2; exit 2; }
command -v docker >/dev/null || { echo "docker is required" >&2; exit 2; }

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "building $IMAGE (one time, a few minutes) ..." >&2
    docker build -f docker/view.Dockerfile -t "$IMAGE" .
fi

# --headful is what makes the screen watchable; keep the window open so the
# human can review and press submit themselves after the agent has finished.
case " ${ARGS[*]} " in *" --headful "*) ;; *) ARGS+=(--headful) ;; esac
case " ${ARGS[*]} " in *" --keep-open "*) ;; *) ARGS+=(--keep-open 900) ;; esac

mkdir -p "$HOME/.apply-agent/chrome"
NAME="apply-view-$RANDOM"

docker run --rm -d --name "$NAME" \
    -p "127.0.0.1:$PORT:$PORT" \
    -e VIEW_PORT="$PORT" \
    -e INTERV_PORTS="$PORT-$PORT" \
    -v "$PWD/answers/profile.json:/app/answers/profile.json:ro" \
    -v "$PWD/out:/app/out" \
    -v "$HOME/.apply-agent/chrome:/app/.chrome" \
    -e OPENAI_API_KEY="${OPENAI_API_KEY:-}" \
    "$IMAGE" "${ARGS[@]}" --profile-dir /app/.chrome

cleanup() {
    [ -n "${TUNNEL_PID:-}" ] && kill "$TUNNEL_PID" 2>/dev/null || true
    docker rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

LOCAL="http://localhost:$PORT/vnc.html?autoconnect=1&resize=scale"
echo
echo "local view: $LOCAL"

if [ "$TUNNEL" = cloudflared ]; then
    if command -v cloudflared >/dev/null; then
        cloudflared tunnel --url "http://localhost:$PORT" >/tmp/apply-view-tunnel.log 2>&1 &
        TUNNEL_PID=$!
        for _ in $(seq 1 40); do
            PUBLIC=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' /tmp/apply-view-tunnel.log | head -1 || true)
            [ -n "${PUBLIC:-}" ] && break
            sleep 0.5
        done
        if [ -n "${PUBLIC:-}" ]; then
            echo "remote view: $PUBLIC/vnc.html?autoconnect=1&resize=scale"
            echo "share that link with yourself and solve any human check there."
        else
            echo "tunnel did not come up; see /tmp/apply-view-tunnel.log" >&2
        fi
    else
        echo "cloudflared not installed: brew install cloudflared (or use --no-tunnel)" >&2
    fi
fi

echo
echo "following the run log (Ctrl-C closes the container) ..."
docker logs -f "$NAME"
