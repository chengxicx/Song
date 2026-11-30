"""
/stats endpoints.
"""

from flask import (
    Blueprint,
    render_template,
    jsonify,
    request,
    Response,
    stream_with_context,
)
from lute.stats.service import (
    get_chart_data,
    get_table_data,
    get_reading_streak,
    get_new_terms,
    get_mastered_terms,
    get_heatmap_data,
    get_term_languages,
    get_term_summary,
)
from lute.stats.service import get_jlpt_data as _get_jlpt_data
from lute.stats.service import get_jlpt_words as _get_jlpt_words
from lute.stats.service import get_cefr_data as _get_cefr_data
from lute.stats.service import get_cefr_words as _get_cefr_words
from lute.stats.service import get_topik_data as _get_topik_data
from lute.stats.service import get_topik_words as _get_topik_words
from lute.stats.service import get_dele_data as _get_dele_data
from lute.stats.service import get_dele_words as _get_dele_words
from lute.stats.service import get_russian_data as _get_russian_data
from lute.stats.service import get_russian_words as _get_russian_words
from lute.stats.service import get_german_data as _get_german_data
from lute.stats.service import get_german_words as _get_german_words
from lute.stats.service import get_thai_data as _get_thai_data
from lute.stats.service import get_thai_words as _get_thai_words
from lute.stats.service import get_french_data as _get_french_data
from lute.stats.service import get_french_words as _get_french_words
from lute.stats.service import get_arabic_data as _get_arabic_data
from lute.stats.service import get_arabic_words as _get_arabic_words
from lute.stats.service import get_italian_data as _get_italian_data
from lute.stats.service import get_italian_words as _get_italian_words
from lute.stats.service import get_hsk2_data as _get_hsk2_data
from lute.stats.service import get_hsk2_words as _get_hsk2_words
from lute.stats.service import get_hsk3_data as _get_hsk3_data
from lute.stats.service import get_hsk3_words as _get_hsk3_words
from lute.stats.review_stats import get_review_stats
from lute.stats.shadowing_stats import get_shadowing_stats
from lute.db import db
import lute.utils.formutils

bp = Blueprint("stats", __name__, url_prefix="/stats")


@bp.route("/")
def index():
    "Main page."
    read_table_data = get_table_data(db.session)
    reading_streak = get_reading_streak(db.session)
    term_languages = get_term_languages(db.session)
    default_lang_id = lute.utils.formutils.valid_current_language_id(db.session)
    return render_template(
        "stats/index.html",
        hide_homelink=True,
        read_table_data=read_table_data,
        reading_streak=reading_streak,
        term_languages=term_languages,
        default_lang_id=default_lang_id,
    )


@bp.route("/data")
def get_data():
    "Ajax call for reading stats."
    chartdata = get_chart_data(db.session)
    return jsonify(chartdata)


@bp.route("/term_data")
def get_term_data():
    "Ajax call for term-related charts."
    period = request.args.get("period", "7days")
    if period not in ("today", "7days", "monthly"):
        period = "7days"

    lang_param = request.args.get("lang_id", "")
    lang_id = None
    if lang_param and lang_param != "all":
        try:
            lang_id = int(lang_param)
        except ValueError:
            lang_id = None

    return jsonify(
        {
            "summary": get_term_summary(db.session, lang_id, period),
            "new_terms": get_new_terms(db.session, period, lang_id),
            "mastered_terms": get_mastered_terms(db.session, period, lang_id),
            "heatmap": get_heatmap_data(db.session, lang_id),
        }
    )


@bp.route("/review_data")
def review_data():
    "Ajax call for the review-queue (FSRS) statistics."
    period = request.args.get("period", "7days")
    if period not in ("today", "7days", "monthly"):
        period = "7days"
    return jsonify(get_review_stats(db.session, _request_lang_id(), period))


@bp.route("/shadowing_data")
def shadowing_data():
    "Ajax call for the shadowing (read-aloud) statistics."
    period = request.args.get("period", "7days")
    if period not in ("today", "7days", "monthly"):
        period = "7days"
    return jsonify(get_shadowing_stats(db.session, _request_lang_id(), period))


@bp.route("/jlpt_data")
def get_jlpt_data():
    "Ajax call for the JLPT progress report for a Japanese language."
    lang_param = request.args.get("lang_id", "")
    try:
        lang_id = int(lang_param)
    except (TypeError, ValueError):
        return jsonify({"error": "lang_id required"}), 400

    data = _get_jlpt_data(db.session, lang_id)
    return jsonify(data)


def _jlpt_request_params():
    "Parse and validate lang_id/level/filter params for JLPT endpoints."
    from lute.stats.jlpt_data import LEVELS

    try:
        lang_id = int(request.args.get("lang_id", ""))
    except (TypeError, ValueError):
        return None
    level = request.args.get("level", "")
    word_filter = request.args.get("filter", "unmastered")
    if word_filter not in ("unmastered", "notseen", "mastered", "all"):
        return None
    if level != "all" and level not in LEVELS:
        return None
    return lang_id, level, word_filter


@bp.route("/jlpt_words")
def jlpt_words():
    "Paged word list for one JLPT level and filter."
    params = _jlpt_request_params()
    if params is None:
        return jsonify({"error": "invalid parameters"}), 400
    lang_id, level, word_filter = params
    if level == "all":
        return jsonify({"error": "level required"}), 400
    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(100, max(1, int(request.args.get("per_page", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid pagination"}), 400

    words = _get_jlpt_words(db.session, lang_id, level, word_filter)
    start = (page - 1) * per_page
    return jsonify(
        {
            "total": len(words),
            "page": page,
            "per_page": per_page,
            "words": words[start : start + per_page],
        }
    )


@bp.route("/jlpt_export")
def jlpt_export():
    "CSV export of JLPT words for a level+filter, or all levels."
    import csv
    import io

    from lute.stats.jlpt_data import LEVELS
    from lute.stats.service import get_jlpt_words

    params = _jlpt_request_params()
    if params is None:
        return jsonify({"error": "invalid parameters"}), 400
    lang_id, level, word_filter = params

    levels = LEVELS if level == "all" else [level]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Level", "Word", "Reading", "Meaning", "Status"])
    for lvl in levels:
        for w in get_jlpt_words(db.session, lang_id, lvl, word_filter):
            writer.writerow(
                [lvl, w["word"], w["reading"], w["meaning"], w["status_text"] or ""]
            )
    out.seek(0)
    filename = f"JLPT_{level}_{word_filter}.csv"
    return Response(
        stream_with_context(iter([out.getvalue()])),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@bp.route("/cefr_data")
def cefr_data():
    "Ajax call for the CEFR progress report for an English language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_cefr_data(db.session, lang_id))


@bp.route("/topik_data")
def topik_data():
    "Ajax call for the TOPIK progress report for a Korean language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_topik_data(db.session, lang_id))


@bp.route("/dele_data")
def dele_data():
    "Ajax call for the DELE progress report for a Spanish language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_dele_data(db.session, lang_id))


@bp.route("/russian_data")
def russian_data():
    "Ajax call for the Russian CEFR progress report for a Russian language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_russian_data(db.session, lang_id))


def _request_lang_id():
    "Parse and validate the lang_id request param."
    try:
        return int(request.args.get("lang_id", ""))
    except (TypeError, ValueError):
        return None


def _level_request_params(valid_levels):
    "Parse and validate lang_id/level/filter params for level-report endpoints."
    lang_id = _request_lang_id()
    if lang_id is None:
        return None
    level = request.args.get("level", "")
    word_filter = request.args.get("filter", "unmastered")
    if word_filter not in ("unmastered", "notseen", "mastered", "all"):
        return None
    if level != "all" and level not in valid_levels:
        return None
    return lang_id, level, word_filter


def _level_words_response(getter, valid_levels):
    "Paged word list response for one level + filter."
    params = _level_request_params(valid_levels)
    if params is None:
        return jsonify({"error": "invalid parameters"}), 400
    lang_id, level, word_filter = params
    if level == "all":
        return jsonify({"error": "level required"}), 400
    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(100, max(1, int(request.args.get("per_page", 20))))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid pagination"}), 400

    words = getter(db.session, lang_id, level, word_filter)
    start = (page - 1) * per_page
    return jsonify(
        {
            "total": len(words),
            "page": page,
            "per_page": per_page,
            "words": words[start : start + per_page],
        }
    )


def _level_export_response(getter, valid_levels, label):
    "CSV export of words for a level+filter, or all levels."
    import csv
    import io

    params = _level_request_params(valid_levels)
    if params is None:
        return jsonify({"error": "invalid parameters"}), 400
    lang_id, level, word_filter = params

    levels = valid_levels if level == "all" else [level]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Level", "Word", "Reading", "Meaning", "Status"])
    for lvl in levels:
        for w in getter(db.session, lang_id, lvl, word_filter):
            writer.writerow(
                [lvl, w["word"], w["reading"], w["meaning"], w["status_text"] or ""]
            )
    out.seek(0)
    filename = f"{label}_{level}_{word_filter}.csv"
    return Response(
        stream_with_context(iter([out.getvalue()])),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@bp.route("/cefr_words")
def cefr_words():
    "Paged word list for one CEFR level and filter."
    from lute.stats.cefr_data import LEVELS

    return _level_words_response(_get_cefr_words, LEVELS)


@bp.route("/topik_words")
def topik_words():
    "Paged word list for one TOPIK level and filter."
    from lute.stats.topik_data import LEVELS

    return _level_words_response(_get_topik_words, LEVELS)


@bp.route("/cefr_export")
def cefr_export():
    "CSV export of CEFR words for a level+filter, or all levels."
    from lute.stats.cefr_data import LEVELS

    return _level_export_response(_get_cefr_words, LEVELS, "CEFR")


@bp.route("/topik_export")
def topik_export():
    "CSV export of TOPIK words for a level+filter, or all levels."
    from lute.stats.topik_data import LEVELS

    return _level_export_response(_get_topik_words, LEVELS, "TOPIK")


@bp.route("/dele_words")
def dele_words():
    "Paged word list for one DELE level and filter."
    from lute.stats.dele_data import LEVELS

    return _level_words_response(_get_dele_words, LEVELS)


@bp.route("/dele_export")
def dele_export():
    "CSV export of DELE words for a level+filter, or all levels."
    from lute.stats.dele_data import LEVELS

    return _level_export_response(_get_dele_words, LEVELS, "DELE")


@bp.route("/russian_words")
def russian_words():
    "Paged word list for one Russian CEFR level and filter."
    from lute.stats.russian_data import LEVELS

    return _level_words_response(_get_russian_words, LEVELS)


@bp.route("/russian_export")
def russian_export():
    "CSV export of Russian words for a level+filter, or all levels."
    from lute.stats.russian_data import LEVELS

    return _level_export_response(_get_russian_words, LEVELS, "Russian")


@bp.route("/german_data")
def german_data():
    "Ajax call for the German CEFR progress report for a German language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_german_data(db.session, lang_id))


@bp.route("/german_words")
def german_words():
    "Paged word list for one German CEFR level and filter."
    from lute.stats.german_data import LEVELS

    return _level_words_response(_get_german_words, LEVELS)


@bp.route("/german_export")
def german_export():
    "CSV export of German words for a level+filter, or all levels."
    from lute.stats.german_data import LEVELS

    return _level_export_response(_get_german_words, LEVELS, "German")


@bp.route("/thai_data")
def thai_data():
    "Ajax call for the Thai frequency-bucket progress report."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_thai_data(db.session, lang_id))


@bp.route("/thai_words")
def thai_words():
    "Paged word list for one Thai frequency bucket and filter."
    from lute.stats.thai_data import LEVELS

    return _level_words_response(_get_thai_words, LEVELS)


@bp.route("/thai_export")
def thai_export():
    "CSV export of Thai words for a bucket+filter, or all buckets."
    from lute.stats.thai_data import LEVELS

    return _level_export_response(_get_thai_words, LEVELS, "Thai")


@bp.route("/french_data")
def french_data():
    "Ajax call for the French CEFR progress report for a French language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_french_data(db.session, lang_id))


@bp.route("/french_words")
def french_words():
    "Paged word list for one French CEFR level and filter."
    from lute.stats.french_data import LEVELS

    return _level_words_response(_get_french_words, LEVELS)


@bp.route("/french_export")
def french_export():
    "CSV export of French words for a level+filter, or all levels."
    from lute.stats.french_data import LEVELS

    return _level_export_response(_get_french_words, LEVELS, "French")


@bp.route("/arabic_data")
def arabic_data():
    "Ajax call for the Arabic CEFR progress report for an Arabic language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_arabic_data(db.session, lang_id))


@bp.route("/arabic_words")
def arabic_words():
    "Paged word list for one Arabic CEFR level and filter."
    from lute.stats.arabic_data import LEVELS

    return _level_words_response(_get_arabic_words, LEVELS)


@bp.route("/arabic_export")
def arabic_export():
    "CSV export of Arabic words for a level+filter, or all levels."
    from lute.stats.arabic_data import LEVELS

    return _level_export_response(_get_arabic_words, LEVELS, "Arabic")


@bp.route("/italian_data")
def italian_data():
    "Ajax call for the Italian CEFR progress report for an Italian language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_italian_data(db.session, lang_id))


@bp.route("/italian_words")
def italian_words():
    "Paged word list for one Italian CEFR level and filter."
    from lute.stats.italian_data import LEVELS

    return _level_words_response(_get_italian_words, LEVELS)


@bp.route("/italian_export")
def italian_export():
    "CSV export of Italian words for a level+filter, or all levels."
    from lute.stats.italian_data import LEVELS

    return _level_export_response(_get_italian_words, LEVELS, "Italian")


@bp.route("/hsk2_data")
def hsk2_data():
    "Ajax call for the HSK 2.0 progress report for a Mandarin language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_hsk2_data(db.session, lang_id))


@bp.route("/hsk2_words")
def hsk2_words():
    "Paged word list for one HSK 2.0 level and filter."
    from lute.stats.hsk_data import LEVELS2

    return _level_words_response(_get_hsk2_words, LEVELS2)


@bp.route("/hsk2_export")
def hsk2_export():
    "CSV export of HSK 2.0 words for a level+filter, or all levels."
    from lute.stats.hsk_data import LEVELS2

    return _level_export_response(_get_hsk2_words, LEVELS2, "HSK 2.0")


@bp.route("/hsk3_data")
def hsk3_data():
    "Ajax call for the HSK 3.0 progress report for a Mandarin language."
    lang_id = _request_lang_id()
    if lang_id is None:
        return jsonify({"error": "lang_id required"}), 400
    return jsonify(_get_hsk3_data(db.session, lang_id))


@bp.route("/hsk3_words")
def hsk3_words():
    "Paged word list for one HSK 3.0 level and filter."
    from lute.stats.hsk_data import LEVELS3

    return _level_words_response(_get_hsk3_words, LEVELS3)


@bp.route("/hsk3_export")
def hsk3_export():
    "CSV export of HSK 3.0 words for a level+filter, or all levels."
    from lute.stats.hsk_data import LEVELS3

    return _level_export_response(_get_hsk3_words, LEVELS3, "HSK 3.0")
