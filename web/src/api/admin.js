/**
 * admin.js — API calls for admin, maintenance, retention and token endpoints.
 */
import { apiUrl } from '../lib/base';

async function request(method, url, body) {
  const opts = { method, credentials: 'same-origin' };
  if (body !== undefined) {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || err.error || String(res.status));
  }
  const text = await res.text();
  return text ? JSON.parse(text) : null;
}

// ── Cleanup job ──────────────────────────────────────────────────────────────
export async function fetchCleanup() {
  return request('GET', apiUrl('/api2/cleanup'));
}

// runs the cleanup job now (a cleanup build in the build list), also when the weekly job is not active
export async function runCleanup(dryrun, aptlyCleanup) {
  return request('POST', apiUrl('/api2/cleanup/run'), { dryrun, aptly_cleanup: aptlyCleanup });
}

export async function saveCleanup({ cleanupActive, cleanupWeekdays, cleanupTime, cleanupDryrun, cleanupMax }) {
  return request('PUT', apiUrl('/api2/cleanup'), {
    cleanup_active:   String(cleanupActive),
    cleanup_weekdays: cleanupWeekdays,  // comma-separated day names
    cleanup_time:     cleanupTime,      // "HH:MM"
    cleanup_dryrun:   String(cleanupDryrun),
    cleanup_max:      cleanupMax,       // versions deleted per run
  });
}

// ── Maintenance ──────────────────────────────────────────────────────────────
// public: maintenance_mode (boolean) and maintenance_message, also for non-admins
export async function fetchStatus() {
  return request('GET', apiUrl('/api/status'));
}

export async function fetchMaintenance() {
  return request('GET', apiUrl('/api2/maintenance'));
}

export async function saveMaintenance({ maintenanceMode, maintenanceMessage }) {
  return request('PUT', apiUrl('/api2/maintenance'), {
    maintenance_mode:    String(maintenanceMode),
    maintenance_message: maintenanceMessage,
  });
}

// ── Retention ────────────────────────────────────────────────────────────────
export async function fetchRetention() {
  return request('GET', apiUrl('/api2/retention'));
}

export async function saveRetention({ retentionSuccessfulBuilds, retentionFailedBuilds }) {
  return request('PUT', apiUrl('/api2/retention'), {
    retention_successful_builds: retentionSuccessfulBuilds,
    retention_failed_builds:     retentionFailedBuilds,
  });
}

// ── Tokens ───────────────────────────────────────────────────────────────────
export async function fetchTokens({ description = '', page = 1, page_size = 20 } = {}) {
  const params = new URLSearchParams({ page, page_size });
  if (description) params.set('description', description);
  return request('GET', apiUrl(`/api2/tokens?${params}`));
}

export async function createToken(description) {
  return request('POST', apiUrl('/api2/tokens'), { description });
}

export async function deleteToken(id) {
  const res = await fetch(apiUrl('/api2/tokens'), {
    method: 'DELETE',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || err.error || String(res.status));
  }
}

// ── GitHub App ───────────────────────────────────────────────────────────────
// configured (boolean), and if so: name, url, install_url
export async function fetchGithubApp() {
  return request('GET', apiUrl('/api2/integrations/github'));
}

// the url and manifest to post to GitHub (as a form of the browser, not with fetch)
export async function registerGithubApp(organization) {
  return request('POST', apiUrl('/api2/integrations/github/register'), { organization });
}

// the code and state GitHub sent the browser back with
export async function completeGithubApp(code, state) {
  return request('POST', apiUrl('/api2/integrations/github/complete'), { code, state });
}

export async function deleteGithubApp() {
  return request('DELETE', apiUrl('/api2/integrations/github'));
}

// ── Nodes ────────────────────────────────────────────────────────────────────
// the nodes of the build backend (Kubernetes) with their build pods, usage from metrics-server if installed
export async function fetchNodes() {
  return request('GET', apiUrl('/api/nodes?page_size=1000'));
}
