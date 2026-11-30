import { after, before, describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'events'
import { PassThrough } from 'stream'
import { createApp } from '../server.js'

function createConcurrentFakeSpawn(spawnLog) {
  return function fakeSpawn(_bin, _args, _opts) {
    const proc = new EventEmitter()
    proc.pid = Math.floor(Math.random() * 50000) + 10000
    proc.stdin = new PassThrough()
    proc.stdout = new PassThrough()
    proc.stderr = new PassThrough()

    let cancelled = false
    let finishTimer = null
    let iterTimer = null
    let stdinData = ''

    proc.kill = (sig) => {
      if (cancelled) return
      cancelled = true
      if (iterTimer) clearTimeout(iterTimer)
      if (finishTimer) clearTimeout(finishTimer)
      queueMicrotask(() => proc.emit('close', sig === 'SIGKILL' ? 137 : 143))
    }

    proc.stdin.on('data', (c) => {
      stdinData += c.toString()
    })

    proc.stdin.on('end', () => {
      const payload = JSON.parse(stdinData)
      spawnLog.push({ runId: payload.runId, startedAt: Date.now() })

      proc.stdout.write(
        'EVENT:' +
          JSON.stringify({
            type: 'STAGE_STARTED',
            run_id: payload.runId,
            stage: 'analyze_repo',
            branch_name: `rift/fix-${payload.runId.slice(0, 8)}`,
          }) +
          '\n'
      )

      iterTimer = setTimeout(() => {
        if (cancelled) return
        proc.stdout.write(
          'EVENT:' +
            JSON.stringify({
              type: 'ITERATION_UPDATE',
              run_id: payload.runId,
              iteration: 1,
              max_iterations: 5,
              status: 'passed',
              timestamp: '12:00:01',
            }) +
            '\n'
        )
      }, 60)

      finishTimer = setTimeout(() => {
        if (cancelled) return
        proc.stdout.write(
          'RESULT:' +
            JSON.stringify({
              run_id: payload.runId,
              success: true,
              branch_name: `rift/fix-${payload.runId.slice(0, 8)}`,
              final_status: 'PASSED',
              errors_detected: 1,
              fixes_applied: 1,
              pr_created: 42,
              pr_url: `${payload.repoUrl}/pull/42`,
              total_time_seconds: 0.12,
              score: { base_score: 100, speed_bonus: 10, efficiency_penalty: 0, final_score: 110 },
              ci_cd_timeline: [{ iteration: 1, max_iterations: 5, status: 'passed', timestamp: '12:00:01' }],
              fixes: [{ file: 'app.py', bug_type: 'LINTING', line_number: 1, status: 'Fixed' }],
            }) +
            '\n'
        )
        proc.emit('close', 0)
      }, 150)
    })

    return proc
  }
}

async function readAllSseEvents(url, headers) {
  const res = await fetch(url, { headers })
  assert.equal(res.status, 200)
  const text = await res.text()
  const events = []
  let hasHeartbeat = false
  for (const frame of text.split(/\r?\n\r?\n/)) {
    if (frame.trim().startsWith(': heartbeat')) {
      hasHeartbeat = true
      continue
    }
    const dataLine = frame
      .split(/\r?\n/)
      .find((l) => l.startsWith('data:'))
    if (!dataLine) continue
    events.push(JSON.parse(dataLine.slice(5).trim()))
  }
  return { events, hasHeartbeat }
}

describe('Phase 2 concurrency, SQLite WAL persistence, SSE, and targeted cancel', () => {
  let appInstance
  let server
  let baseUrl
  const spawnLog = []
  const env = {
    NODE_ENV: 'development',
    RIFT_API_KEY: 'phase2-secret-key',
    WORKER_CONCURRENCY: '2',
  }
  const authHeaders = {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${env.RIFT_API_KEY}`,
  }

  before(async () => {
    appInstance = createApp({
      env,
      sqlitePath: ':memory:',
      heartbeatMs: 35,
      spawnFn: createConcurrentFakeSpawn(spawnLog),
    })
    await new Promise((resolve) => {
      server = appInstance.listen(0, '127.0.0.1', () => {
        baseUrl = `http://127.0.0.1:${server.address().port}`
        resolve()
      })
    })
  })

  after(async () => {
    if (server) await new Promise((resolve) => server.close(resolve))
    if (appInstance?.closeServices) await appInstance.closeServices()
  })

  it('runs concurrent requests independently and streams live SSE with heartbeats', async () => {
    const [r1, r2] = await Promise.all([
      fetch(`${baseUrl}/api/runs`, {
        method: 'POST',
        headers: authHeaders,
        body: JSON.stringify({
          repoUrl: 'https://github.com/owner/repo-one',
          teamName: 'TEAM_A',
          leaderName: 'ALICE',
          token: 'ghp_ephemeral_token_should_not_persist',
        }),
      }),
      fetch(`${baseUrl}/api/runs`, {
        method: 'POST',
        headers: authHeaders,
        body: JSON.stringify({
          repoUrl: 'https://github.com/owner/repo-two',
          teamName: 'TEAM_B',
          leaderName: 'BOB',
        }),
      }),
    ])

    assert.equal(r1.status, 202)
    assert.equal(r2.status, 202)
    const body1 = await r1.json()
    const body2 = await r2.json()
    assert.notEqual(body1.runId, body2.runId)

    const [sse1, sse2] = await Promise.all([
      readAllSseEvents(`${baseUrl}/api/runs/${body1.runId}/events`, authHeaders),
      readAllSseEvents(`${baseUrl}/api/runs/${body2.runId}/events`, authHeaders),
    ])

    assert.ok(sse1.hasHeartbeat)
    assert.ok(sse1.events.some((e) => e.type === 'ITERATION_UPDATE'))
    assert.equal(sse1.events.at(-1).type, 'RUN_COMPLETED')
    assert.equal(sse2.events.at(-1).type, 'RUN_COMPLETED')

    // Verify SQLite stores both runs independently and never stores user tokens
    const listRes = await fetch(`${baseUrl}/api/runs`, { headers: authHeaders })
    const listBody = await listRes.json()
    assert.ok(listBody.runs.length >= 2)

    const run1Res = await fetch(`${baseUrl}/api/runs/${body1.runId}`, { headers: authHeaders })
    const run1Json = await run1Res.json()
    assert.equal(run1Json.run.status, 'completed')
    assert.equal(run1Json.run.prNumber, 42)
    assert.equal(run1Json.run.prUrl, 'https://github.com/owner/repo-one/pull/42')
    assert.equal(JSON.stringify(run1Json).includes('ghp_ephemeral_token_should_not_persist'), false)

    // Replay SSE after completion returns immediately with full stored history
    const replay = await readAllSseEvents(`${baseUrl}/api/runs/${body1.runId}/events`, authHeaders)
    assert.equal(replay.events.at(-1).type, 'RUN_COMPLETED')
  })

  it('cancels only the targeted runId without interrupting a sibling concurrent run', async () => {
    const [rA, rB] = await Promise.all([
      fetch(`${baseUrl}/api/runs`, {
        method: 'POST',
        headers: authHeaders,
        body: JSON.stringify({
          repoUrl: 'https://github.com/owner/cancel-me',
          teamName: 'TEAM_C',
          leaderName: 'CAROL',
        }),
      }),
      fetch(`${baseUrl}/api/runs`, {
        method: 'POST',
        headers: authHeaders,
        body: JSON.stringify({
          repoUrl: 'https://github.com/owner/keep-running',
          teamName: 'TEAM_D',
          leaderName: 'DAVE',
        }),
      }),
    ])

    const a = await rA.json()
    const b = await rB.json()

    await new Promise((r) => setTimeout(r, 25))
    const cancelRes = await fetch(`${baseUrl}/api/runs/${a.runId}/cancel`, {
      method: 'POST',
      headers: authHeaders,
    })
    assert.equal(cancelRes.status, 200)

    const [sseA, sseB] = await Promise.all([
      readAllSseEvents(`${baseUrl}/api/runs/${a.runId}/events`, authHeaders),
      readAllSseEvents(`${baseUrl}/api/runs/${b.runId}/events`, authHeaders),
    ])

    assert.equal(sseA.events.at(-1).type, 'RUN_CANCELLED')
    assert.equal(sseB.events.at(-1).type, 'RUN_COMPLETED')
  })

  it('requires REDIS_URL in production unless explicitly overridden', async () => {
    const prodApp = createApp({
      env: { NODE_ENV: 'production', RIFT_API_KEY: 'k' },
      sqlitePath: ':memory:',
    })
    const srv = await new Promise((resolve) => {
      const s = prodApp.listen(0, '127.0.0.1', () => resolve(s))
    })
    try {
      const port = srv.address().port
      const res = await fetch(`http://127.0.0.1:${port}/api/health`)
      assert.equal(res.status, 503)
      const body = await res.json()
      assert.equal(body.status, 'degraded')
      assert.equal(body.queueMode, 'memory')
    } finally {
      await new Promise((resolve) => srv.close(resolve))
      await prodApp.closeServices()
    }
  })
})
