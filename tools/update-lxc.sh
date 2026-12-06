#!/usr/bin/env bash
# Update Downtify inside a Proxmox LXC container directly from a Git fork.
#
# First run (from inside the LXC console):
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/AdamT7/downtify/main/tools/update-lxc.sh)"
#
# Every subsequent run (symlink installed automatically):
#   update-downtify
#   update-downtify --force
#   update-downtify --branch feat/my-branch

set -Eeuo pipefail

REPO_URL="${DOWNTIFY_REPO_URL:-https://github.com/AdamT7/downtify.git}"
BRANCH="${DOWNTIFY_BRANCH:-main}"
SERVICE_NAME="${DOWNTIFY_SERVICE:-downtify}"
APP_DIR="${DOWNTIFY_APP_DIR:-}"
FORCE=0
SKIP_FRONTEND=0
SKIP_PYTHON=0

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info()  { printf "${BLUE}[downtify]${NC} %s\n" "$*"; }
ok()    { printf "${GREEN}[downtify]${NC} %s\n" "$*"; }
warn()  { printf "${YELLOW}[downtify]${NC} %s\n" "$*"; }
err()   { printf "${RED}[downtify]${NC} %s\n" "$*" >&2; }

usage() {
  cat <<'EOF'
Usage: update-downtify [options]

Options:
  -f, --force           Rebuild Python deps and frontend even if up to date
  -b, --branch NAME     Git branch to track (default: main)
  -r, --repo URL        Git repository URL (default: https://github.com/AdamT7/downtify.git)
  -d, --dir PATH        Override Downtify install directory (default: auto-detect)
  --skip-frontend       Skip npm install/build
  --skip-python         Skip Python dependency sync
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -f|--force) FORCE=1; shift ;;
    -b|--branch) BRANCH="${2:?missing branch}"; shift 2 ;;
    -r|--repo) REPO_URL="${2:?missing repo URL}"; shift 2 ;;
    -d|--dir) APP_DIR="${2:?missing directory}"; shift 2 ;;
    --skip-frontend) SKIP_FRONTEND=1; shift ;;
    --skip-python) SKIP_PYTHON=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) err "Unknown option: $1"; usage; exit 1 ;;
  esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  err "Please run as root inside the LXC container."
  exit 1
fi

# ── 1. Auto-detect systemd service layout ───────────────────────────────
UNIT_CONTENT=""
if command -v systemctl >/dev/null 2>&1 && systemctl cat "$SERVICE_NAME" >/dev/null 2>&1; then
  UNIT_CONTENT="$(systemctl cat "$SERVICE_NAME" 2>/dev/null || true)"
fi

extract_unit_field() {
  local key="$1"
  printf '%s\n' "$UNIT_CONTENT" | awk -F= -v k="$key" '
    $0 ~ "^[[:space:]]*" k "=" {
      sub("^[[:space:]]*" k "=", "", $0)
      val = $0
    }
    END { print val }
  ' | tr -d '"' | xargs
}

extract_unit_env() {
  local name="$1"
  printf '%s\n' "$UNIT_CONTENT" | grep -oE "${name}=[^[:space:]\"]+" | tail -n1 | cut -d= -f2- || true
}

if [[ -z "$APP_DIR" ]]; then
  APP_DIR="$(extract_unit_field WorkingDirectory)"
  APP_DIR="${APP_DIR:-/opt/downtify}"
fi

SERVICE_USER="$(extract_unit_field User)"
SERVICE_GROUP="$(extract_unit_field Group)"
EXEC_START="$(extract_unit_field ExecStart)"
WEB_GUI_LOCATION="$(extract_unit_env WEB_GUI_LOCATION)"
PORT="$(extract_unit_env DOWNTIFY_PORT)"

if [[ -z "$PORT" && -f "$APP_DIR/.env" ]]; then
  PORT="$(grep -E '^DOWNTIFY_PORT=' "$APP_DIR/.env" | tail -n1 | cut -d= -f2- | tr -d '"'\''' || true)"
fi
PORT="${PORT:-8000}"

if [[ ! -d "$APP_DIR" ]]; then
  err "Downtify directory not found: $APP_DIR (use --dir to specify it)."
  exit 1
fi

info "Install dir : $APP_DIR"
info "Repository  : $REPO_URL (branch: $BRANCH)"
info "Service     : $SERVICE_NAME (port: $PORT)"
[[ -n "$SERVICE_USER" ]] && info "Service user: $SERVICE_USER"

# ── 2. Ensure base OS packages (git, curl, ALSA players) ────────────────
MISSING_PKGS=()
command -v git    >/dev/null 2>&1 || MISSING_PKGS+=(git)
command -v curl   >/dev/null 2>&1 || MISSING_PKGS+=(curl)
command -v mpg123 >/dev/null 2>&1 || MISSING_PKGS+=(mpg123)
command -v aplay  >/dev/null 2>&1 || MISSING_PKGS+=(alsa-utils)

if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
  if command -v apt-get >/dev/null 2>&1; then
    info "Installing missing packages: ${MISSING_PKGS[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${MISSING_PKGS[@]}"
  else
    warn "Missing tools (${MISSING_PKGS[*]}) and apt-get not found; continuing."
  fi
fi

# ── 3. Prepare backup & rollback handler ────────────────────────────────
BACKUP_DIR="$(mktemp -d /tmp/downtify-backup.XXXXXX)"
HAD_GIT=0
PREV_COMMIT=""
ROLLED_BACK=0

cleanup_backup() {
  rm -rf "$BACKUP_DIR"
}

rollback() {
  if [[ "$ROLLED_BACK" -eq 1 ]]; then
    return
  fi
  ROLLED_BACK=1
  err "Update failed! Rolling back to previous working state..."
  if [[ "$HAD_GIT" -eq 1 && -n "$PREV_COMMIT" ]]; then
    git -C "$APP_DIR" reset --hard "$PREV_COMMIT" >/dev/null 2>&1 || true
  else
    if [[ -d "$BACKUP_DIR/downtify" ]]; then
      rm -rf "$APP_DIR/downtify"
      cp -a "$BACKUP_DIR/downtify" "$APP_DIR/downtify"
    fi
  fi
  if [[ -d "$BACKUP_DIR/dist" ]]; then
    rm -rf "$APP_DIR/frontend/dist"
    mkdir -p "$APP_DIR/frontend"
    cp -a "$BACKUP_DIR/dist" "$APP_DIR/frontend/dist"
  fi
  if [[ -n "$UNIT_CONTENT" ]]; then
    systemctl restart "$SERVICE_NAME" || true
  fi
  err "Rollback finished. Check errors above."
}

trap cleanup_backup EXIT

[[ -d "$APP_DIR/downtify" ]] && cp -a "$APP_DIR/downtify" "$BACKUP_DIR/downtify"
[[ -d "$APP_DIR/frontend/dist" ]] && cp -a "$APP_DIR/frontend/dist" "$BACKUP_DIR/dist"

# ── 4. Sync Git repository ──────────────────────────────────────────────
cd "$APP_DIR"
git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true

if [[ -d "$APP_DIR/.git" ]]; then
  HAD_GIT=1
  PREV_COMMIT="$(git rev-parse HEAD 2>/dev/null || true)"
  CUR_REMOTE="$(git remote get-url origin 2>/dev/null || true)"
  if [[ "$CUR_REMOTE" != "$REPO_URL" ]]; then
    info "Pointing origin remote to $REPO_URL"
    if [[ -n "$CUR_REMOTE" ]]; then
      git remote set-url origin "$REPO_URL"
    else
      git remote add origin "$REPO_URL"
    fi
  fi
else
  info "Converting tarball install into a Git checkout (preserving .venv, data, downloads)..."
  git init -b "$BRANCH" >/dev/null
  git remote add origin "$REPO_URL"
fi

info "Fetching origin/$BRANCH..."
git fetch --depth 50 origin "$BRANCH"
TARGET_COMMIT="$(git rev-parse "origin/$BRANCH")"

if [[ "$HAD_GIT" -eq 1 && "$PREV_COMMIT" == "$TARGET_COMMIT" && "$FORCE" -eq 0 ]]; then
  ok "Already up to date at ${TARGET_COMMIT:0:8}. Use --force to rebuild anyway."
  chmod +x "$APP_DIR/tools/update-lxc.sh" 2>/dev/null || true
  ln -sf "$APP_DIR/tools/update-lxc.sh" /usr/local/bin/update-downtify
  exit 0
fi

CHANGED_FILES=""
if [[ "$HAD_GIT" -eq 1 && -n "$PREV_COMMIT" ]]; then
  CHANGED_FILES="$(git diff --name-only "$PREV_COMMIT" "$TARGET_COMMIT" || true)"
fi

if [[ -n "$UNIT_CONTENT" ]]; then
  info "Stopping $SERVICE_NAME..."
  systemctl stop "$SERVICE_NAME"
fi

trap rollback ERR

info "Checking out ${TARGET_COMMIT:0:8}..."
git checkout -B "$BRANCH" "origin/$BRANCH" >/dev/null 2>&1 || git reset --hard "origin/$BRANCH"

# ── 5. Python dependencies ──────────────────────────────────────────────
NEED_PYTHON=0
if [[ "$SKIP_PYTHON" -eq 0 ]]; then
  if [[ "$FORCE" -eq 1 || "$HAD_GIT" -eq 0 ]]; then
    NEED_PYTHON=1
  elif printf '%s\n' "$CHANGED_FILES" | grep -qE '^(pyproject\.toml|uv\.lock|requirements\.txt)$'; then
    NEED_PYTHON=1
  fi
fi

if [[ "$NEED_PYTHON" -eq 1 ]]; then
  info "Updating Python dependencies..."
  if [[ "$EXEC_START" == *"uv"* ]] || { command -v uv >/dev/null 2>&1 && [[ -f "$APP_DIR/uv.lock" ]]; }; then
    uv sync --frozen --no-dev
  elif [[ -x "$APP_DIR/.venv/bin/pip" ]]; then
    "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
  elif [[ -x "$APP_DIR/venv/bin/pip" ]]; then
    "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
  else
    # Fallback: try pip matching ExecStart python binary
    PY_BIN="$(printf '%s\n' "$EXEC_START" | awk '{print $1}')"
    if [[ -n "$PY_BIN" && -x "$PY_BIN" ]]; then
      "$PY_BIN" -m pip install -q -r "$APP_DIR/requirements.txt"
    else
      warn "Could not find uv or venv pip; skipping Python deps."
    fi
  fi
else
  info "Python dependencies unchanged — skipping."
fi

# ── 6. Frontend build ───────────────────────────────────────────────────
NEED_FRONTEND_BUILD=0
NEED_NPM_INSTALL=0

if [[ "$SKIP_FRONTEND" -eq 0 ]]; then
  if [[ "$FORCE" -eq 1 || "$HAD_GIT" -eq 0 || ! -f "$APP_DIR/frontend/dist/index.html" ]]; then
    NEED_FRONTEND_BUILD=1
  elif printf '%s\n' "$CHANGED_FILES" | grep -q '^frontend/'; then
    NEED_FRONTEND_BUILD=1
  fi

  if [[ "$NEED_FRONTEND_BUILD" -eq 1 ]]; then
    if [[ ! -d "$APP_DIR/frontend/node_modules" || "$FORCE" -eq 1 || "$HAD_GIT" -eq 0 ]]; then
      NEED_NPM_INSTALL=1
    elif printf '%s\n' "$CHANGED_FILES" | grep -qE '^frontend/package(-lock)?\.json$'; then
      NEED_NPM_INSTALL=1
    fi
  fi
fi

if [[ "$NEED_FRONTEND_BUILD" -eq 1 ]]; then
  if ! command -v npm >/dev/null 2>&1; then
    err "npm is not installed in this LXC! Install Node.js 22+ first or run with --skip-frontend."
    exit 1
  fi
  export NODE_OPTIONS="${NODE_OPTIONS:---max-old-space-size=1536}"
  if [[ "$NEED_NPM_INSTALL" -eq 1 ]]; then
    info "Installing frontend packages (npm ci)..."
    npm --prefix "$APP_DIR/frontend" ci --no-audit --no-fund
  fi
  info "Building frontend SPA (npm run build)..."
  npm --prefix "$APP_DIR/frontend" run build

  # If systemd points WEB_GUI_LOCATION elsewhere, sync dist there too
  if [[ -n "$WEB_GUI_LOCATION" && "$WEB_GUI_LOCATION" != "$APP_DIR/frontend/dist" ]]; then
    info "Syncing frontend/dist -> $WEB_GUI_LOCATION"
    mkdir -p "$WEB_GUI_LOCATION"
    rm -rf "${WEB_GUI_LOCATION:?}/"*
    cp -a "$APP_DIR/frontend/dist/." "$WEB_GUI_LOCATION/"
  fi
else
  info "Frontend unchanged — skipping build."
fi

# ── 7. Permissions, ALSA group & CLI symlink ────────────────────────────
chmod +x "$APP_DIR/tools/update-lxc.sh"
ln -sf "$APP_DIR/tools/update-lxc.sh" /usr/local/bin/update-downtify

if [[ -n "$SERVICE_USER" && "$SERVICE_USER" != "root" ]]; then
  OWNER="${SERVICE_USER}:${SERVICE_GROUP:-$SERVICE_USER}"
  info "Fixing ownership ($OWNER)..."
  chown -R "$OWNER" "$APP_DIR/downtify" "$APP_DIR/frontend/dist" "$APP_DIR/tools" 2>/dev/null || true
  if [[ -d /dev/snd ]] && getent group audio >/dev/null 2>&1; then
    usermod -aG audio "$SERVICE_USER" 2>/dev/null || true
  fi
fi

# ── 8. Restart service & verify healthcheck ─────────────────────────────
if [[ -n "$UNIT_CONTENT" ]]; then
  info "Starting $SERVICE_NAME..."
  systemctl start "$SERVICE_NAME"

  info "Waiting for http://127.0.0.1:${PORT}/api/health ..."
  HEALTHY=0
  for _ in $(seq 1 30); do
    if ! systemctl is-active --quiet "$SERVICE_NAME"; then
      break
    fi
    if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
      HEALTHY=1
      break
    fi
    sleep 1
  done

  if [[ "$HEALTHY" -ne 1 ]]; then
    journalctl -u "$SERVICE_NAME" -n 25 --no-pager >&2 || true
    false
  fi
fi

trap - ERR

# ── 9. Summary ──────────────────────────────────────────────────────────
ok "Downtify updated successfully to ${TARGET_COMMIT:0:8}!"
if [[ "$HAD_GIT" -eq 1 && -n "$PREV_COMMIT" && "$PREV_COMMIT" != "$TARGET_COMMIT" ]]; then
  printf '\nRecent commits:\n'
  git --no-pager log --oneline "${PREV_COMMIT}..${TARGET_COMMIT}" | head -n 15
fi

if [[ -d /dev/snd ]]; then
  ok "ALSA /dev/snd detected (mpg123: $(command -v mpg123 || echo missing), aplay: $(command -v aplay || echo missing))."
else
  warn "/dev/snd not found in this LXC — local ALSA speakers require passing /dev/snd from Proxmox host."
fi
info "Next time just run: update-downtify"
