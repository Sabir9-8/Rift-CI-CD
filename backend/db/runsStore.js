import fs from 'fs'
import path from 'path'
import Database from 'better-sqlite3'

const ALLOWED_PATCH_COLUMNS = new Set([
  'branch_name',
  'status',
  'ci_cd_passed',
  'pr_number',
  'pr_url',
  'score_json',
  'errors_detected',
  'fixes_applied',
  'total_time_seconds',
  'result_json',
  'error_message',
  'started_at',
  'finished_at',
])

function safeJsonParse(raw, fallback = null) {
  if (!raw || typeof raw !== 'string') return fallback
  try {
    return JSON.parse(raw)
  } catch {
    return fallback
  }
}

function serializeRunRow(row) {
  if (!row) return null
  const result = safeJsonParse(row.result_json, null)
  const score = safeJsonParse(row.score_json, result?.score || null)
  return {
    runId: row.run_id,
    repoUrl: row.repo_url,
    headSha: row.head_sha || null,
    teamName: row.team_name,
    leaderName: row.leader_name,
    branchMode: row.branch_mode,
    prPolicy: row.pr_policy,
    sandboxDriver: row.sandbox_driver,
    branchName: row.branch_name || '',
    status: row.status,
    ciCdPassed:
      row.ci_cd_passed === null || row.ci_cd_passed === undefined
        ? null
        : Boolean(row.ci_cd_passed),
    prNumber: row.pr_number ?? null,
    prUrl: row.pr_url || result?.pr_url || null,
    score,
    errorsDetected: row.errors_detected ?? 0,
    fixesApplied: row.fixes_applied ?? 0,
    totalTimeSeconds: row.total_time_seconds ?? null,
    fixes: result?.fixes || [],
    ciCdTimeline: result?.ci_cd_timeline || [],
    result,
    errorMessage: row.error_message || null,
    createdAt: row.created_at,
    startedAt: row.started_at || null,
    finishedAt: row.finished_at || null,
  }
}

/**
 * SQLite WAL persistence layer behind an async interface (swappable to PostgreSQL later).
 */
export class SqliteRunsStore {
  constructor(dbPath = '/tmp/rift/rift.db') {
    this.dbPath = dbPath
    this.db = null
  }

  async init() {
    if (this.db) return
    if (this.dbPath !== ':memory:') {
      fs.mkdirSync(path.dirname(this.dbPath), { recursive: true })
    }
    this.db = new Database(this.dbPath)
    this.db.pragma('journal_mode = WAL')
    this.db.pragma('synchronous = NORMAL')
    this.db.pragma('foreign_keys = ON')

    this.db.exec(`
      CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        repo_url TEXT NOT NULL,
        head_sha TEXT,
        team_name TEXT NOT NULL,
        leader_name TEXT NOT NULL,
        branch_mode TEXT NOT NULL,
        pr_policy TEXT NOT NULL,
        sandbox_driver TEXT NOT NULL,
        branch_name TEXT DEFAULT '',
        status TEXT NOT NULL,
        ci_cd_passed INTEGER,
        pr_number INTEGER,
        pr_url TEXT,
        score_json TEXT,
        errors_detected INTEGER DEFAULT 0,
        fixes_applied INTEGER DEFAULT 0,
        total_time_seconds REAL,
        result_json TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
      );

      CREATE INDEX IF NOT EXISTS idx_runs_created_at
        ON runs(created_at DESC);

      CREATE TABLE IF NOT EXISTS run_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(run_id, seq)
      );

      CREATE INDEX IF NOT EXISTS idx_run_events_run_seq
        ON run_events(run_id, seq ASC);
    `)

    // Safe migration for pre-Phase-4 SQLite files missing head_sha
    const cols = this.db.prepare('PRAGMA table_info(runs)').all()
    if (!cols.some((c) => c.name === 'head_sha')) {
      this.db.exec('ALTER TABLE runs ADD COLUMN head_sha TEXT')
    }
    this.db.exec(`
      CREATE INDEX IF NOT EXISTS idx_runs_repo_sha
        ON runs(repo_url, head_sha);
    `)
  }

  async ping() {
    if (!this.db) throw new Error('RunsStore not initialized')
    this.db.prepare('SELECT 1 AS ok').get()
    return true
  }

  async createRun(runData) {
    const now = new Date().toISOString()
    const stmt = this.db.prepare(`
      INSERT INTO runs (
        run_id, repo_url, head_sha, team_name, leader_name, branch_mode, pr_policy,
        sandbox_driver, branch_name, status, created_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `)
    stmt.run(
      runData.runId,
      runData.repoUrl,
      runData.headSha || null,
      runData.teamName,
      runData.leaderName,
      runData.branchMode || 'per_run',
      runData.prPolicy || 'strict',
      runData.sandboxDriver || 'local_venv',
      runData.branchName || '',
      runData.status || 'queued',
      runData.createdAt || now
    )
    return this.getRun(runData.runId)
  }

  async findRunBySha(repoUrl, headSha) {
    if (!repoUrl || !headSha) return null
    const row = this.db
      .prepare(
        `SELECT * FROM runs
         WHERE repo_url = ? AND head_sha = ? AND status IN ('queued', 'running', 'completed')
         ORDER BY created_at DESC LIMIT 1`
      )
      .get(repoUrl, headSha)
    return serializeRunRow(row)
  }

  async updateRun(runId, patch) {
    const entries = Object.entries(patch || {}).filter(([k]) => ALLOWED_PATCH_COLUMNS.has(k))
    if (entries.length === 0) return this.getRun(runId)

    const sets = entries.map(([k]) => `${k} = ?`).join(', ')
    const values = entries.map(([, v]) => {
      if (typeof v === 'boolean') return v ? 1 : 0
      return v ?? null
    })
    values.push(runId)

    this.db.prepare(`UPDATE runs SET ${sets} WHERE run_id = ?`).run(...values)
    return this.getRun(runId)
  }

  async getRun(runId) {
    const row = this.db.prepare('SELECT * FROM runs WHERE run_id = ?').get(runId)
    if (!row) return null
    const run = serializeRunRow(row)
    run.events = await this.getEvents(runId, 0)
    return run
  }

  async listRuns({ limit = 25, offset = 0 } = {}) {
    const safeLimit = Math.min(Math.max(1, Number(limit) || 25), 100)
    const safeOffset = Math.max(0, Number(offset) || 0)
    const rows = this.db
      .prepare('SELECT * FROM runs ORDER BY created_at DESC LIMIT ? OFFSET ?')
      .all(safeLimit, safeOffset)
    return rows.map(serializeRunRow)
  }

  async appendEvent(runId, event) {
    const now = new Date().toISOString()
    const eventType = String(event?.type || 'LOG')
    const payloadStr = JSON.stringify(event || {})

    const insertTx = this.db.transaction(() => {
      const nextRow = this.db
        .prepare('SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM run_events WHERE run_id = ?')
        .get(runId)
      const seq = nextRow.next_seq
      this.db
        .prepare(
          'INSERT INTO run_events (run_id, seq, type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)'
        )
        .run(runId, seq, eventType, payloadStr, now)
      return {
        seq,
        runId,
        type: eventType,
        payload: event || {},
        createdAt: now,
      }
    })

    return insertTx()
  }

  async getEvents(runId, afterSeq = 0) {
    const rows = this.db
      .prepare(
        'SELECT seq, run_id, type, payload_json, created_at FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq ASC'
      )
      .all(runId, Number(afterSeq) || 0)
    return rows.map((r) => ({
      seq: r.seq,
      runId: r.run_id,
      type: r.type,
      payload: safeJsonParse(r.payload_json, {}),
      createdAt: r.created_at,
    }))
  }

  async close() {
    if (this.db) {
      this.db.close()
      this.db = null
    }
  }
}
