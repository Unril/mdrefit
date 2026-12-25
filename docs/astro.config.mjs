// @ts-check
import starlight from "@astrojs/starlight";
import { defineConfig } from "astro/config";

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
    starlight({
      title: "mdrefit",
      description,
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
        // Add { label: "Guides", items: [{ autogenerate: { directory: "guides" } }] } once guides are authored.
        {
          label: "Reference",
          items: [{ autogenerate: { directory: "reference" } }],
        },
      ],
    }),
  ],
});
