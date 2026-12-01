import config


def test_dotenv_loaded_without_overriding_real_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("FISHING_LOG_TEST_FROM_FILE=file\nFISHING_LOG_TEST_BOTH=file\n")
    monkeypatch.setenv("FISHING_LOG_TEST_BOTH", "shell")
    monkeypatch.delenv("FISHING_LOG_TEST_FROM_FILE", raising=False)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    from dotenv import load_dotenv

    load_dotenv(config.BASE_DIR / ".env", override=False)

    import os

    assert os.environ["FISHING_LOG_TEST_FROM_FILE"] == "file"
    assert os.environ["FISHING_LOG_TEST_BOTH"] == "shell"
    monkeypatch.delenv("FISHING_LOG_TEST_FROM_FILE")

