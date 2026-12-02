import React from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  Play, CheckCircle, XCircle, Clock, GitBranch, GitPullRequest, FileCode,
  Sparkles, RefreshCw, ExternalLink, AlertCircle, Trophy,
  Zap, Target, TrendingUp, Activity, Link, Users, Timer,
  ShieldCheck, ShieldX, BarChart2
} from 'lucide-react'
import { useAgent } from '../context/useAgent'

/* ─── helpers ─────────────────────────────────────────────────── */
const fmtElapsed = (ms) => {
  if (!ms || ms < 0) return '—'
  const totalSec = Math.floor(ms / 1000)
  const m = Math.floor(totalSec / 60)
  const s = totalSec % 60
  return m > 0 ? `${m}m ${s}s` : `${s}s`
}

const BUG_COLORS = {
  LINTING: '#d29922',
  SYNTAX: '#f85149',
  LOGIC: '#58a6ff',
  TYPE_ERROR: '#e879f9',
  IMPORT: '#fb923c',
  INDENTATION: '#34d399',
}

const bugColor = (type) => BUG_COLORS[(type || '').toUpperCase()] || '#94a3b8'

/* ─── sub-components ──────────────────────────────────────────── */

/** ① Run Summary Card */
const RunSummaryCard = ({ config, results, branchName, startTime, endTime, cicdPassed }) => {
  const elapsed = endTime && startTime ? endTime - startTime : null
  const prNum = results?.prCreated || results?.pullRequestNumber || results?.pull_request_number || results?.pr_created

  const rows = [
    { icon: <Link size={15} />, label: 'Repository URL', value: config.repoUrl || '—' },
    { icon: <Users size={15} />, label: 'Team / Leader', value: config.teamName && config.leaderName ? `${config.teamName} / ${config.leaderName}` : '—' },
    { icon: <GitBranch size={15} />, label: 'Branch Created', value: branchName || '—' },
    { icon: <GitPullRequest size={15} />, label: 'Pull Request', value: prNum ? `#${prNum}` : '—' },
    { icon: <AlertCircle size={15} />, label: 'Failures Detected', value: results?.errorsDetected ?? results?.total_failures_detected ?? '—' },
    { icon: <Sparkles size={15} />, label: 'Fixes Applied', value: results?.fixesApplied ?? results?.total_fixes_applied ?? '—' },
    { icon: <Timer size={15} />, label: 'Time Taken', value: fmtElapsed(elapsed) },
  ]

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      style={{
        background: 'rgba(255,255,255,0.03)',
        border: '1px solid rgba(255,255,255,0.1)',
        borderRadius: 16,
        padding: '1.5rem',
        marginBottom: '1.5rem'
      }}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '1.25rem', flexWrap: 'wrap', gap: '0.5rem' }}>
        <h3 style={{ margin: 0, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: 8 }}>
          <Activity size={18} style={{ color: '#58a6ff' }} /> Run Summary
        </h3>
        {cicdPassed !== null && (
          <span style={{
            display: 'inline-flex', alignItems: 'center', gap: 6,
            padding: '4px 14px', borderRadius: 999, fontWeight: 700,
            fontSize: '0.78rem', letterSpacing: '0.05em',
            background: cicdPassed ? 'rgba(34,197,94,0.15)' : 'rgba(248,81,73,0.15)',
            border: `1px solid ${cicdPassed ? '#22c55e' : '#f85149'}`,
            color: cicdPassed ? '#22c55e' : '#f85149'
          }}>
            {cicdPassed ? <ShieldCheck size={14} /> : <ShieldX size={14} />}
            CI/CD {cicdPassed ? 'PASSED' : 'FAILED'}
          </span>
        )}
      </div>

      <div className="summary-grid">
        {rows.map(({ icon, label, value }) => (
          <div key={label} style={{
            background: 'rgba(0,0,0,0.25)', borderRadius: 10,
            padding: '0.75rem 1rem', display: 'flex', alignItems: 'flex-start', gap: 10
          }}>
            <span style={{ color: '#58a6ff', marginTop: 2, flexShrink: 0 }}>{icon}</span>
            <div style={{ minWidth: 0 }}>
              <div style={{ fontSize: '0.7rem', color: '#8b949e', marginBottom: 2 }}>{label}</div>
              <div style={{
                fontWeight: 600, fontSize: '0.85rem', color: '#e6edf3',
                wordBreak: 'break-all', fontFamily: label === 'Repository URL' || label === 'Branch Created' ? 'monospace' : 'inherit'
              }}>
                {value}
              </div>
            </div>
          </div>
        ))}
      </div>
    </motion.div>
  )
}

/** ② Score Breakdown Panel */
const ScorePanel = ({ results, startTime, endTime }) => {
  const backendScore = results?.score
  const elapsed = results?.totalTimeSeconds ? results.totalTimeSeconds / 60 : (endTime && startTime ? (endTime - startTime) / 60000 : 0)

  const baseScore = backendScore?.base_score ?? 100
  const speedBonus = backendScore?.speed_bonus ?? (elapsed < 5 && results?.success !== false ? 10 : 0)
  const penalty = backendScore?.efficiency_penalty ?? 0
  const final = backendScore?.final_score ?? Math.max(0, baseScore + speedBonus - penalty)
  const pct = Math.min(100, (final / 110) * 100)

  const items = [
    { icon: <Target size={16} />, label: 'Base Score', value: `+${baseScore}`, color: '#58a6ff' },
    { icon: <Zap size={16} />, label: `Speed Bonus (${elapsed.toFixed(1)}m)`, value: `+${speedBonus}`, color: speedBonus > 0 ? '#22c55e' : '#8b949e' },
    { icon: <TrendingUp size={16} />, label: `Efficiency Penalty`, value: penalty > 0 ? `-${penalty}` : '0', color: penalty > 0 ? '#f85149' : '#22c55e' },
  ]

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: 0.05 }}
      style={{
        background: 'linear-gradient(135deg, rgba(59,130,246,0.1), rgba(147,51,234,0.1))',
        border: '1px solid rgba(99,102,241,0.3)',
        borderRadius: 16,
        padding: '1.5rem',
        marginBottom: '1.5rem'
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: '1.25rem' }}>
        <Trophy size={20} style={{ color: '#fbbf24' }} />
        <h3 style={{ margin: 0, fontSize: '1rem' }}>Score Breakdown</h3>
      </div>

      {/* Big score number */}
      <div style={{ textAlign: 'center', marginBottom: '1.5rem' }}>
        <div style={{
          fontSize: 'clamp(2.5rem, 8vw, 4.5rem)', fontWeight: 900, lineHeight: 1,
          background: 'linear-gradient(135deg, #3b82f6, #8b5cf6)',
          WebkitBackgroundClip: 'text', WebkitTextFillColor: 'transparent'
        }}>
          {final}
        </div>
        <div style={{ color: '#8b949e', fontSize: '0.8rem', marginTop: 4 }}>out of 110 pts</div>
      </div>

      {/* Breakdown grid */}
      <div className="score-grid">
        {items.map(({ icon, label, value, color }) => (
          <div key={label} style={{
            background: 'rgba(0,0,0,0.3)', borderRadius: 10,
            padding: '0.75rem', textAlign: 'center'
          }}>
            <div style={{ color, marginBottom: 4 }}>{icon}</div>
            <div style={{ fontSize: '1.25rem', fontWeight: 700, color }}>{value}</div>
            <div style={{ fontSize: '0.65rem', color: '#8b949e', marginTop: 2 }}>{label}</div>
          </div>
        ))}
      </div>

      {/* Progress bar */}
      <div>
        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.72rem', color: '#8b949e', marginBottom: 6 }}>
          <span>Score progress</span>
          <span>{final}/110</span>
        </div>
        <div style={{ height: 10, background: 'rgba(0,0,0,0.4)', borderRadius: 5, overflow: 'hidden' }}>
          <motion.div
            initial={{ width: 0 }}
            animate={{ width: `${pct}%` }}
            transition={{ duration: 1, ease: 'easeOut' }}
            style={{
              height: '100%',
              background: 'linear-gradient(90deg, #3b82f6, #8b5cf6)',
              borderRadius: 5
            }}
          />
        </div>

        {/* Segment markers */}
        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.65rem', color: '#8b949e', marginTop: 4 }}>
          <span>0</span>
          <span>Base 100</span>
          <span>Max 110</span>
        </div>
      </div>
    </motion.div>
  )
}

/** ③ Fixes Applied Table */
const FixesTable = ({ errors }) => {
  if (!errors || errors.length === 0) return null

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: 0.1 }}
      style={{ marginBottom: '1.5rem' }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: '1rem' }}>
        <BarChart2 size={18} style={{ color: '#58a6ff' }} />
        <h3 style={{ margin: 0, fontSize: '1rem' }}>Fixes Applied</h3>
        <span style={{
          marginLeft: 'auto', background: 'rgba(59,130,246,0.15)',
          border: '1px solid rgba(59,130,246,0.3)', borderRadius: 999,
          padding: '2px 10px', fontSize: '0.75rem', color: '#58a6ff'
        }}>
          {errors.length} total
        </span>
      </div>

      <div style={{ overflowX: 'auto', borderRadius: 12, border: '1px solid rgba(255,255,255,0.08)', WebkitOverflowScrolling: 'touch' }}>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem' }}>
          <thead>
            <tr style={{ background: 'rgba(0,0,0,0.4)' }}>
              {['File', 'Bug Type', 'Line Number', 'Commit Message', 'Status'].map(h => (
                <th key={h} style={{
                  padding: '10px 14px', textAlign: 'left', fontWeight: 600,
                  color: '#8b949e', whiteSpace: 'nowrap',
                  borderBottom: '1px solid rgba(255,255,255,0.08)'
                }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {errors.map((err, idx) => {
              const type = (err.bug_type || 'LOGIC').toUpperCase()
              const isFixed = err.status === 'Fixed' || err.status === 'APPLIED'
              const isRejected = typeof err.status === 'string' && err.status.startsWith('Rejected')
              const statusLabel = isFixed ? 'Fixed' : (err.status || 'Failed')
              const statusColor = isFixed ? '#22c55e' : isRejected ? '#fbbf24' : '#f85149'
              const lineNo = err.line || err.line_number || '—'
              const commit = err.commit_message || `[AI-AGENT] Fix ${type} in ${err.file}:${lineNo}`
              const exactMatch = err.expected_dashboard_output || `${type} error in ${err.file} line ${lineNo} → Fix: ${err.fix || 'resolve error'}`
              const reason =
                err.failure_reason ||
                err.llm_error ||
                err.rollback_reason ||
                err.skip_reason ||
                null
              const provider = err.provider_used || null

              return (
                <React.Fragment key={idx}>
                  <tr
                    style={{
                      background: idx % 2 === 0 ? 'rgba(0,0,0,0.15)' : 'transparent',
                      borderBottom: '1px solid rgba(255,255,255,0.04)',
                      transition: 'background 0.15s'
                    }}
                    onMouseEnter={e => e.currentTarget.style.background = 'rgba(59,130,246,0.07)'}
                    onMouseLeave={e => e.currentTarget.style.background = idx % 2 === 0 ? 'rgba(0,0,0,0.15)' : 'transparent'}
                  >
                    <td style={{ padding: '10px 14px', color: '#e6edf3', fontFamily: 'monospace', fontSize: '0.75rem', maxWidth: 180, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {err.file || '—'}
                    </td>
                    <td style={{ padding: '10px 14px' }}>
                      <span style={{
                        background: `${bugColor(type)}22`,
                        border: `1px solid ${bugColor(type)}66`,
                        color: bugColor(type),
                        borderRadius: 6, padding: '2px 8px',
                        fontWeight: 600, fontSize: '0.72rem', letterSpacing: '0.04em'
                      }}>
                        {type}
                      </span>
                    </td>
                    <td style={{ padding: '10px 14px', color: '#8b949e', fontFamily: 'monospace' }}>
                      {lineNo}
                    </td>
                    <td style={{ padding: '10px 14px', color: '#c9d1d9', fontFamily: 'monospace', fontSize: '0.72rem', maxWidth: 240, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {commit}
                    </td>
                    <td style={{ padding: '10px 14px' }}>
                      <span style={{
                        display: 'inline-flex', alignItems: 'center', gap: 5,
                        fontWeight: 700, fontSize: '0.78rem',
                        color: statusColor,
                        whiteSpace: 'nowrap'
                      }}>
                        {isFixed ? <CheckCircle size={13} /> : isRejected ? <AlertCircle size={13} /> : <XCircle size={13} />}
                        {statusLabel}
                      </span>
                    </td>
                  </tr>
                  <tr style={{ background: 'rgba(0,0,0,0.22)', borderBottom: '1px solid rgba(255,255,255,0.06)' }}>
                    <td colSpan={5} style={{ padding: '6px 14px', fontSize: '0.72rem', color: '#58a6ff', fontFamily: 'monospace' }}>
                      <div>
                        <span style={{ color: '#8b949e' }}>↳ Output Match: </span>{exactMatch}
                        {provider && (
                          <span style={{ color: '#8b949e', marginLeft: 8 }}>
                            [provider: {provider}]
                          </span>
                        )}
                      </div>
                      {!isFixed && reason && (
                        <div style={{ marginTop: 4, color: statusColor, wordBreak: 'break-word' }}>
                          <span style={{ color: '#8b949e' }}>↳ Why Not Fixed: </span>{reason}
                        </div>
                      )}
                    </td>
                  </tr>
                </React.Fragment>
              )
            })}
          </tbody>
        </table>
      </div>
    </motion.div>
  )
}

/** ④ CI/CD Status Timeline */
const CicdTimeline = ({ cicdRuns }) => {
  if (!cicdRuns || cicdRuns.length === 0) return null

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: 0.15 }}
      style={{
        background: 'rgba(255,255,255,0.02)',
        border: '1px solid rgba(255,255,255,0.08)',
        borderRadius: 16,
        padding: '1.5rem',
        marginBottom: '1.5rem'
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: '1.25rem' }}>
        <Activity size={18} style={{ color: '#58a6ff' }} />
        <h3 style={{ margin: 0, fontSize: '1rem' }}>CI/CD Status Timeline</h3>
        <span style={{
          marginLeft: 'auto', background: 'rgba(139,92,246,0.15)',
          border: '1px solid rgba(139,92,246,0.3)', borderRadius: 999,
          padding: '2px 10px', fontSize: '0.75rem', color: '#a78bfa'
        }}>
          {cicdRuns.length}/{cicdRuns[0]?.maxIterations || 5} runs
        </span>
      </div>

      <div style={{ position: 'relative', paddingLeft: 28 }}>
        {/* Vertical line */}
        <div style={{
          position: 'absolute', left: 8, top: 8,
          width: 2, bottom: 8,
          background: 'linear-gradient(to bottom, #3b82f6, #8b5cf6)',
          borderRadius: 2, opacity: 0.4
        }} />

        <AnimatePresence>
          {cicdRuns.map((run, idx) => {
            const isPass = run.status === 'passed'
            const isRun = run.status === 'running'
            const color = isRun ? '#fbbf24' : isPass ? '#22c55e' : '#f85149'

            return (
              <motion.div
                key={run.id}
                initial={{ opacity: 0, x: -10 }}
                animate={{ opacity: 1, x: 0 }}
                transition={{ delay: idx * 0.12 }}
                style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 12, position: 'relative' }}
              >
                {/* Dot */}
                <div style={{
                  position: 'absolute', left: -20,
                  width: 12, height: 12, borderRadius: '50%',
                  background: color, boxShadow: `0 0 8px ${color}`,
                  flexShrink: 0
                }} />

                <div className="timeline-row" style={{ border: `1px solid ${color}33` }}>
                  {/* Badge */}
                  <span style={{
                    display: 'inline-flex', alignItems: 'center', gap: 5,
                    background: `${color}22`, border: `1px solid ${color}66`,
                    color, borderRadius: 6, padding: '3px 10px',
                    fontWeight: 700, fontSize: '0.72rem', letterSpacing: '0.05em',
                    minWidth: 80, justifyContent: 'center'
                  }}>
                    {isRun
                      ? <><div style={{ width: 8, height: 8, borderRadius: '50%', background: '#fbbf24', animation: 'pulse 1s infinite' }} /> RUNNING</>
                      : isPass
                        ? <><ShieldCheck size={12} /> PASSED</>
                        : <><ShieldX size={12} /> FAILED</>
                    }
                  </span>

                  {/* Iteration */}
                  <span style={{ fontSize: '0.78rem', color: '#8b949e' }}>
                    Iteration <strong style={{ color: '#c9d1d9' }}>{run.iteration}/{run.maxIterations}</strong>
                  </span>

                  {/* Timestamp */}
                  <span className="timeline-timestamp">
                    <Clock size={11} style={{ marginRight: 4, verticalAlign: 'middle' }} />
                    {run.timestamp}
                  </span>
                </div>
              </motion.div>
            )
          })}
        </AnimatePresence>
      </div>
    </motion.div>
  )
}

/* ─── Main Dashboard ──────────────────────────────────────────── */
const Dashboard = () => {
  const {
    config, updateConfig,
    status, currentStep,
    results, errors,
    history, error: agentError,
    runAgent, cancelAgent, clearResults,
    startTime, endTime,
    branchName, cicdRuns,
    backendStatus, authRequired, checkBackendHealth
  } = useAgent()

  const getStatusBadge = () => {
    const map = {
      idle: { cls: 'status-idle', text: 'Ready' },
      running: { cls: 'status-running', text: 'Running' },
      success: { cls: 'status-success', text: 'Completed' },
      failed: { cls: 'status-error', text: 'Failed' },
      error: { cls: 'status-error', text: 'Error' }
    }
    return map[status] || map.idle
  }

  const statusBadge = getStatusBadge()
  const cicdPassed = results ? results.success === true : null
  const showResults = (status === 'success' || status === 'failed') && results

  return (
    <div className="dashboard">
      <div className="dashboard-header">
        <h1>Agent Dashboard</h1>
        <p>Configure and run the AI agent to fix bugs in your repository</p>
        {backendStatus && (
          <div style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 10,
            marginTop: '0.75rem',
            padding: '6px 12px',
            borderRadius: 999,
            fontSize: '0.76rem',
            background: 'rgba(255,255,255,0.04)',
            border: `1px solid ${
              backendStatus.state === 'connected'
                ? 'rgba(34,197,94,0.4)'
                : backendStatus.state === 'degraded'
                  ? 'rgba(210,153,34,0.45)'
                  : 'rgba(248,81,73,0.45)'
            }`,
            color: '#c9d1d9',
            flexWrap: 'wrap',
            justifyContent: 'center',
          }}>
            <span style={{
              width: 8,
              height: 8,
              borderRadius: '50%',
              background:
                backendStatus.state === 'connected'
                  ? '#22c55e'
                  : backendStatus.state === 'degraded'
                    ? '#d29922'
                    : '#f85149',
            }} />
            <span>
              Backend:{' '}
              <strong style={{ color: '#e6edf3' }}>
                {backendStatus.state === 'connected'
                  ? 'Connected'
                  : backendStatus.state === 'degraded'
                    ? `Connected (${backendStatus.details?.redis === 'not_configured' ? 'Redis not configured' : 'degraded'})`
                    : backendStatus.state === 'checking'
                      ? 'Checking...'
                      : 'Unreachable'}
              </strong>
            </span>
            <span style={{ color: '#8b949e', fontFamily: 'monospace' }}>
              {backendStatus.target}
            </span>
            {authRequired && (
              <span style={{ color: '#fbbf24' }}>
                • API Key Required
              </span>
            )}
            <button
              type="button"
              onClick={checkBackendHealth}
              title="Re-check backend connection"
              style={{
                background: 'transparent',
                border: 'none',
                color: '#58a6ff',
                cursor: 'pointer',
                display: 'inline-flex',
                alignItems: 'center',
                padding: 0,
              }}
            >
              <RefreshCw size={13} />
            </button>
          </div>
        )}
      </div>

      <div className="dashboard-grid">
        {/* ── Configuration Form ── */}
        <motion.div className="form-card" initial={{ opacity: 0, x: -20 }} animate={{ opacity: 1, x: 0 }}>
          <h2 style={{ marginBottom: '1.5rem', fontSize: '1.25rem' }}>Configuration</h2>

          <div className="form-group">
            <label>Repository URL *</label>
            <input
              type="text"
              placeholder="https://github.com/owner/repo"
              value={config.repoUrl}
              onChange={e => updateConfig({ repoUrl: e.target.value })}
              disabled={status === 'running'}
            />
          </div>

          <div className="form-row">
            <div className="form-group">
              <label>Team Name *</label>
              <input
                type="text"
                placeholder="TEAM_A"
                value={config.teamName}
                onChange={e => updateConfig({ teamName: e.target.value })}
                disabled={status === 'running'}
              />
            </div>
            <div className="form-group">
              <label>Leader Name *</label>
              <input
                type="text"
                placeholder="JOHN"
                value={config.leaderName}
                onChange={e => updateConfig({ leaderName: e.target.value })}
                disabled={status === 'running'}
              />
            </div>
          </div>

          <div className="form-row" style={{ marginTop: '0.75rem' }}>
            <div className="form-group">
              <label style={{ fontSize: '0.75rem', color: '#8b949e' }}>GitHub Token (Optional)</label>
              <input
                type="password"
                placeholder="ghp_... (or server env)"
                value={config.token || ''}
                onChange={e => updateConfig({ token: e.target.value })}
                disabled={status === 'running'}
              />
            </div>
            <div className="form-group">
              <label style={{ fontSize: '0.75rem', color: '#8b949e' }}>AI Key (Optional: Gemini / OpenAI)</label>
              <input
                type="password"
                placeholder="Free Gemini or OpenAI key"
                value={config.geminiKey || config.openaiKey || ''}
                onChange={e => {
                  const val = e.target.value
                  if (val.startsWith('AIza') || val.startsWith('AQ.')) {
                    updateConfig({ geminiKey: val, openaiKey: '' })
                  } else {
                    updateConfig({ openaiKey: val, geminiKey: '' })
                  }
                }}
                disabled={status === 'running'}
              />
            </div>
          </div>

          <div className="form-group" style={{ marginTop: '0.75rem' }}>
            <label style={{ fontSize: '0.75rem', color: '#8b949e' }}>Rift API Key (Required when Auth Enabled)</label>
            <input
              type="password"
              placeholder="Bearer token matching server RIFT_API_KEY"
              value={config.apiKey || ''}
              onChange={e => updateConfig({ apiKey: e.target.value })}
              disabled={status === 'running'}
            />
          </div>

          <div className="form-row" style={{ marginTop: '0.75rem' }}>
            <div className="form-group">
              <label style={{ fontSize: '0.75rem', color: '#8b949e' }}>Branch Mode</label>
              <select
                value={config.branchMode || 'per_run'}
                onChange={e => updateConfig({ branchMode: e.target.value })}
                disabled={status === 'running'}
                style={{ width: '100%', padding: '0.65rem', borderRadius: 8, background: 'rgba(0,0,0,0.25)', color: '#e6edf3', border: '1px solid rgba(255,255,255,0.1)' }}
              >
                <option value="per_run">Per-Run Safe (rift/fix-&lt;id&gt;)</option>
                <option value="hackathon">Hackathon (TEAM_LEADER_AI_Fix)</option>
              </select>
            </div>
            <div className="form-group">
              <label style={{ fontSize: '0.75rem', color: '#8b949e' }}>PR Policy</label>
              <select
                value={config.prPolicy || 'strict'}
                onChange={e => updateConfig({ prPolicy: e.target.value })}
                disabled={status === 'running'}
                style={{ width: '100%', padding: '0.65rem', borderRadius: 8, background: 'rgba(0,0,0,0.25)', color: '#e6edf3', border: '1px solid rgba(255,255,255,0.1)' }}
              >
                <option value="strict">Strict (PR only if tests pass)</option>
                <option value="draft_on_fail">Draft PR on remaining failures</option>
              </select>
            </div>
          </div>

          <button
            className="btn btn-primary"
            style={{ width: '100%', marginTop: '1rem' }}
            onClick={runAgent}
            disabled={status === 'running'}
          >
            {status === 'running'
              ? <>Running...</>
              : <><Play size={18} style={{ marginRight: 8 }} /> Run Agent</>}
          </button>

          {status === 'running' && (
            <button
              className="btn btn-secondary"
              style={{ width: '100%', marginTop: '0.75rem', borderColor: '#f85149', color: '#f85149' }}
              onClick={cancelAgent}
            >
              <XCircle size={16} style={{ marginRight: 8 }} /> Cancel Run
            </button>
          )}

          {status !== 'idle' && status !== 'running' && (
            <button
              className="btn btn-secondary"
              style={{ width: '100%', marginTop: '0.75rem' }}
              onClick={clearResults}
            >
              <RefreshCw size={16} style={{ marginRight: 8 }} /> Reset
            </button>
          )}

          {/* Branch preview */}
          {(branchName || (config.teamName && config.leaderName)) && (
            <div style={{
              marginTop: '1rem', padding: '0.65rem 0.9rem',
              background: 'rgba(59,130,246,0.08)',
              border: '1px solid rgba(59,130,246,0.2)',
              borderRadius: 8, fontSize: '0.75rem'
            }}>
              <span style={{ color: '#8b949e' }}>Branch: </span>
              <span style={{ color: '#58a6ff', fontFamily: 'monospace', fontWeight: 600 }}>
                {branchName || (config.branchMode === 'hackathon'
                  ? `${config.teamName.toUpperCase().replace(/\s+/g, '_')}_${config.leaderName.toUpperCase().replace(/\s+/g, '_')}_AI_Fix`
                  : 'rift/fix-<run_id>')}
              </span>
            </div>
          )}
        </motion.div>

        {/* ── Results Panel ── */}
        <motion.div className="results-panel" initial={{ opacity: 0, x: 20 }} animate={{ opacity: 1, x: 0 }}>
          <div className="results-header">
            <h2>Results</h2>
            <span className={`status-badge ${statusBadge.cls}`}>{statusBadge.text}</span>
          </div>

          <div className="results-content" style={showResults ? { alignItems: 'stretch' } : {}}>
            {/* Idle */}
            {status === 'idle' && (
              <div className="results-placeholder">
                <FileCode size={64} />
                <p>Configure the agent and click "Run Agent" to start</p>
              </div>
            )}

            {/* Running */}
            {status === 'running' && (
              <div style={{ textAlign: 'center' }}>
                <div className="loading-spinner" style={{ margin: '0 auto' }} />
                <div className="loading-steps">
                  <p style={{ marginBottom: '1.5rem', color: 'var(--primary-light)' }}>{currentStep}</p>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                    {['Clone', 'Analyze', 'Detect', 'Fix', 'Push', 'PR'].map((step, idx) => (
                      <div
                        key={step}
                        className="loading-step"
                        style={{ color: currentStep.toLowerCase().includes(step.toLowerCase()) ? 'var(--primary-light)' : 'var(--text-light)' }}
                      >
                        {currentStep.toLowerCase().includes(step.toLowerCase())
                          ? <div className="loading-spinner" style={{ width: 16, height: 16, borderWidth: 2 }} />
                          : idx < ['Clone', 'Analyze', 'Detect', 'Fix', 'Push', 'PR'].indexOf(['Clone', 'Analyze', 'Detect', 'Fix', 'Push', 'PR'].find(s => currentStep.toLowerCase().includes(s.toLowerCase())))
                            ? <CheckCircle size={16} />
                            : <Clock size={16} />}
                        {step}
                      </div>
                    ))}
                  </div>
                </div>

                {/* Live CI/CD timeline during run */}
                {cicdRuns.length > 0 && (
                  <div style={{ marginTop: '1.5rem', textAlign: 'left' }}>
                    <CicdTimeline cicdRuns={cicdRuns} />
                  </div>
                )}
              </div>
            )}

            {/* Success — four sections */}
            {showResults && (
              <div style={{ width: '100%' }}>
                {/* ① Run Summary */}
                <RunSummaryCard
                  config={config}
                  results={results}
                  branchName={branchName}
                  startTime={startTime}
                  endTime={endTime}
                  cicdPassed={cicdPassed}
                />

                {/* ② Score Breakdown */}
                <ScorePanel results={results} startTime={startTime} endTime={endTime} />

                {/* Diagnostic summary for unresolved/0-fix runs */}
                {!cicdPassed && (results?.diagnosticSummary?.length > 0 || results?.errorMessage) && (
                  <div style={{
                    background: 'rgba(248, 81, 73, 0.08)',
                    border: '1px solid rgba(248, 81, 73, 0.35)',
                    borderRadius: 12,
                    padding: '0.9rem 1.1rem',
                    marginBottom: '1.25rem',
                    fontSize: '0.8rem',
                    color: '#fca5a5',
                  }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 700, marginBottom: 6, color: '#f85149' }}>
                      <AlertCircle size={15} />
                      Repair Diagnostics
                    </div>
                    {(results?.diagnosticSummary?.length > 0
                      ? results.diagnosticSummary
                      : [results.errorMessage]
                    ).map((msg, i) => (
                      <div key={i} style={{ fontFamily: 'monospace', fontSize: '0.74rem', marginTop: i > 0 ? 4 : 0, wordBreak: 'break-word' }}>
                        • {msg}
                      </div>
                    ))}
                  </div>
                )}

                {/* ③ Fixes Table */}
                <FixesTable errors={errors} />

                {/* ④ CI/CD Timeline */}
                <CicdTimeline cicdRuns={cicdRuns} />

                {/* PR link */}
                {(results?.prCreated || results?.pullRequestNumber || results?.pull_request_number || results?.pr_created) && (() => {
                  const prNum = results.prCreated || results.pullRequestNumber || results.pull_request_number || results.pr_created
                  const repoBase = (config.repoUrl || results.repository_url || '').replace(/\/+$/, '').replace(/\.git$/, '')
                  const fallbackUrl = repoBase.startsWith('http') ? `${repoBase}/pull/${prNum}` : `https://github.com/${repoBase}/pull/${prNum}`
                  const prUrl = results.prUrl || results.pr_url || fallbackUrl
                  return (
                    <div style={{ textAlign: 'center', marginTop: '1.25rem', marginBottom: '0.5rem' }}>
                      <a
                        href={prUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{
                          background: 'rgba(34, 197, 94, 0.15)',
                          border: '1px solid #22c55e',
                          color: '#4ade80',
                          padding: '10px 22px',
                          borderRadius: 8,
                          textDecoration: 'none',
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 8,
                          fontSize: '0.92rem',
                          fontWeight: 600,
                          boxShadow: '0 4px 12px rgba(34, 197, 94, 0.15)',
                          transition: 'all 0.2s ease'
                        }}
                      >
                        <ExternalLink size={16} /> View Pull Request #{prNum} on GitHub
                      </a>
                    </div>
                  )
                })()}
              </div>
            )}

            {/* Error */}
            {status === 'error' && (
              <div className="results-placeholder" style={{ color: 'var(--error)' }}>
                <AlertCircle size={64} />
                <p>{agentError || 'An error occurred while running the agent'}</p>
              </div>
            )}
          </div>
        </motion.div>
      </div>

      {/* ── History ── */}
      {history.length > 0 && (
        <motion.div className="history-section" initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.3 }}>
          <div className="history-header"><h2>Run History</h2></div>
          <div className="history-list">
            {history.map(item => (
              <div className="history-item" key={item.id}>
                <div className="history-info">
                  <h4>{item.repoUrl.split('/').pop()}</h4>
                  <p>{item.timestamp}</p>
                </div>
                <div className="history-stats">
                  <div className="history-stat">
                    <div className="history-stat-value">{item.errorsDetected}</div>
                    <div className="history-stat-label">Errors</div>
                  </div>
                  <div className="history-stat">
                    <div className="history-stat-value">{item.fixesApplied}</div>
                    <div className="history-stat-label">Fixed</div>
                  </div>
                  <div className="history-stat">
                    <div className="history-stat-value" style={{ color: item.status === 'success' ? 'var(--success)' : 'var(--error)' }}>
                      {item.status === 'success' ? <CheckCircle size={20} /> : <XCircle size={20} />}
                    </div>
                    <div className="history-stat-label">Status</div>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </motion.div>
      )}
    </div>
  )
}

export default Dashboard
