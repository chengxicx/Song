/* tts-translate.js
   --------------------------------------------------------------
   Auto-translate: #translation auto-fill in the term form,
   plus client-side translation with several API fallbacks.
   --------------------------------------------------------------
   Split out of tts.js.  These scripts are deliberately NOT
   wrapped in an IIFE: they share one global scope and are loaded
   in order (see lute/templates/read/index.html), so splitting the
   file changes nothing at runtime.
*/
"use strict";
  // ------------------------------------------------------------------
  // 6. Auto-translate (term form observer)
  // ------------------------------------------------------------------

  let _isFilling = false;

  // The word currently shown in the form within doc, or null.  In-place
  // form updates keep the same document alive word after word, so a
  // slow translate request can outlive the word it was started for --
  // async fills are discarded when the form has moved on.
  function currentFormWord(doc) {
    var t = null;
    try {
      t = doc.getElementById("text") || doc.querySelector('input[name="text"]');
    } catch (_) {}
    return t ? t.value.trim() : null;
  }

  function forceFill(el, text) {
    if (!el) return;
    _isFilling = true;
    try {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLTextAreaElement.prototype,
        "value"
      ).set;
      setter.call(el, text);
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    } catch (_) {
      el.value = text;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    }
    setTimeout(function () { _isFilling = false; }, 50);
  }

  // The form's translation textarea within doc, falling back to this
  // document (an in-place form update may have moved between frames).
  function translationBoxFor(doc) {
    var el =
      doc.getElementById("translation") ||
      doc.querySelector('textarea[name="translation"]');
    if (el) return el;
    return (
      document.getElementById("translation") ||
      document.querySelector('textarea[name="translation"]')
    );
  }

  // Per-language fill config, injected by the reading page
  // (read/index.html) and the term form (term/_form.html):
  //   { source: "online" | "local_dict", langId: <id> }
  // The instance doing the filling lives in the wordframe, so fall back
  // to the top page's copy (same origin, both set by Lute templates).
  function fillConfig() {
    var cfg = window.LUTE_TERM_FILL || null;
    if (!cfg) {
      try {
        if (window.top && window.top !== window)
          cfg = window.top.LUTE_TERM_FILL || null;
      } catch (_) { cfg = null; }
    }
    return cfg;
  }

  // The local dictionary's definition for word, or null when the
  // language is not configured to use it (caller falls back to online
  // translation).  A dictionary without the word also resolves to ""
  // -- the same fallback.
  function lookupLocalDict(word) {
    var cfg = fillConfig();
    if (!cfg || cfg.source !== "local_dict" || !cfg.langId) return null;
    var clean = String(word).replace(/\u200b/g, "");
    var url =
      "/read/localdict_lookup/" + cfg.langId + "/" + encodeURIComponent(clean);
    return withTimeout(
      fetch(url).then(function (r) { return r.json(); }),
      5000
    ).then(function (data) {
      if (!data) return "";
      // The fill saves the entry's definitions, not its whole card of
      // example sentences (the reading page's Local tab keeps those) --
      // the translation ends up on popups and flashcards.
      return data.compact || data.gloss || "";
    }).catch(function () { return ""; });
  }

  // ------------------------------------------------------------------
  // 6b. Client-side translation with multiple API fallbacks
  // ------------------------------------------------------------------

  function withTimeout(promise, ms) {
    var timer = new Promise(function (_, reject) {
      setTimeout(function () { reject(new Error("timeout")); }, ms);
    });
    return Promise.race([promise, timer]).catch(function () { return ""; });
  }

  function translateViaGoogle(sl, tl, text) {
    var url =
      "https://translate.googleapis.com/translate_a/single" +
      "?client=gtx&sl=" + sl + "&tl=" + tl + "&dt=t&q=" +
      encodeURIComponent(text);
    return withTimeout(
      fetch(url).then(function (r) { return r.json(); }),
      4000
    ).then(function (data) {
      if (data && data[0] && data[0][0]) {
        var result = data[0][0][0] || "";
        if (result && result.toLowerCase() === text.toLowerCase()) return "";
        return result;
      }
      return "";
    }).catch(function () { return ""; });
  }

  // MyMemory returns its error messages (HTTP 403 etc.) as
  // responseData.translatedText; never show those as translations.
  var MYMEMORY_ERROR_PREFIXES = [
    "PLEASE SELECT",
    "MYMEMORY WARNING",
    "QUERY LENGTH LIMIT EXCEEDED",
    "INVALID SOURCE OR TARGET LANGUAGE",
    "INVALID LANGUAGE PAIR"
  ];

  function isMyMemoryError(result) {
    var upper = (result || "").replace(/^\s+|\s+$/g, "").toUpperCase();
    for (var i = 0; i < MYMEMORY_ERROR_PREFIXES.length; i++) {
      if (upper.indexOf(MYMEMORY_ERROR_PREFIXES[i]) === 0) return true;
    }
    return false;
  }

  function translateViaMyMemory(sl, tl, text) {
    var langpair = sl + "|" + tl;
    var url =
      "https://api.mymemory.translated.net/get?q=" +
      encodeURIComponent(text) +
      "&langpair=" + encodeURIComponent(langpair);
    return withTimeout(
      fetch(url).then(function (r) { return r.json(); }),
      8000
    ).then(function (data) {
      var status = parseInt(data && data.responseStatus, 10);
      if (!isNaN(status) && status !== 200) return "";
      if (data && data.responseData && data.responseData.translatedText) {
        var result = data.responseData.translatedText;
        if (result && result.toLowerCase() === text.toLowerCase()) return "";
        if (isMyMemoryError(result)) return "";
        return result;
      }
      return "";
    }).catch(function () { return ""; });
  }

  function translateViaBackend(sl, tl, text) {
    var url =
      "/api/translate/" + sl + "/" + tl + "/" + encodeURIComponent(text);
    return withTimeout(
      fetch(url).then(function (r) { return r.json(); }),
      8000
    ).then(function (data) {
      if (data && data.translation) return data.translation;
      return "";
    }).catch(function () { return ""; });
  }

  function translateText(sl, tl, text) {
    // Same full language tag: nothing to translate (e.g. reading
    // language equals the browser UI language).  Distinct tags such
    // as zh-HK -> zh-CN are still translated.
    if (sl && tl && sl.toLowerCase() === tl.toLowerCase()) {
      return Promise.resolve("");
    }
    return translateViaGoogle(sl, tl, text).then(function (result) {
      if (result) return result;
      return translateViaMyMemory(sl, tl, text);
    }).then(function (result) {
      if (result) return result;
      return translateViaBackend(sl, tl, text);
    }).catch(function () { return ""; });
  }

  // Debounced form checker – only runs when the form is actually visible.
  let _formCheckTimer = null;
  let _lastFormState = "";

  function processTranslationFlow() {
    // Quick check: is there a term form visible?
    const docs = [document];
    try {
      if (window.top && window.top.document && window.top.document !== document) {
        docs.push(window.top.document);
      }
    } catch (_) {}

    for (const doc of docs) {
      const textInput =
        doc.getElementById("text") ||
        doc.querySelector('input[name="text"]');
      const translationInput =
        doc.getElementById("translation") ||
        doc.querySelector('textarea[name="translation"]');

      if (!textInput || !textInput.value) continue;

      const word = textInput.value.trim();

      // Quick fingerprint to skip if nothing changed
      const formState = word + "|" + (translationInput ? translationInput.value : "");
      if (formState === _lastFormState) return;
      _lastFormState = formState;

      // Speak the word.  The instance that found the form speaks it --
      // in the reading screen that is the wordframe (the top page has
      // no #text input), so an "only from the top frame" guard would
      // leave the utterance dead.  Both script instances (top page +
      // wordframe) share globalCache via window.top.__LUTE_TTS_CACHE__,
      // so lastWord keeps them from speaking twice.  The utterance
      // prefers the term's annotated reading (#romanization field)
      // when it is kana.
      //
      // dedupe: opening the form is what a click on a word does, and
      // that word was very likely just spoken by the hover
      // pronunciation -- say it once (see speakTermText in tts.js).
      if (SETTINGS.clickPronunciation && globalCache.lastWord !== word) {
        var readingInput =
          doc.getElementById("romanization") ||
          doc.querySelector('input[name="romanization"]');
        var reading = readingInput ? readingInput.value : "";
        if (typeof window.luteTtsSpeakTerm === "function") {
          window.luteTtsSpeakTerm(word, reading, undefined, { dedupe: true });
        } else {
          speakText(word);
        }
        globalCache.lastWord = word;
      }

      if (
        translationInput &&
        (!translationInput.value ||
          translationInput.value === I18N.t("Translating..."))
      ) {
        if (_isFilling) continue;

        if (globalCache.trans[word]) {
          forceFill(translationInput, globalCache.trans[word]);
        } else {
          forceFill(translationInput, I18N.t("Translating..."));
          const sl = getCurrentLangCode();
          const tl = TL;

          // Online machine translation (the original path): Google ->
          // MyMemory -> backend, filling the box, or clearing the
          // "Translating..." placeholder when everything fails.
          const translateOnline = function () {
            translateText(sl, tl, word)
              .then(function (translated) {
                if (translated) {
                  globalCache.trans[word] = translated;
                  let freshTarget = translationBoxFor(doc);
                  // Skip when the form now shows another word, or the
                  // user typed a translation while the request ran.
                  if (currentFormWord(doc) !== word) return;
                  if (freshTarget && freshTarget.value &&
                      freshTarget.value !== I18N.t("Translating...")) return;
                  forceFill(freshTarget, translated);
                } else {
                  let freshTarget = translationBoxFor(doc);
                  if (currentFormWord(doc) === word &&
                      freshTarget && freshTarget.value === I18N.t("Translating...")) {
                    forceFill(freshTarget, "");
                  }
                }
              })
              .catch(function () {
                let freshTarget = translationBoxFor(doc);
                if (currentFormWord(doc) === word &&
                    freshTarget && freshTarget.value === I18N.t("Translating...")) {
                  forceFill(freshTarget, "");
                }
              });
          };

          // The language's local dictionary first when configured;
          // online translation only when it has no entry (or is not
          // configured -- lookupLocalDict returns null then).
          const localP = lookupLocalDict(word);
          if (localP) {
            localP.then(function (gloss) {
              if (gloss) {
                globalCache.trans[word] = gloss;
                let freshTarget = translationBoxFor(doc);
                if (currentFormWord(doc) !== word) return;
                if (freshTarget && freshTarget.value &&
                    freshTarget.value !== I18N.t("Translating...")) return;
                forceFill(freshTarget, gloss);
                return;
              }
              translateOnline();
            }).catch(function () {
              translateOnline();
            });
          } else {
            translateOnline();
          }
        }
      }
      return;
    }
  }

  // Debounced form check – avoids excessive scanning.
  function debouncedFormCheck() {
    if (_formCheckTimer) clearTimeout(_formCheckTimer);
    _formCheckTimer = setTimeout(function () {
      _formCheckTimer = null;
      processTranslationFlow();
    }, 150);
  }

