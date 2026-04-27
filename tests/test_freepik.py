"""Unit tests for the Veo 3.1 Fast client (uses respx to mock HTTP)."""

from __future__ import annotations

import httpx
import pytest
import respx

from freepik_veo_bot.freepik import (
    API_BASE,
    VEO_FAST_PATH,
    FreepikClient,
    FreepikError,
    _extract_progress,
    _extract_video_urls,
)


@respx.mock
async def test_create_task_sends_expected_body_and_returns_task_id() -> None:
    route = respx.post(f"{API_BASE}{VEO_FAST_PATH}").mock(
        return_value=httpx.Response(
            200, json={"data": {"task_id": "abc-123", "status": "CREATED"}}
        )
    )

    async with FreepikClient(api_key="key") as client:
        task_id = await client.create_task(
            image="https://example.com/photo.jpg",
            prompt="slow dolly in",
            duration=8,
            resolution="1080p",
            aspect_ratio="16:9",
            generate_audio=True,
        )

    assert task_id == "abc-123"
    assert route.called
    body = route.calls.last.request.content.decode()
    assert '"image":"https://example.com/photo.jpg"' in body
    assert '"prompt":"slow dolly in"' in body
    assert '"duration":8' in body
    assert '"resolution":"1080p"' in body
    assert '"aspect_ratio":"16:9"' in body
    assert '"generate_audio":true' in body


@respx.mock
async def test_create_task_includes_optional_fields_only_when_set() -> None:
    route = respx.post(f"{API_BASE}{VEO_FAST_PATH}").mock(
        return_value=httpx.Response(
            200, json={"data": {"task_id": "abc-123", "status": "CREATED"}}
        )
    )

    async with FreepikClient(api_key="key") as client:
        await client.create_task(
            image="https://example.com/photo.jpg",
            prompt="walk",
        )

    body = route.calls.last.request.content.decode()
    assert "negative_prompt" not in body
    assert "seed" not in body
    assert "webhook_url" not in body


@respx.mock
async def test_create_task_propagates_http_errors() -> None:
    respx.post(f"{API_BASE}{VEO_FAST_PATH}").mock(
        return_value=httpx.Response(400, json={"message": "bad image"})
    )

    async with FreepikClient(api_key="key") as client:
        with pytest.raises(FreepikError, match="400"):
            await client.create_task(
                image="https://x/y.jpg", prompt="walk"
            )


@respx.mock
async def test_wait_polls_until_completed_and_invokes_progress_cb() -> None:
    task_id = "abc"
    url = f"{API_BASE}{VEO_FAST_PATH}/{task_id}"
    respx.get(url).mock(
        side_effect=[
            httpx.Response(
                200,
                json={"data": {"task_id": task_id, "status": "IN_PROGRESS", "progress": 30}},
            ),
            httpx.Response(
                200,
                json={
                    "data": {
                        "task_id": task_id,
                        "status": "COMPLETED",
                        "generated": ["https://cdn.example.com/video.mp4"],
                    }
                },
            ),
        ]
    )

    seen: list[tuple[str, float | None]] = []

    def cb(status: str, progress: float | None, _elapsed: float) -> None:
        seen.append((status, progress))

    async with FreepikClient(api_key="key") as client:
        result = await client.wait_for_task(
            task_id, interval=0.0, timeout=5.0, on_progress=cb
        )

    assert result.status == "COMPLETED"
    assert result.primary_video == "https://cdn.example.com/video.mp4"
    assert ("IN_PROGRESS", 0.3) in seen
    assert any(s == "COMPLETED" for s, _ in seen)


@respx.mock
async def test_wait_raises_on_failed() -> None:
    task_id = "fail-1"
    url = f"{API_BASE}{VEO_FAST_PATH}/{task_id}"
    respx.get(url).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"task_id": task_id, "status": "FAILED", "error": "bad input"}},
        )
    )

    async with FreepikClient(api_key="key") as client:
        with pytest.raises(FreepikError, match="FAILED"):
            await client.wait_for_task(task_id, interval=0.0, timeout=5.0)


@respx.mock
async def test_validate_key_rejected_on_401() -> None:
    respx.get(
        f"{API_BASE}{VEO_FAST_PATH}/00000000-0000-0000-0000-000000000000"
    ).mock(return_value=httpx.Response(401, json={"message": "Invalid API key"}))

    async with FreepikClient(api_key="bad") as client:
        ok, reason = await client.validate_key()
    assert ok is False
    assert "401" in reason


@respx.mock
async def test_validate_key_accepted_on_404() -> None:
    respx.get(
        f"{API_BASE}{VEO_FAST_PATH}/00000000-0000-0000-0000-000000000000"
    ).mock(return_value=httpx.Response(404, json={"message": "not found"}))

    async with FreepikClient(api_key="ok") as client:
        ok, reason = await client.validate_key()
    assert ok is True
    assert reason == "valid"


def test_extract_video_urls_handles_various_shapes() -> None:
    assert _extract_video_urls(
        {"data": {"generated": ["https://a/b.mp4"]}}
    ) == ["https://a/b.mp4"]
    assert _extract_video_urls(
        {"data": {"videos": [{"url": "https://a/b.mp4"}]}}
    ) == ["https://a/b.mp4"]
    assert _extract_video_urls({"data": {"result": "https://a/b.mp4"}}) == [
        "https://a/b.mp4"
    ]
    assert _extract_video_urls({"data": {}}) == []


def test_extract_progress_normalizes_to_unit_interval() -> None:
    assert _extract_progress({"data": {"progress": 42}}) == 0.42
    assert _extract_progress({"data": {"progress": 0.7}}) == 0.7
    assert _extract_progress({"data": {}}) is None
