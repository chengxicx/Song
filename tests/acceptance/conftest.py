"""
Acceptance test fixtures and step definitions.

Fixtures used in most or all tests:
_environment_check: ensures site is up
chromebrowser: creates a properly configured browser
luteclient: WIPES THE DB and provides helpful wrappers
"""

import os
import re
import tempfile
import time
import yaml
import requests

import pytest
from pytest_bdd import given, when, then, parsers
from playwright.sync_api import expect, sync_playwright
from tests.acceptance.lute_test_client import LuteTestClient


# The browser context's default timeout is 4s (set below), which is tuned for
# assertions.  Waiting for a navigation the app has already started is a
# readiness wait, not a check, so it gets a wider cap -- the same reasoning as
# LuteTestClient.wait_reading_ready.
_NAV_TIMEOUT = 10000


def pytest_addoption(parser):
    """
    Command-line args for pytest runs.
    """
    parser.addoption("--port", action="store", type=int, help="Specify the port number")
    parser.addoption("--headless", action="store_true", help="Run the test as headless")
    parser.addoption("--mobile", action="store_true", help="Run tests tagged @mobile")


@pytest.fixture(name="_environment_check", scope="session")
def fixture_env_check(request):
    """
    Sanity check that the site is up, port is set.
    """
    useport = request.config.getoption("--port")
    if useport is None:
        # Need to specify the port, e.g.
        # pytest tests/acceptance --port=1234
        # Acceptance tests run using 'inv accept' sort this out automatically.
        pytest.exit("--port not set")

    # Try connecting a few times.
    success = False
    max_attempts = 5
    curr_attempt = 0
    url = f"http://localhost:{useport}/"

    while curr_attempt < max_attempts and not success:
        curr_attempt += 1
        try:
            requests.get(url, timeout=10)
            success = True
        except requests.exceptions.ConnectionError:
            time.sleep(5)

    if not success:
        msg = f"Unable to reach {url} after {curr_attempt} tries ... "
        msg += "is it running?  Use inv accept to auto-start it."
        pytest.exit(msg)
        print()
    else:
        print(f"Connected successfully after {curr_attempt} tries")


@pytest.fixture(name="chromebrowser", scope="session")
def session_chrome_browser(request, _environment_check):
    """
    Create a chrome browser.
    """
    headless = request.config.getoption("--headless")

    playwright = sync_playwright().start()

    # A cold browser start easily blows past 4s on a loaded or sandboxed
    # machine, and the fixture is session-scoped: when the launch fails
    # every test in the suite fails with it.  A wider cap costs nothing
    # on a warm machine.
    launch_timeout = int(os.environ.get("LUTE_TEST_BROWSER_LAUNCH_TIMEOUT", 20000))
    launch_options = {
        "timeout": launch_timeout,
        "headless": headless,
        # Chromium-specific launch args
        "args": ["--disable-blink-features=AutomationControlled"],
    }

    # Environment overrides, for running the acceptance suite on machines
    # that don't have playwright's bundled chromium (e.g. sandboxed /
    # proxied environments where the download is blocked).
    #
    #   LUTE_TEST_BROWSER_CHANNEL=msedge          use an installed browser
    #   LUTE_TEST_BROWSER_ARGS="--no-proxy-server"
    #
    # Both default to unset, so normal runs and CI are unaffected.
    channel = os.environ.get("LUTE_TEST_BROWSER_CHANNEL")
    if channel:
        launch_options["channel"] = channel

    extra_args = os.environ.get("LUTE_TEST_BROWSER_ARGS", "").split()
    if extra_args:
        launch_options["args"] = launch_options["args"] + extra_args

    browser = playwright.chromium.launch(**launch_options)

    # Device emulation
    context_kwargs = {"viewport": {"width": 1920, "height": 1080}}

    mobile = request.config.getoption("--mobile")
    if mobile:
        context_kwargs = playwright.devices["iPhone SE"]
        ### user_agent = " ".join(
        ###     [
        ###         "Mozilla/5.0 (Linux; Android 4.2.1; en-us; Nexus 5 Build/JOP40D)",
        ###         "AppleWebKit/535.19 (KHTML, like Gecko)",
        ###         "Chrome/18.0.1025.166 Mobile Safari/535.19",
        ###     ]
        ### )
        ### context_kwargs.update(
        ###     {
        ###         "user_agent": user_agent,
        ###         "viewport": {"width": 375, "height": 667},  # iPhone SE
        ###         # "device_scale_factor": 2,
        ###         "is_mobile": True,
        ###         "has_touch": True,
        ###     }
        ### )

    context = browser.new_context(**context_kwargs)
    context.set_default_timeout(4000)
    page = context.new_page()

    def fin():
        context.close()
        browser.close()
        playwright.stop()

    request.addfinalizer(fin)

    return page  # This is your "browser" equivalent


@pytest.fixture(name="luteclient")
def fixture_lute_client(request, chromebrowser):
    """
    Start the lute browser.
    """
    useport = request.config.getoption("--port")
    mobile = request.config.getoption("--mobile")
    url = f"http://localhost:{useport}"
    c = LuteTestClient(chromebrowser, url, mobile)
    yield c


@pytest.fixture(name="_restore_jp_parsers")
def fixture_restore_jp_parsers(luteclient):
    "Hack for test: restore the parsers using the dev api."
    yield
    luteclient.change_parser_registry_key(
        "disabled_japanese_sudachi", "japanese_sudachi"
    )
    luteclient.change_parser_registry_key("disabled_japanese", "japanese")


################################
## STEP DEFS


@given("terminate the test")
def terminate_test():
    raise RuntimeError("Test terminated intentionally :wave:")


# Setup


@when(parsers.parse("sleep for {seconds}"))
def _sleep(seconds):
    "Hack helper."
    time.sleep(float(seconds))


@given("a running site")
def given_running_site(luteclient):
    "Sanity check!"
    resp = requests.get(luteclient.home, timeout=5)
    assert resp.status_code == 200, f"{luteclient.home} is up"
    luteclient.visit("/")
    luteclient.clear_book_filter()
    assert "Lute" in luteclient.page.content()


@given("I disable the Japanese parsers")
def disable_japanese_parsers(luteclient, _restore_jp_parsers):
    "Disable both: the language may be on either one."
    luteclient.change_parser_registry_key(
        "japanese_sudachi", "disabled_japanese_sudachi"
    )
    luteclient.change_parser_registry_key("japanese", "disabled_japanese")


@given("I enable the Japanese parsers")
def enable_jp_parsers(luteclient):
    luteclient.change_parser_registry_key(
        "disabled_japanese_sudachi", "japanese_sudachi"
    )
    luteclient.change_parser_registry_key("disabled_japanese", "japanese")


@given("all page start dates are set to null")
def set_txstartdate_to_null(luteclient):
    "Hack data."
    luteclient.set_txstartdate_to_null()


# Browsing


@given(parsers.parse('I visit "{p}"'))
def given_visit(luteclient, p):
    "Go to a page."
    luteclient.visit(p)


@when(parsers.parse('I click the "{linktext}" link'))
def when_click_link_text(luteclient, linktext):
    luteclient.page.click(f'text="{linktext}"')


@then(parsers.parse("the page title is {title}"))
def then_title(luteclient, title):
    assert luteclient.page.title() == title


@then(parsers.parse('the page contains "{text}"'))
def then_page_contains(luteclient, text):
    """
    Poll, rather than reading once.

    This step usually follows a click whose response may still be in
    flight, and page.content() is a single snapshot of the current
    document -- so it failed whenever the response lost that race.
    book.feature's "invalid.vtt" row was the usual victim: the upload is
    rejected server-side and the page re-renders with the message, but
    reading immediately can still see the pre-submit form.  The polling
    itself lives in wait_for_page_text, which edit_language shares for
    exactly the same reason.
    """
    content = luteclient.wait_for_page_text(text)
    assert text in content, f"the page never contained {text!r}"


# Language


@given("demo languages")
def given_demo_langs_loaded(luteclient):
    "Spot check some things exist."
    for s in ["English", "Spanish"]:
        assert s in luteclient.language_ids, f"Check map for {s}"


@given("the demo stories are loaded")
def given_demo_stories_loaded(luteclient):
    "Load the demo stories."
    luteclient.load_demo_stories()
    _sleep(0.2)  # Hack!
    luteclient.visit("/")
    _sleep(0.2)  # Hack!
    luteclient.clear_book_filter()
    _sleep(0.2)  # Hack!


@given("I clear the book filter")
def given_clear_book_filter(luteclient):
    "clear filter."
    luteclient.visit("/")
    luteclient.clear_book_filter()


@given(parsers.parse("I update the {lang} language:\n{content}"))
def given_update_language(luteclient, lang, content):
    "Content is assumed to be yaml."
    updates = yaml.safe_load(content)
    luteclient.edit_language(lang, updates)


# Books


@given(parsers.parse('a {lang} book "{title}" with content:\n{c}'))
def given_book(luteclient, lang, title, c):
    "Make a book."
    luteclient.make_book(title, c, lang)
    _sleep(0.2)  # Hack!


@given(parsers.parse('a {lang} book "{title}" from file {filename}'))
def given_book_from_file(luteclient, lang, title, filename):
    "Book is made from file in sample_files dir."
    thisdir = os.path.dirname(os.path.realpath(__file__))
    fullpath = os.path.join(thisdir, "sample_files", filename)
    luteclient.make_book_from_file(title, fullpath, lang)
    _sleep(0.2)  # Hack!


@given(parsers.parse("a {lang} book from url {url}"))
def given_book_from_url(luteclient, lang, url):
    "Book is made from url in dev_api."
    luteclient.make_book_from_url(url, lang)
    _sleep(0.2)  # Hack!


@given(parsers.parse('the book table loads "{title}"'))
def given_book_table_wait(luteclient, title):
    "The book table is loaded via ajax, so there's a delay."
    # Was _sleep(0.2) + one read of page.content(): the read-once race that
    # wait_for_page_text exists to fix.
    content = luteclient.wait_for_page_text(title)
    assert title in content, f"the book table never showed {title!r}"


@when(parsers.parse('I set the book table filter to "{filt}"'))
def when_set_book_table_filter(luteclient, filt):
    "Set the filter, wait a sec."
    p = luteclient.page
    srch = p.locator(".dt-search input").first
    # The search box is collapsed (width 0) until the magnifier toggle is
    # clicked; Playwright fill() needs a visible element, so expand it first.
    #
    # Wait for the toolbar mover to settle the search box into the top bar
    # first: it relocates .dt-search ~120ms after DataTables creates it, and
    # moving a focused element blurs it -- the blur handler then collapses an
    # empty search box, undoing the toggle click.  With the bundled assets the
    # page load finishes fast enough that the click can land inside that
    # window (seen on CI as Locator.fill: element is not visible).
    p.locator("#top-toolbar-placeholder .dt-search").first.wait_for(
        state="attached", timeout=_NAV_TIMEOUT
    )
    if not srch.is_visible():
        p.locator(".dt-search__toggle").first.click()
    srch.wait_for(state="visible", timeout=_NAV_TIMEOUT)
    srch.fill(filt)
    time.sleep(0.2)


@then(parsers.parse("the book table contains:\n{content}"))
def check_book_table(luteclient, content):
    "Check the table, e.g. content like 'Hola; Spanish; ; 4 (0%);'"
    # The table is rendered by DataTables after an ajax fetch, so a single
    # read can catch it half-built.  This used to be time.sleep(0.2) + one
    # read -- the same read-once race that wait_for_page_text and
    # _assert_settles exist to fix.  On a loaded CI runner it surfaced as
    # test_disabled_data_is_hidden intermittently reporting another test's
    # book.  Poll like the other two do.
    _assert_settles(content, luteclient.get_book_table_content)


def _assert_settles(expected, getter):
    """
    Poll ``getter`` until it matches ``expected``, then assert.

    Steps that read the db directly can race the write they are checking.
    The start date is the worst case: it is set by a
    fire-and-forget browser beacon -- read/index.html
    _updateStartDateIfNeeded posts to /read/update_start_date on
    beforeunload and visibilitychange -- so the write can land just after
    the step that triggered it.  (Read dates come from a synchronous post,
    but reading them right after the click can still outrun the request.)
    check_book_table shares this for the same reason on the DOM side: the
    table is rendered by DataTables after an ajax fetch.
    """
    timeout = float(os.environ.get("LUTE_TEST_READ_TIMEOUT", 15))
    poll_frequency = 0.25
    start_time = time.time()
    actual = getter()
    while actual != expected and time.time() - start_time < timeout:
        time.sleep(poll_frequency)
        actual = getter()
    assert expected == actual


@then(parsers.parse("book pages with start dates are:\n{content}"))
def book_page_start_dates_are(luteclient, content):
    "Start dates come from an async page beacon, so let them land."
    _assert_settles(content, luteclient.get_book_page_start_dates)


@then(parsers.parse("book pages with read dates are:\n{content}"))
def book_page_read_dates_are(luteclient, content):
    "Check the recorded read dates."
    _assert_settles(content, luteclient.get_book_page_read_dates)


# Terms


@given(parsers.parse("a new {lang} term:\n{content}"))
def given_new_term(luteclient, lang, content):
    "The content is assumed to be yaml."
    updates = yaml.safe_load(content)
    luteclient.make_term(lang, updates)


@given(parsers.parse("import term file:\n{content}"))
def import_term_file(luteclient, content):
    "Import the term file."
    luteclient.visit("/")
    luteclient.page.hover("#menu_terms")
    luteclient.page.click("#term_import_index")
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "w") as tmp:
        # do stuff with temp file
        tmp.write(content)
    luteclient.page.set_input_files("#text_file", path)
    luteclient.page.click("#create_terms")
    luteclient.page.click("#update_terms")
    luteclient.page.click("#btnSubmit")


@then(parsers.parse("the term table contains:\n{content}"))
def check_term_table(luteclient, content):
    "Check the table."
    luteclient.visit("/")
    luteclient.page.hover("#menu_terms")
    luteclient.page.click("#term_index")
    time.sleep(0.2)
    if content == "-":
        content = "No data available in table"
    assert content == luteclient.get_term_table_content()


@when("click Export CSV")
def click_export_csv(luteclient):
    "Export the term csv"
    luteclient.page.hover("#term_actions")
    luteclient.page.locator("#term_action_export_csv").click()


@then(parsers.parse("exported CSV file contains:\n{content}"))
def check_exported_file(luteclient, content):
    "Check the exported file, replace all dates with placeholder."
    actual = luteclient.get_temp_file_content("export_terms.csv").strip()
    actual = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "DATE_HERE", actual)
    assert content == actual


# Reading


@then(parsers.parse("the reading pane shows:\n{content}"))
def then_read_content(luteclient, content):
    "Check rendered content."
    c = content.replace("\n", "/")

    # The pane is repopulated by ajax whenever the page or term state
    # changes, so poll until the rendered text settles.
    #
    # Note the re-read _inside_ the loop: the previous version called
    # displayed_text() once, before the loop, and never refreshed it --
    # so the loop only slept, and the assert then ran against that stale
    # pre-wait snapshot.  On a loaded CI runner that surfaced as a
    # different handful of tests failing on every retry, which the
    # nick-fields/retry wrapper in ci.yml only masked.
    #
    # A wider cap is safe: the loop exits as soon as the text matches, so
    # it costs nothing on a warm machine.
    timeout = float(os.environ.get("LUTE_TEST_READ_TIMEOUT", 15))
    poll_frequency = 0.25
    start_time = time.time()
    displayed = luteclient.displayed_text()
    while displayed != c and time.time() - start_time < timeout:
        time.sleep(poll_frequency)
        displayed = luteclient.displayed_text()
    assert c == displayed


@when("I press the TTS player's play button")
def when_press_tts_play(luteclient):
    "Start the TTS player, which reads the page's sentences in order."
    luteclient.start_tts_playback()


@then("the line being read is underlined in the reading text")
def then_playing_line_underlined(luteclient):
    """
    The player's current line is marked in the page text itself.

    The players already show the current line in their subtitle strip and
    highlight it in the transcript; this is the mark in the text the
    reader is actually reading.
    """
    state = luteclient.wait_for_playing_line()
    assert state["text"], f"the marked line has no text: {state}"


@then(parsers.parse('the underlined line shows "{text}"'))
def then_underlined_line_text(luteclient, text):
    """
    The mark is on the line the player is reading, and it is underlined.

    Waits for that line rather than for any mark: a media book's player
    marks the cue at the playhead as soon as it is ready, so "a line is
    marked" is already true before the reader has played anything.
    """
    luteclient.wait_for_playing_line_text(text)


@given(parsers.parse('a {lang} mp3 book "{title}" with subtitles:\n{c}'))
def given_mp3_book(luteclient, lang, title, c):
    """
    A media book: a generated silent audio track plus one subtitle per line.

    A media book's text is its cues' text joined by newlines, so line N of
    the page is cue N -- which is what makes "play line 2" mean something.
    """
    luteclient.make_mp3_book(title, c, lang)


@then("the reading page maps its lines to the subtitle cues")
def then_page_cue_map(luteclient):
    """
    The page hands the player the cue index of each of its lines.

    This is the media path's primary way of finding the line to mark: the
    cue's text is matched against it, and a map that is missing or short
    leaves only the text fallback.  Asserting it here keeps a scenario that
    would otherwise pass on the fallback alone from hiding a broken map.
    """
    state = luteclient.page_cue_map_state()
    assert len(state["map"]) == state["paragraphs"], (
        "every line of the page must be named by the map:"
        f" {len(state['map'])} entries for {state['paragraphs']} lines"
    )


@when(parsers.parse("I play subtitle line {line_number:d} in the media player"))
def when_play_subtitle_line(luteclient, line_number):
    "Play a line from the media player's transcript, as a reader would."
    luteclient.play_subtitle_line(line_number)


@when(parsers.parse("I change the current text content to:\n{content}"))
def when_change_content(luteclient, content):
    "Change the content."
    assert "Reading" in luteclient.page.title(), "sanity check"
    p = luteclient.page
    p.locator("div.hamburger-btn").first.click()
    p.locator("#page-operations-title").click()
    p.locator("#editText").click()
    p.locator("#text").fill(content)
    p.locator("#submit").click()


@when(parsers.parse("I add a page {position} current with content:\n{content}"))
def when_add_page(luteclient, position, content):
    "Add a page."
    assert "Reading" in luteclient.page.title(), "sanity check"
    p = luteclient.page
    p.click("div.hamburger-btn")
    p.click("#page-operations-title")
    assert position in ["before", "after"], "sanity check"
    linkid = (
        "#readmenu_add_page_before"
        if position == "before"
        else "#readmenu_add_page_after"
    )
    p.click(linkid)
    p.fill("#text", content)
    p.click("#submit")
    # #submit is a plain form POST and the server 302s to /read/<id>, so the
    # click has already started a navigation.  The reload() that used to be
    # here raced it and, on CI, hit "Page.reload: Protocol error
    # (Page.reload): Not attached to an active page" -- the whole of
    # test_user_can_add_and_remove_pages, on all three retries.  Wait for that
    # navigation to finish instead of forcing a second load.  (Not
    # wait_for_url: it needs a navigation still to be pending, and by then it
    # may already have landed.)
    p.wait_for_load_state("load", timeout=_NAV_TIMEOUT)


@when(parsers.parse("I go to the {position} page"))
def when_go_to_page(luteclient, position):
    "Go to page."
    assert "Reading" in luteclient.page.title(), "sanity check"
    assert position in ["previous", "next"], "sanity check"

    linkid = "#navPrev" if position == "previous" else "#navNext"
    luteclient.page.click(linkid)
    time.sleep(0.2)  # Assume this is necessary for ajax reload.
    # Don't reload, as it seems to nullify the nav click.
    # b.reload()


@given(parsers.parse("I peek at page {pagenum}"))
def given_peek_at_page(luteclient, pagenum):
    "Peek at a page of the current book."
    currurl = luteclient.page.url
    peekurl = re.sub(r"/page/.*", f"/peek/{pagenum}", currurl)
    luteclient.visit(peekurl)


@when(parsers.parse("I delete the current page"))
def when_delete_current_page(luteclient):
    "Delete the current page."
    assert "Reading" in luteclient.page.title(), "sanity check"
    luteclient.page.click("div.hamburger-btn")
    luteclient.page.click("#page-operations-title")
    luteclient.page.on("dialog", lambda dialog: dialog.accept())
    luteclient.page.click("#readmenu_delete_page")
    # delete_current_page() sets window.location to /read/delete_page/...,
    # which 302s on to /read/<id>/page/<n> -- the same reload()-racing-a-
    # navigation hazard as when_add_page above.
    luteclient.page.wait_for_load_state("load", timeout=_NAV_TIMEOUT)


# Reading, terms


@when(parsers.parse('I click "{word}" and edit the form:\n{content}'))
def when_click_word_edit_form(luteclient, word, content):
    "The content is assumed to be yaml."
    updates = yaml.safe_load(content)
    luteclient.click_word_fill_form(word, updates)


@when(parsers.parse("I edit the bulk edit form:\n{content}"))
def when_post_bulk_edits_while_reading(luteclient, content):
    "The content is assumed to be yaml."
    updates = yaml.safe_load(content)
    luteclient.fill_reading_bulk_edit_form(updates)


@then(parsers.parse('the reading page term form frame contains "{text}"'))
def then_reading_page_term_form_iframe_contains(luteclient, text):
    "Have to get and read the iframe content, it's not in the main browser page."
    # Retry rather than reading the frame's document once: on a failed save
    # the frame is only replaced with the re-rendered form (carrying the
    # validation message) when the POST response arrives, so a single read
    # can still return the *previous* document.  frame_locator() resolves
    # the frame lazily too, which avoids page.frame(name=...) returning
    # None for the instant the frame is navigating.
    expect(
        luteclient.page.frame_locator("#wordframeid").locator("body")
    ).to_contain_text(text)


# Reading, word actions


@when(parsers.parse('I click "{word}"'))
def when_click_word(luteclient, word):
    "Click word."
    luteclient.click_word(word)


@then(parsers.parse('the reading page term form shows term "{text}"'))
def then_reading_page_term_form_iframe_shows_term(luteclient, text):
    "Have to get and read the iframe content, it's not in the main browser page."
    iframe = luteclient.page.frame(name="wordframe")
    time.sleep(0.2)  # Hack, test failing.
    term_field = iframe.locator("#text").first
    zws = "\u200B"
    val = term_field.input_value().replace(zws, "")
    assert val == text, "check field value"


@then("the bulk edit term form is shown")
def then_reading_page_bulk_edit_term_form_is_shown(luteclient):
    "Check content."
    then_reading_page_term_form_iframe_contains(luteclient, "Updating")


@then("the term form is hidden")
def then_reading_page_term_form_is_hidden(luteclient):
    "Set to blankn"
    iframe_element = luteclient.page.locator("#wordframeid").first
    iframe_src = iframe_element.get_attribute("src")
    blanks = ["about:blank", "http://localhost:5001/read/empty", "/read/empty"]
    assert iframe_src in blanks, "Is blank"


@when(parsers.parse("I shift click:\n{words}"))
def shift_click_terms(luteclient, words):
    "Shift-click"
    words = words.split("\n")
    luteclient.shift_click_words(words)


@when(parsers.parse('I shift-drag from "{wstart}" to "{wend}"'))
def shift_drag(luteclient, wstart, wend):
    "shift-drag highlights multiple words, copies to clipboard."
    luteclient.shift_drag(wstart, wend)


@when(parsers.parse('I drag from "{wstart}" to "{wend}"'))
def drag(luteclient, wstart, wend):
    "shift-drag highlights multiple words, copies to clipboard."
    luteclient.drag(wstart, wend)


@when(parsers.parse('I click "{word}" and press hotkey "{hotkey}"'))
def when_click_word_press_hotkey(luteclient, word, hotkey):
    "Click word and press hotkey."
    luteclient.click_word(word)
    luteclient.press_hotkey(hotkey)


@when(parsers.parse('I hover over "{word}"'))
def when_hover(luteclient, word):
    "Hover over a term."
    # This is the only reading-text step that does not go through
    # LuteTestClient.click_word, so it has to do the same readiness wait:
    # hovering before the text has been swapped in finds no words at all.
    luteclient.wait_reading_ready()
    # Filter to visible elements: the hidden TTS transcript duplicates
    # reading text, which would otherwise cause false matches.
    els = luteclient.page.locator(f"text={word} >> visible=true")
    assert els.count() == 1, f'have single "{word}"'
    els.first.hover()


@when(parsers.parse('I press hotkey "{hotkey}"'))
def when_press_hotkey(luteclient, hotkey):
    "Press hotkey."
    luteclient.press_hotkey(hotkey)


@given(parsers.parse('I set hotkey "{hotkey}" to "{value}"'))
def given_set_hotkey(luteclient, hotkey, value):
    "Set a hotkey to be X."
    luteclient.hack_set_hotkey(hotkey, value)


# Reading, paging
#
# The fork deleted the reading footer (and with it `#footerNextPage` and
# `#footerMarkRestAsKnownNextPage`).  Paging now lives in the reading header:
# `#navNext` runs handle_page_done(arrowMarksKnown, 1), i.e. mark the page as
# read and go on -- and it also marks the unknown words of the current screen
# as known when the reading menu's "Mark rest known" toggle is on.  The step
# names are kept so the .feature files stay untouched.


@when(parsers.parse("I click the footer green check"))
def when_click_footer_check(luteclient):
    "Mark this page's unknown words known, then go to the next page."
    luteclient.page.evaluate(
        """() => {
        const cb = document.querySelector('#arrow_marks_known');
        if (cb) {
          cb.checked = true;
          cb.dispatchEvent(new Event('change', { bubbles: true }));
        }
    }"""
    )
    luteclient.page.click("#navNext")
    time.sleep(0.1)  # Leave this, remove and test fails.


@when(parsers.parse("I click the footer next page"))
def when_click_footer_next_page(luteclient):
    "Go to the next page."
    luteclient.page.click("#navNext")
    time.sleep(0.1)  # Leave this, remove and test fails.


# Review session
#
# The runner is client-side too: the page ships an empty shell and
# lute-review.js fills it from POST /review/start, then posts each
# grade.  A card that never renders looks the same as a card with
# nothing due unless you read the live DOM.


@then(parsers.re(r"the review dashboard shows (?P<count>\d+) due cards?"))
def then_review_due_count(luteclient, count):
    luteclient.expect_review_due_count(int(count))


@then(parsers.parse('the review card shows the term "{text}"'))
def then_review_card_term(luteclient, text):
    luteclient.wait_for_review_card()
    state = luteclient.review_session_state()
    assert state["error"] is None, f"the session failed: {state['error']}"
    assert text in (state["question"] or ""), state


@when("I reveal the review answer")
def when_reveal_review_answer(luteclient):
    luteclient.reveal_review_answer()
    state = luteclient.review_session_state()
    assert state["answer_showing"], state
    # Two grades: Again (rating 1) and Good (rating 3).
    assert state["grade_ratings"] == ["1", "3"], state


@when(parsers.parse('I grade the card "{label}"'))
def when_grade_card(luteclient, label):
    ratings = {"Again": 1, "Hard": 2, "Good": 3, "Easy": 4}
    assert label in ratings, f"unknown grade {label!r}"
    luteclient.grade_review_card(ratings[label])


@then("the review session is done")
def then_review_session_done(luteclient):
    expect(luteclient.page.locator("#review_card")).to_contain_text("Session done")


@then("the undo button is available")
def then_undo_available(luteclient):
    state = luteclient.review_session_state()
    assert state["undo_available"], state
    assert state["undo_visible"], state


@then("the undo button is hidden")
def then_undo_hidden(luteclient):
    state = luteclient.review_session_state()
    assert not state["undo_available"], state
    assert not state["undo_visible"], state


@then("the review card offers pronunciation")
def then_review_card_offers_pronunciation(luteclient):
    luteclient.wait_for_review_card()
    state = luteclient.review_session_state()
    assert state["error"] is None, f"the session failed: {state['error']}"
    assert state["speak_button"], f"no speaker button on the card: {state}"
    # A button with no engine behind it is a dead click, and the markup
    # looks identical either way -- tts.js is only loaded by the reading
    # page and this one, so a missing script tag is a real risk.
    assert state["tts_available"], f"tts.js is not on the session page: {state}"


@given("I record what the review session pronounces")
def given_record_review_speech(luteclient):
    luteclient.record_review_speech()


@given("the page has not been interacted with")
def given_page_not_interacted_with(luteclient):
    luteclient.pretend_page_untouched()


@when("I click the speaker on the review card")
def when_click_review_speaker(luteclient):
    assert luteclient.click_review_speaker(), "the card has no speaker button"


@when("I press the space key in the review session")
def when_press_space_in_review(luteclient):
    luteclient.page.keyboard.press("Space")


@when("I click on the review card")
def when_click_review_card(luteclient):
    """
    A click on the card itself, which reveals nothing.

    The card header is inert markup, so this exercises the page's
    first-gesture path (an owed pronunciation is released) without
    touching the reveal button the space key would hit.
    """
    luteclient.page.click("#review_card .rv-card-head")


@when("I turn off the card pronunciation in the review settings")
def when_turn_off_card_pronunciation(luteclient):
    luteclient.set_review_speak_cards(False)


@then(parsers.parse('the term "{text}" is spoken as "{lang}"'))
def then_term_spoken_as(luteclient, text, lang):
    # Exactly one utterance: whichever path spoke, the term must not be
    # said twice over.
    spoken = luteclient.review_spoken()
    assert spoken == [{"text": text, "lang": lang}], (
        f"expected one utterance of {text!r} as {lang}, got {spoken}; "
        f"page state: {luteclient.review_speak_state()}"
    )


@then(parsers.parse('the review session spoke the sentence "{text}"'))
def then_review_spoke_sentence(luteclient, text):
    # Exactly one utterance, and it is the model sentence: the shadowing
    # card's audio is the sentence, not the term.
    spoken = luteclient.review_spoken()
    assert [u["text"] for u in spoken] == [text], (
        f"expected the model sentence {text!r} and nothing else, got "
        f"{spoken}; page state: {luteclient.review_speak_state()}"
    )


@then("nothing was spoken")
def then_nothing_spoken(luteclient):
    spoken = luteclient.review_spoken()
    assert spoken == [], (
        f"the page should have stayed quiet, but said {spoken}; "
        f"page state: {luteclient.review_speak_state()}"
    )


@when("I undo the last grade")
def when_undo_last_grade(luteclient):
    luteclient.undo_last_grade()


# Shadowing review cards
#
# A shadowing card is built by lute-review.js from the /review/start
# payload: the sentence is server-tokenised and the verdicts are painted
# onto those same tokens, so the assertions read the live DOM.  The take
# itself is stubbed (a headless browser has no microphone); the
# stumble -> learning-word post is not, because that loop is the point.


@given("the pages have been read")
def given_pages_have_been_read(luteclient):
    """
    Mark every text as read.

    Shadowing, like cloze, is only admitted for a term that occurs in a
    sentence the user has actually read -- the card reads a real
    sentence, so one has to exist.
    """
    luteclient.mark_all_texts_read()


@given(parsers.parse('I set the review card types to "{types}"'))
def given_set_review_card_types(luteclient, types):
    "Enable exactly these card types, through the real settings form."
    luteclient.set_review_settings(card_types=[t.strip() for t in types.split(",")])


@given(parsers.parse("I set the shadowing cards per day to {count:d}"))
def given_set_shadowing_cap(luteclient, count):
    "Set the per-day shadowing cap through the real settings form."
    luteclient.set_review_settings(max_shadowing_per_day=count)


@given(parsers.parse('the next shadowing take misreads "{word}" and scores {score:d}'))
def given_stub_shadowing_take(luteclient, word, score):
    "Arm the canned take; the next navigation consumes it."
    luteclient.stub_shadowing_take(score=score, miss=[word], heard=f"not {word}")


@then(parsers.parse('the review card is a shadowing card for "{sentence}"'))
def then_shadowing_card_for(luteclient, sentence):
    luteclient.wait_for_review_card()
    state = luteclient.review_session_state()
    assert state["error"] is None, f"the session failed: {state['error']}"
    assert state["badge"] == "Shadowing", state
    # The sentence's spans arrive with the kana readings, so wait for
    # them before reading the tokens back.
    luteclient.wait_for_shadowing_sentence()
    state = luteclient.review_session_state()
    # The tokens are the same word space the take is diffed in, so the
    # sentence on screen and the sentence scored are one string.
    assert state["shadow_tokens"] == sentence, state


@then("the review card offers a recording button")
def then_shadowing_rec_button(luteclient):
    state = luteclient.review_session_state()
    assert state["record_button"], f"no record button on the card: {state}"


@when("I record a shadowing take")
def when_record_shadowing_take(luteclient):
    luteclient.record_shadowing_take()


@then(parsers.parse("the shadowing card shows the score {score:d}"))
def then_shadowing_score(luteclient, score):
    luteclient.wait_for_shadowing_score(score)


@then(parsers.parse('the shadowing card marks the token "{word}" as missed'))
def then_shadowing_token_missed(luteclient, word):
    state = luteclient.shadowing_card_state()
    hit = next((t for t in state["tokens"] if t["text"] == word), None)
    assert hit is not None, f"{word!r} is not on the card: {state}"
    assert "shadow-miss" in hit["classes"], state
    # The verdict says what the take was heard as, which is what makes
    # an ASR mishear distinguishable from a real mistake.
    assert hit["heard"], state


@then(parsers.parse('the shadowing card offers the stumbled word "{word}"'))
def then_shadowing_offers_word(luteclient, word):
    state = luteclient.shadowing_card_state()
    assert word in [c["word"] for c in state["chips"]], state


@when(parsers.parse('I add the stumbled word "{word}"'))
def when_add_stumbled_word(luteclient, word):
    luteclient.add_stumbled_word(word)
    # The click posts and the button reports the outcome in place.
    expect(
        luteclient.page.locator(f'.rv-shadow-add[data-word="{word}"]')
    ).to_have_attribute("title", re.compile(r"added|already learning|known"))


@given(parsers.parse('the word "{word}" is not yet a learning word'))
def given_word_not_learning(luteclient, word):
    status = luteclient.term_status(word)
    assert status is None or status == 0, f"{word!r} is already status {status}"


@then(parsers.parse('the word "{word}" is a learning word'))
def then_word_is_learning(luteclient, word):
    status = luteclient.term_status(word)
    # 1-5 are the learning statuses, and those are exactly what the
    # review queue auto-admits: this is the loop closing.
    assert (
        status is not None and 1 <= status <= 5
    ), f"{word!r} is status {status}, so the queue will not pick it up"


@then(parsers.parse('the shadowing card suggests the grade "{label}"'))
def then_shadowing_suggests(luteclient, label):
    ratings = {"Again": "1", "Hard": "2", "Good": "3", "Easy": "4"}
    assert label in ratings, f"unknown grade {label!r}"
    state = luteclient.shadowing_card_state()
    assert state["suggested_rating"] == ratings[label], state


@then("the review session has nothing to do")
def then_review_nothing_due(luteclient):
    expect(luteclient.page.locator("#review_card")).to_contain_text(
        "Nothing to review right now"
    )


def pytest_collection_modifyitems(config, items):
    "Skip scenarios tagged skip_without_sudachi when Sudachi is not installed."
    from lute.parse.registry import is_supported

    if is_supported("japanese_sudachi"):
        return
    skip = pytest.mark.skip(
        reason="scenario asserts Sudachi tokenization; sudachi extra not installed"
    )
    for item in items:
        if item.get_closest_marker("skip_without_sudachi"):
            item.add_marker(skip)
