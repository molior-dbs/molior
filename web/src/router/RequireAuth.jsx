/**
 * RequireAuth — React equivalent of Angular's AuthGuard.
 *
 * Wraps any route that needs a logged-in user.
 * Redirects to /login?returnUrl=<current path> if the user is not authenticated,
 * mirroring the Angular AuthGuard behaviour exactly.
 *
 * Admin-only routes pass requireAdmin={true}; the guard then checks
 * currentUser.is_admin (populated from GET /api/userinfo after login).
 *
 * Maintenance mode: a non-admin is sent to /maintenance (as the 1.4 AuthGuard did).
 * The mode is read from GET /api/status on every page change of a non-admin.
 *
 * Usage in the router:
 *
 *   <Route path="/builds" element={
 *     <RequireAuth><BuildList /></RequireAuth>
 *   } />
 *
 *   <Route path="/admin" element={
 *     <RequireAuth requireAdmin><AdminPage /></RequireAuth>
 *   } />
 */
import React, { useEffect, useState } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { fetchStatus } from '../api/admin';

export default function RequireAuth({ children, requireAdmin = false }) {
  const { currentUser, authReady } = useAuth();
  const location = useLocation();
  // null: not known yet (the first check of a non-admin is waited for, later checks keep the last value)
  const [maintenance, setMaintenance] = useState(null);
  const checkMaintenance = authReady && currentUser && !currentUser.is_admin;

  useEffect(() => {
    if (!checkMaintenance) return;
    let active = true;
    fetchStatus()
      .then(data => { if (active) setMaintenance(!!data?.maintenance_mode); })
      .catch(() => { if (active) setMaintenance(false); });
    return () => { active = false; };
  }, [checkMaintenance, location.pathname]);

  // Wait for session verification before rendering anything.
  if (!authReady) return null;

  if (!currentUser) {
    // Not logged in → redirect to login, preserving the intended destination
    return (
      <Navigate
        to={`/login?returnUrl=${encodeURIComponent(location.pathname + location.search)}`}
        replace
      />
    );
  }

  if (checkMaintenance) {
    if (maintenance === null) return null;
    if (maintenance) return <Navigate to="/maintenance" replace />;
  }

  if (requireAdmin && !currentUser.is_admin) {
    // Logged in but not admin → redirect to unauthorized (or home)
    return <Navigate to="/builds" replace />;
  }

  return children;
}
