# TDrive Public Website

This directory hosts the public product website and bilingual documentation for **TDrive**, built with [Astro](https://astro.build/) and [Starlight](https://starlight.astro.build/).

- **Live site:** https://www.tdriveapp.workers.dev
- **Default locale:** English (`/`)
- **Secondary locale:** Traditional Chinese (`/zh-tw/`)
- **Deployment:** Cloudflare Workers Static Assets (`wrangler.jsonc` → `./dist`)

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

## Deployment

Connected to `Cyw-twntpc/TDrive` (`main`) on Cloudflare **Build → Compute → Workers & Pages** (`www`):

- **Path:** `website`
- **Build command:** `npm run build`
- **Deploy command:** `npx wrangler deploy`
- **Environment variable:** `NODE_VERSION=22`

Changes under `website/` are ignored by the main Python/QtWebEngine CI workflow (`.github/workflows/ci.yml`). Security headers and asset cache rules live in `public/_headers`.

## Content Layout

- `src/pages/index.astro`, `src/pages/zh-tw/index.astro` — Bilingual custom landing pages (`Landing.astro` + `src/i18n/landing.ts`)
- `src/content/docs/guides/` — English end-user guides (Quick Start, Features, Sharing, Shortcuts, FAQ)
- `src/content/docs/reference/` — English technical docs (Overview, Architecture, Storage & Transfer, Security, Development)
- `src/content/docs/zh-tw/` — Traditional Chinese (`繁體中文`) mirror of the documentation
- `public/assets/` — Self-hosted landing page media and official app icon
- `src/styles/custom.css` — Light theme, compact typography, table overflow safety, and architecture diagram styles
