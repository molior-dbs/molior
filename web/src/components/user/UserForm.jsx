/**
 * UserForm — port of UserDialogComponent + user-form.html.
 *
 * Props:
 *   user      object|null   if set → edit mode
 *   onClose   fn(reload)
 *
 * An external user (is_external) logs in through the auth proxy: no password in molior, the name comes from the
 * auth proxy (read only). A user who is not an admin can only change the own name.
 */
import React, { useState } from 'react';
import { createUser, editUser } from '../../api/users';
import { useAuth } from '../../context/AuthContext';
import { rules, fieldClass } from '../../lib/validate';

export default function UserForm({ user, onClose }) {
  const { currentUser } = useAuth();
  const isEdit = !!user;
  const isExternal = !!user?.is_external;
  const canAdmin = !!currentUser?.is_admin;

  const [username,  setUsername]  = useState(user?.username  ?? '');
  const [firstname, setFirstname] = useState(user?.firstname ?? '');
  const [lastname,  setLastname]  = useState(user?.lastname  ?? '');
  const [email,     setEmail]     = useState(user?.email     ?? '');
  const [password,  setPassword]  = useState('');
  const [password2, setPassword2] = useState('');
  const [isAdmin,   setIsAdmin]   = useState(user?.is_admin  ?? false);
  const [busy,      setBusy]      = useState(false);
  const [error,     setError]     = useState('');

  const [touched, setTouched] = useState({});
  const touch = f => setTouched(t => ({ ...t, [f]: true }));

  const errors = {
    username:  isEdit ? '' : rules.name(username),
    firstname: isExternal ? '' : rules.required(firstname),
    lastname:  isExternal ? '' : rules.required(lastname),
    email:     canAdmin ? rules.email(email) : '',
    password:  canAdmin && !isExternal ? rules.password(password, isEdit) : '',
    password2: canAdmin && !isExternal ? rules.passwordConfirm(password2, password) : '',
  };
  const canSave = Object.values(errors).every(e => !e);

  async function save() {
    setBusy(true); setError('');
    const names = isExternal ? {} : { firstname: firstname.trim(), lastname: lastname.trim() };
    try {
      if (isEdit) {
        await editUser(user.id, canAdmin
          ? { ...names, email: email.trim(), password: password || undefined, is_admin: isAdmin }
          : names);
      } else {
        await createUser({ name: username.trim(), ...names, email: email.trim(), password, is_admin: isAdmin });
      }
      onClose(true);
    } catch (e) { setError(e.message); setBusy(false); }
  }

  function field(name, label, value, setValue, props = {}) {
    return (
      <div className="mb-3">
        <label className="form-label fw-semibold">{label}</label>
        <input className={fieldClass(touched[name] && errors[name])}
               value={value} autoComplete="new-password"
               onChange={e => setValue(e.target.value)}
               onBlur={() => touch(name)} {...props} />
        {touched[name] && errors[name] && <div className="invalid-feedback">{errors[name]}</div>}
      </div>
    );
  }

  return (
    <div className="modal fade show d-block" tabIndex="-1"
         style={{ backgroundColor: 'rgba(0,0,0,.4)' }}>
      <div className="modal-dialog modal-dialog-centered">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title d-flex align-items-center gap-2">
              <i className="bi bi-person" />
              {isEdit ? `Edit User: ${user.username}` : 'Create User'}
            </h5>
            <button className="btn-close" onClick={() => onClose(false)} disabled={busy} />
          </div>

          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}

            {/* Username (create only) */}
            {!isEdit && field('username', 'Username', username, setUsername, { autoFocus: true })}

            {/* Name (read only for external users: from the auth proxy) */}
            <div className="row">
              <div className="col">
                {field('firstname', 'First Name', firstname, setFirstname,
                       { autoFocus: isEdit && !isExternal, readOnly: isExternal })}
              </div>
              <div className="col">
                {field('lastname', 'Last Name', lastname, setLastname, { readOnly: isExternal })}
              </div>
            </div>
            {isExternal && <div className="form-text mt-n2 mb-3">The name comes from the auth proxy.</div>}

            {canAdmin && <>
              {/* Email */}
              {field('email', 'Email', email, setEmail, { type: 'email' })}

              {/* Administrator */}
              <div className="mb-3 form-check">
                <input className="form-check-input" type="checkbox" id="isAdmin"
                       checked={isAdmin} onChange={e => setIsAdmin(e.target.checked)} />
                <label className="form-check-label fw-semibold" htmlFor="isAdmin">Administrator</label>
              </div>

              {/* Password (not for external users) */}
              {!isExternal && <>
                {field('password', isEdit ? 'Change Password (or leave empty)' : 'Set Password',
                       password, setPassword, { type: 'password' })}
                {field('password2', 'Confirm Password', password2, setPassword2, { type: 'password' })}
              </>}
            </>}
          </div>

          <div className="modal-footer">
            <button className="btn btn-secondary" onClick={() => onClose(false)} disabled={busy}>Cancel</button>
            <button className="btn btn-primary" onClick={save} disabled={busy || !canSave}>
              {busy && <span className="spinner-border spinner-border-sm me-2" />}Ok
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
