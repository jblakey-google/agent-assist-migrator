"""Unit tests for authentication and REST client mechanics."""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
import urllib.request

import pytest

from agent_assist_migrator.auth import AuthError, get_access_token
from agent_assist_migrator.client import (
    ApiError,
    DialogflowRestClient,
    ces_base_url,
    dialogflow_base_url,
)


def test_base_urls() -> None:
    assert dialogflow_base_url("global") == "https://dialogflow.googleapis.com"
    assert (dialogflow_base_url("northamerica-northeast1") ==
            "https://northamerica-northeast1-dialogflow.googleapis.com")
    assert ces_base_url("global") == "https://ces.googleapis.com"
    assert ces_base_url("us") == "https://us-ces.googleapis.com"


def test_get_access_token_env_and_explicit(monkeypatch) -> None:
    assert get_access_token(explicit_token="direct-tok") == "direct-tok"

    monkeypatch.setenv("GOOGLE_OAUTH_ACCESS_TOKEN", "env-tok")
    assert get_access_token(mode="env") == "env-tok"

    monkeypatch.delenv("GOOGLE_OAUTH_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GCP_ACCESS_TOKEN", raising=False)
    with pytest.raises(AuthError):
        get_access_token(mode="env")


def test_get_access_token_auto_falls_back_to_user(monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_OAUTH_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GCP_ACCESS_TOKEN", raising=False)

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if "application-default" in cmd:
            raise subprocess.CalledProcessError(1, cmd, stderr="no adc")
        return subprocess.CompletedProcess(cmd,
                                           0,
                                           stdout="user-tok\n",
                                           stderr="")

    monkeypatch.setattr("agent_assist_migrator.auth.subprocess.run", fake_run)
    assert get_access_token(mode="auto") == "user-tok"
    assert len(calls) == 2


def test_client_pagination_and_transient_retry(monkeypatch) -> None:
    monkeypatch.setattr("agent_assist_migrator.client.time.sleep",
                        lambda _s: None)

    attempts = {"count": 0}

    class _Resp:

        def __init__(self, payload: dict) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def fake_opener(req: urllib.request.Request, timeout: float = 60.0):
        del timeout
        attempts["count"] += 1
        assert req.headers["X-goog-user-project"] == "p1"
        if attempts["count"] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                503,
                "Service Unavailable",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"error":{"message":"unavailable"}}'),
            )
        if "pageToken=p2" in req.full_url:
            return _Resp({"conversationProfiles": [{"name": "prof-2"}]})
        return _Resp({
            "conversationProfiles": [{
                "name": "prof-1"
            }],
            "nextPageToken": "p2",
        })

    client = DialogflowRestClient(
        project_id="p1",
        location="us",
        access_token="tok",
        opener=fake_opener,
    )
    items = client.list_conversation_profiles()
    assert [i["name"] for i in items] == ["prof-1", "prof-2"]
    assert attempts["count"] == 3


def test_api_error_is_unimplemented() -> None:
    err = ApiError(
        status_code=404,
        method="GET",
        url="https://dialogflow.googleapis.com/v2beta1/...",
        message="Method not found.",
        body={
            "error": {
                "status": "UNIMPLEMENTED",
                "message": "Method not found."
            }
        },
    )
    assert err.is_unimplemented()
