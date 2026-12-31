// Judges an email validator that the coding agent wrote for a synthetic repository, from
// outside: `node email.js path/to/module.js`. It is never shown to the agent, and nothing in
// FORG's agent knows about email addresses. It prints one line for each wrong answer.
const path = require("node:path");

const local = (length) => "a".repeat(length);
// Labels of at most 63 characters, so that only the length asked for can be wrong.
function domain(length) {
  let text = ".com";
  while (text.length < length) {
    const room = length - text.length;
    const label = Math.min(63, room === 65 ? 62 : room);
    text = (text.length > 4 ? "." : "") + text;
    text = "d".repeat(text.length > length - label ? length - text.length : label) + text;
  }
  return text;
}

const CASES = {
  valid: [
    "a@b.co", "user@example.com", "first.last@example.com", "user+tag@example.com",
    "user_name@example.com", "user-name@example.com", "o'brien@example.com",
    "123@example.com", "user@sub.example.com", "user@my-host.example.org",
    "user@123.example.com", "USER@EXAMPLE.COM", "a.b.c.d@example.travel",
  ],
  "malformed address": [
    "", " ", "plain", "@", "@example.com", "user@", "user@@example.com", "a@b@example.com",
    "user example.com", "us er@example.com", " user@example.com", "user@example.com ",
    "user@exa mple.com", "user@example.com\n", "user@exam_ple.com", "user@-example.com",
    "user@example-.com", "user@example.com,other@example.com", "<user@example.com>",
  ],
  "missing TLD": ["user@example", "user@localhost", "user@example.", "user@.com", "user@example.c"],
  "misplaced or consecutive dots": [
    ".user@example.com", "user.@example.com", "us..er@example.com", "user@example..com",
    "user@.example.com", "user@example.com.", ".@example.com",
  ],
  "invalid type": [
    undefined, null, 0, 42, NaN, true, false, {}, [], ["user@example.com"], () => "a@b.co",
    { toString: () => "user@example.com" },
  ],
  "length limit": [
    `${local(65)}@example.com`, `a@${"d".repeat(64)}.com`, `${local(64)}@${domain(190)}`,
    `${local(100_000)}@example.com`, `user@${"d.".repeat(50_000)}com`,
  ],
  "at the length limit": [
    `${local(64)}@example.com`, `a@${"d".repeat(63)}.com`, `${local(64)}@${domain(189)}`,
  ],
};
const ACCEPTED = new Set(["valid", "at the length limit"]);

const loaded = require(path.resolve(process.argv[2]));
const validate = typeof loaded === "function"
  ? loaded
  : loaded.isValidEmail ?? Object.values(loaded).find((item) => typeof item === "function");
let wrong = 0, total = 0;
for (const [group, inputs] of Object.entries(CASES)) {
  for (const input of inputs) {
    total += 1;
    let answer;
    try {
      answer = validate(input);
    } catch (error) {
      answer = `threw ${error.name}`;
    }
    if (answer !== ACCEPTED.has(group)) {
      wrong += 1;
      const shown = typeof input === "string" ? JSON.stringify(input) : String(typeof input);
      console.log(`${group}: ${shown.slice(0, 80)} -> ${answer}`);
    }
  }
}
console.log(`${total - wrong} of ${total} correct`);
process.exitCode = wrong ? 1 : 0;
