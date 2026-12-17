from __future__ import annotations

import base64
import json
import math
import re
import struct
import unicodedata
import zlib

import httpx


IMAGE_SRC_TOKEN_JS = r"""src => {
    const value = /^data:/i.test(src) ? src : src.split(/[?#]/, 1)[0];
    let hash = 0x811c9dc5;
    for (const byte of new TextEncoder().encode(value)) {
        hash = Math.imul(hash ^ byte, 0x01000193);
    }
    return (hash >>> 0).toString(16).padStart(8, '0');
}"""

# Reuse identical image selection and source extraction in quiz and review pages.
IMAGE_SOURCE_JS = r"""el => {
    if (!el) return null;
    const selector = 'img, svg, canvas';
    const images = el.matches(selector) ? [el] : el.querySelectorAll(selector);
    for (const image of images) {
        const {width, height} = image.getBoundingClientRect();
        const style = getComputedStyle(image);
        if (width < 16 || height < 16 || ['hidden', 'collapse'].includes(style.visibility)) continue;
        if (image.matches('img')) {
            const src = image.getAttribute('src')?.trim() || image.currentSrc;
            if (src) return src;
        } else if (image.matches('svg')) {
            return 'data:image/svg+xml,' + image.outerHTML;
        } else {
            try {
                const src = image.toDataURL();
                if (src !== 'data:,') return src;
            } catch {
                // A cross-origin canvas can be visible but forbid pixel reads.
                return 'data:text/html,' + image.outerHTML;
            }
        }
    }
    return null;
}"""

_IMAGE_PROMPT = (
    "你是理工科试题的图像助手。按截图前标注的题干或选项字母识别内容，"
    "保持题面选项字母和顺序，单选及判断返回一个标签，多选返回标签数组，填空按空位顺序返回。"
    "只输出 JSON 对象，字段为 convertible（布尔值）、stem_latex（字符串）、"
    "option_texts（以截图选项标签为键的对象）、answers（数组）、reasoning（字符串）。"
    "转写时只填写图片中新增的信息，无内容用空字符串或空对象。"
)
_MODE_PROMPTS = {
    "auto": "若图片可完整转写成 LaTeX、化学式或公式文本，设 convertible 为 true 并转写，answers 留空；"
            "若有无法可靠转写的图形，设 convertible 为 false，直接看图思考并填写答案。",
    "latex_only": "只转写图片中的 LaTeX、化学式或公式，answers 留空。",
    "direct_solve": "直接看图作答，填写 answers 和 reasoning。",
}


class VisionChannelError(RuntimeError):
    """A sanitized failure suitable for a warning or an API response."""


def image_src_token(src: str) -> str:
    value = src if src[:5].lower() == "data:" else re.split(r"[?#]", src, maxsplit=1)[0]
    # TextEncoder replaces unpaired UTF-16 surrogates with U+FFFD.
    utf8 = value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")
    result = 0x811C9DC5
    for byte in utf8:
        result = ((result ^ byte) * 0x01000193) & 0xFFFFFFFF
    return f"{result:08x}"


def warn_fallback(bus, reason: str) -> None:
    try:
        bus.log("WARN", "vision", f"{reason}，使用原题文本解题")
    except Exception:
        # Diagnostics must not interrupt the quiz even if the log sink is unavailable.
        pass


def _image_part(role: str, png: bytes, label: str = "") -> dict:
    if not png:
        raise VisionChannelError("截图为空")
    return {"role": role, "label": label,
            "data_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}


def capture_question_images(page, item: dict, bus) -> list[dict]:
    """Capture only this question's marked elements, with an entire-question fallback."""
    try:
        targets = []
        if item.get("stem_has_image"):
            targets.append(("stem", "", '[data-zhs-stem="1"]'))
        for label in item.get("option_image_labels", []):
            targets.append(("option", label, f"[data-zhs-opt-img={json.dumps(label, ensure_ascii=False)}]"))
        try:
            if 0 < len(targets) <= 8:
                return [
                    _image_part(role, page.locator(selector).screenshot(timeout=1500), label)
                    for role, label, selector in targets
                ]
        except Exception:
            # Discard partial captures so the model sees all sections in one image.
            pass
        png = page.locator('[data-zhs-question="1"]').screenshot(timeout=2500)
        return [_image_part("question", png)]
    except Exception:
        warn_fallback(bus, "无法截取题目图片")
        return []


def _request(channel: dict, prompt: str, images: list[dict]) -> dict:
    from app.solver import _parse_json, build_httpx_client

    fields = {key: (channel.get(key) or "").strip() for key in ("base_url", "api_key", "model")}
    missing = [key for key, val in fields.items() if not val]
    if missing:
        raise VisionChannelError(f"请填写视觉通道配置（{', '.join(missing)}）")
    timeout = float(channel.get("timeout_sec", 35))
    if not math.isfinite(timeout) or timeout <= 0:
        raise VisionChannelError("视觉通道超时须为正数")
    content = [{"type": "text", "text": prompt}]
    for image in images:
        caption = {"stem": "题干截图", "option": f"选项 {image.get('label', '')} 截图", "question": "整题截图"}
        content.extend([
            {"type": "text", "text": caption[image["role"]]},
            {"type": "image_url", "image_url": {"url": image["data_url"]}},
        ])
    payload = {"model": fields["model"], "messages": [{"role": "user", "content": content}]}
    effort = (channel.get("reasoning_effort") or "").strip().lower()
    if effort in {"none", "minimal", "low", "medium", "high"}:
        payload["reasoning_effort"] = effort
    url = fields["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {fields['api_key']}"}
    retried = False
    with build_httpx_client(channel.get("network", {"mode": "direct"}), min(timeout, 35.0)) as client:
        while True:
            try:
                response = client.post(url, headers=headers, json=payload)
            except httpx.TimeoutException:
                if retried:
                    raise
                retried = True
                continue
            status = response.status_code
            if status == 400 and "reasoning_effort" in payload:
                payload.pop("reasoning_effort")
                continue
            if not retried and (status in {408, 429} or 500 <= status <= 599):
                retried = True
                continue
            response.raise_for_status()
            break
    return _parse_json(response.json()["choices"][0]["message"]["content"])


def _error_message(exc: Exception) -> str:
    if isinstance(exc, VisionChannelError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"视觉请求失败（HTTP {exc.response.status_code}）"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "视觉请求超时"
    if isinstance(exc, httpx.RequestError):
        return "无法连接视觉服务"
    return "视觉响应或配置无效"


def enhance_or_solve(question: dict, images: list[dict], cfg: dict, bus) -> dict:
    """Return a transcription, a validated answer, or a text-only fallback."""
    try:
        from app.solver import _answers

        channel = cfg.get("solver", {}).get("vision", {})
        mode = channel.get("mode", "auto")
        if not images:
            return {"status": "fallback"}
        prompt = f"{_IMAGE_PROMPT}\n{_MODE_PROMPTS[mode]}\n原题：{json.dumps(question, ensure_ascii=False)}"
        result = _request(channel, prompt, images)
        stem = result.get("stem_latex", "")
        option_texts = result.get("option_texts", {})
        labels = {option["label"] for option in question.get("options", [])}
        if all(image["role"] != "question" for image in images):
            labels.intersection_update(image.get("label") for image in images if image["role"] == "option")
        if not isinstance(stem, str) or not isinstance(option_texts, dict):
            raise VisionChannelError("视觉转写格式无效")
        if any(label not in labels or not isinstance(value, str) for label, value in option_texts.items()):
            raise VisionChannelError("视觉响应选项标签或内容无效")
        convertible = result.get("convertible")
        if mode == "auto" and not isinstance(convertible, bool):
            raise VisionChannelError("视觉响应缺少转写标记")
        if mode == "latex_only" or (mode == "auto" and convertible):
            stem = stem.strip()
            option_texts = {label: text.strip() for label, text in option_texts.items() if text.strip()}
            if not (stem or option_texts):
                raise VisionChannelError("视觉转写为空")
            return {"status": "transcribed", "stem_latex": stem, "option_texts": option_texts}
        try:
            answers, _ = _answers(question, result.get("answers"))
        except (ValueError, RuntimeError) as exc:
            raise VisionChannelError("视觉答案无法匹配原题") from exc
        return {**result, "status": "direct", "answers": answers}
    except Exception as exc:
        warn_fallback(bus, _error_message(exc))
        return {"status": "fallback"}


def make_test_png() -> bytes:
    """Draw a high-contrast H2O sample into a grayscale PNG using the standard library."""
    glyphs = (
        ("101", "101", "111", "101", "101"),
        ("111", "001", "111", "100", "111"),
        ("111", "101", "101", "101", "111"),
    )
    scale, padding = 8, 12
    width, height = (3 * len(glyphs) + len(glyphs) - 1) * scale + 2 * padding, 5 * scale + 2 * padding
    white = b"\xff" * width
    rows = [b"\x00" + white] * padding
    for y in range(5):
        line = "0".join(glyph[y] for glyph in glyphs)
        pixels = b"".join((b"\x00" if bit == "1" else b"\xff") * scale for bit in line)
        rows.extend([b"\x00" + b"\xff" * padding + pixels + b"\xff" * padding] * scale)
    rows.extend([b"\x00" + white] * padding)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b""))


def test_vision_channel(cfg: dict) -> dict:
    """Verify image recognition explicitly, including when automatic use is disabled."""
    try:
        channel = cfg.get("solver", {}).get("vision", {})
        result = _request(
            channel,
            '读取图片中的字符，只返回 JSON 对象，格式为 {"answers": ["读出的字符"]}。',
            [_image_part("stem", make_test_png())],
        )
        answers = result.get("answers")
        if (not isinstance(answers, list) or len(answers) != 1 or not isinstance(answers[0], str)
                or "".join(unicodedata.normalize("NFKC", answers[0]).upper().split()) != "H2O"):
            raise VisionChannelError("视觉通道未正确读出测试图片")
        return {"answers": ["H2O"]}
    except Exception as exc:
        raise VisionChannelError(_error_message(exc)) from exc
