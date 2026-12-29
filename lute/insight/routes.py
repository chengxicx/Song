"""
Insight word galaxy.

The insight menu used to hold four general-purpose 3D charts; the word
galaxy replaces them.  Its data is built from the Picture vocabulary
plugin's Word Atlas dataset joined with the learner's Song vocabulary,
and the page renders it with a self-contained WebGL2 module (no
three.js import map, no extra bundle).
"""

from flask import Blueprint, jsonify, render_template, request

from lute.db import db
from lute.insight import service
from lute.stats.service import get_term_languages

bp = Blueprint("insight", __name__, url_prefix="/insight")


def _languages():
    "Active languages that actually have words."
    return [lang for lang in get_term_languages(db.session) if lang["count"] > 0]


def _language_id():
    """
    The requested language, else the one with the most words.

    Not "the first one": get_term_languages() sorts by name, so a stray
    Arabic list with a hundred words would be picked over the Japanese
    list with twenty thousand, and the page would open empty.
    """
    requested = request.args.get("language_id", type=int)
    if requested:
        return requested
    langs = _languages()
    if not langs:
        return None
    return max(langs, key=lambda lang: lang["count"])["id"]


@bp.route("/", methods=["GET"])
def index():
    "The word galaxy page."
    langs = _languages()
    language_id = _language_id()
    name = service.language_name(db.session, language_id) if language_id else ""
    return render_template(
        "insight/index.html",
        languages=langs,
        language_id=language_id,
        language_name=name,
    )


@bp.route("/data/galaxy", methods=["GET"])
def data_galaxy():
    "The word galaxy payload for the selected language."
    language_id = _language_id()
    if language_id is None:
        return jsonify(
            {
                "supported": False,
                "reason": "no_language",
                "empty": True,
                "total": 0,
                "lit": 0,
                "words": {},
            }
        )
    return jsonify(service.galaxy_data(db.session, language_id))
