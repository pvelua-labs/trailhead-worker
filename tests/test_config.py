"""Settings.from_env() -- N1's credential is read from the environment only."""

from __future__ import annotations

from trailhead_worker.config import Settings


def test_service_token_defaults_to_none(monkeypatch):
    monkeypatch.delenv("TRAILHEAD_SERVICE_TOKEN", raising=False)
    assert Settings.from_env().service_token is None


def test_service_token_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("TRAILHEAD_SERVICE_TOKEN", "test-token-not-a-secret")
    assert Settings.from_env().service_token == "test-token-not-a-secret"


def test_an_empty_service_token_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv("TRAILHEAD_SERVICE_TOKEN", "")
    assert Settings.from_env().service_token is None
