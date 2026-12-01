import json
import tempfile
from pathlib import Path

import pytest

from module.conf.models import (
    BangumiManage,
    Config,
    Downloader,
    Log,
    Notification,
    Program,
    Proxy,
    RSSParser,
)


class TestProgram:
    def test_program_defaults(self):
        program = Program()
        assert program.rss_time == 900
        assert program.rename_time == 60
        assert program.webui_port == 7892

    def test_program_custom_values(self):
        program = Program(rss_time=1800, rename_time=120, webui_port=8080)
        assert program.rss_time == 1800
        assert program.rename_time == 120
        assert program.webui_port == 8080


class TestDownloader:
    def test_downloader_defaults(self):
        downloader = Downloader()
        assert downloader.type == "qbittorrent"
        assert downloader.host_ == "172.17.0.1:8080"
        assert downloader.username_ == "admin"
        assert downloader.password_ == "adminadmin"
        assert downloader.path == "/downloads/Bangumi"
        assert downloader.ssl is False

    def test_downloader_alias_serialization(self):
        downloader = Downloader()
        data = downloader.model_dump(by_alias=True)
        assert "host" in data
        assert "username" in data
        assert "password" in data
        assert data["host"] == "172.17.0.1:8080"

class TestRSSParser:
    def test_rss_parser_defaults(self):
        parser = RSSParser()
        assert parser.enable is True
        assert parser.filter == ["720", r"\d+-\d"]
        assert parser.language == "zh"

    def test_rss_parser_custom_filter(self):
        parser = RSSParser(filter=["1080", "2160"])
        assert parser.filter == ["1080", "2160"]


class TestBangumiManage:
    def test_bangumi_manage_defaults(self):
        manage = BangumiManage()
        assert manage.enable is True
        assert manage.eps_complete is False
        assert manage.eps_complete_from_source is True
        assert manage.rename_method == "pn"
        assert manage.group_tag is False
        assert manage.remove_bad_torrent is False


class TestLog:
    def test_log_defaults(self):
        log = Log()
        assert log.debug_enable is False

    def test_log_debug_enabled(self):
        log = Log(debug_enable=True)
        assert log.debug_enable is True


class TestProxy:
    def test_proxy_defaults(self):
        proxy = Proxy()
        assert proxy.enable is False
        assert proxy.type == "http"
        assert proxy.host == ""
        assert proxy.port == 0
        assert proxy.username_ == ""
        assert proxy.password_ == ""

class TestNotification:
    def test_notification_defaults(self):
        notif = Notification()
        assert notif.enable is False
        assert notif.type == "telegram"
        assert notif.token_ == ""
        assert notif.chat_id_ == ""


@pytest.mark.parametrize(
    "model_cls, raw_attr, property_attr, env_var, env_value",
    [
        (Downloader, "host_", "host", "TEST_HOST", "192.168.1.1:9090"),
        (Downloader, "username_", "username", "TEST_USER", "testuser"),
        (Downloader, "password_", "password", "TEST_PASS", "testpass123"),
        (Proxy, "username_", "username", "PROXY_USER", "proxyuser"),
        (Proxy, "password_", "password", "PROXY_PASS", "proxypass"),
        (Notification, "token_", "token", "NOTIF_TOKEN", "token123"),
        (Notification, "chat_id_", "chat_id", "NOTIF_CHAT", "12345"),
    ],
)
def test_expandvars_fields(model_cls, raw_attr, property_attr, env_var, env_value, monkeypatch):
    monkeypatch.setenv(env_var, env_value)
    instance = model_cls()
    setattr(instance, raw_attr, f"${env_var}")
    assert getattr(instance, property_attr) == env_value


class TestConfig:
    def test_config_defaults(self):
        config = Config()
        assert isinstance(config.program, Program)
        assert isinstance(config.downloader, Downloader)
        assert isinstance(config.rss_parser, RSSParser)
        assert isinstance(config.bangumi_manage, BangumiManage)
        assert isinstance(config.log, Log)
        assert isinstance(config.proxy, Proxy)
        assert isinstance(config.notification, Notification)
        assert not hasattr(config, "experimental_openai")

    def test_config_model_dump_by_alias(self):
        config = Config()
        data = config.model_dump(by_alias=True)
        assert "program" in data
        assert "downloader" in data
        assert data["downloader"]["host"] == "172.17.0.1:8080"
        assert data["downloader"]["username"] == "admin"
        assert data["downloader"]["password"] == "adminadmin"

    def test_config_from_json(self):
        json_data = {
            "program": {"rss_time": 1200, "rename_time": 90, "webui_port": 8000},
            "downloader": {
                "type": "qbittorrent",
                "host": "localhost:8080",
                "username": "user",
                "password": "pass",
                "path": "/downloads",
                "ssl": True,
            },
            "rss_parser": {"enable": False, "filter": ["1080"], "language": "en"},
            "bangumi_manage": {
                "enable": True,
                "eps_complete": True,
                "eps_complete_from_source": False,
                "rename_method": "normal",
                "group_tag": True,
                "remove_bad_torrent": True,
            },
            "log": {"debug_enable": True},
            "proxy": {
                "enable": True,
                "type": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "username": "proxyuser",
                "password": "proxypass",
            },
            "notification": {
                "enable": True,
                "type": "telegram",
                "token": "token123",
                "chat_id": "12345",
            },
            "experimental_openai": {
                "enable": True,
                "api_key": "sk-123",
                "api_base": "https://api.openai.com/v1",
                "api_type": "openai",
                "api_version": "2023-05-15",
                "model": "gpt-3.5-turbo",
                "deployment_id": "",
            },
        }
        config = Config.model_validate(json_data)
        assert config.program.rss_time == 1200
        assert config.program.rename_time == 90
        assert config.downloader.type == "qbittorrent"
        assert config.downloader.host_ == "localhost:8080"
        assert config.rss_parser.enable is False
        assert config.log.debug_enable is True

    def test_config_json_roundtrip(self):
        config = Config(
            program=Program(rss_time=1500, rename_time=100),
            downloader=Downloader(type="pikpak"),
        )
        data = config.model_dump(by_alias=True)
        json_str = json.dumps(data)
        loaded_data = json.loads(json_str)
        config2 = Config.model_validate(loaded_data)
        assert config2.program.rss_time == 1500
        assert config2.program.rename_time == 100
        assert config2.downloader.type == "pikpak"

    def test_config_partial_override(self):
        base_config = Config()
        override_data = {
            "program": {"rss_time": 2000},
            "downloader": {"type": "transmission"},
        }
        base_dict = base_config.model_dump(by_alias=True)
        base_dict["program"].update(override_data["program"])
        base_dict["downloader"].update(override_data["downloader"])
        config = Config.model_validate(base_dict)
        assert config.program.rss_time == 2000
        assert config.downloader.type == "transmission"
        assert config.downloader.host_ == "172.17.0.1:8080"


@pytest.mark.integration
class TestConfigLoading:
    def test_config_load_from_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_file = Path(tmpdir) / "config.json"
            config_data = {
                "program": {"rss_time": 900, "rename_time": 60, "webui_port": 7892},
                "downloader": {
                    "type": "qbittorrent",
                    "host": "172.17.0.1:8080",
                    "username": "admin",
                    "password": "adminadmin",
                    "path": "/downloads/Bangumi",
                    "ssl": False,
                },
                "rss_parser": {"enable": True, "filter": ["720"], "language": "zh"},
                "bangumi_manage": {
                    "enable": True,
                    "eps_complete": False,
                    "eps_complete_from_source": True,
                    "rename_method": "pn",
                    "group_tag": False,
                    "remove_bad_torrent": False,
                },
                "log": {"debug_enable": False},
                "proxy": {
                    "enable": False,
                    "type": "http",
                    "host": "",
                    "port": 0,
                    "username": "",
                    "password": "",
                },
                "notification": {
                    "enable": False,
                    "type": "telegram",
                    "token": "",
                    "chat_id": "",
                },
                "experimental_openai": {
                    "enable": False,
                    "api_key": "",
                    "api_base": "https://api.openai.com/v1",
                    "api_type": "openai",
                    "api_version": "2023-05-15",
                    "model": "gpt-3.5-turbo",
                    "deployment_id": "",
                },
            }
            with open(config_file, "w") as f:
                json.dump(config_data, f)

            with open(config_file, "r") as f:
                loaded_data = json.load(f)
            config = Config.model_validate(loaded_data)
            assert config.program.rss_time == 900
            assert config.downloader.type == "qbittorrent"


@pytest.mark.integration
def test_settings_load_a_config_json_with_the_removed_openai_section(tmp_path, monkeypatch):
    """A config.json written before the OpenAI parser was removed loads, keeps
    every other value, and is saved back without the old section."""
    from module.conf import config as config_module

    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "program": {"rss_time": 1234, "rename_time": 60, "webui_port": 7892},
                "downloader": {"type": "pikpak", "path": "/downloads/Bangumi"},
                "proxy": {"enable": True, "type": "socks5", "host": "h", "port": 1080},
                "experimental_openai": {
                    "enable": True,
                    "api_key": "sk-old",
                    "api_base": "https://api.openai.com/",
                    "api_type": "azure",
                    "api_version": "2023-05-15",
                    "model": "gpt-3.5-turbo",
                    "deployment_id": "dep",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_file)

    settings = config_module.Settings()

    assert settings.program.rss_time == 1234
    assert settings.downloader.type == "pikpak"
    assert settings.proxy.type == "socks5"
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert "experimental_openai" not in saved
    assert saved["program"]["rss_time"] == 1234
