#!/usr/bin/env bash
# Build the Wine Staging runtime used by the headless MT5 terminals.
#
# Production runs Wine Staging 11.22 from /opt/wine-staging because newer
# distro Wine builds trigger MT5's anti-debug check.  The build is 64-bit only
# (MT5 is a 64-bit Windows binary), which avoids a 32-bit multiarch toolchain.
set -Eeuo pipefail

VERSION="${WINE_VERSION:-11.22}"
PREFIX="${WINE_PREFIX:-/opt/wine-staging}"
CACHE="${WINE_CACHE:-/var/cache/guardrails/wine}"
BUILD="${WINE_BUILD_DIR:-/var/tmp/guardrails-wine-build}"
JOBS="${WINE_JOBS:-$(nproc)}"
FORCE="${FORCE_WINE:-0}"
LOG="${WINE_BUILD_LOG:-/var/log/guardrails-wine-build.log}"

log() { printf '[wine] %s\n' "$*"; }
die() { printf '[wine] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "run as root (sudo $0)"
[[ "$(uname -m)" == "x86_64" ]] || die "this build supports x86_64 only"

if [[ -x "$PREFIX/bin/wine" ]] && [[ "$FORCE" != "1" ]]; then
    actual="$("$PREFIX/bin/wine" --version 2>/dev/null || true)"
    if [[ "$actual" == "wine-$VERSION (Staging)" ]]; then
        log "Wine Staging $VERSION is already installed at $PREFIX"
        exit 0
    fi
    log "existing Wine at $PREFIX reports '$actual'; rebuilding $VERSION"
fi

for cmd in curl tar xz make gcc python3 patch; do
    command -v "$cmd" >/dev/null 2>&1 || die "missing build command: $cmd"
done

major="${VERSION%%.*}"
wine_url="https://dl.winehq.org/wine/source/${major}.x/wine-${VERSION}.tar.xz"
staging_url="https://github.com/wine-staging/wine-staging/archive/refs/tags/v${VERSION}.tar.gz"

install -d -m 755 "$CACHE" "$BUILD" "$(dirname "$LOG")"
touch "$LOG"
chmod 600 "$LOG"

fetch() {
    local url="$1" dest="$2"
    if [[ -s "$dest" ]]; then
        log "using cached $(basename "$dest")"
        return
    fi
    log "downloading $url"
    curl -fL --retry 3 --connect-timeout 20 -o "$dest.part" "$url"
    mv "$dest.part" "$dest"
}

fetch "$wine_url" "$CACHE/wine-${VERSION}.tar.xz"
fetch "$staging_url" "$CACHE/wine-staging-${VERSION}.tar.gz"

rm -rf "$BUILD/wine-${VERSION}" "$BUILD/wine-staging-${VERSION}"
log "extracting sources"
tar -xJf "$CACHE/wine-${VERSION}.tar.xz" -C "$BUILD"
tar -xzf "$CACHE/wine-staging-${VERSION}.tar.gz" -C "$BUILD"

staging_dir="$BUILD/wine-staging-${VERSION}"
wine_dir="$BUILD/wine-${VERSION}"
[[ -d "$staging_dir" ]] || die "staging source was not extracted"
[[ -d "$wine_dir" ]] || die "Wine source was not extracted"

patch_tool="$staging_dir/staging/patchinstall.py"
[[ -f "$patch_tool" ]] || patch_tool="$staging_dir/patches/patchinstall.sh"
[[ -f "$patch_tool" ]] || die "could not find wine-staging patchinstall"

log "applying Wine Staging ${VERSION} patches (log: $LOG)"
if [[ "$patch_tool" == *.py ]]; then
    python3 "$patch_tool" DESTDIR="$wine_dir" --all >>"$LOG" 2>&1 || {
        tail -n 40 "$LOG" >&2
        die "staging patches failed"
    }
else
    (cd "$staging_dir" && bash "$patch_tool" DESTDIR="$wine_dir" --all) >>"$LOG" 2>&1 || {
        tail -n 40 "$LOG" >&2
        die "staging patches failed"
    }
fi

log "configuring Wine Staging $VERSION"
configure_args=(--prefix="$PREFIX" --disable-tests)
if "$wine_dir/configure" --help 2>/dev/null | grep -q -- '--enable-win64'; then
    configure_args+=(--enable-win64)
elif "$wine_dir/configure" --help 2>/dev/null | grep -q -- '--enable-archs'; then
    configure_args+=(--enable-archs=x86_64)
fi
if ! (cd "$wine_dir" && ./configure "${configure_args[@]}") >>"$LOG" 2>&1; then
    tail -n 60 "$LOG" >&2
    die "configure failed; see $LOG"
fi

log "building with $JOBS job(s); this usually takes 20-60 minutes"
if ! (cd "$wine_dir" && make -j"$JOBS") >>"$LOG" 2>&1; then
    tail -n 60 "$LOG" >&2
    die "make failed; see $LOG"
fi

log "installing to $PREFIX"
if ! (cd "$wine_dir" && make install) >>"$LOG" 2>&1; then
    tail -n 60 "$LOG" >&2
    die "make install failed; see $LOG"
fi

actual="$("$PREFIX/bin/wine" --version 2>/dev/null || true)"
[[ "$actual" == "wine-$VERSION (Staging)" ]] || die "installed Wine reports '$actual', expected wine-$VERSION (Staging)"

rm -rf "$BUILD"
log "Wine Staging $VERSION installed at $PREFIX"
