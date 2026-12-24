"""Check documentation against the checkout, CLI parser and harness parameter declarations."""

import argparse
import contextlib
import io
import re
import shlex
import subprocess
from functools import lru_cache
from html.parser import HTMLParser
from itertools import batched
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from phai_eval.cli import parser as phai_parser
from phai_eval.contracts.packages.evaluation_parameters import (
    BUILTIN_PARAMETER_FILES,
    read_parameters,
    render_parameters,
)

ROOT = Path(__file__).resolve().parents[1]
ROOT_DOCUMENTS = {"README.md", "AGENTS.md", "CLAUDE.md"}
MARKDOWN = MarkdownIt().enable("table")


def parent_directories(existing):
    return {str(parent) for p in existing for parent in Path(p).parents}


def tracked_documents() -> tuple[list[str], set[str], set[str]]:
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        text=True,
    )
    existing = {p for p in tracked.split("\0") if p and (ROOT / p).exists()}
    documents = sorted(
        p
        for p in existing
        if p.endswith(".md") and ("/" not in p or p.startswith(("docs/", "publish/")))
    )
    return documents, existing, parent_directories(existing)


def version_record(document: str) -> bool:
    return Path(document).parent == Path("docs/releases")


def root_doc_failures(existing):
    return [
        f"{name}: move root Markdown under docs/"
        for name in sorted(existing)
        if "/" not in name and name.endswith(".md") and name not in ROOT_DOCUMENTS
    ]


@lru_cache(maxsize=32)
def blocks(text: str):
    return MARKDOWN.parse(text)


def inline_tokens(block):
    number = block.map[0] + 1
    for token in block.children:
        yield number, token
        if token.type in {"softbreak", "hardbreak"}:
            number += 1


HTML_ANCHOR = re.compile(r"""<a\s+[^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)


def anchors(path: Path) -> set[str]:
    headings, explicit = set(), set()
    tokens = blocks(path.read_text())
    for i, block in enumerate(tokens):
        if block.type == "heading_open":
            heading = "".join(
                t.content for t in tokens[i + 1].children if t.type in {"text", "code_inline"}
            )
            base = re.sub(r"[^\w -]", "", heading.strip().lower()).replace(" ", "-")
            slug = base
            count = 0
            while slug in headings:
                count += 1
                slug = f"{base}-{count}"
            headings.add(slug)
        elif block.type == "html_block":
            explicit.update(HTML_ANCHOR.findall(block.content))
        elif block.type == "inline":
            for token in block.children:
                if token.type == "html_inline":
                    explicit.update(HTML_ANCHOR.findall(token.content))
    return headings | explicit


class HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attribute = {"a": "href", "img": "src"}.get(tag)
        if attribute and (target := dict(attrs).get(attribute)):
            self.links.append((self.getpos()[0], target))


def link_targets(block):
    if block.type == "html_block":
        tokens = [(block.map[0] + 1, block)]
    elif block.type == "inline":
        tokens = inline_tokens(block)
    else:
        return
    for number, token in tokens:
        if token.type == "link_open":
            yield number, token.attrs["href"]
        elif token.type == "image":
            yield number, token.attrs["src"]
        elif token.type in {"html_block", "html_inline"}:
            parser = HTMLLinks()
            parser.feed(token.content)
            parser.close()
            for line, target in parser.links:
                yield number + line - 1, target


def relative_links(path: Path):
    for block in blocks(path.read_text()):
        for number, target in link_targets(block):
            url = urlsplit(target)
            if url.scheme or url.netloc:
                continue
            resolved = (path.parent / unquote(url.path)).resolve() if url.path else path
            yield number, target, resolved, unquote(url.fragment)


def link_failures(documents, existing, directories):
    failures, checked = [], 0
    for document in documents:
        for number, target, resolved, fragment in relative_links(ROOT / document):
            checked += 1
            relative = (
                resolved.relative_to(ROOT).as_posix() if resolved.is_relative_to(ROOT) else None
            )
            if relative not in existing and relative not in directories:
                failures.append(f"{document}:{number}: broken link {target}")
            elif (
                fragment
                and relative in existing
                and resolved.suffix == ".md"
                and fragment not in anchors(resolved)
            ):
                failures.append(f"{document}:{number}: missing anchor {target}")
    return failures, checked


def inventory_failures(existing):
    document = "docs/harnesses/README.md"
    if document not in existing:
        return [f"{document}: missing harness inventory"]
    targets = {resolved for _, _, resolved, _ in relative_links(ROOT / document)}
    failures = []
    for name in sorted(existing):
        if not re.fullmatch(
            r"(?:harnesses/[^/]+|examples/(?:[^/]+/)*harness)/phai-harness\.toml", name
        ):
            continue
        package = (ROOT / name).parent
        guide = (ROOT / document).with_name(f"{package.name}.md")
        if package not in targets and guide not in targets:
            failures.append(f"{document}: missing link for {package.relative_to(ROOT)}")
    return failures


PROGRAM = re.compile(
    r"^(?:\$\s+)?(?:\w+=\S+\s+)*(?:sudo\s+)?(?:uv\s+run\s+(?:--frozen\s+)?)?"
    r"(?:\S*/bin/)?phai(?=\s|$)"
)
PARTIAL = (
    "the following arguments are required",
    "expected one argument",
    "expected at least one argument",
)


def code_spans(document):
    for block in blocks((ROOT / document).read_text()):
        if block.type == "inline":
            for number, token in inline_tokens(block):
                if token.type == "code_inline":
                    yield number, token.content


# Split before shlex removes quoting, so separators inside arguments stay literal.
SHELL_PART = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?<!\S)#.*|(?P<separator>&&|\|\||;|$)""")


def phai_commands(line):
    start = 0
    for match in SHELL_PART.finditer(line):
        if match["separator"] is not None:
            segment = line[start : match.start()].strip()
            if PROGRAM.match(segment):
                yield segment
            start = match.end()


def commands(document):
    for number, span in code_spans(document):
        for command in phai_commands(span):
            yield number, command, True
    for block in blocks((ROOT / document).read_text()):
        if block.type != "fence":
            continue
        lines = iter(enumerate(block.content.splitlines(), block.map[0] + 2))
        for number, line in lines:
            command = line.strip()
            while command.endswith("\\") and (continuation := next(lines, None)):
                command = command[:-1] + " " + continuation[1].strip()
            for segment in phai_commands(command):
                yield number, segment, False


def unknown_options(parser: argparse.ArgumentParser, argv: list[str]) -> list[str]:
    """Options in ``argv`` that the (sub)parser at their position does not define.

    argparse reports missing required arguments before unrecognized ones, so a
    partial command is checked for unknown options separately.
    """
    unknown = []
    for token in argv:
        if token == "--":
            break
        subparsers = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if subparsers and token in subparsers[0].choices:
            parser = subparsers[0].choices[token]
        elif token.startswith("-") and len(token) > 1:
            name = token.split("=", 1)[0]
            options = parser._option_string_actions
            if name not in options and not (
                name.startswith("--") and any(o.startswith(name) for o in options)
            ):
                unknown.append(token)
    return unknown


def command_error(command: str, inline: bool) -> str | None:
    shell = shlex.shlex(PROGRAM.sub("", command), posix=True, punctuation_chars="|&;")
    shell.whitespace_split = True
    argv = []
    try:
        for token in shell:
            if token == "|" or re.match(r"\d*>", token):
                break
            argv.append(token)
    except ValueError as exc:
        return str(exc)

    parser = phai_parser()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code:
            error = stderr.getvalue().strip().splitlines()[-1]
            if not inline or not any(marker in error for marker in PARTIAL):
                return error
        # Missing positionals and --help can mask unrecognized flags.
        if unknown := unknown_options(parser, argv):
            return f"unrecognized arguments: {' '.join(unknown)}"
    return None


def command_failures(documents):
    failures, checked = [], 0
    for document in documents:
        if version_record(document):
            continue
        for number, command, inline in commands(document):
            checked += 1
            if error := command_error(command, inline):
                failures.append(f"{document}:{number}: {command}\n    {error}")
    return failures, checked


CODE_LINE = re.compile(r"[\w./-]+\.py(?::\d+(?::\d+)?|#L\d+)(?:[-–]L?\d+)?")
LOCAL_PATH = re.compile(r"""(?:docs/_local/|_artifacts/)[^\s`'"()]*""")


def references(files, pattern, message):
    return [
        f"{name}:{number}: {match[0]!r} {message}"
        for name in files
        for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
        for match in pattern.finditer(line)
    ]


def code_line_failures(documents):
    return references(documents, CODE_LINE, "cites a line number; name the symbol instead")


def local_path_reference_failures(existing):
    files = (
        p for p in sorted(existing) if p.endswith((".md", ".py")) and p != "tests/check_docs.py"
    )
    return references(files, LOCAL_PATH, "references a local directory")


# Task data fetched separately shares the repository's tests/ prefix.
CODE_PATH_BASELINE = {"docs/TASKS.md": {"tests/gold.json", "tests/floor.json"}}


def path_tails(existing):
    tails = set()
    for name in existing:
        parts = name.split("/")
        tails.update("/".join(parts[i:]) for i in range(len(parts)))
    return tails


def code_path_failures(documents, existing):
    directories = parent_directories(existing)
    tops = {p for p in directories if "/" not in p}
    tails = path_tails(existing | directories)
    failures = []
    for document in documents:
        if version_record(document):
            continue
        for number, span in code_spans(document):
            for word in span.split():
                token = word.strip("`'\",;:()[]{}").rstrip("./").removeprefix("./")
                token = re.sub(r"::?[A-Za-z_][\w.]*$", "", token)
                if not re.fullmatch(r"[\w.-]+/[\w./+-]+", token) or token.split("/")[0] not in tops:
                    continue
                if token not in tails and token not in CODE_PATH_BASELINE.get(document, ()):
                    failures.append(f"{document}:{number}: {token!r} is not a path in the checkout")
    return failures


def render_documented_parameters(schema, *, include_note=True):
    """Explain the open-override contract alongside the declared defaults."""
    note = (
        "The table below lists defaults and advisory documentation rather than an allowlist; "
        "types, enums, and ranges only emit warnings, and unknown keys pass through to the "
        "selected harness or upstream runtime."
    )
    schema = schema.copy()
    if schema.get("version", {}).get("enum"):
        for key in ("version", "reasoning_effort"):
            if values := schema.get(key, {}).get("enum"):
                declaration = schema[key].copy()
                declaration["description"] += (
                    " Options include " + ", ".join(f"`{value}`" for value in values) + "."
                )
                schema[key] = declaration
    table = render_parameters(schema)
    return note + "\n\n" + table if include_note else table


PARAMETER_MARKER = re.compile(r"<!-- (?P<closing>/?)parameters: (?P<name>[\w-]+) -->")


def parameter_table_failures(documents, *, render=False):
    sources = {path.parent.name: path for path in (ROOT / "harnesses").glob("*/parameters.toml")}
    sources.update(BUILTIN_PARAMETER_FILES)
    failures = []
    for document in documents:
        path = ROOT / document
        source = path.read_bytes().decode()
        parts, cursor = [], 0
        for pair in batched(PARAMETER_MARKER.finditer(source), 2):
            if (
                len(pair) != 2
                or pair[0]["closing"]
                or not pair[1]["closing"]
                or pair[0]["name"] != pair[1]["name"]
            ):
                failures.append(f"{document}: unmatched parameter markers")
                break
            start, end = pair
            name = start["name"]
            line = source.count("\n", 0, start.start()) + 1
            try:
                schema = read_parameters(sources[name])
            except (KeyError, OSError, ValueError) as exc:
                failures.append(f"{document}:{line}: cannot load parameters for {name}: {exc}")
                break
            table = render_documented_parameters(schema, include_note=cursor == 0)
            expected = f"\n{table}\n"
            if not render and source[start.end() : end.start()] != expected:
                failures.append(
                    f"{document}:{line}: stale parameters for {name}; "
                    "run python tests/check_docs.py --render-parameters"
                )
            parts.extend((source[cursor : start.end()], expected))
            cursor = end.start()
        else:
            rendered = "".join(parts) + source[cursor:]
            if render and rendered != source:
                path.write_bytes(rendered.encode())
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--render-parameters", action="store_true", help="refresh parameter tables")
    args = parser.parse_args()
    documents, existing, directories = tracked_documents()
    tables = parameter_table_failures(documents, render=args.render_parameters)
    links, link_count = link_failures(documents, existing, directories)
    cli, command_count = command_failures(documents)
    failures = [
        *root_doc_failures(existing),
        *links,
        *cli,
        *code_line_failures(documents),
        *code_path_failures(documents, existing),
        *local_path_reference_failures(existing),
        *inventory_failures(existing),
        *tables,
    ]
    print(f"Checked {len(documents)} documents, {link_count} links, {command_count} commands.")
    if failures:
        print("\n".join(failures))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
