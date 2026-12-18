"""
Download the MaStR Gesamtdatenexport ZIP from BNetzA.

* Streamed (doesn't hold the ~2.8 GB ZIP in RAM).
* Retried with exponential backoff.
* SHA-256 written next to the ZIP for downstream verification.
* Prints a progress bar when run in a TTY; structured log lines in CI.
* probe_url() for resilient availability checks with explicit status codes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import time
from enum import Enum
from pathlib import Path

import click
import requests
from tenacity import retry, stop_after_attempt, wait_exponential
from tqdm import tqdm

from .config import DEFAULT_ZIP_URL, MASTR_DOWNLOAD_PAGE

log = logging.getLogger("mastr.download")

CHUNK = 1024 * 1024  # 1 MiB


class UrlStatus(Enum):
    """Result of probing a URL for availability."""
    AVAILABLE = "available"
    NOT_PUBLISHED = "not_published"
    ERROR = "error"


def probe_url(
    url: str | None = None,
    max_attempts: int = 5,
    initial_wait: float = 10.0,
    max_wait: float = 120.0,
) -> tuple[UrlStatus, str, str | None]:
    """
    Probe the MaStR ZIP URL for availability with exponential backoff.

    Returns a tuple of (status, resolved_url_or_message, error_detail).

    Status values:
    - AVAILABLE: file exists and can be downloaded
    - NOT_PUBLISHED: 404 after all retries (file not published yet)
    - ERROR: other errors (connection issues, server errors, etc.)

    For scheduled runs, NOT_PUBLISHED should trigger a graceful skip (exit 0)
    so the backup run can try later. ERROR should still fail loudly.
    """
    resolved = url
    if not resolved:
        env = os.environ.get("MASTR_DOWNLOAD_URL")
        if env:
            resolved = env
        else:
            resolved = DEFAULT_ZIP_URL

    last_error = None
    last_status_code = None
    wait = initial_wait

    for attempt in range(1, max_attempts + 1):
        try:
            log.info("probe attempt %d/%d: HEAD %s", attempt, max_attempts, resolved)
            head = requests.head(
                resolved,
                allow_redirects=True,
                timeout=30,
                headers={"Connection": "close"},
            )
            last_status_code = head.status_code

            if head.status_code < 400:
                log.info("probe: URL is available (HTTP %d)", head.status_code)
                return UrlStatus.AVAILABLE, resolved, None

            if head.status_code == 404:
                log.warning(
                    "probe attempt %d: HTTP 404 (file not published yet?)",
                    attempt,
                )
                if attempt < max_attempts:
                    log.info("waiting %.0fs before retry...", wait)
                    time.sleep(wait)
                    wait = min(wait * 2, max_wait)
                continue

            log.warning(
                "probe attempt %d: unexpected HTTP %d",
                attempt, head.status_code,
            )
            last_error = f"HTTP {head.status_code}"

        except requests.exceptions.ConnectionError as exc:
            log.warning("probe attempt %d: connection error: %s", attempt, exc)
            last_error = f"ConnectionError: {exc}"
            if attempt < max_attempts:
                log.info("waiting %.0fs before retry...", wait)
                time.sleep(wait)
                wait = min(wait * 2, max_wait)
            continue

        except requests.exceptions.Timeout as exc:
            log.warning("probe attempt %d: timeout: %s", attempt, exc)
            last_error = f"Timeout: {exc}"
            if attempt < max_attempts:
                log.info("waiting %.0fs before retry...", wait)
                time.sleep(wait)
                wait = min(wait * 2, max_wait)
            continue

        except requests.RequestException as exc:
            log.warning("probe attempt %d: request error: %s", attempt, exc)
            last_error = f"RequestException: {exc}"

    if last_status_code == 404:
        log.warning(
            "probe: 404 after %d attempts - file not published yet",
            max_attempts,
        )
        return UrlStatus.NOT_PUBLISHED, resolved, "HTTP 404 after all retries"

    log.error("probe: failed after %d attempts: %s", max_attempts, last_error)
    return UrlStatus.ERROR, resolved, last_error


def _resolve_url(explicit: str | None) -> str:
    """Prefer env var, then CLI arg, then default. Scrape as last resort."""
    if explicit:
        return explicit
    env = os.environ.get("MASTR_DOWNLOAD_URL")
    if env:
        return env
    status, url, _err = probe_url(DEFAULT_ZIP_URL, max_attempts=3, initial_wait=5.0)
    if status == UrlStatus.AVAILABLE:
        return url
    if status == UrlStatus.NOT_PUBLISHED:
        log.warning("Default URL returned 404; trying page scrape")
    else:
        log.warning("Default URL probe failed; trying page scrape")
    return _scrape_zip_url()


def _scrape_zip_url() -> str:
    """
    Fallback: fetch the Datendownload page and pick the latest ZIP link.

    The page has been structurally stable since 2021; the first ZIP link in the
    'Gesamtdatenauszug vom Vortag' section is always the nightly export.
    """
    r = requests.get(MASTR_DOWNLOAD_PAGE, timeout=60)
    r.raise_for_status()
    matches = re.findall(r'href="([^"]+\.zip)"', r.text)
    if not matches:
        raise RuntimeError("No .zip link found on MaStR Datendownload page")
    url = matches[0]
    if url.startswith("/"):
        url = "https://www.marktstammdatenregister.de" + url
    log.info("Resolved ZIP URL via scrape: %s", url)
    return url


# Per-chunk read timeout. With CHUNK = 1 MiB even a 50 KB/s stall would still
# deliver a chunk every ~20 s, so 180 s gives generous margin while failing
# loudly if BNetzA's CDN truly silences us. tenacity then retries.
_CONNECT_TIMEOUT = 30
_READ_TIMEOUT = 180


@retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=5, max=120))
def _stream_download(url: str, dest: Path) -> int:
    """Stream ``url`` into ``dest`` with a progress log every ~5 % (CI-friendly)."""
    import time
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    log.info("attempt: GET %s (connect=%ds, read=%ds)", url, _CONNECT_TIMEOUT, _READ_TIMEOUT)
    with requests.get(url, stream=True, timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT)) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        sha = hashlib.sha256()
        written = 0
        is_tty = sys.stderr.isatty()
        bar = tqdm(
            total=total or None,
            unit="B",
            unit_scale=True,
            desc="MaStR ZIP",
            disable=not is_tty,
        )
        # CI-friendly heartbeat: log every 5 % or every 30 s
        next_pct = 0.05
        last_log = time.monotonic()
        with tmp.open("wb") as fh:
            for chunk in r.iter_content(chunk_size=CHUNK):
                if not chunk:
                    continue
                fh.write(chunk)
                sha.update(chunk)
                written += len(chunk)
                bar.update(len(chunk))
                if not is_tty:
                    pct = (written / total) if total else 0
                    now = time.monotonic()
                    if pct >= next_pct or now - last_log > 30:
                        if total:
                            log.info(
                                "download progress: %5.1f %%  (%.1f / %.1f MiB)",
                                pct * 100, written / 1024**2, total / 1024**2,
                            )
                        else:
                            log.info(
                                "download progress: %.1f MiB (total unknown)",
                                written / 1024**2,
                            )
                        sys.stderr.flush()
                        next_pct = pct + 0.05
                        last_log = now
        bar.close()
    if total and abs(written - total) > 1024:
        # Length mismatch usually means a truncated transfer.
        raise OSError(
            f"Short read: got {written} bytes, expected {total}. Will retry."
        )
    tmp.rename(dest)
    dest.with_suffix(dest.suffix + ".sha256").write_text(
        f"{sha.hexdigest()}  {dest.name}\n"
    )
    log.info("Downloaded %s (%.1f GiB)", dest, written / 1024**3)
    return written


@click.command("download")
@click.option("--out", "out_dir", type=click.Path(path_type=Path), required=True,
              help="Output directory (ZIP + sha256 written here).")
@click.option("--url", default=None, help="Override ZIP URL.")
@click.option("--filename", default="mastr-latest.zip", show_default=True)
def main(out_dir: Path, url: str | None, filename: str) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
        stream=sys.stderr,
    )
    _configure_line_buffering()
    log.info("mastr.download build=resilience-v4 (unbuffered, 180s read, 5 retries)")
    resolved = _resolve_url(url)
    dest = out_dir / filename
    log.info("Downloading %s -> %s", resolved, dest)
    _stream_download(resolved, dest)


def _configure_line_buffering() -> None:
    """Force line-buffered output for GH Actions real-time log streaming."""
    try:
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
        sys.stderr.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001, S110
        pass  # Silently ignore - not critical if reconfigure fails


@click.command("probe")
@click.option("--url", default=None, help="Override ZIP URL to probe.")
@click.option("--max-attempts", default=5, type=int, show_default=True,
              help="Maximum probe attempts with backoff.")
@click.option("--initial-wait", default=10.0, type=float, show_default=True,
              help="Initial wait between retries (seconds).")
@click.option("--json-output", is_flag=True, help="Output result as JSON.")
def probe_main(
    url: str | None,
    max_attempts: int,
    initial_wait: float,
    json_output: bool,
) -> None:
    """
    Probe MaStR ZIP URL availability with exponential backoff.

    Exit codes:
      0 = available (file ready for download)
      10 = not_published (404 after retries - graceful skip for scheduled runs)
      1 = error (other failures)

    For GitHub Actions scheduled runs, exit code 10 should be treated as a
    graceful skip (the backup run will try later), not a failure.
    """
    import json as json_mod

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
        stream=sys.stderr,
    )
    _configure_line_buffering()
    log.info("mastr.probe build=v1 (max_attempts=%d, initial_wait=%.0fs)", max_attempts, initial_wait)

    status, resolved_url, error_detail = probe_url(
        url,
        max_attempts=max_attempts,
        initial_wait=initial_wait,
    )

    result = {
        "status": status.value,
        "url": resolved_url,
        "error": error_detail,
    }

    if json_output:
        print(json_mod.dumps(result))
    else:
        print(f"status={status.value}")
        print(f"url={resolved_url}")
        if error_detail:
            print(f"error={error_detail}")

    if status == UrlStatus.AVAILABLE:
        sys.exit(0)
    elif status == UrlStatus.NOT_PUBLISHED:
        sys.exit(10)
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
