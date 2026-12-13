import React, { useCallback, useEffect, useState } from 'react';
import { api, SPORTS, sportLabel, isoDaysFromNow } from './api.js';

export const PROVIDER_NAMES = { coros: 'COROS', garmin: 'Garmin' };
export const providerName = (p) => PROVIDER_NAMES[p] || p;

/* ---------------- shared bits ---------------- */

export function PageHead({ title, sub }) {
  return (
    <div className="page-head">
      <h1>{title}</h1>
      {sub ? <p>{sub}</p> : null}
    </div>
  );
}

export function ErrorBox({ error }) {
  if (!error) return null;
  return <div className="alert" role="alert">{String(error.message || error)}</div>;
}

export function Loading({ label = 'Loading…' }) {
  return <p className="muted">{label}</p>;
}

export function Empty({ children }) {
  return <div className="empty">{children}</div>;
}

export function useLoader(loader, deps = []) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);
  const run = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await loader());
    } catch (e) {
      setError(e);
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(() => { run(); }, [run]);
  return { data, error, loading, reload: run, setData };
}

/* ---------------- overview ---------------- */

export function OverviewPage({ me }) {
  const caps = useLoader(() => api.capabilities());
  const recent = useLoader(() => api.activities({ page: 1, size: 5 }));
  const schedule = useLoader(() => api.schedule({}));
  const capabilities = caps.data?.capabilities;
  const authorization = caps.data?.authorization;

  return (
    <div className="stack">
      <PageHead
        title="Overview"
        sub="Everything from your connected accounts, in one place."
      />
      <ErrorBox error={caps.error || recent.error} />
      <div className="grid grid-3">
        <div className="card">
          <div className="stat-num">{me.connections.length}</div>
          <div className="stat-label">Connected accounts</div>
        </div>
        <div className="card">
          <div className="stat-num" style={{ textTransform: 'capitalize' }}>
            {authorization || '…'}
          </div>
          <div className="stat-label">Authorization</div>
        </div>
        <div className="card">
          <div className="stat-num">{providerName(me.defaultProvider) || '—'}</div>
          <div className="stat-label">Default account (for new workouts)</div>
        </div>
      </div>

      <div className="grid grid-2">
        <section className="card">
          <h3 style={{ marginTop: 0 }}>Accounts</h3>
          {me.connections.length === 0 ? (
            <p className="muted">No accounts connected yet. Add one from the Accounts page.</p>
          ) : (
            <div className="stack" style={{ gap: 10 }}>
              {me.connections.map((c) => (
                <div key={c.provider} style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'center' }}>
                  <div>
                    <div className="title-sm">{providerName(c.provider)}</div>
                    <div className="muted small">{c.email || 'Connected account'}</div>
                  </div>
                  <span className={`badge ${c.status === 'connected' ? 'ok' : 'warn'}`}>
                    <span className={`dot ${c.status === 'connected' ? 'ok' : 'warn'}`} />
                    {c.status}
                  </span>
                </div>
              ))}
            </div>
          )}
          {capabilities && !capabilities.schedule.list ? (
            <p className="muted small" style={{ marginTop: 12 }}>
              Schedule reading isn’t available for your connected accounts.
            </p>
          ) : null}
        </section>

        <section className="card">
          <h3 style={{ marginTop: 0 }}>Upcoming schedule</h3>
          {schedule.loading ? <Loading /> : schedule.error ? (
            <ErrorBox error={schedule.error} />
          ) : !schedule.data?.available ? (
            <p className="muted">Schedule reading isn’t available for your connected accounts.</p>
          ) : schedule.data.schedule.length === 0 ? (
            <p className="muted">Nothing scheduled in the next two weeks.</p>
          ) : (
            <div className="stack" style={{ gap: 8 }}>
              {schedule.data.schedule.slice(0, 6).map((s, i) => (
                <div key={s.id || i} style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                  <span>{s.title || 'Scheduled workout'}</span>
                  <span className="muted">{s.date}</span>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      <section className="card">
        <h3 style={{ marginTop: 0 }}>Recent activities</h3>
        {recent.loading ? <Loading /> : recent.data?.activities?.length ? (
          <table>
            <thead><tr><th>Activity</th><th>Sport</th><th>Date</th></tr></thead>
            <tbody>
              {recent.data.activities.map((a) => (
                <tr key={a.id}>
                  <td className="title-sm">{a.title}</td>
                  <td><span className="badge">{sportLabel(a.sport)}</span></td>
                  <td className="muted">{(a.date || '').slice(0, 10)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="muted">No activities yet.</p>
        )}
      </section>
    </div>
  );
}

/* ---------------- activities ---------------- */

export function ActivitiesPage() {
  const [page, setPage] = useState(1);
  const [sport, setSport] = useState('');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const size = 20;
  const { data, error, loading } = useLoader(
    () => api.activities({ page, size, sport, start_date: startDate, end_date: endDate }),
    [page, sport, startDate, endDate],
  );
  const total = data?.count ?? 0;
  const pages = Math.max(1, Math.ceil(total / size));

  return (
    <div className="stack">
      <PageHead title="Activities" sub="Recorded workouts merged across all your connected accounts, newest first." />
      <div className="card">
        <div className="form-row">
          <div className="field">
            <label htmlFor="sport">Sport</label>
            <select id="sport" value={sport} onChange={(e) => { setSport(e.target.value); setPage(1); }}>
              <option value="">All sports</option>
              {SPORTS.map((s) => <option key={s} value={s}>{sportLabel(s)}</option>)}
            </select>
          </div>
          <div className="field">
            <label htmlFor="from">From</label>
            <input id="from" type="date" value={startDate} onChange={(e) => { setStartDate(e.target.value); setPage(1); }} />
          </div>
          <div className="field">
            <label htmlFor="to">To</label>
            <input id="to" type="date" value={endDate} onChange={(e) => { setEndDate(e.target.value); setPage(1); }} />
          </div>
        </div>
      </div>
      <ErrorBox error={error} />
      {loading ? <Loading /> : data?.activities?.length ? (
        <section className="card" style={{ padding: 8 }}>
          <table>
            <thead><tr><th>Activity</th><th>Sport</th><th>Date</th></tr></thead>
            <tbody>
              {data.activities.map((a) => (
                <tr key={a.id}>
                  <td className="title-sm">{a.title}</td>
                  <td><span className="badge">{sportLabel(a.sport)}</span></td>
                  <td className="muted">{(a.date || '').slice(0, 16)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : (
        <Empty>No activities match. Connect an account or widen the filters.</Empty>
      )}
      <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
        <button className="btn sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</button>
        <span className="muted small">Page {page} of {pages} · {total} activities</span>
        <button className="btn sm" disabled={page >= pages} onClick={() => setPage(page + 1)}>Next</button>
      </div>
    </div>
  );
}

/* ---------------- workouts ---------------- */

export function WorkoutsPage({ reloadMe }) {
  const { data, error, loading, reload } = useLoader(() => api.workouts());
  const [form, setForm] = useState({ name: '', sport: 'running', minutes: 30, intensity: 'active', date: '' });
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState(null);
  const [scheduleDates, setScheduleDates] = useState({});

  async function act(fn) {
    setBusy(true);
    setFormError(null);
    try {
      await fn();
      await reload();
    } catch (e) {
      setFormError(e);
    } finally {
      setBusy(false);
    }
  }

  function create(e) {
    e.preventDefault();
    act(() => api.createWorkout({
      name: form.name,
      sport: form.sport,
      segments: [{
        name: 'Main',
        steps: [{
          kind: 'duration',
          duration_seconds: Number(form.minutes) * 60,
          intensity: form.intensity,
        }],
      }],
      ...(form.date ? { date: form.date } : {}),
    })).then(() => setForm({ ...form, name: '' }));
  }

  return (
    <div className="stack">
      <PageHead title="Workouts" sub="Saved workout templates from all connected accounts. Place one on the schedule to plan it." />
      <ErrorBox error={error || formError} />
      <section className="card">
        <h3 style={{ marginTop: 0 }}>New workout</h3>
        <form onSubmit={create}>
          <div className="form-row">
            <div className="field" style={{ flex: '2 1 220px' }}>
              <label htmlFor="wname">Name</label>
              <input id="wname" required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="Easy run" />
            </div>
            <div className="field">
              <label htmlFor="wsport">Sport</label>
              <select id="wsport" value={form.sport} onChange={(e) => setForm({ ...form, sport: e.target.value })}>
                {SPORTS.map((s) => <option key={s} value={s}>{sportLabel(s)}</option>)}
              </select>
            </div>
            <div className="field">
              <label htmlFor="wmin">Minutes</label>
              <input id="wmin" type="number" min="1" required value={form.minutes} onChange={(e) => setForm({ ...form, minutes: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="wdate">Schedule date (optional)</label>
              <input id="wdate" type="date" value={form.date} onChange={(e) => setForm({ ...form, date: e.target.value })} />
            </div>
            <button className="btn primary" type="submit" disabled={busy}>Create</button>
          </div>
          <p className="muted small" style={{ marginBottom: 0 }}>
            Created in your default account with a single duration step. Use your MCP client for structured interval workouts.
          </p>
        </form>
      </section>
      {loading ? <Loading /> : data?.workouts?.length ? (
        <section className="card" style={{ padding: 8 }}>
          <table>
            <thead><tr><th>Workout</th><th>Sport</th><th>Schedule on</th><th /></tr></thead>
            <tbody>
              {data.workouts.map((w) => (
                <tr key={w.id}>
                  <td className="title-sm">{w.name}</td>
                  <td><span className="badge">{sportLabel(w.sport)}</span></td>
                  <td>
                    <div className="row-actions">
                      <input
                        type="date"
                        aria-label={`Schedule ${w.name} on`}
                        value={scheduleDates[w.id] || isoDaysFromNow(1)}
                        onChange={(e) => setScheduleDates({ ...scheduleDates, [w.id]: e.target.value })}
                      />
                      <button
                        className="btn sm"
                        disabled={busy}
                        onClick={() => act(() => api.scheduleWorkout(w.id, scheduleDates[w.id] || isoDaysFromNow(1)))}
                      >
                        Schedule
                      </button>
                    </div>
                  </td>
                  <td>
                    <button
                      className="btn sm danger"
                      disabled={busy}
                      onClick={() => { if (window.confirm(`Delete “${w.name}”?`)) act(() => api.deleteWorkout(w.id)); }}
                    >
                      Delete
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : (
        <Empty>No saved workouts yet — create one above or from your MCP client.</Empty>
      )}
    </div>
  );
}

/* ---------------- schedule ---------------- */

export function SchedulePage() {
  const [startDate, setStartDate] = useState(() => isoDaysFromNow(0));
  const [endDate, setEndDate] = useState(() => isoDaysFromNow(13));
  const { data, error, loading } = useLoader(
    () => api.schedule({ start_date: startDate, end_date: endDate }),
    [startDate, endDate],
  );
  return (
    <div className="stack">
      <PageHead title="Schedule" sub="Planned workout occurrences on your calendar, merged across connected accounts." />
      <div className="card">
        <div className="form-row">
          <div className="field">
            <label htmlFor="sfrom">From</label>
            <input id="sfrom" type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="sto">To</label>
            <input id="sto" type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} />
          </div>
        </div>
      </div>
      <ErrorBox error={error} />
      {loading ? <Loading /> : !data?.available ? (
        <div className="notice">Schedule reading isn’t available for your connected accounts. Connect an account that supports it from the Accounts page.</div>
      ) : data.schedule.length ? (
        <section className="card" style={{ padding: 8 }}>
          <table>
            <thead><tr><th>Date</th><th>Workout</th></tr></thead>
            <tbody>
              {data.schedule.map((s, i) => (
                <tr key={s.id || i}>
                  <td className="muted">{s.date}</td>
                  <td className="title-sm">{s.title || 'Scheduled workout'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : (
        <Empty>Nothing scheduled in this range.</Empty>
      )}
    </div>
  );
}

/* ---------------- accounts ---------------- */

export function AccountsPage({ me, reloadMe }) {
  const [garmin, setGarmin] = useState({ email: '', password: '' });
  const [coros, setCoros] = useState({ email: '', password: '' });
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const byProvider = Object.fromEntries(me.connections.map((c) => [c.provider, c]));

  async function act(fn) {
    setBusy(true);
    setError(null);
    try {
      await fn();
      await reloadMe();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function corosAuthorize() {
    setError(null);
    try {
      const out = await api.corosOauthStart('en');
      window.open(out.authorizationUrl, 'coros-oauth', 'width=540,height=760');
    } catch (e) {
      setError(e);
    }
  }

  const corosPasswordForm = (submitLabel) => (
    <form onSubmit={(e) => { e.preventDefault(); act(() => api.connectCoros(coros.email, coros.password)); }}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="field">
          <label htmlFor="cemail">COROS email</label>
          <input id="cemail" type="email" autoComplete="username" required value={coros.email} onChange={(e) => setCoros({ ...coros, email: e.target.value })} />
        </div>
        <div className="field">
          <label htmlFor="cpass">COROS password</label>
          <input id="cpass" type="password" autoComplete="current-password" required value={coros.password} onChange={(e) => setCoros({ ...coros, password: e.target.value })} />
        </div>
        <div>
          <button className="btn primary" type="submit" disabled={busy}>{submitLabel}</button>
        </div>
        <p className="muted small" style={{ margin: 0 }}>
          Credentials are encrypted at rest and used to sign in to COROS Training Hub (REST), which also enables strength workouts and calendar removal that the official MCP cannot express. After connecting, browser authorization can be added for MCP features.
        </p>
      </div>
    </form>
  );

  return (
    <div className="stack">
      <PageHead title="Accounts" sub="Connect one account per provider. Activities, workouts and your schedule are merged across all of them." />
      <ErrorBox error={error} />

      <div className="grid grid-2">
        <section className="card">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <h3 style={{ margin: 0 }}>COROS</h3>
            {byProvider.coros ? (
              <span className="badge ok"><span className="dot ok" />Connected</span>
            ) : (
              <span className="badge">Not connected</span>
            )}
          </div>
          {byProvider.coros ? (
            <div className="stack" style={{ gap: 10, marginTop: 14 }}>
              <div className="muted small">{byProvider.coros.email || 'Connected account'}</div>
              <div className="small">
                Browser authorization: {byProvider.coros.mcpAuthorized ? 'active' : 'not active'}
                {byProvider.coros.mcpExpiresAt ? ` · expires ${String(byProvider.coros.mcpExpiresAt).slice(0, 10)}` : ''}
              </div>
              <div className="small">
                Email/password sign-in: {byProvider.coros.restAuthorized ? 'saved' : 'not set'}
              </div>
              <div className="row-actions">
                <button className="btn sm" onClick={corosAuthorize}>Re-authorize</button>
                <button className="btn sm danger" disabled={busy} onClick={() => act(() => api.disconnect('coros'))}>Disconnect</button>
              </div>
              {corosPasswordForm('Update email/password')}
            </div>
          ) : (
            <div className="stack" style={{ gap: 14, marginTop: 14 }}>
              <p className="muted small" style={{ margin: 0 }}>
                Email and password are required to connect COROS.
              </p>
              {corosPasswordForm('Connect COROS')}
              <p className="muted small" style={{ margin: 0 }}>
                After connecting, you can optionally authorize browser access above for MCP run/cycle/trail features.
              </p>
            </div>
          )}
        </section>

        <section className="card">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <h3 style={{ margin: 0 }}>Garmin</h3>
            {byProvider.garmin ? (
              <span className="badge ok"><span className="dot ok" />Connected</span>
            ) : (
              <span className="badge">Not connected</span>
            )}
          </div>
          {byProvider.garmin ? (
            <div className="stack" style={{ gap: 10, marginTop: 14 }}>
              <div className="muted small">{byProvider.garmin.email || 'Connected account'}</div>
              <div className="row-actions">
                <button className="btn sm danger" disabled={busy} onClick={() => act(() => api.disconnect('garmin'))}>Disconnect</button>
              </div>
            </div>
          ) : (
            <form
              style={{ marginTop: 14 }}
              onSubmit={(e) => { e.preventDefault(); act(() => api.connectGarmin(garmin.email, garmin.password)); }}
            >
              <div className="stack" style={{ gap: 12 }}>
                <div className="field">
                  <label htmlFor="gemail">Garmin email</label>
                  <input id="gemail" type="email" required value={garmin.email} onChange={(e) => setGarmin({ ...garmin, email: e.target.value })} />
                </div>
                <div className="field">
                  <label htmlFor="gpass">Garmin password</label>
                  <input id="gpass" type="password" required value={garmin.password} onChange={(e) => setGarmin({ ...garmin, password: e.target.value })} />
                </div>
                <div>
                  <button className="btn primary" type="submit" disabled={busy}>Connect Garmin</button>
                </div>
                <p className="muted small" style={{ margin: 0 }}>
                  Credentials are encrypted at rest and used only to sign in to Garmin Connect.
                </p>
              </div>
            </form>
          )}
        </section>
      </div>

      {me.connections.length ? (
        <section className="card">
          <h3 style={{ marginTop: 0 }}>Default account</h3>
          <p className="muted small">
            New workouts created here are saved to the default account. MCP clients can
            select COROS or Garmin for each write. Reads always merge every connected account.
          </p>
          <div className="field" style={{ maxWidth: 280 }}>
            <label htmlFor="default-provider">Default</label>
            <select
              id="default-provider"
              value={me.defaultProvider || ''}
              onChange={(e) => act(() => api.setDefaultProvider(e.target.value))}
            >
              {me.connections.map((c) => (
                <option key={c.provider} value={c.provider}>
                  {providerName(c.provider)}{c.email ? ` — ${c.email}` : ''}
                </option>
              ))}
            </select>
          </div>
        </section>
      ) : null}
    </div>
  );
}

/* ---------------- settings ---------------- */

export function SettingsPage({ me, reloadMe }) {
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [newToken, setNewToken] = useState(null);
  const [busy, setBusy] = useState(false);

  async function act(fn, after) {
    setBusy(true);
    setError(null);
    try {
      const out = await fn();
      if (after) after(out);
      await reloadMe();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack">
      <PageHead title="Settings" sub="Your personal MCP endpoint — one connection to every connected account." />
      <ErrorBox error={error} />
      {notice ? <div className="alert ok">{notice}</div> : null}
      <section className="card">
        <h3 style={{ marginTop: 0 }}>MCP server</h3>
        <p className="muted small">
          Status: {me.hasMcpToken ? 'token active' : 'no token configured'}. API clients connect
          to <span className="mono">/mcp/&lt;token&gt;</span> on this server and see one merged,
          provider-abstract account.
        </p>
        {newToken ? (
          <div className="stack" style={{ gap: 10 }}>
            <div className="codebox mono">{newToken.url}</div>
            <p className="muted small" style={{ margin: 0 }}>
              Copy this URL now — the token is shown only once. Previous tokens stop working.
            </p>
          </div>
        ) : null}
        <div className="row-actions" style={{ marginTop: 14 }}>
          <button
            className="btn primary"
            disabled={busy}
            onClick={() => act(() => api.regenerateToken(), (out) => { setNewToken(out); setNotice('New MCP token generated.'); })}
          >
            {me.hasMcpToken ? 'Regenerate token' : 'Generate token'}
          </button>
          {me.hasMcpToken ? (
            <button
              className="btn danger"
              disabled={busy}
              onClick={() => act(() => api.revokeToken(), () => { setNewToken(null); setNotice('MCP token revoked.'); })}
            >
              Revoke token
            </button>
          ) : null}
        </div>
      </section>
    </div>
  );
}
