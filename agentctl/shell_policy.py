"""Shell mistake checks ported from the user's Claude guard.

Returns reasons only; the caller denies them rather than emitting Codex's
unsupported ``ask`` decision. This is a command-text guard, not a sandbox.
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
PROTECTED_BRANCHES = {"main", "master"}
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


def current_branch(directory):
    """The checked-out branch of the repository containing `directory`, or None."""
    if not directory:
        return None
    path = os.path.abspath(directory)
    while True:
        dotgit = os.path.join(path, ".git")
        if os.path.isdir(dotgit):
            head = os.path.join(dotgit, "HEAD")
            break
        if os.path.isfile(dotgit):  # linked worktree: ".git" names the real git dir
            try:
                with open(dotgit) as handle:
                    line = handle.read().strip()
            except OSError:
                return None
            if not line.startswith("gitdir:"):
                return None
            gitdir = line[len("gitdir:"):].strip()
            head = os.path.join(path, gitdir, "HEAD")
            break
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    try:
        with open(head) as handle:
            content = handle.read().strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    return content[len(prefix):] if content.startswith(prefix) else None


def check_push(flags, positional, cwd):
    for flag in flags:
        if flag in FORCE_PUSH_FLAGS or flag.startswith(("--force-with-lease", "--force-if-includes")):
            return [(DENY, "git push with --force, --mirror, --delete or --prune rewrites or deletes remote history")]
        if "f" in short_flags(flag) or "d" in short_flags(flag):
            return [(DENY, "git push -f or -d rewrites or deletes remote history")]
    if "--all" in flags or "--branches" in flags:
        return [(ASK, "git push --all pushes every branch, including main")]
    results = []
    refs = positional[1:]  # positional[0] is the remote
    dests = []
    for ref in refs:
        if ref.startswith(("+", ":")):
            return [(DENY, f"git push refspec {ref!r} forces or deletes a remote ref")]
        dest = ref.split(":", 1)[1] if ":" in ref else ref
        dests.append(dest.replace("refs/heads/", "", 1))
    if not refs or any(dest in ("HEAD", "@") for dest in dests):
        # A bare push, or a push of HEAD, goes to the current branch.
        branch = current_branch(cwd)
        if branch is None:
            results.append((ASK, "git push of the current branch, which could not be determined"))
        else:
            dests.append(branch)
    for dest in dests:
        if dest in PROTECTED_BRANCHES:
            results.append((ASK, f"git push to {dest!r} needs your explicit go-ahead"))
    return results


def check_git_subcommand(sub, rest, cwd):
    flags = [arg for arg in rest if arg.startswith("-") and arg != "-"]
    positional = [arg for arg in rest if not arg.startswith("-")]
    if sub == "push":
        return check_push(flags, positional, cwd)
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


def check_api_merge(rest):
    method = None
    for index, arg in enumerate(rest):
        if arg in {"-X", "--method", "--request"} and index + 1 < len(rest):
            method = rest[index + 1].upper()
        elif arg.startswith(("--method=", "--request=")):
            method = arg.split("=", 1)[1].upper()
        elif arg.startswith("-X") and len(arg) > 2:
            method = arg[2:].upper()
    mutation = any(re.search(r"\b(?:mergePullRequest|mergeBranch|enablePullRequestAutoMerge)\b", arg)
                   for arg in rest)
    endpoint = any(re.search(r"/repos/[^/]+/[^/]+/(?:pulls/[^/]+/merge|merges)/?(?:[?#]|$)", "/" + arg.lstrip("/"))
                   for arg in rest)
    if mutation or (method not in {"GET", "HEAD", "OPTIONS"} and endpoint):
        return [(ASK, "GitHub API merge needs your explicit go-ahead")]
    return []


def check_gh(rest):
    if "pr" in rest and "merge" in rest:
        return [(ASK, "gh pr merge needs your explicit go-ahead")]
    return check_api_merge(rest) if "api" in rest else []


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
            elif name == "gh":
                results += check_gh(rest)
            elif name == "curl":
                results += check_api_merge(rest)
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

