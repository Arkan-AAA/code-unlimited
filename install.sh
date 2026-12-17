#!/usr/bin/env bash
# Code Unlimited installer for Linux.
#
#   curl -fsSL https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.sh | bash
#
# Options: --version vX.Y.Z  --no-autostart  --no-path  --uninstall  --help
set -euo pipefail

REPO="Arkan-AAA/code-unlimited"
VERSION="${CU_VERSION:-}"
NO_AUTOSTART=0
NO_PATH=0
UNINSTALL=0

usage() {
  cat <<'EOF'
Code Unlimited installer for Linux

usage: install.sh [options]

options:
  --version vX.Y.Z   install a specific release (default: latest)
  --no-autostart     do not install/enable the systemd user unit
  --no-path          do not touch shell rc files (~/.profile, ~/.bashrc, ...)
  --uninstall        remove code-unlimited (OpenCode itself and chats are kept)
  -h, --help         show this help

environment overrides:
  CU_VERSION, CU_HOME, CU_DATA_HOME, CU_CONFIG_HOME, CU_BIN_DIR, CU_OPENCODE_DATA,
  CU_LISTEN_PORT, CU_USQUE_PORT, CU_CONTROL_PORT, CU_REAL_BIN
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version)
      if [ $# -lt 2 ]; then
        echo "install.sh: --version needs a value (for example --version v0.1.0)" >&2
        exit 2
      fi
      VERSION="$2"
      shift 2
      ;;
    --version=*) VERSION="${1#*=}"; shift ;;
    --no-autostart) NO_AUTOSTART=1; shift ;;
    --no-path) NO_PATH=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "install.sh: python3 (>= 3.10) is required" >&2
  exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "install.sh: python3 >= 3.10 is required (found $("$PY" --version 2>&1))" >&2
  exit 1
fi

HOME_DIR="${CU_HOME:-${HOME:-}}"
if [ -z "$HOME_DIR" ]; then
  echo "install.sh: HOME is not set" >&2
  exit 1
fi
DATA_DIR="${CU_DATA_HOME:-$HOME_DIR/.local/share/code-unlimited}"

# Offline uninstall: use the already installed package when present.
if [ "$UNINSTALL" = 1 ] && [ -f "$DATA_DIR/app/code_unlimited/installer.py" ]; then
  PYTHONPATH="$DATA_DIR/app${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m code_unlimited.installer --uninstall
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "install.sh: curl is required" >&2
  exit 1
fi

if [ -z "$VERSION" ]; then
  final_url="$(curl -fsSL -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest" || true)"
  tag="${final_url##*/}"
  case "$tag" in
    v[0-9]*)
      VERSION="$tag"
      ;;
    *)
      echo "install.sh: could not resolve the latest GitHub release" >&2
      echo "  (pass --version v0.1.0 to pin a release)" >&2
      exit 1
      ;;
  esac
else
  case "$VERSION" in
    v[0-9]*) ;;
    [0-9]*) VERSION="v$VERSION" ;;
    *) echo "install.sh: bad --version value: $VERSION" >&2; exit 2 ;;
  esac
fi

ver="${VERSION#v}"
asset="code-unlimited-${ver}.tar.gz"
base="https://github.com/$REPO/releases/download/$VERSION"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/code-unlimited-install.XXXXXX")"
cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT

echo "code-unlimited installer: fetching $asset ($VERSION)"
curl -fsSL --retry 3 --retry-delay 2 -o "$TMP_DIR/$asset" "$base/$asset"
curl -fsSL --retry 3 --retry-delay 2 -o "$TMP_DIR/SHA256SUMS" "$base/SHA256SUMS"

expected="$(awk -v a="$asset" '$2 == a || $2 == "*" a { print tolower($1); exit }' "$TMP_DIR/SHA256SUMS")"
if [ -z "$expected" ]; then
  echo "install.sh: $asset is not listed in SHA256SUMS" >&2
  exit 1
fi
actual="$("$PY" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())' "$TMP_DIR/$asset")"
if [ "$actual" != "$expected" ]; then
  echo "install.sh: SHA-256 mismatch for $asset" >&2
  echo "  expected: $expected" >&2
  echo "  actual:   $actual" >&2
  exit 1
fi

mkdir -p "$TMP_DIR/src"
tar --no-same-owner -xzf "$TMP_DIR/$asset" -C "$TMP_DIR/src"
if [ ! -f "$TMP_DIR/src/code_unlimited/installer.py" ]; then
  echo "install.sh: unexpected archive layout (code_unlimited/installer.py is missing)" >&2
  exit 1
fi

export PYTHONPATH="$TMP_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
if [ "$UNINSTALL" = 1 ]; then
  "$PY" -m code_unlimited.installer --uninstall
else
  args=(--source "$TMP_DIR/src")
  if [ "$NO_AUTOSTART" = 1 ]; then
    args+=(--no-autostart)
  fi
  if [ "$NO_PATH" = 1 ]; then
    args+=(--no-path)
  fi
  "$PY" -m code_unlimited.installer "${args[@]}"
fi
