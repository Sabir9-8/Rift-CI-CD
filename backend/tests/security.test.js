import { after, before, describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'events'
import { PassThrough } from 'stream'
import { createApp } from '../server.js'
import { buildChildSandboxEnv, validateRepoUrl } from '../middleware/security.js'

function createFakeSpawn(captured) {
  return function fakeSpawn(bin, args, opts) {
    const proc = new EventEmitter()
    proc.pid = 99999
    proc.stdin = new PassThrough()
    proc.stdout = new PassThrough()
    proc.stderr = new PassThrough()
    proc.kill = () => {}

    let stdinData = ''
    proc.stdin.on('data', (chunk) => {
      stdinData += chunk.toString()
    })
    proc.stdin.on('end', () => {
      captured.bin = bin
      captured.args = args
      captured.env = opts.env
      captured.stdinPayload = JSON.parse(stdinData)

      proc.stdout.write(
        'RESULT:' +
          JSON.stringify({
            success: true,
            branch_name: 'rift/fix-12345678',
            final_status: 'PASSED',
            errors_detected: 0,
            fixes_applied: 0,
            total_time_seconds: 1.2,
          }) +
          '\n'
      )
      proc.emit('close', 0)
    })

    return proc
  }
}

describe('Phase 1 Express security & child env isolation', () => {
  let server
  let baseUrl
  let capturedSpawn = {}

  const testEnv = {
    NODE_ENV: 'production',
    RIFT_ALLOW_MEMORY_QUEUE_PROD: 'true',
    RIFT_API_KEY: 'super-secret-api-key',
    ALLOWED_ORIGINS: 'https://riftagent-frontend.onrender.com',
    ALLOWED_REPO_OWNERS: 'allowed-org,Sabir9-8',
    GITHUB_TOKEN: 'ghp_host_secret_must_not_leak',
    OPENAI_API_KEY: 'sk-host_secret_must_not_leak',
    GEMINI_API_KEY: 'AIzaHostSecretMustNotLeak123456',
    GROQ_API_KEY: 'gsk_host_secret_must_not_leak_123',
    REDIS_URL: '',
    SANDBOX_DRIVER: 'local_venv',
    PR_POLICY: 'strict',
    BRANCH_MODE: 'per_run',
  }

  let appInstance

  before(async () => {
    appInstance = createApp({
      env: testEnv,
      sqlitePath: ':memory:',
      spawnFn: createFakeSpawn(capturedSpawn),
    })
    await new Promise((resolve) => {
      server = appInstance.listen(0, '127.0.0.1', () => {
        const { port } = server.address()
        baseUrl = `http://127.0.0.1:${port}`
        resolve()
      })
    })
  })

  after(async () => {
    if (server) {
      await new Promise((resolve) => server.close(resolve))
    }
    if (appInstance?.closeServices) {
      await appInstance.closeServices()
    }
  })

  it('exposes public health endpoint without auth', async () => {
    const res = await fetch(`${baseUrl}/api/health`)
    assert.equal(res.status, 200)
    const body = await res.json()
    assert.equal(body.status, 'ok')
    assert.equal(body.sandboxDriver, 'local_venv')
    assert.equal(body.prPolicy, 'strict')
    assert.equal(body.branchMode, 'per_run')
  })

  it('returns 401 on unauthenticated requests to /api/runs, /api/run-agent, and /api/status', async () => {
    const r1 = await fetch(`${baseUrl}/api/runs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    assert.equal(r1.status, 401)

    const r2 = await fetch(`${baseUrl}/api/run-agent`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer wrong-key' },
      body: JSON.stringify({}),
    })
    assert.equal(r2.status, 401)

    const r3 = await fetch(`${baseUrl}/api/status`)
    assert.equal(r3.status, 401)
  })

  it('fails closed when RIFT_API_KEY is unset', async () => {
    const unconfiguredApp = createApp({
      env: { NODE_ENV: 'production', RIFT_ALLOW_MEMORY_QUEUE_PROD: 'true' },
      sqlitePath: ':memory:',
    })
    const s = await new Promise((resolve) => {
      const srv = unconfiguredApp.listen(0, '127.0.0.1', () => resolve(srv))
    })
    try {
      const port = s.address().port
      const res = await fetch(`http://127.0.0.1:${port}/api/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      assert.equal(res.status, 401)
    } finally {
      await new Promise((resolve) => s.close(resolve))
      await unconfiguredApp.closeServices()
    }
  })

  it('rejects non-GitHub, SSRF, credentialed, and disallowed owner URLs with 400', async () => {
    const badUrls = [
      'http://github.com/Sabir9-8/Rift-CI-CD',
      'file:///etc/passwd',
      'ssh://git@github.com/Sabir9-8/Rift-CI-CD.git',
      'https://user:pass@github.com/Sabir9-8/Rift-CI-CD',
      'https://127.0.0.1/Sabir9-8/Rift-CI-CD',
      'https://github.com/../etc/passwd',
      'https://github.com/disallowed-org/repo',
    ]

    for (const repoUrl of badUrls) {
      const res = await fetch(`${baseUrl}/api/runs`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${testEnv.RIFT_API_KEY}`,
        },
        body: JSON.stringify({
          repoUrl,
          teamName: 'TEAM_A',
          leaderName: 'SABIR',
        }),
      })
      assert.equal(res.status, 400, `Expected 400 for ${repoUrl}`)
    }

    assert.equal(validateRepoUrl('https://github.com/Sabir9-8/Rift-CI-CD.git', testEnv).valid, true)
  })

  it('enforces CORS allowlist strictly', async () => {
    const allowedRes = await fetch(`${baseUrl}/api/health`, {
      headers: { Origin: 'https://riftagent-frontend.onrender.com' },
    })
    assert.equal(
      allowedRes.headers.get('access-control-allow-origin'),
      'https://riftagent-frontend.onrender.com'
    )

    const blockedRes = await fetch(`${baseUrl}/api/health`, {
      headers: { Origin: 'https://evil-attacker.example.com' },
    })
    assert.equal(blockedRes.headers.get('access-control-allow-origin'), null)
  })

  it('auto-allows RENDER_EXTERNAL_URL in production CORS allowlist', async () => {
    const renderApp = createApp({
      env: {
        NODE_ENV: 'production',
        RIFT_ALLOW_MEMORY_QUEUE_PROD: 'true',
        RIFT_API_KEY: 'k',
        RENDER_EXTERNAL_URL: 'https://rift-ci-cd-backend.onrender.com',
      },
      sqlitePath: ':memory:',
    })
    const srv = await new Promise((resolve) => {
      const s = renderApp.listen(0, '127.0.0.1', () => resolve(s))
    })
    try {
      const port = srv.address().port
      const res = await fetch(`http://127.0.0.1:${port}/api/health`, {
        headers: { Origin: 'https://rift-ci-cd-backend.onrender.com' },
      })
      assert.equal(
        res.headers.get('access-control-allow-origin'),
        'https://rift-ci-cd-backend.onrender.com'
      )

      const preflight = await fetch(`http://127.0.0.1:${port}/api/runs`, {
        method: 'OPTIONS',
        headers: {
          Origin: 'https://rift-ci-cd-backend.onrender.com',
          'Access-Control-Request-Method': 'POST',
          'Access-Control-Request-Headers': 'Content-Type,Authorization',
        },
      })
      assert.equal(preflight.status, 204)
      assert.equal(
        preflight.headers.get('access-control-allow-origin'),
        'https://rift-ci-cd-backend.onrender.com'
      )
    } finally {
      await new Promise((resolve) => srv.close(resolve))
      await renderApp.closeServices()
    }
  })

  it('omits host secrets from child sandboxEnv while forwarding payload via STDIN', async () => {
    for (const k of Object.keys(capturedSpawn)) delete capturedSpawn[k]
    const envCheck = buildChildSandboxEnv({ riftPath: '/app', env: testEnv })
    for (const secretKey of [
      'RIFT_API_KEY',
      'GITHUB_TOKEN',
      'OPENAI_API_KEY',
      'GEMINI_API_KEY',
      'GROQ_API_KEY',
      'REDIS_URL',
    ]) {
      assert.equal(Object.hasOwn(envCheck, secretKey), false)
    }

    const res = await fetch(`${baseUrl}/api/runs`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${testEnv.RIFT_API_KEY}`,
      },
      body: JSON.stringify({
        repoUrl: 'https://github.com/Sabir9-8/Rift-CI-CD',
        teamName: 'TEAM_A',
        leaderName: 'SABIR',
        retryLimit: 3,
      }),
    })
    assert.equal(res.status, 202)
    const body = await res.json()
    assert.equal(body.success, true)
    assert.ok(body.runId)

    // Wait briefly for queued worker execution
    let runBody = null
    for (let i = 0; i < 30; i += 1) {
      const statusRes = await fetch(`${baseUrl}/api/runs/${body.runId}`, {
        headers: { Authorization: `Bearer ${testEnv.RIFT_API_KEY}` },
      })
      runBody = await statusRes.json()
      if (runBody.run?.status === 'completed') break
      await new Promise((r) => setTimeout(r, 20))
    }

    assert.equal(runBody.run.status, 'completed')
    assert.equal(capturedSpawn.stdinPayload.repoUrl, 'https://github.com/Sabir9-8/Rift-CI-CD')
    assert.equal(capturedSpawn.stdinPayload.prPolicy, 'strict')
    assert.equal(capturedSpawn.stdinPayload.branchMode, 'per_run')
    assert.equal(capturedSpawn.stdinPayload.sandboxDriver, 'local_venv')
    assert.equal(capturedSpawn.stdinPayload.groqKey, testEnv.GROQ_API_KEY)

    assert.equal(Object.hasOwn(capturedSpawn.env, 'RIFT_API_KEY'), false)
    assert.equal(Object.hasOwn(capturedSpawn.env, 'GITHUB_TOKEN'), false)
    assert.equal(Object.hasOwn(capturedSpawn.env, 'OPENAI_API_KEY'), false)
    assert.equal(Object.hasOwn(capturedSpawn.env, 'GEMINI_API_KEY'), false)
    assert.equal(Object.hasOwn(capturedSpawn.env, 'GROQ_API_KEY'), false)
    assert.equal(Object.hasOwn(capturedSpawn.env, 'REDIS_URL'), false)
  })
})
