/**
 * MirrorMenuItems — the actions of a mirror, the same in the mirror list (row menu and right click) and on the
 * mirror page.
 *
 * Props: mirror, isAdmin, onAction(type) with type 'details'|'edit'|'copy'|'update'|'rebuildbuildenv'|'delete',
 *        details (show Details, not on the mirror page itself)
 */
import React from 'react';
import { canUpdateMirror } from '../../api/mirrors';

export default function MirrorMenuItems({ mirror, isAdmin, onAction, details = false }) {
  const item = (type, icon, label, className = '') => (
    <li>
      <button className={`dropdown-item ${className}`.trim()} onClick={() => onAction(type)}>
        <i className={`bi ${icon} me-2`} />{label}
      </button>
    </li>
  );
  return (
    <>
      {details && item('details', 'bi-list', 'Details')}
      {item('edit', 'bi-pencil', 'Edit')}
      {item('copy', 'bi-copy', 'Copy')}
      {canUpdateMirror(mirror) && item('update', 'bi-arrow-clockwise', 'Update')}
      {isAdmin && mirror.is_basemirror && item('rebuildbuildenv', 'bi-hammer', 'Rebuild Build Environments')}
      {item('delete', 'bi-trash', 'Delete', 'text-danger')}
    </>
  );
}
