import express from 'express'
import cors from 'cors'
import crypto from 'crypto'
import os from 'os'
import path from 'path'
import { fileURLToPath } from 'url'
import fs from 'fs'
import { spawn } from 'child_process'
import {
  buildCorsOptions,
  createRequireApiAuth,
  createRunRateLimiter,
  securityHeaders,
  validateRunPayload,
} from './middleware/security.js'
import { SqliteRunsStore } from './db/runsStore.js'
import { createRunBroker } from './queue/runQueue.js'
import { createAgentProcessor, TERMINAL_EVENT_TYPES } from './workers/agentWorker.js'
import { createGithubWebhookHandler } from './routes/webhooks.js'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)

const TERMINAL_RUN_STATUSES = new Set(['completed', 'failed', 'cancelled', 'error'])

function sanitizeNamePart(raw) {
  return String(raw || '')
    .trim()
    .toUpperCase()
    .replace(/\s+/g, '_')
    .replace(/[^A-Z0-9_]/g, '')
}

function previewBranchName({ branchMode, teamName, leaderName, runId }) {
  if (branchMode === 'hackathon') {
    return `${sanitizeNamePart(teamName)}_${sanitizeNamePart(leaderName)}_AI_Fix`
  }
  return `rift/fix-${String(runId).slice(0, 8)}`
}

/**
 * Load local .env files once at startup if present (never reads .env.example).
 */
export function loadLocalEnv() {
  const envPaths = [path.join(__dirname, '.env'), path.join(__dirname, '..', '.env')]
  for (const envPath of envPaths) {
    if (!fs.existsSync(envPath)) continue
    const lines = fs.readFileSync(envPath, 'utf8').split(/\r?\n/)
    for (const line of lines) {
      const trimmed = line.trim()
      if (trimmed && !trimmed.startsWith('#') && trimmed.includes('=')) {
        const [k, ...v] = trimmed.split('=')
        const key = k.trim()
        const val = v.join('=').trim().replace(/^["']|["']$/g, '')
        if (key && !process.env[key]) {
          process.env[key] = val
        }
      }
    }
  }
}

/**
 * Create and configure the Express API control plane + BullMQ/SQLite services.
 */
export function createApp(options = {}) {
  const env = options.env || process.env
  const spawnFn = options.spawnFn || spawn
  const heartbeatMs = Number(options.heartbeatMs || 15_000)
  const app = express()
  const isProduction = env.NODE_ENV === 'production'

  const defaultSqlitePath = isProduction
    ? '/var/data/rift/rift.db'
    : path.join(os.tmpdir(), 'rift', `rift-${process.pid}.db`)
  const sqlitePath = options.sqlitePath || env.SQLITE_PATH || defaultSqlitePath

  const runsStore = options.runsStore || new SqliteRunsStore(sqlitePath)
  const secretVault = new Map()
  let broker = null

  const processor = createAgentProcessor({
    env,
    runsStore,
    spawnFn,
    secretVault,
    getBroker: () => broker,
  })

  broker =
    options.broker ||
    createRunBroker({
      env,
      processJob: processor.processJob,
      onCancel: processor.cancelActiveRun,
    })

  const readyPromise = (async () => {
    await runsStore.init()
    await broker.init()
  })()
  readyPromise.catch((err) => {
    console.error('Service initialization error:', err.message)
  })

  const candidate1 = path.join(__dirname, 'frontend', 'dist')
  const candidate2 = path.join(__dirname, '..', 'frontend', 'dist')
  const frontendPath = isProduction
    ? (fs.existsSync(candidate1) ? candidate1 : (fs.existsSync(candidate2) ? candidate2 : null))
    : null

  app.set('trust proxy', 1)
  app.use(securityHeaders)
  app.use(cors(buildCorsOptions(env)))

  app.use(async (_req, _res, next) => {
    try {
      await readyPromise
      next()
    } catch (err) {
      next(err)
    }
  })

  // Raw body parser mounted strictly before express.json for GitHub HMAC verification
  app.post(
    '/api/webhooks/github',
    express.raw({ type: 'application/json', limit: '1mb' }),
    createGithubWebhookHandler({
      env,
      runsStore,
      getBroker: () => broker,
      processor,
    })
  )

  app.use(express.json({ limit: '1mb' }))

  const requireApiAuth = createRequireApiAuth(env)
  const runRateLimiter = createRunRateLimiter(env)

  app.get('/api/health', async (_req, res) => {
    let sqliteOk = false
    let brokerOk = false
    try {
      sqliteOk = await runsStore.ping()
    } catch {
      sqliteOk = false
    }
    try {
      brokerOk = await broker.ping()
    } catch {
      brokerOk = false
    }

    const requireRedisInProd = isProduction && env.RIFT_ALLOW_MEMORY_QUEUE_PROD !== 'true'
    const healthy = sqliteOk && brokerOk && (!requireRedisInProd || broker.mode === 'bullmq')

    res.status(healthy ? 200 : 503).json({
      status: healthy ? 'ok' : 'degraded',
      timestamp: new Date().toISOString(),
      sqlite: sqliteOk ? 'ok' : 'error',
      queueMode: broker.mode,
      redis: broker.mode === 'bullmq' ? (brokerOk ? 'ok' : 'error') : 'not_configured',
      activeRuns: processor.getActiveCount(),
      sandboxDriver: env.SANDBOX_DRIVER || 'local_venv',
      prPolicy: env.PR_POLICY || 'strict',
      branchMode: env.BRANCH_MODE || 'per_run',
    })
  })

  const handleEnqueueRun = async (req, res, next) => {
    try {
      const validation = validateRunPayload(req.body, env)
      if (!validation.valid) {
        return res.status(400).json({
          success: false,
          message: validation.error,
        })
      }

      const {
        repoUrl,
        teamName,
        leaderName,
        retryLimit,
        prPolicy,
        branchMode,
        sandboxDriver,
        token,
        openaiKey,
        geminiKey,
        groqKey,
      } = validation.data

      const runId = crypto.randomUUID()
      const branchName = previewBranchName({ branchMode, teamName, leaderName, runId })

      await runsStore.createRun({
        runId,
        repoUrl,
        teamName,
        leaderName,
        branchMode,
        prPolicy,
        sandboxDriver,
        branchName,
        status: 'queued',
      })

      // Keep user-submitted credentials purely in volatile memory (never persisted to SQLite/Redis)
      if (token || openaiKey || geminiKey || groqKey) {
        secretVault.set(runId, { token, openaiKey, geminiKey, groqKey })
      }

      await processor.emitAndPersist(runId, {
        type: 'RUN_QUEUED',
        run_id: runId,
        branch_name: branchName,
        status: 'queued',
        timestamp: new Date().toISOString(),
      })

      await broker.enqueue({
        runId,
        repoUrl,
        teamName,
        leaderName,
        retryLimit,
        prPolicy,
        branchMode,
        sandboxDriver,
      })

      return res.status(202).json({
        success: true,
        runId,
        status: 'queued',
        branchName,
        statusUrl: `/api/runs/${runId}`,
        eventsUrl: `/api/runs/${runId}/events`,
      })
    } catch (err) {
      return next(err)
    }
  }

  app.post('/api/runs', requireApiAuth, runRateLimiter, handleEnqueueRun)
  app.post('/api/run-agent', requireApiAuth, runRateLimiter, handleEnqueueRun)

  app.get('/api/runs', requireApiAuth, async (req, res, next) => {
    try {
      const limit = Number(req.query.limit || 25)
      const offset = Number(req.query.offset || 0)
      const runs = await runsStore.listRuns({ limit, offset })
      res.json({ success: true, runs })
    } catch (err) {
      next(err)
    }
  })

  app.get('/api/runs/:runId', requireApiAuth, async (req, res, next) => {
    try {
      const run = await runsStore.getRun(req.params.runId)
      if (!run) {
        return res.status(404).json({ success: false, message: 'Run not found' })
      }
      return res.json({ success: true, run })
    } catch (err) {
      return next(err)
    }
  })

  app.get('/api/runs/:runId/events', requireApiAuth, async (req, res, next) => {
    try {
      const { runId } = req.params
      const run = await runsStore.getRun(runId)
      if (!run) {
        return res.status(404).json({ success: false, message: 'Run not found' })
      }

      res.setHeader('Content-Type', 'text/event-stream')
      res.setHeader('Cache-Control', 'no-cache, no-transform')
      res.setHeader('Connection', 'keep-alive')
      res.setHeader('X-Accel-Buffering', 'no')
      if (typeof res.flushHeaders === 'function') res.flushHeaders()

      let lastSentSeq = Number(req.headers['last-event-id'] || req.query.afterSeq || 0) || 0
      let closed = false

      const writeEventFrame = (envelope) => {
        if (closed || !envelope) return
        if (envelope.seq <= lastSentSeq) return
        lastSentSeq = envelope.seq
        res.write(`id: ${envelope.seq}\n`)
        res.write(`event: ${envelope.type}\n`)
        res.write(`data: ${JSON.stringify(envelope)}\n\n`)
      }

      // Subscribe before replaying to avoid missing events emitted during replay
      let unsubscribe = null
      let heartbeatTimer = null

      const cleanupStream = async () => {
        if (closed) return
        closed = true
        if (heartbeatTimer) clearInterval(heartbeatTimer)
        if (unsubscribe) await unsubscribe()
        if (!res.writableEnded) res.end()
      }

      req.on('close', () => {
        cleanupStream().catch(() => {})
      })

      unsubscribe = await broker.subscribeEvents(runId, (envelope) => {
        writeEventFrame(envelope)
        if (TERMINAL_EVENT_TYPES.has(envelope.type)) {
          cleanupStream().catch(() => {})
        }
      })

      const historical = await runsStore.getEvents(runId, lastSentSeq)
      for (const evt of historical) {
        writeEventFrame(evt)
        if (TERMINAL_EVENT_TYPES.has(evt.type)) {
          await cleanupStream()
          return
        }
      }

      const freshRun = await runsStore.getRun(runId)
      if (freshRun && TERMINAL_RUN_STATUSES.has(freshRun.status)) {
        await cleanupStream()
        return
      }

      heartbeatTimer = setInterval(() => {
        if (!closed && !res.writableEnded) {
          res.write(': heartbeat\n\n')
        }
      }, heartbeatMs)
    } catch (err) {
      next(err)
    }
  })

  const handleCancelRun = async (req, res, next) => {
    try {
      const runId = req.params.runId || req.body?.runId
      if (!runId || typeof runId !== 'string') {
        return res.status(400).json({ success: false, message: 'runId is required' })
      }
      const existing = await runsStore.getRun(runId)
      if (!existing) {
        return res.status(404).json({ success: false, message: 'Run not found' })
      }
      if (TERMINAL_RUN_STATUSES.has(existing.status)) {
        return res.json({
          success: false,
          runId,
          status: existing.status,
          message: `Run already finished with status: ${existing.status}`,
        })
      }

      const { removedFromQueue } = await broker.cancel(runId)
      if (removedFromQueue) {
        const finishedAt = new Date().toISOString()
        await runsStore.updateRun(runId, {
          status: 'cancelled',
          finished_at: finishedAt,
          error_message: 'Run cancelled while queued',
        })
        await processor.emitAndPersist(runId, {
          type: 'RUN_CANCELLED',
          run_id: runId,
          status: 'cancelled',
          timestamp: finishedAt,
        })
      }

      return res.json({
        success: true,
        runId,
        message: 'Cancellation requested',
      })
    } catch (err) {
      return next(err)
    }
  }

  app.post('/api/runs/:runId/cancel', requireApiAuth, handleCancelRun)
  app.post('/api/cancel', requireApiAuth, handleCancelRun)

  app.get('/api/status', requireApiAuth, (_req, res) => {
    res.json({
      running: processor.getActiveCount() > 0,
      activeCount: processor.getActiveCount(),
      queueMode: broker.mode,
    })
  })

  app.use('/api', (_req, res) => {
    res.status(404).json({ success: false, message: 'API route not found' })
  })

  app.use((err, _req, res, _next) => {
    console.error('Unhandled API error:', err)
    if (!res.headersSent) {
      res.status(500).json({
        success: false,
        message: isProduction ? 'Internal server error' : err.message || 'Internal server error',
      })
    }
  })

  if (isProduction && frontendPath && fs.existsSync(frontendPath)) {
    console.log(`Serving frontend from: ${frontendPath}`)
    app.use(express.static(frontendPath))
    app.get('*', (_req, res) => {
      res.sendFile(path.join(frontendPath, 'index.html'))
    })
  }

  app.locals.services = { runsStore, broker, processor }
  app.closeServices = async () => {
    await readyPromise.catch(() => {})
    await broker.close()
    await runsStore.close()
  }

  return app
}

const isMainModule =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename)

if (isMainModule) {
  loadLocalEnv()
  const PORT = process.env.PORT || 3002
  const app = createApp()

  const server = app.listen(PORT, '0.0.0.0', () => {
    console.log(`RiftAgent API server running on http://localhost:${PORT}`)
  })

  const shutdown = async () => {
    server.close(async () => {
      await app.closeServices()
      process.exit(0)
    })
  }

  process.on('SIGTERM', shutdown)
  process.on('SIGINT', shutdown)
  process.on('uncaughtException', (err) => {
    console.error('Uncaught Exception:', err)
  })
  process.on('unhandledRejection', (reason, promise) => {
    console.error('Unhandled Rejection at:', promise, 'reason:', reason)
  })
}
