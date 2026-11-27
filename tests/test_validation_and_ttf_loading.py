from __future__ import annotations

import io
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import asset_validation as validation
import unity_font_replacer_core as core


def _serialized_prefix() -> bytes:
    # v17 serialized-file header plus the metadata fields the validator reads.
    return (
        struct.pack(">4I", 80, 128, 17, 100)
        + b"\0" * 4
        + b"2021.3.0f1\0"
        + struct.pack("<iBii", 0, 0, 0, 1)
    ).ljust(128, b"\0")


def _fixture_bundle(
    version: int, *, info_at_end: bool = False, align_payload: bool = False
) -> bytes:
    first = _serialized_prefix()
    compressed = validation.CompressionHelper.compress_lz4(first)
    resource = b"resource payload"
    offsets = (32, 0)
    records = b""
    for index, (size, payload, flags) in enumerate(
        (
            (len(first), compressed, 2),
            (len(resource), resource, 0),
        )
    ):
        records += struct.pack(">IIH", size, len(payload), flags)
        if version >= 9:
            records += struct.pack(">Q", offsets[index])
    directory = (
        struct.pack(">qqI", 0, len(first), 4)
        + b"CAB-test\0"
        + struct.pack(">qqI", len(first), len(resource), 0)
        + b"test.resource\0"
    )
    info = (
        b"\0" * 16 + struct.pack(">i", 2) + records + struct.pack(">i", 2) + directory
    )
    if version >= 9:
        payload = resource.ljust(offsets[0], b"\0") + compressed
    else:
        payload = compressed + resource
    header = b"UnityFS\0" + struct.pack(">I", version) + b"5.x.x\0" + b"2021.3.0f1\0"
    flags = 0x40 | (0x80 if info_at_end else 0) | (0x200 if align_payload else 0)
    after_header = validation._align_value(len(header) + 20)
    payload_start = after_header if info_at_end else after_header + len(info)
    pad = b"\0" * (-payload_start % 16) if align_payload else b""
    total_size = after_header + len(payload) + len(info) + len(pad)
    header += struct.pack(">QIII", total_size, len(info), len(info), flags)
    header = header.ljust(validation._align_value(len(header)), b"\0")
    return header + (pad + payload + info if info_at_end else info + pad + payload)


class BundleValidationTests(unittest.TestCase):
    def test_v8_and_v9_read_offsets_and_only_decompress_data_block_once(self):
        flag = validation.CompressionFlags.LZ4
        decode = validation.CompressionHelper.DECOMPRESSION_MAP[flag]
        for version in (8, 9):
            for info_at_end in (False, True):
                with (
                    self.subTest(version=version, info_at_end=info_at_end),
                    tempfile.TemporaryDirectory() as temp,
                ):
                    path = Path(temp) / "test.bundle"
                    path.write_bytes(
                        _fixture_bundle(
                            version, info_at_end=info_at_end, align_payload=version >= 9
                        )
                    )
                    tracked_decode = Mock(wraps=decode)
                    with patch.dict(
                        validation.CompressionHelper.DECOMPRESSION_MAP,
                        {flag: tracked_decode},
                    ):
                        self.assertEqual(
                            validation._structural_validate_unityfs_bundle(str(path)),
                            (True, None),
                        )
                    self.assertEqual(tracked_decode.call_count, 1)
                    structure, reason = validation._read_unityfs_structure(str(path))
                    self.assertIsNone(reason)
                    self.assertEqual(
                        structure["blocks"][0]["compressed_offset"],
                        32 if version == 9 else 0,
                    )

    def test_structural_validation_requires_all_named_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.bundle"
            path.write_bytes(_fixture_bundle(9))
            valid, reason = validation._structural_validate_unityfs_bundle(
                str(path), inner_names=["CAB-test", "missing.assets"]
            )
            self.assertFalse(valid)
            self.assertIn("missing.assets", reason)

    def test_decompression_cache_has_byte_limit_and_does_not_retain_large_block(self):
        flag = validation.CompressionFlags.LZ4
        stored = b"abcdxyz"
        blocks = [
            dict(
                compressed_offset=0,
                compressed_size=4,
                uncompressed_offset=0,
                uncompressed_size=4,
                flags=int(flag),
            ),
            dict(
                compressed_offset=4,
                compressed_size=3,
                uncompressed_offset=4,
                uncompressed_size=3,
                flags=int(flag),
            ),
        ]
        decode = Mock(side_effect=lambda data, _size: data)
        reader = validation._UnityFSRangeReader(
            io.BytesIO(stored), dict(data_start=0, blocks=blocks)
        )
        with (
            patch.object(validation, "_BLOCK_CACHE_MAX_BYTES", 3),
            patch.dict(validation.CompressionHelper.DECOMPRESSION_MAP, {flag: decode}),
        ):
            self.assertEqual(reader.read(0, 2), b"ab")
            self.assertEqual(reader.read(4, 2), b"xy")
            self.assertEqual(reader.read(0, 1), b"a")
            self.assertEqual(reader.read(5, 2), b"yz")
        self.assertEqual(decode.call_count, 3)
        self.assertEqual(reader.cache_bytes, 3)


class TtfLoadingTests(unittest.TestCase):
    def test_explicit_relative_ttf_wins_and_ttf_only_does_not_load_sdf(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assets = root / "app" / "KR_ASSETS"
            assets.mkdir(parents=True)
            built_in = assets / "Same.ttf"
            built_in.write_bytes(b"bundled")
            (assets / "Same.json").write_bytes(b"not a JSON file")
            (assets / "Same Atlas.png").write_bytes(b"not a PNG")
            user_dir = root / "user"
            user_dir.mkdir()
            user_font = user_dir / "Same.ttf"
            user_font.write_bytes(b"user")
            previous = os.getcwd()
            try:
                os.chdir(user_dir)
                with (
                    patch.object(
                        core, "get_script_dir", return_value=str(assets.parent)
                    ),
                    patch.object(
                        core,
                        "_load_font_assets_cached",
                        side_effect=AssertionError("SDF loader called"),
                    ),
                    patch.object(
                        core.Image,
                        "open",
                        side_effect=AssertionError("SDF atlas opened"),
                    ),
                ):
                    self.assertEqual(core.load_ttf_font_bytes("Same"), b"bundled")
                    self.assertEqual(core.load_ttf_font_bytes("Same.ttf"), b"user")
                    self.assertEqual(core.load_ttf_font_bytes("./Same.ttf"), b"user")
                    self.assertEqual(core.load_ttf_font_bytes(str(user_font)), b"user")
                    user_font.write_bytes(b"changed")
                    self.assertEqual(core.load_ttf_font_bytes("./Same.ttf"), b"changed")
            finally:
                os.chdir(previous)
