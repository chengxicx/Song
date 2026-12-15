"""
Pins down the YouTube iframe chrome suppression in the reading player.

The embedded YouTube player paints its own chrome inside the cross-origin
iframe even with controls=0:

- automatic / translated captions;
- before playback, on pause (including the sentence auto-pause) and at the
  end: title, channel avatar, share / watch later / "more videos" bar and
  the YouTube logo.

CSS cannot reach into the iframe, so the player:
- sets cc_load_policy=0 and tears the captions module down through the
  IFrame API (unloadModule / setOption) on ready, state changes and
  onApiChange;
- keeps an opaque pause cover over the iframe whenever playback is not
  running, with its own play button that resumes through the API.

tests/js/youtube_pause_cover_harness.html loads the real player files with
a stubbed YT.Player; this runner drives the events and checks the cover's
computed display (the stylesheet's [hidden] rule must beat its flex
display) and the recorded API calls.
"""

import pathlib

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).parent
HARNESS = (HERE / "youtube_pause_cover_harness.html").resolve()
RESULTS = []


def check(label, cond, detail=""):
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label, detail))
    RESULTS.append((label, cond))


COVER_DISPLAY = """() => {
  const el = document.getElementById("yt-player-pause-cover");
  return {
    hidden: el.hidden,
    display: getComputedStyle(el).display,
    playDisplay: getComputedStyle(document.querySelector(".yt-player-pause-play")).display,
    loadingZ: getComputedStyle(document.getElementById("yt-player-loading")).zIndex,
    coverZ: getComputedStyle(el).zIndex,
    loadingDisplay: getComputedStyle(document.getElementById("yt-player-loading")).display,
  };
}"""

FIRE = """(evt) => {
  const events = window.__ytEvents || {};
  if (evt.type === "ready") {
    window.__ytState = evt.state;
    events.onReady && events.onReady({ target: window.__ytPlayer });
  } else if (evt.type === "state") {
    window.__ytState = evt.state;
    events.onStateChange && events.onStateChange({ data: evt.state, target: window.__ytPlayer });
  } else if (evt.type === "apichange") {
    events.onApiChange && events.onApiChange({ target: window.__ytPlayer });
  }
}"""


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(HARNESS.as_uri())
        page.wait_for_function("window.__ytOpts !== null", timeout=15000)

        # --- playerVars -------------------------------------------------
        pv = page.evaluate("() => window.__ytOpts.playerVars")
        check(
            "controls are hidden and captions default off",
            pv.get("controls") == 0
            and pv.get("cc_load_policy") == 0
            and pv.get("rel") == 0
            and pv.get("iv_load_policy") == 3,
            " playerVars=%r" % (pv,),
        )

        # --- before ready: cover + loading overlay -----------------------
        st = page.evaluate(COVER_DISPLAY)
        check(
            "cover is visible from first paint with the loading overlay above it",
            st["hidden"] is False
            and st["display"] == "flex"
            and st["playDisplay"] == "none"
            and int(st["coverZ"]) < int(st["loadingZ"]),
            " %r" % (st,),
        )

        # --- ready: captions torn down, cover stays (unstarted) ----------
        page.evaluate(FIRE, {"type": "ready", "state": -1})
        calls = page.evaluate("() => window.__ytCalls")
        check(
            "ready unloads the captions module and clears its track",
            ["unloadModule", "captions"] in calls
            and ["setOption", "captions", "track", {}] in calls,
            " calls=%r" % (calls,),
        )
        st = page.evaluate(COVER_DISPLAY)
        check(
            "unstarted player keeps the cover up and hides the loading overlay",
            st["hidden"] is False
            and st["display"] == "flex"
            and st["playDisplay"] == "flex"
            and st["loadingDisplay"] == "none",
            " %r" % (st,),
        )

        # --- playing: cover hidden ---------------------------------------
        page.evaluate(FIRE, {"type": "state", "state": 1})
        st = page.evaluate(COVER_DISPLAY)
        check(
            "playing hides the cover (display:none beats the flex rule)",
            st["hidden"] is True and st["display"] == "none",
            " %r" % (st,),
        )
        calls = page.evaluate("() => window.__ytCalls")
        check(
            "playing re-asserts captions off",
            calls.count(["unloadModule", "captions"]) >= 2,
            " calls=%r" % (calls,),
        )

        # --- buffering keeps the cover as it was -------------------------
        page.evaluate(FIRE, {"type": "state", "state": 3})
        st = page.evaluate(COVER_DISPLAY)
        check(
            "buffering while playing does not flash the cover",
            st["hidden"] is True and st["display"] == "none",
            " %r" % (st,),
        )

        # --- paused: cover back, click resumes ---------------------------
        page.evaluate(FIRE, {"type": "state", "state": 2})
        st = page.evaluate(COVER_DISPLAY)
        check(
            "pausing brings the cover back over YouTube's paused chrome",
            st["hidden"] is False and st["display"] == "flex",
            " %r" % (st,),
        )
        before = page.evaluate(
            "() => window.__ytCalls.filter(c => c[0] === 'playVideo').length"
        )
        page.click("#yt-player-pause-cover")
        after = page.evaluate(
            "() => window.__ytCalls.filter(c => c[0] === 'playVideo').length"
        )
        check(
            "clicking the cover resumes through the IFrame API",
            after == before + 1,
            " playVideo calls %d -> %d" % (before, after),
        )

        # --- buffering while paused keeps the cover ----------------------
        page.evaluate(FIRE, {"type": "state", "state": 3})
        st = page.evaluate(COVER_DISPLAY)
        check(
            "buffering after a resume keeps the cover until playing",
            st["hidden"] is False and st["display"] == "flex",
            " %r" % (st,),
        )

        # --- onApiChange re-asserts captions off -------------------------
        page.evaluate(FIRE, {"type": "apichange"})
        calls = page.evaluate("() => window.__ytCalls")
        n_unload = sum(1 for c in calls if c == ["unloadModule", "captions"])
        check(
            "onApiChange tears down a late-loaded captions module",
            n_unload >= 3,
            " unloadModule calls=%d" % n_unload,
        )

        # --- ended: cover back -------------------------------------------
        page.evaluate(FIRE, {"type": "state", "state": 0})
        st = page.evaluate(COVER_DISPLAY)
        check(
            "ended shows the cover again",
            st["hidden"] is False and st["display"] == "flex",
            " %r" % (st,),
        )

        check("no uncaught page errors", not errors, " errors=%r" % (errors,))
        browser.close()

    failed = [label for label, ok in RESULTS if not ok]
    print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
