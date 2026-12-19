#!/usr/bin/env bash
# host_ci_config.sh — shared identity resolver for the host-side CI self-heal
# stack (janitor tick, installers, heartbeat). Sourced, never executed.
#
# The stack's scripts run OUTSIDE any checkout context (launchd agents with a
# minimal environment), so every repo-specific value must be resolved at
# runtime from the consuming repo's own .hstack.yaml — located relative to the
# script that sourced this file — never hardcoded (canonical templates carry
# no donor tokens). Every failure is LOUD and names the missing piece.
#
# Contract: the caller sets HOST_CI_SCRIPT_DIR (its own script dir), then calls
# resolve_host_ci_config. On success these are set:
#   HOST_CI_REPO_ROOT            repo root (parent of the script dir)
#   HOST_CI_REPO                 owner/name GitHub slug   (repo.github)
#   HOST_CI_SLUG                 short repo slug          (repo.slug)
#   HOST_CI_GH_USER              gh keyring account: repo.github_login when
#                                set (org-owned repos authenticating as a
#                                service account), else the owner half
#   HOST_CI_LABEL_PREFIX         launchd label prefix: com.<slug>.
#   HOST_CI_RUNNER_PLIST_OWNERS  runner-plist roster (host_ci.runner_plist_owners)
#   HOST_CI_ENV_PREFIX           uppercased repo.env_var_prefix (e.g. HSTACK,
#                                QTP) — the namespace the consumer scripts build
#                                their OPERATIONAL override env-var names from
#                                (<PREFIX>_HOST_JANITOR_*, <PREFIX>_CI_HEARTBEAT_STATE_DIR)
#                                so the SAME canonical bytes honor each consumer's
#                                own override contract on adoption. An install
#                                that cannot resolve a prefix (pre-parameterization
#                                or env-only, no .hstack.yaml) defaults to HSTACK,
#                                reproducing the pre-PR literal-HSTACK_* behavior.
# Env overrides (HSTACK_HOST_CI_REPO / _SLUG / _GH_USER /
# _RUNNER_PLIST_OWNERS / _ENV_PREFIX) win over the file — for tests and for
# fleets whose runtime identity differs from the checked-in one — and are
# validated with the same rigor. These identity-INPUT bootstrap overrides stay
# HSTACK_*-namespaced (the meta-tool's own fixed namespace): they must be
# readable BEFORE the consumer's env_var_prefix is known, so they cannot
# themselves be prefixed. Only the OPERATIONAL override seams the consumer
# scripts read AFTER resolution carry the derived <PREFIX>.

# _host_ci_parse_identity_file — the block-scoped identity extraction, factored
# out so BOTH callers share one parser: full identity resolution below, and
# ``resolve_runner_pool_env_prefix``, which needs repo.env_var_prefix ALONE. A
# launchd-started family member (runner-maintain, the healer and their
# installers) has no checkout context and never resolves identity, yet must land
# on the SAME prefix as the heartbeat that spawned it or the pool splits in two
# (hstack#1508 review HIGH). Prints five lines: github, slug, github_login,
# host_ci.runner_plist_owners, env_var_prefix.
#
# The parser is ONE Python program fed to ``python3 -`` on stdin, assembled from
# the ``_host_ci_py_*`` emitters below in definition order — one emitter per
# responsibility (reading, scalar decoding, mapping entries, block children,
# anchors and merges, block lookup, identity-shape checks). It stays inside THIS
# file rather than a sibling ``.py``: consumers and tests copy host_ci_config.sh
# on its own and source it, so the parser must travel with it.
_host_ci_parse_identity_file() {
  _host_ci_identity_parser_source | python3 - "$1"
}

_host_ci_identity_parser_source() {
  _host_ci_py_read_lines
  _host_ci_py_strip_comment
  _host_ci_py_escape_table
  _host_ci_py_numeric_escape
  _host_ci_py_decode_escape
  _host_ci_py_double_quoted_scalar
  _host_ci_py_scalar
  _host_ci_py_mapping_delimiter
  _host_ci_py_mapping_entry
  _host_ci_py_split_top_level
  _host_ci_py_inline_mapping
  _host_ci_py_line_shape
  _host_ci_py_deeper_child
  _host_ci_py_merge_sequence_item
  _host_ci_py_merge_sequence
  _host_ci_py_read_direct_child
  _host_ci_py_direct_children
  _host_ci_py_top_level_headers
  _host_ci_py_anchor_target
  _host_ci_py_merge_values
  _host_ci_py_merge_sources
  _host_ci_py_expand_merges
  _host_ci_py_mapping_at
  _host_ci_py_block_mapping
  _host_ci_py_emit_identity
}

_host_ci_py_read_lines() {
  cat <<'PY'
import re
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        lines = handle.read().splitlines()
except Exception as exc:
    print(f"host_ci_config: cannot read {sys.argv[1]}: {exc}", file=sys.stderr)
    sys.exit(1)

PY
}

_host_ci_py_strip_comment() {
  cat <<'PY'

def strip_comment(value: str) -> str:
    quote = None
    escaped = False
    out = []
    # YAML treats `#` as a comment ONLY at the start of the scalar or when
    # preceded by whitespace; `owner/repo#prod` keeps the `#` literally. Track
    # whether the previous emitted character was whitespace (start-of-scalar
    # counts) so an unquoted mid-token `#` is not wrongly truncated.
    prev_ws = True
    for char in value:
        if quote == '"' and escaped:
            escaped = False
            out.append(char)
            prev_ws = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            out.append(char)
            prev_ws = False
            continue
        if char in "\"'":
            quote = None if quote == char else (char if quote is None else quote)
        if char == "#" and quote is None and prev_ws:
            break
        out.append(char)
        prev_ws = char.isspace()
    return "".join(out).strip()

PY
}

# The escape set defined for YAML double-quoted scalars: single-character
# escapes, and the hex widths of the numeric \x / \u / \U forms.
_host_ci_py_escape_table() {
  cat <<'PY'

DOUBLE_QUOTED_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
DOUBLE_QUOTED_WIDTHS = {"x": 2, "u": 4, "U": 8}

PY
}

_host_ci_py_numeric_escape() {
  cat <<'PY'

def numeric_escape(raw: str, index: int, escape: str, width: int, value: str) -> str:
    """Decode the \\x / \\u / \\U escape whose letter sits at ``raw[index]``."""
    digits = raw[index + 1 : index + 1 + width]
    if len(digits) != width or re.fullmatch(r"[0-9A-Fa-f]+", digits) is None:
        raise ValueError(
            f"invalid YAML \\{escape} escape in double-quoted scalar {value!r}"
        )
    codepoint = int(digits, 16)
    if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        raise ValueError(
            f"invalid Unicode scalar U+{codepoint:04X} in double-quoted scalar {value!r}"
        )
    return chr(codepoint)

PY
}

# One backslash escape of a double-quoted scalar: ``raw[index]`` is the character
# after the backslash. Returns the decoded text and the index just past it.
_host_ci_py_decode_escape() {
  cat <<'PY'

def decode_escape(raw: str, index: int, value: str) -> "tuple[str, int]":
    if index >= len(raw):
        raise ValueError(f"trailing escape in double-quoted scalar {value!r}")
    escape = raw[index]
    if escape in DOUBLE_QUOTED_ESCAPES:
        return DOUBLE_QUOTED_ESCAPES[escape], index + 1
    width = DOUBLE_QUOTED_WIDTHS.get(escape)
    if width is None:
        raise ValueError(
            f"unsupported YAML escape \\{escape} in double-quoted scalar {value!r}"
        )
    return numeric_escape(raw, index, escape, width, value), index + width + 1

PY
}

_host_ci_py_double_quoted_scalar() {
  cat <<'PY'

def double_quoted_scalar(value: str) -> str:
    """Decode the escape set defined for YAML double-quoted scalars."""
    raw = value[1:-1]
    result = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char != "\\":
            result.append(char)
            index += 1
            continue
        decoded, index = decode_escape(raw, index + 1, value)
        result.append(decoded)
    return "".join(result)

PY
}

_host_ci_py_scalar() {
  cat <<'PY'

def scalar(raw: str) -> str:
    value = strip_comment(raw)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == '"':
            return double_quoted_scalar(value)
        # YAML single-quoted scalars use a doubled apostrophe and otherwise
        # treat backslashes literally (unlike Python string literals).
        return value[1:-1].replace("''", "'")
    yaml_keyword = value.casefold()
    if yaml_keyword in {"null", "~"}:
        raise ValueError(
            f"unquoted YAML null {value!r} is not a string; quote it only if the literal text is intended"
        )
    if yaml_keyword in {"true", "false", "yes", "no", "on", "off"}:
        raise ValueError(
            f"unquoted YAML boolean {value!r} is not a string; quote it only if the literal text is intended"
        )
    return value

PY
}

# The index of the first unquoted ``:`` in a mapping entry, plus the quote still
# open at that point (or at the end of the entry when no delimiter was found).
_host_ci_py_mapping_delimiter() {
  cat <<'PY'

def mapping_delimiter(raw: str) -> "tuple[int | None, str | None]":
    quote = None
    escaped = False
    delimiter = None
    for index, char in enumerate(raw):
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if char in "\"'":
            quote = None if quote == char else (char if quote is None else quote)
            continue
        if char == ":" and quote is None:
            delimiter = index
            break
    return delimiter, quote

PY
}

_host_ci_py_mapping_entry() {
  cat <<'PY'

def mapping_entry(raw: str, context: str) -> tuple[str, str]:
    """Parse one simple YAML mapping entry, including quoted keys."""
    delimiter, quote = mapping_delimiter(raw)
    if delimiter is None or quote is not None:
        raise ValueError(f"invalid mapping entry in {context}: {raw!r}")
    raw_key = raw[:delimiter].strip()
    if not raw_key:
        raise ValueError(f"empty mapping key in {context}")
    if raw_key[0] in "\"'":
        key = scalar(raw_key)
    elif raw_key == "<<" or re.fullmatch(r"[A-Za-z0-9_.-]+", raw_key):
        key = raw_key
    else:
        raise ValueError(
            f"unsupported mapping key {raw_key!r} in {context}; "
            "use a plain or quoted scalar key"
        )
    if not key:
        raise ValueError(f"empty mapping key in {context}")
    return key, raw[delimiter + 1 :].lstrip(" \t")

PY
}

_host_ci_py_split_top_level() {
  cat <<'PY'

def split_top_level(body: str) -> list[str]:
    parts = []
    current = []
    quote = None
    depth = 0
    for char in body:
        if char in "\"'":
            quote = None if quote == char else (char if quote is None else quote)
        elif quote is None and char in "{[":
            depth += 1
        elif quote is None and char in "}]":
            depth -= 1
        # Split only at the TOP level: a comma nested inside a flow collection
        # (a ``<<: [*a, *b]`` merge sequence or an inline sub-mapping) belongs to
        # that inner collection, not to this mapping. Track bracket depth so it
        # is not mistaken for an entry separator here.
        if char == "," and quote is None and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts

PY
}

_host_ci_py_inline_mapping() {
  cat <<'PY'

def inline_mapping(raw: str) -> dict[str, str]:
    value = strip_comment(raw)
    if not (value.startswith("{") and value.endswith("}")):
        raise ValueError(f"expected block mapping or inline mapping, got {value!r}")
    result: dict[str, str] = {}
    for item in split_top_level(value[1:-1]):
        if not item.strip():
            continue
        key, raw_value = mapping_entry(item, "inline mapping")
        if key in result:
            raise ValueError(f"duplicate {key!r} key in inline mapping")
        result[key] = scalar(raw_value)
    return result

PY
}

# Line-shape predicates shared by every block scanner: a line that carries no
# entry (blank or comment-only), and the space indentation of an entry line
# (tab indentation is refused loudly).
_host_ci_py_line_shape() {
  cat <<'PY'

def is_blank_or_comment(line: str) -> bool:
    return not line.strip() or line.lstrip().startswith("#")


def space_indent(line: str, block: str) -> int:
    if "\t" in line[: len(line) - len(line.lstrip())]:
        raise ValueError(f"tab indentation is not supported in {block!r}")
    return len(line) - len(line.lstrip(" "))

PY
}

_host_ci_py_deeper_child() {
  cat <<'PY'

def is_skipped_grandchild(
    line: str, indent: int, direct_indent: int, block: str, last_child_opens_block: bool
) -> bool:
    """Whether a line off the direct-child indent is a grand-child to skip; raise when invalid."""
    if indent < direct_indent:
        # The block parent is a column-0 header, so any indent >= 1 is still
        # inside this block: a dedent to column 0 already ENDED the block via
        # the ``not line[0].isspace()`` break in ``direct_children``. A still-indented line
        # SHALLOWER than the established direct-child indent is inconsistent
        # YAML (for example 4-space children followed by a 2-space entry).
        # Silently skipping it accepted the first entries and dropped the
        # rest, so repo identity could resolve to the WRONG repository.
        # Reject it loudly instead.
        raise ValueError(
            f"inconsistent indentation in {block!r} block: line indented "
            f"{indent} space(s) is shallower than the block's established "
            f"{direct_indent}-space direct-child indent: {line.strip()!r}"
        )
    if indent == direct_indent:
        return False
    # Deeper than the established direct-child indent. Valid YAML only as
    # a grand-child of a direct child that opened a nested block; those
    # grand-children are outside this deliberately small parser and are
    # skipped. But when the preceding direct child carried a SCALAR value
    # it cannot contain children, so an over-indented line here is a
    # structurally-invalid override that would otherwise be silently
    # dropped while the INHERITED value is kept — a mis-identified janitor
    # would then mutate the wrong repository. Fail loud instead.
    if not last_child_opens_block:
        raise ValueError(
            f"invalid over-indentation in {block!r} block: line indented "
            f"{indent} space(s) is deeper than the block "
            f"{direct_indent}-space direct-child indent but the preceding "
            f"key holds a scalar value and cannot contain it: {line.strip()!r}"
        )
    return True

PY
}

# One ``- *alias`` entry of a block merge sequence, decoded; every entry must sit
# at the sequence's first indent and carry a non-empty value.
_host_ci_py_merge_sequence_item() {
  cat <<'PY'

def merge_sequence_item(nested: str, nested_indent: int, sequence_indent: int, block: str) -> str:
    if nested_indent != sequence_indent or not nested.lstrip().startswith("- "):
        raise ValueError(
            f"unsupported block YAML merge sequence entry in {block!r}: "
            f"{nested.strip()!r}"
        )
    item = scalar(nested.lstrip()[2:].strip())
    if not item:
        raise ValueError(f"empty YAML merge sequence entry in {block!r}")
    return item

PY
}

# YAML permits a merge sequence in block form:
#   <<:
#     - *preferred
#     - *fallback
# Returns the ordered aliases (for ``merge_sources``) and the index of the first
# line after the sequence. Other nested mappings remain outside this
# deliberately small parser.
_host_ci_py_merge_sequence() {
  cat <<'PY'

def merge_sequence(index: int, indent: int, block: str) -> tuple[list[str], int]:
    sequence = []
    sequence_indent = None
    cursor = index + 1
    while cursor < len(lines):
        nested = lines[cursor]
        if is_blank_or_comment(nested):
            cursor += 1
            continue
        if not nested[0].isspace():
            break
        nested_indent = space_indent(nested, block)
        if nested_indent <= indent:
            break
        if sequence_indent is None:
            sequence_indent = nested_indent
        sequence.append(merge_sequence_item(nested, nested_indent, sequence_indent, block))
        cursor += 1
    if not sequence:
        raise ValueError(f"empty YAML merge sequence in {block!r}")
    return sequence, cursor

PY
}

# Parse the direct child at ``lines[index]`` into ``result``. Returns the index of
# the next line to scan and whether this child opened a nested block.
_host_ci_py_read_direct_child() {
  cat <<'PY'

def read_direct_child(
    line: str, index: int, indent: int, block: str, result: dict[str, object]
) -> "tuple[int, bool]":
    key, raw_value = mapping_entry(line[indent:], f"{block!r} block")
    if key in result:
        raise ValueError(f"duplicate {block}.{key} key")
    value = scalar(raw_value)
    if key == "<<" and not value:
        result[key], cursor = merge_sequence(index, indent, block)
        # The nested sequence was fully consumed; the next line is a sibling
        # or a dedent and must not be read as an open block.
        return cursor, False
    result[key] = value
    # A key with nothing after the colon opens a nested block whose
    # grand-children ``is_skipped_grandchild`` skips; a scalar value does not.
    return index + 1, strip_comment(raw_value) == ""

PY
}

_host_ci_py_direct_children() {
  cat <<'PY'

def direct_children(start: int, block: str) -> dict[str, object]:
    result: dict[str, object] = {}
    direct_indent = None
    # Whether the most recently parsed direct child can legitimately own
    # deeper-indented lines. Only a child that OPENED a nested block (nothing
    # after its colon, a mapping or sequence header) can; a child carrying a
    # scalar value cannot, so a following over-indented line under a
    # scalar-valued key has no valid parent for the key being resolved.
    last_child_opens_block = False
    index = start + 1
    while index < len(lines):
        line = lines[index]
        if is_blank_or_comment(line):
            index += 1
            continue
        if not line[0].isspace():
            break
        indent = space_indent(line, block)
        if direct_indent is None:
            direct_indent = indent
        if is_skipped_grandchild(line, indent, direct_indent, block, last_child_opens_block):
            index += 1
            continue
        index, last_child_opens_block = read_direct_child(line, index, indent, block, result)
    return result

PY
}

_host_ci_py_top_level_headers() {
  cat <<'PY'

def top_level_headers() -> list[tuple[int, str, str]]:
    headers = []
    for index, line in enumerate(lines):
        if is_blank_or_comment(line) or line[0].isspace():
            continue
        if line.strip() in ("---", "..."):
            continue
        key, tail = mapping_entry(line, "top level")
        headers.append((index, key, tail))
    return headers

PY
}

_host_ci_py_anchor_target() {
  cat <<'PY'

def anchor_target(name: str) -> tuple[int, str, str]:
    targets = []
    for candidate_start, candidate_block, candidate_tail in top_level_headers():
        candidate_value = strip_comment(candidate_tail)
        candidate_anchor = re.fullmatch(
            rf"&{re.escape(name)}(?:[ \t]+(.*))?", candidate_value
        )
        if candidate_anchor:
            targets.append(
                (
                    candidate_start,
                    candidate_block,
                    candidate_anchor.group(1) or "",
                )
            )
    if len(targets) != 1:
        raise ValueError(
            f"alias *{name} resolved to {len(targets)} top-level anchored "
            "mappings, expected exactly one"
        )
    return targets[0]


def alias_mapping(name: str, block: str, seen: frozenset[str]) -> dict[str, str]:
    if name in seen:
        raise ValueError(f"cyclic YAML alias *{name} in {block!r}")
    target_start, target_block, target_tail = anchor_target(name)
    return mapping_at(target_start, target_block, target_tail, seen | {name})

PY
}

# The entries of a ``<<`` merge value: a block sequence's aliases, or a scalar
# that may be a flow ``[*a, *b]`` sequence.
_host_ci_py_merge_values() {
  cat <<'PY'

def merge_values(raw: object, block: str) -> list[str]:
    if isinstance(raw, list):
        values = raw
    elif isinstance(raw, str):
        value = strip_comment(raw)
        values = [value]
    else:
        raise ValueError(f"unsupported YAML merge value in {block!r}")
    if len(values) == 1 and values[0].startswith("[") and values[0].endswith("]"):
        values = [item.strip() for item in values[0][1:-1].split(",") if item.strip()]
        if not values:
            raise ValueError(f"empty YAML merge sequence in {block!r}")
    return values

PY
}

_host_ci_py_merge_sources() {
  cat <<'PY'

def merge_sources(raw: object, block: str, seen: frozenset[str]) -> list[dict[str, str]]:
    values = merge_values(raw, block)
    sources = []
    for item in values:
        alias = re.fullmatch(r"\*([A-Za-z0-9_.-]+)", item)
        if alias:
            sources.append(alias_mapping(alias.group(1), block, seen))
            continue
        if len(values) == 1 and item.startswith("{") and item.endswith("}"):
            sources.append(expand_merges(inline_mapping(item), block, seen))
            continue
        raise ValueError(
            f"unsupported YAML merge value {item!r} in {block!r}; "
            "use an anchored mapping, an alias sequence, or an inline mapping"
        )
    return sources

PY
}

_host_ci_py_expand_merges() {
  cat <<'PY'

def expand_merges(
    mapping: dict[str, object], block: str, seen: frozenset[str]
) -> dict[str, str]:
    explicit = dict(mapping)
    raw_merge = explicit.pop("<<", None)
    if raw_merge is None:
        return explicit
    merged: dict[str, str] = {}
    # YAML merge sequences give earlier mappings precedence. Apply them in
    # reverse, then overlay explicit children from the mapping last.
    for source in reversed(merge_sources(raw_merge, block, seen)):
        merged.update(source)
    merged.update(explicit)
    if not all(isinstance(value, str) for value in merged.values()):
        raise ValueError(f"unsupported nested value in {block!r}")
    return {key: value for key, value in merged.items() if isinstance(value, str)}

PY
}

_host_ci_py_mapping_at() {
  cat <<'PY'

def mapping_at(
    start: int,
    block: str,
    tail: str,
    seen: frozenset[str] = frozenset(),
) -> dict[str, str]:
    value = strip_comment(tail)
    anchor = re.fullmatch(r"&([A-Za-z0-9_.-]+)(?:[ \t]+(.*))?", value)
    if anchor:
        # ``repo: &identity`` is a normal block mapping with an anchor marker,
        # while ``defaults: &identity {...}`` anchors an inline mapping.
        value = strip_comment(anchor.group(2) or "")
    alias = re.fullmatch(r"\*([A-Za-z0-9_.-]+)", value)
    if alias:
        return alias_mapping(alias.group(1), block, seen)
    if value:
        return expand_merges(inline_mapping(value), block, seen)
    return expand_merges(direct_children(start, block), block, seen)

PY
}

_host_ci_py_block_mapping() {
  cat <<'PY'

def block_mapping(block: str) -> dict[str, str]:
    headers = [
        (index, tail)
        for index, key, tail in top_level_headers()
        if key == block
    ]
    if len(headers) > 1:
        raise ValueError(f"duplicate top-level {block!r} mappings")
    if not headers:
        return {}
    start, tail = headers[0]
    return mapping_at(start, block, tail)


try:
    repo = block_mapping("repo")
    host_ci = block_mapping("host_ci")
except ValueError as exc:
    print(f"host_ci_config: invalid YAML identity mapping in {sys.argv[1]}: {exc}", file=sys.stderr)
    sys.exit(1)

PY
}

_host_ci_py_emit_identity() {
  cat <<'PY'

def checked(
    mapping: dict[str, str], name: str, value_re: str, source: str
) -> str:
    value = mapping.get(name, "")
    if value and re.fullmatch(value_re, value) is None:
        raise ValueError(
            f"{source} decoded value {value!r} contains characters outside "
            f"the allowed identity shape {value_re!r}"
        )
    return value

try:
    print(checked(repo, "github", r"[A-Za-z0-9_./-]+", "repo.github"))
    print(checked(repo, "slug", r"[A-Za-z0-9_.-]+", "repo.slug"))
    print(checked(repo, "github_login", r"[A-Za-z0-9_.-]+", "repo.github_login"))
    print(
        checked(
            host_ci,
            "runner_plist_owners",
            r"[A-Za-z0-9_. -]+",
            "host_ci.runner_plist_owners",
        )
    )
    print(checked(repo, "env_var_prefix", r"[A-Za-z0-9_]+", "repo.env_var_prefix"))
except ValueError as exc:
    print(f"host_ci_config: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}

# resolve_host_ci_config — see the file header. Returns non-zero after
# printing a loud diagnostic when identity cannot be established; callers
# MUST treat that as fatal (a mis-identified janitor mutates the wrong repo).
resolve_host_ci_config() {
  local config_path config_present=0 config_file_state=0
  local file_github="" file_slug="" file_login="" file_roster="" file_env_prefix=""
  if [[ -z "${HOST_CI_SCRIPT_DIR:-}" || ! -d "${HOST_CI_SCRIPT_DIR:-}" ]]; then
    echo "host_ci_config: HOST_CI_SCRIPT_DIR is unset or not a directory ('${HOST_CI_SCRIPT_DIR:-}') — the sourcing script must set it to its own directory before resolving" >&2
    return 1
  fi
  HOST_CI_REPO_ROOT="$(cd "${HOST_CI_SCRIPT_DIR}/.." && pwd)"
  config_path="${HOST_CI_REPO_ROOT}/.hstack.yaml"
  _host_ci_seed_identity_overrides

  # Same three-way answer the pool-prefix reader gets, from the same helper. A
  # `-f` test here read a directory or dangling `.hstack.yaml` as ABSENT and then
  # synthesized HOST_CI_ENV_PREFIX=HSTACK below, which every later reader trusted
  # (hstack#1508 review round 13 HIGH).
  # Recovery clause: this reader refuses an unusable config BEFORE any
  # HSTACK_HOST_CI_* override is consulted, so the file itself is the only thing
  # a reader here can act on — pointing them at the env prefix would be advice
  # that changes nothing (hstack#1508 review round 16 MEDIUM).
  _host_ci_config_file_state "${config_path}" \
    "Fix or remove it: repo identity refuses a config it cannot read, so no HSTACK_HOST_CI_* override — the env prefix included — substitutes for the file on this path." \
    || config_file_state=$?
  [[ "${config_file_state}" -ne 2 ]] || return 1
  if [[ "${config_file_state}" -eq 0 ]]; then
    config_present=1
    _host_ci_read_file_identity "${config_path}" || return 1
  elif [[ -z "${HOST_CI_REPO}" || -z "${HOST_CI_SLUG}" ]]; then
    echo "host_ci_config: no .hstack.yaml at ${config_path} and no HSTACK_HOST_CI_REPO/_SLUG overrides — cannot establish repo identity; refusing to act on an unidentified repo" >&2
    return 1
  fi

  _host_ci_resolve_repo_and_slug "${config_path}" "${file_github}" "${file_slug}" || return 1
  _host_ci_resolve_gh_user "${file_login}" || return 1
  HOST_CI_LABEL_PREFIX="com.${HOST_CI_SLUG}."
  _host_ci_resolve_plist_owners "${file_roster}" || return 1
  _host_ci_resolve_env_prefix "${config_path}" "${config_present}" "${file_env_prefix}" || return 1
  return 0
}

# The HSTACK_HOST_CI_* identity-input overrides seed every HOST_CI_* value; the
# file fills only what they leave empty (see the file header).
_host_ci_seed_identity_overrides() {
  HOST_CI_REPO="${HSTACK_HOST_CI_REPO:-}"
  HOST_CI_SLUG="${HSTACK_HOST_CI_SLUG:-}"
  HOST_CI_GH_USER="${HSTACK_HOST_CI_GH_USER:-}"
  HOST_CI_RUNNER_PLIST_OWNERS="${HSTACK_HOST_CI_RUNNER_PLIST_OWNERS:-}"
  HOST_CI_ENV_PREFIX="${HSTACK_HOST_CI_ENV_PREFIX:-}"
}

# Read the identity at $1 into the file_* locals of ``resolve_host_ci_config``
# (its caller; bash scoping is dynamic, so these assignments land in its frame).
# Minimal BLOCK-SCOPED extraction (no full YAML parser dependency): each
# key is read ONLY inside its own top-level mapping. A whole-file key scan
# would let an earlier auxiliary mapping that happens to contain
# github/slug resolve the WRONG repository — and a mis-identified janitor
# cancels runs somewhere else. Any parse failure is fatal; identity and
# the monitoring roster must never silently degrade.
_host_ci_read_file_identity() {
  local config_path="$1" parsed
  if ! parsed="$(_host_ci_parse_identity_file "${config_path}")"; then
    echo "host_ci_config: FAILED parsing ${config_path} for repo identity / host_ci roster — fix the file or set the HSTACK_HOST_CI_* overrides" >&2
    return 1
  fi
  file_github="$(printf '%s\n' "${parsed}" | sed -n '1p')"
  file_slug="$(printf '%s\n' "${parsed}" | sed -n '2p')"
  file_login="$(printf '%s\n' "${parsed}" | sed -n '3p')"
  file_roster="$(printf '%s\n' "${parsed}" | sed -n '4p')"
  file_env_prefix="$(printf '%s\n' "${parsed}" | sed -n '5p')"
  return 0
}

# HOST_CI_REPO / HOST_CI_SLUG: override, else the file ($2 github, $3 slug);
# both shape-checked, the slug lowercased. $1 names the config in diagnostics.
_host_ci_resolve_repo_and_slug() {
  local config_path="$1" file_github="$2" file_slug="$3"
  [[ -n "${HOST_CI_REPO}" ]] || HOST_CI_REPO="${file_github}"
  [[ -n "${HOST_CI_SLUG}" ]] || HOST_CI_SLUG="${file_slug}"

  if [[ ! "${HOST_CI_REPO}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    echo "host_ci_config: repo.github resolved to '${HOST_CI_REPO}' (from ${config_path} or HSTACK_HOST_CI_REPO) — not an owner/name slug; refusing" >&2
    return 1
  fi
  if [[ ! "${HOST_CI_SLUG}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "host_ci_config: repo.slug resolved to '${HOST_CI_SLUG}' (from ${config_path} or HSTACK_HOST_CI_SLUG) — need a path-safe ASCII letter/digit/dot/underscore/hyphen slug for launchd labels/log names; refusing" >&2
    return 1
  fi
  # The canonical config loader preserves repo.slug verbatim and accepts
  # mixed case. launchd labels and log paths use the established lowercase
  # host identity, so normalize ASCII case instead of imposing a narrower
  # fail-at-runtime contract on otherwise valid consumer configuration.
  if ! HOST_CI_SLUG="$(printf '%s' "${HOST_CI_SLUG}" | LC_ALL=C tr '[:upper:]' '[:lower:]')"; then
    echo "host_ci_config: failed to normalize repo.slug '${HOST_CI_SLUG}' for launchd labels/log names; refusing" >&2
    return 1
  fi
}

# gh keyring account: explicit env override > repo.github_login ($1; the
# established key for org-owned repos whose authenticating account is a
# service login, not the org name) > the owner half of repo.github.
_host_ci_resolve_gh_user() {
  local file_login="$1"
  if [[ -z "${HOST_CI_GH_USER}" ]]; then
    HOST_CI_GH_USER="${file_login}"
    [[ -n "${HOST_CI_GH_USER}" ]] || HOST_CI_GH_USER="${HOST_CI_REPO%%/*}"
  fi
  if [[ ! "${HOST_CI_GH_USER}" =~ ^[A-Za-z0-9_.-]+$ ]]; then
    echo "host_ci_config: gh account resolved to '${HOST_CI_GH_USER}' (from repo.github_login, HSTACK_HOST_CI_GH_USER, or the repo owner) — not a valid login; refusing" >&2
    return 1
  fi
}

# Runner plist roster: which actions.runner.<owner-repo>.* LaunchAgents the
# host heartbeat monitors. Defaults to THIS repo's own token (owner/name with
# / → -, matching svc.sh's plist naming). A host whose heartbeat should also
# watch sibling pools (e.g. the donor fleet's shared Mac watching its
# template repo's runners too) lists them space-separated under the optional
# top-level `host_ci:` block:  runner_plist_owners: "o-r1 o-r2". $1 is the
# file's value.
_host_ci_resolve_plist_owners() {
  local file_roster="$1"
  [[ -n "${HOST_CI_RUNNER_PLIST_OWNERS}" ]] || HOST_CI_RUNNER_PLIST_OWNERS="${file_roster}"
  [[ -n "${HOST_CI_RUNNER_PLIST_OWNERS}" ]] || HOST_CI_RUNNER_PLIST_OWNERS="${HOST_CI_REPO//\//-}"
  if [[ ! "${HOST_CI_RUNNER_PLIST_OWNERS}" =~ ^[A-Za-z0-9_.-]+([[:space:]]+[A-Za-z0-9_.-]+)*$ ]]; then
    echo "host_ci_config: host_ci.runner_plist_owners resolved to '${HOST_CI_RUNNER_PLIST_OWNERS}' — expected space-separated owner-repo tokens; refusing" >&2
    return 1
  fi
}

# Env-var prefix (repo.env_var_prefix): the namespace the consumer scripts
# build their OPERATIONAL override env-var names from. Uppercase-normalize the
# ASCII (env var names are conventionally uppercase; the canonical config
# preserves env_var_prefix verbatim and could carry lowercase).
# $1 config path (diagnostics), $2 "1" when a .hstack.yaml is present, $3 the
# file's value.
_host_ci_resolve_env_prefix() {
  local config_path="$1" config_present="$2" file_env_prefix="$3"
  [[ -n "${HOST_CI_ENV_PREFIX}" ]] || HOST_CI_ENV_PREFIX="${file_env_prefix}"
  if [[ -n "${HOST_CI_ENV_PREFIX}" ]]; then
    if ! HOST_CI_ENV_PREFIX="$(printf '%s' "${HOST_CI_ENV_PREFIX}" | LC_ALL=C tr '[:lower:]' '[:upper:]')"; then
      echo "host_ci_config: failed to normalize repo.env_var_prefix '${HOST_CI_ENV_PREFIX}' for operational override env-var names; refusing" >&2
      return 1
    fi
  fi
  # Default to HSTACK ONLY for a genuine env-only legacy install (no .hstack.yaml carries a
  # prefix) — this reproduces the pre-parameterization literal-HSTACK_* behavior so existing
  # hosts upgrade without a reinstall. A PRESENT .hstack.yaml with an empty/missing
  # env_var_prefix is a real config error and must fall through to the fail-loud check below,
  # NOT silently adopt HSTACK (which would make a consumer ignore its own <PREFIX>_* overrides).
  if [[ -z "${HOST_CI_ENV_PREFIX}" && "${config_present}" != "1" ]]; then
    HOST_CI_ENV_PREFIX="HSTACK"
    echo "host_ci_config: env-only install with no .hstack.yaml and no HSTACK_HOST_CI_ENV_PREFIX override — defaulting the operational-override namespace to HSTACK (pre-parameterization behavior). Any <PREFIX>_* override under a different prefix is IGNORED; set HSTACK_HOST_CI_ENV_PREFIX to select a non-HSTACK namespace on an env-only install." >&2
  fi
  if [[ ! "${HOST_CI_ENV_PREFIX}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
    echo "host_ci_config: repo.env_var_prefix resolved to '${HOST_CI_ENV_PREFIX}' (from ${config_path} or HSTACK_HOST_CI_ENV_PREFIX) — a non-empty prefix must match ^[A-Z][A-Z0-9_]*\$ so operational override env vars (<PREFIX>_HOST_JANITOR_*, <PREFIX>_CI_HEARTBEAT_STATE_DIR) resolve; refusing" >&2
    return 1
  fi
}

# resolve_runner_pool_root — resolve the runner-pool root ONCE for the WHOLE
# runner family: ci-heartbeat.sh, runner-maintain.sh, runner-self-heal.sh, their
# installers, and gpu-training-lease.py (which shells into runner-maintain).
# Sets RUNNERS_ROOT. Returns non-zero after a loud diagnostic; callers MUST
# treat that as fatal.
#
# Why one shared resolver and not a read in each script: parameterizing the pool
# root in ONE member split-brains the pool. That is not hypothetical — it was
# done inside ci-heartbeat.sh alone and reverted for exactly this reason, since
# the heartbeat would probe one root while pause/resume/kick targeted another
# (hstack#1502 review; family-wide parameterization is hstack#1503). A single
# definition every member sources is what makes the parameterization safe.
#
# Precedence:
#   1. <PREFIX>_RUNNERS_ROOT — the consuming repo's own namespace, so a consumer
#      can run an ISOLATED pool without editing canonical bytes.
#   2. HSTACK_RUNNERS_ROOT — the pre-parameterization name. Still honored so
#      existing hosts, and launchd plists that already persisted it, keep working
#      with no reinstall. For a consumer whose prefix IS HSTACK these are the
#      same variable.
#   3. The default pool path.
# Both set to DIFFERENT roots is precisely the split-brain this exists to
# prevent, so it fails LOUD rather than silently picking one.
#
# resolve_runner_pool_env_prefix — the namespace <PREFIX>_RUNNERS_ROOT lives in.
# Sets RUNNER_POOL_ENV_PREFIX. Resolution order:
#   1. HOST_CI_ENV_PREFIX     — the caller already resolved full identity.
#   2. HSTACK_HOST_CI_ENV_PREFIX — the bootstrap override (also what a plist
#      persists), readable before any consumer prefix is known.
#   3. repo.env_var_prefix from the .hstack.yaml BESIDE this file.
#   4. HSTACK — an env-only install with no config, i.e. the pre-parameterization
#      behavior.
#
# Step 3 is why this exists. An env-only prefix made the resolver correct ONLY for
# the members that resolve identity first: runner-maintain.sh (spawned per tick by
# the heartbeat) and the healer's installer never do, so under a consumer prefix
# they silently resolved the HSTACK pool while the heartbeat drove the consumer one
# — the split-brain the whole resolver exists to prevent (hstack#1508 review HIGH).
# The config is located relative to THIS file rather than the caller, so it needs
# no cooperation from a member that never set HOST_CI_SCRIPT_DIR, and it is always
# the same repo the sibling scripts belong to.
# ``repo.env_var_prefix`` from the ``.hstack.yaml`` beside THIS file, if there is
# one. Prints the prefix; prints nothing and succeeds when the host has no config
# at all (an env-only install). Returns 1 when a config EXISTS but cannot supply a
# prefix: that is a config error, and defaulting to HSTACK there resolved a
# DIFFERENT pool than any <PREFIX>_RUNNERS_ROOT the host sets (hstack#1508 review
# HIGH).
# How usable is the .hstack.yaml at $1? ONE definition, used by every reader.
#
#   0 — usable: a readable regular file.
#   1 — genuinely ABSENT: the documented env-only install.
#   2 — PRESENT but unusable (directory, dangling symlink, permissions); the
#       cause is printed here.
#
# $2 is the CALLER's recovery clause, appended verbatim to the state-2
# diagnostic. It is a parameter and not one shared sentence because the two
# callers have genuinely different escape hatches, so any single sentence is
# dead advice for one of them: `resolve_runner_pool_env_prefix` short-circuits on
# HSTACK_HOST_CI_ENV_PREFIX BEFORE this file is ever consulted, so naming that
# override there is actionable — while `resolve_host_ci_config` rejects state 2
# ahead of every HSTACK_HOST_CI_* fallback it has, so naming it there points the
# reader at a knob that leaves the failure exactly where it was
# (hstack#1508 review round 16 MEDIUM).
#
# Two readers answering this differently is itself the defect. `resolve_host_ci_config`
# tested `-f` alone, so an unusable file read as ABSENT and it SYNTHESIZED
# HOST_CI_ENV_PREFIX=HSTACK; `resolve_runner_pool_env_prefix` then trusted that
# ambient value and never consulted the config at all, so the refusal below never
# fired for a caller that had already resolved identity. With <PREFIX>_RUNNERS_ROOT
# set, the heartbeat scanned the DEFAULT pool while standalone runner-maintain
# refused the same host — the family split-brain this resolver exists to prevent
# (hstack#1508 review round 13 HIGH).
#
# `-e` follows symlinks, so a dangling link is neither -e nor -f; `-L` is what
# distinguishes it from genuine absence.
_host_ci_config_file_state() {
  local config_path="$1" recovery="${2:-}"
  # A caller that states no recovery would emit a diagnostic naming no way out,
  # so this fails CLOSED (state 2 is refused by every caller) rather than
  # printing an unactionable message.
  if [[ -z "${recovery}" ]]; then
    echo "host_ci_config: internal error — _host_ci_config_file_state was called for ${config_path} without a recovery clause; every caller must state how ITS reader recovers" >&2
    return 2
  fi
  if [[ ! -e "${config_path}" && ! -L "${config_path}" ]]; then
    return 1
  fi
  if [[ ! -f "${config_path}" || ! -r "${config_path}" ]]; then
    echo "host_ci_config: ${config_path} exists but is not a readable regular file (dangling symlink, directory, or permissions). Refusing to read that as an env-only install: defaulting to HSTACK would resolve a DIFFERENT pool than any <PREFIX>_RUNNERS_ROOT this host sets. ${recovery}" >&2
    return 2
  fi
  return 0
}

_host_ci_pool_prefix_from_config() {
  local self_dir config_path parsed value state=0
  if ! self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; then
    echo "host_ci_config: cannot locate the directory of host_ci_config.sh itself; refusing to guess a runner-pool env prefix" >&2
    return 1
  fi
  config_path="${self_dir}/../.hstack.yaml"
  # Recovery clause: `resolve_runner_pool_env_prefix` only calls this reader when
  # neither HOST_CI_ENV_PREFIX nor HSTACK_HOST_CI_ENV_PREFIX is set, so setting
  # the latter genuinely skips this file — an escape hatch a reader here can take.
  _host_ci_config_file_state "${config_path}" \
    "Fix or remove it, or set HSTACK_HOST_CI_ENV_PREFIX explicitly: the pool-prefix reader is skipped entirely when that override is already set." \
    || state=$?
  # Absent is the env-only install: no prefix from here, and the caller defaults.
  [[ "${state}" -ne 1 ]] || return 0
  [[ "${state}" -eq 0 ]] || return 1
  if ! parsed="$(_host_ci_parse_identity_file "${config_path}")"; then
    echo "host_ci_config: FAILED parsing ${config_path} for repo.env_var_prefix — the runner-pool root would resolve under the wrong namespace, so this refuses rather than defaulting to HSTACK" >&2
    return 1
  fi
  value="$(printf '%s\n' "${parsed}" | sed -n '5p')"
  if [[ -z "${value}" ]]; then
    echo "host_ci_config: ${config_path} exists but defines no repo.env_var_prefix — refusing to guess the runner-pool namespace, because defaulting to HSTACK would resolve a DIFFERENT pool than any <PREFIX>_RUNNERS_ROOT this host sets. Add repo.env_var_prefix, or set HSTACK_HOST_CI_ENV_PREFIX for an env-only install." >&2
    return 1
  fi
  printf '%s' "${value}"
}

# Upper-case a candidate prefix and check its shape. Prints the normalized value.
# Uppercased because .hstack.yaml preserves env_var_prefix verbatim and may carry
# lowercase, while the env-var names built from it are upper-case.
_host_ci_normalize_pool_prefix() {
  local value
  if ! value="$(printf '%s' "$1" | LC_ALL=C tr '[:lower:]' '[:upper:]')"; then
    echo "host_ci_config: failed to normalize the runner-pool env prefix; refusing to guess a pool root" >&2
    return 1
  fi
  if [[ ! "${value}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
    echo "host_ci_config: runner-pool env prefix resolved to '${value}' — a prefix must match ^[A-Z][A-Z0-9_]*\$ so <PREFIX>_RUNNERS_ROOT resolves; refusing" >&2
    return 1
  fi
  printf '%s' "${value}"
}

resolve_runner_pool_env_prefix() {
  local candidate
  candidate="${HOST_CI_ENV_PREFIX:-${HSTACK_HOST_CI_ENV_PREFIX:-}}"
  if [[ -z "${candidate}" ]]; then
    candidate="$(_host_ci_pool_prefix_from_config)" || return 1
  fi
  [[ -n "${candidate}" ]] || candidate="HSTACK"
  RUNNER_POOL_ENV_PREFIX="$(_host_ci_normalize_pool_prefix "${candidate}")" || return 1
  return 0
}

# The prefix comes from resolve_runner_pool_env_prefix, which reads .hstack.yaml
# when the environment does not already carry one — see there for why an env-only
# prefix was not enough.
resolve_runner_pool_root() {
  local prefix prefixed_var prefixed legacy default_root
  if ! resolve_runner_pool_env_prefix; then
    return 1
  fi
  prefix="${RUNNER_POOL_ENV_PREFIX}"
  default_root="${HOME}/VibeCode/ActionsRunners"
  legacy="${HSTACK_RUNNERS_ROOT:-}"
  prefixed=""
  if [[ "${prefix}" != "HSTACK" ]]; then
    prefixed_var="${prefix}_RUNNERS_ROOT"
    prefixed="${!prefixed_var:-}"
  fi
  if [[ -n "${prefixed}" && -n "${legacy}" && "${prefixed}" != "${legacy}" ]]; then
    echo "host_ci_config: ${prefix}_RUNNERS_ROOT ('${prefixed}') and HSTACK_RUNNERS_ROOT ('${legacy}') are BOTH set to different roots. The runner family would split-brain — a probe reading one root while pause/resume/kick target the other — so this refuses instead of picking one. Unset one, or set both to the same path." >&2
    return 1
  fi
  RUNNERS_ROOT="${prefixed:-${legacy:-${default_root}}}"
  _host_ci_publish_pool_root "${prefix}" "${prefixed}" "${legacy}"
  return 0
}

# Publish the resolved RUNNERS_ROOT for ``resolve_runner_pool_root``: name the
# variable that supplied it and export it under both names. $1 the pool prefix,
# $2 the <PREFIX>_RUNNERS_ROOT value, $3 the HSTACK_RUNNERS_ROOT value.
_host_ci_publish_pool_root() {
  local prefix="$1" prefixed="$2" legacy="$3"
  # WHICH variable supplied that root — published so a consumer diagnostic can
  # name the override actually in play. Telling an operator to fix
  # HSTACK_RUNNERS_ROOT on a host whose root came from LOSEIT_RUNNERS_ROOT sends
  # them to change the wrong one, and setting the legacy name to a second value
  # is then the split-brain this function refuses (hstack#1508 review round 13
  # MEDIUM). With neither set, it names the variable to SET, which is the
  # prefixed one (identical to the legacy name under the HSTACK prefix).
  if [[ -n "${prefixed}" ]]; then
    RUNNER_POOL_ROOT_VAR="${prefix}_RUNNERS_ROOT"
  elif [[ -n "${legacy}" ]]; then
    RUNNER_POOL_ROOT_VAR="HSTACK_RUNNERS_ROOT"
  else
    RUNNER_POOL_ROOT_VAR="${prefix}_RUNNERS_ROOT"
  fi
  # Publish the decision to the ENVIRONMENT, not just this shell. The heartbeat
  # spawns runner-maintain.sh, which re-resolves from scratch; leaving the answer
  # in an unexported variable let the child land on a DIFFERENT root — the exact
  # split-brain this resolver exists to prevent (hstack#1508 review HIGH). Both
  # names are exported to the SAME value, so the divergence check in the caller still
  # refuses a genuine operator conflict while a child sees one consistent view
  # whichever name it reads. This is also what makes the installers persist the
  # RESOLVED root into their plists rather than whatever the ambient override was.
  export HSTACK_RUNNERS_ROOT="${RUNNERS_ROOT}"
  if [[ "${prefix}" != "HSTACK" ]]; then
    export "${prefix}_RUNNERS_ROOT=${RUNNERS_ROOT}"
  fi
}
