from dataclasses import dataclass
from pathlib import PurePosixPath
import re

from forg_api.repository_inspection.service import LANGUAGE_EXTENSIONS

CODE_CATEGORY = "project-code"
DOCS_CATEGORY = "project-docs"
DOC_EXTENSIONS = {".md", ".markdown", ".mdx", ".rst", ".txt"}
DOC_NAMES = {"readme", "readme.md", "readme.rst", "readme.txt"}
MAX_CHUNK_CHARS = 4_000


@dataclass(frozen=True)
class SourceChunk:
    content: str
    start_line: int
    end_line: int


def classify_path(path: str) -> tuple[str, str] | None:
    item = PurePosixPath(path)
    suffix = item.suffix.lower()
    name = item.name.lower()
    if (
        name.endswith((".min.js", ".min.css", ".map"))
        or re.search(r"(?:^|[._-])(generated|gen)(?:[._-]|$)", name)
        or name.endswith(("_pb2.py", "_pb2_grpc.py", ".pb.go", ".generated.ts"))
    ):
        return None
    if suffix in LANGUAGE_EXTENSIONS:
        return CODE_CATEGORY, LANGUAGE_EXTENSIONS[suffix]
    if suffix in DOC_EXTENSIONS or item.name.lower() in DOC_NAMES:
        return DOCS_CATEGORY, "Documentation"
    return None


def _split_long_line(line: str, limit: int) -> list[str]:
    parts = []
    remaining = line
    while len(remaining) > limit:
        lower = max(1, int(limit * 0.65))
        boundary = max(
            remaining.rfind(" ", lower, limit),
            remaining.rfind("\t", lower, limit),
            remaining.rfind(",", lower, limit),
            remaining.rfind(";", lower, limit),
            remaining.rfind(")", lower, limit),
            remaining.rfind("}", lower, limit),
        )
        cut = boundary + 1 if boundary >= lower else limit
        parts.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        parts.append(remaining)
    return parts


def chunk_text(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[SourceChunk]:
    """Chunk without dropping characters; retain exact 1-based line ranges."""
    if max_chars < 1:
        raise ValueError("Chunk size must be positive.")
    lines = text.splitlines(keepends=True)
    if not lines and text:
        lines = [text]
    chunks: list[SourceChunk] = []
    buffer: list[tuple[str, int]] = []
    buffer_size = 0

    def flush() -> None:
        nonlocal buffer, buffer_size
        if buffer:
            chunks.append(
                SourceChunk(
                    content="".join(part for part, _ in buffer),
                    start_line=buffer[0][1],
                    end_line=buffer[-1][1],
                )
            )
        buffer = []
        buffer_size = 0

    for line_number, line in enumerate(lines, start=1):
        if len(line) > max_chars:
            flush()
            for part in _split_long_line(line, max_chars):
                chunks.append(
                    SourceChunk(
                        content=part,
                        start_line=line_number,
                        end_line=line_number,
                    )
                )
            continue
        if buffer and buffer_size + len(line) > max_chars:
            flush()
        buffer.append((line, line_number))
        buffer_size += len(line)
    flush()
    return chunks
