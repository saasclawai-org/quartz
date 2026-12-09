#!/usr/bin/env bash
# Quartz Bridge — one-line installer for Helium hotspots
#
# Usage:
#   curl -sSL https://quartz.preview.saasclaw.ai/bridge-install.sh | bash
#
# Or with options:
#   curl -sSL https://quartz.preview.saasclaw.ai/bridge-install.sh | bash -s -- --gateway quartz.preview.saasclaw.ai --region US915
#
# This script downloads the bridge code from the Quartz server and runs
# the full installer. No need to scp files manually.
set -euo pipefail

BRIDGE_URL="https://quartz.preview.saasclaw.ai/quartz-bridge.tar.gz"
TMP_DIR=$(mktemp -d)

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

info()  { echo -e "${CYAN}[INFO]${NC} $1"; }
ok()    { echo -e "${GREEN}[OK]${NC} $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

# Must be root
[ "$(id -u)" -eq 0 ] || { error "Run as root: curl -sSL https://quartz.preview.saasclaw.ai/bridge-install.sh | sudo bash"; }

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║     Quartz Bridge Installer for Helium    ║"
echo "║         Hotspot Hardware                  ║"
echo "╚══════════════════════════════════════════╝"
echo ""

# ---------------------------------------------------------------------------
# 1. Check for curl/wget and download the bridge code
# ---------------------------------------------------------------------------
info "Downloading Quartz Bridge from quartz.preview.saasclaw.ai..."

if command -v curl >/dev/null 2>&1; then
    curl -sSL -o "$TMP_DIR/quartz-bridge.tar.gz" "$BRIDGE_URL"
elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$TMP_DIR/quartz-bridge.tar.gz" "$BRIDGE_URL"
else
    error "Neither curl nor wget found. Install one: opkg install curl (OpenWrt) or apt install curl (Debian)"
fi

if [ ! -s "$TMP_DIR/quartz-bridge.tar.gz" ]; then
    error "Download failed — file is empty. Check your internet connection."
fi

ok "Downloaded $(ls -la "$TMP_DIR/quartz-bridge.tar.gz" | awk '{print $5}') bytes"

# ---------------------------------------------------------------------------
# 2. Extract
# ---------------------------------------------------------------------------
info "Extracting..."
tar xzf "$TMP_DIR/quartz-bridge.tar.gz" -C "$TMP_DIR"
ok "Extracted to $TMP_DIR"

# ---------------------------------------------------------------------------
# 3. Run the installer
# ---------------------------------------------------------------------------
BRIDGE_DIR="$TMP_DIR/quartz/bridge"

if [ ! -f "$BRIDGE_DIR/install.sh" ]; then
    error "Installer not found in downloaded package. Expected: $BRIDGE_DIR/install.sh"
fi

ok "Running installer..."
echo ""

# Pass through any arguments
exec bash "$BRIDGE_DIR/install.sh" "$@"