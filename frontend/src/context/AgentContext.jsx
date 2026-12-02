import React, { useState, useCallback, useRef, useEffect } from 'react'
import axios from 'axios'
import { AgentContext } from './useAgent'

const DEFAULT_RENDER_BACKEND = 'https://rift-ci-cd-backend.onrender.com'

function resolveApiBase() {
  const configured = (import.meta.env.VITE_API_URL || '').trim().replace(/\/+$/, '')
  if (configured) return configured
  if (typeof window !== 'undefined') {
    const { hostname, origin } = window.location
    if (hostname === 'localhost' || hostname === '127.0.0.1') {
      return ''
    }
    if (origin === DEFAULT_RENDER_BACKEND) {
      return ''
    }
  }
  return import.meta.env.PROD ? DEFAULT_RENDER_BACKEND : ''
}

const API_BASE = resolveApiBase()

const api = axios.create({
  baseURL: API_BASE,
  timeout: 30000,
  headers: { 'Content-Type': 'application/json' },
})

const TERMINAL_EVENT_TYPES = new Set(['RUN_COMPLETED', 'RUN_FAILED', 'RUN_CANCELLED'])

function readStoredApiKey() {
  try {
    return window.sessionStorage.getItem('rift_api_key') || ''
  } catch {
    return ''
  }
}

function readStoredRunId() {
  try {
    return window.sessionStorage.getItem('rift_active_run_id') || ''
  } catch {
    return ''
  }
}

function writeSessionKey(key, value) {
  try {
    if (value) window.sessionStorage.setItem(key, value)
    else window.sessionStorage.removeItem(key)
  } catch {
    // ignore storage restriction
  }
}

/**
 * Stream Server-Sent Events via fetch() so Authorization Bearer headers work natively.
 */
async function streamSseEvents(url, headers, onEnvelope, signal) {
  const response = await fetch(url, {
    method: 'GET',
    headers: { Accept: 'text/event-stream', ...headers },
    signal,
  })

  if (!response.ok || !response.body) {
    throw new Error(`SSE stream failed with status ${response.status}`)
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    const frames = buffer.split(/\r?\n\r?\n/)
    buffer = frames.pop() ?? ''

    for (const frame of frames) {
      if (!frame.trim() || frame.trim().startsWith(':')) continue
      const dataLines = frame
        .split(/\r?\n/)
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trim())
      if (dataLines.length === 0) continue

      try {
        const envelope = JSON.parse(dataLines.join('\n'))
        const shouldStop = onEnvelope(envelope)
        if (shouldStop) return
      } catch {
        // ignore malformed SSE frame
      }
    }
  }
}

function mapRunToHistoryItem(run) {
  let mappedStatus = 'error'
  if (run.status === 'completed' || run.ciCdPassed === true) mappedStatus = 'success'
  else if (run.status === 'failed') mappedStatus = 'failed'

  return {
    id: run.runId,
    repoUrl: run.repoUrl,
    timestamp: new Date(run.finishedAt || run.createdAt).toLocaleString(),
    errorsDetected: run.errorsDetected ?? 0,
    fixesApplied: run.fixesApplied ?? 0,
    prNumber: run.prNumber ?? null,
    prUrl: run.prUrl ?? null,
    status: mappedStatus,
  }
}

const AgentProvider = ({ children }) => {
  const [config, setConfig] = useState({
    repoUrl: '',
    teamName: '',
    leaderName: '',
    apiKey: readStoredApiKey(),
    token: '',
    openaiKey: '',
    geminiKey: '',
    branchMode: 'per_run',
    prPolicy: 'strict',
  })

  const [status, setStatus] = useState('idle')
  const [currentStep, setCurrentStep] = useState('')
  const [activeRunId, setActiveRunId] = useState(readStoredRunId)
  const [results, setResults] = useState(null)
  const [errors, setErrors] = useState([])
  const [history, setHistory] = useState([])
  const [error, setError] = useState(null)
  const [startTime, setStartTime] = useState(null)
  const [endTime, setEndTime] = useState(null)
  const [branchName, setBranchName] = useState('')
  const [cicdRuns, setCicdRuns] = useState([])
  const [backendStatus, setBackendStatus] = useState({
    state: 'checking',
    target: API_BASE || (typeof window !== 'undefined' ? window.location.origin : DEFAULT_RENDER_BACKEND),
    details: null,
  })
  const [authRequired, setAuthRequired] = useState(false)

  const abortRef = useRef(null)

  const buildHeaders = useCallback(
    (overrideKey) => {
      const key = (overrideKey ?? config.apiKey ?? '').trim()
      return key ? { Authorization: `Bearer ${key}` } : {}
    },
    [config.apiKey]
  )

  const updateConfig = useCallback((updates) => {
    setConfig((prev) => {
      const next = { ...prev, ...updates }
      if (Object.hasOwn(updates, 'apiKey')) {
        writeSessionKey('rift_api_key', (updates.apiKey || '').trim())
      }
      return next
    })
  }, [])

  const applyFinalRun = useCallback((run) => {
    const raw = run.result || {}
    const normalized = {
      ...raw,
      runId: run.runId,
      success: run.ciCdPassed ?? raw.success ?? false,
      errorsDetected: run.errorsDetected ?? raw.errors_detected ?? 0,
      fixesApplied: run.fixesApplied ?? raw.fixes_applied ?? 0,
      prCreated: run.prNumber ?? raw.pr_created ?? null,
      pullRequestNumber: run.prNumber ?? raw.pull_request_number ?? null,
      prUrl: run.prUrl || raw.pr_url || null,
      branchName: run.branchName || raw.branch_name || '',
      score: run.score || raw.score || null,
      fixes: run.fixes || raw.fixes || [],
      diagnosticSummary: raw.diagnostic_summary || [],
      errorMessage: run.errorMessage || raw.error || null,
      ciCdTimeline: run.ciCdTimeline || raw.ci_cd_timeline || [],
      totalTimeSeconds: run.totalTimeSeconds ?? raw.total_time_seconds ?? null,
      repository_url: run.repoUrl,
    }

    setResults(normalized)
    setErrors(normalized.fixes || [])
    if (normalized.branchName) setBranchName(normalized.branchName)

    const timeline = normalized.ciCdTimeline || []
    if (timeline.length > 0) {
      setCicdRuns(
        timeline.map((item, idx) => ({
          id: item.iteration || idx + 1,
          timestamp: item.timestamp || new Date().toLocaleTimeString(),
          status: item.status || 'failed',
          iteration: item.iteration || idx + 1,
          maxIterations: item.max_iterations || 5,
        }))
      )
    }

    if (run.startedAt) setStartTime(new Date(run.startedAt).getTime())
    setEndTime(new Date(run.finishedAt || Date.now()).getTime())

    if (run.status === 'completed' || run.ciCdPassed === true) {
      setStatus('success')
      setCurrentStep('Analysis and healing completed!')
    } else if (run.status === 'failed') {
      setStatus('failed')
      setCurrentStep('CI/CD checks finished with remaining failures.')
    } else {
      setStatus('error')
      setError(run.errorMessage || `Run ended with status: ${run.status}`)
      setCurrentStep('')
    }

    writeSessionKey('rift_active_run_id', '')
  }, [])

  const loadHistory = useCallback(async () => {
    try {
      const res = await api.get('/api/runs?limit=20', {
        headers: buildHeaders(),
      })
      setAuthRequired(false)
      const runs = res.data?.runs || []
      setHistory(runs.map(mapRunToHistoryItem))
    } catch (err) {
      if (err.response?.status === 401) {
        setAuthRequired(true)
      }
    }
  }, [buildHeaders])

  const watchRun = useCallback(
    async (runId) => {
      if (abortRef.current) abortRef.current.abort()
      const controller = new AbortController()
      abortRef.current = controller

      const headers = buildHeaders()
      const eventsUrl = `${API_BASE}/api/runs/${runId}/events`

      try {
        await streamSseEvents(
          eventsUrl,
          headers,
          (envelope) => {
            const payload = envelope?.payload || {}
            const type = envelope?.type || payload.type

            if (payload.branch_name) setBranchName(payload.branch_name)

            if (type === 'RUN_QUEUED') {
              setCurrentStep('Queued for sandbox execution...')
            } else if (type === 'STAGE_STARTED') {
              const stageMap = {
                worker_started: 'Clone & prepare isolated workspace...',
                analyze_repo: 'Analyze repository & discover test suites...',
              }
              setCurrentStep(stageMap[payload.stage] || `Running stage: ${payload.stage}`)
            } else if (type === 'ITERATION_UPDATE') {
              setCurrentStep(
                `Analyze & Test Iteration ${payload.iteration}/${payload.max_iterations}`
              )
              setCicdRuns((prev) => {
                const entry = {
                  id: payload.iteration,
                  iteration: payload.iteration,
                  maxIterations: payload.max_iterations || 5,
                  status: payload.status || 'failed',
                  timestamp: payload.timestamp || new Date().toLocaleTimeString(),
                }
                const filtered = prev.filter((item) => item.id !== entry.id)
                return [...filtered, entry].sort((a, b) => a.iteration - b.iteration)
              })
            } else if (type === 'ERROR_CLASSIFIED') {
              setCurrentStep(`Detect & classify (${payload.errors_count} issues)`)
            } else if (type === 'PATCH_APPLIED') {
              if (payload.fixes_count === 0 && (payload.failed_count || 0) > 0) {
                const firstDiag = Array.isArray(payload.diagnostics) ? payload.diagnostics[0] : null
                const reason =
                  firstDiag?.failure_reason ||
                  firstDiag?.llm_error ||
                  firstDiag?.rollback_reason ||
                  firstDiag?.skip_reason ||
                  'no patches applied'
                setCurrentStep(`No fix applied (${payload.failed_count} failed): ${reason}`)
              } else {
                setCurrentStep(`Fix applied (${payload.fixes_count} repairs)`)
              }
            } else if (type === 'PR_CREATED') {
              setCurrentStep(`PR #${payload.pr_number} published`)
            }

            return TERMINAL_EVENT_TYPES.has(type)
          },
          controller.signal
        )
      } catch (streamErr) {
        if (controller.signal.aborted) return
        console.warn('SSE stream interrupted, fetching run state:', streamErr.message)
      }

      try {
        const finalRes = await api.get(`/api/runs/${runId}`, { headers })
        if (finalRes.data?.run) {
          applyFinalRun(finalRes.data.run)
        }
        await loadHistory()
      } catch (fetchErr) {
        if (!controller.signal.aborted) {
          setError(fetchErr.response?.data?.message || fetchErr.message)
          setStatus('error')
          writeSessionKey('rift_active_run_id', '')
        }
      }
    },
    [applyFinalRun, buildHeaders, loadHistory]
  )

  const checkBackendHealth = useCallback(async () => {
    const target =
      API_BASE || (typeof window !== 'undefined' ? window.location.origin : DEFAULT_RENDER_BACKEND)
    try {
      const res = await api.get('/api/health', {
        validateStatus: (s) => s === 200 || s === 503,
      })
      const isOk = res.status === 200 && res.data?.status === 'ok'
      setBackendStatus({
        state: isOk ? 'connected' : 'degraded',
        target,
        details: res.data || null,
      })
    } catch {
      setBackendStatus({
        state: 'unreachable',
        target,
        details: null,
      })
    }
  }, [])

  useEffect(() => {
    let active = true
    const headers = buildHeaders()
    const target =
      API_BASE || (typeof window !== 'undefined' ? window.location.origin : DEFAULT_RENDER_BACKEND)

    api
      .get('/api/health', { validateStatus: (s) => s === 200 || s === 503 })
      .then((res) => {
        if (!active) return
        const isOk = res.status === 200 && res.data?.status === 'ok'
        setBackendStatus({
          state: isOk ? 'connected' : 'degraded',
          target,
          details: res.data || null,
        })
      })
      .catch(() => {
        if (!active) return
        setBackendStatus({ state: 'unreachable', target, details: null })
      })

    api
      .get('/api/runs?limit=20', { headers })
      .then((res) => {
        if (!active) return
        setAuthRequired(false)
        const runs = res.data?.runs || []
        setHistory(runs.map(mapRunToHistoryItem))
      })
      .catch((err) => {
        if (!active) return
        if (err.response?.status === 401) {
          setAuthRequired(true)
        }
      })

    const pendingRunId = readStoredRunId()
    if (!pendingRunId) {
      return () => {
        active = false
      }
    }

    api
      .get(`/api/runs/${pendingRunId}`, { headers })
      .then((res) => {
        if (!active) return
        const run = res.data?.run
        if (!run) return
        if (run.status === 'queued' || run.status === 'running') {
          setActiveRunId(run.runId)
          setStatus('running')
          if (run.branchName) setBranchName(run.branchName)
          setStartTime(new Date(run.startedAt || run.createdAt).getTime())
          watchRun(run.runId)
        } else {
          applyFinalRun(run)
        }
      })
      .catch(() => {})

    return () => {
      active = false
    }
  }, [applyFinalRun, buildHeaders, config.apiKey, watchRun])

  const runAgent = useCallback(async () => {
    if (!config.repoUrl || !config.teamName || !config.leaderName) {
      setError('Please fill in all required fields')
      return
    }

    const now = Date.now()
    setStartTime(now)
    setEndTime(null)
    setStatus('running')
    setError(null)
    setResults(null)
    setErrors([])
    setCicdRuns([])
    setBranchName('')
    setCurrentStep('Submitting run to queue...')

    try {
      const response = await api.post(
        '/api/runs',
        {
          repoUrl: config.repoUrl,
          teamName: config.teamName,
          leaderName: config.leaderName,
          token: config.token,
          openaiKey: config.openaiKey,
          geminiKey: config.geminiKey,
          branchMode: config.branchMode,
          prPolicy: config.prPolicy,
        },
        { headers: buildHeaders() }
      )

      const { runId, branchName: queuedBranch } = response.data
      setActiveRunId(runId)
      writeSessionKey('rift_active_run_id', runId)
      if (queuedBranch) setBranchName(queuedBranch)

      await watchRun(runId)
    } catch (err) {
      setEndTime(Date.now())
      let errorMessage = 'An error occurred'
      if (err.response) errorMessage = err.response.data?.message || err.message
      else if (err.request) errorMessage = 'No response from server. Make sure the backend is running.'
      else errorMessage = err.message

      setError(errorMessage)
      setStatus('error')
      writeSessionKey('rift_active_run_id', '')
    }
  }, [buildHeaders, config, watchRun])

  const cancelAgent = useCallback(async () => {
    if (!activeRunId) return
    try {
      await api.post(
        `/api/runs/${activeRunId}/cancel`,
        {},
        { headers: buildHeaders() }
      )
      setCurrentStep('Cancelling run...')
    } catch (err) {
      setError(err.response?.data?.message || err.message)
    }
  }, [activeRunId, buildHeaders])

  const clearResults = useCallback(() => {
    if (abortRef.current) abortRef.current.abort()
    setResults(null)
    setErrors([])
    setStatus('idle')
    setActiveRunId('')
    writeSessionKey('rift_active_run_id', '')
    setCurrentStep('')
    setError(null)
    setCicdRuns([])
    setEndTime(null)
  }, [])

  const value = {
    config,
    updateConfig,
    status,
    currentStep,
    activeRunId,
    results,
    errors,
    history,
    error,
    startTime,
    endTime,
    branchName,
    cicdRuns,
    backendStatus,
    authRequired,
    checkBackendHealth,
    runAgent,
    cancelAgent,
    clearResults,
    loadHistory,
  }

  return <AgentContext.Provider value={value}>{children}</AgentContext.Provider>
}

export { AgentProvider }
