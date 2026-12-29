/**
 * IntegrationsTab — Admin, Integrations: the GitHub App molior clones private repositories with.
 *
 * Create: molior returns a manifest, the browser posts it to GitHub, GitHub creates the App and sends the browser back
 * to /integrations?code=...&state=..., which molior exchanges for the App (POST /api2/integrations/github/complete).
 * After an installation GitHub sends the browser to /repos: users who are not administrators install the App as well (link
 * in the form that adds a git repository, ProjectVersionDetailPage.jsx).
 */
import React, { useState, useEffect, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  fetchGithubApp, registerGithubApp, completeGithubApp, deleteGithubApp,
} from '../../api/admin';
import ConfirmModal from '../build/ConfirmModal';

// GitHub takes the manifest only as a form post of the browser
function postManifest(url, manifest) {
  const form = document.createElement('form');
  form.method = 'post';
  form.action = url;
  const input = document.createElement('input');
  input.type = 'hidden';
  input.name = 'manifest';
  input.value = JSON.stringify(manifest);
  form.appendChild(input);
  document.body.appendChild(form);
  form.submit();
}

export default function IntegrationsTab() {
  const [app,          setApp]          = useState(null);
  const [organization, setOrganization] = useState('');
  const [busy,         setBusy]         = useState(false);
  const [error,        setError]        = useState('');
  const [removing,     setRemoving]     = useState(false);
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const loaded = useRef(false);

  useEffect(() => {
    // once: the code is valid only once, and StrictMode runs effects twice in development
    if (loaded.current) return;
    loaded.current = true;

    const code = params.get('code');
    const state = params.get('state');
    async function load() {
      try {
        if (code && state) {
          navigate('/integrations', { replace: true });  // the code does not stay in the browser history
          setApp(await completeGithubApp(code, state));
        } else {
          setApp(await fetchGithubApp());
        }
      } catch (e) {
        setError(e.message);
        setApp(await fetchGithubApp().catch(() => null));
      }
    }
    load();
  }, [params, navigate]);

  async function handleCreate() {
    setBusy(true);
    setError('');
    try {
      const { url, manifest } = await registerGithubApp(organization.trim());
      postManifest(url, manifest);  // leaves the page
    } catch (e) {
      setError(e.message);
      setBusy(false);
    }
  }

  return (
    <>
      {removing && (
        <ConfirmModal
          title="Remove GitHub App"
          body={(app.error
            ? 'Remove the GitHub App from molior? This deletes its stored private key, which can\'t be undone. '
            : `Remove '${app.name}' from molior? Private GitHub repositories can't be fetched any more. `)
                + 'The App itself stays on GitHub until you delete it there.'}
          onConfirm={deleteGithubApp}
          onClose={removed => {
            setRemoving(false);
            if (removed) {
              setError('');
              setApp({ configured: false });
            }
          }}
        />
      )}

      <h2 style={{ fontSize: 18, fontWeight: 600 }} className="mb-3">GitHub App</h2>
      {error && <div className="alert alert-danger py-2" style={{ maxWidth: 600 }}>{error}</div>}
      {!app && !error && <div className="text-muted py-3">Loading…</div>}

      {app?.error && (
        <>
          <div className="alert alert-danger py-2" style={{ maxWidth: 600 }}>
            Molior can't use its GitHub App: {app.error}. Repair the file on the server, or remove the App and create a
            new one.
          </div>
          <button className="btn btn-outline-danger" onClick={() => setRemoving(true)}>Remove</button>
        </>
      )}

      {app && !app.error && (
        <div className="card card-body py-3 px-4 mb-3" style={{ maxWidth: 600, fontSize: 14 }}>
          {app.configured ? (
            <>
              <p>
                Molior reads GitHub repositories as{' '}
                <a href={app.url} target="_blank" rel="noopener noreferrer"><strong>{app.name}</strong></a>.
              </p>
              <p className="mb-0">
                Install the App on every private repository molior should build, then add the repository to a project
                with its <code>https://github.com/</code> URL.
              </p>
            </>
          ) : (
            <>
              <p>
                With a GitHub App, molior builds private GitHub repositories without a GitHub user and SSH key. The App
                gets read-only access to the repositories you install it on. GitHub asks you for its name.
              </p>
              <label className="form-label fw-semibold" htmlFor="github-organization">
                GitHub organization
              </label>
              <input
                id="github-organization"
                className="form-control"
                value={organization}
                placeholder="empty: your own GitHub account"
                onChange={e => setOrganization(e.target.value)}
              />
            </>
          )}
        </div>
      )}

      {app && !app.error && (app.configured ? (
        <div className="d-flex gap-2">
          <a className="btn btn-primary" href={app.install_url}>Install on repositories</a>
          <button className="btn btn-outline-danger" onClick={() => setRemoving(true)}>Remove</button>
        </div>
      ) : (
        <button className="btn btn-primary" onClick={handleCreate} disabled={busy}>
          {busy && <span className="spinner-border spinner-border-sm me-2" />}Create GitHub App
        </button>
      ))}
    </>
  );
}
