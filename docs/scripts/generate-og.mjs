import { copyFile } from "node:fs/promises";
import sharp from "sharp";

await sharp("src/assets/og-image.svg").png().toFile("public/og-image.png");

const logo = "src/assets/logo.svg";
await copyFile(logo, "public/favicon.svg");
// iOS applies its own corner mask to the square Home Screen icon.
await sharp(logo).resize(180).flatten({ background: "#121111" }).png().toFile("public/icon.png");
