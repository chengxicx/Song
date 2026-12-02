"""
book helper routines.
"""

import contextlib
import html
import json
import os
import re
import shutil
import urllib.parse
import uuid
import zipfile
from io import StringIO, TextIOWrapper, BytesIO
from datetime import datetime
from dataclasses import dataclass
from tempfile import TemporaryFile
import requests
from bs4 import BeautifulSoup
from flask import current_app, flash, has_request_context
from openepub import Epub, EpubError
from pypdf import PdfReader
from subtitle_parser import SrtParser
from lute.book.model import Repository
from lute.models.book import Text as DBText
from lute.utils.manga_images import image_path_for_page
from lute.utils.mp4faststart import faststart_quietly
from lute.utils.outbound_proxy import bilibili_proxies


class BookImportException(Exception):
    """
    Exception to throw on book import error.
    """

    def __init__(self, message="A custom error occurred", cause=None):
        self.cause = cause
        self.message = message
        super().__init__(message)


# When a video / audio book is imported from an online URL, files
# under this many bytes are downloaded and stored locally so the player
# does not depend on a flaky remote host.  Larger files are streamed
# directly from their remote URL.  Online *subtitle* URLs are always
# downloaded locally (they are small and needed for word lookups).
MEDIA_LOCAL_MAX_BYTES = 20 * 1024 * 1024  # 20 MB

# Block-level tags that make up an imported article's text.
_WEBPAGE_TEXT_TAGS = ("h1", "h2", "h3", "h4", "p")

# Tags that hold the article's body.  A <header> inside one of these is
# the article's own masthead (headline, standfirst) and is kept; a
# <header> outside is the site's menu bar.
_WEBPAGE_CONTENT_TAGS = ("article", "main")

# Page furniture: never article text, wherever it sits.
_WEBPAGE_CHROME_TAGS = ("nav", "aside", "dialog", "form", "menu", "noscript")

# ARIA roles that mark page furniture.
_WEBPAGE_CHROME_ROLES = (
    "navigation",
    "complementary",
    "contentinfo",
    "search",
    "dialog",
    "banner",
    "menu",
    "menubar",
)

# A block this long or shorter that is almost entirely link text is a
# menu item, related-story card, or "download our app" button rather
# than a sentence; longer fully-linked blocks are left alone because
# some sites wrap whole paragraphs in an anchor.
_WEBPAGE_LINK_BLOCK_MAX = 200
_WEBPAGE_LINK_BLOCK_RATIO = 0.8

# Text of an HTML element keeps the source's line breaks and indentation
# ("<p>\n    Lorem\n  </p>"), which would add blank lines and leading
# spaces to every imported paragraph, so runs of whitespace collapse to
# a single space.
_WS_RUN_RE = re.compile(r"\s+")


@dataclass
class BookDataFromUrl:
    "Data class"
    title: str = None
    source_uri: str = None
    text: str = None


def _block_text(element):
    "Whitespace-normalized text of one block element."
    return _WS_RUN_RE.sub(" ", element.text).strip()


def _is_page_furniture(element):
    """
    True if the block sits in the page's furniture -- menus, sidebars,
    site header/footer, forms, dialogs, hidden nodes -- and so isn't
    article text.
    """
    ancestors = list(element.parents)
    in_content = any(
        p.name in _WEBPAGE_CONTENT_TAGS
        or (p.get("role") or "").lower() == "main"
        or p.get("itemprop") == "articleBody"
        for p in ancestors
    )
    for parent in ancestors:
        if parent.name in _WEBPAGE_CHROME_TAGS:
            return True
        # Footers are author bios, share buttons and tag lists even when
        # they're inside the article; headers are only furniture when
        # they belong to the page rather than to the article.
        if parent.name == "footer":
            return True
        if parent.name == "header" and not in_content:
            return True
        if (parent.get("role") or "").lower() in _WEBPAGE_CHROME_ROLES:
            return True
        if (parent.get("aria-hidden") or "").lower() == "true":
            return True
        if parent.has_attr("hidden"):
            return True
    return False


def _is_link_block(element, text):
    "True for short blocks that are nothing but link text (nav/related/ad)."
    if len(text) > _WEBPAGE_LINK_BLOCK_MAX:
        return False
    link_chars = sum(len(_block_text(a)) for a in element.find_all("a"))
    # Related-story and product cards are often <a><div><h3>..</h3></div>
    # </a>, i.e. the anchor wraps the block instead of sitting inside it.
    for parent in element.parents:
        if parent.name == "a":
            link_chars = max(link_chars, len(_block_text(parent)))
            break
        if parent.name in ("p", "article", "main", "body"):
            break
    return link_chars >= _WEBPAGE_LINK_BLOCK_RATIO * len(text)


def webpage_block_text(soup):
    """
    Article text of a parsed page, one entry per block, in document order.

    Each block's text is whitespace-normalized (so a formatted source
    page doesn't leave blank lines or indentation inside a paragraph),
    blocks that are empty after that are dropped, a matched tag nested
    inside another matched tag -- malformed markup such as a <h3> inside
    a <p> -- is skipped because the outer block already holds its text,
    and page furniture (menus, site header/footer, sidebars, related
    story cards) is skipped so the imported book isn't padded with
    navigation text.

    If filtering leaves almost nothing -- a page that wraps everything
    in a <form> or an unusual layout -- the unfiltered blocks are
    returned, so an odd page loses no text.
    """
    blocks = []
    for element in soup.find_all(_WEBPAGE_TEXT_TAGS):
        if element.find_parent(_WEBPAGE_TEXT_TAGS):
            continue
        text = _block_text(element)
        if text != "":
            blocks.append((element, text))

    kept = [
        text
        for element, text in blocks
        if not _is_page_furniture(element) and not _is_link_block(element, text)
    ]

    # Guard: filtering must not gut the page.  If most of the text was
    # dropped the markup is unusual (e.g. everything inside a <form>),
    # so trust nothing and return the raw blocks.
    total = sum(len(t) for _e, t in blocks)
    if total > 0 and sum(len(t) for t in kept) < 0.5 * total:
        return [t for _e, t in blocks]

    return kept


def youtube_video_id(url):
    """
    Extract the YouTube video id from a URL, or return None.

    Handles watch, youtu.be, embed, and shorts URLs.
    """
    if not url:
        return None
    patterns = [
        r"youtube\.com/watch\?[^#\s]*v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"youtube\.com/embed/([A-Za-z0-9_-]{11})",
        r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
        r"youtube\.com/live/([A-Za-z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


def bilibili_video_id(url):
    """
    Extract the Bilibili video id from a URL.

    Returns a tuple (bvid, aid): exactly one of the two is a non-None
    string.  Bilibili uses "BV" ids for modern videos and "av" ids for
    legacy uploads.  bilibili.com/video/BV... and
    bilibili.com/video/av... URLs are supported.
    """
    if not url:
        return (None, None)
    m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", url)
    if m:
        return (m.group(1), None)
    m = re.search(r"bilibili\.com/video/av(\d+)", url)
    if m:
        return (None, m.group(1))
    return (None, None)


def bilibili_page(url):
    """
    Extract the page (episode) number from a Bilibili video URL.

    Multi-part Bilibili videos use a ``?p=N`` query parameter to select an
    episode (each ``p`` is one lesson in the collection).  Returns the
    integer page number, or 1 if the parameter is absent or not a valid
    positive integer.
    """
    if not url:
        return 1
    m = re.search(r"[?&]p=(\d+)", url)
    if m:
        try:
            p = int(m.group(1))
            if p >= 1:
                return p
        except ValueError:
            pass
    return 1


def bilibili_embed_url(url):
    """
    Build the Bilibili iframe player embed URL for a video URL, or None.

    The player accepts either a bvid or an aid parameter, so both
    modern BV and legacy av videos are supported.  The ``page`` reflects
    the selected episode (``?p=N``) so the right lesson is loaded.
    """
    bvid, aid = bilibili_video_id(url)
    page = bilibili_page(url)
    if bvid:
        return (
            "https://player.bilibili.com/player.html"
            f"?bvid={bvid}&page={page}&high_quality=1&danmaku=0"
        )
    if aid:
        return (
            "https://player.bilibili.com/player.html"
            f"?aid={aid}&page={page}&high_quality=1&danmaku=0"
        )
    return None


def parse_subtitle_file(filename, filestream):
    """
    Parse an srt/vtt subtitle file.

    Returns (text, cues_json), where text is the subtitle texts joined
    by newlines, and cues_json is a JSON string of
    [{"start": secs, "end": secs, "text": str}, ...].
    """
    _, ext = os.path.splitext(filename)
    ext = (ext or "").lower()

    fte = FileTextExtraction()
    content = fte._get_text_stream_content(filestream, "utf-8-sig")

    return parse_subtitle_content(content, ext=ext)


def parse_subtitle_content(content, ext=".srt"):
    """
    Parse srt/vtt subtitle content (a string).

    Returns (text, cues_json), where text is the subtitle texts joined
    by newlines, and cues_json is a JSON string of cue dicts.
    """
    cues = _parse_cues(content, ext)
    text = "\n".join(c["text"] for c in cues)
    return text, json.dumps(cues, ensure_ascii=False)


def _parse_cues(content, ext):
    "Parse srt/vtt/lrc content into a list of cue dicts."
    if ext == ".vtt":
        return _parse_vtt_cues(content)
    if ext == ".lrc":
        return _parse_lrc_cues(content)
    return _parse_srt_cues(content)


def _parse_srt_cues(content):
    "Parse SRT content into a list of cue dicts."
    parser = SrtParser(StringIO(content))
    parser.parse()
    return [
        {"start": s.start / 1000.0, "end": s.end / 1000.0, "text": s.text}
        for s in parser.subtitles
    ]


def _timecode_to_secs(tc):
    """
    Convert an SRT/VTT timestamp (HH:MM:SS.mmm or HH:MM:SS,mmm) to seconds.
    """
    tc = tc.strip().replace(",", ".")
    parts = tc.split(":")
    if len(parts) == 2:
        parts = ["0"] + parts
    if len(parts) != 3:
        raise BookImportException(f"Invalid timestamp {tc!r}")
    try:
        hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
    except ValueError as e:
        raise BookImportException(f"Invalid timestamp {tc!r}") from e
    return hours * 3600 + minutes * 60 + seconds


def _parse_vtt_cues(content):
    """
    Parse WebVTT content into a list of cue dicts.

    This is a small hand-rolled parser because the subtitle_parser
    WebVttParser chokes on real-world (YouTube) VTT exports:
      - cue timing lines carry trailing settings, e.g.
        "00:00:04.200 --> 00:00:07.000 align:start position:0%",
      - metadata lines like "X-TIMESTAMP-MAP=..." appear between the
        WEBVTT header and the first cue,
      - cue identifiers are not always numeric.

    YouTube's own VTT (downloaded or auto-generated) also carries inline
    markup -- "<c>word</c>", "<00:00:01.000>" -- and HTML entities, and
    its rolling auto-captions repeat the same line across consecutive
    cues.  Both are cleaned up here so the book text is plain words.
    """
    lines = content.split("\n")
    cues = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if "-->" not in line:
            # Skip header / metadata / NOTE / STYLE lines until a cue.
            i += 1
            continue
        m = re.search(r"(\S+)\s+-->\s+(\S+)", line)
        if not m:
            i += 1
            continue
        start = _timecode_to_secs(m.group(1))
        end = _timecode_to_secs(m.group(2))
        i += 1
        text_lines = []
        while i < n:
            cur = lines[i].strip()
            if cur == "" or "-->" in cur:
                break
            text_lines.append(cur)
            i += 1
        text = _clean_vtt_text("\n".join(text_lines))
        # Rolling auto-captions repeat the previous line; keeping the
        # repeats would show every sentence two or three times.
        if text and not (cues and cues[-1]["text"] == text):
            cues.append({"start": start, "end": end, "text": text})
        while i < n and lines[i].strip() == "":
            i += 1
    if not cues and content.strip():
        # Non-blank content that never produced a cue timing line (e.g.
        # a plain text file renamed to .vtt) is not a valid VTT file.
        raise BookImportException("No VTT subtitle cues found in content")
    return cues


_VTT_INLINE_MARKUP_RE = re.compile(r"<[^>]*>")


def _clean_vtt_text(raw):
    """
    Strip WebVTT inline markup and decode entities.

    Only tags of the form "<...>" are removed, which is what VTT uses
    (<c>, </c>, <v Name>, <00:00:01.000>).  Text is otherwise left alone:
    a cue that spans two lines stays two lines.
    """
    text = _VTT_INLINE_MARKUP_RE.sub("", raw or "")
    text = html.unescape(text)
    return "\n".join(ln.strip() for ln in text.split("\n") if ln.strip())


# LRC (lyrics) timestamp, e.g. [01:23], [01:23.45], or [01:23.456]
# (a colon instead of a dot before the fraction is also accepted).
_LRC_TIME_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET_RE = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.IGNORECASE)
_LRC_WORD_TIME_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")


def _parse_lrc_cues(content):
    """
    Parse LRC lyrics ("[mm:ss.xx]text" lines) into a list of cue dicts.

    LRC has no end times, so each cue runs until the next line starts
    (the last cue gets a fixed 5s tail).  Handled: multiple timestamps
    on one line ("[00:01][00:30]chorus"), the [offset:ms] metadata tag
    (positive shifts lyrics earlier, so it is subtracted), and
    word-level karaoke timestamps ("<mm:ss.xx>" stripped).  Metadata
    lines ([ti:], [ar:], ...) and lines without text are skipped.
    """
    offset = 0.0
    om = _LRC_OFFSET_RE.search(content)
    if om:
        try:
            offset = int(om.group(1)) / 1000.0
        except ValueError:
            offset = 0.0

    timed = []  # (start, text or None) -- None for empty "instrumental gap" lines
    for line in content.splitlines():
        stamps = list(_LRC_TIME_RE.finditer(line))
        if not stamps:
            continue
        # Remove the timestamp markers by position (a repeated marker
        # value must not remove the wrong occurrence), then strip any
        # word-level karaoke timestamps.
        parts = []
        pos = 0
        for stamp in stamps:
            parts.append(line[pos : stamp.start()])
            pos = stamp.end()
        parts.append(line[pos:])
        text = _LRC_WORD_TIME_RE.sub("", "".join(parts)).strip()
        for stamp in stamps:
            frac = stamp.group(3)
            start = (
                int(stamp.group(1)) * 60
                + int(stamp.group(2))
                + (float(f"0.{frac}") if frac else 0.0)
                - offset
            )
            timed.append((max(0.0, start), text or None))

    # All timestamps bound the preceding cue's end (an empty-timestamp
    # line means nothing is shown there), but only lines with text
    # become cues.
    timed.sort(key=lambda p: p[0])
    cues = []
    for i, (start, text) in enumerate(timed):
        if text is None:
            continue
        next_start = timed[i + 1][0] if i + 1 < len(timed) else start + 5.0
        cues.append({"start": start, "end": max(next_start, start + 0.5), "text": text})
    return cues


def parse_subtitle_content_any(name, content, ext=None):
    """
    Parse srt/vtt/txt subtitle content.

    For srt/vtt this behaves exactly like parse_subtitle_content.  For
    txt it is lenient: if the text contains SRT-style timestamps it is
    parsed as SRT; otherwise it is treated as a plain transcript text
    (returned with empty cue timing, "[]").
    """
    if ext is None:
        _, ext = os.path.splitext(name)
        ext = (ext or "").lower()
    if ext == ".vtt":
        return parse_subtitle_content(content, ".vtt")
    if ext == ".lrc":
        return parse_subtitle_content(content, ".lrc")
    if ext == ".txt":
        return _parse_txt_subtitle(content)
    return parse_subtitle_content(content, ".srt")


def _parse_txt_subtitle(content):
    """
    Parse a .txt subtitle/-ish file.

    Returns (text, cues_json).  If the text contains SRT-style cues
    ("-->"), parse and return them; otherwise return the whole text as
    a plain transcript with no cue timing ("[]").
    """
    if "-->" in content:
        return parse_subtitle_content(content, ".srt")
    return content.strip(), "[]"


def _url_extension(url, default):
    """
    Guess a file extension from a URL path (e.g. ".mp4", ".srt"), or
    return default when the path has no recognised extension.
    """
    known = {
        ".srt",
        ".vtt",
        ".txt",
        ".lrc",
        ".mp3",
        ".m4a",
        ".m4b",
        ".mp4",
        ".webm",
        ".mov",
        ".ogv",
        ".ogg",
        ".flac",
        ".wav",
        ".aac",
        ".opus",
    }
    try:
        path = urllib.parse.urlparse(url).path or ""
    except ValueError:
        path = ""
    _, ext = os.path.splitext(path)
    ext = (ext or "").lower()
    return ext if ext in known else default


def parse_subtitle_from_url(url):
    """
    Download an online subtitle (srt/vtt/txt) and parse it.

    Returns (text, cues_json) — the subtitle is always downloaded to
    local, per the import spec.
    """
    ext = _url_extension(url, ".srt")
    try:
        resp = requests.get(url, timeout=30, allow_redirects=True)
        resp.raise_for_status()
        raw = resp.content
    except requests.exceptions.RequestException as e:
        raise BookImportException(
            f"Could not download subtitle {url} (error: {str(e)})"
        ) from e
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("latin-1", errors="replace")
    return parse_subtitle_content_any(url, content, ext=ext)


def _url_content_length(url):
    """
    Return the Content-Length of a URL in bytes, or None if unknown.

    Used to decide (before a full download) whether an online video /
    audio URL is small enough to store locally.
    """
    try:
        resp = requests.head(url, timeout=15, allow_redirects=True)
        length = resp.headers.get("Content-Length")
        if length and length.isdigit():
            return int(length)
    except requests.exceptions.RequestException:
        return None
    return None


def download_url_to_file(url, dest_dir, max_bytes=None):
    """
    Download url into dest_dir with a unique datetime-uuid filename.

    Returns the local filename.  Raises BookImportException if the
    download exceeds max_bytes (when given) or fails.
    """
    ext = _url_extension(url, ".bin")
    filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex}{ext}"
    fp = os.path.join(dest_dir, filename)
    try:
        with requests.get(url, timeout=60, stream=True, allow_redirects=True) as resp:
            resp.raise_for_status()
            total = 0
            with open(fp, "wb") as f:
                for chunk in resp.iter_content(65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise BookImportException(
                            "Remote media is larger than "
                            f"{max_bytes // (1024 * 1024)}MB; left remote."
                        )
                    f.write(chunk)
    except BookImportException:
        with contextlib.suppress(OSError):
            os.remove(fp)
        raise
    except requests.exceptions.RequestException as e:
        with contextlib.suppress(OSError):
            os.remove(fp)
        raise BookImportException(f"Could not download {url} (error: {str(e)})") from e
    # A downloaded mp4-family file can have its moov atom at the end
    # (the player then had to fetch the whole file before it could show
    # a duration); make it streaming-friendly.  Best-effort.
    faststart_quietly(fp, current_app.logger)
    return filename


def _format_srt_timestamp(secs):
    "Format seconds as HH:MM:SS,mmm for SRT output."
    total_ms = max(0, int(round(float(secs or 0) * 1000)))
    hours = total_ms // 3600000
    minutes = (total_ms % 3600000) // 60000
    seconds = (total_ms % 60000) // 1000
    millis = total_ms % 1000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def cues_to_srt_text(cues):
    """
    Convert a list of cues ({start, end, text}) to SRT-formatted text
    with timestamps, so it can be edited directly.
    """
    lines = []
    for i, c in enumerate(cues, start=1):
        lines.append(str(i))
        lines.append(
            f"{_format_srt_timestamp(c.get('start', 0))} --> "
            f"{_format_srt_timestamp(c.get('end', 0))}"
        )
        lines.append(c.get("text") or "")
        lines.append("")
    return "\n".join(lines).rstrip()


def media_audio_url(book):
    """
    Stream URL for a media book's audio, for embedding a player outside
    the reading page (edit forms).  Same rules as the reading player:
    locally-stored files stream from /useraudio/stream versioned by the
    file's mtime; a "video" book whose media was not downloaded plays
    from its remote media_url.  Returns None when nothing is playable.
    """
    btype = book.book_type or ""
    if btype == "video":
        if not book.audio_filename:
            return book.media_url
    elif not (book.audio_filename and btype in ("mp3", "netease", "")):
        return None
    fname = os.path.join(current_app.env_config.useraudiopath, book.audio_filename)
    try:
        version = int(os.stat(fname).st_mtime)
    except OSError:
        version = 0
    return f"/useraudio/stream/{book.id}?v={version}"


class FileTextExtraction:
    "Utility to extract text from various file formats."

    def get_file_content(self, filename, filestream):
        """
        Get the content of the file.
        """
        _, ext = os.path.splitext(filename)
        ext = (ext or "").lower()

        messages = {
            ".pdf": """
            Note: pdf imports can be inaccurate, due to how PDFs are encoded.
            Please be aware of this while reading.
            """
        }
        msg = messages.get(ext)
        # Imports also run on the background task, where there is no
        # request (and so no flash/session); the note is a nicety, not
        # worth failing the import over.
        if msg is not None and has_request_context():
            flash(msg, "notice")

        handlers = {
            ".txt": self._get_textfile_content,
            ".epub": self._get_epub_content,
            ".mobi": self._get_kindle_content,
            ".azw": self._get_kindle_content,
            ".azw3": self._get_kindle_content,
            ".prc": self._get_kindle_content,
            ".pdf": self._get_pdf_content,
            ".srt": self._get_srt_content,
            ".vtt": self._get_vtt_content,
        }
        handler = handlers.get(ext)
        if handler is None:
            raise ValueError(f'Unknown file extension "{ext}"')
        content = handler(filename, filestream).strip()
        if content == "":
            raise BookImportException(f"{filename} is empty.")
        return content

    def _get_text_stream_content(self, fstream, encoding="utf-8"):
        "Gets content from simple text stream."

        usestream = fstream
        # May have to convert the fstream to a a BytesIO stream.
        # GitHub CI caught this, and per ChatGPT: In Python 3.10,
        # SpooledTemporaryFile no longer automatically gains all
        # file-like methods when rolled over to a regular temporary
        # file. Specifically, it seems that the object lacks the
        # readable method required by TextIOWrapper to validate the
        # stream ...
        #
        # I haven't looked into this deeply, but when running Python
        # 3.10.16 on my mac, "inv accept -k bad_text_files" failed on
        # line "with TextIOWrapper(fstream, encoding=encoding) as
        # decoded:" with "AttributeError: 'SpooledTemporaryFile'
        # object has no attribute 'readable'. Did you mean:
        # 'readline'?"..  Converting usestream to BytesIO fixed it.
        if not hasattr(fstream, "readable"):
            usestream = BytesIO(fstream.read())  # Wrap in BytesIO if needed
        with TextIOWrapper(usestream, encoding=encoding) as decoded:
            return decoded.read()

    def _get_textfile_content(self, filename, filestream):
        "Get content as a single string."
        try:
            return self._get_text_stream_content(filestream)
        except UnicodeDecodeError as e:
            f = filename
            msg = f"{f} is not utf-8 encoding, please convert it to utf-8 first (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

    def _get_epub_content(self, filename, filestream):
        """
        Get the content of the epub as a single string.
        """
        content = ""
        try:
            if hasattr(filestream, "seekable"):
                epub = Epub(stream=filestream)
                content = epub.get_text()
            else:
                # We get a SpooledTemporaryFile from the form but this doesn't
                # implement all file-like methods until python 3.11. So we need
                # to rewrite it into a TemporaryFile
                with TemporaryFile() as tf:
                    filestream.seek(0)
                    tf.write(filestream.read())
                    epub = Epub(stream=tf)
                    content = epub.get_text()
        except EpubError as e:
            msg = f"Could not parse {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e
        return content

    def _get_kindle_content(self, filename, filestream):
        """
        Get the content of a MOBI / AZW / AZW3 file as a single string.

        Kindle formats are converted to EPUB in memory first (the parser
        imports BookImportException from this module, so the import is
        local to avoid a cycle).
        """
        from lute.book.kindle_parser import kindle_to_epub

        epub_bytes = kindle_to_epub(filestream.read())
        return self._get_epub_content(filename, BytesIO(epub_bytes))

    def _get_pdf_content(self, filename, filestream):
        "Get content as a single string from a PDF file using PyPDF2."
        content = ""
        try:
            pdf_reader = PdfReader(filestream)
            for page in pdf_reader.pages:
                content += page.extract_text()
            return content
        except Exception as e:
            msg = f"Could not parse {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

    def _get_srt_content(self, filename, filestream):
        """
        Get the content of the srt as a single string.
        """
        try:
            srt_content = self._get_text_stream_content(filestream, "utf-8-sig")
            content, _ = parse_subtitle_content(srt_content, ext=".srt")
            return content
        except Exception as e:
            msg = f"Could not parse {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

    def _get_vtt_content(self, filename, filestream):
        """
        Get the content of the vtt as a single string.
        """
        try:
            vtt_content = self._get_text_stream_content(filestream, "utf-8-sig")
            content, _ = parse_subtitle_content(vtt_content, ext=".vtt")
            return content
        except Exception as e:
            msg = f"Could not parse {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e


class Service:
    "Service."

    def _unique_fname(self, filename):
        """
        Return secure name pre-pended with datetime string.
        """
        current_datetime = datetime.now()
        formatted_datetime = current_datetime.strftime("%Y%m%d_%H%M%S")
        _, ext = os.path.splitext(filename)
        ext = (ext or "").lower()
        newfilename = uuid.uuid4().hex
        return f"{formatted_datetime}_{newfilename}{ext}"

    def extract_manga(self, filename, filestream):
        """
        Extract a Mokuro manga archive (zip/cbz) into static/manga/{uuid}/.

        Returns (manga_path, mokuro_dict), where manga_path is the
        relative directory under the static folder (e.g.
        "manga/<uuid>"), and mokuro_dict is the parsed .mokuro JSON.

        Raises BookImportException on invalid archives.
        """
        _, ext = os.path.splitext(filename)
        ext = (ext or "").lower()
        if ext not in (".zip", ".cbz"):
            raise BookImportException(
                f"Unsupported manga file extension '{ext}'; use .zip or .cbz."
            )

        manga_root = os.path.join(current_app.static_folder, "manga")
        manga_uuid = uuid.uuid4().hex
        target_dir = os.path.join(manga_root, manga_uuid)
        os.makedirs(target_dir, exist_ok=True)

        mokuro_name = None
        try:
            with zipfile.ZipFile(BytesIO(filestream.read())) as zf:
                names = zf.namelist()
                mokuro_candidates = [n for n in names if n.lower().endswith(".mokuro")]
                if not mokuro_candidates:
                    raise BookImportException(
                        "Archive contains no .mokuro file; "
                        "ensure it is a Mokuro manga archive."
                    )
                mokuro_name = mokuro_candidates[0]
                # Extract members safely: reject names that would escape
                # the target directory (zip-slip protection).
                for member in names:
                    target = os.path.join(target_dir, member)
                    if not os.path.realpath(target).startswith(
                        os.path.realpath(target_dir) + os.sep
                    ):
                        shutil.rmtree(target_dir, ignore_errors=True)
                        raise BookImportException(
                            f"Archive member '{member}' would escape the "
                            "extraction directory; aborting import."
                        )
                zf.extractall(target_dir)
        except zipfile.BadZipFile as e:
            shutil.rmtree(target_dir, ignore_errors=True)
            msg = f"Could not unzip {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

        # Parse the .mokuro JSON and store it on the book.
        mokuro_path = os.path.join(target_dir, mokuro_name)
        try:
            with open(mokuro_path, "r", encoding="utf-8") as mf:
                mokuro = json.load(mf)
        except (ValueError, OSError) as e:
            shutil.rmtree(target_dir, ignore_errors=True)
            msg = f"Could not parse mokuro file {mokuro_name} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

        # Fix up img_path entries so they point to actual extracted files.
        # Mokuro archives may have the .mokuro JSON at the zip root but
        # images inside a volume/ subdirectory (e.g. volume "Foo" with
        # img_path "001.jpg" means the file is "Foo/001.jpg").  We also
        # support the case where the img_path already contains the right
        # relative path, or where the files live directly next to the
        # .mokuro file.
        mokuro_dir = os.path.dirname(mokuro_path) or target_dir

        def _find_rel_image(rel_candidate):
            "Return True if rel_candidate resolves to an existing file under target_dir."
            abs_path = os.path.normpath(os.path.join(target_dir, rel_candidate))
            if not os.path.realpath(abs_path).startswith(
                os.path.realpath(target_dir) + os.sep
            ):
                return False
            return os.path.isfile(abs_path)

        # Build a lookup: basename -> list of (rel_path_from_target_dir)
        # for every regular file extracted under target_dir.
        #
        # A parallel index keyed by the extension-less stem lets us still
        # find an image whose format changed after the .mokuro file was
        # written -- e.g. a jpg -> webp conversion renames the files but
        # leaves img_path as "001.jpg" (issue: manga book with blank page).
        basename_index = {}
        stem_index = {}
        for root, _dirs, files in os.walk(target_dir):
            for f in files:
                abs_f = os.path.join(root, f)
                try:
                    rel_f = os.path.relpath(abs_f, target_dir).replace("\\", "/")
                except ValueError:
                    continue
                base = os.path.basename(f).lower()
                basename_index.setdefault(base, []).append(rel_f)
                stem_index.setdefault(os.path.splitext(base)[0], []).append(rel_f)

        volume = (mokuro.get("volume") or "").strip().replace("\\", "/")

        for page_index, page in enumerate(mokuro.get("pages") or []):
            raw = (page.get("img_path") or "").replace("\\", "/")
            if not raw:
                # No img_path: this .mokuro carries only the OCR data
                # (the official CLI adds img_path when it assembles the
                # volume file), so pair the page with its image by
                # position -- mokuro's own rule -- and write it down, so
                # the reading screen has a concrete path to request.
                ordinal = image_path_for_page(target_dir, page_index, volume)
                if ordinal is not None:
                    page["img_path"] = ordinal
                continue

            candidates = []
            # 1) As written, relative to the extracted root.
            candidates.append(raw)
            # 2) Relative to the .mokuro file's directory.
            mokuro_rel = os.path.relpath(
                os.path.normpath(os.path.join(mokuro_dir, raw)), target_dir
            ).replace("\\", "/")
            candidates.append(mokuro_rel)
            # 3) Under the volume/ subdirectory (mokuro default layout).
            if volume:
                candidates.append(f"{volume.rstrip('/')}/{raw.lstrip('/')}")
                # Volume directory next to the .mokuro file.
                vol_abs = os.path.normpath(os.path.join(mokuro_dir, volume, raw))
                try:
                    candidates.append(
                        os.path.relpath(vol_abs, target_dir).replace("\\", "/")
                    )
                except ValueError:
                    pass
            # 4) Just the basename in any subdirectory (fallback scan).
            #    When nothing carries that exact name, retry ignoring the
            #    extension so images converted to another format still
            #    resolve (img_path "001.jpg" -> extracted "001.webp").
            base = os.path.basename(raw)
            matches = basename_index.get(base.lower()) or []
            if not matches:
                matches = stem_index.get(os.path.splitext(base)[0].lower()) or []
            # Prefer matches whose path contains the volume name if any.
            if volume:
                sorted_matches = sorted(
                    matches,
                    key=lambda p: (0 if volume.lower() in p.lower() else 1, len(p)),
                )
            else:
                sorted_matches = sorted(matches, key=len)
            candidates.extend(sorted_matches)

            resolved = None
            seen = set()
            for cand in candidates:
                cand = cand.replace("\\", "/").lstrip("./")
                if cand in seen:
                    continue
                seen.add(cand)
                if _find_rel_image(cand):
                    resolved = cand
                    break

            if resolved is not None:
                page["img_path"] = resolved

        return f"manga/{manga_uuid}", mokuro

    def replace_manga(self, dbbook, filename, filestream, session):
        """
        Re-import a manga archive over an existing manga book.

        The book keeps its id, language and reading history; its images,
        mokuro data and page rows are replaced with the new archive's.

        Manga pages carry no text (they are empty placeholders, one per
        mokuro page), so the pages are rebuilt to the new archive's page
        count.  Dropping them cascades to the page bookmarks and
        sentences, and detaches the wordsread rows (WrTxID is
        "SET NULL"), so terms already marked as read stay known.

        The previous static/manga/<uuid> directory is deliberately left
        in place: a book row is the only reference to it, so restoring
        an older .db.gz backup still finds its images.

        Raises BookImportException on invalid archives.
        """
        manga_path, mokuro = self.extract_manga(filename, filestream)
        pages = mokuro.get("pages") or []

        dbbook.manga_path = manga_path
        dbbook.manga_data = json.dumps(mokuro, ensure_ascii=False)
        dbbook.source_uri = filename

        dbbook.texts = []
        session.flush()
        # The pages are added explicitly: the book is already persistent
        # here, so simply appending to its collection would not cascade a
        # save to the transient page objects (SQLAlchemy 2.0).
        new_pages = [DBText(dbbook, "", index + 1) for index in range(len(pages))]
        session.add_all(new_pages)
        session.commit()
        # The replaced archive may have been imported as text elsewhere;
        # a stale analysis would describe pages that no longer exist.
        self._drop_grammar_cache(dbbook.id)
        return dbbook

    def extract_pdf(self, filename, filestream):
        """
        Save an uploaded PDF into static/pdf/{uuid}/file.pdf.

        Returns (pdf_path, page_count), where pdf_path is the relative
        path under the static folder (e.g. "pdf/<uuid>/file.pdf") and
        page_count is the number of pages in the PDF.

        Raises BookImportException on invalid files.
        """
        _, ext = os.path.splitext(filename)
        ext = (ext or "").lower()
        if ext != ".pdf":
            raise BookImportException(
                f"Unsupported pdf file extension '{ext}'; use .pdf."
            )

        pdf_root = os.path.join(current_app.static_folder, "pdf")
        pdf_uuid = uuid.uuid4().hex
        target_dir = os.path.join(pdf_root, pdf_uuid)
        os.makedirs(target_dir, exist_ok=True)
        target_file = os.path.join(target_dir, "file.pdf")

        try:
            with open(target_file, "wb") as fcopy:
                fcopy.write(filestream.read())
            reader = PdfReader(target_file)
            page_count = len(reader.pages)
            if page_count == 0:
                raise ValueError("PDF has no pages")
        except Exception as e:
            shutil.rmtree(target_dir, ignore_errors=True)
            msg = f"Could not read PDF {filename} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

        return f"pdf/{pdf_uuid}/file.pdf", page_count

    def set_pdf_page_word_counts(self, dbbook, force=False):
        """
        Set word counts on a pdf book's empty page texts.

        Pdf books store one empty text per PDF page (the reading screen
        renders the original PDF and overlays word hotspots), so page
        word counts cannot be derived from the page text the way they
        are for normal books.  Extract each page's text with pypdf and
        count the language's parsed word tokens.

        Only texts without a count yet are filled in unless `force` is
        set (used by the one-time data cleanup backfill).  Pages whose
        text can't be extracted get 0.  No-op for non-pdf books or when
        the stored pdf file is missing.
        """
        if (dbbook.book_type or "") != "pdf":
            return
        pdf_rel = (dbbook.pdf_path or "").strip("/")
        if not pdf_rel:
            return
        if dbbook.language is None or not dbbook.language.is_supported:
            return
        if not force and all(t.word_count is not None for t in dbbook.texts):
            return
        pdf_abs = os.path.join(current_app.static_folder, pdf_rel)
        if not os.path.isfile(pdf_abs):
            return

        reader = PdfReader(pdf_abs)
        lang = dbbook.language
        for idx, text in enumerate(dbbook.texts):
            if not force and text.word_count is not None:
                continue
            if idx >= len(reader.pages):
                break
            count = 0
            try:
                page_text = reader.pages[idx].extract_text() or ""
                toks = lang.get_parsed_tokens(page_text)
                count = sum(1 for tk in toks if tk.is_word)
            except Exception:  # pylint: disable=broad-exception-caught
                count = 0
            text.word_count = count

    def youtube_title(self, url):
        """
        Best-effort title lookup for a YouTube video.

        Uses the YouTube oEmbed endpoint (no API key required), and
        falls back to a title based on the video id.
        """
        vid = youtube_video_id(url)
        fallback = f"YouTube video ({vid})" if vid else "YouTube video"
        if vid is None:
            return fallback
        try:
            oembed = f"https://www.youtube.com/oembed?url={url}&format=json"
            response = requests.get(oembed, timeout=10)
            response.raise_for_status()
            data = response.json()
            title = data.get("title", "").strip()
            if title:
                return title[:200]
        except (requests.exceptions.RequestException, ValueError):
            pass
        return fallback

    def bilibili_title(self, url):
        """
        Best-effort title lookup for a Bilibili video.

        Uses the Bilibili view API (no API key required, and far more
        reliable than oEmbed) to fetch the real title, and falls back to
        a title based on the video id if the API is unreachable.
        """
        bvid, aid = bilibili_video_id(url)
        fallback = "Bilibili video"
        video_id = bvid or (f"av{aid}" if aid else None)
        if bvid:
            fallback = f"Bilibili video ({bvid})"
        elif aid:
            fallback = f"Bilibili video (av{aid})"
        if video_id is None:
            return fallback
        try:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.bilibili.com",
            }
            if bvid:
                api = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
            else:
                api = f"https://api.bilibili.com/x/web-interface/view?aid={aid}"
            response = requests.get(
                api, timeout=10, headers=headers, proxies=bilibili_proxies()
            )
            response.raise_for_status()
            data = response.json()
            title = (data.get("data") or {}).get("title", "").strip()
            if title:
                return title[:200]
        except (requests.exceptions.RequestException, ValueError):
            pass
        return fallback

    def save_audio_file(self, audio_file_field_data):
        """
        Save the file to disk, return its filename.
        """
        filename = self._unique_fname(audio_file_field_data.filename)
        fp = os.path.join(current_app.env_config.useraudiopath, filename)
        audio_file_field_data.save(fp)
        # Uploaded/recorded mp4-family audio often has moov at the end
        # (browser MediaRecorder always does), which forces the player to
        # read the whole file before it knows the duration.  Best-effort
        # re-mux; the import never fails because of it.
        faststart_quietly(fp, current_app.logger)
        return filename

    def book_data_from_url(self, url):
        """
        Parse the url and load source data for a new Book.
        This returns a domain object, as the book is still unparsed.
        """
        s = None
        try:
            timeout = 20  # seconds
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            response = requests.get(url, timeout=timeout, headers=headers)
            response.raise_for_status()
            s = response.content
        except requests.exceptions.RequestException as e:
            msg = f"Could not parse {url} (error: {str(e)})"
            raise BookImportException(message=msg, cause=e) from e

        # Decode the HTML explicitly.  Handing raw bytes to BeautifulSoup
        # makes it guess the encoding via chardet, which sometimes
        # misdetects UTF-8 pages as e.g. MacRoman, turning ' into ‚Äô
        # and — into ‚Äî (issue seen with cnn.com pages).  Prefer the
        # charset declared in the Content-Type header, then UTF-8, and
        # only fall back to BeautifulSoup's own detection if both fail.
        # "iso-8859-1" is skipped because requests uses it as a default
        # when no charset is declared, which is often wrong.
        html = None
        header_enc = (response.encoding or "").strip().lower()
        candidates = [header_enc, "utf-8"]
        for enc in candidates:
            if not enc or enc == "iso-8859-1":
                continue
            try:
                html = s.decode(enc)
                break
            except (UnicodeDecodeError, LookupError):
                continue

        if html is not None:
            soup = BeautifulSoup(html, "html.parser")
        else:
            # Page is neither the declared charset nor UTF-8; let bs4
            # do its full (imperfect) detection as before.
            soup = BeautifulSoup(s, "html.parser")
        # Blocks in document order, whitespace-normalized so the
        # imported text reads as one line per paragraph.
        extracted_text = webpage_block_text(soup)

        title_node = soup.find("title")
        orig_title = (title_node.string if title_node else url) or url

        short_title = orig_title[:150]
        if len(orig_title) > 150:
            short_title += " ..."

        b = BookDataFromUrl()
        b.title = short_title
        b.source_uri = url
        # One line per paragraph, no blank line between them: the text
        # parsers split paragraphs on a single newline, so a blank line
        # would become an empty paragraph and show up as a gap in the
        # reading page.
        b.text = "\n".join(extracted_text)
        return b

    def import_book(self, book, session):  # pylint: disable=too-many-locals
        """
        Save the book as a dbbook, parsing and saving files as needed.
        Returns new book created.
        """

        def _raise_if_file_missing(p, fldname):
            if not os.path.exists(p):
                raise BookImportException(f"Missing file {p} given in {fldname}")

        def _raise_if_none(p, fldname):
            if p is None:
                raise BookImportException(f"Must set {fldname}")

        fte = FileTextExtraction()
        if book.text_source_path:
            _raise_if_file_missing(book.text_source_path, "text_source_path")
            tsp = book.text_source_path
            # The upload is staged under a generated name (bookimport_<uuid>),
            # so passing the path would name a file the user never chose in
            # "non_utf_8.txt is not utf-8 encoding" (and would pick the parser
            # from that name).  The form kept the original filename, and
            # _save_upload preserves its extension, so use it for both.
            display_name = book.text_stream_filename or tsp
            with open(tsp, mode="rb") as stream:
                book.text = fte.get_file_content(display_name, stream)

        if book.text_stream:
            _raise_if_none(book.text_stream_filename, "text_stream_filename")
            book.text = fte.get_file_content(
                book.text_stream_filename, book.text_stream
            )

        if book.audio_source_path:
            _raise_if_file_missing(book.audio_source_path, "audio_source_path")
            newname = self._unique_fname(book.audio_source_path)
            fp = os.path.join(current_app.env_config.useraudiopath, newname)
            shutil.copy(book.audio_source_path, fp)
            book.audio_filename = newname

        if book.audio_stream:
            _raise_if_none(book.audio_stream_filename, "audio_stream_filename")
            newname = self._unique_fname(book.audio_stream_filename)
            fp = os.path.join(current_app.env_config.useraudiopath, newname)
            with open(fp, mode="wb") as fcopy:  # Use "wb" to write in binary mode
                while chunk := book.audio_stream.read(
                    8192
                ):  # Read the stream in chunks (e.g., 8 KB)
                    fcopy.write(chunk)
            book.audio_filename = newname

        if book.manga_stream:
            _raise_if_none(book.manga_stream_filename, "manga_stream_filename")
            manga_path, mokuro = self.extract_manga(
                book.manga_stream_filename, book.manga_stream
            )
            book.manga_path = manga_path
            book.manga_data = json.dumps(mokuro, ensure_ascii=False)

        if book.pdf_stream:
            _raise_if_none(book.pdf_stream_filename, "pdf_stream_filename")
            pdf_path, page_count = self.extract_pdf(
                book.pdf_stream_filename, book.pdf_stream
            )
            book.pdf_path = pdf_path
            book.pdf_page_count = page_count

        repo = Repository(session)
        dbbook = repo.add(book)
        if book.book_type == "pdf":
            # Pdf page texts are empty by design; count each page's
            # words from the extracted PDF text so the book listing
            # word counts are correct.
            self.set_pdf_page_word_counts(dbbook)
        repo.commit()
        self._queue_grammar_precompute(dbbook)
        return dbbook

    def _queue_grammar_precompute(self, dbbook):
        """
        Warm the whole-book grammar cache for the reader's "This book" scope.

        The analysis takes seconds for a real book, so it must not run here:
        the background worker (lute/read/grammar_precompute.py) does it and
        the panel gets a fast answer next time.  Never fails the import -- a
        missing engine or a full queue only costs the reader the on-demand
        analysis they used to get anyway.
        """
        try:
            if dbbook.book_type in ("manga", "pdf"):
                return  # the panel hides the book scope for these types
            if not any((t.text or "").strip() for t in dbbook.texts):
                return
            # Imported here so importing this module does not drag the
            # grammar engines (and their optional heavy dependencies) into
            # every consumer of lute.book.service.
            from lute.multiuser.context import get_current_user
            from lute.read import grammar_precompute

            grammar_precompute.schedule(get_current_user(), dbbook.id)
        except Exception:  # noqa: BLE001 - precompute is never worth a failed import
            current_app.logger.warning(
                "grammar precompute not scheduled for book %s",
                getattr(dbbook, "id", "?"),
            )

    def _drop_grammar_cache(self, book_id):
        "Forget a book's whole-book grammar analysis (its content changed)."
        try:
            from lute.read import grammar_precompute

            grammar_precompute.invalidate(book_id)
        except Exception:  # noqa: BLE001
            current_app.logger.warning("grammar cache not dropped for book %s", book_id)
