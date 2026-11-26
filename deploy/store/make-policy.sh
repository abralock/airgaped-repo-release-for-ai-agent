#!/usr/bin/env bash
# Usage: make-policy.sh <tool-reader|retention-admin> [bucket]
# Prints the store policy for snapshot-mcp (tool-reader) or the retention job
# (retention-admin) on stdout. bucket defaults to support-packs (support packs); use
# code-snapshots for source snapshots. Pipeline writers: make-writer-policy.sh.
set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "usage: $0 <tool-reader|retention-admin> [bucket]" >&2
  exit 2
fi
role="$1"
bucket="${2:-support-packs}"
case "$role" in
  tool-reader|retention-admin) ;;
  *) echo "unknown role: $role (tool-reader or retention-admin)" >&2; exit 2 ;;
esac
if ! [[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]; then
  echo "invalid bucket name" >&2
  exit 2
fi
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sed "s/BUCKET/${bucket}/g" "$here/policies/${role}.template.json"
