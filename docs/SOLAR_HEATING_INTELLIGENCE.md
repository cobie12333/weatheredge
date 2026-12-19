# Solar Heating Intelligence

This feature extends WeatherEdge's existing collectors and stores data in the existing SQLite database.

## Data captured

The solar_capture collector requests hourly Open-Meteo forecasts for:
- shortwave_radiation (W/m²): hourly mean incoming shortwave solar radiation.
- cloud_cover (%): total cloud cover.
- temperature_2m (°C): forecast air temperature at 2 m.
- wind_speed_10m (km/h) and wind_direction_10m (degrees).

Forecasts are stored as time-stamped vintages in solar_forecast_multi, including fetch time and lead time. The collector does not overwrite historical vintages and drops forecast hours already in the past at fetch time.

These are gridded model forecasts, not measurements from an airport pyranometer. Radiation is one heating input, not a stand-alone maximum-temperature predictor. Wind/advection, cloud timing, moisture and boundary-layer mixing remain important.

## Run manually

    python -m weatheredge.solar_capture --model gfs_seamless --days 3

## Dashboard

    python -m weatheredge.solar_dashboard

Open http://127.0.0.1:8421. The dashboard shows the latest forecast vintage, a 48-hour radiation/temperature profile and hourly forecast rows. It is read-only and places no orders.

## Service integration

The standard python -m weatheredge.go_live launcher supervises the collector through live_runner and starts the solar dashboard on port 8421. The collector refreshes on the same six-hour cadence as the existing forecast-vintage collector.

## Validation

    python -m unittest tests.test_solar_capture -v

Before using this feature for market decisions, verify live API responses and collect enough archived vintages to evaluate whether radiation and cloud features improve out-of-sample maximum-temperature forecasts.
