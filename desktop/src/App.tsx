// Bir cihazın ekranı: solda durum ve konuşma, sağda tool kartları; odak yerleşimi Focus.tsx'te. Son çalışan tool'un kartı
// öne (sol üste) gelir, ötekiler yer açarak kayar. Renk yoğunluğu panelinkiyle aynı dildir.
import { AnimatePresence, LayoutGroup, motion } from 'motion/react'
import { useEffect, useState, type CSSProperties, type FormEvent } from 'react'
import logo from '../../panel/src/mayen-yazi.svg?raw'
import { YERLESIM } from '../../panel/src/hareket'
import { Panel } from '../../panel/src/parts'
import { THEME } from '../../panel/src/theme'
import { CardBody, failed, FAULT, TITLE } from './cards'
import { Focus } from './Focus'
import { Mark, type MarkState } from './Mark'
import { isNight, useScreen, type Card, type Connection, type Mode, type Screen } from './screen'

const LOGO = logo
  .replace(/<rect[^>]*\/>/, '')
  .replace(/viewBox="0 0 (\S+) 200"/, (_, w: string) => `viewBox="40 71 ${+w - 80} 58" height="20"`)

const CONNECTION: Record<Connection, string> = {
  connecting: 'connecting',
  live: 'live',
  lost: 'reconnecting',
}

const STATE: Record<MarkState, string> = {
  failed: 'failed',
  fault: 'fault',
  offline: 'no connection',
  idle: 'idle',
  listening: 'listening',
  thinking: 'thinking',
  speaking: 'speaking',
  awaiting_confirmation: 'awaiting confirmation',
}

const ALERT_MS = 8000

function useNow(ms: number) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const i = setInterval(() => setNow(Date.now()), ms)
    return () => clearInterval(i)
  }, [ms])
  return now
}

const FAIL_MS = 1600

// Deneme kipi (D tuşu): konuşmadan bütün durumları sırayla gösterir
const DEMO: MarkState[] = ['idle', 'listening', 'thinking', 'speaking', 'awaiting_confirmation', 'failed', 'fault', 'offline']

function typing(e: KeyboardEvent) {
  const el = e.target
  return el instanceof HTMLElement && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)
}

function useDemo() {
  const [on, setOn] = useState(false)
  const [i, setI] = useState(0)
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (!typing(e) && (e.key === 'd' || e.key === 'D')) setOn(v => !v) }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [])
  useEffect(() => {
    if (!on) return
    setI(0)
    const t = setInterval(() => setI(k => (k + 1) % DEMO.length), 3500)
    return () => clearInterval(t)
  }, [on])
  return on ? DEMO[i] : null
}

// Odak: Mayen'e açtırılan oyun ya da video oynatıcı, yoksa gece saatleri. Tetikleyen ne olursa
// olsun yerleşim aynıdır. F elle açıp kapatır (deneme); durumdan gelen değişince el bırakılır.
function useFocus(screen: Screen, now: number): boolean {
  const auto = screen.activity !== null || isNight(screen.night, now)
  const [manual, setManual] = useState<boolean | null>(null)
  useEffect(() => { setManual(null) }, [auto])
  useEffect(() => {
    const key = (e: KeyboardEvent) => { if (!typing(e) && (e.key === 'f' || e.key === 'F')) setManual(v => !(v ?? auto)) }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [auto])
  return manual ?? auto
}

// F11 pencereyi tam ekrana alır ya da çıkarır; pencere Python'undur (pywebview), sayfa yalnızca iletir
function useFullscreen() {
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key !== 'F11') return
      e.preventDefault()
      window.pywebview?.api.fullscreen()
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [])
}

function markState(screen: Screen, now: number): MarkState {
  if (screen.connection !== 'live') return 'offline'
  if (screen.fault) return 'fault'
  const last = screen.cards[0]
  if (last && failed(last) && now - last.at < FAIL_MS) return 'failed'
  return screen.state
}

function level(screen: Screen, now: number) {
  const recentFailure = screen.cards.some(c => failed(c) && now - c.at < ALERT_MS)
  if (screen.state === 'awaiting_confirmation' || recentFailure || screen.fault || screen.connection === 'lost') return 'alert'
  return screen.state === 'idle' ? 'calm' : 'active'
}

function Composer({ live }: { live: boolean }) {
  const [draft, setDraft] = useState('')
  const submit = (e: FormEvent) => {
    e.preventDefault()
    const text = draft.trim()
    if (!text || !live) return
    window.mayenApp?.sendText(text)
    setDraft('')
  }
  const canSend = live && draft.trim().length > 0
  return (
    <form onSubmit={submit} style={{ display: 'flex', gap: 8, paddingTop: 10, borderTop: '1px solid var(--kagit-4)', flex: 'none' }}>
      <input
        type="text"
        value={draft}
        onChange={e => setDraft(e.target.value)}
        placeholder={live ? 'Write a message…' : 'Connecting…'}
        style={{
          flex: 1, minWidth: 0, background: 'var(--zemin)', color: 'var(--kagit)',
          border: '1px solid var(--kagit-4)', padding: '9px 11px', fontSize: 15,
          fontFamily: 'var(--yazi)', outline: 'none', borderRadius: 0,
        }}
      />
      <button
        type="submit"
        disabled={!canSend}
        className="etiket"
        style={{
          background: 'none', border: '1px solid var(--kagit-4)', padding: '0 14px',
          cursor: canSend ? 'pointer' : 'default',
          color: canSend ? 'var(--isaret)' : 'var(--kagit-3)',
          borderColor: canSend ? 'var(--cerceve-vurgu)' : 'var(--kagit-4)',
        }}
      >
        send
      </button>
    </form>
  )
}

function Talk({ screen, compose }: { screen: Screen; compose: boolean }) {
  const end = useEnd(screen.words.length)
  return (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
      <div className="kaydir" ref={end} style={{ flex: 1, minHeight: 0 }}>
        {screen.words.map((w, i) => (
          <motion.div key={`${w.time}-${i}`} initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }}
            style={{ padding: '6px 0', display: 'flex', gap: 12, alignItems: 'baseline' }}>
            <span className="etiket" style={{ width: 54, flex: 'none',
                  color: w.party === 'assistant' ? 'var(--isaret)' : 'var(--kagit-3)' }}>
              {w.party === 'assistant' ? 'mayen' : (w.role ?? 'unknown')}
            </span>
            <span style={{ fontSize: 15, lineHeight: 1.4, opacity: w.interrupted ? 0.55 : 1 }}>{w.text}</span>
          </motion.div>
        ))}
      </div>
      {compose && <Composer live={screen.connection === 'live'} />}
    </div>
  )
}

function ServerForm({ current, onDone }: { current: string; onDone: () => void }) {
  const [value, setValue] = useState(current)
  const submit = (e: FormEvent) => {
    e.preventDefault()
    const trimmed = value.trim()
    if (!trimmed) return
    window.mayenApp?.setServer(trimmed)
    onDone()
  }
  const canSave = value.trim().length > 0
  return (
    <main style={{ flex: 1, minHeight: 0, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
      <div style={{ width: '100%', maxWidth: 420 }}>
        <Panel id="server" title="Server" accent order={0}>
          <form onSubmit={submit} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <label className="etiket soluk" htmlFor="mayen-server-input">core address</label>
            <input
              id="mayen-server-input"
              type="text"
              inputMode="url"
              autoCapitalize="off"
              autoCorrect="off"
              spellCheck={false}
              value={value}
              onChange={e => setValue(e.target.value)}
              placeholder="100.121.105.84:8765"
              style={{
                width: '100%', background: 'var(--zemin)', color: 'var(--kagit)',
                border: '1px solid var(--kagit-4)', padding: '10px 12px', fontSize: 15,
                fontFamily: 'var(--sayi)', outline: 'none', borderRadius: 0,
              }}
            />
            <span className="soluk" style={{ fontSize: 12.5, lineHeight: 1.4 }}>
              Tailnet host and port of the Mayen server. The app picks /text or /voice automatically.
            </span>
            <div style={{ display: 'flex', gap: 12, justifyContent: 'flex-end', paddingTop: 4 }}>
              {current !== '' && (
                <button
                  type="button"
                  onClick={onDone}
                  className="etiket"
                  style={{ background: 'none', border: '1px solid var(--kagit-4)', padding: '9px 14px',
                           cursor: 'pointer', color: 'var(--kagit-3)' }}
                >
                  cancel
                </button>
              )}
              <button
                type="submit"
                disabled={!canSave}
                className="etiket"
                style={{
                  background: 'none', border: '1px solid', padding: '9px 16px',
                  cursor: canSave ? 'pointer' : 'default',
                  color: canSave ? 'var(--isaret)' : 'var(--kagit-3)',
                  borderColor: canSave ? 'var(--cerceve-vurgu)' : 'var(--kagit-4)',
                }}
              >
                connect
              </button>
            </div>
          </form>
        </Panel>
      </div>
    </main>
  )
}

function useEnd(count: number) {
  const [el, setEl] = useState<HTMLDivElement | null>(null)
  useEffect(() => { el?.scrollTo({ top: el.scrollHeight, behavior: 'smooth' }) }, [el, count])
  return setEl
}

// Ortadaki işaret ve durumun adı
function State({ screen, mark, demo, size, style }:
  { screen: Screen; mark: MarkState; demo: MarkState | null; size: number; style: CSSProperties }) {
  return (
    <section style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center',
                      minHeight: 0, ...style }}>
      <motion.div layoutId="mark" transition={YERLESIM}>
        <Mark state={mark} size={size} />
      </motion.div>
      <motion.span key={mark} className="etiket" initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }}
        style={{ fontSize: 13, color: mark === 'awaiting_confirmation' || mark === 'failed' || mark === 'fault' || mark === 'offline' ? 'var(--vurgu)' : 'var(--isaret)' }}>
        {mark === 'offline' && !demo ? CONNECTION[screen.connection]
          : mark === 'fault' && screen.fault ? FAULT[screen.fault.part] : STATE[mark]}
      </motion.span>
      {mark === 'fault' && screen.fault && (
        <motion.span key={screen.fault.detail} className="soluk" initial={{ opacity: 0 }} animate={{ opacity: 1 }}
          style={{ fontSize: 12, maxWidth: 320, textAlign: 'center', overflowWrap: 'anywhere' }}>
          {screen.fault.detail}
        </motion.span>
      )}
    </section>
  )
}

// Dikey ekran (telefon): üç sütun yerine üst üste işaret, konuşma ve son iki kart
const NARROW = '(max-aspect-ratio: 1/1)'
const SHORT = '(max-height: 600px)'

function useMedia(queryText: string) {
  const [matches, setMatches] = useState(() => matchMedia(queryText).matches)
  useEffect(() => {
    const query = matchMedia(queryText)
    const change = () => setMatches(query.matches)
    query.addEventListener('change', change)
    return () => query.removeEventListener('change', change)
  }, [queryText])
  return matches
}

function CardPanel({ card, order, first }: { card: Card; order: number; first: boolean }) {
  return (
    <Panel id={`card-${card.tool}`} title={TITLE[card.tool] ?? card.tool.replace(/_/g, ' ')}
      accent={first} order={order}>
      <motion.div key={card.at} initial={{ opacity: 0.4 }} animate={{ opacity: 1 }}>
        <CardBody card={card} />
      </motion.div>
    </Panel>
  )
}

function ModeToggle({ mode, onPick }: { mode: Mode; onPick: (m: Mode) => void }) {
  const item = (m: Mode) => (
    <button
      type="button"
      className="etiket"
      onClick={() => { if (m !== mode) onPick(m) }}
      style={{
        background: 'none', border: 'none', padding: 0, cursor: m === mode ? 'default' : 'pointer',
        color: m === mode ? 'var(--isaret)' : 'var(--kagit-3)',
      }}
    >
      {m}
    </button>
  )
  return (
    <span style={{ display: 'inline-flex', gap: 6, alignItems: 'baseline' }}>
      {item('text')}
      <span className="etiket soluk">/</span>
      {item('voice')}
    </span>
  )
}

export default function App() {
  const screen = useScreen()
  const now = useNow(200)
  const demo = useDemo()
  useFullscreen()
  const focus = useFocus(screen, now)
  const narrow = useMedia(NARROW)
  const short = useMedia(SHORT)
  const [editingServer, setEditingServer] = useState(false)
  const app = screen.app
  const needsServer = app !== null && app.server === ''
  const showServer = app !== null && (needsServer || editingServer)
  const compose = window.mayenApp !== undefined && app?.mode === 'text' && !needsServer
  const mark = demo ?? markState(screen, now)
  const lvl = demo
    ? (demo === 'awaiting_confirmation' || demo === 'failed' || demo === 'fault' || demo === 'offline' ? 'alert' : demo === 'idle' ? 'calm' : 'active')
    : level(screen, now)
  const showNarrowCards = narrow && !short && screen.cards.length > 0
  const narrowMarkSize = short ? 76 : (compose ? 116 : 180)
  const stop = window.pywebview?.api.stop ?? window.mayenApp?.stop
  const resumeProactive = window.pywebview?.api.resume_proactive ?? window.mayenApp?.resumeProactive

  return (
    <motion.div initial={THEME.calm} animate={THEME[lvl]} transition={{ duration: 0.9, ease: 'easeInOut' }}
      style={{ height: '100vh', display: 'flex', flexDirection: 'column', padding: narrow ? '14px 16px 16px' : '20px 28px 24px', background: 'var(--zemin)',
               // Geçişte kayan parçalar pencereden taşabilir; pencere kaydırılmaz, içerik kendi alanında kayar.
               overflow: 'hidden' }}>
      <AnimatePresence initial={false}>
      {(!focus || showServer) && (
      <motion.header key="header" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0, transition: { duration: 0.2 } }}
        style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginBottom: narrow ? 12 : 18, flex: 'none' }}>
        <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.6 }}
          style={{ display: 'flex', flex: 'none' }} dangerouslySetInnerHTML={{ __html: LOGO }} />
        <div style={{ display: 'flex', gap: narrow ? 12 : 22, alignItems: 'baseline', flexWrap: 'wrap', justifyContent: 'flex-end' }}>
          {demo && <span className="etiket vurgu">demo</span>}
          {screen.dnd.active && (
            <span className="etiket" style={{ color: 'var(--kagit-3)' }}>
              {screen.dnd.reason && screen.dnd.reason !== 'manual' ? `dnd · ${screen.dnd.reason}` : 'dnd'}
            </span>
          )}
          {screen.proactivePaused && (
            <>
              <span className="etiket vurgu">proactive off</span>
              {screen.connection === 'live' && resumeProactive && (
                <button type="button" className="etiket" onClick={() => resumeProactive()}
                  style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--isaret)' }}>
                  resume
                </button>
              )}
            </>
          )}
          {screen.connection === 'live' && stop && (
            <button type="button" className="etiket vurgu" onClick={() => stop()}
              style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer' }}>
              stop
            </button>
          )}
          {window.mayenApp && app && (
            <>
              <ModeToggle mode={app.mode} onPick={m => { setEditingServer(false); window.mayenApp?.setMode(m) }} />
              <button type="button" className="etiket" onClick={() => setEditingServer(v => !v)}
                style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer',
                         color: showServer ? 'var(--isaret)' : 'var(--kagit-3)' }}>
                server
              </button>
            </>
          )}
          {window.mayenApp && (
            <button type="button" className="etiket" onClick={() => window.mayenApp?.quit()}
              style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--kagit-3)' }}>
              quit
            </button>
          )}
          {!needsServer && (
            <motion.span key={screen.connection} className="etiket" initial={{ opacity: 0, y: -4 }} animate={{ opacity: 1, y: 0 }}
              style={{ color: screen.connection === 'live' ? 'var(--isaret)' : 'var(--vurgu)' }}>
              {CONNECTION[screen.connection]}
            </motion.span>
          )}
        </div>
      </motion.header>
      )}
      </AnimatePresence>

      {screen.error && <div className="etiket vurgu" style={{ marginBottom: 12 }}>{screen.error}</div>}

      <LayoutGroup>
        {showServer ? (
          <ServerForm key={app.server} current={app.server} onDone={() => setEditingServer(false)} />
        ) : focus ? <Focus screen={screen} mark={mark} now={now} /> : (
        narrow ? (
        <main style={{ flex: 1, minHeight: 0, display: 'grid', gap: 'var(--bosluk)',
                       gridTemplateColumns: 'repeat(2, minmax(0,1fr))',
                       gridTemplateRows: showNarrowCards ? 'auto minmax(0,1fr) minmax(0,0.7fr)' : 'auto minmax(0,1fr)' }}>
          <State screen={screen} mark={mark} demo={demo} size={narrowMarkSize} style={{ gridColumn: '1 / 3', gap: short ? 6 : 12 }} />
          <Panel id="talk" title="Conversation" order={1} style={{ gridColumn: '1 / 3' }}>
            <Talk screen={screen} compose={compose} />
          </Panel>
          {showNarrowCards && screen.cards.slice(0, 2).map((card, i) => (
            <CardPanel key={card.tool} card={card} order={i + 2} first={i === 0} />
          ))}
        </main>
        ) : (
        <main style={{ flex: 1, minHeight: 0, display: 'grid', gap: 'var(--bosluk)',
                       gridTemplateColumns: 'minmax(0,1fr) minmax(0,1.25fr) minmax(0,1fr)',
                       gridTemplateRows: 'repeat(3, minmax(0,1fr))' }}>
          <Panel id="talk" title="Conversation" order={1} style={{ gridColumn: 1, gridRow: '1 / 4' }}>
            <Talk screen={screen} compose={compose} />
          </Panel>
          <State screen={screen} mark={mark} demo={demo} size={320} style={{ gridColumn: 2, gridRow: '1 / 4', gap: 28 }} />
          <div style={{ gridColumn: 3, gridRow: '1 / 4', minHeight: 0, display: 'grid', gap: 'var(--bosluk)',
                        gridTemplateRows: 'repeat(3, minmax(0,1fr))' }}>
            {screen.cards.slice(0, 3).map((card, i) => (
              <CardPanel key={card.tool} card={card} order={i + 2} first={i === 0} />
            ))}
          </div>
        </main>
        )
        )}
      </LayoutGroup>
    </motion.div>
  )
}
