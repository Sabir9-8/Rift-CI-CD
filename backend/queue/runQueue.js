import { EventEmitter } from 'events'
import IORedis from 'ioredis'
import { Queue, Worker } from 'bullmq'

function channelForRun(runId) {
  return `rift:run:${runId}:events`
}

const CANCEL_CHANNEL = 'rift:run:cancel'

/**
 * BullMQ + Redis Pub/Sub broker for durable job execution and SSE fan-out on Render.
 */
export class BullMQRunBroker {
  constructor({ redisUrl, concurrency = 2, processJob, onCancel }) {
    this.mode = 'bullmq'
    this.redisUrl = redisUrl
    this.concurrency = Math.max(1, Number(concurrency) || 2)
    this.processJob = processJob
    this.onCancel = onCancel
    this.listeners = new Map()

    const redisOpts = {
      maxRetriesPerRequest: null,
      enableReadyCheck: true,
      ...(redisUrl.startsWith('rediss://') ? { tls: {} } : {}),
    }
    this.queueConn = new IORedis(redisUrl, redisOpts)
    this.workerConn = new IORedis(redisUrl, redisOpts)
    this.pubConn = new IORedis(redisUrl, redisOpts)
    this.subConn = new IORedis(redisUrl, redisOpts)

    for (const [label, conn] of [
      ['queue', this.queueConn],
      ['worker', this.workerConn],
      ['pub', this.pubConn],
      ['sub', this.subConn],
    ]) {
      conn.on('error', (err) => {
        console.error(`Redis (${label}) error:`, err.message)
      })
    }

    this.queue = new Queue('rift-runs', {
      connection: this.queueConn,
      defaultJobOptions: {
        removeOnComplete: 100,
        removeOnFail: 100,
      },
    })

    this.worker = new Worker(
      'rift-runs',
      async (job) => this.processJob(job.data),
      {
        connection: this.workerConn,
        concurrency: this.concurrency,
      }
    )

    this.subConn.on('message', (channel, rawMsg) => {
      if (channel === CANCEL_CHANNEL) {
        if (this.onCancel) this.onCancel(rawMsg)
        return
      }
      const cbs = this.listeners.get(channel)
      if (!cbs || cbs.size === 0) return
      try {
        const parsed = JSON.parse(rawMsg)
        for (const cb of cbs) cb(parsed)
      } catch {
        // ignore malformed pubsub frames
      }
    })
  }

  async init() {
    await this.subConn.subscribe(CANCEL_CHANNEL)
  }

  async ping() {
    const pong = await this.queueConn.ping()
    return pong === 'PONG'
  }

  async enqueue(jobData) {
    await this.queue.add('heal-run', jobData, { jobId: jobData.runId })
  }

  async publishEvent(runId, eventEnvelope) {
    await this.pubConn.publish(channelForRun(runId), JSON.stringify(eventEnvelope))
  }

  async subscribeEvents(runId, callback) {
    const channel = channelForRun(runId)
    let cbs = this.listeners.get(channel)
    if (!cbs) {
      cbs = new Set()
      this.listeners.set(channel, cbs)
      await this.subConn.subscribe(channel)
    }
    cbs.add(callback)

    return async () => {
      const current = this.listeners.get(channel)
      if (!current) return
      current.delete(callback)
      if (current.size === 0) {
        this.listeners.delete(channel)
        try {
          await this.subConn.unsubscribe(channel)
        } catch {
          // ignore disconnect during shutdown
        }
      }
    }
  }

  async cancel(runId) {
    if (this.onCancel) this.onCancel(runId)
    await this.pubConn.publish(CANCEL_CHANNEL, runId)
    const job = await this.queue.getJob(runId)
    if (job) {
      const state = await job.getState()
      if (state === 'waiting' || state === 'delayed' || state === 'prioritized') {
        await job.remove()
        return { removedFromQueue: true }
      }
    }
    return { removedFromQueue: false }
  }

  async close() {
    await Promise.allSettled([
      this.worker.close(),
      this.queue.close(),
      this.subConn.quit(),
      this.pubConn.quit(),
      this.workerConn.quit(),
      this.queueConn.quit(),
    ])
  }
}

/**
 * Bounded-concurrency in-memory queue + EventEmitter Pub/Sub for tests and Redis-free local dev.
 */
export class InMemoryRunBroker {
  constructor({ concurrency = 2, processJob, onCancel }) {
    this.mode = 'memory'
    this.concurrency = Math.max(1, Number(concurrency) || 2)
    this.processJob = processJob
    this.onCancel = onCancel
    this.emitter = new EventEmitter()
    this.emitter.setMaxListeners(100)
    this.pendingQueue = []
    this.activeCount = 0
    this.closed = false
  }

  async init() {}

  async ping() {
    return true
  }

  async enqueue(jobData) {
    if (this.closed) return
    this.pendingQueue.push(jobData)
    queueMicrotask(() => this._drain())
  }

  _drain() {
    while (!this.closed && this.activeCount < this.concurrency && this.pendingQueue.length > 0) {
      const nextJob = this.pendingQueue.shift()
      this.activeCount += 1
      Promise.resolve()
        .then(() => this.processJob(nextJob))
        .catch((err) => {
          console.error('Worker job failed:', err)
        })
        .finally(() => {
          this.activeCount -= 1
          this._drain()
        })
    }
  }

  async publishEvent(runId, eventEnvelope) {
    this.emitter.emit(channelForRun(runId), eventEnvelope)
  }

  async subscribeEvents(runId, callback) {
    const channel = channelForRun(runId)
    this.emitter.on(channel, callback)
    return async () => {
      this.emitter.off(channel, callback)
    }
  }

  async cancel(runId) {
    if (this.onCancel) this.onCancel(runId)
    const idx = this.pendingQueue.findIndex((j) => j.runId === runId)
    if (idx !== -1) {
      this.pendingQueue.splice(idx, 1)
      return { removedFromQueue: true }
    }
    return { removedFromQueue: false }
  }

  async close() {
    this.closed = true
    this.pendingQueue.length = 0
    this.emitter.removeAllListeners()
  }
}

/**
 * Factory selecting BullMQ + Redis when REDIS_URL is set, or bounded in-memory broker otherwise.
 */
export function createRunBroker({ env = process.env, processJob, onCancel }) {
  const redisUrl = (env.REDIS_URL || '').trim()
  const concurrency = Math.max(1, Number(env.WORKER_CONCURRENCY || 2))
  const forceMemory = env.RIFT_QUEUE_MODE === 'memory'

  if (redisUrl && !forceMemory) {
    return new BullMQRunBroker({ redisUrl, concurrency, processJob, onCancel })
  }
  return new InMemoryRunBroker({ concurrency, processJob, onCancel })
}
