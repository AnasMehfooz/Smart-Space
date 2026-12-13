// Run: node --test tests/   (from demo-v1/)
import { test } from "node:test";
import assert from "node:assert/strict";
import { parseAnswer, inlineParts } from "../src/answerFormat.js";

const kinds = (blocks) => blocks.map((b) => b.type);

test("empty answer", () => {
  assert.deepEqual(parseAnswer(""), []);
  assert.deepEqual(parseAnswer(undefined), []);
});

test("plain text with a citation", () => {
  const b = parseAnswer("The rent is 950,00 EUR [1].");
  assert.deepEqual(kinds(b), ["text"]);
  assert.deepEqual(b[0].parts, [{ t: "text", v: "The rent is 950,00 EUR " }, { t: "cite", n: 1 }, { t: "text", v: "." }]);
});

test("fenced code block between text, blank lines trimmed", () => {
  const b = parseAnswer('Here it is:\n\n```python\nprint("Hello")\n```\n\nWhen you run it:\n\n```\nHello\n``` [1]');
  assert.deepEqual(kinds(b), ["text", "code", "text", "code", "text"]);
  assert.deepEqual(b[1], { type: "code", lang: "python", code: 'print("Hello")' });
  assert.equal(b[2].parts[0].v, "When you run it:");
  assert.deepEqual(b[3], { type: "code", lang: "", code: "Hello" });
  assert.deepEqual(b[4].parts, [{ t: "cite", n: 1 }]);
});

test("stars are kept as written (the 5-stars bug)", () => {
  const b = parseAnswer('Here is code that prints "*****" to result in 5 stars:\n\n```python\nprint("*****")\n```\n\nOutput:\n\n```\n*****\n```');
  assert.deepEqual(kinds(b), ["text", "code", "text", "code"]);
  assert.equal(b[0].parts.length, 1);
  assert.equal(b[0].parts[0].v, 'Here is code that prints "*****" to result in 5 stars:');
  assert.equal(b[1].code, 'print("*****")');
  assert.equal(b[3].code, "*****");
});

test("code keeps indentation, blank lines and markdown-looking text", () => {
  const src = "def f(x):\n    if x:\n\n        return x[0]  # **not bold** [1]\n    return None";
  const b = parseAnswer("```python\n" + src + "\n```");
  assert.deepEqual(b, [{ type: "code", lang: "python", code: src }]);
});

test("unclosed fence while streaming shows the code so far", () => {
  const b = parseAnswer("Sure:\n```js\nconsole.log(1)\n``");
  assert.deepEqual(kinds(b), ["text", "code"]);
  assert.equal(b[1].code, "console.log(1)");
  assert.equal(b[1].open, true);
});

test("tilde fences and longer fences", () => {
  assert.deepEqual(parseAnswer("~~~\na ``` b\n~~~"), [{ type: "code", lang: "", code: "a ``` b" }]);
  assert.deepEqual(parseAnswer("````md\n```\ninner\n```\n````"), [{ type: "code", lang: "md", code: "```\ninner\n```" }]);
});

test("fence opened at the end of a text line", () => {
  const b = parseAnswer("Here is the code: ```python\nprint(1)\n```");
  assert.deepEqual(kinds(b), ["text", "code"]);
  assert.equal(b[0].parts[0].v, "Here is the code:");
  assert.equal(b[1].code, "print(1)");
});

test("Windows line endings", () => {
  const b = parseAnswer("Text\r\n```py\r\nx = 1\r\n```\r\n");
  assert.deepEqual(b, [{ type: "text", parts: [{ t: "text", v: "Text" }] }, { type: "code", lang: "py", code: "x = 1" }]);
});

test("inline code protects brackets and stars", () => {
  assert.deepEqual(inlineParts("Use `arr[0]` and `**kwargs` [2]"), [
    { t: "text", v: "Use " },
    { t: "code", v: "arr[0]" },
    { t: "text", v: " and " },
    { t: "code", v: "**kwargs" },
    { t: "text", v: " " },
    { t: "cite", n: 2 },
  ]);
});

test("bold on one line only, not across lines or empty", () => {
  assert.deepEqual(inlineParts("**Net pay:** 982,90"), [{ t: "bold", v: "Net pay:" }, { t: "text", v: " 982,90" }]);
  assert.deepEqual(inlineParts("a ** b\nc ** d"), [{ t: "text", v: "a ** b\nc ** d" }]);
  assert.deepEqual(inlineParts("****"), [{ t: "text", v: "****" }]);
});

test("German amounts and dates are not citations", () => {
  assert.deepEqual(inlineParts("Betrag [EUR] 1.075,96 [3]"), [
    { t: "text", v: "Betrag [EUR] 1.075,96 " },
    { t: "cite", n: 3 },
  ]);
});
