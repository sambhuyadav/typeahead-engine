/* app.js — vanilla JS typeahead client.
 *
 * Responsibilities (Milestone 2):
 *  - debounce keystrokes so we don't fire /suggest on every character
 *  - render a live dropdown sorted by popularity
 *  - keyboard navigation (Arrow keys / Enter / Escape)
 *  - loading + error states
 *  - submit (Enter or click) -> POST /search, show the dummy response
 *  - load the trending section
 *
 * DESIGN NOTES are inline so each choice is defensible in the viva.
 */

const box       = document.getElementById("box");
const dropdown  = document.getElementById("dropdown");
const spinner   = document.getElementById("spinner");
const errorBox  = document.getElementById("error");
const resultBox = document.getElementById("result");
const trendingEl= document.getElementById("trending");
const combobox  = document.querySelector(".search");

const DEBOUNCE_MS = 150;   // typing pause before we hit the API (see below)

let suggestions = [];      // current suggestion objects from /suggest
let activeIndex = -1;      // which dropdown row is keyboard-highlighted (-1 = none)
let debounceTimer = null;  // pending debounced call
let inflight = null;       // AbortController for the in-flight /suggest request

/* --- small helpers ------------------------------------------------------ */

function show(el) { el.classList.remove("hidden"); }
function hide(el) { el.classList.add("hidden"); }

function setError(msg) {
  if (!msg) { hide(errorBox); return; }
  errorBox.textContent = msg;
  show(errorBox);
}

// Escape user text before putting it in innerHTML (prevents the prefix from
// injecting markup). We DO build a little <b> highlight ourselves below.
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

// Popularity → bar width %, as a share of the most popular item in the list
// (linear, so relative demand reads clearly: #1 fills the row, a query with a
// quarter of its count fills a quarter). A small floor keeps rare items visible.
function weightPct(count, maxCount) {
  const pct = (count / maxCount) * 100;
  return Math.max(5, Math.min(100, pct)).toFixed(1);
}

/* --- DEBOUNCE -----------------------------------------------------------
 * WHY: typeahead fires per keystroke. Without debouncing, typing "laptop"
 * sends 6 requests, most of which are instantly stale. We wait DEBOUNCE_MS of
 * silence, then send ONE request. TRADE-OFF: a tiny added latency (150ms) in
 * exchange for far fewer requests + far less server load + no flicker from
 * out-of-order responses. 150ms is below the ~200ms a user perceives as lag. */
function onInput() {
  clearTimeout(debounceTimer);
  const q = box.value;
  hide(resultBox);
  debounceTimer = setTimeout(() => fetchSuggestions(q), DEBOUNCE_MS);
}

/* --- fetch suggestions -------------------------------------------------- */
async function fetchSuggestions(q) {
  if (!q.trim()) { closeDropdown(); return; }

  // Cancel any older request still in flight so a slow earlier response can't
  // overwrite a newer one (race / out-of-order protection).
  if (inflight) inflight.abort();
  inflight = new AbortController();

  show(spinner);
  setError(null);
  try {
    const res = await fetch(`/suggest?q=${encodeURIComponent(q)}`, { signal: inflight.signal });
    if (!res.ok) throw new Error(`server ${res.status}`);
    const data = await res.json();
    suggestions = data.suggestions || [];
    renderDropdown(q);
  } catch (err) {
    if (err.name === "AbortError") return;      // superseded — ignore quietly
    setError("Could not reach the suggestion service. Is the server running?");
    closeDropdown();
  } finally {
    hide(spinner);
  }
}

/* --- render dropdown ---------------------------------------------------- */
function renderDropdown(q) {
  activeIndex = -1;
  dropdown.innerHTML = "";

  if (suggestions.length === 0) {
    dropdown.innerHTML = `<li class="no-results" role="option">No matches for “${escapeHtml(q)}”</li>`;
    openDropdown();
    return;
  }

  const qLen = q.trim().length;
  const maxCount = Math.max(...suggestions.map((s) => s.count), 1);
  suggestions.forEach((s, i) => {
    const li = document.createElement("li");
    li.className = "opt";
    li.setAttribute("role", "option");
    li.dataset.index = i;
    // Bold the matched prefix portion for scannability.
    const safe = escapeHtml(s.query);
    const highlighted = `<b>${safe.slice(0, qLen)}</b>${safe.slice(qLen)}`;
    // A weight bar behind the row, width ∝ popularity (linear share of the most
    // popular item in this list; a small floor keeps rare items visible).
    const w = weightPct(s.count, maxCount);
    li.innerHTML = `<span class="weight" style="width:${w}%"></span>
                    <span class="q">${highlighted}</span>
                    <span class="c">${s.count.toLocaleString()}</span>`;
    // mousedown (not click) so it fires before the input's blur closes the list.
    li.addEventListener("mousedown", (e) => { e.preventDefault(); submit(s.query); });
    dropdown.appendChild(li);
  });
  openDropdown();
}

function openDropdown() {
  show(dropdown);
  combobox.setAttribute("aria-expanded", "true");
}
function closeDropdown() {
  hide(dropdown);
  combobox.setAttribute("aria-expanded", "false");
  activeIndex = -1;
}

/* --- KEYBOARD NAVIGATION ------------------------------------------------
 * ArrowDown/Up move the highlight; Enter submits the highlighted row (or the
 * raw text if none highlighted); Escape closes. We keep activeIndex in JS and
 * reflect it with an .active class — simpler and more reliable than relying on
 * native focus across <li>s. */
function onKeydown(e) {
  const rows = dropdown.querySelectorAll("li[data-index]");
  switch (e.key) {
    case "ArrowDown":
      if (!rows.length) return;
      e.preventDefault();
      activeIndex = (activeIndex + 1) % rows.length;
      highlight(rows);
      break;
    case "ArrowUp":
      if (!rows.length) return;
      e.preventDefault();
      activeIndex = (activeIndex - 1 + rows.length) % rows.length;
      highlight(rows);
      break;
    case "Enter":
      // Submit the highlighted suggestion, else whatever the user typed.
      if (activeIndex >= 0 && suggestions[activeIndex]) {
        submit(suggestions[activeIndex].query);
      } else if (box.value.trim()) {
        submit(box.value.trim());
      }
      break;
    case "Escape":
      closeDropdown();
      break;
  }
}

function highlight(rows) {
  rows.forEach((r) => r.classList.remove("active"));
  if (activeIndex >= 0) {
    const row = rows[activeIndex];
    row.classList.add("active");
    row.scrollIntoView({ block: "nearest" });
    box.value = suggestions[activeIndex].query;   // preview selection in the box
  }
}

/* --- SUBMIT (POST /search) ---------------------------------------------
 * Sends the query to be recorded and shows the dummy response. The server
 * records the search (increment/insert) and returns {"message":"Searched"}. */
async function submit(query) {
  box.value = query;
  closeDropdown();
  setError(null);
  try {
    const res = await fetch("/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
    });
    if (!res.ok) throw new Error(`server ${res.status}`);
    const data = await res.json();
    resultBox.innerHTML = `<span class="msg">${escapeHtml(data.message)}</span>
                           &nbsp;— recorded “${escapeHtml(query)}”`;
    show(resultBox);
    loadTrending();   // a search may change what's trending
  } catch (err) {
    setError("Search failed. Is the server running?");
  }
}

/* --- trending ----------------------------------------------------------- */
async function loadTrending() {
  try {
    const res = await fetch("/trending");
    if (!res.ok) throw new Error();
    const data = await res.json();
    trendingEl.innerHTML = "";
    const rows = data.trending || [];
    const maxCount = Math.max(...rows.map((t) => t.count), 1);
    rows.forEach((t, i) => {
      const li = document.createElement("li");
      // Rank numbers are meaningful here — this is a ranked leaderboard.
      const rank = String(i + 1).padStart(2, "0");
      const w = weightPct(t.count, maxCount);
      li.innerHTML = `<span class="rank">${rank}</span>
                      <span class="weight" style="width:${w}%"></span>
                      <span class="q">${escapeHtml(t.query)}</span>
                      <span class="c">${t.count.toLocaleString()}</span>`;
      li.addEventListener("click", () => { box.value = t.query; submit(t.query); });
      trendingEl.appendChild(li);
    });
    if (!rows.length) {
      trendingEl.innerHTML = `<li class="empty">No searches yet — try one above.</li>`;
    }
  } catch {
    trendingEl.innerHTML = `<li class="empty">Trending unavailable.</li>`;
  }
}

/* --- wiring ------------------------------------------------------------- */
box.addEventListener("input", onInput);
box.addEventListener("keydown", onKeydown);
// Close the dropdown when focus leaves the search area.
document.addEventListener("click", (e) => {
  if (!combobox.contains(e.target)) closeDropdown();
});

loadTrending();   // populate trending on first load

/* --- live system metrics ------------------------------------------------
 * Polls /metrics every 1.5s and updates the dashboard. We poll (not WebSocket)
 * to keep the backend simple — the panel is a monitoring view, so ~1.5s
 * freshness is plenty. The pulsing dot goes red if a poll fails. */
const METRICS_POLL_MS = 1500;
const metricsDot = document.getElementById("metrics-dot");
const statusText = document.getElementById("status-text");
const statusDot = document.getElementById("status-dot");

function setMetric(id, value) {
  const el = document.getElementById(id);
  if (!el || el.textContent === String(value)) return;
  el.textContent = value;
  el.classList.add("flash");                 // brief highlight on change
  setTimeout(() => el.classList.remove("flash"), 120);
}

async function loadMetrics() {
  try {
    const res = await fetch("/metrics");
    if (!res.ok) throw new Error();
    const m = await res.json();
    metricsDot.classList.remove("stale");
    if (statusDot) statusDot.classList.remove("stale");
    if (statusText && m.queries_loaded)
      statusText.textContent = `${m.queries_loaded.toLocaleString()} queries indexed`;

    setMetric("m-qps", m.qps);
    setMetric("m-p95", m.suggest_latency_ms.p95);
    setMetric("m-hit", m.cache ? (m.cache.hit_rate * 100).toFixed(1) + "%" : "—");
    setMetric("m-saved", m.batch && m.batch.writes_saved_ratio ? m.batch.writes_saved_ratio + "×" : "—");
    setMetric("m-suggest", m.requests.suggest.toLocaleString());
    setMetric("m-search", m.requests.search.toLocaleString());
    setMetric("m-writes", (m.db_writes_total ?? 0).toLocaleString());
    setMetric("m-buffer", m.batch ? (m.batch.pending_in_buffer ?? 0) : "—");
    setMetric("m-trending", m.trending_active ?? 0);
    setMetric("m-cpu", m.process.cpu_pct + "%");
    setMetric("m-mem", m.process.memory_mb);
    setMetric("m-uptime", Math.round(m.uptime_s));
  } catch {
    metricsDot.classList.add("stale");        // poll failed -> red dot
    if (statusDot) statusDot.classList.add("stale");
    if (statusText) statusText.textContent = "engine offline";
  }
}

loadMetrics();
setInterval(loadMetrics, METRICS_POLL_MS);
