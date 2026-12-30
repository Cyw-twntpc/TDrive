# TDrive Public Website

This directory hosts the public product website and bilingual technical documentation for **TDrive**, built with [Astro](https://astro.build/) and [Starlight](https://starlight.astro.build/).

- **Default locale:** English (`/`)
- **Secondary locale:** Traditional Chinese (`/zh-tw/`)
- **Deployment target:** Cloudflare Pages (static output in `dist/`)

## Local Development

Requires Node.js `>= 22.12.0`.

```powershell
cd website
npm install
npm run dev
```

Build and preview the production static site locally:

```powershell
npm run build
npm run preview
```

## Deploy to Cloudflare Pages

1. Connect the `Cyw-twntpc/TDrive` GitHub repository in **Cloudflare Dashboard → Workers & Pages → Create → Pages**.
2. Configure the build settings:
   - **Root directory:** `website`
   - **Framework preset:** `Astro`
   - **Build command:** `npm run build`
   - **Build output directory:** `dist`
   - **Environment variable:** `NODE_VERSION=22`
3. (Optional) Update `site` in `astro.config.mjs` once you attach a custom domain.
4. Security headers and static asset cache rules are already configured in `public/_headers`.

## Deploy via Cloudflare Workers Static Assets (Alternative)

If you prefer Cloudflare Workers with Static Assets instead of Pages, `wrangler.jsonc` is preconfigured for `./dist`:

```powershell
npm run build
npx wrangler deploy
```

## Content Layout

- `src/content/docs/index.mdx` — English landing page (`template: splash`)
- `src/content/docs/guides/` — English end-user guides (Quick Start, Features, Sharing, Shortcuts, FAQ)
- `src/content/docs/reference/` — English technical docs (Overview, Architecture, Storage & Transfer, Security, Development)
- `src/content/docs/zh-tw/` — Traditional Chinese (`繁體中文`) mirror of the site and documentation
- `src/assets/` — Brand logos and screenshots optimized by Astro during build
- `src/styles/custom.css` — TDrive Aurora Slate Starlight theme overrides
