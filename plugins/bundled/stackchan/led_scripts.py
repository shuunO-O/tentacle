"""StackChan LED 关键帧脚本校验、规范化与编译（12 颗 WS2812C 灯珠）。"""

from __future__ import annotations

import re
from typing import Any

LED_COUNT = 12
LEFT_RANGE = range(0, 6)
RIGHT_RANGE = range(6, 12)

MAX_STEPS = 32
MIN_STEP_MS = 50
MAX_STEP_MS = 60_000
MAX_DESCRIPTION_CHARS = 120
SCRIPT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
RANGE_KEY_RE = re.compile(r"^(\d+)-(\d+)$")

BUILTIN_OFF_NAME = "off"
BUILTIN_OFF_SCRIPT: dict[str, Any] = {
    "name": BUILTIN_OFF_NAME,
    "description": "内置：关闭全部 12 颗 RGB 灯珠",
    "builtin": True,
    "brightness": 0,
    "loop": 1,
    "steps": [
        {
            "pixels": {"all": "#000000"},
            "transition": "step",
            "ms": 200,
        }
    ],
    "compiled_steps": [
        {
            "colors": ["#000000"] * LED_COUNT,
            "transition": "step",
            "ms": 200,
        }
    ],
}


def validate_script_name(raw_name: Any, *, allow_builtin: bool = False) -> str:
    if not isinstance(raw_name, str):
        raise ValueError("脚本名必须为字符串")
    name = raw_name.strip().lower()
    if not SCRIPT_NAME_RE.fullmatch(name):
        raise ValueError("脚本名须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 1~32")
    if not allow_builtin and name == BUILTIN_OFF_NAME:
        raise ValueError("off 为内置关灯脚本，不可覆盖或删除")
    return name


def normalize_hex_color(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"颜色值必须为 #RRGGBB 字符串: {raw!r}")
    color = raw.strip()
    if not color.startswith("#") and len(color) == 6:
        color = "#" + color
    if not HEX_COLOR_RE.fullmatch(color):
        raise ValueError(f"无效的十六进制颜色值: {raw!r}（需为 #RRGGBB）")
    return color.upper()


def _apply_pixel_key(colors: list[str], key: str, color: str) -> None:
    k = key.strip().lower()
    if k == "all":
        for idx in range(LED_COUNT):
            colors[idx] = color
        return
    if k == "left":
        for idx in LEFT_RANGE:
            colors[idx] = color
        return
    if k == "right":
        for idx in RIGHT_RANGE:
            colors[idx] = color
        return
    if k.isdigit():
        idx = int(k)
        if not (0 <= idx < LED_COUNT):
            raise ValueError(f"LED 索引越界: {idx}（有效范围 0~{LED_COUNT - 1}）")
        colors[idx] = color
        return
    m = RANGE_KEY_RE.fullmatch(k)
    if m:
        start, end = int(m.group(1)), int(m.group(2))
        if start > end or start < 0 or end >= LED_COUNT:
            raise ValueError(f"LED 索引范围无效: {key!r}（有效范围 0~{LED_COUNT - 1}）")
        for idx in range(start, end + 1):
            colors[idx] = color
        return
    raise ValueError(f"不支持的 pixels 选择器: {key!r}（支持 all/left/right/单索引/起止范围如 0-5）")


def compile_pixels(raw_pixels: Any, *, previous: list[str] | None = None) -> tuple[Any, list[str]]:
    """将用户输入像素定义校验并编译为固定 12 元素的 `#RRGGBB` 列表。"""
    base = list(previous) if previous is not None else ["#000000"] * LED_COUNT
    if isinstance(raw_pixels, str):
        color = normalize_hex_color(raw_pixels)
        return {"all": color}, [color] * LED_COUNT
    if isinstance(raw_pixels, list):
        if len(raw_pixels) != LED_COUNT:
            raise ValueError(f"pixels 数组长度必须为 {LED_COUNT}，实际为 {len(raw_pixels)}")
        compiled = [normalize_hex_color(c) for c in raw_pixels]
        return compiled, compiled
    if isinstance(raw_pixels, dict):
        if not raw_pixels:
            raise ValueError("pixels 对象不能为空")
        normalized_dict: dict[str, str] = {}
        # 优先按范围大小应用，确保单点覆盖全量/侧边设置
        ordered_items = sorted(
            raw_pixels.items(),
            key=lambda kv: (0 if str(kv[0]).strip().lower() == "all" else 1 if str(kv[0]).strip().lower() in {"left", "right"} else 2 if "-" in str(kv[0]) else 3),
        )
        for raw_key, raw_color in ordered_items:
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError("pixels 键名必须为非空字符串")
            color = normalize_hex_color(raw_color)
            _apply_pixel_key(base, raw_key, color)
            normalized_dict[raw_key.strip().lower()] = color
        return normalized_dict, base
    raise ValueError("pixels 必须为对象（如 {\"all\": \"#4FC3F7\"}）、12 元素颜色数组或 #RRGGBB 字符串")


def validate_and_compile_steps(raw_steps: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """校验关键帧序列并返回 `(标准化原定义, 固定 12 灯珠编译帧)`。"""
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps 必须为非空数组")
    if len(raw_steps) > MAX_STEPS:
        raise ValueError(f"steps 帧数不能超过 {MAX_STEPS}")

    normalized_steps: list[dict[str, Any]] = []
    compiled_steps: list[dict[str, Any]] = []
    prev_colors: list[str] | None = None

    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ValueError(f"第 {idx + 1} 帧必须为对象")
        if "pixels" not in step:
            raise ValueError(f"第 {idx + 1} 帧缺少 pixels 字段")
        raw_transition = str(step.get("transition", "fade")).strip().lower()
        if raw_transition not in {"step", "fade"}:
            raise ValueError(f"第 {idx + 1} 帧 transition 须为 step 或 fade")

        raw_ms = step.get("ms", 500)
        if isinstance(raw_ms, bool) or not isinstance(raw_ms, (int, float)):
            raise ValueError(f"第 {idx + 1} 帧 ms 必须为整数毫秒")
        ms = int(raw_ms)
        if not (MIN_STEP_MS <= ms <= MAX_STEP_MS):
            raise ValueError(f"第 {idx + 1} 帧 ms 须在 {MIN_STEP_MS}~{MAX_STEP_MS} 之间")

        norm_pixels, colors = compile_pixels(step["pixels"], previous=prev_colors)
        prev_colors = colors
        normalized_steps.append({
            "pixels": norm_pixels,
            "transition": raw_transition,
            "ms": ms,
        })
        compiled_steps.append({
            "colors": colors,
            "transition": raw_transition,
            "ms": ms,
        })

    return normalized_steps, compiled_steps


def validate_brightness(value: Any, *, default: int = 40) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("brightness 必须为 0~100 的整数")
    val = int(value)
    if not (0 <= val <= 100):
        raise ValueError("brightness 须在 0~100 之间")
    return val


def validate_loop(value: Any, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("loop 必须为非负整数（0 表示无限循环）")
    val = int(value)
    if not (0 <= val <= 1000):
        raise ValueError("loop 须在 0~1000 之间")
    return val


def validate_duration_ms(value: Any, *, default: int = 0, maximum: int = 600_000) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("duration_ms 必须为非负整数毫秒")
    val = int(value)
    if not (0 <= val <= maximum):
        raise ValueError(f"duration_ms 须在 0~{maximum} 之间")
    return val


def validate_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("description 必须为字符串")
    return value.strip()[:MAX_DESCRIPTION_CHARS]
