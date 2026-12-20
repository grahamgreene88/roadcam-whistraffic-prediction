# Sea-to-Sky Traffic Prediction

ML project to tell skiers when traffic builds on Highway 99 (Vancouver → Whistler) and where, so they can choose their own departure time. Non-commercial UBC student project for now; a public app is a possible later goal.

## Working conventions

- Show proposed changes (diff or snippet) before applying them to any file, and write nothing until Graham explicitly says to apply that change (e.g. "apply"). "Looks good" or "continue with the diffs" is not approval. This includes commands that rewrite tracked files (`uv lock`, `uv export`): show what they will change first.
- Store all timestamps in UTC. Convert to America/Vancouver only for display and feature engineering.
- Raw data is immutable: save sources exactly as received; parse into separate derived files.
- Every source has a licence or terms constraint (see below). Don't add a data source without checking its terms first.
- Never create, resize, power off or destroy cloud resources (droplets, buckets, tokens) yourself, and never write scripts or scheduled jobs that do so automatically. Graham makes those changes manually. Write instructions or scripts for him to review and run.
- Graham makes all git commits and pushes; suggest a commit message instead of committing.
- Never open or read any `.env` file (local or server), and never ask for secrets to be pasted into chat.
- **Time zone gotcha:** tzdata 2026e puts BC on permanent UTC−7 from November 2026 (no more PST/PDT switch). Always convert with `zoneinfo` ("America/Vancouver"); never hard-code an offset. `tests/test_timeutil.py` and `deploy/setup.sh` check the installed rules.
- **Environment:** uv with Python 3.12; dependency groups `logger`, `parse`, `ml`, `dev` in `pyproject.toml`, exact pins in `uv.lock`. The droplet installs only `--no-default-groups --group logger`. Locally, `.env` sits at the repo root (git-ignored) with `HEALTHCHECK_URL_WEBCAMS` blank so local runs never ping the production check.

## Problem definition (decided)

- **Question answered:** when does northbound traffic start, and where along the corridor?
- **Target:** probability that each camera site is congested in each 15-minute slot (northbound, mornings). Onset time per site is derived from that curve. This handles days with no traffic and days where traffic clears and rebuilds.
- **Prediction horizon:** day-ahead. The prediction is made the evening before (about 8 p.m.).
- **Feature rule:** every feature must be known by the prediction time. Same-day snow reports, same-day observations and live incidents are not valid features. Unplanned incidents can be used to explain outliers, not as inputs.
- **Possible extension:** afternoon southbound return trip (same cameras).

## Labels: webcam-based congestion (open design work)

- Congestion will be measured from DriveBC webcam images, which update about every 15 minutes.
- Planned approach: a pretrained vehicle detector (e.g. YOLO) counts vehicles inside a hand-drawn region of interest per camera view covering the northbound lane(s). Density (vehicle spacing) is the proxy for congestion.
- Hand-label a few hundred images (free-flowing / heavy / queued) to validate the detector, especially at night and in snow.
- **Open questions:** exact definition of "congested"; detector performance on low-resolution rural images in darkness (December sunrise is around 8:00, ski traffic often starts earlier) and in snow; which views are usable; camera gap between Horseshoe Bay and Lions Bay (about 10 km).
- **Night images (checked Dec 2026):** lit sites such as Lions Bay are usable at night; unlit Culliton (camera 689) is too dark to count vehicles.

## Data sources

### Logging now (no public archive: missed days are lost)

| Source | Licence / terms | Notes |
|---|---|---|
| DriveBC webcams, 49 views at 22 sites (`sea_to_sky_cameras.csv`) | Open Government Licence – BC; the DataBC "BC HighwayCams" record says it covers the images | Images deleted after 24 h. Image URL in `links_imageURL` (`https://www.drivebc.ca/images/<id>.jpg`). Attribution: "Contains information licensed under the Open Government Licence – British Columbia." Contact: cameraprogram@gov.bc.ca |
| Environment Canada citypage forecasts: Whistler `s0000078`, Squamish `s0000323`, Vancouver `s0000141` | ECCC Data Server End-use Licence (commercial use allowed, attribution "Data Source: Environment and Climate Change Canada") | Files: `https://dd.weather.gc.ca/{YYYYMMDD}/WXO-DD/citypage_weather/BC/{HH}/` (`today/` = current UTC day), one uniquely named file per issue, e.g. `20261219T010028.983Z_MSC_CitypageWeather_s0000078_en.xml`; skip `_fr.xml`. Kept 30 days (checked Dec 2026). Usage policy: AMQP (`sr3`), not polling listings; subtopics need the `*.WXO-DD.` prefix. ECCC notice (Jan 2026): citypage_weather will be retired (no date) and its alerts may be incomplete. Research feature only, not a production dependency; take warnings from CAP-XML. Docs moved to `eccc-msc.github.io/open-data/en/…`. |
| Whistler Blackcomb snow report | Vail Resorts website terms: personal, non-commercial use only, no redistribution. robots.txt allows the page (`Allow: /`). | Once a day only. Private use; ask Whistler Blackcomb for permission before publishing figures or using them in an app. |

### Available later (already archived)

- **Open-Meteo forecasts:** Previous Runs has GEM HRDPS Continental archived from Feb 2024; HRDPS West only from Dec 2025, with gaps. Plan: Single Runs API, HRDPS Continental, the 18 UTC run of the prediction day (available well before 8 p.m. Pacific); add a once-a-day fetch of that run's full forecast to R2, because Single Runs retention is undocumented. The Historical Forecast API is only for "what already fell" features, never as a forecast. Free for non-commercial use; check licence before any app.
- **Historical DriveBC Events (2006–2025):** one CSV per year on the BC Data Catalogue, OGL-BC, updated annually. Use for planned closures and for explaining outliers.
- **Historical weather observations:** Environment Canada stations near Whistler, or Open-Meteo Historical Weather API (ERA5 reanalysis; note it disagreed strongly with GEM on a mountain storm, so pick one source per feature and keep it).
- **Calendar features:** BC and Washington holidays, long weekends, school breaks (BC spring break, WA mid-winter break), US Thanksgiving, Lunar New Year, Whistler events, Epic Pass blackout dates.

### Ruled out (don't suggest these)

- Mapbox, Google, Apple routing APIs: terms prohibit storing results, automated queries and/or ML training.
- TomTom and HERE trials: evaluation-only licences. A negotiated academic licence is the only route.
- BC MoT Traffic Data Program: only daily totals at one site (Cheekye); confirmed no finer data.
- OpenSnow, snow-forecast.com: commercial; not pursued.

## Logger requirements

Run in the cloud, not on a laptop. Expected volume: about 5,000 unique images a day, roughly 35 GB a season.

1. **Webcams:** read `config/sea_to_sky_cameras.csv`; poll every 14 minutes (changed from 5 in Dec 2026 after the DriveBC camera program manager said polling more often than every 15 minutes isn't worthwhile; 14 leaves 1 minute of slack for timing jitter so 15-minute cameras aren't skipped; cameras update unsynchronised, every 5–15 minutes; see note below); skip an image whose hash matches that camera's previous image; save raw JPEG as `{camera_id}/{UTC timestamp}.jpg`; record response headers in a metadata log; log failed or stale fetches and continue.
   - **Image time:** DriveBC sends no `Last-Modified`. Its nginx `ETag` is `"<mtime hex>-<size hex>"`, the file write time, which the logger decodes as `image_mtime`. The capture time printed on the image is about 2 minutes earlier.
   - **Duplicates are expected in `raw/webcams/`:** the same image can be stored under two keys (the Dec 2026 Mac stopgap, a rebuilt droplet's empty dedup state, a future migration). Never delete them from `raw/`; the derived image index must always dedupe on `(camera_id, sha256)`, keeping the earliest fetch.
   - **Update interval (observed 26 Nov 2026):** Vancouver cameras 17, 18, 19 published a new image every 5 minutes; rural camera 689's image was about 14 minutes old. Measure per-camera intervals from the metadata log after the first day. With a 14-minute poll, volume is about 5,000 images a day; views that update every 5 minutes keep only about one image in three. Revisit the interval once per-camera update intervals are measured.
2. **ECCC forecasts:** subscribe via AMQP to new citypage files for the three site codes (English XML); save every issued file unchanged.
3. **Snow report:** once a day, early morning; save raw HTML; parse overnight, 24 h and 48 h snowfall, base depth, lifts and terrain open into CSV. If the page loads its data from a separate endpoint, report the path before using it, and check it against robots.txt.
4. **All sources:** User-Agent identifying the project with a contact email; a daily heartbeat that alerts if any source has gone quiet for several hours. Test the alert by stopping a logger deliberately.

## Deployment (decided Nov 2026)

Chosen for low bill risk and fast setup. A move to AWS may happen after the ski season, so everything must stay portable (see below). Expected cost: about $6–7/month while running (droplet $6, R2 under $1).

### Compute: one DigitalOcean droplet

- Basic droplet, 1 GiB RAM / 1 vCPU / 25 GiB SSD ($6/month), Ubuntu LTS. Chosen over the $4 / 512 MiB plan for memory headroom: an out-of-memory kill means missed images that can't be recollected.
- **Region: SFO2 (Dec 2026).** The first droplet, in Toronto (167.99.178.171, destroyed 14 Dec 2026), couldn't connect to www.drivebc.ca: TCP connections to 142.34.229.4:443 timed out, blocked by DriveBC's network for unknown reasons. The webcam logger runs on the SFO2 droplet (167.71.157.41).
- **Server layout (set by `deploy/setup.sh`):** admin login `grahamg` (SSH key + sudo; root login is disabled), service user `whistler`, code at `/opt/whistler-traffic` (git clone), secrets at `/etc/whistler-traffic/.env` (root-only, mode 600), runtime data at `/var/lib/whistler-traffic` (`buffer/` and `state/` for webcams; `eccc/{incoming,buffer,sr3}/` for ECCC, kept out of `buffer/` because the webcam logger uploads everything in it), units `whistler-webcams` and `whistler-eccc`. Logs: `sudo journalctl -u whistler-webcams` (or `-u whistler-eccc`).
- **DriveBC request rate:** poll every 14 minutes (DriveBC asked for roughly 15 at the shortest; 14 avoids missing an image when a camera updates just after a poll), with requests within a cycle spaced by `CAMERA_FETCH_GAP_SECONDS` (default 1 s) rather than sent in a burst.
- Add a 1 GB swap file in the setup script as a safety margin (e.g. during `pip install`).
- Three logger processes, each a systemd unit with `Restart=always`: webcams, ECCC (persistent AMQP subscription), snow report (systemd timer, once a day).
- No serverless: the ECCC AMQP subscription needs a long-lived connection.
- **sr3 gotchas (checked Dec 2026, sr3 3.3.1):** needs `metpx-sr3[amqp]` plus `paramiko`; `expire` must precede `subtopic`; accept patterns are matched against `<url>:<sundew_extension>`, so don't anchor on `\.xml$`; notifications lag the file by ~6 min.
- **No Docker for now (decided Nov 2026):** plain systemd units plus a Python virtual environment, to get logging running as fast as possible. Containerizing (Docker Compose, one service per logger) is deferred until after the season, e.g. before an AWS move. Don't introduce Docker without asking.
- Write each file to a local buffer directory first, then upload to storage and delete locally only after a confirmed upload. Retry failed uploads, so a storage or network outage doesn't lose images.
- No droplet backups: the droplet holds no irreplaceable state (data is in R2, setup is a script).
- **Off-season (manual, Graham's decision):** the droplet runs until Graham decides otherwise. Nothing destroys or stops it automatically. Option to consider after the season: destroy it by hand to stop billing (a powered-off droplet is still billed) and rebuild it from the setup script before the next season. Before any teardown, confirm the buffer directory is empty and all data is in R2. Always keep the R2 bucket.

### Storage: Cloudflare R2

- One **private** bucket. Never make it public.
- Access only through `boto3` using standard S3 API calls (`put_object`, `get_object`, etc.).
- Key prefixes by source: `raw/webcams/{camera_id}/{UTC timestamp}.jpg`, `raw/eccc/...`, `raw/snow/...`; metadata logs under `logs/`. Derived and parsed files go under a separate prefix, never mixed into `raw/`.
- **Don't list the bucket in the logging loop.** List operations are billed as Class A operations. Keep each camera's last image hash in local state on the droplet for deduplication.
- Raw data can't be recollected: turn on a periodic copy to a second location (e.g. `rclone` to local or external storage).

### Monitoring

- Heartbeat through an external dead-man's-switch service (e.g. healthchecks.io), not a monitor on the same droplet, so a dead droplet still triggers an alert. Each logger pings on success; alert if pings stop.
- Check memory (`free -h`) and disk after the first day of running.

### Security

- SSH key login only; disable password and root login.
- Firewall: allow inbound SSH only. Loggers make outbound requests only.
- R2 API token scoped to this one bucket, read/write only.
- Secrets live in a `.env` file on the server. `.env` is in `.gitignore` from the first commit; never commit credentials.
- Set a billing alert on both DigitalOcean and Cloudflare.

### Portability rules (keep a later AWS move to an afternoon)

- Every provider-specific value comes from environment variables: storage endpoint URL, bucket name, credentials, heartbeat URLs. Never hard-code them.
- No R2-only features (Workers, bindings). Plain S3 API only, so switching to S3 is an endpoint and credential change.
- Server setup is a script in the repo (packages, swap, Python environment, systemd units, firewall), so a new machine can be built from scratch. No manual server configuration.
- Object key layout is provider-independent (above).
- **Keep it container-ready:** all runtime state (upload buffer, per-camera dedup hashes, `sr3` state) lives under one data directory set by an environment variable (e.g. `DATA_DIR`), and dependencies are pinned in `requirements.txt`. This keeps a later move to Docker small.
- **Migrating:** not during peak season. Run old and new loggers in parallel for at least a day, confirm both are writing, then shut down the old one. Copy existing data with `rclone sync` (R2 has no egress fees). Keeping storage on R2 with compute on AWS is also an acceptable end state.
  - Exception (Graham's choice, Dec 2026): the Mac stopgap → SFO2 move used stop-then-start with a gap of a few minutes and no parallel run. Ask Graham which approach to use for any future move.

## Status (updated 18 Dec 2026)

- **Webcam logger:** live on the SFO2 droplet since 14 Dec 2026 (~21:08 UTC). Before that, a stopgap on Graham's Mac uploaded to the same bucket; it was stopped at cutover.
- **Next, in priority order:**
  1. ECCC citypage logger via `sr3` (in progress; the Datamart keeps 30 days).
  2. Whistler Blackcomb snow report logger (not built yet; next after ECCC).
  3. Open-Meteo daily Single Runs fetch (HRDPS Continental, 18 UTC run) to R2.
  4. Measure per-camera update intervals from `logs/webcams/` and revisit the 14-minute poll.
  5. `rclone` second copy of the R2 bucket.
  6. Contact email: switch `CONTACT_EMAIL` from the plus-address to a dedicated forwarding account.
