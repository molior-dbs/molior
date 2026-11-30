/**
 * TriggerBuildModal — port of TriggerBuildDialogComponent + repo-triggerbuild-form.html.
 *
 * Used by every "Trigger build" action (repo list, repo page, project version repos, build table).
 * Fields: git ref (required), the unlocked dependent project versions as targets (none: debian/molior.yml),
 * Force CI. Ok sends POST /api/build.
 *
 * Props: repo ({ id, url }; without url it is loaded), onClose(reload)
 */
import React, { useState, useEffect } from 'react';
import { fetchRepo, fetchRepoDependentProjectVersions, triggerBuild } from '../../api/repos';

export default function TriggerBuildModal({ repo, onClose }) {
  const [url, setUrl]                 = useState(repo.url ?? '');
  const [gitref, setGitref]           = useState('');
  const [pvs, setPvs]                 = useState([]);
  const [selectedPvs, setSelectedPvs] = useState([]);
  const [forceCI, setForceCI]         = useState(false);
  const [error, setError]             = useState('');
  const [saving, setSaving]           = useState(false);

  useEffect(() => {
    if (!repo.url) fetchRepo(repo.id).then(r => setUrl(r.url)).catch(e => setError(e.message));
    fetchRepoDependentProjectVersions(repo.id, { unlocked: true })
      .then(d => setPvs((d.results ?? []).map(r => `${r.project_name}/${r.name}`)))
      .catch(() => {});
  }, [repo.id, repo.url]);

  function togglePv(pv) {
    setSelectedPvs(prev => prev.includes(pv) ? prev.filter(p => p !== pv) : [...prev, pv]);
  }

  async function save() {
    if (!gitref.trim() || !url) return;
    setSaving(true); setError('');
    try {
      await triggerBuild(url, gitref.trim(), selectedPvs, forceCI);
      onClose(true);
    } catch (e) { setError(e.message); setSaving(false); }
  }

  return (
    <div className="modal d-block" id="trigger-build-modal" style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-lg">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title"><i className="bi bi-git me-2" />Trigger Build</h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={saving} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-1">{error}</div>}
            <p>Trigger a build for <code>{url}</code></p>

            <div className="mb-3">
              <label className="form-label fw-bold" htmlFor="trigger-build-gitref">Git Reference</label>
              <p className="text-muted small mb-1">Specify git tag, branch or commit hash to build:</p>
              <input
                className="form-control" id="trigger-build-gitref"
                placeholder="e.g. main, v1.2.3, abc1234"
                value={gitref}
                onChange={e => setGitref(e.target.value)}
                onKeyDown={e => e.key === 'Enter' && save()}
                autoFocus
              />
            </div>

            {pvs.length > 0 && (
              <div className="mb-3">
                <label className="form-label fw-bold">Project Versions</label>
                <p className="text-muted small mb-1">Select project versions to build for (leave empty to use debian/molior.yml):</p>
                <div style={{ maxHeight: 160, overflowY: 'auto', border: '1px solid #dee2e6', borderRadius: 4, padding: '4px 8px' }}>
                  {pvs.map(pv => (
                    <div key={pv} className="form-check">
                      <input
                        className="form-check-input" type="checkbox" id={`trigger-build-pv-${pv}`}
                        checked={selectedPvs.includes(pv)}
                        onChange={() => togglePv(pv)}
                      />
                      <label className="form-check-label" htmlFor={`trigger-build-pv-${pv}`}>{pv}</label>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <div className="form-check">
              <input
                className="form-check-input" type="checkbox" id="trigger-build-force-ci"
                checked={forceCI}
                onChange={e => setForceCI(e.target.checked)}
              />
              <label className="form-check-label" htmlFor="trigger-build-force-ci">
                Force CI build even on version tags
              </label>
            </div>
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={saving}>Cancel</button>
            <button className="btn btn-primary" id="trigger-build-ok" onClick={save}
                    disabled={saving || !gitref.trim() || !url}>
              {saving && <span className="spinner-border spinner-border-sm me-2" />}Trigger
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
