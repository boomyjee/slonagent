import { persist } from '../../lib.js';

// Непрочитанные сообщения агента по тредам. Хранятся в браузере; окна одного браузера (PWA и вкладка) — общие.
//   arrived(tid, id)    — пришло сообщение (вживую)
//   loaded(tid, id)     — сообщение загружено из истории: непрочитанное, если пришло, пока дашборд был закрыт
//   read(tid, id)       — прочитано (когда оно реально на экране — решает ChatDialog)
//   readBefore(tid, id) — всё старше id прочитано (их уже нет в ленте — увидеть нельзя)
//   forget(tid)         — тред удалён
//   counts()            — { tid: число непрочитанных }
//   isUnread(tid, id), subscribe(fn) — для интерфейса

const KEY = 'chat:unread', LAST = 'chat:unread:last';
let data = persist.get(KEY, {});              // { tid: [id непрочитанных] }
const lastAtLoad = persist.get(LAST, {});     // { tid: id последнего сообщения, полученного этим браузером } — до загрузки страницы
// Тред, о котором браузер ещё ничего не знает (создан, пока дашборд был закрыт), — от последнего полученного вообще.
// Записей нет совсем — новый браузер: вся история «старая».
const known = Object.values(lastAtLoad), newestAtLoad = known.length ? Math.max(...known) : Infinity;
const handled = new Set();                    // id, уже учтённые на этой странице (история и replay повторяют друг друга)
const subs = new Set();

function changed() {
    persist.set(KEY, data);
    for (const fn of subs) fn();
}

function add(tid, id) {
    if (data[tid]?.includes(id)) return;
    (data[tid] ??= []).push(id);
    changed();
}

// Помнит для следующей загрузки, до какого сообщения треда этот браузер всё получил.
function remember(tid, id) {
    const last = persist.get(LAST, {});
    if (last[tid] == null || id > last[tid]) { last[tid] = id; persist.set(LAST, last); }
}

export function arrived(tid, id) {
    if (id == null || handled.has(id)) return;
    handled.add(id); remember(tid, id);
    add(tid, id);
}

export function loaded(tid, id) {
    if (id == null || handled.has(id)) return;
    handled.add(id); remember(tid, id);
    if (id > (lastAtLoad[tid] ?? newestAtLoad)) add(tid, id);
}

export function read(tid, id) {
    const i = data[tid]?.indexOf(id) ?? -1;
    if (i < 0) return;
    data[tid].splice(i, 1);
    if (!data[tid].length) delete data[tid];
    changed();
}

export function readBefore(tid, id) {
    const rest = data[tid]?.filter(x => x >= id);
    if (!rest || rest.length === data[tid].length) return;
    if (rest.length) data[tid] = rest; else delete data[tid];
    changed();
}

export function forget(tid) {
    const last = persist.get(LAST, {});
    if (tid in last) { delete last[tid]; persist.set(LAST, last); }
    if (!(tid in data)) return;
    delete data[tid];
    changed();
}

export const counts = () => Object.fromEntries(Object.entries(data).map(([tid, ids]) => [tid, ids.length]));
export const isUnread = (tid, id) => !!data[tid]?.includes(id);
export function subscribe(fn) { subs.add(fn); return () => subs.delete(fn); }

// Другое окно этого браузера поменяло непрочитанные — берём его версию, иначе наша следующая запись воскресит прочитанное там.
window.addEventListener('storage', e => {
    if (!e.key?.endsWith(':' + KEY)) return;
    data = persist.get(KEY, {});
    for (const fn of subs) fn();
});
