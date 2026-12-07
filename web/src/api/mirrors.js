/** Mirrors API — mirrors MirrorService from the Angular app. */
import { apiUrl } from '../lib/base';

/** The mirrors (mirror projects), with the number of versions, base mirror versions and versions per state. */
export async function fetchMirrorProjects({ q = '', page = 1, page_size = 25 } = {}) {
  const params = new URLSearchParams({ page, page_size });
  if (q) params.set('q', q);
  const res = await fetch(apiUrl(`/api2/mirrors?${params}`), { credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.json(); // { total_result_count, results: [{ id, name, description, versions, basemirrors, states }] }
}

/** Mirror versions; mirror: only the versions of this mirror (exact name). */
export async function fetchMirrors({ q = '', mirror = '', q_basemirror = '', page = 1, page_size = 25, basemirror = false } = {}) {
  const params = new URLSearchParams();
  if (mirror)       params.set('mirror', mirror);
  if (q)            params.set('q', q);
  if (q_basemirror) params.set('q_basemirror', q_basemirror);
  if (basemirror)   params.set('basemirror', 'true');
  params.set('page', page);
  params.set('page_size', page_size);
  const res = await fetch(apiUrl(`/api/mirrors?${params}`), { credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.json(); // { total_result_count, results }
}

export async function createMirror(body) {
  const res = await fetch(apiUrl('/api2/mirror'), {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
}

export async function editMirror(name, version, body) {
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}`), {
    method: 'PUT', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
}

export async function deleteMirror(name, version) {
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}`), { method: 'DELETE', credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
}

/** Same rule as POST /api/mirror/{id}/update: a mirror in error or new, or a ready rolling (not locked) mirror. */
export function canUpdateMirror(mirror) {
  if (['error', 'init_error', 'new'].includes(mirror.state)) return true;
  return mirror.state === 'ready' && !mirror.is_locked;
}

export async function updateMirror(id) {
  const res = await fetch(apiUrl(`/api/mirror/${id}/update`), { method: 'POST', credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
}

export async function fetchMirror(name, version) {
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}`), { credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.json();
}

export async function fetchMirrorDependents(name, version, q = '', page = 1, page_size = 25) {
  const params = new URLSearchParams({ page, page_size });
  if (q) params.set('filter_name', q);
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}/dependents?${params}`), { credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.json(); // { total_result_count, results }
}

export async function fetchMirrorAptSources(name, version) {
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}/aptsources`), { credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.text();
}

/**
 * Rebuild the build environments (chroot builds) of a base mirror: a new mirror build with new chroot builds.
 */
export async function rebuildBuildEnvironments(name, version) {
  const res = await fetch(apiUrl(`/api2/mirror/${name}/${version}/buildenv`), { method: 'POST', credentials: 'same-origin' });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return res.json(); // { build_id }
}
