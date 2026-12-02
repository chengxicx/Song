"""
/book/youtube routes: caption-track discovery and yt-dlp installation.

The import page asks this blueprint what caption tracks a video has, so
the user can pick one before importing; Settings asks whether yt-dlp is
installed and can install it.  All endpoints answer JSON -- the import
page keeps the user's typed URL on every failure.
"""

from flask import Blueprint, jsonify, request

from lute.book import whisper_transcribe, youtube_media
from lute.book.service import youtube_video_id
from lute.db import db
from lute.i18n import t
from lute.models.language import Language
from lute.multiuser.permissions import admin_only_if_multiuser_json

bp = Blueprint("youtube", __name__, url_prefix="/book/youtube")


def transcribe_ready():
    """
    Whether any ASR engine is installed.

    The import page offers "speech recognition" only when one is, and
    falls back to "no subtitles" otherwise, so it needs this even when
    caption discovery itself fails.
    """
    if whisper_transcribe.whisper_status()["installed"]:
        return True
    try:
        from lute.book import sensevoice

        return sensevoice.installed()
    except Exception:  # pylint: disable=broad-except
        return False


def _language_from_arg(raw):
    "The Language for a form's language_id, or None."
    try:
        language_id = int(raw)
    except (TypeError, ValueError):
        return None
    return db.session.get(Language, language_id)


@bp.route("/available", methods=["GET"])
def youtube_available():
    "Whether the optional yt-dlp dependency is installed."
    return jsonify(youtube_media.youtube_status())


@bp.route("/install", methods=["POST"])
@admin_only_if_multiuser_json
def youtube_install():
    """
    pip-install yt-dlp on demand.

    Answers JSON (not flash+redirect) so the import page keeps the URL
    the user already typed.
    """
    ok, message = youtube_media.install_ytdlp()
    return jsonify({"ok": ok, "message": message})


@bp.route("/caption_tracks", methods=["GET"])
def youtube_caption_tracks():
    """
    Caption tracks for a video, for the import page's subtitle-source
    picker: {ok, installed, tracks, title, transcribe_ready}.

    A failure answers 400 with a short, actionable message -- the page
    shows it next to the picker instead of losing the form.
    """
    url = (request.args.get("url") or "").strip()
    if youtube_video_id(url) is None:
        return (
            jsonify(
                {"ok": False, "error": t("Please enter a valid YouTube video URL.")}
            ),
            400,
        )

    ready = transcribe_ready()
    if not youtube_media.youtube_status()["installed"]:
        return jsonify(
            {
                "ok": True,
                "installed": False,
                "tracks": [],
                "title": "",
                "transcribe_ready": ready,
            }
        )

    language = _language_from_arg(request.args.get("language_id"))
    preferred = whisper_transcribe.whisper_lang_code(language) if language else None
    try:
        info = youtube_media.list_caption_tracks(url, preferred_lang=preferred or None)
    except youtube_media.YoutubeBlockedError as e:
        return (
            jsonify(
                {
                    "ok": False,
                    "installed": True,
                    "code": "blocked",
                    "error": str(e),
                    "transcribe_ready": ready,
                }
            ),
            400,
        )
    except youtube_media.YtDlpError as e:
        return (
            jsonify(
                {
                    "ok": False,
                    "installed": True,
                    "code": "ytdlp_error",
                    "error": str(e),
                    "transcribe_ready": ready,
                }
            ),
            400,
        )

    return jsonify(
        {
            "ok": True,
            "installed": True,
            "title": info["title"],
            "tracks": info["tracks"],
            "transcribe_ready": ready,
        }
    )
