"""
Book create/edit forms.
"""

import json
from flask import request
from wtforms import (
    StringField,
    SelectField,
    TextAreaField,
    IntegerField,
    HiddenField,
    SelectMultipleField,
)
from wtforms import ValidationError
from wtforms.validators import DataRequired, Length, NumberRange
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileAllowed
from wtforms.widgets import ListWidget, CheckboxInput

from lute.book.types import selectable_type_choices, subtitle_book_types
from lute.i18n import lazy_t

# Global configuration for allowed audio files
ALLOWED_AUDIO_EXTENSIONS = [
    "mp3",
    "m4a",
    "m4b",
    "wav",
    "ogg",
    "opus",
    "aac",
    "flac",
    "webm",
]
AUDIO_VALIDATION_MSG = (
    f"Please upload a valid audio file ({', '.join(ALLOWED_AUDIO_EXTENSIONS)})"
)

# Global configuration for allowed video files (the "Online video" book
# type: the file is stored like audio and played by the HTML5 <video>
# backend of the unified media player).
ALLOWED_VIDEO_EXTENSIONS = [
    "mp4",
    "webm",
    "mov",
    "ogv",
    "ogg",
    "m4v",
]
VIDEO_VALIDATION_MSG = (
    f"Please upload a valid video file ({', '.join(ALLOWED_VIDEO_EXTENSIONS)})"
)

# The edit form's media field replaces the stored file for any media
# book type (audio for mp3 / netease, a video for "Online video"), so it
# accepts both whitelists (deduped -- webm and ogg are in both).
ALLOWED_MEDIA_EXTENSIONS = list(
    dict.fromkeys(ALLOWED_AUDIO_EXTENSIONS + ALLOWED_VIDEO_EXTENSIONS)
)
MEDIA_VALIDATION_MSG = (
    "Please upload a valid audio or video file "
    f"({', '.join(ALLOWED_MEDIA_EXTENSIONS)})"
)

# Decompressed-text formats accepted by the "Text file" upload.
# The Kindle extensions mirror lute.book.kindle_parser.KINDLE_EXTENSIONS
# (kept literal here to avoid importing the parser into the form module).
ALLOWED_TEXT_EXTENSIONS = [
    "txt",
    "epub",
    "mobi",
    "azw",
    "azw3",
    "pdf",
    "srt",
    "vtt",
]
TEXT_VALIDATION_MSG = (
    "Please upload a valid text (txt, epub, mobi, azw3, pdf, srt, vtt)"
)

# Book types whose reading text is generated from subtitles: the text
# field holds the SRT original and the player follows srt_data cues.
# Kept as a module-level name (used by routes too); derived from the
# single book-type registry (lute.book.types).
SUBTITLE_BOOK_TYPES = subtitle_book_types()


def _tag_values(field_data):
    "Convert field data to array."
    ret = []
    if field_data:
        ret = [h["value"] for h in json.loads(field_data)]
    return ret


class NewBookForm(FlaskForm):
    """
    New book.  All fields can be entered.
    """

    language_id = SelectField("Language", coerce=int)

    title = StringField("Title", validators=[DataRequired(), Length(max=255)])

    desc = (
        "Use for short texts, e.g. up to a few thousand words. "
        + 'For longer texts, use the "Text file" below.'
    )
    text = TextAreaField("Text", description=desc)
    textfile = FileField(
        "Text file",
        validators=[
            FileAllowed(
                ALLOWED_TEXT_EXTENSIONS,
                TEXT_VALIDATION_MSG,
            )
        ],
    )
    split_by = SelectField(
        "Split by", choices=[("paragraphs", "Paragraphs"), ("sentences", "Sentences")]
    )
    threshold_page_tokens = IntegerField(
        "Words per page",
        validators=[NumberRange(min=1, max=1500)],
        default=250,
    )
    source_uri = StringField("Text source", validators=[Length(max=1000)])
    audiofile = FileField(
        "Audio file",
        validators=[
            FileAllowed(
                ALLOWED_AUDIO_EXTENSIONS,
                AUDIO_VALIDATION_MSG,
            )
        ],
    )
    book_tags = StringField("Tags")

    def __init__(self, *args, **kwargs):
        "Call the constructor of the superclass (FlaskForm)"
        super().__init__(*args, **kwargs)
        book = kwargs.get("obj")

        def _data(arr):
            "Get data in proper format for tagify."
            return json.dumps([{"value": p} for p in arr])

        self.book_tags.data = _data(book.book_tags)
        if request.method == "POST":
            self.book_tags.data = request.form.get("book_tags", "")

    def populate_obj(self, obj):
        "Call the populate_obj method from the parent class, then mine."
        super().populate_obj(obj)
        obj.book_tags = _tag_values(self.book_tags.data)
        tfd = self.textfile.data
        if tfd:
            obj.text_stream = tfd.stream
            obj.text_stream_filename = tfd.filename
        afd = self.audiofile.data
        if afd:
            obj.audio_stream = afd.stream
            obj.audio_stream_filename = afd.filename

    def validate_language_id(self, field):  # pylint: disable=unused-argument
        "Language must be set."
        if self.language_id.data in (None, 0):
            raise ValidationError("Please select a language")

    def validate_text(self, field):  # pylint: disable=unused-argument
        "Throw if missing text and textfile, or if have both."
        have_text = self.text.data not in ("", None)
        have_textfile = self.textfile.data not in ("", None)
        if have_text and have_textfile:
            raise ValidationError(
                "Both Text and Text file are set, please only specify one"
            )
        if have_text is False and have_textfile is False:
            raise ValidationError("Please specify either Text or Text file")


class EditBookForm(FlaskForm):
    """
    Edit existing book.  Title, source, tags, audio, and text can be changed.
    """

    title = StringField("Title", validators=[DataRequired(), Length(max=255)])
    text = TextAreaField("Text")
    textfile = FileField(
        "Text file",
        validators=[
            FileAllowed(
                ALLOWED_TEXT_EXTENSIONS,
                TEXT_VALIDATION_MSG,
            )
        ],
    )
    split_by = SelectField(
        "Split by", choices=[("paragraphs", "Paragraphs"), ("sentences", "Sentences")]
    )
    threshold_page_tokens = IntegerField(
        "Words per page",
        validators=[NumberRange(min=1, max=1500)],
        default=250,
    )
    source_uri = StringField("Source URI", validators=[Length(max=1000)])
    book_tags = StringField("Tags")
    # The stored media: audio for mp3 / netease books, a video for the
    # "Online video" type.
    audiofile = FileField(
        "Media file",
        validators=[
            FileAllowed(
                ALLOWED_MEDIA_EXTENSIONS,
                MEDIA_VALIDATION_MSG,
            )
        ],
    )

    # YouTube video / Bilibili video / MP3 audio / Online video book fields.
    # Choices come from the single book-type registry (lute.book.types).
    book_type = SelectField("Type", choices=list(selectable_type_choices()))
    youtube_srt = FileField(
        "Subtitle file (SRT / VTT)",
        validators=[
            FileAllowed(
                ["srt", "vtt"],
                "Please upload a valid subtitle file (srt, vtt)",
            )
        ],
    )

    # The current audio_filename can be removed from the current book.
    audio_filename = HiddenField("Audio filename")

    def __init__(self, *args, **kwargs):
        "Call the constructor of the superclass (FlaskForm)"
        super().__init__(*args, **kwargs)
        book = kwargs.get("obj")

        def _data(arr):
            "Get data in proper format for tagify."
            return json.dumps([{"value": p} for p in arr])

        self.book_tags.data = _data(book.book_tags)
        if request.method == "POST":
            self.book_tags.data = request.form.get("book_tags", "")

    def populate_obj(self, obj):
        "Call the populate_obj method from the parent class, then mine."
        super().populate_obj(obj)
        obj.book_tags = _tag_values(self.book_tags.data)

        # If the type was changed away from youtube/bilibili/mp3/video,
        # clear the subtitle data.
        if obj.book_type not in SUBTITLE_BOOK_TYPES:
            obj.srt_data = None
            obj.video_current_pos = None

        # A subtitle book's text is owned by its SRT data, so a stray
        # "Text file" upload must be ignored: the field is hidden for
        # these types, but a file picked while the book was a Text type
        # stays attached to the (now hidden) input when the type is
        # switched.  Letting it through would overwrite book.text with
        # the file's content after _parse_youtube_subtitles has already
        # reparsed the cues, desyncing text and player timings.
        tfd = self.textfile.data
        if tfd and obj.book_type not in SUBTITLE_BOOK_TYPES:
            obj.text_stream = tfd.stream
            obj.text_stream_filename = tfd.filename

        afd = self.audiofile.data
        if afd:
            obj.audio_stream = afd.stream
            obj.audio_stream_filename = afd.filename
            obj.audio_bookmarks = None
            obj.audio_current_pos = None

        if obj.book_type in SUBTITLE_BOOK_TYPES:
            self._parse_youtube_subtitles(obj)

    def _parse_youtube_subtitles(self, obj):
        """
        Parse subtitle data for a youtube, bilibili, or mp3 book.

        Precedence: an uploaded youtube_srt file wins over the SRT text
        in the text field.  The text field holds the SRT original (with
        timestamps), so it can be edited directly; it is parsed back
        into cues on save.
        """
        from lute.book.service import (  # pylint: disable=import-outside-toplevel, cyclic-import
            parse_subtitle_file,
            parse_subtitle_content,
            BookImportException,
        )

        try:
            yfd = self.youtube_srt.data
            if yfd:
                # Re-parse the subtitle file, updating both the book
                # text (for reading) and the cue timing data (for the
                # player).
                text, cues_json = parse_subtitle_file(
                    yfd.filename,
                    yfd.stream,
                )
                obj.text = text
                obj.srt_data = cues_json
                return

            srt_text = (self.text.data or "").strip()
            if "-->" not in srt_text:
                # A YouTube book can exist without subtitles (the import
                # page's "no subtitles" option), and saving only its
                # title/tags must not demand subtitle text.  As soon as
                # the book has cues, or the user typed something, the
                # SRT check applies again.
                if obj.book_type == "youtube" and not srt_text and not obj.cues:
                    return
                raise BookImportException(
                    "The subtitle text must be SRT formatted with "
                    "timestamps, e.g. '00:00:01,000 --> 00:00:04,200'."
                )
            text, cues_json = parse_subtitle_content(
                srt_text,
                ext=".srt",
            )
            obj.text = text
            obj.srt_data = cues_json
        except BookImportException:
            raise
        except Exception as e:  # pylint: disable=broad-except
            raise BookImportException(
                f"Could not parse subtitle data: {e}", cause=e
            ) from e


class MangaEditForm(FlaskForm):
    """
    Edit a Mokuro manga book.

    Manga books have no text to edit: title and tags are edited in
    place, and an uploaded archive is re-imported over the book
    (replacing its images, pages and mokuro data).
    """

    title = StringField("Title", validators=[DataRequired(), Length(max=255)])
    book_tags = StringField("Tags")
    manga_file = FileField(
        "Replace archive",
        validators=[
            FileAllowed(
                ["zip", "cbz"],
                "Please upload a valid Mokuro manga archive (.zip or .cbz).",
            )
        ],
    )

    def __init__(self, *args, **kwargs):
        "Call the constructor of the superclass (FlaskForm)"
        super().__init__(*args, **kwargs)
        book = kwargs.get("obj")

        def _data(arr):
            "Get data in proper format for tagify."
            return json.dumps([{"value": p} for p in arr])

        self.book_tags.data = _data(book.book_tags)
        if request.method == "POST":
            self.book_tags.data = request.form.get("book_tags", "")


class BookSettingsForm(FlaskForm):
    """
    Book listing behaviour (home page series aggregation).

    book_series_tags is stored comma-separated in the settings table;
    choices are filled in by the route from the existing book tags.
    """

    book_series_tags = SelectMultipleField(
        lazy_t("Book Sets tags"),
        choices=[],
        widget=ListWidget(prefix_label=False),
        option_widget=CheckboxInput(),
    )
