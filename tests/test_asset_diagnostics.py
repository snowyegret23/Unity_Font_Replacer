from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from asset_diagnostics import inspect_asset

ROOT = Path(__file__).resolve().parents[1]


def _assets_fixture() -> bytes:
    metadata = (
        b"2021.3.0f1\0"
        + struct.pack("<i?i", 19, False, 1)
        + struct.pack("<i?h", 128, False, -1)
        + b"\0" * 16
        + struct.pack("<i", 2)
    )
    metadata += b"\0" * (-len(metadata) % 4)
    metadata += struct.pack("<qIIiqIIi", 21, 0, 4, 0, -7, 4, 4, 0)
    # No script references. One external path, only its metadata is read.
    metadata += struct.pack("<ii", 0, 1) + b"\0" + b"\0" * 16
    metadata += struct.pack("<i", 0) + b"archive:/CAB-external/CAB-external\0" + b"\0"
    offset = 20 + len(metadata)
    blob = b"FNT1FNT2"
    return (
        struct.pack(">4I", len(metadata), offset + len(blob), 17, offset)
        + b"\0" * 4
        + metadata
        + blob
    )


def _bundle_fixture(assets: bytes, version: int) -> bytes:
    resource = b"raw!"
    payload = assets + resource
    info = (
        b"\0" * 16
        + struct.pack(">iIIH", 1, len(payload), len(payload), 0)
        + (b"\0" * 8 if version >= 9 else b"")
        + struct.pack(">i", 2)
        + struct.pack(">qqI", 0, len(assets), 4)
        + b"CAB-fixture\0"
        + struct.pack(">qqI", len(assets), len(resource), 0)
        + b"CAB-fixture.resS\0"
    )
    header = b"UnityFS\0" + struct.pack(">I", version) + b"5.x.x\0" + b"2021.3.0f1\0"
    aligned_header = (len(header) + 20 + 15) & ~15
    header += struct.pack(
        ">QIII", aligned_header + len(info) + len(payload), len(info), len(info), 0x40
    )
    return header.ljust(aligned_header, b"\0") + info + payload


class AssetDiagnosticsTests(unittest.TestCase):
    def test_inventory_uses_object_metadata_not_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.assets"
            path.write_bytes(_assets_fixture())
            node = inspect_asset(path)["file"]
            self.assertEqual(node["kind"], "serialized")
            self.assertEqual(node["format_version"], 17)
            self.assertEqual(node["object_count"], 2)
            self.assertFalse(node["type_tree"])
            self.assertEqual(
                node["types"], [{"class_id": 128, "name": "Font", "count": 2}]
            )
            self.assertEqual(node["externals"], ["archive:/CAB-external/CAB-external"])

    def test_cli_json_bundle_is_read_only(self):
        for version in (8, 9):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "fixture.bundle"
                original = _bundle_fixture(_assets_fixture(), version)
                path.write_bytes(original)
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "unity_font_replacer_en.py"),
                        "diag",
                        "--file",
                        str(path),
                        "--json",
                    ],
                    capture_output=True,
                    check=False,
                    text=True,
                    cwd=tmp,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                node = json.loads(result.stdout)["file"]
                self.assertEqual(node["signature"], "UnityFS")
                self.assertEqual(node["format_version"], version)
                self.assertEqual(
                    [item["kind"] for item in node["entries"]], ["serialized", "raw"]
                )
                self.assertEqual(node["entries"][0]["types"][0]["count"], 2)
                self.assertEqual(node["entries"][1]["size"], 4)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_cli_korean_text_and_diagnostic_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.assets"
            path.write_bytes(_assets_fixture())
            cmd = [
                sys.executable,
                str(ROOT / "unity_font_replacer_ko.py"),
                "diag",
                "--file",
                str(path),
            ]
            result = subprocess.run(
                cmd,
                capture_output=True,
                check=False,
                encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
                cwd=tmp,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("직렬화 에셋", result.stdout)
            self.assertIn("Font (128): 2", result.stdout)

            path.write_bytes(b"not a serialized file")
            result = subprocess.run(
                cmd,
                capture_output=True,
                check=False,
                encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
                cwd=tmp,
                timeout=30,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("진단 실패", result.stderr)
            self.assertEqual(result.stdout, "")
