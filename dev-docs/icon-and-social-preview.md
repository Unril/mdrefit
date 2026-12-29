# Icon and social preview guidelines

Edit [logo.svg](../docs/src/assets/logo.svg) and [og-image.svg](../docs/src/assets/og-image.svg). Keep them together. The social card loads the logo by relative path.

## Icon

The **M** stands for Markdown. Its backward arrow means **undo**, a user's choice to reverse a specific edit. [Rollback](./architecture.md#publication-and-failure) is mdrefit's automatic attempt to reverse verified writes after a failure.

Keep the silhouette centered and recognizable at 16 and 32 pixels. Match the [Rapide theme](https://starlight-theme-rapide.vercel.app/) with broad, overlapping mint strokes, soft gradients and a charcoal background. Follow [Apple's icon guidance](https://developer.apple.com/design/human-interface-guidelines/app-icons/) and leave the opaque 180 x 180 touch icon square so iOS can mask the corners.

## Open Graph preview

Show one real query over the Markdown virtual filesystem (VFS). Draw the tree down to the headings and highlight the matches in mint. Use matching amber outlines for folders and files. Keep the command and labels editable as SVG text.

Keep link repair, diff previews, multi-file transactions and rollback visible without adding extra panels. Run the card's command in the [sample workspace](../tests/fixtures/workspace/). The filter `walk_nodes | select(.level == 2) | .title` should return **Requirements** and **Install** from `docs/setup.md`.

## Regenerate and review

Install the native `pngquant` CLI from the [prerequisites](../CONTRIBUTING.md#prerequisites) and check that `pngquant --version` works in your shell. `just setup` only installs Python dependencies.

1. Run `just icons` from the repository root. It regenerates `favicon.svg`, `icon.png` and `og-image.png` in `docs/public/`, then runs `pngquant --speed 1 --quality 92-98` on both PNGs to limit gradient banding.
2. Check the icon on light and dark backgrounds. Inspect the [card](../docs/public/og-image.png) at 1280 x 640 and as a 320 x 160 thumbnail.
3. Commit changed SVG sources and generated assets together. For [GitHub's social preview](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/customizing-your-repositorys-social-media-preview), upload the PNG separately and keep it under 1 MB.
