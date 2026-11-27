"""Read-only inventory of Unity bundle entries and serialized object types."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from unitypy_runtime import close_unitypy_env, load_unitypy

# Runtime selection above must run before importing UnityPy directly.
# isort: split
from UnityPy.files.BundleFile import BundleFile
from UnityPy.files.SerializedFile import SerializedFile
from UnityPy.files.WebFile import WebFile


def _inventory(name: str, asset_file: Any) -> dict[str, Any]:
    if isinstance(asset_file, SerializedFile):
        counts = Counter(
            (obj.class_id, obj.type.name) for obj in asset_file.objects.values()
        )
        return {
            "name": name,
            "kind": "serialized",
            "size": asset_file.header.file_size,
            "format_version": asset_file.header.version,
            "unity_version": asset_file.unity_version,
            "type_tree": asset_file._enable_type_tree,
            "object_count": sum(counts.values()),
            "types": [
                {"class_id": class_id, "name": type_name, "count": count}
                for (class_id, type_name), count in sorted(counts.items())
            ],
            "externals": [external.path for external in asset_file.externals],
        }
    if isinstance(asset_file, (BundleFile, WebFile)):
        result = {
            "name": name,
            "kind": "bundle" if isinstance(asset_file, BundleFile) else "web_file",
            "entries": [
                _inventory(entry_name, entry)
                for entry_name, entry in sorted(asset_file.files.items())
            ],
        }
        if isinstance(asset_file, BundleFile):
            result.update(
                signature=asset_file.signature,
                format_version=asset_file.version,
                unity_version=asset_file.version_engine,
            )
        return result
    return {
        "name": name,
        "kind": "raw",
        "size": getattr(asset_file, "Length", None),
    }


def inspect_asset(path: Path) -> dict[str, Any]:
    """Read object-table metadata only; never parse an object or save its file."""
    if not path.is_file():
        raise FileNotFoundError(path)
    env = load_unitypy(path)
    try:
        asset_file = getattr(env, "file", None)
        if not isinstance(asset_file, (BundleFile, SerializedFile, WebFile)):
            raise TypeError(
                "Input is not a supported Unity bundle or serialized asset file"
            )
        return {"path": str(path), "file": _inventory(path.name, asset_file)}
    finally:
        close_unitypy_env(env)


def _text_lines(node: dict[str, Any], lang: str, indent: str = "") -> list[str]:
    ko = lang == "ko"
    label = {
        "serialized": "직렬화 에셋" if ko else "serialized asset",
        "bundle": "번들" if ko else "bundle",
        "web_file": "웹 아카이브" if ko else "web archive",
        "raw": "비직렬화 리소스" if ko else "raw resource",
    }[node["kind"]]
    details = []
    if "signature" in node:
        details.append(node["signature"])
    if "unity_version" in node:
        details += [
            f"Unity {node['unity_version']}",
            f"format v{node['format_version']}",
        ]
    if "entries" in node:
        entries = len(node["entries"])
        details.append(f"항목 {entries}개" if ko else f"{entries} entries")
    if "object_count" in node:
        objects = node["object_count"]
        details += [
            f"오브젝트 {objects}개" if ko else f"{objects} objects",
            f"TypeTree={node['type_tree']}",
        ]
    if node.get("size") is not None:
        details.append(f"{node['size']} B")
    suffix = " | " + ", ".join(details) if details else ""
    lines = [f"{indent}{node['name']} [{label}]{suffix}"]
    for kind in node.get("types", []):
        lines.append(f"{indent}  {kind['name']} ({kind['class_id']}): {kind['count']}")
    for external in node.get("externals", []):
        lines.append(f"{indent}  {'외부 참조' if ko else 'External'}: {external}")
    for entry in node.get("entries", []):
        lines.extend(_text_lines(entry, lang, indent + "  "))
    return lines


def run_diagnostic(argv: Sequence[str], lang: str = "ko") -> int:
    ko = lang == "ko"
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} diag",
        description=(
            "저장 없이 Unity 번들 항목과 에셋 타입을 확인합니다."
            if ko
            else "Inspect Unity bundle entries and asset types without writing files."
        ),
    )
    parser.add_argument(
        "--file",
        "-f",
        type=Path,
        required=True,
        help="Unity 번들 또는 .assets 파일" if ko else "Unity bundle or .assets file",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="JSON 형식으로 출력" if ko else "Print machine-readable JSON",
    )
    args = parser.parse_args(argv)
    try:
        report = inspect_asset(args.file)
    except Exception as error:  # noqa: BLE001 - CLI handles parser-specific errors
        print(f"{'진단 실패' if ko else 'Diagnostic failed'}: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        print("\n".join(_text_lines(report["file"], lang)))
    return 0
