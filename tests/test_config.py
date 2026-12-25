"""Comprehensive tests for configuration settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from data_ingestor.core.config import Settings


class TestSettingsLoading:
    """Loading settings has no side effects and tolerates old configuration."""

    def test_loading_creates_no_files_or_directories(self, tmp_path: Path, monkeypatch) -> None:
        """Commands must start from a read-only directory, so nothing may be created on load."""
        monkeypatch.chdir(tmp_path)

        Settings()

        assert list(tmp_path.iterdir()) == []

    def test_env_file_with_removed_settings_still_loads(self, tmp_path: Path, monkeypatch) -> None:
        """A .env written for an earlier version must not stop any command."""
        monkeypatch.chdir(tmp_path)
        removed = [
            "APP_NAME", "VERSION", "DEBUG", "LOG_LEVEL", "STORAGE_BACKEND", "STORAGE_PATH", "DATABASE_URL",
            "REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "MAX_WORKERS", "ENABLE_GPU",
            "PDF_PARSER_PRIORITY", "ENABLE_OCR", "OCR_LANGUAGES", "ENABLE_PDF_UPSCALING", "PDF_MIN_DPI",
            "PDF_TARGET_DPI", "PDF_UPSCALE_ALGORITHM", "PDF_PRESERVE_ORIGINAL_ON_ERROR", "CHUNKING_STRATEGY",
            "CHUNK_SIZE", "CHUNK_OVERLAP", "PRESERVE_TABLES", "QUALITY_THRESHOLD", "ENABLE_QUALITY_CHECKS",
            "FLAG_FOR_REVIEW_THRESHOLD", "WEB_SCRAPING_DELAY", "RESPECT_ROBOTS_TXT", "ENABLE_METRICS",
            "METRICS_PORT",
        ]  # fmt: skip
        lines = [f"DATA_INGESTOR_{name}=not-a-number" for name in removed]
        (tmp_path / ".env").write_text("\n".join([*lines, "DATA_INGESTOR_MAX_FILE_SIZE_MB=7", ""]))

        settings = Settings()

        assert settings.max_file_size_mb == 7


class TestProcessingSettings:
    """Tests for processing configuration."""

    def test_max_file_size_mb_default(self) -> None:
        """Test default max file size."""
        settings = Settings()
        assert settings.max_file_size_mb == 500

    def test_max_file_size_mb_custom(self) -> None:
        """Test custom max file size."""
        settings = Settings(max_file_size_mb=1000)
        assert settings.max_file_size_mb == 1000


class TestGetParserConfig:
    """Tests for get_parser_config method."""

    def test_get_parser_config_basic(self) -> None:
        """Test getting parser configuration."""
        settings = Settings()
        config = settings.get_parser_config("TestParser")

        assert isinstance(config, dict)
        assert "max_file_size_mb" in config

    def test_get_parser_config_values(self) -> None:
        """Test parser config contains correct values."""
        settings = Settings(max_file_size_mb=200)
        config = settings.get_parser_config("TestParser")

        assert config == {"max_file_size_mb": 200}

    def test_get_parser_config_different_parsers(self) -> None:
        """Test that config is same for different parser names."""
        settings = Settings()
        config1 = settings.get_parser_config("Parser1")
        config2 = settings.get_parser_config("Parser2")

        # Should return same config regardless of parser name
        assert config1 == config2


class TestEnvironmentVariables:
    """Tests for environment variable loading."""

    def test_env_prefix(self, monkeypatch) -> None:
        """Test environment variable prefix."""
        monkeypatch.setenv("DATA_INGESTOR_MAX_FILE_SIZE_MB", "12")
        settings = Settings()
        assert settings.max_file_size_mb == 12

    def test_case_insensitive(self, monkeypatch) -> None:
        """Test case-insensitive environment variables."""
        monkeypatch.setenv("data_ingestor_chunks_dir", "/tmp/chunks-here")
        settings = Settings()
        assert settings.chunks_dir == "/tmp/chunks-here"

    def test_multiple_env_vars(self, monkeypatch) -> None:
        """Test multiple environment variables."""
        monkeypatch.setenv("DATA_INGESTOR_MAX_FILE_SIZE_MB", "8")
        monkeypatch.setenv("DATA_INGESTOR_CHUNK_MAX_TOKENS", "2000")

        settings = Settings()
        assert settings.max_file_size_mb == 8
        assert settings.chunk_max_tokens == 2000


class TestDoclingAndChunkingSettings:
    """Tests for the conversion service and hybrid chunking settings."""

    def test_defaults(self) -> None:
        """Defaults point at a local service and an unpinned tokenizer."""
        settings = Settings()
        assert settings.docling_serve_url == "http://localhost:5001"
        assert settings.docling_serve_api_key is None
        assert settings.chunk_tokenizer_revision is None
        assert settings.chunk_max_tokens == 512

    def test_api_key_is_secret_and_not_in_repr(self) -> None:
        """The API key is a SecretStr and never appears in repr output."""
        settings = Settings(docling_serve_api_key="s3cret-value")
        assert settings.docling_serve_api_key is not None
        assert settings.docling_serve_api_key.get_secret_value() == "s3cret-value"
        assert "s3cret-value" not in repr(settings)

    @pytest.mark.parametrize("timeout", [0, -1.0])
    def test_timeout_must_be_positive(self, timeout: float) -> None:
        """A zero or negative request timeout is rejected."""
        with pytest.raises(ValidationError):
            Settings(docling_serve_timeout=timeout)

    def test_chunk_max_tokens_has_a_floor(self) -> None:
        """A token cap below 32 is rejected."""
        with pytest.raises(ValidationError):
            Settings(chunk_max_tokens=8)
