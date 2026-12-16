// SPDX-License-Identifier: AGPL-3.0-or-later
// Runs sw.js in Node for tests/test_page_check.py: one push, with the payload in argv[3], to a worker
// with two open tabs. Prints what it showed, which tabs it asked for, and what it posted to them.
"use strict";

const fs = require("node:fs");
const vm = require("node:vm");

const listeners = {};
const told = { shown: [], messages: [], asked: null };
const tab = () => ({ postMessage: (data) => told.messages.push(data) });
const self = {
  location: { origin: "https://dinnerbell.test" },
  addEventListener: (type, run) => (listeners[type] = run),
  skipWaiting() {},
  registration: {
    showNotification: async (title) => {
      told.shown.push(title);
    },
  },
  clients: {
    matchAll: async (options) => {
      told.asked = options;
      return [tab(), tab()];
    },
    claim: async () => {},
  },
};
self.self = self;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), Object.assign(self, { URL }), { filename: "sw.js" });

const payload = process.argv[3];
let waited = Promise.resolve();
listeners.push({
  data: { json: () => JSON.parse(payload) },
  waitUntil: (promise) => (waited = promise),
});
waited.then(() => process.stdout.write(JSON.stringify(told) + "\n"));
