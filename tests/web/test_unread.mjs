// Непрочитанные по тредам: стор unread.js, число на табе и в «Истории тредов» (Chat),
// отметка прочитанного по тому, что на экране (ChatDialog). Run with:
//   node --test tests/web/test_unread.mjs
//
// jsdom не считает раскладку — у ленты и сообщений подставляем свои прямоугольники (layout()).

import { mockResponse } from './_dom.mjs';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const { render, html, persist } = await import('../../src/transport/web/ui/lib.js');

// «Этот браузер уже видел тред '' до сообщения 1000» — до загрузки модулей: стор читает это один раз.
persist.set('chat:unread:last', { '': 1000 });
const unread = await import('../../src/transport/web/ui/components/common/unread.js');
const { Chat } = await import('../../src/transport/web/ui/components/common/Chat.js');
const { ChatDialog } = await import('../../src/transport/web/ui/components/common/ChatDialog.js');

// Отдельный экземпляр стора с заданным состоянием браузера (модуль с другим адресом — свой экземпляр).
let n = 0;
async function freshStore(last) {
    localStorage.clear();
    if (last) persist.set('chat:unread:last', last);
    return import(`../../src/transport/web/ui/components/common/unread.js?${++n}`);
}

async function flush(k = 2) { for (let i = 0; i < k; i++) await Promise.resolve(); }
const msg = (tid, id, text = 'текст') => ({ type: 'transport', method: 'send_message', thread_id: tid, text, final: true, id });

// Лента высотой 500, сообщения друг под другом по `h` пикселей; положение зависит от scrollTop.
function layout(dialog, h = 400) {
    const sc = dialog._scroll;
    let top = 0;
    Object.defineProperty(sc, 'scrollTop', { get: () => top, set: v => { top = Math.max(0, Math.min(v, sc.scrollHeight - 500)); }, configurable: true });
    Object.defineProperty(sc, 'scrollHeight', { get: () => sc.children.length * h, configurable: true });
    sc.getClientRects = () => [1];
    sc.getBoundingClientRect = () => ({ top: 0, bottom: 500, height: 500 });
    [...sc.children].forEach((el, i) => {
        el.getBoundingClientRect = () => ({ top: i * h - top, bottom: (i + 1) * h - top, height: h });
    });
}

function mountDialog(tid) {
    const c = document.createElement('div'); document.body.appendChild(c);
    let d; render(html`<${ChatDialog} ref=${x => { d = x; }} threadId=${tid} />`, c);
    return d;
}


// ─── стор ──────────────────────────────────────────────────────────────

test('arrived / read / counts', async () => {
    const u = await freshStore();
    u.arrived('a', 1); u.arrived('a', 2); u.arrived('b', 3);
    assert.deepEqual(u.counts(), { a: 2, b: 1 });
    u.read('a', 1);
    assert.deepEqual(u.counts(), { a: 1, b: 1 });
    assert.equal(u.isUnread('a', 2), true);
    u.read('a', 2);
    assert.deepEqual(u.counts(), { b: 1 });
});

test('одно сообщение дважды (replay + история) считается один раз', async () => {
    const u = await freshStore();
    u.arrived('a', 5); u.arrived('a', 5); u.loaded('a', 5);
    assert.deepEqual(u.counts(), { a: 1 });
});

test('readBefore снимает только старше границы; forget — весь тред', async () => {
    const u = await freshStore();
    for (const id of [1, 2, 3]) u.arrived('a', id);
    u.arrived('b', 9);
    u.readBefore('a', 2);
    assert.deepEqual(u.counts(), { a: 2, b: 1 });
    u.forget('b');
    assert.deepEqual(u.counts(), { a: 2 });
});

test('новый браузер: загруженная история — не непрочитанное', async () => {
    const u = await freshStore();
    u.loaded('a', 10); u.loaded('b', 20);
    assert.deepEqual(u.counts(), {});
});

test('знакомый тред: загруженное новее последнего полученного — непрочитанное', async () => {
    const u = await freshStore({ a: 10 });
    u.loaded('a', 9); u.loaded('a', 10); u.loaded('a', 11);
    assert.deepEqual(u.counts(), { a: 1 });
    assert.equal(u.isUnread('a', 11), true);
});

test('незнакомый тред (создан без нас): от последнего полученного вообще', async () => {
    const u = await freshStore({ a: 10, b: 30 });
    u.loaded('c', 25); u.loaded('c', 31);
    assert.deepEqual(u.counts(), { c: 1 });
});

test('другое окно браузера поменяло непрочитанные — подхватываем', async () => {
    const u = await freshStore();
    u.arrived('a', 1); u.arrived('a', 2);
    let calls = 0; u.subscribe(() => calls++);
    // другое окно прочитало 1
    persist.set('chat:unread', { a: [2] });
    window.dispatchEvent(new window.StorageEvent('storage', { key: Object.keys(localStorage).find(k => k.endsWith(':chat:unread')) }));
    assert.deepEqual(u.counts(), { a: 1 });
    assert.ok(calls > 0);
    // наша следующая запись не воскрешает прочитанное там
    u.arrived('b', 3);
    assert.deepEqual(persist.get('chat:unread', {}), { a: [2], b: [3] });
});


// ─── ChatDialog: прочитано, когда на экране ───────────────────────────

test('сообщение на экране — прочитано, ниже экрана — нет', async () => {
    const d = mountDialog('d1'); await flush();
    d._stick = false;
    unread.arrived('d1', 1001); unread.arrived('d1', 1002);
    d.handleEvent(msg('d1', 1001)); d.handleEvent(msg('d1', 1002)); await flush();
    layout(d); d._markRead();
    assert.equal(unread.isUnread('d1', 1001), false);   // 0..400 из 500 — видно
    assert.equal(unread.isUnread('d1', 1002), true);    // 400..800 — видно 100 из 400
    d._scroll.scrollTop = 300; d._onScroll();
    assert.equal(unread.isUnread('d1', 1002), false);
});

test('вкладка браузера скрыта — не прочитано, показал — прочитано', async () => {
    const d = mountDialog('d2'); await flush();
    unread.arrived('d2', 1003); d.handleEvent(msg('d2', 1003)); await flush();
    layout(d);
    Object.defineProperty(document, 'visibilityState', { get: () => 'hidden', configurable: true });
    d._markRead();
    assert.equal(unread.isUnread('d2', 1003), true);
    Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });
    document.dispatchEvent(new window.Event('visibilitychange'));
    assert.equal(unread.isUnread('d2', 1003), false);
});

test('пустое сообщение (нулевая высота) на экране — прочитано', async () => {
    const d = mountDialog('d3'); await flush();
    unread.arrived('d3', 1004); d.handleEvent(msg('d3', 1004, '')); await flush();
    layout(d, 0); d._markRead();
    assert.equal(unread.isUnread('d3', 1004), false);
});

test('непрочитанное старше загруженной истории снимается', async () => {
    unread.arrived('d4', 500);
    globalThis.fetch = async () => mockResponse({ events: [msg('d4', 900), msg('d4', 901)] });
    try {
        mountDialog('d4'); await flush(6);
        assert.equal(unread.isUnread('d4', 500), false);
    } finally { globalThis.fetch = async () => mockResponse({ events: [] }); }
});


// ─── Chat: число на табе и в истории ──────────────────────────────────

function mountChat() {
    const c = document.createElement('div'); document.body.appendChild(c);
    let chat; render(html`<${Chat} ref=${x => { chat = x; }} app=${{ send: () => {} }} connected=${true} />`, c);
    return { chat, c };
}
const badge = (c, tid) => c.querySelector(`[data-tab-id="${tid}"] [title="Непрочитанные — к первому"]`)?.textContent;

test('число на табе — сколько непрочитанных в треде; нет — нет числа', async () => {
    localStorage.clear();
    globalThis.fetch = async () => mockResponse({});
    const { c } = mountChat(); await flush(6);
    assert.equal(badge(c, ''), undefined);
    unread.arrived('', 1101); unread.arrived('', 1102); await flush();
    assert.equal(badge(c, ''), '2');
    unread.read('', 1101); unread.read('', 1102); await flush();
    assert.equal(badge(c, ''), undefined);
});

test('щелчок по числу: открыт тред, прыжок к первому непрочитанному, нижние не прочитаны', async () => {
    localStorage.clear();
    globalThis.fetch = async () => mockResponse({});
    const { chat, c } = mountChat(); await flush(6);
    chat._onAddTab(); await flush();
    const X = chat.state.tabs[1];
    chat._onSelectTab(''); await flush();
    const d = chat._dialogs[X];
    chat.handleMessage(msg(X, 1199)); chat.handleMessage(msg(X, 1200));     // уже прочитанные — сверху
    const ids = [1201, 1202, 1203, 1204];
    for (const id of ids) { unread.arrived(X, id); chat.handleMessage(msg(X, id)); }
    await flush();
    layout(d);
    d._scroll.scrollTop = 99999;        // лента стоит внизу, как после прилипания
    c.querySelector(`[data-tab-id="${X}"] [title="Непрочитанные — к первому"]`).click(); await flush(4);
    assert.equal(chat.state.activeTab, X);
    assert.deepEqual(ids.filter(id => unread.isUnread(X, id)), [1202, 1203, 1204]);
});

test('удалённый тред — его непрочитанные убраны', async () => {
    localStorage.clear();
    globalThis.fetch = async () => mockResponse({ zz: { name: 'Z' } });
    const { chat } = mountChat(); await flush(6);
    unread.arrived('zz', 1301);
    chat.handleMessage({ type: 'transport', method: 'thread_delete', uuid: 'zz' });
    assert.equal(unread.counts().zz, undefined);
});

test('закрытый тред: история загружается при старте, пришедшее без нас — число в «Истории тредов»', async () => {
    localStorage.clear();
    const urls = [];
    globalThis.fetch = async (url) => {
        urls.push(url);
        if (/thread_list/.test(url)) return mockResponse({ cl: { name: 'Закрытый' } });
        if (/thread_id=cl/.test(url)) return mockResponse({ events: [msg('cl', 999), msg('cl', 1401)] });
        return mockResponse({ events: [] });
    };
    try {
        const { chat } = mountChat(); await flush(10);
        assert.ok(urls.some(u => /history\?thread_id=cl/.test(u)));
        assert.equal(unread.isUnread('cl', 1401), true);    // новее последнего полученного (1000)
        assert.equal(unread.isUnread('cl', 999), false);
        chat._onShowHistory(); await flush(4);
        const row = [...document.querySelectorAll('span')].find(s => s.textContent.startsWith('Закрытый'));
        assert.equal(row?.textContent, 'Закрытый1');
    } finally { globalThis.fetch = async () => mockResponse({ events: [] }); }
});
