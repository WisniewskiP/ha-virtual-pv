"""Fixtures."""

import logging

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/ in every test."""
    yield


@pytest.fixture(autouse=True)
def no_deprecation_reports(caplog):
    """Fail on HA's frame-helper reports ("Detected that custom integration ...")."""
    caplog.set_level(logging.WARNING)
    yield
    reports = [r.getMessage() for r in caplog.records if "Detected that custom integration 'virtual_pv'" in r.getMessage()]
    assert not reports, reports


@pytest.fixture(autouse=True)
def no_request_pause(monkeypatch):
    """History requests are spaced out for Open-Meteo's limits; not in tests."""
    monkeypatch.setattr("custom_components.virtual_pv.api.PAUSE_PER_DAY_S", 0)
