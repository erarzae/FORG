const test = require("node:test");
const assert = require("node:assert");
const app = require("../app");

test("is an app", () => assert.strictEqual(typeof app, "function"));
