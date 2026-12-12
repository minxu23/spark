"""Spark 智能体用的模型：设置里可选，默认 OpenRouter 上的 Gemini 3.8 Flash（Haiku 与 Sonnet 之间）。"""
import pytest

from core import settings, tag_organize


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k-test2")


def test_默认用内置档位():
    c = tag_organize.agent_config()
    assert (c["backend"], c["model"]) == ("openrouter", "google/gemini-3.8-flash")


def test_设置里选了就用设置的():
    settings.save({"ai": {"agent_backend": "api", "agent_model": "claude-sonnet-5-5"}})
    c = tag_organize.agent_config()
    assert (c["backend"], c["model"]) == ("api", "claude-sonnet-5-5")


def test_后端留空_模型带厂商前缀_走_openrouter():
    settings.save({"ai": {"agent_backend": "", "agent_model": "anthropic/claude-sonnet-5.5"}})
    c = tag_organize.agent_config()
    assert (c["backend"], c["model"]) == ("openrouter", "anthropic/claude-sonnet-5.5")


def test_没有_openrouter_key_退回全局(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setattr("core.keys.read_key_file", lambda p: "")
    c = tag_organize.agent_config()
    assert c["backend"] == "api"


def test_设置存取():
    settings.save({"ai": {"agent_model": " x/y "}})
    assert settings.load()["ai"]["agent_model"] == "x/y"
    assert settings.describe()["fields"]["ai.agent_model"]["default"] == settings.AGENT_DEFAULT_MODEL
