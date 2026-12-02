import { spawn } from 'child_process'
import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'
import { buildChildSandboxEnv } from '../middleware/security.js'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)

const TERMINAL_EVENT_TYPES = new Set(['RUN_COMPLETED', 'RUN_FAILED', 'RUN_CANCELLED'])

export { TERMINAL_EVENT_TYPES }

/**
 * Create a per-run worker processor supporting concurrent isolated runs,
 * live EVENT: JSON streaming to SQLite + Pub/Sub, and targeted cancellation.
 */
export function createAgentProcessor({
  env = process.env,
  runsStore,
  spawnFn = spawn,
  secretVault = new Map(),
  getBroker,
}) {
  const activeProcesses = new Map()
  const cancelledRuns = new Set()

  const emitAndPersist = async (runId, event) => {
    const envelope = await runsStore.appendEvent(runId, event)
    const broker = getBroker ? getBroker() : null
    if (broker) {
      await broker.publishEvent(runId, envelope)
    }
    return envelope
  }

  const cancelActiveRun = async (runId) => {
    cancelledRuns.add(runId)
    const proc = activeProcesses.get(runId)
    if (proc) {
      try {
        proc.kill('SIGTERM')
        setTimeout(() => {
          try {
            proc.kill('SIGKILL')
          } catch {
            // already exited
          }
        }, 1000)
      } catch {
        // ignore kill race
      }
      return true
    }
    return false
  }

  const processJob = async (jobData) => {
    const {
      runId,
      repoUrl,
      headSha,
      teamName,
      leaderName,
      retryLimit,
      prPolicy,
      branchMode,
      sandboxDriver,
    } = jobData

    if (cancelledRuns.has(runId)) {
      const finishedAt = new Date().toISOString()
      await runsStore.updateRun(runId, {
        status: 'cancelled',
        finished_at: finishedAt,
        error_message: 'Run was cancelled before execution started',
      })
      await emitAndPersist(runId, {
        type: 'RUN_CANCELLED',
        run_id: runId,
        status: 'cancelled',
        timestamp: finishedAt,
      })
      secretVault.delete(runId)
      cancelledRuns.delete(runId)
      return { status: 'cancelled' }
    }

    const startedAt = new Date().toISOString()
    await runsStore.updateRun(runId, {
      status: 'running',
      started_at: startedAt,
    })
    await emitAndPersist(runId, {
      type: 'STAGE_STARTED',
      run_id: runId,
      stage: 'worker_started',
      timestamp: startedAt,
    })

    const backendRoot = path.join(__dirname, '..')
    const riftPath = fs.existsSync(path.join(backendRoot, 'rift'))
      ? backendRoot
      : path.join(backendRoot, '..')
    const pythonBin = env.PYTHON_BIN || (process.platform === 'win32' ? 'python' : 'python3')
    const runSecrets = secretVault.get(runId) || {}

    const payload = {
      runId,
      repoUrl,
      headSha: headSha || null,
      teamName,
      leaderName,
      token: runSecrets.token || jobData.token || env.GITHUB_TOKEN || '',
      openaiKey: runSecrets.openaiKey || jobData.openaiKey || env.OPENAI_API_KEY || '',
      geminiKey: runSecrets.geminiKey || jobData.geminiKey || env.GEMINI_API_KEY || '',
      groqKey: runSecrets.groqKey || jobData.groqKey || env.GROQ_API_KEY || '',
      retryLimit,
      prPolicy,
      branchMode,
      sandboxDriver,
    }

    const sandboxEnv = buildChildSandboxEnv({ riftPath, env })
    const timeoutMs = Math.max(5000, Number(env.RUN_TIMEOUT_MS || 15 * 60 * 1000))

    return new Promise((resolve) => {
      let stdoutBuffer = ''
      let stderrOutput = ''
      let parsedResult = null
      let parsedError = ''
      let timedOut = false

      let pythonProcess
      try {
        pythonProcess = spawnFn(pythonBin, ['-u', '-m', 'rift.cli'], {
          cwd: riftPath,
          stdio: ['pipe', 'pipe', 'pipe'],
          env: sandboxEnv,
        })
      } catch (spawnErr) {
        const finishedAt = new Date().toISOString()
        secretVault.delete(runId)
        Promise.resolve()
          .then(() =>
            runsStore.updateRun(runId, {
              status: 'error',
              error_message: `Failed to start agent: ${spawnErr.message}`,
              finished_at: finishedAt,
            })
          )
          .then(() =>
            emitAndPersist(runId, {
              type: 'RUN_FAILED',
              run_id: runId,
              status: 'error',
              message: spawnErr.message,
              timestamp: finishedAt,
            })
          )
          .finally(() => resolve({ status: 'error' }))
        return
      }

      activeProcesses.set(runId, pythonProcess)

      const timer = setTimeout(() => {
        timedOut = true
        try {
          pythonProcess.kill('SIGTERM')
          setTimeout(() => {
            try {
              pythonProcess.kill('SIGKILL')
            } catch {
              // ignore
            }
          }, 1000)
        } catch {
          // ignore
        }
      }, timeoutMs)

      let eventChain = Promise.resolve()

      const processLine = (rawLine) => {
        const line = rawLine.trim()
        if (!line) return

        if (line.startsWith('EVENT:')) {
          try {
            const evt = JSON.parse(line.slice(6))
            eventChain = eventChain.then(async () => {
              if (evt.branch_name) {
                await runsStore.updateRun(runId, { branch_name: evt.branch_name })
              }
              await emitAndPersist(runId, evt)
            })
          } catch {
            // ignore malformed event line
          }
          return
        }

        if (line.startsWith('RESULT:')) {
          try {
            parsedResult = JSON.parse(line.slice(7))
          } catch {
            // ignore malformed result line
          }
          return
        }

        if (line.startsWith('ERROR:')) {
          parsedError = line.slice(6).trim()
        }
      }

      pythonProcess.stdout.on('data', (chunk) => {
        stdoutBuffer += chunk.toString()
        const lines = stdoutBuffer.split(/\r?\n/)
        stdoutBuffer = lines.pop() ?? ''
        for (const line of lines) {
          processLine(line)
        }
      })

      pythonProcess.stderr.on('data', (chunk) => {
        stderrOutput += chunk.toString()
      })

      pythonProcess.on('error', (err) => {
        parsedError = err.message
      })

      pythonProcess.on('close', async (code) => {
        clearTimeout(timer)
        activeProcesses.delete(runId)
        secretVault.delete(runId)

        if (stdoutBuffer.trim()) {
          processLine(stdoutBuffer)
        }
        await eventChain

        const finishedAt = new Date().toISOString()
        const wasCancelled = cancelledRuns.delete(runId)

        if (wasCancelled) {
          await runsStore.updateRun(runId, {
            status: 'cancelled',
            finished_at: finishedAt,
            error_message: 'Run cancelled by user',
          })
          await emitAndPersist(runId, {
            type: 'RUN_CANCELLED',
            run_id: runId,
            status: 'cancelled',
            timestamp: finishedAt,
          })
          return resolve({ status: 'cancelled' })
        }

        if (parsedResult) {
          const isSuccess = Boolean(
            parsedResult.success ?? parsedResult.final_status === 'PASSED'
          )
          const finalStatus = isSuccess ? 'completed' : 'failed'
          const prNumber = parsedResult.pr_created ?? parsedResult.pull_request_number ?? null
          const prUrl = parsedResult.pr_url || null
          const errorsDetected =
            parsedResult.errors_detected ?? parsedResult.total_failures_detected ?? 0
          const fixesApplied =
            parsedResult.fixes_applied ?? parsedResult.total_fixes_applied ?? 0
          const scoreData = parsedResult.score || parsedResult.score_breakdown || null
          const totalTimeSeconds = parsedResult.total_time_seconds ?? null

          const diagnosticSummary = Array.isArray(parsedResult.diagnostic_summary)
            ? parsedResult.diagnostic_summary
            : []
          const fixDiagnosticFallback = (parsedResult.fixes || [])
            .map(
              (f) =>
                f?.failure_reason ||
                f?.llm_error ||
                f?.rollback_reason ||
                f?.skip_reason ||
                null
            )
            .find(Boolean)
          const derivedErrorMessage =
            parsedResult.error ||
            (!isSuccess ? diagnosticSummary[0] || fixDiagnosticFallback || null : null)

          await runsStore.updateRun(runId, {
            status: finalStatus,
            branch_name: parsedResult.branch_name || '',
            ci_cd_passed: isSuccess,
            pr_number: prNumber,
            pr_url: prUrl,
            score_json: scoreData ? JSON.stringify(scoreData) : null,
            errors_detected: errorsDetected,
            fixes_applied: fixesApplied,
            total_time_seconds: totalTimeSeconds,
            result_json: JSON.stringify(parsedResult),
            error_message: derivedErrorMessage,
            finished_at: finishedAt,
          })

          await emitAndPersist(runId, {
            type: isSuccess ? 'RUN_COMPLETED' : 'RUN_FAILED',
            run_id: runId,
            status: finalStatus,
            ci_cd_passed: isSuccess,
            pr_number: prNumber,
            pr_url: prUrl,
            total_time_seconds: totalTimeSeconds,
            ...(derivedErrorMessage ? { error_message: derivedErrorMessage } : {}),
            timestamp: finishedAt,
          })
          return resolve({ status: finalStatus })
        }

        const errMessage = timedOut
          ? 'Agent execution timed out'
          : parsedError || stderrOutput.slice(0, 500) || `Agent exited with code ${code}`

        await runsStore.updateRun(runId, {
          status: 'error',
          error_message: errMessage,
          finished_at: finishedAt,
        })
        await emitAndPersist(runId, {
          type: 'RUN_FAILED',
          run_id: runId,
          status: 'error',
          message: errMessage,
          timestamp: finishedAt,
        })
        return resolve({ status: 'error' })
      })

      try {
        pythonProcess.stdin.write(JSON.stringify(payload))
        pythonProcess.stdin.end()
      } catch {
        // child may have exited immediately
      }
    })
  }

  return {
    processJob,
    cancelActiveRun,
    getActiveCount: () => activeProcesses.size,
    emitAndPersist,
  }
}
