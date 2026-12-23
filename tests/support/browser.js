// SPDX-License-Identifier: AGPL-3.0-or-later
// Runs app.js in Node on a page the server drew, for tests/support/browser.py, which sends one JSON
// command a line and gets the page's state back. Only as much of a browser as app.js needs to save
// settings: elements, simple selectors, bubbling events, a clock that moves when told to, and a
// fetch that the test answers. An unknown selector throws, so a test never passes by finding nothing.
// For push.js, a device (``fakeDevice``): the installed app or a tab, the permission and the answer
// the person gives its prompt, a service worker, a push subscription, and local storage.
// For app.js, enough of HTMX for the cards' refresh (``ajax``, answered as the test says), a tab
// that hides and shows, messages from the service worker, and a clock (``Date``) that moves when
// the test says.
"use strict";

const readline = require("node:readline");
const vm = require("node:vm");
const { createHash } = require("node:crypto");

const SIMPLE = /^(?:([a-z]+[1-6]?)|\.([\w-]+)|#([\w-]+)|\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]|:(checked)|:not\(([^()]*)\))/i;
const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);

function matchesOne(element, selector) {
  let rest = selector.trim();
  while (rest) {
    const found = SIMPLE.exec(rest);
    if (!found) throw new Error(`browser.js doesn't know the selector ${selector}`);
    const [all, tag, name, id, attribute, value, checked, not] = found;
    if (tag && element.tag !== tag.toLowerCase()) return false;
    if (name && !element.classList.contains(name)) return false;
    if (id && element.id !== id) return false;
    if (attribute && !element.hasAttribute(attribute)) return false;
    if (attribute && value !== undefined && element.getAttribute(attribute) !== value) return false;
    if (checked && !element.checked) return false;
    if (not !== undefined && matchesOne(element, not)) return false;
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
  removeEventListener(type, run) {
    this.listeners = this.listeners.filter((l) => l.type !== type || l.run !== run);
  }
  /** Bubbles from here up the tree, then to the window, as fire() does. */
  dispatchEvent(event) {
    event.target = this;
    const path = [];
    for (let at = this; at; at = at.parent) path.push(at);
    if (this !== window && event.bubbles !== false) path.push(window);
    (event.bubbles ? path : [this]).forEach((at) => at.listeners.filter((l) => l.type === event.type).forEach((l) => l.run(event)));
    return true;
  }
}

class CustomEvent {
  constructor(type, options = {}) {
    Object.assign(this, { type, bubbles: Boolean(options.bubbles), detail: options.detail });
  }
  preventDefault() {}
}

/** Text and elements: each has a parent, and leaves it to go elsewhere. */
class Node extends Target {
  get parentNode() {
    return this.parent;
  }
  /** Leaving the page takes focus with it, to the body, as a browser does. */
  remove() {
    if (this.parent) {
      const focused = document && document.activeElement;
      const hadFocus = focused && this.isConnected && (focused === this || (this.contains && this.contains(focused)));
      this.parent.childNodes = this.parent.childNodes.filter((child) => child !== this);
      this.parent = null;
      if (hadFocus) document.activeElement = document.body;
    }
  }
  get isConnected() {
    let at = this;
    while (at.parent) at = at.parent;
    return at === document;
  }
}

function escape(text) {
  return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

class Text extends Node {
  get nodeType() {
    return 3;
  }
  constructor(data) {
    super();
    Object.assign(this, { data: String(data), parent: null });
  }
  get textContent() {
    return this.data;
  }
  get outerHTML() {
    return escape(this.data);
  }
  cloneNode() {
    return new Text(this.data);
  }
}

let serials = 0;

class Element extends Node {
  constructor(tag, attributes = {}) {
    super();
    // serial: which element this is, so a test can tell one kept from a copy put in its place.
    Object.assign(this, { tag, attributes: { ...attributes }, childNodes: [], parent: null, serial: (serials += 1) });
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
  get previousElementSibling() {
    const all = this.parent ? this.parent.children : [];
    return all[all.indexOf(this) - 1] || null;
  }
  get firstElementChild() {
    return this.children[0] || null;
  }
  get tagName() {
    return this.tag.toUpperCase();
  }
  get nodeType() {
    return 1;
  }
  get textContent() {
    return this.childNodes.map((child) => child.textContent).join("");
  }
  set textContent(text) {
    this.childNodes.forEach((child) => (child.parent = null));
    this.childNodes = [];
    if (text) this.appendChild(new Text(text));
  }
  get outerHTML() {
    const attributes = Object.entries(this.attributes).map(([name, value]) => ` ${name}="${escape(value)}"`);
    const inside = this.childNodes.map((child) => child.outerHTML).join("");
    return `<${this.tag}${attributes.join("")}>` + (VOID.has(this.tag) ? "" : `${inside}</${this.tag}>`);
  }
  cloneNode(deep) {
    const copy = create(this.tag, this.attributes);
    if (deep) this.childNodes.forEach((child) => copy.appendChild(child.cloneNode(true)));
    return copy;
  }
  getAttributeNames() {
    return Object.keys(this.attributes);
  }
  contains(other) {
    for (let at = other; at; at = at.parent) {
      if (at === this) return true;
    }
    return false;
  }
  insertBefore(child, before) {
    if (!before) return this.appendChild(child);
    child.remove();
    child.parent = this;
    this.childNodes.splice(this.childNodes.indexOf(before), 0, child);
    return child;
  }
  removeChild(child) {
    child.remove();
    return child;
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
    if (typeof child === "string") child = new Text(child);
    child.remove();
    child.parent = this;
    this.childNodes.push(child);
    return child;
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
  /** Focus moves here, with focusout and focusin, as a browser's does. */
  focus() {
    const before = document.activeElement;
    if (before === this) return;
    document.activeElement = this;
    if (before instanceof Element) before.dispatchEvent(Object.assign(new CustomEvent("focusout", { bubbles: true }), { relatedTarget: this }));
    this.dispatchEvent(new CustomEvent("focusin", { bubbles: true }));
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
    if (this.typed !== undefined) return this.typed;
    return "value" in this.attributes ? this.attributes.value : ["checkbox", "radio"].includes(this.type) ? "on" : "";
  }
  set value(text) {
    this.typed = String(text);
  }
  get defaultValue() {
    return this.attributes.value || "";
  }
  get form() {
    return this.closest("form");
  }
}

/** A text box, such as the Assistant page's message box: ``value`` is what's typed. */
class HTMLTextAreaElement extends Element {
  get value() {
    return this.typed === undefined ? this.textContent : this.typed;
  }
  set value(text) {
    this.typed = String(text);
  }
}

/** Only so app.js can ask whether a field is one; cards' drop-downs aren't changed in these tests. */
class HTMLSelectElement extends Element {}

const KINDS = { form: HTMLFormElement, input: HTMLInputElement, textarea: HTMLTextAreaElement };

function create(tag, attributes) {
  return new (KINDS[tag] || Element)(tag, attributes);
}

/** A page from browser.py: each element as [tag, attributes, children], and text as it is. */
function build(page) {
  const root = new Element("#document");
  (function fill(parent, children) {
    for (const child of children) {
      if (typeof child === "string") {
        parent.appendChild(new Text(child));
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
  root.importNode = (node, deep) => node.cloneNode(deep);
  root.activeElement = null;
  root.hidden = false;
  root.hasFocus = () => !root.hidden;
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
const START = Date.UTC(2026, 9, 22, 16);
/** The clock app.js reads: it moves only when the test waits. */
class FakeDate extends Date {
  constructor(...args) {
    if (args.length) super(...args);
    else super(START + now);
  }
  static now() {
    return START + now;
  }
}

/** Enough of HTMX for the cards' refresh: ``ajax`` sends a request the test answers, and the answer
 * goes through htmx:beforeSwap (which may say not to swap) and replaces the card, as HTMX would. */
function fakeHtmx() {
  const event = (target, type, detail) => target.dispatchEvent(new CustomEvent(type, { bubbles: true, detail }));
  /** Out of band, as the notes come with a reply, or the den's state with a card: each goes in place
   * of the element with its id. Returns those that did. */
  const outOfBand = (answer) =>
    answer.querySelectorAll("[hx-swap-oob]").filter((one) => {
      const old = document.getElementById(one.id);
      one.removeAttribute("hx-swap-oob");
      if (!old) {
        one.remove();
        return false;
      }
      event(old, "htmx:oobBeforeSwap", { shouldSwap: true, target: old, fragment: answer });
      old.parent.insertBefore(one, old);
      old.remove();
      event(one, "htmx:oobAfterSwap", { shouldSwap: true, target: old });
      return true;
    });
  /** As it settles, HTMX focuses the first autofocus field in each element it put in. */
  const autofocus = (swapped) =>
    swapped.forEach((one) => {
      const field = one.querySelector && one.querySelector("[autofocus]");
      if (field) field.focus();
    });
  return {
    processed: 0,
    /** Puts ``html``, a page from browser.py, at the end of ``target`` or in its place. */
    swap(target, html, { swapStyle }) {
      const fragment = build(JSON.parse(html));
      const focused = document.activeElement;
      const swapped = [...outOfBand(fragment), ...fragment.children];
      if (focused && focused.id && !focused.isConnected && document.getElementById(focused.id)) {
        document.getElementById(focused.id).focus();
      }
      fragment.children.forEach((one) => {
        if (swapStyle === "outerHTML") target.parent.insertBefore(one, target);
        else if (swapStyle === "afterbegin") target.insertBefore(one, target.childNodes[0]);
        else target.appendChild(one);
      });
      if (swapStyle === "outerHTML") target.remove();
      autofocus(swapped);
    },
    process() {
      this.processed += 1;
    },
    ajax(verb, url, context) {
      const source = context.source;
      const requestConfig = { verb: verb.toLowerCase() };
      source.classList.add("htmx-request");
      const done = (status, body) => {
        source.classList.remove("htmx-request");
        const detail = { target: context.target, requestConfig, xhr: { status }, elt: source };
        if (status >= 200 && status < 300) {
          const swap = { ...detail, serverResponse: body, shouldSwap: true };
          event(context.target, "htmx:beforeSwap", swap);
          const answer = build(JSON.parse(body));
          let settled = context.target;
          if (swap.swapOverride !== "none" && context.target.isConnected) {
            const fresh = answer.getElementById(context.target.id);
            if (fresh) {
              context.target.parent.insertBefore(fresh, context.target);
              context.target.remove();
              settled = fresh;
            }
          }
          autofocus(outOfBand(answer));
          event(settled, "htmx:afterSettle", detail);
        } else if (status === 0) {
          event(source, "htmx:sendError", detail);
        }
        event(source, "htmx:afterRequest", detail);
      };
      return new Promise((settled) => {
        requests.push({
          url: String(url),
          method: verb,
          headers: { "HX-Request": "true" },
          body: "",
          htmx: true,
          resolve: (response) => response.text().then((body) => settled(done(response.status, body))),
          reject: () => settled(done(0, "")),
        });
      });
    },
  };
}

/** A service worker to hear from: ``message`` posts what sw.js would. */
function fakeWorker() {
  const worker = new Target();
  worker.started = false;
  worker.startMessages = () => (worker.started = true);
  return worker;
}

/** How tall the page is, in pixels, with no keyboard over it. */
const SCREEN = 844;

/** The part of the page that shows: a keyboard over it makes ``height`` smaller. */
function fakeViewport() {
  return Object.assign(new Target(), { height: SCREEN, offsetTop: 0, scale: 1 });
}

function fakeStyle() {
  const set = {};
  return { set, setProperty: (name, value) => (set[name] = value), removeProperty: (name) => delete set[name] };
}

/** A form's fields, as URLSearchParams reads them. */
class FakeFormData {
  constructor(form) {
    this.pairs = form.querySelectorAll("input, textarea").map((field) => [field.getAttribute("name"), field.value]);
  }
  [Symbol.iterator]() {
    return this.pairs[Symbol.iterator]();
  }
}

function open({ page, script, path, device: start }) {
  document = build(page);
  const [pathname, query] = path.split("?");
  window = Object.assign(new Target(), {
    document,
    navigator: {},
    location: {
      pathname,
      search: query ? `?${query}` : "",
      hash: "",
      assign: (to) => (window.wentTo = to),
      reload: () => (window.wentTo = "reload"),
    },
    scrollX: 0,
    scrollY: 0,
    scrollTo(x, y) {
      window.scrolledTo = [x, y];
    },
    setTimeout(run, wait = 0) {
      timers.push({ id: (lastTimer += 1), at: now + wait, run });
      return lastTimer;
    },
    clearTimeout: (id) => (timers = timers.filter((timer) => timer.id !== id)),
    fetch: (url, options) =>
      new Promise((resolve, reject) => {
        const request = { url: String(url), method: options.method || "GET", headers: options.headers || {}, resolve, reject };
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
    Node,
    Element,
    HTMLFormElement,
    HTMLInputElement,
    HTMLSelectElement,
    HTMLTextAreaElement,
    CustomEvent,
  });
  window.window = window;
  if (start) {
    device = fakeDevice(start);
    Object.assign(window, device.globals);
  } else {
    Object.assign(window, { Date: FakeDate, htmx: fakeHtmx() });
    Object.assign(window, { TextDecoder, Response, Uint8Array, FormData: FakeFormData, visualViewport: fakeViewport() });
    document.documentElement.clientHeight = SCREEN;
    document.documentElement.style = fakeStyle();
    window.navigator.serviceWorker = fakeWorker();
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
  /** The tab goes to the background, or comes back. */
  hide() {
    document.hidden = true;
    fire(document, "visibilitychange");
  },
  show() {
    document.hidden = false;
    fire(document, "visibilitychange");
  },
  /** The service worker posts ``data`` to this tab. */
  message({ data }) {
    window.navigator.serviceWorker.dispatchEvent(Object.assign(new CustomEvent("message"), { data }));
  },
  /** A tap or click on the first element ``selector`` finds. */
  touch({ selector }) {
    const at = document.querySelector(selector);
    if (!at) throw new Error(`no ${selector} to touch`);
    fire(at, "click");
  },
  /** Type ``text`` into the first field ``selector`` finds. */
  typein({ selector, text }) {
    const at = document.querySelector(selector);
    if (!at) throw new Error(`no ${selector} to type in`);
    at.value = text;
  },
  /** A pointer focuses the element with ``id`` (pressed and lifted, no click), as a tap that
   * lands on a button before a click would. */
  point({ id }) {
    const at = document.getElementById(id);
    if (!at) throw new Error(`no ${id} to point at`);
    fire(at, "pointerdown");
    at.focus();
    fire(at, "pointerup");
  },
  /** Focus the element with ``id``, as a keyboard or screen reader would. */
  key({ id }) {
    const at = document.getElementById(id);
    if (!at) throw new Error(`no ${id} to focus`);
    at.focus();
    fire(at, "keydown");
  },
  /** A save on a card worked, and the card it swapped in says ``text`` (data-announce). */
  said({ text }) {
    const card = document.querySelector(".event") || document.getElementById("content");
    card.setAttribute("data-announce", text);
    card.dispatchEvent(new CustomEvent("htmx:afterSettle", { bubbles: true, detail: { requestConfig: { verb: "post" } } }));
  },
  /** A save on the page worked, as HTMX reports one. */
  save_done() {
    const main = document.getElementById("content");
    main.dispatchEvent(
      new CustomEvent("htmx:afterRequest", { bubbles: true, detail: { xhr: { status: 200 }, requestConfig: { verb: "post" }, target: main } })
    );
  },
  scroll({ y }) {
    window.scrollY = y;
  },
  /** Open or close the first <details> ``selector`` finds. */
  expand({ selector, open }) {
    const at = document.querySelector(selector);
    if (!at) throw new Error(`no ${selector} to open`);
    if (open) at.setAttribute("open", "");
    else at.removeAttribute("open");
  },
  answer({ id, status, type, body, redirected }) {
    requests[id].resolve({
      ok: status >= 200 && status < 300,
      redirected: Boolean(redirected),
      status,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? type : null) },
      text: async () => body,
      json: async () => JSON.parse(body),
    });
  },
  /** Send the message form, as HTMX would, which asks first (htmx:confirm). */
  send() {
    const form = document.getElementById("ask");
    form.dispatchEvent(new CustomEvent("htmx:confirm", { bubbles: true, detail: { elt: form } }));
  },
  /** The answer to a request starts, and its body arrives later, by ``chunk`` and ``finish``. */
  stream({ id }) {
    const body = new ReadableStream({ start: (controller) => (requests[id].stream = controller) });
    requests[id].resolve(new Response(body, { headers: { "Content-Type": "text/event-stream" } }));
  },
  chunk: ({ id, text }) => requests[id].stream.enqueue(new TextEncoder().encode(text)),
  finish: ({ id }) => requests[id].stream.close(),
  /** A keyboard covers the page but for ``height`` pixels, or, with none, goes away. */
  keyboard({ height, top, scale, moved }) {
    Object.assign(window.visualViewport, { height: height || SCREEN, offsetTop: top || 0, scale: scale || 1 });
    window.visualViewport.dispatchEvent(new CustomEvent(moved ? "scroll" : "resize"));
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

/** What app.js's page check and cards' refresh show. */
function pageState() {
  const main = document.getElementById("content");
  const line = document.getElementById("page-changed");
  const status = document.getElementById("saved-status");
  const den = document.querySelector(".den");
  return {
    den: den ? den.serial : null,
    text: main ? main.textContent.replace(/\s+/g, " ").trim() : "",
    cards: main ? main.querySelectorAll(".event").map((card) => card.id) : [],
    // Each card's text and which element it is, so a test can tell a card kept from one replaced.
    card_text: Object.fromEntries((main ? main.querySelectorAll(".event") : []).map((card) => [card.id, card.textContent.replace(/\s+/g, " ").trim()])),
    serials: Object.fromEntries((main ? main.querySelectorAll(".event, #den-state, details") : []).map((one) => [one.id || one.tag, one.serial])),
    den_state: (() => {
      const state = document.getElementById("den-state");
      return state ? { serial: state.serial, period: state.getAttribute("data-period") } : null;
    })(),
    changed: line && !line.hidden ? line.textContent : "",
    status: status ? status.textContent : "",
    focused: document.activeElement ? document.activeElement.id || document.activeElement.tag : null,
    hidden: Boolean(document.hidden),
    listening: Boolean(window.navigator.serviceWorker && window.navigator.serviceWorker.started),
    processed: window.htmx ? window.htmx.processed || 0 : 0,
    scrolled_to: window.scrolledTo || null,
    box: (() => {
      const box = document.querySelector("textarea");
      return box ? box.value : null;
    })(),
    mine: document.querySelectorAll(".turn-mine").length,
    keyboard: {
      open: document.documentElement.classList.contains("keyboard-open"),
      style: (document.documentElement.style || {}).set || {},
    },
    values: Object.fromEntries(
      (main ? main.querySelectorAll("input") : []).filter((input) => input.typed !== undefined).map((input) => [input.name, input.value])
    ),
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
    page: pageState(),
    push: device && pushState(),
    requests: requests.map(({ url, method, headers, body, keepalive, aborted, htmx }) => ({
      url,
      method,
      headers,
      body,
      keepalive,
      aborted: Boolean(aborted),
      htmx: Boolean(htmx),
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
