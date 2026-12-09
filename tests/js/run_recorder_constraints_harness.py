"""
Check what LuteRecorder asks the browser's microphone for.

`getUserMedia({audio: true})` hands back the browser's *speech-processed*
signal: echo cancellation, noise suppression and automatic gain are all
on by default.  On the reading page that is fine.  On a page that plays
its own audio it is not: LexiTown's scenes keep an ambience loop running
(ducked to 0.35 while a word card is open), echo cancellation takes that
loop as the far-end reference, and the speaker gets attenuated along
with it.

The retained takes from a failing session showed exactly that: no energy
above ~1.2 kHz, two isolated narrow bands instead of a harmonic stack,
and SenseVoice transcribing 「時計」 as "オ。" twelve times in a row --
while the same account scored 60-100 on full sentences in the reader on
the same day, and 100 on 「時計」 once the capture came through clean.

So the recorder now lets the caller pass `audioConstraints`, and the
LexiTown shadow card passes raw-signal ones.  This harness pins down the
plumbing:

  1. a caller that says nothing still gets plain `{audio: true}`;
  2. a caller that asks for raw audio gets its constraints through
     verbatim;
  3. a device that cannot honour them (OverconstrainedError) falls back
     to `{audio: true}` and still records;
  4. when the fallback fails too, the capture reports failure through
     onFail instead of hanging or throwing.
"""

import pathlib

from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).parent
HARNESS = (HERE / "recorder_constraints_harness.html").resolve()
RESULTS = []

RAW = {
    "echoCancellation": False,
    "noiseSuppression": False,
    "autoGainControl": False,
}

# Start a recorder with the given options and report what it requested.
RUN = """
async (opts) => {
  window.__gumCalls = [];
  window.__gumErrors = (opts && opts.errors) || [];
  const failures = [];
  const rec = new window.LuteRecorder.Recorder({
    capMs: 0,
    audioConstraints: (opts && opts.constraints) || null,
    onFail: (m) => failures.push(m),
    onStop: () => {},
  });
  const started = await rec.start();
  const calls = window.__gumCalls;
  try { rec.cancel && rec.cancel(); } catch (e) { /* nothing recording */ }
  return { started, calls, failures };
}
"""


def check(label, cond, detail=""):
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label, detail))
    RESULTS.append((label, cond))


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        page.goto(HARNESS.as_uri())
        page.wait_for_function("typeof window.LuteRecorder === 'object'", timeout=15000)

        plain = page.evaluate(RUN, {})
        check(
            "a caller with no preference still asks for plain audio",
            plain["started"] is True and plain["calls"] == [{"audio": True}],
            " calls=%r" % (plain["calls"],),
        )

        raw = page.evaluate(RUN, {"constraints": RAW})
        check(
            "raw-signal constraints reach getUserMedia verbatim",
            raw["started"] is True and raw["calls"] == [{"audio": RAW}],
            " calls=%r" % (raw["calls"],),
        )

        fallback = page.evaluate(
            RUN,
            {
                "constraints": RAW,
                "errors": [{"name": "OverconstrainedError", "message": "no"}],
            },
        )
        check(
            "a device that refuses the constraints falls back to plain audio",
            fallback["started"] is True
            and fallback["calls"] == [{"audio": RAW}, {"audio": True}],
            " calls=%r" % (fallback["calls"],),
        )

        dead = page.evaluate(
            RUN,
            {
                "constraints": RAW,
                "errors": [
                    {"name": "OverconstrainedError", "message": "no"},
                    {"name": "NotAllowedError", "message": "denied"},
                ],
            },
        )
        check(
            "a failed fallback reports through onFail instead of hanging",
            dead["started"] is False
            and len(dead["failures"]) == 1
            and dead["failures"][0],
            " failures=%r" % (dead["failures"],),
        )

        browser.close()

    failed = [label for label, ok in RESULTS if not ok]
    print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
