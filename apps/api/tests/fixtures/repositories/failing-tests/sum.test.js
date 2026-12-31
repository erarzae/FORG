const test = require("node:test");
const assert = require("node:assert");
const { sum } = require("./sum");

test("adds", () => assert.strictEqual(sum(2, 3), 5));
