// Behavior lock for the local layout-primitive rule. Uses ESLint's
// RuleTester (flat config) driven by vitest's describe/it.
import { RuleTester } from "eslint";
import { describe, it } from "vitest";

import rule from "./layout-primitive.mjs";

RuleTester.describe = describe;
RuleTester.it = it;

const tester = new RuleTester({
  languageOptions: {
    ecmaVersion: "latest",
    sourceType: "module",
    parserOptions: { ecmaFeatures: { jsx: true } },
  },
});

tester.run("layout-primitive", rule, {
  valid: [
    // Compound classes are single tokens — never false positives.
    { code: '<div className="inline-flex items-center">x</div>' },
    // Dynamic classNames are out of scope (must compose primitives).
    { code: "const c = someVar; <div className={c}>x</div>" },
    // Non-className attributes are never inspected.
    { code: '<div aria-label="flex">x</div>' },
  ],
  invalid: [
    // Mixed with ordinary classes — one report per forbidden token.
    {
      code: '<div className="relative flex min-h-0 flex-1">x</div>',
      errors: [
        { messageId: "rawPrimitive" },
        { messageId: "rawPrimitive" },
        { messageId: "rawPrimitive" },
      ],
    },
    // Inside cn() string arguments.
    { code: 'cn("flex min-w-0", className)', errors: [{ messageId: "rawPrimitive" }, { messageId: "rawPrimitive" }] },
  ],
});
