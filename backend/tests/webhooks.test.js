import crypto from 'crypto'
import { after, before, describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'events'
import { PassThrough } from 'stream'
import { createApp } from '../server.js'

function signPayload(rawJson, secret) {
  return 'sha256=' + crypto.createHmac('sha256', secret).update(rawJson, 'utf8').digest('hex')
}

function createWebhookFakeSpawn(capturedPayloads) {
  return function fakeSpawn(_bin, _args, _opts) {
    const proc = new EventEmitter()
    proc.pid = 77777
    proc.stdin = new PassThrough()
    proc.stdout = new PassThrough()
    proc.stderr = new PassThrough()
    proc.kill = () => {}

    let stdinData = ''
    proc.stdin.on('data', (c) => {
      stdinData += c.toString()
    })
    proc.stdin.on('end', () => {
      const payload = JSON.parse(stdinData)
      capturedPayloads.push(payload)
      setTimeout(() => {
        proc.stdout.write(
          'RESULT:' +
            JSON.stringify({
              run_id: payload.runId,
              success: true,
              branch_name: `rift/fix-${payload.runId.slice(0, 8)}`,
              final_status: 'PASSED',
              errors_detected: 1,
              fixes_applied: 1,
              total_time_seconds: 0.5,
            }) +
            '\n'
        )
        proc.emit('close', 0)
      }, 20)
    })
    return proc
  }
}

describe('Phase 4 GitHub webhook HMAC verification, loop guard, and SHA deduplication', () => {
  let appInstance
  let server
  let baseUrl
  const capturedPayloads = []
  const webhookSecret = 'whsec_test_secret_12345'

  const env = {
    NODE_ENV: 'development',
    RIFT_API_KEY: 'api-key',
    GITHUB_WEBHOOK_SECRET: webhookSecret,
    ALLOWED_REPO_OWNERS: 'Sabir9-8,allowed-org',
    PR_POLICY: 'strict',
    SANDBOX_DRIVER: 'local_venv',
  }

  before(async () => {
    appInstance = createApp({
      env,
      sqlitePath: ':memory:',
      spawnFn: createWebhookFakeSpawn(capturedPayloads),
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

  it('rejects missing or invalid X-Hub-Signature-256 with 401', async () => {
    const raw = JSON.stringify({ action: 'completed' })
    const r1 = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-GitHub-Event': 'workflow_run' },
      body: raw,
    })
    assert.equal(r1.status, 401)

    const r2 = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': 'workflow_run',
        'X-Hub-Signature-256': 'sha256=deadbeef',
      },
      body: raw,
    })
    assert.equal(r2.status, 401)
  })

  it('handles ping and ignores non-failure events', async () => {
    const pingBody = JSON.stringify({ zen: 'Design for failure.' })
    const pingRes = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': 'ping',
        'X-Hub-Signature-256': signPayload(pingBody, webhookSecret),
      },
      body: pingBody,
    })
    assert.equal(pingRes.status, 200)

    const passBody = JSON.stringify({
      action: 'completed',
      workflow_run: { conclusion: 'success', head_branch: 'main', head_sha: 'aaa111' },
      repository: { html_url: 'https://github.com/Sabir9-8/Rift-CI-CD' },
    })
    const passRes = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': 'workflow_run',
        'X-Hub-Signature-256': signPayload(passBody, webhookSecret),
      },
      body: passBody,
    })
    assert.equal(passRes.status, 202)
    assert.equal((await passRes.json()).accepted, false)
  })

  it('ignores Rift remediation branches to prevent infinite trigger loops', async () => {
    for (const branch of ['rift/fix-12345678', 'TEAM_LEADER_AI_Fix']) {
      const body = JSON.stringify({
        action: 'completed',
        workflow_run: { conclusion: 'failure', head_branch: branch, head_sha: 'bbb222' },
        repository: { html_url: 'https://github.com/Sabir9-8/Rift-CI-CD' },
      })
      const res = await fetch(`${baseUrl}/api/webhooks/github`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-GitHub-Event': 'workflow_run',
          'X-Hub-Signature-256': signPayload(body, webhookSecret),
        },
        body,
      })
      assert.equal(res.status, 200)
      const json = await res.json()
      assert.equal(json.accepted, false)
      assert.match(json.reason, /loop/i)
    }
  })

  it('enqueues signed failure webhooks and deduplicates repeat events for the same SHA', async () => {
    const sha = 'cafebabe1234567890'
    const wfBody = JSON.stringify({
      action: 'completed',
      workflow_run: {
        conclusion: 'failure',
        head_branch: 'main',
        head_sha: sha,
      },
      repository: { html_url: 'https://github.com/Sabir9-8/Rift-CI-CD' },
    })

    const res1 = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': 'workflow_run',
        'X-Hub-Signature-256': signPayload(wfBody, webhookSecret),
      },
      body: wfBody,
    })
    assert.equal(res1.status, 202)
    const body1 = await res1.json()
    assert.equal(body1.accepted, true)
    assert.ok(body1.branchName.startsWith('rift/fix-'))

    // Same SHA via check_suite must deduplicate cleanly
    const csBody = JSON.stringify({
      action: 'completed',
      check_suite: {
        conclusion: 'failure',
        head_branch: 'main',
        head_sha: sha,
      },
      repository: { html_url: 'https://github.com/Sabir9-8/Rift-CI-CD' },
    })
    const res2 = await fetch(`${baseUrl}/api/webhooks/github`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': 'check_suite',
        'X-Hub-Signature-256': signPayload(csBody, webhookSecret),
      },
      body: csBody,
    })
    assert.equal(res2.status, 200)
    const body2 = await res2.json()
    assert.equal(body2.accepted, false)
    assert.equal(body2.deduplicated, true)
    assert.equal(body2.runId, body1.runId)

    // Wait for worker completion and verify headSha was forwarded to Python CLI
    await new Promise((r) => setTimeout(r, 80))
    assert.ok(capturedPayloads.some((p) => p.headSha === sha))
  })
})
