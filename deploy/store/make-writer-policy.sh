#!/usr/bin/env bash
# Usage: make-writer-policy.sh <project> [bucket]
# Prints the pipeline-writer policy for one project on stdout.
# bucket defaults to support-packs (support packs); use code-snapshots for source snapshots.
set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "usage: $0 <project> [bucket]" >&2
  exit 2
fi
project="$1"
bucket="${2:-support-packs}"
if ! [[ "$project" =~ ^[a-z0-9][a-z0-9._-]{0,99}$ ]]; then
  echo "invalid project name: must match ^[a-z0-9][a-z0-9._-]{0,99}\$" >&2
  exit 2
fi
if ! [[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]; then
  echo "invalid bucket name" >&2
  exit 2
fi
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The validated names contain no sed metacharacters other than '.', which is literal in the replacement.
sed -e "s/PROJECT/${project}/g" -e "s/BUCKET/${bucket}/g" "$here/policies/pipeline-writer.template.json"
