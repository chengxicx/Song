"""
Runtime bundles for vendored / first-party static assets.

base.html used to reference each vendor file and first-party base script
individually (20+ separate requests, mostly deferred but still one round
trip each over a slow link).  These bundles concatenate groups of files
in their load order and serve them with a content hash in the URL and a
year-long immutable Cache-Control, the same contract as vstatic().

The bundle is built on demand and cached in memory; the cache entry is
invalidated as soon as any source file's (mtime, size) changes, so
editing a source file busts the URL automatically -- no manual version
bump, and no generated copies checked into the repo.

Bundle URLs use /bundles/<name>.<ext>?v=<hash>, which is proxied to Flask
in production (it is NOT under /static/, which nginx serves from disk).

CSS relative url(...) references are rewritten to /static/... because
the concatenated stylesheet no longer lives next to its source files.
"""

import hashlib
import os
import posixpath
import re
import threading

# type -> extension / content type.
_TYPES = {
    "js": ("js", "application/javascript; charset=utf-8"),
    "css": ("css", "text/css; charset=utf-8"),
}

# Load order is significant: it mirrors the order base.html used before
# bundling (jQuery stays a separate parser-blocking file because several
# pages run top-level $() code at parse time).
BUNDLES = {
    # Reading pages: trimmed set (no Tagify / DataTables / jeditable).
    "vendor-reading-js": {
        "type": "js",
        "files": [
            "vendor/jquery/jquery.scrollTo.min.js",
            "vendor/jquery/jquery-ui.min.js",
            "vendor/jquery/jquery.hoverIntent.js",
            "vendor/htmx/htmx.min.js",
            "vendor/alpine/alpine.min.js",
        ],
    },
    # All non-reading pages.
    "vendor-js": {
        "type": "js",
        "files": [
            "vendor/jquery/jquery.scrollTo.min.js",
            "vendor/jquery/jquery-ui.min.js",
            "vendor/jquery/jquery.jeditable.mini.js",
            "vendor/tagify/tagify.min.js",
            "vendor/tagify/tagify.polyfills.min.js",
            "vendor/datatables/datatables.min.js",
            "vendor/datatables/datatables.button.download.js",
            "vendor/jquery/jquery.hoverIntent.js",
            "vendor/htmx/htmx.min.js",
            "vendor/alpine/alpine.min.js",
        ],
    },
    # Lute's own base scripts, in the order base.html deferred them.
    "lute-base-js": {
        "type": "js",
        "files": [
            "js/lute-hotkey-utils.js",
            "js/lute-popups.js",
            "js/lute.js",
            "js/lute-tooltip.js",
            "js/lute-cursor.js",
            "js/lute-touch.js",
            "js/lute-commands.js",
            "js/lute-anki.js",
            "js/lute-review.js",
        ],
    },
    # Core stylesheets (all pages, including the reading page).
    "core-css": {
        "type": "css",
        "files": [
            "vendor/jquery/jquery-ui.css",
            "css/styles.css",
            "css/player-styles.css",
            "css/review.css",
        ],
    },
    # Listing-only vendor styles; loaded before core-css so styles.css and
    # the tagify/datatables overrides keep their original cascade order.
    "listing-css": {
        "type": "css",
        "files": [
            "vendor/tagify/tagify.css",
            "vendor/tagify/tagify_overrides.css",
            "vendor/datatables/datatables.min.css",
        ],
    },
}

_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""")
_CSS_CHARSET_RE = re.compile(r"""^\s*@charset\s+["'][^"']+["']\s*;\s*""", re.IGNORECASE)
_ABSOLUTE_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|/)", re.IGNORECASE)

_cache = {}
_cache_lock = threading.Lock()


def _rewrite_css_urls(css_text, relpath):
    "Make relative url(...) resolve against the original file's folder."
    source_dir = posixpath.dirname(relpath)

    def repl(match):
        value = match.group(2).strip()
        if not value or _ABSOLUTE_RE.match(value):
            return match.group(0)
        path, sep, suffix = value.partition("#")
        path, qsep, query = path.partition("?")
        resolved = posixpath.normpath(posixpath.join(source_dir, path))
        return f'url("/static/{resolved}{qsep}{query}{sep}{suffix}")'

    return _CSS_URL_RE.sub(repl, css_text)


def _build_content(static_folder, name):
    spec = BUNDLES[name]
    kind = spec["type"]
    chunks = []
    for rel in spec["files"]:
        path = os.path.join(static_folder, rel)
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        if kind == "css":
            # A mid-file @charset is invalid; the response declares UTF-8
            # via Content-Type, so drop the per-file directives.
            text = _CSS_CHARSET_RE.sub("", text, count=1)
            text = _rewrite_css_urls(text, rel)
        if not text.endswith("\n"):
            text += "\n"
        if kind == "js":
            # A leading `;` after the newline prevents ASI hazards between
            # concatenated files (e.g. `})()` followed by `(`).
            chunks.append(f"/* ---- {rel} ---- */\n{text.rstrip()}\n;\n")
        else:
            chunks.append(f"/* ---- {rel} ---- */\n{text.rstrip()}\n")
    return "".join(chunks).encode("utf-8")


def _signature(static_folder, files):
    sig = []
    for rel in files:
        st = os.stat(os.path.join(static_folder, rel))
        sig.append((rel, st.st_mtime_ns, st.st_size))
    return tuple(sig)


def get_bundle(static_folder, name):
    """
    Return {"content": bytes, "content_type": str, "ext": str,
    "version": str} for a bundle, or None if the name is unknown or
    any source file is missing.

    Rebuilds when any source file's mtime/size changes.
    """
    spec = BUNDLES.get(name)
    if spec is None:
        return None
    if not static_folder:
        return None
    key = (os.path.abspath(static_folder), name)
    try:
        signature = _signature(static_folder, spec["files"])
    except OSError:
        return None
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    content = _build_content(static_folder, name)
    version = hashlib.sha1(content).hexdigest()[:10]
    ext, content_type = _TYPES[spec["type"]]
    result = {
        "content": content,
        "content_type": content_type,
        "ext": ext,
        "version": version,
    }
    with _cache_lock:
        _cache[key] = (signature, result)
    return result


def bundle_url(static_folder, name):
    """
    Versioned URL for a bundle, e.g. /bundles/core-css.css?v=<hash>.
    Raises KeyError for an unknown bundle name (template bug).

    A known bundle whose source files are missing (e.g. the app's
    static_folder has been pointed at a scratch directory) gets a
    placeholder ?v=0 URL rather than an exception, so rendering a page
    never blows up on a missing asset -- same contract as vstatic().
    """
    spec = BUNDLES.get(name)
    if spec is None:
        raise KeyError(f"unknown asset bundle: {name}")
    bundle = get_bundle(static_folder, name)
    if bundle is None:
        ext = _TYPES[spec["type"]][0]
        return f"/bundles/{name}.{ext}?v=0"
    return f"/bundles/{name}.{bundle['ext']}?v={bundle['version']}"
