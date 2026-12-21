"""Small allowlist of literal queries, never a shell authorization boundary."""

import re
import shlex


def _options(words, values, switches=()):
    it = iter(words)
    for flag in it:
        if flag in switches:
            continue
        if flag not in values:
            return False
        value = next(it, "")
        if not value or value.startswith("-"):
            return False
    return True


def observation(command):
    """Only recognize one simple call. Reject substitutions and compound syntax."""
    if not isinstance(command, str) or any(c in command for c in "\n\r\x00$`\\"):
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return False
    if not words or any(
        re.fullmatch("[;&|<>()]+", w) or any(c in w for c in "*?~") for w in words
    ):
        return False
    if words[0] == "env":
        words = words[1:]
        while words and words[0] in {
            "LARKSUITE_CLI_NO_UPDATE_NOTIFIER=1",
            "LARKSUITE_CLI_NO_SKILLS_NOTIFIER=1",
        }:
            words = words[1:]
        if not words or words[0] not in ("lark-cli", "/opt/homebrew/bin/lark-cli"):
            return False
    exe, *args = words
    if exe in ("pwd", "whoami", "uname", "date", "/bin/date"):
        return not args or (exe.endswith("date") and args == ["-u"])
    if exe in ("ls", "cat", "head", "tail", "wc", "grep", "/bin/ls", "/bin/cat"):
        return True
    if exe in ("gh", "/opt/homebrew/bin/gh"):
        if len(args) < 2:
            return False
        if args[0] == "api":
            return (
                bool(re.fullmatch(r"(?:/)?[a-zA-Z0-9][a-zA-Z0-9_./-]*", args[1]))
                and args[1] not in {"graphql", "/graphql"}
                and _options(args[2:], {"--jq", "-q"}, {"--paginate"})
            )
        return args[:2] in (
            ["pr", "list"],
            ["repo", "list"],
            ["run", "list"],
            ["issue", "list"],
        ) and _options(
            args[2:],
            {
                "--repo",
                "--limit",
                "--state",
                "--head",
                "--json",
                "--jq",
                "--branch",
                "--author",
            },
        )
    if exe in ("lark-cli", "/opt/homebrew/bin/lark-cli"):
        return args[:2] in (
            ["docs", "+fetch"],
            ["base", "+record-search"],
            ["drive", "+search"],
        ) and _options(
            args[2:],
            {
                "--doc",
                "--doc-format",
                "--as",
                "--scope",
                "--keyword",
                "--context-after",
                "--base-token",
                "--table-id",
                "--search-field",
                "--limit",
                "--field-id",
                "--format",
                "--creator-ids",
                "--sort",
                "--page-size",
                "--jq",
            },
        )
    if exe in ("curl", "/usr/bin/curl"):
        # Only a single HTTPS retrieval, no redirects, credentials, uploads,
        # configurable methods or writable output paths.
        addresses = 0
        it = iter(args)
        for item in it:
            if item in {
                "-q",
                "-s",
                "-sS",
                "-I",
                "--head",
                "--silent",
                "--show-error",
                "--fail",
            }:
                continue
            if item in {"--max-time", "--connect-timeout"} and next(it, "").isdigit():
                continue
            if item in {"-o", "--output"} and next(it, "") == "/dev/null":
                continue
            if re.fullmatch(r"https://[a-zA-Z0-9._/-]+", item):
                addresses += 1
                continue
            return False
        return addresses == 1
    return False
