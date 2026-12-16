// SPDX-License-Identifier: AGPL-3.0-or-later
// Web push in the browser (spec 6.15). Loaded from /static on a member's pages while the web app
// is on, so the CSP needs no inline code.
//
// On Get the app and Preferences, it runs the Notifications controls. Where this browser can't
// take pushes (on iPhone and iPad, anywhere but the installed app; elsewhere, without
// PushManager), it says why instead. Turning on asks for permission (iOS needs the tap),
// registers /sw.js for the whole site if it isn't already, drops a subscription made with a
// different key (a changed secret key, say), subscribes, and sends the subscription to
// Dinnerbell with the page's CSRF token. Turn off unsubscribes and tells Dinnerbell.
//
// Dinnerbell ties a subscription to the sign-in that sent it, and forgets it when that session
// ends. So on every other page, in a browser tab or the installed app, an existing subscription is sent again
// (one POST, and none when this session sent it in the last 10 minutes): after a new sign-in, the
// device's notifications come back on their own.
//
// On those other pages, the banner (#463, #470) shows while this device has no notifications:
// the permission is unanswered, or allowed with no subscription for this key, and then its Turn
// on runs the card's turn-on, in place; or blocked, and then it says where to allow them (the
// device's settings on a phone's installed app, the browser's site settings elsewhere). Not now
// hides it on this device for 14 days. It and the re-send run in any browser that can take
// pushes, a tab or the installed app, but not on iPhone and iPad outside the installed app. A
// browser that allows notifications but refuses to subscribe counts as Not now; a later
// subscribe that works clears it.
(function () {
  "use strict";

  var meta = document.querySelector('meta[name="dinnerbell-push-key"]');
  if (!meta) {
    return;
  }
  var card = document.getElementById("notifications");
  var nudge = card ? null : document.getElementById("push-nudge");
  var ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  var installed = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window) || (ios && !installed)) {
    // Say why, rather than leave the card out: on an iPhone or iPad, only the Home Screen app
    // gets pushes (Safari and in-app browsers such as Slack's have no push at all). The banner
    // stays hidden there too.
    if (card) {
      document.getElementById("push-state").hidden = true;
      document.getElementById(ios && !installed ? "push-install" : "push-unsupported").hidden = false;
      card.hidden = false;
    }
    return;
  }

  // The device's own settings hold the permission only on a phone or tablet's installed app; on
  // a computer, even an installed app keeps it in the browser's site settings.
  var phone = ios || /Android/.test(navigator.userAgent);
  var deviceSettings = installed && phone;

  var STATES = {
    on: "Notifications are on for this device.",
    off: "Notifications are off for this device.",
    blocked: deviceSettings
      ? "Notifications are blocked for Dinnerbell. Allow them in your device's settings, then open this page again."
      : "Notifications are blocked for Dinnerbell. Allow them in your browser's site settings, then open this page again.",
    error: "That didn't work. Check your connection and try again."
  };
  var state = card && document.getElementById("push-state");
  var onButton = card && document.getElementById("push-on");
  var offButton = card && document.getElementById("push-off");

  function show(name, text) {
    state.textContent = text || STATES[name];
    onButton.hidden = name === "on" || name === "blocked";
    offButton.hidden = name !== "on";
  }

  function keyBytes(text) {
    var base64 = text.replace(/-/g, "+").replace(/_/g, "/");
    var raw = window.atob(base64 + "===".slice((base64.length + 3) % 4));
    var bytes = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i += 1) {
      bytes[i] = raw.charCodeAt(i);
    }
    return bytes;
  }

  var CANT_TEXT =
    "This browser couldn't turn on notifications. If it has a setting for push services, turn it on, then try again.";
  var KEY = keyBytes(meta.getAttribute("content") || "");

  function sameKey(buffer) {
    if (!buffer) {
      return false;
    }
    var other = new Uint8Array(buffer);
    if (other.length !== KEY.length) {
      return false;
    }
    for (var i = 0; i < KEY.length; i += 1) {
      if (other[i] !== KEY[i]) {
        return false;
      }
    }
    return true;
  }

  function csrfToken() {
    try {
      return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || "";
    } catch (e) {
      return "";
    }
  }

  // Posts a form to Dinnerbell. Resolves on a 2xx; rejects with the server's message on a 400.
  function post(path, fields) {
    var body = Object.keys(fields)
      .map(function (name) {
        return encodeURIComponent(name) + "=" + encodeURIComponent(fields[name]);
      })
      .join("&");
    return window
      .fetch(path, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": csrfToken() },
        body: body
      })
      .then(function (response) {
        if (response.ok) {
          return null;
        }
        return response.text().then(function (text) {
          var error = new Error(response.status === 400 ? text : "");
          error.ours = true;
          throw error;
        });
      });
  }

  var SAVED = "dinnerbell-push-saved";
  var RESAVE_MS = 10 * 60 * 1000;

  // What this session last sent, so browsing the app doesn't send it on every page: a SHA-256
  // of the CSRF token and the endpoint, never either itself. The token changes with the
  // session, so a new sign-in always sends it again.
  function stamp(subscription) {
    var text = new TextEncoder().encode(csrfToken() + " " + subscription.endpoint);
    return window.crypto.subtle.digest("SHA-256", text).then(function (digest) {
      return Array.prototype.map
        .call(new Uint8Array(digest), function (b) {
          return ("0" + b.toString(16)).slice(-2);
        })
        .join("");
    });
  }

  function forget() {
    try {
      window.localStorage.removeItem(SAVED);
    } catch (e) {
      // nothing stored
    }
  }

  function savedRecently(subscription) {
    return stamp(subscription).then(function (hash) {
      try {
        var saved = JSON.parse(window.localStorage.getItem(SAVED) || "{}");
        return saved.hash === hash && Date.now() - saved.at < RESAVE_MS;
      } catch (e) {
        return false;
      }
    });
  }

  function save(subscription) {
    var keys = subscription.toJSON().keys || {};
    var fields = { endpoint: subscription.endpoint, p256dh: keys.p256dh || "", auth: keys.auth || "" };
    return post("/app/notifications", fields)
      .then(function () {
        return stamp(subscription);
      })
      .then(function (hash) {
        try {
          window.localStorage.setItem(SAVED, JSON.stringify({ hash: hash, at: Date.now() }));
        } catch (e) {
          // private browsing: it sends again next page
        }
      })
      .catch(function (error) {
        forget(); // so the next page sends it again
        throw error;
      });
  }

  function registration() {
    return navigator.serviceWorker.getRegistration("/").then(function (found) {
      return found || navigator.serviceWorker.register("/sw.js", { scope: "/" });
    }).then(function () {
      return navigator.serviceWorker.ready;
    });
  }

  // The subscription made with this server's key, after dropping one made with another.
  function current(reg) {
    return reg.pushManager.getSubscription().then(function (subscription) {
      if (!subscription || sameKey(subscription.options.applicationServerKey)) {
        return subscription;
      }
      var old = subscription.endpoint;
      return subscription.unsubscribe().then(function () {
        return post("/app/notifications/off", { endpoint: old }).catch(function () {}).then(function () {
          return null;
        });
      });
    });
  }

  // Subscribes. A browser that allows notifications but won't subscribe (no push service, as in
  // Brave with Google's services off; or it's offline, which Chrome and Firefox report the same
  // way) refuses with AbortError or NotSupportedError. That counts as Not now, so the banner
  // stops asking for 14 days instead of failing on every page, and says so in Dinnerbell's words.
  function subscribe(reg) {
    return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: KEY }).then(
      function (subscription) {
        try {
          window.localStorage.removeItem(LATER); // it works now: the banner may ask again
        } catch (e) {
          // nothing stored
        }
        return subscription;
      },
      function (error) {
        if (error && (error.name === "AbortError" || error.name === "NotSupportedError")) {
          putOff();
          error = new Error(CANT_TEXT);
          error.ours = true;
        }
        throw error;
      }
    );
  }

  // Turns on notifications for this device, for the card and the banner alike: asks first, inside
  // the tap, since iOS refuses a permission request that isn't one; registers the service worker;
  // drops a subscription made with another key; subscribes; and sends it to Dinnerbell. Resolves
  // with "on", "blocked" (the person blocked it), or "off" (they closed the prompt); rejects with
  // the server's message, or none, when it fails.
  function turnOn() {
    return Notification.requestPermission().then(function (permission) {
      if (permission !== "granted") {
        return permission === "denied" ? "blocked" : "off";
      }
      return registration()
        .then(function (reg) {
          return current(reg).then(function (subscription) {
            return subscription || subscribe(reg);
          });
        })
        .then(save)
        .then(function () {
          return "on";
        });
    });
  }

  function message(error) {
    // Only Dinnerbell's own words: a browser's error text means nothing to a member.
    return error && error.ours && error.message ? error.message : STATES.error;
  }

  // The banner, on every page without the card --------------------------------------------------

  var LATER = "dinnerbell-push-later";
  var LATER_MS = 14 * 24 * 60 * 60 * 1000;
  var SHOWN_MS = 4000;
  var NUDGE_BLOCKED = deviceSettings
    ? "Notifications are blocked for Dinnerbell. To get them, allow notifications for Dinnerbell in your device's settings."
    : "Notifications are blocked for Dinnerbell. To get them, allow notifications for this site in your browser's site settings.";

  // Not now: when it was tapped on this device, so the banner stays away for 14 days.
  function putOffRecently() {
    try {
      var at = Number(window.localStorage.getItem(LATER));
      return at > 0 && at <= Date.now() && Date.now() - at < LATER_MS;
    } catch (e) {
      return false;
    }
  }

  function putOff() {
    try {
      window.localStorage.setItem(LATER, String(Date.now()));
    } catch (e) {
      // private browsing: hidden for this page only
    }
  }

  // Shows the banner, saying "ask" (the text it came with, and Turn on) or "blocked".
  function offer(name) {
    if (!nudge || putOffRecently()) {
      return;
    }
    var text = document.getElementById("push-nudge-text");
    var on = document.getElementById("push-nudge-on");
    var later = document.getElementById("push-nudge-later");
    function toPage() {
      var page = document.getElementById("content");
      if (page) {
        page.focus();
      }
    }
    // ``hadFocus``: Turn on had focus when tapped. Disabling it while it works drops focus to the
    // page's body, so it's read before then.
    function say(result, words, hadFocus) {
      if (result !== "ask") {
        text.textContent = words || (result === "blocked" ? NUDGE_BLOCKED : STATES[result]);
      }
      var hiding = result === "on" || result === "blocked";
      if (hiding && hadFocus) {
        text.focus(); // the tapped button goes: keep focus in the banner, on what it says now
      }
      on.hidden = hiding;
      later.hidden = result === "on";
    }
    on.addEventListener("click", function () {
      var hadFocus = document.activeElement === on;
      on.disabled = true;
      turnOn()
        .then(
          function (result) {
            say(result, null, hadFocus);
            if (result === "on") {
              window.setTimeout(function () {
                nudge.hidden = true;
                if (document.activeElement === text) {
                  toPage();
                }
              }, SHOWN_MS);
            }
          },
          function (error) {
            say("error", message(error), hadFocus);
          }
        )
        .then(function () {
          on.disabled = false;
          if (hadFocus && !on.hidden) {
            on.focus(); // Turn on stays (an error, or the prompt closed): back where the person was
          }
        });
    });
    later.addEventListener("click", function () {
      putOff();
      nudge.hidden = true;
      toPage(); // the banner went: on to the page
    });
    say(name);
    nudge.hidden = false;
  }

  if (!card) {
    if (Notification.permission !== "granted") {
      offer(Notification.permission === "denied" ? "blocked" : "ask");
      return;
    }
    // Allowed: send this key's subscription again, or, with none, offer to turn it on.
    navigator.serviceWorker
      .getRegistration("/")
      .then(function (reg) {
        return reg ? reg.pushManager.getSubscription() : null;
      })
      .then(function (subscription) {
        if (!subscription || !sameKey(subscription.options.applicationServerKey)) {
          offer("ask");
          return null;
        }
        return savedRecently(subscription).then(function (recent) {
          return recent ? null : save(subscription);
        });
      })
      .catch(function () {
        // the next page tries again
      });
    return;
  }

  // The card, on Get the app, Preferences, and a guest's page -----------------------------------

  function failed(error) {
    show("error", message(error));
  }

  function turnOnHere() {
    onButton.disabled = true;
    turnOn()
      .then(show, failed)
      .then(function () {
        onButton.disabled = false;
      });
  }

  function turnOff() {
    offButton.disabled = true;
    navigator.serviceWorker
      .getRegistration("/")
      .then(function (reg) {
        return reg ? reg.pushManager.getSubscription() : null;
      })
      .then(function (subscription) {
        if (!subscription) {
          return null;
        }
        var endpoint = subscription.endpoint;
        return post("/app/notifications/off", { endpoint: endpoint }).then(function () {
          forget();
          return subscription.unsubscribe();
        });
      })
      .then(function () {
        show("off");
      })
      .catch(failed)
      .then(function () {
        offButton.disabled = false;
      });
  }

  onButton.addEventListener("click", turnOnHere);
  offButton.addEventListener("click", turnOff);
  card.hidden = false;

  if (Notification.permission === "denied") {
    show("blocked");
    return;
  }
  navigator.serviceWorker
    .getRegistration("/")
    .then(function (reg) {
      return reg && Notification.permission === "granted" ? current(reg) : null;
    })
    .then(function (subscription) {
      if (!subscription) {
        show("off");
        return null;
      }
      return save(subscription).then(function () {
        show("on");
      });
    })
    .catch(failed);
})();
