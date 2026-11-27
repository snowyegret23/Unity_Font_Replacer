"""KR: Unity 폰트 교체를 위한 핵심 CLI 및 처리 파이프라인.
이 모듈은 Unity 폰트 에셋의 스캔, 파싱, 교체, 프리뷰 내보내기,
    PS5 swizzle/unswizzle 지원 기능을 포함합니다.
주요 기능:
      - TTF 바이너리 교체: 기존 폰트 파일의 바이너리 데이터를 새 폰트로 대체
      - TMP SDF 폰트 데이터 변환: 구 스키마(old)와 신 스키마(new) 간 양방향 변환
      - 아틀라스 텍스처 교체: SDF 아틀라스 이미지 데이터 교체
      - 머티리얼 패칭: TMP 머티리얼의 셰이더 프로퍼티 패딩/스타일 보정
      - PS5 swizzle/unswizzle: PlayStation 5 텍스처 메모리 레이아웃 처리
      - 프리뷰 내보내기: 교체 전후 미리보기 이미지 출력
TMP 스키마 경계:
      - 구 스키마 (old): Unity <=2018.3.14, m_glyphInfoList 사용, top-origin Y 좌표계
      - 신/하이브리드 스키마: Unity >=2018.4.2, m_GlyphTable 사용, bottom-origin Y 좌표계
        (2018.4.2~2019.1은 legacy 필드도 함께 존재할 수 있음)

EN: Core CLI and processing pipeline for Unity font replacement.
This module includes scanning, parsing, replacement, preview export,
    and PS5 swizzle/unswizzle support for Unity font assets.
Key features:
      - TTF binary replacement: replace binary data of existing font files with new fonts
      - TMP SDF font data conversion: bidirectional conversion between old and new schemas
      - Atlas texture replacement: replace SDF atlas image data
      - Material patching: padding/style correction of TMP material shader properties
      - PS5 swizzle/unswizzle: PlayStation 5 texture memory layout handling
      - Preview export: output before/after preview images
TMP schema boundaries:
      - Old schema: Unity <=2018.3.14, uses m_glyphInfoList, top-origin Y coordinates
      - New/hybrid schema: Unity >=2018.4.2, uses m_GlyphTable, bottom-origin Y coordinates
        (2018.4.2~2019.1 may also retain legacy fields)
"""

from __future__ import annotations

import argparse
import atexit
import gc
import hashlib
import inspect
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback as tb_module
import copy
import errno
import struct
import weakref
from contextvars import ContextVar
from functools import lru_cache, wraps
from typing import Any, Callable, Iterable, Literal, NoReturn, cast

from PIL import Image, ImageOps
from tmp_font_priority import FontPrioritySession, GENERATED_PREFIX, _deref, _fallback_key
from addressables_catalog import (
    find_addressables_catalogs,
    patch_addressables_catalog_bytes,
    validate_local_addressables_bundle_load,
)
from asset_validation import (
    _collect_validation_inner_names,
    _structural_validate_unityfs_bundle,
)
from asset_scanner import (
    find_assets_files as _find_assets_files_impl,
    scan_fonts_from_env as _scan_fonts_from_env_impl,
    scan_fonts_in_asset_file as _scan_fonts_in_asset_file_impl,
)
from ps5_texture import (
    PS5_SWIZZLE_MASK_X as PS5_SWIZZLE_MASK_X,
    PS5_SWIZZLE_MASK_Y as PS5_SWIZZLE_MASK_Y,
    PS5_SWIZZLE_ROTATE,
    _PS5_BC_FORMATS,
    _ps5_decode_bc_to_rgba,
    _ps5_should_swap_rb_for_bc_preview,
    _ps5_swap_rb_image,
    _ps5_unswizzle_bc_best_layout_match,
    _ps5_unswizzle_best_variant,
    _texture_format_bytes_per_element,
    _texture_format_is_bc,
    apply_ps5_swizzle_to_image,
    apply_ps5_unswizzle_to_image,
    compute_ps5_swizzle_masks as compute_ps5_swizzle_masks,
    detect_ps5_swizzle_state as detect_ps5_swizzle_state,
    detect_ps5_swizzle_state_from_image as detect_ps5_swizzle_state_from_image,
    detect_texture_object_ps5_swizzle as detect_texture_object_ps5_swizzle,
    detect_texture_object_ps5_swizzle_detail,
    ps5_swizzle_bytes as ps5_swizzle_bytes,
    ps5_unswizzle_bytes as ps5_unswizzle_bytes,
)
from scan_worker_pool import (
    DEFAULT_MAX_JOBS_PER_WORKER,
    DEFAULT_STALL_SECONDS,
    PersistentScanWorkerPool,
    ScanPoolResult,
    decode_protocol_message,
    write_protocol_message,
)
from tmp_font_schema import (
    _TMP_CREATION_SETTINGS_KEYS as _TMP_CREATION_SETTINGS_KEYS,
    _all_valid_atlas_refs,
    _atlas_ref_ids,
    _best_atlas_ref,
    _get_tmp_material_reference,
    _resolve_creation_settings_key,
    _sync_creation_settings_payload,
    _sync_existing_record_table,
    _sync_single_atlas_state,
    _tmp_flip_y_between_old_new,
    convert_face_info_new_to_old,
    convert_face_info_old_to_new as convert_face_info_old_to_new,
    convert_glyphs_new_to_old,
    convert_glyphs_old_to_new as convert_glyphs_old_to_new,
    detect_tmp_version as detect_tmp_version,
    ensure_int,
    extract_tmp_atlas_padding,
    inspect_tmp_font_schema,
    normalize_sdf_data,
)
from unitypy_runtime import (
    UnityPy,
    cleanup_unitypy_environments,
    close_unitypy_env,
    create_type_tree_generator,
    load_unitypy,
    missing_low_memory_features,
)
from UnityPy.files.replacers import Replacer
from UnityPy.helpers.TypeTreeGenerator import TypeTreeGenerator
from UnityPy.streams import EndianBinaryWriter

try:
    from fontTools.ttLib import TTFont
except Exception:  # pragma: no cover - KR: 선택적 의존성 / EN: optional dependency
    TTFont = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


Language = Literal["ko", "en"]
JsonDict = dict[str, Any]
# KR: 등록된 임시 디렉토리 집합 (프로세스 종료 시 정리용)
# EN: Set of registered temp directories (cleaned up on process exit)
_REGISTERED_TEMP_DIRS: set[str] = set()
# KR: 텍스처 자동 분할 기준값: 단일 텍스처가 이 바이트 수를 초과하면 원샷 분할 적용
# EN: Auto-split threshold: apply one-shot split when a single texture exceeds this byte count
_AUTO_SPLIT_ONESHOT_TEXTURE_BYTES = 1536 * 1024 * 1024
# KR: 텍스처 배치 분할 목표 바이트 수
# EN: Texture batch split target byte count
_AUTO_SPLIT_TEXTURE_BATCH_TARGET_BYTES = 768 * 1024 * 1024


def _emit_phase_callback(
    phase_callback: Callable[[str, JsonDict], None] | None,
    phase: str,
    **payload: Any,
) -> None:
    """KR: 진행 단계 콜백을 안전하게 호출한다.
    매개변수:
        phase_callback: 호출할 콜백 함수 (None이면 무시)
        phase: 현재 처리 단계 이름
        **payload: 콜백에 전달할 추가 데이터

    EN: Safely invoke a progress phase callback.
    Args:
        phase_callback: 호출할 콜백 함수 (None이면 무시)
        phase: 현재 처리 단계 이름
        **payload: 콜백에 전달할 추가 데이터
    """
    if phase_callback is None:
        return
    try:
        phase_callback(phase, cast(JsonDict, payload))
    except Exception:
        logger.debug("단계 콜백 실패: %s", phase, exc_info=True)
# KR: TMP 더티 플래그 키 (룩업 테이블 재빌드 필요 여부)
# EN: TMP dirty flag key (whether lookup table rebuild is needed)
_TMP_DIRTY_FLAG_KEYS = (
    "m_IsFontAssetLookupTablesDirty",
    "IsFontAssetLookupTablesDirty",
)
# KR: TMP 글리프 인덱스 목록 키
# EN: TMP glyph index list keys
_TMP_GLYPH_INDEX_LIST_KEYS = (
    "m_GlyphIndexList",
    "m_GlyphIndexes",
)
# KR: Unity 에셋 번들 시그니처 문자열 집합
# EN: Unity asset bundle signature string set
BUNDLE_SIGNATURES = {"UnityFS", "UnityWeb", "UnityRaw"}
# KR: 구 스키마 라인 메트릭 키 목록 (TMP <=2018.3.14)
# EN: Old schema line metric key list (TMP <=2018.3.14)
_OLD_LINE_METRIC_KEYS = (
    "LineHeight",
    "Baseline",
    "Ascender",
    "CapHeight",
    "Descender",
    "CenterLine",
    "Scale",
    "SuperscriptOffset",
    "SubscriptOffset",
    "SubSize",
    "Underline",
    "UnderlineThickness",
    "strikethrough",
    "strikethroughThickness",
    "TabWidth",
)
# KR: 구 스키마에서 스케일 보정 대상이 되는 라인 메트릭 키
# EN: Old schema line metric keys subject to scale correction
_OLD_LINE_METRIC_SCALE_KEYS = (
    "LineHeight",
    "Baseline",
    "Ascender",
    "CapHeight",
    "Descender",
    "CenterLine",
    "SuperscriptOffset",
    "SubscriptOffset",
    "Underline",
    "UnderlineThickness",
    "strikethrough",
    "strikethroughThickness",
    "TabWidth",
)
# KR: 신 스키마 라인 메트릭 키 목록 (TMP >=2018.4.2)
# EN: New schema line metric key list (TMP >=2018.4.2)
_NEW_LINE_METRIC_KEYS = (
    "m_LineHeight",
    "m_AscentLine",
    "m_CapLine",
    "m_MeanLine",
    "m_Baseline",
    "m_DescentLine",
    "m_Scale",
    "m_SuperscriptOffset",
    "m_SuperscriptSize",
    "m_SubscriptOffset",
    "m_SubscriptSize",
    "m_UnderlineOffset",
    "m_UnderlineThickness",
    "m_StrikethroughOffset",
    "m_StrikethroughThickness",
    "m_TabWidth",
)
# KR: 신 스키마에서 스케일 보정 대상이 되는 라인 메트릭 키
# EN: New schema line metric keys subject to scale correction
_NEW_LINE_METRIC_SCALE_KEYS = (
    "m_LineHeight",
    "m_AscentLine",
    "m_CapLine",
    "m_MeanLine",
    "m_Baseline",
    "m_DescentLine",
    "m_SuperscriptOffset",
    "m_SubscriptOffset",
    "m_UnderlineOffset",
    "m_UnderlineThickness",
    "m_StrikethroughOffset",
    "m_StrikethroughThickness",
    "m_TabWidth",
)
# KR: 외곽선 비율 보정 대상 키
# EN: Outline ratio correction target keys
_MATERIAL_OUTLINE_RATIO_KEYS = (
    "_Outline2Width",
    "_OutlineSoftness",
    "_OutlineWidth",
)
_MATERIAL_OUTLINE_RATIO_VECTOR_KEYS = frozenset(
    {
        "_IsoPerimeter",
        "_Softness",
    }
)
# KR: TMP 버전과 SDF shader가 달라도 값의 의미가 유지되는 시각 스타일 속성입니다.
# atlas 계약, UI clipping/stencil, camera/layout 보정값은 의도적으로 제외합니다.
# EN: Visual-style properties whose meaning remains portable across TMP versions and
# SDF shaders. Atlas-contract, UI clipping/stencil, and camera/layout values are
# deliberately excluded.
_TMP_PORTABLE_STYLE_FLOAT_KEYS = frozenset(
    {
        "_Ambient",
        "_Bevel",
        "_BevelAmount",
        "_BevelClamp",
        "_BevelOffset",
        "_BevelRoundness",
        "_BevelType",
        "_BevelWidth",
        "_BumpFace",
        "_BumpOutline",
        "_Diffuse",
        "_FaceDilate",
        "_FaceShininess",
        "_FaceUVSpeedX",
        "_FaceUVSpeedY",
        "_GlowInner",
        "_GlowOffset",
        "_GlowOuter",
        "_GlowPower",
        "_LightAngle",
        "_Outline2Width",
        "_OutlineShininess",
        "_OutlineSoftness",
        "_OutlineMode",
        "_OutlineUVSpeedX",
        "_OutlineUVSpeedY",
        "_OutlineWidth",
        "_Reflectivity",
        "_ShaderFlags",
        "_Sharpness",
        "_SpecularPower",
        "_UnderlayDilate",
        "_UnderlayOffsetX",
        "_UnderlayOffsetY",
        "_UnderlaySoftness",
        "_WeightBold",
        "_WeightNormal",
    }
)
_TMP_PORTABLE_STYLE_COLOR_KEYS = frozenset(
    {
        "_Color",
        "_EnvMatrixRotation",
        "_FaceColor",
        "_FaceUVSpeed",
        "_GlowColor",
        "_IsoPerimeter",
        "_Outline2Color",
        "_OutlineColor",
        "_OutlineColor1",
        "_OutlineColor2",
        "_OutlineColor3",
        "_OutlineOffset1",
        "_OutlineOffset2",
        "_OutlineOffset3",
        "_OutlineUVSpeed",
        "_ReflectFaceColor",
        "_ReflectOutlineColor",
        "_Softness",
        "_SpecColor",
        "_SpecularColor",
        "_UnderlayColor",
        "_UnderlayOffset",
    }
)
_TMP_SRP_PORTABLE_STYLE_FLOAT_KEYS = frozenset(
    {
        "_Ambient",
        "_BevelAmount",
        "_BevelClamp",
        "_BevelOffset",
        "_BevelRoundness",
        "_BevelType",
        "_BevelWidth",
        "_Diffuse",
        "_LightAngle",
        "_OutlineMode",
        "_Reflectivity",
        "_SpecularPower",
        "_UnderlayDilate",
        "_UnderlaySoftness",
    }
)
_TMP_SRP_PORTABLE_STYLE_COLOR_KEYS = frozenset(
    {
        "_FaceColor",
        "_FaceUVSpeed",
        "_IsoPerimeter",
        "_OutlineColor1",
        "_OutlineColor2",
        "_OutlineColor3",
        "_OutlineOffset1",
        "_OutlineOffset2",
        "_OutlineOffset3",
        "_OutlineUVSpeed",
        "_Softness",
        "_SpecularColor",
        "_UnderlayColor",
        "_UnderlayOffset",
    }
)
# KR: 로그 포맷 상수
# EN: Log format constants
LOG_CONSOLE_FORMAT = "%(message)s"  # KR: 콘솔 출력 포맷 (메시지만) / EN: Console output format (message only)
LOG_FILE_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"  # KR: 파일 로그 포맷 / EN: File log format
LOG_FILE_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"  # KR: 파일 로그 날짜 포맷 / EN: File log date format
VERBOSE_LOG_FILENAME = "verbose.txt"  # KR: 상세 로그 파일명 / EN: Verbose log filename


def _compose_log_message(*parts: object, sep: str = " ") -> str:
    """KR: 로그 파트들을 하나의 문자열로 합친다.
    매개변수:
        *parts: 로그 메시지를 구성하는 각 부분
        sep: 구분자 (기본: 공백)
    반환값:
        합쳐진 로그 메시지 문자열

    EN: Combine log parts into a single string.
    Args:
        *parts: 로그 메시지를 구성하는 각 부분
        sep: 구분자 (기본: 공백)
    Returns:
        합쳐진 로그 메시지 문자열
    """
    return sep.join(str(part) for part in parts)


def _configure_logging(
    console_level: int = logging.INFO,
    verbose_log_path: str | None = None,
) -> None:
    """KR: 콘솔 및 선택적 파일 로그 핸들러를 구성한다.
    매개변수:
        console_level: 콘솔 출력 로그 레벨 (기본: INFO)
        verbose_log_path: 상세 로그 파일 경로 (None이면 파일 로그 비활성화)

    EN: Configure console and optional file log handlers.
    Args:
        console_level: 콘솔 출력 로그 레벨 (기본: INFO)
        verbose_log_path: 상세 로그 파일 경로 (None이면 파일 로그 비활성화)
    """
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(logging.DEBUG if verbose_log_path else console_level)

    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter(LOG_CONSOLE_FORMAT))
    root_logger.addHandler(console_handler)

    if verbose_log_path:
        file_handler = logging.FileHandler(
            verbose_log_path,
            mode="w",
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter(LOG_FILE_FORMAT, datefmt=LOG_FILE_DATE_FORMAT)
        )
        root_logger.addHandler(file_handler)


def _coerce_log_level(message: str, default_level: int = logging.INFO) -> int:
    """KR: 지역화된 메시지 접두사로부터 로그 레벨을 추론한다.
    매개변수:
        message: 로그 메시지 문자열
        default_level: 추론 실패 시 기본 레벨 (기본: INFO)
    반환값:
        추론된 로그 레벨 정수

    EN: Infer log level from localized message prefix.
    Args:
        message: 로그 메시지 문자열
        default_level: 추론 실패 시 기본 레벨 (기본: INFO)
    Returns:
        추론된 로그 레벨 정수
    """
    lowered = message.lower()
    if "경고" in message or "warning" in lowered:
        return logging.WARNING
    if (
        "오류" in message
        or "error" in lowered
        or "failed" in lowered
        or "실패" in message
    ):
        return logging.ERROR
    return default_level


def _log_console(
    *parts: object,
    sep: str = " ",
    level: int | None = None,
    include_traceback: bool = False,
) -> None:
    """KR: 레거시 호출 지점에서 사용하는 print 호환 로깅 브리지.
    매개변수:
        *parts: 로그 메시지 부분들
        sep: 구분자
        level: 로그 레벨 (None이면 메시지 내용에서 자동 추론)
        include_traceback: True이면 예외 Traceback 포함

    EN: Print-compatible logging bridge used at legacy call sites.
    Args:
        *parts: 로그 메시지 부분들
        sep: 구분자
        level: 로그 레벨 (None이면 메시지 내용에서 자동 추론)
        include_traceback: True이면 예외 Traceback 포함
    """
    message = _compose_log_message(*parts, sep=sep)
    resolved_level = _coerce_log_level(message) if level is None else level
    if include_traceback:
        logger.log(resolved_level, message, exc_info=True)
        return
    logger.log(resolved_level, message)


def _log_debug(*parts: object, sep: str = " ") -> None:
    """KR: 디버그 레벨 로그를 기록한다.
    EN: Record a debug-level log entry.
    """
    logger.debug(_compose_log_message(*parts, sep=sep))


def _log_info(*parts: object, sep: str = " ") -> None:
    """KR: 정보 레벨 로그를 기록한다.
    EN: Record an info-level log entry.
    """
    logger.info(_compose_log_message(*parts, sep=sep))


def _log_warning(*parts: object, sep: str = " ") -> None:
    """KR: 경고 레벨 로그를 기록한다.
    EN: Record a warning-level log entry.
    """
    logger.warning(_compose_log_message(*parts, sep=sep))


def _log_exception(*parts: object, sep: str = " ") -> None:
    """KR: 예외 Traceback을 포함한 에러 로그를 기록한다.
    EN: Record an error log entry including exception traceback.
    """
    logger.exception(_compose_log_message(*parts, sep=sep))


def find_ggm_file(data_path: str) -> str | None:
    """KR: 데이터 폴더에서 globalgamemanagers 계열 파일 경로를 찾는다.
    EN: Find the globalgamemanagers family file path in the data folder.
    """
    candidates = ["globalgamemanagers", "globalgamemanagers.assets", "data.unity3d"]
    candidates_resources = ["unity default resources", "unity_builtin_extra"]
    fls: list[str] = []
    # KR: globalgamemanagers 핵심 파일을 우선 탐색한다
    # EN: Search for globalgamemanagers core files first
    for candidate in candidates:
        ggm_path = os.path.join(data_path, candidate)
        if os.path.exists(ggm_path):
            fls.append(ggm_path)
    for candidate in candidates_resources:
        ggm_path = os.path.join(data_path, "Resources", candidate)
        if os.path.exists(ggm_path):
            fls.append(ggm_path)
    if fls:
        return fls[0]
    return None


def resolve_game_path(path: str, lang: Language = "ko") -> tuple[str, str]:
    """KR: 입력 경로를 게임 루트와 _Data 경로로 정규화한다.
    EN: Normalize the input path to game root and _Data path.
    """
    path = os.path.normpath(os.path.abspath(path))

    if path.lower().endswith("_data"):
        data_path = path
        game_path = os.path.dirname(path)
    else:
        game_path = path
        data_folders = [
            d
            for d in os.listdir(path)
            if d.lower().endswith("_data") and os.path.isdir(os.path.join(path, d))
        ]

        if not data_folders:
            if lang == "ko":
                raise FileNotFoundError(f"'{path}'에서 _Data 폴더를 찾을 수 없습니다.")
            raise FileNotFoundError(f"Could not find _Data folder in '{path}'.")

        data_path = os.path.join(game_path, data_folders[0])

    ggm_path = find_ggm_file(data_path)
    if not ggm_path:
        if lang == "ko":
            raise FileNotFoundError(
                f"'{data_path}'에서 globalgamemanagers 파일을 찾을 수 없습니다.\n올바른 Unity 게임 폴더인지 확인해주세요."
            )
        raise FileNotFoundError(
            f"Could not find a globalgamemanagers file in '{data_path}'.\nPlease verify this is a valid Unity game folder."
        )

    return game_path, data_path


def get_data_path(game_path: str, lang: Language = "ko") -> str:
    """KR: 게임 루트에서 _Data 폴더 경로를 반환한다.
    EN: Return the _Data folder path from the game root.
    """
    data_folders = [i for i in os.listdir(game_path) if i.lower().endswith("_data")]
    if not data_folders:
        if lang == "ko":
            raise FileNotFoundError(f"'{game_path}'에서 _Data 폴더를 찾을 수 없습니다.")
        raise FileNotFoundError(f"Could not find _Data folder in '{game_path}'.")
    return os.path.join(game_path, data_folders[0])


def get_unity_version(game_path: str, lang: Language = "ko") -> str:
    """KR: 게임 경로에서 Unity 버전을 읽어 반환한다.
    EN: Read and return the Unity version from the game path.
    """
    data_path = get_data_path(game_path, lang=lang)
    candidates = [
        os.path.join(data_path, "globalgamemanagers"),
        os.path.join(data_path, "globalgamemanagers.assets"),
        os.path.join(data_path, "data.unity3d"),
    ]
    existing_candidates = [p for p in candidates if os.path.exists(p)]
    if not existing_candidates:
        if lang == "ko":
            raise FileNotFoundError(
                f"'{data_path}'에서 globalgamemanagers 파일을 찾을 수 없습니다.\n올바른 Unity 게임 폴더인지 확인해주세요."
            )
        raise FileNotFoundError(
            f"Could not find a globalgamemanagers file in '{data_path}'.\nPlease verify this is a valid Unity game folder."
        )

    for candidate in existing_candidates:
        env = None
        try:
            env = load_unitypy(candidate)

            # KR: 1) 빠른 경로: 최상위 파일에서 unity_version을 바로 확인한다
            # EN: 1) Fast path: check unity_version directly on top-level file
            top_file = getattr(env, "file", None)
            top_version = getattr(top_file, "unity_version", None)
            if top_version:
                return str(top_version)

            # KR: 2) 로드된 파일들을 확인한다
            # EN: 2) Check loaded files
            env_files = getattr(env, "files", None)
            if isinstance(env_files, dict):
                for loaded in env_files.values():
                    uv = getattr(loaded, "unity_version", None)
                    if uv:
                        return str(uv)

            # KR: 3) 폴백: 파싱된 오브젝트가 있을 때만 검사한다
            # EN: 3) Fallback: inspect only when parsed objects exist
            objs = getattr(env, "objects", None)
            if objs:
                first_obj = objs[0]
                assets_file = getattr(first_obj, "assets_file", None)
                uv = getattr(assets_file, "unity_version", None)
                if uv:
                    return str(uv)
        except Exception:
            continue
        finally:
            close_unitypy_env(env)
            env = None
            gc.collect()

    tried = ", ".join(os.path.basename(p) for p in existing_candidates)
    if lang == "ko":
        raise RuntimeError(f"Unity 버전 감지에 실패했습니다. 시도한 파일: {tried}")
    raise RuntimeError(f"Failed to detect Unity version. Tried files: {tried}")


def get_script_dir() -> str:
    """KR: 실행 기준 디렉터리(스크립트/배포 바이너리)를 반환한다.
    EN: Return the execution base directory (script/distribution binary).
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def parse_target_files_arg(target_file_args: list[str] | None) -> set[str]:
    """KR: --target-file 인자(반복/콤마 구분)를 파일명 집합으로 정규화한다.
    EN: Normalize --target-file arguments (repeated/comma-separated) into a filename set.
    """
    selected_files: set[str] = set()
    if not target_file_args:
        return selected_files
    for entry in target_file_args:
        for token in str(entry).split(","):
            name = os.path.basename(token.strip())
            if name:
                selected_files.add(name)
    return selected_files


def parse_exclude_exts_arg(exclude_ext_args: list[str] | None) -> set[str]:
    """KR: --exclude-ext 인자(반복/콤마 구분)를 확장자 집합으로 정규화한다.
    EN: Normalize --exclude-ext arguments (repeated/comma-separated) into an extension set.
    """
    normalized_exts: set[str] = set()
    if not exclude_ext_args:
        return normalized_exts
    for entry in exclude_ext_args:
        for token in str(entry).split(","):
            raw = token.strip().lower()
            if not raw:
                continue
            if raw.startswith("*"):
                raw = raw.lstrip("*")
            if not raw:
                continue
            if not raw.startswith("."):
                raw = f".{raw}"
            normalized_exts.add(raw)
    return normalized_exts


_PRIMARY_MODE_ARGS: tuple[tuple[str, str], ...] = (
    ("parse", "--parse"),
    ("mulmaru", "--mulmaru"),
    ("nanumgothic", "--nanumgothic"),
    ("font", "--font"),
    ("list", "--list"),
    ("preview_export", "--preview-export"),
)


def _selected_primary_modes(args: Any) -> list[str]:
    """KR: CLI 인자에서 활성화된 주요 모드 목록을 반환한다.
    EN: Return the list of active primary modes from CLI arguments.
    """
    selected: list[str] = []
    for attr_name, cli_name in _PRIMARY_MODE_ARGS:
        value = getattr(args, attr_name, None)
        if isinstance(value, str):
            if value.strip():
                selected.append(cli_name)
        elif value:
            selected.append(cli_name)
    return selected


def _mode_uses_scan_jobs(mode: str | None) -> bool:
    """KR: 해당 모드가 스캔 작업을 사용하는지 여부를 반환한다.
    EN: Return whether the given mode uses scan jobs.
    """
    return mode in {"parse", "mulmaru", "nanumgothic", "font", "preview_export"}


def _should_pause_before_exit(*, interactive_session: bool = False) -> bool:
    """KR: 종료 전 일시정지가 필요한지 판별한다.
    EN: Determine whether a pause is needed before exit.
    """
    return bool(interactive_session or getattr(sys, "frozen", False))


def _pause_before_exit(
    lang: Language = "ko",
    *,
    interactive_session: bool = False,
) -> None:
    """KR: 대화형 세션 또는 배포 바이너리 실행 시 종료 전 사용자 입력을 대기한다.
    EN: Wait for user input before exit in interactive session or distribution binary execution.
    """
    if not _should_pause_before_exit(interactive_session=interactive_session):
        return
    if lang == "ko":
        input("\n엔터를 눌러 종료...")
    else:
        input("\nPress Enter to exit...")


def strip_wrapping_quotes_repeated(value: str) -> str:
    """KR: 앞뒤 따옴표(' 또는 ")를 반복 제거한다.
    EN: Repeatedly strip leading/trailing quotes (' or ").
    """
    text = str(value).strip()
    while True:
        updated = text.strip().strip('"').strip("'")
        if updated == text:
            return updated
        text = updated


def sanitize_filename_component(
    value: str, fallback: str = "unnamed", max_len: int = 96
) -> str:
    """KR: 파일명 구성요소에서 경로/예약 문자를 안전한 문자로 치환한다.
    EN: Replace path/reserved characters with safe characters in a filename component.
    """
    text = str(value or "").strip()
    invalid_chars = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid_chars else ch for ch in text)
    cleaned = cleaned.strip().strip(".")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def resolve_output_only_path(source_file: str, data_path: str, output_root: str) -> str:
    """KR: output-only 저장 시 원본 data_path 기준 상대 경로를 유지한 출력 경로를 계산한다.
    EN: Compute the output path preserving relative path from original data_path for output-only saves.
    """
    source_abs = os.path.abspath(source_file)
    data_abs = os.path.abspath(data_path)
    output_abs = os.path.abspath(output_root)
    try:
        rel_path = os.path.relpath(source_abs, data_abs)
    except ValueError:
        rel_path = os.path.basename(source_abs)
    if rel_path.startswith("..") or os.path.isabs(rel_path):
        rel_path = os.path.basename(source_abs)
    return os.path.join(output_abs, rel_path)


def prepare_output_only_dependencies(
    data_path: str,
    output_root: str,
    lang: Language = "ko",
    transaction: _DeferredPatchTransaction | None = None,
) -> None:
    """KR: output-only 모드에서 핵심 의존 파일을 출력 루트에 미리 복사한다.
    EN: Pre-copy essential dependency files to the output root in output-only mode.
    """
    candidate_rel_paths = [
        "globalgamemanagers",
        "globalgamemanagers.assets",
        "data.unity3d",
        os.path.join("Resources", "unity default resources"),
        os.path.join("Resources", "unity_builtin_extra"),
    ]
    copied: list[str] = []
    for rel_path in candidate_rel_paths:
        source_path = os.path.join(data_path, rel_path)
        if not os.path.isfile(source_path):
            continue
        output_path = os.path.join(output_root, rel_path)
        if os.path.exists(output_path):
            continue
        output_dir = os.path.dirname(output_path)
        if output_dir and not os.path.exists(output_dir):
            os.makedirs(output_dir, exist_ok=True)
        if transaction is not None:
            transaction.backup(output_path, allow_missing=True)
        shutil.copy2(source_path, output_path)
        copied.append(rel_path)

    if copied:
        if lang == "ko":
            _log_console(
                f"출력 전용 의존 파일 준비: {len(copied)}개 ({', '.join(copied)})"
            )
        else:
            _log_console(
                f"Prepared output-only dependencies: {len(copied)} ({', '.join(copied)})"
            )


def _update_addressables_catalogs_for_modified_bundles(
    *,
    data_path: str,
    output_only_root: str | None,
    modified_asset_keys: set[str],
    asset_path_by_key: dict[str, str],
    transaction: _DeferredPatchTransaction | None,
) -> list[str]:
    """Patch local catalog CRC/size records for modified Addressables bundles."""
    bundle_sizes: dict[str, int] = {}
    for asset_key in modified_asset_keys:
        source_path = asset_path_by_key.get(asset_key)
        if not source_path:
            continue
        try:
            relative_path = os.path.relpath(source_path, data_path).replace("\\", "/")
        except ValueError:
            continue
        if not relative_path.casefold().startswith("streamingassets/aa/"):
            continue
        if _read_bundle_signature(source_path, BUNDLE_SIGNATURES) not in BUNDLE_SIGNATURES:
            continue
        saved_path = (
            resolve_output_only_path(source_path, data_path, output_only_root)
            if output_only_root
            else source_path
        )
        if not os.path.isfile(saved_path):
            raise FileNotFoundError(
                f"modified Addressables bundle is missing: {saved_path}"
            )
        bundle_name = os.path.basename(source_path).casefold()
        bundle_size = os.path.getsize(saved_path)
        previous_size = bundle_sizes.get(bundle_name)
        if previous_size is not None and previous_size != bundle_size:
            raise ValueError(
                f"duplicate Addressables bundle name has conflicting sizes: {bundle_name}"
            )
        bundle_sizes[bundle_name] = bundle_size

    if not bundle_sizes:
        return []

    matched_names: set[str] = set()
    changed_catalogs: list[str] = []
    for source_catalog in find_addressables_catalogs(data_path):
        with open(source_catalog, "rb") as stream:
            original_catalog = stream.read()
        patched_catalog, patched_names = patch_addressables_catalog_bytes(
            original_catalog,
            bundle_sizes,
        )
        if patched_names:
            validate_local_addressables_bundle_load(
                source_catalog,
                original_catalog,
                patched_names,
            )
        matched_names.update(name.casefold() for name in patched_names)
        if patched_catalog == original_catalog:
            continue

        destination_catalog = (
            resolve_output_only_path(source_catalog, data_path, output_only_root)
            if output_only_root
            else source_catalog
        )
        destination_parent = os.path.dirname(destination_catalog)
        if destination_parent:
            os.makedirs(destination_parent, exist_ok=True)
        if transaction is not None:
            transaction.backup(
                destination_catalog,
                allow_missing=bool(output_only_root),
                replace_only=not bool(output_only_root),
            )
        fd, staged_catalog = tempfile.mkstemp(
            prefix=f".{os.path.basename(destination_catalog)}.",
            suffix=".patched.tmp",
            dir=destination_parent or None,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(patched_catalog)
                stream.flush()
                os.fsync(stream.fileno())
            _atomic_replace_validated_file(staged_catalog, destination_catalog)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.remove(staged_catalog)
            except OSError:
                pass
            raise
        changed_catalogs.append(source_catalog)

    unmatched_names = sorted(bundle_sizes.keys() - matched_names)
    if unmatched_names:
        raise RuntimeError(
            "Addressables catalog record not found for modified bundle(s): "
            + ", ".join(unmatched_names)
        )
    return changed_catalogs


def register_temp_dir_for_cleanup(path: str) -> str:
    """KR: 종료 시 삭제할 임시 디렉터리를 등록하고 정규화 경로를 반환한다.
    EN: Register a temp directory for cleanup on exit and return the normalized path.
    """
    normalized = os.path.abspath(path)
    _REGISTERED_TEMP_DIRS.add(normalized)
    return normalized


def cleanup_registered_temp_dirs() -> None:
    """KR: 등록된 임시 디렉터리를 깊은 경로부터 안전하게 삭제한다.
    EN: Safely delete registered temp directories starting from deepest paths.
    """
    if not _REGISTERED_TEMP_DIRS:
        return
    for temp_dir in sorted(_REGISTERED_TEMP_DIRS, key=len, reverse=True):
        try:
            if os.path.isdir(temp_dir):
                shutil.rmtree(temp_dir)
        except Exception:
            pass
    _REGISTERED_TEMP_DIRS.clear()


atexit.register(cleanup_registered_temp_dirs)


def _atomic_replace_validated_file(source: str, destination: str) -> None:
    """Atomically install a validated file, including cross-volume temp roots."""
    try:
        os.replace(source, destination)
        return
    except OSError as error:
        if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
            raise

    destination_dir = os.path.dirname(os.path.abspath(destination)) or os.curdir
    os.makedirs(destination_dir, exist_ok=True)
    fd, staged_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(destination)}.",
        suffix=".validated.tmp",
        dir=destination_dir,
    )
    try:
        with open(source, "rb") as source_stream, os.fdopen(fd, "wb") as staged:
            fd = -1
            shutil.copyfileobj(source_stream, staged, length=1024 * 1024)
            staged.flush()
            os.fsync(staged.fileno())
        try:
            shutil.copystat(source, staged_path)
        except OSError:
            pass
        os.replace(staged_path, destination)
        try:
            os.remove(source)
        except OSError:
            pass
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.remove(staged_path)
        except OSError:
            pass
        raise


def _hash_file_contents(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _hash_pil_image_rows(image: Image.Image) -> str:
    digest = hashlib.sha256()
    digest.update(f"{image.mode}:{image.width}x{image.height}".encode("ascii"))
    for row in range(image.height):
        with image.crop((0, row, image.width, row + 1)) as row_image:
            digest.update(row_image.tobytes())
    return digest.hexdigest()


def _deferred_patch_fingerprint(patch_kind: str, payload: Any) -> str:
    """Build a stable content fingerprint without loading spilled atlases into RAM."""
    if not isinstance(payload, dict):
        return hashlib.sha256(repr(payload).encode("utf-8", errors="replace")).hexdigest()
    ignored = {
        "source_entry",
        "font_name",
        "replacement_font",
        "preview_sdf_data",
        "source_atlas",
        "source_atlas_path",
        "alpha8_linear_source",
        "alpha8_linear_source_path",
    }
    stable_payload = {key: value for key, value in payload.items() if key not in ignored}
    digest = hashlib.sha256()
    digest.update(str(patch_kind).encode("utf-8"))
    digest.update(
        json.dumps(
            stable_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=repr,
        ).encode("utf-8")
    )
    for image_key, path_key in (
        ("source_atlas", "source_atlas_path"),
        ("alpha8_linear_source", "alpha8_linear_source_path"),
    ):
        path = str(payload.get(path_key, "") or "").strip()
        image = payload.get(image_key)
        if path and os.path.isfile(path):
            image_hash = _hash_file_contents(path)
        elif isinstance(image, Image.Image):
            image_hash = _hash_pil_image_rows(image)
        else:
            image_hash = "missing"
        digest.update(f"{image_key}:{image_hash}".encode("ascii"))
    return digest.hexdigest()


class DeferredPatchAtomicityError(RuntimeError):
    """Raised when a cross-file TMP patch cannot be completed atomically."""


class _DeferredPatchTransaction:
    """Disk-backed rollback for a group of cross-file TMP patches."""

    def __init__(self, backup_root: str | None = None) -> None:
        normalized_root = (
            os.path.abspath(backup_root) if backup_root is not None else None
        )
        self._remove_backup_root_when_empty = bool(
            normalized_root is not None and not os.path.exists(normalized_root)
        )
        self._backup_root = normalized_root
        if normalized_root is not None:
            os.makedirs(normalized_root, exist_ok=True)
        self._backup_dir = tempfile.mkdtemp(
            prefix="unity_font_replacer_rollback_",
            dir=normalized_root,
        )
        self._backups: dict[str, str] = {}
        self._plan_fingerprints: dict[tuple[str, str, str], str] = {}
        self._payload_fingerprints: dict[tuple[int, str], tuple[Any, str]] = {}
        self._plan_conflicts: list[str] = []
        self._failures: list[str] = []
        self._active = True
        atexit.register(self.rollback)

    @property
    def has_backups(self) -> bool:
        return bool(self._backups)

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def backup_count(self) -> int:
        return len(self._backups)

    @property
    def backup_directory(self) -> str:
        return self._backup_dir

    def original_path(self, destination: str) -> str:
        normalized = os.path.normcase(os.path.abspath(destination))
        return self._backups.get(normalized) or destination

    @property
    def has_conflicts(self) -> bool:
        return bool(self._plan_conflicts)

    @property
    def has_failures(self) -> bool:
        return bool(self._failures or self._plan_conflicts)

    def fail(self, reason: str) -> None:
        if reason not in self._failures:
            self._failures.append(reason)

    def register_plan(
        self,
        patch_kind: str,
        target_file_key: str,
        object_key: str,
        payload: Any,
    ) -> bool:
        normalized_file = _normalize_asset_file_key(target_file_key) or str(
            target_file_key
        )
        plan_key = (str(patch_kind), normalized_file, str(object_key).lower())
        payload_cache_key = (id(payload), str(patch_kind))
        cached_payload = self._payload_fingerprints.get(payload_cache_key)
        if cached_payload is not None and cached_payload[0] is payload:
            fingerprint = cached_payload[1]
        else:
            fingerprint = _deferred_patch_fingerprint(patch_kind, payload)
            self._payload_fingerprints[payload_cache_key] = (payload, fingerprint)
        previous = self._plan_fingerprints.get(plan_key)
        if previous is None:
            self._plan_fingerprints[plan_key] = fingerprint
            return True
        if previous == fingerprint:
            return True
        conflict = (
            f"kind={patch_kind} file={normalized_file} key={object_key} "
            f"previous={previous} new={fingerprint}"
        )
        self._plan_conflicts.append(conflict)
        _log_warning(f"[deferred_transaction] conflicting target plan: {conflict}")
        return False

    def backup(
        self,
        destination: str,
        *,
        allow_missing: bool = False,
        replace_only: bool = False,
    ) -> None:
        if not self._active:
            raise RuntimeError("deferred patch transaction is no longer active")
        normalized = os.path.normcase(os.path.abspath(destination))
        if normalized in self._backups:
            return
        if not os.path.exists(destination):
            if allow_missing:
                self._backups[normalized] = ""
                return
            raise FileNotFoundError(destination)
        if not os.path.isfile(destination):
            raise IsADirectoryError(destination)

        fd, backup_path = tempfile.mkstemp(
            prefix=f"{len(self._backups):04d}_",
            suffix=".rollback",
            dir=self._backup_dir,
        )
        try:
            os.close(fd)
            fd = -1
            os.remove(backup_path)
            try:
                if not replace_only:
                    raise OSError(errno.ENOTSUP, "copy-safe snapshot required")
                # Replacing the destination later leaves this original inode
                # intact, so same-volume snapshots consume almost no space.
                os.link(destination, backup_path)
            except OSError:
                with open(destination, "rb") as source_stream, open(
                    backup_path, "xb"
                ) as backup_stream:
                    shutil.copyfileobj(
                        source_stream, backup_stream, length=1024 * 1024
                    )
                    backup_stream.flush()
                    os.fsync(backup_stream.fileno())
                try:
                    shutil.copystat(destination, backup_path)
                except OSError:
                    pass
            self._backups[normalized] = backup_path
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.remove(backup_path)
            except OSError:
                pass
            raise

    def _remove_backup_directory(self) -> bool:
        try:
            shutil.rmtree(self._backup_dir)
        except FileNotFoundError:
            return True
        except Exception as error:
            _log_warning(
                f"[deferred_transaction] could not remove backup directory "
                f"{self._backup_dir}: {type(error).__name__}: {error}"
            )
            return False
        if self._remove_backup_root_when_empty and self._backup_root:
            try:
                os.rmdir(self._backup_root)
            except OSError:
                pass
        return True

    def commit(self) -> None:
        if not self._active:
            return
        self._active = False
        self._plan_fingerprints.clear()
        self._payload_fingerprints.clear()
        self._plan_conflicts.clear()
        self._failures.clear()
        if self._remove_backup_directory():
            self._backups.clear()

    def rollback(self) -> bool:
        if not self._active:
            return True
        restored = True
        for destination, backup_path in reversed(list(self._backups.items())):
            if not backup_path:
                try:
                    if os.path.isfile(destination):
                        os.remove(destination)
                    self._backups.pop(destination, None)
                except Exception as error:
                    restored = False
                    _log_warning(
                        f"[deferred_transaction] rollback delete failed: {destination}: "
                        f"{type(error).__name__}: {error}"
                    )
                continue
            if not os.path.isfile(backup_path):
                restored = False
                _log_warning(
                    f"[deferred_transaction] rollback backup missing: {backup_path}"
                )
                continue
            try:
                _atomic_replace_validated_file(backup_path, destination)
                self._backups.pop(destination, None)
            except Exception as error:
                restored = False
                _log_warning(
                    f"[deferred_transaction] rollback failed: {destination}: "
                    f"{type(error).__name__}: {error}"
                )
        if restored:
            self._active = False
            self._backups.clear()
            self._plan_fingerprints.clear()
            self._payload_fingerprints.clear()
            self._plan_conflicts.clear()
            self._failures.clear()
            self._remove_backup_directory()
        return restored


_ACTIVE_DEFERRED_TRANSACTION: ContextVar[_DeferredPatchTransaction | None] = (
    ContextVar("unity_font_replacer_deferred_transaction", default=None)
)


def _rollback_deferred_transaction_on_exit(
    func: Callable[..., Any],
) -> Callable[..., Any]:
    """Immediately roll back an unfinished CLI transaction on every exit path."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        token = _ACTIVE_DEFERRED_TRANSACTION.set(None)
        try:
            return func(*args, **kwargs)
        finally:
            transaction = _ACTIVE_DEFERRED_TRANSACTION.get()
            if transaction is not None and transaction.is_active:
                if not transaction.rollback():
                    _log_warning(
                        "[deferred_transaction] automatic rollback failed; "
                        f"backups remain at {transaction.backup_directory}"
                    )
            _ACTIVE_DEFERRED_TRANSACTION.reset(token)

    return wrapper


def normalize_font_name(name: str) -> str:
    """KR: 확장자/SDF 접미사를 제거해 폰트 기본 이름으로 정규화한다.
    EN: Normalize to the base font name by removing extensions/SDF suffixes.
    """
    for ext in [".ttf", ".otf", ".json", ".png"]:
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    for suffix in (
        " SDF Atlas",
        " Raster Atlas",
        " Atlas",
        " SDF Material",
        " Raster Material",
        " Material",
        " SDF",
        " Raster",
    ):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def parse_bool_flag(value: Any) -> bool:
    """KR: 문자열/숫자/불리언 입력을 안전하게 bool로 해석한다.
    EN: Safely interpret string/number/boolean input as bool.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    return text in {"1", "true", "yes", "y", "on"}


def _read_bundle_signature(
    path: str, bundle_signatures: set[str] | None = None
) -> str | None:
    """KR: 파일 헤더에서 Unity 번들 시그니처를 읽는다.
    EN: Read a Unity bundle signature from the file header.
    """
    signatures = bundle_signatures or BUNDLE_SIGNATURES
    try:
        with open(path, "rb") as f:
            header = f.read(16)
    except Exception:
        return None

    for sig in signatures:
        token = (sig + "\x00").encode("ascii")
        if header.startswith(token):
            return sig
    return None


def _safe_metric_scale(game_point_size: Any, replacement_point_size: Any) -> float:
    """KR: 게임 pointSize 대비 교체 pointSize 비율을 계산한다.
    EN: Compute the ratio of replacement pointSize to game pointSize.
    """
    try:
        game_ps = float(game_point_size)
        repl_ps = float(replacement_point_size)
        if game_ps > 0 and repl_ps > 0:
            return repl_ps / game_ps
    except Exception:
        pass
    return 1.0


def _detect_target_texture_swizzle(
    texture_object_lookup: dict[tuple[str, int], Any],
    texture_swizzle_state_cache: dict[str, tuple[str | None, str | None]],
    assets_name: str,
    path_id: int,
) -> tuple[str | None, str | None]:
    """KR: 타겟 Texture2D의 swizzle 판정 결과를 캐시와 함께 반환합니다.
    EN: Return the swizzle detection result for the target Texture2D, with caching.
    """
    cache_key = f"{assets_name}|{path_id}"
    if cache_key in texture_swizzle_state_cache:
        return texture_swizzle_state_cache[cache_key]
    texture_obj = texture_object_lookup.get((assets_name, int(path_id)))
    verdict, source = (
        detect_texture_object_ps5_swizzle_detail(texture_obj)
        if texture_obj is not None
        else (None, None)
    )
    texture_swizzle_state_cache[cache_key] = (verdict, source)
    return verdict, source


def _preview_visible_image(image: Image.Image) -> Image.Image:
    """KR: RGBA/LA Atlas를 사람이 보기 쉬운 단일 채널 이미지로 정규화합니다.
    EN: Normalize an RGBA/LA atlas to a human-viewable single-channel image.
    """
    try:
        if image.mode == "RGBA":
            alpha = image.getchannel("A")
            rgb = image.convert("RGB")
            rgb_bbox = rgb.getbbox()
            alpha_bbox = alpha.getbbox()
            if alpha_bbox and not rgb_bbox:
                return alpha
            return alpha if alpha_bbox else image.convert("L")
        if image.mode == "LA":
            alpha = image.getchannel("A")
            return alpha if alpha.getbbox() else image.getchannel("L")
        if image.mode == "P":
            return image.convert("L")
        if image.mode not in {"L", "RGB"}:
            return image.convert("L")
        return image
    except Exception:
        return image.convert("L")


def _load_target_unswizzled_preview_image(
    texture_object_lookup: dict[tuple[str, int], Any],
    assets_name: str,
    atlas_path_id: int,
    swizzle_verdict: str | None,
    preview_rotate: int = PS5_SWIZZLE_ROTATE,
) -> Image.Image | None:
    """KR: 대상 게임 Atlas(Texture2D)에서 검증용 unswizzle preview 이미지를 생성합니다.
    EN: Generate an unswizzled preview image from the target game atlas (Texture2D) for verification.
    """
    texture_obj = texture_object_lookup.get((assets_name, int(atlas_path_id)))
    if texture_obj is None:
        return None
    try:
        texture = texture_obj.parse_as_object()
        width = int(getattr(texture, "m_Width", 0) or 0)
        height = int(getattr(texture, "m_Height", 0) or 0)
        raw_data: bytes | None = None

        get_image_data = getattr(texture, "get_image_data", None)
        if callable(get_image_data):
            try:
                candidate = get_image_data()
                if isinstance(candidate, (bytes, bytearray)):
                    raw_data = bytes(candidate)
            except Exception:
                raw_data = None
        if raw_data is None:
            image_data = getattr(texture, "image_data", None)
            if isinstance(image_data, (bytes, bytearray)):
                raw_data = bytes(image_data)

        if width > 0 and height > 0 and raw_data:
            total_elements = width * height
            bpe: int | None = None
            try:
                texture_format = int(getattr(texture, "m_TextureFormat", -1) or -1)
            except Exception:
                texture_format = -1

            if _texture_format_is_bc(texture_format):
                bc_info = _PS5_BC_FORMATS.get(texture_format)
                if bc_info is not None:
                    block_w_px, block_h_px, bytes_per_block, _ = bc_info
                    logical_block_w = (width + block_w_px - 1) // block_w_px
                    logical_block_h = (height + block_h_px - 1) // block_h_px
                    logical_bytes = (
                        logical_block_w * logical_block_h * bytes_per_block
                    )
                    candidate_raw = raw_data[:logical_bytes]
                    best = None
                    if swizzle_verdict != "likely_linear_input":
                        mip_count = int(getattr(texture, "m_MipCount", 1) or 1)
                        best = _ps5_unswizzle_bc_best_layout_match(
                            raw_data,
                            width,
                            height,
                            texture_format,
                            mip_count=mip_count,
                        )
                    if best is not None:
                        best_raw, _, _, _, _ = best
                        if swizzle_verdict == "likely_swizzled_input":
                            candidate_raw = best_raw
                    rgba = _ps5_decode_bc_to_rgba(
                        candidate_raw, width, height, texture_format
                    )
                    if rgba is not None:
                        preview_rgba = Image.frombytes("RGBA", (width, height), rgba)
                        if _ps5_should_swap_rb_for_bc_preview(texture_format):
                            preview_rgba = _ps5_swap_rb_image(preview_rgba)
                        # KR: BC preview는 Unity 좌표계와 일치하도록 상하 반전
                        # EN: Flip vertically to match Unity coordinate system for BC preview
                        return ImageOps.flip(preview_rgba)

            bpe_hint = _texture_format_bytes_per_element(texture_format)
            if bpe_hint is not None:
                bpe = bpe_hint
            elif total_elements > 0 and (len(raw_data) % total_elements) == 0:
                derived_bpe = len(raw_data) // total_elements
                if derived_bpe in {1, 2, 3, 4}:
                    bpe = derived_bpe

            if bpe in {1, 2, 3, 4}:
                logical_bytes = width * height * int(bpe)
                usable_data = raw_data[: (len(raw_data) // int(bpe)) * int(bpe)]
                base_data = usable_data[:logical_bytes]
                processed = base_data
                preview_width = width
                preview_height = height
                unsw_variant = "normal"
                if swizzle_verdict == "likely_swizzled_input":
                    try:
                        processed, preview_width, preview_height, unsw_variant, _ = (
                            _ps5_unswizzle_best_variant(
                                usable_data,
                                width,
                                height,
                                int(bpe),
                                allow_axis_swap=True,
                                roughness_guard=True,
                            )
                        )
                    except Exception:
                        processed = base_data
                        preview_width = width
                        preview_height = height
                        unsw_variant = "normal"
                mode_map = {1: "L", 2: "LA", 3: "RGB", 4: "RGBA"}
                preview_image = Image.frombytes(
                    mode_map[int(bpe)],
                    (preview_width, preview_height),
                    processed,
                )
                if (
                    swizzle_verdict == "likely_swizzled_input"
                    and unsw_variant != "already_linear"
                ):
                    # KR: 축-스왑(전치)된 경우에만 회전 적용 (예: Alpha8, bpe=1)
                    # EN: Apply rotation only for axis-swapped (transposed) case (e.g. Alpha8, bpe=1)
                    if unsw_variant == "swapped_axes" and preview_rotate % 360 != 0:
                        preview_image = preview_image.rotate(
                            preview_rotate % 360, expand=True
                        )
                else:
                    # KR: linear(비-swizzle) 텍스쳐는 Unity 좌표계(Y=0 하단)로 저장되므로 상하 반전 보정
                    # EN: Linear (non-swizzle) textures are stored in Unity coordinates (Y=0 bottom), so flip vertically
                    preview_image = ImageOps.flip(preview_image)
                if unsw_variant == "addrlib_4KB_S":
                    # KR: addrlib 비압축 복원 경로는 Y축이 뒤집힌 사례(ui_button)가 있어 보정
                    # EN: Addrlib uncompressed restore path has cases with flipped Y-axis (ui_button), so correct it
                    preview_image = ImageOps.flip(preview_image)
                return preview_image

        image = getattr(texture, "image", None)
        if isinstance(image, Image.Image):
            preview_image = image
            if swizzle_verdict == "likely_swizzled_input":
                try:
                    preview_image = apply_ps5_unswizzle_to_image(
                        preview_image,
                        rotate=preview_rotate,
                        allow_axis_swap=True,
                        roughness_guard=True,
                    )
                except Exception:
                    pass
            return preview_image
    except Exception:
        return None
    return None


def _save_swizzle_preview(
    image: Image.Image,
    *,
    preview_enabled: bool,
    preview_root: str | None,
    assets_file_name: str,
    assets_name: str,
    atlas_path_id: int,
    font_name: str,
    target_swizzled: bool,
    lang: Language,
) -> None:
    """KR: swizzle 상태 확인용 preview 이미지를 PNG로 저장합니다.
    EN: Save a preview image for swizzle state verification as PNG.
    """
    if not (preview_enabled and preview_root):
        return
    try:
        visible = _preview_visible_image(image)
        file_dir = sanitize_filename_component(assets_file_name, fallback="assets_file")
        out_dir = os.path.join(preview_root, file_dir)
        os.makedirs(out_dir, exist_ok=True)
        safe_assets = sanitize_filename_component(assets_name, fallback="assets")
        safe_font = sanitize_filename_component(font_name, fallback="font")
        state_label = "target_swizzled" if target_swizzled else "target_linear"
        out_name = f"{safe_assets}__{atlas_path_id}__{safe_font}__unswizzled__{state_label}.png"
        out_path = os.path.join(out_dir, out_name)
        visible.save(out_path, format="PNG")
        if lang == "ko":
            _log_console(f"  Preview 저장: {out_path}")
        else:
            _log_console(f"  Preview saved: {out_path}")
    except Exception as preview_error:
        if lang == "ko":
            _log_console(f"  경고: preview 저장 실패 ({preview_error})")
        else:
            _log_console(f"  Warning: failed to save preview ({preview_error})")


def _save_glyph_crop_previews(
    image: Image.Image,
    *,
    preview_enabled: bool,
    preview_root: str | None,
    assets_file_name: str,
    assets_name: str,
    atlas_path_id: int,
    font_name: str,
    sdf_data: JsonDict,
    lang: Language,
) -> None:
    """KR: 글리프 테이블에서 개별 문자 crop preview를 PNG로 저장합니다.
    EN: Save individual character crop previews from the glyph table as PNG.
    """
    if not (preview_enabled and preview_root):
        return
    glyph_table = sdf_data.get("m_GlyphTable")
    char_table = sdf_data.get("m_CharacterTable")
    if not isinstance(glyph_table, list) or not isinstance(char_table, list):
        return
    try:
        visible = _preview_visible_image(image)
        file_dir = sanitize_filename_component(assets_file_name, fallback="assets_file")
        safe_assets = sanitize_filename_component(assets_name, fallback="assets")
        safe_font = sanitize_filename_component(font_name, fallback="font")
        glyph_dir = os.path.join(
            preview_root,
            file_dir,
            f"{safe_assets}__{atlas_path_id}__{safe_font}",
        )
        os.makedirs(glyph_dir, exist_ok=True)

        glyph_rect_by_index: dict[int, tuple[int, int, int, int]] = {}
        for glyph in glyph_table:
            if not isinstance(glyph, dict):
                continue
            try:
                glyph_index = int(glyph.get("m_Index", -1))
            except Exception:
                continue
            rect_raw = glyph.get("m_GlyphRect", {})
            if not isinstance(rect_raw, dict):
                continue
            try:
                gx = int(rect_raw.get("m_X", 0))
                gy = int(rect_raw.get("m_Y", 0))
                gw = int(rect_raw.get("m_Width", 0))
                gh = int(rect_raw.get("m_Height", 0))
            except Exception:
                continue
            if gw <= 0 or gh <= 0:
                continue
            glyph_rect_by_index[glyph_index] = (gx, gy, gw, gh)

        if not glyph_rect_by_index:
            return

        saved = 0
        used_names: set[str] = set()
        for ch in char_table:
            if not isinstance(ch, dict):
                continue
            try:
                codepoint = int(ch.get("m_Unicode", -1))
                glyph_index = int(ch.get("m_GlyphIndex", -1))
            except Exception:
                continue
            if codepoint < 0:
                continue
            rect = glyph_rect_by_index.get(glyph_index)
            if rect is None:
                continue

            x, y, w, h = rect
            # KR: TMP new GlyphRect.y는 bottom-origin이므로 PIL(top-origin) crop 좌표로 변환
            # EN: TMP new GlyphRect.y is bottom-origin, so convert to PIL (top-origin) crop coordinates
            y = int(round(_tmp_flip_y_between_old_new(y, h, visible.height)))
            x0 = max(0, min(visible.width, x))
            y0 = max(0, min(visible.height, y))
            x1 = max(0, min(visible.width, x + w))
            y1 = max(0, min(visible.height, y + h))
            if x1 <= x0 or y1 <= y0:
                continue

            base = f"U+{codepoint:04X}"
            try:
                ch_text = chr(codepoint)
                if ch_text.isprintable() and not ch_text.isspace():
                    safe_char = sanitize_filename_component(
                        ch_text, fallback="", max_len=8
                    )
                    if safe_char and safe_char != "unnamed":
                        base = f"{base}_{safe_char}"
            except Exception:
                pass

            name = base
            if name in used_names:
                name = f"{name}_g{glyph_index}"
            used_names.add(name)
            out_path = os.path.join(glyph_dir, f"{name}.png")
            visible.crop((x0, y0, x1, y1)).save(out_path, format="PNG")
            saved += 1

        if saved > 0:
            if lang == "ko":
                _log_console(f"  Glyph preview 저장: {saved}개 -> {glyph_dir}")
            else:
                _log_console(f"  Glyph previews saved: {saved} -> {glyph_dir}")
    except Exception as preview_error:
        if lang == "ko":
            _log_console(f"  경고: glyph preview 저장 실패 ({preview_error})")
        else:
            _log_console(f"  Warning: failed to save glyph previews ({preview_error})")


def _prepare_texture_replacement_for_target(
    texture_plan: JsonDict,
    *,
    assets_file_name: str,
    target_assets_name: str,
    target_path_id: int,
    texture_object_lookup: dict[tuple[str, int], Any],
    texture_swizzle_state_cache: dict[str, tuple[str | None, str | None]],
    ps5_swizzle: bool,
    preview_export: bool,
    preview_root: str | None,
    lang: Language,
) -> JsonDict | None:
    """KR: 교체 Atlas의 swizzle 상태를 타겟에 맞추고 preview를 생성합니다.
    EN: Match the replacement atlas swizzle state to the target and generate previews.
    """
    source_atlas = _load_spilled_plan_image(
        texture_plan,
        image_key="source_atlas",
        path_key="source_atlas_path",
    )
    if not isinstance(source_atlas, Image.Image):
        return None
    owned_images: list[Image.Image] = []
    if not isinstance(texture_plan.get("source_atlas"), Image.Image):
        owned_images.append(source_atlas)

    source_path = str(texture_plan.get("source_atlas_path", "")).strip()
    alpha_path = str(texture_plan.get("alpha8_linear_source_path", "")).strip()
    if (
        source_path
        and alpha_path
        and os.path.normcase(os.path.abspath(source_path))
        == os.path.normcase(os.path.abspath(alpha_path))
    ):
        alpha8_linear_source = source_atlas
    else:
        alpha8_linear_source = _load_spilled_plan_image(
            texture_plan,
            image_key="alpha8_linear_source",
            path_key="alpha8_linear_source_path",
        )
        if (
            isinstance(alpha8_linear_source, Image.Image)
            and alpha8_linear_source is not source_atlas
            and not isinstance(texture_plan.get("alpha8_linear_source"), Image.Image)
        ):
            owned_images.append(alpha8_linear_source)
    atlas_linear_for_alpha8 = (
        alpha8_linear_source
        if isinstance(alpha8_linear_source, Image.Image)
        else source_atlas
    )
    source_swizzled = parse_bool_flag(texture_plan.get("source_swizzled"))
    replacement_swizzle_hint = parse_bool_flag(
        texture_plan.get("replacement_swizzle_hint")
    )
    replacement_process_swizzle = parse_bool_flag(
        texture_plan.get("replacement_process_swizzle")
    )
    asset_process_swizzle = parse_bool_flag(texture_plan.get("asset_process_swizzle"))
    font_name = str(
        texture_plan.get("font_name")
        or texture_plan.get("replacement_font")
        or f"Texture_{target_path_id}"
    )
    try:
        atlas_metadata_width = int(
            texture_plan.get("metadata_width", source_atlas.width) or source_atlas.width
        )
    except Exception:
        atlas_metadata_width = int(source_atlas.width)
    try:
        atlas_metadata_height = int(
            texture_plan.get("metadata_height", source_atlas.height)
            or source_atlas.height
        )
    except Exception:
        atlas_metadata_height = int(source_atlas.height)

    target_swizzle_verdict: str | None = None
    target_swizzle_source: str | None = None
    target_is_swizzled: bool | None = None
    desired_swizzle_state = source_swizzled

    if ps5_swizzle:
        target_swizzle_verdict, target_swizzle_source = _detect_target_texture_swizzle(
            texture_object_lookup,
            texture_swizzle_state_cache,
            target_assets_name,
            int(target_path_id),
        )
        if target_swizzle_verdict == "likely_swizzled_input":
            target_is_swizzled = True
        elif target_swizzle_verdict == "likely_linear_input":
            target_is_swizzled = False
        elif replacement_swizzle_hint:
            target_is_swizzled = True

        if target_is_swizzled is not None:
            desired_swizzle_state = target_is_swizzled

    if replacement_process_swizzle or asset_process_swizzle:
        desired_swizzle_state = True

    if ps5_swizzle:
        if target_swizzle_verdict == "likely_swizzled_input":
            reason = (
                f" (근거: {target_swizzle_source})"
                if lang == "ko" and target_swizzle_source
                else (
                    f" (source: {target_swizzle_source})"
                    if target_swizzle_source
                    else ""
                )
            )
            if lang == "ko":
                _log_console(
                    f"  PS5 swizzle 감지: 대상 Atlas가 swizzled 상태로 판별되었습니다.{reason}"
                )
            else:
                _log_console(
                    f"  PS5 swizzle detect: target atlas is likely swizzled.{reason}"
                )
        elif target_swizzle_verdict == "likely_linear_input":
            reason = (
                f" (근거: {target_swizzle_source})"
                if lang == "ko" and target_swizzle_source
                else (
                    f" (source: {target_swizzle_source})"
                    if target_swizzle_source
                    else ""
                )
            )
            if lang == "ko":
                _log_console(
                    f"  PS5 swizzle 감지: 대상 Atlas가 선형(linear) 상태로 판별되었습니다.{reason}"
                )
            else:
                _log_console(
                    f"  PS5 swizzle detect: target atlas is likely linear.{reason}"
                )
        elif replacement_swizzle_hint:
            if lang == "ko":
                _log_console(
                    "  PS5 swizzle 힌트: JSON swizzle=yes 값을 기준으로 swizzle 적용합니다."
                )
            else:
                _log_console(
                    "  PS5 swizzle hint: applying swizzle based on JSON swizzle=yes."
                )
        elif lang == "ko":
            _log_console(
                "  PS5 swizzle 감지: inconclusive, 교체 Atlas 원본 상태를 유지합니다."
            )
        else:
            _log_console(
                "  PS5 swizzle detect: inconclusive, keeping replacement atlas state."
            )
    elif replacement_process_swizzle:
        if lang == "ko":
            _log_console(
                "  process_swizzle=True: 교체 Atlas를 swizzle 상태로 변환합니다."
            )
        else:
            _log_console(
                "  process_swizzle=True: converting replacement atlas to swizzled state."
            )

    _log_debug(
        f"[replace_texture_plan] file={assets_file_name} assets={target_assets_name} "
        f"path_id={target_path_id} source_swizzled={source_swizzled} "
        f"target_swizzle_verdict={target_swizzle_verdict} "
        f"target_swizzle_source={target_swizzle_source} "
        f"desired_swizzle={desired_swizzle_state}"
    )

    atlas_for_write = source_atlas
    if desired_swizzle_state != source_swizzled:
        try:
            if desired_swizzle_state:
                atlas_for_write = apply_ps5_swizzle_to_image(source_atlas)
            else:
                atlas_for_write = apply_ps5_unswizzle_to_image(source_atlas)
            if atlas_for_write is not source_atlas:
                owned_images.append(atlas_for_write)
        except Exception as swizzle_error:
            atlas_for_write = source_atlas
            if lang == "ko":
                _log_console(
                    f"  경고: PS5 swizzle 변환 실패, 원본 Atlas를 사용합니다. ({swizzle_error})"
                )
            else:
                _log_console(
                    f"  Warning: PS5 swizzle transform failed; using original atlas. ({swizzle_error})"
                )

    if preview_export:
        preview_image = atlas_for_write
        if ps5_swizzle and desired_swizzle_state:
            try:
                preview_image = apply_ps5_unswizzle_to_image(atlas_for_write)
                if preview_image is not atlas_for_write:
                    owned_images.append(preview_image)
            except Exception as preview_unswizzle_error:
                preview_image = atlas_for_write
                if lang == "ko":
                    _log_console(
                        "  경고: preview unswizzle 실패, 저장 상태 Atlas 그대로 미리보기를 저장합니다. "
                        f"({preview_unswizzle_error})"
                    )
                else:
                    _log_console(
                        "  Warning: preview unswizzle failed; saving preview from stored atlas state. "
                        f"({preview_unswizzle_error})"
                    )
        _save_swizzle_preview(
            preview_image,
            preview_enabled=preview_export,
            preview_root=preview_root,
            assets_file_name=assets_file_name,
            assets_name=target_assets_name,
            atlas_path_id=int(target_path_id),
            font_name=font_name,
            target_swizzled=bool(desired_swizzle_state),
            lang=lang,
        )
        preview_sdf_data = texture_plan.get("preview_sdf_data")
        if isinstance(preview_sdf_data, dict):
            _save_glyph_crop_previews(
                preview_image,
                preview_enabled=preview_export,
                preview_root=preview_root,
                assets_file_name=assets_file_name,
                assets_name=target_assets_name,
                atlas_path_id=int(target_path_id),
                font_name=font_name,
                sdf_data=preview_sdf_data,
                lang=lang,
            )

    return {
        "replacement_image": atlas_for_write,
        # KR: Alpha8 raw 저장에는 자동 판정값이 아니라 강제 옵션까지 반영된
        #     최종 저장 상태가 필요합니다.
        # EN: Alpha8 raw encoding needs the final storage state, including
        #     process_swizzle overrides, rather than only the detector verdict.
        "target_swizzled_state": bool(desired_swizzle_state),
        "replacement_linear_source": atlas_linear_for_alpha8,
        "metadata_size": (
            int(atlas_metadata_width),
            int(atlas_metadata_height),
        ),
        "_owned_images": owned_images,
    }


def _image_to_alpha8_bytes(image: Image.Image) -> tuple[bytes, int, int]:
    """KR: Pillow 이미지를 Alpha8 raw bytes로 변환합니다.
    EN: Convert a Pillow image to Alpha8 raw bytes.
    """
    if image.mode in {"RGBA", "LA"}:
        alpha = image.getchannel("A")
    elif image.mode == "L":
        alpha = image
    else:
        alpha = image.convert("L")
    return alpha.tobytes(), alpha.width, alpha.height


def _encode_alpha8_replacement_bytes(
    alpha_source: Image.Image,
    *,
    ps5_swizzle: bool,
    target_swizzled_state: bool | None,
) -> tuple[bytes, int, int, str]:
    """KR: Alpha8 교체 바이트를 타겟 swizzle 상태에 맞게 인코딩합니다.
    EN: Encode Alpha8 replacement bytes to match the target swizzle state.
    """
    if ps5_swizzle and target_swizzled_state is True:
        alpha_linear, aw, ah = _image_to_alpha8_bytes(alpha_source)
        alpha_linear_img = Image.frombytes("L", (int(aw), int(ah)), alpha_linear)
        alpha_swizzled_img = apply_ps5_swizzle_to_image(alpha_linear_img)
        alpha_raw, aw, ah = _image_to_alpha8_bytes(alpha_swizzled_img)
        return alpha_raw, aw, ah, "swizzled"

    if (not ps5_swizzle) or target_swizzled_state is False:
        alpha_raw, aw, ah = _image_to_alpha8_bytes(ImageOps.flip(alpha_source))
        return alpha_raw, aw, ah, "linear_flipped"

    alpha_raw, aw, ah = _image_to_alpha8_bytes(alpha_source)
    return alpha_raw, aw, ah, "direct"


def _apply_raster_texture_sampling_contract(texture: Any) -> bool:
    """Use the sampling metadata required by an antialiased base-level atlas."""
    changed = False
    texture_settings = getattr(texture, "m_TextureSettings", None)
    if texture_settings is None or not hasattr(texture_settings, "m_FilterMode"):
        raise RuntimeError("Texture2D has no writable filter-mode metadata.")
    if int(getattr(texture_settings, "m_FilterMode", -1) or 0) != 1:
        texture_settings.m_FilterMode = 1  # Bilinear
        changed = True
    if not any(hasattr(texture, field) for field in ("m_MipMap", "m_MipCount")):
        raise RuntimeError("Texture2D has no writable mip-level metadata.")
    for field_name, desired in (
        ("m_MipMap", False),
        ("m_MipCount", 1),
        ("m_StreamingMipmaps", False),
        ("m_StreamingMipmapsPriority", 0),
    ):
        if not hasattr(texture, field_name):
            continue
        current = getattr(texture, field_name)
        if current != desired:
            setattr(texture, field_name, desired)
            changed = True
    return changed


def _apply_raster_rgba32_storage(texture: Any, image: Image.Image) -> None:
    """Store raster coverage as white RGBA so full-color shaders can tint it."""
    set_image = getattr(texture, "set_image", None)
    if not callable(set_image):
        raise RuntimeError("Texture2D has no writable image encoder.")

    if "A" in image.getbands():
        alpha = image.getchannel("A")
    else:
        alpha = image.convert("L")
    rgba = Image.new("RGBA", image.size, (255, 255, 255, 255))
    try:
        rgba.putalpha(alpha)
        set_image(rgba, target_format=4, mipmap_count=1)  # RGBA32
    finally:
        rgba.close()
        if alpha is not image:
            alpha.close()

    try:
        texture_format = int(getattr(texture, "m_TextureFormat", -1) or -1)
        width = int(getattr(texture, "m_Width", 0) or 0)
        height = int(getattr(texture, "m_Height", 0) or 0)
        image_data = bytes(getattr(texture, "image_data", b"") or b"")
    except Exception as exc:
        raise RuntimeError("Could not verify RGBA32 raster atlas storage.") from exc
    if texture_format != 4 or width <= 0 or height <= 0:
        raise RuntimeError("Raster atlas encoder did not produce RGBA32 metadata.")
    if len(image_data) != width * height * 4:
        raise RuntimeError("Raster atlas encoder produced an invalid RGBA32 payload size.")


def build_replacement_lookup(
    replacements: dict[str, JsonDict],
) -> tuple[dict[tuple[str, str, str, int], str], set[str]]:
    """KR: 교체 JSON을 빠른 조회용 룩업 테이블로 변환합니다.
    (Type, File, assets_name, Path_ID) → font_name 매핑을 생성합니다.
    EN: Converts the replacement JSON into a fast-lookup table.
    Builds a (Type, File, assets_name, Path_ID) → font_name mapping.
    """
    lookup: dict[tuple[str, str, str, int], str] = {}
    files_to_process: set[str] = set()

    for info in replacements.values():
        replace_to = info.get("Replace_to")
        if not replace_to:
            continue

        file_name_raw = info.get("File")
        assets_name_raw = info.get("assets_name")
        path_id_raw = info.get("Path_ID")
        type_name_raw = info.get("Type")

        if not isinstance(file_name_raw, str) or not file_name_raw:
            continue
        if not isinstance(assets_name_raw, str) or not assets_name_raw:
            continue
        if not isinstance(type_name_raw, str) or not type_name_raw:
            continue
        if path_id_raw is None:
            continue

        try:
            path_id = int(path_id_raw)
        except (TypeError, ValueError):
            continue

        lookup[(type_name_raw, file_name_raw, assets_name_raw, path_id)] = str(
            replace_to
        ).strip()
        files_to_process.add(file_name_raw)

    return lookup, files_to_process


def load_replacement_mapping_file(json_file: str) -> dict[str, JsonDict]:
    with open(json_file, "r", encoding="utf-8") as f:
        loaded = json.load(f)
    if not isinstance(loaded, dict):
        raise ValueError("JSON root must be an object (dict).")
    fonts = loaded.get("fonts")
    if isinstance(fonts, dict):
        return cast(dict[str, JsonDict], fonts)
    return cast(dict[str, JsonDict], loaded)


def debug_parse_enabled() -> bool:
    """KR: 디버그 파싱 로그 활성화 여부를 반환합니다.
    EN: Returns whether debug parse logging is enabled.
    """
    return os.environ.get("UFR_DEBUG_PARSE", "").strip() == "1"


def debug_parse_log(message: str) -> None:
    """KR: 디버그 모드일 때만 파싱 로그를 출력합니다.
    EN: Outputs parse logs only when debug mode is active.
    """
    if debug_parse_enabled():
        _log_console(message)


def _log_scan_result_details(
    file_name: str, scanned: dict[str, list[JsonDict]]
) -> None:
    """KR: 스캔 결과를 파일/폰트 단위 DEBUG 로그로 남깁니다.
    EN: Logs scan results at file/font level as DEBUG output.
    """
    ttf_entries = list(scanned.get("ttf", []))
    sdf_entries = list(scanned.get("sdf", []))
    _log_debug(
        f"[scan_debug] file={file_name} ttf_count={len(ttf_entries)} sdf_count={len(sdf_entries)}"
    )

    for font_entry in ttf_entries:
        assets_name = str(font_entry.get("assets_name", ""))
        font_name = str(font_entry.get("name", ""))
        path_id = font_entry.get("path_id")
        _log_debug(
            f"[scan_debug] type=TTF file={file_name} assets={assets_name} path_id={path_id} name={font_name}"
        )

    for font_entry in sdf_entries:
        assets_name = str(font_entry.get("assets_name", ""))
        font_name = str(font_entry.get("name", ""))
        path_id = font_entry.get("path_id")
        swizzle = font_entry.get("swizzle")
        swizzle_text = f" swizzle={swizzle}" if swizzle is not None else ""
        _log_debug(
            f"[scan_debug] type=SDF file={file_name} assets={assets_name} path_id={path_id} name={font_name}{swizzle_text}"
        )


def _log_replacement_plan_details(
    file_name: str,
    replacement_mapping: dict[str, JsonDict],
) -> None:
    """KR: 파일별 교체 계획을 DEBUG 로그로 기록합니다.
    EN: Records the per-file replacement plan as DEBUG log.
    """
    if not replacement_mapping:
        _log_debug(f"[replace_plan] file={file_name} targets=0")
        return

    ttf_count = sum(
        1 for item in replacement_mapping.values() if item.get("Type") == "TTF"
    )
    sdf_count = sum(
        1 for item in replacement_mapping.values() if item.get("Type") == "SDF"
    )
    _log_debug(
        f"[replace_plan] file={file_name} targets={len(replacement_mapping)} ttf={ttf_count} sdf={sdf_count}"
    )

    for entry_key in sorted(replacement_mapping.keys()):
        entry = replacement_mapping[entry_key]
        type_name = str(entry.get("Type", ""))
        assets_name = str(entry.get("assets_name", ""))
        path_id = entry.get("Path_ID")
        source_name = str(entry.get("Name", ""))
        replace_to = str(entry.get("Replace_to", ""))
        force_raster = entry.get("force_raster")
        swizzle = entry.get("swizzle")
        process_swizzle = entry.get("process_swizzle")
        extra_flags = ""
        if (
            force_raster is not None
            or swizzle is not None
            or process_swizzle is not None
        ):
            extra_flags = (
                f" force_raster={force_raster} swizzle={swizzle} "
                f"process_swizzle={process_swizzle}"
            )
        _log_debug(
            f"[replace_plan] type={type_name} file={file_name} assets={assets_name} path_id={path_id} "
            f"name={source_name} replace_to={replace_to}{extra_flags}"
        )


def _normalize_assets_basename(value: Any) -> str | None:
    """KR: 에셋 경로에서 파일명(basename)만 정규화하여 반환합니다.
    EN: Normalizes and returns only the filename (basename) from an asset path.
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    normalized = text.replace("\\", "/")
    name = os.path.basename(normalized)
    return name or None


def _normalize_asset_lookup_path(value: Any) -> str | None:
    """KR: 에셋 조회용 경로를 정규화합니다. archive://, file:// 접두사를 제거하고 소문자로 변환합니다.
    EN: Normalizes the asset lookup path. Strips archive://, file:// prefixes and converts to lowercase.
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    normalized = text.replace("\\", "/")
    lowered = normalized.lower()
    for prefix in ("archive://", "archive:/", "file://"):
        if lowered.startswith(prefix):
            normalized = normalized[len(prefix) :]
            lowered = normalized.lower()
            break
    while normalized.startswith("/"):
        normalized = normalized[1:]
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = re.sub(r"/{2,}", "/", normalized).strip()
    return normalized.lower() if normalized else None


def _normalize_asset_file_key(path: Any) -> str | None:
    """KR: 에셋 파일 경로를 절대경로 기반의 정규화된 키로 변환합니다.
    EN: Converts an asset file path to a normalized key based on its absolute path.
    """
    text = str(path).strip() if path is not None else ""
    if not text:
        return None
    return os.path.normcase(os.path.abspath(text))


def _build_asset_file_index(
    all_assets_files: list[str],
    data_path: str,
) -> dict[str, Any]:
    """KR: 모든 에셋 파일 목록으로부터 상대경로/basename 기반 인덱스를 구축합니다.
    EN: Builds a relative-path/basename-based index from the full list of asset files.
    """
    data_root = os.path.abspath(data_path)
    path_by_key: dict[str, str] = {}
    relpath_to_keys: dict[str, list[str]] = {}
    basename_to_keys: dict[str, list[str]] = {}
    relpath_by_key: dict[str, str] = {}
    basename_by_key: dict[str, str] = {}

    for candidate_path in sorted(all_assets_files):
        key = _normalize_asset_file_key(candidate_path)
        if not key:
            continue
        abs_path = os.path.abspath(candidate_path)
        rel_path = os.path.relpath(abs_path, data_root).replace("\\", "/").lower()
        basename = os.path.basename(abs_path).lower()
        path_by_key[key] = abs_path
        relpath_by_key[key] = rel_path
        basename_by_key[key] = basename
        relpath_to_keys.setdefault(rel_path, []).append(key)
        basename_to_keys.setdefault(basename, []).append(key)

    return {
        "data_root": data_root,
        "path_by_key": path_by_key,
        "relpath_to_keys": relpath_to_keys,
        "basename_to_keys": basename_to_keys,
        "relpath_by_key": relpath_by_key,
        "basename_by_key": basename_by_key,
        # Populated lazily only when an external CAB name cannot be resolved
        # from outer filenames. Addressables commonly name the outer bundle by
        # a content hash while PPtr externals refer to its inner CAB name.
        "internal_name_to_keys": {},
        "internal_name_index_complete": False,
    }


def _ensure_internal_asset_name_index(asset_file_index: dict[str, Any]) -> None:
    """Index inner SerializedFile names for hash-named AssetBundles once."""
    if bool(asset_file_index.get("internal_name_index_complete")):
        return

    path_by_key = cast(dict[str, str], asset_file_index.get("path_by_key", {}))
    internal_name_to_keys = cast(
        dict[str, list[str]],
        asset_file_index.setdefault("internal_name_to_keys", {}),
    )

    for outer_key, outer_path in path_by_key.items():
        if _read_bundle_signature(outer_path, BUNDLE_SIGNATURES) not in BUNDLE_SIGNATURES:
            continue
        env = None
        try:
            env = load_unitypy(outer_path)
            roots = getattr(env, "files", None)
            stack = list(roots.values()) if isinstance(roots, dict) else []
            primary = getattr(env, "file", None)
            if primary is not None:
                stack.append(primary)
            seen_items: set[int] = set()
            seen_names: set[str] = set()
            while stack:
                item = stack.pop()
                if item is None or id(item) in seen_items:
                    continue
                seen_items.add(id(item))
                item_name = _normalize_assets_basename(getattr(item, "name", None))
                if item_name:
                    normalized_name = item_name.lower()
                    if normalized_name not in seen_names:
                        seen_names.add(normalized_name)
                        keys = internal_name_to_keys.setdefault(normalized_name, [])
                        if outer_key not in keys:
                            keys.append(outer_key)
                children = getattr(item, "files", None)
                if isinstance(children, dict):
                    for child_name, child in children.items():
                        normalized_child = _normalize_assets_basename(child_name)
                        if normalized_child:
                            lowered_child = normalized_child.lower()
                            if lowered_child not in seen_names:
                                seen_names.add(lowered_child)
                                keys = internal_name_to_keys.setdefault(
                                    lowered_child,
                                    [],
                                )
                                if outer_key not in keys:
                                    keys.append(outer_key)
                        stack.append(child)
        except Exception as exc:
            _log_debug(
                f"[asset_index] inner-name scan failed: path={outer_path} "
                f"error={type(exc).__name__}: {exc}"
            )
        finally:
            close_unitypy_env(env)
            env = None
            gc.collect()

    for keys in internal_name_to_keys.values():
        keys.sort()
    asset_file_index["internal_name_index_complete"] = True


def _extract_external_assets_name(external_ref: Any) -> str | None:
    """KR: 외부 참조 객체에서 에셋 이름(basename)을 추출합니다.
    EN: Extracts the asset name (basename) from an external reference object.
    """
    if external_ref is None:
        return None

    candidates: list[Any] = []
    if isinstance(external_ref, dict):
        candidates.extend(
            [
                external_ref.get("path"),
                external_ref.get("pathName"),
                external_ref.get("name"),
                external_ref.get("fileName"),
                external_ref.get("asset_name"),
                external_ref.get("assetPath"),
            ]
        )
    else:
        for attr in (
            "path",
            "pathName",
            "name",
            "fileName",
            "asset_name",
            "assetPath",
        ):
            candidates.append(getattr(external_ref, attr, None))

    for candidate in candidates:
        name = _normalize_assets_basename(candidate)
        if name:
            return name
    return None


def _extract_external_assets_candidates(external_ref: Any) -> list[str]:
    """KR: 외부 참조 객체에서 가능한 모든 에셋 경로/이름 후보를 추출합니다.
    EN: Extracts all possible asset path/name candidates from an external reference object.
    """
    if external_ref is None:
        return []

    raw_candidates: list[Any] = []
    if isinstance(external_ref, dict):
        raw_candidates.extend(
            [
                external_ref.get("path"),
                external_ref.get("pathName"),
                external_ref.get("name"),
                external_ref.get("fileName"),
                external_ref.get("asset_name"),
                external_ref.get("assetPath"),
            ]
        )
    else:
        for attr in (
            "path",
            "pathName",
            "name",
            "fileName",
            "asset_name",
            "assetPath",
        ):
            raw_candidates.append(getattr(external_ref, attr, None))

    resolved: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        normalized_path = _normalize_asset_lookup_path(candidate)
        if normalized_path and normalized_path not in seen:
            seen.add(normalized_path)
            resolved.append(normalized_path)
        normalized_name = _normalize_assets_basename(candidate)
        if normalized_name:
            lowered_name = normalized_name.lower()
            if lowered_name not in seen:
                seen.add(lowered_name)
                resolved.append(lowered_name)
    return resolved


def _resolve_external_ref(source_assets_file: Any, file_id: int) -> Any:
    """KR: FileID를 사용하여 소스 에셋 파일의 externals 목록에서 외부 참조를 조회합니다. FileID=0은 같은 파일, FileID>0은 externals 리스트의 1-based 인덱스입니다.
    EN: Looks up an external reference from the source asset file's externals list using FileID. FileID=0 means the same file; FileID>0 is a 1-based index into the externals list.
    """
    try:
        resolved_file_id = int(file_id or 0)
    except Exception:
        resolved_file_id = 0

    if resolved_file_id == 0:
        return None

    externals = getattr(source_assets_file, "externals", None)
    if externals is None:
        externals = getattr(source_assets_file, "m_Externals", None)

    if isinstance(externals, dict):
        external_ref = externals.get(resolved_file_id)
        if external_ref is None:
            external_ref = externals.get(resolved_file_id - 1)
        return external_ref

    if isinstance(externals, (list, tuple)):
        ext_index = resolved_file_id - 1
        if 0 <= ext_index < len(externals):
            return externals[ext_index]
    return None


def _resolve_assets_name_from_file_id(source_assets_file: Any, file_id: int) -> str | None:
    """KR: FileID로부터 대상 에셋 파일 이름을 확인합니다. FileID=0이면 현재 파일 이름을 반환합니다.
    EN: Resolves the target asset file name from a FileID. Returns the current file name if FileID=0.
    """
    try:
        resolved_file_id = int(file_id or 0)
    except Exception:
        resolved_file_id = 0

    if resolved_file_id == 0:
        return _normalize_assets_basename(getattr(source_assets_file, "name", ""))

    externals = getattr(source_assets_file, "externals", None)
    if externals is None:
        externals = getattr(source_assets_file, "m_Externals", None)

    external_ref = _resolve_external_ref(source_assets_file, resolved_file_id)
    if externals is None:
        return None
    return _extract_external_assets_name(external_ref)


def _resolve_target_assets_name(
    source_assets_file: Any,
    current_assets_name: str,
    file_id: int,
) -> str | None:
    """KR: FileID 기반으로 대상 에셋 이름을 결정합니다. FileID=0이면 현재 에셋 이름을 그대로 반환합니다.
    EN: Determines the target asset name based on FileID. Returns the current asset name as-is if FileID=0.
    """
    try:
        resolved_file_id = int(file_id or 0)
    except Exception:
        resolved_file_id = 0
    if resolved_file_id == 0:
        return str(current_assets_name)
    return _resolve_assets_name_from_file_id(source_assets_file, resolved_file_id)


def _material_main_texture_ref(material: Any) -> tuple[int, int] | None:
    """Read a Material's serialized _MainTex PPtr without dereferencing it."""
    saved_props = getattr(material, "m_SavedProperties", None)
    tex_envs = getattr(saved_props, "m_TexEnvs", None)
    if not isinstance(tex_envs, list):
        return None
    for entry in tex_envs:
        if not (
            isinstance(entry, (list, tuple))
            and len(entry) >= 2
            and str(entry[0]) == "_MainTex"
        ):
            continue
        tex_env = entry[1]
        tex_ref = (
            tex_env.get("m_Texture")
            if isinstance(tex_env, dict)
            else getattr(tex_env, "m_Texture", None)
        )
        if isinstance(tex_ref, dict):
            file_id = int(tex_ref.get("m_FileID", 0) or 0)
            path_id = int(tex_ref.get("m_PathID", 0) or 0)
        else:
            file_id = int(getattr(tex_ref, "m_FileID", 0) or 0)
            path_id = int(getattr(tex_ref, "m_PathID", 0) or 0)
        return file_id, path_id
    return None


def _set_material_main_texture_ref(
    material: Any,
    file_id: int,
    path_id: int,
) -> bool:
    """Retarget a serialized _MainTex PPtr while preserving its container shape."""
    saved_props = getattr(material, "m_SavedProperties", None)
    tex_envs = getattr(saved_props, "m_TexEnvs", None)
    if not isinstance(tex_envs, list):
        return False
    for entry in tex_envs:
        if not (
            isinstance(entry, (list, tuple))
            and len(entry) >= 2
            and str(entry[0]) == "_MainTex"
        ):
            continue
        tex_env = entry[1]
        tex_ref = (
            tex_env.get("m_Texture")
            if isinstance(tex_env, dict)
            else getattr(tex_env, "m_Texture", None)
        )
        if isinstance(tex_ref, dict):
            old_ref = (
                int(tex_ref.get("m_FileID", 0) or 0),
                int(tex_ref.get("m_PathID", 0) or 0),
            )
            tex_ref["m_FileID"] = int(file_id)
            tex_ref["m_PathID"] = int(path_id)
            return old_ref != (int(file_id), int(path_id))
        if tex_ref is not None:
            old_ref = (
                int(getattr(tex_ref, "m_FileID", 0) or 0),
                int(getattr(tex_ref, "m_PathID", 0) or 0),
            )
            setattr(tex_ref, "m_FileID", int(file_id))
            setattr(tex_ref, "m_PathID", int(path_id))
            return old_ref != (int(file_id), int(path_id))
        return False
    return False


def _find_pptr_file_id_for_target(
    source_assets_file: Any,
    current_file_key: str,
    target_outer_file_key: str,
    target_assets_name: str,
    *,
    source_bundle_signature: str | None,
    asset_file_index: dict[str, Any] | None,
) -> int | None:
    """Find an existing FileID that addresses an exact outer/inner file pair."""
    normalized_target_outer = (
        _normalize_asset_file_key(target_outer_file_key) or target_outer_file_key
    )
    current_assets_name = _normalize_assets_basename(
        getattr(source_assets_file, "name", "")
    )
    if (
        (_normalize_asset_file_key(current_file_key) or current_file_key)
        == normalized_target_outer
        and current_assets_name
        and current_assets_name.lower()
        == str(target_assets_name).lower()
    ):
        return 0

    externals = getattr(source_assets_file, "externals", None)
    if externals is None:
        externals = getattr(source_assets_file, "m_Externals", None)
    if not isinstance(externals, (list, tuple)):
        return None
    for file_id in range(1, len(externals) + 1):
        candidate_assets_name = _resolve_assets_name_from_file_id(
            source_assets_file,
            file_id,
        )
        if not candidate_assets_name or (
            candidate_assets_name.lower() != str(target_assets_name).lower()
        ):
            continue
        candidate_outer = _resolve_target_outer_file_key(
            current_file_key,
            source_assets_file,
            file_id,
            candidate_assets_name,
            source_bundle_signature=source_bundle_signature,
            asset_file_index=asset_file_index,
        )
        if (
            candidate_outer
            and (_normalize_asset_file_key(candidate_outer) or candidate_outer)
            == normalized_target_outer
        ):
            return file_id
    return None


def _resolve_material_main_texture_key(
    source_assets_file: Any,
    current_assets_name: str,
    material: Any,
) -> str | None:
    """Resolve a Material's _MainTex reference across asset files."""
    ref = _material_main_texture_ref(material)
    if ref is None:
        return None
    file_id, path_id = ref
    if path_id == 0:
        return None
    target_assets_name = _resolve_target_assets_name(
        source_assets_file,
        current_assets_name,
        file_id,
    )
    if not target_assets_name:
        return None
    return _make_assets_object_key(target_assets_name, path_id)


def _make_outer_assets_object_key(
    outer_file_key: str,
    assets_name: str,
    path_id: int,
) -> str:
    normalized_outer = _normalize_asset_file_key(outer_file_key) or str(outer_file_key)
    return f"{normalized_outer}|{_make_assets_object_key(assets_name, path_id)}"


def _material_patch_completion_key(
    material_identity: str,
    *,
    direct: bool,
) -> str:
    """Distinguish a direct style patch from an atlas-linked contract patch."""
    role = "direct" if direct else "linked"
    return f"{role}|{material_identity}"


def _material_patch_was_completed(
    completed: set[str],
    material_identity: str,
    *,
    direct: bool,
) -> bool:
    """Return whether an equal-or-stronger Material patch already succeeded."""
    # Bare identities were emitted before completion roles were introduced.
    # Treat them as the stronger direct completion for caller compatibility.
    if material_identity in completed:
        return True
    direct_key = _material_patch_completion_key(material_identity, direct=True)
    if direct:
        return direct_key in completed
    linked_key = _material_patch_completion_key(material_identity, direct=False)
    return direct_key in completed or linked_key in completed


def _resolve_material_main_texture_identity(
    source_assets_file: Any,
    current_assets_name: str,
    current_file_key: str,
    material: Any,
    *,
    source_bundle_signature: str | None,
    asset_file_index: dict[str, Any] | None,
) -> str | None:
    """Resolve _MainTex as (outer file, SerializedFile, signed PathID)."""
    ref = _material_main_texture_ref(material)
    if ref is None:
        return None
    file_id, path_id = ref
    if path_id == 0:
        return None
    target_assets_name = _resolve_target_assets_name(
        source_assets_file,
        current_assets_name,
        file_id,
    )
    if not target_assets_name:
        return None
    target_outer_key = _resolve_target_outer_file_key(
        current_file_key,
        source_assets_file,
        file_id,
        target_assets_name,
        source_bundle_signature=source_bundle_signature,
        asset_file_index=asset_file_index,
    )
    if not target_outer_key:
        return None
    return _make_outer_assets_object_key(
        target_outer_key,
        target_assets_name,
        path_id,
    )


def _collect_asset_file_index_matches(
    asset_file_index: dict[str, Any] | None,
    reference: Any,
) -> list[str]:
    """KR: 에셋 파일 인덱스에서 참조 문자열과 일치하는 모든 키를 수집합니다.
    EN: Collects all keys from the asset file index that match the reference string.
    """
    if not isinstance(asset_file_index, dict):
        return []

    normalized_reference = _normalize_asset_lookup_path(reference)
    if not normalized_reference:
        normalized_reference = _normalize_assets_basename(reference)
        if normalized_reference:
            normalized_reference = normalized_reference.lower()
    if not normalized_reference:
        return []

    relpath_to_keys = cast(
        dict[str, list[str]],
        asset_file_index.get("relpath_to_keys", {}),
    )
    basename_to_keys = cast(
        dict[str, list[str]],
        asset_file_index.get("basename_to_keys", {}),
    )
    relpath_by_key = cast(dict[str, str], asset_file_index.get("relpath_by_key", {}))

    matches: list[str] = []
    seen: set[str] = set()

    def _append_match(match_key: str) -> None:
        if match_key and match_key not in seen:
            seen.add(match_key)
            matches.append(match_key)

    for match_key in relpath_to_keys.get(normalized_reference, []):
        _append_match(match_key)

    if not matches and "/" in normalized_reference:
        suffix = "/" + normalized_reference
        for match_key, rel_path in relpath_by_key.items():
            if rel_path == normalized_reference or rel_path.endswith(suffix):
                _append_match(match_key)

    basename = os.path.basename(normalized_reference)
    for match_key in basename_to_keys.get(basename, []):
        _append_match(match_key)

    if not matches:
        _ensure_internal_asset_name_index(asset_file_index)
        internal_name_to_keys = cast(
            dict[str, list[str]],
            asset_file_index.get("internal_name_to_keys", {}),
        )
        for match_key in internal_name_to_keys.get(basename, []):
            _append_match(match_key)

    return matches


def _choose_asset_file_match(
    asset_file_index: dict[str, Any] | None,
    matches: list[str],
    *,
    current_file_key: str | None,
    reference_desc: str,
) -> str | None:
    """KR: 여러 일치 항목 중 하나를 선택합니다. 같은 디렉토리의 유일한 형제 파일만 허용하며, 모호한 경우 안전하게 거부합니다.
    EN: Selects one match from multiple candidates. Only a unique sibling is accepted; ambiguous matches are rejected safely.
    """
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    if current_file_key and isinstance(asset_file_index, dict):
        path_by_key = cast(dict[str, str], asset_file_index.get("path_by_key", {}))
        current_path = path_by_key.get(current_file_key)
        if current_path:
            current_dir = os.path.dirname(current_path)
            sibling_matches = [
                match_key
                for match_key in matches
                if os.path.dirname(path_by_key.get(match_key, "")) == current_dir
            ]
            if len(sibling_matches) == 1:
                return sibling_matches[0]
    _log_warning(
        f"[asset_path_ambiguous] reference={reference_desc} match_count={len(matches)} "
        "skipped=True"
    )
    return None


def _resolve_target_outer_file_key(
    current_file_key: str,
    source_assets_file: Any,
    file_id: int,
    target_assets_name: str | None,
    *,
    source_bundle_signature: str | None,
    asset_file_index: dict[str, Any] | None,
) -> str | None:
    """KR: FileID와 에셋 이름으로 실제 대상 outer 파일 키를 확인합니다.
    EN: Resolve the actual target outer-file key from FileID and asset name.
    """
    try:
        resolved_file_id = int(file_id or 0)
    except Exception:
        resolved_file_id = 0
    if resolved_file_id == 0:
        return str(current_file_key)

    external_ref = _resolve_external_ref(source_assets_file, resolved_file_id)
    candidates = _extract_external_assets_candidates(external_ref)
    if target_assets_name:
        normalized_assets_name = _normalize_assets_basename(target_assets_name)
        if normalized_assets_name:
            candidates.append(normalized_assets_name.lower())

    if source_bundle_signature in BUNDLE_SIGNATURES:
        environment = getattr(source_assets_file, "environment", None)
        roots = getattr(environment, "files", None)
        stack = list(roots.values()) if isinstance(roots, dict) else []
        internal_names: set[str] = set()
        seen: set[int] = set()
        while stack:
            item = stack.pop()
            if item is None or id(item) in seen:
                continue
            seen.add(id(item))
            item_name = _normalize_assets_basename(getattr(item, "name", None))
            if item_name:
                internal_names.add(item_name.lower())
            children = getattr(item, "files", None)
            if isinstance(children, dict):
                for child_name, child in children.items():
                    normalized_child = _normalize_assets_basename(child_name)
                    if normalized_child:
                        internal_names.add(normalized_child.lower())
                    stack.append(child)
        if any(
            _normalize_assets_basename(candidate).lower() in internal_names
            for candidate in candidates
            if _normalize_assets_basename(candidate)
        ):
            return str(current_file_key)

    for candidate in candidates:
        matches = _collect_asset_file_index_matches(asset_file_index, candidate)
        chosen = _choose_asset_file_match(
            asset_file_index,
            matches,
            current_file_key=current_file_key,
            reference_desc=str(candidate),
        )
        if chosen:
            return chosen
    return None


def _validate_shared_atlas_owner_records(records: list[JsonDict]) -> None:
    """Reject partial or conflicting replacement of FontAssets sharing an atlas."""
    selected_lookup_matches: dict[tuple[str, str, str, int], set[str]] = {}
    owners_by_atlas: dict[str, list[JsonDict]] = {}

    for record in records:
        atlas_identity = str(record.get("atlas_identity", ""))
        owner_identity = str(record.get("owner_identity", ""))
        if not atlas_identity or not owner_identity:
            continue
        owners_by_atlas.setdefault(atlas_identity, []).append(record)

        replacement_font = str(record.get("replacement_font", "")).strip()
        lookup_key = record.get("lookup_key")
        if replacement_font and isinstance(lookup_key, tuple) and len(lookup_key) == 4:
            selected_lookup_matches.setdefault(lookup_key, set()).add(owner_identity)

    ambiguous_targets = [
        (lookup_key, owner_ids)
        for lookup_key, owner_ids in selected_lookup_matches.items()
        if len(owner_ids) > 1
    ]
    if ambiguous_targets:
        lookup_key, owner_ids = ambiguous_targets[0]
        raise ValueError(
            "An SDF replacement target matches multiple outer asset files: "
            f"{lookup_key!r} -> {sorted(owner_ids)}. Use an unambiguous asset file."
        )

    for atlas_identity, atlas_records in owners_by_atlas.items():
        selected = [
            record
            for record in atlas_records
            if str(record.get("replacement_font", "")).strip()
        ]
        if not selected:
            continue

        unselected = [
            record
            for record in atlas_records
            if not str(record.get("replacement_font", "")).strip()
        ]
        if unselected:
            selected_labels = sorted(
                {str(record.get("owner_label", "")) for record in selected}
            )
            unselected_labels = sorted(
                {str(record.get("owner_label", "")) for record in unselected}
            )
            raise ValueError(
                "Unsafe partial replacement: the atlas is shared by selected and "
                f"unselected TMP FontAssets ({atlas_identity}). Selected: "
                f"{selected_labels}; unselected: {unselected_labels}. Select every "
                "owner of the shared atlas or leave all of them unchanged."
            )

        replacement_names = {
            str(record.get("replacement_font", "")).strip().casefold()
            for record in selected
        }
        if len(replacement_names) > 1:
            owner_targets = sorted(
                {
                    f"{record.get('owner_label', '')} -> "
                    f"{str(record.get('replacement_font', '')).strip()}"
                    for record in selected
                }
            )
            raise ValueError(
                "TMP FontAssets sharing one atlas cannot be replaced with different "
                f"fonts ({atlas_identity}): {owner_targets}"
            )


def _coerce_monoscript_identity(script: Any) -> tuple[str, str, str]:
    """Validate and normalize the serialized identity of a MonoScript."""
    raw_namespace = getattr(script, "m_Namespace", None)
    raw_class_name = getattr(script, "m_ClassName", None)
    raw_assembly_name = getattr(script, "m_AssemblyName", None)
    if raw_namespace is None:
        raise ValueError("MonoScript namespace is unavailable")
    if raw_class_name is None or not str(raw_class_name).strip():
        raise ValueError("MonoScript class name is unavailable")
    if raw_assembly_name is None or not str(raw_assembly_name).strip():
        raise ValueError("MonoScript assembly name is unavailable")
    return (
        str(raw_namespace),
        str(raw_class_name),
        str(raw_assembly_name),
    )


def _read_monobehaviour_script_identity(
    obj: Any,
    *,
    current_outer_key: str | None = None,
    source_bundle_signature: str | None = None,
    asset_file_index: dict[str, Any] | None = None,
    identity_cache: dict[tuple[str, str, int], tuple[str, str, str]] | None = None,
) -> tuple[str, str, str]:
    """Read script identity without parsing a MonoBehaviour's custom payload."""
    parse_head = getattr(obj, "parse_monobehaviour_head", None)
    if not callable(parse_head):
        raise ValueError("MonoBehaviour header parser is unavailable")

    header = parse_head()
    script_ref = getattr(header, "m_Script", None)
    if script_ref is None:
        raise ValueError("MonoBehaviour header has no MonoScript reference")
    try:
        script_path_id = int(getattr(script_ref, "m_PathID"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("MonoScript reference has no valid PathID") from exc
    if script_path_id == 0:
        raise ValueError("MonoScript reference is null")
    try:
        script_file_id = int(getattr(script_ref, "m_FileID", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("MonoScript reference has no valid FileID") from exc

    read_script = getattr(script_ref, "read", None)
    if not callable(read_script):
        read_script = getattr(script_ref, "deref_parse_as_object", None)
    if not callable(read_script):
        raise ValueError("MonoScript reference cannot be resolved")
    source_assets_file = getattr(obj, "assets_file", None)
    if script_file_id == 0:
        local_key = (
            _normalize_asset_file_key(current_outer_key) or "",
            str(getattr(source_assets_file, "name", "")).lower(),
            script_path_id,
        )
        if identity_cache is not None and current_outer_key and local_key in identity_cache:
            return identity_cache[local_key]
        try:
            identity = _coerce_monoscript_identity(read_script())
        except Exception as exc:
            raise ValueError("MonoScript reference could not be resolved") from exc
        if identity_cache is not None and current_outer_key:
            identity_cache[local_key] = identity
        return identity

    # UnityPy's generic external PPtr dereference may select the first file
    # with a matching basename.  Resolve every external script through the
    # exact outer bundle, inner SerializedFile, signed PathID, and ClassID.
    if (
        source_assets_file is None
        or not current_outer_key
        or not isinstance(asset_file_index, dict)
    ):
        raise ValueError("External MonoScript resolution context is unavailable")

    source_assets_name = str(getattr(source_assets_file, "name", ""))
    target_assets_name = _resolve_target_assets_name(
        source_assets_file,
        source_assets_name,
        script_file_id,
    )
    target_outer_key = _resolve_target_outer_file_key(
        current_outer_key,
        source_assets_file,
        script_file_id,
        target_assets_name,
        source_bundle_signature=source_bundle_signature,
        asset_file_index=asset_file_index,
    )
    if not target_assets_name or not target_outer_key:
        raise ValueError("External MonoScript asset file could not be located")

    cache_key = (
        _normalize_asset_file_key(target_outer_key) or str(target_outer_key),
        str(target_assets_name).lower(),
        script_path_id,
    )
    if identity_cache is not None and cache_key in identity_cache:
        return identity_cache[cache_key]

    path_by_key = cast(dict[str, str], asset_file_index.get("path_by_key", {}))
    target_path = path_by_key.get(cache_key[0])
    if not target_path:
        raise ValueError("External MonoScript outer file path is unavailable")

    target_env = None
    try:
        target_env = load_unitypy(target_path)
        matches = [
            candidate
            for candidate in target_env.objects
            if candidate.type.name == "MonoScript"
            and int(candidate.path_id) == script_path_id
            and str(candidate.assets_file.name).lower()
            == str(target_assets_name).lower()
        ]
        if len(matches) != 1:
            raise ValueError(
                "External MonoScript object resolution was ambiguous or missing"
            )
        identity = _coerce_monoscript_identity(matches[0].read())
        if identity_cache is not None:
            identity_cache[cache_key] = identity
        return identity
    finally:
        close_unitypy_env(target_env)
        target_env = None
        gc.collect()


def _is_tmp_fontasset_script_identity(identity: tuple[str, str, str]) -> bool:
    """Return whether a MonoScript is an official TMP or TextCore FontAsset."""
    namespace, class_name, _assembly_name = identity
    return (namespace, class_name) in {
        ("TMPro", "TMP_FontAsset"),
        ("UnityEngine.TextCore.Text", "FontAsset"),
    }


def _changed_ttf_replacements(
    env: Any,
    file_name: str,
    replacement_lookup: dict[tuple[str, str, str, int], str],
) -> dict[tuple[str, str, str, int], str]:
    changed = {}
    for obj in env.objects:
        if obj.type.name != "Font":
            continue
        key = ("TTF", file_name, str(obj.assets_file.name), int(obj.path_id))
        replacement = replacement_lookup.get(key)
        if not replacement:
            continue
        font_data = load_ttf_font_bytes(replacement)
        if font_data and bytes(_safe_parse_as_object(obj).m_FontData) != font_data:
            changed[key] = replacement
    return changed


class _FontDependencyResolver:
    def __init__(self, env, outer_key, source_signature, asset_file_index, transaction=None):
        self.environments = {outer_key: env}
        self.contexts = {id(obj.assets_file): (outer_key, source_signature) for obj in env.objects}
        self.asset_file_index = asset_file_index
        self.transaction = transaction
        self.primary_environment = env

    def __call__(self, owner, pointer):
        file_id, path_id = _atlas_ref_ids(pointer)
        if not path_id:
            return None
        if not file_id:
            return owner.assets_file.objects[path_id]
        outer_key, signature = self.contexts[id(owner.assets_file)]
        assets_name = _resolve_target_assets_name(owner.assets_file, str(owner.assets_file.name), file_id)
        target_outer = _resolve_target_outer_file_key(
            outer_key, owner.assets_file, file_id, assets_name,
            source_bundle_signature=signature, asset_file_index=self.asset_file_index,
        )
        if not target_outer or not assets_name:
            raise ValueError(f"Cannot resolve font dependency: {assets_name}|{path_id}")
        if target_outer not in self.environments:
            source_path = (self.asset_file_index or {}).get("path_by_key", {}).get(target_outer)
            if not source_path:
                raise ValueError(f"Missing outer file for font dependency: {assets_name}|{path_id}")
            original_path = self.transaction.original_path(source_path) if self.transaction else source_path
            dependency = load_unitypy(original_path)
            dependency.path = os.path.dirname(source_path)
            dependency.typetree_generator = self.primary_environment.typetree_generator
            self.environments[target_outer] = dependency
            dependency_signature = _read_bundle_signature(original_path, BUNDLE_SIGNATURES)
            self.contexts.update({
                id(obj.assets_file): (target_outer, dependency_signature) for obj in dependency.objects
            })
        matches = [obj for obj in self.environments[target_outer].objects
                   if str(obj.assets_file.name).casefold() == assets_name.casefold() and obj.path_id == path_id]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous font dependency: {assets_name}|{path_id}")
        return matches[0]


def _priority_source(obj, data, outer_key, source_signature, asset_file_index, ttf_replacements, resolve_ref=None):
    resolve_ref = resolve_ref or _deref
    source_ref = data.get("m_SourceFontFile")
    if not _atlas_ref_ids(source_ref)[1]:
        for pointer in data.get("m_FallbackFontAssetTable", []) or []:
            target = resolve_ref(obj, pointer)
            if target and str(target.peek_name()).startswith((f"{GENERATED_PREFIX}DYNAMIC__", f"{GENERATED_PREFIX}ORIGINAL__")):
                source_ref = target.parse_as_dict().get("m_SourceFontFile")
                break
    source_file_id, source_path_id = _atlas_ref_ids(source_ref)
    if not source_path_id:
        return None, source_ref
    assets_name = _resolve_target_assets_name(obj.assets_file, str(obj.assets_file.name), source_file_id)
    source_outer = _resolve_target_outer_file_key(
        outer_key, obj.assets_file, source_file_id, assets_name,
        source_bundle_signature=source_signature, asset_file_index=asset_file_index,
    )
    for key, value in ttf_replacements.items():
        if value and key[0] == "TTF" and source_outer and assets_name and (
            key[1].casefold(), key[2].casefold(), key[3]
        ) == (os.path.basename(source_outer).casefold(), assets_name.casefold(), source_path_id):
            if source_outer != outer_key:
                raise ValueError(
                    "Font priority cannot yet preserve a replaced source TTF in another outer file. "
                    "Use --no-font-priority only if the legacy replacement behavior is intended."
                )
            return (str(assets_name), int(source_path_id)), source_ref
    if not ttf_replacements.get(("SDF", os.path.basename(outer_key), str(obj.assets_file.name), int(obj.path_id))):
        return None, source_ref
    source = _deref(obj, source_ref) if source_outer == outer_key and hasattr(obj.assets_file, "objects") else None
    if source is not None and source_outer == outer_key:
        marker = f"{GENERATED_PREFIX}FONT__{source_path_id}"
        if any(candidate.type.name == "Font" and candidate.peek_name() == marker
               for candidate in source.assets_file.objects.values()):
            return (str(assets_name), int(source_path_id)), source_ref
    return None, source_ref


def _collect_font_priority_entries(env, outer_key, source_signature, asset_file_index, lookup, resolve_ref=None):
    resolve_ref = resolve_ref or _deref
    entries = []
    atlas_owners = []
    cache = {}
    file_name = os.path.basename(outer_key)
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        identity = _read_monobehaviour_script_identity(
            obj, current_outer_key=outer_key, source_bundle_signature=source_signature,
            asset_file_index=asset_file_index, identity_cache=cache,
        )
        if not _is_tmp_fontasset_script_identity(identity):
            continue
        data = obj.parse_as_dict()
        if str(data.get("m_Name", "")).startswith(GENERATED_PREFIX):
            continue
        source_key, source_ref = _priority_source(
            obj, data, outer_key, source_signature, asset_file_index, lookup, resolve_ref,
        )
        selected = lookup.get(("SDF", file_name, str(obj.assets_file.name), int(obj.path_id)))
        if selected or source_key:
            _fallback_key(data)
            entries.append((obj, data, source_key, source_ref))
        for pointer in _all_valid_atlas_refs(data):
            target = resolve_ref(obj, pointer)
            if target is None:
                raise ValueError("A TMP atlas dependency could not be resolved")
            owner_id = f"{obj.assets_file.name}|{obj.path_id}"
            atlas_owners.append({
                "atlas_identity": f"{id(target.assets_file)}|{target.path_id}",
                "owner_identity": owner_id,
                "owner_label": owner_id,
                "replacement_font": selected or (f"TTF priority {owner_id}" if source_key else ""),
            })
    _validate_shared_atlas_owner_records(atlas_owners)
    return entries


def _preflight_shared_atlas_owners(
    all_assets_files: list[str],
    replacement_lookup: dict[tuple[str, str, str, int], str],
    generator: TypeTreeGenerator | None,
    asset_file_index: dict[str, Any],
    *,
    freeze_dynamic: bool = False,
    font_priority: bool = True,
) -> None:
    """Read every TMP FontAsset and validate exact outer/CAB/PathID atlas ownership."""
    sdf_replacements = {
        key: value
        for key, value in replacement_lookup.items()
        if len(key) == 4 and key[0] == "SDF" and str(value).strip()
    }
    ttf_files = {key[1] for key in replacement_lookup if key[0] == "TTF"}
    changed_ttf: dict[tuple[str, str, str, int], str] = {}
    for outer_path in all_assets_files:
        if os.path.basename(outer_path) not in ttf_files:
            continue
        env = None
        try:
            env = load_unitypy(outer_path)
            changed_ttf.update(_changed_ttf_replacements(
                env, os.path.basename(outer_path), replacement_lookup,
            ))
        finally:
            close_unitypy_env(env)
    if not sdf_replacements and not changed_ttf:
        return

    records: list[JsonDict] = []
    parse_failures: list[str] = []
    script_identity_cache: dict[
        tuple[str, str, int], tuple[str, str, str]
    ] = {}
    for outer_path in all_assets_files:
        outer_key = _normalize_asset_file_key(outer_path)
        if not outer_key:
            raise ValueError(f"Could not normalize asset path: {outer_path}")
        source_signature = _read_bundle_signature(outer_path, BUNDLE_SIGNATURES)
        env = None
        try:
            env = load_unitypy(outer_path)
            env.typetree_generator = generator
            for obj in env.objects:
                if obj.type.name != "MonoBehaviour":
                    continue
                object_label = (
                    f"{outer_path}|{obj.assets_file.name}|{int(obj.path_id)}"
                )
                try:
                    script_identity = _read_monobehaviour_script_identity(
                        obj,
                        current_outer_key=outer_key,
                        source_bundle_signature=source_signature,
                        asset_file_index=asset_file_index,
                        identity_cache=script_identity_cache,
                    )
                except Exception as exc:
                    parse_failures.append(
                        f"{object_label} script identity "
                        f"({type(exc).__name__}: {exc})"
                    )
                    continue
                if not _is_tmp_fontasset_script_identity(script_identity):
                    continue

                try:
                    data = obj.parse_as_dict() if changed_ttf else _safe_parse_as_dict(obj)
                except Exception as exc:
                    parse_failures.append(
                        f"{object_label} TMP payload "
                        f"({type(exc).__name__}: {exc})"
                    )
                    continue

                unity_hint = str(
                    getattr(obj.assets_file, "unity_version", None) or ""
                )
                tmp_info = inspect_tmp_font_schema(
                    data,
                    unity_version=unity_hint or None,
                )
                if not tmp_info.get("is_tmp"):
                    parse_failures.append(
                        f"{object_label} TMP payload "
                        "(unrecognized TMP_FontAsset schema)"
                    )
                    continue
                if (
                    data.get("spriteSheet") is not None
                    or isinstance(data.get("m_SpriteCharacterTable"), list)
                    or isinstance(data.get("m_SpriteGlyphTable"), list)
                    or isinstance(data.get("spriteInfoList"), list)
                ):
                    continue

                if str(data.get("m_Name", "")).startswith(GENERATED_PREFIX):
                    continue
                priority_source = None
                if font_priority:
                    priority_source, _ = _priority_source(
                        obj, data, outer_key, source_signature, asset_file_index, changed_ttf,
                    )
                atlas_refs = _all_valid_atlas_refs(data)
                if not atlas_refs:
                    continue
                assets_name = str(obj.assets_file.name)
                path_id = int(obj.path_id)
                lookup_key = (
                    "SDF",
                    os.path.basename(outer_path),
                    assets_name,
                    path_id,
                )
                replacement_font = sdf_replacements.get(lookup_key, "")
                if priority_source and not replacement_font:
                    replacement_font = f"TTF priority {object_label}"
                owner_identity = _make_outer_assets_object_key(
                    outer_key,
                    assets_name,
                    path_id,
                )
                owner_label = (
                    f"{os.path.basename(outer_path)}|{assets_name}|"
                    f"{path_id}|{obj.peek_name()}"
                )

                for atlas_ref in atlas_refs:
                    atlas_file_id, atlas_path_id = _atlas_ref_ids(atlas_ref)
                    target_assets_name = _resolve_target_assets_name(
                        obj.assets_file,
                        assets_name,
                        atlas_file_id,
                    )
                    target_outer_key = _resolve_target_outer_file_key(
                        outer_key,
                        obj.assets_file,
                        atlas_file_id,
                        target_assets_name,
                        source_bundle_signature=source_signature,
                        asset_file_index=asset_file_index,
                    )
                    if not target_assets_name or not target_outer_key:
                        raise ValueError(
                            "Could not resolve a TMP atlas reference during shared-owner "
                            f"preflight: {owner_label} -> "
                            f"{atlas_file_id}:{atlas_path_id}"
                        )
                    records.append(
                        {
                            "atlas_identity": _make_outer_assets_object_key(
                                target_outer_key,
                                target_assets_name,
                                atlas_path_id,
                            ),
                            "owner_identity": owner_identity,
                            "owner_label": owner_label,
                            "lookup_key": lookup_key,
                            "replacement_font": replacement_font,
                        }
                    )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                f"Could not scan TMP atlas owners in {outer_path}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        finally:
            close_unitypy_env(env)
            env = None
            gc.collect()

    if parse_failures:
        preview = parse_failures[:5]
        suffix = "" if len(parse_failures) <= 5 else f" (+{len(parse_failures) - 5} more)"
        raise ValueError(
            "Shared-atlas safety preflight could not resolve every MonoBehaviour "
            "script identity or parse every TMP FontAsset payload; "
            "replacement was refused because an unseen TMP owner cannot be excluded: "
            f"{preview}{suffix}"
        )

    _validate_shared_atlas_owner_records(records)


def _make_assets_object_key(assets_name: str, path_id: int) -> str:
    """KR: 에셋 이름과 PathID를 결합하여 고유 객체 키 문자열을 생성합니다.
    EN: Creates a unique object key string by combining the asset name and PathID.
    """
    return f"{str(assets_name)}|{int(path_id)}"


def _lookup_patch_value(mapping: dict[str, Any], key: str) -> Any | None:
    """KR: 패치 맵에서 키를 조회합니다. 대소문자 구분 후 소문자 폴백을 시도합니다.
    EN: Looks up a key in the patch map. Tries case-sensitive first, then falls back to lowercase.
    """
    if key in mapping:
        return mapping[key]
    lowered = key.lower()
    if lowered in mapping:
        return mapping[lowered]
    return None


def _store_patch_value(mapping: dict[str, Any], key: str, value: Any) -> None:
    """KR: 패치 맵에 값을 저장합니다. 원본 키와 소문자 키 양쪽에 동시 저장합니다.
    EN: Stores a value in the patch map. Saves to both the original key and its lowercase variant.
    """
    lowered = key.lower()
    for existing_key in list(mapping):
        if str(existing_key).lower() == lowered:
            mapping[existing_key] = value
    mapping[key] = value
    mapping[lowered] = value


def _store_consistent_patch_value(
    mapping: dict[str, Any],
    key: str,
    value: Any,
    *,
    patch_kind: str,
    target_file_key: str,
    transaction: _DeferredPatchTransaction | None,
) -> tuple[Any | None, bool]:
    """Store a consistent plan and report whether this call inserted it."""
    existing = _lookup_patch_value(mapping, key)
    if existing is not None and _deferred_patch_fingerprint(
        patch_kind, existing
    ) != _deferred_patch_fingerprint(patch_kind, value):
        conflict = (
            f"kind={patch_kind} file={target_file_key} key={key} "
            "contains incompatible payloads"
        )
        _log_warning(f"[patch_plan_conflict] {conflict}")
        if transaction is not None:
            transaction.fail(conflict)
        return None, False
    retained_value = existing if existing is not None else value
    if transaction is not None and not transaction.register_plan(
        patch_kind,
        target_file_key,
        key,
        retained_value,
    ):
        return None, False
    if existing is not None and existing is not value:
        _cleanup_superseded_patch_payload(value, existing)
    _store_patch_value(mapping, key, retained_value)
    return retained_value, existing is None


def _copy_patch_bucket(
    patch_map: dict[str, dict[str, Any]] | None,
    file_key: str,
) -> dict[str, Any]:
    """KR: 패치 맵에서 파일 키에 해당하는 버킷을 복사하여 반환합니다.
    EN: Copies and returns the bucket corresponding to the file key from the patch map.
    """
    if not isinstance(patch_map, dict):
        return {}
    bucket = patch_map.get(str(file_key), {})
    return dict(bucket) if isinstance(bucket, dict) else {}


def _build_material_atlas_reconciliation_buckets(
    file_keys: Iterable[str],
    material_atlas_plans: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Broadcast collected atlas fallbacks for a final material-only pass."""
    buckets: dict[str, dict[str, Any]] = {}
    if not material_atlas_plans:
        return buckets
    for file_key in file_keys:
        normalized_file = _normalize_asset_file_key(file_key)
        if normalized_file and normalized_file not in buckets:
            buckets[normalized_file] = dict(material_atlas_plans)
    return buckets


def _patch_payload_ids(bucket: dict[str, Any] | None) -> set[int]:
    """Return unique payload identities from a bucket containing alias keys."""
    if not isinstance(bucket, dict):
        return set()
    return {id(payload) for payload in bucket.values()}


def _consume_deferred_patch_payloads(
    patch_map: dict[str, dict[str, Any]] | None,
    file_key: str,
    consumed_payload_ids: set[int],
) -> int:
    """Remove only payloads that were successfully handled for one target file."""
    if not (isinstance(patch_map, dict) and consumed_payload_ids):
        return 0
    normalized_file = _normalize_asset_file_key(file_key) or str(file_key)
    bucket = patch_map.get(normalized_file)
    if not isinstance(bucket, dict):
        return 0

    removed: dict[str, Any] = {}
    removed_payload_ids: set[int] = set()
    for object_key, payload in list(bucket.items()):
        payload_id = id(payload)
        if payload_id not in consumed_payload_ids:
            continue
        removed[object_key] = payload
        removed_payload_ids.add(payload_id)
        del bucket[object_key]
    if not bucket:
        patch_map.pop(normalized_file, None)
    _cleanup_deferred_patch_bucket(removed)
    return len(removed_payload_ids)


def _resolve_current_file_key(assets_file: str, logical_file_key: str | None) -> str:
    """Keep deferred-patch identity separate from an output-only copy path."""
    return (
        _normalize_asset_file_key(logical_file_key) if logical_file_key else None
    ) or _normalize_asset_file_key(assets_file) or os.path.abspath(assets_file)


def _spill_image_to_temp_file(
    image: Image.Image,
    deferred_dir: str,
    *,
    prefix: str,
) -> str:
    """KR: PIL 이미지를 임시 PNG 파일로 저장하고 경로를 반환합니다. 메모리 절감을 위한 디스크 스필 처리입니다.
    EN: Saves a PIL image to a temporary PNG file and returns the path. This is a disk spill operation for memory savings.
    """
    os.makedirs(deferred_dir, exist_ok=True)
    fd, spill_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=".png",
        dir=deferred_dir,
    )
    os.close(fd)
    image.save(spill_path, format="PNG")
    return spill_path


def _close_unique_images(*images: Any) -> None:
    seen: set[int] = set()
    for image in images:
        if not isinstance(image, Image.Image) or id(image) in seen:
            continue
        seen.add(id(image))
        try:
            image.close()
        except Exception:
            pass


def _spill_deferred_texture_plan_to_disk(
    texture_plan: JsonDict,
    deferred_dir: str,
) -> JsonDict:
    """KR: 지연 텍스처 계획의 이미지 데이터를 디스크 임시 파일로 스필합니다. 2패스 메커니즘에서 메모리를 절감합니다.
    EN: Spills image data from a deferred texture plan to temporary disk files. Saves memory in the 2-pass mechanism.
    """
    source_atlas = texture_plan.get("source_atlas")
    if not isinstance(source_atlas, Image.Image):
        return texture_plan

    spilled_plan = dict(texture_plan)
    atlas_path = str(spilled_plan.get("source_atlas_path", "")).strip()
    if not atlas_path:
        atlas_path = _spill_image_to_temp_file(
            source_atlas,
            deferred_dir,
            prefix="atlas_",
        )
    spilled_plan.pop("source_atlas", None)
    spilled_plan["source_atlas_path"] = atlas_path

    alpha_image = spilled_plan.get("alpha8_linear_source")
    if isinstance(alpha_image, Image.Image):
        alpha_path = str(spilled_plan.get("alpha8_linear_source_path", "")).strip()
        if not alpha_path:
            if alpha_image is source_atlas:
                alpha_path = atlas_path
            else:
                alpha_path = _spill_image_to_temp_file(
                    alpha_image,
                    deferred_dir,
                    prefix="alpha8_",
                )
        spilled_plan.pop("alpha8_linear_source", None)
        spilled_plan["alpha8_linear_source_path"] = alpha_path
    return spilled_plan


def _load_spilled_plan_image(
    payload: JsonDict,
    *,
    image_key: str,
    path_key: str,
) -> Image.Image | None:
    """KR: 디스크에 스필된 이미지 경로로부터 PIL 이미지를 다시 로드합니다.
    EN: Reloads a PIL image from a spilled image path on disk.
    """
    image = payload.get(image_key)
    if isinstance(image, Image.Image):
        return image
    image_path = str(payload.get(path_key, "")).strip()
    if not image_path or not os.path.exists(image_path):
        return None
    loaded_image = Image.open(image_path)
    loaded_image.load()
    return loaded_image


def _cleanup_deferred_patch_bucket(bucket: dict[str, Any] | None) -> None:
    """KR: 지연 패치 버킷에서 사용된 임시 스필 파일들을 정리합니다.
    EN: Cleans up temporary spill files used in the deferred patch bucket.
    """
    if not isinstance(bucket, dict):
        return
    seen_payloads: set[int] = set()
    seen_paths: set[str] = set()
    for payload in bucket.values():
        if not isinstance(payload, dict):
            continue
        payload_id = id(payload)
        if payload_id in seen_payloads:
            continue
        seen_payloads.add(payload_id)
        for path_key in ("source_atlas_path", "alpha8_linear_source_path"):
            candidate_path = str(payload.get(path_key, "")).strip()
            if candidate_path:
                seen_paths.add(candidate_path)

    for candidate_path in sorted(seen_paths):
        try:
            if os.path.isfile(candidate_path):
                os.remove(candidate_path)
        except Exception:
            pass


def _cleanup_superseded_patch_payload(payload: Any, retained: Any) -> None:
    """Delete spill files unique to an equivalent payload that was deduplicated."""
    if not isinstance(payload, dict) or payload is retained:
        return
    retained_paths = {
        str(retained.get(path_key, "")).strip()
        for path_key in ("source_atlas_path", "alpha8_linear_source_path")
        if isinstance(retained, dict) and str(retained.get(path_key, "")).strip()
    }
    disposable = dict(payload)
    for path_key in ("source_atlas_path", "alpha8_linear_source_path"):
        if str(disposable.get(path_key, "")).strip() in retained_paths:
            disposable.pop(path_key, None)
    _cleanup_deferred_patch_bucket({"payload": disposable})


def _register_deferred_patch(
    patch_map: dict[str, dict[str, Any]] | None,
    target_file_key: str | None,
    object_key: str,
    payload: Any,
    *,
    pending_files: set[str] | None,
    patch_kind: str,
    transaction: _DeferredPatchTransaction | None = None,
) -> bool:
    """KR: 지연 패치(deferred patch)를 패치 맵에 등록합니다. 1패스에서 변경사항을 수집하고 2패스에서 적용하는 구조입니다. 충돌 시 경고를 기록합니다.
    EN: Registers a deferred patch in the patch map. Changes are collected in pass 1 and applied in pass 2. Logs a warning on conflicts.
    """
    normalized_file = _normalize_asset_file_key(target_file_key)
    if not (isinstance(patch_map, dict) and normalized_file and object_key):
        return False
    bucket = patch_map.setdefault(normalized_file, {})
    existing = _lookup_patch_value(bucket, object_key)
    existing_font = (
        str(existing.get("replacement_font", ""))
        if isinstance(existing, dict)
        else ""
    )
    existing_source = (
        str(existing.get("source_entry", ""))
        if isinstance(existing, dict)
        else ""
    )
    new_font = (
        str(payload.get("replacement_font", ""))
        if isinstance(payload, dict)
        else ""
    )
    new_source = (
        str(payload.get("source_entry", ""))
        if isinstance(payload, dict)
        else ""
    )
    if existing is not None and _deferred_patch_fingerprint(
        patch_kind, existing
    ) != _deferred_patch_fingerprint(patch_kind, payload):
        conflict = (
            f"[patch_plan_conflict] kind={patch_kind} file={normalized_file} "
            f"key={object_key} existing={existing_font}@{existing_source} "
            f"new={new_font}@{new_source}"
        )
        _log_warning(conflict)
        if transaction is not None:
            transaction.fail(conflict)
        return False
    retained_payload = existing if existing is not None else payload
    if transaction is not None and not transaction.register_plan(
        patch_kind,
        normalized_file,
        object_key,
        retained_payload,
    ):
        return False
    if existing is not None and existing is not payload:
        _cleanup_superseded_patch_payload(payload, existing)
    _store_patch_value(bucket, object_key, retained_payload)
    if isinstance(pending_files, set) and existing is None:
        pending_files.add(normalized_file)
    return True


def _commit_staged_deferred_patches(
    staged: dict[str, dict[str, Any]],
    target: dict[str, dict[str, Any]] | None,
    *,
    pending_files: set[str] | None,
    patch_kind: str,
    transaction: _DeferredPatchTransaction | None = None,
) -> None:
    if not isinstance(target, dict):
        for bucket in staged.values():
            _cleanup_deferred_patch_bucket(bucket)
        return
    for file_key, bucket in staged.items():
        if not isinstance(bucket, dict):
            continue
        seen_object_keys: set[str] = set()
        for object_key, payload in bucket.items():
            canonical_object_key = str(object_key).lower()
            if canonical_object_key in seen_object_keys:
                continue
            seen_object_keys.add(canonical_object_key)
            if transaction is not None and not transaction.register_plan(
                patch_kind,
                file_key,
                object_key,
                payload,
            ):
                _cleanup_deferred_patch_bucket({object_key: payload})
                continue
            _register_deferred_patch(
                target,
                file_key,
                object_key,
                payload,
                pending_files=pending_files,
                patch_kind=patch_kind,
            )


def _unitypy_supports_streaming_save() -> bool:
    """KR: 현재 UnityPy가 메모리 절감용 save_to() 스트리밍 저장 API를 지원하는지 확인합니다.
    EN: Checks whether the current UnityPy supports the memory-saving save_to() streaming save API.
    """
    return not missing_low_memory_features()


def _ensure_custom_unitypy_streaming_save(lang: Language = "ko") -> None:
    """KR: 스트리밍 저장을 지원하지 않으면 RuntimeError를 발생시킵니다.
    EN: Raises RuntimeError if streaming save is not supported.
    """
    if _unitypy_supports_streaming_save():
        return
    unitypy_path = getattr(UnityPy, "__file__", "")
    unitypy_version = getattr(UnityPy, "__version__", "unknown")
    missing = ", ".join(missing_low_memory_features())
    if lang == "ko":
        raise RuntimeError(
            "현재 UnityPy에는 필요한 저메모리 로드/저장 구현이 없습니다.\n"
            "커스텀 UnityPy 1.25.2 이상을 다시 설치해 주세요.\n"
            f"누락 기능: {missing}\n"
            f"현재 버전/경로: {unitypy_version} / {unitypy_path}"
        )
    raise RuntimeError(
        "The loaded UnityPy does not provide the required low-memory load/save APIs.\n"
        "Reinstall custom UnityPy 1.25.2 or newer.\n"
        f"Missing features: {missing}\n"
        f"Loaded version/path: {unitypy_version} / {unitypy_path}"
    )


def _apply_color_override(current_value: Any, override: JsonDict) -> Any:
    """KR: RGBA 색상 오버라이드를 현재 값에 적용합니다. dict와 객체 속성 모두 처리합니다.
    EN: Applies RGBA color overrides to the current value. Handles both dict and object attributes.
    """
    for attr, key in (("r", "r"), ("g", "g"), ("b", "b"), ("a", "a")):
        if key not in override:
            continue
        try:
            val = float(override[key])
        except Exception:
            continue
        if not math.isfinite(val):
            continue
        if isinstance(current_value, dict):
            current_value[key] = val
        if hasattr(current_value, attr):
            try:
                setattr(current_value, attr, val)
            except Exception:
                pass
    return current_value


def _texture_ref_to_dict(texture_ref: Any) -> JsonDict:
    """KR: 텍스처 참조를 m_FileID/m_PathID 딕셔너리로 변환합니다.
    EN: Converts a texture reference to an m_FileID/m_PathID dictionary.
    """
    if isinstance(texture_ref, dict):
        file_id = int(texture_ref.get("m_FileID", 0) or 0)
        path_id = int(texture_ref.get("m_PathID", 0) or 0)
        return {"m_FileID": file_id, "m_PathID": path_id}
    file_id = int(getattr(texture_ref, "m_FileID", 0) or 0)
    path_id = int(getattr(texture_ref, "m_PathID", 0) or 0)
    return {"m_FileID": file_id, "m_PathID": path_id}


def _extract_texture_ref_from_tex_env(env_value: Any) -> JsonDict:
    """KR: TexEnv 항목에서 m_Texture 참조를 딕셔너리로 추출합니다.
    EN: Extracts the m_Texture reference as a dictionary from a TexEnv entry.
    """
    if isinstance(env_value, dict):
        return _texture_ref_to_dict(env_value.get("m_Texture"))
    tex = getattr(env_value, "m_Texture", None)
    return _texture_ref_to_dict(tex)


def _color_value_to_dict(value: Any, default: JsonDict) -> JsonDict:
    """KR: 색상 값을 RGBA 딕셔너리로 변환합니다. 누락된 채널은 기본값으로 채웁니다.
    EN: Converts a color value to an RGBA dictionary. Missing channels are filled with defaults.
    """
    if isinstance(value, dict):
        return {
            "r": float(value.get("r", default["r"])),
            "g": float(value.get("g", default["g"])),
            "b": float(value.get("b", default["b"])),
            "a": float(value.get("a", default["a"])),
        }
    out = dict(default)
    for key in ("r", "g", "b", "a"):
        attr = getattr(value, key, None)
        if attr is not None:
            try:
                out[key] = float(attr)
            except Exception:
                pass
    return out


def _build_tex_env_entry(texture_ref: JsonDict) -> JsonDict:
    """KR: 텍스처 참조로부터 TexEnv 항목을 구성합니다. Scale=(1,1), Offset=(0,0) 기본값을 사용합니다.
    EN: Builds a TexEnv entry from a texture reference. Uses defaults Scale=(1,1), Offset=(0,0).
    """
    return {
        "m_Texture": {
            "m_FileID": int(texture_ref.get("m_FileID", 0) or 0),
            "m_PathID": int(texture_ref.get("m_PathID", 0) or 0),
        },
        "m_Scale": {"x": 1.0, "y": 1.0},
        "m_Offset": {"x": 0.0, "y": 0.0},
    }


_RASTER_SHADER_REQUIREMENTS: dict[str, tuple[str, frozenset[str]]] = {
    "tmp_bitmap": (
        "TextMeshPro/Bitmap",
        frozenset(
            {
                "_MainTex",
                "_FaceColor",
                "_ClipRect",
                "_Stencil",
                "_StencilComp",
                "_ColorMask",
            }
        ),
    ),
    "tmp_mobile_bitmap": (
        "TextMeshPro/Mobile/Bitmap",
        frozenset(
            {
                "_MainTex",
                "_Color",
                "_ClipRect",
                "_Stencil",
                "_StencilComp",
                "_ColorMask",
            }
        ),
    ),
    "tmp_bitmap_custom_atlas": (
        "TextMeshPro/Bitmap Custom Atlas",
        frozenset(
            {
                "_MainTex",
                "_FaceColor",
                "_Padding",
                "_ClipRect",
                "_Stencil",
                "_StencilComp",
                "_ColorMask",
            }
        ),
    ),
    # Sprite and Custom Atlas consume full RGB atlas samples. Their explicit
    # fallback mode therefore switches raster texture storage to white RGBA32.
    "tmp_sprite": (
        "TextMeshPro/Sprite",
        frozenset(
            {
                "_MainTex",
                "_Color",
                "_ClipRect",
                "_Stencil",
                "_StencilComp",
                "_ColorMask",
            }
        ),
    ),
    # Unity's built-in raster-font shader is an explicit diagnostic fallback.
    # It has no TMP/UI mask contract and always passes the depth test.
    "gui_text": (
        "GUI/Text Shader",
        frozenset({"_MainTex", "_Color"}),
    ),
}


def _material_shader_ref(material: Any) -> tuple[int, int] | None:
    shader_ref = getattr(material, "m_Shader", None)
    if shader_ref is None:
        return None
    if isinstance(shader_ref, dict):
        return (
            int(shader_ref.get("m_FileID", 0) or 0),
            int(shader_ref.get("m_PathID", 0) or 0),
        )
    return (
        int(getattr(shader_ref, "m_FileID", 0) or 0),
        int(getattr(shader_ref, "m_PathID", 0) or 0),
    )


def _set_material_shader_ref(material: Any, file_id: int, path_id: int) -> bool:
    shader_ref = getattr(material, "m_Shader", None)
    if shader_ref is None:
        return False
    desired = (int(file_id), int(path_id))
    current = _material_shader_ref(material)
    if isinstance(shader_ref, dict):
        shader_ref["m_FileID"], shader_ref["m_PathID"] = desired
    else:
        setattr(shader_ref, "m_FileID", desired[0])
        setattr(shader_ref, "m_PathID", desired[1])
    return current != desired


def _shader_name_and_properties(shader_reader: Any) -> tuple[str, frozenset[str]]:
    """Read the compiled Shader name and serialized property contract."""
    try:
        shader = shader_reader.parse_as_object()
    except Exception:
        return "", frozenset()
    parsed_form = getattr(shader, "m_ParsedForm", None)
    name = str(
        getattr(parsed_form, "m_Name", "")
        or getattr(shader, "m_Name", "")
        or ""
    )
    prop_info = getattr(parsed_form, "m_PropInfo", None)
    properties = frozenset(
        str(getattr(prop, "m_Name", "") or "")
        for prop in (getattr(prop_info, "m_Props", None) or [])
        if str(getattr(prop, "m_Name", "") or "")
    )
    return name, properties


def _classify_compatible_raster_shader(
    shader_name: str,
    shader_properties: Iterable[str],
) -> str | None:
    properties = frozenset(str(value) for value in shader_properties)
    for kind, (expected_name, required_properties) in _RASTER_SHADER_REQUIREMENTS.items():
        if shader_name == expected_name and required_properties.issubset(properties):
            return kind
    return None


def _replacement_tmp_render_family(obj, data, resolve_ref):
    family = _detect_tmp_font_render_family(data)
    if family != "bitmap" or data.get("m_AtlasPopulationMode") != 0:
        return family
    material_key, _, material_id = _get_tmp_material_reference(data)
    if not material_id:
        return family
    material = resolve_ref(obj, data[material_key])
    if material is None or material.type.name != "Material":
        return family
    shader = resolve_ref(material, material.parse_as_dict().get("m_Shader"))
    if shader is None or shader.type.name != "Shader":
        return family
    name, properties = _shader_name_and_properties(shader)
    if (name.startswith("TextMeshPro/") and "Distance Field" in name
            and {"_MainTex", "_GradientScale", "_TextureWidth", "_TextureHeight"}.issubset(properties)):
        _log_warning(
            f"[tmp_render_family] Static font {data.get('m_Name', obj.path_id)} has bitmap generation "
            f"metadata but uses {name}; preserving the compiled SDF shader contract."
        )
        return "sdf"
    return family


def _raster_shader_descriptor(shader_reader: Any) -> JsonDict | None:
    if getattr(getattr(shader_reader, "type", None), "name", None) != "Shader":
        return None
    shader_name, shader_properties = _shader_name_and_properties(shader_reader)
    kind = _classify_compatible_raster_shader(shader_name, shader_properties)
    if kind is None:
        return None
    return {
        "kind": kind,
        "name": shader_name,
        "properties": sorted(shader_properties),
        "path_id": int(shader_reader.path_id),
        "assets_name": str(shader_reader.assets_file.name),
        "limited_masking": kind == "gui_text",
    }


def _scan_raster_shaders_in_outer_file(
    outer_file_key: str,
    target_assets_name: str,
    asset_file_index: dict[str, Any] | None,
) -> list[JsonDict]:
    """Scan one already-addressable outer file and cache pure shader metadata."""
    if not isinstance(asset_file_index, dict):
        return []
    normalized_outer = _normalize_asset_file_key(outer_file_key) or str(outer_file_key)
    cache = cast(
        dict[str, list[JsonDict]],
        asset_file_index.setdefault("raster_shader_scan_cache", {}),
    )
    cache_key = f"{normalized_outer}|{str(target_assets_name).lower()}"
    if cache_key in cache:
        return [dict(value) for value in cache[cache_key]]

    path_by_key = cast(dict[str, str], asset_file_index.get("path_by_key", {}))
    source_path = path_by_key.get(normalized_outer)
    if source_path is None and os.path.isfile(str(outer_file_key)):
        source_path = str(outer_file_key)
    descriptors: list[JsonDict] = []
    env = None
    try:
        if source_path is None:
            return []
        env = load_unitypy(source_path)
        for reader in env.objects:
            if str(reader.assets_file.name).lower() != str(target_assets_name).lower():
                continue
            descriptor = _raster_shader_descriptor(reader)
            if descriptor is not None:
                descriptors.append(descriptor)
    except Exception as exc:
        _log_debug(
            f"[raster_shader] scan failed: outer={source_path or outer_file_key} "
            f"assets={target_assets_name} error={type(exc).__name__}: {exc}"
        )
    finally:
        close_unitypy_env(env)
        env = None
        gc.collect()
    cache[cache_key] = [dict(value) for value in descriptors]
    return [dict(value) for value in descriptors]


def _resolve_compatible_raster_shader(
    source_assets_file: Any,
    material: Any,
    current_file_key: str,
    *,
    source_bundle_signature: str | None,
    asset_file_index: dict[str, Any] | None,
    allow_unsafe_full_color_shader_fallback: bool = False,
    allow_unsafe_gui_text_fallback: bool = False,
) -> JsonDict | None:
    """Find a compatible Shader through PPtr routes the Material can address."""
    candidates: list[JsonDict] = []
    local_objects = getattr(source_assets_file, "objects", None)
    if isinstance(local_objects, dict):
        for reader in local_objects.values():
            descriptor = _raster_shader_descriptor(reader)
            if descriptor is None:
                continue
            descriptor["file_id"] = 0
            descriptor["outer_file_key"] = str(current_file_key)
            candidates.append(descriptor)

    externals = getattr(source_assets_file, "externals", None)
    if externals is None:
        externals = getattr(source_assets_file, "m_Externals", None)
    if isinstance(externals, (list, tuple)):
        for file_id in range(1, len(externals) + 1):
            target_assets_name = _resolve_assets_name_from_file_id(
                source_assets_file,
                file_id,
            )
            if not target_assets_name:
                continue
            target_outer_key = _resolve_target_outer_file_key(
                current_file_key,
                source_assets_file,
                file_id,
                target_assets_name,
                source_bundle_signature=source_bundle_signature,
                asset_file_index=asset_file_index,
            )
            if not target_outer_key:
                continue
            for descriptor in _scan_raster_shaders_in_outer_file(
                target_outer_key,
                target_assets_name,
                asset_file_index,
            ):
                descriptor["file_id"] = file_id
                descriptor["outer_file_key"] = str(target_outer_key)
                candidates.append(descriptor)

    current_shader_name = ""
    current_shader_ref = _material_shader_ref(material)
    shader_ref = getattr(material, "m_Shader", None)
    if shader_ref is not None:
        try:
            current_reader = shader_ref.deref()
            current_descriptor = _raster_shader_descriptor(current_reader)
            current_shader_name, _ = _shader_name_and_properties(current_reader)
            if current_descriptor is not None and current_shader_ref is not None:
                current_descriptor["file_id"] = int(current_shader_ref[0])
                current_descriptor["path_id"] = int(current_shader_ref[1])
                current_descriptor["outer_file_key"] = str(current_file_key)
                candidates.append(current_descriptor)
        except Exception:
            pass

    unsafe_full_color_kinds = {"tmp_bitmap_custom_atlas", "tmp_sprite"}
    if not allow_unsafe_full_color_shader_fallback:
        candidates = [
            value
            for value in candidates
            if str(value.get("kind", "")) not in unsafe_full_color_kinds
        ]
    if not allow_unsafe_gui_text_fallback:
        candidates = [
            value for value in candidates if str(value.get("kind", "")) != "gui_text"
        ]
    if not candidates:
        return None

    if current_shader_ref is not None:
        has_dedicated_bitmap = any(
            str(candidate.get("kind", ""))
            in {"tmp_bitmap", "tmp_mobile_bitmap"}
            for candidate in candidates
        )
        for candidate in candidates:
            candidate_ref = (
                int(candidate.get("file_id", 0) or 0),
                int(candidate.get("path_id", 0) or 0),
            )
            candidate_kind = str(candidate.get("kind", ""))
            if candidate_ref == current_shader_ref and (
                candidate_kind in {"tmp_bitmap", "tmp_mobile_bitmap"}
                or not has_dedicated_bitmap
            ):
                return candidate

    mobile_source = "/Mobile/" in current_shader_name
    if mobile_source:
        priority = {
            "tmp_mobile_bitmap": 0,
            "tmp_bitmap": 1,
            "tmp_bitmap_custom_atlas": 2,
            "tmp_sprite": 3,
            "gui_text": 4,
        }
    else:
        priority = {
            "tmp_bitmap": 0,
            "tmp_mobile_bitmap": 1,
            "tmp_bitmap_custom_atlas": 2,
            "tmp_sprite": 3,
            "gui_text": 4,
        }
    candidates.sort(
        key=lambda value: (
            priority.get(str(value.get("kind", "")), 99),
            int(value.get("file_id", 0) or 0) != 0,
            int(value.get("path_id", 0) or 0),
        )
    )
    return candidates[0]


def _prune_material_saved_properties_for_raster(
    parse_dict: Any,
    color_overrides: dict[str, JsonDict],
    *,
    shader_kind: str,
    shader_properties: Iterable[str],
) -> bool:
    """KR: 래스터 폰트용으로 머티리얼의 SavedProperties를 최소 속성 세트로 정리합니다.
    EN: Prunes material SavedProperties to a minimal property set for raster fonts.
    """
    saved_props = getattr(parse_dict, "m_SavedProperties", None)
    if saved_props is None:
        return False

    supported_properties = {str(value) for value in shader_properties}
    expected = _RASTER_SHADER_REQUIREMENTS.get(shader_kind)
    if expected is None or not expected[1].issubset(supported_properties):
        return False

    tex_envs = getattr(saved_props, "m_TexEnvs", None)
    texture_map: dict[str, JsonDict] = {}
    if isinstance(tex_envs, list):
        for entry in tex_envs:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            prop_name = str(entry[0])
            texture_map[prop_name] = _extract_texture_ref_from_tex_env(entry[1])

    null_texture: JsonDict = {"m_FileID": 0, "m_PathID": 0}
    new_tex_envs: list[tuple[str, JsonDict]] = []
    for property_name in ("_FaceTex", "_MainTex"):
        if property_name not in supported_properties:
            continue
        new_tex_envs.append(
            (
                property_name,
                _build_tex_env_entry(texture_map.get(property_name, null_texture)),
            )
        )

    float_map: dict[str, float] = {}
    old_floats = getattr(saved_props, "m_Floats", None)
    if isinstance(old_floats, list):
        for entry in old_floats:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            try:
                value = float(entry[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(value):
                float_map[str(entry[0])] = value

    float_defaults = {
        "_ColorMask": 15.0,
        "_CullMode": 0.0,
        "_DiffusePower": 1.0,
        "_MaskSoftnessX": 0.0,
        "_MaskSoftnessY": 0.0,
        "_Padding": 0.0,
        "_Stencil": 0.0,
        "_StencilComp": 8.0,
        "_StencilOp": 0.0,
        "_StencilReadMask": 255.0,
        "_StencilWriteMask": 255.0,
        "_UseUIAlphaClip": 0.0,
        "_VertexOffsetX": 0.0,
        "_VertexOffsetY": 0.0,
    }
    new_floats = [
        (
            property_name,
            default_value
            if property_name == "_Padding"
            else float_map.get(property_name, default_value),
        )
        for property_name, default_value in float_defaults.items()
        if property_name in supported_properties
    ]

    color_map: dict[str, Any] = {}
    old_colors = getattr(saved_props, "m_Colors", None)
    if isinstance(old_colors, list):
        for entry in old_colors:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            color_map[str(entry[0])] = entry[1]

    clip_rect = _color_value_to_dict(
        color_map.get("_ClipRect"),
        {"r": -32767.0, "g": -32767.0, "b": 32767.0, "a": 32767.0},
    )
    source_face_color = color_map.get("_FaceColor", color_map.get("_Color"))
    face_color_value = _color_value_to_dict(
        source_face_color,
        {"r": 1.0, "g": 1.0, "b": 1.0, "a": 1.0},
    )
    face_override = color_overrides.get("_FaceColor", color_overrides.get("_Color"))
    if isinstance(face_override, dict):
        face_color_value = _apply_color_override(face_color_value, face_override)

    new_colors: list[tuple[str, JsonDict]] = []
    if "_ClipRect" in supported_properties:
        new_colors.append(("_ClipRect", clip_rect))
    if "_FaceColor" in supported_properties:
        new_colors.append(("_FaceColor", face_color_value))
    elif "_Color" in supported_properties:
        new_colors.append(("_Color", face_color_value))

    saved_props.m_TexEnvs = new_tex_envs
    if hasattr(saved_props, "m_Ints"):
        try:
            saved_props.m_Ints = []
        except Exception:
            pass
    saved_props.m_Floats = new_floats
    saved_props.m_Colors = new_colors
    return True


def _material_shader_keywords(material: Any) -> set[str]:
    """Return the enabled shader keywords represented by serialized Material data."""
    keywords: set[str] = set()
    raw_keywords = getattr(material, "m_ShaderKeywords", None)
    if isinstance(raw_keywords, str):
        keywords.update(token for token in re.split(r"[\s,]+", raw_keywords) if token)
    elif isinstance(raw_keywords, (list, tuple, set)):
        keywords.update(str(token) for token in raw_keywords if str(token))

    valid_keywords = getattr(material, "m_ValidKeywords", None)
    if isinstance(valid_keywords, (list, tuple, set)):
        keywords.update(str(token) for token in valid_keywords if str(token))
    # Unity's split keyword serialization can retain enabled keywords that the
    # currently assigned shader does not recognize in m_InvalidKeywords. TMP's
    # RATIOS_OFF is a C# control keyword rather than a shader pragma, so it can
    # legitimately live here and must still affect ratio calculation.
    invalid_keywords = getattr(material, "m_InvalidKeywords", None)
    if isinstance(invalid_keywords, (list, tuple, set)):
        keywords.update(str(token) for token in invalid_keywords if str(token))
    return keywords


def _reset_raster_material_keywords(
    material: Any,
    shader_properties: Iterable[str],
) -> bool:
    """Remove SDF keywords while rebuilding the raster alpha-clip toggle."""
    supported_properties = {str(value) for value in shader_properties}
    alpha_clip_enabled = False
    saved_props = getattr(material, "m_SavedProperties", None)
    float_props = getattr(saved_props, "m_Floats", None)
    if "_UseUIAlphaClip" in supported_properties and isinstance(float_props, list):
        for entry in float_props:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            if str(entry[0]) != "_UseUIAlphaClip":
                continue
            try:
                alpha_clip_enabled = abs(float(entry[1])) > 1e-9
            except (TypeError, ValueError, OverflowError):
                alpha_clip_enabled = False
            break

    desired_keywords = ["UNITY_UI_ALPHACLIP"] if alpha_clip_enabled else []
    changed = False
    if hasattr(material, "m_ShaderKeywords"):
        current = getattr(material, "m_ShaderKeywords", None)
        desired: Any
        if isinstance(current, str):
            desired = " ".join(desired_keywords)
        elif isinstance(current, (list, tuple, set)):
            desired = list(desired_keywords)
        else:
            desired = " ".join(desired_keywords)
        if current != desired:
            material.m_ShaderKeywords = desired
            changed = True
    if hasattr(material, "m_ValidKeywords"):
        current = getattr(material, "m_ValidKeywords", None)
        if current != desired_keywords:
            material.m_ValidKeywords = list(desired_keywords)
            changed = True
    if hasattr(material, "m_InvalidKeywords"):
        current = getattr(material, "m_InvalidKeywords", None)
        if current != []:
            material.m_InvalidKeywords = []
            changed = True
    return changed


def _recompute_tmp_shader_scale_ratios(
    material: Any,
    float_props: list[Any],
) -> bool:
    """Mirror TMP_ShaderUtilities.UpdateShaderRatios for serialized values."""
    float_values: dict[str, float] = {}
    for entry in float_props:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        try:
            value = float(entry[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            float_values[str(entry[0])] = value

    # UpdateShaderRatios returns early unless the SDF shader exposes both.
    if "_GradientScale" not in float_values or "_FaceDilate" not in float_values:
        return False
    scale = float_values["_GradientScale"]
    if scale <= 0:
        return False

    ratios_enabled = "RATIOS_OFF" not in _material_shader_keywords(material)
    face_dilate = float_values["_FaceDilate"]
    outline_width = float_values.get("_OutlineWidth", 0.0)
    outline_softness = float_values.get("_OutlineSoftness", 0.0)
    weight = max(
        float_values.get("_WeightNormal", 0.0),
        float_values.get("_WeightBold", 0.0),
    ) / 4.0
    ratio_a_denominator = scale * max(
        1.0,
        weight + face_dilate + outline_width + outline_softness,
    )
    ratio_values = {
        "_ScaleRatioA": (
            (scale - 1.0) / ratio_a_denominator if ratios_enabled else 1.0
        )
    }

    effect_range = (weight + face_dilate) * (scale - 1.0)
    available_range = max(0.0, scale - 1.0 - effect_range)
    if "_GlowOffset" in float_values and "_ScaleRatioB" in float_values:
        glow_span = max(
            1.0,
            float_values.get("_GlowOffset", 0.0)
            + float_values.get("_GlowOuter", 0.0),
        )
        ratio_values["_ScaleRatioB"] = (
            available_range / (scale * glow_span) if ratios_enabled else 1.0
        )
    if "_UnderlayOffsetX" in float_values and "_ScaleRatioC" in float_values:
        underlay_span = max(
            1.0,
            max(
                abs(float_values.get("_UnderlayOffsetX", 0.0)),
                abs(float_values.get("_UnderlayOffsetY", 0.0)),
            )
            + float_values.get("_UnderlayDilate", 0.0)
            + float_values.get("_UnderlaySoftness", 0.0),
        )
        ratio_values["_ScaleRatioC"] = (
            available_range / (scale * underlay_span) if ratios_enabled else 1.0
        )

    changed = False
    for index, entry in enumerate(float_props):
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        property_name = str(entry[0])
        if property_name not in ratio_values:
            continue
        new_value = float(ratio_values[property_name])
        try:
            old_value = float(entry[1])
        except (TypeError, ValueError):
            old_value = float("nan")
        if not math.isfinite(old_value) or old_value != new_value:
            float_props[index] = (property_name, new_value)
            changed = True
    return changed


def _build_sdf_material_payload(
    *,
    atlas_width: int,
    atlas_height: int,
    material_data: Any,
    replacement_is_sdf: bool,
    force_raster: bool,
    use_game_material: bool,
    outline_ratio: float,
    replacement_padding: float,
    replacement_font: str,
    source_entry: str,
) -> JsonDict:
    """Build one compatibility payload for a font's direct and preset Materials."""
    try:
        resolved_outline_ratio = float(outline_ratio)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("outline_ratio must be a positive finite number") from exc
    if not math.isfinite(resolved_outline_ratio) or resolved_outline_ratio <= 0:
        raise ValueError("outline_ratio must be a positive finite number")

    preserve_game_style = bool(use_game_material)
    apply_replacement_material = not use_game_material
    float_overrides: dict[str, float] = {}
    color_overrides: dict[str, JsonDict] = {}
    replacement_gradient_scale: float | None = None

    saved_properties = (
        material_data.get("m_SavedProperties", {})
        if isinstance(material_data, dict)
        else {}
    )
    replacement_floats = (
        saved_properties.get("m_Floats", [])
        if isinstance(saved_properties, dict)
        else []
    )
    replacement_colors = (
        saved_properties.get("m_Colors", [])
        if isinstance(saved_properties, dict)
        else []
    )

    # Keep the target shader, auxiliary texture PPtrs, and keywords. Their
    # compiled variants and object references are build-local, so replacement
    # JSON can safely contribute only same-name portable scalar/vector values.

    for prop in replacement_floats:
        if not isinstance(prop, (list, tuple)) or len(prop) < 2:
            continue
        key = str(prop[0])
        try:
            value = float(prop[1])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        if key == "_GradientScale":
            replacement_gradient_scale = value
            continue
        if key not in _TMP_PORTABLE_STYLE_FLOAT_KEYS:
            continue
        if apply_replacement_material and not preserve_game_style:
            float_overrides[key] = value

    if apply_replacement_material and not preserve_game_style:
        for prop in replacement_colors:
            if not isinstance(prop, (list, tuple)) or len(prop) < 2:
                continue
            key = str(prop[0])
            if key not in _TMP_PORTABLE_STYLE_COLOR_KEYS:
                continue
            try:
                color_value = _color_value_to_dict(
                    prop[1],
                    {"r": 0.0, "g": 0.0, "b": 0.0, "a": 0.0},
                )
            except (TypeError, ValueError, OverflowError):
                continue
            if all(math.isfinite(float(value)) for value in color_value.values()):
                color_overrides[key] = color_value

    gradient_scale: float | None = None
    if replacement_is_sdf and not force_raster:
        if replacement_gradient_scale is not None and replacement_gradient_scale > 0:
            gradient_scale = replacement_gradient_scale
        elif replacement_padding >= 0:
            gradient_scale = float(replacement_padding + 1.0)

    # A raster shader has a different serialized property contract regardless
    # of whether the caller asked to keep the game's SDF styling. Preserve the
    # compatible color/stencil values, but always rebuild and retarget it.
    prune_raster_material = bool(force_raster)
    if prune_raster_material:
        gradient_scale = 1.0

    return {
        "w": int(atlas_width),
        "h": int(atlas_height),
        "gs": gradient_scale,
        "float_overrides": float_overrides,
        "color_overrides": color_overrides,
        "outline_ratio": resolved_outline_ratio,
        "reset_keywords": prune_raster_material,
        "prune_raster_material": prune_raster_material,
        "retarget_raster_shader": prune_raster_material,
        "preserve_game_style": preserve_game_style,
        "recompute_shader_ratios": bool(replacement_is_sdf and not force_raster),
        "replacement_padding": float(replacement_padding),
        "replacement_font": replacement_font,
        "source_entry": source_entry,
    }


def _build_linked_material_payload(material_payload: JsonDict) -> JsonDict:
    """Keep each atlas-linked preset's style while synchronizing its atlas contract."""
    linked_payload = dict(material_payload)
    linked_payload["float_overrides"] = {}
    linked_payload["color_overrides"] = {}
    linked_payload["preserve_game_style"] = True
    linked_payload["require_tmp_signature"] = True
    return linked_payload


def _prepare_static_tmp_population(
    data: dict[str, Any],
    *,
    allow_freeze: bool = False,
) -> bool:
    """Validate a static target or explicitly freeze a dynamic target."""
    population_mode = 0
    if "m_AtlasPopulationMode" in data:
        raw_mode = data.get("m_AtlasPopulationMode")
        try:
            population_mode = int(raw_mode)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "TMP FontAsset has an unreadable atlas population mode; refusing "
                "an unsafe replacement."
            ) from exc
    dynamic_os = parse_bool_flag(data.get("InternalDynamicOS"))
    is_dynamic = population_mode != 0 or dynamic_os
    if not is_dynamic:
        return False
    if not allow_freeze:
        raise ValueError(
            "Dynamic TMP FontAsset replacement requires explicit --freeze-dynamic "
            "because the replacement is a baked static atlas."
        )

    if "m_AtlasPopulationMode" in data:
        data["m_AtlasPopulationMode"] = 0
    if "InternalDynamicOS" in data:
        data["InternalDynamicOS"] = False
    source_font = data.get("m_SourceFontFile")
    if isinstance(source_font, dict):
        source_font["m_FileID"] = 0
        source_font["m_PathID"] = 0
    return True


def _validate_replacement_sdf_assets(
    sdf_data: JsonDict,
    atlas: Image.Image,
) -> None:
    """Validate replacement metadata and atlas as one fail-closed unit."""

    def exact_int(value: Any, label: str) -> int:
        if isinstance(value, bool):
            raise ValueError(f"{label} must be an integer")
        try:
            result = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label} must be an integer") from exc
        if isinstance(value, float) and (
            not math.isfinite(value) or not value.is_integer()
        ):
            raise ValueError(f"{label} must be an exact integer")
        return result

    def validate_rect(record: Any, label: str, width: int, height: int) -> None:
        if not isinstance(record, dict):
            raise ValueError(f"{label} must be an object")
        try:
            x = exact_int(record["m_X"], f"{label}.m_X")
            y = exact_int(record["m_Y"], f"{label}.m_Y")
            rect_width = exact_int(record["m_Width"], f"{label}.m_Width")
            rect_height = exact_int(record["m_Height"], f"{label}.m_Height")
        except KeyError as exc:
            raise ValueError(f"{label} is missing {exc.args[0]}") from exc
        if (
            x < 0
            or y < 0
            or rect_width < 0
            or rect_height < 0
            or x + rect_width > width
            or y + rect_height > height
        ):
            raise ValueError(
                f"{label} lies outside the {width}x{height} replacement atlas"
            )

    if not isinstance(sdf_data, dict) or not isinstance(atlas, Image.Image):
        raise ValueError("Replacement SDF metadata and atlas image are required")
    atlas_width = exact_int(sdf_data.get("m_AtlasWidth"), "m_AtlasWidth")
    atlas_height = exact_int(sdf_data.get("m_AtlasHeight"), "m_AtlasHeight")
    atlas_padding = exact_int(sdf_data.get("m_AtlasPadding"), "m_AtlasPadding")
    if atlas_width <= 0 or atlas_height <= 0:
        raise ValueError("Replacement SDF atlas dimensions must be positive")
    if (atlas_width, atlas_height) != tuple(map(int, atlas.size)):
        raise ValueError(
            "Replacement SDF JSON dimensions do not match its PNG atlas: "
            f"JSON={atlas_width}x{atlas_height}, PNG={atlas.width}x{atlas.height}"
        )
    if atlas_padding <= 0 or atlas_padding >= min(atlas_width, atlas_height):
        raise ValueError("Replacement SDF atlas padding is invalid")
    if not isinstance(sdf_data.get("m_FaceInfo"), dict):
        raise ValueError("Replacement SDF metadata is missing m_FaceInfo")

    glyph_table = sdf_data.get("m_GlyphTable")
    character_table = sdf_data.get("m_CharacterTable")
    if not isinstance(glyph_table, list) or not glyph_table:
        raise ValueError("Replacement SDF metadata has no glyph table")
    if not isinstance(character_table, list) or not character_table:
        raise ValueError("Replacement SDF metadata has no character table")

    glyph_indexes: set[int] = set()
    for index, glyph in enumerate(glyph_table):
        label = f"m_GlyphTable[{index}]"
        if not isinstance(glyph, dict):
            raise ValueError(f"{label} must be an object")
        try:
            glyph_index = exact_int(glyph["m_Index"], f"{label}.m_Index")
        except KeyError as exc:
            raise ValueError(f"{label} is missing m_Index") from exc
        if glyph_index < 0 or glyph_index in glyph_indexes:
            raise ValueError(f"{label} has an invalid or duplicate glyph index")
        glyph_indexes.add(glyph_index)
        atlas_index = exact_int(
            glyph.get("m_AtlasIndex", 0),
            f"{label}.m_AtlasIndex",
        )
        if atlas_index != 0:
            raise ValueError(
                "Multi-atlas replacement data is not supported; "
                f"{label}.m_AtlasIndex={atlas_index}"
            )
        validate_rect(
            glyph.get("m_GlyphRect"),
            f"{label}.m_GlyphRect",
            atlas_width,
            atlas_height,
        )

    for index, character in enumerate(character_table):
        label = f"m_CharacterTable[{index}]"
        if not isinstance(character, dict):
            raise ValueError(f"{label} must be an object")
        try:
            unicode_value = exact_int(character["m_Unicode"], f"{label}.m_Unicode")
            glyph_index = exact_int(
                character["m_GlyphIndex"],
                f"{label}.m_GlyphIndex",
            )
        except KeyError as exc:
            raise ValueError(f"{label} is missing {exc.args[0]}") from exc
        if not (0 <= unicode_value <= 0x10FFFF):
            raise ValueError(f"{label}.m_Unicode is outside the Unicode range")
        if glyph_index not in glyph_indexes:
            raise ValueError(
                f"{label} references missing glyph index {glyph_index}"
            )

    for table_name in ("m_UsedGlyphRects", "m_FreeGlyphRects"):
        rects = sdf_data.get(table_name)
        if rects is None:
            continue
        if not isinstance(rects, list):
            raise ValueError(f"{table_name} must be a list")
        for index, rect in enumerate(rects):
            validate_rect(
                rect,
                f"{table_name}[{index}]",
                atlas_width,
                atlas_height,
            )


def _detect_tmp_font_render_family(data: JsonDict) -> str | None:
    """Classify serialized TMP render metadata without relying on package version."""
    # TMP 1.4 can keep the legacy creation-settings enum (6/7) after its
    # runtime atlas mode has migrated to the newer bit-mask enum. The runtime
    # field is authoritative whenever it exists.
    if "m_AtlasRenderMode" in data:
        try:
            atlas_render_mode = int(data.get("m_AtlasRenderMode", 0) or 0)
        except (TypeError, ValueError):
            return None
        if atlas_render_mode < 0:
            return None

        # Some pre-TextCore or incompletely migrated TMP assets serialize the
        # old small RenderMode enum in this field instead of FontEngine flags.
        if atlas_render_mode in (0, 1, 2, 3):
            return "bitmap"
        if atlas_render_mode in (6, 7):
            return "sdf"

        # GlyphRenderMode is assembled from FontEngine raster-mode flags.
        # 0x1000 is the 1x sampling flag shared by both bitmap and SDF modes,
        # so it cannot identify the render family. Unity versions use 0x10
        # for bitmap and 0x20/0x40 (plus newer MSDF variants) for distance
        # fields. For example, RASTER=0x1016, legacy SDF16=0x4026,
        # current SDF16=0x402A, and SDFAA_HINTED=0x1049.
        bitmap_signal = bool(atlas_render_mode & 0x0010)
        sdf_signal = bool(atlas_render_mode & 0x0360)
        if bitmap_signal and sdf_signal:
            return "conflict"
        if sdf_signal:
            return "sdf"
        if bitmap_signal:
            return "bitmap"
        return None

    legacy_signals: set[str] = set()
    for key, value in data.items():
        if key.replace("_", "").lower() != "fontassettype":
            continue
        try:
            font_asset_type = int(value)
        except (TypeError, ValueError):
            continue
        if font_asset_type == 1:
            legacy_signals.add("sdf")
        elif font_asset_type == 2:
            legacy_signals.add("bitmap")

    if legacy_signals:
        if len(legacy_signals) > 1:
            return "conflict"
        return next(iter(legacy_signals))

    creation_key = _resolve_creation_settings_key(data)
    creation_settings = data.get(creation_key) if creation_key else None
    if isinstance(creation_settings, dict):
        for key, value in creation_settings.items():
            if not key.replace("_", "").lower().endswith("rendermode"):
                continue
            try:
                creation_render_mode = int(value)
            except (TypeError, ValueError):
                continue
            if creation_render_mode in (6, 7):
                legacy_signals.add("sdf")
            elif creation_render_mode in (0, 1, 2, 3):
                legacy_signals.add("bitmap")

    if len(legacy_signals) > 1:
        return "conflict"
    return next(iter(legacy_signals), None)


def _select_tmp_raster_render_modes(
    data: JsonDict,
    generated_render_mode: int,
) -> tuple[int, int]:
    """Select runtime and creation-setting bitmap enums from serialized shape."""
    atlas_render_mode = int(generated_render_mode)
    if "m_AtlasRenderMode" in data:
        try:
            current_atlas_mode = int(data.get("m_AtlasRenderMode", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            current_atlas_mode = generated_render_mode
        # Pre-TextCore TMP serialized RenderModes (0..3 bitmap, 6/7 SDF).
        if 0 <= current_atlas_mode < 0x100:
            atlas_render_mode = 0  # HintedSmooth

    creation_render_mode = atlas_render_mode
    creation_key = _resolve_creation_settings_key(data)
    creation_settings = data.get(creation_key) if creation_key else None
    if isinstance(creation_settings, dict):
        for key, value in creation_settings.items():
            if not key.replace("_", "").lower().endswith("rendermode"):
                continue
            try:
                current_creation_mode = int(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= current_creation_mode < 0x100:
                creation_render_mode = 0  # legacy HintedSmooth
            else:
                creation_render_mode = int(generated_render_mode)
            break
    return atlas_render_mode, creation_render_mode


def _saved_material_property_names(saved_props: Any, bucket_name: str) -> set[str]:
    """Return exact property names from one serialized Material value bucket."""
    bucket = getattr(saved_props, bucket_name, None)
    if not isinstance(bucket, list):
        return set()
    return {
        str(entry[0])
        for entry in bucket
        if isinstance(entry, (list, tuple)) and len(entry) >= 2
    }


def _has_tmp_sdf_shader_signature(saved_props: Any) -> bool:
    """Recognize official classic and SRP TMP SDF Material contracts."""
    float_names = _saved_material_property_names(saved_props, "m_Floats")
    if "_GradientScale" not in float_names:
        return False
    color_names = _saved_material_property_names(saved_props, "m_Colors")
    return "_WeightNormal" in float_names or "_IsoPerimeter" in color_names


def _has_tmp_material_signature(saved_props: Any) -> bool:
    """Recognize an atlas-linked TMP SDF Material without classic-only fields."""
    return _has_tmp_sdf_shader_signature(saved_props)


def _apply_material_replacement_to_object(parse_dict: Any, mat_info: JsonDict) -> bool:
    """KR: 머티리얼 교체 정보를 파싱된 객체에 적용합니다. float/color 오버라이드, 외곽선 비율, 스타일 보존 등을 처리합니다.
    EN: Applies material replacement info to the parsed object. Handles float/color overrides, outline ratio, style preservation, etc.
    """
    changed = False
    float_overrides_raw = mat_info.get("float_overrides", {})
    float_overrides = (
        {
            str(key): value
            for key, value in float_overrides_raw.items()
            if str(key) in _TMP_PORTABLE_STYLE_FLOAT_KEYS
        }
        if isinstance(float_overrides_raw, dict)
        else {}
    )
    color_overrides_raw = mat_info.get("color_overrides", {})
    color_overrides = (
        {
            str(key): value
            for key, value in color_overrides_raw.items()
            if str(key) in _TMP_PORTABLE_STYLE_COLOR_KEYS
        }
        if isinstance(color_overrides_raw, dict)
        else {}
    )
    try:
        outline_ratio = float(mat_info.get("outline_ratio", 1.0))
    except Exception:
        outline_ratio = 1.0
    if not math.isfinite(outline_ratio) or outline_ratio <= 0:
        outline_ratio = 1.0
    preserve_game_style = bool(mat_info.get("preserve_game_style", False))
    game_outline_ratio_already_applied = bool(
        mat_info.get("game_outline_ratio_already_applied", False)
    )
    prune_raster_material = bool(mat_info.get("prune_raster_material", False))
    raster_shader_properties: set[str] = set()
    recompute_shader_ratios = bool(mat_info.get("recompute_shader_ratios", False))
    gradient_scale = mat_info.get("gs")
    texture_h_raw = mat_info.get("h")
    texture_w_raw = mat_info.get("w")
    try:
        texture_h = float(texture_h_raw) if texture_h_raw is not None else None
    except Exception:
        texture_h = None
    try:
        texture_w = float(texture_w_raw) if texture_w_raw is not None else None
    except Exception:
        texture_w = None

    saved_props = getattr(parse_dict, "m_SavedProperties", None)
    if saved_props is None:
        return False
    if bool(mat_info.get("require_tmp_signature", False)) and not _has_tmp_material_signature(
        saved_props
    ):
        return False
    uses_srp_sdf_contract = "_IsoPerimeter" in _saved_material_property_names(
        saved_props,
        "m_Colors",
    )

    if prune_raster_material:
        shader_kind = str(mat_info.get("raster_shader_kind", ""))
        shader_properties = mat_info.get("raster_shader_properties", [])
        raster_shader_properties = {
            str(value)
            for value in (
                shader_properties
                if isinstance(shader_properties, (list, tuple, set, frozenset))
                else []
            )
        }
        if not _prune_material_saved_properties_for_raster(
            parse_dict,
            color_overrides,
            shader_kind=shader_kind,
            shader_properties=raster_shader_properties,
        ):
            raise RuntimeError(
                "Could not rebuild Material SavedProperties for the selected "
                "raster shader contract."
            )
        changed = True
    else:
        float_props = getattr(saved_props, "m_Floats", None)
        if isinstance(float_props, list):
            existing_float_map: dict[str, float] = {}
            for entry in float_props:
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                try:
                    existing_value = float(entry[1])
                except Exception:
                    continue
                if math.isfinite(existing_value):
                    existing_float_map[str(entry[0])] = existing_value

            has_texture_height = False
            has_texture_width = False
            has_gradient_scale = False
            for i in range(len(float_props)):
                entry = float_props[i]
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                prop_name = str(entry[0])
                if prop_name == "_GradientScale":
                    candidate: float | None = None
                    if gradient_scale is not None:
                        try:
                            candidate = float(gradient_scale)
                        except Exception:
                            candidate = None
                    elif prop_name in float_overrides:
                        try:
                            candidate = float(float_overrides[prop_name])
                        except Exception:
                            candidate = None
                    if candidate is not None:
                        # KR: _GradientScale은 교체 아틀라스의 padding 기반 값을 강제 적용합니다.
                        # preserve_gradient_floor 로직은 교체 아틀라스와 불일치를 유발하므로 제거되었습니다.
                        # EN: _GradientScale is force-set to the padding-based value of the replacement atlas.
                        # The preserve_gradient_floor logic was removed as it caused mismatch with the replacement atlas.
                        float_props[i] = ("_GradientScale", candidate)
                        has_gradient_scale = True
                        changed = True
                elif (
                    prop_name == "_TextureHeight"
                    and texture_h is not None
                    and not uses_srp_sdf_contract
                ):
                    # KR: _TextureHeight는 실제 아틀라스 크기가 float_overrides보다 우선합니다.
                    # EN: For _TextureHeight, the actual atlas size takes priority over float_overrides.
                    float_props[i] = ("_TextureHeight", texture_h)
                    has_texture_height = True
                    changed = True
                elif (
                    prop_name == "_TextureWidth"
                    and texture_w is not None
                    and not uses_srp_sdf_contract
                ):
                    float_props[i] = ("_TextureWidth", texture_w)
                    has_texture_width = True
                    changed = True
                elif preserve_game_style:
                    candidate = existing_float_map.get(prop_name)
                    if candidate is None:
                        continue
                    if (
                        prop_name in _MATERIAL_OUTLINE_RATIO_KEYS
                        and not uses_srp_sdf_contract
                        and not game_outline_ratio_already_applied
                    ):
                        candidate = float(candidate * outline_ratio)
                        float_props[i] = (prop_name, float(candidate))
                        changed = True
                elif prop_name in float_overrides and (
                    not uses_srp_sdf_contract
                    or prop_name in _TMP_SRP_PORTABLE_STYLE_FLOAT_KEYS
                ):
                    try:
                        candidate = float(float_overrides[prop_name])
                    except (TypeError, ValueError, OverflowError):
                        candidate = float("nan")
                    if (
                        prop_name in _MATERIAL_OUTLINE_RATIO_KEYS
                        and not uses_srp_sdf_contract
                    ):
                        candidate *= outline_ratio
                    if math.isfinite(candidate):
                        float_props[i] = (prop_name, candidate)
                        changed = True
                elif (
                    prop_name in _MATERIAL_OUTLINE_RATIO_KEYS
                    and not uses_srp_sdf_contract
                    and outline_ratio != 1.0
                    and not game_outline_ratio_already_applied
                ):
                    candidate = existing_float_map.get(prop_name)
                    if candidate is not None:
                        float_props[i] = (prop_name, candidate * outline_ratio)
                        changed = True
                if prop_name == "_TextureHeight":
                    has_texture_height = True
                elif prop_name == "_TextureWidth":
                    has_texture_width = True
                elif prop_name == "_GradientScale":
                    has_gradient_scale = True
            if (
                texture_h is not None
                and not has_texture_height
                and not uses_srp_sdf_contract
            ):
                float_props.append(("_TextureHeight", texture_h))
                changed = True
            if (
                texture_w is not None
                and not has_texture_width
                and not uses_srp_sdf_contract
            ):
                float_props.append(("_TextureWidth", texture_w))
                changed = True
            if gradient_scale is not None and not has_gradient_scale:
                float_props.append(("_GradientScale", float(gradient_scale)))
                changed = True

            if (
                recompute_shader_ratios
                and not uses_srp_sdf_contract
                and _recompute_tmp_shader_scale_ratios(parse_dict, float_props)
            ):
                changed = True

        color_props = getattr(saved_props, "m_Colors", None)
        if isinstance(color_props, list):
            for i in range(len(color_props)):
                color_name = str(color_props[i][0])
                current_value = color_props[i][1]
                scales_outline_components = (
                    uses_srp_sdf_contract
                    and color_name in _MATERIAL_OUTLINE_RATIO_VECTOR_KEYS
                )
                if preserve_game_style:
                    if (
                        scales_outline_components
                        and outline_ratio != 1.0
                        and not game_outline_ratio_already_applied
                    ):
                        scaled = _color_value_to_dict(
                            current_value,
                            {"r": 0.0, "g": 0.0, "b": 0.0, "a": 0.0},
                        )
                        for channel in ("g", "b", "a"):
                            scaled[channel] *= outline_ratio
                        color_props[i] = (
                            color_name,
                            _apply_color_override(current_value, scaled),
                        )
                        changed = True
                    continue
                override = color_overrides.get(color_name)
                if (
                    uses_srp_sdf_contract
                    and color_name not in _TMP_SRP_PORTABLE_STYLE_COLOR_KEYS
                ):
                    override = None
                if isinstance(override, dict):
                    effective_override = dict(override)
                    if scales_outline_components:
                        for channel in ("g", "b", "a"):
                            if channel not in effective_override:
                                continue
                            try:
                                effective_override[channel] = (
                                    float(effective_override[channel]) * outline_ratio
                                )
                            except (TypeError, ValueError, OverflowError):
                                effective_override.pop(channel, None)
                    color_props[i] = (
                        color_name,
                        _apply_color_override(current_value, effective_override),
                    )
                    changed = True
                    continue
                if (
                    not scales_outline_components
                    or outline_ratio == 1.0
                    or game_outline_ratio_already_applied
                ):
                    continue
                scaled = _color_value_to_dict(
                    current_value,
                    {"r": 0.0, "g": 0.0, "b": 0.0, "a": 0.0},
                )
                for channel in ("g", "b", "a"):
                    scaled[channel] *= outline_ratio
                color_props[i] = (
                    color_name,
                    _apply_color_override(current_value, scaled),
                )
                changed = True

    if bool(mat_info.get("reset_keywords", False)) and prune_raster_material:
        if _reset_raster_material_keywords(parse_dict, raster_shader_properties):
            changed = True
    elif bool(mat_info.get("reset_keywords", False)):
        if hasattr(parse_dict, "m_ShaderKeywords"):
            try:
                parse_dict.m_ShaderKeywords = ""
                changed = True
            except Exception:
                pass
        if hasattr(parse_dict, "m_ValidKeywords"):
            try:
                parse_dict.m_ValidKeywords = []
                changed = True
            except Exception:
                pass
        if hasattr(parse_dict, "m_InvalidKeywords"):
            try:
                parse_dict.m_InvalidKeywords = []
                changed = True
            except Exception:
                pass
    return changed


def find_assets_files(
    game_path: str,
    lang: Language = "ko",
    target_files: set[str] | None = None,
    exclude_exts: set[str] | None = None,
) -> list[str]:
    """Collect candidate Unity assets through the scanner module."""
    return _find_assets_files_impl(
        game_path,
        lang=lang,
        target_files=target_files,
        exclude_exts=exclude_exts,
        data_path_resolver=get_data_path,
        log_console=_log_console,
    )


def _scan_fonts_from_env(
    env: Any,
    file_name: str,
    lang: Language = "ko",
    detect_ps5_swizzle: bool = False,
    scan_ttf: bool = True,
    scan_sdf: bool = True,
    phase_callback: Callable[[str, JsonDict], None] | None = None,
) -> dict[str, list[JsonDict]]:
    """Compatibility facade for in-process environment scanning."""
    return _scan_fonts_from_env_impl(
        env,
        file_name,
        lang=lang,
        detect_ps5_swizzle=detect_ps5_swizzle,
        scan_ttf=scan_ttf,
        scan_sdf=scan_sdf,
        phase_callback=phase_callback,
        log_console=_log_console,
        debug_log=debug_parse_log,
    )


def _scan_fonts_in_asset_file(
    assets_file: str,
    generator: TypeTreeGenerator | None,
    lang: Language = "ko",
    detect_ps5_swizzle: bool = False,
    scan_ttf: bool = True,
    scan_sdf: bool = True,
    phase_callback: Callable[[str, JsonDict], None] | None = None,
) -> tuple[dict[str, list[JsonDict]], str | None]:
    """Compatibility facade preserving runtime dependency patch points."""
    return _scan_fonts_in_asset_file_impl(
        assets_file,
        generator,
        lang=lang,
        detect_ps5_swizzle=detect_ps5_swizzle,
        scan_ttf=scan_ttf,
        scan_sdf=scan_sdf,
        phase_callback=phase_callback,
        load_environment=load_unitypy,
        close_environment=close_unitypy_env,
        scan_environment=_scan_fonts_from_env,
    )


def get_compile_method(datapath: str) -> str:
    """KR: 데이터 폴더의 컴파일 방식을 Mono/Il2cpp로 판별합니다.
    EN: Determines the compile method (Mono/Il2cpp) of the data folder.
    """
    metadata_path = os.path.join(
        datapath, "il2cpp_data", "Metadata", "global-metadata.dat"
    )
    # global-metadata.dat is authoritative. Older releases of this tool put
    # Il2CppDumper's DummyDll directory at <Game>_Data/Managed, so checking
    # Managed first can permanently misclassify a real IL2CPP player as Mono.
    if os.path.isfile(metadata_path):
        return "Il2cpp"
    if os.path.isdir(os.path.join(datapath, "Managed")):
        return "Mono"
    return "Il2cpp"


def _create_generator(
    unity_version: str,
    game_path: str,
    data_path: str,
    compile_method: str,
    lang: Language = "ko",
    cache_root: str | None = None,
) -> TypeTreeGenerator:
    """KR: Mono DLL 또는 외부 캐시 IL2CPP DummyDll로 타입트리를 구성합니다.
    EN: Configure TypeTrees from Mono DLLs or externally cached IL2CPP DummyDlls.
    """
    try:
        return create_type_tree_generator(
            unity_version,
            game_path,
            data_path,
            compile_method,
            cache_root=cache_root,
            log=_log_console,
        )
    except ImportError as exc:
        if lang == "ko":
            raise RuntimeError(
                "TypeTreeGeneratorAPI가 설치되지 않아 TMP 폰트 타입트리를 "
                "생성할 수 없습니다."
            ) from exc
        raise RuntimeError(
            "TypeTreeGeneratorAPI is required to generate TMP typetrees."
        ) from exc


def _build_scan_worker_server_command(
    game_path: str,
    *,
    lang: Language,
    detect_ps5_swizzle: bool,
    scan_ttf: bool,
    scan_sdf: bool,
) -> list[str]:
    """KR: 현재 소스/동결 실행 환경에 맞는 영구 워커 명령을 구성합니다.
    EN: Build the persistent-worker command for source or frozen execution.
    """
    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        command = [sys.executable, os.path.abspath(__file__)]
    command.extend(
        [
            "--gamepath",
            game_path,
            "--_scan-worker-server",
            "--_scan-worker-lang",
            lang,
        ]
    )
    if detect_ps5_swizzle:
        command.append("--ps5-swizzle")
    if scan_ttf and not scan_sdf:
        command.append("--_scan-ttf-only")
    elif scan_sdf and not scan_ttf:
        command.append("--_scan-sdf-only")
    return command


def _normalize_scan_pool_result(
    result: ScanPoolResult,
) -> tuple[dict[str, list[JsonDict]], str | None]:
    """KR: 프로토콜 payload를 기존 스캔 반환 형식으로 정규화합니다.
    EN: Normalize a protocol payload to the legacy scan return shape.
    """
    payload = result.payload if isinstance(result.payload, dict) else {}
    ttf_raw = payload.get("ttf", [])
    sdf_raw = payload.get("sdf", [])
    scanned: dict[str, list[JsonDict]] = {
        "ttf": list(ttf_raw) if isinstance(ttf_raw, list) else [],
        "sdf": list(sdf_raw) if isinstance(sdf_raw, list) else [],
    }
    payload_error = payload.get("error")
    errors = [
        text
        for text in (
            result.error,
            result.warning,
            payload_error if isinstance(payload_error, str) else None,
        )
        if isinstance(text, str) and text.strip()
    ]
    return scanned, " | ".join(errors) if errors else None


def scan_fonts(
    game_path: str,
    lang: Language = "ko",
    target_files: set[str] | None = None,
    exclude_exts: set[str] | None = None,
    isolate_files: bool = True,
    scan_jobs: int = 1,
    ps5_swizzle: bool = False,
    scan_ttf: bool = True,
    scan_sdf: bool = True,
    scan_stall_seconds: float = DEFAULT_STALL_SECONDS,
) -> dict[str, list[JsonDict]]:
    """KR: 게임 에셋을 스캔해 TTF/SDF 폰트 목록을 반환합니다.

    target_files가 있으면 해당 파일만 스캔합니다.
    exclude_exts가 있으면 해당 확장자는 스캔에서 제외합니다.
    isolate_files=True면 재사용 워커 프로세스로 스캔해 크래시를 격리합니다.
    scan_jobs는 영구 워커 풀의 크기입니다.
    scan_stall_seconds는 CPU/I/O/단계 진행이 모두 멈춘 시간만 측정하며,
    전체 파일 처리 시간에는 제한을 두지 않습니다.
    EN: Scans game assets and returns a list of TTF/SDF fonts.

    If target_files is provided, only those files are scanned.
    If exclude_exts is provided, those extensions are excluded from scanning.
    If isolate_files=True, scans via reusable worker processes to isolate crashes.
    scan_jobs controls the persistent worker pool size.
    scan_stall_seconds measures only CPU/I/O/protocol inactivity; it does not
    impose a total per-file wall-clock limit.
    """
    scan_ttf = bool(scan_ttf)
    scan_sdf = bool(scan_sdf)
    if not scan_ttf and not scan_sdf:
        return {"ttf": [], "sdf": []}

    data_path = get_data_path(game_path, lang=lang)
    assets_files = find_assets_files(
        game_path,
        lang=lang,
        target_files=target_files,
        exclude_exts=exclude_exts,
    )
    generator: TypeTreeGenerator | None = None
    # KR: 격리 워커는 자체 generator를 만들며, TTF-only 스캔은 TypeTree가 필요 없습니다.
    # EN: Isolated workers create their own generator, and TTF-only scans need no TypeTree.
    if not isolate_files and scan_sdf:
        unity_version = get_unity_version(game_path, lang=lang)
        compile_method = get_compile_method(data_path)
        generator = _create_generator(
            unity_version, game_path, data_path, compile_method, lang=lang
        )

    fonts: dict[str, list[JsonDict]] = {
        "ttf": [],
        "sdf": [],
    }

    total_files = len(assets_files)
    try:
        scan_jobs = int(scan_jobs)
    except Exception:
        scan_jobs = 1
    if scan_jobs < 1:
        scan_jobs = 1
    try:
        scan_stall_seconds = float(scan_stall_seconds)
    except Exception:
        scan_stall_seconds = DEFAULT_STALL_SECONDS
    if scan_stall_seconds < 0:
        scan_stall_seconds = 0.0
    if lang == "ko":
        if target_files:
            _log_console(
                f"[scan_fonts] --target-file 기준 스캔 시작: {total_files}개 파일"
            )
        else:
            _log_console(f"[scan_fonts] 전체 스캔 시작: {total_files}개 파일")
    else:
        if target_files:
            _log_console(
                f"[scan_fonts] Starting target-file scan: {total_files} file(s)"
            )
        else:
            _log_console(f"[scan_fonts] Starting full scan: {total_files} file(s)")

    if isolate_files and total_files > 0:
        max_workers = min(scan_jobs, total_files)
        if lang == "ko":
            _log_console(
                f"[scan_fonts] 영구 워커 모드: {max_workers}개 "
                f"(워커당 최대 {DEFAULT_MAX_JOBS_PER_WORKER}개 파일 재사용)"
            )
        else:
            _log_console(
                f"[scan_fonts] Persistent worker mode: {max_workers} "
                f"(recycle after {DEFAULT_MAX_JOBS_PER_WORKER} files per worker)"
            )
        if scan_stall_seconds > 0:
            if lang == "ko":
                _log_console(
                    "[scan_fonts] 무활동 정지 판정: "
                    f"{float(scan_stall_seconds):g}초 "
                    "(총 처리시간 제한 아님)"
                )
            else:
                _log_console(
                    "[scan_fonts] Inactivity stall threshold: "
                    f"{float(scan_stall_seconds):g}s "
                    "(not a total runtime limit)"
                )

        command = _build_scan_worker_server_command(
            game_path,
            lang=lang,
            detect_ps5_swizzle=ps5_swizzle,
            scan_ttf=scan_ttf,
            scan_sdf=scan_sdf,
        )

        def _report_progress(
            completed: int,
            total: int,
            result: ScanPoolResult,
        ) -> None:
            file_name = os.path.basename(result.asset_path)
            if lang == "ko":
                _log_console(f"[scan_fonts] 진행 {completed}/{total}: {file_name}")
            else:
                _log_console(
                    f"[scan_fonts] Progress {completed}/{total}: {file_name}"
                )

        pool_results = PersistentScanWorkerPool(
            command,
            worker_count=max_workers,
            max_retries=1,
            stall_seconds=scan_stall_seconds,
            max_jobs_per_worker=DEFAULT_MAX_JOBS_PER_WORKER,
            progress_callback=_report_progress,
        ).scan(assets_files)

        for result in pool_results:
            processed_file_name = os.path.basename(result.asset_path)
            scanned, worker_error = _normalize_scan_pool_result(result)
            if worker_error:
                if lang == "ko":
                    _log_console(
                        f"[scan_fonts] 워커 경고: {processed_file_name} | {worker_error}"
                    )
                else:
                    _log_console(
                        f"[scan_fonts] Worker warning: {processed_file_name} | {worker_error}"
                    )
            _log_scan_result_details(
                processed_file_name or f"index_{result.index}",
                scanned,
            )
            fonts["ttf"].extend(scanned.get("ttf", []))
            fonts["sdf"].extend(scanned.get("sdf", []))
    else:
        for idx, assets_file in enumerate(assets_files, start=1):
            fn = os.path.basename(assets_file)
            if lang == "ko":
                _log_console(f"[scan_fonts] 진행 {idx}/{total_files}: {fn}")
            else:
                _log_console(f"[scan_fonts] Progress {idx}/{total_files}: {fn}")

            scanned, load_error = _scan_fonts_in_asset_file(
                assets_file,
                generator,
                lang=lang,
                detect_ps5_swizzle=ps5_swizzle,
                scan_ttf=scan_ttf,
                scan_sdf=scan_sdf,
            )
            if load_error:
                _log_console(f"[scan_fonts] {load_error}")
                continue
            _log_scan_result_details(fn, scanned)
            fonts["ttf"].extend(scanned.get("ttf", []))
            fonts["sdf"].extend(scanned.get("sdf", []))

    return fonts


def parse_fonts(
    game_path: str,
    lang: Language = "ko",
    target_files: set[str] | None = None,
    exclude_exts: set[str] | None = None,
    scan_jobs: int = 1,
    ps5_swizzle: bool = False,
    scan_stall_seconds: float = DEFAULT_STALL_SECONDS,
) -> str:
    """KR: 스캔한 폰트를 JSON으로 저장하고 결과 파일 경로를 반환합니다.

    target_files가 있으면 해당 파일만 파싱합니다.
    exclude_exts가 있으면 해당 확장자는 스캔에서 제외합니다.
    EN: Saves scanned fonts as JSON and returns the result file path.

    If target_files is provided, only those files are parsed.
    If exclude_exts is provided, those extensions are excluded from scanning.
    """
    # KR: parse 모드는 재사용 워커 풀로 스캔해 UnityPy 하드 크래시를 격리합니다.
    # EN: Parse mode scans via a reusable worker pool to isolate UnityPy hard crashes.
    fonts = scan_fonts(
        game_path,
        lang=lang,
        target_files=target_files,
        exclude_exts=exclude_exts,
        isolate_files=True,
        scan_jobs=scan_jobs,
        ps5_swizzle=ps5_swizzle,
        scan_stall_seconds=scan_stall_seconds,
    )
    game_name = os.path.basename(game_path)
    output_file = os.path.join(get_script_dir(), f"{game_name}.json")

    result: dict[str, JsonDict] = {}

    for font in fonts["ttf"]:
        key = (
            f"{font['file']}|{font['assets_name']}|{font['name']}|TTF|{font['path_id']}"
        )
        result[key] = {
            "File": font["file"],
            "assets_name": font["assets_name"],
            "Path_ID": font["path_id"],
            "Type": "TTF",
            "Name": font["name"],
            "Replace_to": "",
        }

    for font in fonts["sdf"]:
        key = (
            f"{font['file']}|{font['assets_name']}|{font['name']}|SDF|{font['path_id']}"
        )
        if ps5_swizzle:
            swizzle_flag = "True" if parse_bool_flag(font.get("swizzle")) else "False"
            process_swizzle_flag = (
                "True" if parse_bool_flag(font.get("process_swizzle")) else "False"
            )
            entry: JsonDict = {
                "File": font["file"],
                "assets_name": font["assets_name"],
                "Path_ID": font["path_id"],
                "Type": "SDF",
                "Name": font["name"],
                "force_raster": "False",
                "swizzle": swizzle_flag,
                "process_swizzle": process_swizzle_flag,
                "Replace_to": "",
            }
        else:
            entry = {
                "File": font["file"],
                "assets_name": font["assets_name"],
                "Path_ID": font["path_id"],
                "Type": "SDF",
                "Name": font["name"],
                "force_raster": "False",
                "Replace_to": "",
            }
        result[key] = entry

    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=4, ensure_ascii=False)

    if lang == "ko":
        _log_console(f"폰트 정보가 '{output_file}'에 저장되었습니다.")
        _log_console(f"  - TTF 폰트: {len(fonts['ttf'])}개")
        _log_console(f"  - SDF 폰트: {len(fonts['sdf'])}개")
    else:
        _log_console(f"Font information saved to '{output_file}'.")
        _log_console(f"  - TTF fonts: {len(fonts['ttf'])}")
        _log_console(f"  - SDF fonts: {len(fonts['sdf'])}")
    return output_file


def _format_byte_size(num_bytes: int) -> str:
    size = float(max(0, int(num_bytes or 0)))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes or 0)} B"


def _dedupe_preserve_order_str(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in values:
        key = str(item).strip()
        if not key:
            continue
        lowered = key.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        ordered.append(key)
    return ordered


def _build_font_asset_name_candidates(
    normalized: str,
    prefer_raster: bool = False,
) -> tuple[list[str], list[str]]:
    raw_name = str(normalized).strip()

    def _strip_render_suffix(name: str) -> str:
        if name.endswith(" SDF"):
            return name[: -len(" SDF")]
        if name.endswith(" Raster"):
            return name[: -len(" Raster")]
        return name

    base_name = _strip_render_suffix(raw_name)
    if prefer_raster:
        name_candidates = _dedupe_preserve_order_str(
            [
                raw_name if raw_name.endswith(" Raster") else "",
                f"{base_name} Raster",
            ]
        )
    else:
        name_candidates = _dedupe_preserve_order_str(
            [
                raw_name if not raw_name.endswith(" Raster") else "",
                f"{base_name} SDF",
            ]
        )

    font_name_candidates = _dedupe_preserve_order_str(
        [raw_name, base_name] + name_candidates
    )
    return font_name_candidates, name_candidates


_BULK_SDF_PADDING_VARIANTS = (5, 7, 15)
_RASTER_ATLAS_PADDING = 5


def _select_builtin_bulk_padding_variant(
    normalized: str,
    source_padding: float | int | None,
) -> int | None:
    base_name = normalize_font_name(normalized).strip().lower()
    if base_name not in {"nanumgothic", "mulmaru"}:
        return None
    try:
        numeric_padding = float(source_padding) if source_padding is not None else 0.0
    except Exception:
        numeric_padding = 0.0
    if numeric_padding <= 0:
        return None
    # Never choose a smaller baked margin when a sufficient preset exists;
    # preserved outline / glow / underlay styles could otherwise be clipped.
    for value in sorted(_BULK_SDF_PADDING_VARIANTS):
        if float(value) >= numeric_padding:
            return int(value)
    # Let the TTF-backed dynamic generator bake the exact required margin.
    return None


def select_replacement_asset_padding(
    replacement_font: str,
    source_padding_hint: float | int | None,
    selected_builtin_padding: int | None,
    *,
    prefer_raster: bool = False,
) -> int | None:
    if _resolve_ttf_source_path(str(replacement_font)) is None:
        return None
    # Bitmap shaders have no SDF effect margin, so inheriting a large SDF
    # padding wastes atlas space and reduces the generated point size. Five
    # transparent texels cover TMP's one-texel bitmap baseline plus its
    # optional four-texel extra-padding UV expansion.
    if prefer_raster:
        return _RASTER_ATLAS_PADDING
    if selected_builtin_padding is not None:
        return int(selected_builtin_padding)
    try:
        numeric_padding = int(math.ceil(float(source_padding_hint or 0)))
    except Exception:
        numeric_padding = 0
    return numeric_padding if numeric_padding > 0 else 7


def _iter_kr_asset_roots(
    kr_assets: str,
    padding_variant: int | None = None,
) -> list[str]:
    roots: list[str] = []
    if padding_variant is not None:
        roots.append(os.path.join(kr_assets, f"Padding_{int(padding_variant)}"))
    roots.append(kr_assets)
    return roots


def _candidate_font_file_paths(source: str, script_dir: str) -> list[str]:
    raw = strip_wrapping_quotes_repeated(str(source))
    normalized = normalize_font_name(raw)
    source_names = _dedupe_preserve_order_str([raw, normalized])
    roots = _dedupe_preserve_order_str(
        [
            "",
            os.getcwd(),
            script_dir,
            os.path.join(script_dir, "KR_ASSETS"),
        ]
    )
    candidates: list[str] = []

    for name in source_names:
        if not name:
            continue
        direct_names = [name]
        base, ext = os.path.splitext(name)
        if ext.lower() not in {".ttf", ".otf"}:
            direct_names.extend([f"{name}.ttf", f"{name}.otf"])
        for direct_name in direct_names:
            if os.path.isabs(direct_name):
                candidates.append(direct_name)
                continue
            for root in roots:
                if root:
                    candidates.append(os.path.join(root, direct_name))
                else:
                    candidates.append(direct_name)

    return _dedupe_preserve_order_str(candidates)


def _resolve_ttf_source_path(source: str, script_dir: str | None = None) -> str | None:
    if script_dir is None:
        script_dir = get_script_dir()
    for candidate in _candidate_font_file_paths(source, script_dir):
        if not os.path.isfile(candidate):
            continue
        if os.path.splitext(candidate)[1].lower() not in {".ttf", ".otf"}:
            continue
        return os.path.abspath(candidate)
    return None


def _find_bundled_ttf_path(names: Iterable[str], asset_roots: Iterable[str]) -> str | None:
    for name in names:
        for extension in (".ttf", ".otf"):
            for root in asset_roots:
                path = os.path.join(root, f"{name}{extension}")
                if os.path.isfile(path):
                    return path
    return None


@lru_cache(maxsize=2)
def _read_font_bytes_cached(path: str, mtime_ns: int, size: int) -> bytes:
    with open(path, "rb") as stream:
        return stream.read()


def _read_font_bytes(path: str | None) -> bytes | None:
    if not path:
        return None
    try:
        path = os.path.realpath(path)
        stat = os.stat(path)
        return _read_font_bytes_cached(path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def load_ttf_font_bytes(font_name: str) -> bytes | None:
    """Load only the font binary. Explicit filenames take priority over presets."""
    script_dir = get_script_dir()
    source = strip_wrapping_quotes_repeated(str(font_name))
    if os.path.splitext(source)[1].lower() in {".ttf", ".otf"}:
        explicit = _resolve_ttf_source_path(source, script_dir)
        if explicit is not None:
            return _read_font_bytes(explicit)
    names, _ = _build_font_asset_name_candidates(normalize_font_name(source))
    roots = _iter_kr_asset_roots(os.path.join(script_dir, "KR_ASSETS"))
    bundled = _find_bundled_ttf_path(names, roots)
    return _read_font_bytes(bundled or _resolve_ttf_source_path(source, script_dir))


def _fallback_font_display_name(fallback_name: str) -> str:
    raw = strip_wrapping_quotes_repeated(str(fallback_name)).strip()
    if not raw:
        return "Font"
    base = os.path.basename(raw)
    if base:
        raw = base
    return normalize_font_name(raw).strip() or "Font"


def _dedupe_nonempty_strings(values: Iterable[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _read_ttf_name_records(name_table: Any, name_ids: set[int]) -> list[str]:
    names: list[str] = []
    for record in getattr(name_table, "names", []) or []:
        if int(getattr(record, "nameID", -1)) not in name_ids:
            continue
        try:
            value = record.toUnicode()
        except Exception:
            continue
        names.append(value)
    return _dedupe_nonempty_strings(names)


def read_ttf_font_metadata(
    ttf_data: bytes,
    fallback_name: str = "",
    font_size: float | int = 16.0,
) -> JsonDict:
    fallback = _fallback_font_display_name(fallback_name)
    metadata: JsonDict = {
        "parsed": False,
        "font_names": [],
        "ascent": None,
        "descent": None,
        "line_spacing": None,
    }
    if TTFont is None:
        return metadata

    try:
        size = float(font_size or 16.0)
    except Exception:
        size = 16.0
    if size <= 0:
        size = 16.0

    try:
        with TTFont(io.BytesIO(bytes(ttf_data)), lazy=True) as ttf:
            name_table = ttf.get("name")
            name_candidates: list[str] = []
            if name_table is not None:
                name_candidates.extend(_read_ttf_name_records(name_table, {16}))
                try:
                    name_candidates.append(name_table.getBestFamilyName())
                except Exception:
                    pass
                name_candidates.extend(_read_ttf_name_records(name_table, {1}))
            metadata["font_names"] = _dedupe_nonempty_strings(
                name_candidates + [fallback]
            )

            units_per_em = 1000
            head = ttf.get("head")
            if head is not None:
                units_per_em = int(getattr(head, "unitsPerEm", units_per_em) or 1000)
            units_per_em = max(1, units_per_em)

            ascent = descent = line_gap = None
            hhea = ttf.get("hhea")
            if hhea is not None:
                ascent = float(getattr(hhea, "ascent", 0) or 0)
                descent = float(getattr(hhea, "descent", 0) or 0)
                line_gap = float(getattr(hhea, "lineGap", 0) or 0)
            if ascent is None or descent is None:
                os2_table = ttf.get("OS/2")
                if os2_table is not None:
                    ascent = float(getattr(os2_table, "usWinAscent", 0) or 0)
                    descent = -float(getattr(os2_table, "usWinDescent", 0) or 0)
                    line_gap = float(getattr(os2_table, "sTypoLineGap", 0) or 0)

            if ascent is not None and descent is not None:
                if line_gap is None:
                    line_gap = 0.0
                scale = size / float(units_per_em)
                metadata["ascent"] = float(ascent * scale)
                metadata["descent"] = float(descent * scale)
                metadata["line_spacing"] = float((ascent - descent + line_gap) * scale)
            metadata["parsed"] = True
    except Exception:
        return metadata

    return metadata


def apply_ttf_metadata_to_font(
    font: Any,
    ttf_data: bytes,
    fallback_name: str = "",
) -> JsonDict:
    metadata = read_ttf_font_metadata(
        ttf_data,
        fallback_name=fallback_name,
        font_size=getattr(font, "m_FontSize", 16.0),
    )
    font_names = metadata.get("font_names")
    if (
        metadata.get("parsed")
        and isinstance(font_names, list)
        and font_names
        and hasattr(font, "m_FontNames")
    ):
        font.m_FontNames = font_names
    for attr, key in (
        ("m_Ascent", "ascent"),
        ("m_Descent", "descent"),
        ("m_LineSpacing", "line_spacing"),
    ):
        value = metadata.get(key)
        if value is not None and hasattr(font, attr):
            setattr(font, attr, float(value))
    return metadata


def resolve_charset_source(
    charset_source: str | None,
    script_dir: str | None = None,
) -> str:
    """KR: TTF->SDF 생성에 사용할 글자셋 인자를 파일 경로 또는 리터럴 문자열로 정규화합니다.
    EN: Normalize the charset argument for TTF-to-SDF generation as a path or literal text.
    """
    if script_dir is None:
        script_dir = get_script_dir()
    if not charset_source:
        return os.path.join(script_dir, "CharList_3911.txt")

    raw = strip_wrapping_quotes_repeated(str(charset_source)).strip()
    if not raw:
        return os.path.join(script_dir, "CharList_3911.txt")

    candidates = [raw]
    if not os.path.isabs(raw):
        candidates.extend(
            [
                os.path.join(os.getcwd(), raw),
                os.path.join(script_dir, raw),
            ]
        )
    for candidate in _dedupe_preserve_order_str(candidates):
        if os.path.exists(candidate):
            return os.path.abspath(candidate)
    return raw


@lru_cache(maxsize=1)
def _load_generated_font_assets_cached(
    script_dir: str,
    ttf_path: str,
    prefer_raster: bool = False,
    atlas_padding: int = 7,
    charset_source: str | None = None,
) -> JsonDict:
    try:
        import make_sdf as make_sdf_module
    except Exception as e:
        _log_warning(f"[make_sdf] import failed: {e!r}")
        return {}

    try:
        with open(ttf_path, "rb") as f:
            ttf_data = f.read()
    except Exception as e:
        _log_warning(f"[make_sdf] failed to read TTF: {ttf_path} ({e!r})")
        return {}

    try:
        charset_text = make_sdf_module._load_charset_text(
            resolve_charset_source(charset_source, script_dir)
        )
        unicodes = make_sdf_module._text_to_unicodes(charset_text)
    except Exception as e:
        _log_warning(f"[make_sdf] failed to load charset: {e!r}")
        return {}

    if not unicodes:
        _log_warning("[make_sdf] charset is empty.")
        return {}

    padding = max(1, int(atlas_padding or 7))
    render_mode = "raster" if prefer_raster else "sdf"
    generated = make_sdf_module.generate_sdf_assets_from_ttf(
        ttf_data=ttf_data,
        font_name=os.path.splitext(os.path.basename(ttf_path))[0],
        unicodes=unicodes,
        point_size=0,
        atlas_padding=padding,
        atlas_width=4096,
        atlas_height=4096,
        render_mode=render_mode,
        log_fn=_log_debug,
    )
    if not isinstance(generated, dict):
        _log_warning(f"[make_sdf] generation failed: {ttf_path}")
        return {}

    sdf_data = generated.get("sdf_data")
    sdf_data_normalized = generated.get("sdf_data_normalized")
    if isinstance(sdf_data, dict) and not isinstance(sdf_data_normalized, dict):
        sdf_data_normalized = normalize_sdf_data(sdf_data, deep_copy=True)

    generated_atlas_path = None
    generated_atlas = generated.get("sdf_atlas")
    if isinstance(generated_atlas, Image.Image):
        atlas_temp_dir = tempfile.mkdtemp(prefix="unity_font_replacer_generated_")
        register_temp_dir_for_cleanup(atlas_temp_dir)
        generated_atlas_path = os.path.join(atlas_temp_dir, "atlas.png")
        try:
            generated_atlas.save(generated_atlas_path, format="PNG")
        except Exception:
            shutil.rmtree(atlas_temp_dir, ignore_errors=True)
            generated_atlas_path = None
        finally:
            try:
                generated_atlas.close()
            except Exception:
                pass

    return {
        "ttf_data": generated.get("ttf_data") or ttf_data,
        "sdf_data": sdf_data,
        "sdf_data_normalized": sdf_data_normalized,
        "sdf_atlas_path": generated_atlas_path,
        "sdf_materials": generated.get("sdf_materials"),
        "sdf_swizzle": False,
        "sdf_process_swizzle": False,
        "padding_variant": padding,
    }


def _find_replacement_sdf_atlas_path(
    script_dir: str,
    normalized: str,
    prefer_raster: bool = False,
) -> str | None:
    kr_assets = os.path.join(script_dir, "KR_ASSETS")
    _, name_candidates = _build_font_asset_name_candidates(
        normalized, bool(prefer_raster)
    )
    for name_candidate in name_candidates:
        atlas_path = os.path.join(kr_assets, f"{name_candidate} Atlas.png")
        if os.path.exists(atlas_path):
            return atlas_path
    return None


@lru_cache(maxsize=128)
def _estimate_replacement_sdf_texture_bytes(
    script_dir: str,
    normalized: str,
    prefer_raster: bool = False,
) -> int:
    atlas_path = _find_replacement_sdf_atlas_path(
        script_dir,
        normalized,
        bool(prefer_raster),
    )
    if not atlas_path:
        return 0

    try:
        with Image.open(atlas_path) as atlas_image:
            width = int(atlas_image.width)
            height = int(atlas_image.height)
            try:
                channel_count = max(1, len(atlas_image.getbands()))
            except Exception:
                channel_count = 4
        if width <= 0 or height <= 0:
            return 0
        return width * height * channel_count
    except Exception:
        return 0


def _estimate_sdf_texture_batch_profile(
    file_sdf_replacements: dict[str, JsonDict],
    *,
    force_raster: bool = False,
    script_dir: str | None = None,
    batch_target_bytes: int = _AUTO_SPLIT_TEXTURE_BATCH_TARGET_BYTES,
) -> JsonDict:
    if script_dir is None:
        script_dir = get_script_dir()

    estimated_total_bytes = 0
    estimated_target_count = 0
    max_target_bytes = 0

    for info in file_sdf_replacements.values():
        if not isinstance(info, dict):
            continue
        replacement_font = str(info.get("Replace_to") or "").strip()
        if not replacement_font:
            continue
        prefer_raster = bool(force_raster) or parse_bool_flag(info.get("force_raster"))
        estimated_bytes = _estimate_replacement_sdf_texture_bytes(
            script_dir,
            normalize_font_name(replacement_font),
            prefer_raster,
        )
        if estimated_bytes <= 0:
            continue
        estimated_target_count += 1
        estimated_total_bytes += estimated_bytes
        max_target_bytes = max(max_target_bytes, estimated_bytes)

    suggested_batch_size = 0
    if estimated_target_count > 0 and max_target_bytes > 0:
        safe_target = max(1, int(batch_target_bytes or 0))
        suggested_batch_size = max(1, safe_target // max_target_bytes)
        suggested_batch_size = min(estimated_target_count, suggested_batch_size)

    return {
        "estimated_target_count": estimated_target_count,
        "estimated_total_bytes": estimated_total_bytes,
        "max_target_bytes": max_target_bytes,
        "suggested_batch_size": suggested_batch_size,
    }


@lru_cache(maxsize=2)
def _load_font_assets_cached(
    script_dir: str,
    normalized: str,
    prefer_raster: bool = False,
    padding_variant: int | None = None,
) -> JsonDict:
    """KR: KR_ASSETS에서 폰트 리소스를 읽어 캐시에 저장합니다.
    EN: Reads font resources from KR_ASSETS and stores them in cache.
    """
    kr_assets = os.path.join(script_dir, "KR_ASSETS")
    asset_roots = _iter_kr_asset_roots(kr_assets, padding_variant=padding_variant)
    # TTF/OTF sources may fall back to KR_ASSETS, but baked SDF metadata,
    # atlas, and Material must come from the exact requested padding folder.
    # Falling back to the root padding-7 assets for a padding-20 request would
    # silently produce clipped Materials and prevent dynamic regeneration.
    sdf_asset_roots = (
        [os.path.join(kr_assets, f"Padding_{int(padding_variant)}")]
        if padding_variant is not None
        else [kr_assets]
    )
    font_name_candidates, name_candidates = _build_font_asset_name_candidates(
        normalized,
        bool(prefer_raster),
    )

    ttf_data = _read_font_bytes(_find_bundled_ttf_path(font_name_candidates, asset_roots))

    sdf_data = None
    sdf_data_normalized = None
    sdf_swizzle = False
    sdf_process_swizzle = False
    for name_candidate in name_candidates:
        for asset_root in sdf_asset_roots:
            sdf_json_path = os.path.join(asset_root, f"{name_candidate}.json")
            if not os.path.exists(sdf_json_path):
                continue
            with open(sdf_json_path, "r", encoding="utf-8") as f:
                candidate_sdf_data = json.load(f)
            if not isinstance(candidate_sdf_data, dict):
                continue
            if padding_variant is not None:
                actual_padding = extract_tmp_atlas_padding(candidate_sdf_data)
                if not math.isclose(
                    float(actual_padding),
                    float(padding_variant),
                    rel_tol=0.0,
                    abs_tol=0.01,
                ):
                    _log_warning(
                        f"[font_assets] rejected mismatched cached SDF padding: "
                        f"requested={padding_variant} actual={actual_padding} "
                        f"path={sdf_json_path}"
                    )
                    continue
            sdf_data = candidate_sdf_data
            sdf_data_normalized = normalize_sdf_data(sdf_data, deep_copy=True)
            if ttf_data:
                import make_sdf as make_sdf_module

                make_sdf_module.apply_tmp_gdef_classes(
                    ttf_data,
                    sdf_data_normalized,
                )
            feature_containers = (
                sdf_data_normalized.get("m_FontFeatureTable"),
                sdf_data_normalized.get("m_KerningTable"),
                sdf_data_normalized.get("m_kerningInfo"),
            )
            has_serialized_features = any(
                isinstance(value, list) and bool(value)
                for container in feature_containers
                if isinstance(container, dict)
                for value in container.values()
            )
            if ttf_data and not has_serialized_features:
                sdf_data_normalized.update(
                    make_sdf_module.build_tmp_font_feature_payload(
                        ttf_data,
                        sdf_data_normalized,
                    )
                )
            sdf_swizzle = parse_bool_flag(sdf_data.get("swizzle"))
            sdf_process_swizzle = parse_bool_flag(sdf_data.get("process_swizzle"))
            break
        if sdf_data is not None:
            break

    sdf_atlas_path = None
    for name_candidate in name_candidates:
        for asset_root in sdf_asset_roots:
            candidate_atlas_path = os.path.join(
                asset_root, f"{name_candidate} Atlas.png"
            )
            if not os.path.exists(candidate_atlas_path):
                continue
            sdf_atlas_path = candidate_atlas_path
            break
        if sdf_atlas_path is not None:
            break

    sdf_material_data = None
    for name_candidate in name_candidates:
        for asset_root in sdf_asset_roots:
            sdf_material_path = os.path.join(
                asset_root, f"{name_candidate} Material.json"
            )
            if not os.path.exists(sdf_material_path):
                continue
            with open(sdf_material_path, "r", encoding="utf-8") as f:
                sdf_material_data = json.load(f)
            break
        if sdf_material_data is not None:
            break

    if sdf_data is None:
        sdf_atlas_path = None
        sdf_material_data = None

    return {
        "ttf_data": ttf_data,
        "sdf_data": sdf_data,
        "sdf_data_normalized": sdf_data_normalized,
        # KR: 디코드된 4096x4096 PIL 이미지는 캐시하지 않고 경로만 보관합니다.
        # EN: Cache only the path, not a decoded 4096x4096 PIL image.
        "sdf_atlas_path": sdf_atlas_path,
        "sdf_materials": sdf_material_data,
        "sdf_swizzle": sdf_swizzle,
        "sdf_process_swizzle": sdf_process_swizzle,
        "padding_variant": int(padding_variant) if padding_variant is not None else None,
    }


def load_font_assets(
    font_name: str,
    prefer_raster: bool = False,
    padding_variant: int | None = None,
    generate_sdf: bool = True,
    charset_source: str | None = None,
) -> JsonDict:
    """KR: 지정 폰트명의 교체용 리소스(TTF/SDF/Atlas/Material)를 로드합니다.
    EN: Loads replacement resources (TTF/SDF/Atlas/Material) for the specified font name.
    """
    script_dir = get_script_dir()
    source = strip_wrapping_quotes_repeated(str(font_name))
    normalized = normalize_font_name(source)
    cached_assets = _load_font_assets_cached(
        script_dir,
        normalized,
        bool(prefer_raster),
        int(padding_variant) if padding_variant is not None else None,
    )
    ttf_path = _resolve_ttf_source_path(source, script_dir)
    explicit_ttf_source = (
        ttf_path is not None
        and os.path.splitext(source)[1].lower() in {".ttf", ".otf"}
    )
    ttf_data = (
        _read_font_bytes(ttf_path)
        if explicit_ttf_source
        else cached_assets["ttf_data"] or _read_font_bytes(ttf_path)
    )

    generated_assets: JsonDict = {}
    if (
        generate_sdf
        and ttf_path
        and (
            explicit_ttf_source
            or charset_source
            or not (
                cached_assets.get("sdf_data")
                and cached_assets.get("sdf_atlas_path")
            )
        )
    ):
        generated_assets = _load_generated_font_assets_cached(
            script_dir,
            ttf_path,
            bool(prefer_raster),
            int(padding_variant) if padding_variant is not None else 7,
            resolve_charset_source(charset_source, script_dir),
        )

    generated_atlas = None
    if generated_assets.get("sdf_data") and generated_assets.get("sdf_atlas_path"):
        generated_atlas_path = generated_assets.get("sdf_atlas_path")
        if isinstance(generated_atlas_path, str) and generated_atlas_path:
            try:
                with Image.open(generated_atlas_path) as source_atlas:
                    generated_atlas = source_atlas.copy()
                    generated_atlas.load()
            except Exception:
                generated_atlas = None
        if generated_atlas is None:
            generated_assets = {}

    if generated_assets.get("sdf_data") and isinstance(
        generated_atlas, Image.Image
    ):
        return {
            "ttf_data": generated_assets.get("ttf_data") or ttf_data,
            "sdf_data": generated_assets.get("sdf_data"),
            "sdf_data_normalized": generated_assets.get("sdf_data_normalized"),
            "sdf_atlas": generated_atlas,
            "sdf_materials": generated_assets.get("sdf_materials"),
            "sdf_swizzle": generated_assets.get("sdf_swizzle"),
            "sdf_process_swizzle": bool(
                generated_assets.get("sdf_process_swizzle", False)
            ),
            "padding_variant": generated_assets.get("padding_variant"),
        }

    atlas = None
    atlas_path = cached_assets.get("sdf_atlas_path")
    if isinstance(atlas_path, str) and atlas_path:
        try:
            with Image.open(atlas_path) as source_atlas:
                atlas = source_atlas.copy()
                atlas.load()
        except Exception:
            atlas = None
    return {
        "ttf_data": ttf_data,
        "sdf_data": cached_assets["sdf_data"],
        "sdf_data_normalized": cached_assets.get("sdf_data_normalized"),
        # KR: 캐시된 atlas 객체를 재사용하여 교체 시 이미지 중복 생성을 방지합니다.
    # EN: Reuses cached atlas objects to prevent duplicate image creation during replacement.
        "sdf_atlas": atlas,
        "sdf_materials": cached_assets["sdf_materials"],
        "sdf_swizzle": cached_assets.get("sdf_swizzle"),
        "sdf_process_swizzle": bool(cached_assets.get("sdf_process_swizzle", False)),
        "padding_variant": cached_assets.get("padding_variant"),
    }


# KR: TypeTree에 정의되지 않은 trailing bytes를 ObjectReader path_id 기준으로 보존합니다.
# EN: Preserves trailing bytes not defined in TypeTree, keyed by ObjectReader path_id.
_trailing_bytes_store: dict[int, tuple[weakref.ReferenceType[Any], bytes]] = {}


def _store_trailing_bytes(obj: Any, trailing: bytes) -> None:
    obj_id = id(obj)
    if trailing:
        def _discard_dead(ref: weakref.ReferenceType[Any], key: int = obj_id) -> None:
            current = _trailing_bytes_store.get(key)
            if current is not None and current[0] is ref:
                _trailing_bytes_store.pop(key, None)

        _trailing_bytes_store[obj_id] = (
            weakref.ref(obj, _discard_dead),
            bytes(trailing),
        )
    else:
        _trailing_bytes_store.pop(obj_id, None)


def _pop_trailing_bytes(obj: Any) -> bytes:
    entry = _trailing_bytes_store.pop(id(obj), None)
    if entry is None:
        return b""
    obj_ref, trailing = entry
    return trailing if obj_ref() is obj else b""


class _TrailingBytesReplacer:
    """Stream a UnityPy Replacer followed by preserved unknown bytes."""

    __slots__ = ("base", "suffix", "size")

    def __init__(self, base: Replacer, suffix: bytes):
        self.base = base
        self.suffix = bytes(suffix)
        self.size = len(base) + len(self.suffix)

    def __len__(self) -> int:
        return self.size

    def iter_chunks(self, chunk_size: int = 1024 * 1024):
        yield from self.base.iter_chunks(chunk_size)
        if self.suffix:
            yield self.suffix

    def write_to(self, writer: Any, chunk_size: int = 1024 * 1024) -> None:
        self.base.write_to(writer, chunk_size)
        if self.suffix:
            writer.write(self.suffix)

    def read_bytes(self) -> bytes:
        return self.base.read_bytes() + self.suffix

    def cleanup(self) -> None:
        self.base.cleanup()


class _SegmentedBytesReplacer:
    """Stream byte segments without joining a full replacement object in memory."""

    __slots__ = ("segments", "size")

    def __init__(self, segments: Iterable[bytes | bytearray | memoryview]):
        self.segments = [segment for segment in segments if len(segment)]
        self.size = sum(len(segment) for segment in self.segments)

    def __len__(self) -> int:
        return self.size

    def iter_chunks(self, chunk_size: int = 1024 * 1024):
        for segment in self.segments:
            view = segment if isinstance(segment, memoryview) else memoryview(segment)
            position = 0
            while position < len(view):
                next_position = min(position + chunk_size, len(view))
                yield view[position:next_position]
                position = next_position

    def write_to(self, writer: Any, chunk_size: int = 1024 * 1024) -> None:
        for chunk in self.iter_chunks(chunk_size):
            writer.write(chunk)

    def read_bytes(self) -> bytes:
        return b"".join(bytes(segment) for segment in self.segments)

    def cleanup(self) -> None:
        for segment in self.segments:
            if isinstance(segment, memoryview):
                try:
                    segment.release()
                except Exception:
                    pass
        self.segments.clear()


def _hash_object_raw_data(obj: Any) -> tuple[int, str]:
    """Hash one serialized object's exact bytes without joining streamed replacers."""
    digest = hashlib.sha256()
    replacement = getattr(obj, "data", None)
    iter_chunks = getattr(replacement, "iter_chunks", None)
    if callable(iter_chunks):
        size = 0
        for chunk in iter_chunks(1024 * 1024):
            view = bytes(chunk)
            digest.update(view)
            size += len(view)
        return size, digest.hexdigest()
    if replacement is not None:
        raw = replacement if isinstance(replacement, bytes) else bytes(replacement)
        digest.update(raw)
        return len(raw), digest.hexdigest()

    reader = obj.reader
    original_position = reader.Position
    remaining = int(obj.byte_size)
    size = remaining
    try:
        obj.reset()
        while remaining > 0:
            chunk = reader.read_bytes(min(remaining, 1024 * 1024))
            if not chunk:
                raise EOFError(
                    f"Serialized object ended with {remaining} byte(s) remaining."
                )
            digest.update(chunk)
            remaining -= len(chunk)
    finally:
        reader.Position = original_position
    return size, digest.hexdigest()


def _collect_changed_object_manifest(env: Any) -> list[JsonDict]:
    """Collect exact identities and hashes for every ObjectReader changed in memory."""
    manifest: list[JsonDict] = []
    for obj in env.objects:
        if getattr(obj, "data", None) is None:
            continue
        size, sha256 = _hash_object_raw_data(obj)
        manifest.append(
            {
                "assets_name": str(obj.assets_file.name),
                "path_id": int(obj.path_id),
                "size": int(size),
                "sha256": sha256,
            }
        )
    manifest.sort(key=lambda item: (item["assets_name"], item["path_id"]))
    return manifest


def _validate_object_manifest(env: Any, manifest: list[JsonDict]) -> None:
    """Verify saved raw object bytes by exact SerializedFile name and signed PathID."""
    objects_by_key: dict[tuple[str, int], list[Any]] = {}
    for obj in env.objects:
        key = (str(obj.assets_file.name), int(obj.path_id))
        objects_by_key.setdefault(key, []).append(obj)

    for expected in manifest:
        key = (str(expected.get("assets_name", "")), int(expected.get("path_id", 0)))
        matches = objects_by_key.get(key, [])
        if len(matches) != 1:
            raise ValueError(
                f"saved object identity {key!r} matched {len(matches)} object(s)"
            )
        actual_size, actual_sha256 = _hash_object_raw_data(matches[0])
        expected_size = int(expected.get("size", -1))
        expected_sha256 = str(expected.get("sha256", ""))
        if actual_size != expected_size or actual_sha256 != expected_sha256:
            raise ValueError(
                f"saved object bytes differ for {key!r}: "
                f"expected {expected_size}/{expected_sha256}, "
                f"got {actual_size}/{actual_sha256}"
            )


def _append_trailing_bytes(obj: Any, trailing: bytes) -> None:
    """Append trailing bytes without materializing a file-backed Replacer."""
    if not trailing:
        return
    current = getattr(obj, "data", None)
    if isinstance(current, Replacer):
        # Avoid ObjectReader.set_raw_data() cleaning the base replacer that the
        # composite still needs. Environment cleanup releases it after saving.
        obj.data = _TrailingBytesReplacer(current, trailing)
        obj.assets_file.mark_changed()
        return
    current_data = obj.get_raw_data()
    obj.set_raw_data(current_data + trailing)


def _capture_trailing_bytes(obj: Any) -> bytes:
    """KR: TypeTree 파싱 후 읽히지 않은 trailing bytes를 캡처합니다.
    EN: Captures unread trailing bytes after TypeTree parsing.
    """
    pos = obj.reader.Position
    end = obj.byte_start + obj.byte_size
    if pos < end:
        remaining = obj.reader.read_bytes(end - pos)
        obj.reader.Position = pos
        return remaining
    return b""


def _verify_typetree_prefix_roundtrip(
    obj: Any,
    parsed_value: Any,
    consumed_size: int,
) -> None:
    """Prove that a partial TypeTree parse reproduces the original prefix."""
    if consumed_size < 0 or consumed_size > int(obj.byte_size):
        raise ValueError(
            f"Invalid partial TypeTree size {consumed_size} for {obj.byte_size} bytes."
        )
    writer = EndianBinaryWriter(b"", endian=obj.reader.endian)
    try:
        obj.save_typetree(parsed_value, writer=writer)
        serialized_prefix = writer.bytes
    finally:
        writer.dispose()
    original = obj.get_raw_data()
    expected_prefix = original[:consumed_size]
    if serialized_prefix != expected_prefix:
        raise ValueError(
            "Partial TypeTree parse is not byte-stable; refusing to preserve "
            "unclassified trailing data during an edit."
        )


def _safe_parse_as_object(obj: Any, **kwargs: Any) -> Any:
    """KR: parse_as_object()를 check_read=True로 먼저 시도하고,
    바이트 크기 불일치(중국판 Unity 등)로 실패하면 check_read=False로 재시도하고
    trailing bytes를 별도 저장소에 보존합니다.
    EN: Tries parse_as_object() with check_read=True first.
    On byte size mismatch (e.g. China Unity), retries with check_read=False
    and preserves trailing bytes in a separate store.
    """
    obj_id = id(obj)
    try:
        result = obj.parse_as_object(check_read=True, **kwargs)
        _trailing_bytes_store.pop(obj_id, None)
        return result
    except ValueError as e:
        if "Expected to read" in str(e) and "bytes" in str(e):
            result = obj.parse_as_object(check_read=False, **kwargs)
            trailing = _capture_trailing_bytes(obj)
            _verify_typetree_prefix_roundtrip(
                obj,
                result,
                int(obj.byte_size) - len(trailing),
            )
            _store_trailing_bytes(obj, trailing)
            return result
        raise


def _safe_parse_as_dict(obj: Any, **kwargs: Any) -> dict[str, Any]:
    """KR: parse_as_dict()를 check_read=True로 먼저 시도하고,
    바이트 크기 불일치로 실패하면 check_read=False로 재시도하고
    trailing bytes를 별도 저장소에 보존합니다.
    EN: Tries parse_as_dict() with check_read=True first.
    On byte size mismatch, retries with check_read=False
    and preserves trailing bytes in a separate store.
    """
    obj_id = id(obj)
    try:
        result = obj.parse_as_dict(check_read=True, **kwargs)
        _trailing_bytes_store.pop(obj_id, None)
        return result
    except ValueError as e:
        if "Expected to read" in str(e) and "bytes" in str(e):
            result = obj.parse_as_dict(check_read=False, **kwargs)
            trailing = _capture_trailing_bytes(obj)
            _verify_typetree_prefix_roundtrip(
                obj,
                result,
                int(obj.byte_size) - len(trailing),
            )
            _store_trailing_bytes(obj, trailing)
            return result
        raise


def _safe_save(obj: Any, parse_dict: Any) -> None:
    """KR: save() 후 trailing bytes가 있으면 raw data에 append합니다.
    EN: After save(), appends trailing bytes to raw data if present.
    """
    parse_dict.save()
    trailing = _pop_trailing_bytes(obj)
    _append_trailing_bytes(obj, trailing)


def _has_trailing_bytes(obj: Any) -> bool:
    """KR: 이 오브젝트에 TypeTree로 읽히지 않는 trailing bytes가 있는지 확인합니다.
    EN: Checks whether this object has trailing bytes not read by TypeTree.
    """
    entry = _trailing_bytes_store.get(id(obj))
    return entry is not None and entry[0]() is obj


class _CountingWriteStream:
    """Seekable write sink that tracks length without retaining written bytes."""

    def __init__(self) -> None:
        self._position = 0
        self._length = 0
        self.closed = False

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            position = int(offset)
        elif whence == 1:
            position = self._position + int(offset)
        elif whence == 2:
            position = self._length + int(offset)
        else:
            raise ValueError(f"invalid whence: {whence}")
        if position < 0:
            raise ValueError("negative seek position")
        self._position = position
        return position

    def read(self, size: int = -1) -> bytes:
        return b""

    def write(self, data: Any) -> int:
        size = len(data)
        self._position += size
        self._length = max(self._length, self._position)
        return size

    def close(self) -> None:
        self.closed = True


def _detect_typetree_size_mismatch(obj: Any, parsed_value: Any | None = None) -> bool:
    """Detect China-Unity-style fields omitted by TypeTree serialization.

    The previous implementation serialized into an in-memory ``BytesIO`` and
    re-read the full Texture2D.  Count the serialized bytes instead, and let
    callers pass the object they already parsed so large atlas data is neither
    duplicated nor parsed twice.
    """
    writer = None
    try:
        from UnityPy.helpers.TypeTreeHelper import write_typetree
        from UnityPy.streams import EndianBinaryWriter

        value = (
            parsed_value
            if parsed_value is not None
            else obj.read_typetree(check_read=False)
        )
        node = obj._get_typetree_node()
        writer = EndianBinaryWriter(
            _CountingWriteStream(),
            endian=obj.reader.endian,
        )
        write_typetree(value, node, writer, obj.assets_file)
        return int(writer.Length) < int(obj.byte_size)
    except Exception:
        return False
    finally:
        if writer is not None:
            try:
                writer.dispose()
            except Exception:
                pass


def _binary_patch_texture2d(
    obj: Any,
    *,
    image_data: bytes,
    width: int,
    height: int,
    lang: str = "ko",
) -> bool:
    """KR: Texture2D를 TypeTree 재직렬화 없이 바이너리 패치합니다.
    중국판 Unity 등에서 TypeTree가 커버하지 못하는 extra bytes가 있을 때 사용합니다.
    EN: Binary-patches Texture2D without TypeTree re-serialization.
    Used when extra bytes not covered by TypeTree exist (e.g. China Unity).
    """
    import struct as _struct

    original_raw = obj.get_raw_data()
    endian = ">" if getattr(obj.reader, "endian", "<") == ">" else "<"
    if (
        len(original_raw) < 48
        or not (0 < int(width) <= 0x7FFFFFFF)
        or not (0 < int(height) <= 0x7FFFFFFF)
        or not (0 < len(image_data) <= 0x7FFFFFFF)
    ):
        return False

    # KR: TypeTree 파싱으로 정확한 필드 오프셋을 구하고, 원본 raw를 직접 패치합니다.
    # EN: Obtains exact field offsets via TypeTree parsing and directly patches the original raw data.
    from UnityPy.helpers.TypeTreeHelper import TypeTreeConfig as _TTC, read_value as _rv
    from UnityPy.streams import EndianBinaryReader as _EBR
    field_offsets: dict[str, int] = {}
    field_sizes: dict[str, int] = {}
    field_values: dict[str, Any] = {}
    typetree_end: int | None = None
    _tmp_reader = None
    _root_node = None
    try:
        _tmp_reader = _EBR(original_raw, endian=obj.reader.endian)
        _tmp_config = _TTC(True, obj.assets_file, False)
        _root_node = obj._get_typetree_node()
        for _child in _root_node.m_Children:
            _pos_before = _tmp_reader.Position
            if _child.m_Name in field_offsets:
                raise ValueError(f"duplicate Texture2D field: {_child.m_Name}")
            field_offsets[_child.m_Name] = _pos_before
            if _child.m_Name == "image data" and _child.m_Type == "TypelessData":
                _image_length = int(_tmp_reader.read_int())
                if _image_length < 0 or _image_length > (
                    _tmp_reader.Length - _tmp_reader.Position
                ):
                    raise ValueError("invalid Texture2D image data length")
                _tmp_reader.Position += _image_length
                _tmp_reader.align_stream()
                field_values[_child.m_Name] = _image_length
            else:
                field_values[_child.m_Name] = _rv(
                    _child,
                    _tmp_reader,
                    _tmp_config,
                )
            field_sizes[_child.m_Name] = int(_tmp_reader.Position) - int(
                _pos_before
            )
        typetree_end = int(_tmp_reader.Position)
    except Exception:
        pass
    finally:
        if _tmp_reader is not None:
            try:
                _tmp_reader.dispose()
            except Exception:
                pass

    required_fields = {
        "m_Width",
        "m_Height",
        "m_CompleteImageSize",
        "image data",
    }
    if (
        typetree_end is None
        or _root_node is None
        or not required_fields.issubset(field_offsets)
        or any(field_sizes.get(name) != 4 for name in required_fields - {"image data"})
    ):
        return False

    image_data_size_pos = field_offsets["image data"]
    original_image_size = field_values.get("image data")
    try:
        original_width = int(field_values["m_Width"])
        original_height = int(field_values["m_Height"])
        original_complete_size = int(field_values["m_CompleteImageSize"])
        original_image_size = int(original_image_size)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if (
        not (0 < original_width <= 0x7FFFFFFF)
        or not (0 < original_height <= 0x7FFFFFFF)
        or not (0 <= original_complete_size <= 0xFFFFFFFF)
        or not (0 <= original_image_size <= 0x7FFFFFFF)
        or image_data_size_pos < 0
        or image_data_size_pos + 4 + original_image_size > typetree_end
        or typetree_end > len(original_raw)
    ):
        return False

    root_children = list(getattr(_root_node, "m_Children", []))
    image_nodes = [
        index
        for index, child in enumerate(root_children)
        if child.m_Name == "image data"
    ]
    stream_nodes = [
        index
        for index, child in enumerate(root_children)
        if child.m_Name == "m_StreamData"
    ]
    if len(image_nodes) != 1 or len(stream_nodes) > 1:
        return False
    image_node_index = image_nodes[0]
    expected_suffix = (
        ["m_StreamData"] if stream_nodes else []
    )
    actual_suffix = [child.m_Name for child in root_children[image_node_index + 1 :]]
    if actual_suffix != expected_suffix:
        # The segmented fallback reconstructs only image data and the optional
        # StreamingInfo. Refuse a layout with any other known field after the
        # image block instead of silently dropping it.
        return False

    part4_start = typetree_end
    if part4_start < image_data_size_pos or part4_start > len(original_raw):
        return False

    part1 = bytearray(memoryview(original_raw)[:image_data_size_pos])

    # KR: 정확한 오프셋으로 필드 패치 (패턴 검색 대신 직접 오프셋 사용)
    # EN: Patches fields at exact offsets (uses direct offsets instead of pattern search)
    if any(
        field_offsets[name] < 0 or field_offsets[name] + 4 > len(part1)
        for name in ("m_Width", "m_Height", "m_CompleteImageSize")
    ):
        return False
    _struct.pack_into(f"{endian}i", part1, field_offsets["m_Width"], width)
    _struct.pack_into(f"{endian}i", part1, field_offsets["m_Height"], height)
    _struct.pack_into(
        f"{endian}I",
        part1,
        field_offsets["m_CompleteImageSize"],
        len(image_data),
    )

    image_size_prefix = _struct.pack(f"{endian}i", len(image_data))
    image_block_size = len(image_size_prefix) + len(image_data)
    image_padding = b"\x00" * ((4 - image_block_size % 4) % 4)
    empty_stream_data = b""
    stream_node = next(
        (
            child
            for child in getattr(_root_node, "m_Children", [])
            if child.m_Name == "m_StreamData"
        ),
        None,
    )
    if stream_node is not None:
        from UnityPy.helpers.TypeTreeHelper import write_typetree as _write_typetree
        from UnityPy.streams import EndianBinaryWriter as _EBW

        stream_writer = _EBW(endian=obj.reader.endian)
        try:
            empty_stream_value = {
                child.m_Name: "" if child.m_Type == "string" else 0
                for child in stream_node.m_Children
            }
            _write_typetree(
                empty_stream_value,
                stream_node,
                stream_writer,
                obj.assets_file,
            )
            empty_stream_data = stream_writer.bytes
        except Exception:
            return False
        finally:
            stream_writer.dispose()
    # Copy only the normally-small unknown tail so the segmented replacer does
    # not keep the entire old Texture2D payload alive through a memoryview.
    trailing_bytes = bytes(memoryview(original_raw)[part4_start:])
    replacement = _SegmentedBytesReplacer(
        (
            part1,
            image_size_prefix,
            image_data,
            image_padding,
            empty_stream_data,
            trailing_bytes,
        )
    )
    obj.set_raw_data(replacement)

    if lang == "ko":
        _log_debug(
            f"[binary_patch_texture2d] PathID={obj.path_id} "
            f"orig_raw={len(original_raw)}B new_raw={len(replacement):,}B "
            f"trailing={len(trailing_bytes)}B"
        )
    return True


def _cleanup_replace_call_resources(func: Callable[..., bool]) -> Callable[..., bool]:
    """Remove per-call save and newly spilled payload files on exceptions."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> bool:
        tmp_path: str | None = None
        tmp_root: str | None = None
        deferred_payload_dir: str | None = None
        created_payload_dir = False
        created_temp_root: str | None = None
        try:
            bound = inspect.signature(func).bind_partial(*args, **kwargs)
            temp_root_dir = bound.arguments.get("temp_root_dir")
            if temp_root_dir is None:
                created_temp_root = tempfile.mkdtemp(
                    prefix="unity_font_replacer_call_"
                )
                register_temp_dir_for_cleanup(created_temp_root)
                bound.arguments["temp_root_dir"] = created_temp_root
                temp_root_dir = created_temp_root
            tmp_root = os.path.abspath(str(temp_root_dir))
            tmp_path = os.path.join(tmp_root, "unity_font_replacer_temp")
            supplied_payload_dir = bound.arguments.get("_deferred_payload_dir")
            if supplied_payload_dir:
                deferred_payload_dir = os.path.abspath(str(supplied_payload_dir))
            else:
                deferred_payload_root = os.path.join(
                    tmp_root, "deferred_patch_payloads"
                )
                os.makedirs(deferred_payload_root, exist_ok=True)
                deferred_payload_dir = tempfile.mkdtemp(
                    prefix="call_", dir=deferred_payload_root
                )
                bound.arguments["_deferred_payload_dir"] = deferred_payload_dir
                created_payload_dir = True
            return func(*bound.args, **bound.kwargs)
        except BaseException:
            if created_payload_dir and deferred_payload_dir:
                shutil.rmtree(deferred_payload_dir, ignore_errors=True)
            if created_temp_root:
                shutil.rmtree(created_temp_root, ignore_errors=True)
            raise
        finally:
            if tmp_path and os.path.isdir(tmp_path):
                try:
                    shutil.rmtree(tmp_path)
                except Exception:
                    pass
            if created_temp_root and os.path.isdir(created_temp_root):
                # Successful calls may leave deferred spill files for a later
                # target. Remove only empty scaffolding now; the registered,
                # uniquely-created root is cleaned at process exit otherwise.
                if created_payload_dir and deferred_payload_dir:
                    try:
                        os.rmdir(deferred_payload_dir)
                    except OSError:
                        pass
                if tmp_root:
                    deferred_payload_root = os.path.join(
                        tmp_root, "deferred_patch_payloads"
                    )
                    try:
                        os.rmdir(deferred_payload_root)
                    except OSError:
                        pass
                try:
                    os.rmdir(created_temp_root)
                except OSError:
                    pass

    return wrapper


def _retry_font_priority(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        bound = inspect.signature(func).bind(*args, **kwargs)
        disabled_sdf = set()
        while True:
            attempt = {}
            bound.arguments["_priority_attempt"] = attempt
            transaction = bound.arguments.get("deferred_transaction")
            snapshot = {
                key: copy.copy(getattr(transaction, key))
                for key in ("_plan_fingerprints", "_payload_fingerprints", "_plan_conflicts", "_failures")
            } if transaction is not None else {}
            try:
                result = func(*bound.args, **bound.kwargs)
            except Exception as exc:
                targets = set(attempt.get("targets", ()))
                eligible = set(attempt.get("eligible", ()))
                if isinstance(exc, MemoryError) or not targets or not targets <= eligible or targets & disabled_sdf:
                    raise
                for key, value in snapshot.items():
                    setattr(transaction, key, value)
                disabled_sdf.update(targets)
                lookup = bound.arguments.get("replacement_lookup")
                if lookup is None:
                    lookup, _ = build_replacement_lookup(bound.arguments["replacements"])
                file_name = os.path.basename(bound.arguments["assets_file"])
                bound.arguments["replacement_lookup"] = {
                    key: value for key, value in lookup.items()
                    if not (key[0] == "SDF" and key[1] == file_name and (key[2], key[3]) in disabled_sdf)
                }
                _log_warning(
                    f"[font_priority] SDF failed for {sorted(targets)}: {type(exc).__name__}: {exc}. "
                    "Discarding the unsaved attempt and retrying with TTF priority."
                )
                continue
            outcome = bound.arguments.get("operation_outcome")
            if outcome is not None and disabled_sdf:
                outcome["fallback_sdf_targets"] = sorted(disabled_sdf)
            return result
    return wrapper


@_retry_font_priority
@cleanup_unitypy_environments
@_cleanup_replace_call_resources
def replace_fonts_in_file(
    unity_version: str,
    game_path: str,
    assets_file: str,
    replacements: dict[str, JsonDict],
    replace_ttf: bool = True,
    replace_sdf: bool = True,
    use_game_mat: bool = False,
    use_game_line_metrics: bool = False,
    force_raster: bool = False,
    material_scale_by_padding: bool = True,
    outline_ratio: float = 1.0,
    prefer_original_compress: bool = True,
    temp_root_dir: str | None = None,
    generator: TypeTreeGenerator | None = None,
    replacement_lookup: dict[tuple[str, str, str, int], str] | None = None,
    ps5_swizzle: bool = False,
    preview_export: bool = False,
    preview_root: str | None = None,
    prefer_builtin_padding_variants: bool = False,
    charset_source: str | None = None,
    asset_file_index: dict[str, Any] | None = None,
    deferred_texture_plans: dict[str, dict[str, Any]] | None = None,
    deferred_material_plans: dict[str, dict[str, Any]] | None = None,
    deferred_material_atlas_plans: dict[str, dict[str, Any]] | None = None,
    collected_material_atlas_plans: dict[str, JsonDict] | None = None,
    patched_material_identities: set[str] | None = None,
    pending_external_patch_files: set[str] | None = None,
    logical_file_key: str | None = None,
    phase_callback: Callable[[str, JsonDict], None] | None = None,
    lang: Language = "ko",
    deferred_transaction: _DeferredPatchTransaction | None = None,
    operation_outcome: JsonDict | None = None,
    freeze_dynamic: bool = False,
    font_priority: bool = True,
    allow_unsafe_gui_text_fallback: bool = False,
    allow_unsafe_full_color_shader_fallback: bool = False,
    _deferred_payload_dir: str | None = None,
    _priority_attempt: JsonDict | None = None,
) -> bool:
    """KR: 단일 assets 파일의 TTF/SDF 폰트를 교체하고 저장합니다.

    기본 모드는 줄 간격 관련 메트릭(LineHeight/Ascender/Descender 등)을 게임 원본 비율로 보정해
    교체 pointSize에 맞춰 적용합니다.
    use_game_line_metrics=True면 게임 원본 줄 간격 메트릭을 그대로 사용합니다.
    pointSize는 옵션과 무관하게 교체 폰트 값을 유지합니다.
    material_scale_by_padding은 이전 호출자 호환을 위해 유지됩니다. SDF 스타일 값은 padding 비율로
    곱하지 않습니다. 기본은 교체 Material의 호환 스타일값, use_game_mat=True면 게임 스타일값을 쓰며,
    atlas 고유 값과 공식 shader ratio는 두 모드에서 항상 안전하게 갱신합니다.
    outline_ratio는 현재 선택된 Material 기준의 classic/SRP outline 두께와 softness에 배율로 적용합니다.
    freeze_dynamic=True면 Dynamic FontAsset을 Static으로 고정하고 runtime source Font PPtr을 해제합니다.
    prefer_original_compress=True면 원본 압축 우선, False면 무압축 계열 우선 저장 전략을 사용합니다.
    ps5_swizzle=True면 대상 Atlas의 swizzle 상태를 판별해 교체 Atlas를 자동 swizzle/unswizzle합니다.
    preview_export=True면 preview 폴더에 Atlas/Glyph crop 미리보기를 저장합니다.
    ps5_swizzle=True일 때는 unswizzle 기준으로 저장합니다.
    temp_root_dir가 지정되면 임시 저장 디렉터리 루트로 사용하고, 생략하면 시스템 임시
    디렉터리에 호출별 격리 루트를 생성합니다.
    EN: Replaces TTF/SDF fonts in a single assets file and saves it.

    Default mode adjusts line-spacing metrics (LineHeight/Ascender/Descender etc.) by the game's original ratio
    and applies them scaled to the replacement pointSize.
    use_game_line_metrics=True uses the game's original line-spacing metrics as-is.
    pointSize always retains the replacement font's value regardless of options.
    material_scale_by_padding is retained for caller compatibility. SDF style values are not
    multiplied by a padding ratio. The default uses compatible replacement-Material style values,
    while use_game_mat=True keeps game style; atlas-specific values and official shader ratios are
    safely updated in both modes.
    outline_ratio multiplies the selected Material's classic or SRP outline thickness and softness.
    freeze_dynamic=True freezes Dynamic FontAssets to Static and clears their runtime source Font PPtr.
    prefer_original_compress=True uses original compression first; False uses uncompressed-first strategy.
    ps5_swizzle=True detects target Atlas swizzle state and auto-swizzles/unswizzles the replacement Atlas.
    preview_export=True saves Atlas/Glyph crop previews to the preview folder.
    When ps5_swizzle=True, saves based on unswizzle.
    temp_root_dir, if specified, is used as the temp storage directory root. Otherwise,
    an isolated per-call root is created under the system temporary directory.
    """
    fn_without_path = os.path.basename(assets_file)
    if operation_outcome is not None:
        operation_outcome.clear()
    current_file_key = _resolve_current_file_key(assets_file, logical_file_key)
    data_path = get_data_path(game_path, lang=lang)
    if temp_root_dir is None:
        raise RuntimeError("A per-call temporary root was not initialized")
    tmp_root = os.path.abspath(temp_root_dir)
    tmp_path = os.path.join(tmp_root, "unity_font_replacer_temp")
    register_temp_dir_for_cleanup(tmp_path)
    bundle_signatures = BUNDLE_SIGNATURES
    source_bundle_signature = _read_bundle_signature(assets_file, bundle_signatures)

    if not os.path.exists(tmp_root):
        os.makedirs(tmp_root, exist_ok=True)

    if os.path.exists(tmp_path):
        shutil.rmtree(tmp_path)
    os.makedirs(tmp_path, exist_ok=True)
    deferred_payload_dir = _deferred_payload_dir or os.path.join(
        tmp_root, "deferred_patch_payloads"
    )
    os.makedirs(deferred_payload_dir, exist_ok=True)
    register_temp_dir_for_cleanup(deferred_payload_dir)

    phase_started_at = time.perf_counter()
    _emit_phase_callback(
        phase_callback,
        "load_begin",
        file=fn_without_path,
        path=assets_file,
    )
    env = load_unitypy(assets_file)
    _emit_phase_callback(
        phase_callback,
        "load_end",
        file=fn_without_path,
        elapsed_sec=(time.perf_counter() - phase_started_at),
    )
    env_file = getattr(env, "file", None)
    if env_file is None:
        files = getattr(env, "files", None)
        if isinstance(files, dict) and len(files) == 1:
            env_file = next(iter(files.values()))
    if env_file is None:
        raise RuntimeError(
            "Could not determine primary UnityPy file object for saving."
        )
    if not preview_export:
        _ensure_custom_unitypy_streaming_save(lang=lang)
    if generator is None and replace_sdf:
        compile_method = get_compile_method(data_path)
        generator = _create_generator(
            unity_version, game_path, data_path, compile_method, lang=lang
        )
    env.typetree_generator = generator
    if replacement_lookup is None:
        replacement_lookup, _ = build_replacement_lookup(replacements)
    replacement_meta_lookup: dict[tuple[str, str, str, int], JsonDict] = {}
    preview_target_lookup: dict[tuple[str, str, int], JsonDict] = {}
    for info in replacements.values():
        if not isinstance(info, dict):
            continue
        type_raw = info.get("Type")
        file_raw = info.get("File")
        assets_raw = info.get("assets_name")
        path_raw = info.get("Path_ID")
        if (
            not isinstance(type_raw, str)
            or not isinstance(file_raw, str)
            or not isinstance(assets_raw, str)
        ):
            continue
        try:
            path_id = int(path_raw)
        except (TypeError, ValueError):
            continue
        if type_raw == "SDF":
            preview_target_lookup[(file_raw, assets_raw, path_id)] = info
        if not info.get("Replace_to"):
            continue
        replacement_meta_lookup[(type_raw, file_raw, assets_raw, path_id)] = info

    texture_object_lookup: dict[tuple[str, int], Any] = {}
    texture_swizzle_state_cache: dict[str, tuple[str | None, str | None]] = {}
    material_object_count_by_pathid: dict[int, int] = {}
    for item in env.objects:
        item_type = item.type.name
        if item_type == "Texture2D":
            texture_object_lookup[(item.assets_file.name, int(item.path_id))] = item
            continue
        if item_type == "Material":
            material_path_id = int(item.path_id)
            material_object_count_by_pathid[material_path_id] = (
                material_object_count_by_pathid.get(material_path_id, 0) + 1
            )

    target_ttf_targets: set[tuple[str, int]] = set()
    satisfied_ttf_targets: set[tuple[str, int]] = set()
    if replace_ttf:
        for key in replacement_lookup:
            if len(key) == 4 and key[0] == "TTF" and key[1] == fn_without_path:
                target_ttf_targets.add((str(key[2]), int(key[3])))

    target_sdf_targets: set[tuple[str, int]] = set()
    replacement_sdf_targets: set[tuple[str, int]] = set()
    target_sdf_pathids: set[int] = set()
    target_sdf_font_by_target: dict[tuple[str, int], str] = {}
    old_line_metric_keys = _OLD_LINE_METRIC_KEYS
    old_line_metric_scale_keys = _OLD_LINE_METRIC_SCALE_KEYS
    new_line_metric_keys = _NEW_LINE_METRIC_KEYS
    new_line_metric_scale_keys = _NEW_LINE_METRIC_SCALE_KEYS
    _ = material_scale_by_padding

    if replace_sdf:
        for key, value in replacement_lookup.items():
            if len(key) == 4 and key[0] == "SDF" and key[1] == fn_without_path:
                assets_key = key[2]
                path_id = key[3]
                target_key = (str(assets_key), int(path_id))
                target_sdf_targets.add(target_key)
                replacement_sdf_targets.add(target_key)
                target_sdf_pathids.add(path_id)
                target_sdf_font_by_target.setdefault(target_key, value)
        if preview_export:
            for file_name, assets_name, path_id in preview_target_lookup.keys():
                if file_name != fn_without_path:
                    continue
                target_key = (str(assets_name), int(path_id))
                target_sdf_targets.add(target_key)
                target_sdf_pathids.add(int(path_id))
    matched_sdf_targets = 0
    patched_sdf_targets = 0
    patched_sdf_target_keys: set[tuple[str, int]] = set()
    sdf_parse_failure_reasons: list[str] = []

    incoming_texture_plans = _copy_patch_bucket(
        deferred_texture_plans, current_file_key
    )
    incoming_material_plans = _copy_patch_bucket(
        deferred_material_plans, current_file_key
    )
    incoming_material_atlas_plans = _copy_patch_bucket(
        deferred_material_atlas_plans, current_file_key
    )
    incoming_texture_ids = _patch_payload_ids(incoming_texture_plans)
    incoming_material_ids = _patch_payload_ids(incoming_material_plans)
    incoming_material_atlas_ids = _patch_payload_ids(incoming_material_atlas_plans)
    consumed_texture_ids: set[int] = set()
    consumed_material_ids: set[int] = set()
    handled_material_atlas_ids: set[int] = set()
    required_local_texture_ids: set[int] = set()
    required_local_material_ids: set[int] = set()
    required_resolution_errors: list[str] = []

    texture_patch_plans: dict[str, Any] = dict(incoming_texture_plans)
    owned_texture_patch_plans: dict[str, Any] = {}
    material_replacements: dict[str, JsonDict] = cast(
        dict[str, JsonDict],
        dict(incoming_material_plans),
    )
    material_replacements_by_pathid: dict[int, JsonDict] = {}
    material_replacements_by_atlas: dict[str, JsonDict] = cast(
        dict[str, JsonDict],
        dict(incoming_material_atlas_plans),
    )
    staged_texture_plans: dict[str, dict[str, Any]] = {}
    staged_material_plans: dict[str, dict[str, Any]] = {}
    staged_material_atlas_plans: dict[str, dict[str, Any]] = {}
    staged_pending_files: set[str] = set()
    ambiguous_material_fallback_warned: set[int] = set()
    # Do not publish per-run Material completion until the containing file has
    # been saved, validated, and atomically installed. A failed one-shot pass
    # must leave split-save retries free to patch the same Material again in a
    # freshly loaded UnityPy environment.
    newly_patched_material_identities: set[str] = set()
    modified = False
    save_success = False

    priority_session = None
    resolve_font_dependency = _FontDependencyResolver(
        env, current_file_key, source_bundle_signature, asset_file_index, deferred_transaction,
    )
    priority_owners: dict[tuple[str, int], set[tuple[str, int]]] = {}
    if (font_priority and not preview_export and (target_ttf_targets or replacement_sdf_targets)
            and any(obj.type.name == "MonoBehaviour" for obj in env.objects)):
        if generator is None:
            generator = _create_generator(
                unity_version, game_path, data_path, get_compile_method(data_path), lang=lang,
            )
            env.typetree_generator = generator
        priority_lookup = {
            key: value for key, value in replacement_lookup.items()
            if (key[0] == "TTF" and replace_ttf) or (key[0] == "SDF" and replace_sdf)
        }
        entries = _collect_font_priority_entries(
            env, current_file_key, source_bundle_signature, asset_file_index, priority_lookup,
            resolve_font_dependency,
        )
        priority_session = FontPrioritySession(env, entries, target_ttf_targets, resolve_font_dependency)
        eligible = set()
        for owner, tree, source_key, _ in entries:
            owner_key = (str(owner.assets_file.name), int(owner.path_id))
            if source_key and owner_key in replacement_sdf_targets:
                eligible.add(owner_key)
            for pointer in _all_valid_atlas_refs(tree) + [tree.get(_get_tmp_material_reference(tree)[0])]:
                target = resolve_font_dependency(owner, pointer)
                if target:
                    target_key = (str(target.assets_file.name), int(target.path_id))
                    priority_owners.setdefault(target_key, set()).add(owner_key)
        if _priority_attempt is not None:
            _priority_attempt["eligible"] = eligible

    for obj in env.objects:
        if _priority_attempt is not None:
            _priority_attempt["targets"] = set()
        assets_name = obj.assets_file.name
        if obj.type.name == "Font" and replace_ttf:
            font_pathid = obj.path_id
            replacement_font = replacement_lookup.get(
                ("TTF", fn_without_path, assets_name, font_pathid)
            )

            if replacement_font:
                ttf_data = load_ttf_font_bytes(replacement_font)
                if ttf_data:
                    font = _safe_parse_as_object(obj)
                    _raw_font_data = getattr(font, "m_FontData", b"")
                    current_ttf_data = _raw_font_data if isinstance(_raw_font_data, bytes) else bytes(_raw_font_data)
                    metadata_before = {
                        attr: copy.deepcopy(getattr(font, attr, None))
                        for attr in (
                            "m_FontNames",
                            "m_Ascent",
                            "m_Descent",
                            "m_LineSpacing",
                        )
                    }
                    metadata = apply_ttf_metadata_to_font(
                        font,
                        ttf_data,
                        fallback_name=replacement_font,
                    )
                    metadata_after = {
                        attr: copy.deepcopy(getattr(font, attr, None))
                        for attr in metadata_before
                    }
                    metadata_changed = metadata_before != metadata_after
                    same_font_data = current_ttf_data == ttf_data
                    if same_font_data and not metadata_changed:
                        satisfied_ttf_targets.add((str(assets_name), int(font_pathid)))
                        _log_debug(
                            f"[replace_ttf] file={fn_without_path} assets={assets_name} path_id={font_pathid} "
                            f"name={font.m_Name} target={replacement_font} action=skip_same size={len(current_ttf_data)}"
                        )
                        if lang == "ko":
                            _log_console(
                                f"TTF 폰트 동일(건너뜀): {assets_name} | {font.m_Name} | "
                                f"(PathID: {font_pathid} == {replacement_font})"
                            )
                        else:
                            _log_console(
                                f"TTF already same (skip): {assets_name} | {font.m_Name} | "
                                f"(PathID: {font_pathid} == {replacement_font})"
                        )
                        continue
                    if lang == "ko" and same_font_data:
                        _log_console(
                            f"TTF 메타데이터 갱신: {assets_name} | {font.m_Name} | "
                            f"(PathID: {font_pathid} == {replacement_font})"
                        )
                    elif lang == "ko":
                        _log_console(
                            f"TTF 폰트 교체: {assets_name} | {font.m_Name} | (PathID: {font_pathid} -> {replacement_font})"
                        )
                    elif same_font_data:
                        _log_console(
                            f"TTF metadata updated: {assets_name} | {font.m_Name} | "
                            f"(PathID: {font_pathid} == {replacement_font})"
                        )
                    else:
                        _log_console(
                            f"TTF font replaced: {assets_name} | {font.m_Name} | (PathID: {font_pathid} -> {replacement_font})"
                        )
                    _log_debug(
                        f"[replace_ttf] file={fn_without_path} assets={assets_name} path_id={font_pathid} "
                        f"name={font.m_Name} target={replacement_font} "
                        f"old_size={len(current_ttf_data)} new_size={len(ttf_data)}"
                    )
                    if not same_font_data:
                        font.m_FontData = ttf_data
                    _log_debug(
                        f"[replace_ttf] metadata path_id={font_pathid} "
                        f"font_names={metadata.get('font_names')} "
                        f"ascent={metadata.get('ascent')} "
                        f"descent={metadata.get('descent')} "
                        f"line_spacing={metadata.get('line_spacing')}"
                    )
                    _safe_save(obj, font)
                    satisfied_ttf_targets.add((str(assets_name), int(font_pathid)))
                    modified = True

        if obj.type.name == "MonoBehaviour" and replace_sdf:
            pathid = obj.path_id
            target_key = (assets_name, int(pathid))
            if target_sdf_targets and target_key not in target_sdf_targets:
                continue
            if _priority_attempt is not None and target_key in replacement_sdf_targets:
                _priority_attempt["targets"] = {target_key}
            try:
                parse_dict = _safe_parse_as_dict(obj)
            except Exception as e:
                reason = f"PathID {obj.path_id} parse_as_dict 실패 [{type(e).__name__}]: {e!r}"
                sdf_parse_failure_reasons.append(reason)
                _log_debug(
                    f"[replace_sdf] file={fn_without_path} assets={assets_name} path_id={obj.path_id} "
                    f"action=parse_as_dict_failed error={type(e).__name__}: {e!r}"
                )
                if lang == "ko":
                    _log_console(f"  경고: {reason}")
                    debug_parse_log(
                        f"[replace_fonts] MonoBehaviour parse_as_dict 실패: {fn_without_path} | {reason}"
                    )
                else:
                    _log_console(
                        f"  Warning: PathID {obj.path_id} parse_as_dict failed [{type(e).__name__}]: {e!r}"
                    )
                    debug_parse_log(
                        f"[replace_fonts] MonoBehaviour parse_as_dict failed: {fn_without_path} | {reason}"
                    )
                continue
            unity_version_hint_raw = getattr(obj.assets_file, "unity_version", None)
            unity_version_hint = str(unity_version_hint_raw or unity_version or "")
            tmp_info = inspect_tmp_font_schema(
                parse_dict,
                unity_version=unity_version_hint or None,
            )
            if not tmp_info.get("is_tmp"):
                continue

            # KR: TMP_SpriteAsset은 SDF 폰트가 아니므로 교체 대상에서 제외합니다.
            #     spriteSheet, m_SpriteCharacterTable, spriteInfoList 중 하나라도 있으면 SpriteAsset입니다.
            # EN: Skip TMP_SpriteAsset — not an SDF font.
            #     Detected by presence of spriteSheet, m_SpriteCharacterTable, or spriteInfoList.
            if (
                parse_dict.get("spriteSheet") is not None
                or isinstance(parse_dict.get("m_SpriteCharacterTable"), list)
                or isinstance(parse_dict.get("spriteInfoList"), list)
            ):
                _log_debug(
                    f"[replace_sdf] file={fn_without_path} assets={assets_name} "
                    f"path_id={pathid} name={obj.peek_name()} "
                    f"action=skip_sprite_asset"
                )
                continue

            atlas_file_id = int(tmp_info.get("atlas_file_id", 0) or 0)
            atlas_path_id = int(tmp_info.get("atlas_path_id", 0) or 0)

            if atlas_path_id == 0:
                if target_key in replacement_sdf_targets:
                    raise ValueError(
                        "Selected TMP FontAsset has a null atlas PPtr. This "
                        "replacer cannot create a new Texture2D safely."
                    )
                continue
            objname = obj.peek_name()
            replacement_font = replacement_lookup.get(
                ("SDF", fn_without_path, assets_name, pathid)
            )
            if replacement_font is None:
                replacement_font = target_sdf_font_by_target.get(target_key)

            preview_target_meta = preview_target_lookup.get(
                (fn_without_path, assets_name, int(pathid))
            )
            if (
                replacement_font is None
                and preview_target_meta is not None
                and preview_export
            ):
                atlas_path_id_preview = int(tmp_info.get("atlas_path_id", 0) or 0)
                if atlas_path_id_preview:
                    target_swizzle_verdict: str | None = None
                    if ps5_swizzle:
                        target_swizzle_verdict, _ = _detect_target_texture_swizzle(
                            texture_object_lookup,
                            texture_swizzle_state_cache,
                            assets_name,
                            int(atlas_path_id_preview),
                        )
                    target_preview_image = _load_target_unswizzled_preview_image(
                        texture_object_lookup,
                        assets_name,
                        int(atlas_path_id_preview),
                        target_swizzle_verdict,
                        preview_rotate=PS5_SWIZZLE_ROTATE if ps5_swizzle else 0,
                    )
                    if isinstance(target_preview_image, Image.Image):
                        _save_swizzle_preview(
                            target_preview_image,
                            preview_enabled=preview_export,
                            preview_root=preview_root,
                            assets_file_name=fn_without_path,
                            assets_name=assets_name,
                            atlas_path_id=int(atlas_path_id_preview),
                            font_name=str(objname),
                            target_swizzled=bool(
                                target_swizzle_verdict == "likely_swizzled_input"
                            ),
                            lang=lang,
                        )
                        preview_sdf_data = normalize_sdf_data(parse_dict)
                        _save_glyph_crop_previews(
                            target_preview_image,
                            preview_enabled=preview_export,
                            preview_root=preview_root,
                            assets_file_name=fn_without_path,
                            assets_name=assets_name,
                            atlas_path_id=int(atlas_path_id_preview),
                            font_name=str(objname),
                            sdf_data=preview_sdf_data,
                            lang=lang,
                        )

            if replacement_font:
                target_render_family = _replacement_tmp_render_family(obj, parse_dict, resolve_font_dependency)
                replacement_meta = replacement_meta_lookup.get(
                    ("SDF", fn_without_path, assets_name, int(pathid)),
                    {},
                )
                replacement_process_swizzle = parse_bool_flag(
                    replacement_meta.get("process_swizzle")
                )
                replacement_swizzle_hint = parse_bool_flag(
                    replacement_meta.get("swizzle")
                )
                replacement_force_raster = parse_bool_flag(
                    replacement_meta.get("force_raster")
                )
                effective_force_raster = bool(
                    force_raster
                    or replacement_force_raster
                    or target_render_family == "bitmap"
                )
                if target_render_family == "conflict":
                    raise ValueError(
                        "TMP FontAsset render metadata is internally conflicting; "
                        "refusing an unsafe replacement."
                    )
                if target_render_family not in {"sdf", "bitmap"}:
                    raise ValueError(
                        "Could not prove the selected TMP FontAsset render family; "
                        "refusing an unsafe replacement."
                    )
                froze_dynamic = _prepare_static_tmp_population(
                    parse_dict,
                    allow_freeze=freeze_dynamic or font_priority,
                )
                if froze_dynamic:
                    if lang == "ko":
                        _log_console(
                            "  교체 SDF를 Static으로 사용합니다. 원본 보존은 폰트 우선순위 설정을 따릅니다."
                        )
                    else:
                        _log_console(
                            "  Using a static replacement SDF; original preservation "
                            "follows the font-priority setting."
                        )
                _log_debug(
                    f"[replace_sdf] file={fn_without_path} assets={assets_name} path_id={pathid} "
                    f"font={objname} target={replacement_font} "
                    f"effective_force_raster={effective_force_raster} "
                    f"replacement_swizzle_hint={replacement_swizzle_hint} "
                    f"replacement_process_swizzle={replacement_process_swizzle}"
                )
                matched_sdf_targets += 1
                source_padding_hint = extract_tmp_atlas_padding(
                    parse_dict,
                    unity_version=unity_version_hint or None,
                )
                selected_padding_variant = (
                    _select_builtin_bulk_padding_variant(
                        replacement_font,
                        source_padding_hint,
                    )
                    if prefer_builtin_padding_variants and not effective_force_raster
                    else None
                )
                replacement_asset_padding = select_replacement_asset_padding(
                    replacement_font,
                    source_padding_hint,
                    selected_padding_variant,
                    prefer_raster=effective_force_raster,
                )
                assets = load_font_assets(
                    replacement_font,
                    prefer_raster=effective_force_raster,
                    padding_variant=replacement_asset_padding,
                    charset_source=(
                        replacement_meta.get("Charset")
                        or replacement_meta.get("charset")
                        or charset_source
                    ),
                )
                if assets["sdf_data"] and assets["sdf_atlas"]:
                    if lang == "ko":
                        _log_console(
                            f"{'Raster' if effective_force_raster else 'SDF'} 폰트 교체: "
                            f"{assets_name} | {objname} | (PathID: {pathid}) -> {replacement_font}"
                        )
                    else:
                        _log_console(
                            f"{'Raster' if effective_force_raster else 'SDF'} font replaced: "
                            f"{assets_name} | {objname} | (PathID: {pathid}) -> {replacement_font}"
                        )
                    if selected_padding_variant is not None:
                        if lang == "ko":
                            _log_console(
                                f"  원본 이상인 안전한 내장 padding preset 선택: source {source_padding_hint:.2f} -> Padding_{selected_padding_variant}"
                            )
                        else:
                            _log_console(
                                f"  Selected a safe built-in padding preset: source {source_padding_hint:.2f} -> Padding_{selected_padding_variant}"
                            )
                    source_atlas = assets["sdf_atlas"]
                    source_swizzled = parse_bool_flag(assets.get("sdf_swizzle"))
                    asset_process_swizzle = parse_bool_flag(
                        assets.get("sdf_process_swizzle")
                    )
                    atlas_linear_for_alpha8 = source_atlas
                    if ps5_swizzle and source_swizzled:
                        try:
                            atlas_linear_for_alpha8 = apply_ps5_unswizzle_to_image(
                                source_atlas,
                                allow_axis_swap=True,
                                roughness_guard=True,
                            )
                        except Exception:
                            atlas_linear_for_alpha8 = source_atlas
                    # KR: 입력 JSON이 신형/구형이어도 내부 교체는 신형 TMP 스키마로 통일합니다.
                    # EN: Regardless of whether input JSON uses new or old format, internal replacement is unified to the new TMP schema.
                    replace_data = assets.get("sdf_data_normalized")
                    if not isinstance(replace_data, dict):
                        replace_data = normalize_sdf_data(assets["sdf_data"])
                    try:
                        _validate_replacement_sdf_assets(
                            replace_data,
                            source_atlas,
                        )
                    except Exception:
                        _close_unique_images(source_atlas, atlas_linear_for_alpha8)
                        assets["sdf_atlas"] = None
                        raise
                    try:
                        replacement_render_mode = int(
                            replace_data.get("m_AtlasRenderMode", 4169) or 0
                        )
                    except Exception:
                        replacement_render_mode = 4169
                    replacement_render_family = _detect_tmp_font_render_family(
                        {"m_AtlasRenderMode": replacement_render_mode}
                    )
                    replacement_is_sdf = replacement_render_family == "sdf"
                    expected_replacement_family = (
                        "bitmap" if effective_force_raster else "sdf"
                    )
                    if replacement_render_family != expected_replacement_family:
                        raise ValueError(
                            f"TMP FontAsset requires a {expected_replacement_family} "
                            "replacement atlas for the selected mode."
                        )
                    # The replacement is baked to a static single atlas below.
                    # Preserve a proven target SDF enum verbatim: older Unity
                    # releases used 0x26-family SDF values while newer releases
                    # use 0x2A, and rewriting one generation into the other is
                    # unnecessary for static rendering.
                    serialized_render_mode = replacement_render_mode
                    creation_render_mode: int | None = None
                    if effective_force_raster:
                        (
                            serialized_render_mode,
                            creation_render_mode,
                        ) = _select_tmp_raster_render_modes(
                            parse_dict,
                            replacement_render_mode,
                        )
                    elif "m_AtlasRenderMode" in parse_dict:
                        try:
                            target_render_mode = int(parse_dict["m_AtlasRenderMode"])
                        except (TypeError, ValueError, OverflowError):
                            target_render_mode = replacement_render_mode
                        if (
                            _detect_tmp_font_render_family(
                                {"m_AtlasRenderMode": target_render_mode}
                            )
                            == "sdf"
                        ):
                            serialized_render_mode = target_render_mode
                        creation_render_mode = serialized_render_mode
                    game_padding_for_material = float(source_padding_hint or 0.0)

                    # Package and migrated TMP 4.x/TextCore FontAssets are
                    # serialized as MonoBehaviours. Preserve optional links
                    # only when the concrete target shape contains them.
                    game_object_ref = (
                        copy.deepcopy(parse_dict.get("m_GameObject"))
                        if isinstance(parse_dict.get("m_GameObject"), dict)
                        else None
                    )
                    script_ref = (
                        copy.deepcopy(parse_dict.get("m_Script"))
                        if isinstance(parse_dict.get("m_Script"), dict)
                        else None
                    )
                    has_source_font_ref = isinstance(
                        parse_dict.get("m_SourceFontFile"), dict
                    )
                    if has_source_font_ref:
                        m_SourceFontFile_FileID = int(
                            parse_dict["m_SourceFontFile"].get("m_FileID", 0) or 0
                        )
                        m_SourceFontFile_PathID = int(
                            parse_dict["m_SourceFontFile"].get("m_PathID", 0) or 0
                        )
                    else:
                        m_SourceFontFile_FileID = 0
                        m_SourceFontFile_PathID = 0

                    (
                        material_ref_key,
                        m_Material_FileID,
                        m_Material_PathID,
                    ) = _get_tmp_material_reference(
                        parse_dict
                    )

                    target_new_atlas_ref = _best_atlas_ref(
                        parse_dict,
                        prefer_new=True,
                    )
                    target_atlas_refs = _all_valid_atlas_refs(parse_dict)
                    target_old_atlas_ref = (
                        cast(JsonDict, parse_dict.get("atlas"))
                        if isinstance(parse_dict.get("atlas"), dict)
                        else None
                    )
                    target_has_new_face = isinstance(parse_dict.get("m_FaceInfo"), dict)
                    target_has_new_glyphs = isinstance(
                        parse_dict.get("m_GlyphTable"), list
                    )
                    target_has_new_chars = isinstance(
                        parse_dict.get("m_CharacterTable"), list
                    )
                    target_has_old_face = isinstance(parse_dict.get("m_fontInfo"), dict)
                    target_has_old_glyphs = isinstance(
                        parse_dict.get("m_glyphInfoList"), list
                    )
                    target_creation_settings_key = _resolve_creation_settings_key(
                        parse_dict,
                        unity_version=unity_version_hint or None,
                    )
                    target_creation_settings = (
                        cast(JsonDict, parse_dict.get(target_creation_settings_key))
                        if target_creation_settings_key
                        and isinstance(
                            parse_dict.get(target_creation_settings_key), dict
                        )
                        else None
                    )

                    if target_new_atlas_ref is not None:
                        m_AtlasTextures_FileID, m_AtlasTextures_PathID = _atlas_ref_ids(
                            target_new_atlas_ref
                        )
                    elif target_old_atlas_ref is not None:
                        m_AtlasTextures_FileID, m_AtlasTextures_PathID = _atlas_ref_ids(
                            target_old_atlas_ref
                        )
                    else:
                        m_AtlasTextures_FileID = int(atlas_file_id)
                        m_AtlasTextures_PathID = int(atlas_path_id)

                    if target_has_new_face:
                        game_face_info = parse_dict.get("m_FaceInfo", {})
                        target_face_info = dict(replace_data["m_FaceInfo"])
                        if isinstance(game_face_info, dict):
                            if use_game_line_metrics:
                                metric_scale = 1.0
                            else:
                                metric_scale = _safe_metric_scale(
                                    game_face_info.get("m_PointSize", 0),
                                    target_face_info.get("m_PointSize", 0),
                                )
                            for metric_key in new_line_metric_keys:
                                if metric_key in game_face_info:
                                    metric_value = game_face_info[metric_key]
                                    if (
                                        metric_key in new_line_metric_scale_keys
                                        and metric_scale != 1.0
                                    ):
                                        try:
                                            metric_value = (
                                                float(metric_value) * metric_scale
                                            )
                                        except Exception:
                                            pass
                                    target_face_info[metric_key] = metric_value
                        ensure_int(
                            target_face_info,
                            ["m_PointSize", "m_AtlasWidth", "m_AtlasHeight"],
                        )
                        parse_dict["m_FaceInfo"] = target_face_info

                    replacement_glyph_table = copy.deepcopy(
                        replace_data.get("m_GlyphTable", [])
                        if isinstance(replace_data.get("m_GlyphTable", []), list)
                        else []
                    )
                    replacement_character_table = copy.deepcopy(
                        replace_data.get("m_CharacterTable", [])
                        if isinstance(replace_data.get("m_CharacterTable", []), list)
                        else []
                    )
                    nonzero_atlas_indexes = sorted(
                        {
                            int(glyph.get("m_AtlasIndex", 0) or 0)
                            for glyph in replacement_glyph_table
                            if isinstance(glyph, dict)
                            and int(glyph.get("m_AtlasIndex", 0) or 0) != 0
                        }
                    )
                    if nonzero_atlas_indexes:
                        raise ValueError(
                            "Multi-atlas replacement data is not supported; "
                            f"found m_AtlasIndex values {nonzero_atlas_indexes}."
                        )

                    if target_has_new_glyphs:
                        parse_dict["m_GlyphTable"] = replacement_glyph_table
                    if target_has_new_chars:
                        parse_dict["m_CharacterTable"] = replacement_character_table

                    if replacement_glyph_table:
                        replacement_glyph_indexes = [
                            int(g.get("m_Index", 0) or 0)
                            for g in replacement_glyph_table
                            if isinstance(g, dict)
                        ]
                        for glyph_index_key in _TMP_GLYPH_INDEX_LIST_KEYS:
                            if glyph_index_key in parse_dict:
                                parse_dict[glyph_index_key] = list(
                                    replacement_glyph_indexes
                                )
                    if "m_GlyphIndexListNewlyAdded" in parse_dict:
                        parse_dict["m_GlyphIndexListNewlyAdded"] = []

                    if "m_AtlasWidth" in parse_dict:
                        parse_dict["m_AtlasWidth"] = int(
                            replace_data.get(
                                "m_AtlasWidth", parse_dict.get("m_AtlasWidth", 0)
                            )
                            or 0
                        )
                    if "m_AtlasHeight" in parse_dict:
                        parse_dict["m_AtlasHeight"] = int(
                            replace_data.get(
                                "m_AtlasHeight", parse_dict.get("m_AtlasHeight", 0)
                            )
                            or 0
                        )
                    if "m_AtlasPadding" in parse_dict:
                        parse_dict["m_AtlasPadding"] = int(
                            replace_data.get(
                                "m_AtlasPadding", parse_dict.get("m_AtlasPadding", 0)
                            )
                            or 0
                        )
                    if "m_AtlasRenderMode" in parse_dict:
                        parse_dict["m_AtlasRenderMode"] = serialized_render_mode
                    for font_asset_type_key in list(parse_dict):
                        if font_asset_type_key.replace("_", "").lower() == "fontassettype":
                            parse_dict[font_asset_type_key] = (
                                1 if replacement_is_sdf else 2
                            )
                    if "m_UsedGlyphRects" in parse_dict:
                        parse_dict["m_UsedGlyphRects"] = replace_data.get(
                            "m_UsedGlyphRects", parse_dict.get("m_UsedGlyphRects", [])
                        )
                    if "m_FreeGlyphRects" in parse_dict:
                        parse_dict["m_FreeGlyphRects"] = replace_data.get(
                            "m_FreeGlyphRects", parse_dict.get("m_FreeGlyphRects", [])
                        )
                    # Font weight and fallback tables contain target-local PPtrs
                    # to bold / italic / fallback assets. The replacement payload
                    # cannot safely transplant those references, so preserve the
                    # tables already connected by the game.
                    for record_table_key in (
                        "m_FontFeatureTable",
                        "m_KerningTable",
                        "m_kerningInfo",
                    ):
                        if record_table_key in parse_dict:
                            replacement_record_table = replace_data.get(
                                record_table_key
                            )
                            if record_table_key in {
                                "m_KerningTable",
                                "m_kerningInfo",
                            } and isinstance(
                                parse_dict.get("m_FontFeatureTable"), dict
                            ):
                                # TMP 1.4+ upgrades a populated legacy table at
                                # runtime and can overwrite the new feature
                                # table. Keep only the canonical modern pairs.
                                replacement_record_table = {"kerningPairs": []}
                            _sync_existing_record_table(
                                parse_dict.get(record_table_key),
                                replacement_record_table,
                            )

                    if target_has_old_face or target_has_old_glyphs:
                        game_font_info = parse_dict.get("m_fontInfo", {})
                        if game_padding_for_material <= 0:
                            try:
                                game_padding_for_material = float(
                                    game_font_info.get(
                                        "Padding",
                                        (
                                            target_creation_settings.get("padding", 0)
                                            if isinstance(
                                                target_creation_settings, dict
                                            )
                                            else 0
                                        ),
                                    )
                                )
                            except Exception:
                                game_padding_for_material = 0.0

                        old_font_info = convert_face_info_new_to_old(
                            replace_data["m_FaceInfo"],
                            replace_data.get("m_AtlasPadding", 0),
                            replace_data.get("m_AtlasWidth", 0),
                            replace_data.get("m_AtlasHeight", 0),
                        )
                        if isinstance(game_font_info, dict):
                            if use_game_line_metrics:
                                metric_scale = 1.0
                            else:
                                metric_scale = _safe_metric_scale(
                                    game_font_info.get("PointSize", 0),
                                    old_font_info.get("PointSize", 0),
                                )
                            for metric_key in old_line_metric_keys:
                                if metric_key in game_font_info:
                                    metric_value = game_font_info[metric_key]
                                    if (
                                        metric_key in old_line_metric_scale_keys
                                        and metric_scale != 1.0
                                    ):
                                        try:
                                            metric_value = (
                                                float(metric_value) * metric_scale
                                            )
                                        except Exception:
                                            pass
                                    old_font_info[metric_key] = metric_value

                        replacement_atlas = assets.get("sdf_atlas")
                        atlas_height = int(
                            replace_data.get(
                                "m_AtlasHeight",
                                (
                                    replacement_atlas.height
                                    if replacement_atlas is not None
                                    else 0
                                ),
                            )
                        )
                        old_glyph_list = convert_glyphs_new_to_old(
                            replacement_glyph_table,
                            replacement_character_table,
                            atlas_height=atlas_height,
                        )
                        old_font_info["CharacterCount"] = len(old_glyph_list)
                        if target_has_old_face:
                            parse_dict["m_fontInfo"] = old_font_info
                        if target_has_old_glyphs:
                            parse_dict["m_glyphInfoList"] = old_glyph_list

                    if isinstance(target_creation_settings, dict):
                        atlas_width_for_cs = int(
                            parse_dict.get(
                                "m_AtlasWidth", replace_data.get("m_AtlasWidth", 0)
                            )
                            or 0
                        )
                        atlas_height_for_cs = int(
                            parse_dict.get(
                                "m_AtlasHeight", replace_data.get("m_AtlasHeight", 0)
                            )
                            or 0
                        )
                        padding_for_cs = int(
                            parse_dict.get(
                                "m_AtlasPadding", replace_data.get("m_AtlasPadding", 0)
                            )
                            or 0
                        )
                        if target_has_old_face and not use_game_line_metrics:
                            try:
                                padding_for_cs = int(
                                    parse_dict.get("m_fontInfo", {}).get(
                                        "Padding", padding_for_cs
                                    )
                                    or padding_for_cs
                                )
                            except Exception:
                                pass

                        point_size_for_cs = int(
                            replace_data.get("m_FaceInfo", {}).get("m_PointSize", 0)
                            or 0
                        )
                        if target_has_new_face:
                            point_size_for_cs = int(
                                parse_dict.get("m_FaceInfo", {}).get(
                                    "m_PointSize", point_size_for_cs
                                )
                                or point_size_for_cs
                            )
                        elif target_has_old_face:
                            point_size_for_cs = int(
                                parse_dict.get("m_fontInfo", {}).get(
                                    "PointSize", point_size_for_cs
                                )
                                or point_size_for_cs
                            )

                        _sync_creation_settings_payload(
                            target_creation_settings,
                            atlas_width=atlas_width_for_cs,
                            atlas_height=atlas_height_for_cs,
                            padding=padding_for_cs,
                            point_size=point_size_for_cs,
                            render_mode=creation_render_mode,
                        )

                    # KR: 신형/구형 필드가 공존하면 신형 face 기준으로 legacy face도 동기화합니다.
                    # EN: When both new and old fields coexist, synchronize the legacy face based on the new face info.
                    if target_has_new_face and target_has_old_face:
                        synced_old_face = convert_face_info_new_to_old(
                            parse_dict["m_FaceInfo"],
                            int(
                                parse_dict.get(
                                    "m_AtlasPadding",
                                    replace_data.get("m_AtlasPadding", 0),
                                )
                                or 0
                            ),
                            int(
                                parse_dict.get(
                                    "m_AtlasWidth", replace_data.get("m_AtlasWidth", 0)
                                )
                                or 0
                            ),
                            int(
                                parse_dict.get(
                                    "m_AtlasHeight",
                                    replace_data.get("m_AtlasHeight", 0),
                                )
                                or 0
                            ),
                            character_count=len(
                                parse_dict.get("m_glyphInfoList", [])
                                if isinstance(
                                    parse_dict.get("m_glyphInfoList"), list
                                )
                                else []
                            ),
                        )
                        parse_dict["m_fontInfo"] = synced_old_face

                    for dirty_key in _TMP_DIRTY_FLAG_KEYS:
                        if dirty_key in parse_dict:
                            parse_dict[dirty_key] = True

                    # KR: 포맷 분기 후 공통 참조를 원래 값으로 되돌립니다.
                    # EN: After format branching, restore common references to their original values.
                    if game_object_ref is not None and isinstance(
                        parse_dict.get("m_GameObject"), dict
                    ):
                        parse_dict["m_GameObject"] = game_object_ref
                    if script_ref is not None and isinstance(
                        parse_dict.get("m_Script"), dict
                    ):
                        parse_dict["m_Script"] = script_ref

                    if material_ref_key is not None:
                        parse_dict[material_ref_key]["m_FileID"] = m_Material_FileID
                        parse_dict[material_ref_key]["m_PathID"] = m_Material_PathID

                    if has_source_font_ref and isinstance(
                        parse_dict.get("m_SourceFontFile"), dict
                    ):
                        parse_dict["m_SourceFontFile"][
                            "m_FileID"
                        ] = m_SourceFontFile_FileID
                        parse_dict["m_SourceFontFile"][
                            "m_PathID"
                        ] = m_SourceFontFile_PathID

                    _sync_single_atlas_state(
                        parse_dict,
                        m_AtlasTextures_FileID,
                        m_AtlasTextures_PathID,
                        reference_template=target_new_atlas_ref,
                    )

                    atlas_metadata_width = int(source_atlas.width)
                    atlas_metadata_height = int(source_atlas.height)
                    texture_target_assets_name = _resolve_target_assets_name(
                        obj.assets_file,
                        assets_name,
                        int(m_AtlasTextures_FileID),
                    )
                    texture_target_file_key = _resolve_target_outer_file_key(
                        current_file_key,
                        obj.assets_file,
                        int(m_AtlasTextures_FileID),
                        texture_target_assets_name,
                        source_bundle_signature=source_bundle_signature,
                        asset_file_index=asset_file_index,
                    )
                    texture_key = ""
                    if (
                        int(m_AtlasTextures_PathID) != 0
                        and texture_target_assets_name
                        and texture_target_file_key
                    ):
                        texture_key = _make_assets_object_key(
                            texture_target_assets_name,
                            int(m_AtlasTextures_PathID),
                        )
                        texture_plan: JsonDict = {
                            "replacement_font": replacement_font,
                            "source_entry": f"{fn_without_path}|{assets_name}|{pathid}",
                            "font_name": str(objname),
                            "source_atlas": source_atlas,
                            "source_swizzled": bool(source_swizzled),
                            "replacement_swizzle_hint": bool(
                                replacement_swizzle_hint
                            ),
                            "replacement_process_swizzle": bool(
                                replacement_process_swizzle
                            ),
                            "asset_process_swizzle": bool(asset_process_swizzle),
                            "alpha8_linear_source": atlas_linear_for_alpha8,
                            "metadata_width": atlas_metadata_width,
                            "metadata_height": atlas_metadata_height,
                            "raster_texture_contract": bool(effective_force_raster),
                            "raster_full_color_storage": bool(
                                effective_force_raster
                                and allow_unsafe_full_color_shader_fallback
                            ),
                        }
                        if preview_export:
                            texture_plan["preview_sdf_data"] = replace_data
                        # KR: 같은 파일 대상도 PNG로 스필해 MonoBehaviour 패스 동안
                        #     여러 4096x4096 디코드 이미지를 동시에 보유하지 않습니다.
                        # EN: Spill same-file plans too, avoiding many decoded 4096x4096
                        #     images being retained throughout the MonoBehaviour pass.
                        texture_plan = _spill_deferred_texture_plan_to_disk(
                            texture_plan,
                            deferred_payload_dir,
                        )
                        _close_unique_images(source_atlas, atlas_linear_for_alpha8)
                        assets["sdf_atlas"] = None
                        source_atlas = None
                        atlas_linear_for_alpha8 = None
                        if texture_target_file_key == current_file_key:
                            (
                                stored_texture_plan,
                                inserted_texture_plan,
                            ) = _store_consistent_patch_value(
                                texture_patch_plans,
                                texture_key,
                                texture_plan,
                                patch_kind="texture",
                                target_file_key=current_file_key,
                                transaction=deferred_transaction,
                            )
                            if stored_texture_plan is not None:
                                # Incoming deferred payloads are owned by the
                                # caller and must survive a failed split retry.
                                # Only plans inserted by this invocation belong
                                # in the local cleanup bucket.
                                if inserted_texture_plan:
                                    _store_patch_value(
                                        owned_texture_patch_plans,
                                        texture_key,
                                        stored_texture_plan,
                                    )
                                required_local_texture_ids.add(
                                    id(stored_texture_plan)
                                )
                            else:
                                required_resolution_errors.append(
                                    f"conflicting texture target {texture_key}"
                                )
                                _cleanup_deferred_patch_bucket(
                                    {texture_key: texture_plan}
                                )
                        else:
                            if not _register_deferred_patch(
                                staged_texture_plans,
                                texture_target_file_key,
                                texture_key,
                                texture_plan,
                                pending_files=staged_pending_files,
                                patch_kind="texture",
                                transaction=deferred_transaction,
                            ):
                                required_resolution_errors.append(
                                    f"conflicting deferred texture target {texture_key}"
                                )
                                _cleanup_deferred_patch_bucket(
                                    {texture_key: texture_plan}
                                )
                    elif int(m_AtlasTextures_PathID) != 0:
                        resolution_error = (
                            f"atlas {m_AtlasTextures_FileID}:{m_AtlasTextures_PathID} "
                            "target could not be resolved"
                        )
                        required_resolution_errors.append(resolution_error)
                        _log_warning(
                            f"[replace_sdf] file={fn_without_path} assets={assets_name} "
                            f"path_id={pathid} atlas_ref={m_AtlasTextures_FileID}:{m_AtlasTextures_PathID} "
                            "could_not_resolve_texture_target=True"
                        )

                    try:
                        replacement_padding = float(
                            replace_data.get("m_AtlasPadding", 0)
                        )
                    except Exception:
                        replacement_padding = 0.0
                    if (
                        replacement_is_sdf
                        and game_padding_for_material > 0
                        and replacement_padding > 0
                        and game_padding_for_material > replacement_padding
                    ):
                        raise ValueError(
                            "Replacement SDF padding is smaller than the target "
                            f"Material contract ({replacement_padding:.2f} < "
                            f"{game_padding_for_material:.2f}); refusing a clipped result."
                        )
                    material_payload = _build_sdf_material_payload(
                        atlas_width=atlas_metadata_width,
                        atlas_height=atlas_metadata_height,
                        material_data=assets.get("sdf_materials"),
                        replacement_is_sdf=replacement_is_sdf,
                        force_raster=effective_force_raster,
                        use_game_material=use_game_mat,
                        outline_ratio=outline_ratio,
                        replacement_padding=replacement_padding,
                        replacement_font=replacement_font,
                        source_entry=f"{fn_without_path}|{assets_name}|{pathid}",
                    )
                    material_payload["expected_shader_family"] = target_render_family
                    if texture_target_file_key and texture_target_assets_name:
                        material_payload["replacement_atlas_target"] = {
                            "outer_file_key": texture_target_file_key,
                            "assets_name": str(texture_target_assets_name),
                            "path_id": int(m_AtlasTextures_PathID),
                        }
                    if material_payload.get("prune_raster_material"):
                        if lang == "ko":
                            _log_console(
                                "  Raster 모드 감지: Material 필드를 최소 구성으로 재구성합니다."
                            )
                        else:
                            _log_console(
                                "  Raster mode detected: rebuilding Material to minimal raster-safe fields."
                            )

                    # Presets and sub-materials can share the atlas without being
                    # referenced by FontAsset.material. Apply the same atlas
                    # contract to them, but only when they look like TMP shaders.
                    atlas_refs_for_reconciliation = target_atlas_refs or [
                        {
                            "m_FileID": int(m_AtlasTextures_FileID),
                            "m_PathID": int(m_AtlasTextures_PathID),
                        }
                    ]
                    for old_atlas_ref in atlas_refs_for_reconciliation:
                        old_atlas_file_id, old_atlas_path_id = _atlas_ref_ids(
                            old_atlas_ref
                        )
                        if old_atlas_path_id == 0:
                            continue
                        old_atlas_assets_name = _resolve_target_assets_name(
                            obj.assets_file,
                            assets_name,
                            old_atlas_file_id,
                        )
                        old_atlas_outer_key = _resolve_target_outer_file_key(
                            current_file_key,
                            obj.assets_file,
                            old_atlas_file_id,
                            old_atlas_assets_name,
                            source_bundle_signature=source_bundle_signature,
                            asset_file_index=asset_file_index,
                        )
                        if not old_atlas_assets_name or not old_atlas_outer_key:
                            required_resolution_errors.append(
                                "previous atlas "
                                f"{old_atlas_file_id}:{old_atlas_path_id} "
                                "target could not be resolved"
                            )
                            continue
                        atlas_identity = _make_outer_assets_object_key(
                            old_atlas_outer_key,
                            old_atlas_assets_name,
                            old_atlas_path_id,
                        )
                        atlas_fallback_payload = _build_linked_material_payload(
                            material_payload
                        )
                        if collected_material_atlas_plans is not None:
                            stored_atlas_plan, _ = _store_consistent_patch_value(
                                collected_material_atlas_plans,
                                atlas_identity,
                                atlas_fallback_payload,
                                patch_kind="material_atlas",
                                target_file_key="material_reconciliation",
                                transaction=None,
                            )
                            if stored_atlas_plan is None:
                                required_resolution_errors.append(
                                    f"conflicting atlas Material target {atlas_identity}"
                                )
                        else:
                            stored_atlas_plan, _ = _store_consistent_patch_value(
                                material_replacements_by_atlas,
                                atlas_identity,
                                atlas_fallback_payload,
                                patch_kind="material_atlas",
                                target_file_key=current_file_key,
                                transaction=deferred_transaction,
                            )
                            if stored_atlas_plan is None:
                                required_resolution_errors.append(
                                    f"conflicting atlas Material target {atlas_identity}"
                                )
                            if old_atlas_outer_key != current_file_key:
                                _register_deferred_patch(
                                    staged_material_atlas_plans,
                                    old_atlas_outer_key,
                                    atlas_identity,
                                    atlas_fallback_payload,
                                    pending_files=staged_pending_files,
                                    patch_kind="material_atlas",
                                    transaction=deferred_transaction,
                                )
                    if m_Material_PathID != 0:
                        material_target_assets_name = _resolve_target_assets_name(
                            obj.assets_file,
                            assets_name,
                            int(m_Material_FileID),
                        )
                        material_target_file_key = _resolve_target_outer_file_key(
                            current_file_key,
                            obj.assets_file,
                            int(m_Material_FileID),
                            material_target_assets_name,
                            source_bundle_signature=source_bundle_signature,
                            asset_file_index=asset_file_index,
                        )
                        if material_target_assets_name and material_target_file_key:
                            material_key_exact = _make_assets_object_key(
                                material_target_assets_name,
                                int(m_Material_PathID),
                            )
                            if material_target_file_key == current_file_key:
                                (
                                    stored_material_plan,
                                    _inserted_material_plan,
                                ) = _store_consistent_patch_value(
                                    material_replacements,
                                    material_key_exact,
                                    material_payload,
                                    patch_kind="material",
                                    target_file_key=current_file_key,
                                    transaction=deferred_transaction,
                                )
                                if stored_material_plan is not None:
                                    required_local_material_ids.add(
                                        id(stored_material_plan)
                                    )
                                else:
                                    required_resolution_errors.append(
                                        f"conflicting material target {material_key_exact}"
                                    )
                            else:
                                if not _register_deferred_patch(
                                    staged_material_plans,
                                    material_target_file_key,
                                    material_key_exact,
                                    material_payload,
                                    pending_files=staged_pending_files,
                                    patch_kind="material",
                                    transaction=deferred_transaction,
                                ):
                                    required_resolution_errors.append(
                                        "conflicting deferred material target "
                                        f"{material_key_exact}"
                                    )
                        elif material_target_file_key == current_file_key:
                            fallback_path_id = int(m_Material_PathID)
                            fallback_key = f"pathid|{fallback_path_id}"
                            existing_fallback = material_replacements_by_pathid.get(
                                fallback_path_id
                            )
                            fallback_consistent = not (
                                existing_fallback is not None
                                and _deferred_patch_fingerprint(
                                    "material", existing_fallback
                                )
                                != _deferred_patch_fingerprint(
                                    "material", material_payload
                                )
                            )
                            retained_fallback = (
                                existing_fallback
                                if existing_fallback is not None
                                else material_payload
                            )
                            if (
                                fallback_consistent
                                and (
                                    deferred_transaction is None
                                    or deferred_transaction.register_plan(
                                        "material",
                                        current_file_key,
                                        fallback_key,
                                        retained_fallback,
                                    )
                                )
                            ):
                                if (
                                    existing_fallback is not None
                                    and existing_fallback is not material_payload
                                ):
                                    _cleanup_superseded_patch_payload(
                                        material_payload,
                                        existing_fallback,
                                    )
                                material_replacements_by_pathid[fallback_path_id] = (
                                    retained_fallback
                                )
                                required_local_material_ids.add(id(retained_fallback))
                            else:
                                conflict = (
                                    f"conflicting material fallback target {fallback_key}"
                                )
                                required_resolution_errors.append(conflict)
                                if deferred_transaction is not None:
                                    deferred_transaction.fail(conflict)
                            _log_warning(
                                f"[replace_sdf] file={fn_without_path} assets={assets_name} path_id={pathid} "
                                f"material_ref={m_Material_FileID}:{m_Material_PathID} "
                                "could_not_resolve_material_assets_name=True; fallback_to_pathid_only=True"
                            )
                        else:
                            required_resolution_errors.append(
                                f"material {m_Material_FileID}:{m_Material_PathID} "
                                "target could not be resolved"
                            )
                            _log_warning(
                                f"[replace_sdf] file={fn_without_path} assets={assets_name} path_id={pathid} "
                                f"material_ref={m_Material_FileID}:{m_Material_PathID} "
                                "could_not_resolve_material_target=True"
                            )
                    obj.patch(parse_dict)
                    trailing = _pop_trailing_bytes(obj)
                    _append_trailing_bytes(obj, trailing)
                    patched_sdf_targets += 1
                    patched_sdf_target_keys.add(target_key)
                    modified = True
                else:
                    missing_parts: list[str] = []
                    if assets.get("sdf_data") is None:
                        missing_parts.append("json")
                    if assets.get("sdf_atlas") is None:
                        missing_parts.append("atlas")
                    if lang == "ko":
                        _log_console(
                            f"  경고: 교체 리소스 누락으로 SDF 적용 건너뜀: {replacement_font} "
                            f"(누락: {', '.join(missing_parts) if missing_parts else 'unknown'})"
                        )
                    else:
                        _log_console(
                            f"  Warning: skipping SDF patch due to missing replacement assets: {replacement_font} "
                            f"(missing: {', '.join(missing_parts) if missing_parts else 'unknown'})"
                        )

    phase_started_at = time.perf_counter()
    _emit_phase_callback(
        phase_callback,
        "patch_begin",
        file=fn_without_path,
        object_count=(
            len(getattr(env_file, "objects", {}))
            if hasattr(env_file, "objects")
            else None
        ),
    )
    for obj in env.objects:
        assets_name = obj.assets_file.name
        if _priority_attempt is not None:
            _priority_attempt["targets"] = priority_owners.get((str(assets_name), int(obj.path_id)), set()) & replacement_sdf_targets
        if obj.type.name == "Texture2D":
            replacement_key = _make_assets_object_key(assets_name, int(obj.path_id))
            texture_plan = _lookup_patch_value(texture_patch_plans, replacement_key)
            if isinstance(texture_plan, dict):
                parse_dict = _safe_parse_as_object(obj)
                typetree_size_mismatch = _detect_typetree_size_mismatch(
                    obj,
                    parse_dict,
                )
                if lang == "ko":
                    _log_console(
                        f"텍스처 교체: {obj.peek_name()} (PathID: {obj.path_id})"
                    )
                else:
                    _log_console(
                        f"Texture replaced: {obj.peek_name()} (PathID: {obj.path_id})"
                    )
                prepared_texture = _prepare_texture_replacement_for_target(
                    texture_plan,
                    assets_file_name=fn_without_path,
                    target_assets_name=assets_name,
                    target_path_id=int(obj.path_id),
                    texture_object_lookup=texture_object_lookup,
                    texture_swizzle_state_cache=texture_swizzle_state_cache,
                    ps5_swizzle=ps5_swizzle,
                    preview_export=preview_export,
                    preview_root=preview_root,
                    lang=lang,
                )
                if not isinstance(prepared_texture, dict):
                    continue
                replacement_image = prepared_texture.get("replacement_image")
                target_swizzled_state = prepared_texture.get(
                    "target_swizzled_state"
                )
                replacement_linear_source = prepared_texture.get(
                    "replacement_linear_source"
                )
                metadata_size = prepared_texture.get("metadata_size", (0, 0))
                if (
                    not isinstance(metadata_size, tuple)
                    or len(metadata_size) != 2
                ):
                    metadata_size = (0, 0)
                metadata_w, metadata_h = cast(tuple[int, int], metadata_size)
                applied_texture_image = False
                try:
                    texture_format = int(
                        getattr(parse_dict, "m_TextureFormat", -1) or -1
                    )
                except Exception:
                    texture_format = -1
                _log_debug(
                    f"[replace_texture] file={fn_without_path} assets={assets_name} path_id={obj.path_id} "
                    f"name={obj.peek_name()} texture_format={texture_format} metadata={metadata_w}x{metadata_h}"
                )
                raster_texture_metadata_changed = False
                raster_full_color_storage = parse_bool_flag(
                    texture_plan.get("raster_full_color_storage")
                )
                if parse_bool_flag(texture_plan.get("raster_texture_contract")):
                    raster_texture_metadata_changed = (
                        _apply_raster_texture_sampling_contract(parse_dict)
                    )
                    if (
                        raster_texture_metadata_changed
                        and (_has_trailing_bytes(obj) or typetree_size_mismatch)
                    ):
                        raise RuntimeError(
                            "Raster Texture2D needs Bilinear/base-level metadata, "
                            "but this object's extra-byte layout requires binary-only "
                            "saving. Refusing to leave incompatible sampling metadata."
                        )
                if raster_full_color_storage:
                    if ps5_swizzle:
                        raise RuntimeError(
                            "RGBA32 raster fallback storage is not implemented for "
                            "the PS5 swizzle path. Refusing an unverified layout."
                        )
                    if _has_trailing_bytes(obj) or typetree_size_mismatch:
                        raise RuntimeError(
                            "RGBA32 raster fallback storage must update Texture2D "
                            "format metadata, but this object's extra-byte layout "
                            "requires binary-only saving."
                        )
                    if not isinstance(replacement_image, Image.Image):
                        raise RuntimeError("RGBA32 raster atlas image is unavailable.")
                    _apply_raster_rgba32_storage(parse_dict, replacement_image)
                    applied_texture_image = True
                    _log_debug(
                        f"[replace_texture] file={fn_without_path} assets={assets_name} "
                        f"path_id={obj.path_id} action=rgba32_raster_injection "
                        f"raw_size={len(getattr(parse_dict, 'image_data', b'') or b'')}"
                    )
                    if lang == "ko":
                        _log_console(
                            "  Full-color shader용 RGBA32 raster atlas를 적용했습니다."
                        )
                    else:
                        _log_console(
                            "  Applied an RGBA32 raster atlas for full-color shader sampling."
                        )
                if (
                    not applied_texture_image
                    and texture_format == 1
                    and isinstance(replacement_image, Image.Image)
                ):
                    try:
                        alpha_source = (
                            replacement_linear_source
                            if isinstance(replacement_linear_source, Image.Image)
                            else replacement_image
                        )
                        # KR: Alpha8은 반드시 bpe=1 경로로 인코딩해야 합니다.
                        #     RGBA 기준 swizzle 후 알파만 추출하면 바이트 순서가 깨질 수 있습니다.
                        # EN: Alpha8 must be encoded via the bpe=1 path.
                        #     Extracting only the alpha channel after RGBA-based swizzle can corrupt byte order.
                        alpha_raw, aw, ah, alpha_mode = _encode_alpha8_replacement_bytes(
                            alpha_source,
                            ps5_swizzle=ps5_swizzle,
                            target_swizzled_state=target_swizzled_state,
                        )
                        parse_dict.m_Width = int(metadata_w if metadata_w > 0 else aw)
                        parse_dict.m_Height = int(metadata_h if metadata_h > 0 else ah)
                        if hasattr(parse_dict, "m_CompleteImageSize"):
                            parse_dict.m_CompleteImageSize = int(len(alpha_raw))
                        parse_dict.image_data = alpha_raw
                        stream_data = getattr(parse_dict, "m_StreamData", None)
                        if stream_data is not None:
                            try:
                                stream_data.offset = 0
                                stream_data.size = 0
                                stream_data.path = ""
                            except Exception:
                                pass
                        applied_texture_image = True
                        _log_debug(
                            f"[replace_texture] file={fn_without_path} assets={assets_name} path_id={obj.path_id} "
                            f"action=alpha8_raw_injection target_swizzled={target_swizzled_state} "
                            f"mode={alpha_mode} raw_size={len(alpha_raw)} width={aw} height={ah}"
                        )
                        if lang == "ko":
                            if alpha_mode == "swizzled":
                                _log_console(
                                    "  Alpha8 raw 주입 적용: swizzled 바이트를 image_data에 직접 기록합니다."
                                )
                            elif alpha_mode == "linear_flipped":
                                _log_console(
                                    "  Alpha8 raw 주입 적용: linear 바이트(상하 반전 보정)를 image_data에 직접 기록합니다."
                                )
                            else:
                                _log_console(
                                    "  Alpha8 raw 주입 적용: 판정 불명(inconclusive) 상태로 image_data에 직접 기록합니다."
                                )
                        else:
                            if alpha_mode == "swizzled":
                                _log_console(
                                    "  Applied Alpha8 raw injection: writing swizzled bytes directly to image_data."
                                )
                            elif alpha_mode == "linear_flipped":
                                _log_console(
                                    "  Applied Alpha8 raw injection: writing linear bytes (with vertical-flip compensation) to image_data."
                                )
                            else:
                                _log_console(
                                    "  Applied Alpha8 raw injection: writing bytes directly to image_data (target state inconclusive)."
                                )
                    except Exception as raw_inject_error:
                        if lang == "ko":
                            _log_console(
                                f"  경고: Alpha8 raw 주입 실패, 일반 image 저장으로 폴백합니다. ({raw_inject_error})"
                            )
                        else:
                            _log_console(
                                f"  Warning: Alpha8 raw injection failed; falling back to image save. ({raw_inject_error})"
                            )
                if not applied_texture_image:
                    parse_dict.image = replacement_image

                # KR: TypeTree 재직렬화 시 원본보다 작아지는 Texture2D (중국판 Unity 등)는
                # KR: 바이너리 패치를 사용하여 extra bytes를 보존합니다.
                # EN: For Texture2D that becomes smaller than original on TypeTree re-serialization (e.g. China Unity),
                # EN: use binary patching to preserve extra bytes.
                if _has_trailing_bytes(obj) or typetree_size_mismatch:
                    tex_w = int(getattr(parse_dict, "m_Width", 0) or 0)
                    tex_h = int(getattr(parse_dict, "m_Height", 0) or 0)
                    tex_image_data = getattr(parse_dict, "image_data", b"")
                    if not isinstance(tex_image_data, (bytes, bytearray)):
                        tex_image_data = bytes(tex_image_data)
                    if tex_image_data and tex_w > 0 and tex_h > 0:
                        if _binary_patch_texture2d(
                            obj,
                            image_data=tex_image_data,
                            width=tex_w,
                            height=tex_h,
                            lang=lang,
                        ):
                            if lang == "ko":
                                _log_console(
                                    "  바이너리 패치 적용 (TypeTree 외 extra bytes 보존)"
                                )
                            else:
                                _log_console(
                                    "  Applied binary patch (preserving extra bytes outside TypeTree)"
                                )
                        else:
                            raise RuntimeError(
                                "Texture2D has bytes outside its TypeTree, but "
                                "its exact binary field layout could not be "
                                "validated; refusing a potentially destructive save."
                            )
                    else:
                        raise RuntimeError(
                            "Texture2D has bytes outside its TypeTree, but the "
                            "replacement image payload is invalid; refusing a "
                            "potentially destructive save."
                        )
                else:
                    _safe_save(obj, parse_dict)
                consumed_texture_ids.add(id(texture_plan))
                modified = True
                parse_dict = None
                for owned_image in prepared_texture.get("_owned_images", []):
                    if isinstance(owned_image, Image.Image):
                        try:
                            owned_image.close()
                        except Exception:
                            pass
        if obj.type.name == "Material":
            parse_dict = None
            material_identity = _make_outer_assets_object_key(
                current_file_key,
                assets_name,
                int(obj.path_id),
            )
            material_key = _make_assets_object_key(assets_name, int(obj.path_id))
            mat_info = _lookup_patch_value(material_replacements, material_key)
            is_direct_material_plan = mat_info is not None
            if mat_info is None:
                fallback_path_id = int(obj.path_id)
                if fallback_path_id in material_replacements_by_pathid:
                    if material_object_count_by_pathid.get(fallback_path_id, 0) == 1:
                        mat_info = material_replacements_by_pathid[fallback_path_id]
                        is_direct_material_plan = True
                    elif fallback_path_id not in ambiguous_material_fallback_warned:
                        ambiguous_material_fallback_warned.add(fallback_path_id)
                        _log_warning(
                            f"[replace_material] file={fn_without_path} path_id={fallback_path_id} "
                            "fallback_pathid_only_match_ambiguous=True; skipped"
                        )
            if mat_info is None:
                if parse_dict is None:
                    parse_dict = _safe_parse_as_object(obj)
                atlas_key = _resolve_material_main_texture_identity(
                    obj.assets_file,
                    assets_name,
                    current_file_key,
                    parse_dict,
                    source_bundle_signature=source_bundle_signature,
                    asset_file_index=asset_file_index,
                )
                if atlas_key is not None:
                    mat_info = _lookup_patch_value(
                        material_replacements_by_atlas,
                        atlas_key,
                    )
            linked_patch_already_applied = False
            if mat_info is not None and patched_material_identities is not None:
                linked_completion_key = _material_patch_completion_key(
                    material_identity,
                    direct=False,
                )
                linked_patch_already_applied = (
                    linked_completion_key in patched_material_identities
                )
                if _material_patch_was_completed(
                    patched_material_identities,
                    material_identity,
                    direct=is_direct_material_plan,
                ):
                    if is_direct_material_plan and id(mat_info) in (
                        incoming_material_ids | required_local_material_ids
                    ):
                        consumed_material_ids.add(id(mat_info))
                    continue
            if mat_info is not None:
                if parse_dict is None:
                    parse_dict = _safe_parse_as_object(obj)
                saved_props = getattr(parse_dict, "m_SavedProperties", None)
                if mat_info.get("expected_shader_family") == "sdf" and not (
                    _has_tmp_sdf_shader_signature(saved_props)
                ):
                    if is_direct_material_plan:
                        raise RuntimeError(
                            "FontAsset Material does not use an SDF-compatible "
                            "shader; refusing to keep an incompatible m_Shader PPtr."
                        )
                    continue
                if bool(mat_info.get("require_tmp_signature", False)) and not (
                    _has_tmp_material_signature(saved_props)
                ):
                    continue

                effective_mat_info = mat_info
                material_shader_rebound = False
                if bool(mat_info.get("retarget_raster_shader", False)):
                    raster_shader = _resolve_compatible_raster_shader(
                        obj.assets_file,
                        parse_dict,
                        current_file_key,
                        source_bundle_signature=source_bundle_signature,
                        asset_file_index=asset_file_index,
                        allow_unsafe_full_color_shader_fallback=(
                            allow_unsafe_full_color_shader_fallback
                        ),
                        allow_unsafe_gui_text_fallback=allow_unsafe_gui_text_fallback,
                    )
                    if raster_shader is None:
                        raise RuntimeError(
                            "No compatible raster shader is reachable from this "
                            "Material. The build must contain TextMeshPro/Bitmap or "
                            "TextMeshPro/Mobile/Bitmap through an existing PPtr route. "
                            "Full-color Sprite/Custom Atlas and basic GUI/Text fallbacks "
                            "can only be enabled explicitly with their unsafe testing "
                            "options."
                        )
                    desired_shader_ref = (
                        int(raster_shader.get("file_id", 0) or 0),
                        int(raster_shader.get("path_id", 0) or 0),
                    )
                    if desired_shader_ref[1] == 0:
                        raise RuntimeError(
                            "Compatible raster shader resolved to a null PathID."
                        )
                    if _material_shader_ref(parse_dict) != desired_shader_ref:
                        material_shader_rebound = _set_material_shader_ref(
                            parse_dict,
                            *desired_shader_ref,
                        )
                    if _material_shader_ref(parse_dict) != desired_shader_ref:
                        raise RuntimeError(
                            "Material.m_Shader raster retarget verification failed."
                        )
                    effective_mat_info = dict(mat_info)
                    effective_mat_info["raster_shader_kind"] = str(
                        raster_shader.get("kind", "")
                    )
                    effective_mat_info["raster_shader_properties"] = list(
                        raster_shader.get("properties", [])
                    )
                    _log_debug(
                        f"[raster_shader] file={fn_without_path} assets={assets_name} "
                        f"material_path_id={obj.path_id} shader={raster_shader.get('name')} "
                        f"shader_ref={desired_shader_ref[0]}:{desired_shader_ref[1]} "
                        f"kind={raster_shader.get('kind')}"
                    )
                    if bool(raster_shader.get("limited_masking", False)):
                        _log_warning(
                            f"[raster_shader] Material {assets_name}|{obj.path_id} "
                            "uses GUI/Text Shader because this build stripped all "
                            "TMP bitmap-compatible UI shaders; stencil and RectMask2D "
                            "effects are unavailable for this Material."
                        )

                if is_direct_material_plan and linked_patch_already_applied:
                    effective_mat_info = dict(effective_mat_info)
                    effective_mat_info[
                        "game_outline_ratio_already_applied"
                    ] = True

                material_rebound = False
                replacement_atlas_target = mat_info.get(
                    "replacement_atlas_target"
                )
                if isinstance(replacement_atlas_target, dict):
                    target_outer_file_key = str(
                        replacement_atlas_target.get("outer_file_key", "")
                    )
                    target_assets_name = str(
                        replacement_atlas_target.get("assets_name", "")
                    )
                    target_atlas_path_id = int(
                        replacement_atlas_target.get("path_id", 0) or 0
                    )
                    target_file_id = _find_pptr_file_id_for_target(
                        obj.assets_file,
                        current_file_key,
                        target_outer_file_key,
                        target_assets_name,
                        source_bundle_signature=source_bundle_signature,
                        asset_file_index=asset_file_index,
                    )
                    current_main_texture_ref = _material_main_texture_ref(parse_dict)
                    if target_file_id is None or current_main_texture_ref is None:
                        raise RuntimeError(
                            "Could not safely retarget Material._MainTex to the "
                            "replacement atlas."
                        )
                    desired_main_texture_ref = (
                        int(target_file_id),
                        target_atlas_path_id,
                    )
                    if current_main_texture_ref != desired_main_texture_ref:
                        material_rebound = _set_material_main_texture_ref(
                            parse_dict,
                            *desired_main_texture_ref,
                        )
                        if _material_main_texture_ref(parse_dict) != (
                            desired_main_texture_ref
                        ):
                            raise RuntimeError(
                                "Material._MainTex retarget verification failed."
                            )

                material_properties_changed = _apply_material_replacement_to_object(
                    parse_dict,
                    effective_mat_info,
                )
                if (
                    material_properties_changed
                    or material_rebound
                    or material_shader_rebound
                ):
                    _safe_save(obj, parse_dict)
                    modified = True
                if id(mat_info) in (
                    incoming_material_ids | required_local_material_ids
                ):
                    consumed_material_ids.add(id(mat_info))
                if patched_material_identities is not None:
                    newly_patched_material_identities.add(
                        _material_patch_completion_key(
                            material_identity,
                            direct=is_direct_material_plan,
                        )
                    )

    # Atlas-keyed material plans are compatibility fallbacks. They are
    # best-effort and may legitimately have no Material in the texture file.
    handled_material_atlas_ids.update(incoming_material_atlas_ids)
    if _priority_attempt is not None:
        _priority_attempt["targets"] = set()

    _emit_phase_callback(
        phase_callback,
        "patch_end",
        file=fn_without_path,
        elapsed_sec=(time.perf_counter() - phase_started_at),
        modified=bool(modified),
    )

    unresolved_texture_ids = (
        incoming_texture_ids | required_local_texture_ids
    ) - consumed_texture_ids
    unresolved_material_ids = (
        incoming_material_ids | required_local_material_ids
    ) - consumed_material_ids
    unsatisfied_ttf_targets = target_ttf_targets - satisfied_ttf_targets
    unsatisfied_sdf_targets = replacement_sdf_targets - patched_sdf_target_keys
    if unsatisfied_sdf_targets and _priority_attempt is not None:
        if unsatisfied_sdf_targets <= set(_priority_attempt.get("eligible", ())):
            _priority_attempt["targets"] = unsatisfied_sdf_targets
            raise ValueError(f"SDF replacement did not complete: {sorted(unsatisfied_sdf_targets)}")
    unstaged_transaction_required = bool(
        deferred_transaction is None
        and (staged_texture_plans or staged_material_plans)
    )
    unavailable_deferred_target_map = bool(
        (staged_texture_plans and not isinstance(deferred_texture_plans, dict))
        or (staged_material_plans and not isinstance(deferred_material_plans, dict))
    )
    deferred_plan_conflict = bool(
        deferred_transaction is not None and deferred_transaction.has_failures
    )
    save_blocked_by_deferred_patch = bool(
        required_resolution_errors
        or unresolved_texture_ids
        or unresolved_material_ids
        or unstaged_transaction_required
        or unavailable_deferred_target_map
        or deferred_plan_conflict
        or unsatisfied_ttf_targets
        or unsatisfied_sdf_targets
    )
    if save_blocked_by_deferred_patch:
        details = "; ".join(required_resolution_errors)
        _log_warning(
            f"[deferred_patch] refusing partial save for {fn_without_path}: "
            f"unmatched_textures={len(unresolved_texture_ids)} "
            f"unmatched_materials={len(unresolved_material_ids)}"
            f" transaction_missing={unstaged_transaction_required}"
            f" target_map_missing={unavailable_deferred_target_map}"
            f" plan_conflict={deferred_plan_conflict}"
            f" unmatched_ttf={len(unsatisfied_ttf_targets)}"
            f" unmatched_sdf={len(unsatisfied_sdf_targets)}"
            + (f" details={details}" if details else "")
        )
        if lang == "ko":
            _log_console(
                "  오류: 요청한 폰트 또는 외부 TMP 패치 일부를 확인할 수 없어 "
                "이 파일의 저장을 취소합니다."
            )
        else:
            _log_console(
                "  Error: cancelled this save because one or more requested font "
                "or external TMP patches could not be verified."
            )
        failure_reason = (
            f"{fn_without_path}: unmatched requested/deferred patch "
            f"(textures={len(unresolved_texture_ids)}, "
            f"materials={len(unresolved_material_ids)}, "
            f"ttf={len(unsatisfied_ttf_targets)}, "
            f"sdf={len(unsatisfied_sdf_targets)})"
        )
        if deferred_transaction is not None:
            deferred_transaction.fail(failure_reason)
        else:
            raise DeferredPatchAtomicityError(failure_reason)

    changed_object_manifest: list[JsonDict] = []
    validation_manifest_path: str | None = None
    if priority_session is not None and not save_blocked_by_deferred_patch:
        priority_count = priority_session.apply(satisfied_ttf_targets, patched_sdf_target_keys)
        if priority_count:
            modified = True
            _log_console(f"[font_priority] {priority_count} TMP font(s): replacement first, original fallback preserved")
    if modified and not save_blocked_by_deferred_patch:
        changed_object_manifest = _collect_changed_object_manifest(env)
        if not changed_object_manifest:
            raise RuntimeError(
                "The Unity environment is marked modified but no changed object "
                "could be identified for strict save validation."
            )
        validation_manifest_path = os.path.join(
            tmp_path,
            ".unity_font_replacer_object_manifest.json",
        )
        with open(validation_manifest_path, "w", encoding="utf-8") as manifest_file:
            json.dump(
                changed_object_manifest,
                manifest_file,
                ensure_ascii=False,
                indent=2,
            )
        if lang == "ko":
            _log_console(f"'{fn_without_path}' 저장 중...")
        else:
            _log_console(f"Saving '{fn_without_path}'...")

        last_save_failure_reason: str | None = None

        def _save_env_file(
            packer: Any = None,
            save_path: str | None = None,
            use_save_to: bool = False,
        ) -> bytes | int:
            """KR: 지정 packer로 기본 파일 객체의 save/save_to를 호출합니다.
            save_path가 주어지면 save_to()로 파일에 직접 기록하여 메모리를 절약합니다.
            반환값은 bytes(legacy) 또는 저장된 파일 크기(int)입니다.

            EN: Invokes save/save_to on the base file object with the given packer.
            If save_path is given, writes directly to file via save_to() to save memory.
            Returns bytes (legacy) or the saved file size (int).
            """
            # KR: use_save_to=True 이고 save_to()가 존재하면 파일에 직접 저장합니다.
            # EN: If use_save_to=True and save_to() exists, save directly to file.
            save_to_fn = getattr(env_file, "save_to", None)
            if use_save_to and save_path and callable(save_to_fn):
                try:
                    supports_packer = (
                        "packer" in inspect.signature(save_to_fn).parameters
                    )
                except (TypeError, ValueError):
                    supports_packer = False
                if packer is None or not supports_packer:
                    return save_to_fn(save_path)
                return save_to_fn(save_path, packer=packer)

            # KR: 기존 bytes 반환 방식 폴백
            # EN: Fallback to legacy bytes-returning approach
            save_fn = getattr(env_file, "save", None)
            if not callable(save_fn):
                raise AttributeError(
                    "UnityPy environment file object has no callable save()."
                )
            typed_save = cast(Callable[..., bytes], save_fn)
            # KR: save() 시그니처를 기준으로 packer 지원 여부를 판별해 내부 TypeError를 가리지 않도록 합니다.
            # EN: Check packer support based on save() signature to avoid masking internal TypeErrors.
            try:
                supports_packer = "packer" in inspect.signature(typed_save).parameters
            except (TypeError, ValueError):
                supports_packer = False

            if packer is None or not supports_packer:
                return typed_save()
            return typed_save(packer=packer)

        def _validate_saved_file(saved_path: str) -> tuple[bool, str | None]:
            """KR: 저장 결과 Unity 파일이 다시 열리는지 검증합니다.
            EN: Validates that the saved Unity file can be re-opened.
            """
            signature = source_bundle_signature or getattr(env_file, "signature", None)
            saved_signature = _read_bundle_signature(saved_path, bundle_signatures)
            if signature in bundle_signatures and saved_signature != signature:
                reason = (
                    f"번들 시그니처 불일치 (기대: {signature}, 결과: {saved_signature or 'None'})"
                    if lang == "ko"
                    else f"bundle signature mismatch (expected: {signature}, got: {saved_signature or 'None'})"
                )
                if lang == "ko":
                    _log_console(f"  저장 검증 실패: {reason}")
                else:
                    _log_console(f"  Save validation failed: {reason}")
                return False, reason
            try:
                _emit_phase_callback(
                    phase_callback,
                    "validate_begin",
                    file=fn_without_path,
                    path=saved_path,
                )
                validation_started_at = time.perf_counter()
                validation_inner_names = _collect_validation_inner_names(env_file)
                if getattr(sys, "frozen", False):
                    cmd = [sys.executable, "--_validate-bundle", saved_path]
                else:
                    cmd = [
                        sys.executable,
                        os.path.abspath(__file__),
                        "--_validate-bundle",
                        saved_path,
                    ]
                for inner_name in validation_inner_names:
                    cmd.extend(["--_validate-inner-name", inner_name])
                if validation_manifest_path:
                    cmd.extend(
                        ["--_validate-object-manifest", validation_manifest_path]
                    )
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=1800,
                )
                if proc.returncode == 0:
                    _emit_phase_callback(
                        phase_callback,
                        "validate_end",
                        file=fn_without_path,
                        path=saved_path,
                        elapsed_sec=(time.perf_counter() - validation_started_at),
                        ok=True,
                    )
                    return True, None
                detail = (proc.stderr or proc.stdout or "").strip()
                reason = (
                    f"worker exit={proc.returncode}: {detail}"
                    if detail
                    else f"worker exit={proc.returncode}"
                )
                if lang == "ko":
                    _log_console(f"  저장 검증 실패 [{reason}]")
                else:
                    _log_console(f"  Save validation failed [{reason}]")
                _emit_phase_callback(
                    phase_callback,
                    "validate_end",
                    file=fn_without_path,
                    path=saved_path,
                    elapsed_sec=(time.perf_counter() - validation_started_at),
                    ok=False,
                    reason=reason,
                )
                return False, reason
            except Exception as e:
                reason = (
                    f"검증 워커 실행 실패: {e!r}"
                    if lang == "ko"
                    else f"failed to run validation worker: {e!r}"
                )
                if lang == "ko":
                    _log_console(f"  저장 검증 워커 실행 실패: {e!r}")
                else:
                    _log_console(f"  Failed to run save validation worker: {e!r}")
                _emit_phase_callback(
                    phase_callback,
                    "validate_end",
                    file=fn_without_path,
                    path=saved_path,
                    ok=False,
                    reason=reason,
                )
                return False, reason

        def _try_save(packer_label: Any, log_label: str) -> bool:
            """KR: 단일 저장 전략을 시도하고 성공 여부를 반환합니다.
            EN: Attempts a single save strategy and returns whether it succeeded.
            """
            nonlocal save_success, last_save_failure_reason
            tmp_file = os.path.join(tmp_path, fn_without_path)
            has_save_to = callable(getattr(env_file, "save_to", None))
            try:
                _emit_phase_callback(
                    phase_callback,
                    "save_begin",
                    file=fn_without_path,
                    packer=packer_label,
                    method=log_label,
                )
                save_started_at = time.perf_counter()
                if not has_save_to:
                    raise RuntimeError(
                        "The loaded UnityPy file object does not expose save_to()."
                    )
                # KR: save_to() 실패 시 bytes 기반 save()로 되돌아가지 않습니다.
                #     현재 packer는 실패 처리하고 바깥 전략이 다음 packer를 시도합니다.
                # EN: Never fall back to bytes-returning save() after save_to() fails;
                #     fail this packer and let the outer strategy try the next one.
                _save_env_file(packer_label, save_path=tmp_file, use_save_to=True)
                gc.collect()
                is_valid, validation_reason = _validate_saved_file(tmp_file)
                if not is_valid:
                    last_save_failure_reason = (
                        validation_reason or "saved file validation failed"
                    )
                    try:
                        if os.path.exists(tmp_file):
                            os.remove(tmp_file)
                    except Exception:
                        pass
                    return False
                save_success = True
                _emit_phase_callback(
                    phase_callback,
                    "save_end",
                    file=fn_without_path,
                    packer=packer_label,
                    method=log_label,
                    elapsed_sec=(time.perf_counter() - save_started_at),
                    ok=True,
                    validated=True,
                )
                return True
            except Exception as e:
                last_save_failure_reason = (
                    f"method {log_label} [{type(e).__name__}]: {e!r}"
                )
                if lang == "ko":
                    _log_console(
                        f"  저장 방법 {log_label} 실패 [{type(e).__name__}]: {e!r}"
                    )
                else:
                    _log_console(
                        f"  Save method {log_label} failed [{type(e).__name__}]: {e!r}"
                    )
                if debug_parse_enabled():
                    tb_module.print_exc()
                try:
                    if os.path.exists(tmp_file):
                        os.remove(tmp_file)
                except Exception:
                    pass
                _emit_phase_callback(
                    phase_callback,
                    "save_end",
                    file=fn_without_path,
                    packer=packer_label,
                    method=log_label,
                    ok=False,
                    reason=last_save_failure_reason,
                )
                return False
            finally:
                gc.collect()

        dataflags = getattr(env_file, "dataflags", None)
        safe_none_packer = (int(dataflags), 0) if dataflags is not None else "none"
        legacy_none_packer = (
            ((int(dataflags) & ~0x3F), 0) if dataflags is not None else None
        )

        if prefer_original_compress:
            # KR: 옵션이 있으면 원본 압축 우선으로 저장합니다.
            # EN: If the option is set, save with original compression first.
            if not _try_save("original", "1"):
                if lang == "ko":
                    _log_console("  lz4 압축 모드로 재시도...")
                else:
                    _log_console("  Retrying with lz4 packer...")
                if not _try_save("lz4", "2"):
                    if lang == "ko":
                        _log_console("  비압축 계열 모드로 재시도...")
                    else:
                        _log_console("  Retrying with uncompressed-style packer...")
                    if (
                        not _try_save(safe_none_packer, "3")
                        and legacy_none_packer is not None
                    ):
                        if lang == "ko":
                            _log_console("  레거시 비트마스크 모드로 재시도...")
                        else:
                            _log_console("  Retrying with legacy bitmask packer...")
                        _try_save(legacy_none_packer, "4")
        else:
            # KR: 명시적으로 원본 압축 우선을 끄면 무압축 계열부터 시도합니다.
            # EN: When original-compression preference is disabled, try uncompressed-family modes first.
            if not _try_save(safe_none_packer, "1"):
                if legacy_none_packer is not None:
                    if lang == "ko":
                        _log_console("  레거시 비트마스크 무압축 모드로 재시도...")
                    else:
                        _log_console(
                            "  Retrying with legacy bitmask uncompressed packer..."
                        )
                    if _try_save(legacy_none_packer, "2"):
                        pass
                    else:
                        if lang == "ko":
                            _log_console("  원본 압축 모드로 재시도...")
                        else:
                            _log_console("  Retrying with original compression...")
                        if not _try_save("original", "3"):
                            if lang == "ko":
                                _log_console("  lz4 압축 모드로 재시도...")
                            else:
                                _log_console("  Retrying with lz4 packer...")
                            _try_save("lz4", "4")
                else:
                    if lang == "ko":
                        _log_console("  원본 압축 모드로 재시도...")
                    else:
                        _log_console("  Retrying with original compression...")
                    if not _try_save("original", "2"):
                        if lang == "ko":
                            _log_console("  lz4 압축 모드로 재시도...")
                        else:
                            _log_console("  Retrying with lz4 packer...")
                        _try_save("lz4", "3")

        close_unitypy_env(env)
        gc.collect()

        if save_success:
            saved_file_path = os.path.join(tmp_path, fn_without_path)
            if os.path.exists(saved_file_path):
                saved_size = os.path.getsize(saved_file_path)
                if deferred_transaction is not None:
                    deferred_transaction.backup(assets_file, replace_only=True)
                _atomic_replace_validated_file(saved_file_path, assets_file)
                _log_debug(
                    f"[save] file={fn_without_path} output={assets_file} temp={saved_file_path} bytes={saved_size}"
                )
                if lang == "ko":
                    _log_console(f"  저장 완료 (크기: {saved_size} bytes)")
                else:
                    _log_console(f"  Save complete (size: {saved_size} bytes)")
            else:
                _log_debug(
                    f"[save] file={fn_without_path} output={assets_file} temp={saved_file_path} missing_after_save=True"
                )
                if lang == "ko":
                    _log_console("  경고: 저장된 파일을 찾을 수 없습니다")
                else:
                    _log_console("  Warning: saved file was not found")
                last_save_failure_reason = "saved file was not found after save phase"
                save_success = False

        if not save_success:
            _log_debug(
                f"[save] file={fn_without_path} output={assets_file} failed=True reason={last_save_failure_reason}"
            )
            if lang == "ko":
                _log_console("  오류: 파일 저장에 실패했습니다.")
                if last_save_failure_reason:
                    _log_console(f"  실패 원인: {last_save_failure_reason}")
            else:
                _log_console("  Error: failed to save file.")
                if last_save_failure_reason:
                    _log_console(f"  Failure reason: {last_save_failure_reason}")
    elif replace_sdf and target_sdf_targets and not preview_export:
        if lang == "ko":
            _log_console(
                f"  경고: SDF 대상 {len(target_sdf_targets)}건 중 매칭 {matched_sdf_targets}건, 적용 {patched_sdf_targets}건"
            )
            if sdf_parse_failure_reasons:
                _log_console(f"  파싱 오류: {sdf_parse_failure_reasons[-1]}")
        else:
            _log_console(
                f"  Warning: SDF targets={len(target_sdf_targets)}, matched={matched_sdf_targets}, patched={patched_sdf_targets}"
            )
            if sdf_parse_failure_reasons:
                _log_console(f"  Parse error: {sdf_parse_failure_reasons[-1]}")

    if modified and save_success:
        if patched_material_identities is not None:
            patched_material_identities.update(newly_patched_material_identities)
        _commit_staged_deferred_patches(
            staged_texture_plans,
            deferred_texture_plans,
            pending_files=pending_external_patch_files,
            patch_kind="texture",
            transaction=deferred_transaction,
        )
        _commit_staged_deferred_patches(
            staged_material_plans,
            deferred_material_plans,
            pending_files=pending_external_patch_files,
            patch_kind="material",
            transaction=deferred_transaction,
        )
        _commit_staged_deferred_patches(
            staged_material_atlas_plans,
            deferred_material_atlas_plans,
            pending_files=pending_external_patch_files,
            patch_kind="material_atlas",
            transaction=deferred_transaction,
        )
    else:
        for staged_map in (
            staged_texture_plans,
            staged_material_plans,
            staged_material_atlas_plans,
        ):
            for staged_bucket in staged_map.values():
                _cleanup_deferred_patch_bucket(staged_bucket)

    deferred_target_handled = (modified and save_success) or (
        not modified and not save_blocked_by_deferred_patch
    )
    if deferred_target_handled:
        _consume_deferred_patch_payloads(
            deferred_texture_plans,
            current_file_key,
            consumed_texture_ids & incoming_texture_ids,
        )
        _consume_deferred_patch_payloads(
            deferred_material_plans,
            current_file_key,
            consumed_material_ids & incoming_material_ids,
        )
        _consume_deferred_patch_payloads(
            deferred_material_atlas_plans,
            current_file_key,
            handled_material_atlas_ids,
        )

    # Only delete plans spilled by this call. Incoming deferred buckets belong
    # to the caller and must survive a failed one-shot save for split retries.
    _cleanup_deferred_patch_bucket(owned_texture_patch_plans)
    try:
        os.rmdir(deferred_payload_dir)
    except OSError:
        pass

    if operation_outcome is not None:
        requested_target_count = len(target_ttf_targets) + len(
            replacement_sdf_targets
        )
        satisfied_target_count = len(satisfied_ttf_targets) + len(
            patched_sdf_target_keys & replacement_sdf_targets
        )
        operation_outcome.update(
            {
                "requested_targets": requested_target_count,
                "satisfied_targets": satisfied_target_count,
                "modified": bool(modified),
                "save_success": bool(save_success),
                "already_satisfied": bool(
                    requested_target_count > 0
                    and satisfied_target_count == requested_target_count
                    and not modified
                    and not save_blocked_by_deferred_patch
                ),
            }
        )

    if os.path.exists(tmp_path):
        shutil.rmtree(tmp_path)

    return save_success if modified else False


def create_batch_replacements(
    game_path: str,
    font_name: str,
    replace_ttf: bool = True,
    replace_sdf: bool = True,
    target_files: set[str] | None = None,
    exclude_exts: set[str] | None = None,
    scan_jobs: int = 1,
    lang: Language = "ko",
    ps5_swizzle: bool = False,
    scan_stall_seconds: float = DEFAULT_STALL_SECONDS,
) -> dict[str, JsonDict]:
    """KR: 게임 내 모든 폰트를 지정 폰트로 치환하는 배치 매핑을 생성합니다.
    target_files가 있으면 해당 파일만 대상으로 매핑을 생성합니다.
    exclude_exts가 있으면 해당 확장자는 스캔에서 제외합니다.

    EN: Creates a batch mapping to replace all fonts in the game with the specified font.
    If target_files is provided, only those files are included in the mapping.
    If exclude_exts is provided, those extensions are excluded from scanning.
    """
    fonts = scan_fonts(
        game_path,
        lang=lang,
        target_files=target_files,
        exclude_exts=exclude_exts,
        scan_jobs=scan_jobs,
        ps5_swizzle=ps5_swizzle,
        scan_ttf=replace_ttf,
        scan_sdf=replace_sdf,
        scan_stall_seconds=scan_stall_seconds,
    )
    replacements: dict[str, JsonDict] = {}

    if replace_ttf:
        for font in fonts["ttf"]:
            key = f"{font['file']}|TTF|{font['path_id']}"
            replacements[key] = {
                "Name": font["name"],
                "assets_name": font["assets_name"],
                "Path_ID": font["path_id"],
                "Type": "TTF",
                "File": font["file"],
                "Replace_to": font_name,
            }

    if replace_sdf:
        for font in fonts["sdf"]:
            key = f"{font['file']}|SDF|{font['path_id']}"
            if ps5_swizzle:
                swizzle_flag = (
                    "True" if parse_bool_flag(font.get("swizzle")) else "False"
                )
                process_swizzle_flag = (
                    "True" if parse_bool_flag(font.get("process_swizzle")) else "False"
                )
                entry: JsonDict = {
                    "File": font["file"],
                    "assets_name": font["assets_name"],
                    "Path_ID": font["path_id"],
                    "Type": "SDF",
                    "Name": font["name"],
                    "force_raster": "False",
                    "swizzle": swizzle_flag,
                    "process_swizzle": process_swizzle_flag,
                    "Replace_to": font_name,
                }
            else:
                entry = {
                    "File": font["file"],
                    "assets_name": font["assets_name"],
                    "Path_ID": font["path_id"],
                    "Type": "SDF",
                    "Name": font["name"],
                    "force_raster": "False",
                    "Replace_to": font_name,
                }
            replacements[key] = entry

    return replacements


def create_preview_export_targets(
    game_path: str,
    target_files: set[str] | None = None,
    exclude_exts: set[str] | None = None,
    scan_jobs: int = 1,
    lang: Language = "ko",
    ps5_swizzle: bool = False,
    scan_stall_seconds: float = DEFAULT_STALL_SECONDS,
) -> dict[str, JsonDict]:
    """KR: preview-export 전용 SDF 대상 매핑(Replace_to 비어 있음)을 생성합니다.
    scan_jobs/target_files/exclude_exts 조건을 그대로 반영합니다.

    EN: Creates an SDF target mapping for preview-export (Replace_to left empty).
    Honors scan_jobs/target_files/exclude_exts conditions as-is.
    """
    fonts = scan_fonts(
        game_path,
        lang=lang,
        target_files=target_files,
        exclude_exts=exclude_exts,
        scan_jobs=scan_jobs,
        ps5_swizzle=ps5_swizzle,
        scan_stall_seconds=scan_stall_seconds,
    )
    targets: dict[str, JsonDict] = {}
    for font in fonts["sdf"]:
        key = f"{font['file']}|PREVIEW|{font['path_id']}"
        entry: JsonDict = {
            "File": font["file"],
            "assets_name": font["assets_name"],
            "Path_ID": font["path_id"],
            "Type": "SDF",
            "Name": font["name"],
            "force_raster": "False",
            "Replace_to": "",
        }
        if ps5_swizzle:
            entry["swizzle"] = (
                "True" if parse_bool_flag(font.get("swizzle")) else "False"
            )
            entry["process_swizzle"] = (
                "True" if parse_bool_flag(font.get("process_swizzle")) else "False"
            )
        targets[key] = entry
    return targets


def exit_with_error(
    message: str,
    lang: Language = "ko",
    *,
    pause: bool | None = None,
) -> NoReturn:
    """KR: 로컬라이즈된 오류 메시지를 출력하고 종료합니다.
    EN: Prints a localized error message and exits.
    """
    if lang == "ko":
        _log_console(f"오류: {message}")
    else:
        _log_console(f"Error: {message}")
    if pause is None:
        pause = _should_pause_before_exit(interactive_session=False)
    if pause:
        _pause_before_exit(lang=lang, interactive_session=False)
    sys.exit(1)


def exit_with_error_en(message: str) -> NoReturn:
    """KR: 영문 오류 메시지를 출력하고 종료합니다.
    EN: Prints an English error message and exits.
    """
    exit_with_error(message, lang="en")


@cleanup_unitypy_environments
def run_validation_worker(
    bundle_path: str,
    lang: Language = "ko",
    inner_names: list[str] | None = None,
    object_manifest_path: str | None = None,
) -> int:
    """KR: 저장 검증 전용 워커입니다. 가능한 경우 경량 structural 검증을 수행합니다.
    EN: Dedicated save-validation worker. Performs lightweight structural validation when possible.
    """
    try:
        if not os.path.exists(bundle_path):
            if lang == "ko":
                _log_console("[validate] 검증 실패: 저장 파일이 존재하지 않습니다.")
            else:
                _log_console("[validate] Validation failed: saved file does not exist.")
            return 2

        object_manifest: list[JsonDict] = []
        if object_manifest_path:
            with open(object_manifest_path, "r", encoding="utf-8") as manifest_file:
                loaded_manifest = json.load(manifest_file)
            if not isinstance(loaded_manifest, list):
                raise ValueError("object validation manifest must be a list")
            object_manifest = [
                cast(JsonDict, item)
                for item in loaded_manifest
                if isinstance(item, dict)
            ]
            if len(object_manifest) != len(loaded_manifest):
                raise ValueError("object validation manifest contains invalid entries")

        signature = _read_bundle_signature(bundle_path, BUNDLE_SIGNATURES)
        if signature == "UnityFS":
            ok, reason = _structural_validate_unityfs_bundle(
                bundle_path,
                inner_names=inner_names,
            )
            if not ok:
                if lang == "ko":
                    _log_console(f"[validate] structural 검증 실패: {reason}")
                else:
                    _log_console(
                        f"[validate] Structural validation failed: {reason}"
                    )
                return 2
            if not object_manifest:
                return 0

        env = load_unitypy(bundle_path)
        files = getattr(env, "files", None)
        if not isinstance(files, dict) or len(files) == 0:
            if lang == "ko":
                _log_console(
                    "[validate] 검증 실패: UnityPy.load 결과에 파일이 없습니다."
                )
            else:
                _log_console(
                    "[validate] Validation failed: UnityPy.load returned no files."
                )
            return 2
        if not getattr(env, "objects", None):
            if lang == "ko":
                _log_console("[validate] 검증 실패: 로드된 오브젝트가 없습니다.")
            else:
                _log_console(
                    "[validate] Validation failed: loaded object list is empty."
                )
            return 2
        if object_manifest:
            _validate_object_manifest(env, object_manifest)
        return 0
    except Exception as e:
        if lang == "ko":
            _log_console(f"[validate] 검증 실패: {e!r}")
        else:
            _log_console(f"[validate] Validation failed: {e!r}")
        if debug_parse_enabled():
            tb_module.print_exc()
        return 2


def run_persistent_scan_worker(
    game_path: str,
    lang: Language = "ko",
    detect_ps5_swizzle: bool = False,
    scan_ttf: bool = True,
    scan_sdf: bool = True,
) -> int:
    """KR: 여러 파일을 순차 처리하는 JSON-lines 영구 스캔 워커입니다.
    EN: JSON-lines persistent scan worker that handles multiple files.
    """
    try:
        game_path, data_path = resolve_game_path(game_path, lang=lang)
        generator: TypeTreeGenerator | None = None
        if scan_sdf:
            unity_version = get_unity_version(game_path, lang=lang)
            compile_method = get_compile_method(data_path)
            generator = _create_generator(
                unity_version,
                game_path,
                data_path,
                compile_method,
                lang=lang,
            )
    except Exception as error:
        write_protocol_message(
            sys.stdout,
            {
                "type": "fatal",
                "error": repr(error),
            },
        )
        return 2

    write_protocol_message(
        sys.stdout,
        {
            "type": "ready",
            "pid": os.getpid(),
        },
    )
    for raw_line in sys.stdin:
        message = decode_protocol_message(raw_line)
        if message is None:
            continue
        message_type = message.get("type")
        if message_type == "shutdown":
            return 0
        if message_type != "scan":
            continue

        job_id = message.get("job_id")
        assets_file = str(message.get("path", "")).strip()
        if not assets_file:
            write_protocol_message(
                sys.stdout,
                {
                    "type": "result",
                    "job_id": job_id,
                    "payload": {
                        "ttf": [],
                        "sdf": [],
                        "error": "scan worker request has an empty asset path",
                    },
                },
            )
            continue

        def _worker_phase_callback(phase: str, _payload: JsonDict) -> None:
            write_protocol_message(
                sys.stdout,
                {
                    "type": "activity",
                    "job_id": job_id,
                    "phase": phase,
                },
            )

        try:
            scanned, load_error = _scan_fonts_in_asset_file(
                assets_file,
                generator,
                lang=lang,
                detect_ps5_swizzle=detect_ps5_swizzle,
                scan_ttf=scan_ttf,
                scan_sdf=scan_sdf,
                phase_callback=_worker_phase_callback,
            )
            payload: JsonDict = {
                "ttf": scanned.get("ttf", []),
                "sdf": scanned.get("sdf", []),
                "error": load_error,
            }
        except Exception as error:
            if debug_parse_enabled():
                tb_module.print_exc()
            payload = {
                "ttf": [],
                "sdf": [],
                "error": f"scan worker caught exception: {error!r}",
            }

        write_protocol_message(
            sys.stdout,
            {
                "type": "result",
                "job_id": job_id,
                "payload": payload,
            },
        )
    return 0


def run_scan_file_worker(
    game_path: str,
    assets_file: str,
    output_path: str,
    lang: Language = "ko",
    detect_ps5_swizzle: bool = False,
    scan_ttf: bool = True,
    scan_sdf: bool = True,
) -> int:
    """KR: 단일 파일 파싱 워커입니다. 결과를 JSON 파일로 저장합니다.
    EN: Single-file parsing worker. Saves results to a JSON file.
    """
    try:
        game_path, data_path = resolve_game_path(game_path, lang=lang)
        generator: TypeTreeGenerator | None = None
        if scan_sdf:
            unity_version = get_unity_version(game_path, lang=lang)
            compile_method = get_compile_method(data_path)
            generator = _create_generator(
                unity_version, game_path, data_path, compile_method, lang=lang
            )
        scanned, load_error = _scan_fonts_in_asset_file(
            assets_file,
            generator,
            lang=lang,
            detect_ps5_swizzle=detect_ps5_swizzle,
            scan_ttf=scan_ttf,
            scan_sdf=scan_sdf,
        )
        payload: JsonDict = {
            "ttf": scanned.get("ttf", []),
            "sdf": scanned.get("sdf", []),
            "error": load_error,
        }
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        return 0
    except Exception as e:
        if lang == "ko":
            _log_console(f"[scan_worker] 실패: {e!r}")
        else:
            _log_console(f"[scan_worker] failed: {e!r}")
        if debug_parse_enabled():
            tb_module.print_exc()
        return 2


@_rollback_deferred_transaction_on_exit
def main_cli(lang: Language = "ko") -> None:
    """KR: 언어별 공통 CLI 진입점입니다.
    EN: Common CLI entry point per language.
    """
    if sys.argv[1:2] == ["diag"]:
        from asset_diagnostics import run_diagnostic

        raise SystemExit(run_diagnostic(sys.argv[2:], lang))

    is_ko = lang == "ko"

    if is_ko:
        description = "Unity 게임의 폰트를 한글 폰트로 교체합니다."
        epilog = """
예시:
  %(prog)s diag --file "C:/path/to/sharedassets0.assets"
  %(prog)s --gamepath "C:/path/to/game" --parse
  %(prog)s --gamepath "C:/path/to/game" --preview-export
  %(prog)s --gamepath "C:/path/to/game" --mulmaru
  %(prog)s --gamepath "C:/path/to/game" --nanumgothic --sdfonly
  %(prog)s --gamepath "C:/path/to/game" --font "D:/Fonts/MyFont.ttf"
  %(prog)s --gamepath "C:/path/to/game" --list font_map.json
        """
        gamepath_help = "게임의 루트 경로 (예: C:/path/to/game)"
        parse_help = "폰트 정보를 JSON으로 출력"
        mulmaru_help = "모든 폰트를 Mulmaru로 일괄 교체"
        nanum_help = "모든 폰트를 NanumGothic으로 일괄 교체"
        font_help = "지정한 폰트 이름/TTF/OTF로 모든 폰트를 일괄 교체"
        sdf_help = "SDF 폰트만 교체"
        ttf_help = "TTF 폰트만 교체"
        list_help = "JSON 파일을 읽어서 폰트 교체"
        target_file_help = "지정한 파일명만 교체 대상에 포함 (여러 번 사용 가능)"
        exclude_ext_help = (
            "스캔 제외 확장자 목록 (콤마 구분, 예: \"resS,.resource\")"
        )
        charset_help = "TTF/OTF에서 SDF/Raster atlas 자동 생성 시 사용할 글자셋 파일 또는 직접 문자열 (기본: CharList_3911.txt)"
        game_mat_help = "교체 Material의 호환 스타일값 대신 게임 원본 Material 스타일값 사용 (atlas 필수값은 항상 동기화)"
        force_raster_help = "Raster atlas를 생성하고 도달 가능한 TMP Bitmap shader로 Material.m_Shader를 재연결"
        unsafe_full_color_help = "테스트 전용: raster atlas를 흰색 RGB가 보존되는 RGBA32로 저장하고 TMP Sprite/Bitmap Custom Atlas shader fallback 허용"
        unsafe_gui_text_help = "위험한 테스트 전용: TMP UI mask/depth를 지원하지 않는 GUI/Text Shader fallback 허용"
        freeze_dynamic_help = "Dynamic/DynamicOS TMP FontAsset을 baked Static atlas로 명시적으로 고정하고 source Font PPtr 해제"
        no_font_priority_help = "교체 폰트 우선 처리와 원본 fallback 보존을 끄고 기존 교체 방식 사용"
        game_line_metrics_help = "SDF 교체 시 게임 원본 줄 간격 메트릭 사용 (기본: 교체 폰트 메트릭 보정 적용)"
        outline_ratio_help = (
            "SDF 외곽선 배율 (기본: 1.0, classic/SRP outline 두께·softness에 적용)"
        )
        original_compress_help = (
            "저장 시 원본 압축 모드를 우선 사용 (기본값; --no-original-compress로 해제)"
        )
        temp_dir_help = "임시 저장 폴더 루트 경로 (가능하면 빠른 SSD/NVMe 권장)"
        output_only_help = (
            "원본 파일은 유지하고, 수정된 파일만 지정 폴더에 원본 상대 경로로 저장"
        )
        preview_help = "모든 SDF 폰트 Atlas/Glyph crop 미리보기를 preview 폴더에 저장 (--ps5-swizzle와 함께면 unswizzle 기준)"
        scan_jobs_help = "폰트 스캔 병렬 워커 수 (기본: 1, parse/일괄교체 스캔에 적용, 별칭: --max-workers)"
        scan_stall_help = (
            "CPU/I/O/진행 신호가 모두 멈춘 워커의 정지 판정 시간(초, 기본: 300, "
            "0이면 비활성화; 파일 총 처리시간 제한이 아님)"
        )
        split_save_force_help = (
            "대형 SDF 다건 교체에서 one-shot을 건너뛰고 SDF 1개씩 강제 분할 저장"
        )
        oneshot_save_force_help = (
            "대형 SDF 다건 교체에서도 분할 저장 폴백 없이 one-shot 저장만 시도"
        )
        ps5_swizzle_help = "PS5 swizzle 자동 판별/변환 모드 (mask_x=0x385F0, mask_y=0x07A0F, rotate=90 보정)"
        verbose_help = "콘솔 로그는 유지하고, 상세 DEBUG 로그(파일/폰트/경로/버전)를 verbose.txt에 저장"
    else:
        description = "Replace Unity game fonts with Korean fonts."
        epilog = """
Examples:
  %(prog)s diag --file "C:/path/to/sharedassets0.assets"
  %(prog)s --gamepath "C:/path/to/game" --parse
  %(prog)s --gamepath "C:/path/to/game" --preview-export
  %(prog)s --gamepath "C:/path/to/game" --mulmaru
  %(prog)s --gamepath "C:/path/to/game" --nanumgothic --sdfonly
  %(prog)s --gamepath "C:/path/to/game" --font "D:/Fonts/MyFont.ttf"
  %(prog)s --gamepath "C:/path/to/game" --list font_map.json
        """
        gamepath_help = "Game root path (e.g. C:/path/to/game)"
        parse_help = "Export font info to JSON"
        mulmaru_help = "Replace all fonts with Mulmaru"
        nanum_help = "Replace all fonts with NanumGothic"
        font_help = "Bulk replace all fonts with this font name/TTF/OTF"
        sdf_help = "Replace SDF fonts only"
        ttf_help = "Replace TTF fonts only"
        list_help = "Replace fonts using a JSON file"
        target_file_help = (
            "Limit replacement targets to specific file name(s) (repeatable)"
        )
        exclude_ext_help = (
            "Additional scan-excluded extensions (comma-separated, e.g. \"resS,.resource\")"
        )
        charset_help = "Charset file or literal characters for TTF/OTF-to-SDF/raster atlas generation (default: CharList_3911.txt)"
        game_mat_help = "Use the original in-game Material style instead of compatible replacement-Material style values (required atlas values are always synchronized)"
        force_raster_help = "Generate a raster atlas and retarget Material.m_Shader to a reachable TMP Bitmap shader"
        unsafe_full_color_help = "Testing only: store raster atlases as white-RGB RGBA32 and allow TMP Sprite/Bitmap Custom Atlas shader fallbacks"
        unsafe_gui_text_help = "Unsafe testing only: allow GUI/Text Shader fallback without TMP UI masking or depth support"
        freeze_dynamic_help = "Explicitly freeze Dynamic/DynamicOS TMP FontAssets to a baked Static atlas and clear the source Font PPtr"
        no_font_priority_help = "Disable replacement-font priority and original fallback preservation; use legacy replacement"
        game_line_metrics_help = "Use original in-game line metrics for SDF replacement (default: adjusted replacement font metrics)"
        outline_ratio_help = (
            "SDF outline multiplier (default: 1.0, applied to classic/SRP outline thickness and softness)"
        )
        original_compress_help = "Prefer original compression mode on save (default; disable with --no-original-compress)"
        temp_dir_help = "Root path for temporary save files (fast SSD/NVMe recommended)"
        output_only_help = "Keep originals untouched and write modified files only to this folder (preserve relative paths)"
        preview_help = "Export preview PNGs (Atlas + glyph crops) for all SDF fonts into preview folder (unswizzled when used with --ps5-swizzle)"
        scan_jobs_help = "Number of parallel scan workers (default: 1, used for parse/bulk scan paths, alias: --max-workers)"
        scan_stall_help = (
            "Worker inactivity threshold in seconds based on CPU/I/O/progress "
            "(default: 300, 0 disables; not a total per-file runtime limit)"
        )
        split_save_force_help = "Skip one-shot and force one-by-one SDF split save for large multi-SDF replacements"
        oneshot_save_force_help = "Force one-shot save even for large multi-SDF targets (disable split-save fallback)"
        ps5_swizzle_help = "Enable PS5 swizzle detect/transform mode (mask_x=0x385F0, mask_y=0x07A0F, rotate=90 compensation)"
        verbose_help = "Keep concise console logs and save detailed DEBUG logs (file/font/path/version) to verbose.txt"

    parser = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    parser.add_argument("--gamepath", type=str, help=gamepath_help)
    parser.add_argument("--parse", action="store_true", help=parse_help)
    parser.add_argument("--mulmaru", action="store_true", help=mulmaru_help)
    parser.add_argument("--nanumgothic", action="store_true", help=nanum_help)
    parser.add_argument("--font", type=str, metavar="FONT", help=font_help)
    parser.add_argument("--sdfonly", action="store_true", help=sdf_help)
    parser.add_argument("--ttfonly", action="store_true", help=ttf_help)
    parser.add_argument("--list", type=str, metavar="JSON_FILE", help=list_help)
    parser.add_argument(
        "--target-file", action="append", metavar="FILE_NAME", help=target_file_help
    )
    parser.add_argument(
        "--exclude-ext", action="append", metavar="EXTS", help=exclude_ext_help
    )
    parser.add_argument("--charset", type=str, metavar="PATH_OR_TEXT", help=charset_help)
    parser.add_argument("--use-game-material", action="store_true", help=game_mat_help)
    parser.add_argument("--force-raster", action="store_true", help=force_raster_help)
    parser.add_argument(
        "--allow-unsafe-full-color-shader-fallback",
        action="store_true",
        help=unsafe_full_color_help,
    )
    parser.add_argument(
        "--allow-unsafe-gui-text-fallback",
        action="store_true",
        help=unsafe_gui_text_help,
    )
    parser.add_argument(
        "--freeze-dynamic", action="store_true", help=freeze_dynamic_help
    )
    parser.add_argument("--no-font-priority", action="store_true", help=no_font_priority_help)
    parser.add_argument("--use-game-mat", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--use-game-line-metrics", action="store_true", help=game_line_metrics_help
    )
    parser.add_argument(
        "--outline-ratio",
        type=float,
        default=1.0,
        metavar="RATIO",
        help=outline_ratio_help,
    )
    parser.add_argument(
        "--use-game-line-matrics", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--original-compress",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=original_compress_help,
    )
    parser.add_argument("--temp-dir", type=str, metavar="PATH", help=temp_dir_help)
    parser.add_argument(
        "--output-only", type=str, metavar="PATH", help=output_only_help
    )
    parser.add_argument("--preview-export", action="store_true", help=preview_help)
    parser.add_argument("--preview", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--scan-jobs",
        "--max-workers",
        dest="scan_jobs",
        type=int,
        default=1,
        metavar="N",
        help=scan_jobs_help,
    )
    parser.add_argument(
        "--scan-stall-seconds",
        type=float,
        default=DEFAULT_STALL_SECONDS,
        metavar="SECONDS",
        help=scan_stall_help,
    )
    parser.add_argument(
        "--split-save-force", action="store_true", help=split_save_force_help
    )
    parser.add_argument(
        "--oneshot-save-force", action="store_true", help=oneshot_save_force_help
    )
    parser.add_argument("--ps5-swizzle", action="store_true", help=ps5_swizzle_help)
    parser.add_argument("--verbose", action="store_true", help=verbose_help)
    parser.add_argument(
        "--_validate-bundle", type=str, metavar="BUNDLE_PATH", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--_validate-inner-name",
        action="append",
        metavar="INNER_NAME",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_validate-object-manifest",
        type=str,
        metavar="JSON_PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-file-worker",
        type=str,
        metavar="ASSET_FILE_PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-worker-server",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-worker-lang",
        choices=("ko", "en"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-file-worker-output",
        type=str,
        metavar="OUTPUT_JSON_PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-ttf-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_scan-sdf-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args()
    if isinstance(args.gamepath, str):
        args.gamepath = strip_wrapping_quotes_repeated(args.gamepath)
    if isinstance(args.list, str):
        args.list = strip_wrapping_quotes_repeated(args.list)
    if isinstance(args.charset, str):
        args.charset = strip_wrapping_quotes_repeated(args.charset)
    if isinstance(args.output_only, str):
        args.output_only = strip_wrapping_quotes_repeated(args.output_only)
    if isinstance(args.font, str):
        args.font = strip_wrapping_quotes_repeated(args.font)
    if isinstance(getattr(args, "exclude_ext", None), list):
        args.exclude_ext = [
            strip_wrapping_quotes_repeated(str(item))
            for item in args.exclude_ext
            if str(item).strip()
        ]

    verbose_path: str | None = None
    if args.verbose:
        verbose_path = os.path.join(get_script_dir(), VERBOSE_LOG_FILENAME)
    _configure_logging(
        console_level=logging.INFO,
        verbose_log_path=verbose_path,
    )
    py_bits = struct.calcsize("P") * 8
    _log_console(f"Python {sys.version} ({py_bits}-bit)")

    if verbose_path:
        if is_ko:
            _log_info(f"[verbose] 상세 로그를 '{verbose_path}'에 저장합니다.")
        else:
            _log_info(f"[verbose] Writing detailed logs to '{verbose_path}'.")
    _log_debug(
        f"[runtime] cwd={os.getcwd()} script_dir={get_script_dir()} args={vars(args)}"
    )

    # KR: 이전 옵션(--use-game-mat) 호환을 위해 새 옵션에 병합합니다.
    # EN: Merge the legacy option (--use-game-mat) into the new option for backward compatibility.
    args.use_game_material = bool(
        getattr(args, "use_game_material", False)
        or getattr(args, "use_game_mat", False)
    )
    # KR: 오타/레거시 옵션(--use-game-line-matrics)도 동일 동작으로 병합합니다.
    # EN: Also merge the typo/legacy option (--use-game-line-matrics) with the same behavior.
    args.use_game_line_metrics = bool(
        getattr(args, "use_game_line_metrics", False)
        or getattr(args, "use_game_line_matrics", False)
    )
    # KR: 레거시 옵션(--preview)도 새 옵션(--preview-export)으로 병합합니다.
    # EN: Also merge the legacy option (--preview) into the new option (--preview-export).
    args.preview_export = bool(
        getattr(args, "preview_export", False) or getattr(args, "preview", False)
    )
    explicit_primary_modes = _selected_primary_modes(args)
    if len(explicit_primary_modes) > 1:
        joined = ", ".join(explicit_primary_modes)
        if is_ko:
            exit_with_error(
                f"작업 모드 인자는 하나만 사용할 수 있습니다: {joined}",
                lang=lang,
            )
        else:
            exit_with_error(
                f"Only one primary mode may be selected: {joined}",
                lang=lang,
            )
    selected_files = parse_target_files_arg(getattr(args, "target_file", None))
    if args.target_file and not selected_files:
        if is_ko:
            exit_with_error("--target-file 값이 비어 있습니다.", lang=lang)
        else:
            exit_with_error("--target-file values are empty.", lang=lang)
    excluded_exts = parse_exclude_exts_arg(getattr(args, "exclude_ext", None))
    if args.exclude_ext and not excluded_exts:
        if is_ko:
            exit_with_error("--exclude-ext 값이 비어 있습니다.", lang=lang)
        else:
            exit_with_error("--exclude-ext values are empty.", lang=lang)
    if args.charset:
        charset_resolved = resolve_charset_source(args.charset, get_script_dir())
        if is_ko:
            _log_info(f"SDF 생성 글자셋: {charset_resolved}")
        else:
            _log_info(f"SDF generation charset: {charset_resolved}")

    if args.split_save_force and args.oneshot_save_force:
        if is_ko:
            exit_with_error(
                "--split-save-force와 --oneshot-save-force를 동시에 사용할 수 없습니다.",
                lang=lang,
            )
        else:
            exit_with_error(
                "Cannot use --split-save-force and --oneshot-save-force at the same time.",
                lang=lang,
            )

    # KR: 기본은 split-save 폴백을 활성화합니다.
    # EN: By default, enable split-save fallback.
    args.split_save = not args.oneshot_save_force
    if args.scan_jobs < 1:
        if is_ko:
            exit_with_error("--scan-jobs는 1 이상의 정수여야 합니다.", lang=lang)
        else:
            exit_with_error(
                "--scan-jobs must be an integer greater than or equal to 1.", lang=lang
            )
    if args.scan_stall_seconds < 0:
        if is_ko:
            exit_with_error(
                "--scan-stall-seconds는 0 이상의 숫자여야 합니다.",
                lang=lang,
            )
        else:
            exit_with_error(
                "--scan-stall-seconds must be greater than or equal to 0.",
                lang=lang,
            )
    if not math.isfinite(args.outline_ratio) or args.outline_ratio <= 0:
        if is_ko:
            exit_with_error(
                "--outline-ratio는 0보다 큰 실수여야 합니다.",
                lang=lang,
            )
        else:
            exit_with_error(
                "--outline-ratio must be a float greater than 0.",
                lang=lang,
            )
    interactive_mode_requested = len(explicit_primary_modes) == 0
    scan_jobs_explicit = any(
        arg == "--scan-jobs"
        or arg == "--max-workers"
        or arg.startswith("--scan-jobs=")
        or arg.startswith("--max-workers=")
        for arg in sys.argv[1:]
    )

    if args._scan_worker_server:
        if not args.gamepath:
            _log_console("[scan_worker] --gamepath is required.")
            raise SystemExit(2)
        worker_lang = cast(
            Language,
            args._scan_worker_lang if args._scan_worker_lang else lang,
        )
        raise SystemExit(
            run_persistent_scan_worker(
                args.gamepath,
                lang=worker_lang,
                detect_ps5_swizzle=args.ps5_swizzle,
                scan_ttf=not args._scan_sdf_only,
                scan_sdf=not args._scan_ttf_only,
            )
        )

    if args._scan_file_worker:
        if not args.gamepath:
            if is_ko:
                _log_console("[scan_worker] 오류: --gamepath가 필요합니다.")
            else:
                _log_console("[scan_worker] Error: --gamepath is required.")
            raise SystemExit(2)
        if not args._scan_file_worker_output:
            if is_ko:
                _log_console(
                    "[scan_worker] 오류: --_scan-file-worker-output 경로가 필요합니다."
                )
            else:
                _log_console(
                    "[scan_worker] Error: --_scan-file-worker-output path is required."
                )
            raise SystemExit(2)
        raise SystemExit(
            run_scan_file_worker(
                args.gamepath,
                args._scan_file_worker,
                args._scan_file_worker_output,
                lang=lang,
                detect_ps5_swizzle=args.ps5_swizzle,
                scan_ttf=not args._scan_sdf_only,
                scan_sdf=not args._scan_ttf_only,
            )
        )

    if args.temp_dir:
        args.temp_dir = os.path.abspath(str(args.temp_dir))
        try:
            os.makedirs(args.temp_dir, exist_ok=True)
        except Exception as e:
            if is_ko:
                exit_with_error(
                    f"임시 폴더를 만들 수 없습니다: {args.temp_dir} ({e})", lang=lang
                )
            else:
                exit_with_error(
                    f"Failed to create temp directory: {args.temp_dir} ({e})", lang=lang
                )
        if is_ko:
            _log_console(f"임시 저장 경로: {args.temp_dir}")
        else:
            _log_console(f"Temp save path: {args.temp_dir}")
        register_temp_dir_for_cleanup(
            os.path.join(args.temp_dir, "unity_font_replacer_temp")
        )

    output_only_root: str | None = (
        os.path.abspath(str(args.output_only)) if args.output_only else None
    )
    preview_root: str | None = None

    if args.use_game_line_metrics:
        if is_ko:
            _log_console("줄 간격 메트릭 모드: 게임 원본 줄 간격 메트릭을 사용합니다.")
        else:
            _log_console("Line metrics mode: using original in-game line metrics.")
    else:
        if is_ko:
            _log_console(
                "줄 간격 메트릭 모드: 교체 폰트 메트릭 보정을 기본 적용합니다."
            )
        else:
            _log_console(
                "Line metrics mode: using adjusted replacement font metrics by default."
            )

    if args.use_game_material:
        if is_ko:
            _log_console(
                "Material 모드: 게임 원본 스타일값을 유지하고 atlas 필수값만 동기화합니다."
            )
        else:
            _log_console(
                "Material mode: keeping in-game style values and synchronizing required atlas values."
            )
    else:
        if is_ko:
            _log_console(
                "Material 모드: 교체 Material의 호환 스타일값을 적용하고 atlas 필수값을 동기화합니다."
            )
        else:
            _log_console(
                "Material mode: applying compatible replacement-Material style values and synchronizing required atlas values."
            )
    if args.ps5_swizzle:
        if is_ko:
            _log_console(
                "PS5 swizzle 모드: 대상 Atlas swizzle을 자동 판별해 교체 Atlas를 변환합니다 "
                f"(마스크는 텍스처 크기에 따라 자동 계산, rotate={PS5_SWIZZLE_ROTATE})."
            )
        else:
            _log_console(
                "PS5 swizzle mode: auto-detecting target atlas swizzle state and transforming replacement atlas "
                f"(masks computed per texture size, rotate={PS5_SWIZZLE_ROTATE})."
            )
    else:
        if is_ko:
            _log_console("PS5 swizzle 모드: 비활성화")
        else:
            _log_console("PS5 swizzle mode: disabled")
    if args.outline_ratio != 1.0:
        if is_ko:
            _log_console(
                f"외곽선 비율 모드: classic/SRP outline 두께·softness에 x{args.outline_ratio:.3f} 배율을 적용합니다."
            )
        else:
            _log_console(
                f"Outline ratio mode: applying x{args.outline_ratio:.3f} to classic/SRP outline thickness and softness."
            )

    if args._validate_bundle:
        raise SystemExit(
            run_validation_worker(
                args._validate_bundle,
                lang=lang,
                inner_names=args._validate_inner_name,
                object_manifest_path=args._validate_object_manifest,
            )
        )

    input_path = strip_wrapping_quotes_repeated(args.gamepath) if args.gamepath else ""
    _log_debug(f"[runtime] requested_gamepath={input_path!r}")
    if not input_path:
        while True:
            if is_ko:
                entered_path = input("게임 경로를 입력하세요: ").strip()
            else:
                entered_path = input("Enter game path: ").strip()
            input_path = strip_wrapping_quotes_repeated(entered_path)
            if not input_path:
                if is_ko:
                    _log_console("게임 경로가 필요합니다. 다시 입력해주세요.")
                else:
                    _log_console("Game path is required. Please try again.")
                continue
            if not os.path.isdir(input_path):
                if is_ko:
                    _log_console(
                        f"'{input_path}'는 유효한 디렉토리가 아닙니다. 다시 입력해주세요."
                    )
                else:
                    _log_console(
                        f"'{input_path}' is not a valid directory. Please try again."
                    )
                continue
            try:
                game_path, data_path = resolve_game_path(input_path, lang=lang)
            except FileNotFoundError as e:
                if is_ko:
                    _log_console(f"{e}\n다시 입력해주세요.")
                else:
                    _log_console(f"{e}\nPlease try again.")
                continue
            break
    else:
        if not os.path.isdir(input_path):
            if is_ko:
                exit_with_error(
                    f"'{input_path}'는 유효한 디렉토리가 아닙니다.", lang=lang
                )
            else:
                exit_with_error(f"'{input_path}' is not a valid directory.", lang=lang)
        try:
            game_path, data_path = resolve_game_path(input_path, lang=lang)
        except FileNotFoundError as e:
            exit_with_error(str(e), lang=lang)

    replacements: dict[str, JsonDict] | None = None
    mode: str | None = None
    interactive_session = False
    if args.parse:
        mode = "parse"
    elif args.mulmaru:
        mode = "mulmaru"
    elif args.nanumgothic:
        mode = "nanumgothic"
    elif args.font:
        mode = "font"
    elif args.list:
        mode = "list"
    elif args.preview_export:
        mode = "preview_export"
    else:
        interactive_session = True
        if is_ko:
            while True:
                _log_console("작업을 선택하세요:")
                _log_console("  1. 폰트 정보 추출 (JSON 파일 생성)")
                _log_console("  2. JSON 파일로 폰트 교체")
                _log_console("  3. Mulmaru(물마루체)로 일괄 교체")
                _log_console("  4. NanumGothic(나눔고딕)으로 일괄 교체")
                _log_console("  5. Preview export (Atlas/Glyph crop 추출)")
                _log_console()
                choice = input("선택 (1-5): ").strip()
                if choice in {"1", "2", "3", "4", "5"}:
                    break
                _log_console("잘못된 선택입니다. 다시 입력해주세요.")
        else:
            while True:
                _log_console("Select a task:")
                _log_console("  1. Export font info (create JSON)")
                _log_console("  2. Replace fonts using JSON")
                _log_console("  3. Bulk replace with Mulmaru")
                _log_console("  4. Bulk replace with NanumGothic")
                _log_console("  5. Preview export (Atlas/Glyph crops)")
                _log_console()
                choice = input("Choose (1-5): ").strip()
                if choice in {"1", "2", "3", "4", "5"}:
                    break
                _log_console("Invalid selection. Please try again.")

        if choice == "1":
            mode = "parse"
        elif choice == "2":
            mode = "list"
            while True:
                if is_ko:
                    entered = input("JSON 파일 경로를 입력하세요: ").strip()
                else:
                    entered = input("Enter JSON file path: ").strip()
                entered = strip_wrapping_quotes_repeated(entered)
                if not entered:
                    if is_ko:
                        _log_console("JSON 파일 경로가 필요합니다. 다시 입력해주세요.")
                    else:
                        _log_console("JSON file path is required. Please try again.")
                    continue
                if os.path.exists(entered):
                    args.list = entered
                    break
                if is_ko:
                    _log_console(f"파일을 찾을 수 없습니다: '{entered}'")
                else:
                    _log_console(f"File not found: '{entered}'")
        elif choice == "3":
            mode = "mulmaru"
        elif choice == "4":
            mode = "nanumgothic"
        elif choice == "5":
            mode = "preview_export"

    args.preview_export = mode == "preview_export"

    if output_only_root and mode == "preview_export":
        if is_ko:
            exit_with_error(
                "--output-only는 --preview-export와 함께 사용할 수 없습니다.",
                lang=lang,
            )
        else:
            exit_with_error(
                "--output-only cannot be used with --preview-export.",
                lang=lang,
            )

    if output_only_root:
        try:
            os.makedirs(output_only_root, exist_ok=True)
        except Exception as e:
            if is_ko:
                exit_with_error(
                    f"출력 폴더를 만들 수 없습니다: {output_only_root} ({e})",
                    lang=lang,
                )
            else:
                exit_with_error(
                    f"Failed to create output folder: {output_only_root} ({e})",
                    lang=lang,
                )
        if is_ko:
            _log_console(
                f"출력 전용 모드: 수정 파일을 '{output_only_root}'에 저장합니다."
            )
        else:
            _log_console(
                f"Output-only mode: writing modified files to '{output_only_root}'."
            )

    if mode == "preview_export":
        preview_root = os.path.join(get_script_dir(), "preview")
        try:
            os.makedirs(preview_root, exist_ok=True)
        except Exception as e:
            if is_ko:
                exit_with_error(
                    f"preview 폴더를 만들 수 없습니다: {preview_root} ({e})",
                    lang=lang,
                )
            else:
                exit_with_error(
                    f"Failed to create preview folder: {preview_root} ({e})",
                    lang=lang,
                )
        if is_ko:
            _log_console(f"Preview 모드: '{preview_root}'에 미리보기를 저장합니다.")
        else:
            _log_console(f"Preview mode: saving previews to '{preview_root}'.")
        if args.ps5_swizzle:
            if is_ko:
                _log_console(
                    "  PS5 swizzle 활성화: preview를 unswizzle 기준으로 저장합니다."
                )
            else:
                _log_console(
                    "  PS5 swizzle enabled: saving previews in unswizzled view."
                )

    if interactive_mode_requested and not scan_jobs_explicit and _mode_uses_scan_jobs(mode):
        while True:
            if is_ko:
                entered_workers = input(
                    f"스캔 워커 수를 입력하세요 (기본 {args.scan_jobs}): "
                ).strip()
            else:
                entered_workers = input(
                    f"Enter scan worker count (default {args.scan_jobs}): "
                ).strip()
            if not entered_workers:
                break
            try:
                parsed_workers = int(entered_workers)
            except (TypeError, ValueError):
                if is_ko:
                    _log_console("숫자를 입력해주세요. (1 이상의 정수)")
                else:
                    _log_console("Please enter a number. (integer >= 1)")
                continue
            if parsed_workers < 1:
                if is_ko:
                    _log_console("스캔 워커 수는 1 이상이어야 합니다.")
                else:
                    _log_console("Scan worker count must be >= 1.")
                continue
            args.scan_jobs = parsed_workers
            break

    compile_method = get_compile_method(data_path)
    detected_unity_version = get_unity_version(game_path, lang=lang)
    generator_cache_root = args.temp_dir
    if args.temp_dir is None:
        args.temp_dir = register_temp_dir_for_cleanup(
            tempfile.mkdtemp(prefix="unity_font_replacer_")
        )
        if is_ko:
            _log_console(f"외부 임시 저장 경로: {args.temp_dir}")
        else:
            _log_console(f"External temporary save path: {args.temp_dir}")

    replace_ttf = not args.sdfonly
    replace_sdf = not args.ttfonly
    material_scale_by_padding = not args.use_game_material
    font_mode_builtin = (
        mode == "font"
        and normalize_font_name(str(getattr(args, "font", ""))).strip().lower()
        in {"mulmaru", "nanumgothic"}
    )
    prefer_builtin_padding_variants = mode in {"mulmaru", "nanumgothic"} or font_mode_builtin
    if args.sdfonly and args.ttfonly:
        if is_ko:
            exit_with_error(
                "--sdfonly와 --ttfonly를 동시에 사용할 수 없습니다.", lang=lang
            )
        else:
            exit_with_error(
                "Cannot use --sdfonly and --ttfonly at the same time.", lang=lang
            )

    if is_ko:
        _log_console(f"게임 경로: {game_path}")
        _log_console(f"데이터 경로: {data_path}")
        _log_console(f"컴파일 방식: {compile_method}")
        _log_console(f"스캔 워커 수: {args.scan_jobs}")
        _log_console(
            f"스캔 무활동 정지 판정: {args.scan_stall_seconds:g}초 "
            "(0=비활성화, 총 처리시간 제한 아님)"
        )
    else:
        _log_console(f"Game path: {game_path}")
        _log_console(f"Data path: {data_path}")
        _log_console(f"Compile method: {compile_method}")
        _log_console(f"Scan workers: {args.scan_jobs}")
        _log_console(
            f"Scan inactivity stall threshold: {args.scan_stall_seconds:g}s "
            "(0=disabled, not a total runtime limit)"
        )
    _log_debug(
        f"[runtime] input_path={input_path} game_path={game_path} data_path={data_path} "
        f"compile_method={compile_method} scan_jobs={args.scan_jobs} "
        f"scan_stall_seconds={args.scan_stall_seconds} "
        f"ps5_swizzle={args.ps5_swizzle} preview_export={args.preview_export}"
    )
    _log_debug(f"[runtime] unity_version={detected_unity_version}")

    if selected_files:
        target_text = ", ".join(sorted(selected_files))
        if is_ko:
            _log_console(f"--target-file 적용: {target_text}")
        else:
            _log_console(f"Applied --target-file: {target_text}")
        _log_debug(f"[runtime] target_files={target_text}")
    if excluded_exts:
        excluded_text = ", ".join(sorted(excluded_exts))
        if is_ko:
            _log_console(f"--exclude-ext 적용: {excluded_text}")
        else:
            _log_console(f"Applied --exclude-ext: {excluded_text}")
        _log_debug(f"[runtime] exclude_exts={excluded_text}")

    _log_debug(
        f"[runtime] mode={mode} interactive={interactive_session} "
        f"replace_ttf={replace_ttf} replace_sdf={replace_sdf}"
    )

    if replace_sdf and compile_method == "Il2cpp":
        binary_path = os.path.join(game_path, "GameAssembly.dll")
        metadata_path = os.path.join(
            data_path, "il2cpp_data", "Metadata", "global-metadata.dat"
        )
        if not os.path.exists(binary_path) or not os.path.exists(metadata_path):
            if is_ko:
                exit_with_error(
                    "Il2cpp 게임은 'GameAssembly.dll'과 'global-metadata.dat' 파일이 필요합니다.\n올바른 Unity 게임 폴더인지 확인해주세요.",
                    lang=lang,
                )
            else:
                exit_with_error(
                    "IL2CPP games require 'GameAssembly.dll' and 'global-metadata.dat'.\nPlease check that this is a valid Unity game folder.",
                    lang=lang,
                )
        if is_ko:
            _log_console(
                "IL2CPP DummyDll을 외부 캐시에서 로드합니다 (게임 폴더는 변경하지 않음)."
            )
        else:
            _log_console(
                "Loading IL2CPP DummyDll files from an external cache without "
                "modifying the game folder."
            )

    if mode == "parse":
        parse_fonts(
            game_path,
            lang=lang,
            target_files=selected_files if selected_files else None,
            exclude_exts=excluded_exts if excluded_exts else None,
            scan_jobs=args.scan_jobs,
            scan_stall_seconds=args.scan_stall_seconds,
            ps5_swizzle=args.ps5_swizzle,
        )
        _pause_before_exit(lang=lang, interactive_session=interactive_session)
        return

    if mode == "preview_export":
        if is_ko:
            _log_console(
                "Preview export 모드: 모든 SDF 폰트 Atlas/Glyph crop 미리보기를 추출합니다..."
            )
        else:
            _log_console(
                "Preview export mode: exporting Atlas/Glyph crop previews for all SDF fonts..."
            )
        replacements = create_preview_export_targets(
            game_path,
            target_files=selected_files if selected_files else None,
            exclude_exts=excluded_exts if excluded_exts else None,
            scan_jobs=args.scan_jobs,
            scan_stall_seconds=args.scan_stall_seconds,
            lang=lang,
            ps5_swizzle=args.ps5_swizzle,
        )
        if not replacements:
            if is_ko:
                _log_console("Preview 대상 SDF 폰트를 찾지 못했습니다.")
            else:
                _log_console("No SDF fonts found for preview export.")
            _pause_before_exit(lang=lang, interactive_session=interactive_session)
            return
        if is_ko:
            _log_console(f"Preview 대상 SDF 폰트: {len(replacements)}개")
        else:
            _log_console(f"Preview target SDF fonts: {len(replacements)}")
    elif mode == "mulmaru":
        if is_ko:
            _log_console("Mulmaru 폰트로 일괄 교체합니다...")
        else:
            _log_console("Bulk replacing with Mulmaru...")
        replacements = create_batch_replacements(
            game_path,
            "Mulmaru",
            replace_ttf,
            replace_sdf,
            target_files=selected_files if selected_files else None,
            exclude_exts=excluded_exts if excluded_exts else None,
            scan_jobs=args.scan_jobs,
            scan_stall_seconds=args.scan_stall_seconds,
            lang=lang,
            ps5_swizzle=args.ps5_swizzle,
        )
        ttf_count = sum(1 for v in replacements.values() if v["Type"] == "TTF")
        sdf_count = sum(1 for v in replacements.values() if v["Type"] == "SDF")
        if is_ko:
            _log_console(f"발견된 폰트: TTF {ttf_count}개, SDF {sdf_count}개")
        else:
            _log_console(f"Found fonts: TTF {ttf_count}, SDF {sdf_count}")
    elif mode == "nanumgothic":
        if is_ko:
            _log_console("NanumGothic 폰트로 일괄 교체합니다...")
        else:
            _log_console("Bulk replacing with NanumGothic...")
        replacements = create_batch_replacements(
            game_path,
            "NanumGothic",
            replace_ttf,
            replace_sdf,
            target_files=selected_files if selected_files else None,
            exclude_exts=excluded_exts if excluded_exts else None,
            scan_jobs=args.scan_jobs,
            scan_stall_seconds=args.scan_stall_seconds,
            lang=lang,
            ps5_swizzle=args.ps5_swizzle,
        )
        ttf_count = sum(1 for v in replacements.values() if v["Type"] == "TTF")
        sdf_count = sum(1 for v in replacements.values() if v["Type"] == "SDF")
        if is_ko:
            _log_console(f"발견된 폰트: TTF {ttf_count}개, SDF {sdf_count}개")
        else:
            _log_console(f"Found fonts: TTF {ttf_count}, SDF {sdf_count}")
    elif mode == "font":
        if is_ko:
            _log_console(f"{args.font} 폰트로 일괄 교체합니다...")
        else:
            _log_console(f"Bulk replacing with {args.font}...")
        replacements = create_batch_replacements(
            game_path,
            str(args.font),
            replace_ttf,
            replace_sdf,
            target_files=selected_files if selected_files else None,
            exclude_exts=excluded_exts if excluded_exts else None,
            scan_jobs=args.scan_jobs,
            scan_stall_seconds=args.scan_stall_seconds,
            lang=lang,
            ps5_swizzle=args.ps5_swizzle,
        )
        ttf_count = sum(1 for v in replacements.values() if v["Type"] == "TTF")
        sdf_count = sum(1 for v in replacements.values() if v["Type"] == "SDF")
        if is_ko:
            _log_console(f"발견된 폰트: TTF {ttf_count}개, SDF {sdf_count}개")
        else:
            _log_console(f"Found fonts: TTF {ttf_count}, SDF {sdf_count}")
    elif mode == "list":
        if isinstance(args.list, str):
            args.list = strip_wrapping_quotes_repeated(args.list)

        if interactive_session:
            while not args.list or not os.path.exists(args.list):
                if args.list:
                    if is_ko:
                        _log_console(f"'{args.list}' 파일을 찾을 수 없습니다.")
                    else:
                        _log_console(f"File not found: '{args.list}'")
                if is_ko:
                    entered = input("JSON 파일 경로를 다시 입력하세요: ").strip()
                else:
                    entered = input("Re-enter JSON file path: ").strip()
                args.list = strip_wrapping_quotes_repeated(entered)

        if not args.list or not os.path.exists(args.list):
            if is_ko:
                exit_with_error(f"'{args.list}' 파일을 찾을 수 없습니다.", lang=lang)
            else:
                exit_with_error(f"File not found: '{args.list}'", lang=lang)

        if is_ko:
            _log_console(f"'{args.list}' 파일을 읽어서 교체합니다...")
        else:
            _log_console(f"Replacing using '{args.list}'...")
        try:
            replacements = load_replacement_mapping_file(args.list)
        except ValueError:
            if is_ko:
                exit_with_error("JSON 루트는 객체(dict)여야 합니다.", lang=lang)
            else:
                exit_with_error("JSON root must be an object (dict).", lang=lang)

    if replacements is None:
        if is_ko:
            exit_with_error("교체 정보가 생성되지 않았습니다.", lang=lang)
        else:
            exit_with_error("Replacement mapping was not generated.", lang=lang)

    if selected_files:
        replacements = {
            key: value
            for key, value in replacements.items()
            if isinstance(value, dict)
            and os.path.basename(str(value.get("File", ""))) in selected_files
        }

        if not replacements:
            target_text = ", ".join(sorted(selected_files))
            if is_ko:
                exit_with_error(
                    f"--target-file 조건에 맞는 교체 대상이 없습니다: {target_text}",
                    lang=lang,
                )
            else:
                exit_with_error(
                    f"No replacement targets matched --target-file: {target_text}",
                    lang=lang,
                )

    if mode != "preview_export":
        _ensure_custom_unitypy_streaming_save(lang=lang)

    unity_version = detected_unity_version
    generator = (
        _create_generator(
            unity_version,
            game_path,
            data_path,
            compile_method,
            lang=lang,
            cache_root=generator_cache_root,
        )
        if replace_sdf or replace_ttf
        else None
    )
    replacement_lookup, files_to_process = build_replacement_lookup(replacements)
    _log_debug(
        f"[runtime] replacement_entries={len(replacements)} "
        f"lookup_entries={len(replacement_lookup)} files_to_process={len(files_to_process)}"
    )
    preview_files_to_process: set[str] = set()
    if args.preview_export:
        preview_files_to_process = {
            os.path.basename(str(value.get("File", "")))
            for value in replacements.values()
            if isinstance(value, dict) and str(value.get("Type", "")) == "SDF"
        }
        preview_files_to_process.discard("")
    process_files = set(files_to_process) | preview_files_to_process
    _log_debug(
        f"[runtime] process_files={len(process_files)} "
        f"preview_only_files={len(preview_files_to_process)}"
    )
    all_assets_files = find_assets_files(
        game_path,
        lang=lang,
        exclude_exts=excluded_exts if excluded_exts else None,
    )
    asset_file_index = _build_asset_file_index(all_assets_files, data_path)
    asset_path_by_key = cast(dict[str, str], asset_file_index.get("path_by_key", {}))
    basename_to_keys = cast(
        dict[str, list[str]],
        asset_file_index.get("basename_to_keys", {}),
    )
    duplicate_asset_names: dict[str, list[str]] = {
        basename: [asset_path_by_key[key] for key in keys if key in asset_path_by_key]
        for basename, keys in basename_to_keys.items()
        if len(keys) > 1
    }
    if duplicate_asset_names:
        for duplicate_name, duplicate_paths in sorted(duplicate_asset_names.items()):
            _log_warning(
                f"[runtime] duplicate_asset_basename={duplicate_name} "
                f"count={len(duplicate_paths)} paths={duplicate_paths}"
            )
    asset_file_queue: list[str] = [
        asset_key
        for asset_key, asset_path in asset_path_by_key.items()
        if os.path.basename(asset_path) in process_files
    ]
    matched_process_files = {
        os.path.basename(asset_path_by_key[key])
        for key in asset_file_queue
        if key in asset_path_by_key
    }
    missing_process_files = sorted(process_files - matched_process_files)
    if missing_process_files:
        raise FileNotFoundError(
            "Replacement target asset file(s) were not found or are not safely writable: "
            + ", ".join(missing_process_files)
        )
    _log_debug(
        f"[runtime] matched_asset_files={len(asset_file_queue)} all_candidates={len(all_assets_files)}"
    )
    if mode != "preview_export" and any(
        len(key) == 4 and key[0] in {"SDF", "TTF"} for key in replacement_lookup
    ):
        if is_ko:
            _log_console("TMP Atlas 소유권과 TTF 연결을 읽기 전용으로 사전 검사합니다...")
        else:
            _log_console("Preflighting TMP atlas ownership and TTF dependencies (read-only)...")
        _preflight_shared_atlas_owners(
            all_assets_files,
            replacement_lookup,
            generator,
            asset_file_index,
            font_priority=not args.no_font_priority,
            freeze_dynamic=args.freeze_dynamic,
        )
        if is_ko:
            _log_console("공유 TMP Atlas 소유권 검사 완료")
        else:
            _log_console("Shared TMP atlas ownership preflight completed")
    deferred_transaction = (
        _DeferredPatchTransaction(
            os.path.join(
                args.temp_dir or game_path,
                ".unity_font_replacer_rollback",
            )
        )
        if mode != "preview_export"
        else None
    )
    _ACTIVE_DEFERRED_TRANSACTION.set(deferred_transaction)
    if output_only_root and mode != "preview_export":
        prepare_output_only_dependencies(
            data_path,
            output_only_root,
            lang=lang,
            transaction=deferred_transaction,
        )

    deferred_texture_plans: dict[str, dict[str, Any]] = {}
    deferred_material_plans: dict[str, dict[str, Any]] = {}
    deferred_material_atlas_plans: dict[str, dict[str, Any]] = {}
    collected_material_atlas_plans: dict[str, JsonDict] = {}
    patched_material_identities: set[str] = set()
    pending_external_patch_files: set[str] = set()
    pending_queue_keys: set[str] = set(asset_file_queue)
    prepared_output_targets: set[str] = set()
    terminal_failures: list[str] = []
    modified_count = 0
    modified_asset_keys: set[str] = set()
    processed_direct_replacement_keys: set[str] = set()
    queue_index = 0
    while queue_index < len(asset_file_queue):
        asset_file_key = asset_file_queue[queue_index]
        queue_index += 1
        pending_queue_keys.discard(asset_file_key)
        assets_file = asset_path_by_key.get(asset_file_key)
        if not assets_file:
            _log_warning(f"[runtime] queued file not found: {asset_file_key}")
            continue
        fn = os.path.basename(assets_file)
        working_assets_file = assets_file
        if output_only_root and mode != "preview_export":
            working_assets_file = resolve_output_only_path(
                assets_file, data_path, output_only_root
            )
            working_dir = os.path.dirname(working_assets_file)
            if working_dir and not os.path.exists(working_dir):
                os.makedirs(working_dir, exist_ok=True)
            working_assets_key = (
                _normalize_asset_file_key(working_assets_file) or working_assets_file
            )
            if working_assets_key not in prepared_output_targets:
                if deferred_transaction is not None:
                    deferred_transaction.backup(
                        working_assets_file, allow_missing=True
                    )
                shutil.copy2(assets_file, working_assets_file)
                prepared_output_targets.add(working_assets_key)
                if is_ko:
                    rel_out = os.path.relpath(working_assets_file, output_only_root)
                    _log_console(f"  출력 대상 준비: {rel_out}")
                else:
                    rel_out = os.path.relpath(working_assets_file, output_only_root)
                    _log_console(f"  Prepared output target: {rel_out}")
        if (
            fn in process_files
            or asset_file_key in deferred_texture_plans
            or asset_file_key in deferred_material_plans
            or asset_file_key in deferred_material_atlas_plans
        ):
            if is_ko:
                _log_console(f"\n처리 중: {fn}")
            else:
                _log_console(f"\nProcessing: {fn}")
            # KR: 기본은 split-save 폴백을 사용하고, --oneshot-save-force일 때만 비활성화합니다.
            # EN: By default, use split-save fallback; only disable when --oneshot-save-force is set.
            file_replacements = (
                {}
                if asset_file_key in processed_direct_replacement_keys
                else {
                    key: value
                    for key, value in replacements.items()
                    if isinstance(value, dict)
                    and value.get("File") == fn
                    and value.get("Replace_to")
                }
            )
            file_ttf_replacements = {
                key: value
                for key, value in file_replacements.items()
                if value.get("Type") == "TTF"
            }
            file_sdf_replacements = {
                key: value
                for key, value in file_replacements.items()
                if value.get("Type") == "SDF"
            }
            _log_replacement_plan_details(fn, file_replacements)

            file_modified = False
            use_split_sdf_save = (
                args.split_save and replace_sdf and len(file_sdf_replacements) > 1
            )

            if use_split_sdf_save:
                if is_ko:
                    _log_console(
                        f"  SDF 대상 {len(file_sdf_replacements)}건: one-shot 실패 시 적응형 분할 저장으로 폴백합니다..."
                    )
                else:
                    _log_console(
                        f"  {len(file_sdf_replacements)} SDF targets: will fall back to adaptive split save if one-shot fails..."
                    )

                # KR: 먼저 한 번에 저장을 시도하고, 실패 시에만 적응형 분할 저장으로 폴백합니다.
                # EN: First attempt a one-shot save; fall back to adaptive split save only on failure.
                file_lookup, _ = build_replacement_lookup(file_replacements)
                one_shot_ok = False
                one_shot_outcome: JsonDict = {}
                if args.split_save_force:
                    if is_ko:
                        _log_console(
                            "  --split-save-force 활성화: one-shot을 건너뛰고 SDF 1개씩 강제 분할 저장을 시작합니다..."
                        )
                    else:
                        _log_console(
                            "  --split-save-force enabled: skipping one-shot and forcing one-by-one SDF split save..."
                        )
                else:
                    try:
                        one_shot_ok = replace_fonts_in_file(
                            unity_version,
                            game_path,
                            working_assets_file,
                            file_replacements,
                            replace_ttf=replace_ttf,
                            replace_sdf=replace_sdf,
                            use_game_mat=args.use_game_material,
                            force_raster=args.force_raster,
                            allow_unsafe_full_color_shader_fallback=args.allow_unsafe_full_color_shader_fallback,
                            allow_unsafe_gui_text_fallback=args.allow_unsafe_gui_text_fallback,
                            font_priority=not args.no_font_priority,
                            freeze_dynamic=args.freeze_dynamic,
                            use_game_line_metrics=args.use_game_line_metrics,
                            material_scale_by_padding=material_scale_by_padding,
                            outline_ratio=args.outline_ratio,
                            prefer_original_compress=args.original_compress,
                            temp_root_dir=args.temp_dir,
                            generator=generator,
                            replacement_lookup=file_lookup,
                            ps5_swizzle=args.ps5_swizzle,
                            preview_export=args.preview_export,
                            preview_root=preview_root,
                            prefer_builtin_padding_variants=prefer_builtin_padding_variants,
                            charset_source=args.charset,
                            asset_file_index=asset_file_index,
                            deferred_texture_plans=deferred_texture_plans,
                            deferred_material_plans=deferred_material_plans,
                            deferred_material_atlas_plans=deferred_material_atlas_plans,
                            collected_material_atlas_plans=collected_material_atlas_plans,
                            patched_material_identities=patched_material_identities,
                            pending_external_patch_files=pending_external_patch_files,
                            logical_file_key=asset_file_key,
                            deferred_transaction=deferred_transaction,
                            operation_outcome=one_shot_outcome,
                            lang=lang,
                        )
                    except MemoryError as e:
                        if is_ko:
                            _log_console(f"  one-shot 저장 실패 [MemoryError]: {e!r}")
                            _log_console("  적응형 분할 저장으로 폴백합니다...")
                        else:
                            _log_console(f"  One-shot save failed [MemoryError]: {e!r}")
                            _log_console("  Falling back to adaptive split save...")
                    except Exception as e:
                        if is_ko:
                            _log_console(
                                f"  one-shot 저장 실패 [{type(e).__name__}]: {e!r}"
                            )
                            _log_console("  적응형 분할 저장으로 폴백합니다...")
                        else:
                            _log_console(
                                f"  One-shot save failed [{type(e).__name__}]: {e!r}"
                            )
                            _log_console("  Falling back to adaptive split save...")

                if one_shot_ok:
                    file_modified = True
                elif deferred_transaction is not None and deferred_transaction.has_failures:
                    pass
                else:
                    auto_split_profile: JsonDict | None = None
                    suggested_sdf_batch_size = 0
                    split_stopped = False
                    if replace_ttf and file_ttf_replacements:
                        file_ttf_lookup, _ = build_replacement_lookup(
                            file_ttf_replacements
                        )
                        ttf_outcome: JsonDict = {}
                        try:
                            ttf_ok = replace_fonts_in_file(
                                unity_version,
                                game_path,
                                working_assets_file,
                                file_ttf_replacements,
                                replace_ttf=True,
                                replace_sdf=False,
                                use_game_mat=args.use_game_material,
                                force_raster=args.force_raster,
                                allow_unsafe_full_color_shader_fallback=args.allow_unsafe_full_color_shader_fallback,
                                allow_unsafe_gui_text_fallback=args.allow_unsafe_gui_text_fallback,
                                font_priority=not args.no_font_priority,
                                freeze_dynamic=args.freeze_dynamic,
                                use_game_line_metrics=args.use_game_line_metrics,
                                material_scale_by_padding=material_scale_by_padding,
                                outline_ratio=args.outline_ratio,
                                prefer_original_compress=args.original_compress,
                                temp_root_dir=args.temp_dir,
                                generator=generator,
                                replacement_lookup=file_ttf_lookup,
                                ps5_swizzle=args.ps5_swizzle,
                                preview_export=args.preview_export,
                                preview_root=preview_root,
                                prefer_builtin_padding_variants=prefer_builtin_padding_variants,
                                charset_source=args.charset,
                                asset_file_index=asset_file_index,
                                deferred_texture_plans=deferred_texture_plans,
                                deferred_material_plans=deferred_material_plans,
                                deferred_material_atlas_plans=deferred_material_atlas_plans,
                                collected_material_atlas_plans=collected_material_atlas_plans,
                                patched_material_identities=patched_material_identities,
                                pending_external_patch_files=pending_external_patch_files,
                                logical_file_key=asset_file_key,
                                deferred_transaction=deferred_transaction,
                                operation_outcome=ttf_outcome,
                                lang=lang,
                            )
                            if ttf_ok:
                                file_modified = True
                            elif not bool(ttf_outcome.get("already_satisfied")):
                                split_stopped = True
                                failure = f"{fn}: terminal TTF split save failure"
                                terminal_failures.append(failure)
                                if deferred_transaction is not None:
                                    deferred_transaction.fail(failure)
                        except Exception as e:
                            if is_ko:
                                _log_console(
                                    f"  TTF 분할 저장 실패 [{type(e).__name__}]: {e!r}"
                                )
                            else:
                                _log_console(
                                    f"  TTF split save failed [{type(e).__name__}]: {e!r}"
                                )
                            split_stopped = True
                            failure = (
                                f"{fn}: terminal TTF split exception: "
                                f"{type(e).__name__}: {e}"
                            )
                            terminal_failures.append(failure)
                            if deferred_transaction is not None:
                                deferred_transaction.fail(failure)
                        if (
                            deferred_transaction is not None
                            and deferred_transaction.has_failures
                        ):
                            split_stopped = True

                    if replace_sdf and not split_stopped:
                        if not args.split_save_force:
                            auto_split_profile = _estimate_sdf_texture_batch_profile(
                                file_sdf_replacements,
                                force_raster=args.force_raster,
                            )
                            suggested_sdf_batch_size = int(
                                auto_split_profile.get("suggested_batch_size", 0) or 0
                            )
                            estimated_texture_bytes = int(
                                auto_split_profile.get("estimated_total_bytes", 0)
                                or 0
                            )
                            estimated_texture_targets = int(
                                auto_split_profile.get("estimated_target_count", 0)
                                or 0
                            )
                            if estimated_texture_bytes > 0:
                                _log_debug(
                                    f"[split_save_estimate] file={fn} targets={estimated_texture_targets} "
                                    f"estimated_total={estimated_texture_bytes} "
                                    f"suggested_batch_size={suggested_sdf_batch_size}"
                                )
                                if suggested_sdf_batch_size > 0:
                                    if is_ko:
                                        _log_console(
                                            "  one-shot 실패 후 적응형 분할 저장 초기 배치를 "
                                            f"{suggested_sdf_batch_size}로 시작합니다 "
                                            f"(예상 texture payload: {_format_byte_size(estimated_texture_bytes)})."
                                        )
                                    else:
                                        _log_console(
                                            "  One-shot failed; starting adaptive split save with "
                                            f"initial batch {suggested_sdf_batch_size} "
                                            f"(estimated texture payload: {_format_byte_size(estimated_texture_bytes)})."
                                        )
                        sdf_items = list(file_sdf_replacements.items())
                        sdf_total = len(sdf_items)
                        if sdf_total > 0:
                            if args.split_save_force:
                                batch_size = 1
                            elif suggested_sdf_batch_size > 0:
                                batch_size = min(
                                    sdf_total,
                                    max(1, suggested_sdf_batch_size),
                                )
                            else:
                                batch_size = min(sdf_total, max(1, sdf_total // 2))

                            idx = 0
                            while idx < sdf_total:
                                current_batch = min(batch_size, sdf_total - idx)
                                batch_dict = dict(sdf_items[idx : idx + current_batch])
                                batch_lookup, _ = build_replacement_lookup(batch_dict)
                                batch_outcome: JsonDict = {}

                                try:
                                    ok = replace_fonts_in_file(
                                        unity_version,
                                        game_path,
                                        working_assets_file,
                                        batch_dict,
                                        replace_ttf=False,
                                        replace_sdf=True,
                                        use_game_mat=args.use_game_material,
                                        force_raster=args.force_raster,
                                        allow_unsafe_full_color_shader_fallback=args.allow_unsafe_full_color_shader_fallback,
                                        allow_unsafe_gui_text_fallback=args.allow_unsafe_gui_text_fallback,
                                        font_priority=not args.no_font_priority,
                                        freeze_dynamic=args.freeze_dynamic,
                                        use_game_line_metrics=args.use_game_line_metrics,
                                        material_scale_by_padding=material_scale_by_padding,
                                        outline_ratio=args.outline_ratio,
                                        prefer_original_compress=args.original_compress,
                                        temp_root_dir=args.temp_dir,
                                        generator=generator,
                                        replacement_lookup=batch_lookup,
                                        ps5_swizzle=args.ps5_swizzle,
                                        preview_export=args.preview_export,
                                        preview_root=preview_root,
                                        prefer_builtin_padding_variants=prefer_builtin_padding_variants,
                                        charset_source=args.charset,
                                        asset_file_index=asset_file_index,
                                        deferred_texture_plans=deferred_texture_plans,
                                        deferred_material_plans=deferred_material_plans,
                                        deferred_material_atlas_plans=deferred_material_atlas_plans,
                                        collected_material_atlas_plans=collected_material_atlas_plans,
                                        patched_material_identities=patched_material_identities,
                                        pending_external_patch_files=pending_external_patch_files,
                                        logical_file_key=asset_file_key,
                                        deferred_transaction=deferred_transaction,
                                        operation_outcome=batch_outcome,
                                        lang=lang,
                                    )
                                except Exception as e:
                                    ok = False
                                    if is_ko:
                                        _log_console(
                                            f"  SDF 배치 저장 실패 [{type(e).__name__}]: {e!r}"
                                        )
                                    else:
                                        _log_console(
                                            f"  SDF batch save failed [{type(e).__name__}]: {e!r}"
                                        )

                                if not ok and bool(
                                    batch_outcome.get("already_satisfied")
                                ):
                                    ok = True

                                if ok:
                                    if not bool(
                                        batch_outcome.get("already_satisfied")
                                    ):
                                        file_modified = True
                                    idx += current_batch
                                    gc.collect()
                                    if idx < sdf_total:
                                        if args.split_save_force:
                                            if is_ko:
                                                _log_console(
                                                    f"  SDF 배치 진행: {idx}/{sdf_total} (다음 배치: 1, 강제)"
                                                )
                                            else:
                                                _log_console(
                                                    f"  SDF batch progress: {idx}/{sdf_total} (next batch: 1, forced)"
                                                )
                                        else:
                                            # KR: 성공하면 배치를 키워 쓰기 횟수를 줄입니다.
                                            # EN: On success, increase batch size to reduce the number of writes.
                                            batch_size = min(
                                                sdf_total - idx,
                                                max(
                                                    current_batch + 1, current_batch * 2
                                                ),
                                            )
                                            if is_ko:
                                                _log_console(
                                                    f"  SDF 배치 진행: {idx}/{sdf_total} (다음 배치: {batch_size})"
                                                )
                                            else:
                                                _log_console(
                                                    f"  SDF batch progress: {idx}/{sdf_total} (next batch: {batch_size})"
                                                )
                                else:
                                    if (
                                        deferred_transaction is not None
                                        and deferred_transaction.has_failures
                                    ):
                                        split_stopped = True
                                        break
                                    if is_ko:
                                        _log_console(
                                            "  SDF 배치 저장 실패: 내부 저장 단계가 False를 반환했습니다. 위 오류 로그를 확인하세요."
                                        )
                                    else:
                                        _log_console(
                                            "  SDF batch save failed: internal save stage returned False. Check previous error logs."
                                        )
                                    if current_batch <= 1:
                                        split_stopped = True
                                        failure = (
                                            f"{fn}: terminal SDF split save failure"
                                        )
                                        terminal_failures.append(failure)
                                        if deferred_transaction is not None:
                                            deferred_transaction.fail(failure)
                                        if is_ko:
                                            _log_console(
                                                "  SDF 분할 저장 중단: 배치 1개에서도 저장 실패"
                                            )
                                        else:
                                            _log_console(
                                                "  Stopping SDF split save: failed even with batch size 1"
                                            )
                                        break

                                    batch_size = max(1, current_batch // 2)
                                    gc.collect()
                                    if is_ko:
                                        _log_console(
                                            f"  SDF 배치 크기를 {batch_size}로 줄여 재시도합니다..."
                                        )
                                    else:
                                        _log_console(
                                            f"  Reducing SDF batch size to {batch_size} and retrying..."
                                        )
            else:
                if (
                    replace_sdf
                    and len(file_sdf_replacements) > 1
                    and not args.split_save
                ):
                    if is_ko:
                        _log_console(
                            "  참고: --oneshot-save-force로 split-save 폴백이 비활성화되어 메모리 피크가 증가할 수 있습니다."
                        )
                    else:
                        _log_console(
                            "  Note: --oneshot-save-force disables split-save fallback and may increase memory peak."
                        )
                direct_outcome: JsonDict = {}
                direct_replacements = (
                    replacements if mode == "preview_export" else file_replacements
                )
                direct_lookup, _ = build_replacement_lookup(direct_replacements)
                try:
                    direct_ok = replace_fonts_in_file(
                        unity_version,
                        game_path,
                        working_assets_file,
                        direct_replacements,
                        replace_ttf,
                        replace_sdf,
                        use_game_mat=args.use_game_material,
                        force_raster=args.force_raster,
                        allow_unsafe_full_color_shader_fallback=args.allow_unsafe_full_color_shader_fallback,
                        allow_unsafe_gui_text_fallback=args.allow_unsafe_gui_text_fallback,
                        font_priority=not args.no_font_priority,
                        freeze_dynamic=args.freeze_dynamic,
                        use_game_line_metrics=args.use_game_line_metrics,
                        material_scale_by_padding=material_scale_by_padding,
                        outline_ratio=args.outline_ratio,
                        prefer_original_compress=args.original_compress,
                        temp_root_dir=args.temp_dir,
                        generator=generator,
                        replacement_lookup=direct_lookup,
                        ps5_swizzle=args.ps5_swizzle,
                        preview_export=args.preview_export,
                        preview_root=preview_root,
                        prefer_builtin_padding_variants=prefer_builtin_padding_variants,
                        charset_source=args.charset,
                        asset_file_index=asset_file_index,
                        deferred_texture_plans=deferred_texture_plans,
                        deferred_material_plans=deferred_material_plans,
                        deferred_material_atlas_plans=deferred_material_atlas_plans,
                        collected_material_atlas_plans=collected_material_atlas_plans,
                        patched_material_identities=patched_material_identities,
                        pending_external_patch_files=pending_external_patch_files,
                        logical_file_key=asset_file_key,
                        deferred_transaction=deferred_transaction,
                        operation_outcome=direct_outcome,
                        lang=lang,
                    )
                    if direct_ok:
                        file_modified = True
                    elif (
                        (
                            int(direct_outcome.get("requested_targets", 0) or 0)
                            > 0
                            and not bool(direct_outcome.get("already_satisfied"))
                        )
                        or (
                            bool(direct_outcome.get("modified"))
                            and not bool(direct_outcome.get("save_success"))
                        )
                    ):
                        failure = f"{fn}: requested font save failed"
                        terminal_failures.append(failure)
                        if deferred_transaction is not None:
                            deferred_transaction.fail(failure)
                except Exception as e:
                    if is_ko:
                        _log_console(f"  파일 처리 실패 [{type(e).__name__}]: {e!r}")
                    else:
                        _log_console(
                            f"  File processing failed [{type(e).__name__}]: {e!r}"
                        )
                    failure = (
                        f"{fn}: file processing exception: "
                        f"{type(e).__name__}: {e}"
                    )
                    terminal_failures.append(failure)
                    if deferred_transaction is not None:
                        deferred_transaction.fail(failure)

            if file_replacements and not terminal_failures and not (
                deferred_transaction is not None
                and deferred_transaction.has_failures
            ):
                processed_direct_replacement_keys.add(asset_file_key)

            if file_modified:
                if asset_file_key not in modified_asset_keys:
                    modified_asset_keys.add(asset_file_key)
                    modified_count += 1

            if (
                deferred_transaction is not None
                and deferred_transaction.has_failures
            ):
                break

        if pending_external_patch_files:
            queued_from_external = sorted(pending_external_patch_files)
            pending_external_patch_files.clear()
            for pending_key in queued_from_external:
                pending_path = asset_path_by_key.get(pending_key)
                if not pending_path:
                    _log_warning(
                        f"[runtime] deferred target file not found: {pending_key}"
                    )
                    continue
                if pending_key in pending_queue_keys:
                    continue
                asset_file_queue.append(pending_key)
                pending_queue_keys.add(pending_key)
                _log_debug(
                    f"[runtime] queued_deferred_patch_file={pending_path} "
                    f"queue_size={len(asset_file_queue)}"
                )

    reconciliation_buckets = _build_material_atlas_reconciliation_buckets(
        asset_path_by_key.keys(),
        collected_material_atlas_plans,
    )
    if (
        mode != "preview_export"
        and reconciliation_buckets
        and not (
            deferred_transaction is not None
            and deferred_transaction.has_failures
        )
    ):
        if is_ko:
            _log_console("\n외부 아틀라스 머티리얼 프리셋 재검사 중...")
        else:
            _log_console("\nReconciling external-atlas Material presets...")
        for asset_file_key in list(reconciliation_buckets):
            assets_file = asset_path_by_key.get(asset_file_key)
            if not assets_file:
                continue
            working_assets_file = assets_file
            created_output_copy = False
            if output_only_root:
                working_assets_file = resolve_output_only_path(
                    assets_file,
                    data_path,
                    output_only_root,
                )
                if not os.path.exists(working_assets_file):
                    output_parent = os.path.dirname(working_assets_file)
                    if output_parent:
                        os.makedirs(output_parent, exist_ok=True)
                    if deferred_transaction is not None:
                        deferred_transaction.backup(
                            working_assets_file,
                            allow_missing=True,
                        )
                    shutil.copy2(assets_file, working_assets_file)
                    created_output_copy = True
            reconciliation_outcome: JsonDict = {}
            try:
                replace_fonts_in_file(
                    unity_version,
                    game_path,
                    working_assets_file,
                    {},
                    replace_ttf=False,
                    replace_sdf=False,
                    use_game_mat=args.use_game_material,
                    force_raster=args.force_raster,
                    allow_unsafe_full_color_shader_fallback=args.allow_unsafe_full_color_shader_fallback,
                    allow_unsafe_gui_text_fallback=args.allow_unsafe_gui_text_fallback,
                    font_priority=not args.no_font_priority,
                    freeze_dynamic=args.freeze_dynamic,
                    use_game_line_metrics=args.use_game_line_metrics,
                    material_scale_by_padding=material_scale_by_padding,
                    outline_ratio=args.outline_ratio,
                    prefer_original_compress=args.original_compress,
                    temp_root_dir=args.temp_dir,
                    generator=generator,
                    replacement_lookup={},
                    ps5_swizzle=args.ps5_swizzle,
                    prefer_builtin_padding_variants=prefer_builtin_padding_variants,
                    charset_source=args.charset,
                    asset_file_index=asset_file_index,
                    deferred_material_atlas_plans=reconciliation_buckets,
                    patched_material_identities=patched_material_identities,
                    logical_file_key=asset_file_key,
                    deferred_transaction=deferred_transaction,
                    operation_outcome=reconciliation_outcome,
                    lang=lang,
                )
                if bool(reconciliation_outcome.get("modified")) and not bool(
                    reconciliation_outcome.get("save_success")
                ):
                    failure = (
                        f"{os.path.basename(assets_file)}: "
                        "material reconciliation save failed"
                    )
                    terminal_failures.append(failure)
                    if deferred_transaction is not None:
                        deferred_transaction.fail(failure)
                elif bool(reconciliation_outcome.get("modified")):
                    if asset_file_key not in modified_asset_keys:
                        modified_asset_keys.add(asset_file_key)
                        modified_count += 1
                elif created_output_copy:
                    try:
                        os.remove(working_assets_file)
                    except FileNotFoundError:
                        pass
            except Exception as exc:
                failure = (
                    f"{os.path.basename(assets_file)}: material reconciliation "
                    f"exception: {type(exc).__name__}: {exc}"
                )
                terminal_failures.append(failure)
                if deferred_transaction is not None:
                    deferred_transaction.fail(failure)
            if (
                deferred_transaction is not None
                and deferred_transaction.has_failures
            ):
                break

    if (
        mode != "preview_export"
        and not terminal_failures
        and not (
            deferred_transaction is not None
            and deferred_transaction.has_failures
        )
    ):
        try:
            changed_catalogs = _update_addressables_catalogs_for_modified_bundles(
                data_path=data_path,
                output_only_root=output_only_root,
                modified_asset_keys=modified_asset_keys,
                asset_path_by_key=asset_path_by_key,
                transaction=deferred_transaction,
            )
            for catalog_path in changed_catalogs:
                catalog_key = _normalize_asset_file_key(catalog_path) or catalog_path
                if catalog_key not in modified_asset_keys:
                    modified_asset_keys.add(catalog_key)
                    modified_count += 1
            if changed_catalogs:
                if is_ko:
                    _log_console(
                        f"Addressables catalog CRC/크기 갱신: {len(changed_catalogs)}개"
                    )
                else:
                    _log_console(
                        "Updated Addressables catalog CRC/size records: "
                        f"{len(changed_catalogs)}"
                    )
        except Exception as exc:
            failure = (
                "Addressables catalog update failed: "
                f"{type(exc).__name__}: {exc}"
            )
            terminal_failures.append(failure)
            if deferred_transaction is not None:
                deferred_transaction.fail(failure)

    for remaining_bucket in reconciliation_buckets.values():
        _cleanup_deferred_patch_bucket(remaining_bucket)
    reconciliation_buckets.clear()
    _cleanup_deferred_patch_bucket(collected_material_atlas_plans)
    collected_material_atlas_plans.clear()

    pending_required_deferred = bool(
        deferred_texture_plans
        or deferred_material_plans
        or (
            deferred_transaction is not None
            and deferred_transaction.has_failures
        )
    )
    deferred_failure_message: str | None = None
    if deferred_transaction is not None:
        if pending_required_deferred:
            rollback_count = deferred_transaction.backup_count
            rollback_directory = deferred_transaction.backup_directory
            rollback_ok = deferred_transaction.rollback()
            modified_count = max(0, modified_count - rollback_count)
            message = (
                "요청한 폰트/TMP 패치가 완결되지 않아 관련 파일을 원래 상태로 되돌렸습니다."
                if is_ko
                else "A requested font/TMP patch was incomplete; related files were rolled back."
            )
            _log_console(f"\n오류: {message}" if is_ko else f"\nError: {message}")
            deferred_failure_message = message
            if not rollback_ok:
                deferred_failure_message = (
                    "외부 TMP 패치 롤백에 실패했습니다. "
                    f"로그와 rollback 백업을 확인하세요: {rollback_directory}"
                    if is_ko
                    else "Failed to roll back an external TMP patch. "
                    f"Check the log and rollback backups: {rollback_directory}"
                )
        else:
            deferred_transaction.commit()

    for deferred_map in (
        deferred_texture_plans,
        deferred_material_plans,
        deferred_material_atlas_plans,
    ):
        for remaining_bucket in deferred_map.values():
            _cleanup_deferred_patch_bucket(remaining_bucket)
        deferred_map.clear()

    if deferred_failure_message:
        raise DeferredPatchAtomicityError(deferred_failure_message)
    if terminal_failures:
        raise RuntimeError("; ".join(terminal_failures))

    if mode == "preview_export":
        if is_ko:
            _log_console(
                f"\n완료! preview export 처리 파일: {len(process_files)}개 (원본 수정 없음)"
            )
        else:
            _log_console(
                f"\nDone! Preview-export processed {len(process_files)} file(s) (no source modifications)."
            )
        _pause_before_exit(lang=lang, interactive_session=interactive_session)
    else:
        if is_ko:
            _log_console(f"\n완료! {modified_count}개의 파일이 수정되었습니다.")
        else:
            _log_console(f"\nDone! Modified {modified_count} file(s).")
        _pause_before_exit(lang=lang, interactive_session=interactive_session)


def main() -> None:
    """KR: 한국어 CLI 진입점입니다.
    EN: Korean CLI entry point.
    """
    main_cli(lang="ko")


def main_en() -> None:
    """KR: 영어 CLI 진입점입니다.
    EN: English CLI entry point.
    """
    main_cli(lang="en")


def run_main_ko() -> None:
    """KR: 한국어 실행 진입점을 예외 처리와 함께 실행합니다.
    EN: Runs the Korean entry point with exception handling.
    """
    try:
        main()
    except Exception as e:
        _log_exception(f"\n예상치 못한 오류가 발생했습니다: {e}")
        _pause_before_exit(lang="ko", interactive_session=False)
        sys.exit(1)
    finally:
        logging.shutdown()
        cleanup_registered_temp_dirs()


def run_main_en() -> None:
    """KR: 영어 실행 진입점을 예외 처리와 함께 실행합니다.
    EN: Runs the English entry point with exception handling.
    """
    try:
        main_en()
    except Exception as e:
        _log_exception(f"\nAn unexpected error occurred: {e}")
        _pause_before_exit(lang="en", interactive_session=False)
        sys.exit(1)
    finally:
        logging.shutdown()
        cleanup_registered_temp_dirs()


if __name__ == "__main__":
    try:
        run_main_ko()
    except Exception as e:
        _log_exception(f"\n예상치 못한 오류가 발생했습니다: {e}")
        _pause_before_exit(lang="ko", interactive_session=False)
        sys.exit(1)
