"""
Tests for the download module's URL probing functionality.

These tests verify that the probe_url function correctly handles various
server responses (200, 404, connection errors) and returns the appropriate
UrlStatus values.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from mastr_etl.download import UrlStatus, probe_url


class TestProbeUrl:
    """Tests for probe_url function."""

    def test_available_on_200(self) -> None:
        """probe_url returns AVAILABLE when HEAD returns 200."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_head.return_value = mock_response

            status, url, error = probe_url(
                "https://example.com/test.zip",
                max_attempts=1,
                initial_wait=0.1,
            )

            assert status == UrlStatus.AVAILABLE
            assert url == "https://example.com/test.zip"
            assert error is None

    def test_available_on_301_redirect(self) -> None:
        """probe_url returns AVAILABLE when HEAD follows redirect to 200."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_head.return_value = mock_response

            status, _url, _error = probe_url(
                "https://example.com/redirect.zip",
                max_attempts=1,
                initial_wait=0.1,
            )

            assert status == UrlStatus.AVAILABLE
            mock_head.assert_called_once()
            assert mock_head.call_args.kwargs["allow_redirects"] is True

    def test_not_published_on_persistent_404(self) -> None:
        """probe_url returns NOT_PUBLISHED after 404s exhaust all retries."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_response = MagicMock()
            mock_response.status_code = 404
            mock_head.return_value = mock_response

            status, _url, error = probe_url(
                "https://example.com/missing.zip",
                max_attempts=2,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.NOT_PUBLISHED
            assert "404" in (error or "")
            assert mock_head.call_count == 2

    def test_available_after_transient_404(self) -> None:
        """probe_url returns AVAILABLE if 404 becomes 200 on retry."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            response_404 = MagicMock()
            response_404.status_code = 404
            response_200 = MagicMock()
            response_200.status_code = 200
            mock_head.side_effect = [response_404, response_200]

            status, _url, error = probe_url(
                "https://example.com/delayed.zip",
                max_attempts=3,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.AVAILABLE
            assert error is None
            assert mock_head.call_count == 2

    def test_error_on_persistent_connection_error(self) -> None:
        """probe_url returns ERROR on persistent connection failures."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_head.side_effect = requests.exceptions.ConnectionError(
                "Remote end closed connection"
            )

            status, _url, error = probe_url(
                "https://example.com/flaky.zip",
                max_attempts=2,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.ERROR
            assert "ConnectionError" in (error or "")
            assert mock_head.call_count == 2

    def test_available_after_transient_connection_error(self) -> None:
        """probe_url returns AVAILABLE if connection error clears on retry."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            response_200 = MagicMock()
            response_200.status_code = 200
            mock_head.side_effect = [
                requests.exceptions.ConnectionError("flaky"),
                response_200,
            ]

            status, _url, error = probe_url(
                "https://example.com/recovers.zip",
                max_attempts=3,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.AVAILABLE
            assert error is None

    def test_error_on_timeout(self) -> None:
        """probe_url returns ERROR on persistent timeouts."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_head.side_effect = requests.exceptions.Timeout("timed out")

            status, _url, error = probe_url(
                "https://example.com/slow.zip",
                max_attempts=2,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.ERROR
            assert "Timeout" in (error or "")

    def test_error_on_server_error(self) -> None:
        """probe_url returns ERROR on 5xx server errors."""
        with patch("mastr_etl.download.requests.head") as mock_head:
            mock_response = MagicMock()
            mock_response.status_code = 503
            mock_head.return_value = mock_response

            status, _url, error = probe_url(
                "https://example.com/unavailable.zip",
                max_attempts=2,
                initial_wait=0.01,
                max_wait=0.02,
            )

            assert status == UrlStatus.ERROR
            assert "503" in (error or "")

    def test_uses_env_var_when_no_url_provided(self) -> None:
        """probe_url uses MASTR_DOWNLOAD_URL env var when url is None."""
        with patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {"MASTR_DOWNLOAD_URL": "https://env.example.com/test.zip"}):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_head.return_value = mock_response

            status, url, _error = probe_url(
                None,
                max_attempts=1,
                initial_wait=0.1,
            )

            assert status == UrlStatus.AVAILABLE
            assert url == "https://env.example.com/test.zip"

    def test_uses_default_url_when_no_env_var(self) -> None:
        """probe_url uses DEFAULT_ZIP_URL when no url or env var provided."""
        with patch("mastr_etl.download.requests.head") as mock_head, \
             patch.dict("os.environ", {}, clear=True):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_head.return_value = mock_response

            status, url, _error = probe_url(
                None,
                max_attempts=1,
                initial_wait=0.1,
            )

            assert status == UrlStatus.AVAILABLE
            assert "marktstammdatenregister" in url.lower()


class TestUrlStatusEnum:
    """Tests for UrlStatus enum values."""

    def test_enum_values(self) -> None:
        """UrlStatus has the expected string values."""
        assert UrlStatus.AVAILABLE.value == "available"
        assert UrlStatus.NOT_PUBLISHED.value == "not_published"
        assert UrlStatus.ERROR.value == "error"
