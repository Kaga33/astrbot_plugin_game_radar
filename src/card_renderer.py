from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .config import atomic_write_text
from .logger import logger


@dataclass(frozen=True)
class CardRenderResult:
    """Result of rendering or exporting an HTML card in standalone mode."""

    mode: Literal["image", "html", "text"]
    image_path: Path | None = None
    html_path: Path | None = None
    text: str | None = None
    backend: str = "none"


class CardRenderBackend(Protocol):
    """Protocol for optional standalone HTML-to-image rendering backends."""

    name: str

    async def render(
        self,
        html: str,
        output_path: Path,
        *,
        viewport_width: int = 860,
        image_type: Literal["jpeg", "png"] = "jpeg",
        quality: int = 92,
    ) -> Path: ...


def detect_local_image_backend() -> str | None:
    """Detect whether an optional local HTML-to-image backend (playwright) is installed."""
    if importlib.util.find_spec("playwright") is not None:
        return "playwright"
    return None


class PlaywrightCardBackend:
    """Optional standalone renderer using locally installed Playwright (lazy import)."""

    name = "playwright"

    async def render(
        self,
        html: str,
        output_path: Path,
        *,
        viewport_width: int = 860,
        image_type: Literal["jpeg", "png"] = "jpeg",
        quality: int = 92,
    ) -> Path:
        from playwright.async_api import async_playwright

        output_path.parent.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            try:
                # full_page captures at least the viewport height. Let short cards
                # use their content height as well as allowing long cards to grow.
                page = await browser.new_page(
                    viewport={"width": viewport_width, "height": 1},
                    device_scale_factor=2,
                )
                await page.set_content(html, wait_until="load")
                shot_kwargs: dict[str, object] = {
                    "path": str(output_path),
                    "type": image_type,
                    "full_page": True,
                }
                if image_type == "jpeg":
                    shot_kwargs["quality"] = quality
                await page.screenshot(**shot_kwargs)  # type: ignore[arg-type]
            finally:
                await browser.close()
        return output_path


def _resolve_html_fallback_path(output_path: Path) -> Path:
    if output_path.suffix.lower() in {".html", ".htm"}:
        return output_path
    return output_path.with_suffix(".html")


async def export_card_artifact(
    html: str,
    output_path: Path | None,
    *,
    fallback_text: str = "",
    render_image: bool = False,
    backend: CardRenderBackend | None = None,
    viewport_width: int = 860,
    quality: int = 92,
) -> CardRenderResult:
    """Export card as image (when requested & available), HTML, or fallback plain text."""
    if render_image and output_path is not None:
        chosen_backend = backend
        if chosen_backend is None and detect_local_image_backend() == "playwright":
            chosen_backend = PlaywrightCardBackend()
        if chosen_backend is not None:
            suffix = output_path.suffix.lower()
            img_type: Literal["jpeg", "png"] = "png" if suffix == ".png" else "jpeg"
            image_path = (
                output_path
                if suffix in {".jpg", ".jpeg", ".png"}
                else output_path.with_suffix(".jpg")
            )
            try:
                rendered_path = await chosen_backend.render(
                    html,
                    image_path,
                    viewport_width=viewport_width,
                    image_type=img_type,
                    quality=quality,
                )
                return CardRenderResult(
                    mode="image",
                    image_path=rendered_path,
                    backend=getattr(chosen_backend, "name", "custom"),
                )
            except Exception as exc:
                logger.warning("本地渲染器导出图片失败，自动降级为 HTML/文本：%s", exc)
        else:
            logger.info("未检测到可用本地图片渲染器（playwright），自动降级输出静态 HTML")

    if output_path is not None:
        html_path = _resolve_html_fallback_path(output_path)
        atomic_write_text(html_path, html)
        return CardRenderResult(mode="html", html_path=html_path, backend="html")

    return CardRenderResult(mode="text", text=fallback_text, backend="plain")
