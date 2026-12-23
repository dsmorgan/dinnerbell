// SPDX-License-Identifier: AGPL-3.0-or-later
// Dinnerbell's only script besides HTMX. Loaded from /static, so the CSP needs no inline code.
//
// HTMX swaps in successful responses only. When a request fails outright (no network, a server
// error, an expired session, or no answer in time), show a banner so a tap that didn't save never
// looks like it did. A preference row that failed goes back to the level it last saved. The
// banner stays until each card or row that failed saves, gets a 409 (which swaps in the card as
// the server has it, with the reason it refused), or refreshes. A tap replaced
// by a second tap on another control (hx-sync) is aborted, which HTMX reports as
// htmx:sendAbort, not a failure, so it raises nothing.
(function () {
  "use strict";

  var OFFLINE = "Not saved. Check your connection and try again.";
  var SERVER = "Not saved. Something went wrong. Try again.";
  var RELOAD = "Not saved. Reload the page.";
  var SLOW = "This might not have saved: the server took too long. Reload the page to check.";

  // The ids of the cards and rows whose last save failed.
  var unsaved = {};

  function isSave(event) {
    var config = event && event.detail && event.detail.requestConfig;
    // A failed GET is a background refresh or a search; nothing the person did went unsaved.
    return !(config && config.verb === "get");
  }

  function targetOf(event) {
    var target = event.detail && event.detail.target;
    return (target && target.id) || "page";
  }

  function setBanner(text) {
    var banner = document.getElementById("save-error");
    if (!banner) {
      return;
    }
    banner.textContent = text;
    banner.hidden = !text;
  }

  function failed(text) {
    return function (event) {
      if (!isSave(event)) {
        return;
      }
      unsaved[targetOf(event)] = true;
      var elt = event.detail && event.detail.elt;
      // A preference row shows the level tapped as soon as it's tapped. Put back the one it
      // last saved, which the page rendered as checked. The row posts to /preferences/stance, or
      // to /admin/members/{id}/preferences/stance when an admin edits someone else's (#181).
      if (elt instanceof HTMLFormElement && elt.matches("form[hx-post$='/preferences/stance']")) {
        elt.reset();
      }
      setBanner(text);
    };
  }

  document.addEventListener("htmx:sendError", failed(OFFLINE));
  document.addEventListener("htmx:timeout", failed(SLOW));
  document.addEventListener("htmx:responseError", function (event) {
    var status = event.detail && event.detail.xhr ? event.detail.xhr.status : 0;
    // 401 and 403 mean an expired session or a stale CSRF token, and other 4xx a page that's out
    // of date, so reloading is the fix. A 5xx might work the second time.
    failed(status >= 500 ? SERVER : RELOAD)(event);
  });
  document.addEventListener("htmx:afterRequest", function (event) {
    var xhr = event.detail && event.detail.xhr;
    // HTMX swaps in a 409 too (responseHandling in base.html): the card as the server has it, with
    // its own error at the top. That settles an earlier failed tap on it as a 2xx does.
    if (!xhr || ((xhr.status < 200 || xhr.status >= 300) && xhr.status !== 409)) {
      return;
    }
    var target = event.detail.target;
    // A card's refresh shows it as the server has it, so a failed tap on it no longer misleads.
    if (!isSave(event) && !(target instanceof Element && target.hasAttribute("data-poll"))) {
      return;
    }
    delete unsaved[targetOf(event)];
    if (Object.keys(unsaved).length === 0) {
      setBanner("");
    }
  });

  // If HTMX's own swap fails, it never clears htmx-request, and the repeat guard below and the
  // refresh would skip that form or card until a reload.
  document.addEventListener("htmx:onLoadError", function (event) {
    var elt = event.detail && event.detail.elt;
    if (elt instanceof Element) {
      elt.classList.remove("htmx-request");
    }
    var target = event.detail && event.detail.target;
    if (target instanceof Element) {
      target.removeAttribute("aria-busy");
    }
  });

  // While a save is on its way, the card or row it will replace is busy, so a screen reader waits
  // for the new one. app.css dims the control after 150 ms. A card's refresh doesn't count.
  // HTMX ends every request it sends with htmx:afterRequest: a response, an error, a timeout, or
  // an abort when a second tap replaces it.
  document.addEventListener("htmx:beforeSend", function (event) {
    var target = event.detail && event.detail.target;
    if (isSave(event) && target instanceof Element) {
      target.setAttribute("aria-busy", "true");
    }
  });
  document.addEventListener("htmx:afterRequest", function (event) {
    var target = event.detail && event.detail.target;
    if (target instanceof Element) {
      target.removeAttribute("aria-busy");
    }
  });

  // iOS Safari shows :active, the pressed style in app.css, only on a page that listens for touches.
  document.addEventListener("touchstart", function () {}, { passive: true });

  // A double tap on one of a card's controls would send the same thing twice: the card's
  // hx-sync aborts the first in the browser, but the server has usually received it already.
  // So while a control's request is in flight (HTMX marks its form with htmx-request), drop a
  // repeat. A tap on a different control still replaces it.
  document.addEventListener("htmx:confirm", function (event) {
    var elt = event.detail && event.detail.elt;
    if (elt instanceof Element && elt.closest(".event") && elt.classList.contains("htmx-request")) {
      event.preventDefault();
    }
  });

  // An action that a card refuses (a 409) shows its error at the top of the card, which can be
  // above the screen on a tall card. Bring it into view once the new card settles.
  document.addEventListener("htmx:afterSettle", function (event) {
    var swapped = event.target;
    if (!isSave(event) || !(swapped instanceof Element)) {
      return;
    }
    var shown = "[role=alert]:not([hidden])";
    var alert = swapped.matches(shown) ? swapped : swapped.querySelector(shown);
    if (!alert) {
      return;
    }
    var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    alert.scrollIntoView({ block: "nearest", behavior: still ? "instant" : "smooth" });
  });

  // A card's action that works says what changed (#336). The server marks the card it swaps in
  // with data-announce, such as "You're in.", and this puts the words in the page's status line
  // (#saved-status in base.html, role="status"). The line is on the page before the swap, so a
  // screen reader hears it once, politely, and focus stays where it was. A refusal has its own
  // alert, and a refresh says nothing. The line empties first, so the same words twice in a row
  // are heard twice, and again after a while, so nobody comes across old news there.
  var STATUS_CLEAR_MS = 8000;
  var statusTimer = 0;
  var announcedAt = 0; // when the line was last given words to say

  function announce(text) {
    var line = document.getElementById("saved-status");
    if (!line) {
      return;
    }
    announcedAt = Date.now();
    window.clearTimeout(statusTimer);
    line.textContent = "";
    statusTimer = window.setTimeout(function () {
      line.textContent = text;
      statusTimer = window.setTimeout(function () {
        line.textContent = "";
      }, STATUS_CLEAR_MS);
    }, 50);
  }

  document.addEventListener("htmx:afterSettle", function (event) {
    var card = event.target;
    if (!(card instanceof Element) || !card.hasAttribute("data-announce")) {
      return;
    }
    var text = card.getAttribute("data-announce");
    card.removeAttribute("data-announce"); // once
    if (isSave(event) && text) {
      announce(text);
    }
  });

  // A file over the server's limit usually ends in a reset connection rather than a readable
  // 413, so check the size before sending. Inputs opt in with data-max-bytes and name the
  // element for the message with data-size-error.
  function fileFits(input) {
    var limit = Number(input.getAttribute("data-max-bytes"));
    var note = document.getElementById(input.getAttribute("data-size-error") || "");
    var file = input.files && input.files[0];
    var tooBig = Boolean(file && limit && file.size > limit);
    if (note) {
      note.textContent = tooBig ? "Catalog files can be up to 1 MB." : "";
      note.hidden = !tooBig;
    }
    if (tooBig) {
      input.value = "";
    }
    return !tooBig;
  }

  document.addEventListener("change", function (event) {
    var input = event.target;
    if (input instanceof HTMLInputElement && input.type === "file" && input.hasAttribute("data-max-bytes")) {
      fileFits(input);
    }
  });

  // A full-page form, such as feedback or a setting, posts and loads a new page. Until it does,
  // mark the form as submitting (app.css dims its buttons after 150 ms) and ignore a second
  // submit, so a double tap posts once. Forms HTMX sends, forms the browser's validation stops
  // (they never fire submit), and forms the size check above stops are left alone. A GET, such as
  // the Catalog search, is safe to repeat. The page may never leave: the load can be stopped, so
  // the mark lifts after 10 seconds. A click or Enter with Ctrl, Cmd, or Shift held can open the
  // result in another tab or window while this page stays, so it isn't marked at all.
  var SUBMITTING = "submitting";
  var RELEASE_MS = 10000;
  var releases = new WeakMap();
  var elsewhere = false;

  function isFullPagePost(form, submitter) {
    var method = (submitter && submitter.getAttribute("formmethod")) || form.getAttribute("method") || "get";
    var target = (submitter && submitter.getAttribute("formtarget")) || form.getAttribute("target") || "_self";
    return method.toLowerCase() === "post" && target === "_self";
  }

  function unmark(form) {
    window.clearTimeout(releases.get(form));
    releases.delete(form);
    form.classList.remove(SUBMITTING);
    form.removeAttribute("aria-busy");
  }

  // A click or Enter submits in the same task, so note its modifier keys until that task ends.
  function noteModifiers(event) {
    elsewhere = event.ctrlKey || event.metaKey || event.shiftKey;
    window.setTimeout(function () {
      elsewhere = false;
    }, 0);
  }
  document.addEventListener(
    "click",
    function (event) {
      if (event.target instanceof Element && event.target.closest("button, input[type=submit], input[type=image]")) {
        noteModifiers(event);
      }
    },
    true
  );
  document.addEventListener(
    "keydown",
    function (event) {
      if (event.key === "Enter") {
        noteModifiers(event);
      }
    },
    true
  );

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) {
      return;
    }
    if (form.matches(AUTOSAVE)) {
      // Enter on a box would post the whole form, with every setting as this page shows it. Each
      // change already saved by itself.
      event.preventDefault();
      return;
    }
    var inputs = form.querySelectorAll("input[type=file][data-max-bytes]");
    for (var i = 0; i < inputs.length; i += 1) {
      if (!fileFits(inputs[i])) {
        event.preventDefault();
      }
    }
    if (event.defaultPrevented || !isFullPagePost(form, event.submitter)) {
      return; // HTMX cancels the submit of each form it sends.
    }
    if (form.classList.contains(SUBMITTING)) {
      event.preventDefault();
      return;
    }
    if (elsewhere) {
      return;
    }
    form.classList.add(SUBMITTING);
    form.setAttribute("aria-busy", "true");
    releases.set(
      form,
      window.setTimeout(function () {
        unmark(form);
      }, RELEASE_MS)
    );
  });

  // Back and Forward can show this page again from the browser's cache, as it was when the form
  // left: clear the mark, so the form works again.
  window.addEventListener("pageshow", function () {
    var forms = document.querySelectorAll("form." + SUBMITTING);
    for (var i = 0; i < forms.length; i += 1) {
      unmark(forms[i]);
    }
  });

  // The top bar's Menu is a <details>, which opens and closes on its own. Close it too on Escape,
  // with focus back on Menu; on a tap anywhere else (pointerup, since iOS sends no click for a tap
  // on plain text, and a scroll ends in pointercancel instead); when focus moves past it, so it
  // never covers what has focus; and when Back or Forward shows this page again as it was left.
  function openMenu() {
    return document.querySelector(".menu[open]");
  }

  function closeMenuOutside(event) {
    var menu = openMenu();
    if (menu && !(event.target instanceof Node && menu.contains(event.target))) {
      menu.open = false;
    }
  }

  document.addEventListener("pointerup", closeMenuOutside);
  document.addEventListener("focusin", closeMenuOutside);
  document.addEventListener("keydown", function (event) {
    var menu = event.key === "Escape" ? openMenu() : null;
    if (menu) {
      menu.open = false;
      menu.querySelector("summary").focus();
    }
  });
  window.addEventListener("pageshow", function (event) {
    var menu = event.persisted ? openMenu() : null;
    if (menu) {
      menu.open = false;
    }
  });

  // A form marked data-reset-on-success, such as the Assistant page's message box, empties its
  // text once HTMX has its answer (a 2xx), and keeps it when the request failed, so nothing typed
  // is lost. The box stays editable while the reply is on its way, which can take a while, so it
  // empties only if it still holds what was sent: a follow-up typed meanwhile stays, and keeps
  // its focus.
  var SENT = "data-sent";
  var TEXT_FIELD = "textarea, input:not([type=hidden]):not([type=checkbox]):not([type=radio])";

  function resettable(event) {
    var elt = event.detail && event.detail.elt;
    return elt instanceof HTMLFormElement && elt.hasAttribute("data-reset-on-success") ? elt : null;
  }

  document.addEventListener("htmx:beforeRequest", function (event) {
    var form = resettable(event);
    var field = form && form.querySelector(TEXT_FIELD);
    if (field) {
      field.setAttribute(SENT, field.value);
    }
  });
  document.addEventListener("htmx:afterRequest", function (event) {
    var form = resettable(event);
    var field = form && form.querySelector(TEXT_FIELD);
    if (!field) {
      return;
    }
    var sent = field.getAttribute(SENT);
    field.removeAttribute(SENT);
    var xhr = event.detail.xhr;
    if (!xhr || xhr.status < 200 || xhr.status >= 300 || field.value !== sent) {
      return;
    }
    field.value = "";
    field.focus();
  });

  // The Assistant page's reply as the model writes it (#370). A form marked data-stream-timeout
  // posts with fetch instead of HTMX, asking for text/event-stream, where the browser can read a
  // response as it arrives; elsewhere HTMX sends it as before, and without script the browser
  // does. The server sends events (web/assistant_stream.py): start (the message and a hidden
  // placeholder for the reply), text (the reply so far), discard (that text wasn't the reply),
  // done (the reply and its cards, which replace the placeholder), and error. Lines starting
  // with ":" only keep the connection open. The placeholder is aria-hidden, so the log announces
  // the finished reply once. The thinking indicator shows until text does, and again after a
  // discard. The box empties at start, as the message shows in the conversation (#488), if it still
  // holds what was sent. As with HTMX, a failure removes the exchange, leaves the text in the box,
  // and shows the banner; after start that means putting it back, before anything typed since.
  // Once start has arrived, though, the server has the message and answers it to the end, so a
  // connection that drops then (an iPhone locked or switched away) keeps the message and says the
  // reply is on its way, so it isn't sent twice. At Conversation hours 0 nothing is kept to come
  // back to, so the text goes back in the box, and the notice says so.
  var STREAM_TIMEOUT = "data-stream-timeout";
  var DROPPED = "The connection dropped, but the reply is still on its way. Reload the page to see it.";
  var DROPPED_UNKEPT =
    "The connection dropped before the reply arrived, and this conversation keeps nothing. Send it again to see the reply.";
  var canStream = Boolean(
    window.htmx &&
      window.fetch &&
      window.AbortController &&
      window.TextDecoder &&
      window.URLSearchParams &&
      window.Response &&
      "body" in window.Response.prototype
  );

  function parseEvent(block) {
    var name = "message";
    var data = "";
    var lines = block.split("\n");
    for (var i = 0; i < lines.length; i += 1) {
      if (lines[i].indexOf("event:") === 0) {
        name = lines[i].slice(6).trim();
      } else if (lines[i].indexOf("data:") === 0) {
        data += lines[i].slice(5);
      }
    }
    if (!data) {
      return null;
    }
    try {
      return { name: name, data: JSON.parse(data) };
    } catch (e) {
      return null;
    }
  }

  // Swap in the server's own rendered templates through HTMX, as its responses are: the same
  // parser, no script tags, and hx- attributes processed, so a card's Confirm and Cancel work.
  function put(target, html, style) {
    window.htmx.swap(target, html, { swapStyle: style, swapDelay: 0, settleDelay: 0, ignoreTitle: true });
  }

  function streamSend(form) {
    var log = document.querySelector(form.getAttribute("hx-target") || "#assistant-log");
    var field = form.querySelector(TEXT_FIELD);
    var sent = field ? field.value : "";
    var button = form.querySelector("button[type=submit]");
    var controller = new AbortController();
    var timedOut = false;
    var timer = window.setTimeout(function () {
      timedOut = true;
      controller.abort();
    }, Number(form.getAttribute(STREAM_TIMEOUT)) || 120000);
    var replace = false;
    var reply = null;
    var began = false; // start arrived: the server has the message
    var emptied = false; // the box gave up what was sent
    var settled = false;

    form.classList.add("streaming");
    if (button) {
      button.disabled = true;
    }
    if (log) {
      log.setAttribute("aria-busy", "true");
    }

    function end() {
      settled = true;
      window.clearTimeout(timer);
      form.classList.remove("streaming", "writing");
      if (button) {
        button.disabled = false;
      }
      if (log) {
        log.removeAttribute("aria-busy");
      }
    }

    function empty() {
      if (field && field.value === sent) {
        field.value = "";
        emptied = true;
        // Not on a touchscreen, where focus could bring back a keyboard that Send had closed.
        if (!(touchscreen && touchscreen.matches)) {
          field.focus();
        }
      }
    }

    // What was sent, back in the box to send again, before anything typed since.
    function restore() {
      if (emptied) {
        emptied = false;
        field.value = field.value.trim() ? sent + "\n" + field.value : sent;
      }
    }

    function fail(text) {
      if (settled) {
        return;
      }
      end();
      restore();
      // The exchange it added: the member's message and the placeholder after it.
      if (reply) {
        var mine = reply.previousElementSibling;
        if (mine && mine.classList.contains("turn-mine")) {
          mine.remove();
        }
        reply.remove();
      }
      unsaved[(log && log.id) || "page"] = true;
      setBanner(text);
    }

    // The connection ended after start, before done: the reply is still being written.
    function dropped() {
      if (settled) {
        return;
      }
      end();
      if (reply) {
        reply.remove(); // the placeholder; the member's message stays
        reply = null;
      }
      // At Conversation hours 0 nothing is kept, so the text goes back for sending again.
      if (replace) {
        restore();
      }
      unsaved[(log && log.id) || "page"] = true;
      setBanner(replace ? DROPPED_UNKEPT : DROPPED);
    }

    function succeed() {
      if (settled) {
        return;
      }
      end();
      delete unsaved[(log && log.id) || "page"];
      if (Object.keys(unsaved).length === 0) {
        setBanner("");
      }
      if (!began) {
        empty();
      }
    }

    function started(data) {
      began = true;
      replace = Boolean(data.replace);
      if (replace) {
        // Conversation hours 0: the exchange replaces the turns shown; waiting cards stay until
        // done brings them back.
        var old = Array.prototype.slice.call(log.children);
        for (var i = 0; i < old.length; i += 1) {
          if (!old[i].matches("article.draft:not(.draft-done)")) {
            old[i].remove();
          }
        }
        put(log, data.html, "afterbegin");
      } else {
        put(log, data.html, "beforeend");
      }
      var placeholders = log.querySelectorAll("[data-stream-reply]");
      reply = placeholders[placeholders.length - 1] || null;
      empty();
    }

    // The reply's text so far: keep the first `keep` blocks shown and put `html`, the blocks
    // that changed, after them. Nothing kept and no html empties it.
    function shown(data) {
      var text = reply && reply.querySelector("[data-stream-text]");
      if (!text) {
        return;
      }
      var keep = Number(data.keep) || 0;
      if (!keep) {
        text.textContent = "";
      }
      while (text.children.length > keep) {
        text.lastElementChild.remove();
      }
      if (data.html) {
        put(text, data.html, "beforeend");
      }
      var any = text.children.length > 0;
      reply.hidden = !any;
      form.classList.toggle("writing", any);
    }

    function done(data) {
      if (replace) {
        var cards = log.querySelectorAll("article.draft");
        for (var i = 0; i < cards.length; i += 1) {
          cards[i].remove();
        }
      }
      if (reply && reply.isConnected) {
        put(reply, data.html, "outerHTML");
      } else {
        put(log, data.html, "beforeend");
      }
      reply = null;
      succeed();
    }

    function handle(item) {
      if (!item || settled) {
        return;
      }
      if (item.name === "start") {
        started(item.data);
      } else if (item.name === "text") {
        shown(item.data);
      } else if (item.name === "discard") {
        shown({});
      } else if (item.name === "done") {
        done(item.data);
      } else if (item.name === "error") {
        fail(item.data.status >= 500 ? SERVER : RELOAD);
      }
    }

    function read(reader, decoder, buffer) {
      return reader.read().then(function (chunk) {
        buffer += decoder.decode(chunk.value || new Uint8Array(), { stream: !chunk.done });
        var cut = buffer.indexOf("\n\n");
        while (cut >= 0) {
          handle(parseEvent(buffer.slice(0, cut)));
          buffer = buffer.slice(cut + 2);
          cut = buffer.indexOf("\n\n");
        }
        if (chunk.done) {
          // The connection ended before the reply did: it may still be stored.
          if (began) {
            dropped();
          } else {
            fail(SLOW);
          }
          return null;
        }
        return read(reader, decoder, buffer);
      });
    }

    window
      .fetch(form.getAttribute("hx-post") || form.action, {
        method: "POST",
        body: new URLSearchParams(new FormData(form)),
        headers: { Accept: "text/event-stream" },
        credentials: "same-origin",
        redirect: "manual",
        signal: controller.signal,
      })
      .then(function (response) {
        var type = response.headers.get("Content-Type") || "";
        if (response.status === 204) {
          succeed();
          return null;
        }
        // A redirect (a session that ended) and any refusal: reload, as with HTMX. A 5xx might
        // work the second time.
        if (!response.ok || type.indexOf("text/event-stream") !== 0 || !response.body) {
          fail(response.status >= 500 ? SERVER : RELOAD);
          return null;
        }
        return read(response.body.getReader(), new TextDecoder(), "");
      })
      .catch(function (error) {
        window.console.error(error);
        // After start the server has the message, and its answer ends before this timer, so a
        // timeout then is a frozen stream, such as a locked phone's: the reply may be stored.
        if (began) {
          dropped();
        } else {
          fail(timedOut ? SLOW : OFFLINE);
        }
      });
  }

  document.addEventListener("htmx:confirm", function (event) {
    var form = event.detail && event.detail.elt;
    if (!canStream || !(form instanceof HTMLFormElement) || !form.hasAttribute(STREAM_TIMEOUT)) {
      return;
    }
    event.preventDefault(); // HTMX doesn't send it
    if (!form.classList.contains("streaming")) {
      streamSend(form);
    }
  });

  // A text box marked data-enter-sends, such as the Assistant page's message box, sends its form
  // on Enter, as its submit button does (requestSubmit, so HTMX and the form's checks apply).
  // Shift+Enter starts a new line, and Enter with Ctrl, Cmd, or Alt does what it always did.
  // Enter does nothing more while the box is empty or the form is sending (hx-disabled-elt
  // disables the button). Enter that picks an input method's candidate
  // (isComposing, or key code 229 in Safari) stays the input method's. On a touchscreen there's
  // no Shift key to start a line with, so Enter starts one there and the button sends.
  var ENTER_SENDS = "data-enter-sends";
  var touchscreen = window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)");

  document.addEventListener("keydown", function (event) {
    var field = event.target;
    if (event.key !== "Enter" || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) {
      return;
    }
    if (event.isComposing || event.keyCode === 229) {
      return;
    }
    if (!(field instanceof HTMLTextAreaElement) || !field.hasAttribute(ENTER_SENDS) || !field.form) {
      return;
    }
    if (touchscreen && touchscreen.matches) {
      return;
    }
    event.preventDefault();
    var send = field.form.querySelector("button[type=submit]");
    if (!field.value.trim() || (send && send.disabled)) {
      return;
    }
    field.form.requestSubmit(send || undefined);
  });

  // The Assistant page's conversation (#446) scrolls by itself, bottom up (app.css), so it stays on
  // the newest message while you're at the bottom, as a message or a reply as it's written
  // arrives. Sending brings you back to the bottom from wherever you'd scrolled to, so your
  // message and its reply show. Bottom up, the bottom is a scrollTop of 0. This runs on the
  // submit, before HTMX or the reply as it's written (above) takes it.
  document.addEventListener(
    "submit",
    function (event) {
      var form = event.target;
      var scroller = document.querySelector(".assistant-scroll");
      if (form instanceof HTMLFormElement && form.id === "ask" && scroller) {
        scroller.scrollTop = 0;
      }
    },
    true
  );

  // A phone's keyboard on the Assistant page (#487). The page is as tall as the screen, and iOS, as
  // Chrome on Android does, lays the keyboard over it without making it shorter, so the message
  // box at the bottom ended up underneath. While a keyboard covers part of the page, app.css makes
  // the page as tall as what still shows (--visible-height), so the box sits right above the
  // keyboard. The browser may also have moved what shows down the page to reach the box: this
  // moves it back, and starts the page where what shows starts (--visible-top) if it can't.
  // Less than KEYBOARD_MIN is a browser's own bar, not a keyboard, and a zoomed page is left alone. So is the page under the
  // open Notes sheet, whose own field the browser brings into view.
  var KEYBOARD_MIN = 150;
  var visible = window.visualViewport;

  function fitKeyboard() {
    var root = document.documentElement;
    var open =
      Math.abs(visible.scale - 1) < 0.01 &&
      root.clientHeight - visible.height >= KEYBOARD_MIN &&
      !document.querySelector("dialog[open]");
    if (open) {
      if (!root.classList.contains("keyboard-open")) {
        root.classList.add("keyboard-open");
        window.scrollTo(0, 0);
      }
      root.style.setProperty("--visible-height", visible.height + "px");
      root.style.setProperty("--visible-top", Math.max(0, visible.offsetTop) + "px");
    } else if (root.classList.contains("keyboard-open")) {
      root.classList.remove("keyboard-open");
      root.style.removeProperty("--visible-height");
      root.style.removeProperty("--visible-top");
    }
  }

  if (visible && visible.addEventListener && document.querySelector(".assistant-page")) {
    visible.addEventListener("resize", fitKeyboard);
    visible.addEventListener("scroll", fitKeyboard);
    fitKeyboard();
  }

  // Notes on the Assistant page (#446): a link to the notes page, which works without script,
  // whose data-sheet names a <dialog> with the same notes. This opens that dialog as a modal
  // sheet over the conversation instead. Close (a method="dialog" form), Escape, or a tap on the
  // dimmed page around it closes it, and the browser puts focus back on Notes. Remove, Save, and
  // Cancel in it load the Assistant page again, which opens the sheet as it loads: the server
  // marks it data-open with Edit's form or what Remove or Save did, and each address points at
  // the note to come back to (#fact-12): the one edited, or the one beside the note removed. The
  // sheet scrolls to that note. Focus goes to what Remove or Save did, so a screen reader reads
  // it (a status already on the page as it loads isn't announced), or else to Edit's field
  // (autofocus), the note's Edit after Cancel, or the sheet's heading. Closing it puts the
  // address back to /assistant, so a reload neither opens it again nor sends a refused Edit's
  // form again. A browser without <dialog> follows the link.
  function sheetOf(id) {
    var dialog = id ? document.getElementById(id) : null;
    return dialog instanceof Element && typeof dialog.showModal === "function" ? dialog : null;
  }

  document.addEventListener("click", function (event) {
    var link = event.target instanceof Element ? event.target.closest("a[data-sheet]") : null;
    if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
      return;
    }
    var dialog = sheetOf(link.getAttribute("data-sheet"));
    if (dialog) {
      event.preventDefault();
      if (!dialog.open) {
        dialog.showModal();
      }
    }
  });

  // A reply brings the notes as they are now (#496), and HTMX swaps them in place of the sheet's.
  // A note whose Edit form the page shows keeps that form, with anything typed in it, and focus if
  // it's in there: moving the form drops focus, and HTMX would give it to the autofocus field.
  var editing = null;
  document.addEventListener("htmx:oobBeforeSwap", function (event) {
    var list = event.target;
    var form = list instanceof Element && list.id === "notes-list" ? list.querySelector(".memory-edit") : null;
    var row = form ? form.closest("li") : null;
    var fresh = row ? event.detail.fragment.querySelector("#" + row.id) : null;
    if (fresh) {
      editing = row.contains(document.activeElement) ? document.activeElement : null;
      row.querySelectorAll("[autofocus]").forEach(function (field) {
        field.removeAttribute("autofocus");
      });
      fresh.parentNode.insertBefore(row, fresh);
      fresh.remove();
    }
  });
  document.addEventListener("htmx:oobAfterSwap", function () {
    if (editing) {
      editing.focus({ preventScroll: true });
      editing = null;
    }
  });

  // The sheet's card fills its dialog, so a tap on the dialog itself is a tap on the backdrop. A
  // press that started inside the card, such as selecting text, doesn't count.
  var pressedOn = null;
  document.addEventListener(
    "pointerdown",
    function (event) {
      pressedOn = event.target;
    },
    true
  );
  document.addEventListener("click", function (event) {
    var dialog = event.target;
    if (dialog instanceof Element && dialog.matches("dialog.sheet[open]") && pressedOn === dialog) {
      dialog.close();
    }
  });

  // close doesn't bubble, so listen as it goes down.
  document.addEventListener(
    "close",
    function (event) {
      var dialog = event.target;
      var here = window.location.pathname + window.location.search + window.location.hash;
      if (dialog instanceof Element && dialog.matches("dialog.sheet") && here !== "/assistant") {
        window.history.replaceState(null, "", "/assistant");
      }
    },
    true
  );

  Array.prototype.forEach.call(document.querySelectorAll("dialog.sheet[id]"), function (dialog) {
    var hash = window.location.hash.slice(1);
    var target = null;
    try {
      target = hash ? document.getElementById(decodeURIComponent(hash)) : null;
    } catch (e) {
      target = null;
    }
    var inside = target !== null && dialog.contains(target);
    if (!sheetOf(dialog.id) || !(dialog.hasAttribute("data-open") || inside)) {
      return;
    }
    dialog.showModal();
    if (inside) {
      target.scrollIntoView({ block: "nearest" });
    }
    var notice = dialog.querySelector("[data-notice]");
    var field = dialog.querySelector("[autofocus]");
    var edit = inside ? target.querySelector("a[href]") : null;
    var heading = dialog.querySelector("h2[tabindex]");
    var first = notice || field || edit || heading;
    if (first) {
      first.focus({ preventScroll: true });
    }
  });

  // Calls still in progress (scheduled, collecting, voting, or decided) carry data-poll, the URL
  // of their card. Refresh them now and then, so a page left open shows the call opening,
  // voting, the decision, and Mark done at meal time. Skip a card while someone is using it, so
  // a refresh never replaces it under them or a screen reader (#336): an open form, typing in a
  // field, a field changed and not saved yet in a form that's showing, a request in flight, a
  // pointer pressed on it (for up to 30 seconds), a tap or click in it in the last 45 seconds, or
  // focus that a keyboard, a screen reader, or a switch put in it, while the window has focus and
  // for up to 3 minutes after the last key or focus move in the card. The changed field, the
  // request, and the tap don't rely on focus, which Safari doesn't give a tapped checkbox or
  // button, and VoiceOver on an iPhone can read a card without moving it. A button, checkbox, or
  // radio focused by a tap or click holds the card no longer than the tap does: Chrome focuses a
  // tapped one and keeps it there, and HTMX keeps that focus across the swap, so the card would
  // never refresh. A card skipped while focus is in it refreshes as soon as focus leaves, if
  // nothing else holds it. A refresh that brings the card unchanged swaps nothing into it (below).
  // A save swaps in a new card, whose fields start unchanged. A closed form's changes don't hold
  // the card: a refresh that brings a changed card drops them, and one that brings it unchanged
  // keeps them. Skip hidden tabs; coming back to one catches up at once (#467, below).
  //
  // The card is the poll's source, so it shares the card's hx-sync: a tap replaces a poll in
  // flight, and its answer can't overwrite the tap's. A poll never starts while a save is in
  // flight, since that would abort the save.
  //
  // A refresh that fails doesn't repeat every 45 seconds forever. A 403 or 404 (a guest no longer
  // invited, a call that's gone) won't change, so that card stops refreshing; a save that swaps
  // in a new card starts it again. No network, no answer in time, or another error slows every
  // card's refresh, twice as long each round up to 10 minutes. Any request that works, or the
  // browser coming back online, goes back to 45 seconds. A 401 needs nothing: its HX-Redirect
  // sends the page to sign in.
  var POLL_MS = 45000;
  var POLL_MAX_MS = 600000;

  // How often something runs, slowed after failures: the cards' refresh here, and the page's check
  // below (#468), each on its own pace.
  function pace(every, round) {
    return { every: every, delay: every, started: 0, timer: 0, slowed: false, answered: false, round: round };
  }
  var cardPace = pace(POLL_MS, pollRound);

  function isPoll(event) {
    var target = event.detail && event.detail.target;
    return !isSave(event) && target instanceof Element && target.hasAttribute("data-poll");
  }

  // Time the next round from the start of this one, so a failure that comes in late doesn't
  // add its wait on top.
  function nextRound(p) {
    window.clearTimeout(p.timer);
    p.timer = window.setTimeout(p.round, Math.max(0, p.started + p.delay - Date.now()));
  }

  function startRound(p) {
    p.started = Date.now();
    p.slowed = false; // whether a failure in this round already slowed the next
    p.answered = false; // whether a refresh in this round worked
    nextRound(p);
  }

  // Once a round: three cards that can't reach the server wait twice as long, not eight times.
  // A refresh in the same round that worked wins, so one card's error doesn't slow the rest.
  function slowDown(p) {
    if (p.slowed || p.answered) {
      return;
    }
    p.slowed = true;
    p.delay = Math.min(p.delay * 2, POLL_MAX_MS);
    nextRound(p);
  }

  function pollFailed(event) {
    if (isPoll(event)) {
      slowDown(cardPace);
    }
  }

  // Back to the usual pace (every 45 seconds for the cards), timed from the round's start, so a
  // round overdue at that pace runs now: the cards that waited catch up at once.
  function backToNormal(p) {
    if (p.delay !== p.every) {
      p.delay = p.every;
      nextRound(p);
    }
  }

  // The server answers again: the cards and the page's check both go back to their usual pace.
  function answering() {
    backToNormal(cardPace);
    backToNormal(pagePace);
  }

  document.addEventListener("htmx:sendError", pollFailed);
  document.addEventListener("htmx:timeout", pollFailed);
  // A poll a tap replaced ends in an abort, also with status 0, so only the error events above
  // count a refresh that got no answer.
  document.addEventListener("htmx:afterRequest", function (event) {
    var status = event.detail && event.detail.xhr ? event.detail.xhr.status : 0;
    // Any request that works, a tap's save as well as a refresh, means the server answers again,
    // so the other cards don't keep waiting up to 10 minutes.
    if (status >= 200 && status < 300) {
      cardPace.answered = true;
      answering();
      return;
    }
    if (!isPoll(event)) {
      return;
    }
    if (status === 403 || status === 404) {
      event.detail.target.removeAttribute("data-poll");
    } else if (status >= 400 && status !== 401) {
      slowDown(cardPace);
    }
  });
  // The browser says the network is back: don't wait out a long backoff to find out.
  window.addEventListener("online", answering);

  var TYPING = "textarea, select, input:not([type=hidden]):not([type=radio]):not([type=checkbox])";
  var POINTER_FOCUS_MS = 1000; // focus this soon after a pointer goes down or up is the pointer's
  var FOCUS_HOLD_MS = 180000; // focus holds a card this long after the last key or focus move in it
  var PRESS_MAX_MS = 30000; // a press longer than this lost its pointerup, as to a context menu

  var pressing = null; // what a pointer is pressed on, until it lifts
  var pointerAt = 0; // when a pointer last went down or up
  var focusByPointer = false; // whether the focus now came from a tap or click
  var focusId = "";
  var usedAt = {}; // card id: when a tap or click was last in it
  var keptAt = {}; // card id: when a key or a focus move was last in it
  var due = {}; // card id: a refresh skipped it, so it's waiting

  // A tap, key, or focus move in a card counts for the card, and anywhere in <main>, for the page
  // as a whole (#468), under its id, "content"; in the line saying the page changed, for that.
  function note(times, event) {
    var at = event.target instanceof Element ? event.target : null;
    var card = at ? at.closest("[data-poll]") : null;
    if (card && card.id) {
      times[card.id] = Date.now();
    }
    var page = at ? at.closest("#content, #page-changed") : null;
    if (page) {
      times[page.id] = Date.now();
    }
  }
  function noteUse(event) {
    note(usedAt, event);
  }
  document.addEventListener(
    "pointerdown",
    function (event) {
      pressing = event.target; // a press holds the card while it lasts; the click is the tap
      pointerAt = Date.now();
    },
    true
  );
  function lifted() {
    pressing = null;
    pointerAt = Date.now();
  }
  document.addEventListener("pointerup", lifted, true);
  document.addEventListener("pointercancel", lifted, true);
  // A right click or long press opens a menu, and switching away leaves the window: either can
  // swallow the pointerup.
  function released() {
    pressing = null;
  }
  document.addEventListener("contextmenu", released, true);
  window.addEventListener("blur", released);
  document.addEventListener(
    "keydown",
    function (event) {
      note(keptAt, event);
    },
    true
  );
  // A tap ends in a click, and VoiceOver and TalkBack activate a control with a click and no
  // pointer, as do Enter and Space on a button. A press that ends in a menu isn't a tap.
  document.addEventListener("click", noteUse, true);
  document.addEventListener(
    "focusin",
    function (event) {
      var id = event.target instanceof Element ? event.target.id : "";
      // HTMX puts focus back on the control with the same id in the card it swaps in: the same
      // focus as before, however long the save took.
      var back = Boolean(id) && id === focusId;
      focusByPointer = Date.now() - pointerAt < POINTER_FOCUS_MS || (back && focusByPointer);
      focusId = id;
      if (!back) {
        note(keptAt, event); // a refresh putting focus back isn't the member moving it
      }
    },
    true
  );

  // The option a drop-down select shows until someone picks another: the last one marked
  // selected, or else the first one that isn't disabled. This assumes a drop-down: a list box
  // (size > 1) with none marked shows none, and cards have no list boxes.
  function defaultIndex(select) {
    var first = -1;
    for (var i = select.options.length - 1; i >= 0; i -= 1) {
      if (select.options[i].defaultSelected) {
        return i;
      }
      if (!select.options[i].disabled) {
        first = i;
      }
    }
    return first;
  }

  function changed(field) {
    if (field.type === "checkbox" || field.type === "radio") {
      return field.checked !== field.defaultChecked;
    }
    if (field instanceof HTMLSelectElement) {
      if (!field.multiple) {
        return field.selectedIndex !== defaultIndex(field);
      }
      for (var i = 0; i < field.options.length; i += 1) {
        if (field.options[i].selected !== field.options[i].defaultSelected) {
          return true;
        }
      }
      return false;
    }
    // A number or time field with something unfinished in it reads as "".
    return field.value !== field.defaultValue || Boolean(field.validity && field.validity.badInput);
  }

  // In a card, a closed form's changes don't count (a refresh that brings a changed card drops
  // them). On the page as a whole (#468), they do outside open cards: a draft in a form someone
  // folded away holds it. The page's swap keeps open cards in place, drafts and all, so a draft
  // folded in a card doesn't hold the page.
  function unsavedIn(card) {
    var page = card.id === "content";
    var fields = card.querySelectorAll("textarea, select, input:not([type=hidden])");
    for (var i = 0; i < fields.length; i += 1) {
      var folded = Boolean(fields[i].closest("details:not([open])"));
      var counts = !folded || (page && !fields[i].closest(".event[data-poll]"));
      if (counts && changed(fields[i])) {
        return true;
      }
    }
    return false;
  }

  // Focus in the card that holds it: typing in a field, or any focus a pointer didn't put there,
  // while the window has focus, for up to 3 minutes after the last key or focus move in the card.
  // A member who switched apps, or left the page with focus on In, sees the card catch up.
  function focusHolds(card) {
    var focused = document.activeElement;
    if (!focused || !card.contains(focused) || !document.hasFocus()) {
      return false;
    }
    if (Date.now() - (keptAt[card.id] || 0) >= FOCUS_HOLD_MS) {
      return false;
    }
    return focused.matches(TYPING) || !focusByPointer;
  }

  // An open form: in a card, any open <details>. On the page as a whole (<main>, #468), one that
  // someone opened, not one the server sent open, such as History's Log a meal before anything
  // is logged, or the page would never refresh.
  var openAsServed = new WeakSet();

  function formOpen(holder) {
    var open = holder.querySelectorAll("details[open]");
    for (var i = 0; i < open.length; i += 1) {
      if (holder.id !== "content" || !openAsServed.has(open[i])) {
        return true;
      }
    }
    return false;
  }

  function servedOpen(root) {
    if (root instanceof Element) {
      var open = root.querySelectorAll("details[open]");
      for (var i = 0; i < open.length; i += 1) {
        openAsServed.add(open[i]);
      }
      if (root.matches("details[open]")) {
        openAsServed.add(root);
      }
    }
  }

  // sinceUse: whether a tap or click in the last 45 seconds holds the card. `card` is a card, or
  // <main> for the page as a whole.
  function inUse(card, sinceUse) {
    var busy = card.classList.contains("htmx-request") || card.querySelector(".htmx-request");
    return Boolean(busy || heldBy(card, sinceUse));
  }

  // In use, a request in flight aside: the page's check (#468) tells a save from a card's refresh.
  function heldBy(card, sinceUse) {
    var pressed = pressing instanceof Node && card.contains(pressing) && Date.now() - pointerAt < PRESS_MAX_MS;
    var recent = sinceUse && Date.now() - (usedAt[card.id] || 0) < POLL_MS;
    return Boolean(pressed || recent || focusHolds(card) || formOpen(card) || unsavedIn(card));
  }

  function refresh(card) {
    delete due[card.id];
    window.htmx.ajax("GET", card.getAttribute("data-poll"), { source: card, target: card, swap: "outerHTML" });
  }

  function pollRound() {
    startRound(cardPace);
    if (document.hidden || !window.htmx) {
      return;
    }
    var cards = document.querySelectorAll("[data-poll]");
    for (var i = 0; i < cards.length; i += 1) {
      if (inUse(cards[i], true)) {
        due[cards[i].id] = true;
      } else {
        refresh(cards[i]);
      }
    }
  }

  // Focus leaving a card a refresh skipped: refresh it now, unless something else holds it, such
  // as an open form. A tap in the last 45 seconds doesn't: whoever tapped it has moved on.
  document.addEventListener("focusout", function (event) {
    var card = event.target instanceof Element ? event.target.closest("[data-poll]") : null;
    var next = event.relatedTarget;
    if (!card || !due[card.id] || (next instanceof Node && card.contains(next))) {
      return;
    }
    window.setTimeout(function () {
      var open = card.isConnected && card.hasAttribute("data-poll");
      if (open && !document.hidden && window.htmx && !inUse(card, false)) {
        refresh(card);
      }
    }, 0);
  });

  // A refresh that brings the card exactly as the server last sent it swaps nothing into the card,
  // so a screen reader reading it is never disturbed, focus or no focus. It compares what the
  // server sent, as the browser parses it, never the card on the page, which the member may have
  // changed (a ticked box, an open form). The den's state, out of band, still swaps. A save shows
  // the card fresh, so a refresh it was waiting for isn't needed any more.
  var served = {}; // card id: the card as the server last sent it, without data-announce

  function asServed(card) {
    var copy = card.cloneNode(true);
    copy.removeAttribute("data-announce");
    return copy.outerHTML;
  }

  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail && event.detail.target;
    if (!(target instanceof Element) || !target.id || !target.matches(".event") || !event.detail.shouldSwap) {
      return;
    }
    var text = typeof event.detail.serverResponse === "string" ? event.detail.serverResponse : "";
    // An inert document: nothing in it loads or runs, and it never reaches the page.
    var fresh = new DOMParser().parseFromString(text, "text/html").getElementById(target.id);
    var html = fresh ? asServed(fresh) : null;
    if (isPoll(event) && html !== null && html === served[target.id]) {
      event.detail.swapOverride = "none";
    }
    if (html !== null) {
      served[target.id] = html;
    }
    if (isSave(event)) {
      delete due[target.id];
    }
  });

  // The cards as the page arrived, before anyone changed them: app.js runs before HTMX processes
  // the page.
  var arrived = document.querySelectorAll(".event[data-poll]");
  for (var a = 0; a < arrived.length; a += 1) {
    served[arrived[a].id] = asServed(arrived[a]);
  }

  cardPace.started = Date.now();
  nextRound(cardPace);

  // A page left open also shows what other people change, without a reload (#468, spec 6.15):
  // Today, a call's page, History, and Stats, which base.html marks with data-page-check on <body>
  // when they're shown at their own address. While the tab shows, about once a minute, the page
  // fetches itself, as whoever is signed in, so it can only ever show what they may see; nothing
  // household-wide says that something changed. It compares the new <main> as the server sent it
  // with the last one the server sent, never the page as it is now, and changes nothing when
  // they match. Open calls' cards refresh themselves (above), so each counts only as its id and
  // address: a call appearing, finishing, or moving counts, and a card changing doesn't. The den,
  // its caption, the rain down the page's edges, and the notifications banner don't count at
  // all, since their scripts change them. The den's state (#den-state) is compared by itself: a
  // new one replaces the old in place, as a card's swap brings one, and fun.js follows it.
  //
  // A changed page swaps in quietly, part by part: every part the server sent as it did before
  // stays where it is, drafts and all, and so do open cards, the den, and the banner, so the den
  // doesn't start over, a card's own refresh and saves carry on, and a screen reader reading an
  // unchanged part isn't disturbed. Only what changed is replaced, keeping the scroll and the
  // focus (by id, as HTMX does). While anything on the page is in use, by the cards' rules, and
  // also a field changed in a closed form, it doesn't swap: a line says the page has changed,
  // with Refresh, and the status line says so once, after any words a save is saying; the page
  // swaps by itself once nothing holds it. A card's refresh in flight only delays the swap a
  // moment, without the line. A changed page that waited more than a few seconds, or one a save
  // since may have made out of date, is fetched again before it's swapped in. A check that fails
  // or takes over 15 seconds slows down as the cards' refresh does. A 403 or 404 stops it. A
  // page that's no longer itself, such as the sign-in page after the session ended, loads again,
  // which goes to sign in.
  //
  // Coming back to the tab after 30 seconds or more away (#467), or a push arriving while it
  // shows (#469; sw.js tells every open tab, where the browser runs it for the push), refreshes
  // the cards and checks the page at once, and the usual pace carries on from there. A push to
  // a hidden tab waits until it shows.
  var CHECK_MS = 60000;
  var CHECK_TIMEOUT_MS = 15000; // as HTMX's timeout in base.html
  var FREE_MS = 5000; // how often a waiting change looks again for a moment the page is free
  var SETTLE_MS = 1000; // a card's refresh in flight: look again this soon, quietly
  var STALE_MS = 5000; // a waiting page older than this is fetched again before it swaps in
  var AWAY_MS = 30000; // away this long, coming back catches up at once
  var SAYING_MS = 2000; // the status line's words get this long before the page's line follows
  var CHANGED = "This page has changed.";
  var KEEP = [".den", ".den-caption", ".edge-wx", "#push-nudge"];
  var OPEN_CARD = ".event[data-poll]";
  var ANCHORS = KEEP.concat([OPEN_CARD]).join(", ");
  var SKIP = KEEP.concat([OPEN_CARD, "#den-state"]).join(", ");
  var checked = document.body.hasAttribute("data-page-check");
  var pagePace = pace(CHECK_MS, checkRound);
  var servedPage = null; // <main> as the server last sent it, without what doesn't count
  var servedDen = null; // #den-state as the server last sent it with the page
  var servedPart = new WeakMap(); // each part of <main>: how the server last sent it
  var waiting = null; // a changed page, while someone is using this one
  var checking = false;
  var forced = false; // Refresh asked for the page being fetched
  var freeTimer = 0;
  var changedLine = null;

  // A node as it counts: open cards as their id and address only, and the den, its state, and the
  // banner as nothing.
  function copyOf(node) {
    if (!(node instanceof Element)) {
      return node.nodeType + ":" + node.textContent;
    }
    var copy = node.cloneNode(true);
    var skip = Array.prototype.slice.call(copy.querySelectorAll(SKIP));
    if (copy.matches(SKIP)) {
      skip.push(copy);
    }
    skip.forEach(function (part) {
      part.textContent = "";
      part.getAttributeNames().forEach(function (name) {
        if (name !== "id" && name !== "data-poll") {
          part.removeAttribute(name);
        }
      });
    });
    return copy.outerHTML;
  }

  // The live element a fresh one stands for, where it must stay: the den, its caption, the edge
  // rain, the banner, or an open card with the same id.
  function counterpart(node, main) {
    for (var i = 0; i < KEEP.length; i += 1) {
      if (node.matches(KEEP[i])) {
        return main.querySelector(KEEP[i]);
      }
    }
    if (node.matches(OPEN_CARD) && node.id) {
      var card = document.getElementById(node.id);
      return card && card.matches(OPEN_CARD) && main.contains(card) ? card : null;
    }
    return null;
  }

  function sameAttributes(live, fresh) {
    live.getAttributeNames().forEach(function (name) {
      if (!fresh.hasAttribute(name)) {
        live.removeAttribute(name);
      }
    });
    fresh.getAttributeNames().forEach(function (name) {
      if (live.getAttribute(name) !== fresh.getAttribute(name)) {
        live.setAttribute(name, fresh.getAttribute(name));
      }
    });
  }

  // Make `live`'s children `fresh`'s without moving what stays: an element KEEP names or an open
  // card (and whatever holds it), or, at the top of <main>, a part the server sent as before. What
  // stays never leaves the page, so animations carry on, and so do a draft, an open form, and a
  // save on its way. The rest goes in around it. `added` collects what came in.
  function graft(live, fresh, main, top, added) {
    var wanted = [];
    var kept = [];
    function stay(node, copy) {
      kept.push(node);
      wanted.push(node);
      if (top) {
        servedPart.set(node, copy);
      }
    }
    Array.prototype.slice.call(fresh.childNodes).forEach(function (node) {
      var copy = top ? copyOf(node) : null;
      var own = node instanceof Element ? counterpart(node, main) : null;
      if (own && own.parentNode === live && kept.indexOf(own) < 0) {
        stay(own, copy);
        return;
      }
      if (top) {
        var same = Array.prototype.slice.call(live.childNodes).filter(function (old) {
          return kept.indexOf(old) < 0 && servedPart.get(old) === copy;
        })[0];
        if (same) {
          stay(same, copy);
          return;
        }
      }
      var anchors = node instanceof Element ? node.querySelectorAll(ANCHORS) : [];
      for (var i = 0; i < anchors.length; i += 1) {
        var child = counterpart(anchors[i], main);
        while (child && child.parentNode !== live) {
          child = child.parentNode;
        }
        if (child && child.tagName === node.tagName && kept.indexOf(child) < 0) {
          sameAttributes(child, node);
          graft(child, node, main, false, added);
          stay(child, copy);
          return;
        }
      }
      wanted.push(node);
      added.push(node);
      if (top) {
        servedPart.set(node, copy);
      }
    });
    Array.prototype.slice.call(live.childNodes).forEach(function (node) {
      if (kept.indexOf(node) < 0) {
        live.removeChild(node);
      }
    });
    wanted.forEach(function (node, i) {
      if (live.childNodes[i] !== node) {
        live.insertBefore(node, live.childNodes[i] || null);
      }
    });
  }

  // What the server sent, as it arrives: the cards as they were sent, and the forms it sent open.
  function welcome(node) {
    if (!(node instanceof Element)) {
      return;
    }
    servedOpen(node);
    var fresh = Array.prototype.slice.call(node.querySelectorAll(OPEN_CARD));
    if (node.matches(OPEN_CARD)) {
      fresh.push(node);
    }
    fresh.forEach(function (card) {
      served[card.id] = asServed(card);
      delete due[card.id];
    });
  }

  function servedParts(main) {
    Array.prototype.slice.call(main.childNodes).forEach(function (node) {
      servedPart.set(node, copyOf(node));
    });
  }

  // The status line's words after any a save is still saying, so neither cuts the other off.
  var sayLater = 0;
  function announceAfterSaves(text) {
    window.clearTimeout(sayLater);
    var wait = announcedAt + SAYING_MS - Date.now();
    if (wait > 0) {
      sayLater = window.setTimeout(function () {
        announceAfterSaves(text);
      }, wait);
      return;
    }
    announce(text);
  }

  function changedLineOf() {
    if (changedLine) {
      return changedLine;
    }
    var main = document.getElementById("content");
    changedLine = document.createElement("div");
    changedLine.className = "page-changed";
    changedLine.setAttribute("id", "page-changed");
    changedLine.hidden = true;
    var words = document.createElement("p");
    words.textContent = CHANGED;
    var button = document.createElement("button");
    button.setAttribute("type", "button");
    button.setAttribute("id", "page-changed-refresh");
    button.className = "button";
    button.textContent = "Refresh";
    // Asked for: swap now, in use or not, and put focus on the page (Safari doesn't focus a
    // clicked button, so the line going wouldn't). A page that waited a while is fetched again
    // first.
    button.addEventListener("click", function () {
      if (waiting && Date.now() - waiting.at <= STALE_MS) {
        swapPage();
      } else {
        forced = true;
        checkRound();
      }
      var page = document.getElementById("content");
      if (page) {
        page.focus({ preventScroll: true });
      }
    });
    changedLine.appendChild(words);
    changedLine.appendChild(button);
    main.parentNode.insertBefore(changedLine, main);
    return changedLine;
  }

  function lineHasFocus() {
    return Boolean(changedLine && document.activeElement && changedLine.contains(document.activeElement));
  }

  // Focus on the line holds the page as focus in a card holds the card: while the window has
  // focus, for up to 3 minutes after the last key or focus move there.
  function lineHolds() {
    return Boolean(changedLine && !changedLine.hidden && focusHolds(changedLine));
  }

  // The line goes; focus on it goes to the page.
  function hideLine() {
    window.clearTimeout(sayLater); // nothing to say once the line is gone
    if (!changedLine || changedLine.hidden) {
      return;
    }
    var focused = lineHasFocus();
    changedLine.hidden = true;
    var main = document.getElementById("content");
    if (focused && main) {
      main.focus({ preventScroll: true });
    }
  }

  function dropWaiting() {
    waiting = null;
    window.clearTimeout(freeTimer);
    hideLine();
  }

  function swapPage() {
    var main = document.getElementById("content");
    var next = waiting;
    waiting = null;
    window.clearTimeout(freeTimer);
    if (!main || !next) {
      hideLine();
      return;
    }
    var x = window.scrollX;
    var y = window.scrollY;
    var focused = document.activeElement;
    var inMain = focused instanceof Element && focused !== main && main.contains(focused);
    var focusedId = inMain ? focused.id : "";
    var added = [];
    graft(main, document.importNode(next.page, true), main, true, added);
    servedPage = next.copy;
    added.forEach(welcome);
    if (window.htmx) {
      window.htmx.process(main);
    }
    // Focus back where it was: on the same element if it stayed (moving a kept card can blur it),
    // or the new one with its id.
    if (inMain && document.activeElement !== focused) {
      var again = main.contains(focused) ? focused : focusedId ? document.getElementById(focusedId) : null;
      if (again && main.contains(again)) {
        again.focus({ preventScroll: true });
      }
    }
    hideLine();
    window.scrollTo(x, y);
    // fun.js follows the den's new state, as after a card's swap.
    main.dispatchEvent(new CustomEvent("dinnerbell:page-swapped", { bubbles: true }));
  }

  // A save in flight: a request from anything on the page but an open card's own refresh.
  function savingIn(main) {
    return Array.prototype.slice.call(main.querySelectorAll(".htmx-request")).some(function (busy) {
      return !busy.matches(OPEN_CARD);
    });
  }

  // Swap the waiting page in once nothing holds this one; until then, say it has changed.
  function swapWhenFree() {
    window.clearTimeout(freeTimer);
    var main = document.getElementById("content");
    if (!waiting || !main) {
      return;
    }
    if (lineHolds() || savingIn(main) || heldBy(main, true)) {
      var line = changedLineOf();
      if (line.hidden) {
        line.hidden = false;
        announceAfterSaves(CHANGED);
      }
      freeTimer = window.setTimeout(swapWhenFree, FREE_MS);
    } else if (main.querySelector(".htmx-request")) {
      freeTimer = window.setTimeout(swapWhenFree, SETTLE_MS); // a card's refresh: a moment
    } else if (Date.now() - waiting.at > STALE_MS) {
      checkRound(); // fetch it again, then swap
    } else {
      swapPage();
    }
  }

  // A save that works may change what the waiting page shows, so fetch it again before swapping.
  document.addEventListener("htmx:afterRequest", function (event) {
    var status = event.detail && event.detail.xhr ? event.detail.xhr.status : 0;
    if (waiting && isSave(event) && status >= 200 && status < 300) {
      waiting.at = 0;
    }
  });

  // The den's state by itself: replace it in place, which disturbs nobody, and fun.js follows.
  // Not when a card's swap brought one since this check set out: that one is newer.
  var checkStartedAt = 0;
  var denElement = document.getElementById("den-state");
  var denChangedAt = 0;
  document.addEventListener("htmx:afterSettle", function () {
    var den = document.getElementById("den-state");
    if (den !== denElement) {
      denElement = den;
      denChangedAt = Date.now();
    }
  });

  function denArrived(fresh) {
    var den = fresh.querySelector("#den-state");
    var html = den ? den.outerHTML : null;
    if (html === null || html === servedDen) {
      return;
    }
    servedDen = html;
    var main = document.getElementById("content");
    var live = document.getElementById("den-state");
    if (!main || !live || !main.contains(live) || live.outerHTML === html || denChangedAt >= checkStartedAt) {
      return;
    }
    var now = document.importNode(den, true);
    live.parentNode.insertBefore(now, live);
    live.parentNode.removeChild(live);
    servedPart.set(now, copyOf(now));
    denElement = now;
    main.dispatchEvent(new CustomEvent("dinnerbell:page-swapped", { bubbles: true }));
  }

  function pageArrived(text) {
    var force = forced;
    forced = false;
    var doc = new DOMParser().parseFromString(text, "text/html");
    var fresh = doc.getElementById("content");
    if (!fresh || !doc.body || !doc.body.hasAttribute("data-page-check")) {
      window.location.reload();
      return;
    }
    var scripts = fresh.querySelectorAll("script");
    for (var i = 0; i < scripts.length; i += 1) {
      scripts[i].parentNode.removeChild(scripts[i]);
    }
    denArrived(fresh);
    var copy = copyOf(fresh);
    if (copy === servedPage) {
      dropWaiting(); // as it was after all: nothing to wait for
      return;
    }
    waiting = { page: fresh, copy: copy, at: Date.now() };
    if (force) {
      swapPage();
    } else {
      swapWhenFree();
    }
  }

  function stopChecking() {
    checked = false;
    window.clearTimeout(pagePace.timer);
  }

  function checkRound() {
    if (!checked) {
      return;
    }
    startRound(pagePace);
    if (document.hidden || checking) {
      return;
    }
    checking = true;
    checkStartedAt = Date.now();
    var controller = window.AbortController ? new window.AbortController() : null;
    var timeout = window.setTimeout(function () {
      if (controller) {
        controller.abort();
      }
    }, CHECK_TIMEOUT_MS);
    window
      .fetch(window.location.pathname + window.location.search, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "text/html" },
        signal: controller ? controller.signal : undefined,
      })
      .then(function (response) {
        if (response.status === 403 || response.status === 404) {
          stopChecking();
          return null;
        }
        if (response.redirected || response.status === 401 || (response.status >= 300 && response.status < 400)) {
          window.location.reload();
          return null;
        }
        if (!response.ok) {
          slowDown(pagePace);
          return null;
        }
        answering();
        return response.text();
      })
      .then(
        function (text) {
          window.clearTimeout(timeout);
          checking = false;
          if (typeof text === "string") {
            pageArrived(text);
          } else {
            forced = false;
          }
        },
        // No network, no answer in 15 seconds: only these slow the check, not a mistake of this
        // script's.
        function () {
          window.clearTimeout(timeout);
          checking = false;
          forced = false;
          slowDown(pagePace);
        }
      );
  }

  function catchUp() {
    pollRound();
    checkRound();
  }

  var hiddenAt = document.hidden ? Date.now() : null;
  var pushedWhileHidden = false;

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      hiddenAt = Date.now();
      return;
    }
    var away = hiddenAt !== null && Date.now() - hiddenAt >= AWAY_MS;
    hiddenAt = null;
    if (away || pushedWhileHidden) {
      pushedWhileHidden = false;
      catchUp();
    }
  });

  // sw.js posts {type: "dinnerbell:changed"} to every open tab when a push arrives (#469), and
  // nothing else: no part of the notification.
  var worker = window.navigator && window.navigator.serviceWorker;
  if (worker && worker.addEventListener) {
    worker.addEventListener("message", function (event) {
      if (!event.data || event.data.type !== "dinnerbell:changed") {
        return;
      }
      if (document.hidden) {
        pushedWhileHidden = true;
      } else {
        catchUp();
      }
    });
    if (worker.startMessages) {
      worker.startMessages();
    }
  }

  document.addEventListener("htmx:load", function (event) {
    servedOpen(event.target);
  });

  var content = document.getElementById("content");
  if (content) {
    servedOpen(content);
    if (checked) {
      servedPage = copyOf(content);
      var den = content.querySelector("#den-state");
      servedDen = den ? den.outerHTML : null;
      servedParts(content);
      pagePace.started = Date.now();
      nextRound(pagePace);
    }
  }

  // Settings that save as you change them: the boxes and radios of a form marked data-autosave, on
  // Preferences and a guest's page. Each change posts by itself, never the whole form, so it can't
  // save back an old value of another setting. `changed` names it in a form with several: a box's
  // data-changed, or its name. The server answers with everything in the form that's on as stored
  // (web/autosave.py), and the page shows that. Nothing is swapped, so focus and scroll stay put.
  //
  // A form's changes go one at a time, in order, so the last one tapped is the one stored. A second
  // tap on a control whose first is still waiting replaces it. A control with a change on its way
  // keeps what was tapped until that change is answered. Leaving the page is the exception: what's
  // waiting goes out at once, beside a change already on its way.
  //
  // No answer (the connection dropped, it took too long, or a server or proxy error) doesn't mean it
  // wasn't saved, or won't be. The next answer says what's stored, or with nothing else to send, this
  // page read again does. If that fails too, the control shows neither on nor off until something
  // says.
  //
  // In a form marked data-in-order (dietary needs), each change also carries this page's ID and a
  // number that goes up. The server leaves out a change older than one it has seen from this page, so
  // the last tap is stored whatever order they arrive in, and counts a change that comes twice once,
  // so one that gets no answer is sent once more before anything is said (services/taps.py).
  var AUTOSAVE = "form[data-autosave]";
  var AUTOSAVE_MS = 15000; // as HTMX's timeout in base.html
  var BAR_COLORS = { light: "#faf6f0", dark: "#1c1714" }; // as base.html's theme-color
  var AGAIN = "No answer yet. Trying again\u2026";
  var CHECKING = "No answer yet. Checking what's saved\u2026";
  var NOT_STORED = "Not saved yet. Try again."; // "yet": the server may still be working on it
  var UNSURE = "This might not have saved.";
  var UNSURE_BANNER = "This might not have saved. Check your connection, then reload the page to see.";
  var PAGE_ID = Array.prototype.map
    .call(window.crypto.getRandomValues(new Uint8Array(16)), function (byte) {
      return (byte + 256).toString(16).slice(1);
    })
    .join("");
  var taps = 0;
  var savers = new WeakMap();

  function choices(form) {
    return Array.prototype.slice.call(form.querySelectorAll("input[type=checkbox], input[type=radio]"));
  }

  function valueOf(input) {
    return input.name + "=" + input.value;
  }

  // A box is a control of its own; radios with one name are one control.
  function controlOf(input) {
    return input.type === "radio" ? input.name : valueOf(input);
  }

  function saverOf(form) {
    var saver = savers.get(form);
    if (!saver) {
      var stored = choices(form).filter(function (input) {
        return input.defaultChecked; // as the server drew it
      });
      saver = {
        stored: stored.map(valueOf), // what's on, as the server last said
        sending: [],
        waiting: [],
        newest: {}, // control: the last change tapped on it, which is the one that says how it went
        crossed: false, // whether leaving sent changes at once, so their answers may cross
        unsure: [], // changes that got no answer, so they may be stored or not
        look: false, // whether `stored` may be out of date, since a change got no answer
        looking: null, // the AbortController of the page being read again
      };
      savers.set(form, saver);
    }
    return saver;
  }

  function has(changes, control) {
    return changes.some(function (change) {
      return change.control === control;
    });
  }

  function isPending(saver, control) {
    return has(saver.sending.concat(saver.waiting), control);
  }

  function isNewest(change) {
    return saverOf(change.form).newest[change.control] === change;
  }

  // Light or dark, on the page it's chosen on: what base.html draws for the choice.
  function showMode(form) {
    var chosen = form.hasAttribute("data-page-mode") && form.querySelector("input[name=mode]:checked");
    if (!chosen) {
      return;
    }
    var auto = chosen.value === "auto";
    if (auto) {
      document.documentElement.removeAttribute("data-theme");
    } else {
      document.documentElement.setAttribute("data-theme", chosen.value);
    }
    document.querySelector("meta[name=color-scheme]").content = auto ? "light dark" : chosen.value;
    document.querySelectorAll("meta[name=theme-color]").forEach(function (meta) {
      meta.remove();
    });
    (auto ? ["light", "dark"] : [chosen.value]).forEach(function (mode) {
      var meta = document.createElement("meta");
      meta.name = "theme-color";
      meta.content = BAR_COLORS[mode];
      if (auto) {
        meta.media = "(prefers-color-scheme: " + mode + ")";
      }
      document.head.appendChild(meta);
    });
  }

  function showStored(form) {
    var saver = saverOf(form);
    choices(form).forEach(function (input) {
      var control = controlOf(input);
      if (!isPending(saver, control) && !has(saver.unsure, control)) {
        input.indeterminate = false;
        input.checked = saver.stored.indexOf(valueOf(input)) >= 0;
      }
    });
    showMode(form);
    // This device says why it gets nothing while Reach me in is Slack (_push_controls.html).
    var slackOnly = document.getElementById("push-slack");
    if (slackOnly && form.querySelector("input[name=via]")) {
      slackOnly.hidden = saver.stored.indexOf("via=slack") < 0;
    }
  }

  function lineOf(input) {
    return (input.closest("fieldset") || input.form).querySelector("[data-save-note]");
  }

  // Say how a change went, on the line beside its setting. "Saved" fades, as a rating's does;
  // anything longer stays. Each tap empties its line, so a refusal or failure that's there appeared
  // since the last tap, and it stays above what the changes after it say.
  function sayBeside(change, text, kind) {
    var line = lineOf(change.input);
    Array.prototype.slice.call(line.children).forEach(function (part) {
      var words = part.firstElementChild;
      var repeats = part.children.length === 1 && words.textContent === text;
      if (words.className !== "save-error" || part.control === change.control || repeats) {
        part.remove();
      }
    });
    var part = document.createElement("span");
    var words = document.createElement("span");
    part.className = "save-part";
    part.control = change.control;
    words.className = kind || (text === "Saved" ? "saved" : "saved-stays");
    words.textContent = text;
    part.appendChild(words);
    line.appendChild(part);
    return part;
  }

  // Undo sets the control to `on` and saves that.
  function offerUndo(part, input, on) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = "link";
    button.textContent = "Undo";
    button.addEventListener("click", function () {
      input.indeterminate = false;
      input.checked = on;
      input.focus({ preventScroll: true }); // the button goes
      autosave(input, true);
    });
    part.appendChild(button);
  }

  // A refusal or failure. An Undo that didn't work can be tapped again.
  function sayError(change, text) {
    var part = sayBeside(change, text, "save-error");
    if (change.undo) {
      offerUndo(part, change.input, change.on);
    }
    return part;
  }

  function saidSaved(change) {
    delete unsaved[change.id];
    if (Object.keys(unsaved).length === 0) {
      setBanner("");
    }
  }

  function notSaved(change, beside, banner) {
    unsaved[change.id] = true;
    sayError(change, beside);
    setBanner(banner);
  }

  // The server said what's stored. Show it, and say how each change that got no answer went. There's
  // no Undo for those: this page can't tell whether the tap changed anything.
  function showAnswer(form, stored) {
    var saver = saverOf(form);
    var unsure = saver.unsure;
    saver.stored = stored;
    saver.unsure = [];
    saver.look = false;
    showStored(form);
    unsure.forEach(function (change) {
      if ((stored.indexOf(valueOf(change.input)) >= 0) !== change.on) {
        notSaved(change, NOT_STORED, NOT_STORED);
        return;
      }
      saidSaved(change);
      sayBeside(change, "Saved");
      announce("Saved");
    });
  }

  function saveAnswered(change, status, answer) {
    showAnswer(change.form, answer.checked);
    if (!isNewest(change)) {
      return; // a newer tap on it says how it went
    }
    saidSaved(change);
    if (status === 409) {
      sayError(change, answer.text).firstElementChild.setAttribute("role", "alert");
      return;
    }
    var undone = change.undo && answer.undo; // the server offers Undo only for a change it made
    var text = undone ? "Undone." : answer.text;
    var part = sayBeside(change, text);
    if (answer.undo && !undone) {
      offerUndo(part, change.input, !change.on);
    }
    announce(text);
  }

  // The server answered, but didn't take it: an expired form or session.
  function turnedAway(change) {
    showStored(change.form);
    if (isNewest(change)) {
      notSaved(change, "Not saved.", RELOAD);
    }
  }

  function unanswered(change) {
    var saver = saverOf(change.form);
    saver.look = true;
    if (!isNewest(change)) {
      return;
    }
    // Once more, first in line, if the server can tell it's the same change.
    var again = change.form.hasAttribute("data-in-order") && !change.again;
    if (again) {
      change.again = true;
      saver.waiting.unshift(change);
    } else {
      saver.unsure.push(change);
    }
    sayBeside(change, again ? AGAIN : CHECKING, "save-checking");
    announce(again ? AGAIN : CHECKING);
  }

  // Nothing says what's stored, so claim neither: a box shows mixed, and radios show none chosen. The
  // next tap on a box sends the same change again.
  function showUnsure(form) {
    saverOf(form).unsure.forEach(function (change) {
      choices(form).forEach(function (input) {
        if (controlOf(input) === change.control) {
          input.indeterminate = input.type === "checkbox";
          input.checked = input.type === "checkbox" && !change.on;
        }
      });
      notSaved(change, UNSURE, UNSURE_BANNER);
    });
    announce(""); // no longer checking; the banner speaks
  }

  function showSaving(form) {
    var saver = saverOf(form);
    form.classList.toggle("saving", Boolean(saver.sending.length || saver.looking));
  }

  // What `html`, this page as the server has it now, shows as on in `form`; null without the form,
  // as on the sign-in page.
  function storedIn(html, form) {
    var page = new DOMParser().parseFromString(html, "text/html");
    var same = Array.prototype.slice.call(page.querySelectorAll(AUTOSAVE)).filter(function (other) {
      return other.getAttribute("action") === form.getAttribute("action");
    })[0];
    if (!same) {
      return null;
    }
    return choices(same)
      .filter(function (input) {
        return input.defaultChecked;
      })
      .map(valueOf);
  }

  function lookUp(form) {
    var saver = saverOf(form);
    var controller = new AbortController();
    var timer = window.setTimeout(function () {
      controller.abort();
    }, AUTOSAVE_MS);
    saver.look = false;
    saver.crossed = false;
    saver.looking = controller;
    showSaving(form);
    window
      .fetch(window.location.pathname, {
        headers: { Accept: "text/html" },
        credentials: "same-origin",
        cache: "no-store",
        redirect: "manual",
        signal: controller.signal,
      })
      .then(function (response) {
        return response.ok ? response.text() : "";
      })
      .then(function (html) {
        return storedIn(html, form);
      })
      .catch(function () {
        return null;
      })
      .then(function (stored) {
        window.clearTimeout(timer);
        if (saver.looking !== controller) {
          return; // a newer change went out, and its answer says
        }
        saver.looking = null;
        showSaving(form);
        if (stored) {
          showAnswer(form, stored);
        } else {
          showUnsure(form);
        }
      });
  }

  function sendChange(change) {
    var saver = saverOf(change.form);
    var controller = new AbortController();
    var timer = window.setTimeout(function () {
      controller.abort();
    }, AUTOSAVE_MS);
    saver.sending.push(change);
    showSaving(change.form);

    window
      .fetch(change.form.action, {
        method: "POST",
        body: change.body,
        headers: { Accept: "application/json", "HX-Request": "true" },
        credentials: "same-origin",
        redirect: "manual",
        keepalive: true, // a tap just before leaving the page still saves
        signal: controller.signal,
      })
      .then(function (response) {
        var json = (response.headers.get("Content-Type") || "").indexOf("application/json") === 0;
        if (!json || (!response.ok && response.status !== 409)) {
          return { status: response.status };
        }
        return response.json().then(function (answer) {
          return { status: response.status, answer: answer };
        });
      })
      .catch(function () {
        return { status: 0 };
      })
      .then(function (result) {
        window.clearTimeout(timer);
        saver.sending.splice(saver.sending.indexOf(change), 1);
        showSaving(change.form);
        if (result.answer) {
          saveAnswered(change, result.status, result.answer);
        } else if (!result.status || result.status >= 500) {
          unanswered(change);
        } else if (saver.look) {
          change.again = true; // turned away, so there's no use, but an earlier one may be stored
          unanswered(change);
        } else {
          turnedAway(change);
        }
        if (result.status === 401) {
          window.location.assign("/"); // signed out: sign in again, as HTMX's HX-Redirect does
          return;
        }
        sendNext(change.form);
      });
  }

  function sendNext(form) {
    var saver = saverOf(form);
    if (saver.sending.length) {
      return;
    }
    if (saver.waiting.length) {
      if (saver.looking) {
        saver.looking.abort();
        saver.looking = null;
        saver.look = true; // still to do, unless this change is answered
      }
      sendChange(saver.waiting.shift());
    } else if (saver.look || saver.crossed) {
      lookUp(form);
    }
  }

  function autosave(input, undo) {
    var form = input.form;
    var saver = saverOf(form);
    var control = controlOf(input);
    var body = new URLSearchParams();
    body.set("csrf_token", form.elements.namedItem("csrf_token").value);
    body.set("changed", input.getAttribute("data-changed") || input.name);
    if (input.checked) {
      body.set(input.name, input.value);
    }
    taps += 1;
    if (form.hasAttribute("data-in-order")) {
      body.set("page", PAGE_ID);
      body.set("tap", String(taps));
    }
    function another(change) {
      return change.control !== control;
    }
    saver.waiting = saver.waiting.filter(another);
    saver.unsure = saver.unsure.filter(another);
    saver.newest[control] = {
      form: form,
      input: input,
      control: control,
      id: form.action + " " + control,
      on: input.checked,
      undo: Boolean(undo),
      again: false, // whether it's been sent a second time
      body: body,
    };
    saver.waiting.push(saver.newest[control]);
    lineOf(input).textContent = "";
    showMode(form);
    sendNext(form);
  }

  document.addEventListener("change", function (event) {
    var input = event.target;
    if (input instanceof HTMLInputElement && input.form && input.form.matches(AUTOSAVE)) {
      autosave(input);
    }
  });

  // Leaving the page: send what's still waiting now.
  window.addEventListener("pagehide", function () {
    document.querySelectorAll(AUTOSAVE).forEach(function (form) {
      var saver = saverOf(form);
      saver.crossed = saver.crossed || saver.sending.length + saver.waiting.length > 1;
      saver.waiting.splice(0).forEach(sendChange);
    });
  });

  // Copy (a new sign-in code, spec 6.15): a button with data-copy="id" puts that element's text
  // on the clipboard. It stays hidden where the clipboard isn't available.
  function showCopyButtons() {
    if (!navigator.clipboard || !window.isSecureContext) {
      return;
    }
    var buttons = document.querySelectorAll("button[data-copy]");
    for (var i = 0; i < buttons.length; i += 1) {
      buttons[i].hidden = false;
    }
  }
  document.addEventListener("click", function (event) {
    var button = event.target instanceof Element ? event.target.closest("button[data-copy]") : null;
    var source = button && document.getElementById(button.getAttribute("data-copy"));
    if (!source || !navigator.clipboard) {
      return;
    }
    function say(text) {
      button.textContent = text;
      window.setTimeout(function () {
        button.textContent = "Copy";
      }, 3000);
    }
    try {
      navigator.clipboard.writeText(source.textContent.trim()).then(
        function () {
          say("Copied");
        },
        function () {
          say("Couldn't copy");
        }
      );
    } catch (e) {
      say("Couldn't copy");
    }
  });
  showCopyButtons();
  document.addEventListener("htmx:afterSettle", showCopyButtons);
})();
