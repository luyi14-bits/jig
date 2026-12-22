"""多模态桥接工具 — 让 DeepSeek Agent 拥有视觉能力。

DeepSeek V4 不支持多模态（无 Vision API）。Jig 通过 ModelRouter
将图片转发给支持视觉的模型（GPT-4o / Claude），返回文本给 DeepSeek。

用法:
    tool = ImageReader(router=model_router, provider="openai")
    description = tool.read("path/to/photo.jpg")
    # → "图片描述：一只猫在窗台上"
"""

from __future__ import annotations
import base64
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class ImageReader:
    """图像读取工具 — 桥接到视觉模型。

    将图片转换为 Base64 → 调用视觉模型描述/分析图片 → 返回文本。
    DeepSeek Agent 将此文本作为上下文使用，间接获得视觉能力。
    """

    def __init__(self, router=None, provider: str = "openai", max_size_mb: int = 10):
        if max_size_mb <= 0:
            raise ValueError("max_size_mb must be positive")
        self._router = router
        self._provider = provider
        self._max_bytes = max_size_mb * 1024 * 1024

    def describe_file(self, path: str | Path, prompt: str) -> str:
        """Read a bounded local image. Never reinterpret a missing file as a URL."""
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError("Local image not found")
        with source.open("rb") as stream:
            return self._describe(stream.read(self._max_bytes + 1), prompt)

    def _describe(self, data: bytes, prompt: str) -> str:
        if len(data) > self._max_bytes:
            raise ValueError("Image exceeds the configured size limit")
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            raise ValueError("Unsupported image format")
        if self._router is None:
            raise RuntimeError("No vision provider configured")
        provider = self._router.get(self._provider)
        encoded = base64.b64encode(data).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        ]}]
        response = provider.chat(messages, max_tokens=1024)
        if (not response.content or getattr(response, "finish_reason", "stop") != "stop"
                or getattr(response, "tool_calls", None)):
            raise RuntimeError("Incomplete vision response")
        return response.content

    def read(self, image_path: str, prompt: str = "请详细描述这张图片的内容") -> str:
        """Legacy display-string API. URL loading requires an explicit HTTP(S) URL."""
        if self._router is None:
            return "[ImageReader] 未配置视觉模型 Provider"
        try:
            if image_path.startswith(("https://", "http://")):
                import httpx
                data = bytearray()
                with httpx.stream("GET", image_path, timeout=30) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes():
                        if len(data) + len(chunk) > self._max_bytes:
                            raise ValueError("Image exceeds the configured size limit")
                        data.extend(chunk)
                answer = self._describe(bytes(data), prompt)
            else:
                answer = self.describe_file(image_path, prompt)
            return f"[图片分析结果]\n{answer}"
        except Exception as exc:
            logger.warning("ImageReader failed: %s", type(exc).__name__)
            return "[ImageReader] 分析失败"

    def __call__(self, image_path: str, prompt: str = "请详细描述这张图片的内容") -> str:
        """快捷调用。"""
        return self.read(image_path, prompt)
