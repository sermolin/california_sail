````markdown
# Code Review — Core Forecast Path

**Scope:** `app/domain/scoring.py`, `app/domain/normalize.py`, `app/services/forecast_service.py`,
`app/infra/forecast_cache.py`, `app/infra/open_meteo_client.py`, `app/api/main.py`,
`app/mcp/tools.py` (forecast entry point only).

**Not reviewed:** UI (`app/ui`, `app/viz`), bot/Slack formatters, NL agent, eval harness, tests.

**Severity key:**
- **Important**: affects correctness, safety, or security; fix before relying on output.
- **Nit**: worth fixing, low risk.
- **Pre-existing / design**: known trade-off or wider architectural point.

Line numbers refer to the code at the time of review.

---

## Summary

The code is well organized: clear layers (domain / infra / services), a clean cache abstraction,
and scoring that is easy to follow. The main problems are:

1. The "current" score and verdict describe midnight to 6 am, not the next 6 hours.
2. Missing data is scored as safe, so a partial API response can pass the safety gates.
3. The Telegram webhook doesn't check where requests come from.

---

## Important

### 1. The "current" score averages midnight to 6 am, not the next 6 hours
**File:** `app/services/forecast_service.py:132`

```python
now_score = float(df_hourly["sailability"].iloc[:6].mean())
```

`fetch_forecast` (`app/infra/open_meteo_client.py:46-52`) requests `forecast_days` with no start
time. Open-Meteo therefore returns data from 00:00 local time today. So `current_sailability` and
the GO / MAYBE / NO-GO `verdict` (line 139) always describe the early morning. The MCP docs
describe this value as "the next ~6 hours" (`app/mcp/tools.py:170`), and both bots show it.

**Fix:** filter for `timestamp >= now` in the region's timezone before taking the first 6 rows.
Apply the same filter before `best_windows` (line 130) so it doesn't recommend hours that have
already passed.

### 2. Missing data passes the safety gates
Each step below fills a gap with a "safe" value:

- `app/infra/open_meteo_client.py:29`: the validator only requires `wind_speed_10m` and
  `temperature_2m`, not `wind_gusts_10m` or `visibility`.
- `app/domain/normalize.py:49`, `:59`: missing gusts become 0, and missing visibility
  becomes 10,000 m.
- `app/domain/scoring.py:155`, `:156`, `:164` do the same again with `fillna`. Missing wave
  height becomes 0 m. This also covers hours where the marine left-join
  (`normalize.py:181`) finds no match.

Together, a partial API response can produce `gates_passed=True` and a GO, even for the
`school` profile.

**Fix:** treat missing data as unknown, not safe. At minimum, gusts could fall back to
`wind_kt × gust factor`, and missing visibility or waves could be counted as a failed gate
(or flagged as low confidence).

### 3. The Telegram webhook doesn't check where requests come from
**File:** `app/api/main.py:81-85`, `:145-159`

`set_webhook` is called without `secret_token`, and the handler doesn't check the
`X-Telegram-Bot-Api-Secret-Token` header. Anyone who learns the Cloud Run URL can send fake
updates. That means arbitrary commands run as the bot, each triggering outbound API calls.

**Fix:** pass a secret (from Secret Manager) to `set_webhook` and return 403 when the header
doesn't match.

### 4. The top 3 "best windows" are usually near-duplicates
**File:** `app/domain/scoring.py:225-230`

Every sliding 3-hour window is ranked, and the top 3 are taken without removing overlaps. One
good afternoon typically produces 13:00–15:00, 14:00–16:00 and 12:00–14:00. The loop also
doesn't check that timestamps are consecutive, so a window can span a gap in the data.

**Fix:** pick windows greedily and skip any that overlap one already chosen. Skip any window
whose timestamps aren't consecutive hours.

---

## Nit

### 5. Missing wind direction becomes 0° (north), and a missing column crashes
**File:** `app/domain/scoring.py:186`

When wind direction is NaN, it's set to 0°. That can add or hide a wind-against-tide penalty
purely because of a data gap. Also, `wind_dir_deg` is listed as optional in the docstring
(line 135), but this line raises a `KeyError` if the column is absent.

**Fix:** give rows with unknown direction no penalty, and handle the missing column.

### 6. `TTLForecastCache` ignores its `ttl` argument, and simultaneous cache misses all fetch
**File:** `app/infra/forecast_cache.py:64-83`

The docstring admits the `ttl` parameter does nothing. Separately, the lock is released before
`compute()` runs. Concurrent misses on the same key (e.g. several bot users asking about
`city-front`) each trigger a full 4-API fetch.

**Fix:** a per-key lock or a pending-result map so concurrent misses share one fetch. Either
honour `ttl` or remove the parameter.

### 7. Streamlit is imported in the API and MCP process anyway
**File:** `app/services/forecast_service.py:23`, `:147`

The docstring at line 207 says "Streamlit is never imported on the hot path." In practice,
`forecast_service` imports `streamlit` at module level and calls `load_config()` when the
decorator is applied. So the API container needs Streamlit installed, and config is read once
at import time.

**Fix:** move `_st_get_zone_forecast` into a UI-only module.

### 8. The cache key leaves out some inputs
**File:** `app/services/forecast_service.py:223`

The key is `f"{zone_id}:{profile_id}:{days}"`. It doesn't include `forecast_timezone` or the
coordinates. Today's callers always derive those from `zone_id`, so it works, but a future
caller passing a different timezone would get stale results.

---

## Pre-existing / design

### 9. The MCP endpoint has no authentication
**File:** `app/api/main.py:164`

The `/mcp` mount is publicly reachable on Cloud Run with no auth. That may be intended, but
every forecast call fans out to external APIs. If this is public, consider adding a token or
Cloud Run IAM.

### 10. Tidal current speed is a rough guess
**File:** `app/domain/normalize.py:148-154`

Current speed is estimated as "rate of height change × 10", a rule of thumb tuned for SF Bay,
and it drives the wind-against-tide penalty in every region. It doesn't hold for Puget Sound.
It should be documented as a first approximation. The first row's rate is also always 0
because of `prepend=heights_arr[0]`.

---

## Suggested order of work

1. #1 (current score uses the wrong hours) and #2 (missing data scored as safe): both directly
   change the GO / NO-GO answer users see.
2. #3 (webhook secret): small change, closes an open endpoint.
3. #4 (overlapping best windows): user-visible quality.
4. Nits as convenient.
````

