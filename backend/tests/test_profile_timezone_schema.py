"""Пояс профиля и программы: реальные имена IANA, алиасы и служебные файлы tzdata."""

from zoneinfo import available_timezones

import pytest
from pydantic import ValidationError

from app.schemas.admin_settings import AdminSettingsIn
from app.schemas.me import ProfileUpdateIn


def test_timezone_validation_accepts_the_existing_iana_catalog() -> None:
    # После отказа от обхода каталога в запросе сохраняем весь прежний набор имен.
    zones = available_timezones() - {"localtime", "Factory"}
    assert {"Europe/Helsinki", "UTC", "Etc/GMT+5"} <= zones
    for zone in zones:
        assert ProfileUpdateIn(tz=zone).tz == zone
        assert AdminSettingsIn(default_tz=zone).default_tz == zone


@pytest.mark.parametrize(
    "zone",
    [
        "Mars/Olympus",
        "europe/helsinki",
        "localtime",
        "Factory",
        "posixrules",
        "posix/UTC",
        "right/UTC",
        "Europe",
        "zone.tab",
        "/usr/share/zoneinfo/UTC",
        "../UTC",
        "Europe/../UTC",
        "Europe//Helsinki",
        "Europe/./Helsinki",
        "Europe/Helsinki/",
        "Europe/Helsinki\x00",
        "",
    ],
)
def test_timezone_validation_rejects_service_files_and_paths(zone: str) -> None:
    with pytest.raises(ValidationError) as profile:
        ProfileUpdateIn(tz=zone)
    assert profile.value.errors()[0]["loc"] == ("tz",)
    with pytest.raises(ValidationError) as settings:
        AdminSettingsIn(default_tz=zone)
    assert settings.value.errors()[0]["loc"] == ("default_tz",)
