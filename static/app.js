// ── State ──────────────────────────────────────────────────────────────────────
let sessionId = null;
let eventSource = null;
const chatArea = document.getElementById('chat-area');

// ── SSE Connection ────────────────────────────────────────────────────────────

function startBooking(userText) {
  if (!userText.trim()) return;

  // Disable initial card
  disableAllInputCards();

  const url = `/api/booking/stream?user_text=${encodeURIComponent(userText)}`;
  eventSource = new EventSource(url);

  eventSource.onmessage = (e) => {
    const event = JSON.parse(e.data);
    handleEvent(event);
  };

  eventSource.onerror = () => {
    if (eventSource.readyState === EventSource.CLOSED) return;
    appendCard(renderError('Connection lost. Please try again.'));
    eventSource.close();
  };
}

// ── Event Handler ─────────────────────────────────────────────────────────────

function handleEvent(event) {
  switch (event.type) {
    case 'session':
      sessionId = event.session_id;
      break;
    case 'heartbeat':
      // Keep-alive signal, ignore silently
      break;
    case 'loading':
      removeLoadingCards();
      appendCard(renderLoading(event.message || 'Processing...'));
      break;
    case 'asking':
      removeLoadingCards();
      disableAllInputCards();
      appendCard(renderAsking(event));
      break;
    case 'confirm_params':
      removeLoadingCards();
      disableAllInputCards();
      appendCard(renderConfirmParams(event.params));
      break;
    case 'confirm_flight':
      removeLoadingCards();
      disableAllInputCards();
      appendCard(renderConfirmFlight(event.flight));
      break;
    case 'done':
      removeLoadingCards();
      disableAllInputCards();
      appendCard(renderDone(event.result));
      if (eventSource) eventSource.close();
      break;
    case 'error':
      removeLoadingCards();
      appendCard(renderError(event.message));
      if (eventSource) eventSource.close();
      break;
  }
}

// ── Renderers ─────────────────────────────────────────────────────────────────

function renderLoading(message) {
  const el = createElement('div', 'card loading-card');
  el.dataset.cardType = 'loading';
  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Agent</div>
    <div class="loading-content">
      <div class="loading-dots"><span></span><span></span><span></span></div>
      <span class="loading-text">${esc(message)}</span>
    </div>
  `;
  return el;
}

function renderAsking(event) {
  const el = createElement('div', 'card asking-card input-card');

  const isSelectSeat = event.node === 'SelectSeat';
  const errorHtml = event.error
    ? `<div class="asking-error">${esc(event.error)}</div>` : '';
  const hintsHtml = isSelectSeat
    ? `<div class="seat-hints">Seats <strong>A</strong> & <strong>F</strong> = window · <strong>C</strong> & <strong>D</strong> = aisle · Rows <strong>1, 14, 20</strong> = extra legroom</div>` : '';

  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Input Required</div>
    ${errorHtml}
    <p class="asking-prompt">${esc(event.prompt)}</p>
    ${hintsHtml}
    <div class="input-row">
      <input class="input-field" type="text" id="ask-input"
             placeholder="${isSelectSeat ? 'e.g. 14A' : 'Type your answer...'}"
             autocomplete="off" />
      <button class="btn btn-primary" onclick="submitAskingInput(this)">Send</button>
    </div>
  `;

  // Enter key support
  setTimeout(() => {
    const inp = el.querySelector('#ask-input');
    if (inp) {
      inp.focus();
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') submitAskingInput(el.querySelector('.btn-primary'));
      });
    }
  }, 50);

  return el;
}

function renderConfirmParams(params) {
  const el = createElement('div', 'card params-card input-card');

  const budgetHtml = params.budget_max
    ? `<div class="param-item"><div class="param-label">Budget</div><div class="param-value">Up to $${params.budget_max}</div></div>` : '';
  const seatHtml = params.seat_hint
    ? `<div class="param-item"><div class="param-label">Seat Pref</div><div class="param-value">${esc(params.seat_hint)}</div></div>` : '';

  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Confirm Search</div>
    <div class="params-grid">
      <div class="route-display">
        <span class="route-code">${esc(params.origin || '?')}</span>
        <div class="route-arrow">
          <div class="route-line"></div>
          <span class="route-plane">✈</span>
          <div class="route-line"></div>
        </div>
        <span class="route-code">${esc(params.destination || '?')}</span>
      </div>
      <div class="param-item">
        <div class="param-label">Date</div>
        <div class="param-value">${esc(params.date || 'Not set')}</div>
      </div>
      <div class="param-item">
        <div class="param-label">Class</div>
        <div class="param-value">${esc(capitalize(params['class'] || 'economy'))}</div>
      </div>
      ${budgetHtml}
      ${seatHtml}
    </div>
    <div class="btn-row">
      <button class="btn btn-success" onclick="submitResponse(this, 'yes')">✓ Confirm</button>
      <button class="btn btn-ghost" onclick="showModifyInput(this)">✎ Modify</button>
    </div>
  `;
  return el;
}

function renderConfirmFlight(flight) {
  const el = createElement('div', 'card flight-card input-card');
  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Flight Found</div>
    <div class="flight-details">
      <div class="flight-top">
        <span class="flight-number-badge">${esc(flight.number)}</span>
        <span class="flight-price"><span class="currency">$</span>${flight.price}</span>
      </div>
      <div class="flight-route-row">
        <div class="flight-endpoint">
          <div class="flight-iata">${esc(flight.origin)}</div>
        </div>
        <div class="flight-route-mid">
          <div class="flight-route-line"></div>
          <span class="flight-plane-icon">✈</span>
        </div>
        <div class="flight-endpoint">
          <div class="flight-iata">${esc(flight.destination)}</div>
        </div>
      </div>
      <div class="flight-date-row">📅 ${esc(flight.date)}</div>
    </div>
    <div class="btn-row">
      <button class="btn btn-success" onclick="submitResponse(this, 'buy')">🛒 Book This</button>
      <button class="btn btn-ghost" onclick="submitResponse(this, 'search')">🔍 Keep Searching</button>
    </div>
  `;
  return el;
}

function renderDone(result) {
  const isError = result && (result.toLowerCase().includes('no flight') || result.toLowerCase().includes('could not'));
  const el = createElement('div', 'card done-card');
  el.innerHTML = `
    <div class="done-content">
      <div class="done-icon">${isError ? '❌' : '✅'}</div>
      <div class="done-title">${isError ? 'No Result' : 'Booking Complete!'}</div>
      <div class="done-message">${esc(result)}</div>
    </div>
    <div class="btn-row">
      <button class="btn btn-primary" onclick="resetApp()">Book Another Flight</button>
    </div>
  `;
  return el;
}

function renderError(message) {
  const el = createElement('div', 'card error-card');
  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Error</div>
    <p class="error-message">${esc(message)}</p>
    <div class="btn-row">
      <button class="btn btn-primary" onclick="resetApp()">Try Again</button>
    </div>
  `;
  return el;
}

function renderInitialInput() {
  const el = createElement('div', 'card initial-card input-card');
  el.innerHTML = `
    <div class="card-label"><span class="dot"></span> Flight Booking Agent</div>
    <p class="initial-hint">Tell me where you'd like to fly — include origin, destination, date, and class if you know them.</p>
    <div class="initial-examples" id="examples">
      <span class="example-chip" onclick="fillExample(this)">SFO to ANC Jan 10 economy</span>
      <span class="example-chip" onclick="fillExample(this)">BLR to GIG May 17 business</span>
      <span class="example-chip" onclick="fillExample(this)">New York to LA next Friday first class</span>
    </div>
    <div class="input-row">
      <input class="input-field" type="text" id="initial-input"
             placeholder="e.g. BLR to JFK next Friday business class"
             autocomplete="off" />
      <button class="btn btn-primary" id="start-btn" onclick="handleStart()">Go</button>
    </div>
  `;

  setTimeout(() => {
    const inp = el.querySelector('#initial-input');
    if (inp) {
      inp.focus();
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') handleStart();
      });
    }
  }, 100);

  return el;
}

// ── Actions ───────────────────────────────────────────────────────────────────

function handleStart() {
  const input = document.getElementById('initial-input');
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;
  startBooking(text);
}

async function submitAskingInput(btn) {
  const card = btn.closest('.card');
  const input = card.querySelector('.input-field');
  const answer = input.value.trim();
  if (!answer) return;
  disableCard(card);
  await sendResponse(answer);
}

async function submitResponse(btn, answer) {
  const card = btn.closest('.card');
  disableCard(card);
  await sendResponse(answer);
}

function showModifyInput(btn) {
  const card = btn.closest('.card');
  const btnRow = card.querySelector('.btn-row');
  btnRow.innerHTML = `
    <div class="input-row" style="width:100%">
      <input class="input-field" type="text" id="modify-input"
             placeholder="Describe your changes..." autocomplete="off" />
      <button class="btn btn-primary" onclick="submitModify(this)">Send</button>
    </div>
  `;
  const inp = card.querySelector('#modify-input');
  if (inp) {
    inp.focus();
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') submitModify(card.querySelector('.btn-primary'));
    });
  }
}

async function submitModify(btn) {
  const card = btn.closest('.card');
  const input = card.querySelector('#modify-input');
  const answer = input.value.trim();
  if (!answer) return;
  disableCard(card);
  await sendResponse(answer);
}

async function sendResponse(answer) {
  if (!sessionId) return;
  try {
    await fetch(`/api/booking/${sessionId}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ answer }),
    });
  } catch (e) {
    appendCard(renderError('Failed to send response: ' + e.message));
  }
}

function fillExample(chip) {
  const input = document.getElementById('initial-input');
  if (input) input.value = chip.textContent;
}

function resetApp() {
  if (eventSource) { eventSource.close(); eventSource = null; }
  sessionId = null;
  chatArea.innerHTML = '';
  appendCard(renderInitialInput());
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function createElement(tag, className) {
  const el = document.createElement(tag);
  el.className = className;
  return el;
}

function appendCard(el) {
  chatArea.appendChild(el);
  el.scrollIntoView({ behavior: 'smooth', block: 'end' });
}

function removeLoadingCards() {
  chatArea.querySelectorAll('.loading-card').forEach(c => c.remove());
}

function disableAllInputCards() {
  chatArea.querySelectorAll('.input-card:not(.disabled)').forEach(c => disableCard(c));
}

function disableCard(card) {
  card.classList.add('disabled');
  card.querySelectorAll('input, button').forEach(el => el.disabled = true);
}

function esc(str) {
  if (str == null) return '';
  const d = document.createElement('div');
  d.textContent = String(str);
  return d.innerHTML;
}

function capitalize(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : '';
}

// ── Init ──────────────────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
  appendCard(renderInitialInput());
});
