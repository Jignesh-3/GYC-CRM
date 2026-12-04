// frontend/auth-guard.js

const AUTH_API_BASE = `${window.location.origin}/api/v1/auth`;

/**
 * Verifies the active HttpOnly session cookie with the backend
 * and enforces role-based portal access.
 */
async function requireAuth(allowedRoles = []) {
  try {
    const res = await fetch(`${AUTH_API_BASE}/me`, {
      method: 'GET',
      credentials: 'include',
    });

    if (!res.ok) {
      localStorage.removeItem('user_role');
      localStorage.removeItem('gyc_role');
      window.location.href = '/login.html';
      return null;
    }

    const user = await res.json();
    const role = (user.role || '').toUpperCase();
    const normalizedAllowed = allowedRoles.map((r) => r.toUpperCase());

    // Sync UI hint in localStorage for non-sensitive rendering
    localStorage.setItem('user_role', role);

    // Enforce role authorization if specific roles are required
    if (normalizedAllowed.length > 0 && !normalizedAllowed.includes(role)) {
      alert('Access Denied: You do not have permission to view this portal.');

      if (role === 'CREATOR') window.location.href = '/creator/dashboard.html';
      else if (role === 'BRAND' || role === 'BRAND_ADMIN') window.location.href = '/brand/dashboard.html';
      else window.location.href = '/admin/dashboard.html';
      return null;
    }

    return user;
  } catch (err) {
    console.error('[AuthGuard] Session check failed:', err);
    window.location.href = '/login.html';
    return null;
  }
}

/**
 * Clears the server-side HttpOnly session cookie and local UI state.
 */
async function logoutUser() {
  try {
    await fetch(`${AUTH_API_BASE}/logout`, {
      method: 'POST',
      credentials: 'include',
    });
  } catch (err) {
    console.error('[AuthGuard] Logout request failed:', err);
  } finally {
    localStorage.clear();
    window.location.href = '/login.html';
  }
}

/**
 * Authenticated fetch helper using HttpOnly cookies (no Bearer header).
 */
function authFetch(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (!(options.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }

  return fetch(url, {
    ...options,
    credentials: 'include',
    headers,
  });
}