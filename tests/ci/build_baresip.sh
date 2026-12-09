#!/usr/bin/env bash
# Builds libre + baresip from source into a prefix, for the CI integration test
# (tests/integration_baresip.py). The versions are read from the Dockerfile, so CI
# always tests the baresip the container image ships.
#
# Usage:
#   tests/ci/build_baresip.sh [PREFIX]          build + install (default: $HOME/baresip)
#   tests/ci/build_baresip.sh --verify [PREFIX] only check an existing install
#   tests/ci/build_baresip.sh --print-versions  print "re=..." / "baresip=..." (for $GITHUB_OUTPUT)
#
# Build dependencies (Debian/Ubuntu, same as the Dockerfile's build stage):
#   build-essential cmake git pkg-config ca-certificates libavcodec-dev libavformat-dev
#   libavutil-dev libswscale-dev libavfilter-dev libavdevice-dev libasound2-dev
#   libv4l-dev libssl-dev zlib1g-dev
# fakevideo and aufile need nothing beyond that.
#
# The prefix needs no root rights. Binary and modules get an RPATH to PREFIX/lib, so
# they use this libre/libbaresip even if another one is installed (e.g. in /usr/local).
# The prefix path is compiled in (module and share paths): restore a cached prefix to
# the same path it was built in.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
DOCKERFILE="$ROOT/Dockerfile"
# the Dockerfile's modules + the fakes the integration test uses instead of hardware
MODULES=(account menu alsa v4l2 avcodec ctrl_tcp g711 fakevideo aufile)

dockerfile_arg() {
    local v
    v=$(sed -n "s/^ARG $1=\([^[:space:]]*\)[[:space:]]*$/\1/p" "$DOCKERFILE" | head -n1)
    [[ -n "$v" ]] || { echo "ARG $1 not found in $DOCKERFILE" >&2; exit 1; }
    printf '%s\n' "$v"
}

RE_VERSION=$(dockerfile_arg RE_VERSION)
BARESIP_VERSION=$(dockerfile_arg BARESIP_VERSION)

verify() {
    local prefix=$1 m missing=0 out
    for m in "${MODULES[@]}"; do
        if [[ ! -f "$prefix/lib/baresip/modules/$m.so" ]]; then
            echo "missing baresip module: $m" >&2
            missing=1
        fi
    done
    [[ -x "$prefix/bin/baresip" ]] || { echo "missing $prefix/bin/baresip" >&2; missing=1; }
    [[ -f "$prefix/share/baresip/ring.wav" ]] || { echo "missing ring.wav" >&2; missing=1; }
    [[ $missing -eq 0 ]] || return 1
    out=$(ldd "$prefix/bin/baresip" "$prefix"/lib/baresip/modules/*.so)
    if grep -q "not found" <<<"$out"; then
        grep "not found" <<<"$out" >&2
        return 1
    fi
    # must use the libre of this prefix, not one from the system
    if ! grep -E "libre\.so.* => $prefix/lib/" <<<"$out" >/dev/null; then
        echo "baresip does not load libre from $prefix/lib:" >&2
        grep "libre\.so" <<<"$out" >&2 || true
        return 1
    fi
    # "baresip -h" exits with 254; only its version line matters
    out=$("$prefix/bin/baresip" -h 2>&1 || true)
    grep -q "^baresip $BARESIP_VERSION " <<<"$out" || {
        echo "unexpected baresip version: ${out%%$'\n'*}" >&2; return 1; }
    echo "OK: baresip $BARESIP_VERSION / re $RE_VERSION in $prefix with modules: ${MODULES[*]}"
}

case "${1:-}" in
    --print-versions)
        printf 're=%s\nbaresip=%s\n' "$RE_VERSION" "$BARESIP_VERSION"
        exit 0 ;;
    --verify)
        verify "${2:-$HOME/baresip}"
        exit ;;
    -h|--help)
        sed -n '2,20p' "$0"
        exit 0 ;;
esac

PREFIX=${1:-$HOME/baresip}
mkdir -p "$PREFIX"
PREFIX=$(cd "$PREFIX" && pwd)
JOBS=$(nproc 2>/dev/null || echo 2)
SRC=$(mktemp -d "${TMPDIR:-/tmp}/baresip-build.XXXXXX")
trap 'rm -rf "$SRC"' EXIT

echo "building re $RE_VERSION + baresip $BARESIP_VERSION -> $PREFIX ($JOBS jobs)"
COMMON=(-DCMAKE_BUILD_TYPE=Release
        -DCMAKE_INSTALL_PREFIX="$PREFIX"
        -DCMAKE_INSTALL_LIBDIR=lib
        -DCMAKE_PREFIX_PATH="$PREFIX"
        -DCMAKE_INSTALL_RPATH="$PREFIX/lib")
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"

git clone --quiet --depth 1 --branch "$RE_VERSION" https://github.com/baresip/re.git "$SRC/re"
cmake -S "$SRC/re" -B "$SRC/re/build" "${COMMON[@]}"
cmake --build "$SRC/re/build" -j"$JOBS"
cmake --install "$SRC/re/build"

git clone --quiet --depth 1 --branch "$BARESIP_VERSION" https://github.com/baresip/baresip.git "$SRC/baresip"
modlist=$(IFS=';'; echo "${MODULES[*]}")
cmake -S "$SRC/baresip" -B "$SRC/baresip/build" "${COMMON[@]}" -DMODULES="$modlist"
cmake --build "$SRC/baresip/build" -j"$JOBS"
cmake --install "$SRC/baresip/build"

# fail if a module was silently skipped (avcodec needs avfilter+avdevice)
verify "$PREFIX"
