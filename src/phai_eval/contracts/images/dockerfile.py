"""Dockerfile instruction scanning shared by image and build argument consumers."""

import re
import shlex

HEREDOC = re.compile(r"<<(-?)[ \t]*((?:[^\s<>;&|\"'\\]+|'[^']*'|\"[^\"]*\")+)")
ESCAPE_DIRECTIVE = re.compile(r"\s*#\s*escape\s*=\s*([\\`])\s*", re.I)


def _heredoc_markers(instruction):
    """Find unquoted shell heredoc operators; quoted Python/shell text is data."""
    markers = []
    quote = None
    i = 0
    while i < len(instruction):
        char = instruction[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if char == quote:
                quote = None
            i += 1
            continue
        if char in "\"'":
            quote = char
            i += 1
            continue
        if instruction.startswith("<<", i):
            match = HEREDOC.match(instruction[i:])
            if not match:
                raise ValueError("Unsupported Dockerfile heredoc delimiter")
            word = shlex.split(match.group(2))
            if len(word) != 1 or not word[0]:
                raise ValueError("Unsupported Dockerfile heredoc delimiter")
            markers.append((word[0], bool(match.group(1))))
            i += match.end()
            continue
        i += 1
    return markers


def _logical_instruction(lines, offsets, i, escape, *, include_positions=True):
    """Join continuation lines; return (text, original offsets per char, next index)."""
    logical, positions = "", []
    while i < len(lines):
        raw = lines[i].rstrip("\r\n")
        if raw.lstrip().startswith("#") or not raw.strip():
            i += 1
            continue
        trimmed = raw.rstrip(" \t")
        tail = len(trimmed) - len(trimmed.rstrip(escape))
        continuation = tail % 2 == 1
        piece = trimmed[:-1] if continuation else raw
        logical += piece
        if include_positions:
            positions.extend(range(offsets[i], offsets[i] + len(piece)))
        i += 1
        if not continuation:
            break
    return logical, positions, i


def _skip_heredocs(lines, i, verb, logical):
    if verb not in ("RUN", "COPY", "ADD"):
        return i
    # Exec-form JSON commands cannot introduce Dockerfile heredocs.
    rest = logical.lstrip()[len(verb) :].lstrip()
    markers = [] if rest.startswith("[") else _heredoc_markers(rest)
    for delimiter, strip_tabs in markers:
        while i < len(lines):
            body = lines[i].rstrip("\r\n")
            i += 1
            if (body.lstrip("\t") if strip_tabs else body) == delimiter:
                break
        else:
            raise ValueError("Unterminated Dockerfile heredoc")
    return i


def dockerfile_instructions(
    source, *, include_positions=True, include_escape=False, strict_directives=False
):
    """Yield (verb, logical text, character positions, original start, end).

    Image references and stages share this single continuation/escape/heredoc
    scan, so embedded FROM/RUN text cannot become a separate instruction.
    ARG consumers request the active escape character and Docker directive positions;
    existing image/stage consumers retain their historical scanning behavior.
    """
    lines = source.splitlines(keepends=True)
    offsets, offset = [], 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)
    escape = "\\"
    directives_open = True
    i = 0
    while i < len(lines):
        raw = lines[i].rstrip("\r\n")
        if not raw.strip() or raw.lstrip().startswith("#"):
            directive = ESCAPE_DIRECTIVE.fullmatch(raw)
            if directive and (not strict_directives or directives_open):
                escape = directive.group(1)
            if not re.fullmatch(r"\s*#\s*(?:syntax|escape|check)\s*=\s*\S.*", raw, re.I):
                directives_open = False
            i += 1
            continue
        directives_open = False
        start = offsets[i]
        logical, positions, i = _logical_instruction(
            lines, offsets, i, escape, include_positions=include_positions
        )
        verb = logical.lstrip().split(None, 1)[0].upper()
        i = _skip_heredocs(lines, i, verb, logical)
        end = offsets[i] if i < len(lines) else len(source)
        instruction = (verb, logical, positions, start, end)
        yield (*instruction, escape) if include_escape else instruction


def dockerfile_arg_names(source):
    """Return declared ARG names, including defaults and multiple declarations."""
    names = set()
    for verb, logical, _, _, _, escape in dockerfile_instructions(
        source, include_positions=False, include_escape=True, strict_directives=True
    ):
        if verb == "ARG":
            lexer = shlex.shlex(logical.strip().split(None, 1)[1], posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            lexer.escape = escape
            for declaration in lexer:
                names.add(declaration.split("=", 1)[0])
    return names
