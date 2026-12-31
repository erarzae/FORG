const test = require("node:test");
const assert = require("node:assert");
const { greet } = require("./greet");

test("greets", () => assert.strictEqual(greet("Ada"), "Hello Ada"));
