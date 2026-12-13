import React, { useCallback, useEffect, useState } from 'react';
import { api } from './api.js';
import {
  OverviewPage, ActivitiesPage, WorkoutsPage, SchedulePage, AccountsPage, SettingsPage,
} from './pages.jsx';

function Icon({ children }) {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {children}
    </svg>
  );
}

const NAV = [
  {
    id: 'overview', label: 'Overview',
    icon: <Icon><rect x="3" y="3" width="7" height="7" rx="1" /><rect x="14" y="3" width="7" height="7" rx="1" /><rect x="3" y="14" width="7" height="7" rx="1" /><rect x="14" y="14" width="7" height="7" rx="1" /></Icon>,
  },
  {
    id: 'activities', label: 'Activities',
    icon: <Icon><polyline points="22 12 18 12 15 21 9 3 6 12 2 12" /></Icon>,
  },
  {
    id: 'workouts', label: 'Workouts',
    icon: <Icon><polygon points="12 2 2 7 12 12 22 7 12 2" /><polyline points="2 17 12 22 22 17" /><polyline points="2 12 12 17 22 12" /></Icon>,
  },
  {
    id: 'schedule', label: 'Schedule',
    icon: <Icon><rect x="3" y="4" width="18" height="18" rx="2" /><line x1="16" y1="2" x2="16" y2="6" /><line x1="8" y1="2" x2="8" y2="6" /><line x1="3" y1="10" x2="21" y2="10" /></Icon>,
  },
  {
    id: 'accounts', label: 'Accounts',
    icon: <Icon><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" /><circle cx="12" cy="7" r="4" /></Icon>,
  },
  {
    id: 'settings', label: 'Settings',
    icon: <Icon><line x1="4" y1="21" x2="4" y2="14" /><line x1="4" y1="10" x2="4" y2="3" /><line x1="12" y1="21" x2="12" y2="12" /><line x1="12" y1="8" x2="12" y2="3" /><line x1="20" y1="21" x2="20" y2="16" /><line x1="20" y1="12" x2="20" y2="3" /><line x1="1" y1="14" x2="7" y2="14" /><line x1="9" y1="8" x2="15" y2="8" /><line x1="17" y1="16" x2="23" y2="16" /></Icon>,
  },
];

function AuthPage({ onAuthed }) {
  const [mode, setMode] = useState('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  async function submit(e) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const me = mode === 'login' ? await api.login(email, password) : await api.register(email, password);
      onAuthed(me);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-wrap">
      <div className="card auth-card">
        <h1>mink-web</h1>
        <p className="muted" style={{ margin: 0 }}>
          One place for your training accounts and workouts.
        </p>
        <div className="auth-tabs">
          <button type="button" className={mode === 'login' ? 'active' : ''} onClick={() => setMode('login')}>Sign in</button>
          <button type="button" className={mode === 'register' ? 'active' : ''} onClick={() => setMode('register')}>Create account</button>
        </div>
        {error ? <div className="alert" style={{ marginBottom: 14 }}>{String(error.message || error)}</div> : null}
        <form className="auth-form" onSubmit={submit}>
          <div className="field">
            <label htmlFor="email">Email</label>
            <input id="email" type="email" required autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="password">Password</label>
            <input
              id="password" type="password" required
              autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
              value={password} onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          <button className="btn primary" type="submit" disabled={busy}>
            {mode === 'login' ? 'Sign in' : 'Create account'}
          </button>
        </form>
      </div>
    </div>
  );
}

export default function App() {
  const [me, setMe] = useState(null);
  const [loading, setLoading] = useState(true);
  const [view, setView] = useState('overview');

  const reloadMe = useCallback(async () => {
    try {
      setMe(await api.me());
    } catch {
      setMe(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { reloadMe(); }, [reloadMe]);

  async function logout() {
    try { await api.logout(); } catch { /* already signed out */ }
    setMe(null);
  }

  if (loading) {
    return <div className="auth-wrap"><p className="muted">Loading…</p></div>;
  }
  if (!me) return <AuthPage onAuthed={setMe} />;

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand"><img className="brand-logo" src="/assets/logos/mink.png" alt="mink logo" />mink</div>
        {NAV.map((item) => (
          <button
            key={item.id}
            className={`nav-item ${view === item.id ? 'active' : ''}`}
            onClick={() => setView(item.id)}
          >
            {item.icon}
            {item.label}
          </button>
        ))}
        <div className="sidebar-foot">
          <div className="email" title={me.email}>{me.email}</div>
          <button className="btn sm" onClick={logout}>Sign out</button>
        </div>
      </aside>
      <main className="main">
        {view === 'overview' && <OverviewPage me={me} />}
        {view === 'activities' && <ActivitiesPage />}
        {view === 'workouts' && <WorkoutsPage reloadMe={reloadMe} />}
        {view === 'schedule' && <SchedulePage />}
        {view === 'accounts' && <AccountsPage me={me} reloadMe={reloadMe} />}
        {view === 'settings' && <SettingsPage me={me} reloadMe={reloadMe} />}
      </main>
    </div>
  );
}
