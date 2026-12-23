const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const truncate = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;
function sinceTxt(t) {
  if (!t) return '';
  const s = Math.max(0, Math.round(Date.now() / 1000 - t));
  return s < 60 ? s + 's' : s < 3600 ? Math.floor(s / 60) + 'm' : s < 86400 ? Math.floor(s / 3600) + 'h' : Math.floor(s / 86400) + 'd';
}
// room names: a session id (or an id prefix, as `room send` accepts) as name@host; the board's own sends are "you"
// a room session from an id, an id prefix, name@host or a name (as `room send` accepts them)
function roomSessOf(room, id) {
  if (!id || /^(repo|host|link):|^all$/.test(id)) return null;
  const ss = room.sessions, at = id.lastIndexOf('@');
  return ss.find(s => s.id === id) || (id.length >= 6 && !/[:@]/.test(id) ? ss.find(s => s.id.startsWith(id)) : null)
    || (at > 0 ? ss.find(s => s.name === id.slice(0, at) && s.host.toLowerCase() === id.slice(at + 1).toLowerCase()) : null)
    || ss.find(s => s.name === id) || null;
}
function roomWho(room, id, m) {
  if (!id) return '?';
  if (id.startsWith('human:')) return 'you';
  const x = roomSessOf(room, id);
  if (x) return `${x.name || x.id.slice(0, 8)}@${x.host}`;
  if (m && m.sender === id && m.sender_name) return `${m.sender_name}@${m.sender_host}`;
  return id;
}
// a session's unread messages: exact from the server's "pending" (newer servers); otherwise the newest messages
// addressed to it, as many as its unread count
function unreadMsgs(room, s) {
  const n = room.unread[s.sessionId] || 0;
  if (!n) return [];
  const byId = Object.fromEntries(room.messages.map(m => [m.id, m]));
  if (room.pending) return (room.pending[s.sessionId] || []).map(i => byId[i]).filter(Boolean);
  const rs = room.sessions.find(x => x.id === s.sessionId) || {};
  const mine = m => m.sender !== s.sessionId && (m.to_spec === 'all' || (m.to_spec.length >= 6 && s.sessionId.startsWith(m.to_spec))
    || m.to_spec === 'repo:' + rs.repo || m.to_spec.toLowerCase() === 'host:' + String(rs.host || '').toLowerCase()
    || (m.link && room.links.some(l => l.name === m.link && l.sessions.includes(s.sessionId))));
  return room.messages.filter(mine).slice(0, n).reverse();
}
// why a session can't read its mail now: it exited, or the room hasn't seen it for days (a client that stopped without
// reporting an exit stays "quiet" forever, and its links keep sending to it). '' when it can. You are never away
const AWAY_DAYS = 3;
const awayWhy = s => s.id.startsWith('human:') ? '' : s.state === 'exited' ? 'recipient exited'
  : s.last_seen < Date.now() / 1000 - AWAY_DAYS * 86400 ? `recipient not seen for ${AWAY_DAYS}+ days` : '';
const msgLine = (room, m) => `#${m.id} ${m.kind} ${roomWho(room, m.sender, m)} → ${m.link ? 'link:' + m.link : roomWho(room, m.to_spec)}: ${m.body}`;

// the room as a chat: conversations (each link, each pair talking directly, each repo:/host:/all broadcast) on the
// left, the chosen one's thread of bubbles on the right (yours on the right side). Messages show in full. The choice and
// scroll position survive the 8 s refresh; a thread scrolled to its end stays at its end as messages arrive.
const standalone = document.body.hasAttribute('data-room-viewer');
const embeddedRoom = window.webkit?.messageHandlers?.switchboardMenubar;
const rstate = { server: '', room: null, status: 'Connecting…', signature: '', request: 0 };
const roomKey = key => rstate.server && rstate.server !== 'default' ? key + ':' + rstate.server : key;
const picker = document.createElement('div');
picker.className = 'room-picker';
document.getElementById('sroom').before(picker);
let primaryRoom;
let preferredRoom = localStorage.getItem('sb-view-server') || '';

function chooseRoom(name) {
  rstate.server = name;
  rstate.request++;
  Object.assign(rstate, { room: null, status: 'Connecting…', signature: '', away: null, showOld: false,
    markedRead: new Set(), conv: localStorage.getItem(roomKey('sb-rconv')) || '',
    hidden: JSON.parse(localStorage.getItem(roomKey('sb-rhidden')) || '{}') });
  renderRoom();
}
function showRoom(data) {
  const signature = JSON.stringify(data, (k, v) => k === 'last_seen' ? undefined : v);
  if (signature === rstate.signature) return;
  rstate.signature = signature;
  rstate.room = data?.ok ? data : null;
  rstate.status = data?.configured === false ? 'No server configured. Run room create NAME or room join URL.'
    : 'Could not reach ' + (rstate.server || 'the Room server') + '. Retrying…';
  renderRoom();
}
function feedRoom(data) {
  primaryRoom = data;
  const names = data?.servers || [];
  const name = names.includes(preferredRoom) ? preferredRoom : data?.active || 'default';
  if (name !== rstate.server) chooseRoom(name);
  const options = names.map(n => '<option value="' + esc(n) + '"' + (n === name ? ' selected' : '') + '>' + esc(n) + '</option>').join('');
  const markup = names.length ? '<label>Server <select aria-label="View Room server">' + options
    + '</select></label><span>CLI &amp; hooks · ' + esc(data.active) + '</span>' : '';
  if (picker.dataset.markup !== markup) {
    picker.dataset.markup = markup;
    picker.innerHTML = markup;
  }
  if (name === (data?.active || 'default')) showRoom(data);
  else refreshRoom();
}
picker.addEventListener('change', e => {
  preferredRoom = e.target.value;
  localStorage.setItem('sb-view-server', preferredRoom);
  feedRoom(primaryRoom);
});
async function refreshRoom() {
  if (!document.body.classList.contains('tab-room') || !primaryRoom?.servers?.length ||
      rstate.server === primaryRoom.active) return;
  const id = ++rstate.request;
  if (embeddedRoom) {
    embeddedRoom.postMessage({ action: 'room', server: rstate.server, id });
    return;
  }
  const data = await fetch('/api/room?server=' + encodeURIComponent(rstate.server)).then(r => r.json()).catch(() => null);
  window.roomResult(id, data);
}
window.roomResult = (id, data) => {
  if (id === rstate.request) showRoom(data?.server === rstate.server ? data : null);
};
if (standalone) {
  const poll = async () => {
    if (!document.hidden) feedRoom(await fetch('/api/room').then(r => r.json()).catch(() => null));
  };
  poll();
  setInterval(poll, 5000);
  document.addEventListener('visibilitychange', poll);
}
// the list hides a conversation quiet for RHIDE_DAYS, or one you hid (×) until a newer message comes; never one with
// unread messages. The messages stay on the server; "show N older" brings them back
const RHIDE_DAYS = 7;
const convHidden = x => !x.unread && (x.key in rstate.hidden && (x.last ? x.last.id : 0) <= rstate.hidden[x.key]
  || !!x.last && Date.now() / 1000 - x.last.ts > RHIDE_DAYS * 86400);
const saveHidden = () => localStorage.setItem(roomKey('sb-rhidden'), JSON.stringify(rstate.hidden));   // away: {conv, top} once you scroll up
const NAME_COLORS = ['#7fd8d0', '#e5b567', '#c9a7ff', '#8fc1ff', '#f29e8e', '#9fd67a', '#e79ad6', '#d8d07f'];
// a fake avatar: a 5x5 mirrored identicon from the name@host (so case-demos-a1 and case-demos-9c differ), in the
// name's colour; you get a plain one
function avatar(who, px = 28) {
  let h = 2166136261; for (const ch of who) h = Math.imul(h ^ ch.charCodeAt(0), 16777619) >>> 0;
  const col = who === 'you' ? '#d8dbe2' : nameColor(who), c = 4, pad = 4, n = 5 * c + 2 * pad;
  let r = '';
  for (let y = 0; y < 5; y++) for (let x = 0; x < 3; x++) {
    if (!((h >>> (y * 3 + x)) & 1)) continue;
    for (const xx of x === 2 ? [2] : [x, 4 - x]) r += `<rect x="${pad + xx * c}" y="${pad + y * c}" width="${c}" height="${c}"/>`;
  }
  return `<svg class="av" width="${px}" height="${px}" viewBox="0 0 ${n} ${n}" fill="${col}"><title>${esc(who)}</title>${r}</svg>`;
}
const nameColor = n => NAME_COLORS[[...n].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7) % NAME_COLORS.length];
const clock = ts => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
const dayOf = ts => { const d = new Date(ts * 1000), t = new Date(); const y = new Date(t - 864e5);
  return d.toDateString() === t.toDateString() ? 'today' : d.toDateString() === y.toDateString() ? 'yesterday' : d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' }); };
function roomConvs(room) {
  // a participant: 'you' for a person (human:*, or a name that is one), else name@host as shown, so a session named by
  // id in one message and by name in another is the same conversation
  const pk = (id, m) => { const x = roomSessOf(room, id); return id.startsWith('human:') || (x && x.id.startsWith('human:')) ? 'you' : roomWho(room, id, m); };
  const pname = k => k;
  const convs = new Map(), add = (key, mk, m) => { if (!convs.has(key)) convs.set(key, { key, msgs: [], ...mk() }); convs.get(key).msgs.push(m); };
  for (const l of room.links) convs.set('link:' + l.name, { key: 'link:' + l.name, kind: 'link', name: '⇄ ' + l.name, sub: l.purpose, link: l, msgs: [] });
  for (const m of room.messages) {
    if (m.link) add('link:' + m.link, () => ({ kind: 'link', name: '⇄ ' + m.link, sub: '' }), m);
    else if (/^(repo|host):|^all$/.test(m.to_spec)) add('to:' + m.to_spec, () => ({ kind: 'bcast', name: '→ ' + m.to_spec, sub: 'to every live session of ' + m.to_spec }), m);
    else {
      const ab = [pk(m.sender, m), pk(m.recipient_id || m.to_spec)].sort((x, y) => (y === 'you') - (x === 'you') || x.localeCompare(y));   // you first
      add('dm:' + ab.join(' '), () => ({ kind: 'dm', name: ab.map(pname).join(' ⇄ '), sub: 'direct messages', right: ab[0], who: ab }), m);
    }
  }
  // unread: still waiting for a recipient that can read it (you, or a session that isn't away). Mail left for an away
  // session waits until it is back (same id; its hooks deliver it): marked with the reason, not counted
  const away = new Map(room.sessions.map(s => [s.id, awayWhy(s)]).filter(([, why]) => why));
  const left = new Map();   // message id -> the recipients that haven't read it
  for (const [k, v] of Object.entries(room.pending || {})) for (const i of v) left.set(i, [...(left.get(i) || []), k]);
  // a message to several sessions counts as unread only while none of them has read it (you always count); its footer
  // says who hasn't. Servers before 0.2.4 don't send the number of recipients
  const got = new Map(room.messages.map(m => [m.id, (m.recipients || 0) - (left.get(m.id) || []).length]));
  const unread = new Set([...left].filter(([i, ks]) => ks.some(k => k.startsWith('human:') || !away.has(k) && !(got.get(i) > 0))).map(([i]) => i));
  const waits = new Map(Object.entries(room.pending || {}).filter(([k]) => away.has(k)).flatMap(([k, v]) => v.map(i => [i, away.get(k)])));
  return [...convs.values()].map(c => {
    c.msgs.sort((a, b) => a.ts - b.ts);
    c.last = c.msgs[c.msgs.length - 1]; c.unread = c.msgs.filter(m => unread.has(m.id)).length;
    c.right = c.right || 'you'; c.pk = pk; c.unreadIds = unread; c.waits = waits; c.left = left; c.got = got;
    return c;
  }).sort((a, b) => (b.last ? b.last.ts : 0) - (a.last ? a.last.ts : 0));
}
// the receipt of a message to several sessions: "read by 2 of 3 · waiting for x@host"
function readBy(room, c, m) {
  const ks = c.left.get(m.id) || [], name = k => k.startsWith('r:') ? 'repo ' + k.slice(2) : roomWho(room, k);
  const why = k => { const x = room.sessions.find(s => s.id === k); return x && awayWhy(x); };
  return `<span${c.unreadIds.has(m.id) ? ' style="color:#c9a7ff"' : ''} title="${esc(ks.map(k => name(k) + (why(k) ? ': ' + why(k) : ': not read yet')).join('\n') || 'everyone has read it')}">`
    + `read by ${c.got.get(m.id)} of ${m.recipients}${ks.length ? ' · waiting for ' + esc(ks.slice(0, 2).map(name).join(', ')) + (ks.length > 2 ? ` +${ks.length - 2}` : '') : ''}</span>`;
}
function threadHtml(room, c) {
  const byId = Object.fromEntries(room.messages.map(m => [m.id, m]));
  const answered = new Set(room.messages.map(m => m.reply_to).filter(Boolean));
  let h = '', prev = null;
  for (const m of c.msgs) {
    const day = dayOf(m.ts), who = roomWho(room, m.sender, m), me = c.pk(m.sender, m) === c.right;
    if (!prev || dayOf(prev.ts) !== day) { h += `<div class="bub-day">${esc(day)}</div>`; prev = null; }
    const first = !prev || prev.sender !== m.sender || m.ts - prev.ts > 600;
    const par = m.reply_to && byId[m.reply_to];
    h += `<div class="bub${me ? ' me' : ''}${first ? ' first' : ''}${c.unreadIds.has(m.id) ? ' unread' : ''}" data-mid="${Number(m.id)}">`
      + (first ? avatar(c.pk(m.sender, m)) : '<span class="avs"></span>') + '<div class="bc">'
      + (first ? `<div class="who" style="color:${me ? 'var(--text)' : nameColor(who)}">${esc(who)}</div>` : '')
      + `<div class="bx">`
      + (m.reply_to ? `<div class="q" data-jumpm="${Number(m.reply_to)}" title="${par ? esc(truncate(par.body, 400)) : 'not among the recent messages'}">↪ #${Number(m.reply_to)}${par ? ' ' + esc(roomWho(room, par.sender, par)) + ': ' + esc(truncate(par.body, 90)) : ''}</div>` : '')
      + esc(m.body) + '</div>'
      + `<div class="ft"><span class="kt ${esc(m.kind)}">${esc(m.kind)}</span>${m.kind === 'ask' && !answered.has(m.id) ? '<span class="kt open" title="no reply yet">awaiting reply</span>' : ''}`
      + `<span title="${esc(new Date(m.ts * 1000).toLocaleString() + ' · ' + sinceTxt(m.ts) + ' ago')}">#${Number(m.id)} · ${clock(m.ts)}</span>`
      + (m.recipients > 1 ? readBy(room, c, m) : c.unreadIds.has(m.id) ? '<span style="color:#c9a7ff">unread</span>'
        : c.waits.has(m.id) ? `<span title="not marked read; it is delivered when the session is resumed or active again (claude --resume keeps the id)">waits: ${esc(c.waits.get(m.id))}</span>` : '') + '</div></div></div>';
    prev = m;
  }
  return h || '<div class="bub-day">no messages yet</div>';
}
function renderRoom() {
  const el = document.getElementById('sroom'), room = rstate.room;
  if (!room) { document.getElementById('roomCount').textContent = ''; el.innerHTML = '<div class="empty">' + esc(rstate.status) + '</div>'; return; }
  const who = id => roomWho(room, id);
  const convs = roomConvs(room);
  const mine = Object.entries(room.pending || {}).filter(([k]) => k.startsWith('human:')).reduce((a, [, v]) => a + v.length, 0);
  document.getElementById('roomCount').textContent = (room.links.length ? ' ' + room.links.length : '') + (mine ? ' ✉' + mine : '');
  const nHidden = convs.filter(convHidden).length, shown = rstate.showOld ? convs : convs.filter(x => !convHidden(x));
  const c = shown.find(x => x.key === rstate.conv) || shown.find(x => x.msgs.length) || shown[0];
  // the thread follows new messages, unless you scrolled up in it (then it stays put); the list keeps its scroll
  const cl0 = el.querySelector('.convs'), listTop = cl0 ? cl0.scrollTop : 0;
  const keep = rstate.away && c && rstate.away.conv === c.key ? rstate.away.top : null;
  let h = `<h3>room · ${room.links.length} links · ${room.messages.length} recent messages</h3>`;
  const more = nHidden ? `<div class="convf" data-showold>${rstate.showOld ? 'hide older and hidden' : `show ${nHidden} older or hidden`}</div>` : '';
  if (!convs.length) h += '<div class="empty">No conversations yet. Send a message with room send or create a link with room link create.</div>';
  if (!c && nHidden) h += `<div class="chat"><div class="convs"><div class="convh">nothing in the last ${RHIDE_DAYS} days</div>${more}</div><div></div></div>`;
  if (c) {
    const hx = x => x.unread ? '' : convHidden(x) ? (x.key in rstate.hidden ? `<span class="hx" data-unhide="${esc(x.key)}" title="unhide">↺</span>` : '')
      : `<span class="hx" data-hide="${esc(x.key)}" title="hide until a new message comes">×</span>`;
    const group = (title, list) => list.length ? `<div class="convh">${title}</div>` + list.map(x => `<div class="conv${x === c ? ' on' : ''}${convHidden(x) ? ' old' : ''}" data-conv="${esc(x.key)}">`
      + `<div class="cn">${x.who ? `<span class="avp">${x.who.filter(w => w !== 'you').map(w => avatar(w, 18)).join('')}</span>` : ''}<span class="nm">${esc(x.name)}</span>${x.unread ? `<span class="ub" title="unread">${x.unread}</span>` : ''}<span class="tm">${x.last ? sinceTxt(x.last.ts) : ''}</span>${hx(x)}</div>`
      + `<div class="lm">${x.last ? esc(roomWho(room, x.last.sender, x.last)) + ': ' + esc(truncate(x.last.body.replace(/\s+/g, ' '), 90)) : '<i>no messages yet</i>'}</div></div>`).join('') : '';
    let head = `<div class="tn">${esc(c.name)}</div><div class="tp">${esc(c.sub || '')}${c.msgs.length ? ` · ${c.msgs.length} message${c.msgs.length === 1 ? '' : 's'}` : ''}</div>`;
    if (c.link) head += `<div class="tp">` + c.link.members.map(m => `${esc(m.member.startsWith('r:') ? 'repo ' + m.member.slice(2) : who(m.member.slice(2)))}${m.watch.length ? ` (watch ${esc(m.watch.join(' '))})` : ''}`).join(' · ')
      + ` · ${c.link.sessions.length} live session(s) in it now</div>`;
    h += `<div class="chat"><div class="convs">${group('links', shown.filter(x => x.kind === 'link'))}${group('direct', shown.filter(x => x.kind === 'dm'))}${group('broadcasts', shown.filter(x => x.kind === 'bcast'))}${more}</div>`
      + `<div class="thread"><div class="th">${head}</div><div class="tb" data-conv="${esc(c.key)}">${threadHtml(room, c)}</div></div></div>`;
  }
  // unread mail per recipient that can read it now; an away session's waits in its thread until it is back
  const unreadSess = Object.keys(room.unread).map(id => room.sessions.find(x => x.id === id)).filter(x => x && !awayWhy(x));
  if (unreadSess.length) h += `<div class="links"><div class="lcard" style="border-left-color:#c9a7ff"><div class="ln">✉ unread</div><div class="lp">messages not yet read, by recipient</div><div class="msgs">`
    + unreadSess.map(x => `<div class="msg"><b>${esc(roomWho(room, x.id))}</b> <span class="w">${esc(x.state)}</span>`
      + unreadMsgs(room, { sessionId: x.id }).map(m => `<br>&nbsp;&nbsp;<span class="w">#${Number(m.id)} ${sinceTxt(m.ts)}</span> <span class="k">${esc(m.kind)}</span> from ${esc(roomWho(room, m.sender, m))} → ${esc(m.link ? 'link:' + m.link : roomWho(room, m.to_spec))}: ${esc(truncate(m.body, 160))}`).join('')
      + '</div>').join('') + '</div></div></div>';
  el.innerHTML = h;
  const tb = el.querySelector('.tb'), cl = el.querySelector('.convs');
  if (cl) cl.scrollTop = listTop;
  if (tb) tb.scrollTop = keep ?? tb.scrollHeight;
  if (c) markRead(room, c);
}
// messages to you (a human:* recipient) in the open conversation count as read once its thread is on screen. They keep
// their "unread" mark until the next refresh, so you still see which were new. Sessions' mail is never touched here:
// they get theirs from the room's hooks

function markRead(room, c) {
  if (standalone || window.webkit?.messageHandlers?.switchboardMenubar || !location.protocol.startsWith('http') || document.hidden || !document.body.classList.contains('tab-room')) return;
  const r = document.querySelector('#sroom .thread').getBoundingClientRect();
  if (r.bottom < 80 || r.top > innerHeight - 80) return;
  const ids = new Set(c.msgs.map(m => m.id));
  for (const [sid, pend] of Object.entries(room.pending || {})) {
    if (!sid.startsWith('human:')) continue;
    const markedRead = rstate.markedRead;
    const mine = pend.filter(id => ids.has(id) && !markedRead.has(sid + ' ' + id));
    if (!mine.length) continue;
    mine.forEach(id => markedRead.add(sid + ' ' + id));
    fetch('/api/room/read', { method: 'POST', body: JSON.stringify({ server: room.server, session: sid, ids: mine }) })
      .then(r => { if (!r.ok) mine.forEach(id => markedRead.delete(sid + ' ' + id)); }, () => mine.forEach(id => markedRead.delete(sid + ' ' + id)));
  }
}
// scrolling the page down to the room counts as opening the thread shown there
let readTimer;
document.getElementById('room').addEventListener('scroll', () => { clearTimeout(readTimer); readTimer = setTimeout(() => {
  if (!rstate.room) return;
  const c = roomConvs(rstate.room).find(x => x.key === document.querySelector('#sroom .tb')?.dataset.conv); if (c) markRead(rstate.room, c);
}, 300); }, { passive: true });
// scroll events don't bubble: listen in the capture phase. (A hidden tab's thread has no height: no event, no change)
document.getElementById('sroom').addEventListener('scroll', ev => {
  const tb = ev.target; if (!tb.classList || !tb.classList.contains('tb')) return;
  rstate.away = tb.scrollHeight - tb.scrollTop - tb.clientHeight > 40 ? { conv: tb.dataset.conv, top: tb.scrollTop } : null;
}, true);
document.getElementById('sroom').addEventListener('click', ev => {
  const hd = ev.target.closest('[data-hide],[data-unhide]');
  if (hd) { const k = hd.dataset.hide || hd.dataset.unhide;
    if (hd.dataset.hide) { const x = roomConvs(rstate.room).find(y => y.key === k); rstate.hidden[k] = x && x.last ? x.last.id : 0; } else delete rstate.hidden[k];
    saveHidden(); renderRoom(); return; }
  if (ev.target.closest('[data-showold]')) { rstate.showOld = !rstate.showOld; renderRoom(); return; }
  const cv = ev.target.closest('[data-conv]');
  if (cv && cv.classList.contains('conv')) { rstate.conv = cv.dataset.conv; rstate.away = null; localStorage.setItem(roomKey('sb-rconv'), rstate.conv); renderRoom(); return; }
  const jm = ev.target.closest('[data-jumpm]');
  if (jm) { const b = document.querySelector(`#sroom .bub[data-mid="${jm.dataset.jumpm}"]`);
    if (b) { b.scrollIntoView({ block: 'center', behavior: 'smooth' }); b.classList.add('hl'); setTimeout(() => b.classList.remove('hl'), 1500); } }
});
