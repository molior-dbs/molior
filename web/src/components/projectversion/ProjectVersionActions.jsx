/**
 * The actions of a project version, the same in the version list of a project (row menu and right click) and on the
 * project version page.
 *
 * ProjectVersionMenuItems: the menu entries. Props: pv, isAdmin, onAction(type), details (show Details, not on the
 *   project version page itself). Types: 'details'|'edit'|'copy'|'overlay'|'snapshot'|'lock'|'export'|'abortall'|
 *   'retryall'|'rerelease'|'delete'|'upload'|'s3'.
 * ProjectVersionModals: the dialogs of the actions. Props: modal ({ type, pv } or null), onClose(reload) when a
 *   dialog closes, onCreated(pv name) after an overlay or snapshot, onCopied() and onDeleted() (else onClose(true)).
 * exportProjectVersionFile(pv): downloads the export (the 'export' action has no dialog).
 */
import React, { useState, useRef, useEffect } from 'react';
import ConfirmModal from '../build/ConfirmModal';
import ProjectVersionForm from '../project/ProjectVersionForm';
import CopyProjectVersionForm from '../project/CopyProjectVersionForm';
import { rules, fieldClass } from '../../lib/validate';
import { apiUrl } from '../../lib/base';
import {
  deleteProjectVersion,
  abortProjectVersionBuilds,
  retryProjectVersionBuilds,
  fetchRereleaseBuilds,
  rereleaseBuilds,
  lockProjectVersion,
  exportProjectVersion,
  uploadExternalBuild,
  publishS3,
} from '../../api/projectversions';

export function ProjectVersionMenuItems({ pv, isAdmin, onAction, details = false }) {
  const item = (type, icon, label, className = '') => (
    <li>
      <button className={`dropdown-item ${className}`.trim()} onClick={() => onAction(type)}>
        <i className={`bi ${icon} me-2`} />{label}
      </button>
    </li>
  );
  // the server refuses delete, retry, external uploads and S3 publishing of a locked project version
  const locked = pv.is_locked;
  return (
    <>
      {details && item('details', 'bi-list', 'Details')}
      {!locked && item('edit', 'bi-pencil', 'Edit')}
      {item('copy', 'bi-copy', 'Copy')}
      {item('overlay', 'bi-layers', 'Create Overlay')}
      {item('snapshot', 'bi-camera', 'Create Release Snapshot')}
      {!locked && item('lock', 'bi-lock', 'Lock')}
      {item('export', 'bi-download', 'Export Project Version')}
      {isAdmin && item('abortall', 'bi-x-octagon', 'Abort All Builds')}
      {isAdmin && !locked && item('retryall', 'bi-arrow-repeat', 'Retry Failed Builds')}
      {!locked && item('rerelease', 'bi-exclamation-triangle', 'Re-release Out of Date Builds')}
      {!locked && item('delete', 'bi-trash', 'Delete', 'text-danger')}
      {!locked && <li><hr className="dropdown-divider" /></li>}
      {!locked && item('upload', 'bi-upload', 'Upload external build')}
      {!locked && item('s3', 'bi-cloud-upload', 'Publish to S3')}
    </>
  );
}

export async function exportProjectVersionFile(pv) {
  try {
    const data = await exportProjectVersion(pv.project_name, pv.name);
    const blob = new Blob([JSON.stringify(data)], { type: 'application/json' });
    const url  = URL.createObjectURL(blob);
    const a    = Object.assign(document.createElement('a'), {
      href: url, download: `${data.project_name}_${data.name}.projectversion_export.json`,
      style: 'display:none',
    });
    document.body.appendChild(a); a.click();
    document.body.removeChild(a); URL.revokeObjectURL(url);
  } catch (e) { alert(`Export failed: ${e.message}`); }
}

// ─── text input modal ─────────────────────────────────────────────────────────
export function TextInputModal({ title, label, placeholder, initialValue = '', validate, onConfirm, onClose }) {
  const [value,   setValue]   = useState(initialValue);
  const [touched, setTouched] = useState(false);
  const [busy,    setBusy]    = useState(false);
  const [error,   setError]   = useState('');

  const validationError = validate ? validate(value) : '';
  const canSubmit = !validationError;

  async function handleOk() {
    if (!canSubmit) { setTouched(true); return; }
    setBusy(true); setError('');
    try { await onConfirm(value.trim()); onClose(true); }
    catch (e) { setError(e.message); setBusy(false); }
  }

  return (
    <div className="modal fade show d-block" tabIndex="-1"
         style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-dialog-centered">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title">{title}</h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={busy} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}
            <label className="form-label fw-semibold">{label}</label>
            <input className={fieldClass(touched && validationError)}
                   value={value} autoFocus placeholder={placeholder}
                   onChange={e => setValue(e.target.value)}
                   onBlur={() => setTouched(true)}
                   onKeyDown={e => e.key === 'Enter' && handleOk()} />
            {touched && validationError && <div className="invalid-feedback">{validationError}</div>}
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={busy}>Cancel</button>
            <button className="btn btn-primary" onClick={handleOk} disabled={busy || !canSubmit}>
              {busy && <span className="spinner-border spinner-border-sm me-2" />}Ok
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

// ─── Build Upload modal ──────────────────────────────────────────────────────
function BuildUploadModal({ name, version, onClose }) {
  const [files,  setFiles]  = useState(null);
  const [busy,   setBusy]   = useState(false);
  const [error,  setError]  = useState('');

  async function handleSave() {
    if (!files || files.length === 0) { setError('Please select files to upload.'); return; }
    setBusy(true); setError('');
    try {
      await uploadExternalBuild(name, version, files);
      onClose(true);
    } catch (e) { setError(e.message); setBusy(false); }
  }

  return (
    <div className="modal fade show d-block" tabIndex="-1"
         style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-dialog-centered">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title"><i className="bi bi-upload me-2" />Upload external build</h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={busy} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}
            <p className="mb-2">Select all files produced by the <strong>debuild</strong> command:</p>
            <ul className="mb-3" style={{ fontSize: 13 }}>
              <li><strong>Mandatory:</strong> *.changes, *.buildinfo, *.deb</li>
              <li><strong>Optional:</strong> *.dsc, *.tar.xz, *.tar.gz (source package)</li>
            </ul>
            <input
              className="form-control" type="file" multiple
              accept=".changes,.buildinfo,.deb,.dsc,.tar.xz,.tar.gz"
              onChange={e => setFiles(e.target.files)}
            />
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={busy}>Cancel</button>
            <button className="btn btn-primary" onClick={handleSave}
                    disabled={busy || !files || files.length === 0}>
              {busy && <span className="spinner-border spinner-border-sm me-2" />}Upload
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

// ─── S3 Publish modal ─────────────────────────────────────────────────────────
function S3Modal({ pv, name, version, onClose }) {
  const [publishS3Enabled, setPublishS3Enabled] = useState(pv.publish_s3 ?? false);
  const [s3Endpoint,       setS3Endpoint]       = useState(pv.s3_endpoint ?? '');
  const [s3Path,           setS3Path]           = useState(pv.s3_path ?? '');
  const [busy,             setBusy]             = useState(false);
  const [error,            setError]            = useState('');

  async function handleSave() {
    setBusy(true); setError('');
    try {
      await publishS3(name, version, { publish_s3: publishS3Enabled, s3_endpoint: s3Endpoint, s3_path: s3Path });
      onClose(true);
    } catch (e) { setError(e.message); setBusy(false); }
  }

  return (
    <div className="modal fade show d-block" tabIndex="-1"
         style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-dialog-centered">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title"><i className="bi bi-cloud-upload me-2" />Publish to S3</h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={busy} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}
            <div className="form-check mb-3">
              <input className="form-check-input" type="checkbox" id="publish-s3"
                     checked={publishS3Enabled}
                     onChange={e => setPublishS3Enabled(e.target.checked)} />
              <label className="form-check-label fw-semibold" htmlFor="publish-s3">Publish to S3</label>
            </div>
            <div className="mb-3">
              <label className="form-label fw-semibold">S3 Endpoint</label>
              <input className="form-control" value={s3Endpoint}
                     disabled={!publishS3Enabled}
                     placeholder="e.g. https://s3.example.com"
                     onChange={e => setS3Endpoint(e.target.value)} />
            </div>
            <div className="mb-1">
              <label className="form-label fw-semibold">Publish Path</label>
              <input className="form-control" value={s3Path}
                     disabled={!publishS3Enabled}
                     placeholder="e.g. my-bucket/packages"
                     onChange={e => setS3Path(e.target.value)} />
            </div>
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={busy}>Cancel</button>
            <button className="btn btn-primary" onClick={handleSave} disabled={busy}>
              {busy && <span className="spinner-border spinner-border-sm me-2" />}Save
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

// ─── Re-release out of date builds ──────────────────────────────────────────
function RereleaseModal({ pv, onClose }) {
  const [rows,  setRows]  = useState(null);
  const [busy,  setBusy]  = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    fetchRereleaseBuilds(pv.project_name, pv.name)
      .then(data => setRows(data.results ?? []))
      .catch(e => { setError(e.message); setRows([]); });
  }, [pv]);

  const builds = (rows ?? []).filter(r => !r.skipped);

  async function handleOk() {
    setBusy(true); setError('');
    try { await rereleaseBuilds(pv.project_name, pv.name); onClose(true); }
    catch (e) { setError(e.message); setBusy(false); }
  }

  return (
    <div className="modal fade show d-block" tabIndex="-1"
         style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-dialog-centered modal-lg">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title">
              <i className="bi bi-exclamation-triangle me-2" />Re-release Out of Date Builds
            </h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={busy} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}
            {rows === null && <div className="text-muted">Loading…</div>}
            {rows?.length === 0 && !error && <div className="text-muted">No out of date builds.</div>}
            {rows?.length > 0 && (
              <>
                <p className="mb-2">
                  These builds (the latest release and the latest CI build of each repository) were built on mirrors
                  updated since. They are built again for <strong>{pv.project_name}/{pv.name}</strong> from the same
                  commit, with a new version:
                </p>
                {/* the list scrolls, the text and the buttons stay on screen */}
                <div className="border rounded" style={{ maxHeight: '50vh', overflowY: 'auto' }}>
                  <table className="table table-sm mb-0" style={{ fontSize: 13 }}>
                    <thead className="sticky-top bg-white">
                      <tr><th>Source</th><th>Version</th><th>New version</th><th>Commit</th></tr>
                    </thead>
                    <tbody>
                      {rows.map(r => (
                        <tr key={`${r.repository_id}-${r.is_ci}`} className={r.skipped ? 'text-muted' : ''}>
                          <td>{r.sourcename}{r.is_ci && <span className="badge bg-secondary ms-1">CI</span>}</td>
                          <td>{r.version}</td>
                          <td>{r.skipped ? <em>skipped: {r.skipped}</em> : <strong>{r.new_version}</strong>}</td>
                          <td className="font-monospace">{r.skipped ? '' : r.commit.slice(0, 12)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={busy}>Cancel</button>
            <button className="btn btn-primary" onClick={handleOk} disabled={busy || builds.length === 0}>
              {busy && <span className="spinner-border spinner-border-sm me-2" />}
              Re-release {builds.length > 0 ? `${builds.length} build${builds.length > 1 ? 's' : ''}` : ''}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

async function createFrom(pv, kind, newName) {
  const res = await fetch(apiUrl(`/api2/project/${pv.project_name}/${pv.name}/${kind}`), {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: newName }),
  });
  if (!res.ok) { const e = await res.json().catch(() => ({})); throw new Error(e.detail || res.status); }
  return (await res.json()).name;
}

export function ProjectVersionModals({ modal, isAdmin, onClose, onCreated, onCopied, onDeleted }) {
  const [forceDelete, setForceDelete] = useState(false);
  const created = useRef(null);  // overlay and snapshot: the new project version, shown when the dialog closes
  if (!modal) return null;
  const { type, pv } = modal;
  const project = pv.project_name;

  switch (type) {
    case 'edit':
      return <ProjectVersionForm projectName={project} projectVersion={pv} onClose={onClose} />;
    case 'copy':
      return (
        <CopyProjectVersionForm projectName={project} projectVersion={pv}
          onClose={reload => (reload && onCopied ? onCopied() : onClose(reload))} />
      );
    case 'overlay':
    case 'snapshot':
      return (
        <TextInputModal
          title={type === 'overlay' ? 'Create Overlay' : 'Create Release Snapshot'}
          label={type === 'overlay' ? 'Overlay name' : 'Snapshot name'}
          placeholder={type === 'overlay' ? 'overlay-name' : 'snapshot-name'}
          validate={rules.version}
          onConfirm={async newName => { created.current = await createFrom(pv, type, newName); }}
          onClose={reload => {
            const name = created.current;
            created.current = null;
            if (name) onCreated(name); else onClose(reload);
          }}
        />
      );
    case 'lock':
      return (
        <ConfirmModal
          title="Lock Project Version"
          body={<>Lock project version <strong>{pv.name}</strong>? This cannot be undone.</>}
          onConfirm={() => lockProjectVersion(project, pv.name)}
          onClose={onClose}
        />
      );
    case 'abortall':
      return (
        <ConfirmModal
          title="Abort All Builds"
          body={<>Abort all unfinished builds of <strong>{pv.name}</strong>?</>}
          onConfirm={() => abortProjectVersionBuilds(project, pv.name)}
          onClose={onClose}
        />
      );
    case 'retryall':
      return (
        <ConfirmModal
          title="Retry Failed Builds"
          body={<>Retry the failed builds of the latest build of each repository in <strong>{pv.name}</strong>?</>}
          onConfirm={() => retryProjectVersionBuilds(project, pv.name)}
          onClose={onClose}
        />
      );
    case 'delete':
      return (
        <ConfirmModal
          title="Delete Project Version"
          body={<>
            Delete project version <strong>{pv.name}</strong>? This cannot be undone.
            {isAdmin && (
              <div className="form-check mt-3">
                <input className="form-check-input" type="checkbox" id="forceDelete"
                       checked={forceDelete} onChange={e => setForceDelete(e.target.checked)} />
                <label className="form-check-label" htmlFor="forceDelete">
                  Force: abort running builds
                </label>
              </div>
            )}
          </>}
          onConfirm={() => deleteProjectVersion(project, pv.name, forceDelete)}
          onClose={reload => {
            setForceDelete(false);
            if (reload && onDeleted) onDeleted(); else onClose(reload);
          }}
        />
      );
    case 'rerelease':
      return <RereleaseModal pv={pv} onClose={onClose} />;
    case 'upload':
      return <BuildUploadModal name={project} version={pv.name} onClose={onClose} />;
    case 's3':
      return <S3Modal pv={pv} name={project} version={pv.name} onClose={onClose} />;
    default:
      return null;
  }
}
