#!/bin/bash
# Pull latest code and rebuild the bot container, writing result to a JSON file
set -e

# Ensure Docker Desktop binaries are on PATH (script may run from a file
# watcher that doesn't inherit the user's shell profile).
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RESULT_FILE="$PROJECT_DIR/data/deploy.result"
TRIGGER_FILE="$PROJECT_DIR/data/deploy.trigger"
WEBHOOK_URL="http://localhost:8081/webhook/deploy-result"

notify_webhook() {
    local status="$1"
    local message="$2"
    local timestamp
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

    if [ ! -f "$TRIGGER_FILE" ]; then
        echo "$(date) - no trigger file, skipping notify"
        return
    fi

    local user_id
    user_id="$(python3 -c "import json,sys
try:
    d = json.load(open('$TRIGGER_FILE'))
    print(d.get('user_id', ''))
except Exception:
    print('')" 2>/dev/null)" || user_id=""

    if [ -z "$user_id" ]; then
        echo "$(date) - no user_id in trigger, skipping notify"
        return
    fi

    if [ -z "${WEBHOOK_SECRET:-}" ] && [ -f "$PROJECT_DIR/.env" ]; then
        WEBHOOK_SECRET="$(grep -E '^WEBHOOK_SECRET=' "$PROJECT_DIR/.env" | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
    fi

    if [ -z "${WEBHOOK_SECRET:-}" ]; then
        echo "$(date) - WEBHOOK_SECRET not set, skipping notify"
        return
    fi

    local payload
    payload="$(python3 -c "import json,sys
print(json.dumps({
    'user_id': sys.argv[1],
    'status': sys.argv[2],
    'message': sys.argv[3],
    'timestamp': sys.argv[4],
}))" "$user_id" "$status" "$message" "$timestamp")"

    # Retry: docker compose up --build briefly takes the bot offline while
    # the new container binds port 8081. Up to ~30s of retries.
    local curl_exit=0
    local attempt=0
    while [ "$attempt" -lt 15 ]; do
        curl_exit=0
        curl -sS --max-time 5 -X POST \
            -H "Content-Type: application/json" \
            -H "Authorization: Bearer $WEBHOOK_SECRET" \
            -d "$payload" \
            "$WEBHOOK_URL" >/dev/null || curl_exit=$?
        if [ "$curl_exit" -eq 0 ]; then
            break
        fi
        attempt=$((attempt + 1))
        sleep 2
    done
    echo "$(date) - webhook notify exit=$curl_exit attempts=$((attempt + 1))"
}

cleanup() {
    rm -f "$TRIGGER_FILE"
}

write_result() {
    local status="$1"
    local message="$2"
    local timestamp
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    python3 -c "
import json, sys
with open('$RESULT_FILE', 'w') as f:
    json.dump({'status': sys.argv[1], 'message': sys.argv[2], 'timestamp': sys.argv[3]}, f, indent=2)
" "$status" "$message" "$timestamp"
}

echo "$(date) - Starting deploy..."

# Pull latest changes
cd "$PROJECT_DIR"
GIT_OUTPUT=$(git pull --ff-only 2>&1) || {
    echo "$(date) - git pull failed: $GIT_OUTPUT"
    write_result "failure" "git pull failed: $GIT_OUTPUT"
    notify_webhook "failure" "git pull failed: $GIT_OUTPUT"
    cleanup
    exit 1
}
echo "$(date) - git pull: $GIT_OUTPUT"

# Docker caches the dependency install, so without this a deploy keeps the old
# claude-agent-sdk (and its bundled CLI, which maps opus/sonnet/haiku to actual
# models). If PyPI is unreachable, reuse the last version so the cache still hits.
SDK_VERSION_FILE="$PROJECT_DIR/data/sdk_latest_version"
SDK_LATEST="$(curl -fsS --max-time 15 https://pypi.org/pypi/claude-agent-sdk/json \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])")" || SDK_LATEST=""
if [ -n "$SDK_LATEST" ]; then
    echo "$SDK_LATEST" > "$SDK_VERSION_FILE"
elif [ -f "$SDK_VERSION_FILE" ]; then
    SDK_LATEST="$(cat "$SDK_VERSION_FILE")"
fi
export CLAUDE_AGENT_SDK_LATEST="$SDK_LATEST"
echo "$(date) - claude-agent-sdk latest: ${SDK_LATEST:-unknown}"

# Rebuild only the bot container — other services (auth-proxy, memory)
# don't change with bot code and rebuilding them adds several minutes
# (memory redownloads PyTorch) which was causing deploy trigger timeouts.
# --no-deps keeps compose from rebuilding or restarting those dependencies.
DOCKER_OUTPUT=$(docker compose up -d --build --no-deps claudebot 2>&1) || {
    echo "$(date) - docker compose failed: $DOCKER_OUTPUT"
    write_result "failure" "docker compose failed: $DOCKER_OUTPUT"
    notify_webhook "failure" "docker compose failed: $DOCKER_OUTPUT"
    cleanup
    exit 1
}
echo "$(date) - docker compose: done"

write_result "success" "$GIT_OUTPUT"
notify_webhook "success" "$GIT_OUTPUT"
cleanup

echo "$(date) - Deploy completed successfully"
