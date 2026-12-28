#!/usr/bin/env bash
# Install pinned scanners on a Linux x64 runner:
#
#   scripts/security/install-scanners.sh gitleaks syft trivy hadolint semgrep
#
# The one place scanner versions are set, so every workflow judges with the
# same ones. A floating version can add findings overnight and fail an
# unrelated pull request. To upgrade, change the version and the checksum
# (from the project's release page) together.
#
# Downloads are retried, because a 5xx from GitHub used to fail the whole
# check. Each file must match its checksum before it is installed.
set -euo pipefail

BIN="${INSTALL_DIR:-/usr/local/bin}"
RELEASES="https://github.com"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

fetch() { # <file> <sha256> <url>
  curl -sSfL --retry 5 --retry-all-errors --retry-delay 2 --connect-timeout 20 \
    "$3" -o "$tmp/$1"
  echo "$2  $tmp/$1" | sha256sum -c - >/dev/null || {
    echo "$1: the download does not match its pinned checksum" >&2
    exit 1
  }
}

archive() { # <binary> <sha256> <url>
  fetch "$1.tar.gz" "$2" "$3"
  tar -xzf "$tmp/$1.tar.gz" -C "$tmp" "$1"
  install -m 0755 "$tmp/$1" "$BIN/$1"
}

[[ $# -gt 0 ]] || {
  echo "usage: $0 <gitleaks|syft|trivy|hadolint|semgrep>..." >&2
  exit 2
}

for tool in "$@"; do
  case "$tool" in
    gitleaks)
      archive gitleaks 551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb \
        "$RELEASES/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz"
      gitleaks version
      ;;
    syft)
      archive syft 2a2e837a2c8d59ec9af5472ee22d3b04ee463c4e44476ecf993fd1e5ab6ebc7f \
        "$RELEASES/anchore/syft/releases/download/v1.51.0/syft_1.51.0_linux_amd64.tar.gz"
      syft version
      ;;
    trivy)
      archive trivy 8b4376d5d6befe5c24d503f10ff136d9e0c49f9127a4279fd110b727929a5aa9 \
        "$RELEASES/aquasecurity/trivy/releases/download/v0.70.0/trivy_0.70.0_Linux-64bit.tar.gz"
      trivy --version
      ;;
    hadolint)
      fetch hadolint 56de6d5e5ec427e17b74fa48d51271c7fc0d61244bf5c90e828aab8362d55010 \
        "$RELEASES/hadolint/hadolint/releases/download/v2.12.0/hadolint-Linux-x86_64"
      install -m 0755 "$tmp/hadolint" "$BIN/hadolint"
      hadolint --version
      ;;
    semgrep)
      # Onto PATH, not into .venv: `make sast` calls a bare `semgrep`.
      python -m pip install --retries 5 "semgrep==1.172.0"
      semgrep --version
      ;;
    *)
      echo "unknown scanner '$tool'" >&2
      exit 2
      ;;
  esac
done
