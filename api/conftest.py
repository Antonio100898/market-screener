import pytest


@pytest.fixture(autouse=True)
def _isolated_source_files(tmp_path_factory, monkeypatch):
    """Every test stores and reads source files in its own empty folder, never in
    the machine's real storage."""
    monkeypatch.setenv("SCREENER_SOURCE_ROOT", str(tmp_path_factory.mktemp("source-files")))
