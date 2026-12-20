# Deploying the loggers

Cloud resources are created and changed by hand only. `setup.sh` configures a droplet that
already exists; it never creates, resizes or destroys anything.

## 1. Create the resources (manual)

**DigitalOcean**
- Droplet: Ubuntu 24.04 LTS, Basic, 1 GiB / 1 vCPU / 25 GiB ($6/month), SFO2 region
  (Toronto was blocked by DriveBC's network; see CLAUDE.md), your SSH key, backups off.
- Billing alert (Settings → Billing).

**Cloudflare R2**
- Create one bucket. Leave public access **off**.
- Create an R2 API token: *Object Read & Write*, applied to **this bucket only**.
  Note the Access Key ID, Secret Access Key and the S3 endpoint
  (`https://<account_id>.r2.cloudflarestorage.com`).
- Billing alert / budget notification.

**healthchecks.io**
- Check `webcams`: period 14 minutes, grace 30 minutes, email notification. Copy the ping URL.
- Check `eccc`: period 3 hours, grace 1 hour (ECCC issues at least hourly; the logger pings
  after each successful upload). Copy the ping URL.

## 2. Set up the droplet

```bash
ssh root@<droplet-ip>
git clone https://github.com/grahamgreene88/roadcam-whistraffic-prediction.git /opt/whistler-traffic
bash /opt/whistler-traffic/deploy/setup.sh      # creates /etc/whistler-traffic/.env, then stops
nano /etc/whistler-traffic/.env                 # fill in every value
bash /opt/whistler-traffic/deploy/setup.sh      # second run starts the logger
```

**Before closing the root session**, open a second terminal and check:

```bash
ssh grahamg@<droplet-ip>
sudo -v
```

After the first run, root SSH login is disabled; use `grahamg` with `sudo` from then on.

## 3. Check it works

- `journalctl -u whistler-webcams -f`: watch the first cycle (about 1 minute; then one every 14 minutes).
- `journalctl -u whistler-eccc -f`: the queue binds within seconds; gap recovery starts after
  60 s and the first run backfills up to 30 days (roughly 1.5 hours at 1 request a second);
  new issues arrive about 6 minutes after ECCC publishes them, at least hourly.
- Cloudflare dashboard: objects appear under `raw/webcams/`, `logs/webcams/` and `raw/eccc/`.
- healthchecks.io: both checks turn green.
- Next day: `free -h` and `df -h`.
- Alert test: `sudo systemctl stop whistler-webcams`, wait for the healthchecks email
  (about 45 minutes), then `sudo systemctl start whistler-webcams`.
- ECCC alert test: `sudo systemctl stop whistler-eccc`, wait for the email (up to about
  4 hours after the last ping), then `sudo systemctl start whistler-eccc`. Nothing is lost:
  the AMQP queue keeps notifications for 1 day and gap recovery fills anything older.

## Adding a variable to `.env`

`setup.sh` creates `/etc/whistler-traffic/.env` only once. When `.env.example` gains a
variable (e.g. `HEALTHCHECK_URL_ECCC`), add it by hand: `sudo nano /etc/whistler-traffic/.env`.

## ECCC: foreground run and queue cleanup

Both use `systemd-run`, which runs as `whistler` with the server's `.env`, like the unit does:

```bash
ECCC='sudo systemd-run --pty --wait --collect --uid=whistler --gid=whistler
  -p EnvironmentFile=/etc/whistler-traffic/.env -p StateDirectory=whistler-traffic
  /opt/whistler-traffic/.venv/bin/python -m whistler_traffic.logger.eccc'
$ECCC              # foreground run; Ctrl-C to stop
$ECCC cleanup      # delete the queue on ECCC's broker
```

The queue expires 1 day after the last connection. Its expiry can't be changed in place: after
editing `expire` in `config/sr3/subscribe/eccc.conf`, stop the unit, run `$ECCC cleanup`, then
start the unit again.

## Updating

```bash
cd /opt/whistler-traffic && sudo git pull && sudo bash deploy/setup.sh
```

## Before any teardown (manual decision)

Confirm the buffers are empty (`sudo find /var/lib/whistler-traffic/buffer
/var/lib/whistler-traffic/eccc/buffer /var/lib/whistler-traffic/eccc/incoming -type f | wc -l`
shows 0) and all data is in R2. Always keep the R2 bucket. Stop `whistler-eccc` and run `$ECCC cleanup`
(above) so ECCC's broker doesn't keep the queue for a day.
