import crypto from 'crypto'
import rateLimit from 'express-rate-limit'

const DEFAULT_DEV_ORIGINS = [
  'http://localhost:5173',
  'http://127.0.0.1:5173',
  'http://localhost:3002',
]

const ALLOWED_PR_POLICIES = new Set(['strict', 'draft_on_fail'])
const ALLOWED_BRANCH_MODES = new Set(['per_run', 'hackathon'])
const ALLOWED_SANDBOX_DRIVERS = new Set(['local_venv', 'docker'])

/**
 * Constant-time string equality check using SHA-256 digests to avoid length leaks.
 */
export function timingSafeStringEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false
  const digestA = crypto.createHash('sha256').update(a, 'utf8').digest()
  const digestB = crypto.createHash('sha256').update(b, 'utf8').digest()
  return crypto.timingSafeEqual(digestA, digestB)
}

/**
 * Parse comma-separated origins from ALLOWED_ORIGINS or fall back in dev.
 */
export function getAllowedOrigins(env = process.env) {
  const origins = []
  const raw = (env.ALLOWED_ORIGINS || '').trim()
  if (raw) {
    origins.push(
      ...raw
        .split(',')
        .map((s) => s.trim().replace(/\/+$/, ''))
        .filter(Boolean)
    )
  } else if (env.NODE_ENV !== 'production') {
    origins.push(...DEFAULT_DEV_ORIGINS)
  }

  const renderExternal = (env.RENDER_EXTERNAL_URL || '').trim().replace(/\/+$/, '')
  if (renderExternal) {
    origins.push(renderExternal)
  }

  return Array.from(new Set(origins))
}

/**
 * Build strict CORS options using ALLOWED_ORIGINS allowlist.
 */
export function buildCorsOptions(env = process.env) {
  const allowedOrigins = new Set(getAllowedOrigins(env))
  return {
    origin(requestOrigin, callback) {
      if (!requestOrigin) {
        return callback(null, true)
      }
      const normalized = requestOrigin.trim().replace(/\/+$/, '')
      return callback(null, allowedOrigins.has(normalized))
    },
    credentials: true,
    methods: ['GET', 'POST', 'OPTIONS'],
    allowedHeaders: ['Content-Type', 'Authorization', 'X-API-Key'],
  }
}

/**
 * Attach basic HTTP security headers on every response.
 */
export function securityHeaders(_req, res, next) {
  res.setHeader('X-Content-Type-Options', 'nosniff')
  res.setHeader('X-Frame-Options', 'DENY')
  res.setHeader('Referrer-Policy', 'no-referrer')
  res.setHeader('X-DNS-Prefetch-Control', 'off')
  next()
}

/**
 * Middleware enforcing Bearer or X-API-Key authentication against RIFT_API_KEY.
 * Fails closed unless RIFT_ALLOW_UNAUTHENTICATED_DEV=true in non-production.
 */
export function createRequireApiAuth(env = process.env) {
  const expectedKey = (env.RIFT_API_KEY || '').trim()
  const allowUnauthDev =
    env.RIFT_ALLOW_UNAUTHENTICATED_DEV === 'true' && env.NODE_ENV !== 'production'

  return function requireApiAuth(req, res, next) {
    if (!expectedKey) {
      if (allowUnauthDev) return next()
      return res.status(401).json({
        success: false,
        message: 'Unauthorized: API authentication is required (RIFT_API_KEY not configured)',
      })
    }

    const authHeader = req.headers.authorization || ''
    const bearerMatch = authHeader.match(/^Bearer\s+(.+)$/i)
    const headerKey = typeof req.headers['x-api-key'] === 'string' ? req.headers['x-api-key'] : ''
    const providedKey = (bearerMatch ? bearerMatch[1] : headerKey).trim()

    if (!providedKey || !timingSafeStringEqual(providedKey, expectedKey)) {
      return res.status(401).json({
        success: false,
        message: 'Unauthorized: invalid or missing API token',
      })
    }

    return next()
  }
}

/**
 * Validate GitHub HTTPS repository URL against SSRF, credential injection, and path traversal.
 */
export function validateRepoUrl(rawUrl, env = process.env) {
  if (typeof rawUrl !== 'string') {
    return { valid: false, error: 'Repository URL must be a string' }
  }
  const trimmed = rawUrl.trim()
  if (!trimmed || trimmed.length > 512) {
    return { valid: false, error: 'Repository URL is required and must be <= 512 characters' }
  }

  let parsed
  try {
    parsed = new URL(trimmed)
  } catch {
    return { valid: false, error: 'Repository URL is malformed' }
  }

  if (parsed.protocol !== 'https:') {
    return { valid: false, error: 'Only HTTPS GitHub repository URLs are allowed' }
  }
  if (parsed.username || parsed.password || parsed.port || parsed.search || parsed.hash) {
    return { valid: false, error: 'Repository URL must not include credentials, ports, query, or fragment' }
  }
  if (parsed.hostname.toLowerCase() !== 'github.com') {
    return { valid: false, error: 'Only github.com repositories are permitted' }
  }

  const pathMatch = parsed.pathname.match(/^\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/)
  if (!pathMatch) {
    return { valid: false, error: 'Repository URL must match https://github.com/<owner>/<repo>' }
  }

  const [, owner, repo] = pathMatch
  if (owner === '.' || owner === '..' || repo === '.' || repo === '..') {
    return { valid: false, error: 'Repository URL contains invalid path segments' }
  }

  const ownerAllowlistRaw = (env.ALLOWED_REPO_OWNERS || '').trim()
  if (ownerAllowlistRaw) {
    const allowedOwners = new Set(
      ownerAllowlistRaw.split(',').map((o) => o.trim().toLowerCase()).filter(Boolean)
    )
    if (!allowedOwners.has(owner.toLowerCase())) {
      return { valid: false, error: `Repository owner '${owner}' is not in ALLOWED_REPO_OWNERS` }
    }
  }

  return {
    valid: true,
    owner,
    repo,
    normalizedUrl: `https://github.com/${owner}/${repo}`,
  }
}

function validateOptionalSecret(value, fieldName) {
  if (value === undefined || value === null || value === '') {
    return { valid: true, value: '' }
  }
  if (typeof value !== 'string' || value.length > 512 || /[\r\n\0]/.test(value)) {
    return { valid: false, error: `Invalid ${fieldName}` }
  }
  return { valid: true, value: value.trim() }
}

/**
 * Validate and normalize payload for agent run creation.
 */
export function validateRunPayload(body, env = process.env) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    return { valid: false, error: 'Request body must be a JSON object' }
  }

  const urlCheck = validateRepoUrl(body.repoUrl, env)
  if (!urlCheck.valid) {
    return { valid: false, error: urlCheck.error }
  }

  const teamName = typeof body.teamName === 'string' ? body.teamName.trim() : ''
  const leaderName = typeof body.leaderName === 'string' ? body.leaderName.trim() : ''
  if (!teamName || teamName.length > 80 || !/[A-Za-z0-9]/.test(teamName)) {
    return { valid: false, error: 'teamName must be 1-80 characters and contain alphanumeric characters' }
  }
  if (!leaderName || leaderName.length > 80 || !/[A-Za-z0-9]/.test(leaderName)) {
    return { valid: false, error: 'leaderName must be 1-80 characters and contain alphanumeric characters' }
  }

  let retryLimit = 5
  if (body.retryLimit !== undefined && body.retryLimit !== null && body.retryLimit !== '') {
    const parsedRetry = Number(body.retryLimit)
    if (!Number.isInteger(parsedRetry) || parsedRetry < 1 || parsedRetry > 10) {
      return { valid: false, error: 'retryLimit must be an integer between 1 and 10' }
    }
    retryLimit = parsedRetry
  }

  const defaultPrPolicy = ALLOWED_PR_POLICIES.has(env.PR_POLICY) ? env.PR_POLICY : 'strict'
  const prPolicy = body.prPolicy ?? defaultPrPolicy
  if (!ALLOWED_PR_POLICIES.has(prPolicy)) {
    return { valid: false, error: 'prPolicy must be "strict" or "draft_on_fail"' }
  }

  const defaultBranchMode = ALLOWED_BRANCH_MODES.has(env.BRANCH_MODE) ? env.BRANCH_MODE : 'per_run'
  const branchMode = body.branchMode ?? defaultBranchMode
  if (!ALLOWED_BRANCH_MODES.has(branchMode)) {
    return { valid: false, error: 'branchMode must be "per_run" or "hackathon"' }
  }

  // Sandbox driver is strictly controlled by server environment, never untrusted client input
  const sandboxDriver = ALLOWED_SANDBOX_DRIVERS.has(env.SANDBOX_DRIVER)
    ? env.SANDBOX_DRIVER
    : 'local_venv'

  for (const [field, val] of [
    ['token', body.token],
    ['openaiKey', body.openaiKey],
    ['geminiKey', body.geminiKey],
    ['groqKey', body.groqKey],
  ]) {
    const secretCheck = validateOptionalSecret(val, field)
    if (!secretCheck.valid) {
      return { valid: false, error: secretCheck.error }
    }
  }

  return {
    valid: true,
    data: {
      repoUrl: urlCheck.normalizedUrl,
      teamName,
      leaderName,
      retryLimit,
      prPolicy,
      branchMode,
      sandboxDriver,
      token: typeof body.token === 'string' ? body.token.trim() : '',
      openaiKey: typeof body.openaiKey === 'string' ? body.openaiKey.trim() : '',
      geminiKey: typeof body.geminiKey === 'string' ? body.geminiKey.trim() : '',
      groqKey: typeof body.groqKey === 'string' ? body.groqKey.trim() : '',
    },
  }
}

/**
 * Create rate limiter for run execution endpoints.
 */
export function createRunRateLimiter(env = process.env) {
  const windowMs = Number(env.RATE_LIMIT_WINDOW_MS || 60_000)
  const max = Number(env.RATE_LIMIT_MAX || 30)
  return rateLimit({
    windowMs,
    max,
    standardHeaders: true,
    legacyHeaders: false,
    message: {
      success: false,
      message: 'Too many requests, please try again later.',
    },
  })
}

/**
 * Build a minimal, secret-free environment dictionary for spawning the Python orchestrator.
 * Host secrets (RIFT_API_KEY, GITHUB_TOKEN, OPENAI_API_KEY, GEMINI_API_KEY, GROQ_API_KEY, etc.) are omitted.
 */
export function buildChildSandboxEnv({ riftPath, env = process.env }) {
  const isWin = process.platform === 'win32'
  const safePath = env.PATH || (isWin ? env.Path : '/usr/local/bin:/usr/bin:/bin')
  const sandboxDriver = ALLOWED_SANDBOX_DRIVERS.has(env.SANDBOX_DRIVER)
    ? env.SANDBOX_DRIVER
    : 'local_venv'
  const prPolicy = ALLOWED_PR_POLICIES.has(env.PR_POLICY) ? env.PR_POLICY : 'strict'
  const branchMode = ALLOWED_BRANCH_MODES.has(env.BRANCH_MODE) ? env.BRANCH_MODE : 'per_run'

  return {
    PATH: safePath,
    ...(isWin && env.SystemRoot ? { SystemRoot: env.SystemRoot } : {}),
    HOME: env.HOME || '/tmp',
    TMPDIR: env.TMPDIR || '/tmp',
    LANG: env.LANG || 'en_US.UTF-8',
    PYTHONPATH: riftPath,
    SANDBOX_DRIVER: sandboxDriver,
    PR_POLICY: prPolicy,
    BRANCH_MODE: branchMode,
    RIFT_RUNS_DIR: env.RIFT_RUNS_DIR || '/tmp/rift/runs',
    ...(env.RIFT_SANDBOX_IMAGE ? { RIFT_SANDBOX_IMAGE: env.RIFT_SANDBOX_IMAGE } : {}),
  }
}
