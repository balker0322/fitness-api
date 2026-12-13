async function req(path, options = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = data.detail || `Request failed (${res.status})`;
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return data;
}

function qs(params) {
  const clean = Object.fromEntries(
    Object.entries(params).filter(([, v]) => v !== '' && v != null),
  );
  const s = new URLSearchParams(clean).toString();
  return s ? `?${s}` : '';
}

const json = (body) => ({ body: JSON.stringify(body) });

export const api = {
  me: () => req('/api/me'),
  login: (email, password) => req('/api/auth/login', { method: 'POST', ...json({ email, password }) }),
  register: (email, password) => req('/api/auth/register', { method: 'POST', ...json({ email, password }) }),
  logout: () => req('/api/auth/logout', { method: 'POST' }),
  setDefaultProvider: (provider) =>
    req('/api/me/default-provider', { method: 'PATCH', ...json({ provider }) }),
  regenerateToken: () => req('/api/me/mcp-token/regenerate', { method: 'POST' }),
  revokeToken: () => req('/api/me/mcp-token', { method: 'DELETE' }),

  capabilities: () => req('/api/data/capabilities'),
  profiles: () => req('/api/data/profiles'),
  activities: (params = {}) => req(`/api/data/activities${qs(params)}`),
  workouts: () => req('/api/data/workouts'),
  createWorkout: (payload) => req('/api/data/workouts', { method: 'POST', ...json(payload) }),
  scheduleWorkout: (id, date) =>
    req(`/api/data/workouts/${encodeURIComponent(id)}/schedule`, { method: 'POST', ...json({ date }) }),
  deleteWorkout: (id) => req(`/api/data/workouts/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  schedule: (params = {}) => req(`/api/data/schedule${qs(params)}`),

  corosOauthStart: (region) =>
    req('/api/connections/coros/oauth/start', { method: 'POST', ...json({ region }) }),
  connectGarmin: (email, password) =>
    req('/api/connections/garmin', { method: 'POST', ...json({ email, password }) }),
  connectCoros: (email, password) =>
    req('/api/connections/coros', { method: 'POST', ...json({ email, password }) }),
  disconnect: (provider) => req(`/api/connections/${provider}`, { method: 'DELETE' }),
};

export const SPORTS = [
  'running',
  'cycling',
  'trail_running',
  'swimming',
  'strength',
  'walking',
  'hiking',
  'other',
];

export function sportLabel(sport) {
  return (sport || 'other').replace(/_/g, ' ');
}

export function isoDaysFromNow(days) {
  const d = new Date();
  d.setDate(d.getDate() + days);
  return d.toISOString().slice(0, 10);
}
