/* lute-cursor.js
   --------------------------------------------------------------
   Cursor management, status highlights, hovering, clicking,
   multiword selection.
   --------------------------------------------------------------
   Split out of lute.js.  Every script under static/js shares one
   global scope and is loaded in order (see templates/base.html),
   so splitting the file changes nothing at runtime.
*/
/* ========================================= */
/** Cursor management. */

/** Called on page load (read/index.html). */
function reset_cursor() {
  LUTE_CURR_TERM_DATA_ORDER = -1;
}

let _get_order = function(el) { return parseInt(el.data('order')); };

let save_curr_data_order = function(el) {
  LUTE_CURR_TERM_DATA_ORDER = _get_order(el);
}


/* ========================================= */
/** Status highlights.
 * There is a "show_highlights" UserSetting.
 *
 * If showing highlights, then the highlights are shown when the page
 * is rendered; otherwise, they're only shown/removed on hover enter/exit.
 *
 * User setting "show_highlights" is rendered in read/index.html. */

/** True if show_highlights setting is True. */
let _show_highlights = function() {
  return ($("#show_highlights").text().toLowerCase() == "true");
}

/**
 * Terms have data-status-class attribute.  If highlights should be shown,
 * then add that value to the actual span. */
function add_status_classes() {
  if (!_show_highlights())
    return;
  $('span.word').toArray().forEach(function (w) {
    apply_status_class($(w));
  });
}

/** Add the data-status-class to the term's classes. */
let apply_status_class = function(el) {
  el.addClass(el.data("status-class"));
}

/** Remove the status from elements, if not showing highlights. */
let remove_status_highlights = function() {
  if (_show_highlights()) {
    /* Not removing anything, always showing highlights. */
    return;
  }
  $('span.word').toArray().forEach(function (m) {
    el = $(m);
    el.removeClass(el.data("status-class"));
  });
}

/** Hover and term status classes */
function hover_over_add_status_class(e) {
  remove_status_highlights();
  apply_status_class($(this));
}


/* ========================================= */
/** Hovering */

function hover_over(e) {
  $('span.wordhover').removeClass('wordhover');
  const marked_count = $('span.kwordmarked').toArray().length;
  if (marked_count == 0) {
    $(this).addClass('wordhover');
    save_curr_data_order($(this));
  }
}

function hover_out(e) {
  $('span.wordhover').removeClass('wordhover');
}


/* ========================================= */
/** Clicking */

let word_clicked = function(el, e) {
  _hide_element_message_tooltips();
  el.removeClass('wordhover');
  save_curr_data_order(el);
  el.toggleClass('kwordmarked');

  // If Shift isn't held, this is a regular click.
  if (! e.shiftKey) {
    // No other elements should be marked clicked.
    $('span.kwordmarked').not(el).removeClass('kwordmarked');
    if (el.hasClass('kwordmarked')) {
      el.removeClass('hasflash');
      show_term_edit_form(el);
    }
    else {
      _hide_dictionaries();
      _hide_term_edit_form();
    }
    return;
  }

  // Shift is held ... have 0 or more elements clicked.
  const count_marked = $('span.kwordmarked').length;
  if (count_marked == 0) {
    el.addClass('wordhover');
    start_hover_mode();
  }
  else {
    _hide_dictionaries();
    show_bulk_term_edit_form(count_marked);
  }
}


/* ========================================= */
/** Multiword selection */

let selection_start_el = null;
let selection_start_shift_held = false;

/* Multiword drag-selection is marked with the .newmultiterm class, and
   themes put padding and a border-radius on status spans (Default's
   "span.status1 { padding: 1px 3px; border-radius: 3px }").  The class's
   per-span background therefore follows each themed word's padded box:
   a status word paints a taller/wider rounded block than a plain word,
   so a highlight sweeping left to right changes height at every word
   boundary and the start word is a visibly bigger box than the rest.
   When CSS Custom Highlight is available, put the marker on the glyph
   runs instead (see the ::highlight rule in styles.css): one uniform
   box per rendered line no matter what padding the theme gives a span. */
const LUTE_MULTITERM_HIGHLIGHT = 'lute-multiterm';

function _multiterm_highlight_supported() {
  return !!(window.CSS && CSS.highlights && typeof Highlight === 'function');
}

if (_multiterm_highlight_supported() && document.documentElement)
  document.documentElement.classList.add('lute-highlight-api');

function _clear_multiterm_highlight() {
  if (_multiterm_highlight_supported())
    CSS.highlights.delete(LUTE_MULTITERM_HIGHLIGHT);
}

function _set_multiterm_highlight(selected) {
  if (!_multiterm_highlight_supported())
    return;
  // PDF word spans are transparent hit boxes over a canvas: there is no
  // painted text for a highlight to cover, so keep the class background
  // there (styles.css re-enables it for .pdf-text-container).
  if ($(selected).closest('.pdf-text-container').length) {
    CSS.highlights.delete(LUTE_MULTITERM_HIGHLIGHT);
    return;
  }
  const ranges = [];
  $(selected).each(function () {
    const walker = document.createTreeWalker(this, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        const parent = node.parentNode;
        if (!parent || parent.nodeName === 'RT' || parent.nodeName === 'RP')
          return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    let node;
    while ((node = walker.nextNode())) {
      if (!node.data) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      ranges.push(range);
    }
  });
  if (ranges.length)
    CSS.highlights.set(LUTE_MULTITERM_HIGHLIGHT, new Highlight(...ranges));
  else
    CSS.highlights.delete(LUTE_MULTITERM_HIGHLIGHT);
}

let clear_newmultiterm_elements = function() {
  $('.newmultiterm').removeClass('newmultiterm');
  _clear_multiterm_highlight();
  selection_start_el = null;
  selection_start_shift_held = false;
}

/**
 * A manga word can straddle two OCR columns (mokuro cuts its rows
 * wherever the balloon ran out of room, which is often mid-word), and
 * then renders as one span per column -- all carrying the whole word's
 * data-wid, so hovering or clicking any piece shows the right word.
 *
 * What the pieces must not do is join a multi-word selection: the drag
 * would splice the tail of one word to the head of the next ("プ" +
 * "ゼン" -> "プゼン") and offer it as a new term.  So
 * get_selected_in_range() skips spans marked data-split-piece (the
 * template stamps it on these, see manga_columns.py).  A plain click on
 * a piece is untouched: it opens the whole word's edit form via its
 * data-wid, like any other word.
 */

function handle_select_started(e) {
  // Immediate "pressed" answer on mouse-down / touch-down.  Not in
  // select_started() itself: that is also called by the mobile
  // long-press (tap-hold) path, where the finger is already up.
  _tap_press($(this));
  select_started($(this), e);
}

function select_started(el, e) {
  _hide_element_message_tooltips();
  clear_newmultiterm_elements();
  el.addClass('newmultiterm');
  _set_multiterm_highlight(el);
  selection_start_el = el;
  selection_start_shift_held = e.shiftKey;
  save_curr_data_order(el);
}

let get_selected_in_range = function(start_el, end_el) {
  let tmp_start = _get_order(start_el);
  let tmp_end = _get_order(end_el);
  // Javascript sorts numbers as strings.  wtf.
  const [startord, endord] = [tmp_start, tmp_end].sort((a, b) => a - b);
  // Scope the search to the same container as the start element.
  // YouTube book pages render two independent sets of textitem spans
  // on the same page -- #thetext (the main reading text) and
  // #yt-scrolling-subtitle-inner (the scrolling subtitle) -- that share
  // the same data-order values because both are tokenized from the
  // same cue text.  Without scoping, a drag-selection in one area
  // picks up duplicate spans from the other, causing the created
  // multiword term's text to be doubled (e.g. "取って取って").
  // The TTS player's scrolling subtitle (#tts-scrolling-subtitle-inner)
  // has the same concern on text-book pages where #thetext and the
  // subtitle share identical data-order values.
  const container = start_el.closest('#thetext, #yt-scrolling-subtitle-inner, #tts-scrolling-subtitle-inner');
  const search_root = container.length ? container : $(document);
  const selected = search_root.find('span.textitem').filter(function() {
    // Split pieces are excluded: they are halves of words that the
    // manga renderer split across columns, so including them would
    // splice unrelated fragments into the new term.  See
    // _is_split_piece.
    if ($(this).is('[data-split-piece]')) return false;
    const ord = _get_order($(this));
    return ord >= startord && ord <= endord;
  });
  return selected;
};

function handle_select_over(e) {
  select_over($(this), e);
}
  
function select_over(el, e) {
  if (selection_start_el == null)
    return;  // Not selecting
  // Once the pointer leaves the anchor word for another one this is a
  // drag-selection, not a press: drop the tap-pressed outline it got on
  // mousedown.  Left in place it drew an extra ring around the leftmost
  // word (making that box a little larger than the rest), and the hover
  // popup cleared it asynchronously mid-drag, which read as the box
  // flickering.
  if (selection_start_el[0] !== el[0])
    _tap_release(selection_start_el);
  $('.newmultiterm').removeClass('newmultiterm');
  const selected = get_selected_in_range(selection_start_el, el);
  selected.addClass('newmultiterm');
  _set_multiterm_highlight(selected);
}

function handle_select_ended(e) {
  select_ended($(this), e);
}

function select_ended(el, e) {
  // Handle single word click.
  if (selection_start_el.attr('id') == el.attr('id')) {
    clear_newmultiterm_elements();
    word_clicked(el, e);
    return;
  }

  $('span.kwordmarked').removeClass('kwordmarked');

  const selected = get_selected_in_range(selection_start_el, el);
  if (selection_start_shift_held) {
    copy_text_to_clipboard(selected.toArray());
    clear_newmultiterm_elements();
    return;
  }

  show_multiword_term_edit_form(selected);
  selection_start_el = null;
  selection_start_shift_held = false;
}


/* ========================================= */
/** Tap vs. drag-selection.
 *
 * The players treat a click on the subtitle line / a transcript row as
 * "jump here and play".  A click also fires when a text selection ends,
 * so those handlers must ignore that click -- otherwise selecting a few
 * words on a paused player starts playback.
 *
 * window.getSelection() alone is not enough for that test: a drag that
 * ends inside word spans can leave the native selection collapsed (the
 * page's own word-selection UI takes over and the browser drops its
 * selection), in which case the click looks exactly like a tap.  So
 * also compare where the pointer went down with where it came up.
 */

/** Pointer travel, in CSS pixels, that still counts as a tap. */
const TAP_DRAG_SLOP = 6;

let _last_press_x = null;
let _last_press_y = null;

$(document).on('mousedown', function(e) {
  _last_press_x = e.clientX;
  _last_press_y = e.clientY;
});

// A press that turns into a drag is not a tap.  Drop the pressed outline
// once the pointer travels past the tap slop, so dragging within a single
// long word (where no new .word is entered and select_over never runs)
// does not keep the anchor word boxed larger either.
$(document).on('mousemove', function(e) {
  if (_last_press_x === null)
    return;
  if (Math.abs(e.clientX - _last_press_x) > TAP_DRAG_SLOP ||
      Math.abs(e.clientY - _last_press_y) > TAP_DRAG_SLOP)
    $('span.tap-pressed').removeClass('tap-pressed');
});

/** True if the click ended a drag rather than being a tap. */
function click_was_drag(e) {
  if (_last_press_x === null)
    return false;
  return Math.abs(e.clientX - _last_press_x) > TAP_DRAG_SLOP
      || Math.abs(e.clientY - _last_press_y) > TAP_DRAG_SLOP;
}

/** True if this click should be ignored because it ended a text/word
 *  selection instead of being a tap. */
function click_ends_selection(e) {
  if (click_was_drag(e))
    return true;
  const sel = window.getSelection();
  return !!(sel && !sel.isCollapsed);
}

/** How long to wait for a possible second click, in ms. */
const DOUBLE_CLICK_MS = 260;

/** Single-click dispatch for "click this line to play" areas.
 *
 * The action is skipped when the click ends a selection, and it is
 * deferred by one double-click window because the *first* click of a
 * double-click looks exactly like a tap: double-clicking a line selects
 * a word to copy it, which should not also start playback.  The
 * deferred action is dropped when the second click arrives.
 *
 * Used by the transcript lists (the players' and the cue editor's); a
 * tap on the scrolling subtitle line stays immediate -- it is not text
 * the user selects from, and latency there would be felt.
 */
function bind_line_click(el, action) {
  let last_click_at = 0;
  el.addEventListener('click', function(e) {
    const now = Date.now();
    // A click that ends a selection must not fire the action -- but it
    // still has to take part in the double-click bookkeeping below,
    // because the second click of a double-click *does* end a selection
    // (the browser selected the word) and is what cancels the first.
    const ends_selection = click_ends_selection(e);
    if (now - last_click_at < DOUBLE_CLICK_MS) {
      last_click_at = 0;
      return;
    }
    if (ends_selection)
      return;
    last_click_at = now;
    setTimeout(function() {
      // Still the latest click?  (A second click resets last_click_at.)
      if (last_click_at === now)
        action(e);
    }, DOUBLE_CLICK_MS);
  });
}


