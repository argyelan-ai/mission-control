#!/usr/bin/env bash
# Copy MC's bundled text-only skills (skills/<name>/ in this repo) into the
# skills library (~/.mc/skills/<name>/), so they show up in Settings ->
# Skills and can be assigned to agents like any other skill.
#
# The library remembers what was copied: .bundled-skills.txt holds one line
# "<name> <checksum of the copied version>" per bundled skill. With that:
#   - new skill                  -> added
#   - copy untouched since then  -> follows a newer bundled version (updated)
#   - copy edited by you         -> never overwritten (left as is)
#   - copy you deleted           -> not added again. To get it back, delete
#                                   its line in .bundled-skills.txt.
# Called by setup.sh (install and update); safe to run by hand any time.
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src_root="${MC_BUNDLED_SKILLS_SRC:-${repo_dir}/skills}"
lib_root="${MC_SKILLS_LIBRARY:-${HOME}/.mc/skills}"
state="${lib_root}/.bundled-skills.txt"

[ -d "$src_root" ] || exit 0
mkdir -p "$lib_root"
touch "$state"

_sha() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum; else shasum -a 256; fi
}

# Checksum of a skill folder: every file's relative path and content.
tree_sum() {
  (cd "$1" && find . -type f -print | LC_ALL=C sort | while IFS= read -r f; do
    printf '%s ' "$f"
    _sha < "$f"
  done) | _sha | cut -d' ' -f1
}

recorded() {  # recorded checksum for a name, empty if none
  awk -v n="$1" '$1 == n { print $2 }' "$state" | tail -n 1
}

record() {  # set the line for a name
  local tmp
  tmp="$(mktemp "${state}.XXXXXX")"
  awk -v n="$1" '$1 != n' "$state" > "$tmp"
  printf '%s %s\n' "$1" "$2" >> "$tmp"
  mv "$tmp" "$state"
}

for src in "$src_root"/*/; do
  [ -f "${src}SKILL.md" ] || continue
  name="$(basename "$src")"
  dest="${lib_root}/${name}"
  src_sum="$(tree_sum "$src")"
  seen="$(recorded "$name")"

  if [ ! -e "$dest" ]; then
    if [ -n "$seen" ]; then
      echo "  skill ${name}: removed from the library earlier, not added again"
      continue
    fi
    cp -R "${src%/}" "$dest"
    record "$name" "$src_sum"
    echo "  skill ${name}: added to the library"
    continue
  fi

  dest_sum="$(tree_sum "$dest")"
  if [ "$dest_sum" = "$src_sum" ]; then
    [ "$seen" = "$src_sum" ] || record "$name" "$src_sum"
    echo "  skill ${name}: up to date"
  elif [ -n "$seen" ] && [ "$dest_sum" = "$seen" ]; then
    # Untouched copy of an older bundled version -> replace it.
    tmp_dest="$(mktemp -d "${lib_root}/.${name}.XXXXXX")"
    cp -R "${src%/}/." "$tmp_dest/"
    rm -rf "$dest"
    mv "$tmp_dest" "$dest"
    record "$name" "$src_sum"
    echo "  skill ${name}: updated to the bundled version"
  else
    echo "  skill ${name}: already in the library (changed by you), left as is"
  fi
done
