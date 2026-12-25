from pathlib import Path

import pytest

from smoodl.config import Settings


@pytest.mark.parametrize("tool", ["yt-dlp", "gallery-dl"])
def test_site_cookie_is_used_by_both_extractors_without_cross_site_fallback(
    tmp_path: Path, tool: str
):
    instagram = tmp_path / "instagram.txt"
    instagram.write_text("# Netscape HTTP Cookie File\n")
    settings = Settings(
        platform_cookies_dir=tmp_path, yt_dlp_cookies_file=None, gallery_dl_cookies_file=None
    )
    assert settings.cookie_file_for("https://www.instagram.com/p/test/", tool) == instagram
    assert settings.cookie_file_for("https://instagram.com.evil.example/test", tool) is None
    assert settings.cookie_file_for("https://x.com/test", tool) is None


def test_short_links_select_the_same_cookie_file_as_canonical_site(tmp_path: Path):
    cookie = tmp_path / "xiaohongshu.txt"
    cookie.touch()
    settings = Settings(platform_cookies_dir=tmp_path)
    for host in ("xhslink.cn", "xhslink.com", "www.xiaohongshu.com"):
        assert settings.cookie_file_for(f"https://{host}/a", "yt-dlp") == cookie


def test_legacy_cookie_settings_remain_available_when_no_site_file_exists(tmp_path: Path):
    settings = Settings(
        platform_cookies_dir=tmp_path,
        yt_dlp_cookies_file=tmp_path / "yt.txt",
        gallery_dl_cookies_file=tmp_path / "gallery.txt",
    )
    assert (
        settings.cookie_file_for("https://www.instagram.com/p/a/", "yt-dlp") == tmp_path / "yt.txt"
    )
    assert settings.cookie_file_for("https://x.com/a", "gallery-dl") == tmp_path / "gallery.txt"
