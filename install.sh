#!/usr/bin/env bash
# Desktop Widget installer for desktop-widget@samvivan
set -euo pipefail

EXT="desktop-widget@samvivan"
EXT_DIR="${HOME}/.local/share/gnome-shell/extensions/${EXT}"
REPO="SamVivan1/samvivan-gnome-widget"
ZIP="${EXT}.shell-extension.zip"

usage() {
  cat <<EOF
Usage: install.sh [options]
  --uninstall   Uninstall extension
  --branch BR   Install the source of a branch instead of the latest release
  --force       Reinstall even if exists
  -h, --help    Show help
EOF
}

uninstall_mode=0
force=0
branch=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall) uninstall_mode=1; shift ;;
    --branch) branch="$2"; shift 2 ;;
    --force) force=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1"; usage; exit 1 ;;
  esac
done

if (( uninstall_mode )); then
  script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)"
  if [[ -x "$script_dir/uninstall.sh" ]]; then
    exec "$script_dir/uninstall.sh"
  fi
  if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions disable "$EXT" 2>/dev/null || true
  fi
  rm -rf "$EXT_DIR"
  echo "Uninstalled $EXT from $EXT_DIR"
  exit 0
fi

if [[ -d "$EXT_DIR" && $force -eq 0 ]]; then
  echo "Extension already installed: $EXT_DIR"
  echo "Run with --force to reinstall, or --uninstall to remove."
  exit 0
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [[ -z "$branch" && -f "metadata.json" && -f "extension.js" && -d "widgets" ]]; then
  echo "Using local repo as source..."
  SRCDIR="$(pwd)"
else
  for tool in curl unzip; do
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool is required"; exit 1; }
  done

  # Releases are tested and include compiled translations.
  url="https://github.com/${REPO}/releases/latest/download/${ZIP}"
  if [[ -n "$branch" ]]; then
    url="https://github.com/${REPO}/archive/refs/heads/${branch}.zip"
  fi

  echo "Downloading from $url"
  curl -fsSL "$url" -o "$WORK/download.zip"
  unzip -q "$WORK/download.zip" -d "$WORK/src"
  # The 1.0.0 release and branch archives wrap everything in one folder.
  metadata=$(find "$WORK/src" -maxdepth 2 -name metadata.json -print -quit)
  [[ -n "$metadata" ]] || { echo "The download contains no extension"; exit 1; }
  SRCDIR=$(dirname "$metadata")
fi

# Build the new copy first, so a failure leaves the installed version alone.
stage="$WORK/stage"
mkdir -p "$stage"
if [[ -f "$SRCDIR/install.sh" ]]; then
  # Source tree: take the runtime files only.
  for item in extension.js prefs.js logger.js workspaceIntegration.js metadata.json \
    stylesheet.css LICENSE lib widgets tools schemas; do
    cp -R "$SRCDIR/$item" "$stage/"
  done
  if [[ -d "$SRCDIR/locale" ]]; then
    cp -R "$SRCDIR/locale" "$stage/"
  fi
else
  # Release zip: already packaged.
  cp -R "$SRCDIR/." "$stage/"
fi

if [[ ! -d "$stage/locale" && -d "$SRCDIR/po" ]] && command -v msgfmt >/dev/null 2>&1; then
  for po in "$SRCDIR"/po/*.po; do
    lang_dir="$stage/locale/$(basename "$po" .po)/LC_MESSAGES"
    mkdir -p "$lang_dir"
    msgfmt -o "$lang_dir/desktop-widget.mo" "$po"
  done
fi

if command -v glib-compile-schemas >/dev/null 2>&1; then
  glib-compile-schemas "$stage/schemas/"
elif [[ ! -f "$stage/schemas/gschemas.compiled" ]]; then
  echo "glib-compile-schemas is required (package libglib2.0-bin or glib2-devel)"
  exit 1
fi

rm -rf "$EXT_DIR"
mkdir -p "$(dirname "$EXT_DIR")"
cp -R "$stage" "$EXT_DIR"

enabled=0
if command -v gnome-extensions >/dev/null 2>&1; then
  gnome-extensions disable "$EXT" 2>/dev/null || true
  if gnome-extensions enable "$EXT" 2>/dev/null; then
    enabled=1
  fi
fi

echo "--- Done ---"
echo "Installed to: $EXT_DIR"
echo "Calendar/Agenda events need: sudo apt install python3-gi gir1.2-ecal-2.0 gir1.2-edataserver-1.2 gir1.2-ical-3.0"
echo "  (Fedora: python3-gobject evolution-data-server; Arch: python-gobject evolution-data-server)"
if [[ "${XDG_SESSION_TYPE:-}" == "wayland" ]]; then
  echo "On Wayland, logout/login is required for GNOME Shell to load the new extension."
else
  echo "On X11, try: Alt+F2 → 'r' → Enter (or logout/login)."
fi
if (( ! enabled )); then
  echo "After that, turn it on with: gnome-extensions enable $EXT"
fi
