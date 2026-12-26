"""Black-box tests for public functions exposed by app.services."""

import logging
from unittest.mock import patch

from app import services

# ===========================================================================
# Tests for read_file_as_single_string
# ===========================================================================


class TestReadFileAsSingleString:
    """Tests for read_file_as_single_string function."""

    def test_accepts_pathlike_and_reads_file_content(self, tmp_path):
        test_file = tmp_path / "test.txt"
        test_file.write_text("line1\nline2\nline3\n", encoding="utf-8")

        result = services.read_file_as_single_string(test_file)
        assert result == "line1\nline2\nline3"

    def test_strips_trailing_whitespace_per_line(self, tmp_path):
        test_file = tmp_path / "test.txt"
        test_file.write_text("line1   \nline2\t\n", encoding="utf-8")

        result = services.read_file_as_single_string(test_file)
        assert result == "line1\nline2"

    def test_returns_empty_string_for_missing_file(self, tmp_path):
        result = services.read_file_as_single_string(tmp_path / "missing.txt")
        assert result == ""

    def test_returns_empty_string_for_empty_file(self, tmp_path):
        test_file = tmp_path / "empty.txt"
        test_file.write_text("", encoding="utf-8")

        result = services.read_file_as_single_string(test_file)
        assert result == ""

    def test_non_missing_read_failure_is_logged_and_not_raised(self, caplog):
        with (
            patch("builtins.open", side_effect=OSError("storage unavailable")),
            caplog.at_level(logging.ERROR),
        ):
            result = services.read_file_as_single_string("prompt.txt")

        assert result == ""
        assert caplog.records
        assert all(record.levelno >= logging.ERROR for record in caplog.records)
