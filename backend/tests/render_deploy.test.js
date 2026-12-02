import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'
import { execFileSync } from 'child_process'
import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { createApp } from '../server.js'
import { BullMQRunBroker } from '../queue/runQueue.js'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const ROOT_DIR = path.resolve(__dirname, '..', '..')

describe('Render deployment readiness & container wiring', () => {
  it('validates render.yaml Blueprint fields for Redis keyvalue, Docker backend, and SPA rewrite', () => {
    const renderYaml = fs.readFileSync(path.join(ROOT_DIR, 'render.yaml'), 'utf8')
    assert.match(renderYaml, /type:\s*keyvalue/)
    assert.match(renderYaml, /maxmemoryPolicy:\s*noeviction/)
    assert.match(renderYaml, /runtime:\s*docker/)
    assert.match(renderYaml, /dockerfilePath:\s*\.\/Dockerfile/)
    assert.match(renderYaml, /healthCheckPath:\s*\/api\/health/)
    assert.match(renderYaml, /mountPath:\s*\/var\/data\/rift/)
    assert.match(renderYaml, /value:\s*local_venv/)
    assert.match(renderYaml, /value:\s*strict/)
    assert.match(renderYaml, /value:\s*per_run/)
    assert.match(renderYaml, /name:\s*riftagent-redis/)
    assert.match(renderYaml, /property:\s*connectionString/)
    assert.match(renderYaml, /value:\s*https:\/\/rift-ci-cd-backend\.onrender\.com/)
    assert.match(renderYaml, /source:\s*\/\*/)
    assert.match(renderYaml, /destination:\s*\/index\.html/)
  })

  it('validates Dockerfile includes Node 22, all backend modules, and valid entrypoint script', () => {
    const dockerfile = fs.readFileSync(path.join(ROOT_DIR, 'Dockerfile'), 'utf8')
    assert.match(dockerfile, /FROM node:22-bookworm-slim AS node-runtime/)
    assert.match(dockerfile, /FROM node:22-alpine AS frontend-builder/)
    assert.match(dockerfile, /FROM python:3\.11-slim/)
    for (const dir of ['middleware', 'db', 'queue', 'workers', 'routes']) {
      assert.match(dockerfile, new RegExp(`COPY backend/${dir} ./${dir}`))
    }
    assert.match(dockerfile, /ENTRYPOINT \["\/usr\/local\/bin\/docker-entrypoint\.sh"\]/)

    const entrypoint = path.join(ROOT_DIR, 'docker', 'docker-entrypoint.sh')
    assert.equal(fs.existsSync(entrypoint), true)
    execFileSync('sh', ['-n', entrypoint])
  })

  it('serves built SPA index.html for /dashboard in production mode', async () => {
    const distIndex = path.join(ROOT_DIR, 'frontend', 'dist', 'index.html')
    assert.equal(fs.existsSync(distIndex), true, 'frontend/dist/index.html must exist after build')

    const app = createApp({
      env: {
        NODE_ENV: 'production',
        RIFT_ALLOW_MEMORY_QUEUE_PROD: 'true',
        RIFT_API_KEY: 'render-test-key',
      },
      sqlitePath: ':memory:',
    })

    const srv = await new Promise((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s))
    })
    try {
      const port = srv.address().port
      const res = await fetch(`http://127.0.0.1:${port}/dashboard`)
      assert.equal(res.status, 200)
      const html = await res.text()
      assert.match(html, /<div id="root"><\/div>/)
    } finally {
      await new Promise((resolve) => srv.close(resolve))
      await app.closeServices()
    }
  })

  it('attaches Redis error listeners and enables TLS cleanly for rediss:// URLs', async () => {
    const broker = new BullMQRunBroker({
      redisUrl: 'rediss://127.0.0.1:6399',
      concurrency: 1,
      processJob: async () => {},
      onCancel: () => {},
    })
    try {
      assert.ok(broker.queueConn.options.tls)
      assert.ok(broker.queueConn.listenerCount('error') >= 1)
      assert.ok(broker.workerConn.listenerCount('error') >= 1)
      assert.ok(broker.pubConn.listenerCount('error') >= 1)
      assert.ok(broker.subConn.listenerCount('error') >= 1)
    } finally {
      await broker.close()
    }
  })
})
