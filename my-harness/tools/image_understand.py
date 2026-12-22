# -*- coding: utf-8 -*-
"""图片理解：多模态输入的统一入口。

默认用 RapidOCR 做文字识别（离线、快）；若配置了视觉大模型
（环境变量 VLM_BASE_URL / VLM_MODEL / VLM_API_KEY），则额外调用 VLM
做“语义理解”，把图片里 OCR 抓不到的关系、版面、图表含义也转成文字。

这层把“图片 → 文字/语义”做成可插拔能力：后续换更强视觉模型只需改这里。
"""

from __future__ import annotations

import base64
import os
import tempfile
import threading
from pathlib import Path

_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_OCR_ENGINE = None
_OCR_ENGINE_LOCK = threading.Lock()
_OCR_ENGINE_INIT_LOCK = threading.Lock()


def get_ocr_engine():
    """懒加载并复用 RapidOCR 引擎；重复初始化很慢且占用大量内存。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    with _OCR_ENGINE_INIT_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _fetch_to_temp(source: str) -> str | None:
    """把 URL 或本地路径统一落成临时文件路径；失败返回 None。"""
    if source.startswith(("http://", "https://")):
        try:
            from tools.fetcher import fetch, validate_public_url

            validate_public_url(source)
            result = fetch(
                source,
                timeout=15,
                max_bytes=_MAX_IMAGE_BYTES,
                retries=0,
                use_cache=False,
                max_attempts=1,
            )
            data = result.raw if result.ok else b""
            if not data or len(data) > _MAX_IMAGE_BYTES:
                return None
            handle = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            handle.write(data)
            handle.close()
            return handle.name
        except Exception:
            return None
    local = Path(source)
    if local.is_file():
        return str(local)
    return None


def _upscale_for_ocr(path: str) -> tuple[str, bool]:
    """小图放大后再 OCR：低分辨率索引图/截图常被识别成粘连字符。"""
    try:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
            longest = max(width, height)
            if longest >= 1400:
                return path, False
            scale = 2.5 if longest < 700 else 1.8
            resized = image.convert("RGB").resize(
                (int(width * scale), int(height * scale)), Image.LANCZOS
            )
            handle = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            resized.save(handle.name)
            handle.close()
            return handle.name, True
    except Exception:
        return path, False


def _ocr_once(engine, path: str) -> str:
    try:
        with _OCR_ENGINE_LOCK:
            result, _ = engine(path)
    except Exception:
        return ""
    lines: list[str] = []
    for item in result or []:
        text = str(item[1]).strip()
        if text and text not in lines:
            lines.append(text)
    return " ".join(lines).strip()


def _ocr_quality(text: str) -> float:
    """有效字符数（字母/数字/汉字），用来在原图与放大图之间挑更好的结果。"""
    return float(sum(1 for ch in text if ch.isalnum()))


def _ocr(path: str) -> str:
    try:
        engine = get_ocr_engine()
        candidates: list[str] = []
        original = _ocr_once(engine, path)
        if original:
            candidates.append(original)
        target, temporary = _upscale_for_ocr(path)
        try:
            if temporary:
                upscaled = _ocr_once(engine, target)
                if upscaled:
                    candidates.append(upscaled)
        finally:
            if temporary:
                try:
                    os.unlink(target)
                except OSError:
                    pass
        if not candidates:
            return ""
        return max(candidates, key=_ocr_quality)
    except Exception:
        return ""


def _vlm(path: str) -> str:
    base_url = os.getenv("VLM_BASE_URL", "").strip()
    model = os.getenv("VLM_MODEL", "").strip()
    if not base_url or not model:
        return ""
    client = None
    try:
        from openai import OpenAI

        client = OpenAI(
            api_key=os.getenv("VLM_API_KEY", "").strip() or "EMPTY",
            base_url=base_url,
            timeout=40,
        )
        with open(path, "rb") as handle:
            payload = base64.b64encode(handle.read()).decode()
        ext = os.path.splitext(path)[1].lstrip(".").lower() or "png"
        response = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "请完整转写图片中的文字，并描述关键信息"
                                "（如人物、地点、时间、数字、图表关系）。"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/{ext};base64,{payload}"
                            },
                        },
                    ],
                }
            ],
            max_tokens=800,
        )
        choices = getattr(response, "choices", None) or []
        if not choices or getattr(choices[0], "message", None) is None:
            return ""
        return (choices[0].message.content or "").strip()
    except Exception:
        return ""
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def understand(source: str) -> str:
    """把一张图片（URL 或本地路径）转成文字描述，OCR 与 VLM 结果合并。"""
    path = _fetch_to_temp(source)
    if not path:
        return ""
    temporary = source.startswith(("http://", "https://"))
    try:
        parts: list[str] = []
        ocr_text = _ocr(path)
        if ocr_text:
            parts.append(ocr_text)
        vlm_text = _vlm(path)
        if vlm_text and vlm_text != ocr_text:
            parts.append(vlm_text)
        return "\n".join(parts)[:4000]
    finally:
        if temporary:
            try:
                os.unlink(path)
            except OSError:
                pass

