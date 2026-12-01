#!/usr/bin/env bash
# GuardRails one-command installer and maintenance CLI.
#
#   sudo ./install.sh install
#   sudo make install
#
# Supported hosts: Ubuntu 22.04+ and Debian 12+ on x86_64, with systemd.
set -Eeuo pipefail
IFS=$'\n\t'

APP_USER="guardrails"
APP_HOME="/opt/guardrails"
ENV_FILE="$APP_HOME/.env"
VENV="$APP_HOME/.venv"
REPO_URL="${GUARDRAILS_REPO:-https://github.com/jobmwitah/GuardRails.git}"
BRANCH="${GUARDRAILS_BRANCH:-main}"
WINE_PREFIX="/opt/wine-staging"
WINE_VERSION="${WINE_VERSION:-11.22}"
MT5_SETUP_URL="https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
DB_DEFAULT="$APP_HOME/bot_data.db"

COMMAND="install"
PROFILE="full"
NO_WINE=0
NO_CTRADER=0
MOBILE_MODE="auto"       # auto | 1 | 0
CLOUDFLARE_MODE="auto"   # auto | 0
NONINTERACTIVE=0
SKIP_PACKAGES=0
RECONFIGURE=0
ASSUME_YES=0
DRY_RUN=0
FORCE=0
NO_SWAP=0
PURGE=0
PURGE_WINE=0
WITH_ENV=0
ARGS=()
ORIGINAL_ARGS=("$@")
SELF="${BASH_SOURCE[0]}"

if [[ "$SELF" != /* ]]; then
    SELF="$(cd "$(dirname "$SELF")" >/dev/null 2>&1 && pwd)/$(basename "$SELF")"
fi

if [[ -t 1 ]]; then
    C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'
    C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'
else
    C_RESET=""; C_BOLD=""; C_GREEN=""; C_YELLOW=""; C_RED=""
fi

log()  { printf '%s[guardrails]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[guardrails]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()  { printf '%s[guardrails] ERROR:%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }
section() { printf '\n%s== %s ==%s\n' "$C_BOLD" "$*" "$C_RESET"; }

on_error() {
    local rc=$?
    printf '\n%s[guardrails] FAILED at line %s (exit %s): %s%s\n' \
        "$C_RED" "${BASH_LINENO[0]:-?}" "$rc" "${BASH_COMMAND:-?}" "$C_RESET" >&2
    exit "$rc"
}
trap on_error ERR

usage() {
    cat <<'EOF'
GuardRails installer

Usage:
  sudo ./install.sh [command] [options]

Commands:
  install         Install or re-run setup (default)
  update          Pull code, update dependencies, rebuild PWA, restart services
  configure       Change .env values and restart the backend
  doctor          Read-only health checks
  status          Show service and MT5 instance status
  logs [unit]     Follow journal logs (all GuardRails units by default)
  restart         Restart the backend and cTrader connector
  backup [dir]    Back up SQLite, .env, and connector state
  restore FILE    Restore a backup (backend stopped first)
  mobile          Build the PWA from mobile/
  mt5-template    Build/replace the pristine MT5 template
  wine            Build Wine Staging into /opt/wine-staging
  uninstall       Remove systemd units (keep data unless --purge)
  help            Show this help

Options:
  --profile full|backend|ctrader   Component profile (default: full)
  --no-wine                        Skip the MT5/Wine stack
  --no-ctrader                     Skip the cTrader connector
  --with-mobile                    Install Node 22 if needed and build the PWA
  --no-mobile                      Do not build the PWA
  --no-cloudflared                 Do not offer Cloudflare Tunnel setup
  --non-interactive                Never prompt; read secrets from the environment
  --reconfigure                    Prompt again for values already in .env
  --skip-packages                  Skip apt package installation
  --no-swap                        Do not create /swapfile2 on small hosts
  --yes                            Assume yes for restore/uninstall prompts
  --force                          Rebuild Wine/MT5 template when requested
  --purge                          With uninstall: delete /opt/guardrails
  --purge-wine                     With uninstall: delete /opt/wine-staging
  --with-env                       With restore: also restore .env
  --dry-run                        Print the install plan and change nothing
  --branch NAME                    Git branch to install (default: main)
  --repo URL                       Git repository to clone
  --wine-version VERSION           Wine Staging version (default: 11.22)
  -h, --help                       Show this help

Non-interactive environment variables:
  DISCORD_TOKEN OWNER_DISCORD_ID ALERT_CHANNEL_ID GUILD_ID
  PUBLIC_BASE_URL CTRADER_CLIENT_ID CTRADER_CLIENT_SECRET
  CLOUDFLARE_TUNNEL_TOKEN
EOF
}

require_root() {
    if [[ "${EUID}" -eq 0 ]]; then
        return
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
        warn "dry run requested without root; prefixing commands with sudo is not simulated"
        return
    fi
    [[ -f "$SELF" ]] || die "not running from a file; run: sudo bash $0 $*"
    if command -v sudo >/dev/null 2>&1; then
        log "elevating with sudo"
        exec sudo -E bash "$SELF" "${ORIGINAL_ARGS[@]}"
    fi
    die "run this command as root (sudo $SELF $*)"
}

detect_os() {
    OS_ID=""; OS_LIKE=""; OS_NAME="unknown"
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        OS_ID="${ID:-}"; OS_LIKE="${ID_LIKE:-}"
        OS_NAME="${PRETTY_NAME:-$ID}"
    fi
}

is_supported_os() {
    case " ${OS_ID} ${OS_LIKE} " in
        *ubuntu*|*debian*) return 0 ;;
    esac
    return 1
}

require_linux_host() {
    detect_os
    is_supported_os || die "supported hosts are Ubuntu 22.04+ and Debian 12+ (found ${OS_NAME})"
    [[ "$(uname -m)" == "x86_64" ]] || die "this installer supports x86_64 hosts only"
    [[ -d /run/systemd/system ]] || die "systemd is required; this host does not appear to use it"
}

run_as_app() {
    sudo -u "$APP_USER" -H env PIP_DISABLE_PIP_VERSION_CHECK=1 "$@"
}

apt_update_once() {
    if [[ "${APT_UPDATED:-0}" -eq 0 ]]; then
        DEBIAN_FRONTEND=noninteractive apt-get update -y
        APT_UPDATED=1
    fi
}

package_exists() {
    apt-cache show "$1" >/dev/null 2>&1
}

install_available_packages() {
    local label="$1"; shift
    local packages=() package
    for package in "$@"; do
        if package_exists "$package"; then
            packages+=("$package")
        else
            warn "skipping unavailable package for ${label}: ${package}"
        fi
    done
    if [[ "${#packages[@]}" -eq 0 ]]; then
        return 0
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${packages[@]}"
}

ensure_packages() {
    if [[ "$SKIP_PACKAGES" -eq 1 ]]; then
        warn "package installation skipped (--skip-packages)"
        return
    fi
    section "System packages"
    apt_update_once

    local core=(ca-certificates curl git gnupg sudo python3 python3-venv python3-dev
        build-essential pkg-config patch perl autoconf automake libtool gettext
        rsync tar xz-utils unzip gzip sqlite3 util-linux procps)
    local package
    for package in "${core[@]}"; do
        package_exists "$package" || die "required package is unavailable: ${package}"
    done
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${core[@]}"

    if [[ "$WITH_WINE" -eq 1 ]]; then
        local runtime=(xvfb xauth x11-utils xdotool imagemagick tesseract-ocr cabextract
            dbus-x11 fonts-dejavu-core fonts-liberation
            libfreetype6 libgnutls30 libx11-6 libxext6 libxrender1 libxcomposite1
            libxfixes3 libxi6 libxrandr2 libxcursor1 libxinerama1 libxkbcommon0
            libpulse0 libdbus-1-3 libgl1 libvulkan1 libasound2 libasound2t64)
        install_available_packages "MT5 runtime" "${runtime[@]}"
    fi

    if [[ "$WITH_WINE" -eq 1 ]]; then
        local wine_build=(flex bison gcc g++ make
            libx11-dev libxext-dev libxrandr-dev libxinerama-dev libxcursor-dev
            libxcomposite-dev libxfixes-dev libxi-dev libxrender-dev
            libxdamage-dev libxkbcommon-dev
            libfreetype-dev libfreetype6-dev libfontconfig1-dev libgnutls28-dev libasound2-dev
            libpulse-dev libdbus-1-dev libgl1-mesa-dev libvulkan-dev
            libunwind-dev libxml2-dev libkrb5-dev libcups2-dev libncurses-dev
            libsdl2-dev libodbc2 unixodbc-dev libgstreamer1.0-dev
            libgstreamer-plugins-base1.0-dev libosmesa6-dev libv4l-dev
            libpcap-dev libudev-dev libsane-dev libcapi20-dev liblcms2-dev
            libxslt1-dev libjpeg-dev libpng-dev libtiff-dev libmpg123-dev
            libopenal-dev libldap2-dev libegl1-mesa-dev wayland-protocols
            libwayland-dev)
        install_available_packages "Wine build" "${wine_build[@]}"
    fi
}

ensure_disk() {
    local free_mb path
    path="$APP_HOME"
    [[ -d "$path" ]] || path="/"
    free_mb="$(df -Pm "$path" 2>/dev/null | awk 'NR==2 {print $4}')"
    [[ -n "$free_mb" ]] || return 0
    if [[ "$free_mb" -lt 4096 ]]; then
        die "only ${free_mb} MB free on the GuardRails filesystem; at least 4 GB is required"
    fi
    if [[ "$free_mb" -lt 8192 ]]; then
        warn "${free_mb} MB free; 8 GB or more is recommended for Wine + MT5"
    fi
}

ensure_swap() {
    [[ "$NO_SWAP" -eq 1 ]] && return 0
    [[ "$WITH_WINE" -eq 1 ]] || return 0
    local mem_mb swap_mb total_mb
    mem_mb="$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo)"
    swap_mb="$(awk '/^SwapTotal:/ {print int($2/1024)}' /proc/meminfo)"
    total_mb=$((mem_mb + swap_mb))
    if [[ "$total_mb" -ge 3800 ]]; then
        return 0
    fi
    if [[ ! -f /swapfile2 ]]; then
        warn "only ${total_mb} MB RAM+swap; creating a 3 GB /swapfile2 for the Wine build"
        if fallocate -l 3G /swapfile2 2>/dev/null; then
            :
        else
            dd if=/dev/zero of=/swapfile2 bs=1M count=3072 status=none
        fi
        chmod 600 /swapfile2
        mkswap /swapfile2 >/dev/null
    fi
    if ! swapon --show=NAME --noheadings | grep -qx '/swapfile2'; then
        swapon /swapfile2
    fi
    if ! grep -q '^/swapfile2[[:space:]]' /etc/fstab; then
        printf '/swapfile2 none swap sw 0 0\n' >> /etc/fstab
    fi
    log "swap enabled at /swapfile2"
}

ensure_user() {
    section "Service user and directories"
    if ! getent group "$APP_USER" >/dev/null 2>&1; then
        groupadd --system "$APP_USER"
    fi
    if ! id -u "$APP_USER" >/dev/null 2>&1; then
        useradd --system --gid "$APP_USER" --home-dir "$APP_HOME" \
            --shell /usr/sbin/nologin --no-create-home "$APP_USER"
    fi
    install -d -o "$APP_USER" -g "$APP_USER" -m 755 "$APP_HOME"
    install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$APP_HOME/.cache"
}

chown_app_tree() {
    chown -h "$APP_USER:$APP_USER" "$APP_HOME"
    find "$APP_HOME" -mindepth 1 -maxdepth 1 \
        ! -name mt5 ! -name .cache ! -name backups \
        -exec chown -hR "$APP_USER:$APP_USER" {} +
}

ensure_repo() {
    section "Application checkout"
    if [[ -d "$APP_HOME/.git" ]]; then
        run_as_app git -C "$APP_HOME" config core.autocrlf false || true
        log "using existing checkout at $APP_HOME"
        return
    fi
    if [[ -f "$APP_HOME/main.py" ]]; then
        warn "$APP_HOME is not a git checkout; install will continue but update is unavailable"
        return
    fi

    local tmp
    tmp="$(mktemp -d /tmp/guardrails-repo.XXXXXX)"
    chown "$APP_USER:$APP_USER" "$tmp"
    log "cloning ${REPO_URL} (${BRANCH}) into $APP_HOME"
    if ! run_as_app git -c core.autocrlf=false clone --branch "$BRANCH" \
        --single-branch "$REPO_URL" "$tmp/repo"; then
        rm -rf "$tmp"
        die "could not clone the GuardRails repository"
    fi
    shopt -s dotglob nullglob
    cp -a "$tmp/repo/." "$APP_HOME/"
    shopt -u dotglob nullglob
    rm -rf "$tmp"
    [[ -f "$APP_HOME/main.py" ]] || die "checkout is missing main.py"
    run_as_app git -C "$APP_HOME" config core.autocrlf false
    chown_app_tree
}

ensure_venv() {
    section "Python environment"
    if [[ ! -x "$VENV/bin/python" ]]; then
        run_as_app python3 -m venv "$VENV"
    fi
    run_as_app "$VENV/bin/python" -m pip install --upgrade pip wheel
    run_as_app "$VENV/bin/pip" install -r "$APP_HOME/requirements.txt"
}

env_helper() {
    printf '%s\n' "$APP_HOME/tools/envfile.py"
}

env_get() {
    local helper
    helper="$(env_helper)"
    [[ -f "$helper" ]] || return 0
    python3 "$helper" get "$ENV_FILE" "$1" 2>/dev/null || true
}

env_set() {
    local helper
    helper="$(env_helper)"
    [[ -f "$helper" ]] || die "missing $helper"
    printf '%s' "$2" | python3 "$helper" set "$ENV_FILE" "$1"
}

is_placeholder() {
    case "$1" in
        ""|random-string|bot-token|alert-channel-id|server-id|user-id*|\
        replace-with-*|https://your-public-host)
            return 0 ;;
    esac
    return 1
}

ensure_env_file() {
    if [[ ! -f "$ENV_FILE" ]]; then
        local old_umask
        old_umask="$(umask)"
        umask 077
        if [[ -f "$APP_HOME/.env.example" ]]; then
            install -m 600 "$APP_HOME/.env.example" "$ENV_FILE"
        else
            cat >"$ENV_FILE" <<'EOF'
# GuardRails runtime configuration.
# Generated by install.sh. Keep this file private (mode 600) and out of git.
EOF
        fi
        umask "$old_umask"
    fi
    chown "$APP_USER:$APP_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

seed_env_from_environment() {
    local key value current
    for key in BRIDGE_TOKEN DISCORD_TOKEN OWNER_DISCORD_ID ALERT_CHANNEL_ID \
        GUILD_ID PUBLIC_BASE_URL CREDENTIAL_KEY CTRADER_CLIENT_ID \
        CTRADER_CLIENT_SECRET CTRADER_CONNECTOR_TOKEN MOBILE_API_TOKEN; do
        value="${!key:-}"
        [[ -n "$value" ]] || continue
        current="$(env_get "$key")"
        if [[ "$RECONFIGURE" -eq 1 ]] || [[ -z "$current" ]] || is_placeholder "$current"; then
            env_set "$key" "$value"
        fi
    done
}

clear_placeholders() {
    local key value
    for key in BRIDGE_TOKEN DISCORD_TOKEN OWNER_DISCORD_ID ALERT_CHANNEL_ID \
        GUILD_ID PUBLIC_BASE_URL CREDENTIAL_KEY CTRADER_CLIENT_ID \
        CTRADER_CLIENT_SECRET CTRADER_CONNECTOR_TOKEN MOBILE_API_TOKEN; do
        value="$(env_get "$key")"
        if is_placeholder "$value"; then
            env_set "$key" ""
        fi
    done
}

random_token() {
    "$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))'
}

fernet_key() {
    "$VENV/bin/python" -c \
        'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
}

ensure_secret() {
    local key="$1" generator="$2" current
    current="$(env_get "$key")"
    if is_placeholder "$current"; then
        env_set "$key" "$("$generator")"
    fi
}

ask_required() {
    local key="$1" label="$2" secret="$3" validator="$4"
    local current value
    current="$(env_get "$key")"
    if [[ -n "$current" && "$RECONFIGURE" -eq 0 ]]; then
        log "${label}: configured"
        return 0
    fi
    if [[ "$NONINTERACTIVE" -eq 1 || ! -t 0 ]]; then
        if [[ -z "$current" ]]; then
            die "${key} is required; export it or run interactively"
        fi
        return 0
    fi
    while :; do
        value=""
        if [[ "$secret" -eq 1 ]]; then
            read -r -s -p "${label}${current:+ (leave blank to keep)}: " value || die "input closed"
            printf '\n'
        else
            read -r -p "${label}${current:+ [${current}]}: " value || die "input closed"
        fi
        [[ -z "$value" && -n "$current" ]] && value="$current"
        if [[ -z "$value" ]]; then
            warn "a value is required"
            continue
        fi
        case "$validator" in
            digits)
                [[ "$value" =~ ^[0-9]{4,25}$ ]] || { warn "digits only"; continue; } ;;
            https)
                [[ "$value" =~ ^https://[^[:space:]]+$ ]] || { warn "must start with https://"; continue; } ;;
            no-space)
                [[ "$value" != *[[:space:]]* ]] || { warn "must not contain spaces"; continue; } ;;
        esac
        break
    done
    env_set "$key" "$value"
}

ask_optional() {
    local key="$1" label="$2" validator="$3"
    local current value
    current="$(env_get "$key")"
    if [[ -n "$current" && "$RECONFIGURE" -eq 0 ]]; then
        log "${label}: configured"
        return 0
    fi
    if [[ "$NONINTERACTIVE" -eq 1 || ! -t 0 ]]; then
        return 0
    fi
    read -r -p "${label}${current:+ [${current}]}: " value || die "input closed"
    [[ -z "$value" ]] && value="$current"
    if [[ -n "$value" ]]; then
        case "$validator" in
            https)
                [[ "$value" =~ ^https://[^[:space:]]+$ ]] || die "must start with https://" ;;
        esac
        value="${value%/}"
        env_set "$key" "$value"
    fi
}

ask_yes_no() {
    local prompt="$1" default="${2:-n}" reply
    if [[ "$NONINTERACTIVE" -eq 1 || ! -t 0 ]]; then
        [[ "$default" == "y" ]]
        return
    fi
    if [[ "$default" == "y" ]]; then
        read -r -p "${prompt} [Y/n] " reply || return 1
        [[ -z "$reply" || "$reply" =~ ^[Yy] ]]
    else
        read -r -p "${prompt} [y/N] " reply || return 1
        [[ "$reply" =~ ^[Yy] ]]
    fi
}

ctrader_configured() {
    [[ -n "$(env_get CTRADER_CLIENT_ID)" && -n "$(env_get CTRADER_CLIENT_SECRET)" ]]
}

configure_env() {
    section "Runtime configuration (.env)"
    ensure_env_file
    seed_env_from_environment
    clear_placeholders
    ensure_secret BRIDGE_TOKEN random_token
    ensure_secret CREDENTIAL_KEY fernet_key
    ensure_secret CTRADER_CONNECTOR_TOKEN random_token
    ensure_secret MOBILE_API_TOKEN random_token

    ask_required DISCORD_TOKEN "Discord bot token" 1 no-space
    ask_required OWNER_DISCORD_ID "Your Discord user ID" 0 digits
    ask_required ALERT_CHANNEL_ID "Alert channel ID" 0 digits
    ask_required GUILD_ID "Discord server (guild) ID" 0 digits
    ask_optional PUBLIC_BASE_URL "Public HTTPS URL (blank to skip cTrader/PWA)" https

    local public_url
    public_url="$(env_get PUBLIC_BASE_URL)"
    if [[ "$public_url" == "https://"* ]]; then
        public_url="${public_url%/}"
        if [[ "$public_url" != "$(env_get PUBLIC_BASE_URL)" ]]; then
            env_set PUBLIC_BASE_URL "$public_url"
        fi
    fi

    if ! ctrader_configured && [[ "$WITH_CTRADER" -eq 1 && "$PROFILE" != "ctrader" ]]; then
        if ! ask_yes_no "Configure cTrader Open API now?" n; then
            NO_CTRADER=1
            WITH_CTRADER=0
            log "cTrader connector skipped; run install.sh configure to add it later"
        fi
    fi

    if [[ "$WITH_CTRADER" -eq 1 ]]; then
        ask_required CTRADER_CLIENT_ID "cTrader Open API client ID" 0 no-space
        ask_required CTRADER_CLIENT_SECRET "cTrader Open API client secret" 1 no-space
    fi
    if [[ "$WITH_CTRADER" -eq 1 ]] && ctrader_configured; then
        if [[ -z "$public_url" ]]; then
            if [[ "$NONINTERACTIVE" -eq 1 || ! -t 0 ]]; then
                die "cTrader requires PUBLIC_BASE_URL (https://...)"
            fi
            ask_required PUBLIC_BASE_URL "Public HTTPS URL for cTrader" 0 https
            public_url="$(env_get PUBLIC_BASE_URL)"
            public_url="${public_url%/}"
        fi
        local redirect
        redirect="$(env_get CTRADER_REDIRECT_URI)"
        if [[ -z "$redirect" ]]; then
            env_set CTRADER_REDIRECT_URI "${public_url}/ctrader/callback"
        elif [[ "$redirect" != "${public_url}/ctrader/callback" ]]; then
            warn "CTRADER_REDIRECT_URI is ${redirect}; the portal callback must match exactly"
        fi
    fi

    [[ -n "$(env_get MOBILE_CORS_ORIGINS)" ]] || env_set MOBILE_CORS_ORIGINS \
        "http://localhost:5173,http://127.0.0.1:5173,https://localhost,http://localhost,capacitor://localhost"
    [[ -n "$(env_get CTRADER_BACKEND_URL)" ]] || env_set CTRADER_BACKEND_URL "http://127.0.0.1:8000"
    [[ -n "$(env_get PROVISION_TOKEN_TTL)" ]] || env_set PROVISION_TOKEN_TTL "900"
    [[ -n "$(env_get MOBILE_READ_ONLY_ACCOUNTS)" ]] || env_set MOBILE_READ_ONLY_ACCOUNTS ""

    validate_env
    chown "$APP_USER:$APP_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

validate_env() {
    local key value
    for key in BRIDGE_TOKEN DISCORD_TOKEN OWNER_DISCORD_ID ALERT_CHANNEL_ID \
        GUILD_ID CREDENTIAL_KEY; do
        value="$(env_get "$key")"
        [[ -n "$value" ]] || die ".env is missing ${key}"
        ! is_placeholder "$value" || die ".env still contains a placeholder for ${key}"
    done
    [[ "$(env_get OWNER_DISCORD_ID)" =~ ^[0-9]+$ ]] || die "OWNER_DISCORD_ID must be numeric"
    [[ "$(env_get ALERT_CHANNEL_ID)" =~ ^[0-9]+$ ]] || die "ALERT_CHANNEL_ID must be numeric"
    [[ "$(env_get GUILD_ID)" =~ ^[0-9]+$ ]] || die "GUILD_ID must be numeric"

    if ! printf '%s' "$(env_get CREDENTIAL_KEY)" | "$VENV/bin/python" -c \
        'import sys; from cryptography.fernet import Fernet; Fernet(sys.stdin.read().encode())' \
        >/dev/null 2>&1; then
        die "CREDENTIAL_KEY is not a valid Fernet key; restore the original value from backup"
    fi
    if [[ "$WITH_CTRADER" -eq 1 ]] && ctrader_configured; then
        local public_url redirect
        public_url="$(env_get PUBLIC_BASE_URL)"
        redirect="$(env_get CTRADER_REDIRECT_URI)"
        [[ "$public_url" == https://* ]] || die "cTrader requires PUBLIC_BASE_URL to start with https://"
        [[ -n "$redirect" ]] || die "cTrader is configured but CTRADER_REDIRECT_URI is empty"
    fi
}

install_units() {
    section "systemd units"
    local units=(guardrails.service)
    if [[ "$WITH_CTRADER" -eq 1 ]]; then
        units+=(guardrails-ctrader.service)
    fi
    if [[ "$WITH_WINE" -eq 1 ]]; then
        units+=(guardrails-xvfb.service guardrails-mt5@.service
            guardrails-mt5-bridge@.service guardrails-mt5-provision.service)
    fi
    local unit
    for unit in "${units[@]}"; do
        [[ -f "$APP_HOME/$unit" ]] || die "missing unit file: $APP_HOME/$unit"
        install -o root -g root -m 644 "$APP_HOME/$unit" "/etc/systemd/system/$unit"
    done
    chmod 755 "$APP_HOME/tools/run-mt5.sh" "$APP_HOME/tools/install_wine_staging.sh" 2>/dev/null || true
    systemctl daemon-reload
}

wait_health() {
    local timeout="${1:-90}" i
    for ((i = 0; i < timeout; i += 2)); do
        if curl -fsS --max-time 2 http://127.0.0.1:8000/health >/dev/null 2>&1; then
            log "backend health check passed"
            return 0
        fi
        sleep 2
    done
    systemctl status guardrails --no-pager -l 2>/dev/null || true
    journalctl -u guardrails -n 80 --no-pager 2>/dev/null || true
    die "backend did not become healthy at http://127.0.0.1:8000/health"
}

start_backend() {
    section "Backend service"
    systemctl enable guardrails >/dev/null
    systemctl restart guardrails
    wait_health
}

restart_mt5_helpers() {
    if systemctl cat guardrails-mt5-provision >/dev/null 2>&1; then
        systemctl try-restart guardrails-mt5-provision >/dev/null 2>&1 || true
    fi
    local instances unit restarted=0
    instances="$(systemctl list-units --type=service --state=active --no-legend --no-pager 2>/dev/null \
        | awk '$1 ~ /^guardrails-mt5-bridge@.*\.service$/ {print $1}' || true)"
    while IFS= read -r unit; do
        [[ -n "$unit" ]] || continue
        systemctl restart "$unit" || true
        restarted=$((restarted + 1))
    done <<<"$instances"
    if [[ "$restarted" -gt 0 ]]; then
        log "restarted ${restarted} MT5 bridge unit(s)"
    fi
}

start_ctrader() {
    if [[ "$WITH_CTRADER" -eq 1 ]] && ctrader_configured; then
        section "cTrader connector"
        systemctl enable guardrails-ctrader >/dev/null
        systemctl restart guardrails-ctrader
        sleep 2
        if ! systemctl is-active --quiet guardrails-ctrader; then
            journalctl -u guardrails-ctrader -n 60 --no-pager 2>/dev/null || true
            die "guardrails-ctrader failed to start"
        fi
        log "cTrader connector is active"
    else
        systemctl disable --now guardrails-ctrader 2>/dev/null || true
        if [[ "$WITH_CTRADER" -eq 1 ]]; then
            warn "cTrader credentials are incomplete; connector is not enabled"
        fi
    fi
}

install_mt5() {
    section "MT5 under Wine"
    install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$APP_HOME/mt5"

    systemctl enable --now guardrails-xvfb >/dev/null
    if ! systemctl is-active --quiet guardrails-xvfb; then
        journalctl -u guardrails-xvfb -n 40 --no-pager 2>/dev/null || true
        die "guardrails-xvfb failed to start"
    fi
    log "Xvfb is active on display :1"

    if ! "$WINE_PREFIX/bin/wine" --version 2>/dev/null | grep -q "wine-${WINE_VERSION}"; then
        log "Wine Staging ${WINE_VERSION} is not installed; building it now"
        FORCE_WINE=$([[ "$FORCE" -eq 1 ]] && echo 1 || echo 0) \
            WINE_VERSION="$WINE_VERSION" WINE_PREFIX="$WINE_PREFIX" \
            bash "$APP_HOME/tools/install_wine_staging.sh"
    else
        log "using $("$WINE_PREFIX/bin/wine" --version 2>/dev/null)"
    fi

    local bootstrap_args=()
    if [[ "$FORCE" -eq 1 ]]; then
        bootstrap_args+=(--force)
    fi
    "$VENV/bin/python" "$APP_HOME/tools/bootstrap_mt5.py" \
        --setup-url "$MT5_SETUP_URL" "${bootstrap_args[@]}"

    systemctl enable --now guardrails-mt5-provision >/dev/null
    if ! systemctl is-active --quiet guardrails-mt5-provision; then
        journalctl -u guardrails-mt5-provision -n 40 --no-pager 2>/dev/null || true
        die "guardrails-mt5-provision failed to start"
    fi
    log "MT5 provisioner is active; add accounts with /addaccount in Discord"
}

install_cloudflared() {
    if [[ "$CLOUDFLARE_MODE" -eq 0 ]]; then
        return 0
    fi
    if systemctl is-active --quiet cloudflared 2>/dev/null; then
        log "Cloudflare Tunnel is already active"
        return 0
    fi

    local token="${CLOUDFLARE_TUNNEL_TOKEN:-}"
    if [[ -z "$token" ]]; then
        if [[ "$NONINTERACTIVE" -eq 1 || ! -t 0 ]]; then
            return 0
        fi
        if ! ask_yes_no "Set up a Cloudflare Tunnel now?" n; then
            return 0
        fi
        read -r -s -p "Cloudflare Tunnel token: " token || die "input closed"
        printf '\n'
    fi
    [[ -n "$token" ]] || return 0
    command -v dpkg >/dev/null 2>&1 || { warn "dpkg is missing; skipping cloudflared"; return 0; }

    section "Cloudflare Tunnel"
    local arch deb
    arch="$(dpkg --print-architecture)"
    case "$arch" in
        amd64|arm64) ;;
        *) warn "unsupported architecture for cloudflared: $arch"; return 0 ;;
    esac
    deb="/tmp/cloudflared-linux-${arch}.deb"
    curl -fL --retry 3 -o "$deb" \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${arch}.deb"
    if ! dpkg -i "$deb" >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y -f >/dev/null
        dpkg -i "$deb" >/dev/null
    fi
    rm -f "$deb"
    cloudflared service uninstall >/dev/null 2>&1 || true
    cloudflared service install "$token" >/dev/null
    systemctl enable --now cloudflared >/dev/null
    log "Cloudflare Tunnel service installed"
}

ensure_node_for_build() {
    if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; then
        if node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 18 ? 0 : 1)' 2>/dev/null; then
            return 0
        fi
    fi
    if [[ "$MOBILE_MODE" == "auto" ]]; then
        warn "Node.js 18+ and npm are not installed; skipping the PWA build"
        return 1
    fi
    log "installing Node.js 22 for the PWA build"
    apt_update_once
    install_available_packages "Node" nodejs npm || true
    if command -v node >/dev/null 2>&1 && node -e \
        'process.exit(Number(process.versions.node.split(".")[0]) >= 18 ? 0 : 1)' 2>/dev/null; then
        return 0
    fi
    install -d -m 755 /etc/apt/keyrings
    rm -f /etc/apt/keyrings/nodesource.gpg
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        | gpg --dearmor --yes -o /etc/apt/keyrings/nodesource.gpg
    printf 'deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main\n' \
        >/etc/apt/sources.list.d/nodesource.list
    APT_UPDATED=0
    apt_update_once
    DEBIAN_FRONTEND=noninteractive apt-get install -y nodejs
    command -v node >/dev/null 2>&1
}

build_mobile() {
    local strict="${1:-0}"
    if [[ "$MOBILE_MODE" == "0" ]]; then
        return 0
    fi
    section "Mobile PWA"
    if ! ensure_node_for_build; then
        if [[ "$strict" -eq 1 ]]; then
            die "Node.js 18+ and npm are required to build the PWA"
        fi
        return 0
    fi
    local dist="$APP_HOME/mobile/dist" backup had_dist=0
    backup="$(mktemp -d /tmp/guardrails-dist.XXXXXX)"
    if [[ -d "$dist" ]]; then
        had_dist=1
        cp -a "$dist/." "$backup/" 2>/dev/null || true
    fi
    install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$APP_HOME/.cache/npm"
    local npm_env=(env "npm_config_cache=$APP_HOME/.cache/npm")
    if ! run_as_app "${npm_env[@]}" npm --prefix "$APP_HOME/mobile" ci --no-audit --no-fund; then
        warn "npm ci failed; leaving the existing PWA build untouched"
        rm -rf "$backup"
        if [[ "$strict" -eq 1 ]]; then
            return 1
        fi
        return 0
    fi
    if ! run_as_app "${npm_env[@]}" npm --prefix "$APP_HOME/mobile" run build; then
        rm -rf "$dist"
        if [[ "$had_dist" -eq 1 ]]; then
            install -d -o "$APP_USER" -g "$APP_USER" -m 755 "$dist"
            cp -a "$backup/." "$dist/" 2>/dev/null || true
            chown -R "$APP_USER:$APP_USER" "$dist"
        fi
        rm -rf "$backup"
        warn "PWA build failed; restored the previous mobile/dist"
        if [[ "$strict" -eq 1 ]]; then
            return 1
        fi
        return 0
    fi
    if [[ -f "$backup/guardrails-android.apk" ]]; then
        install -o "$APP_USER" -g "$APP_USER" -m 644 \
            "$backup/guardrails-android.apk" "$dist/guardrails-android.apk"
    fi
    rm -rf "$backup"
    chown -R "$APP_USER:$APP_USER" "$dist"
    log "PWA built at mobile/dist"
}

summary() {
    section "Summary"
    local commit="" public_url=""
    commit="$(run_as_app git -C "$APP_HOME" rev-parse --short HEAD 2>/dev/null || true)"
    public_url="$(env_get PUBLIC_BASE_URL)"
    printf '  App directory : %s\n' "$APP_HOME"
    printf '  Git commit    : %s\n' "${commit:-unknown}"
    printf '  Backend       : %s\n' "$(systemctl is-active guardrails 2>/dev/null || true)"
    printf '  cTrader       : %s\n' "$(systemctl is-active guardrails-ctrader 2>/dev/null || true)"
    printf '  MT5 Xvfb      : %s\n' "$(systemctl is-active guardrails-xvfb 2>/dev/null || true)"
    printf '  MT5 provision : %s\n' "$(systemctl is-active guardrails-mt5-provision 2>/dev/null || true)"
    if [[ -n "$public_url" ]]; then
        printf '  Public URL    : %s\n' "$public_url"
    fi
    cat <<'EOF'

Next steps:
  1. Invite the Discord bot with Send Messages + Use Slash Commands.
  2. In Discord run /addaccount for MT5, or /addctrader for cTrader.
  3. Register PUBLIC_BASE_URL/ctrader/callback in the cTrader Open API portal.
  4. Run `make doctor` after the first account reports.

Useful commands:
  make doctor        health checks
  make logs          follow service logs
  make backup        back up the database and .env
  make update        pull code and restart services
EOF
}

cmd_install() {
    require_linux_host
    if [[ "$DRY_RUN" -eq 1 ]]; then
        section "Dry run"
        printf '  Profile       : %s\n' "$PROFILE"
        printf '  MT5/Wine      : %s\n' "$([[ "$WITH_WINE" -eq 1 ]] && echo yes || echo no)"
        printf '  cTrader       : %s\n' "$([[ "$WITH_CTRADER" -eq 1 ]] && echo yes || echo no)"
        printf '  Mobile PWA    : %s\n' "$MOBILE_MODE"
        printf '  App directory : %s\n' "$APP_HOME"
        printf '  Branch        : %s\n' "$BRANCH"
        return 0
    fi
    ensure_disk
    ensure_swap
    ensure_packages
    ensure_user
    ensure_repo
    chown_app_tree
    ensure_venv
    configure_env
    install_units
    build_mobile
    start_backend
    start_ctrader
    if [[ "$WITH_WINE" -eq 1 ]]; then
        install_mt5
    fi
    install_cloudflared
    summary
}

cmd_update() {
    require_linux_host
    [[ -d "$APP_HOME/.git" ]] || die "$APP_HOME is not a git checkout; use install.sh install or update manually"
    section "Code update"
    local old new
    run_as_app git -C "$APP_HOME" config core.autocrlf false
    old="$(run_as_app git -C "$APP_HOME" rev-parse --short HEAD)"
    run_as_app git -C "$APP_HOME" pull --ff-only
    new="$(run_as_app git -C "$APP_HOME" rev-parse --short HEAD)"
    log "updated ${old} -> ${new}"
    local template_ea="$APP_HOME/mt5/_template/MQL5/Experts/EA_Bridge.mq5"
    if [[ -f "$template_ea" ]] && ! cmp -s "$APP_HOME/EA_Bridge.mq5" "$template_ea"; then
        warn "EA_Bridge.mq5 changed; stop the MT5 units and run 'make mt5-template ARGS=--force' during a maintenance window"
    fi
    ensure_user
    chown_app_tree
    ensure_venv
    [[ -f "$ENV_FILE" ]] || configure_env
    validate_env
    install_units
    build_mobile
    start_backend
    start_ctrader
    restart_mt5_helpers
    summary
}

cmd_configure() {
    require_linux_host
    [[ -f "$APP_HOME/main.py" ]] || die "GuardRails is not installed at $APP_HOME"
    RECONFIGURE=1
    ensure_user
    ensure_venv
    configure_env
    systemctl daemon-reload
    systemctl restart guardrails
    wait_health
    start_ctrader
    log "configuration applied"
}

cmd_restart() {
    require_linux_host
    systemctl restart guardrails
    wait_health
    if [[ -f /etc/systemd/system/guardrails-ctrader.service ]] && ctrader_configured; then
        systemctl restart guardrails-ctrader
    fi
    restart_mt5_helpers
    log "backend restarted; MT5 terminals were left running"
}

cmd_status() {
    detect_os
    local units=(guardrails guardrails-ctrader guardrails-xvfb
        guardrails-mt5-provision cloudflared)
    printf '%-28s %s\n' "UNIT" "STATE"
    local unit
    for unit in "${units[@]}"; do
        printf '%-28s %s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
    done
    if [[ -d "$APP_HOME/.git" ]]; then
        printf '\n%s %s\n' "commit" "$(run_as_app git -C "$APP_HOME" rev-parse --short HEAD 2>/dev/null || true)"
    fi
    local instances
    instances="$(systemctl list-units --type=service --state=active --no-legend --no-pager 2>/dev/null \
        | awk '$1 ~ /^guardrails-mt5(@|-bridge@)/ {print $1}' || true)"
    if [[ -n "$instances" ]]; then
        printf '\nActive MT5 units:\n%s\n' "$instances"
    fi
}

cmd_logs() {
    local unit="${1:-}"
    local units=(-u guardrails -u guardrails-ctrader -u guardrails-xvfb
        -u guardrails-mt5-provision)
    if [[ -n "$unit" ]]; then
        units=(-u "$unit")
    fi
    journalctl "${units[@]}" -f
}

cmd_backup() {
    local dest="${1:-/var/backups/guardrails}"
    [[ -f "$APP_HOME/main.py" ]] || die "GuardRails is not installed at $APP_HOME"
    local db
    db="$(env_get DB_PATH)"
    [[ -n "$db" ]] || db="$DB_DEFAULT"
    [[ "$db" == /* ]] || db="$APP_HOME/$db"
    [[ -f "$db" ]] || die "database not found: $db"

    install -d -m 700 "$dest"
    local stamp work archive
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    work="$(mktemp -d /tmp/guardrails-backup.XXXXXX)"
    "$VENV/bin/python" - "$db" "$work/bot_data.db" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1])
target = sqlite3.connect(sys.argv[2])
try:
    source.backup(target)
finally:
    target.close()
    source.close()
PY
    install -o root -g root -m 600 "$ENV_FILE" "$work/.env"
    if [[ -d "$APP_HOME/ctrader_connector/state" ]]; then
        cp -a "$APP_HOME/ctrader_connector/state" "$work/ctrader-state"
    fi
    {
        printf 'created=%s\n' "$stamp"
        printf 'commit=%s\n' "$(run_as_app git -C "$APP_HOME" rev-parse HEAD 2>/dev/null || echo unknown)"
        printf 'database=%s\n' "$db"
    } >"$work/MANIFEST"
    archive="$dest/guardrails-${stamp}.tar.gz"
    tar -czf "$archive" -C "$work" .
    chmod 600 "$archive"
    rm -rf "$work"
    log "backup written to $archive"
}

cmd_restore() {
    local file="${1:-}"
    [[ -n "$file" ]] || die "usage: install.sh restore FILE"
    [[ -f "$file" ]] || die "backup not found: $file"
    if [[ "$ASSUME_YES" -ne 1 ]]; then
        ask_yes_no "Restore ${file}? This replaces the live database." n || die "cancelled"
    fi
    local tmp
    tmp="$(mktemp -d /tmp/guardrails-restore.XXXXXX)"
    tar -xzf "$file" -C "$tmp"
    [[ -f "$tmp/bot_data.db" ]] || die "backup has no bot_data.db"
    systemctl stop guardrails guardrails-ctrader guardrails-mt5-provision 2>/dev/null || true
    local db
    db="$(env_get DB_PATH)"
    [[ -n "$db" ]] || db="$DB_DEFAULT"
    [[ "$db" == /* ]] || db="$APP_HOME/$db"
    if [[ -f "$db" ]]; then
        cp -a "$db" "${db}.bak.$(date +%s)"
    fi
    install -o "$APP_USER" -g "$APP_USER" -m 600 "$tmp/bot_data.db" "$db"
    if [[ -d "$tmp/ctrader-state" ]]; then
        local state="$APP_HOME/ctrader_connector/state"
        install -d -o "$APP_USER" -g "$APP_USER" -m 755 \
            "$APP_HOME/ctrader_connector"
        rm -rf "$state"
        cp -a "$tmp/ctrader-state" "$state"
        chown -R "$APP_USER:$APP_USER" "$state"
        chmod 755 "$state"
        log "restored cTrader connector state"
    fi
    if [[ "$WITH_ENV" -eq 1 && -f "$tmp/.env" ]]; then
        cp -a "$ENV_FILE" "${ENV_FILE}.bak.$(date +%s)" 2>/dev/null || true
        install -o "$APP_USER" -g "$APP_USER" -m 600 "$tmp/.env" "$ENV_FILE"
    fi
    rm -rf "$tmp"
    systemctl start guardrails
    wait_health
    if ctrader_configured; then
        systemctl start guardrails-ctrader 2>/dev/null || true
    fi
    systemctl try-restart guardrails-mt5-provision >/dev/null 2>&1 || true
    log "database restored from $file"
}

cmd_mobile() {
    [[ -f "$APP_HOME/main.py" ]] || die "GuardRails is not installed at $APP_HOME"
    MOBILE_MODE=1
    build_mobile 1 || die "PWA build failed"
    systemctl restart guardrails
    wait_health
}

cmd_mt5_template() {
    require_linux_host
    [[ -x "$VENV/bin/python" ]] || die "venv is missing; run install first"
    systemctl enable --now guardrails-xvfb >/dev/null
    local args=()
    [[ "$FORCE" -eq 1 ]] && args+=(--force)
    "$VENV/bin/python" "$APP_HOME/tools/bootstrap_mt5.py" \
        --setup-url "$MT5_SETUP_URL" "${args[@]}"
}

cmd_wine() {
    require_linux_host
    [[ -f "$APP_HOME/tools/install_wine_staging.sh" ]] \
        || die "GuardRails is not installed at $APP_HOME"
    FORCE_WINE=$([[ "$FORCE" -eq 1 ]] && echo 1 || echo 0) \
        WINE_VERSION="$WINE_VERSION" WINE_PREFIX="$WINE_PREFIX" \
        bash "$APP_HOME/tools/install_wine_staging.sh"
}

cmd_doctor() {
    detect_os
    local fail=0 warnc=0
    pass() { printf '  %s[ OK ]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
    warn_check() { printf '  %s[WARN]%s %s\n' "$C_YELLOW" "$C_RESET" "$*"; warnc=$((warnc + 1)); }
    fail_check() { printf '  %s[FAIL]%s %s\n' "$C_RED" "$C_RESET" "$*"; fail=$((fail + 1)); }

    section "Host"
    if is_supported_os; then pass "$OS_NAME"; else fail_check "unsupported OS: $OS_NAME"; fi
    if [[ "$(uname -m)" == "x86_64" ]]; then pass "x86_64"; else fail_check "non-x86_64 host"; fi
    local free_mb
    free_mb="$(df -Pm "$APP_HOME" 2>/dev/null | awk 'NR==2 {print $4}')"
    if [[ -n "$free_mb" && "$free_mb" -ge 2048 ]]; then
        pass "${free_mb} MB free"
    else
        warn_check "low disk: ${free_mb:-unknown} MB free"
    fi

    section "Application"
    if [[ -f "$APP_HOME/main.py" ]]; then pass "$APP_HOME"; else fail_check "missing $APP_HOME/main.py"; fi
    if [[ -d "$APP_HOME/.git" ]]; then
        local commit dirty
        commit="$(run_as_app git -C "$APP_HOME" rev-parse --short HEAD 2>/dev/null || true)"
        dirty="$(run_as_app git -C "$APP_HOME" status --porcelain --untracked-files=no 2>/dev/null | wc -l | tr -d ' ')"
        if [[ -n "$commit" ]]; then pass "commit $commit"; else fail_check "cannot read git commit"; fi
        if [[ "$dirty" == "0" ]]; then pass "working tree clean"; else warn_check "$dirty changed file(s)"; fi
    else
        warn_check "not a git checkout; update is unavailable"
    fi
    if [[ -x "$VENV/bin/python" ]]; then
        if "$VENV/bin/python" -c 'import fastapi, discord, cryptography' >/dev/null 2>&1; then
            pass "Python dependencies import"
        else
            fail_check "Python dependencies are missing; run make update"
        fi
    else
        fail_check "venv is missing"
    fi

    section "Configuration"
    if [[ -f "$ENV_FILE" ]]; then
        local mode owner
        mode="$(stat -c '%a' "$ENV_FILE")"
        owner="$(stat -c '%U' "$ENV_FILE")"
        if [[ "$mode" == "600" ]]; then pass ".env mode 600"; else fail_check ".env mode is $mode (want 600)"; fi
        if [[ "$owner" == "$APP_USER" ]]; then pass ".env owner $APP_USER"; else warn_check ".env owner is $owner"; fi
        local key value
        for key in BRIDGE_TOKEN DISCORD_TOKEN OWNER_DISCORD_ID ALERT_CHANNEL_ID GUILD_ID CREDENTIAL_KEY; do
            value="$(env_get "$key")"
            if [[ -z "$value" ]]; then
                fail_check ".env missing $key"
            elif is_placeholder "$value"; then
                fail_check ".env has placeholder for $key"
            else
                pass "$key configured"
            fi
        done
        if printf '%s' "$(env_get CREDENTIAL_KEY)" | "$VENV/bin/python" -c \
            'import sys; from cryptography.fernet import Fernet; Fernet(sys.stdin.read().encode())' \
            >/dev/null 2>&1; then
            pass "CREDENTIAL_KEY is valid"
        else
            fail_check "CREDENTIAL_KEY is invalid"
        fi
    else
        fail_check "$ENV_FILE is missing"
    fi

    section "Database"
    local db
    db="$(env_get DB_PATH)"
    [[ -n "$db" ]] || db="$DB_DEFAULT"
    [[ "$db" == /* ]] || db="$APP_HOME/$db"
    if [[ -f "$db" ]]; then
        local integrity
        integrity="$("$VENV/bin/python" - "$db" <<'PY' 2>/dev/null || true
import sqlite3
import sys

con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
try:
    print(con.execute("PRAGMA integrity_check").fetchone()[0])
finally:
    con.close()
PY
)"
        if [[ "$integrity" == "ok" ]]; then pass "SQLite integrity ok"; else fail_check "SQLite integrity: ${integrity:-unknown}"; fi
    else
        warn_check "database not created yet: $db"
    fi

    section "Services"
    local unit
    for unit in guardrails guardrails-ctrader guardrails-xvfb guardrails-mt5-provision; do
        if systemctl cat "$unit" >/dev/null 2>&1; then
            if systemctl is-active --quiet "$unit"; then pass "$unit active"; else fail_check "$unit inactive"; fi
        else
            if [[ "$unit" == "guardrails" ]]; then fail_check "$unit is not installed"; else warn_check "$unit not installed"; fi
        fi
    done
    if curl -fsS --max-time 4 http://127.0.0.1:8000/health >/dev/null 2>&1; then
        pass "local /health responds"
    else
        fail_check "local /health is not responding"
    fi

    section "MT5"
    if [[ -x "$WINE_PREFIX/bin/wine" ]]; then
        local wine_version
        wine_version="$("$WINE_PREFIX/bin/wine" --version 2>/dev/null || true)"
        if [[ "$wine_version" == "wine-${WINE_VERSION} (Staging)" ]]; then
            pass "$wine_version"
        else
            warn_check "Wine reports ${wine_version:-nothing}; expected wine-${WINE_VERSION} (Staging)"
        fi
    else
        warn_check "Wine Staging is not installed"
    fi
    if [[ -x "$APP_HOME/mt5/_template/terminal64.exe" ]]; then
        pass "MT5 template present"
        if [[ -f "$APP_HOME/mt5/_template/MQL5/Experts/EA_Bridge.ex5" ]]; then
            pass "EA_Bridge.ex5 present"
        else
            fail_check "EA_Bridge.ex5 missing from the template"
        fi
    else
        warn_check "MT5 template is not built"
    fi
    local instances
    instances="$(systemctl list-units --type=service --state=active --no-legend --no-pager 2>/dev/null \
        | awk '$1 ~ /^guardrails-mt5@.*\.service$/ {print $1}' || true)"
    if [[ -z "$instances" ]]; then
        pass "no MT5 account terminals provisioned yet"
    else
        local instance login status
        while IFS= read -r instance; do
            [[ -n "$instance" ]] || continue
            login="${instance#guardrails-mt5@}"; login="${login%.service}"
            if [[ -f "$db" ]]; then
                status="$("$VENV/bin/python" - "$db" "$login" <<'PY' 2>/dev/null || true
import sqlite3
import sys
import time

con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
row = con.execute(
    "SELECT instance_status, last_report_ts FROM accounts WHERE login = ?",
    (sys.argv[2],),
).fetchone()
con.close()
if row:
    ts = float(row[1] or 0)
    print(f"{row[0]} {max(0, int(time.time() - ts))}")
PY
)"
            fi
            if [[ -n "$status" ]]; then
                local state age_now
                IFS=' ' read -r state age_now <<<"$status"
                if [[ "$state" == "running" && "${age_now:-999999}" -lt 30 ]]; then
                    pass "MT5 $login running (${age_now}s since report)"
                else
                    warn_check "MT5 $login status=${state} age=${age_now:-?}s"
                fi
            else
                warn_check "MT5 $login active but has no account row"
            fi
            if systemctl is-active --quiet "guardrails-mt5-bridge@${login}.service"; then
                pass "bridge $login active"
            else
                fail_check "bridge $login inactive"
            fi
        done <<<"$instances"
    fi

    section "Public endpoint"
    local public_url
    public_url="$(env_get PUBLIC_BASE_URL)"
    if [[ -z "$public_url" ]]; then
        warn_check "PUBLIC_BASE_URL is empty; cTrader OAuth and the PWA are unavailable publicly"
    else
        if curl -fsS --max-time 8 "${public_url}/health" >/dev/null 2>&1; then
            pass "${public_url}/health responds"
        else
            warn_check "${public_url}/health did not respond (DNS/tunnel may still be propagating)"
        fi
    fi
    if [[ -f "$APP_HOME/mobile/dist/index.html" ]]; then pass "PWA build present"; else warn_check "PWA build is missing"; fi

    section "Result"
    if [[ "$fail" -eq 0 ]]; then
        printf '  %s%d failure(s), %d warning(s)%s\n' "$C_GREEN" "$fail" "$warnc" "$C_RESET"
        return 0
    fi
    printf '  %s%d failure(s), %d warning(s)%s\n' "$C_RED" "$fail" "$warnc" "$C_RESET"
    return 1
}

cmd_uninstall() {
    require_linux_host
    if [[ "$PURGE" -eq 1 && "$ASSUME_YES" -ne 1 ]]; then
        local answer
        read -r -p "This deletes $APP_HOME (database and .env). Type DELETE: " answer
        [[ "$answer" == "DELETE" ]] || die "cancelled"
    fi
    section "Stopping GuardRails units"
    local units=(guardrails guardrails-ctrader guardrails-xvfb
        guardrails-mt5-provision guardrails-mt5@ guardrails-mt5-bridge@)
    local unit
    for unit in "${units[@]}"; do
        systemctl disable --now "$unit" 2>/dev/null || true
    done
    local instances
    instances="$(systemctl list-units --all --no-legend --no-pager 2>/dev/null \
        | awk '$1 ~ /^guardrails-mt5(@|-bridge@).*\.service$/ {print $1}' || true)"
    if [[ -n "$instances" ]]; then
        while IFS= read -r unit; do
            [[ -n "$unit" ]] || continue
            systemctl disable --now "$unit" 2>/dev/null || true
            rm -f "/etc/systemd/system/${unit}"
        done <<<"$instances"
    fi
    for unit in "${units[@]}"; do
        rm -f "/etc/systemd/system/${unit}.service"
    done
    systemctl daemon-reload
    systemctl reset-failed 2>/dev/null || true
    if [[ "$PURGE" -eq 1 ]]; then
        section "Purging application data"
        rm -rf "$APP_HOME"
        if id -u "$APP_USER" >/dev/null 2>&1; then
            userdel "$APP_USER" 2>/dev/null || true
        fi
        if getent group "$APP_USER" >/dev/null 2>&1; then
            groupdel "$APP_USER" 2>/dev/null || true
        fi
        log "removed $APP_HOME and the $APP_USER user"
    else
        log "units removed; $APP_HOME and its database were kept"
    fi
    if [[ "$PURGE_WINE" -eq 1 ]]; then
        rm -rf "$WINE_PREFIX"
        log "removed $WINE_PREFIX"
    fi
}

parse_args() {
    while (($#)); do
        case "$1" in
            install|update|configure|doctor|status|logs|restart|backup|restore|mobile|mt5-template|wine|uninstall|help)
                COMMAND="$1"; shift ;;
            -h|--help) COMMAND="help"; shift ;;
            --profile) PROFILE="${2:-}"; shift 2 ;;
            --profile=*) PROFILE="${1#*=}"; shift ;;
            --no-wine) NO_WINE=1; shift ;;
            --no-ctrader) NO_CTRADER=1; shift ;;
            --with-mobile) MOBILE_MODE=1; shift ;;
            --no-mobile) MOBILE_MODE=0; shift ;;
            --no-cloudflared) CLOUDFLARE_MODE=0; shift ;;
            --non-interactive) NONINTERACTIVE=1; shift ;;
            --reconfigure) RECONFIGURE=1; shift ;;
            --skip-packages) SKIP_PACKAGES=1; shift ;;
            --no-swap) NO_SWAP=1; shift ;;
            --yes) ASSUME_YES=1; shift ;;
            --force) FORCE=1; shift ;;
            --purge) PURGE=1; shift ;;
            --purge-wine) PURGE_WINE=1; shift ;;
            --with-env) WITH_ENV=1; shift ;;
            --dry-run) DRY_RUN=1; shift ;;
            --branch) BRANCH="${2:-}"; shift 2 ;;
            --branch=*) BRANCH="${1#*=}"; shift ;;
            --repo) REPO_URL="${2:-}"; shift 2 ;;
            --repo=*) REPO_URL="${1#*=}"; shift ;;
            --wine-version) WINE_VERSION="${2:-}"; shift 2 ;;
            --wine-version=*) WINE_VERSION="${1#*=}"; shift ;;
            --) shift; ARGS+=("$@"); break ;;
            -*) die "unknown option: $1 (try --help)" ;;
            *) ARGS+=("$1"); shift ;;
        esac
    done

    case "$PROFILE" in
        full) WITH_WINE=1; WITH_CTRADER=1 ;;
        backend) WITH_WINE=0; WITH_CTRADER=0 ;;
        ctrader) WITH_WINE=0; WITH_CTRADER=1 ;;
        *) die "unknown profile: $PROFILE (use full, backend, or ctrader)" ;;
    esac
    if [[ "$NO_WINE" -eq 1 ]]; then
        WITH_WINE=0
    fi
    if [[ "$NO_CTRADER" -eq 1 ]]; then
        WITH_CTRADER=0
    fi
    if [[ "$COMMAND" == "help" ]]; then
        return
    fi
    require_root "${ORIGINAL_ARGS[@]}"
}

main() {
    parse_args "$@"
    case "$COMMAND" in
        install) cmd_install ;;
        update) cmd_update ;;
        configure) cmd_configure ;;
        doctor) cmd_doctor ;;
        status) cmd_status ;;
        logs) cmd_logs "${ARGS[0]:-}" ;;
        restart) cmd_restart ;;
        backup) cmd_backup "${ARGS[0]:-/var/backups/guardrails}" ;;
        restore) cmd_restore "${ARGS[0]:-}" ;;
        mobile) cmd_mobile ;;
        mt5-template) cmd_mt5_template ;;
        wine) cmd_wine ;;
        uninstall) cmd_uninstall ;;
        help) usage ;;
        *) usage; exit 2 ;;
    esac
}

main "$@"
