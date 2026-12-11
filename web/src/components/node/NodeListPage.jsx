/**
 * NodeListPage — the Kubernetes nodes of molior (1.4: the build hosts): the control-plane nodes, the nodes of the
 * build queues (builder.<arch>.nodeLabel) and the nodes of the molior and aptly pods. Below each node its molior and
 * aptly pods, then its build pods (pending or running) with a link to the build, each with its requests and limits.
 * CPU and memory usage come from metrics-server; without it only the capacity, requests and limits are shown.
 *
 * Refreshed every 10 seconds.
 */
import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { fetchNodes } from '../../api/admin';
import { buildIcon } from '../../lib/buildUtils';

const PRIMARY = '#571845';
const TH = { backgroundColor: PRIMARY, color: 'white', whiteSpace: 'nowrap' };
const REFRESH_MS = 10000;
const COLUMNS = 10;

const GB = 1024 * 1024 * 1024;

function gb(bytes) {
  return (bytes / GB).toFixed(1);
}

// "438 MB", "1.2 GB"
function mem(bytes) {
  return bytes < GB ? `${Math.round(bytes / (1024 * 1024))} MB` : `${gb(bytes)} GB`;
}

function cores(value) {
  return value < 10 ? value.toFixed(2) : value.toFixed(1);
}

// "126d 3h", "5h 03m", "12m" since the ISO date
function age(iso) {
  if (!iso) return '';
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
  return `${m}m`;
}

// used / total with a bar; total only without usage
function Usage({ used, total, format, unit }) {
  if (total == null) return <span className="text-muted">—</span>;
  if (used == null) return <span style={{ whiteSpace: 'nowrap' }}>{format(total)} {unit}</span>;
  const perc = Math.min(100, (used / total) * 100);
  const color = perc > 90 ? 'bg-danger' : perc > 70 ? 'bg-warning' : 'bg-success';
  return (
    <div style={{ minWidth: 110 }} title={`${perc.toFixed(0)}%`}>
      <div style={{ whiteSpace: 'nowrap' }}>{format(used)} / {format(total)} {unit}</div>
      <div className="progress" style={{ height: 4 }}>
        <div className={`progress-bar ${color}`} style={{ width: `${perc}%` }} />
      </div>
    </div>
  );
}

function StateBadge({ state }) {
  const cls = state === 'ready' ? 'bg-success' : state === 'cordoned' ? 'bg-warning text-dark' : 'bg-danger';
  return <span className={`badge ${cls}`}>{state}</span>;
}

function Role({ node }) {
  const parts = [];
  if (node.control_plane) parts.push('control-plane');
  if (node.queues?.length) parts.push(`builds ${node.queues.join(', ')}`);
  return <span style={{ whiteSpace: 'nowrap' }}>{parts.join(' · ')}</span>;
}

// usage of a pod (with a bar if it has a limit), below it its request and limit ("no limit" without one)
function PodUsage({ used, request, limit, format }) {
  const perc = used != null && limit ? Math.min(100, (used / limit) * 100) : null;
  const color = perc > 90 ? 'bg-danger' : perc > 70 ? 'bg-warning' : 'bg-success';
  const parts = [];
  if (request != null) parts.push(`req ${format(request)}`);
  parts.push(limit != null ? `limit ${format(limit)}` : 'no limit');
  return (
    <div style={{ minWidth: 110, whiteSpace: 'nowrap' }}>
      {used != null && <div>{format(used)}</div>}
      {perc != null && (
        <div className="progress" style={{ height: 4 }} title={`${perc.toFixed(0)}% of the limit`}>
          <div className={`progress-bar ${color}`} style={{ width: `${perc}%` }} />
        </div>
      )}
      <div className="text-muted" style={{ fontSize: 11 }}>{parts.join(' · ')}</div>
    </div>
  );
}

// a molior or aptly pod (pod.app) or a build pod (pod.build_id)
function PodRow({ pod }) {
  return (
    <tr style={{ backgroundColor: '#f8f9fa', fontSize: 12 }}>
      <td />
      <td colSpan={3} style={{ paddingLeft: 24 }}>
        {pod.app
          ? <><i className="bi bi-box me-2" /><strong>{pod.app}</strong></>
          : <i className={`bi ${buildIcon(pod.buildstate)} me-2`} />}
        {pod.build_id
          ? <Link to={`/build/${pod.build_id}`} style={{ color: PRIMARY }}>
              {pod.sourcename ? `${pod.sourcename} ${pod.version || ''}` : `build ${pod.build_id}`}
              {pod.architecture && ` [${pod.architecture}]`}
            </Link>
          : !pod.app && pod.name}
        {pod.phase !== 'Running' && <span className="text-muted ms-2">({pod.phase.toLowerCase()})</span>}
      </td>
      <td>
        <PodUsage used={pod.cpu_used} request={pod.cpu_request} limit={pod.cpu_limit}
                  format={v => `${cores(v)} cores`} />
      </td>
      <td><PodUsage used={pod.ram_used} request={pod.ram_request} limit={pod.ram_limit} format={mem} /></td>
      <td colSpan={3} className="text-muted" style={{ fontFamily: 'monospace' }}>{pod.name}</td>
      <td style={{ whiteSpace: 'nowrap' }}>{age(pod.started)}</td>
    </tr>
  );
}

export default function NodeListPage() {
  const [nodes, setNodes] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const load = () => fetchNodes()
      .then(data => { if (active) { setNodes(data.results ?? []); setError(''); } })
      .catch(e => { if (active) setError(e.message); });
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => { active = false; clearInterval(timer); };
  }, []);

  return (
    <div className="p-3">
      <h1 className="mb-3 d-flex align-items-center gap-2" style={{ fontSize: 24, fontWeight: 500 }}>
        <i className="bi bi-cpu" />Nodes
      </h1>

      <table className="table table-sm align-middle mb-0" style={{ fontSize: 13 }}>
        <thead>
          <tr>
            <th style={{ ...TH, width: 60 }}>Arch</th>
            <th style={TH}>Name</th>
            <th style={TH}>State</th>
            <th style={TH}>Role</th>
            <th style={TH}>CPU</th>
            <th style={TH}>Memory</th>
            <th style={TH}>Disk</th>
            <th style={TH}>Kubernetes</th>
            <th style={TH}>OS / Kernel</th>
            <th style={TH}>Age</th>
          </tr>
        </thead>
        <tbody>
          {nodes === null && !error && (
            <tr><td colSpan={COLUMNS} className="text-center py-3 text-muted">Loading…</td></tr>
          )}
          {error && (
            <tr><td colSpan={COLUMNS} className="text-center py-3 text-danger">Unable to load data ({error})</td></tr>
          )}
          {nodes?.length === 0 && (
            <tr><td colSpan={COLUMNS} className="text-center py-3 text-muted">No nodes found</td></tr>
          )}
          {nodes?.map(node => (
            <React.Fragment key={node.id}>
              <tr>
                <td>{node.arch}</td>
                <td>
                  <strong>{node.name}</strong>
                  {node.ip && <div className="text-muted" style={{ fontSize: 11 }}>{node.ip}</div>}
                </td>
                <td><StateBadge state={node.state} /></td>
                <td><Role node={node} /></td>
                <td><Usage used={node.cpu_used} total={node.cpu_cores} format={cores} unit="cores" /></td>
                <td><Usage used={node.ram_used} total={node.ram_total} format={gb} unit="GB" /></td>
                <td style={{ whiteSpace: 'nowrap' }}>{node.disk_total != null ? `${gb(node.disk_total)} GB` : ''}</td>
                <td style={{ whiteSpace: 'nowrap' }}>
                  {node.kubelet_version}
                  <div className="text-muted" style={{ fontSize: 11 }}>{node.container_runtime}</div>
                </td>
                <td>
                  {node.os_image}
                  <div className="text-muted" style={{ fontSize: 11 }}>{node.kernel_version}</div>
                </td>
                <td style={{ whiteSpace: 'nowrap' }}>{age(node.created)}</td>
              </tr>
              {node.services?.map(pod => <PodRow key={pod.name} pod={pod} />)}
              {node.pods?.map(pod => <PodRow key={pod.name} pod={pod} />)}
            </React.Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}
