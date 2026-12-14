import { useState, useEffect, useRef, createContext, useContext } from 'react'
import { BrowserRouter, Routes, Route, NavLink, Link, Navigate, useNavigate, useParams, useLocation, Outlet } from 'react-router-dom'

const TOKEN_KEY = 'vp_token'
const getToken = () => localStorage.getItem(TOKEN_KEY)

class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status }
}

async function api(path, o = {}) {
  const headers = { 'Content-Type': 'application/json' }
  const token = getToken()
  if (token) headers.Authorization = 'Bearer ' + token
  let res
  try {
    res = await fetch('/api' + path, {
      method: o.method || 'GET',
      headers,
      body: o.body === undefined ? undefined : JSON.stringify(o.body),
    })
  } catch {
    throw new ApiError('Cannot reach the server. Check your connection and try again.', 0)
  }
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    if (res.status === 401 && token) {
      localStorage.removeItem(TOKEN_KEY)
      window.dispatchEvent(new Event('vp:logout'))
    }
    const detail = typeof data.detail === 'string'
      ? data.detail
      : Array.isArray(data.detail) && data.detail[0]?.msg
        ? data.detail[0].msg
        : 'Request failed'
    throw new ApiError(detail, res.status)
  }
  return data
}

/* WebSocket chat is opt-in (build with VITE_WS=1). The AppJet hosting proxy
   refuses WS upgrades, so the default transport is the REST /chat endpoint and
   users never see a failed socket in the console. */
const WS_ENABLED = import.meta.env.VITE_WS === '1'

/* Live chat over WebSocket, with a clear signal when only the socket failed
   so the caller can transparently retry over REST. */
function askSocket(payload, timeoutMs = 90000) {
  return new Promise((resolve, reject) => {
    let settled = false
    let socket = null
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      try { socket && socket.close() } catch {}
      fn(value)
    }
    const timer = setTimeout(
      () => finish(reject, Object.assign(new Error('The assistant took too long to reply. Please try again.'), { connection: true })),
      timeoutMs,
    )
    try {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws'
      socket = new WebSocket(`${proto}://${location.host}/api/ws/chat?token=${encodeURIComponent(getToken() || '')}`)
    } catch {
      return finish(reject, Object.assign(new Error('Live connection unavailable.'), { connection: true }))
    }
    socket.onopen = () => socket.send(JSON.stringify(payload))
    socket.onmessage = e => {
      let data
      try { data = JSON.parse(e.data) } catch { return }
      if (data.type === 'error') finish(reject, new Error(data.detail || 'Request failed'))
      else finish(resolve, data)
    }
    socket.onerror = () => finish(reject, Object.assign(new Error('Live connection failed.'), { connection: true }))
    socket.onclose = ev => {
      if (settled) return
      if (ev.code === 4401) finish(reject, new Error('Your session expired. Please log in again.'))
      else finish(reject, Object.assign(new Error('Live connection closed.'), { connection: true }))
    }
  })
}

const Auth = createContext()
const useAuth = () => useContext(Auth)

function AuthProvider({ children }) {
  const [user, setUser] = useState(null)
  const [ready, setReady] = useState(false)
  useEffect(() => {
    const clear = () => { setUser(null); setReady(true) }
    window.addEventListener('vp:logout', clear)
    if (!getToken()) { setReady(true); return () => window.removeEventListener('vp:logout', clear) }
    api('/auth/me').then(setUser).catch(() => localStorage.removeItem(TOKEN_KEY)).finally(() => setReady(true))
    return () => window.removeEventListener('vp:logout', clear)
  }, [])
  const login = data => { localStorage.setItem(TOKEN_KEY, data.token); setUser(data.user) }
  const logout = async () => {
    try { await api('/auth/logout', { method: 'POST' }) } catch {}
    localStorage.removeItem(TOKEN_KEY)
    setUser(null)
  }
  return <Auth.Provider value={{ user, setUser, login, logout, ready }}>{children}</Auth.Provider>
}

function Landing() {
  const { user } = useAuth()
  return <div className="center"><div>
    <h1 style={{ fontSize: 56, margin: 0 }}>Voice Pilot <span className="grad">AI</span></h1>
    <p className="muted" style={{ fontSize: 18 }}>Five specialist AI pilots. Talk or type. Your conversations, remembered.</p>
    <div style={{ display: 'flex', gap: 12, justifyContent: 'center' }}>
      {user ? <Link className="btn" to="/app">Open Dashboard</Link> : <>
        <Link className="btn" to="/register">Get Started</Link>
        <Link className="btn ghost" to="/login">Log in</Link>
      </>}
    </div>
    <p className="muted" style={{ marginTop: 24, fontSize: 13 }}>Free AI engine · no API key needed · voice in Chrome or Edge</p>
  </div></div>
}

function AuthForm({ mode }) {
  const { login } = useAuth()
  const nav = useNavigate()
  const [f, setF] = useState({ name: '', email: '', password: '' })
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const submit = async e => {
    e.preventDefault()
    setErr(''); setBusy(true)
    try {
      const body = mode === 'register' ? f : { email: f.email, password: f.password }
      login(await api('/auth/' + mode, { method: 'POST', body }))
      nav('/app')
    } catch (x) { setErr(x.message) } finally { setBusy(false) }
  }
  const set = k => e => setF({ ...f, [k]: e.target.value })
  return <div className="center"><form className="card form" onSubmit={submit}>
    <h2 style={{ margin: 0 }}>{mode === 'login' ? 'Welcome back' : 'Create account'}</h2>
    {mode === 'register' && <input placeholder="Name" value={f.name} onChange={set('name')} required maxLength={80} />}
    <input type="email" placeholder="Email" value={f.email} onChange={set('email')} required maxLength={120} autoComplete="email" />
    <input type="password" placeholder="Password (min 6)" value={f.password} onChange={set('password')} required minLength={6}
      autoComplete={mode === 'login' ? 'current-password' : 'new-password'} />
    {err && <div className="err">{err}</div>}
    <button className="btn" disabled={busy}>{busy ? 'Please wait…' : mode === 'login' ? 'Log in' : 'Register'}</button>
    <Link className="muted" to={mode === 'login' ? '/register' : '/login'}>{mode === 'login' ? 'No account? Register' : 'Have an account? Log in'}</Link>
  </form></div>
}

function Shell() {
  const { user, ready, logout } = useAuth()
  if (!ready) return <div className="center"><p className="muted">Loading…</p></div>
  if (!user) return <Navigate to="/login" replace />
  const L = (to, text, end) => <NavLink to={to} end={end}>{text}</NavLink>
  return <div className="shell">
    <nav className="side">
      <h3 style={{ margin: '0 0 12px' }}>Voice Pilot <span className="grad">AI</span></h3>
      {L('/app', '🏠 Dashboard', true)}{L('/app/chat', '💬 Chat')}{L('/app/voice', '🎙️ Voice')}
      {L('/app/pilots', '🧭 Pilots')}{L('/app/history', '🕘 History')}{L('/app/profile', '👤 Profile')}{L('/app/settings', '⚙️ Settings')}
      <button className="btn ghost" style={{ marginTop: 'auto' }} onClick={logout}>Log out</button>
    </nav>
    <div className="main"><Outlet /></div>
  </div>
}

function Dashboard() {
  const { user } = useAuth()
  const [pilots, setPilots] = useState([])
  const [convs, setConvs] = useState([])
  const [err, setErr] = useState('')
  useEffect(() => {
    api('/pilots').then(setPilots).catch(e => setErr(e.message))
    api('/conversations').then(setConvs).catch(e => setErr(e.message))
  }, [])
  return <>
    <h1>Hello, <span className="grad">{user.name}</span></h1>
    {err && <div className="err">{err}</div>}
    <div className="row" style={{ justifyContent: 'start' }}>
      <Link className="btn" to="/app/chat">New chat</Link>
      <Link className="btn ghost" to="/app/voice">Talk to a pilot</Link>
    </div>
    <h3>Your pilots</h3>
    <div className="grid">{pilots.map(x => <Link key={x.key} to="/app/pilots" className="card pilot">
      <div style={{ fontSize: 28 }}>{x.icon}</div><b>{x.name}</b><div className="muted">{x.tagline}</div>
    </Link>)}</div>
    <h3>Recent conversations</h3>
    {convs.slice(0, 5).map(x => <Link key={x.id} to={'/app/chat/' + x.id} className="card" style={{ display: 'block', marginBottom: 8 }}>
      {x.title}<div className="muted">{new Date(x.updated).toLocaleString()} · {x.count} messages</div>
    </Link>)}
    {!convs.length && <p className="muted">Nothing yet — start a chat!</p>}
  </>
}

function Pilots() {
  const [pilots, setPilots] = useState([])
  const [settings, setSettings] = useState(null)
  const [err, setErr] = useState('')
  const nav = useNavigate()
  useEffect(() => {
    api('/pilots').then(setPilots).catch(e => setErr(e.message))
    api('/settings').then(setSettings).catch(e => setErr(e.message))
  }, [])
  const pick = async key => {
    if (!settings) return
    try {
      setSettings(await api('/settings', { method: 'PUT', body: { ...settings, default_pilot: key } }))
      nav('/app/chat')
    } catch (e) { setErr(e.message) }
  }
  return <>
    <h1>Choose your pilot</h1>
    <p className="muted">Each pilot has its own personality and expertise.</p>
    {err && <div className="err">{err}</div>}
    <div className="grid">{pilots.map(x => <div key={x.key} className={'card pilot' + (settings?.default_pilot === x.key ? ' sel' : '')}
      onClick={() => pick(x.key)}>
      <div style={{ fontSize: 32 }}>{x.icon}</div><b>{x.name}</b><div className="muted">{x.tagline}</div>
    </div>)}</div>
  </>
}

const SR = typeof window !== 'undefined' ? (window.SpeechRecognition || window.webkitSpeechRecognition) : null
const TTS = typeof window !== 'undefined' && 'speechSynthesis' in window

let cachedVoices = []
const refreshVoices = () => {
  try { cachedVoices = (TTS && window.speechSynthesis.getVoices()) || [] } catch { cachedVoices = [] }
  return cachedVoices
}
if (TTS) {
  refreshVoices()
  window.speechSynthesis.onvoiceschanged = refreshVoices
}
const cancelSpeech = () => { try { window.speechSynthesis?.cancel() } catch {} }

function Chat({ voice }) {
  const { cid } = useParams()
  const loc = useLocation()
  const [pilots, setPilots] = useState([])
  const [settings, setSettings] = useState(null)
  const [pilot, setPilot] = useState('personal')
  const [msgs, setMsgs] = useState([])
  const [text, setText] = useState('')
  const [state, setState] = useState('idle')
  const [err, setErr] = useState('')
  const [muted, setMuted] = useState(false)
  const [notice, setNotice] = useState('')
  const [engine, setEngine] = useState(null)
  const [loading, setLoading] = useState(Boolean(cid))
  const conv = useRef(null)
  const rec = useRef(null)
  const end = useRef(null)
  const mutedRef = useRef(false)
  const alive = useRef(true)

  useEffect(() => {
    api('/pilots').then(setPilots).catch(e => setErr(e.message))
    api('/settings').then(x => { setSettings(x); if (!cid) setPilot(x.default_pilot) }).catch(e => setErr(e.message))
    api('/ai/status').then(setEngine).catch(() => {})
  }, [])

  useEffect(() => {
    alive.current = true
    cancelSpeech()
    try { rec.current?.abort() } catch {}
    setState('idle'); setMsgs([]); setErr(''); conv.current = null
    if (cid) {
      setLoading(true)
      api('/conversations/' + cid)
        .then(d => { conv.current = d.id; setPilot(d.pilot); setMsgs(d.messages) })
        .catch(e => setErr(e.message))
        .finally(() => setLoading(false))
    } else setLoading(false)
    return () => { alive.current = false }
  }, [cid, loc.key])

  useEffect(() => { end.current?.scrollIntoView({ behavior: 'smooth' }) }, [msgs])
  useEffect(() => () => { cancelSpeech(); try { rec.current?.abort() } catch {} }, [])

  const speak = content => {
    if (!content) return setState('idle')
    if (!TTS) {
      setNotice('This browser cannot speak replies, so they stay text-only.')
      return setState('idle')
    }
    if (!refreshVoices().length) {
      setNotice('No speech voices are installed in this browser, so replies stay text-only.')
      return setState('idle')
    }
    setNotice('')
    cancelSpeech()
    const spoken = content.replace(/```[\s\S]*?```/g, ' code block ').slice(0, 3000)
    const u = new SpeechSynthesisUtterance(spoken)
    u.lang = settings?.language || 'en-US'
    u.rate = settings?.speech_rate || 1
    u.onstart = () => setState('speaking')
    u.onend = () => setState('idle')
    u.onerror = () => setState('idle')
    window.speechSynthesis.speak(u)
  }

  const send = async raw => {
    const message = (raw ?? text).trim()
    if (!message || state === 'processing') return
    setErr(''); setText(''); setState('processing')
    setMsgs(m => [...m, { role: 'user', content: message }])
    try {
      let reply
      if (WS_ENABLED) {
        try {
          reply = await askSocket({ message, pilot, conversation_id: conv.current })
        } catch (e) {
          if (!e.connection) throw e
          reply = await api('/chat', { method: 'POST', body: { message, pilot, conversation_id: conv.current } })
        }
      } else {
        reply = await api('/chat', { method: 'POST', body: { message, pilot, conversation_id: conv.current } })
      }
      if (!alive.current) return
      conv.current = reply.conversation_id
      setMsgs(m => [...m, { role: 'assistant', content: reply.content }])
      if (reply.provider) setEngine(e => ({ ...(e || {}), lastProvider: reply.provider, lastModel: reply.model }))
      if ((voice || settings?.voice_reply) && !mutedRef.current) speak(reply.content)
      else setState('idle')
    } catch (e) {
      if (alive.current) { setErr(e.message); setState('idle') }
    }
  }

  const listen = () => {
    if (!SR) {
      setErr('Speech recognition is not supported in this browser. Use Chrome or Edge — you can still type.')
      return
    }
    cancelSpeech()
    const r = new SR()
    r.lang = settings?.language || 'en-US'
    r.interimResults = false
    r.continuous = false
    r.maxAlternatives = 1
    r.onresult = e => { const said = e.results[0][0].transcript; setText(said); send(said) }
    r.onerror = e => {
      const map = {
        'not-allowed': 'Microphone permission denied. Allow microphone access in the browser address bar.',
        'service-not-allowed': 'Speech service blocked by the browser. Allow microphone access and retry.',
        'no-speech': 'No speech detected. Try again.',
        'audio-capture': 'No microphone found. Connect one and retry.',
        network: 'Speech recognition needs an internet connection.',
      }
      setErr(map[e.error] || 'Speech error: ' + e.error)
      setState('idle')
    }
    r.onend = () => setState(s => (s === 'listening' ? 'idle' : s))
    rec.current = r
    setErr('')
    setState('listening')
    try { r.start() } catch { setState('idle') }
  }

  const stop = () => {
    cancelSpeech()
    try { rec.current?.abort() } catch {}
    setState(s => (s === 'processing' ? s : 'idle'))
  }

  const toggleMute = () => {
    mutedRef.current = !mutedRef.current
    setMuted(mutedRef.current)
    if (mutedRef.current) cancelSpeech()
  }

  const reset = () => { setMsgs([]); conv.current = null; setErr(''); stop() }

  const label = { idle: voice ? 'Tap the mic and speak' : 'Ready', listening: 'Listening…', processing: 'Thinking…', speaking: 'Speaking…' }[state]

  return <div className="chat">
    <div className="row chathead">
      <h2 style={{ margin: 0 }}>{voice ? '🎙️ Voice Assistant' : '💬 Chat'}</h2>
      <div className="row" style={{ gap: 8 }}>
        {conv.current && <button className="btn ghost" onClick={reset} title="Start a new conversation">＋ New</button>}
        <select style={{ width: 220 }} value={pilot} onChange={e => setPilot(e.target.value)} aria-label="Pilot">
          {pilots.map(p => <option key={p.key} value={p.key}>{p.icon} {p.name}</option>)}
        </select>
      </div>
    </div>
    {engine && <div className="badge">Free AI engine · {engine.lastProvider ? `${engine.lastProvider} · ${engine.lastModel}` : `${engine.primary?.label} · no API key`}</div>}
    {voice && <div style={{ textAlign: 'center' }}>
      <div className={'orb ' + state} />
      <div className="muted">{label}</div>
    </div>}
    {voice && !SR && <div className="err">Speech recognition needs Chrome or Edge with microphone permission — you can still type your message.</div>}
    {notice && <div className="muted" role="status">{notice}</div>}
    <div className="msgs">
      {loading && <p className="muted">Loading conversation…</p>}
      {!loading && !msgs.length && <p className="muted">{voice ? 'Press the mic, speak, and your pilot replies out loud.' : 'Ask anything — type a message below or use the mic.'}</p>}
      {msgs.map((m, i) => <div key={i} className={'msg ' + m.role}>{m.content}</div>)}
      <div ref={end} />
    </div>
    {err && <div className="err">{err}</div>}
    {state === 'processing' && <div className="muted" role="status">Asking the free AI lane… this can take up to ~45s while the shared lane is busy.</div>}
    <form className="bar" onSubmit={e => { e.preventDefault(); send(text) }}>
      <input value={text} onChange={e => setText(e.target.value)} placeholder="Type a message…" maxLength={4000} aria-label="Message" />
      <button type="button" className="btn" onClick={listen} disabled={!settings || state === 'listening'} title="Speak" aria-label="Speak">🎤</button>
      <button type="button" className="btn ghost" onClick={stop} title="Stop" aria-label="Stop">⏹</button>
      <button type="button" className="btn ghost" onClick={toggleMute} title="Mute voice replies" aria-label="Mute voice replies" aria-pressed={muted}>{muted ? '🔇' : '🔊'}</button>
      <button className="btn" disabled={!text.trim() || state === 'processing'}>{state === 'processing' ? '…' : 'Send'}</button>
    </form>
  </div>
}

function History() {
  const [convs, setConvs] = useState([])
  const [icons, setIcons] = useState({})
  const [err, setErr] = useState('')
  const load = () => api('/conversations').then(setConvs).catch(e => setErr(e.message))
  useEffect(() => {
    load()
    api('/pilots').then(x => setIcons(Object.fromEntries(x.map(y => [y.key, y.icon])))).catch(() => {})
  }, [])
  const del = async id => {
    try { await api('/conversations/' + id, { method: 'DELETE' }); load() } catch (e) { setErr(e.message) }
  }
  return <>
    <h1>Conversation history</h1>
    {err && <div className="err">{err}</div>}
    {convs.map(x => <div key={x.id} className="card row" style={{ marginBottom: 8 }}>
      <Link to={'/app/chat/' + x.id} style={{ flex: 1 }}>
        {icons[x.pilot]} {x.title}
        <div className="muted">{new Date(x.updated).toLocaleString()} · {x.count} messages</div>
      </Link>
      <button className="btn ghost" onClick={() => del(x.id)}>Delete</button>
    </div>)}
    {!convs.length && <p className="muted">No conversations yet.</p>}
  </>
}

function Profile() {
  const { user, setUser, logout } = useAuth()
  const [name, setName] = useState(user.name)
  const [msg, setMsg] = useState('')
  const save = async () => {
    try { setUser(await api('/auth/me', { method: 'PATCH', body: { name } })); setMsg('Saved ✓') } catch (e) { setMsg(e.message) }
  }
  return <>
    <h1>Profile</h1>
    <div className="card form">
      <label className="muted">Name</label>
      <input value={name} onChange={e => setName(e.target.value)} maxLength={80} />
      <label className="muted">Email</label>
      <input value={user.email} disabled />
      <div className="muted">Member since {new Date(user.created).toLocaleDateString()}</div>
      <button className="btn" onClick={save}>Save</button>
      {msg && <div className="muted">{msg}</div>}
      <button className="btn ghost" onClick={logout}>Log out</button>
    </div>
  </>
}

function Settings() {
  const [s, setS] = useState(null)
  const [pilots, setPilots] = useState([])
  const [msg, setMsg] = useState('')
  const [engine, setEngine] = useState(null)
  const [test, setTest] = useState(null)
  const [testing, setTesting] = useState(false)
  useEffect(() => {
    api('/settings').then(setS).catch(e => setMsg(e.message))
    api('/pilots').then(setPilots).catch(() => {})
    api('/ai/status').then(setEngine).catch(() => {})
  }, [])
  if (!s) return <><h1>Settings</h1><p className="muted">Loading…</p></>
  const save = async () => {
    try { setS(await api('/settings', { method: 'PUT', body: s })); setMsg('Saved ✓') } catch (e) { setMsg(e.message) }
  }
  const runTest = async () => {
    setTesting(true); setTest(null)
    try {
      const r = await api('/ai/test', { method: 'POST' })
      setTest({ ok: true, text: `${r.content} — via ${r.provider} (${r.model})` })
    } catch (e) { setTest({ ok: false, text: e.message }) } finally { setTesting(false) }
  }
  const sample = () => {
    if (!TTS) return setMsg('This browser has no speech output.')
    if (!refreshVoices().length) return setMsg('No speech voices are installed in this browser.')
    cancelSpeech()
    const u = new SpeechSynthesisUtterance('Voice output is working. This is how your pilot will sound.')
    u.lang = s.language; u.rate = s.speech_rate
    window.speechSynthesis.speak(u)
    setMsg('Speaking a sample — if you hear nothing, check the system volume and the selected voice.')
  }
  return <>
    <h1>Settings</h1>
    <div className="card form" style={{ width: 380 }}>
      <label><input type="checkbox" style={{ width: 'auto' }} checked={s.voice_reply}
        onChange={e => setS({ ...s, voice_reply: e.target.checked })} /> Read AI replies aloud in chat</label>
      <label className="muted">Language</label>
      <select value={s.language} onChange={e => setS({ ...s, language: e.target.value })}>
        {[['en-US', 'English (US)'], ['en-GB', 'English (UK)'], ['en-IN', 'English (India)'], ['hi-IN', 'Hindi'],
          ['es-ES', 'Spanish'], ['fr-FR', 'French'], ['de-DE', 'German']].map(([v, n]) => <option key={v} value={v}>{n}</option>)}
      </select>
      <label className="muted">Speech speed: {s.speech_rate}</label>
      <input type="range" min=".5" max="2" step=".1" value={s.speech_rate} onChange={e => setS({ ...s, speech_rate: +e.target.value })} />
      <label className="muted">Default pilot</label>
      <select value={s.default_pilot} onChange={e => setS({ ...s, default_pilot: e.target.value })}>
        {pilots.map(x => <option key={x.key} value={x.key}>{x.name}</option>)}
      </select>
      <button className="btn" onClick={save}>Save</button>
      <button className="btn ghost" onClick={sample}>Test voice output</button>
      {msg && <div className="muted">{msg}</div>}
    </div>
    <h3>AI engine</h3>
    <div className="card form" style={{ width: 380 }}>
      <div className="muted">
        {engine ? <>Engine: <b>{engine.primary?.label}</b> · model {engine.primary?.model}<br />
          Free &amp; keyless: {engine.primary?.requires_api_key ? 'no' : 'yes'}</> : 'Checking…'}
      </div>
      <button className="btn" onClick={runTest} disabled={testing}>{testing ? 'Testing…' : 'Test AI connection'}</button>
      {test && <div className={test.ok ? 'muted' : 'err'}>{test.text}</div>}
      <div className="muted" style={{ fontSize: 13 }}>
        No account or API key is needed. To use your own Groq key instead, set <code>GROQ_API_KEY</code> in the
        hosting environment variables and restart.
      </div>
    </div>
  </>
}

export default function App() {
  return <AuthProvider><BrowserRouter><Routes>
    <Route path="/" element={<Landing />} />
    <Route path="/login" element={<AuthForm mode="login" />} />
    <Route path="/register" element={<AuthForm mode="register" />} />
    <Route path="/app" element={<Shell />}>
      <Route index element={<Dashboard />} />
      <Route path="chat" element={<Chat />} />
      <Route path="chat/:cid" element={<Chat />} />
      <Route path="voice" element={<Chat voice />} />
      <Route path="pilots" element={<Pilots />} />
      <Route path="history" element={<History />} />
      <Route path="profile" element={<Profile />} />
      <Route path="settings" element={<Settings />} />
    </Route>
    <Route path="*" element={<Navigate to="/" replace />} />
  </Routes></BrowserRouter></AuthProvider>
}
