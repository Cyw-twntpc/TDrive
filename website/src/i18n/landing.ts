// Bilingual copy for the custom TDrive landing page.
// Reads the root VERSION file at build time so version badges and direct installer URLs stay in sync.
import fs from 'node:fs';
import path from 'node:path';

export type Locale = 'en' | 'zh-TW';

function readAppVersion(): string {
	try {
		return fs.readFileSync(path.resolve(process.cwd(), '../VERSION'), 'utf8').trim() || '2.13.0';
	} catch {
		return '2.13.0';
	}
}

export const APP_VERSION = readAppVersion();

const REPO = 'https://github.com/Cyw-twntpc/TDrive';
const RELEASES = `${REPO}/releases/latest`;
const DIRECT_INSTALLER = `${REPO}/releases/download/v${APP_VERSION}/TDrive-Setup-${APP_VERSION}.exe`;

export const links = {
	download: DIRECT_INSTALLER,
	releases: RELEASES,
	repo: REPO,
	changelog: `${REPO}/blob/main/docs/CHANGELOG.md`,
	telegramApi: 'https://my.telegram.org',
};

export const copy = {
	en: {
		lang: 'en',
		title: 'TDrive — Encrypted, unlimited cloud storage on Telegram',
		description:
			'TDrive turns your private Telegram groups into a fast, end-to-end encrypted cloud drive for Windows. Free and open source.',
		base: '/',
		docs: '/guides/quick-start/',
		securityDoc: '/reference/security/',
		altLocale: { href: '/zh-tw/', label: '中文' },
		nav: { features: 'Features', how: 'How it works', security: 'Security', faq: 'FAQ', docs: 'Docs', download: 'Download' },
		hero: {
			eyebrow: `v${APP_VERSION} · Free & open source`,
			titleA: 'Unlimited cloud storage,',
			titleB: 'encrypted on your desktop.',
			sub: 'TDrive turns your private Telegram groups into a fast, end-to-end encrypted cloud drive for Windows — with instant streaming, previews, and secure sharing. No subscriptions. No servers.',
			primary: 'Download for Windows',
			secondary: 'Read the docs',
			meta: 'Windows 10 / 11 · x64 · MIT License',
		},
		mock: {
			myFiles: 'My Files',
			folders: ['Imported Shares', 'Documents', 'Media & Studio', 'Projects', 'Travel 2026'],
			search: 'Search in TDrive',
			cols: ['Name', 'Modified', 'Size'],
			uploading: 'Uploading',
			encrypting: 'Encrypting chunk 14 / 32',
			encrypted: 'Encrypted locally',
		},
		stats: [
			{ value: 'AES-256', label: 'GCM encryption, done on your PC' },
			{ value: '0', label: 'TDrive servers in the loop' },
			{ value: '8 MB', label: 'encrypted chunks, any file size' },
			{ value: '11', label: 'interface languages' },
		],
		features: {
			eyebrow: 'Features',
			title: 'Everything a cloud drive should be.',
			sub: 'Built like a native file explorer, powered by Telegram’s infrastructure, private by default.',
			items: {
				storage: {
					title: 'No storage caps',
					body: 'Files of any size are split into encrypted 8 MB chunks and spread across your own private Telegram groups.',
				},
				stream: {
					title: 'Stream without downloading',
					body: 'Seek through HD video and lossless FLAC instantly via a local, token-protected streaming proxy.',
				},
				share: {
					title: 'Encrypted share links',
					body: 'Send whole folders as one compact link. Recipients preview the tree before importing.',
				},
				preview: {
					title: 'Preview everything',
					body: 'PDF, Word, Excel, PowerPoint, images and 35+ code languages — right inside the app.',
				},
				transfer: {
					title: 'A queue that keeps up',
					body: 'Pause, resume, drag to reorder, and add worker bots for parallel uploads.',
				},
				desktop: {
					title: 'Feels native on Windows',
					body: 'Drag from Explorer, 30-day trash with undo, light & dark themes, shortcuts for everything.',
				},
			},
		},
		how: {
			eyebrow: 'How it works',
			title: 'Up and running in three steps.',
			steps: [
				{
					title: 'Install',
					body: 'Run the installer. Choose Full for the media and Office engines, or Compact and fetch them later on demand.',
				},
				{
					title: 'Connect Telegram',
					body: 'Get a free API ID and hash from my.telegram.org, then sign in with a QR code or your phone number.',
				},
				{
					title: 'Drop your files in',
					body: 'Drag files or whole folders into the window. Encryption, chunking and sync happen automatically.',
				},
			],
		},
		security: {
			eyebrow: 'Privacy & security',
			title: 'Encrypted before it ever leaves your PC.',
			sub: 'Telegram only stores opaque encrypted chunks. Your keys stay bound to your machine and never touch a TDrive server — because there isn’t one.',
			points: [
				'AES-256-GCM for every file chunk and database snapshot',
				'PBKDF2-HMAC-SHA256 with 600,000 iterations',
				'Optional zero-knowledge password for cloud metadata',
				'SHA-256 verified updates and runtime engines',
			],
			link: 'Read the security model',
			pipeline: { file: 'Your file', encrypt: 'Encrypted locally', cloud: 'Your Telegram groups' },
		},
		faq: {
			eyebrow: 'FAQ',
			title: 'Questions, answered.',
			items: [
				{
					q: 'Is it really free and unlimited?',
					a: 'Yes. TDrive is MIT-licensed with no subscriptions or tiers. It stores data in your own Telegram groups, so TDrive imposes no cap — only Telegram’s normal rate limits apply during heavy bulk transfers.',
				},
				{
					q: 'Can Telegram or anyone else read my files?',
					a: 'File contents are encrypted with AES-256-GCM before upload. Database snapshots use an api_id-derived key by default; enable a custom cloud database password for full zero-knowledge protection.',
				},
				{
					q: 'Do I need VLC, FFmpeg or LibreOffice?',
					a: 'No. Uploading, downloading, images, PDFs and code previews work out of the box. Media and Office engines download on demand with SHA-256 verification when you first need them.',
				},
				{
					q: 'What happens if a transfer is interrupted?',
					a: 'Progress is staged safely on disk, so paused or interrupted uploads, downloads and engine downloads resume exactly where they left off.',
				},
			],
		},
		cta: {
			title: 'Take back your storage.',
			sub: 'Free, open source, and entirely yours.',
			primary: 'Download TDrive',
			secondary: 'Star on GitHub',
		},
		footer: {
			tagline: 'Private desktop cloud drive powered by Telegram.',
			license: 'Released under the MIT License.',
			product: 'Product',
			resources: 'Resources',
			links: {
				download: 'Download',
				changelog: 'Changelog',
				quickStart: 'Quick start',
				architecture: 'Architecture',
				security: 'Security',
				github: 'GitHub',
			},
			hrefs: {
				quickStart: '/guides/quick-start/',
				architecture: '/reference/architecture/',
				security: '/reference/security/',
			},
		},
	},
	'zh-TW': {
		lang: 'zh-TW',
		title: 'TDrive — 以 Telegram 打造的加密無限雲端硬碟',
		description: 'TDrive 將您的私人 Telegram 群組變成快速、端對端加密的 Windows 雲端硬碟。免費且開源。',
		base: '/zh-tw/',
		docs: '/zh-tw/guides/quick-start/',
		securityDoc: '/zh-tw/reference/security/',
		altLocale: { href: '/', label: 'EN' },
		nav: { features: '功能', how: '使用方式', security: '安全性', faq: '常見問題', docs: '文件', download: '下載' },
		hero: {
			eyebrow: `v${APP_VERSION} · 免費開源`,
			titleA: '無限雲端空間，',
			titleB: '在你的桌面上加密。',
			sub: 'TDrive 將你的私人 Telegram 群組變成快速、端對端加密的 Windows 雲端硬碟——支援即時串流、檔案預覽與安全分享。無需訂閱，也沒有任何伺服器。',
			primary: '下載 Windows 版',
			secondary: '閱讀文件',
			meta: 'Windows 10 / 11 · x64 · MIT 授權',
		},
		mock: {
			myFiles: '我的檔案',
			folders: ['已匯入分享', '文件', '影音工作室', '專案', '2026 旅行'],
			search: '在 TDrive 中搜尋',
			cols: ['名稱', '修改日期', '大小'],
			uploading: '上傳中',
			encrypting: '正在加密分塊 14 / 32',
			encrypted: '已於本機加密',
		},
		stats: [
			{ value: 'AES-256', label: 'GCM 加密，全程在本機完成' },
			{ value: '0', label: '台 TDrive 伺服器經手' },
			{ value: '8 MB', label: '加密分塊，不限檔案大小' },
			{ value: '11', label: '種介面語言' },
		],
		features: {
			eyebrow: '功能',
			title: '雲端硬碟該有的，一樣不少。',
			sub: '像原生檔案總管一樣好用，以 Telegram 基礎設施驅動，預設即保護隱私。',
			items: {
				storage: {
					title: '沒有容量上限',
					body: '任意大小的檔案都會切成加密的 8 MB 分塊，分散存放在你自己的私人 Telegram 群組。',
				},
				stream: {
					title: '免下載直接串流',
					body: '透過本機 Token 保護的串流代理，HD 影片與無損 FLAC 都能即時拖曳播放。',
				},
				share: {
					title: '加密分享連結',
					body: '整個資料夾打包成一條精簡連結，對方匯入前可先預覽目錄結構。',
				},
				preview: {
					title: '什麼都能預覽',
					body: 'PDF、Word、Excel、PowerPoint、圖片與 35+ 種程式語言，直接在應用程式內開啟。',
				},
				transfer: {
					title: '跟得上的傳輸佇列',
					body: '暫停、續傳、拖曳排序，還能加入 Worker Bots 平行上傳。',
				},
				desktop: {
					title: '道地的 Windows 體驗',
					body: '從檔案總管拖放、30 天回收桶與復原、深淺色主題，全功能鍵盤快捷鍵。',
				},
			},
		},
		how: {
			eyebrow: '使用方式',
			title: '三個步驟，立即開始。',
			steps: [
				{
					title: '安裝',
					body: '執行安裝程式。選擇「完整安裝」一併取得影音與 Office 引擎，或「精簡安裝」日後再按需下載。',
				},
				{
					title: '連結 Telegram',
					body: '到 my.telegram.org 免費取得 API ID 與 Hash，再以 QR Code 或手機號碼登入。',
				},
				{
					title: '拖進檔案',
					body: '把檔案或整個資料夾拖進視窗，加密、分塊與同步全部自動完成。',
				},
			],
		},
		security: {
			eyebrow: '隱私與安全',
			title: '離開電腦之前，就已經加密。',
			sub: 'Telegram 只會看到無法解讀的加密分塊。你的金鑰綁定在自己的電腦上，從不經過 TDrive 伺服器——因為根本沒有伺服器。',
			points: [
				'每個檔案分塊與資料庫快照皆使用 AES-256-GCM',
				'PBKDF2-HMAC-SHA256，600,000 次迭代',
				'可選的零知識密碼，保護雲端中繼資料',
				'更新與外部引擎皆經 SHA-256 驗證',
			],
			link: '閱讀安全模型',
			pipeline: { file: '你的檔案', encrypt: '本機加密', cloud: '你的 Telegram 群組' },
		},
		faq: {
			eyebrow: '常見問題',
			title: '你可能想知道的。',
			items: [
				{
					q: '真的免費又無限嗎？',
					a: '是的。TDrive 採 MIT 授權，沒有訂閱或方案分級。資料存放在你自己的 Telegram 群組，TDrive 不設上限——只有大量連續傳輸時會受 Telegram 一般速率限制影響。',
				},
				{
					q: 'Telegram 或其他人看得到我的檔案嗎？',
					a: '檔案內容上傳前即以 AES-256-GCM 加密。資料庫快照預設使用由 api_id 衍生的金鑰；啟用自訂雲端資料庫密碼即可獲得完整零知識保護。',
				},
				{
					q: '一定要裝 VLC、FFmpeg 或 LibreOffice 嗎？',
					a: '不用。上傳、下載、圖片、PDF 與程式碼預覽開箱即用；需要影音或 Office 預覽時，才會按需下載並以 SHA-256 驗證引擎。',
				},
				{
					q: '傳輸中斷了怎麼辦？',
					a: '進度會安全暫存在磁碟上，暫停或中斷的上傳、下載與引擎下載都能從原處接續。',
				},
			],
		},
		cta: {
			title: '把儲存空間拿回自己手上。',
			sub: '免費、開源，完全屬於你。',
			primary: '下載 TDrive',
			secondary: '在 GitHub 加星',
		},
		footer: {
			tagline: '以 Telegram 驅動的私人桌面雲端硬碟。',
			license: '以 MIT 授權釋出。',
			product: '產品',
			resources: '資源',
			links: {
				download: '下載',
				changelog: '更新日誌',
				quickStart: '快速開始',
				architecture: '系統架構',
				security: '安全性',
				github: 'GitHub',
			},
			hrefs: {
				quickStart: '/zh-tw/guides/quick-start/',
				architecture: '/zh-tw/reference/architecture/',
				security: '/zh-tw/reference/security/',
			},
		},
	},
} as const;
