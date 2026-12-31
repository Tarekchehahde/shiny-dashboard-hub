"""
Download the MaStR Gesamtdatenexport ZIP from BNetzA.

* Streamed (doesn't hold the ~2.8 GB ZIP in RAM).
* Retried with exponential backoff.
* SHA-256 written next to the ZIP for downstream verification.
* Prints a progress bar when run in a TTY; structured log lines in CI.
* resolve_and_probe() for resilient URL resolution + availability checks.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path

import click
import requests
from tenacity import retry, stop_after_attempt, wait_exponential
from tqdm import tqdm

from .config import DEFAULT_ZIP_URL, MASTR_DOWNLOAD_PAGE

log = logging.getLogger("mastr.download")

CHUNK = 1024 * 1024  # 1 MiB

# Maximum age (days) for the latest release before we fail loudly instead of skipping
STALE_RELEASE_THRESHOLD_DAYS = 2


class UrlStatus(Enum):
    """Result of probing a URL for availability."""
    AVAILABLE = "available"
    NOT_PUBLISHED = "not_published"
    ERROR = "error"


@dataclass
class ResolveResult:
    """Result of resolving and probing a MaStR ZIP URL."""
    status: UrlStatus
    url: str
    error: str | None = None
    scraped_date: date | None = None  # Date extracted from scraped URL, if any


def _extract_date_from_url(url: str) -> date | None:
    """Extract the date from a MaStR ZIP URL like Gesamtdatenexport_20261231_26.2.zip."""
    match = re.search(r"Gesamtdatenexport_(\d{8})_", url)
    if match:
        try:
            return datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            return None
    return None


def _scrape_zip_url() -> str | None:
    """
    Scrape the Datendownload page for the daily export ZIP link.

    Returns the URL if found, None if no suitable link is found.
    The page has been structurally stable since 2021; the first ZIP link in the
    'Gesamtdatenauszug vom Vortag' section is always the nightly export.
    """
    try:
        r = requests.get(MASTR_DOWNLOAD_PAGE, timeout=60)
        r.raise_for_status()
    except requests.RequestException as exc:
        log.warning("Failed to fetch download page: %s", exc)
        return None

    # Look for Gesamtdatenexport links (daily exports)
    matches = re.findall(r'href="([^"]*Gesamtdatenexport_\d{8}[^"]*\.zip)"', r.text)
    if not matches:
        log.warning("No dated Gesamtdatenexport link found on download page")
        return None

    url = matches[0]
    if url.startswith("/"):
        url = "https://www.marktstammdatenregister.de" + url
    log.info("Scraped dated ZIP URL: %s", url)
    return url


def _probe_single_url(
    url: str,
    max_attempts: int = 3,
    initial_wait: float = 5.0,
    max_wait: float = 60.0,
) -> tuple[UrlStatus, str | None]:
    """
    Probe a single URL for availability with exponential backoff.

    Returns (status, error_detail).
    """
    last_error = None
    last_status_code = None
    wait = initial_wait

    for attempt in range(1, max_attempts + 1):
        try:
            log.info("probe attempt %d/%d: HEAD %s", attempt, max_attempts, url)
            head = requests.head(
                url,
                allow_redirects=True,
                timeout=30,
                headers={"Connection": "close"},
            )
            last_status_code = head.status_code

            if head.status_code < 400:
                log.info("probe: URL is available (HTTP %d)", head.status_code)
                return UrlStatus.AVAILABLE, None

            if head.status_code == 404:
                log.warning("probe attempt %d: HTTP 404", attempt)
                if attempt < max_attempts:
                    log.info("waiting %.0fs before retry...", wait)
                    time.sleep(wait)
                    wait = min(wait * 2, max_wait)
                continue

            log.warning("probe attempt %d: unexpected HTTP %d", attempt, head.status_code)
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
        return UrlStatus.NOT_PUBLISHED, "HTTP 404 after all retries"

    return UrlStatus.ERROR, last_error


def resolve_and_probe(
    explicit_url: str | None = None,
    max_probe_attempts: int = 5,
    initial_wait: float = 10.0,
) -> ResolveResult:
    """
    Resolve the MaStR ZIP URL and probe for availability.

    Resolution order (since Dec 2026, BNetzA no longer serves _latest.zip):
    1. Explicit URL (CLI arg or MASTR_DOWNLOAD_URL env var)
    2. Scrape the download page for today's dated export
    3. Fall back to DEFAULT_ZIP_URL (_latest.zip) only if scrape fails

    Returns a ResolveResult with status, resolved URL, and optional scraped date.
    """
    # 1. Check for explicit override
    if explicit_url:
        log.info("Using explicit URL: %s", explicit_url)
        status, error = _probe_single_url(explicit_url, max_probe_attempts, initial_wait)
        return ResolveResult(status=status, url=explicit_url, error=error)

    env_url = os.environ.get("MASTR_DOWNLOAD_URL")
    if env_url:
        log.info("Using MASTR_DOWNLOAD_URL env var: %s", env_url)
        status, error = _probe_single_url(env_url, max_probe_attempts, initial_wait)
        return ResolveResult(status=status, url=env_url, error=error)

    # 2. Scrape the download page for today's dated export (primary method)
    log.info("Scraping download page for dated export...")
    scraped_url = _scrape_zip_url()
    if scraped_url:
        scraped_date = _extract_date_from_url(scraped_url)
        log.info("Found dated export: %s (date: %s)", scraped_url, scraped_date)
        status, error = _probe_single_url(scraped_url, max_probe_attempts, initial_wait)
        return ResolveResult(
            status=status,
            url=scraped_url,
            error=error,
            scraped_date=scraped_date,
        )

    # 3. Fall back to _latest.zip only if scraping failed
    log.warning("Scraping failed; falling back to DEFAULT_ZIP_URL: %s", DEFAULT_ZIP_URL)
    status, error = _probe_single_url(DEFAULT_ZIP_URL, max_probe_attempts, initial_wait)
    return ResolveResult(status=status, url=DEFAULT_ZIP_URL, error=error)


def probe_url(
    url: str | None = None,
    max_attempts: int = 5,
    initial_wait: float = 10.0,
    max_wait: float = 120.0,
) -> tuple[UrlStatus, str, str | None]:
    """
    Legacy probe function for backward compatibility.

    DEPRECATED: Use resolve_and_probe() instead, which resolves the URL first.
    This function now delegates to resolve_and_probe().
    """
    result = resolve_and_probe(url, max_attempts, initial_wait)
    return result.status, result.url, result.error


def _resolve_url(explicit: str | None) -> str:
    """Resolve the MaStR ZIP URL. Raises if resolution fails."""
    result = resolve_and_probe(explicit)
    if result.status == UrlStatus.AVAILABLE:
        return result.url
    if result.status == UrlStatus.NOT_PUBLISHED:
        raise RuntimeError(f"MaStR ZIP not available (404): {result.url}")
    raise RuntimeError(f"Failed to resolve MaStR ZIP URL: {result.error}")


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
