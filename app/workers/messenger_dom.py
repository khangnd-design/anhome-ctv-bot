"""Read only Messenger's conversation list and the selected thread, never the full page text."""

# Re-resolve each link and preview at click time. The list reorders after a read.
SCAN_THREADS = r"""
(links, {s, open, unreadTabActive = false, isRequest = false, allowRead = false, limit = 0}) => {
    const found = [];
    let inspected = 0;
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    for (const a of links) {
        if (!visible(a) || (a.closest(s.message_list) && !a.closest('nav,[role=navigation]'))) continue;
        const url = new URL(a.href);
        // Never open an archived link, even if it leaks into a requests list.
        if (url.origin !== location.origin || !/^\/messages\/(?:(?:requests|filtered)\/)?(?:e2ee\/)?t\/[\w.-]+\/?$/.test(url.pathname)) continue;
        const row = a.closest(s.thread_row) || a.closest('[role=gridcell]') || a;
        if (row.querySelectorAll('a[href*="/messages/"]').length > 1) continue;
        if (limit && inspected++ >= limit) break;
        if (!isRequest && !allowRead && (row.matches(s.read) || row.querySelector(s.read))) continue;
        const markers = [row, ...row.querySelectorAll(s.unread)];
        const marked = markers.some(el => {
            if (!el.matches(s.unread) || !visible(el) || el.closest('button,[role=button],[role=menuitem]')) return false;
            const label = el.getAttribute('aria-label') || '';
            return el.dataset.unread === 'true' || el.dataset.testid === 'unread-indicator' ||
                /^(?:\d+ )?(?:(?:tin nhắn|đoạn chat) )?(?:chưa đọc|unread)(?: messages?| chat)?[.:,]?$/i.test(label.trim());
        });
        // A bold contact name or the “Mark as unread” action is not an unread badge.
        const preview = row.querySelector(s.preview);
        const title = a.querySelector('strong, [dir=auto]') || a;
        const name = title.innerText.trim().split('\n')[0].trim();
        let previewText = preview?.innerText || '';
        if (!previewText) {
            const clone = a.cloneNode(true);
            if (title !== a) clone.querySelector('strong, [dir=auto]')?.remove();
            clone.querySelectorAll(s.unread + ',' + s.read + ',time,button,[role=button]').forEach(el => el.remove());
            previewText = clone.textContent || '';
        }
        previewText = previewText
            .replace(/\s+/g, ' ')
            .replace(/^(?:tin nhắn chưa đọc|unread message)\s*:\s*/iu, '')
            .replace(/\s*[·•]\s*(?:vừa xong|just now|\d+\s*(?:giây|phút|giờ|ngày|tuần|tháng|năm|secs?|mins?|hrs?|[smhdwy]))$/iu, '')
            .trim();
        if (/^(?:bạn|you)\s*:/iu.test(previewText)) continue;
        const bold = preview && visible(preview) && Number(getComputedStyle(preview).fontWeight) >= 700;
        const dot = !marked && !bold && Array.from(row.querySelectorAll(s.unread_dot)).some(el => {
            if (el.childNodes.length || el.closest('button,[role=button],[role=menuitem]') || !visible(el)) return false;
            const {width, height} = el.getBoundingClientRect();
            if (width !== height || width < 8 || width > 14) return false;
            const style = getComputedStyle(el);
            return parseFloat(style.borderRadius) >= width / 2 && Number(style.opacity) === 1 &&
                ['rgb(8, 102, 255)', 'rgb(24, 119, 242)', 'rgb(0, 132, 255)'].includes(style.backgroundColor);
        });
        if (!isRequest && !allowRead && !unreadTabActive && !marked && !bold && !dot) continue;
        if (open) {
            if (a.href !== open.href || name !== open.name || previewText !== open.preview) continue;
            a.click();
            return true;
        }
        found.push({href: a.href, name, preview: previewText, unread: marked || bold || dot});
    }
    return open ? false : found;
}
"""

# Relationship evidence must come from Messenger UI outside message rows. Never trust
# a customer's display name, bubble, quoted message or a contact card as proof.
READ_THREAD = r"""
(pane, {s, request, tag, key, acceptedRequest = false, verifiedProfileUrl = ''}) => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const all = (node, selector) => Array.from(node.querySelectorAll(selector)).filter(visible);
    const uiHeadings = /^(?:tin nhắn|messages?|soạn|compose|trang cá nhân|profile|thông tin về đoạn chat|chat info|tùy chỉnh đoạn chat|customize chat|file phương tiện và file|media and files|quyền riêng tư và hỗ trợ|privacy and support|được mã hóa đầu cuối|end-to-end encrypted)$/iu;
    const outsideMessages = el => !el.closest(s.message_list) &&
        !el.closest('nav,[role=navigation],blockquote,[contenteditable=true]');
    const nameOf = el => (el.innerText || '').trim().split('\n')[0].trim()
        .replace(/^(?:cuộc trò chuyện với|conversation with)\s+/iu, '').trim();
    const isProfileHref = href => {
        try {
            const u = new URL(href, location.origin);
            if (u.protocol !== 'https:' || u.username || u.password || (u.port && u.port !== '443') ||
                !/^(?:(?:www|web|m)\.)?facebook\.com$/i.test(u.hostname)) return false;
            if (u.pathname === '/profile.php') return /^\d+$/.test(u.searchParams.get('id') || '');
            return /^\/[\w.-]+\/?$/.test(u.pathname) &&
                !/^\/(?:messages|help|groups|settings|marketplace|watch|gaming|login|checkpoint|captcha|recover|privacy|policies|notifications|friends|me|home|home\.php|search|pages|events|share|reel|reels|story|stories|photo|photos|l\.php)(?:\/|$)/i.test(u.pathname);
        } catch { return false; }
    };
    const validName = el => outsideMessages(el) && nameOf(el) && !uiHeadings.test(nameOf(el));
    let header = all(pane, s.thread_header_name).find(validName);
    if (!header) {
        const fallback = all(pane, s.thread_header_fallback).filter(validName);
        header = fallback.find(el => el.matches('a[href]') && isProfileHref(el.href)) ||
            fallback.find(el => el.matches('h3,[role=heading]'));
    }
    const name = header && nameOf(header);
    if (!name) return {reason: 'chưa xác nhận tiêu đề'};
    const panels = all(pane, s.relationship_panel).filter(el =>
        !el.closest(s.message_list) && !el.closest(s.message_row) && !el.querySelector(s.message_list) &&
        !el.closest('[contenteditable=true]') && !header.contains(el));
    const labels = panels.flatMap(el => [el.getAttribute('aria-label') || '', ...el.innerText.split('\n')])
        .map(t => t.trim()).filter(t => t && t !== name);
    const matches = patterns => patterns.some(p => labels.some(t => new RegExp(p, 'iu').test(t)));
    if (matches(s.group_chat_indicators) || pane.querySelector('[data-thread-type="group"]'))
        return {reason: 'nhóm chat'};
    const accept = request && panels.some(el => el.matches('button,[role=button]') &&
        new RegExp(s.request_accept, 'iu').test((el.getAttribute('aria-label') || el.innerText).trim()));
    // acceptedRequest is supplied only after this call verified a stranger and the
    // worker clicked Messenger's own Accept control for this exact incoming batch.
    if (matches(s.friend_indicators)) return {reason: 'bạn bè'};
    const profileAnchors = all(pane, s.profile_link).filter(a => {
        if (!outsideMessages(a) || !isProfileHref(a.href)) return false;
        const lbl = (a.getAttribute('aria-label') || '').trim();
        const txt = nameOf(a);
        return (
            /^(?:trang cá nhân|profile)(?:\s|$)/iu.test(lbl) ||
            /^(?:trang cá nhân|profile)$/iu.test(txt) ||
            txt.toLowerCase() === name.toLowerCase() ||
            a === header
        );
    });
    const namedProfile = profileAnchors.find(a => nameOf(a).toLowerCase() === name.toLowerCase());
    const profileAnchor = namedProfile ||
        (new Set(profileAnchors.map(a => a.href)).size === 1 ? profileAnchors[0] : null);
    const profileUrl = profileAnchor ? profileAnchor.href : '';
    const verifiedStranger = matches(s.non_friend_indicators) || accept || (request && acceptedRequest) ||
        (profileUrl && profileUrl === verifiedProfileUrl);
    const needsProfileCheck = !verifiedStranger && Boolean(profileUrl);
    if (!verifiedStranger && !needsProfileCheck)
        return {reason: 'chưa xác nhận được trạng thái chưa kết bạn'};

    const primaryLists = all(pane, s.message_list_primary).filter(el => !all(el, s.message_list_primary).length);
    const topRows = node => {
        const rows = all(node, s.message_row).filter(el => {
            const parent = el.parentElement.closest(s.message_row);
            return !parent || parent === node || !node.contains(parent);
        });
        return rows.flatMap(row => {
            if (!row.matches(s.message_table) || row.hasAttribute('aria-label')) return [row];
            const children = all(row, s.message_row).filter(el => el.parentElement.closest(s.message_row) === row);
            return children.length ? children : [row];
        });
    };
    let list = null;
    let rows = [];
    let bounds = pane.getBoundingClientRect();
    if (primaryLists.length === 1) {
        list = primaryLists[0];
        bounds = list.getBoundingClientRect();
        const owner = list.closest('[data-thread-id]');
        if (owner && owner.dataset.threadId !== key) return {reason: 'sai mã hội thoại'};
        rows = topRows(list);
    } else if (primaryLists.length === 0) {
        const tables = all(pane, s.message_table).filter(el => !all(el, s.message_table).length);
        if (tables.length === 1) {
            const innerRows = topRows(tables[0]);
            if (innerRows.length) {
                list = tables[0];
                bounds = list.getBoundingClientRect();
                const owner = list.closest('[data-thread-id]');
                if (owner && owner.dataset.threadId !== key) return {reason: 'sai mã hội thoại'};
                rows = innerRows;
            } else {
                rows = tables;
            }
        } else if (tables.length > 1) {
            rows = tables;
        } else {
            return {reason: 'không xác định được vùng tin nhắn'};
        }
    } else {
        return {reason: 'không xác định được vùng tin nhắn'};
    }
    if (rows.some(row => {
        const owner = row.closest('[data-thread-id]');
        return owner && owner.dataset.threadId !== key;
    })) return {reason: 'sai mã hội thoại'};
    let texts = [], pictures = [], ids = [];
    for (const row of rows.reverse()) {
        const blocks = all(row,s.message_text).filter(el => !el.querySelector(s.message_text) &&
            !el.closest('button,[role=button],h4,time,blockquote,[role=heading]') && el.innerText.trim());
        const images = all(row,s.incoming_images).filter(img => img.width >= 100 && img.height >= 80 &&
            !img.closest('blockquote,[role=heading]'));
        const bubble = blocks[0] || images[0];
        if (!bubble) {
            if (row.matches('[role=separator]') || row.querySelector('time')) continue;
            break;
        }
        const label = row.getAttribute('aria-label') || row.querySelector('h4')?.innerText || '';
        const direction = row.dataset.direction;
        if (direction === 'outgoing' || /(?:^|,\s*)(?:you|bạn)(?: đã gửi| sent|:|$)/iu.test(label.trim())) break;
        if (direction !== 'incoming') {
            // Without explicit sender metadata only accept an unambiguously left-aligned bubble.
            const rect = bubble.getBoundingClientRect();
            if (direction || rect.left - bounds.left + 40 >= bounds.right - rect.right) break;
        }
        texts.unshift(...blocks.map(el => el.innerText.trim()));
        pictures.unshift(...images);
        // Labels can change with locale/time or share a long prefix. Without a
        // native ID the worker fingerprints the complete incoming batch instead.
        ids.unshift(row.dataset.messageId || row.querySelector('[data-message-id]')?.dataset.messageId || '');
    }
    if (!ids.length) return {reason: 'tin cuối do mình gửi hoặc không rõ người gửi'};
    const latest = pictures.slice(-2);
    if (tag) {
        pane.querySelectorAll('[data-bot-incoming-img]').forEach(el => el.removeAttribute('data-bot-incoming-img'));
        latest.forEach(img => img.setAttribute('data-bot-incoming-img','1'));
    }
    const out = {name, text: texts.join('\n'), ids, images: latest.map(img => img.currentSrc || img.src)};
    if (needsProfileCheck) {
        out.needs_profile_check = true;
        out.profile_url = profileUrl;
    }
    return out;
}
"""


READ_PROFILE_RELATIONSHIP = r"""
(requireHeading = false) => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const mains = Array.from(document.querySelectorAll('main,[role=main]')).filter(visible);
    const root = mains.length === 1 ? mains[0] : document.body;
    const excluded = 'nav,[role=navigation],article,[role=article],[role=dialog],[role=menu]';
    const labels = Array.from(root.querySelectorAll('button,[role=button]'))
        .filter(el => visible(el) && !el.closest(excluded))
        .flatMap(el => [el.getAttribute('aria-label') || '', ...(el.innerText || '').split('\n')])
        .map(text => text.trim()).filter(Boolean);
    const headingSet = new Set();
    const addHeading = raw => {
        const line = (raw || '').trim().split('\n')[0].trim();
        if (line && line.length <= 120 && !/^facebook$/i.test(line)) {
            headingSet.add(line);
        }
    };
    for (const el of document.querySelectorAll('h1, h2, [role="heading"]')) {
        if (visible(el) && !el.closest(excluded)) {
            addHeading(el.innerText);
        }
    }
    for (const el of document.querySelectorAll('[dir="auto"]')) {
        if (!visible(el) || el.closest(excluded)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.top < 40 || rect.top > 480) continue;
        if ((parseFloat(getComputedStyle(el).fontSize) || 0) >= 20) {
            addHeading(el.innerText);
        }
    }
    const titleHeading = (document.title || '')
        .replace(/^\(\d+\)\s*/, '')
        .replace(/\s*[|–-]\s*Facebook\s*$/i, '')
        .trim();
    addHeading(titleHeading);
    const ogTitle = (document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '')
        .replace(/\s*[|–-]\s*Facebook\s*$/i, '')
        .trim();
    addHeading(ogTitle);
    const headings = Array.from(headingSet);
    // Read both accessible and visible labels. Friendship always takes priority.
    let relationship = '';
    if (labels.some(text => /^(?:bạn bè|friends|hủy kết bạn|unfriend)(?:$|[\s.,:(])/iu.test(text))) {
        relationship = 'friend';
    } else if (labels.some(text => /^(?:nhắn tin|message|thêm bạn bè|add friend|hủy lời mời|cancel request|theo dõi|follow)(?:$|[\s.,:(])/iu.test(text))) {
        relationship = 'non_friend';
    }
    if (!relationship) return false;
    if (requireHeading && headings.length === 0) return false;
    return {relationship, headings};
}
"""


FIND_REQUEST_ACCEPT = r"""
(pane, s) => {
    const buttons = Array.from(pane.querySelectorAll('button,[role="button"]')).filter(el =>
        el.getClientRects().length && getComputedStyle(el).visibility === 'visible' &&
        !el.closest(s.message_list) && !el.closest(s.message_row) && !el.querySelector(s.message_list) &&
        !el.closest(s.thread_header_name) && !el.closest('[contenteditable="true"]') &&
        new RegExp(s.request_accept, 'iu').test((el.getAttribute('aria-label') || el.innerText).trim()));
    return buttons.length === 1 ? buttons[0] : null;
}
"""
