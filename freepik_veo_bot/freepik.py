"""Async client for the Freepik Veo 3.1 Fast image-to-video API.

The Veo 3.1 Fast model turns a single image plus a text prompt into a short
video with optional audio. We hardcode ``resolution=1080p`` and
``generate_audio=true`` at the bot layer per product spec; the client itself
exposes all the knobs.

Docs: https://docs.freepik.com/api-reference/image-to-video/post-veo-3-1-fast
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

API_BASE = "https://api.freepik.com"
VEO_FAST_PATH = "/v1/ai/image-to-video/veo-3-1-fast"

Resolution = Literal["720p", "1080p", "4k"]
AspectRatio = Literal["16:9", "9:16"]
Duration = Literal[4, 6, 8]

TERMINAL_STATUSES = {"COMPLETED", "FAILED", "CANCELED", "CANCELLED"}


class FreepikError(RuntimeError):
    """Raised when Freepik returns an error or a task ends in a failure state."""


@dataclass
class TaskResult:
    task_id: str
    status: str
    video_urls: list[str]

    @property
    def primary_video(self) -> str | None:
        return self.video_urls[0] if self.video_urls else None


def _extract_video_urls(payload: dict[str, Any]) -> list[str]:
    """Pull video URLs out of a Freepik task-status payload, defensively.

    Freepik is not 100% consistent across models/versions about where the
    output URL lives, so we check a handful of keys and shapes.
    """
    data = payload.get("data") or {}
    candidates: list[Any] = []
    for key in ("generated", "videos", "outputs", "result", "results"):
        value = data.get(key)
        if value is not None:
            candidates.append(value)

    urls: list[str] = []
    for value in candidates:
        if isinstance(value, str):
            urls.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    urls.append(item)
                elif isinstance(item, dict):
                    for k in ("url", "video_url", "uri"):
                        v = item.get(k)
                        if isinstance(v, str):
                            urls.append(v)
                            break
        elif isinstance(value, dict):
            for k in ("url", "video_url", "uri"):
                v = value.get(k)
                if isinstance(v, str):
                    urls.append(v)
                    break
    return urls


def _extract_progress(payload: dict[str, Any]) -> float | None:
    """Best-effort numeric progress hint from a task-status payload (0..1)."""
    data = payload.get("data") or {}
    for key in ("progress", "percent", "completion"):
        value = data.get(key)
        if isinstance(value, int | float):
            v = float(value)
            return v / 100.0 if v > 1 else v
    return None


class FreepikClient:
    """Minimal async client for Veo 3.1 Fast image-to-video."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = API_BASE,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            headers={"x-freepik-api-key": api_key},
        )

    async def __aenter__(self) -> FreepikClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ---- validate ---------------------------------------------------------

    async def validate_key(self) -> tuple[bool, str]:
        """Lightweight API-key liveness check.

        Issues a GET against the Veo 3.1 Fast task detail endpoint with a
        zero UUID. ``401/403`` means the key is rejected; anything else
        (including ``404`` for the non-existent task) means it was accepted.
        """
        url = f"{self._base_url}{VEO_FAST_PATH}/00000000-0000-0000-0000-000000000000"
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as exc:
            return False, f"tidak bisa dihubungi ({type(exc).__name__})"
        if resp.status_code in (401, 403):
            return False, f"ditolak Freepik (HTTP {resp.status_code})"
        if resp.status_code == 429:
            return True, "rate-limited tapi key valid"
        return True, "valid"

    # ---- create -----------------------------------------------------------

    async def create_task(
        self,
        *,
        image: str,
        prompt: str,
        duration: Duration = 8,
        resolution: Resolution = "1080p",
        aspect_ratio: AspectRatio = "16:9",
        generate_audio: bool = True,
        negative_prompt: str | None = None,
        seed: int | None = None,
        webhook_url: str | None = None,
    ) -> str:
        """Create a Veo 3.1 Fast image-to-video task.

        ``image`` must be either a base64-encoded string or a publicly
        accessible HTTPS URL. Returns the newly-created ``task_id``.
        """
        body: dict[str, Any] = {
            "image": image,
            "prompt": prompt,
            "duration": int(duration),
            "resolution": resolution,
            "aspect_ratio": aspect_ratio,
            "generate_audio": generate_audio,
        }
        if negative_prompt:
            body["negative_prompt"] = negative_prompt
        if seed is not None:
            body["seed"] = int(seed)
        if webhook_url:
            body["webhook_url"] = webhook_url

        url = f"{self._base_url}{VEO_FAST_PATH}"
        logger.info(
            "veo create_task POST duration=%s resolution=%s aspect=%s audio=%s",
            body["duration"], body["resolution"], body["aspect_ratio"], body["generate_audio"],
        )
        logger.debug("veo create_task body=%s", body)
        resp = await self._client.post(url, json=body)
        if resp.status_code >= 400:
            raise FreepikError(
                f"Freepik create task failed [{resp.status_code}]: {resp.text[:500]}"
            )
        payload = resp.json()
        task_id = (payload.get("data") or {}).get("task_id")
        if not task_id:
            raise FreepikError(f"Freepik response missing task_id: {payload}")
        return task_id

    # ---- get / wait -------------------------------------------------------

    async def get_task(self, task_id: str) -> dict[str, Any]:
        url = f"{self._base_url}{VEO_FAST_PATH}/{task_id}"
        resp = await self._client.get(url)
        if resp.status_code >= 400:
            raise FreepikError(
                f"Freepik get task failed [{resp.status_code}]: {resp.text[:500]}"
            )
        return resp.json()

    async def wait_for_task(
        self,
        task_id: str,
        *,
        interval: float = 5.0,
        timeout: float = 600.0,  # noqa: ASYNC109 - explicit timeout is part of public API
        on_progress: Callable[[str, float | None, float], None] | None = None,
    ) -> TaskResult:
        """Poll the task until it reaches a terminal state.

        ``on_progress`` is invoked after every poll with
        ``(status, progress_or_None, elapsed_seconds)``.
        """
        loop = asyncio.get_event_loop()
        start = loop.time()
        deadline = start + timeout
        last_status = ""

        while True:
            payload = await self.get_task(task_id)
            data = payload.get("data") or {}
            status = str(data.get("status", "")).upper()
            progress = _extract_progress(payload)
            elapsed = loop.time() - start

            if status != last_status:
                last_status = status
                logger.info("veo task %s -> %s (progress=%s)", task_id, status, progress)

            if on_progress is not None:
                try:
                    on_progress(status, progress, elapsed)
                except Exception:  # noqa: BLE001
                    logger.exception("on_progress callback raised")

            if status == "COMPLETED":
                urls = _extract_video_urls(payload)
                if not urls:
                    raise FreepikError(
                        f"Task {task_id} completed but no video URL was returned: {payload}"
                    )
                return TaskResult(task_id=task_id, status=status, video_urls=urls)

            if status in TERMINAL_STATUSES:
                reason = (
                    data.get("error")
                    or data.get("error_message")
                    or data.get("failure_reason")
                    or data.get("message")
                    or payload.get("error")
                    or payload.get("message")
                )
                detail = f": {reason}" if reason else f": {payload}"
                raise FreepikError(
                    f"Task {task_id} ended with status {status}{detail}"
                )

            if loop.time() >= deadline:
                raise FreepikError(
                    f"Timed out waiting for task {task_id} (last status: {status or 'unknown'})"
                )

            await asyncio.sleep(interval)
