import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

function read(path) {
  return readFileSync(new URL(`../${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n");
}

for (const page of ["guides/mcp-setup", "concepts/safety-and-transactions"]) {
  test(`${page} renders accessible diagrams in both themes and exports the source`, () => {
    const source = read(`src/content/docs/${page}.md`);
    const fence = source.match(/^```mermaid\n[\s\S]*?^```/m)?.[0];
    assert.ok(fence);

    const html = read(`dist/${page}/index.html`);
    for (const theme of ["light", "dark"]) {
      const id = html.match(new RegExp(`<svg [^>]*id="(diagram-\\d+-${theme})"`))?.[1];
      assert.ok(id, `Missing ${theme} diagram`);
      assert.ok(html.includes(`<title id="${id}-title">${fence.match(/accTitle: (.+)/)?.[1]}</title>`));
      assert.ok(html.includes(`<desc id="${id}-desc">${fence.match(/accDescr: (.+)/)?.[1]}</desc>`));
    }

    const group = page.split("/")[0];
    for (const file of [`${page}.md`, "llms-full.txt", "llms-small.txt", `_llms-txt/${group}.txt`]) {
      const markdown = read(`dist/${file}`);
      assert.ok(markdown.includes(fence), `Missing Mermaid source in ${file}`);
      assert.doesNotMatch(markdown, /<svg\b/);
    }
  });
}

for (const file of ["llms-full.txt", "llms-small.txt", "_llms-txt/guides.txt"]) {
  test(`${file} preserves guide headings and copyable JSON examples`, () => {
    const markdown = read(`dist/${file}`);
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
