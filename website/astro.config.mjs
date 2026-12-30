import fs from 'node:fs';
import path from 'node:path';
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

const appVersion = (() => {
	try {
		return fs.readFileSync(path.resolve(process.cwd(), '../VERSION'), 'utf8').trim() || '2.13.0';
	} catch {
		return '2.13.0';
	}
})();

// Public website and bilingual documentation for TDrive.
// Update `site` to your custom domain once connected on Cloudflare Pages.
export default defineConfig({
	site: 'https://www.tdriveapp.workers.dev',
	markdown: {
		gfm: true,
	},
	devToolbar: {
		enabled: false,
	},
	integrations: [
		starlight({
			title: 'TDrive',
			description:
				'Your private, unlimited, end-to-end encrypted Windows desktop cloud drive powered by Telegram.',
			favicon: '/favicon.png',
			logo: {
				src: './src/assets/tdrive-icon.png',
				alt: 'TDrive',
			},
			social: [
				{
					icon: 'github',
					label: 'GitHub',
					href: 'https://github.com/Cyw-twntpc/TDrive',
				},
			],
			editLink: {
				baseUrl: 'https://github.com/Cyw-twntpc/TDrive/edit/main/website/',
			},
			lastUpdated: false,
			defaultLocale: 'root',
			locales: {
				root: {
					label: 'English',
					lang: 'en',
				},
				'zh-tw': {
					label: '繁體中文',
					lang: 'zh-TW',
				},
			},
			customCss: ['./src/styles/custom.css'],
			head: [
				{
					tag: 'meta',
					attrs: {
						property: 'og:type',
						content: 'website',
					},
				},
				{
					tag: 'meta',
					attrs: {
						name: 'theme-color',
						content: '#ffffff',
					},
				},
				{
					tag: 'link',
					attrs: {
						rel: 'stylesheet',
						href: 'https://fonts.googleapis.com/css2?family=Figtree:wght@400..800&family=Noto+Sans+TC:wght@400;500;600;700&display=swap',
					},
				},
			],
			sidebar: [
				{
					label: 'User Guides',
					translations: {
						'zh-TW': '使用指南',
					},
					items: [
						{
							slug: 'guides/quick-start',
							label: 'Quick Start',
							translations: { 'zh-TW': '快速開始' },
						},
						{
							slug: 'guides/features',
							label: 'Features & Media',
							translations: { 'zh-TW': '功能與影音預覽' },
						},
						{
							slug: 'guides/sharing',
							label: 'Encrypted Sharing',
							translations: { 'zh-TW': '加密分享連結' },
						},
						{
							slug: 'guides/shortcuts',
							label: 'Keyboard Shortcuts',
							translations: { 'zh-TW': '鍵盤快捷鍵' },
						},
						{
							slug: 'guides/faq',
							label: 'FAQ',
							translations: { 'zh-TW': '常見問題' },
						},
					],
				},
				{
					label: 'Technical Docs',
					translations: {
						'zh-TW': '技術文件',
					},
					items: [
						{
							slug: 'reference/overview',
							label: 'Documentation Map',
							translations: { 'zh-TW': '文件導覽與技術棧' },
						},
						{
							slug: 'reference/architecture',
							label: 'System Architecture',
							translations: { 'zh-TW': '系統架構' },
						},
						{
							slug: 'reference/storage-and-transfer',
							label: 'Storage & Transfer Engine',
							translations: { 'zh-TW': '儲存與傳輸引擎' },
						},
						{
							slug: 'reference/security',
							label: 'Security & Cryptography',
							translations: { 'zh-TW': '安全性與加密機制' },
						},
						{
							slug: 'reference/development',
							label: 'Development & Release',
							translations: { 'zh-TW': '開發、打包與測試' },
						},
					],
				},
				{
					label: 'Links',
					translations: {
						'zh-TW': '相關連結',
					},
					items: [
						{
							label: `Download Setup (v${appVersion})`,
							translations: { 'zh-TW': `下載安裝程式 (v${appVersion})` },
							link: `https://github.com/Cyw-twntpc/TDrive/releases/download/v${appVersion}/TDrive-Setup-${appVersion}.exe`,
							attrs: { target: '_blank', rel: 'noopener noreferrer' },
						},
						{
							label: 'All Releases (GitHub)',
							translations: { 'zh-TW': '所有版本 (GitHub)' },
							link: 'https://github.com/Cyw-twntpc/TDrive/releases/latest',
							attrs: { target: '_blank', rel: 'noopener noreferrer' },
						},
						{
							label: 'Changelog (GitHub)',
							translations: { 'zh-TW': '更新日誌 (GitHub)' },
							link: 'https://github.com/Cyw-twntpc/TDrive/blob/main/docs/CHANGELOG.md',
							attrs: { target: '_blank', rel: 'noopener noreferrer' },
						},
					],
				},
			],
		}),
	],
});
