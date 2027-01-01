import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

function read(path) {
  return readFileSync(new URL(`../${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n");
}

for (const page of [
  "guides/mcp-setup",
  "guides/querying-with-jq",
  "concepts/safety-and-transactions",
  "concepts/virtual-paths",
]) {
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

test("home page commands are copyable separately from their output", () => {
  const html = read("dist/index.html");
  assert.match(html, /data-code="mdrefit query docs\/setup\.md -s [^"]*\.path[^"]*"/);
  assert.match(html, /data-code="mdrefit prepare move docs\/setup\.md docs\/install\.md"/);
});

test("the output formats reference appears in the CLI and compact exports", () => {
  for (const file of [
    "reference/output-formats.md",
    "llms-full.txt",
    "llms-small.txt",
    "_llms-txt/cli-reference.txt",
  ]) {
    const markdown = read(`dist/${file}`);
    assert.ok(markdown.includes("mdrefit query guide.md -F raw > ../guide.txt"), file);
    assert.match(markdown, /^\| Selection +\| Append LF only if missing +\| One JSON value per result +\|$/m);
  }
});

test("the query reference keeps groups in navigation and links entries in the page", () => {
  const html = read("dist/reference/query-fields/index.html");
  const headings = Array.from(html.matchAll(/<h[34] id="([^"]+)"/g), (match) => match[1]);
  for (const id of ["traverse", "traverse_fs", "tree", "n_bytes", "trimmed"]) {
    assert.ok(headings.includes(id), id);
  }
  for (const tag of ["starlight-toc", "mobile-starlight-toc"]) {
    const toc = html.split("<" + tag + " ")[1].split("</" + tag + ">")[0];
    for (const id of ["node-fields", "identity-and-location", "traversal"]) {
      assert.ok(toc.includes("href=\"#" + id + "\""), id);
    }
    assert.ok(!toc.includes("href=\"#traverse\""));
  }
  const links = html.split("<h4 id=\"links\">")[1].split("<h4 ")[0];
  for (const id of [
    "kind-frontmatter",
    "kind-document",
    "kind-section",
    "kind-references",
    "resolved_links",
    "backlinks",
    "audit",
  ]) {
    assert.ok(links.includes("href=\"#" + id + "\""), id);
  }
});

test("the expandable move preview retains the complete diff in text exports", () => {
  const page = read("dist/guides/cli-workflows/index.html");
  assert.ok(page.includes("scb-expandable-toggle"));
  for (const file of ["guides/cli-workflows.md", "_llms-txt/guides.txt", "llms-full.txt"]) {
    const markdown = read("dist/" + file);
    assert.match(markdown, /diff --git a\/docs\/concepts\/index\.md.*diff --git a\/README\.md/s);
  }
});

test("advanced workflow commands copy the latest edit reference", () => {
  const html = read("dist/guides/advanced-workflows/index.html");
  assert.match(html, /data-code="mdrefit apply -1"/);
  assert.match(html, /data-code="mdrefit undo -1"/);
});

for (const file of ["llms-full.txt", "llms-small.txt", "_llms-txt/guides.txt"]) {
  test(`${file} preserves guide headings and copyable JSON examples`, () => {
    const markdown = read(`dist/${file}`);
    assert.ok(/^## Verify the workspace$/m.test(markdown), "Missing standalone workspace heading");
    const workflow = markdown.split(/^## Typical agent workflow$/m)[1]?.split(/^##+ /m)[0];
    assert.match(workflow ?? "", /^1\. .+\n+2\. .+/m, "Missing ordered steps in the MCP workflow");
    assert.ok(/^\| Tool +\| Purpose +\|$/m.test(markdown), "Missing MCP tools table");
    assert.ok(!/\[Section titled |Copy commands/.test(markdown), "Page controls leaked into Markdown");

    // Both client configurations and the query field example must remain copyable JSON.
    const examples = Array.from(
      markdown.matchAll(/^ *```jsonc? *\r?\n([\s\S]*?)^ *```/gm),
      ([, code]) => JSON.parse(code),
    );
    assert.ok(examples.some((item) => item.mcpServers?.mdrefit?.command === "uvx"));
    assert.ok(examples.some((item) => item.mcpServers?.mdrefit?.command === "uv"));
    assert.ok(
      examples.some((item) =>
        item[0]?.target === "../notes/environment.txt" && item[0]?.resolved === "notes/environment.txt"
      ),
    );
    assert.ok(examples.some((item) => item.operations?.[0]?.op === "patch"));
  });
}
