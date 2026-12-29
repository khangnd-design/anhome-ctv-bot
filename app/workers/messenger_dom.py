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
        previewText = previewText.replace(/\s+/g, ' ').trim();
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
(pane, {s, request, tag, key, acceptedRequest = false}) => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const all = (node, selector) => Array.from(node.querySelectorAll(selector)).filter(visible);
    const header = all(pane, s.thread_header_name).find(el => !el.closest(s.message_list));
    const name = header?.innerText.trim().split('\n')[0];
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
    if (!(matches(s.non_friend_indicators) || accept || (request && acceptedRequest)))
        return {reason: 'chưa xác nhận được trạng thái chưa kết bạn'};
    const lists = all(pane, s.message_list).filter(el => !el.querySelector(s.message_list));
    if (lists.length !== 1) return {reason: 'không xác định được vùng tin nhắn'};
    const list = lists[0], bounds = list.getBoundingClientRect();
    const owner = list.closest('[data-thread-id]');
    if (owner && owner.dataset.threadId !== key) return {reason: 'sai mã hội thoại'};
    const rows = all(list, s.message_row).filter(el => !el.parentElement.closest(s.message_row));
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
        if (direction === 'outgoing' || /^(?:you|bạn)(?: đã gửi| sent|:|$)/i.test(label.trim())) break;
        if (direction !== 'incoming') {
            // Without explicit sender metadata only accept an unambiguously left-aligned bubble.
            const rect = bubble.getBoundingClientRect();
            if (direction || rect.left - bounds.left + 40 >= bounds.right - rect.right) break;
        }
        texts.unshift(...blocks.map(el => el.innerText.trim()));
        pictures.unshift(...images);
        ids.unshift(row.dataset.messageId || row.querySelector('[data-message-id]')?.dataset.messageId || '');
    }
    if (!ids.length) return {reason: 'tin cuối do mình gửi hoặc không rõ người gửi'};
    const latest = pictures.slice(-2);
    if (tag) {
        pane.querySelectorAll('[data-bot-incoming-img]').forEach(el => el.removeAttribute('data-bot-incoming-img'));
        latest.forEach(img => img.setAttribute('data-bot-incoming-img','1'));
    }
    return {name, text: texts.join('\n'), ids, images: latest.map(img => img.currentSrc || img.src)};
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
