"""sr3 flow callback for the ECCC logger: archive each downloaded file to R2, unchanged.

- after_work: move each finished download into the ECCC upload buffer as
  {ecccKeyPrefix}/{site}/{original filename}, upload, ping the heartbeat.
- on_housekeeping (every `housekeeping` interval): retry anything still buffered.
- on_start: one-off gap recovery in a background thread. Lists the Datamart hour directories
  still online (ecccRecoverDays) and fetches matching files we don't have. Never repeated:
  ECCC's usage policy asks for AMQP, not polling of directory listings.

"Have we got it?" never lists the bucket: local state/eccc_seen.json records every filename
we stored; for a filename missing from it (e.g. a rebuilt droplet) we HEAD that one key.
Only sr3's main thread uploads, so two drains never race over the same buffered file.
"""

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path

from whistler_traffic.config import Settings
from whistler_traffic.http import make_client, ping
from whistler_traffic.logger.eccc import eccc_dirs
from whistler_traffic.storage import Buffer, JsonState, Uploader
from whistler_traffic.timeutil import iso_utc, utc_now

try:  # sr3 is in the logger group only; the core logic below is testable without it
    from sarracenia.flowcb import FlowCB
except ImportError:  # pragma: no cover
    FlowCB = object

log = logging.getLogger(__name__)

RECOVER_GAP_SECONDS = 1.0  # pause between Datamart requests during gap recovery
HOUR_SETTLED = timedelta(hours=2)  # an hour directory this old gets no more files
SEEN_KEEP = timedelta(days=35)  # longer than the Datamart's 30-day retention
# on_start runs before sr3 binds the queue (seen in testing): wait so that every file is either
# already listed on the Datamart or still to be announced on the bound queue
RECOVER_START_DELAY_SECONDS = 60
UPLOAD_RETRY_SECONDS = 60  # after a failed upload, don't retry on every message batch
_HREF = re.compile(r'href="([^"/?#]+)"')


def mask_filter(masks: list, accept_unmatched: bool) -> Callable[[str], bool]:
    """Apply sr3's accept/reject masks exactly as sr3 does: the first matching mask decides."""

    def accepts(url: str) -> bool:
        for mask in masks:
            pattern, regex, accepting = mask[0], mask[3], mask[4]
            if pattern == ".*" or regex.match(url):
                return accepting
        return accept_unmatched

    return accepts


def listing_names(html: str) -> list[str]:
    """File names linked from an Apache-style directory index."""
    return [n for n in _HREF.findall(html) if not n.startswith(".")]


def hours_to_check(now: datetime, days: int, done: Iterable[str]) -> list[datetime]:
    """Whole UTC hours from `days` ago to now, oldest first, minus hours already reconciled."""
    done = set(done)
    end = now.replace(minute=0, second=0, microsecond=0)
    hour, out = end - timedelta(days=days), []
    while hour <= end:
        if hour.strftime("%Y%m%d/%H") not in done:
            out.append(hour)
        hour += timedelta(hours=1)
    return out


class Archiver:
    """Everything except the sr3 plumbing."""

    def __init__(
        self,
        data_dir: Path,
        uploader,
        client,
        site_regex: str,
        key_prefix: str,
        healthcheck_url: str | None,
        sleep=time.sleep,
    ):
        dirs = eccc_dirs(data_dir)
        self.incoming = dirs["incoming"]
        self.incoming.mkdir(parents=True, exist_ok=True)
        self.buffer = Buffer(dirs["buffer"])
        self.state = JsonState(dirs["state"] / "eccc_seen.json")
        self.state.data.setdefault("files", {})  # filename -> when we first stored it (UTC)
        self.state.data.setdefault("hours", {})  # "YYYYMMDD/HH" -> when it was reconciled
        self.uploader, self.client = uploader, client
        self.site_re = re.compile(site_regex)
        self.key_prefix = key_prefix.strip("/")
        self.healthcheck_url = healthcheck_url
        self.sleep = sleep
        self.clock = time.monotonic
        self._retry_at = 0.0  # no upload attempts before this (monotonic seconds)
        self.lock = threading.Lock()

    def key_for(self, name: str) -> str | None:
        m = self.site_re.search(name)
        return f"{self.key_prefix}/{m.group(1)}/{name}" if m else None

    def _seen(self, name: str) -> bool:
        return name in self.state.data["files"]

    def _mark(self, name: str) -> None:
        self.state.data["files"][name] = iso_utc(utc_now())

    def archive_file(self, path: Path) -> str:
        """Move a finished download into the upload buffer, bytes unchanged."""
        name = path.name
        key = self.key_for(name)
        if key is None:
            log.error("no site code in %s; left in %s", name, path.parent)
            return "no_site"
        with self.lock:
            dest = self.buffer.root / key
            if self._seen(name) or dest.exists():
                path.unlink()
                result = "duplicate"
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, dest)  # same filesystem: atomic, never a partial file
                result = "buffered"
            self._mark(name)
            self.state.save()
        log.info("%s %s", result, key)
        return result

    def sweep_incoming(self) -> None:
        """Files left in incoming/ by a crash between download and archive."""
        for p in sorted(self.incoming.glob("*")):
            if p.is_file() and not p.name.endswith((".tmp", ".part")):
                self.archive_file(p)

    def clear_partials(self) -> None:
        """A crash mid-write leaves *.part files; only this process writes in this buffer."""
        for p in self.buffer.root.rglob("*.part"):
            p.unlink()

    def drain(self) -> tuple[int, int]:
        """Upload buffered files (main thread only); heartbeat after a fully successful upload."""
        if self.clock() < self._retry_at:
            return 0, 0
        uploaded, failed = self.uploader.drain(self.buffer)
        if failed:
            self._retry_at = self.clock() + UPLOAD_RETRY_SECONDS
        if uploaded or failed:
            log.info(
                "uploaded %d, failed %d, still buffered %d",
                uploaded,
                failed,
                len(self.buffer.pending()),
            )
        if uploaded and not failed:
            ping(self.client, self.healthcheck_url)
        return uploaded, failed

    def recover(
        self,
        url_template: str,
        days: int,
        accepts: Callable[[str], bool],
        now: datetime | None = None,
    ) -> dict:
        """One-off startup gap recovery from the Datamart's dated hour directories."""
        now = now or utc_now()
        counts = {"listed": 0, "fetched": 0, "already_in_r2": 0, "errors": 0}
        for hour in hours_to_check(now, days, self.state.data["hours"]):
            label = hour.strftime("%Y%m%d/%H")
            url = url_template.format(date=hour.strftime("%Y%m%d"), hour=hour.strftime("%H"))
            ok = self._recover_dir(url, accepts, counts)
            with self.lock:
                if ok and now - hour >= HOUR_SETTLED:
                    self.state.data["hours"][label] = iso_utc(now)
                self.state.save()
        self._prune(now, days)
        log.info("gap recovery finished: %s", counts)
        return counts

    def _recover_dir(self, url: str, accepts, counts: dict) -> bool:
        try:
            resp = self.client.get(url)
        except Exception as exc:
            log.warning("listing %s failed: %r", url, exc)
            counts["errors"] += 1
            return False
        finally:
            self.sleep(RECOVER_GAP_SECONDS)
        if resp.status_code == 404:
            return False  # expired or not created yet; nothing to fetch
        if resp.status_code != 200:
            log.warning("listing %s: HTTP %d", url, resp.status_code)
            counts["errors"] += 1
            return False
        counts["listed"] += 1
        ok = True
        for name in listing_names(resp.text):
            if not accepts(url + name):
                continue
            with self.lock:
                if self._seen(name):
                    continue
            key = self.key_for(name)
            if key is None:
                continue
            try:
                in_r2 = self.uploader.exists(key)  # R2, not the Datamart: no pause needed
            except Exception as exc:
                log.warning("checking R2 for %s failed: %r", key, exc)
                counts["errors"] += 1
                ok = False
                continue
            if in_r2:
                counts["already_in_r2"] += 1
                with self.lock:
                    self._mark(name)
                continue
            try:
                file_resp = self.client.get(url + name)
                file_resp.raise_for_status()
            except Exception as exc:
                log.warning("recovering %s failed: %r", name, exc)
                counts["errors"] += 1
                ok = False
                continue
            finally:
                self.sleep(RECOVER_GAP_SECONDS)
            with self.lock:
                # the live subscriber may have got it meanwhile, or a crash left it buffered
                if not self._seen(name) and not (self.buffer.root / key).exists():
                    self.buffer.put(key, file_resp.content)
                    counts["fetched"] += 1
                self._mark(name)
        return ok

    def _prune(self, now: datetime, days: int) -> None:
        with self.lock:
            files_cut = iso_utc(now - SEEN_KEEP)
            hours_cut = (now - timedelta(days=days + 2)).strftime("%Y%m%d/%H")
            files, hours = self.state.data["files"], self.state.data["hours"]
            for name in [n for n, t in files.items() if t < files_cut]:
                del files[name]
            for label in [h for h in hours if h < hours_cut]:
                del hours[label]
            self.state.save()


class Archive(FlowCB):
    """sr3 entry points. Options come from config/sr3/subscribe/eccc.conf."""

    def __init__(self, options):
        super().__init__(options, log)
        self.o.add_option("ecccRecoverUrl", "str")
        self.o.add_option("ecccRecoverDays", "count", 30)
        self.o.add_option("ecccSiteRegex", "str", r"_(s\d{7})_")
        self.o.add_option("ecccKeyPrefix", "str", "raw/eccc")
        settings = Settings.from_env()
        self.client = make_client(settings.contact_email, timeout=60.0)
        self.archiver = Archiver(
            settings.data_dir,
            Uploader.from_settings(settings),
            self.client,
            self.o.ecccSiteRegex,
            self.o.ecccKeyPrefix,
            settings.healthcheck_eccc,
        )

    def on_start(self):
        self.archiver.clear_partials()
        self.archiver.sweep_incoming()
        self.archiver.drain()
        if not getattr(self.o, "ecccRecoverUrl", None):
            log.warning("ecccRecoverUrl not set; skipping gap recovery")
            return
        accepts = mask_filter(self.o.masks, getattr(self.o, "acceptUnmatched", False))
        threading.Thread(
            target=self._recover_safely,
            args=(self.o.ecccRecoverUrl, int(self.o.ecccRecoverDays), accepts),
            name="eccc-recover",
            daemon=True,
        ).start()

    def _recover_safely(self, url, days, accepts):
        try:
            time.sleep(RECOVER_START_DELAY_SECONDS)
            self.archiver.recover(url, days, accepts)
        except Exception:  # never take the live subscriber down
            log.exception("gap recovery crashed; the live subscription is unaffected")

    def after_work(self, worklist):
        for msg in worklist.ok:
            try:
                self.archiver.archive_file(Path(msg["new_dir"]) / msg["new_file"])
            except Exception:
                log.exception("archiving %s failed", msg.get("new_file"))
        self.archiver.drain()

    def on_housekeeping(self):
        self.archiver.drain()

    def on_stop(self):
        self.client.close()
