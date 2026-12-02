"""
Fetch a YouTube video's caption tracks -- and, when it has none, its
audio -- with yt-dlp.

Mirrors the optional-dependency pattern of lute.book.whisper_transcribe:
yt-dlp is pip installed on demand, detected with importlib.util.find_spec,
and only imported (as a subprocess) when a fetch actually runs.

Why a subprocess and not the Python API: yt-dlp's extractor is a large,
frequently updated package, and running it in-process would pin the
server to whatever version happened to be installed at startup.  The
CLI is the interface yt-dlp itself supports and tests.

A server whose address YouTube distrusts gets "Sign in to confirm you're
not a bot" for every request.  Two environment variables exist for that
and both are optional: LUTE_YOUTUBE_PROXY (an egress YouTube accepts)
and LUTE_YOUTUBE_COOKIES (a cookies.txt exported from a signed-in
browser).  Unset means requests go out directly, exactly as before.

Nothing here touches Flask or the database; the routes and the import
handler own all of that.
"""

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import uuid

from lute.utils.outbound_proxy import youtube_proxies

logger = logging.getLogger(__name__)

# Kept in sync with the "youtube" extra in pyproject.toml.
YTDLP_INSTALL_SPECS = ["yt-dlp>=2024.10.7"]
_PIP_TIMEOUT_SECONDS = 900

# Timeouts: metadata and subtitles are small requests; an audio download
# can be a long video, and it runs synchronously inside the import
# request (same as the mp3 / video URL downloads).
_DUMP_TIMEOUT_SECONDS = 60
_SUBTITLE_TIMEOUT_SECONDS = 120
_AUDIO_TIMEOUT_SECONDS = 1800

# Recent yt-dlp releases pick their YouTube clients dynamically and
# sometimes need a JS runtime for the full format list.  When a release
# breaks extraction, the workaround goes here (one line) rather than in
# the call sites, e.g. "youtube:player_client=android,web".
EXTRACTOR_ARGS = None

# A datacenter address gets "Sign in to confirm you're not a bot" (HTTP
# 403) no matter which player client is asked.  Two ways out, both
# optional: an egress proxy (LUTE_YOUTUBE_PROXY, see
# lute.utils.outbound_proxy) or a cookies file exported from a browser
# that is signed in to YouTube (this variable).  Cookies are what yt-dlp
# itself suggests for this error and are usually enough.
COOKIES_ENV = "LUTE_YOUTUBE_COOKIES"

# Audio-only containers yt-dlp may produce.  m4a is the preferred DASH
# stream (single file, no muxing, so no ffmpeg needed); both ASR engines
# decode all of these through PyAV.
_AUDIO_EXTENSIONS = (".m4a", ".webm", ".opus", ".mp3", ".aac", ".ogg", ".wav")


class YtDlpError(RuntimeError):
    """yt-dlp could not do what was asked.  The message is user-facing."""


class YtDlpNotInstalled(YtDlpError):
    """The optional yt-dlp package is missing on this server."""


class YoutubeBlockedError(YtDlpError):
    """YouTube refused the server's request (bot check / 403)."""


def youtube_status():
    """
    UI summary of the yt-dlp dependency:
      {"installed": bool, "missing": [package names], "ffmpeg": bool}

    ffmpeg is reported for diagnostics only: caption conversion and the
    single-file m4a download both work without it.
    """
    installed = importlib.util.find_spec("yt_dlp") is not None
    return {
        "installed": installed,
        "missing": [] if installed else ["yt_dlp"],
        "ffmpeg": shutil.which("ffmpeg") is not None,
    }


def install_ytdlp():
    """
    pip-install yt-dlp.

    Returns (ok, message).  Same contract as install_whisper.
    """
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--only-binary=:all:",
                *YTDLP_INSTALL_SPECS,
            ],
            capture_output=True,
            text=True,
            timeout=_PIP_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "pip install of yt-dlp timed out"
    except OSError as e:
        return False, f"Could not run pip: {e}"
    if proc.returncode != 0:
        output = (proc.stdout or "") + (proc.stderr or "")
        return False, "pip install of yt-dlp failed:\n" + output.strip()[-2000:]
    return True, (
        "Installed yt-dlp.  If the import page still says it is missing, "
        "restart the app."
    )


def _base_args():
    "The yt-dlp invocation prefix shared by every call."
    args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
    ]
    proxies = youtube_proxies()
    if proxies:
        args += ["--proxy", proxies["https"]]
    cookies = (os.environ.get(COOKIES_ENV) or "").strip()
    if cookies:
        if os.path.exists(cookies):
            args += ["--cookies", cookies]
        else:
            logger.warning("%s points at a missing file: %s", COOKIES_ENV, cookies)
    if EXTRACTOR_ARGS:
        args += ["--extractor-args", EXTRACTOR_ARGS]
    return args


def _classify(output):
    """
    Map yt-dlp's stderr onto a readable exception.

    The bot-check case is by far the most common on a server and is the
    one users can actually act on, so it gets its own message and type.
    """
    low = (output or "").lower()
    if any(
        marker in low
        for marker in (
            "sign in to confirm",
            "not a bot",
            "http error 403",
            "403 forbidden",
        )
    ):
        return YoutubeBlockedError(
            "YouTube refused this server's request (bot check). "
            "Set LUTE_YOUTUBE_PROXY or LUTE_YOUTUBE_COOKIES on the server, "
            "or upload a subtitle file."
        )
    if any(
        marker in low
        for marker in (
            "video unavailable",
            "private video",
            "has been removed",
            "not available in your country",
            "removed by the uploader",
        )
    ):
        return YtDlpError(
            "This video is unavailable (private, removed, or region-locked)."
        )
    if "larger than max-filesize" in low:
        return YtDlpError("This video's audio is too large to download.")
    if "requested format is not available" in low or "no video formats" in low:
        return YtDlpError("This video has no downloadable audio stream.")
    tail = " ".join((output or "").split())[-300:]
    return YtDlpError(f"yt-dlp failed: {tail}" if tail else "yt-dlp failed.")


def _run(args, timeout):
    "Run yt-dlp with the shared prefix; returns stdout, raises YtDlpError."
    if not youtube_status()["installed"]:
        raise YtDlpNotInstalled(
            "yt-dlp isn't installed on this server yet -- install it from "
            "the import page or Settings."
        )
    try:
        proc = subprocess.run(
            _base_args() + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise YtDlpError("yt-dlp timed out while talking to YouTube.") from e
    except OSError as e:
        raise YtDlpNotInstalled(f"Could not run yt-dlp: {e}") from e
    if proc.returncode != 0:
        stderr = proc.stderr or ""
        logger.warning("yt-dlp failed (%s): %s", proc.returncode, stderr[-2000:])
        raise _classify(stderr or proc.stdout or "")
    return proc.stdout or ""


def _track_name(formats, lang):
    "A human label for a caption track: yt-dlp's own name, else the code."
    for fmt in formats or []:
        name = (fmt.get("name") or "").strip()
        if name:
            return name
    return lang


def _original_auto_langs(auto, preferred_lang):
    """
    The auto-caption keys worth offering.

    ``automatic_captions`` carries every translation YouTube can produce
    (a hundred-odd languages); listing them all would bury the form.  The
    ``*-orig`` key is the recognizer's own transcript of the spoken
    audio, which is the one people actually want; the preferred language
    and the first key are offered as well when they differ.
    """
    if not auto:
        return []
    keys = list(auto.keys())
    chosen = []
    for key in keys:
        if key.endswith("-orig") and key not in chosen:
            chosen.append(key)
            break
    for key in ([preferred_lang] if preferred_lang else []) + keys[:1]:
        if key and key in auto and key not in chosen:
            chosen.append(key)
    return chosen[:3]


def _tracks_from_info(info, preferred_lang=None):
    "Caption tracks of a yt-dlp info dict, manual first."
    tracks = []
    for lang, formats in (info.get("subtitles") or {}).items():
        tracks.append(
            {
                "key": f"manual:{lang}",
                "lang": lang,
                "kind": "manual",
                "name": _track_name(formats, lang),
            }
        )
    auto = info.get("automatic_captions") or {}
    for lang in _original_auto_langs(auto, preferred_lang):
        tracks.append(
            {
                "key": f"asr:{lang}",
                "lang": lang,
                "kind": "asr",
                "name": _track_name(auto.get(lang), lang),
            }
        )
    return tracks


def list_caption_tracks(url, preferred_lang=None):
    """
    Caption tracks available for a video, without downloading any media.

    Returns {"title": str, "tracks": [{key, lang, kind, name}]}.  Raises
    YtDlpError (or a subclass) when yt-dlp cannot read the video.
    """
    out = _run(["--dump-json", "--skip-download", url], _DUMP_TIMEOUT_SECONDS)
    line = next((ln for ln in reversed(out.splitlines()) if ln.strip()), "")
    try:
        info = json.loads(line)
    except (ValueError, TypeError) as e:
        raise YtDlpError("Could not read the video's information from YouTube.") from e
    if not isinstance(info, dict):
        raise YtDlpError("Could not read the video's information from YouTube.")
    return {
        "title": (info.get("title") or "").strip(),
        "tracks": _tracks_from_info(info, preferred_lang),
    }


def _matches_language(track, preferred_lang):
    "True when the track's language is the preferred one (ja matches ja-orig)."
    if not preferred_lang:
        return False
    lang = (track.get("lang") or "").lower()
    preferred = preferred_lang.lower()
    return lang == preferred or lang.startswith(preferred + "-")


def pick_best_track(tracks, preferred_lang=None):
    """
    The track "Automatic" should use: the preferred language first, and a
    human-made track over an auto-generated one; None when there is none.
    """
    if not tracks:
        return None
    for kind in ("manual", "asr"):
        for track in tracks:
            if track.get("kind") == kind and _matches_language(track, preferred_lang):
                return track
    for track in tracks:
        if track.get("kind") == "manual":
            return track
    return tracks[0]


def _first_file(directory, extensions):
    "The first file in a directory with one of the given extensions."
    for name in sorted(os.listdir(directory)):
        if name.lower().endswith(extensions):
            return os.path.join(directory, name)
    return None


def download_caption(url, kind, lang, dest_dir):
    """
    Download one caption track as WebVTT.

    Returns (content, ext).  ``--convert-subs vtt`` is yt-dlp's own Python
    converter, so this needs no ffmpeg.  ``kind`` is "manual" or "asr".
    """
    work_dir = tempfile.mkdtemp(dir=dest_dir, prefix="ytdlp_")
    try:
        flag = "--write-auto-subs" if kind == "asr" else "--write-subs"
        _run(
            [
                "--skip-download",
                flag,
                "--sub-langs",
                lang,
                "--sub-format",
                "vtt/srt/best",
                "--convert-subs",
                "vtt",
                "-o",
                os.path.join(work_dir, "%(id)s.%(ext)s"),
                url,
            ],
            _SUBTITLE_TIMEOUT_SECONDS,
        )
        path = _first_file(work_dir, (".vtt", ".srt"))
        if path is None:
            raise YtDlpError("YouTube did not return the requested subtitle track.")
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            content = f.read()
        return content, (".vtt" if path.lower().endswith(".vtt") else ".srt")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def download_audio(url, dest_dir, max_bytes):
    """
    Download the video's audio-only stream into dest_dir.

    Returns the filename inside dest_dir, matching download_url_to_file's
    contract so the existing temp-file cleanup applies.  The format list
    starts with a single-file m4a DASH stream, which yt-dlp can fetch
    without muxing and therefore without ffmpeg.
    """
    work_dir = tempfile.mkdtemp(dir=dest_dir, prefix="ytdlp_")
    try:
        _run(
            [
                "-f",
                "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
                "--no-part",
                "--max-filesize",
                str(int(max_bytes)),
                "-o",
                os.path.join(work_dir, "%(id)s.%(ext)s"),
                url,
            ],
            _AUDIO_TIMEOUT_SECONDS,
        )
        path = _first_file(work_dir, _AUDIO_EXTENSIONS)
        if path is None:
            raise YtDlpError("This video has no downloadable audio stream.")
        ext = os.path.splitext(path)[1].lower() or ".m4a"
        target = os.path.join(dest_dir, f"youtube_{uuid.uuid4().hex}{ext}")
        shutil.move(path, target)
        return os.path.basename(target)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
