"""Read and validate a Linux/Bash Quickstart without running its commands."""

import hashlib
import ipaddress
import os
import re
import shlex
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from markdown_it import MarkdownIt


class PlanBlocked(ValueError):
    """The selected Quickstart cannot be planned with the supported profile."""


@dataclass
class Step:
    line: int
    argv: list[str]
    expected_status: int | None = None


@dataclass
class Plan:
    schema_version: int
    repo: str
    commit: str
    readme: str
    section: str
    profile: str
    readme_sha256: str
    steps: list[Step]


FILE_MODES = {"100644", "100755"}
DIRECTORY_MODE = "040000"
COMPOSE_FLAGS = {"-d", "--detach", "--wait", "--build", "--no-build"}
CURL_FLAGS = {"--fail", "--silent", "--show-error"}
GIT_REPOSITORY_OVERRIDES = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE",
}
# Match simple shell words and retain quoting until shlex decodes them.
SHELL_WORD = (
    r"""(?:[^\s'"\\;&|<>()$`*?\[\]{}~#\x00-\x1f\x7f]"""
    r"""|'[^'\x00-\x1f\x7f]*'|"[^"$`\\\x00-\x1f\x7f]*")+"""
)
SHELL_LINE = re.compile(rf"(?P<command>{SHELL_WORD}(?:[ \t]+{SHELL_WORD})*)(?:[ \t]+#.*)?")
LOOPBACK_AUTHORITY = re.compile(r"(?:localhost|[0-9.]+|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?", re.IGNORECASE)


def build_plan(
    repo: Path,
    ref: str,
    readme: str,
    section: str,
    expect_status: int = 200,
    *,
    git_env: dict[str, str] | None = None,
) -> Plan:
    if not 100 <= expect_status <= 599:
        raise PlanBlocked("the expected HTTP status must be between 100 and 599")

    env = {
        name: value for name, value in (os.environ if git_env is None else git_env).items()
        if name not in GIT_REPOSITORY_OVERRIDES
    }
    env["GIT_NO_LAZY_FETCH"] = "1"
    root_path = run_git(repo, env, "rev-parse", "--show-toplevel").removesuffix(b"\n")
    root = Path(os.fsdecode(root_path))
    revision = run_git(root, env, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    commit = revision.decode("ascii").strip()

    modes = {".": DIRECTORY_MODE}
    objects = {}
    tree = run_git(root, env, "ls-tree", "-r", "-t", "-z", commit)
    for entry in tree.split(b"\0")[:-1]:
        metadata, _, path = entry.partition(b"\t")
        mode, _, object_id = metadata.decode("ascii").split()
        name = path.decode("utf-8", errors="surrogateescape")
        modes[name] = mode
        objects[name] = object_id

    readme = _checkout_path(readme, ".", modes)
    if modes.get(readme) not in FILE_MODES:
        raise PlanBlocked(f"{readme}: expected a regular README file tracked at {commit}")
    content = run_git(root, env, "cat-file", "blob", objects[readme])
    try:
        markdown = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise PlanBlocked(f"{readme}: expected a UTF-8 README") from error

    steps = []
    cwd = "."
    http_line = None
    for line, command in _section_commands(markdown, readme, section):
        try:
            argv = _command_arguments(command)
            match argv:
                case ["cd", path]:
                    cwd = _checkout_path(path, cwd, modes)
                    if modes.get(cwd) != DIRECTORY_MODE:
                        raise PlanBlocked(f"cd requires a tracked directory: {path!r}")
                case ["cp", source, destination]:
                    _validate_copy(source, destination, cwd, modes)
                case ["docker", "compose", "up", *args]:
                    _validate_compose(args)
                case ["curl", *args]:
                    _validate_curl(args)
                    if http_line is not None:
                        raise PlanBlocked(f"expected one curl check, already found at line {http_line}")
                    http_line = line
                case _:
                    raise PlanBlocked("expected cd, cp, docker compose up, or curl with supported arguments")
        except PlanBlocked as error:
            raise PlanBlocked(f"{readme}:{line}: {error}") from error
        steps.append(Step(line, argv, expect_status if http_line == line else None))

    if http_line is None:
        raise PlanBlocked(f"{readme}: section {section!r} must document a curl check for a loopback HTTP URL")
    return Plan(
        schema_version=1,
        repo=str(root),
        commit=commit,
        readme=readme,
        section=section,
        profile="linux-bash",
        readme_sha256=hashlib.sha256(content).hexdigest(),
        steps=steps,
    )


def run_git(repo: Path, env: dict[str, str], *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", *args], cwd=repo, env=env,
            capture_output=True, check=True, timeout=60,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", errors="replace").strip()
        raise PlanBlocked(f"Git {' '.join(args[:2])} failed: {detail or f'exit {error.returncode}'}") from error
    except subprocess.TimeoutExpired as error:
        raise PlanBlocked(f"Git {' '.join(args[:2])} timed out after {error.timeout} seconds") from error
    except OSError as error:
        raise PlanBlocked(f"cannot run Git in {repo}: {error}") from error
    return result.stdout


def _section_commands(markdown: str, readme: str, section: str) -> Iterator[tuple[int, str]]:
    tokens = MarkdownIt("commonmark").parse(markdown)
    headings = [
        (index, token) for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0
    ]
    matches = []
    for index, heading in headings:
        title = "".join(
            child.content for child in tokens[index + 1].children or []
            if child.type in {"text", "code_inline"}
        )
        if title == section:
            matches.append((index, heading))
    if not matches:
        raise PlanBlocked(f"{readme}: section {section!r} was not found")
    if len(matches) > 1:
        lines = ", ".join(str(heading.map[0] + 1) for _, heading in matches)
        raise PlanBlocked(f"{readme}: section {section!r} is ambiguous (lines {lines})")

    start, heading = matches[0]
    end = next((index for index, other in headings if index > start and other.tag <= heading.tag), len(tokens))
    for token in tokens[start + 1:end]:
        if token.type not in {"fence", "code_block"} or not token.content.strip():
            continue
        first_line = token.map[0] + 1
        if token.type != "fence" or token.info.strip() not in {"bash", "sh"}:
            raise PlanBlocked(f"{readme}:{first_line}: select a section with code blocks fenced as bash or sh")
        for line, source in enumerate(token.content.split("\n"), first_line + 1):
            command = source.strip(" \t")
            if command and not command.startswith("#"):
                yield line, command


def _command_arguments(command: str) -> list[str]:
    match = SHELL_LINE.fullmatch(command)
    if match is None:
        raise PlanBlocked("unsupported shell syntax; use one simple command per line")
    return shlex.split(match["command"])


def _checkout_path(path: str, cwd: str, modes: dict[str, str]) -> str:
    if not path or path.startswith(("/", "-")) or "\\" in path or re.match(r"^[A-Za-z]:", path):
        raise PlanBlocked(f"expected a relative checkout path: {path!r}")

    parts = [] if cwd == "." else cwd.split("/")
    components = path.split("/")
    for index, component in enumerate(components):
        if component in {"", "."}:
            continue
        if component == "..":
            if not parts:
                raise PlanBlocked(f"path escapes the checkout: {path!r}")
            parts.pop()
            continue
        if component.casefold() == ".git":
            raise PlanBlocked(f"path references Git metadata: {path!r}")
        parts.append(component)
        mode = modes.get("/".join(parts))
        if mode in {"120000", "160000"}:
            raise PlanBlocked(f"path uses a symlink or submodule: {path!r}")
        if index < len(components) - 1 and mode != DIRECTORY_MODE:
            raise PlanBlocked(f"path requires a tracked directory: {path!r}")
    return "/".join(parts) or "."


def _validate_copy(source: str, destination: str, cwd: str, modes: dict[str, str]) -> None:
    source_path = _checkout_path(source, cwd, modes)
    if modes.get(source_path) not in FILE_MODES:
        raise PlanBlocked(f"cp requires a tracked or previously copied file: {source!r}")
    target = _checkout_path(destination, cwd, modes)
    if modes.get(target) == DIRECTORY_MODE:
        target = _checkout_path(f"./{source_path.rsplit('/', 1)[-1]}", target, modes)
    if target in modes and modes[target] not in FILE_MODES:
        raise PlanBlocked(f"cp requires a file destination: {destination!r}")
    modes[target] = "100644"


def _validate_compose(args: list[str]) -> None:
    options = iter(args)
    for option in options:
        if option in COMPOSE_FLAGS:
            continue
        flag, separator, value = option.partition("=")
        if flag != "--wait-timeout":
            raise PlanBlocked("unsupported docker compose up argument")
        if not separator:
            value = next(options, "")
        if not re.fullmatch(r"0*[1-9][0-9]*", value):
            raise PlanBlocked("--wait-timeout requires a positive integer in seconds")


def _validate_curl(args: list[str]) -> None:
    if not args or any(flag not in CURL_FLAGS and not re.fullmatch(r"-[fsS]+", flag) for flag in args[:-1]):
        raise PlanBlocked("curl accepts only fail, silent, and show-error flags followed by one HTTP URL")

    url = args[-1]
    message = "curl requires an explicit loopback HTTP(S) URL with a path"
    if re.search(r"[\s\\\x00-\x1f\x7f]", url) or "#" in url:
        raise PlanBlocked(message)
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not LOOPBACK_AUTHORITY.fullmatch(parsed.netloc)
            or not parsed.path
            or parsed.port == 0
            or re.search(r"[\[\]{}]", parsed.path + parsed.query)
        ):
            raise ValueError(message)
        if parsed.hostname != "localhost" and not ipaddress.ip_address(parsed.hostname).is_loopback:
            raise ValueError(message)
    except ValueError as error:
        raise PlanBlocked(message) from error
