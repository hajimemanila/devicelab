"""Non-UI tests for Visual QA state invalidation, clear endpoint, and fleet mode guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import BBox, QaIssue


def _sample_issue(issue_id: str = "qa-1") -> QaIssue:
    return QaIssue(
        id=issue_id,
        label="QA-01",
        severity="warn",
        title="Small Tap",
        selector="button.x",
        bbox=BBox(left=10.0, top=20.0, width=10.0, height=10.0),
        confidence=0.95,
        suggestion="Enlarge target",
    )


@pytest.mark.asyncio
async def test_screen_changing_operations_invalidate_visual_qa_state() -> None:
    fleet = Fleet(MockFleetDriver())
    devices = await fleet.list_devices()
    s1 = devices[0].serial
    s2 = devices[1].serial

    async def _seed_both() -> None:
        async with fleet.session(s1, "seed") as sess:
            await sess.web_open_and_inspect(devices[0].current_url)
        async with fleet.session(s2, "seed") as sess:
            await sess.web_open_and_inspect(devices[1].current_url)
        fleet.set_visual_qa_state(s1, devices[0].current_url, [_sample_issue("i1")])
        fleet.set_visual_qa_state(s2, devices[1].current_url, [_sample_issue("i2")])

    await _seed_both()
    await fleet.tap_coordinates(s1, 50.0, 50.0)
    assert fleet.get_visual_qa_state(s1) is None
    cached_s1 = fleet.get_cached_inspect(s1)
    assert cached_s1 is not None and cached_s1.qa_issues == []
    assert fleet.get_visual_qa_state(s2) is not None

    await _seed_both()
    await fleet.swipe(s1, 50.0, 70.0, 50.0, 30.0, duration_ms=200)
    assert fleet.get_visual_qa_state(s1) is None
    assert fleet.get_visual_qa_state(s2) is not None

    await _seed_both()
    await fleet.set_scroll(s1, 40)
    assert fleet.get_visual_qa_state(s1) is None
    assert fleet.get_visual_qa_state(s2) is not None

    await _seed_both()
    await fleet.keyevent(s1, "KEYCODE_BACK")
    assert fleet.get_visual_qa_state(s1) is None
    assert fleet.get_visual_qa_state(s2) is not None

    await _seed_both()
    await fleet.batch_actions(s1, [{"action": "scroll", "percent": 25}], return_ui_tree=False)
    assert fleet.get_visual_qa_state(s1) is None
    assert fleet.get_visual_qa_state(s2) is not None


def test_post_qa_visual_clear_single_and_all_devices() -> None:
    app = create_app(driver_mode="mock", api_token="test-token")
    headers = {"Authorization": "Bearer test-token"}

    with TestClient(app) as client:
        devs = client.get("/api/devices").json()
        assert len(devs) >= 2
        s1 = devs[0]["serial"]
        s2 = devs[1]["serial"]
        target_url = devs[0]["current_url"]
        sync_resp = client.post(
            "/api/qa/sync",
            json={"url": target_url, "serials": [s1, s2]},
            headers=headers,
        )
        assert sync_resp.status_code == 200
        qa_resp = client.post(
            "/api/qa/visual",
            json={"url": target_url, "serials": [s1, s2]},
            headers=headers,
        )
        assert qa_resp.status_code == 200

        before = {d["serial"]: d["qa_issues"] for d in client.get("/api/devices").json()}
        assert len(before[s1]) >= 1 or len(before[s2]) >= 1

        # Clear single serial
        resp = client.post("/api/qa/visual/clear", json={"serial": s1}, headers=headers)
        assert resp.status_code == 200
        assert resp.json()["cleared"] == [s1]

        after_single = {d["serial"]: d["qa_issues"] for d in client.get("/api/devices").json()}
        assert after_single[s1] == []

        # Clear all devices (empty body)
        resp_all = client.post("/api/qa/visual/clear", headers=headers)
        assert resp_all.status_code == 200
        after_all = {d["serial"]: d["qa_issues"] for d in client.get("/api/devices").json()}
        assert after_all[s1] == []
        assert after_all[s2] == []


def test_frontend_hides_overlays_in_fleet_mode_and_has_clear_button() -> None:
    root = Path(__file__).resolve().parent.parent
    css = (root / "frontend" / "styles.css").read_text(encoding="utf-8")
    html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (root / "frontend" / "app.js").read_text(encoding="utf-8")

    assert 'body[data-cockpit-mode="fleet"] .preview-overlay-layer' in css
    assert 'id="btnClearVisualQa"' in html
    assert "if (state.mode === 'fleet') return '';" in js
    assert "/api/qa/visual/clear" in js


@pytest.mark.asyncio
async def test_web_open_and_inspect_does_not_persist_qa_issues_but_run_visual_qa_does() -> None:
    fleet = Fleet(MockFleetDriver())
    devices = await fleet.list_devices()
    s1 = devices[0].serial
    target_url = devices[0].current_url

    async with fleet.session(s1, "sync") as sess:
        await sess.web_open_and_inspect(target_url)

    assert fleet.get_visual_qa_state(s1) is None
    assert fleet.get_cached_inspect(s1) is not None

    async with fleet.session(s1, "visual_qa") as sess:
        issues = await sess.run_visual_qa(target_url)

    vqa_state = fleet.get_visual_qa_state(s1)
    assert vqa_state is not None
    assert vqa_state.qa_issues == issues


@pytest.mark.asyncio
async def test_clear_visual_qa_state_tracks_only_affected_serials() -> None:
    fleet = Fleet(MockFleetDriver())
    devices = await fleet.list_devices()
    s1 = devices[0].serial
    s2 = devices[1].serial

    # No cached state at all -> empty cleared list.
    assert fleet.clear_visual_qa_state(s1) == []
    assert fleet.clear_visual_qa_state() == []

    # Cached inspect entry with empty qa_issues should not count as cleared.
    async with fleet.session(s1, "sync") as sess:
        await sess.web_open_and_inspect(devices[0].current_url)
    assert fleet.clear_visual_qa_state(s1) == []
    assert fleet.clear_visual_qa_state() == []

    # Cached inspect entry with non-empty qa_issues (without visual_qa_cache entry) counts.
    cached_s1 = fleet.get_cached_inspect(s1)
    assert cached_s1 is not None
    cached_s1.qa_issues = [_sample_issue("inspect-only")]
    assert fleet.clear_visual_qa_state(s1) == [s1]
    assert cached_s1.qa_issues == []
    assert fleet.clear_visual_qa_state(s1) == []

    # Visual QA cache entries return only affected serials.
    fleet.set_visual_qa_state(s1, devices[0].current_url, [_sample_issue("i1")])
    fleet.set_visual_qa_state(s2, devices[1].current_url, [_sample_issue("i2")])
    assert fleet.clear_visual_qa_state(s1) == [s1]
    assert fleet.clear_visual_qa_state(s1) == []
    assert fleet.clear_visual_qa_state() == [s2]
    assert fleet.clear_visual_qa_state() == []


def test_post_qa_visual_clear_skips_broadcast_when_noop() -> None:
    app = create_app(driver_mode="mock", api_token="test-token")
    headers = {"Authorization": "Bearer test-token"}

    def _drain_visual_qa_cleared(queue) -> list[dict]:
        events: list[dict] = []
        while not queue.empty():
            msg = queue.get_nowait()
            if msg.get("type") == "visual_qa_cleared":
                events.append(msg)
        return events

    with TestClient(app) as client:
        devs = client.get("/api/devices").json()
        assert len(devs) >= 2
        s1 = devs[0]["serial"]
        target_url = devs[0]["current_url"]

        fleet = app.state.runtime.fleet
        queue = fleet.subscribe()
        try:
            # No-op single clear and fleet-wide clear when nothing is cached.
            resp_single = client.post("/api/qa/visual/clear", json={"serial": s1}, headers=headers)
            assert resp_single.status_code == 200
            assert resp_single.json() == {"status": "ok", "serial": s1, "cleared": []}
            assert _drain_visual_qa_cleared(queue) == []

            resp_all = client.post("/api/qa/visual/clear", headers=headers)
            assert resp_all.status_code == 200
            assert resp_all.json() == {"status": "ok", "serial": None, "cleared": []}
            assert _drain_visual_qa_cleared(queue) == []

            # Sync without Visual QA still leaves no Visual QA state to clear.
            sync_resp = client.post(
                "/api/qa/sync",
                json={"url": target_url, "serials": [s1]},
                headers=headers,
            )
            assert sync_resp.status_code == 200
            _drain_visual_qa_cleared(queue)

            resp_after_sync = client.post(
                "/api/qa/visual/clear", json={"serial": s1}, headers=headers
            )
            assert resp_after_sync.status_code == 200
            assert resp_after_sync.json() == {"status": "ok", "serial": s1, "cleared": []}
            assert _drain_visual_qa_cleared(queue) == []

            # Seed Visual QA on s1, then clear once -> 1 broadcast; clear again -> 0 broadcasts.
            qa_resp = client.post(
                "/api/qa/visual",
                json={"url": target_url, "serials": [s1]},
                headers=headers,
            )
            assert qa_resp.status_code == 200
            _drain_visual_qa_cleared(queue)

            resp_cleared = client.post("/api/qa/visual/clear", json={"serial": s1}, headers=headers)
            assert resp_cleared.status_code == 200
            assert resp_cleared.json() == {"status": "ok", "serial": s1, "cleared": [s1]}
            events = _drain_visual_qa_cleared(queue)
            assert len(events) == 1
            assert events[0]["payload"] == {"serial": s1, "cleared": [s1]}

            resp_repeat = client.post("/api/qa/visual/clear", json={"serial": s1}, headers=headers)
            assert resp_repeat.status_code == 200
            assert resp_repeat.json() == {"status": "ok", "serial": s1, "cleared": []}
            assert _drain_visual_qa_cleared(queue) == []
        finally:
            fleet.unsubscribe(queue)

