// @ts-check
import starlight from "@astrojs/starlight";
import mermaid from "astro-mermaid";
import { defineConfig } from "astro/config";
import starlightCodeblocks, { linksValidatorExclude } from "starlight-codeblocks";
import starlightGitHubAlerts from "starlight-github-alerts";
import starlightLinksValidator from "starlight-links-validator";
import starlightLlmsTxt from "starlight-llms-txt";
import starlightMdTxt from "starlight-md-txt";

const siteUrl = "https://unril.github.io";
const basePath = "/mdrefit";
const description =
  "CLI and MCP server for inspecting Markdown, refactoring sections/files/folders, and repairing local links.";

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
  integrations: [
    mermaid({
      autoTheme: true,
      enableLog: false,
    }),
    starlight({
      title: "mdrefit",
      description,
      logo: {
        src: "./src/assets/logo.svg",
      },
      customCss: ["./src/styles/custom.css"],
      lastUpdated: true,
      expressiveCode: {
        styleOverrides: {
          borderRadius: "0.5rem",
        },
      },
      plugins: [
        starlightGitHubAlerts(),
        starlightCodeblocks(),
        starlightLinksValidator({ exclude: linksValidatorExclude }),
        starlightLlmsTxt({
          promote: ["index*", "guides/**", "concepts/**"],
          customSets: [
            {
              label: "Guides",
              description: "Installation, CLI workflows, and MCP client setup guides for mdrefit",
              paths: ["guides/**"],
            },
            {
              label: "Concepts",
              description: "Preview-first transactions, conflict checks, link repair, and recovery in mdrefit",
              paths: ["concepts/**"],
            },
            {
              label: "CLI Reference",
              description: "Auto-generated CLI command and flag reference for mdrefit",
              paths: ["reference/cli"],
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
        {
          tag: "link",
          attrs: { rel: "apple-touch-icon", href: `${basePath}/icon.png` },
        },
      ],
      sidebar: [
        {
          label: "Guides",
          items: [{ autogenerate: { directory: "guides" } }],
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
