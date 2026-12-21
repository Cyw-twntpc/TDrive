/**
 * Minimal zero-dependency Node.js VM harness for testing real web/js/ scripts.
 */
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const REPO_ROOT = path.resolve(__dirname, '..', '..');

/**
 * Create a lightweight fake DOM + browser global context suitable for loading
 * vanilla ES6 scripts from web/js/ without jsdom or external npm packages.
 */
export function createBrowserContext(overrides = {}) {
    const events = [];
    const elements = new Map();
    const storage = new Map();

    const makeClassList = () => {
        const set = new Set();
        return {
            add: (...names) => names.forEach((n) => set.add(n)),
            remove: (...names) => names.forEach((n) => set.delete(n)),
            contains: (name) => set.has(name),
            toggle: (name, force) => {
                if (force === undefined) {
                    if (set.has(name)) {
                        set.delete(name);
                        return false;
                    }
                    set.add(name);
                    return true;
                }
                if (force) set.add(name);
                else set.delete(name);
                return Boolean(force);
            },
        };
    };

    const makeElement = (id = '') => {
        const attrs = new Map();
        const listeners = new Map();
        return {
            id,
            textContent: '',
            innerHTML: '',
            dataset: {},
            style: {},
            className: '',
            scrollLeft: 0,
            offsetLeft: 0,
            classList: makeClassList(),
            children: [],
            appendChild(child) {
                this.children.push(child);
                return child;
            },
            setAttribute(k, v) {
                attrs.set(k, String(v));
            },
            getAttribute(k) {
                return attrs.has(k) ? attrs.get(k) : null;
            },
            removeAttribute(k) {
                attrs.delete(k);
            },
            addEventListener(type, fn) {
                if (!listeners.has(type)) listeners.set(type, []);
                listeners.get(type).push(fn);
            },
            querySelector() {
                return null;
            },
            querySelectorAll() {
                return [];
            },
        };
    };

    const document = {
        title: '',
        getElementById(id) {
            if (!elements.has(id)) return null;
            return elements.get(id);
        },
        querySelector() {
            return null;
        },
        querySelectorAll() {
            return [];
        },
        createElement(tag) {
            return makeElement(tag);
        },
        createDocumentFragment() {
            const items = [];
            return {
                children: items,
                appendChild(el) {
                    items.push(el);
                    return el;
                },
            };
        },
        addEventListener(type, fn) {
            if (!this._listeners) this._listeners = new Map();
            if (!this._listeners.has(type)) this._listeners.set(type, []);
            this._listeners.get(type).push(fn);
        },
        dispatchEvent(evt) {
            events.push(evt);
            return true;
        },
        _registerElement(id, el = makeElement(id)) {
            elements.set(id, el);
            return el;
        },
    };

    class CustomEvent {
        constructor(type, init = {}) {
            this.type = type;
            this.detail = init.detail;
        }
    }

    const localStorage = {
        getItem: (k) => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: (k) => storage.delete(k),
        clear: () => storage.clear(),
    };

    const base = {
        console,
        Math,
        Date,
        Map,
        Set,
        Array,
        Object,
        Number,
        String,
        Boolean,
        JSON,
        RegExp,
        Intl,
        Error,
        Promise,
        CustomEvent,
        document,
        localStorage,
        setTimeout,
        clearTimeout,
        fetch: async () => ({ ok: false, status: 404, json: async () => ({}) }),
        t: (key) => key,
        UIManager: {
            escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
            formatBytes: (n) => `${n} B`,
            handleBackendError: () => {},
        },
        _events: events,
        _storage: storage,
        _makeElement: makeElement,
        ...overrides,
    };

    base.window = base;
    base.globalThis = base;
    return vm.createContext(base);
}

/**
 * Execute a web/js/ script file inside the given VM context.
 */
export function loadScript(context, relativePath) {
    const absPath = path.join(REPO_ROOT, relativePath);
    const source = fs.readFileSync(absPath, 'utf-8');
    vm.runInContext(source, context, { filename: absPath });
}

/**
 * Read a JSON file relative to the repository root.
 */
export function readRepoJson(relativePath) {
    const absPath = path.join(REPO_ROOT, relativePath);
    return JSON.parse(fs.readFileSync(absPath, 'utf-8'));
}
