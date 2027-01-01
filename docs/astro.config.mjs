// @ts-check
import { satteri } from "@astrojs/markdown-satteri";
import starlight from "@astrojs/starlight";
import { defineConfig } from "astro/config";
import mermaid from "mermaid";
import starlightCodeblocks, { linksValidatorExclude } from "starlight-codeblocks";
import starlightGitHubAlerts from "starlight-github-alerts";
import starlightLinksValidator from "starlight-links-validator";
import starlightLlmsTxt from "starlight-llms-txt";
import starlightMdTxt from "starlight-md-txt";
import starlightThemeRapide from "starlight-theme-rapide";

const siteUrl = "https://unril.github.io";
const basePath = "/mdrefit";
const imageAlt = "mdrefit uses jq to select the Requirements and Install headings inside docs/setup.md.";
const description =
  "Move sections, split Markdown files and repair local links. Preview, apply and undo edits with the CLI or MCP server.";

const softwareSchema = {
  "@context": "https://schema.org",
  "@type": "SoftwareApplication",
  name: "mdrefit",
  description,
  applicationCategory: "DeveloperApplication",
  operatingSystem: "macOS, Linux, Windows",
  url: `${siteUrl}${basePath}/`,
  offers: {
    "@type": "Offer",
    price: "0",
    priceCurrency: "USD",
  },
};

export default defineConfig({
  site: siteUrl,
  base: basePath,
  markdown: {
    processor: satteri({
      mdastPlugins: [{
        name: "mermaid",
        options: { position: true },
        async code(node) {
          if (node.lang !== "mermaid") return;
          const id = `diagram-${node.position?.start.line}`;
          const light = await mermaid.render(`${id}-light`, node.value);
          const dark = await mermaid.render(`${id}-dark`, node.value, { config: { theme: "dark" } });
          // Keep the fence for Markdown exports, which strip the rendered diagrams.
          const source = node.value.replaceAll("&", "&amp;").replaceAll("<", "&lt;");
          return {
            type: "html",
            value: `<div class="diagram">${light.svg}${dark.svg}</div>`
              + `<pre hidden><code class="language-mermaid">${source}</code></pre>`,
          };
        },
      }],
    }),
  },
  integrations: [
    starlight({
      title: "mdrefit",
      description,
      logo: {
        src: "./src/assets/logo.svg",
      },
      customCss: ["./src/styles/custom.css"],
      lastUpdated: true,
      plugins: [
        starlightGitHubAlerts(),
        starlightCodeblocks({ placeholders: { storage: "none" } }),
        starlightThemeRapide(),
        starlightLinksValidator({ exclude: linksValidatorExclude }),
        starlightLlmsTxt({
          // Keep headings, lists and tables intact in the compact and per-topic exports.
          minify: { whitespace: false },
          customSelectors: { all: [".sl-anchor-link", ".scb-deco", ".scb-shell-copy", ".diagram"] },
          promote: ["index*", "guides/**", "concepts/**", "reference/query-fields", "reference/output-formats"],
          customSets: [
            {
              label: "Guides",
              description: "Installation, CLI workflows, jq queries and fields, and MCP setup",
              paths: ["guides/**", "reference/query-fields"],
            },
            {
              label: "Concepts",
              description:
                "Virtual paths, preview-first transactions, conflict checks, link repair, and recovery in mdrefit",
              paths: ["concepts/**"],
            },
            {
              label: "CLI Reference",
              description: "Commands, flags and output formats for the mdrefit CLI",
              paths: ["reference/cli", "reference/output-formats"],
            },
            {
              label: "MCP Tool Reference",
              description: "Auto-generated schema reference for mdrefit MCP tools",
              paths: ["reference/mcp-tools"],
            },
          ],
          optionalLinks: [
            {
              label: "GitHub Repository",
              url: "https://github.com/Unril/mdrefit",
              description: "Source code, issue tracker, and release history for mdrefit",
            },
          ],
        }),
        starlightMdTxt({
          alternateLink: true,
          absoluteLinks: true,
        }),
      ],
      social: [
        {
          icon: "github",
          label: "GitHub",
          href: "https://github.com/Unril/mdrefit",
        },
      ],
      editLink: {
        baseUrl: "https://github.com/Unril/mdrefit/edit/main/docs/",
      },
      head: [
        {
          tag: "script",
          attrs: { type: "application/ld+json" },
          content: JSON.stringify(softwareSchema),
        },
        {
          tag: "meta",
          attrs: {
            property: "og:image",
            content: `${siteUrl}${basePath}/og-image.png`,
          },
        },
        {
          tag: "meta",
          attrs: { property: "og:image:width", content: "1280" },
        },
        {
          tag: "meta",
          attrs: { property: "og:image:height", content: "640" },
        },
        {
          tag: "meta",
          attrs: { name: "twitter:card", content: "summary_large_image" },
        },
        {
          tag: "meta",
          attrs: {
            name: "twitter:image",
            content: `${siteUrl}${basePath}/og-image.png`,
          },
        },
        { tag: "meta", attrs: { property: "og:image:alt", content: imageAlt } },
        { tag: "meta", attrs: { name: "twitter:image:alt", content: imageAlt } },
        {
          tag: "link",
          attrs: { rel: "apple-touch-icon", sizes: "180x180", href: `${basePath}/icon.png` },
        },
      ],
      sidebar: [
        { slug: "index", label: "Home" },
        { slug: "guides/getting-started" },
        {
          label: "Guides",
          items: [
            { slug: "guides/cli-workflows" },
            { slug: "guides/querying-with-jq" },
            { slug: "guides/advanced-workflows" },
            { slug: "guides/mcp-setup" },
          ],
        },
        {
          label: "Concepts",
          items: [{ autogenerate: { directory: "concepts" } }],
        },
        {
          label: "Reference",
          items: [{ autogenerate: { directory: "reference" } }],
        },
      ],
    }),
  ],
});
