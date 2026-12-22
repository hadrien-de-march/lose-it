#!/usr/bin/env bash
# check-isolation-tokens.sh -- the EXTRACTING half of the isolation guard: given
# file content, which repo-shaped environment tokens does it name that this
# repository does not own?
#
# SOURCED, never executed, by `check-isolation.sh`, which split its LOCATING
# half into `check-isolation-report.sh` first for the same reason: the fleet
# 400-line cap. The caller sources this with the same fail-CLOSED refusal, so
# "the library is missing" blocks the guard loudly instead of passing silently.
#
# THERE IS NO EXEMPTION. Every identifier of the token shape whose prefix is
# not in the allow list is reported, wherever it sits: code, comment, string,
# here-document, a file of any language. An earlier version excused a name the
# file DERIVED from another variable (`NAME=$OTHER`), so canonical could keep
# an install target in a repo-shaped local. Deciding whether such an
# assignment PERSISTS in the parent shell is a question about what Bash
# executes -- prefix assignments, pipelines, background lists, unentered
# blocks, here-documents, quoting, interpreters -- and fifteen consecutive
# review rounds each found a shape the lexer answering it got wrong, the last
# reversing what the one before had pinned. The recogniser was deleted rather
# than extended (operator decision on hstack#1667): canonical names its own
# locals so that nothing needs excusing, and a file that must carry a
# repo-shaped name outside its prefix is REPORTED, which is the contract the
# guard states. The cost is a rename; the alternative was a Bash parser.
#
# NARROWED (operator ruling 2026-09-24 on hstack#1667, option A): a rename is
# impossible when the name belongs to a THIRD-PARTY tool. The GitHub CLI reads
# `GH_REPO` itself, and the canonical gh wrapper must read it too. So the scan
# skips exactly the names in THIRD_PARTY_ENV_TOKENS below -- a CLOSED list of
# whole identifiers, never a pattern or a prefix -- and `config.py` refuses
# every such name's prefix (`GH`) as an `env_var_prefix`, so no project can
# ever own a token this list hides. Adding a name means adding its prefix to
# `_RESERVED_ENV_VAR_PREFIXES` in `src/hstack/config.py`; a test pins the two.

# The prefix class INCLUDES `_` (a two-word `env_var_prefix` is legal, and
# `[A-Z0-9]*` cannot span its underscore); leading `[A-Z]` forces one prefix
# character so a bare `_REPO` is not a repo; `*` not `+` because one-character
# prefixes are legal. `config.py` constrains the value to exactly this shape.
ENV_TOKEN_SUFFIX_RE='(REPO|ZIPS|ALLOW_DANGEROUS|WORKTREE_ROOT)'
ENV_TOKEN_RE="[A-Z][A-Z0-9_]*_${ENV_TOKEN_SUFFIX_RE}"
# Whole identifiers owned by third-party tools, never reported (see header).
THIRD_PARTY_ENV_TOKENS=(
  GH_REPO
)

# Anchor WHOLE identifiers (a raw-line match finds the repo-shaped tail of a
# longer name and invents a repo) and span the whole token in the allow pattern
# (a head anchor accepts anything merely BEGINNING with one). Input is CONTENT
# ONLY: a colon is legal in a path, so stripping `path:line:` would leave the
# FILENAME in the scanned text. Identifier runs are taken with lower case and
# digits in them, so a token that merely ENDS like one fails the anchored
# match instead of being cut at its first upper-case character.
foreign_env_tokens() {  # <content> <allow-alternation> -> offending tokens, one per line
  local third_party
  third_party="$(IFS='|'; printf '%s' "${THIRD_PARTY_ENV_TOKENS[*]}")"
  printf '%s\n' "$1" \
    | awk -v envre="^${ENV_TOKEN_RE}\$" -v allowre="^($2)_${ENV_TOKEN_SUFFIX_RE}\$" \
          -v thirdre="^(${third_party})\$" '
        {
          text = $0
          while (match(text, /[A-Za-z0-9_]+/)) {
            tok = substr(text, RSTART, RLENGTH)
            text = substr(text, RSTART + RLENGTH)
            if (tok ~ envre && tok !~ allowre && tok !~ thirdre) print tok
          }
        }' \
    | sort -u
}

# The CONTENT this module reads, beside the scan it feeds (agent-review MEDIUM
# on hstack#1667); `SCOPE` and `REV` come from the caller. NUL becomes a
# separator (a command substitution deletes it, which would glue a token to its
# neighbouring bytes); BINARY blobs are read, not skipped (``-I`` skipped a
# compiled helper carrying a foreign token).
file_env_token_content() {  # <path> -> that file's whole content
  if [ -n "${REV:-}" ]; then
    git show "${REV}:$1"
  elif [ "$SCOPE" = "--cached" ]; then
    git show ":$1"
  else
    cat -- "$1"
  fi | tr '\0' '\n'
}

# Every LINE in scope carrying the token shape, no paths. ``LC_ALL=C``: in a
# UTF-8 locale the match can fail on a line holding an invalid byte, and a line
# not printed here is a token not seen.
env_token_lines() {
  LC_ALL=C gg -haE "$ENV_TOKEN_RE" ${REV:+"$REV"} -- "${SCAN_PATHS[@]}" | tr '\0' '\n'
}

# ONE pass over those lines, asked before the per-file loop. The loop starts
# about ten processes per listed file, and pre-push runs the guard once per
# pushed commit: 47 files cost a consumer 16 s of CPU per commit (2026-12-22),
# 0.6 s of it the search. Status 0 means only "every token in scope is
# allowed". Anything else (a foreign token, a name git quotes, a failed or
# empty scan) returns 1 and the loop decides, names the file and refuses what
# it cannot read, exactly as without this pass. A pass that FAILED says so and
# why: the answer stays right without it, but ten times slower, and nobody
# would look for the cause.
every_token_is_allowed() {  # <listed files> <allow-alternation>
  local tokens="" rc=0
  case "$1" in *'"'*) return 1 ;; esac
  capture env_token_lines
  if [ "$CAPTURE_RC" -ne 0 ] || [ -z "$CAPTURE_OUT" ]; then
    emit "NOTE — the one-pass search gave no answer (exit ${CAPTURE_RC}: ${CAPTURE_ERR:-no output}); reading file by file."
    return 1
  fi
  tokens="$(foreign_env_tokens "$CAPTURE_OUT" "$2")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    emit "NOTE — the tokens of the one-pass search could not be extracted (exit ${rc}); reading file by file."
    return 1
  fi
  [ -z "$tokens" ]
}
