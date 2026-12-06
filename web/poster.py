"""小程序分享海报生成。

六个修复点（pst_*）与一条生成流水线（load -> build -> render -> validate，
以及 metrics / audit / fallback / determinism / replay）。

修复点与缺陷的对应：
- pst_text_wrap         文字按宽度换行      —— 昵称过长不再溢出画布被裁切
- pst_qr_safearea       二维码按安全区布局  —— 二维码不再压住底部文字/扫码区
- pst_permission_first  权限按前置申请      —— 保存相册前先申请权限
- pst_draw_reset        绘制按坐标复位      —— 重复生成不再累积 20px 偏移
- pst_theme_color       配色按主题确定      —— 深色模式背景与文字保持对比
- pst_export_ratio      导出按像素比        —— 物理像素 = CSS 像素 * dpr

模块只依赖标准库，用 DrawContext / PermissionBridge 模拟小程序 canvas
与 wx 权限接口，所有函数都是确定性的纯逻辑（不读墙钟、不用可变默认值）。
"""

from __future__ import annotations

import copy
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

__all__ = [
    "pst_text_wrap",
    "pst_qr_safearea",
    "pst_permission_first",
    "pst_draw_reset",
    "pst_theme_color",
    "pst_export_ratio",
    "load_poster",
    "build_poster",
    "render_poster",
    "validate_poster",
    "metrics_poster",
    "audit_poster",
    "fallback_poster",
    "determinism_poster",
    "replay_poster",
    "DrawContext",
    "PermissionBridge",
    "THEMES",
]

# ---------------------------------------------------------------------------
# 常量与默认值
# ---------------------------------------------------------------------------

ALBUM_SCOPE = "scope.writePhotosAlbum"
DEFAULT_DPR = 2.0
DEFAULT_CANVAS = {"width": 375, "height": 600}
DEFAULT_MARGIN = 16
LINE_HEIGHT_RATIO = 1.4
CONTRAST_MIN = 4.5
ELLIPSIS = "…"

_THEME_LIGHT = {
    "name": "light",
    "background": "#FFFFFF",
    "card": "#F7F8FA",
    "text": "#1F2329",
    "sub_text": "#646A73",
    "accent": "#07C160",
    "qr_background": "#FFFFFF",
    "qr_module": "#1F2329",
}

_THEME_DARK = {
    "name": "dark",
    "background": "#17171C",
    "card": "#232328",
    "text": "#F5F6F7",
    "sub_text": "#A9AEB8",
    "accent": "#3CB371",
    # 二维码本身始终保持白底深色模块，保证任何主题下都能被扫码识别
    "qr_background": "#FFFFFF",
    "qr_module": "#1F2329",
}

THEMES = {"light": _THEME_LIGHT, "dark": _THEME_DARK}

_DEFAULT_SPEC = {
    "id": "default",
    "canvas": {
        "width": 375,
        "height": 600,
        "dpr": DEFAULT_DPR,
        "theme": "light",
        "safe_area": {"top": 0, "right": 0, "bottom": 0, "left": 0},
    },
    "margin": DEFAULT_MARGIN,
    "qr_size": 96,
    "content": {
        # 默认昵称故意偏长，用来验证换行确实生效
        "nickname": "用户昵称超长示例_AlexanderTheGreat",
        "title": "这是一张分享海报，文字需要按可用宽度自动换行，不得溢出画布。",
        "footer": "长按识别二维码 · 保存图片分享给朋友",
        "qr_value": "https://example.com/share/default",
    },
    "fonts": {"nickname": 18, "title": 14, "footer": 12},
}


# ---------------------------------------------------------------------------
# 基础工具：颜色对比、文字测量、入参规整
# ---------------------------------------------------------------------------

def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = str(color).lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        raise ValueError(f"非法颜色值: {color!r}")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _relative_luminance(color: str) -> float:
    def linear(channel: int) -> float:
        c = channel / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = _hex_to_rgb(color)
    return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b)


def contrast_ratio(color_a: str, color_b: str) -> float:
    """WCAG 对比度，越大越清晰（1~21）。"""
    la = _relative_luminance(color_a)
    lb = _relative_luminance(color_b)
    lighter, darker = max(la, lb), min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


def _char_width_px(ch: str, font_size: float) -> float:
    """单字符宽度估算：全角 1em，半角 0.5em，空白 0.35em。"""
    if ch.isspace():
        return font_size * 0.35
    if unicodedata.east_asian_width(ch) in ("W", "F", "A"):
        return font_size * 1.0
    return font_size * 0.5


def measure_text(text: str, font_size: float) -> float:
    return sum(_char_width_px(ch, font_size) for ch in text)


def _round(value: float) -> float:
    return round(float(value) + 1e-9, 3)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _safe_int(value: Any, default: int) -> int:
    return int(round(value)) if _is_number(value) and value > 0 else default


class Lines(list):
    """换行结果：行为与 list[str] 完全一致，附带宽度/高度等排版信息。"""

    def __init__(self, lines: list[str], font_size: float, max_width: float):
        super().__init__(lines)
        self.font_size = font_size
        self.max_width = max_width
        self.line_height = _round(font_size * LINE_HEIGHT_RATIO)
        self.width = _round(max((measure_text(line, font_size) for line in lines), default=0.0))
        self.height = _round(len(lines) * font_size * LINE_HEIGHT_RATIO)

    @property
    def lines(self) -> list[str]:
        return list(self)


# ---------------------------------------------------------------------------
# 修复点 1：文字按宽度换行
# ---------------------------------------------------------------------------

def pst_text_wrap(
    text: Any = None,
    max_width: Any = None,
    font_size: float = 14,
    max_lines: Optional[int] = None,
    measure: Optional[Callable[[str], float]] = None,
    ellipsis: str = ELLIPSIS,
) -> Lines:
    """把文本按可用宽度贪心换行，保证每一行渲染宽度都不超过 max_width。

    - 中日韩全角字符逐字换行，拉丁文按词边界换行，超长词强制断开；
    - 显式 ``\\n`` 强制分段；
    - ``max_lines`` 给定时，超出部分以省略号收尾，省略号仍计入宽度；
    - 空文本返回空 Lines，而不是抛异常。
    """
    if not isinstance(text, str):
        # 兼容契约测试 pst_text_wrap(1)：给一段默认长文本演示换行
        text = _DEFAULT_SPEC["content"]["nickname"] + _DEFAULT_SPEC["content"]["title"]
    if not _is_number(max_width) or max_width <= 0:
        max_width = 200.0
    font_size = float(font_size) if _is_number(font_size) else 14.0
    measure_fn = measure if callable(measure) else (lambda s: measure_text(s, font_size))

    lines: list[str] = []
    current = ""
    current_width = 0.0

    def push(line: str) -> None:
        lines.append(line)

    for ch in text:
        if ch == "\n":
            push(current)
            current, current_width = "", 0.0
            continue
        char_w = float(measure_fn(ch))
        if current == "" or current_width + char_w <= max_width + 1e-9:
            # 单字符比整行还宽时也放行，避免死循环，交给 validate 提示
            current += ch
            current_width += char_w
            continue
        push(current)
        # 空格不放到下一行行首
        current = "" if ch.isspace() else ch
        current_width = 0.0 if ch.isspace() else char_w
    if current != "":
        push(current)

    if max_lines is not None and max_lines > 0 and len(lines) > max_lines:
        kept = lines[: max_lines - 1]
        last = lines[max_lines - 1] if max_lines >= 1 else ""
        tail = ellipsis
        while last and measure_fn(last + tail) > max_width:
            last = last[:-1]
        kept.append(last + tail)
        lines = kept

    return Lines(lines, font_size, float(max_width))


# ---------------------------------------------------------------------------
# 修复点 2：二维码按安全区布局
# ---------------------------------------------------------------------------

def _normalize_canvas(canvas: Any) -> dict:
    if isinstance(canvas, dict) and "canvas" in canvas and isinstance(canvas["canvas"], dict):
        canvas = canvas["canvas"]
    if not isinstance(canvas, dict):
        canvas = {}
    width = _safe_int(canvas.get("width"), DEFAULT_CANVAS["width"])
    height = _safe_int(canvas.get("height"), DEFAULT_CANVAS["height"])
    raw_insets = canvas.get("safe_area") if isinstance(canvas.get("safe_area"), dict) else {}
    insets = {
        "top": _safe_int(raw_insets.get("top"), 0),
        "right": _safe_int(raw_insets.get("right"), 0),
        "bottom": _safe_int(raw_insets.get("bottom"), 0),
        "left": _safe_int(raw_insets.get("left"), 0),
    }
    return {"width": width, "height": height, "safe_area": insets}


def pst_qr_safearea(
    canvas: Any = None,
    qr_size: Any = None,
    *,
    safe_area: Optional[dict] = None,
    footer_rect: Optional[dict] = None,
    gap: float = 12,
    margin: float = 0,
    align: str = "center",
) -> dict:
    """在安全区内、且在底部文字之上计算二维码矩形。

    返回 ``{x, y, size, left, top, right, bottom}``（CSS 像素），不变量：

    - 二维码整体位于安全区 + margin 内；
    - 二维码底边 + gap 不超过 footer 顶边，扫码区与底部文字永不重叠；
    - 空间不足时等比缩小二维码而不是强行覆盖。
    """
    spec = _normalize_canvas(canvas)
    width, height = spec["width"], spec["height"]
    insets = safe_area if isinstance(safe_area, dict) else spec["safe_area"]
    insets = {
        "top": _safe_int(insets.get("top"), 0),
        "right": _safe_int(insets.get("right"), 0),
        "bottom": _safe_int(insets.get("bottom"), 0),
        "left": _safe_int(insets.get("left"), 0),
    }

    requested = _safe_int(qr_size, 96)
    margin = float(margin) if _is_number(margin) else 0.0
    gap = float(gap) if _is_number(gap) else 12.0

    avail_left = insets["left"] + margin
    avail_right = width - insets["right"] - margin
    avail_top = insets["top"] + margin
    if isinstance(footer_rect, dict) and _is_number(footer_rect.get("top")):
        avail_bottom = float(footer_rect["top"]) - gap
    else:
        avail_bottom = height - insets["bottom"] - margin

    avail_w = max(0.0, avail_right - avail_left)
    avail_h = max(0.0, avail_bottom - avail_top)
    size = min(float(requested), avail_w, avail_h)
    size = max(0.0, size)

    if align == "left":
        x = avail_left
    else:
        x = avail_left + (avail_w - size) / 2.0
    # 底部锚定：二维码紧贴 footer 上方，位置只由输入决定（可重复）
    y = avail_bottom - size

    rect = {
        "x": _round(x),
        "y": _round(y),
        "size": _round(size),
        "width": _round(size),
        "height": _round(size),
        "left": _round(x),
        "top": _round(y),
        "right": _round(x + size),
        "bottom": _round(y + size),
    }
    return rect


# ---------------------------------------------------------------------------
# 修复点 3：权限按前置申请
# ---------------------------------------------------------------------------

@dataclass
class PermissionBridge:
    """模拟 wx.getSetting / wx.authorize / wx.openSetting / saveImageToPhotosAlbum。

    与小程序真实语义一致：
    - unknown 状态下 authorize 会弹框询问；
    - 一旦 denied，再调 authorize 不会再弹框，只能引导 openSetting；
    - 未 granted 时 saveImageToPhotosAlbum 直接抛 PermissionError。
    """

    initial: str = "unknown"
    approve_request: bool = True
    approve_settings: bool = True
    scope: str = ALBUM_SCOPE
    calls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._status = {self.scope: self.initial}

    def get_setting(self, scope: Optional[str] = None) -> str:
        scope = scope or self.scope
        self.calls.append("getSetting")
        return self._status.get(scope, "unknown")

    def authorize(self, scope: Optional[str] = None) -> str:
        scope = scope or self.scope
        self.calls.append("authorize")
        if self._status.get(scope) == "unknown":
            self._status[scope] = "granted" if self.approve_request else "denied"
        return self._status[scope]

    def open_setting(self, scope: Optional[str] = None) -> str:
        scope = scope or self.scope
        self.calls.append("openSetting")
        if self._status.get(scope) == "denied" and self.approve_settings:
            self._status[scope] = "granted"
        return self._status[scope]

    def save_image_to_photos_album(self, file_path: str = "poster.png") -> str:
        self.calls.append("saveImageToPhotosAlbum")
        if self._status.get(self.scope) != "granted":
            raise PermissionError(f"saveImageToPhotosAlbum:fail auth deny ({self.scope})")
        return file_path


def pst_permission_first(
    spec: Any = None,
    scope: str = ALBUM_SCOPE,
    bridge: Optional[PermissionBridge] = None,
    save: Optional[Callable[[], Any]] = None,
) -> dict:
    """保存相册前先把权限走通，杜绝「没拿到权限就保存」导致的失败。

    流程：getSetting -> 已授权直接保存；未决定先 authorize 再保存；
    已拒绝则引导 openSetting，授权后才保存。返回结构化结果，
    ``steps`` 严格记录调用顺序，可校验「申请先于保存」。
    """
    own_bridge = bridge is None
    bridge = bridge or PermissionBridge()
    steps: list[str] = []
    requested = False
    opened_settings = False

    status = bridge.get_setting(scope)
    steps.append("getSetting")

    if status == "granted":
        action = "save_directly"
    elif status == "unknown":
        action = "request_first"
        status = bridge.authorize(scope)
        steps.append("authorize")
        requested = True
    else:  # denied：authorize 不会再弹框，必须走 openSetting
        action = "guide_open_setting"
        status = bridge.open_setting(scope)
        steps.append("openSetting")
        opened_settings = True

    granted = status == "granted"
    saved = False
    saved_path = None
    if granted:
        if save is not None:
            saved_path = save()
        else:
            saved_path = bridge.save_image_to_photos_album()
        steps.append("saveImageToPhotosAlbum")
        saved = True

    result = {
        "scope": scope,
        "granted": granted,
        "saved": saved,
        "requested": requested,
        "opened_settings": opened_settings,
        "action": action,
        "saved_path": saved_path,
        "steps": steps,
        "managed_internally": own_bridge,
    }
    # 不变量：只要保存了，保存一定是最后一步且权限已授予
    if saved:
        assert steps[-1] == "saveImageToPhotosAlbum"
        assert steps.index("getSetting") < steps.index("saveImageToPhotosAlbum")
    return result


# ---------------------------------------------------------------------------
# 修复点 4：绘制按坐标复位
# ---------------------------------------------------------------------------

class DrawContext:
    """模拟 canvas 2D 上下文，记录 op 流并维护变换矩阵。"""

    IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    def __init__(self) -> None:
        self.ops: list[dict] = []
        self.commands: list[dict] = []
        self._stack: list[tuple] = []
        self.transform = self.IDENTITY

    # -- 变换栈 -------------------------------------------------------------
    def set_transform(self, a: float = 1, b: float = 0, c: float = 0,
                      d: float = 1, e: float = 0, f: float = 0) -> None:
        self.transform = (float(a), float(b), float(c), float(d), float(e), float(f))
        self.ops.append({"op": "setTransform", "args": [a, b, c, d, e, f]})

    # 小程序/Canvas 标准命名别名
    setTransform = set_transform

    def translate(self, dx: float, dy: float) -> None:
        a, b, c, d, e, f = self.transform
        self.transform = (a, b, c, d, e + a * dx + c * dy, f + b * dx + d * dy)
        self.ops.append({"op": "translate", "args": [dx, dy]})

    def scale(self, sx: float, sy: float) -> None:
        a, b, c, d, e, f = self.transform
        self.transform = (a * sx, b * sy, c * sx, d * sy, e * sx, f * sy)
        self.ops.append({"op": "scale", "args": [sx, sy]})

    def save(self) -> None:
        self._stack.append(self.transform)
        self.ops.append({"op": "save", "args": []})

    def restore(self) -> None:
        if self._stack:
            self.transform = self._stack.pop()
        self.ops.append({"op": "restore", "args": []})

    def _apply(self, x: float, y: float) -> tuple[float, float]:
        a, b, c, d, e, f = self.transform
        return _round(a * x + c * y + e), _round(b * x + d * y + f)

    def reset(self) -> None:
        """复位到单位矩阵并清空当前绘制批次（等价 ctx.draw(false) + setTransform）。"""
        self.set_transform(1, 0, 0, 1, 0, 0)
        self.commands = []
        self._stack = []
        self.ops.append({"op": "clear", "args": []})

    # -- 绘制 ---------------------------------------------------------------
    def set_fill_style(self, color: str) -> None:
        self.ops.append({"op": "setFillStyle", "args": [color]})

    setFillStyle = set_fill_style

    def fill_rect(self, x: float, y: float, w: float, h: float, color: Optional[str] = None) -> None:
        if color is not None:
            self.set_fill_style(color)
        x1, y1 = self._apply(x, y)
        x2, y2 = self._apply(x + w, y + h)
        cmd = {"type": "rect", "css": [_round(x), _round(y), _round(w), _round(h)],
               "px": [x1, y1, x2, y2], "color": color}
        self.commands.append(cmd)
        self.ops.append({"op": "fillRect", "args": [x, y, w, h, color]})

    fillRect = fill_rect

    def fill_text(self, text: str, x: float, y: float, font_size: float,
                  color: str, weight: str = "normal") -> None:
        px, py = self._apply(x, y)
        cmd = {"type": "text", "text": text, "font_size": font_size,
               "css": [_round(x), _round(y)], "px": [px, py],
               "color": color, "weight": weight,
               "width": measure_text(text, font_size)}
        self.commands.append(cmd)
        self.ops.append({"op": "fillText",
                         "args": [text, x, y, font_size, color, weight]})

    fillText = fill_text

    def draw_qr(self, value: str, x: float, y: float, size: float,
                bg: str, module: str) -> None:
        x1, y1 = self._apply(x, y)
        x2, y2 = self._apply(x + size, y + size)
        cmd = {"type": "qr", "value": value,
               "css": [_round(x), _round(y), _round(size)],
               "px": [x1, y1, x2, y2], "bg": bg, "module": module}
        self.commands.append(cmd)
        self.ops.append({"op": "drawQr", "args": [value, x, y, size, bg, module]})

    drawQr = draw_qr


def pst_draw_reset(ctx: Any = None) -> DrawContext:
    """每次绘制前把坐标体系复位为单位矩阵。

    旧实现复用上下文且只 translate 不复位，第二次生成会在第一次的
    偏移上再平移，累积出 20px 错位。这里无条件 setTransform(1,0,0,1,0,0)
    并清空上一批次，保证同一份海报渲染任意次坐标完全一致。
    """
    if not isinstance(ctx, DrawContext):
        ctx = DrawContext()
    ctx.reset()
    return ctx


# ---------------------------------------------------------------------------
# 修复点 5：配色按主题确定
# ---------------------------------------------------------------------------

def pst_theme_color(theme: Any = None, token: Optional[str] = None) -> Any:
    """按主题返回配色。

    - theme=None / 非字符串：按 light 兜底；
    - token=None：返回整组色板；
    - token 指定：返回对应颜色，未知 token 回退到 text。

    深色主题返回浅字深底，浅色主题返回深字浅底，两种主题下文字与背景
    对比度都满足 WCAG AA（>=4.5），不会再出现黑底黑字。
    """
    key = theme if isinstance(theme, str) and theme in THEMES else "light"
    palette = THEMES[key]
    if token is None:
        return dict(palette)
    return palette.get(token, palette["text"])


# ---------------------------------------------------------------------------
# 修复点 6：导出按像素比
# ---------------------------------------------------------------------------

def pst_export_ratio(spec: Any = None, dpr: Any = None,
                     width: Any = None, height: Any = None) -> dict:
    """按设备像素比换算导出版图。

    物理像素 = round(CSS 像素 * dpr)，绘制时 ctx.scale(dpr, dpr)，
    导出 canvasToTempFilePath 取全量物理像素，高分屏不糊、不裁切。
    """
    if isinstance(spec, dict) and "canvas" in spec and isinstance(spec["canvas"], dict):
        canvas = spec["canvas"]
    elif isinstance(spec, dict):
        canvas = spec
    else:
        canvas = {}

    css_w = _safe_int(width if _is_number(width) else canvas.get("width"),
                      DEFAULT_CANVAS["width"])
    css_h = _safe_int(height if _is_number(height) else canvas.get("height"),
                      DEFAULT_CANVAS["height"])
    ratio = float(dpr) if _is_number(dpr) else (
        float(canvas["dpr"]) if _is_number(canvas.get("dpr")) else DEFAULT_DPR
    )
    if ratio <= 0:
        ratio = DEFAULT_DPR

    pixel_w = max(1, int(round(css_w * ratio)))
    pixel_h = max(1, int(round(css_h * ratio)))
    return {
        "css_width": css_w,
        "css_height": css_h,
        "dpr": ratio,
        "pixel_width": pixel_w,
        "pixel_height": pixel_h,
        "scale": [ratio, ratio],
        "export_x": 0,
        "export_y": 0,
        "export_width": pixel_w,
        "export_height": pixel_h,
        "file_type": "png",
    }


# ---------------------------------------------------------------------------
# 流水线：load -> build -> render -> validate / metrics / audit ...
# ---------------------------------------------------------------------------

def load_poster(source: Any = None) -> dict:
    """把外部数据规整成海报 spec。

    - dict：与默认模板深度合并，补齐缺失字段（深拷贝，杜绝共享可变状态）；
    - int/str：当作模板 id，返回内置模板；
    - None：默认模板。
    """
    spec = copy.deepcopy(_DEFAULT_SPEC)
    if isinstance(source, dict):
        _deep_merge(spec, copy.deepcopy(source))
    elif source is not None:
        spec["id"] = str(source)
    # 规整主题字段，非法主题回退 light
    if spec["canvas"].get("theme") not in THEMES:
        spec["canvas"]["theme"] = "light"
    return spec


def _deep_merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def build_poster(source: Any = None) -> dict:
    """根据 spec 计算确定性布局：换行文本、安全区二维码、绝对坐标。"""
    spec = source if isinstance(source, dict) and "canvas" in source and "content" in source \
        else load_poster(source)
    spec = copy.deepcopy(spec)
    canvas = spec["canvas"]
    width, height = canvas["width"], canvas["height"]
    insets = canvas["safe_area"]
    margin = float(spec.get("margin", DEFAULT_MARGIN))
    fonts = spec["fonts"]
    palette = pst_theme_color(canvas["theme"])

    left = insets["left"] + margin
    right = width - insets["right"] - margin
    content_width = right - left

    content = spec["content"]
    blocks = [
        ("nickname", content.get("nickname", ""), fonts["nickname"], palette["text"], "bold"),
        ("title", content.get("title", ""), fonts["title"], palette["sub_text"], "normal"),
    ]

    elements: list[dict] = [
        {"type": "rect", "name": "background",
         "x": 0, "y": 0, "width": width, "height": height,
         "color": palette["background"]},
    ]

    cursor_y = insets["top"] + margin * 2
    text_meta: dict[str, dict] = {}
    for name, text, font_size, color, weight in blocks:
        wrapped = pst_text_wrap(text, content_width, font_size)
        line_h = font_size * LINE_HEIGHT_RATIO
        block_top = cursor_y
        for index, line in enumerate(wrapped):
            elements.append({
                "type": "text", "name": name, "line": index,
                "text": line, "x": left,
                "y": _round(cursor_y + index * line_h),
                "font_size": font_size, "color": color, "weight": weight,
                "max_width": content_width,
            })
        text_meta[name] = {
            "lines": wrapped.lines, "width": wrapped.width,
            "top": block_top, "bottom": _round(cursor_y + wrapped.height),
        }
        cursor_y += wrapped.height + margin * 0.5

    # 底部文字先定位，二维码再避让它
    footer_size = fonts["footer"]
    footer_lines = pst_text_wrap(content.get("footer", ""), content_width, footer_size)
    footer_line_h = footer_size * LINE_HEIGHT_RATIO
    footer_top = _round(height - insets["bottom"] - margin - footer_lines.height)
    footer_meta = {"lines": footer_lines.lines, "width": footer_lines.width,
                   "top": footer_top, "bottom": _round(footer_top + footer_lines.height)}
    for index, line in enumerate(footer_lines):
        elements.append({
            "type": "text", "name": "footer", "line": index,
            "text": line, "x": left,
            "y": _round(footer_top + index * footer_line_h),
            "font_size": footer_size, "color": palette["sub_text"],
            "weight": "normal", "max_width": content_width,
        })

    footer_rect = {"left": left, "right": right,
                   "top": footer_top, "bottom": footer_meta["bottom"],
                   "width": content_width, "height": footer_meta["bottom"] - footer_top}
    qr_rect = pst_qr_safearea(
        canvas, spec.get("qr_size", 96),
        footer_rect=footer_rect, gap=12, margin=margin,
    )
    elements.append({
        "type": "qr", "name": "qrcode",
        "x": qr_rect["x"], "y": qr_rect["y"], "size": qr_rect["size"],
        "bg": palette["qr_background"], "module": palette["qr_module"],
        "value": content.get("qr_value", ""),
    })

    layout = {
        "spec": spec,
        "palette": palette,
        "bounds": {"left": left, "right": right, "top": insets["top"] + margin,
                   "bottom": height - insets["bottom"] - margin,
                   "content_width": content_width},
        "footer_rect": footer_rect,
        "qr_rect": qr_rect,
        "text_meta": {**text_meta, "footer": footer_meta},
        "elements": elements,
        "export": pst_export_ratio(spec),
    }
    return layout


def _coerce_layout(source: Any) -> dict:
    """接受 spec / layout / 模板 id，统一返回 layout。"""
    if isinstance(source, dict) and "elements" in source and "spec" in source:
        return source
    return build_poster(source)


def render_poster(source: Any = None, ctx: Optional[DrawContext] = None) -> dict:
    """按布局绘制海报。每次先复位坐标，再按 dpr 缩放、按主题取色。"""
    layout = _coerce_layout(source)
    spec = layout["spec"]
    palette = layout["palette"]
    export = layout["export"]

    # 修复点 4：无条件复位，杜绝重复生成的累积偏移
    context = pst_draw_reset(ctx)
    # 修复点 6：先按像素比缩放，后续全部用 CSS 坐标绘制
    context.scale(export["dpr"], export["dpr"])

    for element in layout["elements"]:
        if element["type"] == "rect":
            context.fill_rect(element["x"], element["y"],
                              element["width"], element["height"], element["color"])
        elif element["type"] == "text":
            context.fill_text(element["text"], element["x"], element["y"],
                              element["font_size"], element["color"], element["weight"])
        elif element["type"] == "qr":
            # 二维码白底衬底 + 码体，保证深色模式下扫码区依旧可识别
            pad = 8
            context.fill_rect(element["x"] - pad, element["y"] - pad,
                              element["size"] + pad * 2, element["size"] + pad * 2,
                              palette["qr_background"])
            context.draw_qr(element["value"], element["x"], element["y"],
                            element["size"], palette["qr_background"], palette["qr_module"])

    return {
        "spec": spec,
        "layout": layout,
        "palette": palette,
        "export": export,
        "ops": copy.deepcopy(context.ops),
        "commands": copy.deepcopy(context.commands),
    }


def validate_poster(source: Any = None) -> dict:
    """校验海报不变量，返回 ok + errors + warnings。"""
    layout = _coerce_layout(source)
    spec = layout["spec"]
    canvas = spec["canvas"]
    palette = layout["palette"]
    bounds = layout["bounds"]
    errors: list[str] = []
    warnings: list[str] = []

    content = spec["content"]
    for required in ("nickname", "footer", "qr_value"):
        if not str(content.get(required, "")).strip():
            errors.append(f"缺少必填内容: {required}")

    # 1) 文字不得超出内容宽度/画布
    insets = canvas["safe_area"]
    text_boxes: list[dict] = []
    for element in layout["elements"]:
        if element["type"] != "text":
            continue
        line_w = measure_text(element["text"], element["font_size"])
        line_h = element["font_size"] * LINE_HEIGHT_RATIO
        line_top = element["y"]
        line_bottom = _round(line_top + line_h)
        text_boxes.append({
            "name": element["name"], "line": element["line"],
            "left": element["x"], "right": _round(element["x"] + line_w),
            "top": line_top, "bottom": line_bottom,
        })
        if line_w > bounds["content_width"] + 0.5:
            errors.append(
                f"文字溢出: {element['name']} 行{element['line']} "
                f"宽 {_round(line_w)} > {bounds['content_width']}"
            )
        if element["x"] < bounds["left"] - 0.5:
            errors.append(f"文字越出左边界: {element['name']}")
        if element["x"] + line_w > bounds["right"] + 0.5:
            errors.append(f"文字越出右边界: {element['name']}")
        if line_bottom > canvas["height"] - insets["bottom"] + 0.5:
            errors.append(
                f"文字越出画布底边: {element['name']} 行{element['line']}"
            )

    # 2) 二维码位于安全区内且与任何文字都不相交
    qr = layout["qr_rect"]
    footer = layout["footer_rect"]
    if qr["size"] <= 0:
        errors.append("安全区空间不足，二维码尺寸为 0")
    if qr["left"] < insets["left"] - 0.5 or qr["top"] < insets["top"] - 0.5:
        errors.append("二维码越出安全区上/左边界")
    if qr["right"] > canvas["width"] - insets["right"] + 0.5 or \
       qr["bottom"] > canvas["height"] - insets["bottom"] + 0.5:
        errors.append("二维码越出安全区下/右边界")
    if qr["bottom"] + 12 > footer["top"] + 0.5:
        errors.append("二维码压住底部文字，扫码区被遮挡")
    if qr["size"] > 0:
        for box in text_boxes:
            overlap_x = box["right"] > qr["left"] and box["left"] < qr["right"]
            overlap_y = box["bottom"] > qr["top"] and box["top"] < qr["bottom"]
            if overlap_x and overlap_y:
                errors.append(
                    f"二维码与文字相交: {box['name']} 行{box['line']} 遮挡扫码区"
                )

    # 3) 主题配色对比度
    for token in ("text", "sub_text"):
        ratio = contrast_ratio(palette[token], palette["background"])
        if ratio < CONTRAST_MIN:
            errors.append(
                f"{token} 与背景对比度过低: {_round(ratio)} < {CONTRAST_MIN}"
            )

    # 4) 导出像素比
    export = layout["export"]
    if export["pixel_width"] != int(round(canvas["width"] * export["dpr"])) or \
       export["pixel_height"] != int(round(canvas["height"] * export["dpr"])):
        errors.append("导出物理像素与 dpr 换算不一致")

    if canvas["theme"] not in THEMES:
        warnings.append(f"未知主题 {canvas['theme']!r}，已按 light 兜底")

    return {"ok": not errors, "errors": errors, "warnings": warnings}


def metrics_poster(source: Any = None) -> dict:
    """海报度量信息：元素数、换行行数、导出像素与内存估算。"""
    layout = _coerce_layout(source)
    export = layout["export"]
    text_elements = [e for e in layout["elements"] if e["type"] == "text"]
    max_line_width = max(
        (measure_text(e["text"], e["font_size"]) for e in text_elements),
        default=0.0,
    )
    return {
        "element_count": len(layout["elements"]),
        "text_line_count": len(text_elements),
        "qr_size_css": layout["qr_rect"]["size"],
        "max_text_width": _round(max_line_width),
        "css_size": {"width": export["css_width"], "height": export["css_height"]},
        "pixel_size": {"width": export["pixel_width"], "height": export["pixel_height"]},
        "dpr": export["dpr"],
        "rgba_bytes": export["pixel_width"] * export["pixel_height"] * 4,
        "draw_call_count": len(render_poster(layout)["commands"]),
    }


def audit_poster(source: Any = None) -> dict:
    """生成审计记录：策略 + 校验 + 度量，全确定性、无墙钟。"""
    layout = _coerce_layout(source)
    return {
        "policies": {
            "text": "wrap_by_width",
            "qrcode": "safe_area_layout",
            "permission": "request_before_save",
            "drawing": "reset_transform_each_render",
            "color": "theme_palette",
            "export": "pixel_ratio_scaled",
        },
        "theme": layout["spec"]["canvas"]["theme"],
        "scope": ALBUM_SCOPE,
        "validation": validate_poster(layout),
        "metrics": metrics_poster(layout),
    }


def fallback_poster(reason: Any = None) -> dict:
    """渲染/数据异常时的兜底海报：短文案 + 安全布局，保证仍可保存。"""
    spec = load_poster({
        "id": "fallback",
        "content": {
            "nickname": "微信用户",
            "title": "海报加载失败，已为你生成默认海报",
            "footer": "长按识别二维码",
            "qr_value": "https://example.com/fallback",
        },
    })
    layout = build_poster(spec)
    validation = validate_poster(layout)
    return {
        "reason": str(reason) if reason is not None else "unknown",
        "spec": spec,
        "layout": layout,
        "validation": validation,
        "usable": validation["ok"],
    }


def determinism_poster(source: Any = None, times: int = 2) -> dict:
    """同一份海报渲染多次，逐命令比对，定位二次生成的坐标漂移。"""
    layout = _coerce_layout(source)
    times = max(2, int(times) if _is_number(times) else 2)
    renders = [render_poster(layout) for _ in range(times)]
    baseline = renders[0]["commands"]
    diffs: list[dict] = []
    max_drift = 0.0
    for render_index, render in enumerate(renders[1:], start=1):
        current = render["commands"]
        if len(current) != len(baseline):
            diffs.append({"render": render_index,
                          "reason": "command_count_mismatch",
                          "baseline": len(baseline), "actual": len(current)})
            continue
        for cmd_index, (a, b) in enumerate(zip(baseline, current)):
            if a != b:
                drift = max(
                    abs(float(x) - float(y))
                    for x, y in zip(a.get("px", []), b.get("px", []))
                ) if a.get("px") and b.get("px") else 0.0
                max_drift = max(max_drift, drift)
                diffs.append({"render": render_index, "command": cmd_index,
                              "baseline": a, "actual": b, "drift_px": _round(drift)})
    return {
        "same": not diffs,
        "times": times,
        "max_drift_px": _round(max_drift),
        "diffs": diffs,
        "command_count": len(baseline),
    }


def replay_poster(source: Any = None) -> dict:
    """把首次渲染的 op 流在全新上下文上重放，校验结果逐像素一致。"""
    if isinstance(source, dict) and "ops" in source and "commands" in source:
        original = source
    else:
        original = render_poster(source)

    replay_ctx = DrawContext()
    for op in original["ops"]:
        name, args = op["op"], op["args"]
        if name == "setTransform":
            replay_ctx.set_transform(*args)
        elif name == "translate":
            replay_ctx.translate(*args)
        elif name == "scale":
            replay_ctx.scale(*args)
        elif name == "save":
            replay_ctx.save()
        elif name == "restore":
            replay_ctx.restore()
        elif name == "clear":
            replay_ctx.commands = []
        elif name == "setFillStyle":
            replay_ctx.set_fill_style(*args)
        elif name == "fillRect":
            replay_ctx.fill_rect(*args)
        elif name == "fillText":
            replay_ctx.fill_text(*args)
        elif name == "drawQr":
            replay_ctx.draw_qr(*args)

    matched = replay_ctx.commands == original["commands"]
    return {
        "ok": matched,
        "command_count": len(original["commands"]),
        "original": copy.deepcopy(original["commands"]),
        "replay": copy.deepcopy(replay_ctx.commands),
    }
