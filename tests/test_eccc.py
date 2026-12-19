import hashlib
import re
from datetime import UTC, datetime

import httpx
import pytest

from whistler_traffic.http import make_client
from whistler_traffic.logger.eccc_flowcb import (
    Archiver,
    hours_to_check,
    listing_names,
    mask_filter,
)

ACCEPT = r".*_MSC_CitypageWeather_(s0000078|s0000323|s0000141)_en\.xml(:.*)?$"
WHISTLER = "20261219T170101.399Z_MSC_CitypageWeather_s0000078_en.xml"
SQUAMISH = "20261219T170053.130Z_MSC_CitypageWeather_s0000323_en.xml"
TEMPLATE = "https://dd.test/{date}/WXO-DD/citypage_weather/BC/{hour}/"
NOW = datetime(2026, 12, 19, 17, 30, tzinfo=UTC)


def sr3_masks(*specs):
    """Same tuple layout as sarracenia.config masks: pattern, dir, fn, regex, accepting, ..."""
    return [(p, "/d", None, re.compile(p), acc, False, 0, False, "/", []) for p, acc in specs]


ACCEPTS = mask_filter(sr3_masks((ACCEPT, True), (".*", False)), accept_unmatched=False)


class FakeS3:
    def __init__(self, existing=()):
        self.objects = dict.fromkeys(existing, b"")
        self.heads = 0

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body
        return {"ETag": f'"{hashlib.md5(Body).hexdigest()}"'}

    def head_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        self.heads += 1
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}


def make_archiver(tmp_path, transport=None, s3=None):
    from whistler_traffic.storage import Uploader

    handler = transport or (lambda req: httpx.Response(404))
    client = make_client("test@example.com", transport=httpx.MockTransport(handler))
    return Archiver(
        tmp_path,
        Uploader(s3 or FakeS3(), "bkt"),
        client,
        r"_(s\d{7})_",
        "raw/eccc",
        None,
        sleep=lambda s: None,
    )


def test_sr3_url_with_sundew_extension_is_accepted():
    url = f"https://dd1.weather.gc.ca/20261219/WXO-DD/citypage_weather/BC/17/{WHISTLER}"
    assert ACCEPTS(url + ":DMS:CMC:WXO-CITYPAGE_WEATHER-1.2:XML:bc:")
    assert ACCEPTS(url)  # gap recovery URLs have no extension
    assert not ACCEPTS(url.replace("_en.xml", "_fr.xml"))
    assert not ACCEPTS(url.replace("s0000078", "s0000757"))
    # the anchored pattern from the first draft rejects everything sr3 sends
    anchored = mask_filter(sr3_masks((ACCEPT.replace("(:.*)?", ""), True), (".*", False)), False)
    assert not anchored(url + ":DMS:CMC:WXO-CITYPAGE_WEATHER-1.2:XML:bc:")


def test_listing_names_and_key():
    html = f'<a href="?C=N;O=D">Name</a><a href="/today/">Parent</a><a href="{WHISTLER}">x</a>'
    assert listing_names(html) == [WHISTLER]


def test_hours_to_check_skips_reconciled():
    hours = hours_to_check(NOW, 1, done={"20261219/16"})
    assert hours[0] == datetime(2026, 12, 18, 17, tzinfo=UTC)
    assert hours[-1] == datetime(2026, 12, 19, 17, tzinfo=UTC)
    assert len(hours) == 24  # 25 whole hours minus one done


def test_archive_moves_unchanged_then_dedupes(tmp_path):
    a = make_archiver(tmp_path)
    assert a.key_for(WHISTLER) == f"raw/eccc/s0000078/{WHISTLER}"
    src = a.incoming / WHISTLER
    src.write_bytes(b"<xml/>")
    assert a.archive_file(src) == "buffered"
    [(key, path)] = a.buffer.pending()
    assert key == f"raw/eccc/s0000078/{WHISTLER}" and path.read_bytes() == b"<xml/>"
    src.write_bytes(b"<xml/>")  # same issue delivered again
    assert a.archive_file(src) == "duplicate" and not src.exists()


def test_drain_pings_only_after_full_success(tmp_path, monkeypatch):
    pinged = []
    monkeypatch.setattr("whistler_traffic.logger.eccc_flowcb.ping", lambda c, u: pinged.append(u))
    a = make_archiver(tmp_path)
    assert a.drain() == (0, 0) and pinged == []  # nothing to upload: no ping
    (a.incoming / WHISTLER).write_bytes(b"<xml/>")
    a.sweep_incoming()
    assert a.drain() == (1, 0) and len(pinged) == 1
    assert a.buffer.pending() == []


def test_drain_backs_off_after_failure(tmp_path):
    class DownS3(FakeS3):
        def put_object(self, **kw):
            raise ConnectionError("R2 down")

    a = make_archiver(tmp_path, s3=DownS3())
    t = [1000.0]
    a.clock = lambda: t[0]
    (a.incoming / WHISTLER).write_bytes(b"<xml/>")
    a.sweep_incoming()
    assert a.drain() == (0, 1)
    assert a.drain() == (0, 0)  # within 60 s: no attempt
    t[0] += 61
    assert a.drain() == (0, 1)  # retried after the back-off
    assert len(a.buffer.pending()) == 1  # never lost


def test_recover_fetches_missing_skips_r2_and_marks_settled_hours(tmp_path):
    requests = []

    def datamart(req):
        requests.append(str(req.url))
        path = req.url.path
        if path.endswith("/BC/17/"):
            body = "".join(
                f'<a href="{n}">'
                for n in (WHISTLER, SQUAMISH, WHISTLER.replace("_en", "_fr"), "x_s0000757_en.xml")
            )
            return httpx.Response(200, text=body)
        if path.endswith(".xml"):
            return httpx.Response(200, content=b"<xml>" + path.encode() + b"</xml>")
        if path.endswith("/BC/15/"):
            return httpx.Response(200, text="")
        return httpx.Response(404)

    s3 = FakeS3(existing=[f"raw/eccc/s0000323/{SQUAMISH}"])
    a = make_archiver(tmp_path, datamart, s3)
    counts = a.recover(TEMPLATE, 1, ACCEPTS, now=NOW)
    assert counts["fetched"] == 1 and counts["already_in_r2"] == 1 and counts["errors"] == 0
    [(key, _)] = a.buffer.pending()
    assert key == f"raw/eccc/s0000078/{WHISTLER}"
    assert not any("_fr" in r or "s0000757" in r for r in requests)
    hours = a.state.data["hours"]
    assert "20261219/15" in hours  # settled and listed
    assert "20261219/17" not in hours  # current hour: check again next start
    assert "20261219/16" not in hours  # 404: not marked

    # second start: nothing refetched, no R2 lookups, settled hour not listed again
    requests.clear()
    s3.heads = 0
    again = a.recover(TEMPLATE, 1, ACCEPTS, now=NOW)
    assert again["fetched"] == 0 and s3.heads == 0
    assert not any("/BC/15/" in r for r in requests)


@pytest.mark.parametrize("crash_left_file", [True, False])
def test_recover_tolerates_file_already_buffered(tmp_path, crash_left_file):
    def datamart(req):
        if req.url.path.endswith("/BC/17/"):
            return httpx.Response(200, text=f'<a href="{WHISTLER}">')
        if req.url.path.endswith(".xml"):
            return httpx.Response(200, content=b"<xml/>")
        return httpx.Response(404)

    a = make_archiver(tmp_path, datamart)
    if crash_left_file:
        a.buffer.put(f"raw/eccc/s0000078/{WHISTLER}", b"<xml/>")
    counts = a.recover(TEMPLATE, 0, ACCEPTS, now=NOW)
    assert counts["fetched"] == (0 if crash_left_file else 1)
    assert WHISTLER in a.state.data["files"] and len(a.buffer.pending()) == 1


def test_prune_drops_old_entries(tmp_path):
    a = make_archiver(tmp_path)
    a.state.data["files"] = {"old.xml": "2026-10-01T00:00:00Z", "new.xml": "2026-12-19T00:00:00Z"}
    a.state.data["hours"] = {"20261001/00": "x", "20261219/10": "x"}
    a._prune(NOW, 30)
    assert list(a.state.data["files"]) == ["new.xml"]
    assert list(a.state.data["hours"]) == ["20261219/10"]
