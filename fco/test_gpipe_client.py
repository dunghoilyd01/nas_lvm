#!/usr/bin/env python3
"""Unit and end-to-end mock-server tests for fco/gpipe_client.py and fco/fco_gpipe_tui.py."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
from pathlib import Path
import socketserver
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock as unittest_mock

FCO_DIR = Path(__file__).resolve().parent
if str(FCO_DIR) not in sys.path:
    sys.path.insert(0, str(FCO_DIR))

import fco_gpipe_tui as tui
import gpipe_client as gp


# ==============================================================================
# Test Helpers: Minimal Bencode Encoder & LZ4 Raw Block Compressor (Literals + Match)
# ==============================================================================


def _bencode(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode("ascii")
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode("ascii") + obj
    if isinstance(obj, str):
        b = obj.encode("utf-8")
        return f"{len(b)}:".encode("ascii") + b
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(
            ((k.encode("utf-8") if isinstance(k, str) else k, v) for k, v in obj.items()),
            key=lambda kv: kv[0],
        )
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def _lz4_compress_rle_or_literals(data: bytes) -> bytes:
    """Valid LZ4 raw block encoder (compresses repeated runs so comp_len < raw_len)."""
    if not data:
        return b""
    # Simple RLE-aware encoder for tests: if >= 16 identical bytes repeat, emit a match!
    out = bytearray()
    n = len(data)
    i = 0
    lit_start = 0

    def _emit_seq(lit: bytes, match_off: int, match_len: int) -> None:
        ll = len(lit)
        ml = match_len - 4 if match_len > 0 else 0
        tok = (min(15, ll) << 4) | (min(15, ml) if match_len > 0 else 0)
        out.append(tok)
        if ll >= 15:
            rem = ll - 15
            while rem >= 255:
                out.append(255)
                rem -= 255
            out.append(rem)
        out.extend(lit)
        if match_len > 0:
            out.append(match_off & 0xFF)
            out.append((match_off >> 8) & 0xFF)
            if ml >= 15:
                rem = ml - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)

    while i < n:
        # Check for repeated byte run of length >= 8 (leave last 5 bytes as literals per LZ4 spec)
        if i > 0 and i + 8 <= n - 5 and data[i] == data[i - 1]:
            run = 0
            b = data[i]
            limit = n - 5
            while i + run < limit and data[i + run] == b:
                run += 1
            if run >= 8:
                _emit_seq(data[lit_start:i], 1, run)
                i += run
                lit_start = i
                continue
        i += 1
    _emit_seq(data[lit_start:n], 0, 0)
    return bytes(out)


def _build_mock_torrent(
    files: list[tuple[list[str], bytes]],
    *,
    piece_length: int = 16384,
    compress_pieces: bool = True,
) -> tuple[str, bytes, dict[int, bytes]]:
    """Build a GPipe-formatted bencoded metadata blob and piece map."""
    stream = bytearray()
    file_entries = []
    for path_parts, content in files:
        file_entries.append({
            b"hash": b"\x01\x02\x03\x04",
            b"length": len(content),
            b"mtime": 1796900000,
            b"path": [p.encode("utf-8") for p in path_parts],
        })
        stream.extend(content)

    pieces_map: dict[int, bytes] = {}
    piecesl = bytearray()
    pieces_hash = bytearray()
    piecesc_hash = bytearray()
    total = len(stream)
    num_pieces = max(1, (total + piece_length - 1) // piece_length)
    for idx in range(num_pieces):
        raw_p = bytes(stream[idx * piece_length : (idx + 1) * piece_length])
        if compress_pieces:
            comp = _lz4_compress_rle_or_literals(raw_p)
            if len(comp) >= len(raw_p):
                # Match live Garena CDN: uncompressed pieces store piecesl[idx] == 0
                pieces_map[idx] = raw_p
                piecesl.extend(struct.pack("<I", 0))
            else:
                pieces_map[idx] = comp
                piecesl.extend(struct.pack("<I", len(comp)))
        else:
            pieces_map[idx] = raw_p
            piecesl.extend(struct.pack("<I", 0))
        pieces_hash.extend(b"\xaa\xbb\xcc\xdd")
        piecesc_hash.extend(b"\x11\x22\x33\x44")

    meta_raw = _bencode({
        b"files": file_entries,
        b"name": b"",
        b"piece length": piece_length,
        b"pieces": bytes(pieces_hash),
        b"piecesc": bytes(piecesc_hash),
        b"piecesl": bytes(piecesl),
    })
    info_hash = hashlib.sha1(meta_raw).hexdigest().lower()
    return info_hash, meta_raw, pieces_map


class _MockGPipeServer:
    """In-process threaded HTTP server simulating both game.garena.com/api and GPipe CDN."""

    def __init__(self) -> None:
        self.api_payload: dict = {}
        self.torrents: dict[str, tuple[bytes, dict[int, bytes]]] = {}
        self.piece_requests: list[tuple[str, int]] = []
        self._lock = threading.Lock()
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def register_build(
        self,
        *,
        build_id: int,
        build_name: str,
        game_files: dict[str, bytes],
        zip_hash_overrides: dict[str, str] | None = None,
        depot_id: int = 70,
        piece_length: int = 16384,
        exclusions: tuple[str, ...] = ("*.log", "_cache/*", "mojitodata/*"),
    ) -> dict[str, str]:
        # Deduplicate objects by SHA-1 just like real Garena object_torrent_hash
        depot_lines: list[str] = []
        objects_by_sha: dict[str, bytes] = {}
        total_size = 0
        sha_map: dict[str, str] = {}
        zip_overrides = zip_hash_overrides or {}

        for rel_path, content in sorted(game_files.items()):
            sha1 = hashlib.sha1(content).hexdigest().upper()
            sha_map[rel_path] = sha1
            win_path = rel_path.replace("/", "\\")
            if rel_path in zip_overrides:
                # Mirror Garena ZIP archives (e.g. skin.zip): col 0 = logical zip hash, col 5 = raw file SHA-1
                depot_lines.append(f"{zip_overrides[rel_path]},{win_path},{win_path},{len(content)},,{sha1}")
            else:
                depot_lines.append(f"{sha1},{win_path},{win_path},{len(content)},")
            total_size += len(content)
            if len(content) > 0 and sha1 not in objects_by_sha:
                objects_by_sha[sha1] = content

        depot_txt = ("\r\n".join(depot_lines) + "\r\n").encode("utf-16le")
        depot_hash = hashlib.sha1(depot_txt).hexdigest().upper()

        idx_ih, idx_meta, idx_pieces = _build_mock_torrent(
            [([f"depot_{depot_id}.{depot_hash}.txt"], depot_txt)],
            piece_length=piece_length,
        )
        obj_file_list = [([sha[:2], sha], data) for sha, data in sorted(objects_by_sha.items())]
        obj_ih, obj_meta, obj_pieces = _build_mock_torrent(
            obj_file_list,
            piece_length=piece_length,
        )

        with self._lock:
            self.torrents[idx_ih] = (idx_meta, idx_pieces)
            self.torrents[obj_ih] = (obj_meta, obj_pieces)
            self.api_payload = {
                "result": "success",
                "reply": {
                    "app_versions": [
                        {
                            "app_id": 32837,
                            "app_status": 1,
                            "patch_torrent_hash": "",
                            "package_torrent_hash": "",
                            "file_server_list": [
                                "127.0.0.1:16800",
                                f"http://127.0.0.1:{self.port}/c0=@4",
                            ],
                            "latest_build": {
                                "build_id": build_id,
                                "build_name": build_name,
                                "description": build_name,
                                "create_time": 1796901407,
                                "update_time": 1797201676,
                                "index_torrent_hash": idx_ih,
                                "object_torrent_hash": obj_ih,
                                "depot_index_hashes": [
                                    {
                                        "depot_id": depot_id,
                                        "index_hash": depot_hash,
                                        "unit_id": 122,
                                        "priority": 1,
                                        "size": total_size,
                                        "depot_config": json.dumps({
                                            "file_exclusion": list(exclusions),
                                            "file_properties": [],
                                        }),
                                    }
                                ],
                                "launch_configs": [
                                    {
                                        "unit_id": 122,
                                        "clean_old_files": True,
                                        "executable": "launch_fco.exe",
                                    }
                                ],
                            },
                        }
                    ]
                },
            }
        return sha_map

    def __enter__(self) -> _MockGPipeServer:
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/api/app_version_ex_get":
                    with parent._lock:
                        body = json.dumps(parent.api_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_GET(self):
                # /c0=/info_hash=<ih>/metadata=1
                # /c0=/info_hash=<ih>/piece=<idx>/length=<len>
                parts = self.path.strip("/").split("/")
                if len(parts) >= 3 and parts[0] == "c0=" and parts[1].startswith("info_hash="):
                    ih = parts[1].split("=", 1)[1].lower()
                    with parent._lock:
                        entry = parent.torrents.get(ih)
                    if entry is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    meta_raw, pieces_map = entry
                    if parts[2] == "metadata=1":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(meta_raw)))
                        self.end_headers()
                        self.wfile.write(meta_raw)
                        return
                    if len(parts) >= 4 and parts[2].startswith("piece="):
                        pidx = int(parts[2].split("=", 1)[1])
                        req_len = int(parts[3].split("=", 1)[1]) if parts[3].startswith("length=") else -1
                        pdata = pieces_map.get(pidx)
                        if pdata is not None and req_len == len(pdata):
                            with parent._lock:
                                parent.piece_requests.append((ih, pidx))
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(pdata)))
                            self.end_headers()
                            self.wfile.write(pdata)
                            return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = _ThreadedServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()


# ==============================================================================
# Unit Tests: Core Codecs & Parsers
# ==============================================================================


class TestGPipeCodecs(unittest.TestCase):
    def test_bdecode_nested_and_errors(self) -> None:
        sample = {b"piece length": 131072, b"files": [{b"length": 42, b"path": [b"a", b"b"]}]}
        decoded = gp.bdecode(_bencode(sample))
        self.assertEqual(decoded, sample)
        with self.assertRaises(gp.GPipeError):
            gp.bdecode(b"")
        with self.assertRaises(gp.GPipeError):
            gp.bdecode(b"d3:key")

    def test_lz4_native_and_pure_python_match(self) -> None:
        raw = (b"A" * 5000) + b"hello-gpipe-1234567890" + (b"Z" * 10000) + b"tail!"
        comp = _lz4_compress_rle_or_literals(raw)
        self.assertLess(len(comp), len(raw))
        self.assertEqual(gp.lz4_decompress_pure(comp, expected_size=len(raw)), raw)
        self.assertEqual(gp.decompress_lz4_piece(comp, len(raw)), raw)
        # Uncompressed passthrough when len == expected
        incomp = os.urandom(256)
        self.assertEqual(gp.decompress_lz4_piece(incomp, 256), incomp)

    def test_gpipe_encrypt_qq_tea_roundtrip_and_plaintext_fallback(self) -> None:
        for payload in (b"", b"a", b'{"app":{"build_id":6156}}', b"X" * 1025):
            enc = gp.gpipe_encrypt_bytes(payload)
            magic, plen = struct.unpack_from("<II", enc, 0)
            self.assertEqual(magic, gp.GPIPE_ENCRYPT_MAGIC)
            self.assertEqual(plen, len(payload))
            self.assertEqual(gp.gpipe_decrypt_bytes(enc), payload)

        # Plaintext without magic passes through untouched (matches cryptutil.dll ReadEncryptedFile)
        plain = b'{"app":{"build_id":6156}}'
        self.assertEqual(gp.gpipe_decrypt_bytes(plain), plain)

        # Corrupted ciphertext raises GPipeError
        bad = bytearray(gp.gpipe_encrypt_bytes(b"hello world"))
        bad[-1] ^= 0xFF
        with self.assertRaises(gp.GPipeError):
            gp.gpipe_decrypt_bytes(bytes(bad))

    def test_path_sanitization_and_exclusions(self) -> None:
        self.assertEqual(gp.sanitize_manifest_rel_path(r"data\audio\test.big"), "data/audio/test.big")
        for unsafe in ("", "../evil.dll", r"..\evil.dll", "/etc/passwd", r"C:\Windows\a.dll"):
            with self.assertRaises(gp.GPipeError):
                gp.sanitize_manifest_rel_path(unsafe)

        excl = ("*.log", "_cache/*", "mojitodata/*")
        self.assertTrue(gp.is_excluded_path("debug.log", excl))
        self.assertTrue(gp.is_excluded_path("sub/run.LOG", excl))
        self.assertTrue(gp.is_excluded_path("_cache/a.bin", excl))
        self.assertTrue(gp.is_excluded_path(".gpipe/appinfo.gpipe", excl))
        self.assertFalse(gp.is_excluded_path("data/data_default.big", excl))

    def test_file_server_list_parsing(self) -> None:
        cdns, p2p = gp.parse_file_server_list([
            "137.59.117.116:16800",
            "http://fo4vn.cdn.gpipe.garenanow.com/c0=@10",
            "http://fo4vn.cdn.gpipe.garenanow.com/c0=@10",
        ])
        self.assertEqual(len(cdns), 1)
        self.assertEqual(cdns[0].base_url, "http://fo4vn.cdn.gpipe.garenanow.com/c0=")
        self.assertEqual(cdns[0].concurrency, 10)
        self.assertEqual(p2p, ("137.59.117.116:16800",))


# ==============================================================================
# End-to-End Mock Server Tests (Install, Check, Incremental Update, Mojitodata, Cancel)
# ==============================================================================


class TestGPipeEndToEnd(unittest.TestCase):
    def test_full_install_check_and_incremental_update(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "fco_32837"
            build1_files = {
                "data/big_asset.big": (b"BIG1" * 12000) + os.urandom(20000),   # spans both LZ4 & piecesl==0 raw pieces
                "launcher/resources/skin.zip": b"PK\x03\x04" + os.urandom(25000),  # col 0 zip hash != col 5 raw SHA-1
                "launcher/config.json": b'{"ver":"1.0"}\n',
                "launcher_update.bat": b"@echo off\necho v1\n",
                "alias_a.bin": b"IDENTICAL_CONTENT_SHARED_SHA1" * 20,
                "alias_b.bin": b"IDENTICAL_CONTENT_SHARED_SHA1" * 20,         # duplicate SHA-1
                "empty_marker.dat": b"",                                      # 0-byte file
                "old_obsolete.dll": b"remove-me-in-v2",
            }
            zip_ov = {"launcher/resources/skin.zip": "6A06663878EE221F01A96E006E3A33E0D8D16829"}
            srv.register_build(
                build_id=6156,
                build_name="FCOVN Test 1",
                game_files=build1_files,
                zip_hash_overrides=zip_ov,
            )

            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=4)

            # 1. Pre-install check -> NOT INSTALLED
            plan0, _ = client.build_diff_plan(target)
            self.assertEqual(plan0.status_label, "NOT INSTALLED")
            self.assertEqual(len(plan0.missing_files), len(build1_files))
            self.assertTrue(plan0.needs_action)

            # 2. Quick 1-file smoke test does NOT mark build installed
            changed_part, _ = client.sync_game(target, only_paths={"launcher_update.bat"})
            self.assertTrue(changed_part)
            self.assertEqual((target / "launcher_update.bat").read_bytes(), build1_files["launcher_update.bat"])
            self.assertFalse((target / gp.GPIPE_APPINFO_REL).exists())

            # 3. Full install
            changed, _ = client.sync_game(target)
            self.assertTrue(changed)
            for rel, expected in build1_files.items():
                self.assertEqual((target / rel).read_bytes(), expected, rel)
            self.assertTrue((target / gp.GPIPE_APPINFO_REL).is_file())
            self.assertTrue((target / gp.GPIPE_MANIFEST_REL).is_file())

            # Add an excluded log file that must survive clean_old_files
            (target / "debug.log").write_text("keep me", encoding="utf-8")

            # 4. Re-check -> UP TO DATE (both fast and deep SHA-1)
            plan1, _ = client.build_diff_plan(target, deep_verify=True)
            self.assertEqual(plan1.status_label, "UP TO DATE")
            self.assertFalse(plan1.needs_action)
            changed_again, _ = client.sync_game(target)
            self.assertFalse(changed_again)

            # 5. Server publishes Build 6157: modify launcher_update.bat, add new_patch.bin, delete old_obsolete.dll
            build2_files = dict(build1_files)
            del build2_files["old_obsolete.dll"]
            build2_files["launcher_update.bat"] = b"@echo off\necho v2_updated!\n"
            build2_files["data/new_patch.bin"] = b"NEW_DLC_" * 4000
            srv.register_build(
                build_id=6157,
                build_name="FCOVN Test 2",
                game_files=build2_files,
                zip_hash_overrides=zip_ov,
            )

            plan2, _ = client.build_diff_plan(target)
            self.assertEqual(plan2.status_label, "UPDATE AVAILABLE")
            self.assertEqual([f.rel_path for f in plan2.modified_files], ["launcher_update.bat"])
            self.assertEqual([f.rel_path for f in plan2.missing_files], ["data/new_patch.bin"])
            self.assertEqual(plan2.obsolete_files, ["old_obsolete.dll"])
            # Unchanged files (including big_asset.big!) must NOT be re-downloaded
            self.assertEqual(len(plan2.unchanged_files), len(build1_files) - 2)

            srv.piece_requests.clear()
            changed_upd, _ = client.sync_game(target)
            self.assertTrue(changed_upd)
            self.assertEqual((target / "launcher_update.bat").read_bytes(), build2_files["launcher_update.bat"])
            self.assertEqual((target / "data/new_patch.bin").read_bytes(), build2_files["data/new_patch.bin"])
            self.assertFalse((target / "old_obsolete.dll").exists())
            self.assertTrue((target / "debug.log").exists())  # excluded log preserved!

            # Confirm updated .gpipe/appinfo.gpipe records build 6157
            local_after = client.inspect_local_install(target)
            self.assertEqual(local_after.local_build_id, 6157)
            self.assertEqual(local_after.local_build_name, "FCOVN Test 2")

    def test_mojitodata_windows_ntfs_symlink_preserved(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "fco_win"
            mojito = target / "mojitodata"
            (mojito / "data").mkdir(parents=True)
            (mojito / "data" / "test.big").write_bytes(b"OLD_CONTENT")
            # Simulate Windows `mklink /D E:\32837\data E:\32837\mojitodata\data` as seen on Linux ntfs3
            os.symlink(r"E:\32837\mojitodata\data", target / "data")
            os.symlink(r"E:\32837\mojitodata\fczf.exe", target / "fczf.exe")
            (mojito / "fczf.exe").write_bytes(b"OLD_EXE")

            srv.register_build(
                build_id=6158,
                build_name="FCOVN Mojito",
                game_files={
                    "data/test.big": b"NEW_DATA_CONTENT" * 500,
                    "fczf.exe": b"NEW_EXE_BINARY" * 200,
                },
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)
            changed, _ = client.sync_game(target)
            self.assertTrue(changed)

            # Windows NTFS symlinks MUST stay untouched!
            self.assertTrue((target / "data").is_symlink())
            self.assertEqual(os.readlink(target / "data"), r"E:\32837\mojitodata\data")
            self.assertTrue((target / "fczf.exe").is_symlink())
            self.assertEqual(os.readlink(target / "fczf.exe"), r"E:\32837\mojitodata\fczf.exe")

            # Actual file updates landed cleanly inside mojitodata/!
            self.assertEqual((mojito / "data" / "test.big").read_bytes(), b"NEW_DATA_CONTENT" * 500)
            self.assertEqual((mojito / "fczf.exe").read_bytes(), b"NEW_EXE_BINARY" * 200)

    def test_mojitodata_without_symlinks_ntfs3g_placeholder_layout(self) -> None:
        """Simulate fuseblk/ntfs-3g layout where files live in mojitodata/ and top-level has non-symlink placeholders (e.g. data?)."""
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "32837"
            mojito = target / "mojitodata"
            (mojito / "data").mkdir(parents=True)
            (target / "data?").mkdir()  # non-symlink placeholder like fuseblk/ntfs-3g
            (target / "fczf.exe?").write_bytes(b"")
            (target / "launcher").mkdir()

            big_bytes = b"BIG_EXISTING" * 500
            exe_bytes = b"EXE_EXISTING" * 200
            launcher_bytes = b"LAUNCHER_TOP" * 50
            (mojito / "data" / "a.big").write_bytes(big_bytes)
            (mojito / "fczf.exe").write_bytes(exe_bytes)
            (target / "launcher" / "fco.exe").write_bytes(launcher_bytes)

            srv.register_build(
                build_id=6156,
                build_name="FCOVN Mojito NTFS3G",
                game_files={
                    "data/a.big": big_bytes,
                    "fczf.exe": exe_bytes,
                    "launcher/fco.exe": launcher_bytes,
                },
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)

            # Check must find all 3 files (2 in mojitodata/, 1 at top-level) with 0 missing and 0 modified!
            plan, _ = client.build_diff_plan(target, deep_verify=True)
            self.assertEqual(len(plan.missing_files), 0)
            self.assertEqual(len(plan.modified_files), 0)
            self.assertEqual(len(plan.unchanged_files), 3)
            self.assertEqual(plan.download_bytes, 0)

            # Sync writes Windows-exact .gpipe/index/.index + .manifest + appinfo.gpipe
            client.sync_game(target)
            dot_idx = gp.read_gpipe_file(target / ".gpipe" / "index" / ".index").decode("utf-16le")
            self.assertIn("70.", dot_idx)
            mf_txt = gp.read_gpipe_file(target / gp.GPIPE_MANIFEST_REL).decode("utf-16le")
            self.assertIn("depot_70.", mf_txt)
            # Re-check now UP TO DATE
            plan2, _ = client.build_diff_plan(target)
            self.assertEqual(plan2.status_label, "UP TO DATE")
            self.assertFalse(plan2.needs_action)

    def test_cancel_event_aborts_cleanly(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "cancel_dir"
            srv.register_build(
                build_id=6159,
                build_name="Cancel Test",
                game_files={"a.bin": b"A" * 40000},
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)
            ev = threading.Event()
            ev.set()
            with self.assertRaises(gp.GPipeCancelled):
                client.sync_game(target, cancel_event=ev)

    def test_symlink_escape_rejected_on_write_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            victim = outside / "secret.txt"
            victim.write_text("KEEP_ME", encoding="utf-8")

            target = root / "game"
            target.mkdir()

            # 1) Direct symlink file inside target_dir pointing outside
            bad_file = target / "evil.bin"
            os.symlink(victim, bad_file)
            with self.assertRaises(gp.GPipeError):
                gp._ensure_safe_target_file(target, bad_file, action="overwrite")

            # 2) Symlinked subdirectory escaping target_dir
            os.symlink(outside, target / "escaped_dir")
            escaped_child = target / "escaped_dir" / "secret.txt"
            with self.assertRaises(gp.GPipeError):
                gp._ensure_safe_target_file(target, escaped_child, action="delete")

            # 3) Normal file inside target_dir passes
            good_dir = target / "data"
            good_dir.mkdir()
            gp._ensure_safe_target_file(target, good_dir / "ok.big", action="overwrite")
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_ME")


# ==============================================================================
# TUI Folder Browser & CLI Mode Tests
# ==============================================================================


class TestFcoGPipeTuiHelpers(unittest.TestCase):
    def test_folder_browser_lists_detected_and_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fco = root / "Garena" / "Games" / "32837"
            (fco / ".gpipe").mkdir(parents=True)
            (fco / "fczf.exe").write_bytes(b"MZ")
            (root / "OtherDir").mkdir()
            (root / ".hidden").mkdir()

            detected = gp.detect_existing_fco_dirs(root, max_depth=3)
            self.assertEqual(detected, [fco])

            entries = tui.list_folder_browser_entries(root, detected_dirs=detected)
            kinds = [e.kind for e in entries]
            self.assertEqual(kinds[0], "detected")
            self.assertIn(".gpipe,FCO", entries[0].badge)
            dir_names = [e.label for e in entries if e.kind == "dir"]
            self.assertEqual(dir_names, ["Garena/", "OtherDir/"])

    def test_validate_new_subfolder_name(self) -> None:
        self.assertEqual(tui.validate_new_subfolder_name(" 32837 "), "32837")
        for bad in ("", "..", ".", "a/b", r"a\b"):
            with self.assertRaises(ValueError):
                tui.validate_new_subfolder_name(bad)

    def test_cli_check_and_sync_exit_codes(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "cli_test"
            srv.register_build(
                build_id=6160,
                build_name="CLI Test",
                game_files={"launcher_update.bat": b"@echo hi\n"},
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)

            # Check before install -> OUTDATED_EXIT_CODE (10)
            args_chk = tui.build_arg_parser().parse_args(["--dir", str(target), "--check"])
            self.assertEqual(tui._run_cli_mode(client, args_chk), tui.OUTDATED_EXIT_CODE)

            # Sync with --changed-exit-code 20 -> 20
            args_sync = tui.build_arg_parser().parse_args(
                ["--dir", str(target), "--sync", "--changed-exit-code", "20"]
            )
            self.assertEqual(tui._run_cli_mode(client, args_sync), 20)

            # Re-check -> 0
            self.assertEqual(tui._run_cli_mode(client, args_chk), 0)

    def test_cli_repair_progress_markers_and_state_file(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            target = Path(td) / "repair_test"
            state_file = Path(td) / "garena_state.json"
            original = b"CLEAN-FCO-DATA-PAYLOAD-1234567890"
            srv.register_build(
                build_id=6161,
                build_name="Repair Test",
                game_files={"data/pack.bin": original},
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)

            # Initial sync
            args_sync = tui.build_arg_parser().parse_args(
                ["--dir", str(target), "--sync", "--state-file", str(state_file), "--subdir", "32837"]
            )
            self.assertEqual(tui._run_cli_mode(client, args_sync), 0)

            # Corrupt file same size (fast check wouldn't catch it without deep SHA-1 verify!)
            corrupted = b"X" * len(original)
            (target / "data" / "pack.bin").write_bytes(corrupted)

            # Run --repair --progress-markers --changed-exit-code 20
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            args_rep = tui.build_arg_parser().parse_args(
                [
                    "--dir",
                    str(target),
                    "--repair",
                    "--progress-markers",
                    "--changed-exit-code",
                    "20",
                    "--state-file",
                    str(state_file),
                    "--subdir",
                    "32837",
                ]
            )
            with redirect_stdout(buf):
                rc = tui._run_cli_mode(client, args_rep)
            self.assertEqual(rc, 20)
            self.assertEqual((target / "data" / "pack.bin").read_bytes(), original)

            out = buf.getvalue()
            self.assertIn("[GARENA_PROGRESS]", out)
            self.assertIn('"stage":"verifying"', out)
            self.assertIn('"stage":"downloading"', out)

            saved = gp.read_state_file(state_file)
            assert saved is not None
            self.assertTrue(saved["installed"])
            self.assertTrue(saved["deep_verified"])
            self.assertEqual(saved["status_label"], "UP TO DATE")
            self.assertEqual(saved["local_build_id"], 6161)
            self.assertEqual(saved["subdir"], "32837")
            self.assertEqual(saved["download_bytes"], 0)

    def test_case_insensitive_ntfs3_paths_mojitodata_gpipe_and_obsolete_cleanup(self) -> None:
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "32837"
            mojito = target / "MojitoData"
            (mojito / "Data").mkdir(parents=True)
            (target / "Assets" / "Extra").mkdir(parents=True)

            big_bytes = b"CASE_DATA_" * 400
            exe_bytes = b"OLD_FCZF_" * 100
            top_bytes = b"TOP_SCRIPT"
            (mojito / "Data" / "asset.big").write_bytes(big_bytes)
            (mojito / "FCZF.exe").write_bytes(exe_bytes)
            (target / "Assets" / "Extra" / "cfg.json").write_bytes(b'{"k":1}')
            (target / "Launcher_Update.BAT").write_bytes(top_bytes)
            os.symlink(r"E:\32837\MojitoData\Data", target / "data")
            os.symlink(r"E:\32837\MojitoData\FCZF.exe", target / "fczf.exe")

            # Also seed Windows-cased .GPipe metadata for build 6161
            depot_lines = [
                f"{hashlib.sha1(big_bytes).hexdigest().upper()},data\\asset.big,data\\asset.big,{len(big_bytes)},",
                f"{hashlib.sha1(exe_bytes).hexdigest().upper()},fczf.exe,fczf.exe,{len(exe_bytes)},",
                f"{hashlib.sha1(b'stale').hexdigest().upper()},Assets\\OldRemoved.DLL,Assets\\OldRemoved.DLL,5,",
                f"{hashlib.sha1(b'dup').hexdigest().upper()},Assets\\CaseSwap.DLL,Assets\\CaseSwap.DLL,3,",
            ]
            depot_txt = ("\r\n".join(depot_lines) + "\r\n").encode("utf-16le")
            depot_hash = hashlib.sha1(depot_txt).hexdigest().upper()
            (target / ".GPipe" / "Index").mkdir(parents=True)
            (target / ".GPipe" / "AppInfo.gpipe").write_text(
                json.dumps({"app": {"build_id": 6161, "build_name": "CaseBuild1"}}),
                encoding="utf-8",
            )
            (target / ".GPipe" / "Index" / f"Depot_70.{depot_hash}.txt").write_bytes(depot_txt)
            # Old removed file exists on disk with lowercase name while index had OldRemoved.DLL,
            # and CaseSwap.DLL exists alongside lowercase caseswap.dll!
            (target / "Assets" / "oldremoved.dll").write_bytes(b"stale")
            (target / "Assets" / "CaseSwap.DLL").write_bytes(b"dup")
            (target / "Assets" / "caseswap.dll").write_bytes(b"dup")

            # detect_existing_fco_dirs and inspect_local_install handle mixed casing
            self.assertEqual(gp.detect_existing_fco_dirs(root, max_depth=2), [target])
            local = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/").inspect_local_install(target)
            self.assertTrue(local.has_mojitodata)
            self.assertTrue(local.has_gpipe_meta)
            self.assertEqual(local.local_build_id, 6161)

            # Build 6162 keeps asset.big unchanged, updates fczf.exe, adds Assets/Extra/new.bin,
            # removes OldRemoved.DLL, and canonicalizes assets/caseswap.dll
            new_exe = b"NEW_FCZF_BIN_" * 100
            srv.register_build(
                build_id=6162,
                build_name="CaseBuild2",
                game_files={
                    "data/asset.big": big_bytes,
                    "fczf.exe": new_exe,
                    "assets/extra/cfg.json": b'{"k":1}',
                    "assets/extra/new.bin": b"NEWPATCH",
                    "launcher_update.bat": top_bytes,
                    "assets/caseswap.dll": b"dup",
                },
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=2)
            plan, _ = client.build_diff_plan(target, deep_verify=True)
            self.assertEqual([f.rel_path for f in plan.modified_files], ["fczf.exe"])
            self.assertEqual([f.rel_path for f in plan.missing_files], ["assets/extra/new.bin"])
            # asset.big, cfg.json, launcher_update.bat, caseswap.dll are all recognized unchanged!
            self.assertEqual(len(plan.unchanged_files), 4)
            self.assertEqual(sorted(plan.obsolete_files), ["Assets/CaseSwap.DLL", "Assets/OldRemoved.DLL"])

            changed, _ = client.sync_game(target)
            self.assertTrue(changed)
            # Updated existing MojitoData/FCZF.exe in-place without creating duplicate lowercase sibling
            self.assertEqual((mojito / "FCZF.exe").read_bytes(), new_exe)
            self.assertFalse((mojito / "fczf.exe").exists())
            # New file under assets/extra/ reused existing Assets/Extra directory casing!
            self.assertEqual((target / "Assets" / "Extra" / "new.bin").read_bytes(), b"NEWPATCH")
            self.assertFalse((target / "assets" / "extra" / "new.bin").exists())
            # Differently cased obsolete file & stale-cased duplicate removed, active caseswap.dll kept!
            self.assertFalse((target / "Assets" / "oldremoved.dll").exists())
            self.assertFalse((target / "Assets" / "CaseSwap.DLL").exists())
            self.assertEqual((target / "Assets" / "caseswap.dll").read_bytes(), b"dup")

    def test_sync_game_zero_byte_entry_rejects_symlink_parent(self) -> None:
        """M-41: 0-byte manifest entries must not write through a symlinked parent dir outside target_dir."""
        with _MockGPipeServer() as srv, tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "game"
            outside = root / "outside"
            target.mkdir()
            outside.mkdir()
            os.symlink(outside, target / "escaped_dir")

            srv.register_build(
                build_id=6170,
                build_name="ZeroByteSymlink",
                game_files={"escaped_dir/empty.txt": b""},
            )
            client = gp.GPipeClient(api_base_url=f"http://127.0.0.1:{srv.port}/api/", max_workers=1)
            with self.assertRaises(gp.GPipeError):
                client.sync_game(target)
            self.assertFalse((outside / "empty.txt").exists())

    def test_gpipe_malformed_responses_and_http_exception_raise_gpipe_error(self) -> None:
        """M-42: malformed API/torrent payloads and http.client.HTTPException wrap into GPipeError."""
        import http.client

        bad_payload = {
            "result": "success",
            "reply": {
                "app_versions": [
                    {
                        "app_id": gp.DEFAULT_APP_ID,
                        "latest_build": {
                            "build_id": "not-an-int",
                            "depot_index_hashes": [{"depot_id": 1, "index_hash": "AA" * 20}],
                        },
                        "file_server_list": ["http://127.0.0.1/c0="],
                    }
                ]
            },
        }
        with self.assertRaises(gp.GPipeError):
            gp.parse_app_version_response(bad_payload)

        # Valid SHA-1 for bencoded dict missing required 'piece length'
        raw_meta = b"d5:filesle7:piecesl0:e"
        ih = hashlib.sha1(raw_meta).hexdigest()
        with self.assertRaises(gp.GPipeError):
            gp.parse_torrent_metadata(ih, raw_meta)

        client = gp.GPipeClient(api_base_url="http://127.0.0.1:1/api/")
        with unittest_mock.patch(
            "urllib.request.urlopen",
            side_effect=http.client.RemoteDisconnected("peer closed"),
        ):
            with self.assertRaises(gp.GPipeError):
                client.fetch_latest_build()


if __name__ == "__main__":
    unittest.main()
