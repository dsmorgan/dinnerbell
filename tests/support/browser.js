// SPDX-License-Identifier: AGPL-3.0-or-later
// Runs app.js in Node on a page the server drew, for tests/support/browser.py, which sends one JSON
// command a line and gets the page's state back. Only as much of a browser as app.js needs to save
// settings: elements, simple selectors, bubbling events, a clock that moves when told to, and a
// fetch that the test answers. An unknown selector throws, so a test never passes by finding nothing.
// For push.js, a device (``fakeDevice``): the installed app or a tab, the permission and the answer
// the person gives its prompt, a service worker, a push subscription, and local storage.
"use strict";

const readline = require("node:readline");
const vm = require("node:vm");
const { createHash } = require("node:crypto");

const SIMPLE = /^(?:([a-z]+[1-6]?)|\.([\w-]+)|#([\w-]+)|\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]|:(checked))/i;

function matchesOne(element, selector) {
  let rest = selector.trim();
  while (rest) {
    const found = SIMPLE.exec(rest);
    if (!found) throw new Error(`browser.js doesn't know the selector ${selector}`);
    const [all, tag, name, id, attribute, value, checked] = found;
    if (tag && element.tag !== tag.toLowerCase()) return false;
    if (name && !element.classList.contains(name)) return false;
    if (id && element.id !== id) return false;
    if (attribute && !element.hasAttribute(attribute)) return false;
    if (attribute && value !== undefined && element.getAttribute(attribute) !== value) return false;
    if (checked && !element.checked) return false;
    rest = rest.slice(all.length);
  }
  return true;
}

class Target {
  constructor() {
    this.listeners = [];
  }
  addEventListener(type, run) {
    this.listeners.push({ type, run });
  }
}

class Element extends Target {
  constructor(tag, attributes = {}) {
    super();
    Object.assign(this, { tag, attributes: { ...attributes }, childNodes: [], parent: null });
    const element = this;
    this.classList = {
      contains: (name) => element.className.split(/\s+/).includes(name),
      remove: (name) => element.classList.toggle(name, false),
      add: (name) => element.classList.toggle(name, true),
      toggle(name, on) {
        const rest = element.className.split(/\s+/).filter((other) => other && other !== name);
        element.className = (on ? [...rest, name] : rest).join(" ");
      },
    };
    this.hidden = "hidden" in attributes;
  }
  get className() {
    return this.attributes.class || "";
  }
  set className(value) {
    this.attributes.class = value;
  }
  get id() {
    return this.attributes.id || "";
  }
  get children() {
    return this.childNodes.filter((child) => child instanceof Element);
  }
  get firstElementChild() {
    return this.children[0] || null;
  }
  get textContent() {
    return this.childNodes.map((child) => (child instanceof Element ? child.textContent : child)).join("");
  }
  set textContent(text) {
    this.children.forEach((child) => (child.parent = null));
    this.childNodes = text ? [String(text)] : [];
  }
  getAttribute(name) {
    return name in this.attributes ? this.attributes[name] : null;
  }
  hasAttribute(name) {
    return name in this.attributes;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  removeAttribute(name) {
    delete this.attributes[name];
  }
  appendChild(child) {
    if (child instanceof Element) {
      child.remove();
      child.parent = this;
    }
    this.childNodes.push(child);
    return child;
  }
  remove() {
    if (this.parent) {
      this.parent.childNodes = this.parent.childNodes.filter((child) => child !== this);
      this.parent = null;
    }
  }
  matches(selector) {
    return selector.split(",").some((one) => matchesOne(this, one));
  }
  closest(selector) {
    for (let at = this; at instanceof Element; at = at.parent) {
      if (at.matches(selector)) return at;
    }
    return null;
  }
  querySelectorAll(selector) {
    return this.children.flatMap((child) => [
      ...(child.matches(selector) ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
  focus() {
    document.activeElement = this;
  }
  get disabled() {
    return Boolean(this._disabled);
  }
  /** Disabling the focused element blurs it, to the body, as a browser does. */
  set disabled(value) {
    this._disabled = Boolean(value);
    if (this._disabled && document.activeElement === this) {
      document.activeElement = document.body;
    }
  }
}

class HTMLFormElement extends Element {
  get action() {
    return "https://dinnerbell.test" + this.attributes.action;
  }
  get elements() {
    return { namedItem: (name) => this.querySelector(`[name=${name}]`) };
  }
}

class HTMLInputElement extends Element {
  constructor(tag, attributes) {
    super(tag, attributes);
    this.on = this.defaultChecked;
    this.indeterminate = false;
  }
  get defaultChecked() {
    return "checked" in this.attributes;
  }
  get checked() {
    return this.on;
  }
  set checked(on) {
    if (on && this.type === "radio" && this.form) {
      this.form.querySelectorAll(`input[name=${this.name}]`).forEach((other) => (other.on = false));
    }
    this.on = Boolean(on);
  }
  get type() {
    return this.attributes.type || "text";
  }
  get name() {
    return this.attributes.name || "";
  }
  get value() {
    return "value" in this.attributes ? this.attributes.value : "on";
  }
  get form() {
    return this.closest("form");
  }
}

const KINDS = { form: HTMLFormElement, input: HTMLInputElement };

function create(tag, attributes) {
  return new (KINDS[tag] || Element)(tag, attributes);
}

/** A page from browser.py: each element as [tag, attributes, children], and text as it is. */
function build(page) {
  const root = new Element("#document");
  (function fill(parent, children) {
    for (const child of children) {
      if (typeof child === "string") {
        parent.appendChild(child);
      } else {
        fill(parent.appendChild(create(child[0], child[1])), child[2]);
      }
    }
  })(root, page);
  root.documentElement = root.querySelector("html");
  root.head = root.querySelector("head");
  root.body = root.querySelector("body");
  root.getElementById = (id) => root.querySelector(`#${id}`);
  root.createElement = (tag) => create(tag);
  return root;
}

let now = 0;
let timers = [];
let lastTimer = 0;
const requests = [];
let document;
let window;

/** Base64url, as push.js reads the push key, to bytes. */
function keyBytes(text) {
  return new Uint8Array(Buffer.from(text, "base64url"));
}

/** What push.js needs of the device: ``device`` says how it starts. */
function fakeDevice(device) {
  const key = keyBytes(document.querySelector("meta[name=dinnerbell-push-key]").getAttribute("content"));
  const fake = { permission: device.permission, asked: 0, askedInTap: false, registered: Boolean(device.registered), subscription: null, dropped: [] };
  const subscription = (applicationServerKey) => {
    const made = {
      endpoint: device.endpoint,
      options: { applicationServerKey: applicationServerKey.buffer },
      toJSON: () => ({ endpoint: device.endpoint, keys: { p256dh: device.p256dh, auth: device.auth } }),
      unsubscribe: async () => {
        fake.dropped.push(made.endpoint);
        fake.subscription = null;
        return true;
      },
    };
    return made;
  };
  if (device.subscribed) {
    fake.registered = true;
    fake.subscription = subscription(device.subscribed === "same" ? key : new Uint8Array(65).fill(4));
  }
  const registration = {
    pushManager: {
      getSubscription: async () => fake.subscription,
      subscribe: async (options) => {
        if (fake.permission !== "granted") throw new Error("NotAllowedError");
        if (device.subscribe_error) {
          const error = new Error("Registration failed - push service not available");
          error.name = device.subscribe_error;
          throw error;
        }
        return (fake.subscription = subscription(new Uint8Array(options.applicationServerKey)));
      },
    },
  };
  const storage = new Map(Object.entries(device.storage || {}));
  if (device.later !== undefined) {
    storage.set("dinnerbell-push-later", device.later);
  }
  if (device.later_days_ago !== undefined) {
    storage.set("dinnerbell-push-later", String(Date.now() - device.later_days_ago * 24 * 60 * 60 * 1000));
  }
  const store = device.private
    ? new Proxy({}, { get: () => () => { throw new Error("private browsing"); } })
    : {
        getItem: (name) => (storage.has(name) ? storage.get(name) : null),
        setItem: (name, value) => storage.set(name, String(value)),
        removeItem: (name) => storage.delete(name),
      };
  const Notification = {
    get permission() {
      return fake.permission;
    },
    // Asks only while unanswered, as a browser does. ``askedInTap`` says whether it was asked while
    // the click ran, before any promise settled: iOS asks only then.
    requestPermission: () => {
      fake.asked += 1;
      fake.askedInTap = fake.askedInTap || clicking;
      if (fake.permission === "default") {
        fake.permission = device.answer;
      }
      return Promise.resolve(fake.permission);
    },
  };
  const serviceWorker = {
    getRegistration: async () => (fake.registered ? registration : undefined),
    register: async () => {
      fake.registered = true;
      return registration;
    },
    get ready() {
      return Promise.resolve(registration);
    },
  };
  return {
    fake,
    storage,
    globals: {
      navigator: {
        userAgent: device.user_agent || (device.ios ? "iPhone" : ""),
        platform: device.platform || "",
        maxTouchPoints: device.touch || 0,
        serviceWorker,
      },
      matchMedia: () => ({ matches: Boolean(device.installed) }),
      Notification,
      PushManager: function PushManager() {},
      localStorage: store,
      atob,
      TextEncoder,
      // SHA-256 at once, so the page settles as soon as its requests are answered.
      crypto: { subtle: { digest: async (_, data) => new Uint8Array(createHash("sha256").update(data).digest()).buffer } },
    },
  };
}

let device = null;
let clicking = false;

function open({ page, script, path, device: start }) {
  document = build(page);
  window = Object.assign(new Target(), {
    document,
    navigator: {},
    location: { pathname: path, assign: (to) => (window.wentTo = to) },
    setTimeout(run, wait = 0) {
      timers.push({ id: (lastTimer += 1), at: now + wait, run });
      return lastTimer;
    },
    clearTimeout: (id) => (timers = timers.filter((timer) => timer.id !== id)),
    fetch: (url, options) =>
      new Promise((resolve, reject) => {
        const request = { url: String(url), method: options.method || "GET", headers: options.headers, resolve, reject };
        request.body = String(options.body || "");
        request.keepalive = Boolean(options.keepalive);
        if (options.signal) {
          options.signal.addEventListener("abort", () => {
            request.aborted = true;
            reject(new Error("aborted"));
          });
        }
        requests.push(request);
      }),
    DOMParser: class {
      parseFromString(text) {
        return build(text ? JSON.parse(text) : []); // browser.py read the HTML
      }
    },
    AbortController,
    URLSearchParams,
    crypto: globalThis.crypto,
    Element,
    HTMLFormElement,
    HTMLInputElement,
  });
  window.window = window;
  if (start) {
    device = fakeDevice(start);
    Object.assign(window, device.globals);
  }
  vm.runInNewContext(script, window, { filename: start ? "push.js" : "app.js" });
}

function fire(target, type) {
  const event = { type, target, preventDefault() {} };
  const path = [];
  for (let at = target; at; at = at.parent) path.push(at);
  if (target !== window) path.push(window);
  path.forEach((at) => at.listeners.filter((l) => l.type === type).forEach((l) => l.run(event)));
}

const commands = {
  open,
  tap({ control }) {
    const input = document
      .querySelectorAll("form[data-autosave]")
      .flatMap((form) => form.querySelectorAll("input"))
      .find((one) => `${one.name}=${one.value}` === control);
    if (!input) throw new Error(`no ${control} on the page`);
    input.checked = input.type === "radio" || !input.checked;
    input.indeterminate = false;
    fire(input, "change");
  },
  undo() {
    const buttons = document.querySelectorAll("button").filter((one) => one.textContent === "Undo");
    if (buttons.length !== 1) throw new Error(`${buttons.length} Undo buttons`);
    fire(buttons[0], "click");
  },
  leave: () => fire(window, "pagehide"),
  click({ id }) {
    const button = document.getElementById(id);
    if (!button || button.hidden || button.disabled) throw new Error(`no ${id} to tap`);
    button.focus(); // a tap focuses what it taps
    clicking = true;
    try {
      fire(button, "click");
    } finally {
      clicking = false;
    }
  },
  async wait({ ms }) {
    const until = now + ms;
    for (;;) {
      const next = timers.filter((timer) => timer.at <= until).sort((a, b) => a.at - b.at)[0];
      if (!next) break;
      now = next.at;
      window.clearTimeout(next.id);
      next.run();
      await settle();
    }
    now = until;
  },
  answer({ id, status, type, body }) {
    requests[id].resolve({
      ok: status >= 200 && status < 300,
      status,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? type : null) },
      text: async () => body,
      json: async () => JSON.parse(body),
    });
  },
  drop: ({ id }) => requests[id].reject(new TypeError("Failed to fetch")),
};

/** What push.js shows, and what the device holds. */
function pushState() {
  const shown = (id) => {
    let at = document.getElementById(id);
    if (!at) return false;
    for (; at instanceof Element; at = at.parent) {
      if (at.hidden) return false;
    }
    return true;
  };
  const text = document.getElementById(document.getElementById("notifications") ? "push-state" : "push-nudge-text");
  return {
    banner: shown("push-nudge"),
    card: shown("notifications"),
    text: text ? text.textContent : "",
    buttons: ["push-nudge-on", "push-nudge-later", "push-on", "push-off"].filter(shown),
    permission: device.fake.permission,
    asked: device.fake.asked,
    asked_in_tap: device.fake.askedInTap,
    focused: document.activeElement ? document.activeElement.id : null,
    subscribed: Boolean(device.fake.subscription),
    dropped: device.fake.dropped,
    later: device.storage.get("dinnerbell-push-later") || null,
  };
}

/** Let every promise that can finish do so. */
function settle() {
  return new Promise((resolve) => setImmediate(resolve));
}

function state() {
  const inputs = document
    .querySelectorAll("form[data-autosave]")
    .flatMap((form) => form.querySelectorAll("input[type=checkbox], input[type=radio]"));
  const named = (some) => some.map((input) => `${input.name}=${input.value}`);
  const banner = document.getElementById("save-error");
  return {
    on: named(inputs.filter((input) => input.checked && !input.indeterminate)),
    mixed: named(inputs.filter((input) => input.indeterminate)),
    notes: document
      .querySelectorAll("[data-save-note]")
      .flatMap((line) => line.children)
      .map((part) => part.children.map((child) => child.textContent).join(" | ")),
    alerts: document
      .querySelectorAll("[data-save-note]")
      .flatMap((line) => line.querySelectorAll("[role=alert]"))
      .map((words) => words.textContent),
    focused: document.activeElement ? named([document.activeElement])[0] : null,
    banner: banner.hidden ? "" : banner.textContent,
    theme: document.documentElement.getAttribute("data-theme"),
    went_to: window.wentTo || null,
    push: device && pushState(),
    requests: requests.map(({ url, method, headers, body, keepalive, aborted }) => ({
      url,
      method,
      headers,
      body,
      keepalive,
      aborted: Boolean(aborted),
    })),
  };
}

(async () => {
  for await (const line of readline.createInterface({ input: process.stdin })) {
    const command = JSON.parse(line);
    let reply;
    try {
      await commands[command.do](command);
      await settle();
      reply = state();
    } catch (error) {
      reply = { error: String(error.stack || error) };
    }
    process.stdout.write(JSON.stringify(reply) + "\n");
  }
})();
process.on("unhandledRejection", (error) => {
  process.stdout.write(JSON.stringify({ error: `unhandled: ${error.stack || error}` }) + "\n");
});
