import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import {
  Activity, AlertTriangle, ArrowUpRight, AudioLines, Bell,
  Check, ChevronDown, Clock3, Command, MapPin, Mic, MicOff,
  Package, PackageCheck, PanelLeftClose, Radio,
  RefreshCw, Search, ShieldCheck, Truck, Volume2, Waypoints, X,
} from 'lucide-react'

type View = 'overview' | 'route' | 'exceptions' | 'activity'
type User = { id: string; name: string }
type Shipment = {
  id: string; recipient: string; address: string; status: string; owner: string;
  slot?: string | null
}
type FeedItem = {
  id: string; title?: string; summary?: string; body?: string;
  shipment_id: string; created_at: string; event_type?: string
}
type Dashboard = {
  user: User; shipments: Shipment[]; exceptions: Shipment[];
  notifications: FeedItem[]; audit: FeedItem[];
  stats: { open_exceptions: number; rescheduled: number; needs_review: number }
}
type Message = { speaker: 'you' | 'assistant'; text: string }

let csrfToken: string | null = null

const PEOPLE: User[] = [
  { id: 'exec-07', name: 'Rohan Patil · Executive 07' },
  { id: 'exec-03', name: 'Priya Deshmukh · Executive 03' },
  { id: 'exec-02', name: 'Aman Shaikh · Executive 02' },
]

const STATUS: Record<string, { label: string; tone: string }> = {
  out_for_delivery: { label: 'Out for delivery', tone: 'blue' },
  delivery_failed: { label: 'Needs attention', tone: 'amber' },
  rescheduled: { label: 'Rescheduled', tone: 'green' },
  on_hold: { label: 'On hold', tone: 'rose' },
  delivered: { label: 'Delivered', tone: 'green' },
  cancelled: { label: 'Cancelled', tone: 'neutral' },
}

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method || 'GET').toUpperCase()
  const headers = new Headers(init?.headers)
  headers.set('Content-Type', 'application/json')
  if (method !== 'GET' && path !== '/api/demo/session' && csrfToken) {
    headers.set('X-CSRF-Token', csrfToken)
  }
  // Reads and these two idempotent POSTs can be retried after a brief DB disconnect.
  // Never automatically replay action preparation, which creates a pending action.
  const retryable = method === 'GET' || (
    method === 'POST' && (path === '/api/demo/session' || path === '/api/actions/confirm')
  )
  const maxAttempts = retryable ? 3 : 1

  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    let response: Response
    try {
      response = await fetch(path, {
        ...init,
        credentials: 'same-origin',
        headers,
      })
    } catch (error) {
      if (!retryable || attempt + 1 >= maxAttempts) throw error
      await new Promise(resolve => window.setTimeout(resolve, 250 * (2 ** attempt) + Math.random() * 150))
      continue
    }

    if (response.status === 503 && retryable && attempt + 1 < maxAttempts) {
      const retryAfter = Number(response.headers.get('Retry-After'))
      const delay = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.min(retryAfter * 1000, 5000)
        : 250 * (2 ** attempt)
      await new Promise(resolve => window.setTimeout(resolve, delay + Math.random() * 150))
      continue
    }

    const body = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(body.detail || 'Request failed')
    return body as T
  }

  throw new Error('The data service is temporarily unavailable. Please retry shortly.')
}

function timeAgo(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return 'Recently'
  const seconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000))
  if (seconds < 60) return 'Just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} hr ago`
  return date.toLocaleDateString('en-IN', { day: 'numeric', month: 'short' })
}

function firstName(user: User | undefined) {
  return (user?.name || 'there').split(' · ')[0].split(' ')[0]
}

function greeting() {
  const hour = new Date().getHours()
  if (hour < 12) return 'Good morning'
  if (hour < 17) return 'Good afternoon'
  return 'Good evening'
}

export default function App() {
  const [userId, setUserId] = useState('exec-07')
  const [data, setData] = useState<Dashboard | null>(null)
  const [loading, setLoading] = useState(true)
  const [view, setView] = useState<View>('overview')
  const [search, setSearch] = useState('')
  const [activitySearch, setActivitySearch] = useState('')
  const [actionNotice, setActionNotice] = useState('')
  const [messages, setMessages] = useState<Message[]>([])
  const [voiceState, setVoiceState] = useState<'idle' | 'connecting' | 'listening' | 'error'>('idle')
  const [voiceError, setVoiceError] = useState('')
  const [mobileNav, setMobileNav] = useState(false)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [notificationOpen, setNotificationOpen] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null)
  const [refreshError, setRefreshError] = useState('')

  const notificationRef = useRef<HTMLDivElement | null>(null)
  const socketRef = useRef<WebSocket | null>(null)
  const inputAudioContextRef = useRef<AudioContext | null>(null)
  const outputAudioContextRef = useRef<AudioContext | null>(null)
  const audioSourceRef = useRef<MediaStreamAudioSourceNode | null>(null)
  const processorRef = useRef<ScriptProcessorNode | null>(null)
  const mediaStreamRef = useRef<MediaStream | null>(null)
  const playheadRef = useRef(0)

  const refresh = useCallback(async () => {
    setRefreshing(true)
    try {
      const next = await api<Dashboard & { csrf_token: string }>('/api/bootstrap')
      csrfToken = next.csrf_token
      setData(next)
      setLastUpdated(new Date())
      setRefreshError('')
      setActionNotice('')
    } catch (error) {
      setRefreshError(error instanceof Error ? error.message : 'Could not refresh the dashboard.')
    } finally {
      setRefreshing(false)
    }
  }, [])

  const activatePersona = useCallback(async (id: string) => {
    setLoading(true)
    setActionNotice('')
    try {
      const next = await api<Dashboard & { csrf_token: string }>('/api/demo/session', {
        method: 'POST',
        body: JSON.stringify({ user_id: id }),
      })
      csrfToken = next.csrf_token
      setData(next)
      setLastUpdated(new Date())
      setLoading(false)
    } catch (error) {
      csrfToken = null
      setData(null)
      setActionNotice(error instanceof Error ? error.message : 'Could not load the demo workspace.')
      setLoading(false)
    }
  }, [])

  useEffect(() => { void activatePersona(userId) }, [userId, activatePersona])

  useEffect(() => {
    if (!notificationOpen) return
    const closeOnOutsideClick = (event: MouseEvent) => {
      if (!notificationRef.current?.contains(event.target as Node)) setNotificationOpen(false)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setNotificationOpen(false)
    }
    document.addEventListener('mousedown', closeOnOutsideClick)
    document.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('mousedown', closeOnOutsideClick)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [notificationOpen])

  const shutdownVoice = useCallback(() => {
    processorRef.current?.disconnect()
    audioSourceRef.current?.disconnect()
    mediaStreamRef.current?.getTracks().forEach(track => track.stop())
    if (socketRef.current && socketRef.current.readyState < WebSocket.CLOSING) socketRef.current.close()
    if (inputAudioContextRef.current && inputAudioContextRef.current.state !== 'closed') void inputAudioContextRef.current.close()
    if (outputAudioContextRef.current && outputAudioContextRef.current.state !== 'closed') void outputAudioContextRef.current.close()
    socketRef.current = null
    processorRef.current = null
    audioSourceRef.current = null
    mediaStreamRef.current = null
    inputAudioContextRef.current = null
    outputAudioContextRef.current = null
    setVoiceState('idle')
  }, [])

  useEffect(() => () => { shutdownVoice() }, [shutdownVoice])

  const playAudio = useCallback((encoded: string, mimeType: string) => {
    const match = mimeType.match(/rate=(\d+)/)
    const sampleRate = match ? Number(match[1]) : 24000
    let context = outputAudioContextRef.current
    if (!context || context.sampleRate !== sampleRate) {
      void context?.close()
      context = new AudioContext({ sampleRate })
      outputAudioContextRef.current = context
      playheadRef.current = 0
    }
    void context.resume()
    const binary = atob(encoded)
    const samples = new Int16Array(binary.length / 2)
    for (let i = 0; i < samples.length; i++) {
      samples[i] = (binary.charCodeAt(i * 2) | (binary.charCodeAt(i * 2 + 1) << 8)) << 16 >> 16
    }
    const buffer = context.createBuffer(1, samples.length, sampleRate)
    const channel = buffer.getChannelData(0)
    for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32768
    const source = context.createBufferSource()
    source.buffer = buffer
    source.connect(context.destination)
    const startAt = Math.max(context.currentTime + 0.03, playheadRef.current)
    source.start(startAt)
    playheadRef.current = startAt + buffer.duration
  }, [])

  const startVoice = async () => {
    setVoiceError('')
    setVoiceState('connecting')
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('Microphone access is unavailable in this browser.')
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      })
      mediaStreamRef.current = stream
      const context = new AudioContext({ sampleRate: 16000 })
      inputAudioContextRef.current = context
      await context.resume()
      const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
      const socket = new WebSocket(`${protocol}//${location.host}/ws/voice`)
      socketRef.current = socket
      socket.onmessage = event => {
        let item: { type: string; speaker?: 'you' | 'assistant'; text?: string; message?: string; data?: string; mime_type?: string }
        try {
          item = JSON.parse(event.data)
        } catch {
          setVoiceError('Received an unreadable voice response. Please reconnect.')
          shutdownVoice()
          setVoiceState('error')
          return
        }
        if (item.type === 'ready') setVoiceState('listening')
        if (item.type === 'error') {
          shutdownVoice()
          setVoiceError(item.message || 'The voice session ended. Please reconnect.')
          setVoiceState('error')
        }
        if (item.type === 'transcript' && item.text) {
          setMessages(current => [...current.slice(-7), { speaker: item.speaker || 'assistant', text: item.text || '' }])
        }
        if (item.type === 'text' && item.text) {
          setMessages(current => [...current.slice(-7), { speaker: 'assistant', text: item.text || '' }])
        }
        if (item.type === 'audio' && item.data) playAudio(item.data, item.mime_type || 'audio/pcm;rate=24000')
        if (item.type === 'turn_complete') void refresh()
      }
      socket.onerror = () => {
        shutdownVoice()
        setVoiceError('Voice connection failed. Reconnect to continue.')
        setVoiceState('error')
      }
      socket.onclose = () => setVoiceState(current => current === 'listening' ? 'idle' : current)
      await new Promise<void>((resolve, reject) => {
        const timer = window.setTimeout(() => reject(new Error('Voice connection timed out.')), 12000)
        socket.addEventListener('open', () => { window.clearTimeout(timer); resolve() }, { once: true })
        socket.addEventListener('error', () => { window.clearTimeout(timer); reject(new Error('Could not open the voice connection.')) }, { once: true })
      })
      const source = context.createMediaStreamSource(stream)
      const processor = context.createScriptProcessor(1024, 1, 1)
      audioSourceRef.current = source
      processorRef.current = processor
      processor.onaudioprocess = event => {
        if (socket.readyState !== WebSocket.OPEN) return
        const input = event.inputBuffer.getChannelData(0)
        const pcm = new Int16Array(input.length)
        for (let i = 0; i < input.length; i++) pcm[i] = Math.max(-1, Math.min(1, input[i])) * 32767
        const bytes = new Uint8Array(pcm.buffer)
        let binary = ''
        for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i])
        socket.send(JSON.stringify({ type: 'audio', data: btoa(binary) }))
      }
      const mutedOutput = context.createGain()
      mutedOutput.gain.value = 0
      source.connect(processor)
      processor.connect(mutedOutput)
      mutedOutput.connect(context.destination)
    } catch (error) {
      shutdownVoice()
      setVoiceError(error instanceof Error ? error.message : 'Could not start the microphone.')
      setVoiceState('error')
    }
  }

  const exceptions = useMemo(() => {
    const query = search.trim().toLowerCase()
    return (data?.exceptions || []).filter(item =>
      `${item.id} ${item.recipient} ${item.owner} ${item.status} ${item.address}`.toLowerCase().includes(query),
    )
  }, [data?.exceptions, search])

  const audit = useMemo(() => {
    const query = activitySearch.trim().toLowerCase()
    return (data?.audit || []).filter(item =>
      `${item.event_type || ''} ${item.summary || ''} ${item.shipment_id}`.toLowerCase().includes(query),
    )
  }, [data?.audit, activitySearch])

  const activeShipments = (data?.shipments || []).filter(item => !['delivered', 'cancelled'].includes(item.status)).length
  const today = new Intl.DateTimeFormat('en-IN', { weekday: 'short', day: 'numeric', month: 'short' }).format(new Date())
  const notificationCount = data?.notifications.length || 0

  if (loading) return <LoadingScreen />
  if (!data) {
    return (
      <main className="load-error-page">
        <div className="load-error-card">
          <div className="brand-mark"><Waypoints size={22} /></div>
          <p className="eyebrow">DISPATCHOS DEMO</p>
          <h1>We couldn’t load your workspace</h1>
          <p>{actionNotice || 'Check that the app is running, then try again.'}</p>
          <button className="primary-button" onClick={() => void activatePersona(userId)}><RefreshCw size={16} /> Try again</button>
        </div>
      </main>
    )
  }

  const displayName = data.user.name.split(' · ')[0]
  const navItems: { id: View; label: string; icon: ReactNode; count?: number }[] = [
    { id: 'overview', label: 'Overview', icon: <Command size={18} /> },
    { id: 'route', label: 'My route', icon: <MapPin size={18} /> },
    { id: 'exceptions', label: 'Exceptions', icon: <Package size={18} />, count: data.stats.open_exceptions },
    { id: 'activity', label: 'Activity', icon: <Activity size={18} /> },
  ]

  return (
    <div className={`app-shell ${sidebarCollapsed ? 'nav-collapsed' : ''}`}>
      {mobileNav && <button className="mobile-scrim" onClick={() => setMobileNav(false)} aria-label="Close navigation" />}

      <aside className={`sidebar ${mobileNav ? 'sidebar-open' : ''}`} aria-label="Main navigation">
        <div className="brand">
          <div className="brand-mark"><Waypoints size={21} strokeWidth={2.4} /></div>
          <div className="brand-name">dispatch<span>OS</span></div>
          <button className="icon-button sidebar-collapse" aria-label={sidebarCollapsed ? 'Expand navigation' : 'Collapse navigation'} onClick={() => setSidebarCollapsed(value => !value)}>
            <PanelLeftClose size={17} />
          </button>
        </div>

        <div className="workspace-switch">
          <div className="workspace-icon">P</div>
          <div className="workspace-copy"><strong>Pune operations</strong><span>Sample workspace</span></div>
          <ChevronDown size={15} />
        </div>

        <p className="nav-label">WORKSPACE</p>
        <nav className="main-nav">
          {navItems.map(item => (
            <button key={item.id} className={view === item.id ? 'active' : ''} aria-current={view === item.id ? 'page' : undefined} onClick={() => { setView(item.id); setMobileNav(false) }}>
              {item.icon}<span>{item.label}</span>
              {item.count ? <span className="nav-count">{item.count}</span> : null}
            </button>
          ))}
        </nav>

        <button className="route-card" onClick={() => { setView('route'); setMobileNav(false) }}>
          <span className="route-icon"><MapPin size={17} /></span>
          <span className="route-copy"><strong>Central Pune</strong><small>{data.shipments.length} shipments · {data.stats.open_exceptions} open</small></span>
          <ArrowUpRight size={16} />
        </button>

        <div className="sidebar-spacer" />
        <div className="sidebar-status"><span className="status-dot" /><div><strong>Sample data ready</strong><small>Local demo workspace</small></div></div>
        <div className="profile-card"><div className="avatar avatar-user">{displayName.charAt(0)}</div><div className="profile-info"><strong>{displayName}</strong><span>Delivery executive</span></div><ChevronDown size={15} /></div>
      </aside>

      <main className="main-area">
        <header className="topbar">
          <button className="mobile-menu icon-button" aria-label="Open navigation" onClick={() => setMobileNav(true)}><Command size={19} /></button>
          <div className="breadcrumb"><span>DispatchOS</span><span className="crumb-sep">/</span><strong>{navItems.find(item => item.id === view)?.label}</strong></div>
          <div className="topbar-actions">
            <span className="demo-chip"><span className="status-dot" /> SAMPLE DATA</span>
            <span className="updated-label">{lastUpdated ? `Updated ${lastUpdated.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })}` : 'Not synced'}</span>
            <button className={`icon-button refresh-button ${refreshing ? 'is-refreshing' : ''}`} aria-label="Refresh dashboard" title="Refresh dashboard" disabled={refreshing} onClick={() => void refresh()}><RefreshCw size={17} /></button>
            <div className="notification-wrap" ref={notificationRef}>
              <button className="icon-button notification-button" aria-label={`Notifications${notificationCount ? `, ${notificationCount} updates` : ''}`} aria-expanded={notificationOpen} onClick={() => setNotificationOpen(open => !open)}>
                <Bell size={18} />{notificationCount > 0 && <span className="notification-count">{notificationCount}</span>}
              </button>
              {notificationOpen && <div className="notification-popover">
                <div className="notification-heading"><div><strong>Dispatch updates</strong><span>{notificationCount ? `${notificationCount} recent updates` : 'Nothing new'}</span></div><button className="icon-button" aria-label="Close notifications" onClick={() => setNotificationOpen(false)}><X size={16} /></button></div>
                {notificationCount ? <div className="notification-list">{data.notifications.slice(0, 5).map(item => <article className="notification-item" key={item.id}><span className="notification-icon"><Radio size={15} /></span><div><strong>{item.title || 'Shipment update'}</strong><p>{item.body || item.summary}</p><small>{item.shipment_id} · {timeAgo(item.created_at)}</small></div></article>)}</div> : <div className="notification-empty">Updates will appear here when an exception changes.</div>}
              </div>}
            </div>
            <div className="top-divider" />
            <div className="avatar top-avatar" title={displayName}>{displayName.charAt(0)}</div>
          </div>
        </header>

        <div className="content-wrap">
          {refreshError && <div className="inline-alert" role="alert"><AlertTriangle size={17} /><span>{refreshError}</span><button className="text-link" onClick={() => void refresh()}>Try again</button></div>}
          <section className="page-heading">
            <div className="heading-copy">
              <div className="eyebrow"><span className="eyebrow-line" /> {today.toUpperCase()} <span className="eyebrow-dot">·</span> PUNE OPERATIONS</div>
              <h1>{view === 'overview' ? `${greeting()}, ` : ''}<em>{view === 'overview' ? firstName(data.user) : navItems.find(item => item.id === view)?.label}</em></h1>
              <p>{view === 'overview' ? 'Your route at a glance. Pick up the next delivery exception.' : view === 'route' ? 'Track every assigned shipment and open a quick action when needed.' : view === 'exceptions' ? 'Find the deliveries that need a follow-up.' : 'A searchable record of recent shipment changes.'}</p>
            </div>
            <div className="heading-controls">
              <label className="user-select-label" htmlFor="demo-user">DEMO PERSONA</label>
              <div className="select-wrap"><select id="demo-user" value={userId} onChange={event => { shutdownVoice(); setMessages([]); setData(null); setUserId(event.target.value) }}>{PEOPLE.map(person => <option key={person.id} value={person.id}>{person.name}</option>)}</select><ChevronDown size={15} /></div>
              <div className="date-chip"><Clock3 size={16} /><span>{today}</span></div>
            </div>
          </section>

          {view === 'overview' && <>
            <section className="metrics-grid" aria-label="Route summary">
              <Metric icon={<Package size={18} />} label="Open exceptions" value={data.stats.open_exceptions} note="Need a follow-up" tone="amber" />
              <Metric icon={<PackageCheck size={18} />} label="Rescheduled" value={data.stats.rescheduled} note="New delivery window set" tone="green" />
              <Metric icon={<AlertTriangle size={18} />} label="On hold" value={data.stats.needs_review} note="Waiting for review" tone="rose" />
              <Metric icon={<Truck size={18} />} label="Active shipments" value={activeShipments} note={`Of ${data.shipments.length} assigned`} tone="blue" />
            </section>

            <section className="workbench-grid voice-only-workbench">
              <VoiceCard
                messages={messages} voiceState={voiceState} voiceError={voiceError}
                onStart={() => void startVoice()} onStop={shutdownVoice}
              />
            </section>

            <section className="lower-grid">
              <section className="panel">
                <PanelHeader title="Needs attention" subtitle="Your most recent delivery exceptions" action={<button className="text-link" onClick={() => setView('exceptions')}>View all <ArrowUpRight size={15} /></button>} />
                <ShipmentTable items={exceptions.slice(0, 4)} emptyText="No exceptions need attention right now." />
              </section>
              <section className="panel activity-panel">
                <PanelHeader title="Recent activity" subtitle="Latest recorded shipment changes" action={<button className="text-link" onClick={() => setView('activity')}>Open log <ArrowUpRight size={15} /></button>} />
                <ActivityList items={data.audit.slice(0, 4)} />
              </section>
            </section>
          </>}

          {view === 'route' && <section className="panel full-panel">
            <PanelHeader title="Central Pune route" subtitle={`${activeShipments} active shipments · sample route data`} action={<span className="route-summary"><MapPin size={15} /> Pune, Maharashtra</span>} />
            <ShipmentTable items={data.shipments} showAddress emptyText="No shipments are assigned to this demo persona." />
          </section>}

          {view === 'exceptions' && <section className="panel full-panel">
            <PanelHeader title="Exception queue" subtitle={`${exceptions.length} matching shipments need attention`} action={<SearchField value={search} onChange={setSearch} placeholder="Search shipment, recipient, address" />} />
            <ShipmentTable items={exceptions} showAddress emptyText={search ? 'No exceptions match your search.' : 'The exception queue is clear.'} />
          </section>}

          {view === 'activity' && <section className="panel full-panel">
            <PanelHeader title="Activity history" subtitle={`${audit.length} matching audit events`} action={<SearchField value={activitySearch} onChange={setActivitySearch} placeholder="Search event, shipment, or detail" />} />
            <div className="audit-list">{audit.map(item => <article className="audit-row" key={item.id}>
              <span className="audit-time">{new Date(item.created_at).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })}</span>
              <span className="audit-event">{(item.event_type || 'event').replaceAll('_', ' ')}</span>
              <span className="audit-summary">{item.summary}</span>
              <strong>{item.shipment_id}</strong>
            </article>)}{audit.length === 0 && <div className="empty-state">{activitySearch ? 'No activity matches that search.' : 'No activity has been recorded yet.'}</div>}</div>
          </section>}

          <footer className="page-footer"><span>DispatchOS <i>·</i> Voice-first exception management</span><span><span className="status-dot" /> Prototype data only</span></footer>
        </div>
      </main>
    </div>
  )
}

function LoadingScreen() {
  return <main className="loading-screen"><div className="brand-mark"><Waypoints size={22} /></div><div className="loading-copy"><strong>Preparing your route</strong><span>Loading the sample operations workspace…</span></div><span className="loading-bar"><i /></span></main>
}

function Metric({ icon, label, value, note, tone }: { icon: ReactNode; label: string; value: number; note: string; tone: string }) {
  return <article className={`metric-card metric-${tone}`}><div className="metric-top"><span className="metric-icon">{icon}</span><span className="metric-label">{label}</span></div><div className="metric-bottom"><strong>{String(value).padStart(2, '0')}</strong><span>{note}</span></div></article>
}

function PanelHeader({ title, subtitle, action }: { title: string; subtitle: string; action?: ReactNode }) {
  return <header className="panel-header"><div><h2>{title}</h2><p>{subtitle}</p></div>{action}</header>
}

function SearchField({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder: string }) {
  const inputRef = useRef<HTMLInputElement | null>(null)
  useEffect(() => {
    const focusSearch = (event: KeyboardEvent) => {
      const target = event.target
      if (event.key !== '/' || event.altKey || event.ctrlKey || event.metaKey || (target instanceof HTMLElement && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)))) return
      event.preventDefault()
      inputRef.current?.focus()
    }
    window.addEventListener('keydown', focusSearch)
    return () => window.removeEventListener('keydown', focusSearch)
  }, [])
  return <label className="search-field"><Search size={17} /><input ref={inputRef} value={value} onChange={event => onChange(event.target.value)} placeholder={placeholder} /><span className="search-shortcut" aria-hidden="true">/</span></label>
}

function ShipmentTable({ items, emptyText, showAddress = false }: { items: Shipment[]; emptyText: string; showAddress?: boolean }) {
  if (items.length === 0) return <div className="empty-state"><span className="empty-icon"><Check size={18} /></span><strong>{emptyText}</strong></div>
  return <div className="table-wrap"><table className="shipment-table"><thead><tr><th>SHIPMENT</th><th>RECIPIENT</th>{showAddress && <th>ADDRESS</th>}<th>STATUS</th><th>OWNER</th><th>DELIVERY WINDOW</th></tr></thead><tbody>{items.map(item => {
    const status = STATUS[item.status] || { label: item.status.replaceAll('_', ' '), tone: 'neutral' }
    return <tr key={item.id}>
      <td><strong className="shipment-link">{item.id}</strong></td>
      <td><div className="recipient-cell"><span>{item.recipient}</span>{!showAddress && <small>{item.address}</small>}</div></td>
      {showAddress && <td className="address-cell">{item.address}</td>}
      <td><span className={`status-badge ${status.tone}`}><i />{status.label}</span></td>
      <td><span className="owner"><span className="avatar tiny-avatar">{item.owner.charAt(0)}</span>{item.owner.split(' · ').at(-1)}</span></td>
      <td>{item.slot || <span className="muted-cell">Not scheduled</span>}</td>
    </tr>
  })}</tbody></table></div>
}

function ActivityList({ items }: { items: FeedItem[] }) {
  if (items.length === 0) return <div className="empty-state compact-empty">No recent activity yet.</div>
  return <div className="activity-list">{items.map((item, index) => <article className="activity-item" key={item.id}>
    <div className={`activity-marker marker-${index % 3}`}>{item.event_type === 'damage_reported' ? <AlertTriangle size={14} /> : <Check size={14} />}</div>
    <div className="activity-copy"><p>{item.summary}</p><span>{item.shipment_id}<i>·</i>{timeAgo(item.created_at)}</span></div>
  </article>)}</div>
}

function VoiceCard({ messages, voiceState, voiceError, onStart, onStop }: {
  messages: Message[]; voiceState: 'idle' | 'connecting' | 'listening' | 'error'; voiceError: string;
  onStart: () => void; onStop: () => void
}) {
  const connected = voiceState === 'listening'
  const label = connected ? 'CONNECTED' : voiceState === 'connecting' ? 'CONNECTING' : voiceState === 'error' ? 'CHECK CONNECTION' : 'VOICE READY'
  return <section className="voice-card">
    <div className="voice-card-heading"><div className="voice-title"><span className="voice-icon"><AudioLines size={19} /></span><div><h2>Dispatch voice</h2><p>Talk through an exception and review the proposed action.</p></div></div><span className={`live-pill ${connected ? 'live-pill-on' : ''}`}><i />{label}</span></div>
    <div className="voice-conversation" aria-live="polite">
      {messages.length ? messages.slice(-4).map((message, index) => <article className={`chat-row ${message.speaker}`} key={`${message.text}-${index}`}>
        <span className={`chat-avatar ${message.speaker === 'you' ? 'you-avatar' : ''}`}>{message.speaker === 'you' ? <Truck size={15} /> : <Waypoints size={15} />}</span>
        <div className="chat-message"><span>{message.speaker === 'you' ? 'YOU' : 'DISPATCHOS'} <small>{message.speaker === 'you' ? 'You said' : 'Voice assistant'}</small></span><p>{message.text}</p></div>
      </article>) : <div className="voice-empty"><span className="voice-empty-mark"><AudioLines size={22} /></span><div><strong>Your voice workspace is ready</strong><p>Start a session, then describe the delivery issue. You’ll review every action before it’s saved.</p></div></div>}
    </div>
    {voiceError && <div className="voice-error" role="alert"><AlertTriangle size={16} />{voiceError}</div>}
    <div className="voice-controls">
      <button className={`mic-button ${connected ? 'mic-active' : ''}`} onClick={connected || voiceState === 'connecting' ? onStop : onStart} aria-label={connected ? 'Stop voice session' : voiceState === 'error' ? 'Reconnect voice session' : 'Start voice session'}>
        {connected ? <MicOff size={20} /> : voiceState === 'connecting' ? <span className="spinner" /> : <Mic size={20} />}
      </button>
      <div className="voice-hint"><strong>{connected ? 'Listening now' : voiceState === 'connecting' ? 'Connecting securely…' : voiceState === 'error' ? 'Voice needs attention' : 'Start a live session'}</strong><span>{connected ? 'Marathi, Hindi, English or Hinglish' : 'Microphone permission is required'}</span></div>
      <div className={`voice-wave ${connected ? 'voice-wave-active' : ''}`} aria-hidden="true">{Array.from({ length: 17 }, (_, i) => <i key={i} />)}</div>
    </div>
    <div className="voice-footer"><span><ShieldCheck size={15} /> Lookup, updates, and confirmation are handled by voice</span><span><Volume2 size={15} /> Audio isn’t stored by this demo</span></div>
  </section>
}

