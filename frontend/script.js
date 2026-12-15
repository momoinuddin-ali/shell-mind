// Shell-Mind web client — threads, attachments, tier switching.
//
// Backend URL resolution (in order):
//   1. ?server=<url> query parameter — explicit override
//   2. same origin — when the backend itself serves this page
//   3. probe http://localhost:8000, then http://127.0.0.1:8000 —
//      when the page is hosted by a separate static server or opened
//      as a local file (each candidate must actually answer /health)
let SERVER_URL = location.protocol.startsWith("http")
  ? location.origin : "http://localhost:8000";
// N9: set when a validated ?server= override is active — checkBackend
// uses this to keep a visible warning in the status bar.
let serverOverrideActive = false;

async function detectServer() {
  const override = new URLSearchParams(location.search).get("server");
  if (override) {
    try {
      const u = new URL(override);
      if (u.protocol !== "http:" && u.protocol !== "https:") {
        throw new Error(`invalid scheme '${u.protocol}'`);
      }
      serverOverrideActive = true;
      console.warn("Shell-Mind: ?server= override active →", u.origin);
      return u.origin;   // normalized — strips path/query/fragment
    } catch (e) {
      console.warn(
        "Shell-Mind: ignoring invalid ?server= override:", override, "—", e.message
      );
      // fall through to auto-detection
    }
  }

  const candidates = [];
  if (location.protocol.startsWith("http")) candidates.push(location.origin);
  for (const c of ["http://localhost:8000", "http://127.0.0.1:8000"]) {
    if (!candidates.includes(c)) candidates.push(c);
  }
  for (const c of candidates) {
    try {
      if ((await fetch(`${c}/health`)).ok) return c;
    } catch { /* try the next candidate */ }
  }
  return candidates[0];   // none answered — show it in the status bar
}

function makeThreadId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `t_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

let currentThread = [];
let allThreads = [];
let currentImagePath = null;
let currentPdfPath = null;
let activeThreadIndex = 0;
let activeThreadId = null;

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Load history; corrupted storage resets instead of bricking the UI.
// H-02: assign stable IDs and bind currentThread to the active entry's array.
try {
  const savedThreads = localStorage.getItem('shellMindThreads');
  if (savedThreads) allThreads = JSON.parse(savedThreads);
  if (!Array.isArray(allThreads)) allThreads = [];
} catch (err) {
  console.warn('Corrupted local thread history — starting fresh:', err);
  allThreads = [];
}
allThreads = allThreads
  .filter(t => t && typeof t === 'object')
  .map(t => {
    if (!t.id) t.id = makeThreadId();
    if (!Array.isArray(t.messages)) t.messages = [];
    return t;
  });

if (allThreads.length > 0) {
  activeThreadIndex = 0;
  activeThreadId = allThreads[0].id;
  currentThread = allThreads[0].messages;
} else {
  activeThreadIndex = 0;
  activeThreadId = null;
  currentThread = [];
}

const messagesEl     = document.getElementById('messages');
const emptyStateEl   = document.getElementById('emptyState');
const promptInput    = document.getElementById('promptInput');
const sendBtn        = document.getElementById('sendBtn');
const statusDot      = document.getElementById('statusDot');
const backendBar     = document.getElementById('backendBar');
const threadListEl   = document.getElementById('threadList');
const newChatBtn     = document.getElementById('newChatBtn');
const clearAllBtn    = document.getElementById('clearAllBtn');
const clockEl        = document.getElementById('clock');

// Mobile drawer
const menuBtn        = document.getElementById('menuBtn');
const sidebarEl      = document.querySelector('.sidebar');

// Attachments
const attachBtn      = document.getElementById('attachBtn');
const visionInput    = document.getElementById('visionInput');
const imageIndicator = document.getElementById('imageIndicator');
const imageName      = document.getElementById('imageName');

// PDF / document upload
const uploadZone     = document.getElementById('uploadZone');
const pdfInput       = document.getElementById('pdfInput');
const pdfIndicator   = document.getElementById('pdfIndicator');
const pdfName        = document.getElementById('pdfName');

// --- M-07: Error Banner (never pushes server errors into chat history) ---
let errorBannerEl = document.getElementById('errorBanner');
let errorBannerTextEl = null;

function ensureErrorBanner() {
  if (errorBannerEl && errorBannerTextEl) return errorBannerEl;
  errorBannerEl = document.createElement('div');
  errorBannerEl.id = 'errorBanner';
  errorBannerEl.setAttribute('role', 'alert');
  Object.assign(errorBannerEl.style, {
    display: 'none',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '12px',
    margin: '8px 16px 0',
    padding: '10px 14px',
    borderRadius: '10px',
    background: 'rgba(184, 74, 74, 0.16)',
    border: '1px solid rgba(184, 74, 74, 0.55)',
    color: '#F5C2C2',
    fontSize: '0.9rem',
    lineHeight: '1.4',
  });

  errorBannerTextEl = document.createElement('span');
  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.textContent = '✕';
  closeBtn.setAttribute('aria-label', 'Dismiss error');
  Object.assign(closeBtn.style, {
    background: 'transparent',
    border: 'none',
    color: 'inherit',
    cursor: 'pointer',
    fontSize: '1rem',
    padding: '0 4px',
    flexShrink: '0',
  });
  closeBtn.addEventListener('click', clearErrorBanner);

  errorBannerEl.appendChild(errorBannerTextEl);
  errorBannerEl.appendChild(closeBtn);

  if (messagesEl && messagesEl.parentNode) {
    messagesEl.parentNode.insertBefore(errorBannerEl, messagesEl);
  } else {
    document.body.prepend(errorBannerEl);
  }
  return errorBannerEl;
}

function showErrorBanner(message) {
  ensureErrorBanner();
  errorBannerTextEl.textContent = `⚠ ${message}`;
  errorBannerEl.style.display = 'flex';
}

function clearErrorBanner() {
  if (errorBannerEl) {
    errorBannerEl.style.display = 'none';
  }
}

function updateClock() {
  const now = new Date();
  let h = now.getHours();
  const m = now.getMinutes().toString().padStart(2, '0');
  const ampm = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  clockEl.textContent = `${h}:${m} ${ampm}`;
}
updateClock();
setInterval(updateClock, 1000 * 30);

async function checkBackend() {
  try {
    const res = await fetch(`${SERVER_URL}/health`, { method: 'GET', headers: authHeaders() });
    if (res.ok) {
      const info = await res.json();
      const narrow = window.innerWidth <= 900;
      const vram = info.free_vram_gb != null
        ? (narrow ? ` · ${info.free_vram_gb}G` : ` · ${info.free_vram_gb} GB free`)
        : '';
      const auth = info.auth_required ? (narrow ? ' · key' : ' · auth on') : '';
      const busy = info.busy ? ' · BUSY' : '';
      const tier = info.tier ?? '?';
      statusDot.style.background = info.busy ? '#C99B3D' : '#3FB950';
      statusDot.style.boxShadow = `0 0 8px ${info.busy ? '#C99B3D' : '#3FB950'}`;
      const overrideTag = serverOverrideActive ? ' · OVERRIDE' : '';
      if (narrow) {
        backendBar.textContent = `${tier}${vram}${auth}${busy}${overrideTag}`;
      } else {
        backendBar.textContent = `Connected · ${tier}${vram}${auth}${busy}${overrideTag}`;
      }
      backendBar.title = serverOverrideActive
        ? `⚠ Override active: ${SERVER_URL} — verify this is your own server`
        : `Server: ${SERVER_URL}`;
    } else {
      throw new Error('not ok');
    }
  } catch (e) {
    statusDot.style.background = '#C99B3D';
    statusDot.style.boxShadow = '0 0 8px #C99B3D';
    backendBar.textContent = 'Backend offline';
    backendBar.title = SERVER_URL;
  }
}
backendBar.textContent = `Backend: searching...`;
const serverReady = detectServer().then(url => {
  if (url !== SERVER_URL) SERVER_URL = url;
  checkBackend();
  setInterval(checkBackend, 15000);  // refresh busy/VRAM status
  return url;
});

// --- H-03: Per-origin authenticated fetch --------------------------------
const API_KEY_PREFIX = 'shellMindApiKey:';

function apiKeyStorageKey(origin = SERVER_URL) {
  return `${API_KEY_PREFIX}${origin}`;
}

function getStoredApiKey(origin = SERVER_URL) {
  const scoped = localStorage.getItem(apiKeyStorageKey(origin));
  if (scoped) return scoped;
  // Never fall back to the legacy unscoped key when ?server= override is active.
  if (serverOverrideActive) return null;
  return localStorage.getItem('shellMindApiKey');
}

function setStoredApiKey(key, origin = SERVER_URL) {
  localStorage.setItem(apiKeyStorageKey(origin), key);
  if (!serverOverrideActive) {
    localStorage.removeItem('shellMindApiKey');
  }
}

function clearStoredApiKey(origin = SERVER_URL) {
  localStorage.removeItem(apiKeyStorageKey(origin));
  if (!serverOverrideActive) {
    localStorage.removeItem('shellMindApiKey');
  }
}

function clearAllStoredApiKeys() {
  localStorage.removeItem('shellMindApiKey');
  const toDelete = [];
  for (let i = 0; i < localStorage.length; i++) {
    const k = localStorage.key(i);
    if (k && k.startsWith(API_KEY_PREFIX)) toDelete.push(k);
  }
  toDelete.forEach(k => localStorage.removeItem(k));
}

function authHeaders(extra = {}) {
  const key = getStoredApiKey(SERVER_URL);
  return key ? { ...extra, 'X-API-Key': key } : { ...extra };
}

async function serverFetch(path, opts = {}) {
  await serverReady;
  const doFetch = () => fetch(`${SERVER_URL}${path}`, {
    ...opts,
    headers: authHeaders(opts.headers),
  });
  let res = await doFetch();
  if (res.status === 401) {
    clearStoredApiKey(SERVER_URL);  // old/rotated key — force re-prompt
    const originNote = serverOverrideActive
      ? `\nTarget origin (?server= override): ${SERVER_URL}\nOnly enter a key if you trust this server.`
      : '';
    const key = prompt(
      `The server at ${SERVER_URL} requires an API key (or the previous key was rotated).${originNote}\n` +
      'Enter the current key from the server owner:'
    );
    if (key && key.trim()) {
      setStoredApiKey(key.trim(), SERVER_URL);
      res = await doFetch();
      if (res.status === 401) {
        clearStoredApiKey(SERVER_URL);
      }
    }
  }
  return res;
}

const NON_FALLBACK_STATUSES = new Set([400, 401, 403, 413, 422, 429, 503]);

function friendlyError(status, detail, retryAfter) {
  const retryNum = retryAfter ? Number(retryAfter) : NaN;
  const retryHint = Number.isFinite(retryNum) && retryNum > 0
    ? ` Retry in ~${Math.ceil(retryNum)}s.`
    : '';

  if (status === 429) {
    return detail || (
      retryHint
        ? `Rate limit reached — too many requests from this device.${retryHint}`
        : 'Rate limit reached — too many requests from this device. Wait about a minute and try again.'
    );
  }
  if (status === 503) {
    if (detail) {
      return retryHint && !/retry/i.test(detail) ? `${detail}${retryHint}` : detail;
    }
    return retryHint
      ? `Server is busy with another request.${retryHint}`
      : 'Server is busy with another request. Retry in a moment.';
  }
  if (status === 401) {
    return detail || 'API key rejected. If the owner rotated the key, enter the new one when prompted.';
  }
  return detail || `Server returned status ${status}`;
}

async function parseErrorResponse(res) {
  const body = await res.json().catch(() => ({}));
  const retryAfter = res.headers ? res.headers.get('Retry-After') : null;
  return {
    status: res.status,
    code: body.error || null,
    message: friendlyError(res.status, body.detail, retryAfter),
  };
}

// --- Message Rendering & <think> Parsing ---
function renderMessages() {
  messagesEl.innerHTML = '';
  if (currentThread.length === 0) {
    messagesEl.appendChild(emptyStateEl);
    return;
  }

  currentThread.forEach(msg => {
    const div = document.createElement('div');
    div.className = `msg ${msg.role}${msg.error ? ' error' : ''}`;

    if (msg.role === 'bot' && !msg.error) {
      const text = msg.text;
      const thinkMatch = text.match(/<think>([\s\S]*?)<\/think>/);

      if (thinkMatch) {
        const thoughtProcess = thinkMatch[1].trim();
        const finalAnswer = text.replace(thinkMatch[0], '').trim();

        div.innerHTML = `
          <details class="thought-process">
            <summary>🧠 View AI's Thought Process</summary>
            <div class="thought-content">${escapeHtml(thoughtProcess)}</div>
          </details>
          <div class="final-answer">${escapeHtml(finalAnswer)}</div>
        `;
      } else {
        div.textContent = text;
      }
    } else {
      div.textContent = msg.text;
    }

    messagesEl.appendChild(div);
  });
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function showTypingIndicator() {
  const div = document.createElement('div');
  div.className = 'neural-loader';
  div.id = 'typingIndicator';
  div.innerHTML = `
    <div class="nodes">
      <div class="node"></div><div class="link"></div>
      <div class="node"></div><div class="link"></div>
      <div class="node"></div>
    </div>
    Model is generating...
  `;
  messagesEl.appendChild(div);
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

// H-02: preserve thread/message object identity when no trimming is needed,
// and rebind activeThreadIndex + currentThread by stable thread ID.
function persistThreads() {
  const MAX_THREADS = 30;
  const MAX_MSG_CHARS = 8000;

  const normalize = (threads) => {
    let out = Array.isArray(threads) ? threads : [];
    const needsSlice = out.length > MAX_THREADS;
    if (needsSlice) {
      out = out
        .slice()
        .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
        .slice(0, MAX_THREADS);
    }

    let changed = needsSlice;
    const mapped = out.map(t => {
      const msgs = Array.isArray(t.messages) ? t.messages : [];
      const needsTrim = msgs.some(
        m => typeof m.text === 'string' && m.text.length > MAX_MSG_CHARS
      );
      if (!needsTrim && t.id && Array.isArray(t.messages)) {
        return t;   // preserve object & messages array reference
      }
      changed = true;
      return {
        ...t,
        id: t.id || makeThreadId(),
        messages: msgs.map(m => (
          typeof m.text === 'string' && m.text.length > MAX_MSG_CHARS
            ? { ...m, text: m.text.slice(0, MAX_MSG_CHARS) + '\n…[truncated]' }
            : m
        )),
      };
    });
    return changed ? mapped : out;
  };

  const rebindActive = () => {
    if (!activeThreadId) return;
    const idx = allThreads.findIndex(t => t.id === activeThreadId);
    if (idx >= 0) {
      activeThreadIndex = idx;
      currentThread = allThreads[idx].messages;
    }
  };

  try {
    allThreads = normalize(allThreads);
    rebindActive();
    localStorage.setItem('shellMindThreads', JSON.stringify(allThreads));
  } catch (err) {
    try {
      allThreads = normalize(allThreads.slice(0, MAX_THREADS));
      rebindActive();
      localStorage.setItem('shellMindThreads', JSON.stringify(allThreads));
    } catch (_) {
      // give up silently — history is best-effort
    }
  }
}

function removeTypingIndicator() {
  const el = document.getElementById('typingIndicator');
  if (el) el.remove();
}

// SSE streaming for copilot modes — tokens arrive incrementally.
// M-07 / L-12: check res.ok before reading SSE; do NOT fall back on 400/401/429/503.
// L-13: update only the active bot message node via requestAnimationFrame.
async function sendMessageStream(text, payload, thread) {
  const res = await serverFetch('/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });

  if (!res.ok) {
    if (NON_FALLBACK_STATUSES.has(res.status)) {
      const errInfo = await parseErrorResponse(res);
      return { ok: false, fallback: false, errorMessage: errInfo.message };
    }
    return { ok: false, fallback: true };
  }
  if (!res.body) {
    return { ok: false, fallback: true };
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  const botMsg = { role: 'bot', text: '' };
  thread.push(botMsg);
  removeTypingIndicator();

  let botEl = null;
  if (currentThread === thread) {
    if (emptyStateEl.parentNode === messagesEl) emptyStateEl.remove();
    botEl = document.createElement('div');
    botEl.className = 'msg bot';
    messagesEl.appendChild(botEl);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  let rafId = null;
  const scheduleBotUpdate = () => {
    if (!botEl || currentThread !== thread || rafId !== null) return;
    rafId = requestAnimationFrame(() => {
      rafId = null;
      botEl.textContent = botMsg.text;
      messagesEl.scrollTop = messagesEl.scrollHeight;
    });
  };
  const flushBotUpdate = () => {
    if (rafId !== null) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
    if (botEl && currentThread === thread) {
      botEl.textContent = botMsg.text;
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  };

  let streamError = null;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split('\n\n');
      buffer = blocks.pop();
      for (const block of blocks) {
        const line = block.trim();
        if (!line.startsWith('data: ')) continue;
        let parsed;
        try { parsed = JSON.parse(line.slice(6)); } catch { continue; }
        if (parsed.token) {
          botMsg.text += parsed.token;
          scheduleBotUpdate();
        } else if (parsed.error) {
          streamError = parsed.error;
          flushBotUpdate();
        } else if (parsed.done && parsed.answer) {
          botMsg.text = parsed.answer;
        }
      }
    }

    flushBotUpdate();

    if (streamError) {
      if (!botMsg.text.trim()) {
        const i = thread.indexOf(botMsg);
        if (i >= 0) thread.splice(i, 1);
        if (botEl && botEl.parentNode) botEl.remove();
      }
      return { ok: false, fallback: false, errorMessage: streamError };
    }

    if (!botMsg.text.trim()) throw new Error('empty stream');

    statusDot.style.background = '#3FB950';
    statusDot.style.boxShadow = '0 0 8px #3FB950';
    currentImagePath = null;
    currentPdfPath = null;
    imageIndicator.style.display = 'none';
    pdfIndicator.style.display = 'none';
    visionInput.value = '';
    pdfInput.value = '';
    return { ok: true, fallback: false };
  } catch (err) {
    flushBotUpdate();
    if (!botMsg.text.trim()) {
      const i = thread.indexOf(botMsg);
      if (i >= 0) thread.splice(i, 1);
      if (botEl && botEl.parentNode) botEl.remove();
    }
    throw err;
  }
}

async function sendMessage(text) {
  if (!text || !text.trim()) return;
  if (sendBtn.disabled) return;

  clearErrorBanner();

  const selectedMode = document.getElementById('modeSelect').value;
  if (currentImagePath && selectedMode !== 'agent') {
    showErrorBanner(
      'Image attachments only work in Agent mode. Switch the mode dropdown to "Agent" and retry, or remove the image to continue text-only.'
    );
    return;
  }

  // H-02: look up active thread by stable ID instead of array identity.
  let entry = activeThreadId
    ? allThreads.find(t => t.id === activeThreadId)
    : allThreads[activeThreadIndex];

  if (!entry) {
    entry = {
      id: makeThreadId(),
      title: "New Chat",
      messages: currentThread,
      updatedAt: Date.now(),
    };
    allThreads.unshift(entry);
    activeThreadIndex = 0;
    activeThreadId = entry.id;
  } else {
    activeThreadId = entry.id;
    activeThreadIndex = allThreads.indexOf(entry);
    currentThread = entry.messages;
  }

  const thread = entry.messages;
  thread.push({ role: 'user', text: text });

  if (thread.length === 1) {
    const title = text.slice(0, 22) + (text.length > 22 ? "..." : "");
    entry.title = title;
    renderThreadList();
  }
  entry.updatedAt = Date.now();   // R9: keep the LRU sort key live

  renderMessages();
  promptInput.value = '';
  sendBtn.disabled = true;
  showTypingIndicator();

  try {
    const payload = { prompt: text, mode: selectedMode };
    if (currentImagePath) payload.image_path = currentImagePath;
    if (currentPdfPath) payload.document_path = currentPdfPath;

    let handled = false;
    let streamPartial = false;

    if (selectedMode !== 'agent') {
      try {
        const streamRes = await sendMessageStream(text, payload, thread);
        if (streamRes.ok) {
          handled = true;
        } else if (!streamRes.fallback) {
          // M-07 / L-12: surface 400/401/429/503 or stream error directly — no /chat fallback.
          removeTypingIndicator();
          showErrorBanner(streamRes.errorMessage);
          statusDot.style.background = '#B84A4A';
          statusDot.style.boxShadow = '0 0 8px #B84A4A';
          handled = true;
        }
      } catch (streamErr) {
        // RA-10: if tokens already arrived, keep partial answer — do not
        // start a second full generation (duplicate text + GEN_LOCK pressure).
        const last = thread[thread.length - 1];
        streamPartial = !!(last && last.role === 'bot' && last.text && last.text.trim());
        console.warn('stream failed, falling back to /chat:', streamErr,
                     streamPartial ? '(partial kept — no /chat retry)' : '');
        if (streamPartial) {
          showErrorBanner(`Stream interrupted: ${streamErr.message}`);
          statusDot.style.background = '#B84A4A';
          statusDot.style.boxShadow = '0 0 8px #B84A4A';
        }
      }
    }

    if (!handled && !streamPartial) {
      const res = await serverFetch('/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });

      removeTypingIndicator();
      if (!res.ok) {
        // M-07: show 503/400/401/429/500 in error banner — do NOT push to chat history.
        const errInfo = await parseErrorResponse(res);
        showErrorBanner(errInfo.message);
        statusDot.style.background = '#B84A4A';
        statusDot.style.boxShadow = '0 0 8px #B84A4A';
      } else {
        const data = await res.json();
        thread.push({ role: 'bot', text: data.answer });

        statusDot.style.background = '#3FB950';
        statusDot.style.boxShadow = '0 0 8px #3FB950';

        currentImagePath = null;
        currentPdfPath = null;
        imageIndicator.style.display = 'none';
        pdfIndicator.style.display = 'none';
        visionInput.value = "";
        pdfInput.value = "";
      }
    }
  } catch (err) {
    removeTypingIndicator();
    showErrorBanner(err.message || `Could not reach backend at ${SERVER_URL}`);
    statusDot.style.background = '#B84A4A';
    statusDot.style.boxShadow = '0 0 8px #B84A4A';
  }

  entry.messages = thread;
  persistThreads();

  renderMessages();
  sendBtn.disabled = false;
  promptInput.focus();
  checkBackend();
}

sendBtn.addEventListener('click', () => sendMessage(promptInput.value));
promptInput.addEventListener('keydown', (e) => {
  // L5: do not send while IME composition is active (CJK input)
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === 'Enter') sendMessage(promptInput.value);
});

document.querySelectorAll('.chip').forEach(chip => {
  chip.addEventListener('click', () => {
    sendMessage(chip.getAttribute('data-text'));
  });
});

// I-01: consolidated new-chat click listener (creates/reuses thread + closes mobile drawer)
newChatBtn.addEventListener('click', () => {
  clearErrorBanner();
  if (window.innerWidth <= 900) closeSidebar();

  // L6: reuse an already-empty active thread instead of spawning empties
  if (Array.isArray(currentThread) && currentThread.length === 0) {
    const active = allThreads[activeThreadIndex];
    if (active && Array.isArray(active.messages) && active.messages.length === 0) {
      renderMessages();
      return;
    }
  }
  const newMsgs = [];
  const newEntry = {
    id: makeThreadId(),
    title: "New Chat",
    messages: newMsgs,
    updatedAt: Date.now(),
  };
  currentThread = newMsgs;
  allThreads.unshift(newEntry);
  activeThreadIndex = 0;
  activeThreadId = newEntry.id;
  persistThreads();
  renderThreadList();
  renderMessages();
});

clearAllBtn.addEventListener('click', () => {
  if (confirm("Delete all local chat history and forget the stored API key on this device?")) {
    allThreads = [];
    currentThread = [];
    activeThreadIndex = 0;
    activeThreadId = null;
    localStorage.removeItem('shellMindThreads');
    clearAllStoredApiKeys();
    clearErrorBanner();
    renderThreadList();
    renderMessages();
  }
});

const backdropEl = document.getElementById('sidebarBackdrop');

function closeSidebar() {
  sidebarEl.classList.remove('open');
  if (backdropEl) backdropEl.classList.remove('visible');
}
function openSidebar() {
  sidebarEl.classList.add('open');
  if (backdropEl) backdropEl.classList.add('visible');
}
function toggleSidebar() {
  if (sidebarEl.classList.contains('open')) closeSidebar();
  else openSidebar();
}

menuBtn.addEventListener('click', (e) => {
  e.stopPropagation();
  toggleSidebar();
});
if (backdropEl) backdropEl.addEventListener('click', closeSidebar);
document.querySelector('.main')?.addEventListener('click', () => {
  if (window.innerWidth <= 900) closeSidebar();
});
threadListEl.addEventListener('click', () => {
  if (window.innerWidth <= 900) closeSidebar();
});

function renderThreadList() {
  threadListEl.innerHTML = '';
  allThreads.forEach((t, index) => {
    const div = document.createElement('div');
    div.className = 'thread-item';
    if (index === activeThreadIndex) div.classList.add('active');

    div.textContent = `💬 ${t.title || "New Chat"}`;
    div.addEventListener('click', () => {
      clearErrorBanner();
      activeThreadIndex = index;
      activeThreadId = t.id;
      currentThread = t.messages;
      renderThreadList();
      renderMessages();
    });
    threadListEl.appendChild(div);
  });
}

attachBtn.addEventListener('click', () => visionInput.click());
visionInput.addEventListener('change', async () => {
  const file = visionInput.files[0];
  if (!file) return;
  const formData = new FormData();
  formData.append('file', file);
  try {
    const res = await serverFetch('/upload_image', { method: 'POST', body: formData });
    if (res.ok) {
      const data = await res.json();
      currentImagePath = data.image_path;
      imageName.textContent = file.name;
      imageIndicator.style.display = 'block';
    } else {
      const errInfo = await parseErrorResponse(res);
      showErrorBanner(`Image upload rejected: ${errInfo.message}`);
    }
  } catch (err) {
    showErrorBanner(`Image upload failed — is the backend running at ${SERVER_URL}?`);
  }
});

uploadZone.addEventListener('click', () => pdfInput.click());
pdfInput.addEventListener('change', async () => {
  const file = pdfInput.files[0];
  if (!file) return;

  const formData = new FormData();
  formData.append('file', file);

  pdfName.textContent = file.name + " (Uploading...)";
  pdfIndicator.style.display = 'block';

  try {
    const res = await serverFetch('/upload', { method: 'POST', body: formData });
    if (res.ok) {
      const data = await res.json();
      currentPdfPath = data.document_path;
      pdfName.textContent = file.name + " (Ready — first 3 pages / 3k chars)";
    } else {
      const errInfo = await parseErrorResponse(res);
      showErrorBanner(`Document upload rejected: ${errInfo.message}`);
      pdfIndicator.style.display = 'none';
    }
  } catch (err) {
    showErrorBanner(`Document upload failed — is the backend running at ${SERVER_URL}?`);
    pdfIndicator.style.display = 'none';
  }
});

const modeSelectEl = document.getElementById('modeSelect');
const applyModeToAttach = () => {
  const isAgent = modeSelectEl.value === 'agent';
  attachBtn.disabled = !isAgent;
  attachBtn.title = isAgent
    ? 'Attach an image (agent vision)'
    : 'Images only work in Agent mode — switch the dropdown';
  attachBtn.style.opacity = isAgent ? '' : '0.4';
};
modeSelectEl.addEventListener('change', applyModeToAttach);
applyModeToAttach();

renderThreadList();
renderMessages();