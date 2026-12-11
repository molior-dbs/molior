/**
 * TriggerBuildModal — port of TriggerBuildDialogComponent + repo-triggerbuild-form.html.
 *
 * Used by every "Trigger build" action (repo list, repo page, project version repos, build table).
 * Fields: the build type (latest tag, release, CI), the git ref (release and CI, required), the unlocked dependent
 * project versions as targets (release and CI; none: debian/molior.yml) and an optional version.
 * Ok sends POST /api/build.
 *
 * Props: repo ({ id, url }; without url it is loaded), onClose(reload)
 */
import React, { useState, useEffect } from 'react';
import { fetchRepo, fetchRepoDependentProjectVersions, triggerBuild } from '../../api/repos';

const TYPES = {
  latest: {
    label: 'Latest tag',
    help: 'Builds the latest version tag of the repository for the project versions in debian/molior.yml.',
  },
  release: {
    label: 'Release',
    help: 'Builds the git reference as a release, with the version of debian/changelog or the version given below.',
  },
  ci: {
    label: 'CI',
    help: 'Builds the git reference as a CI build: the version gets a +git<timestamp>.<commit> suffix. '
      + 'The project version needs CI builds enabled.',
  },
};

export default function TriggerBuildModal({ repo, onClose }) {
  const [url, setUrl]                 = useState(repo.url ?? '');
  const [type, setType]               = useState('latest');
  const [gitref, setGitref]           = useState('');
  const [version, setVersion]         = useState('');
  const [pvs, setPvs]                 = useState([]);
  const [selectedPvs, setSelectedPvs] = useState([]);
  const [error, setError]             = useState('');
  const [saving, setSaving]           = useState(false);

  useEffect(() => {
    if (!repo.url) fetchRepo(repo.id).then(r => setUrl(r.url)).catch(e => setError(e.message));
    fetchRepoDependentProjectVersions(repo.id, { unlocked: true })
      .then(d => setPvs((d.results ?? []).map(r => `${r.project_name}/${r.name}`)))
      .catch(() => {});
  }, [repo.id, repo.url]);

  const needsGitref = type !== 'latest';
  const valid = url && (!needsGitref || gitref.trim());

  function togglePv(pv) {
    setSelectedPvs(prev => prev.includes(pv) ? prev.filter(p => p !== pv) : [...prev, pv]);
  }

  async function save() {
    if (!valid || saving) return;
    setSaving(true); setError('');
    try {
      await triggerBuild(url, { type, gitref: gitref.trim(), targets: selectedPvs, version: version.trim() });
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
              <label className="form-label fw-bold" htmlFor="trigger-build-type">Build</label>
              <select className="form-select" id="trigger-build-type" value={type}
                      onChange={e => setType(e.target.value)}>
                {Object.entries(TYPES).map(([key, t]) => <option key={key} value={key}>{t.label}</option>)}
              </select>
              <p className="text-muted small mt-1 mb-0" id="trigger-build-type-help">{TYPES[type].help}</p>
            </div>

            {needsGitref && (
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
            )}

            {needsGitref && pvs.length > 0 && (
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

            <div className="mb-1">
              <label className="form-label fw-bold" htmlFor="trigger-build-version">Version (optional)</label>
              <p className="text-muted small mb-1">
                The Debian version to build instead of the one in debian/changelog, written to debian/changelog for
                the build. It must be newer than the last build of the repository in each project version.
                {type === 'latest' && ' Builds the latest tag as a release.'}
              </p>
              <input
                className="form-control" id="trigger-build-version"
                placeholder="e.g. 1.2.3-1"
                value={version}
                onChange={e => setVersion(e.target.value)}
                onKeyDown={e => e.key === 'Enter' && save()}
              />
            </div>
          </div>
          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={saving}>Cancel</button>
            <button className="btn btn-primary" id="trigger-build-ok" onClick={save} disabled={saving || !valid}>
              {saving && <span className="spinner-border spinner-border-sm me-2" />}Trigger
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
