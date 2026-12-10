#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Detect whether a Bash command line is destructive (head-verb allowlist).

By design we do NOT use substring matching (the spike's ``tok in c``
mis-fires on ``grep -r rm src/``, ``find . -name rmdir``, ``echo rm >> notes``).
Instead we split the command into pipeline / list segments and inspect the
*first token* of each segment against an allowlist, after stripping wrapper
prefixes (``env``, ``sudo``, ``time``, ``nohup``...). Truncating output
redirection (``>``, ``>|``, ``&>``, and ``>& file``, but not ``>>`` or fd-dups
like ``2>&1``) is detected as a separate destructive form.
"""
from __future__ import annotations

import os
import shlex
from typing import List

# First-token verbs that can destroy uncommitted work.
DESTRUCTIVE_VERBS = {
    "rm",
    "rmdir",
    # ``unlink FILE`` removes a file exactly like ``rm FILE``.
    "unlink",
    "mv",
    "truncate",
    "dd",
    "shred",
    # In-place compressors REPLACE their input (``gzip f`` -> ``f.gz``, original
    # removed) and ``patch`` rewrites target files from a diff. Fired on the verb
    # without flag inspection (over-fire on ``gzip -l`` is a harmless extra,
    # deduped snapshot; under-firing risks losing the original).
    "gzip",
    "bzip2",
    "xz",
    "patch",
    # Overwrite class (#3). Both REPLACE an existing destination by default --
    # ``cp new old`` and ``rsync src/ dst/`` need no flag to clobber, and
    # ``rsync --delete`` removes extra files at the destination. README's own
    # motivating example is a ``cp`` overwrite, so leaving them out contradicted
    # the stated scope. Fired on the verb without inspecting the destination:
    # over-firing on a copy to a fresh path is a harmless deduped snapshot,
    # under-firing loses the overwritten original.
    "cp",
    "rsync",
    "install",
}

# Verbs that overwrite a file ARGUMENT (no shell redirect) unless an append flag
# is present. ``tee out`` truncates ``out``; ``tee -a out`` appends.
DESTRUCTIVE_UNLESS_APPEND = {
    "tee": {"-a", "--append"},
}

# git subcommands that can clobber the work tree.
DESTRUCTIVE_GIT_SUBCMDS: "set[str]" = {
    # Well-known work-tree clobberers.
    "checkout", "switch", "restore", "reset", "clean", "rm", "stash",
    # Sequencer commands: `--abort` / `--quit` / `--skip` all rewind or rewrite
    # the work tree, and the plain forms can leave conflict markers or a
    # half-applied state over uncommitted work. Fired on the SUBCOMMAND without
    # flag inspection, matching the existing policy for this table: over-firing
    # costs one deduped snapshot, under-firing costs the user's data.
    "merge", "rebase", "cherry-pick", "revert", "am",
    # Writes files from a patch / from the index straight into the work tree.
    "apply", "checkout-index",
}

# `git worktree` is only destructive with a subcommand that removes or moves a
# tree; `list` / `add` / `lock` are common read-only-ish calls and firing on them
# would cost a full-tree rehash every time. Same shape as the `git branch` rule.
_GIT_WORKTREE_DESTRUCTIVE_SUBS = {"remove", "prune", "move", "repair"}

# `git branch` is only destructive with a delete flag (`-D` / `-d` / `--delete`).
_GIT_BRANCH_DELETE_FLAGS = {"-D", "-d", "--delete"}

# Commands that are only destructive when a specific in-place flag is present
# (``sed -i``, ``awk -i inplace``, ``perl -i``). Same spec shape as
# DESTRUCTIVE_CLUSTER_FLAG_CMDS: bare single characters are short-option letters
# matched anywhere in a dashed bundle -- the in-place flag is routinely bundled
# (``perl -pi``, ``perl -0pi``, ``sed -Ei``, ``sed -ni``) -- and entries starting
# with ``--`` are long options matched whole or as ``--opt=VALUE``. The bundle
# scan stops at an option that consumes the rest of the token
# (_CLUSTER_VALUE_OPTS), so ``sed -fix.sed`` / ``awk -Fi`` do not fire.
DESTRUCTIVE_FLAG_CMDS: "dict[str, set[str]]" = {
    # ``I`` is BSD sed's in-place flag (``sed -I .bak``).
    "sed":  {"i", "I", "--in-place"},
    # gawk's ``-i inplace`` / ``--include=inplace``. Any include fires (an
    # accepted, deduped over-fire) rather than parse the library name.
    "awk":  {"i", "--include"},
    "gawk": {"i", "--include"},
    "perl": {"i"},
}

# Overwrite class (#3) whose trigger is a SHORT option that is normally
# *clustered* (``tar -xzf``, ``ln -sf``, ``unzip -qo``), so the glued 2-char
# prefix match used by DESTRUCTIVE_FLAG_CMDS is not enough -- ``-sf`` does not
# start with ``-f``. Bare single characters are short-option letters matched
# anywhere in a cluster; entries starting with ``--`` are long options matched
# whole.
DESTRUCTIVE_CLUSTER_FLAG_CMDS: "dict[str, set[str]]" = {
    # Extraction overwrites existing files -- and so does CREATION: ``tar -czf
    # archive.tar src`` truncates an existing ``archive.tar`` (measured, not
    # assumed). ``r``/``u`` rewrite the archive in place and ``A`` concatenates
    # into it, so every archive-writing mode belongs here; only read-only modes
    # (``t`` list) stay out.
    "tar": {"x", "c", "r", "u", "A",
            "--extract", "--get", "--create", "--append", "--update",
            "--concatenate", "--catenate"},
    # ``ln -f`` replaces an existing target; without it ln just fails.
    "ln": {"f", "--force"},
    # ``unzip -o`` overwrites without prompting; a bare ``unzip`` asks first.
    "unzip": {"o"},
}

# Short options that CONSUME the rest of the token as their value, so scanning a
# cluster must stop at them: in ``tar -tvfxyz.tar`` the ``x`` belongs to the file
# name ``xyz.tar``, not to the option bundle, and treating it as the extract flag
# would fire on a plain listing. Conversely the letters BEFORE such an option are
# real flags even when the rest of the token is not alphabetic, which is why
# ``tar -xvfbackup.tar`` (a genuine extraction) must still fire.
_CLUSTER_VALUE_OPTS: "dict[str, set[str]]" = {
    # ``g`` is GNU tar's --listed-incremental=FILE: without it, the ``O`` inside
    # ``tar -gOLD.snar -xf backup.tar`` reads as --to-stdout and the extraction
    # looks provably-no-write.
    "tar": set("fbCTXIFKsg"),
    "ln": set("tS"),
    "unzip": set("dx"),
    # rsync takes no cluster trigger flags, but its no-write scan needs the same
    # stop list: ``-e``'s value in ``rsync -eplink src/ dst/`` ends in an ``n``
    # that would otherwise read as --dry-run.
    "rsync": set("efBTM"),
    # In-place editors: a script, script file, include dir, module, ... glued to
    # its option is not a flag bundle (``sed -fix.sed``, ``perl -Iinc``,
    # ``awk -Fi``). perl's ``-0`` / ``-l`` take optional DIGITS, which the
    # in-place scan steps over instead of stopping (``perl -0777pi``).
    "sed": set("efl"),
    "awk": set("fvFeElWopdL"),
    "gawk": set("fvFeElWopdL"),
    "perl": set("eEIMmxCFdD"),
}

# Wrapper commands to peel off before reading the real verb. These run the
# *next* word as a command, so the real destructive verb surfaces once the
# wrapper is stripped (`sudo rm`, `env FOO=bar rm`). `xargs` is included so a
# pipeline tail like `... | xargs rm` is judged on `rm`.
#
# Known gaps (NOT covered, tested in test_destructive):
#
# 1. Destructive verb hidden in an argument (not the segment head):
#      find . -exec rm {} ;        judged as `find` → miss
#      xargs -I{} rm {}            xargs IS a wrapper, but only when it is the
#                                  segment head; mid-pipeline ``… | xargs rm``
#                                  is caught because xargs is stripped as a
#                                  wrapper prefix.
#
# 2. Command substitution / subshells:
#      echo $(rm -rf x)            head verb is `echo` → miss
#      (rm -rf x)                  head verb is literal `(` → miss
#      bash -c "rm -rf x"          head verb is `bash`; the -c body is not
#                                  parsed → miss. Same for `sh -c`, `zsh -c`.
#
# 3. Scripting languages with destructive code in the script body:
#      python3 -c "open('f','w').write('')"   head verb is `python3` → miss
#      python3 script.py                       script content not inspected
#      ruby -e "File.write('f','')"           same
#      node -e "fs.writeFileSync('f','')"     same
#    Unlike `perl -i` (a dedicated in-place flag) or `sed -i`, these languages
#    embed file-write intent in arbitrary code; reliable detection would require
#    language-level parsing and is out of scope for a head-verb allowlist.
#
# 4. Append-only redirection (>>) is intentionally NOT flagged; only truncating
#    redirects (>, >|, &>, and `>& file` with a filename target) fire. An append
#    to a large file can still cause data loss but the false-positive cost of
#    flagging >> everywhere is too high.
#
# The head-verb allowlist deliberately trades these misses for a near-zero
# false-positive rate.
WRAPPERS = {
    "env",
    "sudo",
    "time",
    "nohup",
    "command",
    "exec",
    "builtin",
    "nice",
    "xargs",
    "timeout",
    "stdbuf",
    "setsid",
    "ionice",
    "doas",
}

# Wrapper options that consume the FOLLOWING token as a value, so the value must
# be skipped rather than mistaken for the real command head. Without this,
# ``sudo -u root rm`` reads ``root`` as the verb and misses the ``rm``.
_WRAPPER_VALUE_OPTS: "dict[str, set[str]]" = {
    "sudo":  {"-u", "-g", "-U", "-p", "-C", "-r", "-t", "-h",
              "--user", "--group", "--prompt", "--role", "--type"},
    "doas":  {"-u", "-C"},
    "nice":  {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata", "--pid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    # NOTE: of the ``-i``/``-I`` pair, only ``-I`` takes a SEPARATE next-token
    # value; ``-i`` is the deprecated glued alias whose replace-string is
    # optional and GLUED (``-iREPL`` /
    # bare ``-i`` == {}), so it must NOT consume the following token -- doing so
    # ate the command in ``xargs -i rm {}`` and skipped the snapshot.
    "xargs": {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a",
              "--replace", "--max-lines", "--max-args", "--max-procs",
              "--delimiter", "--arg-file", "--eof"},
    "env":   {"-u", "-S", "--unset", "--split-string", "-C", "--chdir"},
}

# git global options that take a value (so we must skip the value, not read it
# as the subcommand): `git -C <dir> restore` etc.
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}

# Control operators that separate one command segment from the next. shlex with
# ``punctuation_chars`` groups runs of ``();<>|&`` into operator tokens, so these
# match even when glued to a word (``echo hi;rm`` -> ``echo``, ``hi``, ``;`` ...).
_SEPARATOR_TOKENS = {";", "&&", "||", "|", "|&", "&"}

# Operator tokens that TRUNCATE a file target (vs append ``>>`` / fd-dup ``>&`` /
# input ``<``). ``&>`` redirects both stdout+stderr to a file (truncating).
_TRUNCATING_OPS = {">", ">|", "&>"}

# Redirect targets that are never destructive (truncating them is a no-op).
_NULL_TARGETS = {"/dev/null"}


# Modes that make an otherwise-destructive verb provably write NOTHING to the
# work tree. Recognising them avoids a full-tree rehash on the preexec path for a
# command that cannot lose data. Kept DELIBERATELY SMALL: a false "safe" here
# means no snapshot before real data loss, so only unambiguous, well-known
# no-write switches belong in this table -- never a heuristic.
#
# A truncating redirect (``tar -xOf a.tar f > out``) is checked separately and
# still fires, so the stdout modes stay safe to recognise.
#   verb -> (long options, short cluster letters)
NO_WRITE_MODES: "dict[str, tuple[set[str], set[str]]]" = {
    "rsync": ({"--dry-run"}, {"n"}),
    "tar": ({"--to-stdout"}, {"O"}),
}


def _has_no_write_mode(verb: str, tokens: List[str]) -> bool:
    """True when this invocation carries a provably-no-write mode for ``verb``."""
    spec = NO_WRITE_MODES.get(verb)
    if not spec:
        return False
    long_opts, letters = spec
    value_opts = _CLUSTER_VALUE_OPTS.get(verb, set())
    for index, t in enumerate(tokens[1:], start=1):
        # ``--`` ends option parsing: everything after it is an operand, so a
        # later ``--dry-run`` is a FILE NAME (``rsync -- src/ --dry-run`` really
        # copies) and must not be read as a mode.
        if t == "--":
            break
        if t in long_opts:
            return True
        if t.startswith("--"):
            continue
        if t.startswith("-"):
            cluster = t[1:]
            stop_at = value_opts
        elif verb == "tar" and index == 1:
            cluster = t          # tar's dashless leading bundle: ``tar xOf a.tar``
            # In the old dashless form every letter is an option and its value
            # arrives as a LATER argument, so nothing is glued on. Stopping at a
            # value-taking letter here would hide the flags behind it -- with
            # ``tar gxf OLD.snar backup.tar`` the ``g`` would mask the ``x``.
            stop_at = frozenset()
        else:
            continue
        # Same left-to-right scan as the trigger side, so a letter sitting inside
        # an attached option VALUE (``tar -xvfnotes.tar``) is not read as a flag.
        if _cluster_triggers(cluster, letters, stop_at):
            return True
    return False


def _split_lines(command: str) -> List[str]:
    """Split on UNQUOTED newlines into statements.

    A newline is a shell command separator, but shlex treats it as ordinary
    whitespace -- so a multi-line script collapses into one segment and only the
    first verb is judged. We split first, honouring single/double quotes and
    backslash escapes, then tokenise each line.
    """
    lines: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        if ch == "\n" and not in_single and not in_double:
            lines.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    lines.append("".join(buf))
    return [ln for ln in lines if ln.strip()]


def _tokenize(line: str) -> List[str]:
    """Tokenise one newline-free line, grouping control/redirect operators.

    ``punctuation_chars=True`` makes shlex emit operator tokens (``&&``, ``|``,
    ``;``, ``>``, ``>>``, ``>&`` ...) separately from words, even when glued on,
    which an exact-match-only separator check would have missed.
    Raises ``ValueError`` on unbalanced quotes (caller fires, erring toward a
    snapshot).
    """
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    # shlex defaults to commenters='#', which DISCARDS the rest of the line from
    # the first '#' -- even mid-word, and even though a POSIX shell only starts a
    # comment at a word boundary. That silently truncated real commands:
    #
    #     echo a#b; rm -rf notes   ->  ['echo', 'a']      -> judged SAFE
    #
    # i.e. no snapshot before an rm -rf. Under-firing is the one direction this
    # tool must never take, so comment handling is turned off entirely. A real
    # trailing comment then contributes harmless extra word tokens; the head-verb
    # check ignores them, and at worst a '#'-containing word costs one extra
    # (deduped) snapshot.
    lex.commenters = ''
    return list(lex)


def _is_redirect_op(tok: str) -> bool:
    """True for a redirect operator token (``>``, ``>>``, ``>|``, ``>&``, ``<`` ...).

    Separator tokens are matched before this is called, so a token made only of
    ``<>&|`` that contains ``<`` or ``>`` is a redirect (not a pipe/and/or).
    """
    return bool(tok) and all(c in "<>&|" for c in tok) and (">" in tok or "<" in tok)


def _has_truncating_redirect(tokens: List[str]) -> bool:
    """True when a token sequence truncates a real file (not /dev/null, not an
    fd-dup like ``2>&1``, not an append ``>>``)."""
    for i, tok in enumerate(tokens):
        target = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in _TRUNCATING_OPS:
            if target and target not in _NULL_TARGETS:
                return True
        elif tok == ">&":
            # ``>& file`` (bash/zsh) truncates BOTH stdout+stderr into a real
            # file, but ``>&2`` / ``2>&1`` fd-dup with a NUMERIC target does not.
            # Fire only when the target is a filename.
            if target and target not in _NULL_TARGETS and not target.isdigit():
                return True
    return False


def _segments_from_tokens(tokens: List[str]) -> List[List[str]]:
    """Split a token list into command segments on control operators.

    Redirect operator tokens (and their nature) are handled separately by
    :func:`_has_truncating_redirect`; here we drop them and their targets so a
    segment's head verb is the real command, not a redirect target.
    """
    segments: List[List[str]] = []
    current: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _SEPARATOR_TOKENS:
            if current:
                segments.append(current)
                current = []
        elif _is_redirect_op(tok):
            # 先頭リダイレクトは対象も除き、実際のコマンドを先頭語にする。
            i += 1
        else:
            current.append(tok)
            # shlex は先頭の `2>` を `2`, `>` に分けるため fd 番号も除く。
            if (len(current) == 1 and tok.isdigit()
                    and i + 1 < len(tokens)
                    and _is_redirect_op(tokens[i + 1])):
                current.pop()
        i += 1
    if current:
        segments.append(current)
    return segments


def _looks_like_duration(tok: str) -> bool:
    """True for a ``timeout`` DURATION positional like ``5``, ``1.5``, ``30s``."""
    if not tok:
        return False
    body = tok[:-1] if tok[-1] in "smhd" else tok
    try:
        float(body)
        return True
    except ValueError:
        return False


def _strip_wrappers(tokens: List[str]) -> List[str]:
    """Drop leading wrapper words, their flags+values, and ``VAR=value`` prefixes.

    e.g. ``xargs -0 rm`` -> ``rm``, ``sudo -u root rm`` -> ``rm``,
    ``nice -n 10 rm`` -> ``rm``, ``timeout 5 rm`` -> ``rm``, ``FOO=bar rm`` ->
    ``rm``. Value-taking wrapper options (``-u``/``-n``/...) consume their value
    so it is not mistaken for the command head, and ``timeout``'s positional
    DURATION is skipped too.
    """
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        verb = os.path.basename(tok) if "/" in tok else tok
        if verb in WRAPPERS:
            value_opts = _WRAPPER_VALUE_OPTS.get(verb, set())
            idx += 1
            # Skip this wrapper's flags. A value-taking option that does not glue
            # its value with ``=`` also consumes the following token.
            while idx < n and tokens[idx].startswith("-"):
                opt = tokens[idx]
                takes_value = "=" not in opt and opt in value_opts
                idx += 1
                if takes_value and idx < n:
                    idx += 1
            # ``timeout [opts] DURATION cmd``: the duration is a bare positional.
            if verb == "timeout" and idx < n and _looks_like_duration(tokens[idx]):
                idx += 1
            continue
        # Leading environment assignment like FOO=bar cmd ...
        if "=" in tok and not tok.startswith("=") and "/" not in tok.split("=")[0]:
            head = tok.split("=", 1)[0]
            if head.replace("_", "").isalnum():
                idx += 1
                continue
        break
    return tokens[idx:]


# Shell reserved words / compound-command prefixes that can sit at a segment
# head in front of the real verb. The segment splitter only breaks on the control
# operators in ``_SEPARATOR_TOKENS`` (``; && || | |& &``), so the word after a
# ``;`` in ``if ...; then rm -rf x; fi`` / ``for ...; do rm x; done`` / a brace
# group ``{ rm x; }`` becomes the head token and hides a plain destructive verb.
# Stripping these (over-fire is harmless) lets the real verb be judged. Subshell
# ``(`` is intentionally NOT stripped: its command-substitution sibling
# ``echo $(rm x)`` stays uncaught and it is a documented limitation.
_COMPOUND_PREFIXES = {"then", "do", "else", "elif", "{", "!"}


def _strip_compound_prefixes(tokens: List[str]) -> List[str]:
    """Drop leading shell reserved-word / compound-command prefixes from a segment."""
    idx = 0
    while idx < len(tokens) and tokens[idx] in _COMPOUND_PREFIXES:
        idx += 1
    return tokens[idx:]


def _git_subcommand(tokens: List[str]) -> str:
    """Return git's effective subcommand, skipping global options + values."""
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t in _GIT_VALUE_OPTS:
            i += 2  # skip the option AND its value (e.g. -C <dir>)
            continue
        if t.startswith("-"):
            i += 1  # other global flag with no separate value
            continue
        return t
    return ""


def segment_is_destructive(tokens: List[str]) -> bool:
    if not tokens:
        return False
    # Peel `then`/`do`/`else`/`elif`/`{`/`!` first so the real verb in an
    # if/for/while body or brace group is judged, then peel command wrappers
    # (`sudo`/`env`/`xargs`/...).
    tokens = _strip_compound_prefixes(tokens)
    if not tokens:
        return False
    tokens = _strip_wrappers(tokens)
    if not tokens:
        return False
    verb = os.path.basename(tokens[0]) if "/" in tokens[0] else tokens[0]
    # A provably-no-write mode (``rsync --dry-run``, ``tar -xO``) short-circuits
    # BEFORE any trigger check: the command cannot touch the work tree, so making
    # the preexec path rehash the whole tree first is pure waste. A truncating
    # redirect is judged separately and still fires.
    if _has_no_write_mode(verb, tokens):
        return False
    if verb in DESTRUCTIVE_VERBS:
        return True
    # File-overwriting verbs that truncate an arg unless an append flag is given.
    if verb in DESTRUCTIVE_UNLESS_APPEND:
        append_flags = DESTRUCTIVE_UNLESS_APPEND[verb]
        if not any(t in append_flags for t in tokens[1:]):
            # ``tee`` truncates its FILE ARGUMENTS; a bare ``tee`` (or only
            # ``tee /dev/null``) is a harmless stdin->stdout pass-through, so do
            # not fire on it -- otherwise every ``... | tee`` spams a snapshot
            # Require a real, non-/dev/null file target.
            targets = [
                t for t in tokens[1:]
                if not t.startswith("-") and t not in _NULL_TARGETS
            ]
            if targets:
                return True
    if verb == "git":
        # Intentional over-fire (accepted): a bare destructive git
        # subcommand fires on the subcommand name without flag inspection, so
        # safe forms (``git stash list``, mixed ``git reset``, ``git restore
        # --staged``, ``git checkout -b``) also trigger a snapshot. Over-firing
        # on the snapshot path is harmless (an extra, deduped capture); under-
        # firing would risk data loss, so we err toward firing.
        sub = _git_subcommand(tokens)
        if sub in DESTRUCTIVE_GIT_SUBCMDS:
            return True
        # `git branch` only clobbers refs with a delete flag.
        if sub == "branch" and any(t in _GIT_BRANCH_DELETE_FLAGS for t in tokens):
            return True
        # `git worktree` only touches files for remove/prune/move/repair.
        if sub == "worktree" and any(
                t in _GIT_WORKTREE_DESTRUCTIVE_SUBS for t in tokens):
            return True
    # Flag-gated in-place editors: sed -i, awk -i, perl -i, including bundled
    # (``perl -pi``, ``sed -Ei``) and glued-suffix (``sed -i.bak``) forms. Only
    # dashed tokens before ``--`` are scanned, so a script argument such as
    # ``sed -e s/i/x/ f`` cannot fire. A script that is itself a separate
    # dash-led token (``sed -e -i ...``) may over-fire: a harmless extra snapshot.
    if verb in DESTRUCTIVE_FLAG_CMDS:
        spec = DESTRUCTIVE_FLAG_CMDS[verb]
        letters = {s for s in spec if not s.startswith("--")}
        long_opts = {s for s in spec if s.startswith("--")}
        value_opts = _CLUSTER_VALUE_OPTS.get(verb, set())
        for t in tokens[1:]:
            if t == "--":
                break
            if t.startswith("--"):
                if any(t == o or t.startswith(o + "=") for o in long_opts):
                    return True
                continue
            if t.startswith("-") and _cluster_triggers(
                    t[1:], letters, value_opts, skip_digits=True):
                return True
    # Clustered short options (``tar -xzf``, ``ln -sf``). Only dashed tokens are
    # scanned, plus tar's dashless leading bundle (``tar xzf a.tar``) which is
    # restricted to the FIRST argument so an ordinary filename containing the
    # trigger letter (``tar -tf box``) cannot fire.
    if verb in DESTRUCTIVE_CLUSTER_FLAG_CMDS:
        spec = DESTRUCTIVE_CLUSTER_FLAG_CMDS[verb]
        letters = {s for s in spec if not s.startswith("--")}
        long_opts = {s for s in spec if s.startswith("--")}
        value_opts = _CLUSTER_VALUE_OPTS.get(verb, set())
        for index, t in enumerate(tokens[1:], start=1):
            if t == "--":
                break
            if t in long_opts:
                return True
            if t.startswith("--"):
                continue
            if t.startswith("-"):
                cluster = t[1:]
                stop_at = value_opts
            elif verb == "tar" and index == 1:
                cluster = t
                # Dashless old-option bundle: values are separate arguments, so
                # nothing is glued on and stopping early would hide a trigger
                # (``tar gxf OLD.snar backup.tar`` extracts).
                stop_at = frozenset()
            else:
                continue
            if _cluster_triggers(cluster, letters, stop_at):
                return True
    return False


def _cluster_triggers(cluster: str, letters: "set[str]", value_opts: "set[str]",
                      skip_digits: bool = False) -> bool:
    """True when a short-option bundle contains a trigger letter.

    Scans left to right and stops at the first option that consumes the rest of
    the token as its value (``-xvfbackup.tar``: ``f`` takes ``backup.tar``). This
    is what lets an attached value be handled correctly in BOTH directions --
    ``tar -xvfbackup.tar`` fires because ``x`` precedes ``f``, while
    ``tar -tvfxyz.tar`` does not, because the ``x`` sits inside the file name.
    A non-letter before any value option means this is not an option bundle at
    all (a path, a number), so stop rather than guess. ``skip_digits`` steps over
    digits instead (perl's ``-0777pi``: ``-0`` takes optional digits); it is only
    used on the trigger side, never for the no-write scan, where reading further
    could only turn a real write into a "safe" verdict.
    """
    for char in cluster:
        if char in letters:
            return True
        if char in value_opts:
            return False
        if skip_digits and char.isdigit():
            continue
        if not char.isalpha():
            return False
    return False


def looks_destructive(command: str) -> bool:
    """True when any segment's head verb is destructive or a file is truncated.

    Multi-line scripts are split on unquoted newlines first; each line is
    tokenised with operator grouping so destructive verbs glued to a separator
    (``a;rm``, ``a&&rm``) or living on a later line are still seen. On a
    tokenisation error (unbalanced quotes) we err toward firing -- the safety net
    should snapshot precisely when a command is too ambiguous to trust.
    """
    if not command or not command.strip():
        return False
    try:
        for line in _split_lines(command):
            tokens = _tokenize(line)
            if _has_truncating_redirect(tokens):
                return True
            for seg in _segments_from_tokens(tokens):
                if segment_is_destructive(seg):
                    return True
    except ValueError:
        return True
    return False
