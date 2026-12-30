"""Unit tests for the Hevy Public API v1 REST client."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from elastic_training_coach.hevy import HevyApiError, HevyClient


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        url: str = "https://api.hevyapp.com/v1/test",
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.url = url
        self.text = text

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> FakeResponse:
        self.calls.append({"url": url, "headers": headers, "params": params, "timeout": timeout})
        return self.responses.pop(0)

    def close(self) -> None:
        pass


def test_iter_exercise_templates_paginates_and_sends_api_key() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                {
                    "page": 1,
                    "page_count": 2,
                    "exercise_templates": [{"id": "T1", "title": "Bench Press"}],
                },
            ),
            FakeResponse(
                200,
                {
                    "page": 2,
                    "page_count": 2,
                    "exercise_templates": [{"id": "T2", "title": "Pull Up"}],
                },
            ),
        ]
    )

    client = HevyClient("secret-hevy-key", session=session)  # type: ignore[arg-type]
    templates = client.get_exercise_templates_map(page_size=100)

    assert set(templates.keys()) == {"T1", "T2"}
    assert len(session.calls) == 2
    assert session.calls[0]["url"] == "https://api.hevyapp.com/v1/exercise_templates"
    assert session.calls[0]["headers"]["api-key"] == "secret-hevy-key"
    assert session.calls[0]["params"] == {"page": 1, "pageSize": 100}
    assert session.calls[1]["params"] == {"page": 2, "pageSize": 100}


def test_iter_workouts_stops_at_since_cutoff() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                {
                    "page": 1,
                    "page_count": 5,
                    "workouts": [
                        {"id": "w-new", "start_time": "2026-12-27T14:00:00Z"},
                        {"id": "w-old", "start_time": "2026-12-20T14:00:00Z"},
                    ],
                },
            ),
        ]
    )

    client = HevyClient("secret-hevy-key", session=session)  # type: ignore[arg-type]
    cutoff = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    workouts = list(client.iter_workouts(since=cutoff))

    assert [w["id"] for w in workouts] == ["w-new"]
    assert len(session.calls) == 1
    assert session.calls[0]["params"] == {"page": 1, "pageSize": 10}


def test_iter_workout_events_formats_since_utc() -> None:
    session = FakeSession(
        [
            FakeResponse(
                200,
                {
                    "page": 1,
                    "page_count": 1,
                    "events": [
                        {"type": "updated", "workout": {"id": "w-1"}},
                        {"type": "deleted", "id": "w-2", "deleted_at": "2026-12-27T10:00:00Z"},
                    ],
                },
            )
        ]
    )

    client = HevyClient("secret-hevy-key", session=session)  # type: ignore[arg-type]
    events = list(client.iter_workout_events(since=datetime(2026, 12, 26, 0, 0, tzinfo=UTC)))

    assert len(events) == 2
    assert session.calls[0]["url"] == "https://api.hevyapp.com/v1/workouts/events"
    assert session.calls[0]["params"] == {
        "page": 1,
        "pageSize": 10,
        "since": "2026-12-26T00:00:00Z",
    }


def test_retries_on_429_and_raises_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("elastic_training_coach.hevy.time.sleep", lambda _: None)

    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "1"}, text="rate limited"),
            FakeResponse(200, {"workout_count": 42}),
            FakeResponse(401, text="invalid api key"),
        ]
    )
    client = HevyClient("secret-hevy-key", session=session)  # type: ignore[arg-type]

    assert client.get_workout_count() == 42
    with pytest.raises(HevyApiError) as exc_info:
        client.get_workout_count()
    assert exc_info.value.status_code == 401


def test_page_size_validation() -> None:
    client = HevyClient("secret-hevy-key", session=FakeSession([]))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="page_size"):
        list(client.iter_workouts(page_size=11))
    with pytest.raises(ValueError, match="page_size"):
        list(client.iter_exercise_templates(page_size=101))
