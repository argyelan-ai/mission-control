"""Repo-binding guard for delegations (incident 2026-09: three cards without
`mc delegate --repo` whose descriptions named concrete file locations;
the worker landed in the shared ad-hoc workspace clone instead of the
system repo, and the work was worthless).

The guard only fires when TWO things come together:

  1. The delegation names a concrete file location (`path/file.py:123`)
     — that is the evidence that the work depends on OUR codebase and
     not on an ad-hoc clone.
  2. Neither an explicit repo nor a project **with an effective
     repo binding** carries the binding. A bare `project_id` is NOT
     enough: of the 13 projects on the board, 9 carry no GitHub repo
     (measured 2026-09-16), and there the work lands in the same shared
     ad-hoc clone — exactly the case the guard is meant to prevent.

Research and content cards typically name no file locations and
therefore pass through untouched. Bare file names without a directory
(`Composer.tsx`) deliberately do NOT count as a file location — without a
directory they are ambiguous and also occur in prose.

Measurement on the existing cards (all 939 cards of the board, 2026-09-16): 70 cards name
a file location; of those, 3 carry a `repo_id` and 1 a `project_id`, the
remaining 66 nothing at all. So only the 3 with `repo_id` are effectively bound;
**67** name a file location without an effective binding. Exactly **one** card is
bound today solely through a project whose project carries no GitHub repo
— so on this data the fix blocks one card, not
none. Project inheritance saves almost nothing: of the 52 subcards
among the 67, only 2 bind at all through an effective parent repo, the
other 50 hang on parents without any binding. Of the 13 projects on the
board, 9 carry no GitHub repo, and those 9 hold 46 cards — the
reason why "has a project" does not pass as a binding.
"""

from __future__ import annotations

import re

# directory/file-extension:line — the directory prefix is MANDATORY, because a
# bare file name does not make the location unambiguous.
# Extension whitelist instead of "anything after the dot": prevents false hits
# on dates (`16.09.2026`), versions (`3.5`), process names
# (`.tmux.sock`) and sentence periods followed by a number.
# The lookbehind forbids a preceding word character or a dot,
# so `.../foo/bar.py:12` does not yield a partial match; a leading slash
# (absolute location `/workspace/repo/app/x.py:12`) stays allowed.
FILE_REFERENCE_RE: re.Pattern[str] = re.compile(
    r"(?<![\w.-])"
    r"(?:[\w.-]+/)+[\w.-]+\.(?:py|ts|tsx|js|jsx|mjs|md|sh|bash|yml|yaml|json"
    r"|toml|go|rs|java|rb|css|scss|html|sql|cfg|ini)"
    r":\d+\b"
)


def find_file_references(*texts: str | None) -> list[str]:
    """All file locations (`path/file.ext:LINE`) in the given texts."""
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        found.extend(FILE_REFERENCE_RE.findall(text))
    return found


def project_binds_repo(project) -> bool:
    """Does this project carry an EFFECTIVE repo binding?

    A bare `project_id` is not enough: a project without a GitHub repo
    (both fields empty) inherits no binding, only the shared
    ad-hoc clone — exactly the case the guard is meant to prevent. Both
    fields are checked, because `repo_registry.apply_repo_link` sets them together
    and older cards may carry only the legacy field.
    """
    if project is None:
        return False
    return bool(getattr(project, "github_repo_name", None)) or (
        getattr(project, "repo_id", None) is not None
    )


def enforce_repo_binding(
    *,
    title: str | None,
    description: str | None,
    repo_bound: bool,
    waiver_reason: str | None,
) -> list[str]:
    """Reject a delegation that names file locations but binds no repo.

    `repo_bound` sums up ALL the ways the binding can come about —
    explicit repo, inherited project, or a parent with a
    project. The caller decides that BEFORE this call, because only it knows
    the inheritance; only the rule lives here.

    `waiver_reason` is the deliberate way out: whoever knows the card needs no
    repo (research, docs, foreign repo) marks that explicitly instead of
    bypassing the rule. The reason must not be empty — an empty reason
    is no marking.

    Returns: the file locations found (for the caller's audit
    comment). Raises HTTPException(422) if the binding is missing.
    """
    references = find_file_references(title, description)
    if repo_bound or waiver_reason or not references:
        return references

    from fastapi import HTTPException

    listed = ", ".join(references[:3])
    if len(references) > 3:
        listed += f" and {len(references) - 3} more"
    raise HTTPException(
        status_code=422,
        detail=(
            f"This card names concrete file locations ({listed}) but is "
            "not bound to a repo — the work would otherwise land in the shared "
            "ad-hoc clone instead of the codebase. Set --repo <slug|uuid>, a "
            "project_id, or attach the card to a parent with a project. If the "
            "absence is deliberate (research, docs, work in another repo), "
            "mark it explicitly with --no-repo-reason '<reason>'."
        ),
    )
