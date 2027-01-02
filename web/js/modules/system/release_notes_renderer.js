/**
 * @fileoverview Safe GitHub-Flavored Markdown renderer for update release notes.
 * Exposed as a method bag merged onto SystemManager via Object.assign.
 */
const SystemReleaseNotesRenderer = {
    /** Strip HTML comments outside code fences and extract reference link definitions. */
    _extractReferenceLinks(rawText) {
        const refLinks = new Map();
        const keptLines = [];
        const lines = String(rawText || '').split(/\r?\n/);
        let fenceChar = '';
        let inHtmlComment = false;

        for (const line of lines) {
            const fenceMatch = line.match(/^\s*(`{3,}|~{3,})/);
            if (fenceMatch) {
                const ch = fenceMatch[1][0];
                if (!fenceChar) fenceChar = ch;
                else if (fenceChar === ch && line.trim().startsWith(ch.repeat(3))) fenceChar = '';
                keptLines.push(line);
                continue;
            }
            if (fenceChar) {
                keptLines.push(line);
                continue;
            }

            let working = line;
            if (inHtmlComment) {
                const endIdx = working.indexOf('-->');
                if (endIdx === -1) continue;
                working = working.slice(endIdx + 3);
                inHtmlComment = false;
            }
            let prev;
            do {
                prev = working;
                working = working.replace(/<!--[\s\S]*?-->/g, '');
            } while (working !== prev);
            const openIdx = working.indexOf('<!--');
            if (openIdx !== -1) {
                working = working.slice(0, openIdx);
                inHtmlComment = true;
                if (!working.trim()) continue;
            }

            const refMatch = working.match(/^\s{0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*$/);
            if (refMatch) {
                const key = refMatch[1].trim().toLowerCase();
                const url = refMatch[2].trim();
                if (/^https?:\/\//i.test(url)) {
                    refLinks.set(key, SystemManager._esc(url));
                    continue;
                }
            }
            keptLines.push(working);
        }

        return { cleanedText: keptLines.join('\n'), refLinks };
    },

    /** Format inline bold, italic, and strikethrough while protecting snake_case identifiers. */
    _formatInlineEmphasis(text) {
        return String(text || '')
            .replace(/\*\*\*([^\n*]+?)\*\*\*/g, '<strong><em>$1</em></strong>')
            .replace(/(^|[^a-zA-Z0-9_])___([^\n_]+?)___(?![a-zA-Z0-9_])/g, '$1<strong><em>$2</em></strong>')
            .replace(/\*\*((?:(?!\*\*).)+?)\*\*/g, '<strong>$1</strong>')
            .replace(/(^|[^a-zA-Z0-9_])__((?:(?!__).)+?)__(?![a-zA-Z0-9_])/g, '$1<strong>$2</strong>')
            .replace(/~~([^\n]+?)~~/g, '<del>$1</del>')
            .replace(/(^|[^*])\*([^\n*]+?)\*(?!\*)/g, '$1<em>$2</em>')
            .replace(/(^|[^a-zA-Z0-9_])_([^\n_]+?)_(?![a-zA-Z0-9_])/g, '$1<em>$2</em>');
    },

    /** Render inline Markdown (code, escapes, links, images, autolinks, emphasis) safely on escaped text. */
    _formatInlineMarkdown(escapedText, refLinks = null) {
        const stashed = [];
        const stashToken = (html) => {
            const token = `\uE000MD${stashed.length}\uE001`;
            stashed.push(html);
            return token;
        };

        let text = String(escapedText || '').replace(/(`+)([^\n]*?)\1/g, (_m, _ticks, rawCode) => {
            const normalized = (rawCode.length >= 2 && rawCode.startsWith(' ') && rawCode.endsWith(' ') && rawCode.trim())
                ? rawCode.slice(1, -1)
                : rawCode;
            return stashToken(`<code class="update-md-code">${normalized}</code>`);
        });

        text = text.replace(/\\(&lt;|&gt;|&quot;|&#39;|[\\`*_{}[\]()#+\-.!~|])/g, (_m, ch) => stashToken(ch));

        text = text
            .replace(/&lt;br\s*\/?&gt;/gi, () => stashToken('<br>'))
            .replace(/&lt;kbd&gt;((?:(?!&lt;\/kbd&gt;)[^\n])+)&lt;\/kbd&gt;/gi, (_m, body) =>
                stashToken(`<kbd class="update-md-kbd">${body}</kbd>`)
            );

        const buildLinkHtml = (labelHtml, url) =>
            `<a class="update-md-link" href="${url}" data-external-url="${url}">${labelHtml}</a>`;
        const urlPattern = 'https?:\\/\\/[^\\s()]+(?:\\([^\\s()]*\\)[^\\s()]*)*';
        const titleOpt = '(?:\\s+(?:&quot;(?:(?!&quot;).)*?&quot;|&#39;(?:(?!&#39;).)*?&#39;))?';

        text = text.replace(new RegExp(`!\\[([^\\]]*)\\]\\((${urlPattern})${titleOpt}\\)`, 'g'), (_m, alt, url) =>
            stashToken(buildLinkHtml(alt ? SystemManager._formatInlineEmphasis(alt) : url, url))
        );

        text = text.replace(new RegExp(`\\[([^\\]]+)\\]\\((${urlPattern})${titleOpt}\\)`, 'g'), (_m, label, url) =>
            stashToken(buildLinkHtml(SystemManager._formatInlineEmphasis(label), url))
        );

        if (refLinks && refLinks.size > 0) {
            text = text.replace(/\[([^\]]+)\]\[([^\]]*)\]/g, (full, label, refId) => {
                const lookupKey = (refId || label).trim().toLowerCase();
                const resolvedUrl = refLinks.get(lookupKey);
                if (!resolvedUrl) return full;
                return stashToken(buildLinkHtml(SystemManager._formatInlineEmphasis(label), resolvedUrl));
            });
        }

        text = text.replace(/&lt;(https?:\/\/(?:(?!&gt;)[^\s])+)&gt;/g, (_m, url) =>
            stashToken(buildLinkHtml(url, url))
        );

        text = text.replace(/(https?:\/\/[^\s<\uE000]+)/g, (match) => {
            let url = match;
            let suffix = '';
            while (true) {
                const entityMatch = url.match(/(&gt;|&lt;|&quot;|&#39;)$/);
                if (entityMatch) {
                    suffix = entityMatch[1] + suffix;
                    url = url.slice(0, -entityMatch[1].length);
                    continue;
                }
                if (/[.,;:!?]$/.test(url)) {
                    suffix = url.slice(-1) + suffix;
                    url = url.slice(0, -1);
                    continue;
                }
                if (url.endsWith(')')) {
                    const opens = (url.match(/\(/g) || []).length;
                    const closes = (url.match(/\)/g) || []).length;
                    if (closes > opens) {
                        suffix = ')' + suffix;
                        url = url.slice(0, -1);
                        continue;
                    }
                }
                if (url.endsWith(']')) {
                    const opens = (url.match(/\[/g) || []).length;
                    const closes = (url.match(/\]/g) || []).length;
                    if (closes > opens) {
                        suffix = ']' + suffix;
                        url = url.slice(0, -1);
                        continue;
                    }
                }
                break;
            }
            if (!url) return match;
            return `${stashToken(buildLinkHtml(url, url))}${suffix}`;
        });

        text = SystemManager._formatInlineEmphasis(text);

        for (let pass = 0; pass < 3 && text.includes('\uE000MD'); pass += 1) {
            text = text.replace(/\uE000MD(\d+)\uE001/g, (_m, idx) => stashed[Number(idx)] ?? '');
        }
        return text;
    },

    _parseTableCells(line) {
        let trimmed = String(line || '').trim();
        if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
        if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
        return trimmed.split('|').map((cell) => cell.trim());
    },

    _isTableDelimiterRow(line) {
        const trimmed = String(line || '').trim();
        if (!trimmed.includes('-')) return false;
        const cells = SystemManager._parseTableCells(trimmed);
        return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
    },

    _renderTableBlock(headerLine, alignLine, bodyLines, refLinks) {
        const headers = SystemManager._parseTableCells(headerLine);
        const alignments = SystemManager._parseTableCells(alignLine).map((cell) => {
            if (cell.startsWith(':') && cell.endsWith(':')) return 'center';
            if (cell.endsWith(':')) return 'right';
            return 'left';
        });

        const thHtml = headers
            .map((h, i) => `<th style="text-align:${alignments[i] || 'left'}">${SystemManager._formatInlineMarkdown(h, refLinks)}</th>`)
            .join('');
        const rowsHtml = bodyLines
            .map((rowLine) => {
                const cells = SystemManager._parseTableCells(rowLine);
                const tds = headers
                    .map((_h, i) => `<td style="text-align:${alignments[i] || 'left'}">${SystemManager._formatInlineMarkdown(cells[i] || '', refLinks)}</td>`)
                    .join('');
                return `<tr>${tds}</tr>`;
            })
            .join('');

        return `<div class="update-md-table-wrap"><table class="update-md-table"><thead><tr>${thHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
    },

    _renderBlockquote(quoteLines, refLinks) {
        const innerLines = quoteLines.map((l) => l.trim().replace(/^&gt;\s?/, ''));
        let alertClass = '';
        let alertHeaderHtml = '';

        if (innerLines.length > 0) {
            const alertMatch = innerLines[0].trim().match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s+(.*))?$/i);
            if (alertMatch) {
                const kind = alertMatch[1].toUpperCase();
                alertClass = ` is-alert update-md-alert-${kind.toLowerCase()}`;
                alertHeaderHtml = `<div class="update-md-alert-title">${SystemManager._esc(kind)}</div>`;
                const restInline = (alertMatch[2] || '').trim();
                innerLines.splice(0, 1, ...(restInline ? [restInline] : []));
            }
        }

        const innerHtml = SystemManager._renderMarkdownBlocks(innerLines, refLinks);
        return `<blockquote class="update-md-quote${alertClass}">${alertHeaderHtml}${innerHtml}</blockquote>`;
    },

    _isBlockBoundary(lines, idx) {
        const raw = lines[idx];
        const trimmed = raw.trim();
        if (!trimmed) return true;
        if (/^(`{3,}|~{3,})/.test(trimmed)) return true;
        if (/^(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(trimmed)) return true;
        if (/^(#{1,6})\s+/.test(trimmed)) return true;
        if (trimmed.startsWith('&gt;')) return true;
        if (/^(\s*)([-*+]|\d+[.)])\s+/.test(raw)) return true;
        if (/^&lt;details(?:\s+open)?&gt;$/i.test(trimmed)) return true;
        if (idx + 1 < lines.length && trimmed.includes('|') && SystemManager._isTableDelimiterRow(lines[idx + 1])) return true;
        return false;
    },

    _renderMarkdownBlocks(lines, refLinks = null) {
        const htmlParts = [];
        const listStack = [];

        const closeListsToIndent = (targetIndent = -1, requiredTag = null) => {
            while (listStack.length > 0) {
                const top = listStack[listStack.length - 1];
                if (targetIndent >= 0 && top.indent < targetIndent) break;
                if (targetIndent >= 0 && top.indent === targetIndent && (!requiredTag || top.tag === requiredTag)) break;
                if (top.liOpen) {
                    htmlParts.push('</li>');
                    top.liOpen = false;
                }
                htmlParts.push(`</${top.tag}>`);
                listStack.pop();
            }
        };

        for (let i = 0; i < lines.length; i += 1) {
            const rawLine = lines[i];
            const trimmed = rawLine.trim();

            const fenceOpen = rawLine.match(/^(\s*)(`{3,}|~{3,})(.*)$/);
            if (fenceOpen) {
                closeListsToIndent();
                const indentLen = fenceOpen[1].length;
                const fenceChar = fenceOpen[2][0];
                const fenceMinLen = fenceOpen[2].length;
                const codeLines = [];
                i += 1;
                while (i < lines.length) {
                    const candTrimmed = lines[i].trim();
                    if (candTrimmed.startsWith(fenceChar.repeat(fenceMinLen)) && /^[`~]+\s*$/.test(candTrimmed)) {
                        break;
                    }
                    const lineContent = indentLen > 0 && lines[i].slice(0, indentLen).trim() === ''
                        ? lines[i].slice(indentLen)
                        : lines[i];
                    codeLines.push(lineContent);
                    i += 1;
                }
                htmlParts.push(`<pre class="update-md-pre"><code>${codeLines.join('\n')}</code></pre>`);
                continue;
            }

            if (!trimmed) {
                closeListsToIndent();
                continue;
            }

            if (/^&lt;details(?:\s+open)?&gt;$/i.test(trimmed)) {
                closeListsToIndent();
                const startOpen = /open&gt;$/i.test(trimmed) ? ' open' : '';
                let summaryHtml = 'Details';
                const innerLines = [];
                let j = i + 1;
                let foundClose = false;
                while (j < lines.length) {
                    const innerTrim = lines[j].trim();
                    if (/^&lt;\/details&gt;$/i.test(innerTrim)) {
                        foundClose = true;
                        break;
                    }
                    const sumMatch = innerTrim.match(/^&lt;summary&gt;(.*?)&lt;\/summary&gt;$/i);
                    if (sumMatch && innerLines.length === 0) {
                        summaryHtml = SystemManager._formatInlineMarkdown(sumMatch[1], refLinks);
                    } else {
                        innerLines.push(lines[j]);
                    }
                    j += 1;
                }
                if (foundClose) {
                    const bodyHtml = SystemManager._renderMarkdownBlocks(innerLines, refLinks);
                    htmlParts.push(`<details class="update-md-details"${startOpen}><summary>${summaryHtml}</summary>${bodyHtml}</details>`);
                    i = j;
                    continue;
                }
            }

            if (/^(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/.test(trimmed)) {
                closeListsToIndent();
                htmlParts.push('<hr class="update-md-hr">');
                continue;
            }

            const headingMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
            if (headingMatch) {
                closeListsToIndent();
                const level = headingMatch[1].length <= 2 ? 'h3' : 'h4';
                const cls = level === 'h3' ? 'update-md-h2' : 'update-md-h3';
                const headingText = headingMatch[2].replace(/\s+#+\s*$/, '');
                htmlParts.push(`<${level} class="${cls}">${SystemManager._formatInlineMarkdown(headingText, refLinks)}</${level}>`);
                continue;
            }

            if (i + 1 < lines.length && trimmed.includes('|') && SystemManager._isTableDelimiterRow(lines[i + 1])) {
                closeListsToIndent();
                const headerLine = rawLine;
                const alignLine = lines[i + 1];
                const bodyLines = [];
                i += 2;
                while (i < lines.length && lines[i].trim() && lines[i].includes('|') && !lines[i].trim().startsWith('&gt;')) {
                    bodyLines.push(lines[i]);
                    i += 1;
                }
                i -= 1;
                htmlParts.push(SystemManager._renderTableBlock(headerLine, alignLine, bodyLines, refLinks));
                continue;
            }

            if (trimmed.startsWith('&gt;')) {
                closeListsToIndent();
                const quoteLines = [];
                while (i < lines.length && lines[i].trim().startsWith('&gt;')) {
                    quoteLines.push(lines[i]);
                    i += 1;
                }
                i -= 1;
                htmlParts.push(SystemManager._renderBlockquote(quoteLines, refLinks));
                continue;
            }

            const ulMatch = rawLine.match(/^(\s*)[-*+]\s+(.*)$/);
            const olMatch = !ulMatch ? rawLine.match(/^(\s*)\d+[.)]\s+(.*)$/) : null;
            if (ulMatch || olMatch) {
                const indent = (ulMatch || olMatch)[1].replace(/\t/g, '  ').length;
                const itemBody = (ulMatch || olMatch)[2].trim();
                const tag = ulMatch ? 'ul' : 'ol';

                closeListsToIndent(indent, tag);
                const top = listStack[listStack.length - 1];
                if (!top || indent > top.indent) {
                    htmlParts.push(`<${tag}>`);
                    listStack.push({ tag, indent, liOpen: false });
                }

                const activeList = listStack[listStack.length - 1];
                if (activeList.liOpen) {
                    htmlParts.push('</li>');
                }

                const taskMatch = itemBody.match(/^\[([ xX])\]\s+(.*)$/);
                if (taskMatch) {
                    const checked = taskMatch[1].toLowerCase() === 'x';
                    const markHtml = `<span class="update-md-checkbox${checked ? ' is-checked' : ''}" aria-hidden="true">${checked ? '&#10003;' : ''}</span>`;
                    htmlParts.push(`<li class="update-md-task-item">${markHtml}<span>${SystemManager._formatInlineMarkdown(taskMatch[2], refLinks)}</span>`);
                } else {
                    htmlParts.push(`<li>${SystemManager._formatInlineMarkdown(itemBody, refLinks)}`);
                }
                activeList.liOpen = true;
                continue;
            }

            if (i + 1 < lines.length && /^(?:=+|-+)\s*$/.test(lines[i + 1].trim())) {
                closeListsToIndent();
                const isH2 = lines[i + 1].trim().startsWith('=');
                const level = isH2 ? 'h3' : 'h4';
                const cls = isH2 ? 'update-md-h2' : 'update-md-h3';
                htmlParts.push(`<${level} class="${cls}">${SystemManager._formatInlineMarkdown(trimmed, refLinks)}</${level}>`);
                i += 1;
                continue;
            }

            closeListsToIndent();
            const paraSegments = [];
            while (true) {
                const curRaw = lines[i];
                const hasHardBreak = / {2,}$/.test(curRaw) || /\\$/.test(curRaw.trimEnd());
                const cleanSegment = curRaw.trim().replace(/\\$/, '').trim();
                paraSegments.push({ html: SystemManager._formatInlineMarkdown(cleanSegment, refLinks), hasHardBreak });
                if (i + 1 >= lines.length || SystemManager._isBlockBoundary(lines, i + 1)) {
                    break;
                }
                i += 1;
            }
            const joinedPara = paraSegments
                .map((seg, idx) => (idx < paraSegments.length - 1 ? `${seg.html}${seg.hasHardBreak ? '<br>' : ' '}` : seg.html))
                .join('');
            htmlParts.push(`<p>${joinedPara}</p>`);
        }

        closeListsToIndent();
        return htmlParts.join('');
    },

    /** Render sanitized HTML from GitHub-Flavored Markdown release notes. */
    _formatReleaseNotesHtml(rawNotes) {
        const fallback = SystemManager._t('update.no_release_notes', 'Bug fixes and improvements.');
        const { cleanedText, refLinks } = SystemManager._extractReferenceLinks(rawNotes || fallback);
        const escaped = SystemManager._esc(cleanedText || fallback);
        const lines = escaped.split(/\r?\n/);
        return SystemManager._renderMarkdownBlocks(lines, refLinks);
    },
};
