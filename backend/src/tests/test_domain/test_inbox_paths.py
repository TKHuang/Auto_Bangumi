"""The download inbox sits beside the library, never in it, and a config
saved before the inbox existed still loads."""

import pytest

from module.conf.models import Config, Downloader
from module.domain.inbox_paths import InboxPathError, clean_cloud_path, inbox_path


@pytest.mark.parametrize("library, inbox", [
    ("Bangumi", "/Bangumi-inbox"),
    ("/Bangumi", "/Bangumi-inbox"),
    ("/Bangumi/", "/Bangumi-inbox"),
    (" Bangumi-dev ", "/Bangumi-dev-inbox"),
    ("Bangumi-dev", "/Bangumi-dev-inbox"),
    ("/downloads/Bangumi", "/downloads/Bangumi-inbox"),
    ("\\media\\Bangumi", "/media/Bangumi-inbox"),
])
def test_the_default_inbox_is_the_library_with_inbox_beside_it(library, inbox):
    assert inbox_path(library) == inbox
    assert inbox_path(library, None) == inbox_path(library, "  ") == inbox


def test_a_configured_inbox_beside_the_library_is_kept_clean():
    assert inbox_path("Bangumi", "Inbox/AB") == "/Inbox/AB"
    assert inbox_path("Bangumi", "/x/./y/../AB-inbox/") == "/x/AB-inbox"
    assert inbox_path("/a/Bangumi", "/a/Bangumi2") == "/a/Bangumi2"


@pytest.mark.parametrize("library, configured", [
    ("Bangumi", "Bangumi"),
    ("Bangumi", "/Bangumi/"),
    ("Bangumi", " Bangumi "),
    ("Bangumi", "Bangumi/inbox"),
    ("Bangumi", "/Bangumi/Show (2026)/Season 1/.inbox"),
    ("Bangumi", "Bangumi-inbox/../Bangumi/inbox"),
    ("Bangumi", "Other/../Bangumi"),
    ("/media/Bangumi", "/media"),
    ("Bangumi", "/"),
    ("Bangumi", "/.."),
    ("Bangumi", "../Bangumi-inbox"),
    ("/", None),
    ("", None),
    ("..", None),
])
def test_an_inbox_in_the_library_holding_it_or_at_the_root_is_refused(library, configured):
    with pytest.raises(InboxPathError):
        inbox_path(library, configured)


def test_a_clean_path_drops_empty_and_dot_parts():
    assert clean_cloud_path("") == "/"
    assert clean_cloud_path("//a// b /./c/..") == "/a/b"
    with pytest.raises(InboxPathError):
        clean_cloud_path("a/../..")


def test_a_config_saved_before_the_inbox_loads_and_saves_with_no_inbox():
    old = {"downloader": {"type": "pikpak", "host": "", "username": "u", "password": "p", "path": "Bangumi",
                          "ssl": False}}
    config = Config.model_validate(old)
    assert config.downloader.inbox_path is None and config.downloader.path == "Bangumi"
    dumped = config.model_dump()["downloader"]
    assert dumped["inbox_path"] is None and dumped["path"] == "Bangumi"
    assert Config.model_validate(config.model_dump()).downloader.inbox_path is None
    assert Downloader(inbox_path="/Elsewhere").inbox_path == "/Elsewhere"
