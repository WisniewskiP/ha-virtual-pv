"""Constants for Virtual PV."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "virtual_pv"

# ---- System (main entry). Location stays in entry.data; everything else can be
# changed in the options flow (effective config = data | options).
CONF_LATITUDE = "latitude"
CONF_LONGITUDE = "longitude"
CONF_GRID_IMPORT = "grid_import_power"
CONF_GRID_EXPORT = "grid_export_power"
CONF_EXISTING_PV = "existing_pv_power"
CONF_EXISTING_PV_MODE = "existing_pv_mode"
CONF_EXCLUDED_LOADS = "excluded_loads"
CONF_ADDED_LOADS = "added_loads"
CONF_AC_LIMIT = "ac_limit_kw"
CONF_INVERTER_EFF = "inverter_efficiency_pct"
CONF_EXPORT_LIMIT_MODE = "export_limit_mode"
CONF_EXPORT_LIMIT_KW = "export_limit_kw"
CONF_EXPORT_LIMIT_PCT = "export_limit_pct"
# Removed in 0.7.0; entries created before may still contain them.
OLD_MONEY_KEYS = ("real_grid_cost", "virtual_grid_cost", "savings")
OLD_PRICE_KEYS = ("import_price", "import_price_entity", "feed_in_price", "feed_in_price_entity")
# History back-fill. Start date "YYYY-MM-DD" (empty = off) and
# optional history sources: power OR energy sensors whose long-term statistics
# are used instead of the live source (e.g. the meter's kWh counter, which has
# a longer history than a power sensor). Empty = the live source.
CONF_HISTORY_START = "history_start"
CONF_HIST_IMPORT = "history_grid_import"
CONF_HIST_EXPORT = "history_grid_export"
CONF_HIST_EXISTING_PV = "history_existing_pv"
CONF_HIST_EXCLUDED = "history_excluded_loads"
CONF_HIST_ADDED = "history_added_loads"
# Config entry version 1 kept the planes here; migrated to subentries.
CONF_PLANES = "planes"

EXISTING_PV_KEEP = "keep"
EXISTING_PV_REPLACE = "replace"

EXPORT_LIMIT_OFF = "off"
EXPORT_LIMIT_KW = "kw"
EXPORT_LIMIT_PCT = "percent"

# ---- PV plane (config subentry of type "plane")
SUBENTRY_PLANE = "plane"
CONF_PLANE_ID = "plane_id"  # version 1 only
CONF_PLANE_NAME = "plane_name"
CONF_KWP = "kwp"
CONF_TILT = "tilt"
CONF_AZIMUTH = "azimuth"
CONF_LOSSES = "losses_pct"
CONF_TEMP_COEF = "temp_coef_pct"
CONF_CALIBRATION = "calibration"
# How the plane was entered: "simple" (or missing) or "datasheet". A datasheet
# plane stores its kWp too; its losses exclude the inverter and the ageing.
CONF_SETUP = "setup"
SETUP_SIMPLE = "simple"
SETUP_DATASHEET = "datasheet"
CONF_MODULE_WP = "module_wp"
CONF_MODULE_COUNT = "module_count"
CONF_NOCT = "noct"
CONF_FIRST_YEAR_LOSS = "first_year_loss_pct"
CONF_ANNUAL_LOSS = "annual_loss_pct"
CONF_EURO_EFF = "euro_efficiency_pct"
CONF_OTHER_LOSSES = "other_losses_pct"
# Optional "YYYY-MM-DD": the plane produces from this local day on (history and live).
CONF_PLANE_START = "start_date"

DEFAULT_LOSSES_PCT = 14.0
DEFAULT_TEMP_COEF_PCT = -0.37
DEFAULT_CALIBRATION = 1.0
# Together these give the same total as the simple 14 %: 0.90 · 0.985 · 0.97 = 0.86.
DEFAULT_OTHER_LOSSES_PCT = 10.0
DEFAULT_FIRST_YEAR_LOSS_PCT = 1.5
DEFAULT_EURO_EFF_PCT = 97.0
DEFAULT_ANNUAL_LOSS_PCT = 0.4
DEFAULT_NOCT = 45.0
DEFAULT_AZIMUTH = 180.0
# 100 %: the default 14 % plane losses (PVGIS) already include the inverter.
DEFAULT_INVERTER_EFF_PCT = 100.0
DEFAULT_EXPORT_LIMIT_PCT = 60.0

# Timing
CALC_INTERVAL = timedelta(seconds=10)
WEATHER_REFRESH = timedelta(minutes=15)
WEATHER_MAX_AGE = timedelta(minutes=60)
MAX_GAP_S = 300.0
MAX_GAPS_KEPT = 50

ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0)"
OPEN_METEO_TERMS_URL = "https://open-meteo.com/en/terms"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
# Irradiance of the history: measured by satellite, about two days behind.
OPEN_METEO_SATELLITE_URL = "https://satellite-api.open-meteo.com/v1/archive"
OPEN_METEO_SATELLITE_MODEL = "eumetsat_sarah3"
# The forecast API serves at most 92 past days; the archive lags a few days.
OPEN_METEO_MAX_PAST_DAYS = 92
# Back-fill waits until the live entities have their first hourly statistic.
HISTORY_RETRY = timedelta(minutes=20)
# After errors the wait doubles up to this, so that a long outage or a used-up limit costs few requests.
HISTORY_RETRY_MAX = timedelta(hours=12)
# A source that does not exist for this long is reported under Repairs.
SOURCE_MISSING_AFTER = timedelta(minutes=5)
