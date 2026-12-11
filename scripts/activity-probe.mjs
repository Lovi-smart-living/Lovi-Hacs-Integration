#!/usr/bin/env node
// Probe the Lovi activity prototype on a real hub. Needs Node 22+ (built-in WebSocket).
//
//   HA_URL=ws://homeassistant.local:8123/api/websocket HA_TOKEN=<llat> \
//     node scripts/activity-probe.mjs light.living_room turn_on
//
// Through the public tunnel, use wss://<hub>.lovi.life/api/websocket and also set
// LOVI_WAF_KEY=<key>. It is sent as the X-Lovi-Key header, like the Lovi worker does.
//
// Steps: lovi/info -> lovi/control (as a test person) -> lovi/activity/recent.
// With no arguments it only prints lovi/info and the recent events.
// Then press a wall switch, run an automation, or tap in the app, and run it again.

const url = process.env.HA_URL
const token = process.env.HA_TOKEN
if (!url || !token) {
  console.error('Set HA_URL (ws://host:8123/api/websocket) and HA_TOKEN (long-lived token).')
  process.exit(1)
}
const [entityId, service] = process.argv.slice(2)

const wafKey = process.env.LOVI_WAF_KEY
// Node's built-in WebSocket (undici) accepts a headers option.
const ws = wafKey ? new WebSocket(url, { headers: { 'X-Lovi-Key': wafKey } }) : new WebSocket(url)
let nextId = 1
const pending = new Map()

function call(payload) {
  const id = nextId++
  ws.send(JSON.stringify({ id, ...payload }))
  return new Promise((resolve) => pending.set(id, resolve))
}

ws.addEventListener('message', async (ev) => {
  const msg = JSON.parse(ev.data)
  if (msg.type === 'auth_required') {
    ws.send(JSON.stringify({ type: 'auth', access_token: token }))
  } else if (msg.type === 'auth_invalid') {
    console.error('Token rejected.')
    process.exit(1)
  } else if (msg.type === 'auth_ok') {
    await run()
    ws.close()
  } else if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg)
    pending.delete(msg.id)
  }
})

function show(title, msg) {
  console.log(`\n== ${title}`)
  console.log(JSON.stringify(msg.success ? msg.result : msg.error, null, 2))
}

async function run() {
  show('lovi/info', await call({ type: 'lovi/info' }))
  if (entityId && service) {
    const domain = entityId.split('.')[0]
    show(
      `lovi/control ${domain}.${service} ${entityId}`,
      await call({
        type: 'lovi/control',
        actor: { id: 'probe-person', name: 'Probe', source: 'app' },
        domain,
        service,
        service_data: {},
        target: { entity_id: entityId },
      }),
    )
    await new Promise((r) => setTimeout(r, 3000)) // cloud devices can answer late
  }
  const recent = await call({ type: 'lovi/activity/recent', limit: 20 })
  console.log('\n== recent (newest first)')
  for (const e of recent.result?.events ?? []) {
    const when = new Date(e.ts * 1000).toLocaleTimeString()
    const who = e.actor_name ?? e.actor_id ?? e.user_id ?? ''
    console.log(`${when}  ${e.entity_id}  ${e.from} -> ${e.to}  [${e.cause}${e.ref ? ' ' + e.ref : ''}${who ? ' by ' + who : ''}]`)
  }
  if (!recent.success) console.log(JSON.stringify(recent.error))
}

setTimeout(() => {
  console.error('Timed out.')
  process.exit(1)
}, 30000)
