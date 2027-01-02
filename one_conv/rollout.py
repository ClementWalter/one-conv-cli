"""Codex transcripts on disk: `rollout-*.jsonl`, or `rollout-*.jsonl.zst` once Codex compressed it.

Codex compresses a transcript that nothing wrote for a week, keeps its modification time, and turns it
back into the plain file before it appends again. While it converts one, both files exist.
"""

import io
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import BinaryIO


def is_compressed(path: Path) -> bool:
    return path.suffix == ".zst"


def plain_path(path: Path) -> Path:
    """The `.jsonl` path of a transcript, which names it whether or not it is compressed."""
    return path.with_suffix("") if is_compressed(path) else path


def find(root: Path, name: str = "*") -> list[Path]:
    """Transcripts under `root` by file name without its extension; the plain file where both exist, as in Codex."""
    paths = [path for path in root.rglob(f"{name}.jsonl*") if path.name.endswith((".jsonl", ".jsonl.zst"))]
    plain = {path for path in paths if not is_compressed(path)}
    return [path for path in paths if path in plain or plain_path(path) not in plain]


@contextmanager
def _decompressed(source: Path | BinaryIO) -> Iterator[BinaryIO]:
    # Imported on use: the stand-in agent in live/stub_bin loads this module without the package.
    if sys.version_info >= (3, 14):
        from compression import zstd
    else:
        from backports import zstd
    try:
        with zstd.open(source, "rb") as stream:
            yield stream
    except (EOFError, zstd.ZstdError) as error:
        raise OSError(f"damaged zstd file: {error}") from error


def open_transcript(path: Path) -> AbstractContextManager[BinaryIO]:
    """The transcript's own bytes; one that is cut or damaged raises OSError where the damage starts."""
    return _decompressed(path) if is_compressed(path) else path.open("rb")


def decompress(data: bytes) -> bytes:
    with _decompressed(io.BytesIO(data)) as stream:
        return stream.read()
