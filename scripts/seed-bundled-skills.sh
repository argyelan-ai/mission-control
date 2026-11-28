#!/usr/bin/env bash
# Copy MC's bundled text-only skills (skills/<name>/ in this repo) into the
# skills library (~/.mc/skills/<name>/), so they show up in Settings ->
# Skills and can be assigned to agents like any other skill.
#
# Never overwrites: a skill that already exists in the library is left
# alone (the operator may have edited it). Delete the library folder to get
# the bundled version again on the next run. Called by setup.sh (install
# and update); safe to run by hand any time.
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src_root="${repo_dir}/skills"
lib_root="${MC_SKILLS_LIBRARY:-${HOME}/.mc/skills}"

[ -d "$src_root" ] || exit 0
mkdir -p "$lib_root"

for src in "$src_root"/*/; do
  [ -f "${src}SKILL.md" ] || continue
  name="$(basename "$src")"
  dest="${lib_root}/${name}"
  if [ -e "$dest" ]; then
    echo "  skill ${name}: already in the library, left as is"
    continue
  fi
  cp -R "${src%/}" "$dest"
  echo "  skill ${name}: added to the library"
done
