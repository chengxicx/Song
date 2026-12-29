"""
Edge-TTS voice synthesis and Google auto-translation routes.

Provides:
  * GET /tts/<lang>/<path:text>  -- generate (and cache) an mp3 using edge-tts.
    An optional ?voice=<name> overrides the language's default voice.
  * GET /api/translate/<sl>/<tl>/<path:text>  -- translate text via Google's
    free translate API, cached in memory.
"""

import os
import re
import asyncio
import hashlib
import urllib.parse

import requests
from flask import Blueprint, current_app, send_file, jsonify, request

try:
    import edge_tts

    _EDGE_TTS_AVAILABLE = True
except ImportError:
    _EDGE_TTS_AVAILABLE = False

bp = Blueprint("tts", __name__)


# Voice mapping: language code -> edge-tts voice name.
VOICE_MAP = {
    "ja": "ja-JP-NanamiNeural",
    "en": "en-US-AvaNeural",
    "es": "es-ES-ElviraNeural",
    "fr": "fr-FR-DeniseNeural",
    "de": "de-DE-KatjaNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
    "hi": "hi-IN-MadhurNeural",
    "ru": "ru-RU-SvetlanaNeural",
    "ko": "ko-KR-SunHiNeural",
    "ar": "ar-EG-SalmaNeural",
    "it": "it-IT-ElsaNeural",
    "pt": "pt-BR-FranciscaNeural",
    "tr": "tr-TR-EmelNeural",
    "nl": "nl-NL-ColetteNeural",
    "pl": "pl-PL-AgnieszkaNeural",
    "cs": "cs-CZ-VlastaNeural",
    "th": "th-TH-PremwadeeNeural",
    "id": "id-ID-GadisNeural",
    "vi": "vi-VN-HoaiMyNeural",
    "el": "el-GR-AthinaNeural",
    "he": "he-IL-HilaNeural",
    "sv": "sv-SE-SofieNeural",
    "uk": "uk-UA-PolinaNeural",
    "no": "nb-NO-PernilleNeural",
    # "nb" as well as "no": LANG_NAME_TO_CODE maps "norwegian" to "nb-NO",
    # and voice_for_tag() falls back to the primary subtag ("nb"), which had
    # no entry -- Norwegian silently got the English voice.
    "nb": "nb-NO-PernilleNeural",
    "fi": "fi-FI-NooraNeural",
    "da": "da-DK-JeppeNeural",
    "ro": "ro-RO-AlinaNeural",
    "hu": "hu-HU-NoemiNeural",
    "ca": "ca-ES-JoanaNeural",
    "bg": "bg-BG-BorislavNeural",
    "hr": "hr-HR-GabrijelaNeural",
    # These were missing entirely, so the language fell back to
    # DEFAULT_VOICE (English) and edge-tts answered NoAudioReceived.
    "fa": "fa-IR-DilaraNeural",
    "ms": "ms-MY-YasminNeural",
    # LANG_NAME_TO_CODE maps "tagalog" to the ISO 639-1 code "tl", which is also
    # what the translate route needs -- so the fix belongs here, in the
    # TTS-only voice table, not in LANG_NAME_TO_CODE. edge-tts ships no "tl-*"
    # voice; the Filipino ones are named "fil-PH-*".
    "tl": "fil-PH-BlessicaNeural",
    "zh-CN": "zh-CN-XiaoxiaoNeural",
    "zh-TW": "zh-TW-HsiaoChenNeural",
    "zh-HK": "zh-HK-HiuMaanNeural",
    "yue": "zh-HK-HiuMaanNeural",
}
DEFAULT_VOICE = "en-US-AvaNeural"

# Mapping from the Lute Language "name" to a BCP-47 language tag used by the
# TTS and translate routes.  Used by read/routes.py to pass the source
# language tag to the reading template.
#
# Tags carry the regional/script variety of the TTS voice used for that
# language (e.g. "ja-JP" for the ja-JP voice, "zh-HK" for Cantonese).
# Cantonese is tagged zh-HK rather than yue because the voices it needs
# (edge-tts and browser SpeechSynthesis natural voices) are all keyed
# under the zh-HK locale; a "yue" tag misses them in voice matching.
# Consumers resolve the full tag, falling back to the primary language
# subtag as needed (see voice_for_tag and _translate_via_mymemory).
LANG_NAME_TO_CODE = {
    "japanese": "ja-JP",
    "english": "en-US",
    "spanish": "es-ES",
    "french": "fr-FR",
    "german": "de-DE",
    "chinese": "zh-CN",
    "classical chinese": "zh-CN",
    "simplified chinese": "zh-CN",
    "traditional chinese": "zh-TW",
    "mandarin": "zh-CN",
    "mandarin chinese": "zh-CN",
    "cantonese": "zh-HK",
    "cantonese chinese": "zh-HK",
    "italian": "it-IT",
    "portuguese": "pt-BR",
    "russian": "ru-RU",
    "korean": "ko-KR",
    "arabic": "ar-EG",
    "hindi": "hi-IN",
    "dutch": "nl-NL",
    "polish": "pl-PL",
    "turkish": "tr-TR",
    "vietnamese": "vi-VN",
    "thai": "th-TH",
    "indonesian": "id-ID",
    "czech": "cs-CZ",
    "greek": "el-GR",
    "hebrew": "he-IL",
    "swedish": "sv-SE",
    "ukrainian": "uk-UA",
    "latin": "la",
    "norwegian": "nb-NO",
    "finnish": "fi-FI",
    "danish": "da-DK",
    "romanian": "ro-RO",
    "hungarian": "hu-HU",
    "catalan": "ca-ES",
    "bulgarian": "bg-BG",
    "croatian": "hr-HR",
    "persian": "fa",
    "malay": "ms-MY",
    "tagalog": "tl",
}

DEFAULT_LANG_TAG = "en-US"


def get_lang_code(lang_name):
    """
    Get the BCP-47 language tag for a Lute language name.
    Falls back to 'en-US' if the language is unknown.
    """
    if not lang_name:
        return DEFAULT_LANG_TAG
    return LANG_NAME_TO_CODE.get(lang_name.lower(), DEFAULT_LANG_TAG)


def get_lang_code_for(language):
    """
    Get the BCP-47 language tag for a Lute Language entity.

    The language's custom tts_lang setting (set on the language edit
    screen) takes precedence; otherwise the tag is derived from the
    language name via LANG_NAME_TO_CODE.
    """
    custom = getattr(language, "tts_lang", None)
    if custom and custom.strip():
        return custom.strip()
    return get_lang_code(language.name if language is not None else None)


def primary_subtag(tag):
    """
    Return the primary language subtag of a BCP-47 tag, e.g.
    "pt-BR" -> "pt", "yue" -> "yue".
    """
    return (tag or "").split("-")[0].lower()


def voice_for_tag(tag):
    """
    Resolve a BCP-47 language tag to an edge-tts voice name.

    The exact tag is tried first (e.g. "zh-TW", "yue"), then the
    primary language subtag (e.g. "ja-JP" -> "ja"), falling back to
    DEFAULT_VOICE.
    """
    if not tag:
        return DEFAULT_VOICE
    voice = VOICE_MAP.get(tag)
    if voice is None:
        voice = VOICE_MAP.get(primary_subtag(tag))
    return voice or DEFAULT_VOICE


def voice_supported_for_tag(tag):
    """
    True when /tts/ has a real voice for this tag, not the en-US fallback.

    Uses the same lookup order as voice_for_tag: exact tag, then the
    primary subtag.  Pages use this to hide a play button for a language
    that edge-tts cannot voice (e.g. Latin).
    """
    if not tag:
        return False
    return tag in VOICE_MAP or primary_subtag(tag) in VOICE_MAP


# edge-tts voice names look like "ja-JP-NanamiNeural" / "en-US-AriaNeural" /
# "zh-HK-HiuMaanNeural": locale subtags followed by a personal name ending in
# "Neural". Anything else is rejected outright -- the voice is interpolated
# into a shell-out to the edge-tts CLI and a filesystem cache key, so free-form
# client input is not welcome.
_VOICE_NAME_RE = re.compile(r"^[A-Za-z]{2,4}-[A-Za-z0-9]{2,6}-[A-Za-z]+Neural$")
_RATE_RE = re.compile(r"^[+-]?(?:[0-9]|[1-9][0-9]|100)%$")
_PITCH_RE = re.compile(r"^[+-]?(?:[0-9]|[1-9][0-9]|100)Hz$")


def _requested_voice_is_acceptable(voice, lang):
    """
    Whether a client-supplied ?voice= may override the language's default.

    Two gates: the name must match the edge-tts naming pattern, and its
    locale's primary subtag must agree with the requested language (a
    "ja-JP-..." voice may not be requested for /tts/en/...). The second gate
    keeps the endpoint from working as an unrestricted synthesizer for
    arbitrary (voice, text) combinations while still allowing every
    same-language voice choice.
    """
    if not voice or not _VOICE_NAME_RE.match(voice):
        return False
    voice_primary = primary_subtag(voice)
    lang_primary = primary_subtag(lang)
    # "zh" covers zh-CN/zh-HK/... alike; anything else must match exactly.
    if voice_primary == "zh" or lang_primary == "zh":
        return voice_primary == lang_primary
    return voice_primary == lang_primary


# In-memory translation cache:  "{sl}_{tl}_{text}" -> translation string.
trans_cache = {}


@bp.route("/tts/<lang>/<path:text>", methods=["GET"])
def tts_speak(lang, text):
    """
    Generate speech for *text* using edge-tts, returning an mp3.

    An optional ``?voice=<name>`` query parameter overrides the language's
    default voice (e.g. ``/tts/ja-JP/...?voice=ja-JP-KeitaNeural``).  Only
    well-formed same-language edge-tts voice names are accepted
    (see `_requested_voice_is_acceptable`); anything else silently falls back
    to the default, so old clients and the web reader are unaffected.

    Optional ``?rate=+5%`` and ``?pitch=+8Hz`` query parameters pass through
    to edge-tts after strict validation; invalid values are ignored.  Both
    are part of the cache key so a different rate/pitch never serves stale
    audio.

    Audio files are cached on disk in DATAPATH/tts_cache, keyed by the
    MD5 of ``f"{lang}_{voice}_{text}"`` (plus rate/pitch when set) so repeated
    requests are served instantly.  The voice is part of the key: changing a
    language's TTS voice setting must produce new audio, not the old cached
    file.
    """
    voice = voice_for_tag(lang)
    requested = request.args.get("voice", "").strip()
    if _requested_voice_is_acceptable(requested, lang):
        voice = requested

    rate_q = request.args.get("rate", "").strip()
    pitch_q = request.args.get("pitch", "").strip()
    rate = rate_q if _RATE_RE.match(rate_q) else "+0%"
    pitch = pitch_q if _PITCH_RE.match(pitch_q) else "+0Hz"

    # env_config is the user-scoped proxy: per-user tts cache.
    datapath = current_app.env_config.datapath
    cache_dir = os.path.join(datapath, "tts_cache")
    if not os.path.exists(cache_dir):
        os.makedirs(cache_dir)

    key = f"{lang}_{voice}_{text}"
    if rate != "+0%":
        key += f"_r{rate}"
    if pitch != "+0Hz":
        key += f"_p{pitch}"
    filename = hashlib.md5(key.encode("utf-8")).hexdigest() + ".mp3"
    filepath = os.path.join(cache_dir, filename)

    # A zero-byte file is a *failed* synthesis, not a cache hit. edge-tts opens
    # the destination before contacting the service, so any failure (e.g.
    # NoAudioReceived when the text doesn't match the voice's language) used to
    # leave an empty file behind; the next request then saw it as cached and
    # served 200 with an empty body forever, because the response is marked
    # immutable. Drop it so the next request retries.
    if os.path.exists(filepath) and os.path.getsize(filepath) == 0:
        os.remove(filepath)

    if not os.path.exists(filepath):
        try:
            if rate != "+0%" or pitch != "+0Hz":
                _generate_audio(text, voice, filepath, rate=rate, pitch=pitch)
            else:
                _generate_audio(text, voice, filepath)
        except Exception:
            current_app.logger.exception(
                "edge-tts synthesis failed (lang=%s, voice=%s)", lang, voice
            )
            # 422, not 502.
            #
            # The request is well formed but this voice will not voice it --
            # edge-tts answers NoAudioReceived for fragments like a lone
            # closing bracket -- so it cannot be processed.  That is what 422
            # means, and it has to be a 4xx: this deployment sits behind
            # Cloudflare, which throws away an origin *5xx* body and answers
            # with its own "error code: 502" page instead.  Clients that
            # keyed off the old 502 JSON marker therefore never saw this
            # signal through the public domain, and surfaced a raw HTTP
            # exception instead of skipping the fragment and reading on.
            return jsonify({"error": "tts synthesis failed"}), 422

    # The URL carries lang + text, the voice comes from the (lang,
    # voice, text) key, and the file never changes once generated: the
    # response is content-addressed, so cache it aggressively.
    # send_file also sets ETag/Last-Modified and handles Range requests.
    resp = send_file(filepath, mimetype="audio/mpeg", max_age=31536000)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@bp.route("/tts/voice/<lang>", methods=["GET"])
def tts_default_voice(lang):
    """
    The edge-tts voice the backend uses for *lang* by default.

    The reading page's voice menu shows the actual edge-tts voice behind
    its "[edge-tts]" entry; the mapping lives here (VOICE_MAP), so the
    frontend asks once per language and caches the answer.  The answer
    never changes for a given deploy, so cache it for a day.
    """
    resp = jsonify({"voice": voice_for_tag(lang)})
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


# The full edge-tts voice list, fetched from Microsoft once per process
# (a few hundred entries); the per-language menus filter it.
_EDGE_VOICES_CACHE = None


def _all_edge_voices():
    """The full edge-tts voice list, or [] when it cannot be fetched."""
    global _EDGE_VOICES_CACHE
    if _EDGE_VOICES_CACHE is None:
        if not _EDGE_TTS_AVAILABLE:
            _EDGE_VOICES_CACHE = []
        else:
            try:
                _EDGE_VOICES_CACHE = asyncio.run(edge_tts.list_voices())
            except Exception:  # pylint: disable=broad-exception-caught
                current_app.logger.exception("edge-tts list_voices failed")
                _EDGE_VOICES_CACHE = []
    return _EDGE_VOICES_CACHE


@bp.route("/tts/voices/<lang>", methods=["GET"])
def tts_voices_for_lang(lang):
    """
    The edge-tts voices that can speak *lang*, for the voice menu.

    Exact locale match first ("ja-JP"), falling back to the primary
    subtag ("ja") when the locale has no voices of its own.  Each entry
    is {"id", "gender"}; "id" is exactly what /tts accepts as ?voice=
    (same gate, see `_requested_voice_is_acceptable`).  Cached a day --
    the list changes only when Microsoft ships voices.
    """
    all_voices = _all_edge_voices()
    chosen = [v for v in all_voices if v.get("Locale", "").lower() == lang.lower()]
    if not chosen:
        primary = primary_subtag(lang)
        chosen = [
            v for v in all_voices if primary_subtag(v.get("Locale", "")) == primary
        ]
    voices = [
        {"id": v["ShortName"], "gender": v.get("Gender", "")}
        for v in chosen
        if v.get("ShortName")
    ]
    resp = jsonify({"voices": voices})
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


def _generate_audio(text, voice, filepath, rate="+0%", pitch="+0Hz"):
    """
    Use edge-tts to synthesize *text* with *voice*, saving to *filepath*.

    edge-tts is async, so it is run via asyncio.run() within this sync
    Flask route.

    Synthesis is written to a sibling ``.part`` file and renamed into place
    only once it has produced audio, so a failure can never leave a
    zero-byte file at *filepath* for later requests to mistake for a
    cache hit.

    Raises on failure.
    """
    if not _EDGE_TTS_AVAILABLE:
        raise RuntimeError("edge-tts not installed")

    tmp_path = filepath + ".part"

    async def _run():
        if rate != "+0%" or pitch != "+0Hz":
            communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        else:
            communicate = edge_tts.Communicate(text, voice)
        await communicate.save(tmp_path)

    try:
        asyncio.run(_run())
        if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            raise RuntimeError("edge-tts produced no audio")
        os.replace(tmp_path, filepath)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@bp.route("/api/translate/<sl>/<tl>/<path:text>", methods=["GET"])
def translate(sl, tl, text):
    """
    Translate *text* from source language *sl* to target language *tl*.

    Tries Google's free translate API first, then falls back to
    MyMemory API if Google fails.

    Results are cached in the in-memory ``trans_cache`` dict.

    Returns JSON ``{"translation": "..."}``.
    """
    cache_key = f"{sl}_{tl}_{text}"
    if cache_key in trans_cache:
        return jsonify({"translation": trans_cache[cache_key]})

    translation = _translate_via_google(sl, tl, text)
    if not translation:
        translation = _translate_via_mymemory(sl, tl, text)

    # Only cache successful translations, so API error messages
    # (e.g. MyMemory's "PLEASE SELECT TWO DISTINCT LANGUAGES")
    # never get served from the cache.
    if translation:
        trans_cache[cache_key] = translation
    return jsonify({"translation": translation})


def _translate_via_google(sl, tl, text):
    """Try Google's free translate API.  Returns '' on failure."""
    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl={sl}&tl={tl}&dt=t&q={urllib.parse.quote(text)}"
    )
    try:
        resp = requests.get(url, timeout=8)
        data = resp.json()
        if data and data[0] and data[0][0]:
            result = data[0][0][0] or ""
            if result and result.lower() == text.lower():
                return ""
            return result
    except Exception as e:  # pylint: disable=broad-exception-caught
        current_app.logger.warning("Google translate failed: %s", e)
    return ""


# MyMemory returns its error messages (HTTP 403 etc.) as
# responseData.translatedText with a 200 response body; never let
# these strings through as "translations".
_MYMEMORY_ERROR_PREFIXES = (
    "PLEASE SELECT",
    "MYMEMORY WARNING",
    "QUERY LENGTH LIMIT EXCEEDED",
    "INVALID SOURCE OR TARGET LANGUAGE",
    "INVALID LANGUAGE PAIR",
)


def _is_mymemory_error(result):
    """True if a MyMemory result string is actually an error message."""
    upper = (result or "").strip().upper()
    return any(upper.startswith(p) for p in _MYMEMORY_ERROR_PREFIXES)


def _translate_via_mymemory(sl, tl, text):
    """Try MyMemory free translate API.  Returns '' on failure."""
    # MyMemory expects plain language codes, not full BCP-47 tags.
    sl_primary, tl_primary = primary_subtag(sl), primary_subtag(tl)
    if not sl_primary or not tl_primary:
        return ""
    if sl_primary == tl_primary:
        # Same primary language (e.g. zh-HK -> zh-CN): MyMemory rejects
        # the pair with a 403 error message, and Google above already
        # handles these pairs, so don't bother calling it.
        return ""
    langpair = f"{sl_primary}|{tl_primary}"
    url = (
        "https://api.mymemory.translated.net/get"
        f"?q={urllib.parse.quote(text)}"
        f"&langpair={urllib.parse.quote(langpair)}"
    )
    try:
        resp = requests.get(url, timeout=8)
        data = resp.json()
        status = data.get("responseStatus", 200)
        try:
            status_ok = int(status) == 200
        except (TypeError, ValueError):
            status_ok = False
        if not status_ok:
            return ""
        if (
            data
            and data.get("responseData")
            and data["responseData"].get("translatedText")
        ):
            result = data["responseData"]["translatedText"]
            # If result is identical to input, treat as failed translation
            if result and result.lower() == text.lower():
                return ""
            if _is_mymemory_error(result):
                return ""
            return result
    except Exception as e:  # pylint: disable=broad-exception-caught
        current_app.logger.warning("MyMemory translate failed: %s", e)
    return ""
