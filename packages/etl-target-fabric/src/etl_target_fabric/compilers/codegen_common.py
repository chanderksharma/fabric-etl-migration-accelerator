"""Naming and literal rules shared by the Fabric code generators.

Source metadata (node IDs, variable names, values) is untrusted. Everything that
becomes a Python identifier, an M step name, or a pipeline expression goes through
these helpers so hostile input cannot change the structure of generated code.
"""

from __future__ import annotations

import builtins
import keyword
import re

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_UNSAFE_CHARACTERS = re.compile(r"[^A-Za-z0-9_]+")
_NON_ALPHANUMERIC = re.compile(r"[^A-Za-z0-9]+")
_PIPELINE_SPECIAL_AT = re.compile(r"^@+|@+(?=\{)")

# Names the generated notebooks bind at runtime; a source variable must not shadow them.
NOTEBOOK_RUNTIME_NAMES = frozenset(
    {
        "F",
        "Window",
        "spark",
        "notebookutils",
        "mssparkutils",
        "display",
        "source_paths",
        "transform_bindings",
        "workflow_vars",
        "selected_session",
    }
)
PYTHON_RESERVED_NAMES = frozenset(
    {*keyword.kwlist, *keyword.softkwlist, *dir(builtins), *NOTEBOOK_RUNTIME_NAMES}
)
M_KEYWORDS = frozenset(
    {
        "and",
        "as",
        "each",
        "else",
        "error",
        "false",
        "if",
        "in",
        "is",
        "let",
        "meta",
        "not",
        "null",
        "or",
        "otherwise",
        "section",
        "shared",
        "then",
        "true",
        "try",
        "type",
    }
)


_GENERATED_NAME_CONFLICTS = frozenset(
    {
        *keyword.kwlist,
        *M_KEYWORDS,
        *(name for name in NOTEBOOK_RUNTIME_NAMES if name.islower()),
    }
)


def avoid_reserved(name: str) -> str:
    """Suffix a lowercase generated name that collides with a Python/M keyword or runtime name."""
    return f"{name}_" if name in _GENERATED_NAME_CONFLICTS else name


def is_plain_identifier(value: str) -> bool:
    """Return True for ASCII ``[A-Za-z_][A-Za-z0-9_]*`` names."""
    return _IDENTIFIER.fullmatch(value) is not None


def safe_identifier(
    value: str, *, fallback: str = "stage", collapse_underscores: bool = False
) -> str:
    """Collapse arbitrary text into a lowercase identifier that is never a keyword.

    ``collapse_underscores`` also folds runs of underscores into one, which is the
    spelling the Alteryx compiler has always used for its DataFrame/query names.
    """
    unsafe = _NON_ALPHANUMERIC if collapse_underscores else _UNSAFE_CHARACTERS
    cleaned = unsafe.sub("_", value).strip("_").casefold()
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"{fallback}_{cleaned}"
    return avoid_reserved(cleaned)


def safe_suffix(value: str) -> str:
    """Make an untrusted node ID safe to append to an identifier."""
    cleaned = _UNSAFE_CHARACTERS.sub("_", value).strip("_")
    return cleaned or "node"


def unique_name(base: str, used: set[str], suffix: str) -> str:
    """Return ``base`` or ``base_<suffix>``, extended until unused, and record it."""
    candidate = base if base not in used else f"{base}_{safe_suffix(suffix)}"
    while candidate in used:
        candidate = f"{candidate}_s"
    used.add(candidate)
    return candidate


def unique_numbered_name(base: str, used: set[str]) -> str:
    """Return ``base`` or ``base_<n>`` (n >= 2), the first unused, and record it.

    The IR compiler numbers its helper steps/variables this way; the Alteryx compiler
    uses :func:`unique_name` (node-ID suffix). Both spellings are part of the generated
    artifacts, so they stay separate.
    """
    candidate = base
    suffix = 1
    while candidate in used:
        suffix += 1
        candidate = f"{base}_{suffix}"
    used.add(candidate)
    return candidate


def split_top_level_arguments(
    content: str, quotes: frozenset[str] = frozenset({'"'})
) -> tuple[list[str], bool]:
    """Split call arguments on commas outside parentheses and quoted text.

    Returns the stripped arguments and whether quotes and parentheses were balanced.
    """
    arguments: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    for index, character in enumerate(content):
        if quote is not None:
            if character == quote:
                quote = None
            continue
        if character in quotes:
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            arguments.append(content[start:index].strip())
            start = index + 1
    arguments.append(content[start:].strip())
    return arguments, quote is None and depth == 0


def parameter_name(raw: str) -> str:
    """Map a source workflow variable (``$$Name``) to a notebook/pipeline parameter name.

    Valid identifiers keep their spelling so existing parameter bindings still work.
    Anything else is sanitised, and names that would shadow Python or notebook runtime
    bindings get a ``param_`` prefix. Returns an empty string for an empty name.
    """
    name = raw.lstrip("$")
    if not name:
        return ""
    if not is_plain_identifier(name):
        name = safe_identifier(name, fallback="param")
    if name in PYTHON_RESERVED_NAMES:
        name = f"param_{name}"
    return name


def pipeline_literal(value: str) -> str:
    """Keep a pipeline string literal from being evaluated as an expression.

    Pipelines evaluate a leading ``@`` and ``@{...}`` interpolation anywhere in a string,
    and read ``@@`` as a literal ``@``. Doubling every leading ``@`` run and every run directly
    before ``{`` keeps the value literal.
    """
    return _PIPELINE_SPECIAL_AT.sub(lambda match: match.group(0) * 2, value)


__all__ = [
    "M_KEYWORDS",
    "NOTEBOOK_RUNTIME_NAMES",
    "PYTHON_RESERVED_NAMES",
    "avoid_reserved",
    "is_plain_identifier",
    "parameter_name",
    "pipeline_literal",
    "safe_identifier",
    "safe_suffix",
    "split_top_level_arguments",
    "unique_name",
    "unique_numbered_name",
]
