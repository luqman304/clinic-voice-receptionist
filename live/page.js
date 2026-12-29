const $ = (id) => document.getElementById(id);
const el = (tag, text, className) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (className) e.className = className; return e; };
const fill = (id, nodes, empty) => $(id).replaceChildren(...(nodes.length ? nodes : [el($(id).tagName === 'OL' ? 'li' : 'p', empty, 'empty')]));
const STEPS = {
  check_availability: 'Checked the calendars', book_appointment: 'Booked', find_appointment: 'Looked for the appointment', reschedule_appointment: 'Moved the appointment',
  cancel_appointment: 'Cancelled the appointment', take_message: 'Took a message', transfer_started: 'Rang the dentist on duty', transfer_bridged: 'Put the caller through', 'call analysed': 'Wrote the call record',
};
let state = { visit: '', live: false }, busy = false;

/** One line on what a step gave back, in words. */
function outcome(result) {
  if (typeof result !== 'object') return result;
  if (result.slots) return 'Free: ' + result.slots.map((s) => s.say).join(', ');
  if (result.appointments) return 'Found: ' + result.appointments.map((a) => a.service + ', ' + a.when).join('; ');
  if (result.when) return `${result.service}, ${result.when}, ${result.name}`;
  return { calendar_unavailable: 'The calendar did not answer, so no time was offered', not_found: 'Nothing under that name and number', saved: 'Saved, and the team was texted', slot_taken: 'That time was taken' }[result.status] || (result.outcome ? 'Outcome: ' + result.outcome : result.status) || '';
}

const row = (time) => { const [h, m] = time.split(':').map(Number); return (h - 9) * 2 + (m >= 30 ? 1 : 0) + 1; };
function drawCalendar(s) {
  const cells = [el('div')];
  const name = (d) => new Date(d + 'T12:00').toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
  for (const d of s.days) cells.push(el('div', name(d.date), 'day'));
  const hours = el('div', undefined, 'hours');
  for (let h = 9; h < 19; h++) { const t = el('span', h + ':00'); t.style.gridRow = `${(h - 9) * 2 + 1}`; hours.append(t); }
  cells.push(hours);
  for (const d of s.days) {
    const box = el('div', undefined, 'slots');
    const put = (from, to, dentist, className, text) => { const e = el('div', text, 'slot ' + className); e.style.gridRow = `${row(from)} / ${row(to)}`; e.style.gridColumn = `${dentist + 1}`; box.append(e); return e; };
    const today = s.events.filter((e) => e.date === d.date);
    for (const [a, b] of d.open) for (const dentist of [0, 1]) put(a, b, dentist, 'free', '');
    for (const e of today) put(e.from, e.to, e.dentist, e.mine ? 'mine' : 'busy', e.mine ? e.from : '').title = e.mine ? e.title : `Taken ${e.from} to ${e.to}`;
    box.setAttribute('role', 'img');
    const mine = today.filter((e) => e.mine);
    box.setAttribute('aria-label', `${name(d.date)}: ${today.length} visits${mine.length ? ', yours at ' + mine.map((e) => e.from).join(' and ') : ''}`);
    cells.push(box);
  }
  $('calendar').replaceChildren(...cells);
  $('later').textContent = s.later.length ? 'Also yours: ' + s.later.map((e) => `${name(e.date)} at ${e.from}`).join(', ') + '.' : '';
}

function draw(s) {
  state = s;
  $('state').textContent = s.live ? 'On a call' : s.lines.length ? 'Call ended' : 'Not on a call';
  $('hang').hidden = $('form').hidden = !s.live;
  $('ring').hidden = s.live;
  $('ring').textContent = s.lines.length ? 'Ring again' : 'Ring the clinic';
  $('lines').replaceChildren(...s.lines.map(([who, text]) => el('p', text, who)));
  $('lines').scrollTop = $('lines').scrollHeight;
  $('choices').replaceChildren(...s.choices.map((c) => { const b = el('button', c); b.type = 'button'; b.addEventListener('click', () => say(c)); return b; }));
  drawCalendar(s);
  fill('texts', s.texts.map((t) => { const d = el('div', undefined, 'message'); d.append(el('span', t.to === 'caller' ? 'To you' : 'To the clinic team', 'tag'), t.body); return d; }), 'No text sent yet.');
  fill('steps', s.steps.filter((x) => STEPS[x.step]).map((x) => { const li = el('li', undefined, 'message'); li.append(el('b', STEPS[x.step]), el('span', outcome(x.result), 'tag')); if (x.error) li.append(el('span', x.error, 'tag error')); return li; }), 'Nothing yet.');
  const rows = s.calls.map((c) => { const tr = el('tr'); tr.append(el('td', c[2] || '-'), el('td', { fr: 'French', en: 'English' }[c[3]] || c[3]), el('td', c[5]), el('td', c[6])); return tr; });
  if (!rows.length) { const td = el('td', 'A row is added when a call ends.', 'empty'); td.colSpan = 4; const tr = el('tr'); tr.append(td); rows.push(tr); }
  $('calls').replaceChildren(...rows);
  $('break').textContent = s.calendar_down ? 'Reconnect the calendar' : 'Disconnect the calendar';
}

async function ask(path, body) {
  const r = await fetch('/api/visits' + path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: body && JSON.stringify(body) });
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || 'That could not be sent.');
  return data;
}
async function act(path, body) {
  if (busy) return;
  busy = true;
  const buttons = document.querySelectorAll('button');
  buttons.forEach((b) => { b.disabled = true; });
  $('status').textContent = '';
  try { draw(await ask((state.visit ? '/' + state.visit : '') + path, body)); } catch (e) { $('status').textContent = e.message; }
  busy = false;
  document.querySelectorAll('button').forEach((b) => { b.disabled = false; });
  if (state.live) $('text').focus({ preventScroll: true });
}
const say = (text) => { $('lines').append(el('p', text, 'caller')); $('lines').scrollTop = $('lines').scrollHeight; $('choices').replaceChildren(); return act('/say', { text }); };

$('ring').addEventListener('click', () => act('/ring'));
$('hang').addEventListener('click', () => act('/hangup'));
$('break').addEventListener('click', () => act('/calendar', { down: !state.calendar_down }));
$('form').addEventListener('submit', (event) => { event.preventDefault(); const text = $('text').value.trim(); if (!text || busy) return; $('text').value = ''; say(text); });
act('');
