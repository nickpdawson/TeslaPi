"""get_music_share_config key precedence.

The live Pi's teslausb config sets MUSIC_SERVER / MUSIC_USER / MUSIC_PASSWORD for the
music share. These were ignored, so the music mount fell back to the archive server
and SHARE_USER="guest".
"""

from backend.services.share_browser import get_music_share_config


def _write(conf_path, **values):
    with open(conf_path, "w") as fh:
        for key, value in values.items():
            fh.write(f'export {key}="{value}"\n')


def test_uppercase_music_keys_used(conf_path):
    _write(
        conf_path,
        ARCHIVE_SERVER="10.15.15.5", SHARE_USER="guest", SHARE_PASSWORD="archivepw",
        SHARE_DOMAIN="ARCHIVE", MUSIC_SERVER="10.15.1.5", MUSIC_SHARE_NAME="music",
        MUSIC_SHARE_TYPE="nfs", MUSIC_USER="azuser", MUSIC_PASSWORD="musicpw",
        MUSIC_DOMAIN="DZSEC",
    )
    cfg = get_music_share_config()
    assert cfg == {
        "server": "10.15.1.5", "share_name": "music", "share_type": "nfs",
        "username": "azuser", "password": "musicpw", "domain": "DZSEC",
    }


def test_music_pass_alias(conf_path):
    _write(conf_path, MUSIC_SERVER="10.15.1.5", MUSIC_SHARE_NAME="music",
           MUSIC_USER="azuser", MUSIC_PASS="pw2")
    assert get_music_share_config()["password"] == "pw2"


def test_lowercase_keys_win(conf_path):
    _write(
        conf_path,
        music_share_server="nas", music_share_name="tunes", music_share_type="cifs",
        music_share_user="u", music_share_pass="p", music_share_domain="d",
        MUSIC_SERVER="10.15.1.5", MUSIC_SHARE_NAME="music", MUSIC_SHARE_TYPE="nfs",
        MUSIC_USER="azuser", MUSIC_PASSWORD="musicpw", MUSIC_DOMAIN="DZSEC",
    )
    cfg = get_music_share_config()
    assert cfg == {
        "server": "nas", "share_name": "tunes", "share_type": "cifs",
        "username": "u", "password": "p", "domain": "d",
    }


def test_falls_back_to_archive_share(conf_path):
    _write(conf_path, ARCHIVE_SERVER="10.15.15.5", MUSIC_SHARE_NAME="music",
           SHARE_USER="guest", SHARE_PASSWORD="archivepw", SHARE_DOMAIN="ARCHIVE")
    cfg = get_music_share_config()
    assert cfg == {
        "server": "10.15.15.5", "share_name": "music", "share_type": "cifs",
        "username": "guest", "password": "archivepw", "domain": "ARCHIVE",
    }


def test_music_user_never_gets_archive_password(conf_path):
    _write(conf_path, MUSIC_SERVER="10.15.1.5", MUSIC_SHARE_NAME="music",
           MUSIC_USER="azuser", SHARE_USER="guest", SHARE_PASSWORD="archivepw",
           SHARE_DOMAIN="ARCHIVE")
    cfg = get_music_share_config()
    assert cfg["username"] == "azuser"
    assert cfg["password"] == ""
    assert cfg["domain"] == ""


def test_missing_share_name_is_none(conf_path):
    _write(conf_path, MUSIC_SERVER="10.15.1.5", MUSIC_USER="azuser")
    assert get_music_share_config() is None


_ARCHIVE_CREDS = dict(SHARE_USER="guest", SHARE_PASSWORD="archivepw", SHARE_DOMAIN="ARCHIVE")


def test_separate_music_server_never_gets_archive_creds(conf_path):
    # Archive credentials must not be sent to a different host.
    _write(conf_path, ARCHIVE_SERVER="10.15.15.5", MUSIC_SERVER="10.15.1.5",
           MUSIC_SHARE_NAME="music", MUSIC_USER="", **_ARCHIVE_CREDS)
    cfg = get_music_share_config()
    assert cfg["server"] == "10.15.1.5"
    assert (cfg["username"], cfg["password"], cfg["domain"]) == ("", "", "")


def test_music_password_never_paired_with_archive_user(conf_path):
    _write(conf_path, ARCHIVE_SERVER="10.15.15.5", MUSIC_SHARE_NAME="music",
           MUSIC_PASSWORD="musicpw", **_ARCHIVE_CREDS)
    cfg = get_music_share_config()
    assert (cfg["username"], cfg["password"], cfg["domain"]) == ("", "musicpw", "")


def test_same_server_without_music_creds_uses_archive_creds(conf_path):
    _write(conf_path, ARCHIVE_SERVER="10.15.15.5", MUSIC_SERVER="10.15.15.5",
           MUSIC_SHARE_NAME="music", **_ARCHIVE_CREDS)
    cfg = get_music_share_config()
    assert (cfg["username"], cfg["password"], cfg["domain"]) == ("guest", "archivepw", "ARCHIVE")
