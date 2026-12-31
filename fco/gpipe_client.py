#!/usr/bin/env python3
"""Native Linux Garena GPipe (Custom Torrent/HTTP Piece CDN) Client & Updater.

Implements Garena's GPipe distribution protocol used by FC Online (and other
Garena PC titles) using Python's standard library plus optional `liblz4.so.1`
via `ctypes` (with an automatic pure-Python LZ4 raw-block fallback):

  1. Unauthenticated version/build lookup via `POST https://game.garena.com/api/app_version_ex_get`.
  2. Bencoded custom torrent metadata fetch (`/c0=/info_hash=<sha1>/metadata=1`)
     verified against `SHA1(metadata) == info_hash`.
  3. Selective 128 KiB piece fetch (`/c0=/info_hash=<sha1>/piece=<idx>/length=<clen>`)
     over concurrent keep-alive HTTP/1.1 connections with raw LZ4-block decompression.
  4. Depot index parsing (`depot_<id>.<hash>.txt`, UTF-16LE CSV) and local diffing
     against any user-selected install folder (preserving Windows `mojitodata/`
     NTFS symlinks on `ntfs3` mounts).
  5. Streaming full-file SHA-1 verification, atomic file replacement, safe cleanup
     of obsolete files (respecting `file_exclusion`), and Garena `.gpipe/` metadata
     persistence (`appinfo.gpipe`, `index/depot_*.txt`, `manifest/.manifest`) with
     exact `cryptutil.dll` QQ-TEA encryption/decryption support.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import ctypes
import ctypes.util
from dataclasses import dataclass, field
from datetime import datetime
import fnmatch
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import stat
import struct
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

# ==============================================================================
# Constants & Protocol Defaults
# ==============================================================================

DEFAULT_API_BASE_URL = "https://game.garena.com/api/"
DEFAULT_APP_ID = 32837          # EA Sports FC Online (VN)
DEFAULT_BRANCH_ID = 179         # Live VN branch
DEFAULT_COUNTRY = "VN"
DEFAULT_LANGUAGE = "en"
DEFAULT_INSTALL_LANG = "en"
DEFAULT_CLIENT_TYPE = 1
DEFAULT_CLIENT_VERSION = 2001909
DEFAULT_API_VERSION = 2
DEFAULT_APP_NAME = "FC Online"
DEFAULT_USER_AGENT = "Garena"

GPIPE_DIR_NAME = ".gpipe"
GPIPE_MANIFEST_REL = Path(".gpipe") / "manifest" / ".manifest"
GPIPE_INDEX_REL_DIR = Path(".gpipe") / "index"
GPIPE_APPINFO_REL = Path(".gpipe") / "appinfo.gpipe"
GPIPE_CACHE_REL_DIR = Path(".gpipe") / ".cache"
GPIPE_TMP_REL_DIR = Path(".gpipe") / ".tmp"

# Exact cryptutil.dll GpipeEncrypt header magic & 16-byte QQ-TEA key
GPIPE_ENCRYPT_MAGIC = 0x5C1538DA
GPIPE_TEA_KEY = b").a;i9_8vj)Q~9D*"
_TEA_DELTA = 0x9E3779B9
_U32 = 0xFFFFFFFF

DEFAULT_HTTP_TIMEOUT_SEC = 30.0
DEFAULT_METADATA_TIMEOUT_SEC = 60.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_MAX_WORKERS = 10
SMALL_FILE_GROUP_THRESHOLD = 4 * 1024 * 1024  # Group small files to reuse shared pieces

# Folders/files that must never be deleted by clean_old_files
PROTECTED_TOP_NAMES = frozenset({
    ".gpipe",
    "_garena_pdata",
    ".nas_redirects.json",
    ".nas_client_local_paths.txt",
    ".nas_ai_backups",
})


class GPipeError(RuntimeError):
    """Raised on GPipe API, protocol, integrity, or filesystem errors."""


class GPipeCancelled(GPipeError):
    """Raised when an operation is cancelled via cancel_event."""


# ==============================================================================
# LZ4 Raw Block Decompressor (Native liblz4.so.1 via ctypes + Pure Python fallback)
# ==============================================================================


class _Lz4Backend:
    """Fast LZ4 raw-block decompressor using system liblz4 when available."""

    def __init__(self) -> None:
        self._fn = None
        self.backend_name = "pure-python"
        self._load_native()

    def _load_native(self) -> None:
        candidates: list[str] = []
        found = ctypes.util.find_library("lz4")
        if found:
            candidates.append(found)
        candidates.extend(("liblz4.so.1", "liblz4.so"))
        for name in dict.fromkeys(candidates):
            try:
                lib = ctypes.CDLL(name)
                fn = lib.LZ4_decompress_safe
                fn.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                fn.restype = ctypes.c_int
                self._fn = fn
                self.backend_name = f"native ({name})"
                return
            except OSError:
                continue

    def decompress_block(self, src: bytes, uncompressed_size: int) -> bytes:
        if uncompressed_size < 0:
            raise GPipeError(f"Invalid LZ4 uncompressed_size: {uncompressed_size}")
        if uncompressed_size == 0:
            return b""
        if self._fn is not None:
            dst = ctypes.create_string_buffer(uncompressed_size)
            written = self._fn(src, dst, len(src), uncompressed_size)
            if written < 0:
                raise GPipeError(
                    f"LZ4_decompress_safe failed (code={written}, src_len={len(src)}, dst_cap={uncompressed_size})"
                )
            return dst.raw[:written]
        return lz4_decompress_pure(src, expected_size=uncompressed_size)


def lz4_decompress_pure(src: bytes, expected_size: int | None = None) -> bytes:
    """Pure-Python LZ4 raw-block decompressor (fallback when liblz4 is absent)."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    raise GPipeError("Truncated LZ4 literal length")
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise GPipeError("Truncated LZ4 literal payload")
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        if i + 2 > n:
            raise GPipeError("Truncated LZ4 match offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset <= 0 or offset > len(out):
            raise GPipeError(f"Invalid LZ4 match offset {offset} (out_len={len(out)})")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if i >= n:
                    raise GPipeError("Truncated LZ4 match length")
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        if offset >= match_len:
            start = len(out) - offset
            out.extend(out[start : start + match_len])
        else:
            # Overlapping RLE-style copy
            for _ in range(match_len):
                out.append(out[-offset])
        if expected_size is not None and len(out) > expected_size:
            raise GPipeError(f"LZ4 output exceeded expected size {expected_size}")
    return bytes(out)


_LZ4 = _Lz4Backend()


def decompress_lz4_piece(raw: bytes, expected_uncompressed_len: int) -> bytes:
    """Decompress a GPipe torrent piece (raw when len == expected_uncompressed_len, else LZ4 block)."""
    if len(raw) == expected_uncompressed_len:
        # Garena stores incompressible pieces uncompressed when compressed length equals raw length.
        # Double-check edge case: if expected_uncompressed_len is small, an LZ4 block could rarely equal it;
        # GPipe marks uncompressed pieces by storing piecesl[i] == raw_piece_size.
        return raw
    dec = _LZ4.decompress_block(raw, expected_uncompressed_len)
    if len(dec) != expected_uncompressed_len:
        raise GPipeError(
            f"Decompressed piece size mismatch: got {len(dec)}, expected {expected_uncompressed_len}"
        )
    return dec


# ==============================================================================
# GpipeEncrypt (cryptutil.dll QQ-TEA 16-round CBC-interleaved Encryption/Decryption)
# ==============================================================================


def _tea_encrypt_block(v: bytes, k: tuple[int, int, int, int]) -> bytes:
    y, z = struct.unpack(">2I", v)
    k0, k1, k2, k3 = k
    s = 0
    for _ in range(16):
        s = (s + _TEA_DELTA) & _U32
        y = (y + (((z << 4) + k0) ^ (z + s) ^ ((z >> 5) + k1))) & _U32
        z = (z + (((y << 4) + k2) ^ (y + s) ^ ((y >> 5) + k3))) & _U32
    return struct.pack(">2I", y, z)


def _tea_decrypt_block(v: bytes, k: tuple[int, int, int, int]) -> bytes:
    y, z = struct.unpack(">2I", v)
    k0, k1, k2, k3 = k
    s = (_TEA_DELTA * 16) & _U32
    for _ in range(16):
        z = (z - (((y << 4) + k2) ^ (y + s) ^ ((y >> 5) + k3))) & _U32
        y = (y - (((z << 4) + k0) ^ (z + s) ^ ((z >> 5) + k1))) & _U32
        s = (s - _TEA_DELTA) & _U32
    return struct.pack(">2I", y, z)


def _xor8(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def qq_tea_encrypt(plaintext: bytes, key: bytes = GPIPE_TEA_KEY) -> bytes:
    """Encrypt bytes using Garena cryptutil.dll's deterministic QQ-TEA (bRand=False)."""
    if len(key) != 16:
        raise ValueError("TEA key must be 16 bytes")
    k = struct.unpack(">4I", key)
    n = len(plaintext)
    pad = (8 - ((n + 10) % 8)) % 8
    header = bytes([pad]) + (b"\x00" * (pad + 2))
    padded = header + plaintext + (b"\x00" * 7)

    out = bytearray()
    prev_plain = b"\x00" * 8
    prev_cipher = b"\x00" * 8
    for off in range(0, len(padded), 8):
        block = padded[off : off + 8]
        xored = _xor8(block, prev_cipher)
        enc = _xor8(_tea_encrypt_block(xored, k), prev_plain)
        out.extend(enc)
        prev_plain = xored
        prev_cipher = enc
    return bytes(out)


def qq_tea_decrypt(ciphertext: bytes, key: bytes = GPIPE_TEA_KEY) -> bytes:
    """Decrypt bytes using Garena cryptutil.dll's 16-round QQ-TEA."""
    if len(key) != 16:
        raise ValueError("TEA key must be 16 bytes")
    if len(ciphertext) < 16 or (len(ciphertext) % 8) != 0:
        raise GPipeError(f"Invalid QQ-TEA ciphertext length: {len(ciphertext)}")
    k = struct.unpack(">4I", key)

    out = bytearray()
    prev_pre = b"\x00" * 8
    prev_cipher = b"\x00" * 8
    for off in range(0, len(ciphertext), 8):
        cblock = ciphertext[off : off + 8]
        pre = _tea_decrypt_block(_xor8(cblock, prev_pre), k)
        plain = _xor8(pre, prev_cipher)
        out.extend(plain)
        prev_pre = pre
        prev_cipher = cblock

    pad = out[0] & 0x07
    start = 1 + pad + 2
    end = len(out) - 7
    if start > end or out[end:] != b"\x00" * 7:
        raise GPipeError("QQ-TEA decryption padding check failed")
    return bytes(out[start:end])


def gpipe_encrypt_bytes(plaintext: bytes) -> bytes:
    """Wrap plaintext in GpipeEncrypt header (`0x5c1538da`, uint32 len) + QQ-TEA ciphertext."""
    ct = qq_tea_encrypt(plaintext, GPIPE_TEA_KEY)
    return struct.pack("<II", GPIPE_ENCRYPT_MAGIC, len(plaintext)) + ct


def gpipe_decrypt_bytes(raw: bytes) -> bytes:
    """Mirror `GpipeEncrypt::ReadEncryptedFile`: decrypt if magic `0x5c1538da`, else return raw."""
    if len(raw) > 8 and struct.unpack_from("<I", raw, 0)[0] == GPIPE_ENCRYPT_MAGIC:
        expected_len = struct.unpack_from("<I", raw, 4)[0]
        pt = qq_tea_decrypt(raw[8:], GPIPE_TEA_KEY)
        if len(pt) != expected_len:
            raise GPipeError(
                f"GpipeEncrypt length mismatch: decrypted {len(pt)} != header {expected_len}"
            )
        return pt
    return raw


def read_gpipe_file(path: Path) -> bytes:
    """Read a `.gpipe` file (decrypting automatically if `0x5c1538da` header is present)."""
    return gpipe_decrypt_bytes(path.read_bytes())


def write_gpipe_file(
    path: Path, data: bytes, *, encrypt: bool = True, root_dir: Path | None = None
) -> None:
    """Atomically write a `.gpipe` file (encrypted with `GpipeEncrypt` by default)."""
    payload = gpipe_encrypt_bytes(data) if encrypt else data
    _atomic_write_bytes(path, payload, root_dir=root_dir)


# ==============================================================================
# Bencode Decoder (Iterative, Safe for Large Metadata)
# ==============================================================================


def bdecode(data: bytes) -> Any:
    """Decode a bencoded byte buffer iteratively (handles multi-MB torrent metadata safely)."""
    n = len(data)
    if n == 0:
        raise GPipeError("Empty bencoded buffer")
    mv = memoryview(data)
    i = 0
    stack: list[tuple[str, Any, bytes | None]] = []

    def _attach(val: Any) -> tuple[bool, Any]:
        while stack:
            kind, container, pending_key = stack[-1]
            if kind == "l":
                container.append(val)
                return False, None
            if kind == "d":
                if pending_key is None:
                    if not isinstance(val, bytes):
                        raise GPipeError("Bencode dict key must be bytes")
                    stack[-1] = ("d", container, val)
                    return False, None
                container[pending_key] = val
                stack[-1] = ("d", container, None)
                return False, None
        return True, val

    while i < n:
        b = data[i]
        if b == 105:  # 'i'
            j = data.find(b"e", i + 1)
            if j == -1:
                raise GPipeError(f"Unterminated bencode int at offset {i}")
            try:
                val = int(mv[i + 1 : j].tobytes())
            except ValueError as exc:
                raise GPipeError(f"Invalid bencode int at offset {i}") from exc
            i = j + 1
            done, root = _attach(val)
            if done:
                return root
        elif b == 108:  # 'l'
            i += 1
            stack.append(("l", [], None))
        elif b == 100:  # 'd'
            i += 1
            stack.append(("d", {}, None))
        elif b == 101:  # 'e'
            if not stack:
                raise GPipeError(f"Unexpected bencode 'e' at offset {i}")
            kind, container, pending_key = stack.pop()
            if kind == "d" and pending_key is not None:
                raise GPipeError(f"Bencode dict missing value for key {pending_key!r}")
            i += 1
            done, root = _attach(container)
            if done:
                return root
        elif 48 <= b <= 57:  # '0'..'9'
            j = data.find(b":", i)
            if j == -1:
                raise GPipeError(f"Unterminated bencode string length at offset {i}")
            try:
                slen = int(mv[i:j].tobytes())
            except ValueError as exc:
                raise GPipeError(f"Invalid bencode string length at offset {i}") from exc
            start = j + 1
            end = start + slen
            if slen < 0 or end > n:
                raise GPipeError(f"Bencode string out of bounds at offset {i}")
            val = data[start:end]
            i = end
            done, root = _attach(val)
            if done:
                return root
        else:
            raise GPipeError(f"Unexpected bencode byte 0x{b:02x} at offset {i}")

    raise GPipeError("Truncated bencoded structure")


# ==============================================================================
# Data Models
# ==============================================================================


@dataclass(frozen=True)
class CdnEndpoint:
    base_url: str           # e.g. "http://fo4vn.cdn.gpipe.garenanow.com/c0="
    concurrency: int = 10   # parsed from "@10" suffix

    @property
    def host(self) -> str:
        return urllib.parse.urlparse(self.base_url).hostname or ""

    @property
    def port(self) -> int:
        p = urllib.parse.urlparse(self.base_url)
        if p.port is not None:
            return p.port
        return 443 if p.scheme == "https" else 80

    @property
    def scheme(self) -> str:
        return urllib.parse.urlparse(self.base_url).scheme or "http"

    @property
    def path_prefix(self) -> str:
        return urllib.parse.urlparse(self.base_url).path.rstrip("/")


@dataclass(frozen=True)
class DepotInfo:
    depot_id: int
    index_hash: str
    unit_id: int
    size: int
    priority: int
    file_exclusions: tuple[str, ...] = ()
    file_properties: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class RemoteBuildInfo:
    app_id: int
    branch_id: int
    country: str
    language: str
    app_status: int
    build_id: int
    build_name: str
    description: str
    create_time: int
    update_time: int
    index_torrent_hash: str
    object_torrent_hash: str
    patch_torrent_hash: str
    depots: tuple[DepotInfo, ...]
    cdn_endpoints: tuple[CdnEndpoint, ...]
    p2p_seeds: tuple[str, ...]
    clean_old_files: bool = True
    executable: str = ""
    unit_id: int = 0
    launch_config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DepotFileEntry:
    sha1: str               # Column 0: uppercase 40-char hex (content/zip hash; equals file SHA-1 unless extra_hash is set)
    rel_path: str           # Normalized forward-slash relative path
    win_path: str           # Original backslash path from depot CSV
    size: int
    attributes: str = ""
    extra_hash: str = ""    # Column 5: raw file SHA-1 (normal_hash) for ZIP-diffable archives like skin.zip

    @property
    def object_sha1(self) -> str:
        """Actual raw file SHA-1 on disk and inside Garena's object_torrent_hash."""
        if len(self.extra_hash) == 40:
            return self.extra_hash
        return self.sha1


@dataclass(frozen=True)
class ObjectFileSpan:
    sha1: str
    offset: int
    length: int
    start_piece: int
    end_piece: int


@dataclass
class TorrentMetadata:
    info_hash: str
    piece_length: int
    piece_compressed_lengths: tuple[int, ...]
    total_length: int
    files_by_name: dict[str, ObjectFileSpan]
    files_ordered: list[ObjectFileSpan]

    def expected_piece_raw_len(self, piece_idx: int) -> int:
        num_pieces = len(self.piece_compressed_lengths)
        if piece_idx < 0 or piece_idx >= num_pieces:
            raise GPipeError(f"Piece index {piece_idx} out of range (0..{num_pieces - 1})")
        if piece_idx < num_pieces - 1:
            return self.piece_length
        rem = self.total_length - piece_idx * self.piece_length
        return rem if rem > 0 else self.piece_length


@dataclass
class LocalInstallState:
    target_dir: Path
    exists: bool
    has_gpipe_meta: bool
    local_build_id: int | None = None
    local_build_name: str = ""
    local_app_id: int | None = None
    local_branch_id: int | None = None
    local_depot_hashes: dict[int, str] = field(default_factory=dict)
    local_index_files: dict[str, DepotFileEntry] = field(default_factory=dict)
    has_mojitodata: bool = False
    detected_game_files: int = 0

    @property
    def is_installed(self) -> bool:
        return bool(
            self.has_gpipe_meta
            or self.local_build_id is not None
            or self.detected_game_files > 0
        )


@dataclass
class DiffPlan:
    target_dir: Path
    remote: RemoteBuildInfo
    local: LocalInstallState
    depot_entries: list[DepotFileEntry]
    missing_files: list[DepotFileEntry]
    modified_files: list[DepotFileEntry]
    unchanged_files: list[DepotFileEntry]
    obsolete_files: list[str]
    deep_verified: bool = False

    @property
    def files_to_download(self) -> list[DepotFileEntry]:
        return self.missing_files + self.modified_files

    @property
    def download_bytes(self) -> int:
        return sum(f.size for f in self.files_to_download)

    @property
    def total_build_bytes(self) -> int:
        return sum(f.size for f in self.depot_entries)

    @property
    def needs_action(self) -> bool:
        if self.missing_files or self.modified_files or self.obsolete_files:
            return True
        if not self.local.has_gpipe_meta:
            return True
        if self.local.local_build_id != self.remote.build_id:
            return True
        for depot in self.remote.depots:
            if self.local.local_depot_hashes.get(depot.depot_id, "").upper() != depot.index_hash.upper():
                return True
        return False

    @property
    def status_label(self) -> str:
        if not self.local.exists or (
            self.local.detected_game_files == 0 and not self.local.has_gpipe_meta
        ):
            return "NOT INSTALLED"
        if self.local.local_build_id is not None and self.local.local_build_id != self.remote.build_id:
            return "UPDATE AVAILABLE"
        if self.missing_files or self.modified_files:
            return "REPAIR / SYNC NEEDED"
        if self.obsolete_files or not self.local.has_gpipe_meta:
            return "METADATA / CLEANUP"
        return "UP TO DATE"


@dataclass
class ProgressSnapshot:
    phase: str              # "api", "index", "scan", "metadata", "download", "cleanup", "finalize", "done"
    message: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    files_done: int = 0
    files_total: int = 0
    current_file: str = ""
    speed_bps: float = 0.0
    eta_sec: float | None = None
    verified_files: int = 0
    downloaded_files: int = 0
    deleted_files: int = 0


# ==============================================================================
# Filesystem, Path Safety & Windows `mojitodata/` NTFS Symlink Helpers
# ==============================================================================


def _atomic_write_bytes(
    path: Path, data: bytes, mode: int = 0o644, *, root_dir: Path | None = None
) -> None:
    if path.is_symlink():
        raise GPipeError(f"Refusing to overwrite symlinked metadata file: {path}")
    if root_dir is not None:
        _ensure_safe_target_file(root_dir, path, action="overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("wb") as fp:
            fp.write(data)
            fp.flush()
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def sanitize_manifest_rel_path(raw_path: str) -> str:
    """Normalize a Garena Windows relative path into a safe POSIX relative path."""
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise GPipeError("Empty relative path in depot index")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise GPipeError(f"Unsafe absolute path in depot index: {raw_path!r}")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise GPipeError(f"Unsafe traversal path in depot index: {raw_path!r}")
    if any("\x00" in p for p in parts):
        raise GPipeError(f"NUL byte in depot index path: {raw_path!r}")
    return "/".join(parts)


def is_excluded_path(rel_path: str, exclusions: tuple[str, ...]) -> bool:
    """Return True if `rel_path` matches any Garena `depot_config.file_exclusion` glob."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    norm_lower = norm.lower()
    base_lower = norm_lower.rsplit("/", 1)[-1]
    top_lower = norm_lower.split("/", 1)[0]
    if top_lower in PROTECTED_TOP_NAMES:
        return True
    for pat in exclusions:
        p = pat.strip().replace("\\", "/").lstrip("/").lower()
        if not p:
            continue
        if fnmatch.fnmatch(norm_lower, p) or fnmatch.fnmatch(base_lower, p):
            return True
        # Handle directory patterns like "mojitodata/*" matching the directory itself
        if p.endswith("/*") and norm_lower == p[:-2]:
            return True
    return False


def _resolve_ci_segment(
    parent_dir: Path,
    name: str,
    *,
    require_dir: bool | None = None,
) -> Path:
    """Resolve `name` under `parent_dir` case-insensitively when exact-case does not exist."""
    exact = parent_dir / name
    try:
        exact_exists = exact.exists() or exact.is_symlink()
    except OSError:
        exact_exists = False
    if exact_exists:
        if require_dir is True and exact.is_dir():
            return exact
        if require_dir is False and (exact.is_file() or exact.is_symlink()):
            return exact
        if require_dir is None:
            return exact

    if not parent_dir.is_dir():
        return exact

    target_lower = name.lower()
    try:
        with os.scandir(parent_dir) as it:
            matches = sorted(
                (entry for entry in it if entry.name.lower() == target_lower),
                key=lambda e: e.name,
            )
    except OSError:
        return exact

    for entry in matches:
        cand = Path(entry.path)
        if require_dir is True and not cand.is_dir():
            continue
        if require_dir is False and not (cand.is_file() or cand.is_symlink()):
            continue
        return cand
    return exact


def _resolve_ci_path(base_dir: Path, parts: tuple[str, ...] | list[str]) -> Path:
    """Traverse `parts` under `base_dir`, reusing existing directory and leaf case on disk."""
    cur = base_dir
    for seg in parts[:-1]:
        cur = _resolve_ci_segment(cur, seg, require_dir=True)
    if parts:
        cur = _resolve_ci_segment(cur, parts[-1], require_dir=None)
    return cur


def _resolve_ci_rel(base_dir: Path, rel: Path | str, *, is_dir: bool = False) -> Path:
    """Resolve a relative `Path` under `base_dir` case-insensitively segment by segment."""
    parts = Path(rel).parts
    cur = base_dir
    for seg in parts[:-1]:
        cur = _resolve_ci_segment(cur, seg, require_dir=True)
    if parts:
        cur = _resolve_ci_segment(cur, parts[-1], require_dir=(True if is_dir else None))
    return cur


def _cleanup_case_siblings(
    target_dir: Path, dest: Path, *, cache: dict[Path, list[Path]] | None = None
) -> None:
    """Remove duplicate case-variant sibling regular files in `dest.parent`."""
    parent = dest.parent
    if not parent.is_dir():
        return
    target_lower = dest.name.lower()
    candidates: list[Path] | None = None
    if cache is not None:
        candidates = cache.get(parent)
    if candidates is None:
        candidates = []
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    candidates.append(Path(entry.path))
        except OSError:
            candidates = []
        if cache is not None:
            cache[parent] = candidates
    for cand in list(candidates):
        if cand.name == dest.name or cand.name.lower() != target_lower:
            continue
        try:
            if cand.is_file() and not cand.is_symlink():
                _ensure_safe_target_file(target_dir, cand, action="delete")
                cand.unlink(missing_ok=True)
                if cache is not None:
                    try:
                        candidates.remove(cand)
                    except ValueError:
                        pass
        except OSError:
            pass


def _ensure_safe_dir_under(target_dir: Path, dir_path: Path, *, action: str = "write") -> None:
    """Ensure `dir_path` (and existing ancestors under target_dir) contain no symlink escape."""
    root_resolved = target_dir.resolve()
    try:
        rel = dir_path.relative_to(target_dir)
    except ValueError as exc:
        raise GPipeError(
            f"Refusing to {action} directory outside target directory ({target_dir}): {dir_path}"
        ) from exc
    cur = target_dir
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise GPipeError(f"Refusing to {action} through symlinked directory: {cur}")
    resolved = dir_path.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise GPipeError(
            f"Refusing to {action} directory outside target directory ({target_dir}): {dir_path}"
        )


def _is_mojitodata_symlink(path: Path) -> bool:
    """Detect a Windows NTFS symlink (e.g. `E:\\...\\mojitodata\\data`) or POSIX symlink into mojitodata."""
    try:
        if not path.is_symlink():
            return False
        target = os.readlink(path)
    except OSError:
        return False
    norm_target = target.replace("\\", "/").lower()
    return "/mojitodata/" in norm_target or norm_target.startswith("mojitodata/")


def _ensure_safe_target_file(target_dir: Path, dest: Path, *, action: str = "write") -> None:
    """Verify `dest` is not a symlink and its resolved parent stays inside `target_dir`."""
    if dest.is_symlink():
        raise GPipeError(f"Refusing to {action} symlinked game file: {dest}")
    root_resolved = target_dir.resolve()
    parent_resolved = dest.parent.resolve()
    try:
        parent_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise GPipeError(
            f"Refusing to {action} file outside target directory ({target_dir}): {dest}"
        ) from exc


def resolve_game_file_path(target_dir: Path, rel_path: str) -> Path:
    """Resolve `rel_path` under `target_dir`, transparently handling `mojitodata/` layouts.

    FC Online's Windows `prepare_data.bat` moves whitelisted core items (`data`,
    `Xigncode`, `locales`, `fczf.exe`, `libcef.dll`, etc.) into
    `<target_dir>/mojitodata/<item>` and creates top-level links/placeholders.
    Depending on how Windows/Wine/`ntfs-3g`/`ntfs3` mounted the volume, the
    top-level entry may be:
      1. A Windows NTFS symlink pointing into `mojitodata/<item>`, OR
      2. Missing / a non-symlink placeholder (e.g. `data?` on `fuseblk`/`ntfs-3g`),
         while the real directory/file resides in `mojitodata/<item>`.

    In both cases, whenever `mojitodata/` exists and either the top-level path
    is a mojitodata symlink OR `mojitodata/<top>` already exists while the
    direct `<target_dir>/<rel_path>` file is absent (or a symlink), map reads
    and writes straight into `<target_dir>/mojitodata/<rel_path>` without
    disturbing top-level Windows symlinks or placeholders.
    """
    parts = rel_path.split("/")
    top_name = parts[0]
    top_path = _resolve_ci_segment(target_dir, top_name)
    direct_path = _resolve_ci_path(target_dir, parts)
    mojitodata_dir = _resolve_ci_segment(target_dir, "mojitodata", require_dir=True)

    if mojitodata_dir.is_dir():
        if _is_mojitodata_symlink(top_path):
            return _resolve_ci_path(mojitodata_dir, parts)
        mojito_top = _resolve_ci_segment(mojitodata_dir, top_name)
        mojito_resolved = _resolve_ci_path(mojitodata_dir, parts)
        # If the top-level item has been relocated into mojitodata/ (as a real dir or file)
        # and the direct path is not a regular file at top-level, route into mojitodata/.
        if mojito_top.exists() and not mojito_top.is_symlink():
            if len(parts) > 1:
                if mojito_top.is_dir() and (
                    not top_path.exists()
                    or top_path.is_symlink()
                    or not direct_path.exists()
                ):
                    return mojito_resolved
            else:
                if mojito_top.is_file() and (
                    not direct_path.is_file() or direct_path.is_symlink()
                ):
                    return mojito_resolved

    return direct_path


def compute_file_sha1(
    path: Path,
    cancel_event: threading.Event | None = None,
    chunk_cb: Callable[[int], None] | None = None,
) -> str:
    """Return uppercase hex SHA-1 of `path` with optional byte-progress callback."""
    h = hashlib.sha1()
    buf_size = 1024 * 1024
    with path.open("rb") as fp:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise GPipeCancelled("Cancelled during file hash verification")
            chunk = fp.read(buf_size)
            if not chunk:
                break
            h.update(chunk)
            if chunk_cb is not None:
                chunk_cb(len(chunk))
    return h.hexdigest().upper()


def format_bytes(num_bytes: int | float) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TiB"


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds > 86400 * 7:
        return "--:--"
    secs = int(round(seconds))
    hrs, rem = divmod(secs, 3600)
    mins, sec = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:d}:{mins:02d}:{sec:02d}"
    return f"{mins:02d}:{sec:02d}"


def detect_existing_fco_dirs(search_root: Path, max_depth: int = 3) -> list[Path]:
    """Find candidate FC Online / Garena game directories under `search_root`."""
    if not search_root.is_dir():
        return []
    found: list[Path] = []
    seen: set[Path] = set()

    def _looks_like_fco(d: Path) -> bool:
        if _resolve_ci_segment(d, ".gpipe", require_dir=True).is_dir():
            return True
        mojito_dir = _resolve_ci_segment(d, "mojitodata", require_dir=True)
        for marker in ("fczf.exe", "launch_fco.exe", "fclauncher.exe", "launcher_update.bat"):
            cand = _resolve_ci_segment(d, marker)
            if cand.exists() or cand.is_symlink():
                return True
            if mojito_dir.is_dir() and _resolve_ci_segment(mojito_dir, marker).exists():
                return True
        return False

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            real = cur.resolve()
        except OSError:
            return
        if real in seen:
            return
        if _looks_like_fco(cur):
            seen.add(real)
            found.append(cur)
            return
        if depth == max_depth:
            return
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name in (
                "SteamLibrary",
                "hoyo",
                "HoYoPlay",
                "_garena_pdata",
                "$RECYCLE.BIN",
                "System Volume Information",
            ):
                continue
            _walk(entry, depth + 1)

    _walk(search_root, 0)
    return found


# ==============================================================================
# Garena Version API & Depot Index Parser
# ==============================================================================


def parse_file_server_list(servers: list[str]) -> tuple[tuple[CdnEndpoint, ...], tuple[str, ...]]:
    """Split Garena `file_server_list` into HTTP CDN endpoints and TCP P2P seed addresses."""
    cdns: list[CdnEndpoint] = []
    seen_urls: set[str] = set()
    p2p: list[str] = []
    for raw in servers or []:
        s = str(raw).strip()
        if not s:
            continue
        if s.startswith(("http://", "https://")):
            conc = DEFAULT_MAX_WORKERS
            url_part = s
            if "@" in s.rsplit("/", 1)[-1]:
                left, right = s.rsplit("@", 1)
                if right.isdigit():
                    url_part = left
                    conc = max(1, min(32, int(right)))
            url_part = url_part.rstrip("/")
            if url_part not in seen_urls:
                seen_urls.add(url_part)
                cdns.append(CdnEndpoint(base_url=url_part, concurrency=conc))
        else:
            if s not in p2p:
                p2p.append(s)
    return tuple(cdns), tuple(p2p)


def parse_app_version_response(
    payload: dict[str, Any],
    *,
    app_id: int = DEFAULT_APP_ID,
    branch_id: int = DEFAULT_BRANCH_ID,
    country: str = DEFAULT_COUNTRY,
    language: str = DEFAULT_LANGUAGE,
) -> RemoteBuildInfo:
    """Parse JSON returned by `https://game.garena.com/api/app_version_ex_get`."""
    try:
        if not isinstance(payload, dict):
            raise GPipeError(
                f"Garena API payload must be a JSON object, got {type(payload).__name__}"
            )
        if payload.get("result") != "success":
            raise GPipeError(
                f"Garena API returned non-success result: {payload.get('result')!r}"
            )
        reply = payload.get("reply") or {}
        app_versions = reply.get("app_versions") or []
        if not app_versions:
            raise GPipeError("Garena API reply contained no app_versions entries")

        entry = None
        for av in app_versions:
            if int(av.get("app_id", 0)) == int(app_id):
                entry = av
                break
        if entry is None:
            entry = app_versions[0]

        latest = entry.get("latest_build") or {}
        if not latest:
            raise GPipeError("Garena API reply missing latest_build")

        depots: list[DepotInfo] = []
        for d in latest.get("depot_index_hashes") or []:
            exclusions: tuple[str, ...] = ()
            props: tuple[dict[str, str], ...] = ()
            raw_cfg = d.get("depot_config")
            if isinstance(raw_cfg, str) and raw_cfg.strip():
                try:
                    cfg_obj = json.loads(raw_cfg)
                    if isinstance(cfg_obj, dict):
                        ex_list = cfg_obj.get("file_exclusion") or []
                        exclusions = tuple(str(x) for x in ex_list if str(x).strip())
                        fp_list = cfg_obj.get("file_properties") or []
                        props = tuple(x for x in fp_list if isinstance(x, dict))
                except json.JSONDecodeError:
                    pass
            depots.append(
                DepotInfo(
                    depot_id=int(d["depot_id"]),
                    index_hash=str(d["index_hash"]).strip().upper(),
                    unit_id=int(d.get("unit_id", 0)),
                    size=int(d.get("size", 0)),
                    priority=int(d.get("priority", 1)),
                    file_exclusions=exclusions,
                    file_properties=props,
                )
            )
        if not depots:
            raise GPipeError("Garena API latest_build contains no depot_index_hashes")

        cdns, p2p = parse_file_server_list(entry.get("file_server_list") or [])
        if not cdns:
            raise GPipeError("Garena API returned no HTTP CDN endpoints in file_server_list")

        launch_cfgs = latest.get("launch_configs") or []
        clean_old = True
        executable = ""
        unit_id = depots[0].unit_id
        launch_cfg_dict: dict[str, Any] = {}
        if launch_cfgs and isinstance(launch_cfgs[0], dict):
            launch_cfg_dict = dict(launch_cfgs[0])
            clean_old = bool(launch_cfg_dict.get("clean_old_files", True))
            executable = str(launch_cfg_dict.get("executable") or "")
            unit_id = int(launch_cfg_dict.get("unit_id", unit_id))

        return RemoteBuildInfo(
            app_id=int(entry.get("app_id", app_id)),
            branch_id=int(branch_id),
            country=country,
            language=language,
            app_status=int(entry.get("app_status", 0)),
            build_id=int(latest["build_id"]),
            build_name=str(latest.get("build_name") or ""),
            description=str(latest.get("description") or ""),
            create_time=int(latest.get("create_time", 0)),
            update_time=int(latest.get("update_time", 0)),
            index_torrent_hash=str(latest["index_torrent_hash"]).strip().lower(),
            object_torrent_hash=str(latest["object_torrent_hash"]).strip().lower(),
            patch_torrent_hash=str(entry.get("patch_torrent_hash") or "").strip().lower(),
            depots=tuple(depots),
            cdn_endpoints=cdns,
            p2p_seeds=p2p,
            clean_old_files=clean_old,
            executable=executable,
            unit_id=unit_id,
            launch_config=launch_cfg_dict,
        )
    except GPipeError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        raise GPipeError(f"Malformed Garena app_version response: {exc}") from exc


def parse_depot_index_bytes(raw: bytes) -> list[DepotFileEntry]:
    """Parse Garena's UTF-16LE `depot_<id>.<hash>.txt` CSV file."""
    # Support optional UTF-16 BOM or plain UTF-16LE (and UTF-8 fallback if encountered)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif len(raw) >= 2 and raw[1] == 0:
        text = raw.decode("utf-16le")
    else:
        text = raw.decode("utf-8", errors="replace")

    entries: list[DepotFileEntry] = []
    seen_paths: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 4:
            continue
        sha1 = parts[0].strip().upper()
        win_path = parts[1].strip()
        size_str = parts[3].strip()
        if len(sha1) != 40 or not size_str.isdigit():
            continue
        rel_path = sanitize_manifest_rel_path(win_path)
        key = rel_path.lower()
        if key in seen_paths:
            continue
        seen_paths.add(key)
        attrs = parts[4].strip() if len(parts) > 4 else ""
        extra = parts[5].strip().upper() if len(parts) > 5 else ""
        entries.append(
            DepotFileEntry(
                sha1=sha1,
                rel_path=rel_path,
                win_path=win_path,
                size=int(size_str),
                attributes=attrs,
                extra_hash=extra,
            )
        )
    return entries


def parse_torrent_metadata(info_hash: str, raw_meta: bytes) -> TorrentMetadata:
    """Verify SHA-1 and parse a GPipe custom bencoded torrent metadata blob."""
    expected_hash = info_hash.strip().lower()
    actual_hash = hashlib.sha1(raw_meta).hexdigest().lower()
    if actual_hash != expected_hash:
        raise GPipeError(
            f"Metadata SHA-1 mismatch for {expected_hash}: got {actual_hash}"
        )

    try:
        decoded = bdecode(raw_meta)
        if not isinstance(decoded, dict):
            raise GPipeError("GPipe metadata root must be a bencoded dict")

        piece_length = int(decoded[b"piece length"])
        if piece_length <= 0:
            raise GPipeError(f"Invalid piece length: {piece_length}")

        piecesl_raw = decoded.get(b"piecesl")
        if not isinstance(piecesl_raw, bytes) or (len(piecesl_raw) % 4) != 0:
            raise GPipeError("GPipe metadata missing valid 'piecesl' uint32 array")
        num_pieces = len(piecesl_raw) // 4
        piecesl = struct.unpack(f"<{num_pieces}I", piecesl_raw)

        files_raw = decoded.get(b"files")
        if not isinstance(files_raw, list):
            raise GPipeError("GPipe metadata missing 'files' list")

        files_by_name: dict[str, ObjectFileSpan] = {}
        files_ordered: list[ObjectFileSpan] = []
        offset = 0
        for item in files_raw:
            if not isinstance(item, dict):
                continue
            length = int(item[b"length"])
            path_parts = item.get(b"path") or []
            name = path_parts[-1].decode("utf-8", errors="replace") if path_parts else ""
            if length > 0:
                start_piece = offset // piece_length
                end_piece = (offset + length - 1) // piece_length
            else:
                start_piece = offset // piece_length
                end_piece = start_piece
            span = ObjectFileSpan(
                sha1=name.upper() if len(name) == 40 else name,
                offset=offset,
                length=length,
                start_piece=start_piece,
                end_piece=end_piece,
            )
            files_ordered.append(span)
            if name:
                files_by_name[name] = span
                files_by_name[name.upper()] = span
            offset += length

        return TorrentMetadata(
            info_hash=expected_hash,
            piece_length=piece_length,
            piece_compressed_lengths=piecesl,
            total_length=offset,
            files_by_name=files_by_name,
            files_ordered=files_ordered,
        )
    except GPipeError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        raise GPipeError(
            f"Malformed GPipe torrent metadata for {expected_hash}: {exc}"
        ) from exc


# ==============================================================================
# Persistent HTTP/1.1 GPipe Piece & Metadata Client
# ==============================================================================


class _KeepAlivePool:
    """Thread-local persistent HTTP(S) connection helper with automatic reconnect & clean close."""

    def __init__(self, endpoints: tuple[CdnEndpoint, ...], timeout: float = DEFAULT_HTTP_TIMEOUT_SEC) -> None:
        self.endpoints = endpoints
        self.timeout = timeout
        self._local = threading.local()
        self._rr_lock = threading.Lock()
        self._rr_idx = 0
        self._all_conns_lock = threading.Lock()
        self._all_conns: set[http.client.HTTPConnection] = set()

    def __enter__(self) -> _KeepAlivePool:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        with self._all_conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        local_conns: dict[str, http.client.HTTPConnection] | None = getattr(self._local, "conns", None)
        if local_conns:
            local_conns.clear()

    def _next_start_idx(self) -> int:
        with self._rr_lock:
            idx = self._rr_idx % len(self.endpoints)
            self._rr_idx += 1
            return idx

    def _get_conn(self, ep: CdnEndpoint) -> http.client.HTTPConnection:
        conns: dict[str, http.client.HTTPConnection] = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        key = f"{ep.scheme}://{ep.host}:{ep.port}"
        conn = conns.get(key)
        if conn is None:
            if ep.scheme == "https":
                conn = http.client.HTTPSConnection(ep.host, ep.port, timeout=self.timeout)
            else:
                conn = http.client.HTTPConnection(ep.host, ep.port, timeout=self.timeout)
            conns[key] = conn
            with self._all_conns_lock:
                self._all_conns.add(conn)
        return conn

    def _drop_conn(self, ep: CdnEndpoint) -> None:
        conns: dict[str, http.client.HTTPConnection] | None = getattr(self._local, "conns", None)
        if not conns:
            return
        key = f"{ep.scheme}://{ep.host}:{ep.port}"
        conn = conns.pop(key, None)
        if conn is not None:
            with self._all_conns_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def get_bytes(
        self,
        rel_url: str,
        *,
        expected_len: int | None = None,
        retries: int = DEFAULT_MAX_RETRIES,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        last_err: Exception | None = None
        start_ep = self._next_start_idx()
        for attempt in range(retries):
            if cancel_event is not None and cancel_event.is_set():
                raise GPipeCancelled("Download cancelled")
            ep = self.endpoints[(start_ep + attempt) % len(self.endpoints)]
            path = f"{ep.path_prefix}{rel_url}"
            try:
                conn = self._get_conn(ep)
                conn.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": DEFAULT_USER_AGENT,
                        "Connection": "keep-alive",
                    },
                )
                resp = conn.getresponse()
                body = resp.read()
                if resp.status != 200:
                    raise GPipeError(f"HTTP {resp.status} for {ep.base_url}{rel_url}")
                if expected_len is not None and len(body) != expected_len:
                    raise GPipeError(
                        f"Truncated HTTP body for {rel_url}: got {len(body)}, expected {expected_len}"
                    )
                return body
            except GPipeCancelled:
                raise
            except (OSError, http.client.HTTPException, GPipeError) as exc:
                last_err = exc
                self._drop_conn(ep)
                if attempt + 1 < retries:
                    delay = min(4.0, 0.35 * (2 ** attempt))
                    if cancel_event is not None:
                        if cancel_event.wait(delay):
                            raise GPipeCancelled("Download cancelled")
                    else:
                        time.sleep(delay)
        raise GPipeError(f"Failed GET {rel_url} after {retries} attempt(s): {last_err}")


class GPipeClient:
    """High-level Garena GPipe API + CDN client for checking, installing, and updating games."""

    def __init__(
        self,
        *,
        api_base_url: str = DEFAULT_API_BASE_URL,
        app_id: int = DEFAULT_APP_ID,
        branch_id: int = DEFAULT_BRANCH_ID,
        country: str = DEFAULT_COUNTRY,
        language: str = DEFAULT_LANGUAGE,
        install_lang: str = DEFAULT_INSTALL_LANG,
        app_name: str = DEFAULT_APP_NAME,
        max_workers: int = 0,
        http_timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
        encrypt_gpipe_meta: bool = True,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/") + "/"
        self.app_id = int(app_id)
        self.branch_id = int(branch_id)
        self.country = country
        self.language = language
        self.install_lang = install_lang
        self.app_name = app_name
        self.max_workers = max(0, int(max_workers))
        self.http_timeout = float(http_timeout)
        self.encrypt_gpipe_meta = encrypt_gpipe_meta

    @property
    def lz4_backend_name(self) -> str:
        return _LZ4.backend_name

    # ---- Step 1: Remote Version API ----

    def fetch_latest_build(self) -> RemoteBuildInfo:
        url = f"{self.api_base_url}app_version_ex_get"
        body = {
            "session_token": "",
            "client_type": DEFAULT_CLIENT_TYPE,
            "client_version": DEFAULT_CLIENT_VERSION,
            "country": self.country,
            "language": self.language,
            "version": DEFAULT_API_VERSION,
            "app_branches": [
                {
                    "app_id": self.app_id,
                    "branch_id": self.branch_id,
                    "installation_language": self.install_lang,
                }
            ],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
            raise GPipeError(f"Failed to contact Garena version API ({url}): {exc}") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GPipeError(f"Invalid JSON from Garena version API: {exc}") from exc

        return parse_app_version_response(
            parsed,
            app_id=self.app_id,
            branch_id=self.branch_id,
            country=self.country,
            language=self.language,
        )

    # ---- Step 2: Torrent Metadata & Index Fetching ----

    def fetch_torrent_metadata(
        self,
        cdn_endpoints: tuple[CdnEndpoint, ...],
        info_hash: str,
        *,
        cache_dir: Path | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TorrentMetadata:
        ih = info_hash.strip().lower()
        cache_path = (cache_dir / f"{ih}.meta") if cache_dir is not None else None
        if cache_path is not None and cache_path.is_file() and not cache_path.is_symlink():
            try:
                raw_cached = cache_path.read_bytes()
                return parse_torrent_metadata(ih, raw_cached)
            except (OSError, GPipeError):
                pass

        with _KeepAlivePool(cdn_endpoints, timeout=DEFAULT_METADATA_TIMEOUT_SEC) as pool:
            raw = pool.get_bytes(f"/info_hash={ih}/metadata=1", cancel_event=cancel_event)
        meta = parse_torrent_metadata(ih, raw)
        if cache_path is not None:
            try:
                _atomic_write_bytes(cache_path, raw)
            except OSError:
                pass
        return meta

    def fetch_depot_index_files(
        self,
        remote: RemoteBuildInfo,
        *,
        cache_dir: Path | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[int, bytes], list[DepotFileEntry]]:
        """Download and verify all depot index files from `remote.index_torrent_hash`."""
        meta = self.fetch_torrent_metadata(
            remote.cdn_endpoints,
            remote.index_torrent_hash,
            cache_dir=cache_dir,
            cancel_event=cancel_event,
        )
        stream = bytearray()
        with _KeepAlivePool(remote.cdn_endpoints, timeout=self.http_timeout) as pool:
            for piece_idx, clen in enumerate(meta.piece_compressed_lengths):
                if cancel_event is not None and cancel_event.is_set():
                    raise GPipeCancelled("Cancelled while fetching depot index")
                exp_raw = meta.expected_piece_raw_len(piece_idx)
                req_len = exp_raw if clen == 0 else clen
                raw_p = pool.get_bytes(
                    f"/info_hash={meta.info_hash}/piece={piece_idx}/length={req_len}",
                    expected_len=req_len,
                    cancel_event=cancel_event,
                )
                if clen == 0:
                    stream.extend(raw_p)
                else:
                    stream.extend(decompress_lz4_piece(raw_p, exp_raw))

        raw_by_depot: dict[int, bytes] = {}
        all_entries: list[DepotFileEntry] = []
        seen_paths: set[str] = set()

        for depot in sorted(remote.depots, key=lambda d: d.priority):
            expected_name = f"depot_{depot.depot_id}.{depot.index_hash}.txt"
            span = meta.files_by_name.get(expected_name) or meta.files_by_name.get(
                expected_name.upper()
            )
            if span is None:
                # Fallback: match by depot_id prefix
                prefix = f"depot_{depot.depot_id}."
                for sp in meta.files_ordered:
                    if sp.sha1.lower().startswith(prefix.lower()):
                        span = sp
                        break
            if span is None:
                raise GPipeError(
                    f"Index torrent {meta.info_hash} missing expected file {expected_name}"
                )
            depot_raw = bytes(stream[span.offset : span.offset + span.length])
            actual_sha1 = hashlib.sha1(depot_raw).hexdigest().upper()
            if actual_sha1 != depot.index_hash.upper():
                raise GPipeError(
                    f"Depot {depot.depot_id} index SHA-1 mismatch: got {actual_sha1}, expected {depot.index_hash}"
                )
            raw_by_depot[depot.depot_id] = depot_raw
            for entry in parse_depot_index_bytes(depot_raw):
                k = entry.rel_path.lower()
                if k not in seen_paths:
                    seen_paths.add(k)
                    all_entries.append(entry)

        return raw_by_depot, all_entries

    # ---- Step 3: Local `.gpipe/` Inspection & Diff Planning ----

    def inspect_local_install(self, target_dir: Path) -> LocalInstallState:
        """Read existing Garena `.gpipe/` metadata and detect installed game files."""
        exists = target_dir.is_dir()
        mojitodata_dir = _resolve_ci_segment(target_dir, "mojitodata", require_dir=True) if exists else None
        state = LocalInstallState(
            target_dir=target_dir,
            exists=exists,
            has_gpipe_meta=False,
            has_mojitodata=bool(mojitodata_dir and mojitodata_dir.is_dir()),
        )
        if not exists:
            return state

        appinfo_path = _resolve_ci_rel(target_dir, GPIPE_APPINFO_REL)
        if appinfo_path.is_file() and not appinfo_path.is_symlink():
            try:
                raw_json = read_gpipe_file(appinfo_path).decode("utf-8", errors="replace")
                obj = json.loads(raw_json)
                app_obj = obj.get("app") if isinstance(obj, dict) else None
                if isinstance(app_obj, dict):
                    state.has_gpipe_meta = True
                    if app_obj.get("build_id") is not None:
                        state.local_build_id = int(app_obj["build_id"])
                    state.local_build_name = str(app_obj.get("build_name") or "")
                    if app_obj.get("id") is not None:
                        state.local_app_id = int(app_obj["id"])
                    if app_obj.get("branch") is not None:
                        state.local_branch_id = int(app_obj["branch"])
            except Exception:
                pass

        index_dir = _resolve_ci_rel(target_dir, GPIPE_INDEX_REL_DIR, is_dir=True)
        if index_dir.is_dir():
            for cand in sorted(index_dir.iterdir(), key=lambda p: p.name.lower()):
                name_lower = cand.name.lower()
                if not (name_lower.startswith("depot_") and name_lower.endswith(".txt")):
                    continue
                if not cand.is_file() or cand.is_symlink():
                    continue
                parts = cand.stem.split(".")
                if len(parts) == 2 and parts[0].lower().startswith("depot_"):
                    did_str = parts[0][len("depot_") :]
                    dhash = parts[1].upper()
                    if did_str.isdigit() and len(dhash) == 40:
                        state.local_depot_hashes[int(did_str)] = dhash
                        state.has_gpipe_meta = True
                try:
                    raw_idx = read_gpipe_file(cand)
                    for entry in parse_depot_index_bytes(raw_idx):
                        state.local_index_files[entry.rel_path.lower()] = entry
                except Exception:
                    pass

        # Quick presence count of files inside target_dir (or mojitodata)
        try:
            count = 0
            for item in target_dir.iterdir():
                if item.name.lower() in PROTECTED_TOP_NAMES:
                    continue
                count += 1
            state.detected_game_files = count
        except OSError:
            pass

        return state

    def build_diff_plan(
        self,
        target_dir: Path,
        *,
        remote: RemoteBuildInfo | None = None,
        deep_verify: bool = False,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[DiffPlan, dict[int, bytes]]:
        """Compare `target_dir` against the live Garena build and return `(DiffPlan, raw_depot_indexes)`."""
        if progress_cb:
            progress_cb(ProgressSnapshot(phase="api", message="Querying Garena version API..."))
        if remote is None:
            remote = self.fetch_latest_build()

        cache_dir = _resolve_ci_rel(target_dir, GPIPE_CACHE_REL_DIR, is_dir=True) if target_dir.is_dir() else None
        if progress_cb:
            progress_cb(
                ProgressSnapshot(
                    phase="index",
                    message=f"Fetching depot index for build {remote.build_id} ({remote.build_name})...",
                )
            )
        raw_depots, depot_entries = self.fetch_depot_index_files(
            remote, cache_dir=cache_dir, cancel_event=cancel_event
        )
        local = self.inspect_local_install(target_dir)

        exclusions: tuple[str, ...] = tuple(
            pat for d in remote.depots for pat in d.file_exclusions
        )

        missing: list[DepotFileEntry] = []
        modified: list[DepotFileEntry] = []
        unchanged: list[DepotFileEntry] = []
        total_entries = len(depot_entries)
        total_scan_bytes = sum(e.size for e in depot_entries)
        scanned_bytes = 0
        scan_phase = "verify" if deep_verify else "scan"
        scan_started = time.monotonic()
        last_scan_report = 0.0

        def _report_scan(idx: int, rel_path: str, *, force: bool = False) -> None:
            nonlocal last_scan_report
            if not progress_cb:
                return
            now = time.monotonic()
            if not force and (now - last_scan_report) < 0.25:
                return
            last_scan_report = now
            elapsed = max(0.001, now - scan_started)
            speed_bps = (scanned_bytes / elapsed) if (deep_verify and scanned_bytes > 0 and elapsed > 0.1) else 0.0
            eta_sec = (
                (total_scan_bytes - scanned_bytes) / speed_bps
                if speed_bps > 1024 and total_scan_bytes > scanned_bytes
                else None
            )
            progress_cb(
                ProgressSnapshot(
                    phase=scan_phase,
                    message=(
                        f"Verifying SHA-1 ({idx}/{total_entries}): {rel_path}"
                        if deep_verify
                        else f"Scanning local files ({idx}/{total_entries})..."
                    ),
                    bytes_done=scanned_bytes if deep_verify else 0,
                    bytes_total=total_scan_bytes if deep_verify else 0,
                    files_done=idx,
                    files_total=total_entries,
                    current_file=rel_path,
                    speed_bps=speed_bps,
                    eta_sec=eta_sec,
                    verified_files=len(unchanged),
                )
            )

        active_disk_paths: set[Path] = set()
        for idx, entry in enumerate(depot_entries, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise GPipeCancelled("Cancelled during local scan")
            if idx == 1 or idx % 50 == 0 or idx == total_entries:
                _report_scan(idx, entry.rel_path, force=(idx == 1 or idx == total_entries))

            disk_path = resolve_game_file_path(target_dir, entry.rel_path)
            active_disk_paths.add(disk_path)
            if not disk_path.is_file():
                missing.append(entry)
                scanned_bytes += entry.size
                continue

            try:
                st = disk_path.stat()
            except OSError:
                missing.append(entry)
                scanned_bytes += entry.size
                continue

            if st.st_size != entry.size:
                modified.append(entry)
                scanned_bytes += entry.size
                continue

            if deep_verify:
                def _on_chunk(nbytes: int, _idx: int = idx, _rel: str = entry.rel_path) -> None:
                    nonlocal scanned_bytes
                    scanned_bytes += nbytes
                    _report_scan(_idx, _rel)

                actual_sha1 = compute_file_sha1(
                    disk_path, cancel_event=cancel_event, chunk_cb=_on_chunk
                )
                if actual_sha1 != entry.object_sha1:
                    modified.append(entry)
                else:
                    unchanged.append(entry)
            else:
                # Fast path: trust local `.gpipe/index` SHA-1 if present and size matches;
                # if local index lacks the file or records a different SHA-1, verify on disk!
                prev_entry = local.local_index_files.get(entry.rel_path.lower())
                if prev_entry is not None and prev_entry.object_sha1 == entry.object_sha1:
                    unchanged.append(entry)
                else:
                    actual_sha1 = compute_file_sha1(disk_path, cancel_event=cancel_event)
                    if actual_sha1 != entry.object_sha1:
                        modified.append(entry)
                    else:
                        unchanged.append(entry)
                scanned_bytes += entry.size

        if deep_verify and total_entries > 0:
            scanned_bytes = total_scan_bytes
            _report_scan(total_entries, depot_entries[-1].rel_path, force=True)

        # Determine obsolete files (only when clean_old_files is enabled and target exists)
        obsolete: list[str] = []
        if remote.clean_old_files and target_dir.is_dir():
            expected_lower = {e.rel_path.lower() for e in depot_entries}
            # Only remove obsolete files that were previously tracked in local_index_files
            # (or non-excluded files when local_index_files is available) so we never wipe
            # user/extra folders if someone accidentally points at a shared parent folder.
            if local.local_index_files:
                seen_obsolete: set[str] = set()
                mojitodata_dir = _resolve_ci_segment(target_dir, "mojitodata", require_dir=True)
                for prev_key, prev_entry in sorted(local.local_index_files.items()):
                    if is_excluded_path(prev_entry.rel_path, exclusions):
                        continue
                    if prev_key not in expected_lower:
                        disk_path = resolve_game_file_path(target_dir, prev_entry.rel_path)
                        if (
                            disk_path.is_file()
                            and not disk_path.is_symlink()
                            and disk_path not in active_disk_paths
                            and prev_entry.rel_path not in seen_obsolete
                        ):
                            seen_obsolete.add(prev_entry.rel_path)
                            obsolete.append(prev_entry.rel_path)
                    else:
                        prev_parts = prev_entry.rel_path.split("/")
                        cands = [target_dir.joinpath(*prev_parts)]
                        if mojitodata_dir.is_dir():
                            cands.append(mojitodata_dir.joinpath(*prev_parts))
                        for cand in cands:
                            if (
                                cand not in active_disk_paths
                                and cand.is_file()
                                and not cand.is_symlink()
                                and prev_entry.rel_path not in seen_obsolete
                            ):
                                seen_obsolete.add(prev_entry.rel_path)
                                obsolete.append(prev_entry.rel_path)
                                break

        plan = DiffPlan(
            target_dir=target_dir,
            remote=remote,
            local=local,
            depot_entries=depot_entries,
            missing_files=missing,
            modified_files=modified,
            unchanged_files=unchanged,
            obsolete_files=obsolete,
            deep_verified=deep_verify,
        )
        return plan, raw_depots

    # ---- Step 4: Concurrent Piece Download & Atomic Apply ----

    def sync_game(
        self,
        target_dir: Path,
        *,
        plan: DiffPlan | None = None,
        raw_depots: dict[int, bytes] | None = None,
        deep_verify: bool = False,
        only_paths: set[str] | None = None,
        progress_cb: Callable[[ProgressSnapshot], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, DiffPlan]:
        """Install or update FC Online into `target_dir`. Returns `(changed, plan)`.

        When `only_paths` is supplied (e.g. for a quick single-file smoke test),
        only matching relative paths are downloaded and `.gpipe/` full-build
        metadata and obsolete-file cleanup are skipped so subsequent full syncs
        remain accurate.
        """

        def _log(msg: str) -> None:
            if log_cb:
                log_cb(msg)

        target_dir.mkdir(parents=True, exist_ok=True)
        cache_dir = _resolve_ci_rel(target_dir, GPIPE_CACHE_REL_DIR, is_dir=True)
        tmp_dir = _resolve_ci_rel(target_dir, GPIPE_TMP_REL_DIR, is_dir=True)
        _ensure_safe_dir_under(target_dir, cache_dir)
        _ensure_safe_dir_under(target_dir, tmp_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        if plan is None or raw_depots is None:
            plan, raw_depots = self.build_diff_plan(
                target_dir,
                deep_verify=deep_verify,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )

        remote = plan.remote
        partial_filter = (
            {sanitize_manifest_rel_path(p).lower() for p in only_paths}
            if only_paths is not None
            else None
        )
        if partial_filter is not None:
            to_download = [
                f for f in plan.files_to_download if f.rel_path.lower() in partial_filter
            ]
            if not to_download:
                # Allow re-downloading an already present file during an explicit quick test
                to_download = [
                    f for f in plan.depot_entries if f.rel_path.lower() in partial_filter
                ]
            if not to_download:
                raise GPipeError(
                    f"Requested test file(s) not found in depot index: {sorted(only_paths or ())}"
                )
        else:
            if not plan.needs_action:
                _log(
                    f"Already up to date: build {remote.build_id} ({remote.build_name}), "
                    f"{len(plan.unchanged_files)} files verified."
                )
                if progress_cb:
                    progress_cb(
                        ProgressSnapshot(
                            phase="done",
                            message=f"Up to date (build {remote.build_id})",
                            bytes_done=0,
                            bytes_total=0,
                            files_done=len(plan.unchanged_files),
                            files_total=len(plan.depot_entries),
                            verified_files=len(plan.unchanged_files),
                        )
                    )
                return False, plan
            to_download = plan.files_to_download

        total_dl_bytes = sum(f.size for f in to_download)
        total_dl_files = len(to_download)

        _log(
            f"Sync plan for build {remote.build_id} ({remote.build_name}): "
            f"{len(plan.missing_files)} missing, {len(plan.modified_files)} modified, "
            f"{len(plan.unchanged_files)} unchanged, {len(plan.obsolete_files)} obsolete "
            f"({format_bytes(total_dl_bytes)} to download; LZ4={self.lz4_backend_name})"
            + (" [partial test mode]" if partial_filter is not None else ".")
        )

        # Check free disk space with modest safety margin (largest single file + 256 MiB for atomic swap)
        if total_dl_bytes > 0:
            usage = shutil.disk_usage(target_dir)
            largest_file = max((f.size for f in to_download), default=0)
            if partial_filter is not None:
                needed_bytes = total_dl_bytes + largest_file + (16 * 1024 * 1024)
            else:
                needed_bytes = sum(f.size for f in plan.missing_files) + largest_file + (256 * 1024 * 1024)
            if usage.free < needed_bytes:
                raise GPipeError(
                    f"Insufficient free space in {target_dir}: "
                    f"free={format_bytes(usage.free)}, required~={format_bytes(needed_bytes)}"
                )

        downloaded_count = 0
        if to_download:
            if progress_cb:
                progress_cb(
                    ProgressSnapshot(
                        phase="metadata",
                        message=f"Fetching object torrent metadata ({remote.object_torrent_hash[:12]}...)...",
                        bytes_total=total_dl_bytes,
                        files_total=total_dl_files,
                    )
                )
            obj_meta = self.fetch_torrent_metadata(
                remote.cdn_endpoints,
                remote.object_torrent_hash,
                cache_dir=cache_dir,
                cancel_event=cancel_event,
            )
            _log(
                f"Object torrent metadata loaded: {len(obj_meta.files_ordered)} objects, "
                f"{len(obj_meta.piece_compressed_lengths)} pieces "
                f"(piece_len={obj_meta.piece_length // 1024} KiB)."
            )

            # Deduplicate downloads by raw object SHA-1 (some manifest paths share identical content!)
            entries_by_sha: dict[str, list[DepotFileEntry]] = {}
            for entry in to_download:
                entries_by_sha.setdefault(entry.object_sha1, []).append(entry)

            # Verify every needed object SHA-1 exists in object_torrent_hash (except 0-byte files)
            zero_byte_entries: list[DepotFileEntry] = []
            work_items: list[tuple[ObjectFileSpan, list[DepotFileEntry]]] = []
            for obj_sha1, group in entries_by_sha.items():
                if group[0].size == 0:
                    zero_byte_entries.extend(group)
                    continue
                span = obj_meta.files_by_name.get(obj_sha1) or obj_meta.files_by_name.get(
                    group[0].sha1
                )
                if span is None:
                    raise GPipeError(
                        f"Object {obj_sha1} ({group[0].rel_path}) not found in object torrent {obj_meta.info_hash}"
                    )
                if span.length != group[0].size:
                    raise GPipeError(
                        f"Object {obj_sha1} size mismatch: torrent={span.length} vs depot={group[0].size}"
                    )
                work_items.append((span, group))

            case_sibling_cache: dict[Path, list[Path]] = {}
            # Handle zero-byte files immediately
            for zentry in zero_byte_entries:
                dest = resolve_game_file_path(target_dir, zentry.rel_path)
                _ensure_safe_target_file(target_dir, dest, action="overwrite")
                _atomic_write_bytes(dest, b"", root_dir=target_dir)
                _cleanup_case_siblings(target_dir, dest, cache=case_sibling_cache)
                downloaded_count += 1

            # Sort work items by torrent byte offset so adjacent small files share cached boundary pieces!
            work_items.sort(key=lambda item: item[0].offset)

            workers = self.max_workers
            if workers <= 0:
                workers = max((ep.concurrency for ep in remote.cdn_endpoints), default=DEFAULT_MAX_WORKERS)
            workers = max(1, min(24, workers))

            with _KeepAlivePool(remote.cdn_endpoints, timeout=self.http_timeout) as pool:
                started_at = time.monotonic()
                speed_window: deque[tuple[float, int]] = deque(maxlen=40)
                bytes_done_ref = [0]
                files_done_ref = [downloaded_count]
                last_report_ts = [0.0]
                stats_lock = threading.Lock()

                def _emit_progress(current_file: str, *, force: bool = False) -> None:
                    if not progress_cb:
                        return
                    now = time.monotonic()
                    if not force and (now - last_report_ts[0]) < 0.2:
                        return
                    last_report_ts[0] = now
                    done_b = bytes_done_ref[0]
                    done_f = files_done_ref[0]
                    speed_window.append((now, done_b))
                    speed_bps = 0.0
                    if len(speed_window) >= 2:
                        dt = speed_window[-1][0] - speed_window[0][0]
                        db = speed_window[-1][1] - speed_window[0][1]
                        if dt > 0.05:
                            speed_bps = db / dt
                    elif now - started_at > 0.1 and done_b > 0:
                        speed_bps = done_b / (now - started_at)
                    eta = (
                        (total_dl_bytes - done_b) / speed_bps
                        if speed_bps > 1024 and total_dl_bytes > done_b
                        else None
                    )
                    progress_cb(
                        ProgressSnapshot(
                            phase="download",
                            message=f"Downloading {current_file}",
                            bytes_done=done_b,
                            bytes_total=total_dl_bytes,
                            files_done=done_f,
                            files_total=total_dl_files,
                            current_file=current_file,
                            speed_bps=speed_bps,
                            eta_sec=eta,
                            verified_files=len(plan.unchanged_files),
                            downloaded_files=done_f,
                        )
                    )

                # Bounded piece cache for boundary pieces shared across consecutive small files
                piece_cache: dict[int, bytes] = {}
                piece_cache_order: deque[int] = deque()
                max_cached_pieces = 64

                def _fetch_piece_raw(piece_idx: int) -> tuple[int, bytes]:
                    clen = obj_meta.piece_compressed_lengths[piece_idx]
                    exp_raw = obj_meta.expected_piece_raw_len(piece_idx)
                    # Garena encodes uncompressed pieces as piecesl[i] == 0 and serves them at /length=<exp_raw>
                    req_len = exp_raw if clen == 0 else clen
                    raw_p = pool.get_bytes(
                        f"/info_hash={obj_meta.info_hash}/piece={piece_idx}/length={req_len}",
                        expected_len=req_len,
                        cancel_event=cancel_event,
                    )
                    if clen == 0:
                        return piece_idx, raw_p
                    return piece_idx, decompress_lz4_piece(raw_p, exp_raw)

                executor = ThreadPoolExecutor(max_workers=workers)
                aborted = False
                try:
                    for span, group in work_items:
                        if cancel_event is not None and cancel_event.is_set():
                            raise GPipeCancelled("Download cancelled by user")

                        primary = group[0]
                        _emit_progress(primary.rel_path, force=True)

                        tmp_file = tmp_dir / f"{span.sha1}.{os.getpid()}.part"
                        extra_tmps: list[Path] = []
                        sha1_hasher = hashlib.sha1()
                        plen = obj_meta.piece_length
                        file_start = span.offset
                        file_end = span.offset + span.length

                        # Stream pieces in bounded sliding window (`workers * 2` in flight) so RAM stays low (~4-8 MiB)
                        # even on 1.9 GiB `.big` files!
                        max_inflight = max(workers * 2, 8)
                        next_p = span.start_piece
                        write_p = span.start_piece
                        inflight: dict[Future[tuple[int, bytes]], int] = {}
                        ready: dict[int, bytes] = {}

                        try:
                            with tmp_file.open("wb") as out_fp:
                                while write_p <= span.end_piece:
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise GPipeCancelled("Download cancelled by user")

                                    while next_p <= span.end_piece and len(inflight) < max_inflight:
                                        if next_p in piece_cache:
                                            ready[next_p] = piece_cache[next_p]
                                        else:
                                            fut = executor.submit(_fetch_piece_raw, next_p)
                                            inflight[fut] = next_p
                                        next_p += 1

                                    if write_p not in ready:
                                        if not inflight:
                                            raise GPipeError(
                                                f"Internal download state error waiting for piece {write_p} of {primary.rel_path}"
                                            )
                                        done_futs, _ = wait(
                                            inflight.keys(),
                                            timeout=0.25,
                                            return_when=FIRST_COMPLETED,
                                        )
                                        if not done_futs:
                                            continue
                                        for fut in done_futs:
                                            inflight.pop(fut, None)
                                            pidx, pdata = fut.result()
                                            ready[pidx] = pdata

                                    while write_p in ready:
                                        pdata = ready.pop(write_p)
                                        p_abs_start = write_p * plen
                                        p_abs_end = p_abs_start + len(pdata)

                                        # Cache last piece if it extends past this file (likely shared by next small file)
                                        if p_abs_end > file_end and write_p not in piece_cache:
                                            piece_cache[write_p] = pdata
                                            piece_cache_order.append(write_p)
                                            while len(piece_cache_order) > max_cached_pieces:
                                                evict = piece_cache_order.popleft()
                                                piece_cache.pop(evict, None)

                                        s_lo = max(0, file_start - p_abs_start)
                                        s_hi = min(len(pdata), file_end - p_abs_start)
                                        chunk = pdata[s_lo:s_hi]
                                        out_fp.write(chunk)
                                        sha1_hasher.update(chunk)
                                        with stats_lock:
                                            bytes_done_ref[0] += len(chunk) * len(group)
                                        _emit_progress(primary.rel_path)
                                        write_p += 1

                                out_fp.flush()

                            actual_sha1 = sha1_hasher.hexdigest().upper()
                            if actual_sha1 != span.sha1:
                                raise GPipeError(
                                    f"SHA-1 mismatch after downloading {primary.rel_path}: "
                                    f"got {actual_sha1}, expected {span.sha1}"
                                )

                            # Atomically place primary destination; copy for any duplicate-SHA1 aliases
                            primary_dest = resolve_game_file_path(target_dir, primary.rel_path)
                            _ensure_safe_target_file(target_dir, primary_dest, action="overwrite")
                            primary_dest.parent.mkdir(parents=True, exist_ok=True)
                            os.replace(tmp_file, primary_dest)
                            _cleanup_case_siblings(target_dir, primary_dest, cache=case_sibling_cache)
                            for extra_entry in group[1:]:
                                extra_dest = resolve_game_file_path(target_dir, extra_entry.rel_path)
                                _ensure_safe_target_file(target_dir, extra_dest, action="overwrite")
                                extra_dest.parent.mkdir(parents=True, exist_ok=True)
                                extra_tmp = extra_dest.with_name(f".{extra_dest.name}.{os.getpid()}.tmp")
                                extra_tmps.append(extra_tmp)
                                shutil.copy2(primary_dest, extra_tmp)
                                os.replace(extra_tmp, extra_dest)
                                _cleanup_case_siblings(target_dir, extra_dest, cache=case_sibling_cache)

                            with stats_lock:
                                files_done_ref[0] += len(group)
                            downloaded_count += len(group)
                            _emit_progress(primary.rel_path, force=True)
                            if primary.size >= 10 * 1024 * 1024 or downloaded_count % 100 == 0 or downloaded_count == total_dl_files:
                                _log(
                                    f"[{downloaded_count}/{total_dl_files}] OK {primary.rel_path} "
                                    f"({format_bytes(primary.size)})"
                                )
                        except BaseException:
                            aborted = True
                            for fut in inflight:
                                fut.cancel()
                            pool.close()
                            tmp_file.unlink(missing_ok=True)
                            for etmp in extra_tmps:
                                etmp.unlink(missing_ok=True)
                            raise
                finally:
                    executor.shutdown(wait=not aborted, cancel_futures=aborted)

        # Step 5: Remove obsolete files (skip during partial test mode)
        deleted_count = 0
        if partial_filter is None and plan.obsolete_files:
            if progress_cb:
                progress_cb(
                    ProgressSnapshot(
                        phase="cleanup",
                        message=f"Removing {len(plan.obsolete_files)} obsolete file(s)...",
                        bytes_done=total_dl_bytes,
                        bytes_total=total_dl_bytes,
                        files_done=downloaded_count,
                        files_total=total_dl_files,
                    )
                )
            expected_lower = {e.rel_path.lower() for e in plan.depot_entries}
            active_disk_paths = {
                resolve_game_file_path(target_dir, e.rel_path)
                for e in plan.depot_entries
            }
            mojitodata_dir = _resolve_ci_segment(target_dir, "mojitodata", require_dir=True)
            for rel in plan.obsolete_files:
                if rel.lower() in expected_lower:
                    parts = rel.split("/")
                    cands = [target_dir.joinpath(*parts)]
                    if mojitodata_dir.is_dir():
                        cands.append(mojitodata_dir.joinpath(*parts))
                    disk_path = next(
                        (
                            c
                            for c in cands
                            if c not in active_disk_paths and c.is_file() and not c.is_symlink()
                        ),
                        cands[0],
                    )
                else:
                    disk_path = resolve_game_file_path(target_dir, rel)
                try:
                    if (
                        disk_path not in active_disk_paths
                        and disk_path.is_file()
                        and not disk_path.is_symlink()
                    ):
                        _ensure_safe_target_file(target_dir, disk_path, action="delete")
                        disk_path.unlink()
                        deleted_count += 1
                except (OSError, GPipeError) as exc:
                    _log(f"[WARN] Could not delete obsolete file {rel}: {exc}")

        # Step 6: Persist Garena `.gpipe/` metadata (skip during partial test mode)
        if partial_filter is None:
            if progress_cb:
                progress_cb(
                    ProgressSnapshot(
                        phase="finalize",
                        message="Writing Garena .gpipe metadata...",
                        bytes_done=total_dl_bytes,
                        bytes_total=total_dl_bytes,
                        files_done=downloaded_count,
                        files_total=total_dl_files,
                        downloaded_files=downloaded_count,
                        deleted_files=deleted_count,
                    )
                )
            self._write_gpipe_metadata(target_dir, remote, raw_depots, plan.depot_entries)

        # Clean temporary download folder
        try:
            if tmp_dir.is_dir():
                for leftover in tmp_dir.iterdir():
                    if leftover.is_file():
                        leftover.unlink(missing_ok=True)
                tmp_dir.rmdir()
        except OSError:
            pass

        _log(
            f"Sync complete: build {remote.build_id} ({remote.build_name}) — "
            f"{downloaded_count} downloaded, {len(plan.unchanged_files)} unchanged, {deleted_count} removed."
        )
        if progress_cb:
            progress_cb(
                ProgressSnapshot(
                    phase="done",
                    message=f"Completed build {remote.build_id} ({remote.build_name})",
                    bytes_done=total_dl_bytes,
                    bytes_total=total_dl_bytes,
                    files_done=downloaded_count,
                    files_total=total_dl_files,
                    verified_files=len(plan.unchanged_files),
                    downloaded_files=downloaded_count,
                    deleted_files=deleted_count,
                )
            )
        return True, plan

    def _write_gpipe_metadata(
        self,
        target_dir: Path,
        remote: RemoteBuildInfo,
        raw_depots: dict[int, bytes],
        depot_entries: list[DepotFileEntry],
    ) -> None:
        """Write Windows-Garena-compatible `.gpipe/index/`, `.gpipe/manifest/.manifest`, and `.gpipe/appinfo.gpipe`."""
        index_dir = _resolve_ci_rel(target_dir, GPIPE_INDEX_REL_DIR, is_dir=True)
        _ensure_safe_dir_under(target_dir, index_dir)
        index_dir.mkdir(parents=True, exist_ok=True)

        # Remove old depot_<id>.*.txt files for updated depots and write new ones (lowercase hash filename matches Windows Garena)
        index_lines: list[str] = []
        primary_depot_tag = ""
        for depot in sorted(remote.depots, key=lambda d: d.priority):
            new_name = f"depot_{depot.depot_id}.{depot.index_hash.lower()}.txt"
            if not primary_depot_tag:
                primary_depot_tag = f"depot_{depot.depot_id}.{depot.index_hash.upper()}"
            index_lines.append(f"{depot.depot_id}.{depot.index_hash.upper()}.")
            depot_prefix = f"depot_{depot.depot_id}."
            for old in index_dir.iterdir():
                old_lower = old.name.lower()
                if (
                    old_lower.startswith(depot_prefix)
                    and old_lower.endswith(".txt")
                    and old_lower != new_name.lower()
                    and old.is_file()
                    and not old.is_symlink()
                ):
                    old.unlink(missing_ok=True)
            depot_bytes = raw_depots.get(depot.depot_id)
            if depot_bytes is not None:
                write_gpipe_file(
                    _resolve_ci_segment(index_dir, new_name),
                    depot_bytes,
                    encrypt=self.encrypt_gpipe_meta,
                    root_dir=target_dir,
                )

        # Write `.gpipe/index/.index` (UTF-16LE: `<depot_id>.<INDEX_HASH>.\r\n`)
        if index_lines:
            dot_index_bytes = ("\r\n".join(index_lines) + "\r\n").encode("utf-16le")
            write_gpipe_file(
                _resolve_ci_segment(index_dir, ".index"),
                dot_index_bytes,
                encrypt=self.encrypt_gpipe_meta,
                root_dir=target_dir,
            )

        # Write `.gpipe/manifest/.manifest` matching real Windows Garena 6-column UTF-16LE CSV:
        # `<col0_sha1>,<win_path>,<size>,<attributes>,<col5_normal_hash>,depot_<id>.<INDEX_HASH>`
        manifest_lines = [
            f"{e.sha1},{e.win_path},{e.size},{e.attributes},{e.extra_hash},{primary_depot_tag}"
            for e in depot_entries
        ]
        manifest_bytes = ("\r\n".join(manifest_lines) + "\r\n").encode("utf-16le")
        manifest_path = _resolve_ci_rel(target_dir, GPIPE_MANIFEST_REL)
        _ensure_safe_dir_under(target_dir, manifest_path.parent)
        write_gpipe_file(
            manifest_path,
            manifest_bytes,
            encrypt=self.encrypt_gpipe_meta,
            root_dir=target_dir,
        )

        # Build unit -> depots grouping matching Windows Garena's appinfo.gpipe
        units_map: dict[int, list[int]] = {}
        for depot in remote.depots:
            uid = depot.unit_id or remote.unit_id or 122
            units_map.setdefault(uid, []).append(depot.depot_id)
        units_list = [{"depots": dids, "id": uid} for uid, dids in units_map.items()]

        launch_cfg = dict(remote.launch_config) if remote.launch_config else {
            "executable": remote.executable,
            "clean_old_files": remote.clean_old_files,
            "system": 1,
        }
        launch_cfg.pop("unit_id", None)

        # Preserve existing appinfo fields (e.g. language/type) when updating an existing install
        existing_app: dict[str, Any] = {}
        appinfo_path = _resolve_ci_rel(target_dir, GPIPE_APPINFO_REL)
        if appinfo_path.is_file() and not appinfo_path.is_symlink():
            try:
                prev = json.loads(read_gpipe_file(appinfo_path).decode("utf-8", errors="replace"))
                if isinstance(prev, dict) and isinstance(prev.get("app"), dict):
                    existing_app = prev["app"]
            except Exception:
                pass

        appinfo = {
            "app": {
                "app_name": existing_app.get("app_name", ""),
                "auto_update_limit": existing_app.get("auto_update_limit", 0),
                "branch": remote.branch_id,
                "build_id": remote.build_id,
                "build_name": remote.build_name,
                "create_time": remote.create_time,
                "emulator": existing_app.get(
                    "emulator", {"checksum_string": "", "update_time": 0}
                ),
                "id": remote.app_id,
                "just_import_from_gplus": existing_app.get("just_import_from_gplus", False),
                "language": existing_app.get("language", remote.language),
                "launch_config": launch_cfg,
                "path": existing_app.get("path", ""),
                "system_type": existing_app.get("system_type", 1),
                "type": existing_app.get("type", 49),
                "units": units_list,
                "update_time": remote.update_time,
            }
        }
        _ensure_safe_dir_under(target_dir, appinfo_path.parent)
        write_gpipe_file(
            appinfo_path,
            (json.dumps(appinfo, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8"),
            encrypt=self.encrypt_gpipe_meta,
            root_dir=target_dir,
        )


# ==============================================================================
# Structured Progress Markers & Persistent State JSON (NAS / Cockpit Integration)
# ==============================================================================

GARENA_STATE_FILENAME = "garena_state.json"
GARENA_PROGRESS_MARKER = "[GARENA_PROGRESS]"

_PHASE_TO_STAGE = {
    "api": "checking",
    "index": "checking",
    "scan": "checking",
    "verify": "verifying",
    "metadata": "preparing",
    "download": "downloading",
    "cleanup": "cleaning",
    "finalize": "finalizing",
    "done": "done",
    "error": "failed",
    "cancelled": "cancelled",
}


def format_progress_marker(snap: ProgressSnapshot) -> str:
    """Serialize a `ProgressSnapshot` into a single-line structured stdout marker."""
    stage = _PHASE_TO_STAGE.get(snap.phase, snap.phase or "working")
    pct: float | None = None
    if snap.bytes_total > 0:
        pct = round(max(0.0, min(100.0, (snap.bytes_done / snap.bytes_total) * 100.0)), 1)
    elif snap.files_total > 0 and snap.phase in ("scan", "verify", "download"):
        pct = round(max(0.0, min(100.0, (snap.files_done / snap.files_total) * 100.0)), 1)
    elif snap.phase == "done":
        pct = 100.0
    payload: dict[str, Any] = {
        "phase": "garena",
        "gpipe_phase": snap.phase,
        "stage": stage,
        "percent": pct,
        "bytes_done": snap.bytes_done if snap.bytes_total > 0 else None,
        "bytes_total": snap.bytes_total if snap.bytes_total > 0 else None,
        "items_done": snap.files_done if snap.files_total > 0 else None,
        "items_total": snap.files_total if snap.files_total > 0 else None,
        "speed_bps": int(snap.speed_bps) if snap.speed_bps > 0 else None,
        "eta_sec": int(round(snap.eta_sec)) if snap.eta_sec is not None else None,
        "current_file": snap.current_file or "",
        "message": snap.message or "",
    }
    return f"{GARENA_PROGRESS_MARKER} {json.dumps(payload, separators=(',', ':'))}"


def build_state_dict(
    plan: DiffPlan,
    *,
    subdir: str = "",
    post_sync: bool = False,
    deep_verified: bool | None = None,
    detected_installs: list[dict[str, Any]] | None = None,
    action: str = "check",
) -> dict[str, Any]:
    """Build a JSON-serializable state snapshot from a `DiffPlan` (or post-sync result)."""
    remote = plan.remote
    local = plan.local
    total_files = len(plan.depot_entries)
    total_bytes = plan.total_build_bytes
    checked_at_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    is_deep = plan.deep_verified if deep_verified is None else bool(deep_verified)

    if post_sync:
        installed = True
        local_build_id: int | None = remote.build_id
        local_build_name = remote.build_name
        status_label = "UP TO DATE"
        missing_count = 0
        modified_count = 0
        unchanged_count = total_files
        obsolete_count = 0
        download_bytes = 0
        needs_action = False
        has_mojitodata = local.has_mojitodata or _resolve_ci_segment(
            plan.target_dir, "mojitodata", require_dir=True
        ).is_dir()
    else:
        installed = bool(local.is_installed or plan.unchanged_files)
        local_build_id = local.local_build_id
        local_build_name = local.local_build_name
        status_label = plan.status_label
        missing_count = len(plan.missing_files)
        modified_count = len(plan.modified_files)
        unchanged_count = len(plan.unchanged_files)
        obsolete_count = len(plan.obsolete_files)
        download_bytes = plan.download_bytes
        needs_action = plan.needs_action
        has_mojitodata = local.has_mojitodata

    state: dict[str, Any] = {
        "subdir": subdir,
        "app_id": remote.app_id,
        "branch_id": remote.branch_id,
        "country": remote.country,
        "app_name": DEFAULT_APP_NAME,
        "installed": installed,
        "local_build_id": local_build_id,
        "local_build_name": local_build_name,
        "has_mojitodata": has_mojitodata,
        "remote_build_id": remote.build_id,
        "remote_build_name": remote.build_name,
        "status_label": status_label,
        "needs_action": needs_action,
        "missing_count": missing_count,
        "modified_count": modified_count,
        "unchanged_count": unchanged_count,
        "obsolete_count": obsolete_count,
        "download_bytes": download_bytes,
        "total_build_bytes": total_bytes,
        "total_files": total_files,
        "deep_verified": is_deep,
        "last_action": action,
        "checked_at_iso": checked_at_iso,
    }
    if detected_installs is not None:
        state["detected_installs"] = detected_installs
    return state


def read_state_file(path: Path) -> dict[str, Any] | None:
    """Safely load a persisted `garena_state.json` file if it exists and is valid JSON."""
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_state_file(path: Path, state: dict[str, Any]) -> None:
    """Atomically persist `garena_state.json` (preserving previous `detected_installs` if omitted)."""
    merged = dict(state)
    if "detected_installs" not in merged:
        prev = read_state_file(path)
        if prev and isinstance(prev.get("detected_installs"), list):
            merged["detected_installs"] = prev["detected_installs"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise GPipeError(f"Refusing to write symlinked state file: {path}")
    raw = (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o644)
    try:
        view = memoryview(raw)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError("short write saving garena state file")
            view = view[n:]
        os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        pass
    os.replace(tmp, path)
