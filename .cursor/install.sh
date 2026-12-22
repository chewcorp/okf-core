#!/usr/bin/env bash
# Set up a Cursor cloud agent so that `just ci` runs.
set -euo pipefail

sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq just python3-venv
just install
