#!/usr/bin/env bash
set -euo pipefail

# Ensure launchd has access to agy, python3, yt-dlp, git, ssh
export PATH="/Users/alan/.local/bin:/opt/homebrew/bin:/Users/alan/miniconda3/bin:/usr/local/bin:/usr/bin:/bin"
export TZ="Asia/Shanghai"
export HOME="/Users/alan"

REPO_DIR="/Users/alan/workspace/alan/aibrew"
TMP_JSON="$REPO_DIR/.tmp/fetched_sources.json"
PROMPT_FILE="$REPO_DIR/scripts/digest_prompt.md"
LOCK_DIR="/tmp/aibrew-digest.lock"
LOG_PREFIX="[aibrew-digest $(date '+%Y-%m-%d %H:%M:%S %Z')]"

log() {
  echo "[aibrew-digest $(date '+%Y-%m-%d %H:%M:%S %Z')] $*"
}

# Prevent overlapping runs
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [[ -f "$LOCK_DIR/pid" ]] && kill -0 "$(cat "$LOCK_DIR/pid")" 2>/dev/null; then
    log "Another run is already in progress (PID $(cat "$LOCK_DIR/pid")). Exiting."
    exit 0
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR"
fi
echo $$ > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

cd "$REPO_DIR"
log "Starting scheduled digest run in $REPO_DIR"

# Sync with remote before generating
if git remote get-url origin >/dev/null 2>&1; then
  log "Pulling latest main from origin..."
  git pull --rebase --autostash origin main || log "Warning: git pull failed; continuing with local tree"
fi

# Step 1: Fetch unprocessed sources deterministically
mkdir -p "$REPO_DIR/.tmp"
python3 "$REPO_DIR/scripts/fetch_sources.py" --output "$TMP_JSON"

TOTAL_ITEMS=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["total_new_items"])' "$TMP_JSON")
POST_FILE=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["post_file"])' "$TMP_JSON")

if [[ "$TOTAL_ITEMS" == "0" ]]; then
  log "No new items to process. Done."
  rm -f "$TMP_JSON"
  exit 0
fi

log "Fetched $TOTAL_ITEMS new items for $POST_FILE. Invoking agy..."

# Step 2: Run agy non-interactively to summarize and update the post
AGY_ARGS=(
  --dangerously-skip-permissions
  --disable-slash-commands
  --print-timeout 15m
)
if [[ -n "${AGY_MODEL:-}" ]]; then
  AGY_ARGS+=(--model "$AGY_MODEL")
fi

PROMPT_CONTENT="$(cat "$PROMPT_FILE")"
agy "${AGY_ARGS[@]}" -p "$PROMPT_CONTENT"

# Step 3: Validate YAML frontmatter and refresh exact item counts
python3 "$REPO_DIR/scripts/fetch_sources.py" --validate-post "$POST_FILE"
rm -f "$TMP_JSON"

# Step 4: Commit and push _posts/ (pushing to main triggers .github/workflows/pages.yml)
if [[ "${SKIP_GIT_PUSH:-0}" == "1" ]]; then
  log "SKIP_GIT_PUSH=1 set; skipping git commit and push."
  exit 0
fi

git add _posts/
if git diff --cached --quiet; then
  log "No staged changes in _posts/. Nothing to commit."
  exit 0
fi

git commit -m "Daily content update"
log "Pushing changes to origin/main..."
git push origin main
log "Digest published successfully."
