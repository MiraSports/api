const providers = {
  aynaott: { title: "AynaOTT", description: "Live TV catalogue and channel playlists.", icon: "AY" },
  jagobd: { title: "Jagobd", description: "Channel pages, player embeds and verified playlists.", icon: "JG" },
  itcnbd: { title: "ITCNBD", description: "Channel cards with playback-time token refresh.", icon: "IT" },
  sm_iptv: { title: "SM IPTV", description: "Authorized channels from the GitHub M3U playlist.", icon: "SM" },
  merged: { title: "Combined channels", description: "Same-name channels grouped with each provider stream kept separate.", icon: "MX" },
};

let csrfToken = "";
let pollTimer = null;
let toastTimer = null;

const providerGrid = document.getElementById("provider-grid");
const activity = document.getElementById("activity");
const refreshLabel = document.getElementById("refresh-label");
const allButton = document.getElementById("scrape-all");
const maxPagesInput = document.getElementById("max-pages");
const toast = document.getElementById("toast");
const channelList = document.getElementById("channel-list");
const channelSearch = document.getElementById("channel-search");
const channelCount = document.getElementById("channel-count");
const copyAllChannelsButton = document.getElementById("copy-all-channels");
let playbackChannels = [];

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 4200);
}

function formatDate(value) {
  if (!value) return "Not collected yet";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Saved catalogue" : `Updated ${date.toLocaleString()}`;
}

function badgeFor(item) {
  if (!item.exists) return '<span class="badge badge-empty">No data</span>';
  if (item.error) return '<span class="badge badge-failed">Invalid file</span>';
  if (item.complete === false) return '<span class="badge badge-partial">Partial</span>';
  return '<span class="badge">Ready</span>';
}

function renderProviders(items) {
  providerGrid.innerHTML = items.map((item) => {
    const meta = providers[item.provider];
    const count = Number.isFinite(item.channel_count) ? item.channel_count : 0;
    const disabled = !item.exists || Boolean(item.error);
    const collectButton = item.provider === "merged"
      ? '<span class="provider-date">Automatically updated after collection</span>'
      : `<button class="button button-secondary button-small scrape-one" data-provider="${item.provider}">
            <span class="button-icon" aria-hidden="true">↻</span> Collect
          </button>`;
    return `
      <article class="provider-card">
        <div class="provider-top">
          <div class="provider-icon">${meta.icon}</div>
          ${badgeFor(item)}
        </div>
        <h3 class="provider-name">${meta.title}</h3>
        <p class="provider-description">${meta.description}</p>
        <div class="provider-stats">
          <span class="provider-count">${count.toLocaleString()}</span>
          <span class="provider-count-label">channels saved</span>
        </div>
        <div class="provider-footer">
          <span class="provider-date">${escapeHtml(formatDate(item.scraped_at))}</span>
          ${collectButton}
        </div>
        <div class="card-actions">
          <a class="button button-secondary button-small" href="/api/catalogues/${item.provider}/download" ${disabled ? 'aria-disabled="true" tabindex="-1"' : ""}>
            ↓ Export JSON
          </a>
        </div>
      </article>`;
  }).join("");

  providerGrid.querySelectorAll(".scrape-one").forEach((button) => {
    button.addEventListener("click", () => startScrape(button.dataset.provider, button));
  });
}

function playbackUrl(channel) {
  return new URL(channel.path, window.location.origin).href;
}

function renderChannels(channels) {
  playbackChannels = channels;
  if (!channels.length) {
    channelList.innerHTML = '<div class="activity-empty"><span class="empty-mark">!</span><div><strong>No combined channels available</strong></div></div>';
    channelCount.textContent = "";
    copyAllChannelsButton.disabled = true;
    return;
  }
  channelList.innerHTML = channels.map((channel, index) => {
    const url = playbackUrl(channel);
    const sources = Array.isArray(channel.providers) ? channel.providers.join(", ") : "";
    return `
      <article class="channel-row" data-search="${escapeHtml(`${channel.name} ${sources}`.toLowerCase())}">
        <div class="channel-info">
          <strong>${escapeHtml(channel.name)}</strong>
          <span>${escapeHtml(sources)}</span>
          <code>${escapeHtml(url)}</code>
        </div>
        <button class="button button-secondary button-small copy-channel" data-channel-index="${index}" aria-label="Copy ${escapeHtml(channel.name)} URL">
          Copy URL
        </button>
      </article>`;
  }).join("");
  copyAllChannelsButton.disabled = false;
  filterChannels();
}

function filterChannels() {
  const query = channelSearch.value.trim().toLowerCase();
  let visibleCount = 0;
  channelList.querySelectorAll(".channel-row").forEach((row) => {
    const visible = row.dataset.search.includes(query);
    row.hidden = !visible;
    if (visible) visibleCount += 1;
  });
  channelCount.textContent = query
    ? `Showing ${visibleCount} of ${playbackChannels.length} channels`
    : `${playbackChannels.length} channels`;
}

async function copyText(value) {
  if (!navigator.clipboard || !window.isSecureContext) {
    throw new Error("Copy requires HTTPS or a supported secure browser context.");
  }
  await navigator.clipboard.writeText(value);
}

async function loadPlaybackChannels() {
  try {
    const result = await fetchJson("/api/playback-channels");
    renderChannels(result.channels);
  } catch (error) {
    channelList.innerHTML = `<div class="activity-empty"><span class="empty-mark">!</span><div><strong>Could not load channels</strong><p>${escapeHtml(error.message)}</p></div></div>`;
    copyAllChannelsButton.disabled = true;
  }
}

channelSearch.addEventListener("input", filterChannels);
channelList.addEventListener("click", async (event) => {
  const button = event.target.closest(".copy-channel");
  if (!button) return;
  const channel = playbackChannels[Number(button.dataset.channelIndex)];
  if (!channel) return;
  try {
    await copyText(playbackUrl(channel));
    showToast(`${channel.name} URL copied.`);
  } catch (error) {
    showToast(error.message);
  }
});
copyAllChannelsButton.addEventListener("click", async () => {
  const urls = playbackChannels.map(playbackUrl);
  try {
    await copyText(urls.join("\n"));
    showToast(`${urls.length} channel URLs copied.`);
  } catch (error) {
    showToast(error.message);
  }
});

function statusClass(value) {
  if (value === "running" || value === "queued") return "status-running";
  if (value === "failed") return "status-failed";
  if (value === "partial") return "status-partial";
  return "status-completed";
}

function renderPageProgress(item) {
  const page = Number.isInteger(item.pages_processed) ? item.pages_processed : 0;
  const total = Number.isInteger(item.total_pages) ? item.total_pages : 0;
  if (item.status !== "running" || page < 1) return "";
  const label = total ? `Page ${page} of ${total}` : `Page ${page} processed`;
  const progress = total
    ? `<progress max="${total}" value="${Math.min(page, total)}" aria-label="Jagobd page progress"></progress>`
    : "";
  return `<div class="page-progress"><span>${label}</span>${progress}</div>`;
}

function renderActivity(job) {
  if (!job) {
    activity.className = "activity-empty";
    activity.innerHTML = '<span class="empty-mark">✓</span><div><strong>Ready when you are</strong><p>Choose a provider to start a collection.</p></div>';
    return;
  }
  const rows = Object.entries(job.providers).map(([name, item]) => `
    <div class="job-provider">
      <span>${providers[name].title}</span>
      <div class="job-provider-detail">
        <span class="${statusClass(item.status)}">${escapeHtml(item.message)}</span>
        ${renderPageProgress(item)}
      </div>
    </div>`).join("");
  activity.className = "job";
  activity.innerHTML = `
    <div class="job-top">
      <span class="job-title">Collection job</span>
      <span class="badge ${job.status === "failed" ? "badge-failed" : job.status === "partial" ? "badge-partial" : ""}">${escapeHtml(job.status)}</span>
    </div>
    <p class="job-message">${escapeHtml(job.message)}</p>
    <div class="job-provider-list">${rows}</div>`;
}

async function fetchJson(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  let body;
  try {
    body = await response.json();
  } catch {
    throw new Error(`Unexpected server response (${response.status}).`);
  }
  if (!response.ok) {
    const detail = body.detail;
    const message = Array.isArray(detail)
      ? detail.map((item) => item.msg || "Invalid input").join("; ")
      : detail;
    throw new Error(message || `Request failed (${response.status}).`);
  }
  return body;
}

async function refreshStatus() {
  try {
    const state = await fetchJson("/api/status");
    renderProviders(state.providers);
    const job = state.active_job || state.recent_jobs.at(-1) || null;
    renderActivity(job);
    refreshLabel.textContent = `Updated ${new Date().toLocaleTimeString()}`;
    if (state.active_job) {
      allButton.disabled = true;
      allButton.innerHTML = '<span aria-hidden="true">◌</span> Collecting…';
      schedulePoll(1600);
    } else {
      allButton.disabled = false;
      allButton.innerHTML = '<span aria-hidden="true">↻</span> Collect all';
    }
  } catch (error) {
    refreshLabel.textContent = "Status unavailable";
    showToast(error.message);
  }
}

function schedulePoll(delay = 5000) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(refreshStatus, delay);
}

async function startScrape(provider, button) {
  if (!csrfToken) {
    showToast("Security token is not ready. Refresh and try again.");
    return;
  }
  const maxPages = Number.parseInt(maxPagesInput.value, 10);
  if (!Number.isInteger(maxPages) || maxPages < 1 || maxPages > 1000) {
    maxPagesInput.focus();
    showToast("Choose a page limit between 1 and 1000.");
    return;
  }
  const buttons = [...document.querySelectorAll(".scrape-one")];
  const previous = button ? button.innerHTML : allButton.innerHTML;
  buttons.forEach((item) => { item.disabled = true; });
  allButton.disabled = true;
  if (button) button.innerHTML = '<span class="button-icon">◌</span> Starting…';
  else allButton.innerHTML = '<span aria-hidden="true">◌</span> Starting…';
  try {
    await fetchJson("/api/scrape", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
      body: JSON.stringify({ provider, max_pages: maxPages }),
    });
    showToast(provider === "all" ? "All provider collections queued." : `${providers[provider].title} collection queued.`);
    await refreshStatus();
  } catch (error) {
    showToast(error.message);
    if (button) button.innerHTML = previous;
    buttons.forEach((item) => { item.disabled = false; });
    allButton.disabled = false;
    allButton.innerHTML = '<span aria-hidden="true">↻</span> Collect all';
  }
}

allButton.addEventListener("click", () => startScrape("all"));
document.getElementById("clock").textContent = new Date().toLocaleDateString(undefined, {
  year: "numeric", month: "short", day: "2-digit",
});

async function initialize() {
  try {
    const result = await fetchJson("/api/csrf");
    csrfToken = result.token;
    await Promise.all([refreshStatus(), loadPlaybackChannels()]);
    schedulePoll();
  } catch (error) {
    refreshLabel.textContent = "Authentication required";
    providerGrid.innerHTML = `<div class="activity-empty"><span class="empty-mark">!</span><div><strong>Could not load dashboard</strong><p>${escapeHtml(error.message)}</p></div></div>`;
  }
}

initialize();
