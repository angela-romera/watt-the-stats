import unittest
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

import pytest
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By

from src.scraper import CONSUMPTION_READY_SCRIPT, ScrapingError, WebScraper
from tests.test_import_files import make_settings


class WebScraperTests(unittest.TestCase):
    def test_period_filename_normalizes_date_range(self) -> None:
        result = WebScraper._period_filename("18/02/2026 - 17/03/2026")

        self.assertEqual(result, "2026-02-18_2026-03-17")

    def test_period_filename_ignores_unrecognized_labels(self) -> None:
        self.assertEqual(WebScraper._period_filename("Select a period"), "")


def test_login_uses_selected_credential_pair(tmp_path):
    scraper = WebScraper(make_settings(tmp_path), "second-user", "second-password")
    scraper.driver = Mock()
    username_field, password_field, button = Mock(), Mock(), Mock()
    scraper.driver.find_element.side_effect = [password_field, button]
    with patch.object(WebScraper, "wait", new_callable=PropertyMock) as wait:
        wait.return_value.until.side_effect = [username_field, Mock()]
        scraper._login()
    username_field.send_keys.assert_called_once_with("second-user")
    password_field.send_keys.assert_called_once_with("second-password")
    scraper.driver.find_element.assert_any_call(By.ID, "password")
    button.click.assert_called_once_with()


def test_consumption_ready_script_checks_computed_style_and_download_sheet():
    assert "getComputedStyle" in CONSUMPTION_READY_SCRIPT
    assert "visibility !== 'hidden'" in CONSUMPTION_READY_SCRIPT
    assert "getElementById('downloadSheet')" in CONSUMPTION_READY_SCRIPT


def test_hidden_but_sized_loader_succeeds_on_first_attempt(tmp_path):
    scraper = WebScraper(make_settings(tmp_path), "user", "password")
    scraper.driver = Mock()
    scraper.driver.execute_script.return_value = True
    with (
        patch.object(WebScraper, "wait", new_callable=PropertyMock) as wait,
        patch("src.scraper.time.sleep"),
    ):
        wait.return_value.until.side_effect = lambda predicate: predicate(scraper.driver)
        scraper._wait_for_consumption_data()

    wait.return_value.until.assert_called_once()
    scraper.driver.execute_script.assert_called_once_with(CONSUMPTION_READY_SCRIPT)
    assert not (tmp_path / "diagnostics").exists()


def test_consumption_wait_succeeds_after_one_retry(tmp_path):
    scraper = WebScraper(make_settings(tmp_path), "user", "password")
    scraper.driver = Mock()
    scraper.driver.page_source = "<html>loading</html>"
    with (
        patch.object(WebScraper, "wait", new_callable=PropertyMock) as wait,
        patch("src.scraper.time.sleep"),
    ):
        wait.return_value.until.side_effect = [TimeoutException("loading"), True]
        scraper._wait_for_consumption_data()

    assert wait.return_value.until.call_count == 2
    diagnostics = list((tmp_path / "diagnostics").glob("*/page_source.html"))
    assert len(diagnostics) == 1


def test_consumption_wait_retries_once_then_raises_with_diagnostics(tmp_path):
    scraper = WebScraper(make_settings(tmp_path), "user", "password")
    scraper.driver = Mock()
    scraper.driver.page_source = "<html>loading</html>"
    scraper.driver.save_screenshot.side_effect = lambda path: Path(path).write_bytes(b"png")
    with (
        patch.object(WebScraper, "wait", new_callable=PropertyMock) as wait,
        patch("src.scraper.time.sleep"),
    ):
        wait.return_value.until.side_effect = TimeoutException("loading")
        with pytest.raises(ScrapingError, match="Consumption data did not finish loading"):
            scraper._wait_for_consumption_data()

    assert wait.return_value.until.call_count == 2
    folders = list((tmp_path / "diagnostics").iterdir())
    assert len(folders) == 2
    assert all(
        (folder / "page_source.html").read_text(encoding="utf-8") == "<html>loading</html>"
        for folder in folders
    )
    assert all((folder / "screenshot.png").exists() for folder in folders)
    assert scraper.driver.save_screenshot.call_count == 2
