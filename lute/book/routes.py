"""
/book routes.
"""

import json
import os
import urllib.parse
from io import BytesIO
from flask import (
    Blueprint,
    request,
    jsonify,
    render_template,
    redirect,
    flash,
    current_app,
)
from lute.utils.data_tables import DataTablesFlaskParamParser
from lute.book.service import (
    Service as BookService,
    BookImportException,
    BookDataFromUrl,
    parse_subtitle_file,
    parse_subtitle_content,
    parse_subtitle_from_url,
    cues_to_srt_text,
    media_audio_url,
    youtube_video_id,
    bilibili_video_id,
    _url_content_length,
    download_url_to_file,
    MEDIA_LOCAL_MAX_BYTES,
)
from lute.netease.service import (
    netease_song_id,
    netease_song_title,
    netease_audio_url,
    netease_lyric_content,
    NETEASE_MAX_AUDIO_BYTES,
)
from lute.book import import_task
from lute.book.datatables import get_data_tables_list
from lute.book.series import get_series_overview
from lute.book.epub_parser import parse_epub
from lute.book.epub_import import (
    import_epub_chapters,
    language_id_from,
    selected_chapter_indices,
    read_ebook_bytes,
)
from lute.book.kindle_parser import KINDLE_EXTENSIONS
from lute.book.forms import (
    NewBookForm,
    EditBookForm,
    MangaEditForm,
    BookSettingsForm,
    ALLOWED_AUDIO_EXTENSIONS,
    AUDIO_VALIDATION_MSG,
    ALLOWED_VIDEO_EXTENSIONS,
    VIDEO_VALIDATION_MSG,
    SUBTITLE_BOOK_TYPES,
)
from lute.book.types import import_type_choices
from lute.book.stats import Service as StatsService
from lute.book.stats import get_difficulty_label
from lute.book import sensevoice, whisper_transcribe, youtube_media
from lute.multiuser.context import get_current_user
from lute.multiuser.permissions import admin_only_if_multiuser_json
from lute.i18n import t
import lute.utils.formutils
from lute.utils.formutils import book_tag_choices
from lute.db import db
from lute.models.language import Language
from lute.models.repositories import (
    BookRepository,
    BookTagRepository,
    UserSettingRepository,
    LanguageRepository,
)
from lute.book.model import Book, Repository
from lute.models.book import Book as DBBook, BookTag


bp = Blueprint("book", __name__, url_prefix="/book")


def _load_term_custom_filters(request_form, parameters):
    "Manually add filters that the DataTablesFlaskParamParser doesn't know about."
    filter_param_names = [
        "filtLanguage",
        "filtTag",
        "filtNewWord",
        "filtType",
    ]
    request_params = request_form.to_dict(flat=True)
    for p in filter_param_names:
        parameters[p] = request_params.get(p)


def datatables_source(is_archived):
    "Get datatables json for books."
    # In the future, we might want to create an API such as
    # get_books(sort_order, search_string, length, index, language_id).
    # See DataTablesFlaskParamParser.parse_params_2(request.form)
    # (currently unused)
    parameters = DataTablesFlaskParamParser.parse_params(request.form)
    _load_term_custom_filters(request.form, parameters)
    data = get_data_tables_list(parameters, is_archived, db.session)
    return jsonify(data)


@bp.route("/datatables/active", methods=["POST"])
def datatables_active_source():
    "Datatables data for active books."
    return datatables_source(False)


@bp.route("/archived", methods=["GET"])
def archived():
    "List archived books."
    language_choices = lute.utils.formutils.language_choices(
        db.session, "(all languages)"
    )
    current_language_id = lute.utils.formutils.valid_current_language_id(db.session)

    return render_template(
        "book/index.html",
        status="Archived",
        language_choices=language_choices,
        current_language_id=current_language_id,
    )


# Archived must be capitalized, or the ajax call 404's.
@bp.route("/datatables/Archived", methods=["POST"])
def datatables_archived_source():
    "Datatables data for archived books."
    return datatables_source(True)


@bp.route("/settings", methods=["GET", "POST"])
def book_settings():
    "Book listing behaviour (series aggregation), from the Books menu."
    repo = UserSettingRepository(db.session)
    form = BookSettingsForm()
    form.book_series_tags.choices = book_tag_choices(db.session)

    if form.validate_on_submit():
        tags = ",".join(form.book_series_tags.data or [])
        repo.set_dynamic_value("book_series_tags", tags)
        db.session.commit()
        flash(t("Group into Set updated"), "success")
        return redirect("/", 302)

    current = repo.get_dynamic_value("book_series_tags") or ""
    form.book_series_tags.data = [t for t in current.split(",") if t]
    return render_template("book/settings.html", form=form)


@bp.route("/series/<tagtext>", methods=["GET"])
def series(tagtext):
    """
    Series overview: all books carrying the given tag.

    ?lgid=<id> scopes it to one language -- the home table renders one
    series row per (tag, language), and a tag text can be shared by
    several languages, so the row's link passes its language along.
    """
    lgid = request.args.get("lgid", type=int) or None
    data = get_series_overview(db.session, tagtext, lgid=lgid)
    if data is None:
        flash(t("No books found with tag") + f" '{tagtext}'", "notice")
        return redirect("/", 302)
    return render_template("book/series.html", **data)


def _book_from_url(url):
    "Get data for a new book, or flash an error if can't parse."
    service = BookService()
    bd = None
    try:
        bd = service.book_data_from_url(url)
    except BookImportException as e:
        flash(e.message, "notice")
        bd = BookDataFromUrl()
    b = Book()
    b.title = bd.title
    b.source_uri = bd.source_uri
    b.text = bd.text
    return b


def _language_is_rtl_map():
    """
    Return language-id to is_rtl map, to be used during book creation.
    """
    ret = {}
    for lang in db.session.query(Language).all():
        ret[lang.id] = lang.right_to_left
    return ret


@bp.route("/new", methods=["GET", "POST"])
def new():
    "Create a new book, either from text or from a file."
    b = Book()
    import_url = request.args.get("importurl", "").strip()
    if import_url != "":
        b = _book_from_url(import_url)

    form = NewBookForm(obj=b)
    form.language_id.choices = lute.utils.formutils.language_choices(db.session)
    repo = Repository(db.session)

    if form.validate_on_submit():
        try:
            form.populate_obj(b)
            # Parsing a whole book into pages can take seconds, so the
            # import runs on the whisper-style background task and this
            # request only saves the uploads and redirects to the
            # progress page that polls it.
            task_id, _duplicate = import_task.start_import(
                current_app._get_current_object(),  # pylint: disable=protected-access
                b,
                get_current_user(),
                text_upload=form.textfile.data,
                audio_upload=form.audiofile.data,
            )
            return redirect(f"/book/import/progress/{task_id}", 302)
        except BookImportException as e:
            flash(e.message, "notice")
        except Exception as e:  # pylint: disable=broad-except
            current_app.logger.exception("Could not start the book import")
            flash(str(e), "notice")

    # Don't set the current language before submit.
    usrepo = UserSettingRepository(db.session)
    current_language_id = int(usrepo.get_value("current_language_id"))
    requested_language_id = request.args.get("language_id")
    if requested_language_id:
        try:
            form.language_id.data = int(requested_language_id)
        except ValueError:
            form.language_id.data = current_language_id
    else:
        form.language_id.data = current_language_id

    return render_template(
        "book/create_new.html",
        book=b,
        form=form,
        tags=repo.get_book_tags(),
        rtl_map=json.dumps(_language_is_rtl_map()),
        show_language_selector=True,
        allowed_extensions=ALLOWED_AUDIO_EXTENSIONS,
    )


@bp.route("/import/progress/<task_id>", methods=["GET"])
def import_progress(task_id):
    "Progress page for a background new-book import."
    return render_template("book/import_progress.html", task_id=task_id)


@bp.route("/import/status/<task_id>", methods=["GET"])
def import_status(task_id):
    "Poller payload for a new-book import task."
    return jsonify(import_task.task_status(task_id))


@bp.route("/edit/<int:bookid>", methods=["GET", "POST"])
def edit(bookid):
    "Edit a book - title, text, source, tags, and audio can be changed."
    repo = Repository(db.session)
    b = repo.load(bookid)

    # Manga books have no text, and their images can only be replaced by
    # re-importing an archive, so they have their own edit page.
    if (b.book_type or "") == "manga":
        return _edit_manga(b)

    form = EditBookForm(obj=b)

    # For subtitle books the text field holds the SRT original (with
    # timestamps) so it can be edited directly.
    if request.method == "GET" and (b.book_type or "") in SUBTITLE_BOOK_TYPES:
        form.text.data = cues_to_srt_text(b.cues)

    if form.validate_on_submit():
        try:
            form.populate_obj(b)
            svc = BookService()
            svc.import_book(b, db.session)
            flash(f"{b.title} updated.")
            return redirect("/", 302)
        except BookImportException as e:
            flash(e.message, "notice")

    # Audio for the lyrics timing side panel (same rules as the reading
    # player; see media_audio_url).
    cue_audio_url = media_audio_url(b)

    lang_repo = LanguageRepository(db.session)
    lang = lang_repo.find(b.language_id)
    return render_template(
        "book/edit.html",
        book=b,
        title_direction="rtl" if lang.right_to_left else "ltr",
        form=form,
        tags=repo.get_book_tags(),
        allowed_extensions=ALLOWED_AUDIO_EXTENSIONS,
        cue_audio_url=cue_audio_url,
        sensevoice_supported=sensevoice.lang_code_for(lang) is not None,
    )


def _set_book_tags(dbbook, tag_texts):
    "Replace a book's tags, creating any tag that doesn't exist yet."
    btr = BookTagRepository(db.session)
    tags = [btr.find_or_create_by_text(t) for t in tag_texts]
    dbbook.remove_all_book_tags()
    for tag in tags:
        dbbook.add_book_tag(tag)


def _edit_manga(book):
    """
    Edit page for a Mokuro manga book.

    A manga book has no text (its pages are empty placeholders, one per
    mokuro page) and its images can only change by re-importing an
    archive, so the generic text edit form is meaningless here: this page
    edits the title and tags in place, and re-imports an uploaded .zip /
    .cbz over the same book.
    """
    dbbook = _find_book(book.id)
    form = MangaEditForm(obj=book)

    if form.validate_on_submit():
        archive = form.manga_file.data
        dbbook.title = form.title.data.strip()
        _set_book_tags(dbbook, _parse_tagify_tags(form.book_tags.data))
        db.session.commit()

        if archive:
            try:
                BookService().replace_manga(
                    dbbook, archive.filename, archive.stream, db.session
                )
            except BookImportException as e:
                flash(e.message, "notice")
                return redirect(f"/book/edit/{book.id}", 302)
            # Page count and word count changed with the new archive.
            StatsService(db.session).mark_stale(dbbook)
            flash(f'"{dbbook.title}" re-imported: the manga pages were replaced.')
            return redirect(f"/read/{dbbook.id}/page/1", 302)

        flash(f'"{dbbook.title}" updated.')
        return redirect("/", 302)

    lang_repo = LanguageRepository(db.session)
    lang = lang_repo.find(book.language_id)
    return render_template(
        "book/edit_manga.html",
        book=dbbook,
        form=form,
        title_direction="rtl" if lang.right_to_left else "ltr",
        tags=Repository(db.session).get_book_tags(),
        page_count=dbbook.page_count,
    )


@bp.route("/import_webpage", methods=["GET", "POST"])
def import_webpage():
    "Import a web page, a YouTube video, an MP3 audio, an online video, or subtitles."
    if request.method == "POST":
        import_type = request.form.get("import_type", "webpage")
        if import_type == "youtube":
            return _import_youtube_video()
        if import_type == "bilibili":
            return _import_bilibili_video()
        if import_type == "mp3":
            return _import_mp3_audio()
        if import_type == "netease":
            return _import_netease_music()
        if import_type == "video":
            return _import_online_video()
        if import_type == "manga":
            return _import_mokuro_manga()
        if import_type == "pdf":
            return _import_pdf()
        if import_type == "epub":
            return _import_epub_direct()
        return _redirect_to_new_book_form()

    usrepo = UserSettingRepository(db.session)
    current_language_id = int(usrepo.get_value("current_language_id"))
    language_choices = lute.utils.formutils.language_choices(db.session)
    repo = Repository(db.session)
    existing_tags = repo.get_book_tags()

    # The "Text" import type embeds the regular new-book form.
    form = NewBookForm(obj=Book())
    form.language_id.choices = language_choices
    form.language_id.data = current_language_id

    sensevoice_lang_ids = _sensevoice_language_ids()
    return render_template(
        "book/import_webpage.html",
        language_choices=language_choices,
        current_language_id=current_language_id,
        existing_tags=existing_tags,
        form=form,
        tags=repo.get_book_tags(),
        rtl_map=json.dumps(_language_is_rtl_map()),
        show_language_selector=True,
        import_types_json=json.dumps(import_type_choices()),
        sensevoice_lang_ids=json.dumps(sensevoice_lang_ids),
        sensevoice_default=current_language_id in sensevoice_lang_ids,
    )


def _parse_tagify_tags(raw):
    """
    Parse a Tagify JSON value (e.g. '[{"value":"mp3"},{"value":"music"}]')
    into a list of non-empty tag strings.  Returns [] when nothing was
    entered, so imported books only carry tags the user typed.
    Also accepts a plain comma-separated string for backwards compat.
    """
    import json as _json

    tags = []
    raw = (raw or "").strip()
    if raw:
        # Tagify submits JSON; handle that first.
        if raw.startswith("["):
            try:
                items = _json.loads(raw)
                tags = [
                    (i.get("value") or "").strip() for i in items if isinstance(i, dict)
                ]
            except (ValueError, TypeError):
                pass
        else:
            # Plain comma- or space-separated string (legacy fallback).
            tags = [t.strip() for t in raw.replace(",", " ").split()]
    return [t for t in tags if t]


def _redirect_to_new_book_form():
    "Redirect to the normal new-book form with the import url pre-filled."
    import_url = request.form.get("importurl", "").strip()
    url = "/book/new?importurl=" + urllib.parse.quote(import_url)
    language_id = request.form.get("language_id")
    if language_id:
        url += f"&language_id={language_id}"
    return redirect(url, 302)


def _resolve_remote_media(url):
    """
    Decide whether an online media URL should be stored locally.

    Per the import spec, video / audio from an online URL is downloaded
    and stored locally when it is under 20 MB; larger files are streamed
    directly from their remote URL.  Returns (audio_filename, media_url):
    exactly one is set.
    """
    size = _url_content_length(url)
    if size is not None and size > MEDIA_LOCAL_MAX_BYTES:
        return None, url
    try:
        fname = download_url_to_file(
            url,
            current_app.env_config.useraudiopath,
            max_bytes=MEDIA_LOCAL_MAX_BYTES,
        )
        return fname, None
    except BookImportException:
        # Too large to download, or the download failed; fall back to
        # streaming from the remote URL.
        return None, url


def _youtube_asr_ready(model_size, language):
    """
    Whether the picked transcription engine can run for this language on
    this server.

    An empty model_size means the request came without the picker (a
    plain POST), so any installed engine counts.
    """
    model_size = (model_size or "").strip()
    if model_size == "sensevoice":
        return sensevoice.installed() and sensevoice.lang_code_for(language) is not None
    if model_size:
        return whisper_transcribe.whisper_status()["installed"]
    if whisper_transcribe.whisper_status()["installed"]:
        return True
    return sensevoice.installed() and sensevoice.lang_code_for(language) is not None


def _resolve_youtube_source(url, language):
    """
    The source an "auto" request ends up using: the video's own caption
    track when there is one, else speech recognition, else "" (nothing
    automatic is possible -- the caller reports it rather than silently
    creating an empty book).
    """
    if youtube_media.youtube_status()["installed"]:
        preferred = whisper_transcribe.whisper_lang_code(language) or None
        try:
            info = youtube_media.list_caption_tracks(url, preferred_lang=preferred)
            best = youtube_media.pick_best_track(info["tracks"], preferred)
            if best:
                return f"track:{best['kind']}:{best['lang']}"
        except youtube_media.YtDlpError:
            # No captions, or YouTube refused the server: fall through to
            # transcription rather than failing the import.
            pass
    if _youtube_asr_ready(request.form.get("whisper_model"), language):
        return "asr"
    return ""


def _import_youtube_video():
    """
    Create a youtube book from the form data.

    The subtitle source is the form's youtube_subtitle_source:
      auto                -- uploaded file, else the video's own captions,
                             else speech recognition, else no subtitles
      file                -- the uploaded SRT/VTT in srt_file
      track:<kind>:<lang> -- one of the video's caption tracks
      asr                 -- download the audio and transcribe it (the
                             page then posts to /book/whisper/prepare)
      none                -- create the book with no text at all

    Only the "asr" outcome answers with an action for the page; every
    other one either creates the book or reports why it could not.
    """
    url = request.form.get("youtube_url", "").strip()
    tags = _parse_tagify_tags(request.form.get("youtube_tag", ""))
    language_id = request.form.get("language_id")
    srt_file = request.files.get("srt_file")
    source = (request.form.get("youtube_subtitle_source") or "auto").strip()

    if youtube_video_id(url) is None:
        return _import_form_failure(t("Please enter a valid YouTube video URL."))

    language = None
    if language_id:
        try:
            language = db.session.get(Language, int(language_id))
        except (TypeError, ValueError):
            language = None
    if language is None:
        return _import_form_failure(t("Please choose a language."))

    has_file = bool(srt_file and srt_file.filename)
    if source == "auto":
        if has_file:
            source = "file"
        else:
            source = _resolve_youtube_source(url, language)
            if not source:
                return _import_form_failure(
                    t(
                        "No subtitles are available for this video, and no "
                        "transcription engine is installed. Install yt-dlp or "
                        "speech-to-text under Settings, upload a subtitle file, "
                        'or choose "No subtitles".'
                    )
                )

    if source == "file":
        if not has_file:
            return _import_form_failure(
                t("Please upload a subtitle file, or choose another subtitle source.")
            )
        try:
            text, cues_json = parse_subtitle_file(srt_file.filename, srt_file.stream)
        except Exception as e:  # pylint: disable=broad-except
            return _import_form_failure(
                t("Could not parse subtitle file")
                + f" {srt_file.filename} (error: {str(e)})"
            )
    elif source.startswith("track:"):
        parts = source.split(":", 2)
        if len(parts) != 3:
            return _import_form_failure(t("Please choose a subtitle source."))
        _, kind, lang = parts
        temppath = current_app.env_config.temppath
        os.makedirs(temppath, exist_ok=True)
        try:
            content, ext = youtube_media.download_caption(url, kind, lang, temppath)
            text, cues_json = parse_subtitle_content(content, ext=ext)
        except youtube_media.YtDlpError as e:
            return _import_form_failure(str(e))
        except BookImportException as e:
            return _import_form_failure(e.message)
        except Exception as e:  # pylint: disable=broad-except
            return _import_form_failure(
                t("Could not read the video's subtitles") + f" (error: {str(e)})"
            )
    elif source == "asr":
        if not _youtube_asr_ready(request.form.get("whisper_model"), language):
            return _import_form_failure(
                t(
                    "The selected transcription engine is not installed on "
                    "this server yet."
                )
            )
        if not _form_post_is_xhr():
            return _import_form_failure(
                t(
                    "Auto-transcription needs JavaScript; upload a subtitle file instead."
                )
            )
        # The page now posts this same form to /book/whisper/prepare,
        # which downloads the audio and queues the transcription.
        return jsonify({"ok": True, "action": "transcribe"})
    elif source == "none":
        text, cues_json = "", None
    else:
        return _import_form_failure(t("Please choose a subtitle source."))

    if source != "none" and not (text and text.strip()):
        return _import_form_failure(t("The subtitle file contains no text."))

    b = Book()
    b.language_id = language.id
    b.title = BookService().youtube_title(url)
    b.source_uri = url
    b.text = text
    b.srt_data = cues_json
    b.book_type = "youtube"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        return _import_form_failure(e.message)

    if source == "none":
        # Nothing to read yet, so the reader is not the right landing
        # page: the edit page is where a subtitle file or a
        # re-transcription can be added.
        flash(
            t(
                "Book created with no subtitles. Add a subtitle file or "
                "re-transcribe it below."
            ),
            "notice",
        )
        return _import_form_success(book.id, target=f"/book/edit/{book.id}")
    return _import_form_success(book.id)


def _import_bilibili_video():
    "Create a bilibili book from the form data."
    url = request.form.get("bilibili_url", "").strip()
    tags = _parse_tagify_tags(request.form.get("bilibili_tag", ""))
    language_id = request.form.get("language_id")
    srt_file = request.files.get("srt_file")

    bvid, aid = bilibili_video_id(url)
    if bvid is None and aid is None:
        flash(t("Please enter a valid Bilibili video URL."), "notice")
        return redirect("/book/import_webpage", 302)

    if srt_file is None or srt_file.filename == "":
        flash(t("Please upload an SRT or VTT subtitle file."), "notice")
        return redirect("/book/import_webpage", 302)

    try:
        text, cues_json = parse_subtitle_file(
            srt_file.filename,
            srt_file.stream,
        )
    except Exception as e:  # pylint: disable=broad-except
        msg = f"Could not parse subtitle file {srt_file.filename} (error: {str(e)})"
        flash(msg, "notice")
        return redirect("/book/import_webpage", 302)

    if text.strip() == "":
        flash(t("The subtitle file contains no text."), "notice")
        return redirect("/book/import_webpage", 302)

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = BookService().bilibili_title(url)
    b.source_uri = url
    b.text = text
    b.srt_data = cues_json
    b.book_type = "bilibili"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        flash(e.message, "notice")
        return redirect("/book/import_webpage", 302)
    return redirect(f"/read/{book.id}/page/1", 302)


def _form_post_is_xhr():
    "True for the import forms' JS submissions (they upload via XHR for progress)."
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _import_form_failure(message):
    """
    Reject an import-form POST.  Plain posts keep the historical
    flash + redirect back to the form; XHR posts get a JSON 400 so the
    page can show the error inline without losing the picked files
    (and without a confusing redirect back to an empty form).
    """
    flash(message, "notice")
    if _form_post_is_xhr():
        return jsonify({"ok": False, "error": message}), 400
    return redirect("/book/import_webpage", 302)


def _import_form_success(book_id, target=None):
    "Successful import: redirect target for plain posts, JSON for XHR."
    target = target or f"/read/{book_id}/page/1"
    if _form_post_is_xhr():
        return jsonify({"ok": True, "redirect": target})
    return redirect(target, 302)


def _import_mp3_audio():
    "Create an audio book from an uploaded file OR an online URL, plus subtitles."
    mp3_file = request.files.get("mp3_file")
    mp3_url = (request.form.get("mp3_url") or "").strip()
    srt_file = request.files.get("srt_file")
    srt_url = (request.form.get("mp3_srt_url") or "").strip()
    tags = _parse_tagify_tags(request.form.get("mp3_tag", ""))
    language_id = request.form.get("language_id")
    title = (request.form.get("mp3_title") or "").strip()

    # --- Audio source: an uploaded file OR an online URL. ---
    audio_filename = None
    media_url = None
    source_uri = None
    if mp3_file and mp3_file.filename:
        fname = (mp3_file.filename or "").lower()
        ext = os.path.splitext(fname)[1].lstrip(".")
        if ext not in ALLOWED_AUDIO_EXTENSIONS:
            return _import_form_failure(AUDIO_VALIDATION_MSG)
        source_uri = mp3_file.filename
        if not title:
            base = mp3_file.filename or "MP3 audio"
            title = ".".join(base.split(".")[:-1]) or base
    elif mp3_url:
        audio_filename, media_url = _resolve_remote_media(mp3_url)
        source_uri = mp3_url
        if not title:
            base = os.path.basename(urllib.parse.urlparse(mp3_url).path)
            title = base or "MP3 audio"
    else:
        return _import_form_failure(
            t("Please provide an audio file (upload or an online URL).")
        )

    # --- Subtitles: an uploaded file OR an online subtitle URL. ---
    try:
        if srt_file and srt_file.filename:
            text, cues_json = parse_subtitle_file(srt_file.filename, srt_file.stream)
        elif srt_url:
            text, cues_json = parse_subtitle_from_url(srt_url)
        else:
            text, cues_json = "", None
    except BookImportException as e:
        return _import_form_failure(e.message)
    except Exception as e:  # pylint: disable=broad-except
        return _import_form_failure(
            t("Could not parse subtitle") + f" (error: {str(e)})"
        )

    if not (text and text.strip()):
        return _import_form_failure(
            t(
                "Please provide subtitles (upload a file or an online URL), or tick "
                "Auto-transcribe to generate them from the audio."
            )
        )

    title = title[:200]

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = title
    b.source_uri = source_uri
    b.text = text
    b.srt_data = cues_json
    b.book_type = "mp3"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        if mp3_file and mp3_file.filename:
            b.audio_stream = mp3_file.stream
            b.audio_stream_filename = mp3_file.filename
        elif audio_filename:
            b.audio_filename = audio_filename
        elif media_url:
            b.media_url = media_url
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        return _import_form_failure(e.message)
    return _import_form_success(book.id)


def _sensevoice_language_ids():
    """
    IDs of the active selectable languages SenseVoice can transcribe
    (zh / yue / en / ja / ko), for the mp3 import form's model default.
    """
    try:
        from lute.book import sensevoice

        return [
            lang.id
            for lang in db.session.query(Language)
            .filter(Language.is_active == True)  # noqa: E712
            .all()
            if lang.is_supported and sensevoice.lang_code_for(lang) is not None
        ]
    except Exception:  # pylint: disable=broad-except
        return []


def _import_netease_music():
    """
    Create a NetEase Cloud Music book from a song URL.

    The song's audio (320 kbps mp3) is downloaded and stored locally,
    and its LRC lyrics become the book text plus the player cue timing.
    """
    url = request.form.get("netease_url", "").strip()
    tags = _parse_tagify_tags(request.form.get("netease_tag", ""))
    language_id = request.form.get("language_id")

    song_id = netease_song_id(url)
    if song_id is None:
        flash(t("Please enter a valid NetEase Cloud Music song URL."), "notice")
        return redirect("/book/import_webpage", 302)

    if not language_id:
        flash(t("Please choose a language."), "notice")
        return redirect("/book/import_webpage", 302)

    try:
        title = netease_song_title(song_id)
        audio_url = netease_audio_url(song_id)
        lrc_content = netease_lyric_content(song_id)
        text, cues_json = parse_subtitle_content(lrc_content, ext=".lrc")
    except BookImportException as e:
        flash(e.message, "notice")
        return redirect("/book/import_webpage", 302)

    if not (text and text.strip()):
        flash(t("The song's lyrics contain no text."), "notice")
        return redirect("/book/import_webpage", 302)

    try:
        audio_filename = download_url_to_file(
            audio_url,
            current_app.env_config.useraudiopath,
            max_bytes=NETEASE_MAX_AUDIO_BYTES,
        )
    except BookImportException as e:
        flash(
            e.message
            + "  "
            + t(
                "The song's audio could not be stored -- try "
                "downloading it manually and importing it as an MP3 book."
            ),
            "notice",
        )
        return redirect("/book/import_webpage", 302)

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = title[:200]
    b.source_uri = url
    b.text = text
    b.srt_data = cues_json
    b.audio_filename = audio_filename
    b.book_type = "netease"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        flash(e.message, "notice")
        return redirect("/book/import_webpage", 302)
    return redirect(f"/read/{book.id}/page/1", 302)


def _import_online_video():
    """
    Create an online video book.

    The media is either an uploaded video file or an online video URL
    (< 20 MB is downloaded and stored locally).  The subtitles are
    either an uploaded file or an online subtitle URL (srt/vtt/txt), and
    are always downloaded to local.  Playback uses the unified media
    player (HTML5 <video>) with the subtitle cues, like the MP3 reader.
    """
    video_file = request.files.get("video_file")
    video_url = (request.form.get("video_url") or "").strip()
    srt_file = request.files.get("video_srt_file")
    srt_url = (request.form.get("video_srt_url") or "").strip()
    tags = _parse_tagify_tags(request.form.get("video_tag", ""))
    language_id = request.form.get("language_id")
    title = (request.form.get("video_title") or "").strip()

    # --- Subtitles: uploaded file OR online subtitle URL (always local). ---
    try:
        if srt_file and srt_file.filename:
            text, cues_json = parse_subtitle_file(srt_file.filename, srt_file.stream)
        elif srt_url:
            text, cues_json = parse_subtitle_from_url(srt_url)
        else:
            text, cues_json = "", None
    except BookImportException as e:
        return _import_form_failure(e.message)
    except Exception as e:  # pylint: disable=broad-except
        return _import_form_failure(
            t("Could not parse subtitle") + f" (error: {str(e)})"
        )

    if not (text and text.strip()):
        return _import_form_failure(
            t(
                "Please provide subtitles (upload a file or an online URL), or tick "
                "Auto-transcribe to generate them from the video."
            )
        )

    # --- Media: uploaded video file OR online video URL. ---
    source_uri = None
    audio_filename = None
    media_url = None
    svc = BookService()
    if video_file and video_file.filename:
        fname = (video_file.filename or "").lower()
        ext = os.path.splitext(fname)[1].lstrip(".")
        if ext not in ALLOWED_VIDEO_EXTENSIONS:
            return _import_form_failure(VIDEO_VALIDATION_MSG)
        audio_filename = svc.save_audio_file(video_file)
        source_uri = video_file.filename
        if not title:
            title = ".".join(video_file.filename.split(".")[:-1]) or video_file.filename
    elif video_url:
        audio_filename, media_url = _resolve_remote_media(video_url)
        source_uri = video_url
        if not title:
            base = os.path.basename(urllib.parse.urlparse(video_url).path)
            title = base or "Online video"
    else:
        return _import_form_failure(
            t("Please provide a video (upload a file or an online URL).")
        )

    title = title[:200]

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = title
    b.source_uri = source_uri
    b.text = text
    b.srt_data = cues_json
    b.book_type = "video"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"
    if audio_filename:
        b.audio_filename = audio_filename
    if media_url:
        b.media_url = media_url

    try:
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        return _import_form_failure(e.message)
    return _import_form_success(book.id)


def _find_book(bookid):
    "Find book from db."
    br = BookRepository(db.session)
    return br.find(bookid)


def _import_mokuro_manga():
    "Create a Mokuro manga book from an uploaded .zip/.cbz archive."
    manga_file = request.files.get("manga_file")
    tags = _parse_tagify_tags(request.form.get("manga_tag", ""))
    language_id = request.form.get("language_id")
    title = (request.form.get("manga_title") or "").strip()

    if manga_file is None or manga_file.filename == "":
        return _import_form_failure(
            t("Please upload a Mokuro manga archive (.zip or .cbz).")
        )

    fname = (manga_file.filename or "").lower()
    if not fname.endswith((".zip", ".cbz")):
        return _import_form_failure(
            t("Please upload a valid Mokuro manga archive (.zip or .cbz).")
        )

    if not title:
        base = manga_file.filename or "Mokuro manga"
        title = ".".join(base.split(".")[:-1]) or base
    title = title[:200]

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = title
    b.source_uri = manga_file.filename
    b.book_type = "manga"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        b.manga_stream = manga_file.stream
        b.manga_stream_filename = manga_file.filename
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        return _import_form_failure(e.message)
    return _import_form_success(book.id)


def _import_pdf():
    "Create a PDF book from an uploaded .pdf file."
    pdf_file = request.files.get("pdf_file")
    tags = _parse_tagify_tags(request.form.get("pdf_tag", ""))
    language_id = request.form.get("language_id")
    title = (request.form.get("pdf_title") or "").strip()

    if pdf_file is None or pdf_file.filename == "":
        flash(t("Please upload a PDF file."), "notice")
        return redirect("/book/import_webpage", 302)

    fname = (pdf_file.filename or "").lower()
    if not fname.endswith(".pdf"):
        flash(t("Please upload a valid PDF file (.pdf)."), "notice")
        return redirect("/book/import_webpage", 302)

    if not title:
        base = pdf_file.filename or "PDF book"
        title = ".".join(base.split(".")[:-1]) or base
    title = title[:200]

    b = Book()
    b.language_id = int(language_id) if language_id else None
    b.title = title
    b.source_uri = pdf_file.filename
    b.book_type = "pdf"
    b.book_tags = tags
    b.threshold_page_tokens = 250
    b.split_by = "paragraphs"

    svc = BookService()
    try:
        b.pdf_stream = pdf_file.stream
        b.pdf_stream_filename = pdf_file.filename
        book = svc.import_book(b, db.session)
    except BookImportException as e:
        flash(e.message, "notice")
        return redirect("/book/import_webpage", 302)
    return redirect(f"/read/{book.id}/page/1", 302)


@bp.route("/import/epub/preview", methods=["POST"])
def import_epub_preview():
    """
    Parse an uploaded EPUB / Kindle e-book and return metadata and chapter titles.

    This is the "preview and confirm" step: nothing is written to the
    database; the client re-uploads the file on confirmation.
    """
    ebook_file = _ebook_file_from_request()
    if ebook_file is None:
        return jsonify({"success": False, "error": t(_EBOOK_UPLOAD_ERROR)})
    try:
        raw = read_ebook_bytes(ebook_file.filename, ebook_file.stream)
        data = parse_epub(BytesIO(raw))
    except BookImportException as e:
        return jsonify({"success": False, "error": e.message})
    return jsonify(
        {
            "success": True,
            "title": data.title,
            "author": data.author,
            "chapters": [{"index": c.index, "title": c.title} for c in data.chapters],
        }
    )


@bp.route("/import/epub", methods=["POST"])
def import_epub():
    """
    Create one book per chapter from the uploaded EPUB / Kindle e-book.

    Used by the preview flow (JSON response); the client re-uploads the
    file along with the selected chapter indices.
    """
    ebook_file = _ebook_file_from_request()
    if ebook_file is None:
        return jsonify({"success": False, "error": t(_EBOOK_UPLOAD_ERROR)})
    language_id = language_id_from(request.form.get("language_id"))
    if language_id is None:
        return jsonify({"success": False, "error": t("Please select a language.")})
    tags = _parse_tagify_tags(request.form.get("epub_tag", ""))
    title = (request.form.get("epub_title") or "").strip()
    selected = selected_chapter_indices(request.form.get("chapters"))
    reader_mode = _truthy_form_value(request.form.get("epub_reader_mode"))
    try:
        imported, failed, book_title, last_error = import_epub_chapters(
            ebook_file, title, language_id, tags, selected, reader_mode
        )
    except BookImportException as e:
        return jsonify({"success": False, "error": e.message})
    if imported == 0:
        msg = t("No chapters were imported.")
        if last_error:
            msg += " " + t("Last error") + f": {last_error}"
        return jsonify({"success": False, "error": msg})
    return jsonify(
        {
            "success": True,
            "imported": imported,
            "failed": failed,
            "series_tag": book_title,
            # The overview must be scoped to this book's language: the
            # tag text alone can be shared by several languages.
            "language_id": language_id,
        }
    )


def _import_epub_direct():
    "Form-post EPUB / Kindle import: create books for all chapters, then redirect."
    ebook_file = _ebook_file_from_request()
    if ebook_file is None:
        flash(t(_EBOOK_UPLOAD_ERROR), "notice")
        return redirect("/book/import_webpage", 302)
    language_id = language_id_from(request.form.get("language_id"))
    if language_id is None:
        flash(t("Please select a language."), "notice")
        return redirect("/book/import_webpage", 302)
    tags = _parse_tagify_tags(request.form.get("epub_tag", ""))
    title = (request.form.get("epub_title") or "").strip()
    reader_mode = _truthy_form_value(request.form.get("epub_reader_mode"))
    try:
        imported, failed, book_title, last_error = import_epub_chapters(
            ebook_file, title, language_id, tags, None, reader_mode
        )
    except BookImportException as e:
        flash(e.message, "notice")
        return redirect("/book/import_webpage", 302)
    if imported == 0:
        msg = t("No chapters were imported.")
        if last_error:
            msg += " " + t("Last error") + f": {last_error}"
        flash(msg, "notice")
        return redirect("/book/import_webpage", 302)
    if failed:
        flash(f"{failed} chapter(s) could not be imported.", "notice")
    return redirect(f"/book/series/{urllib.parse.quote(book_title)}", 302)


_EBOOK_EXTENSIONS = (".epub",) + KINDLE_EXTENSIONS
_EBOOK_UPLOAD_ERROR = "Please upload a valid EPUB, MOBI or AZW3 file."


def _ebook_file_from_request():
    "Get the uploaded e-book file field, or None when missing/invalid."
    f = request.files.get("epub_file")
    if f is None or f.filename == "":
        return None
    name = (f.filename or "").lower()
    if not name.endswith(_EBOOK_EXTENSIONS):
        return None
    return f


def _truthy_form_value(raw):
    "True for the values an HTML checkbox submits when it is checked."
    return (raw or "").strip().lower() in ("1", "on", "true", "yes")


@bp.route("/archive/<int:bookid>", methods=["POST"])
def archive(bookid):
    "Archive a book."
    b = _find_book(bookid)
    b.archived = True
    db.session.add(b)
    db.session.commit()
    return redirect("/", 302)


@bp.route("/unarchive/<int:bookid>", methods=["POST"])
def unarchive(bookid):
    "Archive a book."
    b = _find_book(bookid)
    b.archived = False
    db.session.add(b)
    db.session.commit()
    return redirect("/", 302)


@bp.route("/delete/<int:bookid>", methods=["POST"])
def delete(bookid):
    "Archive a book."
    b = _find_book(bookid)
    db.session.delete(b)
    db.session.commit()
    return redirect(_action_return_target(), 302)


def _action_return_target():
    "Return the page to go back to after an action; default to home."
    nxt = request.form.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return "/"


@bp.route("/delete_series/<tagtext>", methods=["POST"])
def delete_series(tagtext):
    "Delete every book carrying the given series tag."
    books = (
        db.session.query(DBBook)
        .join(DBBook.book_tags)
        .filter(BookTag.text == tagtext)
        .all()
    )
    for b in books:
        db.session.delete(b)
    db.session.commit()
    flash(f'Deleted {len(books)} book(s) in series "{tagtext}"', "notice")
    return redirect("/", 302)


@bp.route("/table_stats/<int:bookid>", methods=["GET"])
def table_stats(bookid):
    "Get the stats, return ajax."
    b = _find_book(bookid)
    if b is None or b.language is None:
        # Playwright tests were sometimes passing an id that didn't exist ...
        # I believe this is due to page caching, i.e. the book listing
        # is showing books and IDs that no longer exist after cache reset.
        # TODO fix_hack: get rid of this hack.
        return jsonify({})
    svc = StatsService(db.session)
    stats = svc.get_stats(b)
    return jsonify(_stats_to_dict(stats))


def _stats_to_dict(stats):
    "Convert a BookStats object to the dict shape expected by the frontend."
    label, color, description = get_difficulty_label(stats.new_word_percent)
    return {
        "distinctterms": stats.distinctterms,
        "distinctunknowns": stats.distinctunknowns,
        "unknownpercent": stats.unknownpercent,
        "new_word_percent": stats.new_word_percent,
        "difficulty_label": label,
        "difficulty_color": color,
        "difficulty_description": description,
        "status_distribution": stats.status_distribution,
    }


@bp.route("/table_stats", methods=["POST"])
def table_stats_batch():
    """
    Get stats for a batch of books in one request.

    The frontend book listing previously issued one /table_stats/<id>
    request per visible row (25+ requests per page). This batches those
    into a single request to reduce DB connection-pool pressure and load.

    Defensive: roll back any broken session state (e.g. PendingRollbackError
    from a previous failed flush) before processing, so that subsequent
    queries like _find_book don't 500 the entire batch.
    """
    data = request.get_json(silent=True) or {}
    book_ids = data.get("book_ids") or []
    svc = StatsService(db.session)
    ret = {}
    for book_id in book_ids:
        try:
            b = _find_book(book_id)
        except Exception:  # noqa: BLE001
            db.session.rollback()
            continue
        if b is None or b.language is None:
            continue
        try:
            stats = svc.get_stats(b)
        except Exception:  # noqa: BLE001 - one bad book shouldn't fail the batch
            db.session.rollback()
            continue
        ret[book_id] = _stats_to_dict(stats)
    return jsonify(ret)
