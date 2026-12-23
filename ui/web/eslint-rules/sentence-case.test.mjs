// Behavior lock for the local sentence-case rule. Uses ESLint's RuleTester
// (flat config) driven by vitest's describe/it.
import { RuleTester } from "eslint";
import { describe, it } from "vitest";

import rule from "./sentence-case.mjs";

RuleTester.describe = describe;
RuleTester.it = it;

const tester = new RuleTester({
  languageOptions: {
    ecmaVersion: "latest",
    sourceType: "module",
    parserOptions: { ecmaFeatures: { jsx: true } },
  },
});

// A small self-contained allow list — the real config seeds a bigger one.
const opts = [{ allow: ["GitHub", "API", "SDK", "Grafana"] }];

tester.run("sentence-case", rule, {
  valid: [
    // Sentence case: a lone capitalized first word never trips the rule.
    { code: "<div>Back to agents</div>", options: opts },
    // A run whose non-first words are all whitelisted proper nouns.
    { code: "<div>GitHub API docs</div>", options: opts },
    // Non-copy positions are never inspected.
    { code: '<Foo className="Grid Layout" />', options: opts },
    { code: 'const x = { name: "System Note", id: "Some Value" };', options: opts },
  ],
  invalid: [
    // Classic Title Case in JSX text.
    {
      code: "<div>System Note</div>",
      options: opts,
      errors: [{ messageId: "titleCase" }],
    },
    // "API Key" — API is exempt (first word), but Key is neither whitelisted
    // nor first, so the run is flagged (intended copy: "API key").
    {
      code: '<Foo label="API Key" />',
      options: opts,
      errors: [{ messageId: "titleCase" }],
    },
    // Copy-carrying object property.
    {
      code: 'const x = { label: "Data Plane" };',
      options: opts,
      errors: [{ messageId: "titleCase" }],
    },
  ],
});
