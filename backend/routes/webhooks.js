import crypto from 'crypto'
import { timingSafeStringEqual, validateRepoUrl } from '../middleware/security.js'

const RIFT_BRANCH_RE = /^(?:rift\/fix-|.*_AI_Fix$)/i

/**
 * Compute and verify GitHub X-Hub-Signature-256 HMAC over raw request body bytes.
 */
export function verifyGitHubSignature(rawBody, signatureHeader, secret) {
  if (!secret || typeof secret !== 'string') return false
  if (!signatureHeader || typeof signatureHeader !== 'string') return false
  if (!Buffer.isBuffer(rawBody)) return false

  const expected = 'sha256=' + crypto.createHmac('sha256', secret).update(rawBody).digest('hex')
  return timingSafeStringEqual(signatureHeader.trim(), expected)
}

function isRiftRemediationBranch(branchName) {
  if (!branchName || typeof branchName !== 'string') return false
  return RIFT_BRANCH_RE.test(branchName.trim())
}

/**
 * Create GitHub webhook handler for `workflow_run` and `check_suite` failure events.
 */
export function createGithubWebhookHandler({ env = process.env, runsStore, getBroker, processor }) {
  return async function handleGithubWebhook(req, res, next) {
    try {
      const secret = (env.GITHUB_WEBHOOK_SECRET || '').trim()
      const sigHeader = req.headers['x-hub-signature-256']
      const rawBody = Buffer.isBuffer(req.body)
        ? req.body
        : Buffer.from(typeof req.body === 'string' ? req.body : JSON.stringify(req.body || {}), 'utf8')

      if (!verifyGitHubSignature(rawBody, sigHeader, secret)) {
        return res.status(401).json({
          accepted: false,
          message: 'Unauthorized: missing or invalid GitHub webhook signature',
        })
      }

      const eventName = String(req.headers['x-github-event'] || '').toLowerCase()
      if (eventName === 'ping') {
        return res.status(200).json({ ok: true, message: 'pong' })
      }

      let payload
      try {
        payload = JSON.parse(rawBody.toString('utf8'))
      } catch {
        return res.status(400).json({ accepted: false, message: 'Malformed webhook JSON payload' })
      }

      let targetObj = null
      if (eventName === 'workflow_run') {
        targetObj = payload.workflow_run
      } else if (eventName === 'check_suite') {
        targetObj = payload.check_suite
      } else {
        return res.status(202).json({ accepted: false, reason: `Ignored event: ${eventName}` })
      }

      if (payload.action !== 'completed' || !targetObj || targetObj.conclusion !== 'failure') {
        return res.status(202).json({
          accepted: false,
          reason: 'Ignored non-failure or incomplete event',
        })
      }

      const headBranch = targetObj.head_branch || ''
      const headSha = targetObj.head_sha || ''
      if (isRiftRemediationBranch(headBranch)) {
        return res.status(200).json({
          accepted: false,
          reason: 'Ignored Rift remediation branch to prevent recursive trigger loop',
        })
      }

      const repoHtmlUrl = payload.repository?.html_url || ''
      const urlCheck = validateRepoUrl(repoHtmlUrl, env)
      if (!urlCheck.valid) {
        return res.status(400).json({ accepted: false, message: urlCheck.error })
      }

      if (headSha) {
        const existing = await runsStore.findRunBySha(urlCheck.normalizedUrl, headSha)
        if (existing) {
          return res.status(200).json({
            accepted: false,
            deduplicated: true,
            runId: existing.runId,
            status: existing.status,
          })
        }
      }

      const runId = crypto.randomUUID()
      const branchMode = 'per_run'
      const prPolicy = env.PR_POLICY === 'draft_on_fail' ? 'draft_on_fail' : 'strict'
      const sandboxDriver = env.SANDBOX_DRIVER === 'docker' ? 'docker' : 'local_venv'
      const branchName = `rift/fix-${runId.slice(0, 8)}`
      const teamName = urlCheck.owner
      const leaderName = 'WEBHOOK'

      await runsStore.createRun({
        runId,
        repoUrl: urlCheck.normalizedUrl,
        headSha: headSha || null,
        teamName,
        leaderName,
        branchMode,
        prPolicy,
        sandboxDriver,
        branchName,
        status: 'queued',
      })

      await processor.emitAndPersist(runId, {
        type: 'RUN_QUEUED',
        run_id: runId,
        branch_name: branchName,
        source: `github_webhook:${eventName}`,
        head_sha: headSha || null,
        status: 'queued',
        timestamp: new Date().toISOString(),
      })

      const broker = getBroker ? getBroker() : null
      if (broker) {
        await broker.enqueue({
          runId,
          repoUrl: urlCheck.normalizedUrl,
          headSha: headSha || null,
          teamName,
          leaderName,
          retryLimit: Number(env.DEFAULT_RETRY_LIMIT || 5),
          prPolicy,
          branchMode,
          sandboxDriver,
        })
      }

      return res.status(202).json({
        accepted: true,
        runId,
        branchName,
        statusUrl: `/api/runs/${runId}`,
        eventsUrl: `/api/runs/${runId}/events`,
      })
    } catch (err) {
      return next(err)
    }
  }
}
