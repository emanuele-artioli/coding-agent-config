"""Shell mistake checks ported from the user's Claude guard.

Returns reasons only; the caller denies them rather than emitting Codex's
unsupported ``ask`` decision. This is a command-text guard, not a sandbox.

Only irreversible steps are flagged: rewriting or deleting remote history,
discarding local work, and recursive deletion of protected or sweeping
targets. Ordinary pushes (to any branch, fast-forward only) and pull-request
merges are revertible and pass (user decision, 2026-12-19).
"""

import os
import re
import shlex

MAX_DEPTH = 5
DENY = "deny"
ASK = "ask"
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
SEPARATORS = {";", ";;", "&&", "||", "|", "|&", "&", "(", ")", "{", "}"}
REDIRECT = re.compile(r"^[<>&]+$")
SHELL_C_FLAG = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")
PROTECTED_RM = ("/home/itec/emanuele/Datasets", "/home/itec/emanuele/Models", "Datasets", "Models")
SWEEPING_RM = {"/", "~", "~/", "$HOME", "${HOME}", ".", "./", "..", "../", "*", "/*", "~/*"}
FORCE_PUSH_FLAGS = {"--force", "--mirror", "--delete", "--prune"}
GIT_OPTS_WITH_VALUE = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
    "--super-prefix", "--config-env",
}
GIT_OPTS_NO_VALUE = {
    "-p", "-P", "--paginate", "--no-pager", "--bare", "--no-replace-objects",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs", "--no-optional-locks",
}
GIT_INFO_FLAGS = {"--version", "--help"}


def short_flags(token):
    """The letters of a single-dash flag cluster such as -fd; empty otherwise."""
    if token.startswith("-") and not token.startswith("--"):
        return token[1:]
    return ""


def split_segments(text):
    """Split command text into simple commands on shell separators."""
    text = text.replace("\n", " ; ").replace("`", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    segments, current, skip_next = [], [], False
    for token in list(lexer):
        if skip_next:
            skip_next = False
        elif token in SEPARATORS:
            if current:
                segments.append(current)
            current = []
        elif REDIRECT.match(token):
            skip_next = True
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def check_push(flags, positional):
    """Deny only pushes that rewrite or delete remote refs; a plain push is revertible."""
    for flag in flags:
        if flag in FORCE_PUSH_FLAGS or flag.startswith(("--force-with-lease", "--force-if-includes")):
            return [(DENY, "git push with --force, --mirror, --delete or --prune rewrites or deletes remote history")]
        if "f" in short_flags(flag) or "d" in short_flags(flag):
            return [(DENY, "git push -f or -d rewrites or deletes remote history")]
    for ref in positional[1:]:  # positional[0] is the remote
        if ref.startswith(("+", ":")):
            return [(DENY, f"git push refspec {ref!r} forces or deletes a remote ref")]
    return []


def check_git_subcommand(sub, rest, cwd):
    flags = [arg for arg in rest if arg.startswith("-") and arg != "-"]
    positional = [arg for arg in rest if not arg.startswith("-")]
    if sub == "push":
        return check_push(flags, positional)
    if sub == "reset" and "--hard" in rest:
        return [(DENY, "git reset --hard discards uncommitted work")]
    if sub == "clean" and any(arg == "--force" or "f" in short_flags(arg) for arg in flags):
        return [(DENY, "git clean -f deletes untracked files")]
    if sub == "worktree" and rest[:1] == ["remove"]:
        return [(DENY, "git worktree remove deletes a checkout")]
    if sub == "reflog" and rest[:1] == ["expire"]:
        return [(DENY, "git reflog expire destroys recovery history")]
    if sub == "gc" and any(arg.startswith("--prune") for arg in flags):
        return [(DENY, "git gc --prune deletes unreachable objects")]
    return []


def check_git(args, cwd):
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in GIT_INFO_FLAGS:
            return []
        if arg in GIT_OPTS_WITH_VALUE:
            if arg == "-C" and index + 1 < len(args) and cwd:
                cwd = os.path.join(cwd, args[index + 1])
            index += 2
        elif arg in GIT_OPTS_NO_VALUE or arg.startswith(
            ("--git-dir=", "--work-tree=", "--namespace=", "--exec-path=", "--config-env=")
        ):
            index += 1
        elif arg.startswith("-"):
            return []  # unknown global option: leave it to the native rules
        else:
            break
    if index >= len(args):
        return []
    return check_git_subcommand(args[index], args[index + 1:], cwd)


def check_rm(rest):
    flags = [arg for arg in rest if arg.startswith("-") and arg != "-"]
    if not any(arg == "--recursive" or "r" in short_flags(arg) or "R" in short_flags(arg) for arg in flags):
        return []
    for target in (arg for arg in rest if not arg.startswith("-")):
        stripped = target.rstrip("/") or "/"
        if target in SWEEPING_RM or stripped in SWEEPING_RM:
            return [(ASK, f"recursive rm of {target!r} sweeps a whole tree")]
        if any(stripped == p or stripped.startswith(p + "/") or ("/" + p + "/") in ("/" + stripped + "/")
               for p in PROTECTED_RM):
            return [(ASK, f"recursive rm of {target!r} touches the shared Datasets or Models store")]
    return []


def check_ssh(rest, depth):
    results = []
    for arg in rest:
        if any(char.isspace() for char in arg):
            results += evaluate(arg, depth + 1)  # a remote command; its directory is unknown
    return results


def check_shell(rest, depth, cwd):
    for index, arg in enumerate(rest):
        if SHELL_C_FLAG.match(arg):
            if index + 1 < len(rest):
                return evaluate(rest[index + 1], depth + 1, cwd)
            return []
    return []


def evaluate(text, depth=0, cwd=None):
    """Return (level, reason) pairs for every destructive or explicit-authority step."""
    if depth > MAX_DEPTH:
        return []
    try:
        segments = split_segments(text)
    except ValueError:
        return []
    results = []
    for segment in segments:
        if not segment:
            continue
        if segment[0] == "cd":  # follow `cd dir && git push` for current-branch checks
            target = segment[1] if len(segment) > 1 else os.path.expanduser("~")
            cwd = os.path.join(cwd, os.path.expanduser(target)) if cwd else None
            continue
        # The first recognised program in a simple command decides it; its own
        # arguments are analysed by the matching check, not scanned again.
        for index, token in enumerate(segment):
            name = os.path.basename(token)
            rest = segment[index + 1:]
            if name == "git":
                results += check_git(rest, cwd)
            elif name == "rm":
                results += check_rm(rest)
            elif name == "ssh":
                results += check_ssh(rest, depth)
            elif name in SHELLS:
                results += check_shell(rest, depth, cwd)
            elif name == "eval":
                results += evaluate(" ".join(rest), depth + 1, cwd)
            else:
                continue
            break
    return results

