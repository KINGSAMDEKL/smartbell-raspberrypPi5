import { defineConfig } from "vitest/config";

// Vitest configuration for the SmartBell kiosk front-end tests.
// - environment "jsdom" provides a DOM for the example tests that touch
//   templates/render helpers (the pure-function property tests need no DOM).
// - include picks up co-located *.test.js / *.spec.js files in this folder.
export default defineConfig({
  test: {
    environment: "jsdom",
    include: ["**/*.{test,spec}.{js,mjs}"],
  },
});
