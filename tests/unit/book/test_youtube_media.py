"""
Tests for lute.book.youtube_media (yt-dlp wrapper).

Nothing here talks to YouTube: every subprocess call is faked.
"""

import json
import os
import subprocess
from unittest.mock import patch

import pytest

from lute.book import youtube_media
from lute.book.youtube_media import YtDlpError, YoutubeBlockedError

INSTALLED = {"installed": True, "missing": [], "ffmpeg": False}


class _Proc:
    "Stand-in for subprocess.CompletedProcess."

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _installed_patch():
    "Pretend yt-dlp is installed, without touching importlib globally."
    return patch.object(youtube_media, "youtube_status", return_value=dict(INSTALLED))


def _output_dir(args):
    "The -o template's directory, i.e. the per-call work dir (None if absent)."
    if "-o" not in args:
        return None
    return os.path.dirname(args[args.index("-o") + 1])


def _writing_run(files, returncode=0, stdout="", stderr=""):
    "A fake subprocess.run that writes files into the -o directory."

    def run(args, **_kwargs):
        directory = _output_dir(args)
        if directory:
            for name, content in files.items():
                with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
                    f.write(content)
        return _Proc(returncode, stdout, stderr)

    return run


# ---------------------------------------------------------------------
# status / install
# ---------------------------------------------------------------------


def test_youtube_status_reports_missing_package():
    with patch.object(youtube_media.importlib.util, "find_spec", return_value=None):
        status = youtube_media.youtube_status()
    assert status["installed"] is False
    assert status["missing"] == ["yt_dlp"]


def test_youtube_status_reports_installed_package():
    with patch.object(
        youtube_media.importlib.util, "find_spec", return_value=object()
    ), patch.object(youtube_media.shutil, "which", return_value="/usr/bin/ffmpeg"):
        status = youtube_media.youtube_status()
    assert status["installed"] is True
    assert status["missing"] == []
    assert status["ffmpeg"] is True


def test_install_ytdlp_success():
    with patch.object(youtube_media.subprocess, "run", return_value=_Proc()):
        ok, message = youtube_media.install_ytdlp()
    assert ok is True
    assert "Installed yt-dlp" in message


def test_install_ytdlp_failure_reports_pip_output():
    proc = _Proc(returncode=1, stderr="ERROR: no matching distribution")
    with patch.object(youtube_media.subprocess, "run", return_value=proc):
        ok, message = youtube_media.install_ytdlp()
    assert ok is False
    assert "no matching distribution" in message


def test_install_ytdlp_timeout():
    with patch.object(
        youtube_media.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd="pip", timeout=1),
    ):
        ok, message = youtube_media.install_ytdlp()
    assert ok is False
    assert "timed out" in message


# ---------------------------------------------------------------------
# track listing
# ---------------------------------------------------------------------

INFO = {
    "title": "A video",
    "subtitles": {"en": [{"name": "English", "ext": "vtt"}]},
    "automatic_captions": {
        "ja-orig": [{"name": "Japanese (auto-generated)", "ext": "vtt"}],
        "ja": [{"name": "Japanese", "ext": "vtt"}],
        "ab": [{"name": "Abkhazian", "ext": "vtt"}],
    },
}


def test_list_caption_tracks_keeps_manual_and_original_auto_only():
    run = _writing_run({}, stdout=json.dumps(INFO))
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        info = youtube_media.list_caption_tracks(
            "https://youtu.be/x", preferred_lang="ja"
        )

    assert info["title"] == "A video"
    keys = [t["key"] for t in info["tracks"]]
    assert keys == ["manual:en", "asr:ja-orig", "asr:ja"]
    assert "asr:ab" not in keys, "translation tracks must not flood the picker"
    assert info["tracks"][1]["kind"] == "asr"
    assert info["tracks"][1]["name"] == "Japanese (auto-generated)"


def test_list_caption_tracks_without_captions_is_empty():
    run = _writing_run({}, stdout=json.dumps({"title": "Silent"}))
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        info = youtube_media.list_caption_tracks("https://youtu.be/x")
    assert info["tracks"] == []


def test_list_caption_tracks_unreadable_json_raises():
    run = _writing_run({}, stdout="not json")
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with pytest.raises(YtDlpError):
            youtube_media.list_caption_tracks("https://youtu.be/x")


# ---------------------------------------------------------------------
# pick_best_track
# ---------------------------------------------------------------------


def test_pick_best_track_prefers_the_book_language():
    tracks = [
        {"lang": "en", "kind": "manual"},
        {"lang": "ja", "kind": "asr"},
    ]
    assert youtube_media.pick_best_track(tracks, "ja") == tracks[1]


def test_pick_best_track_prefers_manual_over_auto():
    tracks = [
        {"lang": "en", "kind": "asr"},
        {"lang": "en", "kind": "manual"},
    ]
    assert youtube_media.pick_best_track(tracks, "en") == tracks[1]


def test_pick_best_track_matches_regional_variants():
    tracks = [{"lang": "ja-orig", "kind": "asr"}]
    assert youtube_media.pick_best_track(tracks, "ja") == tracks[0]


def test_pick_best_track_falls_back_to_first_manual_then_first():
    manual = {"lang": "en", "kind": "manual"}
    auto = {"lang": "de", "kind": "asr"}
    assert youtube_media.pick_best_track([auto, manual], None) == manual
    assert youtube_media.pick_best_track([auto], None) == auto
    assert youtube_media.pick_best_track([], "ja") is None


# ---------------------------------------------------------------------
# downloads
# ---------------------------------------------------------------------

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n"


def test_download_caption_returns_content_and_cleans_up(tmp_path):
    run = _writing_run({"vid.en.vtt": VTT})
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        content, ext = youtube_media.download_caption(
            "https://youtu.be/x", "manual", "en", str(tmp_path)
        )
    assert ext == ".vtt"
    assert "hello" in content
    assert [p for p in os.listdir(tmp_path) if p.startswith("ytdlp_")] == []


def test_download_caption_without_a_track_raises(tmp_path):
    run = _writing_run({})
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with pytest.raises(YtDlpError):
            youtube_media.download_caption(
                "https://youtu.be/x", "asr", "ja", str(tmp_path)
            )
    assert [p for p in os.listdir(tmp_path) if p.startswith("ytdlp_")] == []


def test_download_audio_moves_the_file_into_the_destination(tmp_path):
    run = _writing_run({"vid.m4a": "fake audio"})
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        name = youtube_media.download_audio(
            "https://youtu.be/x", str(tmp_path), max_bytes=1024
        )
    assert name.startswith("youtube_")
    assert name.endswith(".m4a")
    assert (tmp_path / name).read_text(encoding="utf-8") == "fake audio"
    assert [p for p in os.listdir(tmp_path) if p.startswith("ytdlp_")] == []


def test_download_audio_without_a_stream_raises(tmp_path):
    run = _writing_run({})
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with pytest.raises(YtDlpError):
            youtube_media.download_audio("https://youtu.be/x", str(tmp_path), 1024)


# ---------------------------------------------------------------------
# error classification
# ---------------------------------------------------------------------


def _raises_for(stderr):
    run = lambda args, **kwargs: _Proc(returncode=1, stderr=stderr)  # noqa: E731
    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with pytest.raises(YtDlpError) as info:
            youtube_media.list_caption_tracks("https://youtu.be/x")
    return info.value


def test_bot_check_is_reported_as_blocked():
    err = _raises_for("ERROR: [youtube] x: Sign in to confirm you're not a bot")
    assert isinstance(err, YoutubeBlockedError)
    assert "LUTE_YOUTUBE_PROXY" in str(err)


def test_unavailable_video_has_a_clear_message():
    err = _raises_for("ERROR: [youtube] x: Video unavailable")
    assert not isinstance(err, YoutubeBlockedError)
    assert "unavailable" in str(err)


def test_unknown_failure_keeps_the_stderr_tail():
    err = _raises_for("ERROR: something odd happened")
    assert "something odd happened" in str(err)


def test_run_without_the_package_raises_not_installed():
    with patch.object(
        youtube_media,
        "youtube_status",
        return_value={"installed": False, "missing": []},
    ):
        with pytest.raises(YtDlpError):
            youtube_media.list_caption_tracks("https://youtu.be/x")


# ---------------------------------------------------------------------
# proxy
# ---------------------------------------------------------------------


def test_youtube_proxy_is_passed_to_yt_dlp():
    seen = {}

    def run(args, **_kwargs):
        seen["args"] = args
        return _Proc(stdout=json.dumps({"title": "T"}))

    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with patch.dict(os.environ, {"LUTE_YOUTUBE_PROXY": "http://127.0.0.1:18888"}):
            youtube_media.list_caption_tracks("https://youtu.be/x")

    assert "--proxy" in seen["args"]
    assert "http://127.0.0.1:18888" in seen["args"]


def test_no_proxy_means_no_proxy_argument():
    seen = {}

    def run(args, **_kwargs):
        seen["args"] = args
        return _Proc(stdout=json.dumps({"title": "T"}))

    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LUTE_YOUTUBE_PROXY", None)
            youtube_media.list_caption_tracks("https://youtu.be/x")

    assert "--proxy" not in seen["args"]


def test_cookies_file_is_passed_to_yt_dlp(tmp_path):
    "LUTE_YOUTUBE_COOKIES gives yt-dlp a signed-in session."
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    seen = {}

    def run(args, **_kwargs):
        seen["args"] = args
        return _Proc(stdout=json.dumps({"title": "T"}))

    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with patch.dict(os.environ, {"LUTE_YOUTUBE_COOKIES": str(cookies)}):
            youtube_media.list_caption_tracks("https://youtu.be/x")

    assert "--cookies" in seen["args"]
    assert str(cookies) in seen["args"]


def test_missing_cookies_file_is_ignored(tmp_path):
    "A stale path must not break every request."
    seen = {}

    def run(args, **_kwargs):
        seen["args"] = args
        return _Proc(stdout=json.dumps({"title": "T"}))

    with _installed_patch(), patch.object(
        youtube_media.subprocess, "run", side_effect=run
    ):
        with patch.dict(
            os.environ, {"LUTE_YOUTUBE_COOKIES": str(tmp_path / "gone.txt")}
        ):
            youtube_media.list_caption_tracks("https://youtu.be/x")

    assert "--cookies" not in seen["args"]
