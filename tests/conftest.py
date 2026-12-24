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
