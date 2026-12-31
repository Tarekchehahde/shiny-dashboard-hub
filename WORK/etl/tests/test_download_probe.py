"""
Tests for the download module's URL resolution and probing functionality.

These tests verify that:
1. resolve_and_probe() correctly scrapes the download page first
2. Falls back to _latest.zip only if scraping fails
3. Correctly handles 404s, connection errors, and other failures
4. Date extraction from URLs works correctly
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import requests

from mastr_etl.download import (
    ResolveResult,
    UrlStatus,
    _extract_date_from_url,
    _scrape_zip_url,
    probe_url,
    resolve_and_probe,
)


class TestExtractDateFromUrl:
    """Tests for _extract_date_from_url function."""

    def test_extracts_date_from_standard_url(self) -> None:
        """Extracts date from standard MaStR URL format."""
        url = "https://download.marktstammdatenregister.de/Gesamtdatenexport_20261231_26.2.zip"
        assert _extract_date_from_url(url) == date(2026, 12, 31)

    def test_extracts_date_with_different_version(self) -> None:
        """Extracts date regardless of version suffix."""
        url = "https://download.marktstammdatenregister.de/Gesamtdatenexport_20261015_25.1.zip"
        assert _extract_date_from_url(url) == date(2026, 10, 15)

    def test_returns_none_for_latest_url(self) -> None:
        """Returns None for _latest.zip URLs without date."""
        url = "https://download.marktstammdatenregister.de/Gesamtdatenexport_latest.zip"
        assert _extract_date_from_url(url) is None

    def test_returns_none_for_invalid_date(self) -> None:
        """Returns None for malformed date strings."""
        url = "https://download.marktstammdatenregister.de/Gesamtdatenexport_99999999_26.2.zip"
        assert _extract_date_from_url(url) is None


class TestScrapeZipUrl:
    """Tests for _scrape_zip_url function."""

    def test_scrapes_dated_url_from_page(self) -> None:
        """Correctly extracts dated URL from download page HTML."""
        html = '''
        <html>
        <body>
        <a href="https://download.marktstammdatenregister.de/Gesamtdatenexport_20261231_26.2.zip">Download</a>
        <a href="/MaStRHilfe/files/gesamtdatenexport/Dokumentation.zip">Docs</a>
        </body>
        </html>
        '''
        with patch("mastr_etl.download.requests.get") as mock_get:
            mock_response = MagicMock()
            mock_response.text = html
            mock_response.raise_for_status = MagicMock()
            mock_get.return_value = mock_response

            url = _scrape_zip_url()
            assert url == "https://download.marktstammdatenregister.de/Gesamtdatenexport_20261231_26.2.zip"

    def test_returns_none_when_no_dated_link(self) -> None:
        """Returns None when page has no dated Gesamtdatenexport link."""
        html = '''
        <html>
        <body>
        <a href="/MaStRHilfe/files/gesamtdatenexport/Dokumentation.zip">Docs</a>
        </body>
        </html>
        '''
        with patch("mastr_etl.download.requests.get") as mock_get:
            mock_response = MagicMock()
            mock_response.text = html
            mock_response.raise_for_status = MagicMock()
            mock_get.return_value = mock_response

            url = _scrape_zip_url()
            assert url is None

    def test_returns_none_on_request_error(self) -> None:
        """Returns None when request fails."""
        with patch("mastr_etl.download.requests.get") as mock_get:
            mock_get.side_effect = requests.RequestException("Connection failed")
            url = _scrape_zip_url()
            assert url is None


class TestResolveAndProbe:
    """Tests for resolve_and_probe function."""

    def test_explicit_url_takes_priority(self) -> None:
        """Explicit URL is used without scraping."""
        with patch("mastr_etl.download._probe_single_url") as mock_probe:
            mock_probe.return_value = (UrlStatus.AVAILABLE, None)

            result = resolve_and_probe(
                explicit_url="https://explicit.example.com/test.zip",
                max_probe_attempts=1,
            )

            assert result.status == UrlStatus.AVAILABLE
            assert result.url == "https://explicit.example.com/test.zip"
            mock_probe.assert_called_once()

    def test_env_var_takes_priority_over_scrape(self) -> None:
        """MASTR_DOWNLOAD_URL env var is used without scraping."""
        with patch("mastr_etl.download._probe_single_url") as mock_probe, \
             patch.dict("os.environ", {"MASTR_DOWNLOAD_URL": "https://env.example.com/test.zip"}):
            mock_probe.return_value = (UrlStatus.AVAILABLE, None)

            result = resolve_and_probe(max_probe_attempts=1)

            assert result.status == UrlStatus.AVAILABLE
            assert result.url == "https://env.example.com/test.zip"

    def test_scrapes_page_when_no_explicit_url(self) -> None:
        """Scrapes download page when no explicit URL provided."""
        with patch("mastr_etl.download._scrape_zip_url") as mock_scrape, \
             patch("mastr_etl.download._probe_single_url") as mock_probe, \
             patch.dict("os.environ", {}, clear=True):
            mock_scrape.return_value = "https://download.marktstammdatenregister.de/Gesamtdatenexport_20261231_26.2.zip"
            mock_probe.return_value = (UrlStatus.AVAILABLE, None)

            result = resolve_and_probe(max_probe_attempts=1)

            assert result.status == UrlStatus.AVAILABLE
            assert "Gesamtdatenexport_20261231" in result.url
            assert result.scraped_date == date(2026, 12, 31)
            mock_scrape.assert_called_once()

    def test_falls_back_to_default_when_scrape_fails(self) -> None:
        """Falls back to DEFAULT_ZIP_URL when scraping returns None."""
        with patch("mastr_etl.download._scrape_zip_url") as mock_scrape, \
             patch("mastr_etl.download._probe_single_url") as mock_probe, \
             patch.dict("os.environ", {}, clear=True):
            mock_scrape.return_value = None
            mock_probe.return_value = (UrlStatus.NOT_PUBLISHED, "HTTP 404")

            result = resolve_and_probe(max_probe_attempts=1)

            assert result.status == UrlStatus.NOT_PUBLISHED
            assert "latest" in result.url.lower()
            assert result.scraped_date is None

    def test_latest_404_plus_dated_link_resolves_and_proceeds(self) -> None:
        """When _latest.zip is 404 but dated link exists, resolves dated URL."""
        html = '''
        <html><body>
        <a href="https://download.marktstammdatenregister.de/Gesamtdatenexport_20261231_26.2.zip">Download</a>
        </body></html>
        '''
        with patch("mastr_etl.download.requests.get") as mock_get, \
             patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            # Scrape succeeds
            mock_response = MagicMock()
            mock_response.text = html
            mock_response.raise_for_status = MagicMock()
            mock_get.return_value = mock_response

            # HEAD returns 200 for dated URL
            head_response = MagicMock()
            head_response.status_code = 200
            mock_head.return_value = head_response

            result = resolve_and_probe(max_probe_attempts=1)

            assert result.status == UrlStatus.AVAILABLE
            assert "Gesamtdatenexport_20261231" in result.url
            assert result.scraped_date == date(2026, 12, 31)

    def test_no_dated_link_for_today_graceful_skip(self) -> None:
        """When no dated link exists, returns NOT_PUBLISHED for graceful skip."""
        html = '''<html><body><a href="/docs.zip">Docs only</a></body></html>'''
        with patch("mastr_etl.download.requests.get") as mock_get, \
             patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            # Scrape returns no dated links
            mock_response = MagicMock()
            mock_response.text = html
            mock_response.raise_for_status = MagicMock()
            mock_get.return_value = mock_response

            # Fallback to _latest.zip which is 404
            head_response = MagicMock()
            head_response.status_code = 404
            mock_head.return_value = head_response

            result = resolve_and_probe(max_probe_attempts=1, initial_wait=0.01)

            assert result.status == UrlStatus.NOT_PUBLISHED
            assert "latest" in result.url.lower()


class TestLegacyProbeUrl:
    """Tests for legacy probe_url function (backward compatibility)."""

    def test_delegates_to_resolve_and_probe(self) -> None:
        """probe_url delegates to resolve_and_probe."""
        with patch("mastr_etl.download.resolve_and_probe") as mock_resolve:
            mock_resolve.return_value = ResolveResult(
                status=UrlStatus.AVAILABLE,
                url="https://example.com/test.zip",
            )

            status, url, error = probe_url(
                "https://example.com/test.zip",
                max_attempts=1,
            )

            assert status == UrlStatus.AVAILABLE
            assert url == "https://example.com/test.zip"
            assert error is None


class TestProbeUrlBehavior:
    """Tests for probe_url behavior with mocked HTTP."""

    def test_available_on_200(self) -> None:
        """probe_url returns AVAILABLE when HEAD returns 200."""
        with patch("mastr_etl.download._scrape_zip_url") as mock_scrape, \
             patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            mock_scrape.return_value = "https://example.com/test.zip"
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_head.return_value = mock_response

            status, _url, error = probe_url(max_attempts=1, initial_wait=0.1)

            assert status == UrlStatus.AVAILABLE
            assert error is None

    def test_not_published_on_persistent_404(self) -> None:
        """probe_url returns NOT_PUBLISHED after 404s exhaust all retries."""
        with patch("mastr_etl.download._scrape_zip_url") as mock_scrape, \
             patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            mock_scrape.return_value = None  # Force fallback to _latest
            mock_response = MagicMock()
            mock_response.status_code = 404
            mock_head.return_value = mock_response

            status, _url, error = probe_url(max_attempts=2, initial_wait=0.01)

            assert status == UrlStatus.NOT_PUBLISHED
            assert "404" in (error or "")

    def test_error_on_persistent_connection_error(self) -> None:
        """probe_url returns ERROR on persistent connection failures."""
        with patch("mastr_etl.download._scrape_zip_url") as mock_scrape, \
             patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            mock_scrape.return_value = "https://example.com/test.zip"
            mock_head.side_effect = requests.exceptions.ConnectionError("Failed")

            status, _url, error = probe_url(max_attempts=2, initial_wait=0.01)

            assert status == UrlStatus.ERROR
            assert "ConnectionError" in (error or "")


class TestUrlStatusEnum:
    """Tests for UrlStatus enum values."""

    def test_enum_values(self) -> None:
        """UrlStatus has the expected string values."""
        assert UrlStatus.AVAILABLE.value == "available"
        assert UrlStatus.NOT_PUBLISHED.value == "not_published"
        assert UrlStatus.ERROR.value == "error"
