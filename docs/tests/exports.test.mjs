import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

for (const file of ["llms-full.txt", "llms-small.txt", "_llms-txt/guides.txt"]) {
  test(`${file} preserves guide headings and copyable JSON examples`, () => {
    const markdown = readFileSync(new URL(`../dist/${file}`, import.meta.url), "utf8");
    assert.ok(/^## Verify the workspace$/m.test(markdown), "Missing standalone workspace heading");
    assert.ok(/^1\. .*\bbacklinks\b/m.test(markdown), "Missing first step of the MCP workflow");
    assert.ok(/^\| Tool +\| Purpose +\|$/m.test(markdown), "Missing MCP tools table");
    assert.ok(!/\[Section titled |Copy commands/.test(markdown), "Page controls leaked into Markdown");

    // Both client configurations and the query field example must remain copyable JSON.
    const examples = Array.from(
      markdown.matchAll(/^ *```jsonc? *\r?\n([\s\S]*?)^ *```/gm),
      ([, code]) => JSON.parse(code),
    );
    assert.ok(examples.some((item) => item.mcpServers?.mdrefit?.command === "uvx"));
    assert.ok(examples.some((item) => item.mcpServers?.mdrefit?.command === "uv"));
    assert.ok(examples.some((item) => item.kind === "section" && item.resolved_links?.length));
    assert.ok(examples.some((item) => item.operations?.[0]?.op === "patch"));
  });
}
