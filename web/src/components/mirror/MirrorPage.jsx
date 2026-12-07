/**
 * MirrorPage — the versions of one mirror, like ProjectDetailPage for the versions of a project.
 *
 * Route: /mirror/:name (the mirror list is /mirrors, a mirror version /mirror/:name/:version)
 * Columns: type (base mirror flag) · ext (external mirror) · state · version/distribution · components ·
 *          architectures · basemirror · url · actions
 *
 * Actions: Details · Edit · Copy · Update · Rebuild Environments · Delete (MirrorMenuItems, as on the mirror
 *          version page)
 * Header:  + Create button (new version of this mirror)
 */
import React, { useState, useEffect, useRef } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { fetchMirrors, deleteMirror, updateMirror, rebuildBuildEnvironments } from '../../api/mirrors';
import { useAuth } from '../../context/AuthContext';
import MirrorMenuItems from './MirrorMenuItems';
import MirrorForm from './MirrorForm';
import ConfirmModal from '../build/ConfirmModal';
import ContextMenu from '../common/ContextMenu';
import debianLogo from '../../assets/debian.svg';
import Pagination from '../common/Pagination';
import useDebounce from '../../lib/useDebounce';
import useSerialLoad from '../../lib/useSerialLoad';
import { mirrorIcon } from '../../lib/stateIcons';

const PRIMARY = '#571845';
const TH = { backgroundColor: PRIMARY, color: 'white' };
const PAGE_SIZE = 20;

export default function MirrorPage() {
  const navigate = useNavigate();
  const { name } = useParams();

  const [mirrors, setMirrors] = useState([]);
  const [total, setTotal]     = useState(null);
  const [error, setError]     = useState('');
  const [page, setPage]       = useState(1);

  const [filterName, setFilterName]       = useState('');
  const [filterBase, setFilterBase]       = useState('');
  const qName = useDebounce(filterName);
  const qBase = useDebounce(filterBase);

  const { currentUser } = useAuth();
  const isAdmin = !!currentUser?.is_admin;

  // modals: { type: 'create'|'edit'|'copy'|'update'|'rebuildbuildenv'|'delete', mirror? }
  const [modal, setModal] = useState(null);
  const [ctxMenu, setCtxMenu] = useState(null);

  const load = useSerialLoad(async (pg = page) => {
    setError('');
    try {
      const data = await fetchMirrors({ mirror: name, q: qName, q_basemirror: qBase, page: pg, page_size: PAGE_SIZE });
      setMirrors(data.results ?? []);
      setTotal(data.total_result_count ?? 0);
    } catch (e) { setError(e.message); setTotal(-1); }
  });

  useEffect(() => { load(page); }, [page, name]);

  const prevRef = useRef({ qName, qBase });
  useEffect(() => {
    const p = prevRef.current;
    if (p.qName !== qName || p.qBase !== qBase) {
      prevRef.current = { qName, qBase };
      if (page === 1) load(1); else setPage(1);
    }
  }, [qName, qBase]);

  function closeModal(reload) { setModal(null); if (reload) load(page); }

  function onAction(type, mirror) {
    setCtxMenu(null);
    if (type === 'details') {
      navigate(`/mirror/${mirror.name}/${mirror.version}`);
    } else {
      setModal({ type, mirror });
    }
  }

  const totalPages = total > 0 ? Math.ceil(total / PAGE_SIZE) : 1;

  return (
    <div className="p-3">

      {/* ── Modals ── */}
      {modal?.type === 'create' && <MirrorForm defaultName={name} onClose={closeModal} />}
      {modal?.type === 'edit'   && <MirrorForm mirror={modal.mirror} onClose={closeModal} />}
      {modal?.type === 'copy'   && <MirrorForm copyFrom={modal.mirror} onClose={closeModal} />}
      {modal?.type === 'delete' && (
        <ConfirmModal
          title="Delete Mirror"
          body="The mirror will be deleted only if no project version is using it. This operation cannot be undone."
          onConfirm={() => deleteMirror(modal.mirror.name, modal.mirror.version)}
          onClose={closeModal}
        />
      )}
      {modal?.type === 'update' && (
        <ConfirmModal
          title="Update Mirror"
          body={`${modal.mirror.name}/${modal.mirror.version} will be updated from its source, in a new build. This can take a long time.`}
          onConfirm={() => updateMirror(modal.mirror.id)}
          onClose={closeModal}
        />
      )}
      {modal?.type === 'rebuildbuildenv' && (
        <ConfirmModal
          title="Rebuild Environments"
          body={`The build environments of ${modal.mirror.name}/${modal.mirror.version} will be rebuilt for all architectures, in a new build. The builds of the mirror wait until they are built.`}
          onConfirm={() => rebuildBuildEnvironments(modal.mirror.name, modal.mirror.version)}
          onClose={closeModal}
        />
      )}

      {ctxMenu && (
        <ContextMenu x={ctxMenu.x} y={ctxMenu.y} onClose={() => setCtxMenu(null)}>
          <MirrorMenuItems mirror={ctxMenu.m} isAdmin={isAdmin} details onAction={type => onAction(type, ctxMenu.m)} />
        </ContextMenu>
      )}

      <h1 className="mb-3 d-flex align-items-center gap-2" style={{ fontSize: 24, fontWeight: 500 }}>
        <i className="bi bi-folder-symlink" />
        Mirror {name}
      </h1>

      <Pagination page={page} totalPages={totalPages} total={total} pageSize={PAGE_SIZE}
                  onPageChange={setPage} label="versions" />

      <div>
        <table className="table table-sm table-hover align-middle mb-0" style={{ fontSize: 13 }}>
          <thead>
            <tr>
              <th style={{ ...TH, width: 44 }} title="Type">Type</th>
              <th style={{ ...TH, width: 44 }} title="External mirror">Ext</th>
              <th style={{ ...TH, width: 44 }} title="State">State</th>
              <th style={TH}>
                <input className="form-control form-control-sm"
                  placeholder="Version"
                  value={filterName} onChange={e => setFilterName(e.target.value)}
                  style={{ minWidth: 200 }} />
              </th>
              <th style={TH}>Components</th>
              <th style={TH}>Architectures</th>
              <th style={TH}>
                <input className="form-control form-control-sm"
                  placeholder="Basemirror"
                  value={filterBase} onChange={e => setFilterBase(e.target.value)}
                  style={{ minWidth: 140 }} />
              </th>
              <th style={TH}>Source URL</th>
              {/* Create button in header */}
              <th style={{ ...TH, textAlign: 'right' }}>
                <button className="btn btn-sm border-0 p-0" style={{ color: 'white', fontSize: 20, lineHeight: 1 }}
                  title="Add mirror version" onClick={() => setModal({ type: 'create' })}>
                  ⊕
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            {total === null && (
              <tr><td colSpan={9} className="text-center py-3 text-muted">Loading…</td></tr>
            )}
            {total === -1 && (
              <tr><td colSpan={9} className="text-center py-3 text-danger">Unable to load data ({error})</td></tr>
            )}
            {total === 0 && (
              <tr><td colSpan={9} className="text-center py-3 text-muted">No entries found</td></tr>
            )}

            {mirrors.map(m => (
              <tr key={m.id} style={{ cursor: 'pointer' }}
                onClick={e => { if (!e.target.closest('.dropdown')) navigate(`/mirror/${m.name}/${m.version}`); }}
                onContextMenu={e => { e.preventDefault(); setCtxMenu({ x: e.clientX, y: e.clientY, m }); }}>

                {/* Base mirror flag */}
                <td className="text-center">
                  {m.is_basemirror && <img src={debianLogo} alt="Debian" title="Debian Base Mirror" style={{ width: 16, height: 16 }} />}
                </td>

                {/* External mirror */}
                <td className="text-center">
                  {m.external_repo && <i className="bi bi-check-lg" title="External mirror" style={{ fontSize: 16 }} />}
                </td>

                {/* State icon */}
                <td className="text-center">
                  <i className={`bi ${mirrorIcon(m.state)}`} title={m.state} style={{ fontSize: 16 }} />
                </td>

                {/* Name / version / distribution / progress */}
                <td>
                  <strong>{m.version}</strong>
                  {m.name !== m.distribution && (
                    <span className="text-muted ms-2" style={{ float: 'right', marginRight: 10 }}>{m.distribution}</span>
                  )}
                  {m.progress != null && (m.state === 'updating' || m.state === 'publishing') && (
                    <span className="ms-2 text-muted" style={{ fontFamily: 'monospace', fontSize: 12 }}>
                      {Math.round(m.progress)}%
                    </span>
                  )}
                </td>

                {/* Components */}
                <td>{(m.components || '').split(',').join(' ')}</td>

                {/* Architectures */}
                <td>
                  {(m.architectures || []).join(', ')}
                  {m.with_sources   && <span className="text-muted">, sources</span>}
                  {m.with_installer && <span className="text-muted">, installer</span>}
                </td>

                {/* Basemirror */}
                <td onClick={e => {
                  e.stopPropagation();
                  if (m.basemirror_name) {
                    const [bn, bv] = m.basemirror_name.split('/');
                    navigate(`/mirror/${bn}/${bv}`);
                  }
                }}>
                  {m.basemirror_name && (
                    <span style={{ color: 'darkblue', cursor: 'pointer' }}>{m.basemirror_name}</span>
                  )}
                </td>

                {/* URL */}
                <td onClick={e => e.stopPropagation()}
                  style={{ userSelect: 'all', color: 'darkblue', fontFamily: 'monospace', fontSize: 12 }}>
                  {m.url}
                </td>

                {/* Actions */}
                <td className="text-end">
                  <div className="dropdown">
                    <button className="btn btn-sm btn-link p-0 text-secondary"
                      data-bs-toggle="dropdown" onClick={e => e.stopPropagation()}><i className="bi bi-three-dots-vertical" /></button>
                    <ul className="dropdown-menu dropdown-menu-end">
                      <MirrorMenuItems mirror={m} isAdmin={isAdmin} details onAction={type => onAction(type, m)} />
                    </ul>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

    </div>
  );
}
