"""ECCC citypage logger: put all sr3 state under DATA_DIR, then run the sr3 subscriber.

The work happens in sr3 plus our flow callback (eccc_flowcb.Archive); this wrapper only
prepares directories and the sr3 config, then replaces itself with `sr3 foreground`.
Re-pointing to another product is a change to config/sr3/subscribe/eccc.conf only.

Run locally: uv run --group logger --env-file .env python -m whistler_traffic.logger.eccc
Delete the broker queue (e.g. before changing `expire` or a teardown): add the argument `cleanup`.
"""

import logging
import os
import shutil
import sys
from pathlib import Path

from whistler_traffic.config import REPO_ROOT, Settings

log = logging.getLogger("eccc")

SR3_CONFIG = REPO_ROOT / "config" / "sr3" / "subscribe" / "eccc.conf"
SR3_CONFIG_NAME = "subscribe/eccc"
# sr3 wants the broker password in credentials.conf, even for ECCC's public anonymous login
CREDENTIALS = "amqps://anonymous:anonymous@dd.weather.gc.ca/\n"


def eccc_dirs(data_dir: Path) -> dict[str, Path]:
    """All ECCC runtime paths. Kept out of buffer/, because the webcam logger uploads all of it."""
    root = data_dir / "eccc"
    return {
        "incoming": root / "incoming",  # sr3 downloads land here
        "buffer": root / "buffer",  # waiting for upload, laid out as object keys
        "sr3_config": root / "sr3" / "config",  # XDG_CONFIG_HOME for sr3
        "sr3_cache": root / "sr3" / "cache",  # XDG_CACHE_HOME: queue name, logs, metrics
        "state": data_dir / "state",
    }


def prepare(data_dir: Path, conf_src: Path = SR3_CONFIG) -> Path:
    """Create directories, point sr3 at them and install its config. Returns the config dir.

    sr3 finds its config and state through appdirs, which honours XDG_* on Linux. (On macOS
    appdirs ignores XDG, so local test runs keep sr3 state under ~/Library instead.)
    """
    dirs = eccc_dirs(data_dir)
    os.environ["XDG_CONFIG_HOME"] = str(dirs["sr3_config"])
    os.environ["XDG_CACHE_HOME"] = str(dirs["sr3_cache"])

    import sarracenia  # after XDG_* is set

    config_dir = Path(sarracenia.user_config_dir("sr3", "MetPX"))
    cache_dir = Path(sarracenia.user_cache_dir("sr3", "MetPX"))
    for d in (
        dirs["incoming"],
        dirs["buffer"],
        dirs["state"],
        config_dir / "subscribe",
        cache_dir / SR3_CONFIG_NAME,  # avoids sr3's first-run "subscriptions.json" error
    ):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(conf_src, config_dir / f"{SR3_CONFIG_NAME}.conf")
    creds = config_dir / "credentials.conf"
    creds.write_text(CREDENTIALS)
    creds.chmod(0o600)
    return config_dir


ACTIONS = ("foreground", "cleanup")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    action = sys.argv[1] if len(sys.argv) > 1 else "foreground"
    if action not in ACTIONS:
        sys.exit(f"usage: python -m whistler_traffic.logger.eccc [{'|'.join(ACTIONS)}]")
    settings = Settings.from_env()  # fail fast here if .env is incomplete
    config_dir = prepare(settings.data_dir)
    sr3 = Path(sys.executable).parent / "sr3"
    log.info("sr3 config in %s; running sr3 %s %s", config_dir, action, SR3_CONFIG_NAME)
    sys.stdout.flush()
    os.execv(sr3, [str(sr3), action, SR3_CONFIG_NAME])


if __name__ == "__main__":
    main()
