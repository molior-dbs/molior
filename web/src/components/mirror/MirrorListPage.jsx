/**
 * MirrorListPage — the mirrors (mirror projects), like ProjectListPage for projects. The versions of a mirror are
 * on MirrorPage (/mirror/:name), a mirror version on MirrorDetailPage (/mirror/:name/:version).
 *
 * Columns: type (base mirror flag) · name · # versions · states · description · actions
 * Actions: Details
 * Header:  ⊕ Create button (new mirror)
 */
import React, { useState, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { fetchMirrorProjects } from '../../api/mirrors';
import MirrorForm from './MirrorForm';
import ContextMenu from '../common/ContextMenu';
import debianLogo from '../../assets/debian.svg';
import Pagination from '../common/Pagination';
import useDebounce from '../../lib/useDebounce';
import useSerialLoad from '../../lib/useSerialLoad';
import { mirrorIcon } from '../../lib/stateIcons';

const PRIMARY = '#571845';
const TH = { backgroundColor: PRIMARY, color: 'white' };
const PAGE_SIZE = 20;
// order of the state counts in the States column
const STATE_ORDER = ['error', 'init_error', 'updating', 'publishing', 'created', 'new', 'ready'];

function StateCounts({ states }) {
  const keys = Object.keys(states || {}).sort((a, b) => {
    const ia = STATE_ORDER.indexOf(a), ib = STATE_ORDER.indexOf(b);
    return (ia < 0 ? STATE_ORDER.length : ia) - (ib < 0 ? STATE_ORDER.length : ib);
  });
  return (
    <span className="d-inline-flex gap-3">
      {keys.map(state => (
        <span key={state} title={state} className="d-inline-flex align-items-center gap-1">
          <i className={`bi ${mirrorIcon(state)}`} style={{ fontSize: 14 }} />{states[state]}
        </span>
      ))}
    </span>
  );
}

export default function MirrorListPage() {
  const navigate = useNavigate();

  const [mirrors, setMirrors] = useState([]);
  const [total, setTotal]     = useState(null);
  const [error, setError]     = useState('');
  const [page, setPage]       = useState(1);
  const [filterName, setFilterName] = useState('');
  const qName = useDebounce(filterName);

  // modal: { type: 'create' }
  const [modal, setModal] = useState(null);
  const [ctxMenu, setCtxMenu] = useState(null);

  const load = useSerialLoad(async (pg = page) => {
    setError('');
    try {
      const data = await fetchMirrorProjects({ q: qName, page: pg, page_size: PAGE_SIZE });
      setMirrors(data.results ?? []);
      setTotal(data.total_result_count ?? 0);
    } catch (e) { setError(e.message); setTotal(-1); }
  });

  useEffect(() => { load(page); }, [page]);

  const prevFilterRef = useRef(qName);
  useEffect(() => {
    if (prevFilterRef.current !== qName) {
      prevFilterRef.current = qName;
      if (page === 1) load(1); else setPage(1);
    }
  }, [qName]);

  function closeModal(reload) { setModal(null); if (reload) load(page); }

  const totalPages = total > 0 ? Math.ceil(total / PAGE_SIZE) : 1;

  return (
    <div className="p-3">

      {modal?.type === 'create' && <MirrorForm onClose={closeModal} />}

      {ctxMenu && (
        <ContextMenu x={ctxMenu.x} y={ctxMenu.y} onClose={() => setCtxMenu(null)}>
          <li><button className="dropdown-item" onClick={() => { navigate(`/mirror/${ctxMenu.m.name}`); setCtxMenu(null); }}><i className="bi bi-list me-2" />Details</button></li>
        </ContextMenu>
      )}

      <h1 className="mb-3 d-flex align-items-center gap-2" style={{ fontSize: 24, fontWeight: 500 }}>
        <i className="bi bi-folder-symlink" />Mirrors
      </h1>

      <Pagination page={page} totalPages={totalPages} total={total} pageSize={PAGE_SIZE}
                  onPageChange={setPage} label="mirrors" />

      <div>
        <table className="table table-sm table-hover align-middle mb-0" style={{ fontSize: 13 }}>
          <thead>
            <tr>
              <th style={{ ...TH, width: 44 }} title="Type">Type</th>
              <th style={{ ...TH, minWidth: 220 }}>
                <input className="form-control form-control-sm"
                  placeholder="Name"
                  value={filterName} onChange={e => setFilterName(e.target.value)}
                  style={{ minWidth: 180 }} />
              </th>
              <th style={{ ...TH, textAlign: 'center', whiteSpace: 'nowrap' }}># Versions</th>
              <th style={{ ...TH, whiteSpace: 'nowrap' }}>States</th>
              <th style={{ ...TH, width: '100%' }}>Description</th>
              <th style={{ ...TH, textAlign: 'right' }}>
                <button className="btn btn-sm border-0 p-0" style={{ color: 'white', fontSize: 20, lineHeight: 1 }}
                  title="Add mirror" onClick={() => setModal({ type: 'create' })}>
                  ⊕
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            {total === null && (
              <tr><td colSpan={6} className="text-center py-3 text-muted">Loading…</td></tr>
            )}
            {total === -1 && (
              <tr><td colSpan={6} className="text-center py-3 text-danger">Unable to load data ({error})</td></tr>
            )}
            {total === 0 && (
              <tr><td colSpan={6} className="text-center py-3 text-muted">No entries found</td></tr>
            )}

            {mirrors.map(m => (
              <tr key={m.id} style={{ cursor: 'pointer' }}
                onClick={e => { if (!e.target.closest('.dropdown')) navigate(`/mirror/${m.name}`); }}
                onContextMenu={e => { e.preventDefault(); setCtxMenu({ x: e.clientX, y: e.clientY, m }); }}>

                {/* Base mirror flag: the mirror has base mirror versions */}
                <td className="text-center">
                  {m.basemirrors > 0 && <img src={debianLogo} alt="Debian" title="Debian Base Mirror" style={{ width: 16, height: 16 }} />}
                </td>

                <td><strong>{m.name}</strong></td>

                <td className="text-center">{m.versions}</td>

                <td style={{ whiteSpace: 'nowrap' }}><StateCounts states={m.states} /></td>

                <td className="text-muted">{m.description}</td>

                <td className="text-end">
                  <div className="dropdown">
                    <button className="btn btn-sm btn-link p-0 text-secondary"
                      data-bs-toggle="dropdown" onClick={e => e.stopPropagation()}><i className="bi bi-three-dots-vertical" /></button>
                    <ul className="dropdown-menu dropdown-menu-end">
                      <li>
                        <button className="dropdown-item" onClick={() => navigate(`/mirror/${m.name}`)}>
                          <i className="bi bi-list me-2" />Details
                        </button>
                      </li>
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
