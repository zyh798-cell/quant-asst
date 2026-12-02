import { create } from 'zustand'

import {
  ApiRequestError,
  checkHealth,
  createAnalysis,
  fetchAnalysis,
  fetchDebateGraph,
  fetchReport,
  reportUrl,
  toRequestFailure,
  type RequestFailure,
} from '@/lib/api'
import { stageData, toAudit, toBacktest, toDebate, toDebateGraph, toFinal } from '@/lib/mappers'
import {
  buildMockAudit,
  buildMockBacktest,
  buildMockDebate,
  buildMockDebateGraph,
  buildMockReport,
} from '@/mocks/backtest'
import type {
  AuditBrief,
  BacktestResult,
  DebateBrief,
  DebateGraphData,
  FinalBrief,
  ReportBrief,
  RunConfig,
  Stage,
  StageId,
  SummaryKey,
} from '@/types'
import type { AnalysisStatusResponse, StageStatus } from '@/types/api'

/**
 * 阶段定义只保留标识与时长；标签与摘要文案由语言字典在渲染层提供，
 * 这样切换语言时无需重建 store 状态。
 */
const STAGE_DEFS: ReadonlyArray<{ id: StageId; duration: number }> = [
  { id: 'parse', duration: 520 },
  { id: 'backtest', duration: 820 },
  { id: 'debate', duration: 900 },
  { id: 'audit', duration: 720 },
  { id: 'risk', duration: 420 },
  { id: 'report', duration: 520 },
]

const INITIAL_STAGES: Stage[] = STAGE_DEFS.map((d) => ({
  id: d.id,
  status: 'pending',
}))

/**
 * 浏览器本地时区的 YYYY-MM-DD（与 <input type="date"> 一致）。
 * 不用 toISOString()：那是 UTC，东八区 08:00 前会取到前一天。
 */
function localDateISO(d: Date): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

/** 默认回测窗口：结束日 = 当天，开始日 = 7 天前（浏览器本地时区）。 */
function defaultDates(): { periodStart: string; periodEnd: string } {
  const end = new Date()
  const start = new Date(end)
  start.setDate(end.getDate() - 7)
  return { periodStart: localDateISO(start), periodEnd: localDateISO(end) }
}

function makeDefaultConfig(): RunConfig {
  return {
    strategy: '双均线策略，5 日线上穿 20 日线买入，死叉卖出',
    symbol: 'cn:600519',
    market: 'cn_stock',
    ...defaultDates(),
    // 与后端默认一致：A 股一手 100 股，茅台约 15 万元/手，10 万资金会因买不起一手而零成交
    initialCapital: 1_000_000,
    mock: true,
  }
}

const DEFAULT_CONFIG: RunConfig = makeDefaultConfig()

type Phase = 'idle' | 'running' | 'done' | 'failed'
type Backend = 'local' | 'remote'

interface StudioState {
  config: RunConfig
  stages: Stage[]
  phase: Phase
  /** 失败详情（分类 + 原始原因）；null 表示无错误 */
  error: RequestFailure | null
  /**
   * 真实模式下后端是否可达：null = 未探测，true/false = 最近一次探测结果。
   * 不可达时禁用运行按钮并给出启动指引，避免裸抛浏览器网络错误。
   */
  backendReady: boolean | null
  backend: Backend
  taskId: string | null
  notice: string | null
  result: BacktestResult | null
  debate: DebateBrief | null
  /** 辩论拓扑图数据（mock 本地确定性生成 / 真实走 fetchDebateGraph）；null 表示尚未生成 */
  debateGraph: DebateGraphData | null
  audit: AuditBrief | null
  final: FinalBrief | null
  report: ReportBrief | null
  setConfig: (patch: Partial<RunConfig>) => void
  /** 切换 mock / 真实模式；切到真实模式时顺带探测后端可达性 */
  toggleMock: () => Promise<void>
  /** 主动探测后端（供 UI 的「重新检测」使用） */
  probeBackend: () => Promise<void>
  run: () => Promise<void>
  reset: () => void
}

let runToken = 0
const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** 后端阶段状态 -> 前端展示态（skipped 当前不会出现，归入等待） */
function toUiStatus(status: StageStatus): StageStatus {
  return status === 'skipped' ? 'pending' : status
}

export const useStudioStore = create<StudioState>()((set, get) => {
  const patchStage = (id: StageId, patch: Partial<Stage>) => {
    set((s) => ({
      stages: s.stages.map((st) => (st.id === id ? { ...st, ...patch } : st)),
    }))
  }

  const resetResults = () =>
    set({
      stages: INITIAL_STAGES,
      error: null,
      result: null,
      debate: null,
      debateGraph: null,
      audit: null,
      final: null,
      report: null,
      taskId: null,
      notice: null,
    })

  /** 探测本地后端（2s 超时）：结果写入 backendReady，供按钮与提示渲染 */
  const probeBackend = async () => {
    set({ backendReady: null })
    const ok = await checkHealth()
    // 探测期间用户可能已切回 mock：仅当仍处于真实模式时采纳结果
    if (!get().config.mock) set({ backendReady: ok })
  }

  /** 用后端快照增量更新阶段与产物（每阶段完成即渲染，不等全部结束） */
  const applySnapshot = (body: AnalysisStatusResponse) => {
    set((s) => {
      const stages = s.stages.map((st) => {
        const remote = body.stages.find((r) => r.stage === st.id)
        if (!remote) return st
        const status = toUiStatus(remote.status)
        // 已完成的阶段不回头（避免轮询乱序导致状态回退）
        if (st.status === 'done') return st
        return {
          ...st,
          status,
          summary: remote.summary || st.summary,
        }
      })

      const result =
        body.stages.find((r) => r.stage === 'backtest' && r.status === 'done') &&
        !s.result
          ? toBacktest(stageData(body.stages, 'backtest'))
          : s.result
      const debateReady = body.stages.some(
        (r) => r.stage === 'debate' && r.status === 'done',
      )
      const auditReady = body.stages.some((r) => r.stage === 'audit' && r.status === 'done')

      return {
        stages,
        result,
        debate: debateReady ? toDebate(stageData(body.stages, 'debate')) : s.debate,
        audit: auditReady ? toAudit(stageData(body.stages, 'audit')) : s.audit,
        final: body.status === 'completed'
          ? toFinal(stageData(body.stages, 'risk'))
          : s.final,
        notice: body.notice,
        report:
          body.status === 'completed' && body.report
            ? {
                markdown: '',
                html_url: body.report.available_formats.includes('html')
                  ? reportUrl(body.id, 'html')
                  : null,
              }
            : s.report,
      }
    })
  }

  /** 真实模式：创建任务 + 轮询 + 增量渲染 */
  const runRemote = async (token: number) => {
    const { config } = get()
    const alive = () => token === runToken

    set({ phase: 'running', backend: 'remote', error: null })

    // 运行前再探一次：切换后到点击之间后端可能已经不可达
    if (!(await checkHealth())) {
      if (!alive()) return
      set({
        phase: 'failed',
        backendReady: false,
        error: { kind: 'offline', detail: 'health probe failed' },
      })
      return
    }
    if (!alive()) return

    const created = await createAnalysis({
      strategy: config.strategy,
      symbol: config.symbol,
      market: config.market,
      period_start: config.periodStart,
      period_end: config.periodEnd,
      mode: 'real',
      sandbox: 'local',
      debate_rounds: 3,
      risk_threshold: 'high',
      initial_capital: config.initialCapital,
    })
    if (!alive()) return
    set({ taskId: created.id, notice: created.notice, stages: INITIAL_STAGES })

    // 轮询：运行中每 1.5s 拉一次，阶段完成即增量渲染
    for (;;) {
      await sleep(1500)
      if (!alive()) return
      let body: AnalysisStatusResponse
      try {
        body = await fetchAnalysis(created.id)
      } catch (err) {
        if (!alive()) return
        throw err
      }
      if (!alive()) return
      applySnapshot(body)

      if (body.status === 'failed') {
        throw new ApiRequestError('task', body.error || 'task execution failed')
      }
      if (body.status === 'completed') break
    }

    // 报告正文按需拉取（失败不阻断展示）
    try {
      const markdown = await fetchReport(created.id, 'md')
      if (!alive()) return
      const htmlUrl = get().report?.html_url ?? null
      set({ report: { markdown, html_url: htmlUrl } })
    } catch {
      if (!alive()) return
    }
    // 辩论拓扑图按需拉取（Step O 新端点；失败回落后端 mock，不阻断展示）
    try {
      const graph = await fetchDebateGraph(created.id)
      if (!alive()) return
      set({ debateGraph: toDebateGraph(graph as unknown as Record<string, unknown>) })
    } catch {
      if (!alive()) return
    }
    set({ phase: 'done' })
  }

  return {
    config: DEFAULT_CONFIG,
    stages: INITIAL_STAGES,
    phase: 'idle',
    error: null,
    // 默认 mock，无需探测；切到真实模式时才检查后端可达性
    backendReady: null,
    backend: 'local',
    taskId: null,
    notice: null,
    result: null,
    debate: null,
    debateGraph: null,
    audit: null,
    final: null,
    report: null,

    setConfig: (patch) => set((s) => ({ config: { ...s.config, ...patch } })),

    toggleMock: async () => {
      // next = 切换后的 mock 值；false 表示进入真实模式，需要探测后端
      const next = !get().config.mock
      set((s) => ({ config: { ...s.config, mock: next } }))
      if (next) {
        // 切回 mock：不再依赖后端，清掉探测结果
        set({ backendReady: null })
      } else {
        await get().probeBackend()
      }
    },

    probeBackend: () => probeBackend(),

    run: async () => {
      const token = ++runToken
      const { config } = get()
      const alive = () => token === runToken

      resetResults()
      set({ phase: 'running', backend: 'local' })

      // 样例数据在本地确定性生成；真实模式交由 server/ 接口层（Step B）
      const result = config.mock ? buildMockBacktest(config) : null
      const debate = config.mock ? buildMockDebate() : null
      const debateGraph = config.mock ? buildMockDebateGraph() : null
      const audit = config.mock ? buildMockAudit() : null

      try {
        if (!config.mock) {
          await runRemote(token)
          return
        }

        for (const def of STAGE_DEFS) {
          if (!alive()) return
        patchStage(def.id, { status: 'running', summary: '' })
        await sleep(def.duration)
        if (!alive()) return
        const summary = summaryFor(def.id, result, debate, audit)
        patchStage(def.id, { status: 'done', ...summary })
        }

        set({
          phase: 'done',
          backend: 'local',
          result,
          debate,
          debateGraph,
          audit,
          report: result && debate && audit ? buildMockReport(result, debate, audit) : null,
        })
      } catch (err) {
        if (!alive()) return
        // 保留原始原因（超时 / 网络错误 / 后端返回体），由渲染层按分类选择文案
        set({ phase: 'failed', error: toRequestFailure(err) })
      }
    },

    reset: () => {
      runToken += 1
      // 恢复默认配置（含按当天重算的默认日期窗口），再清空结果
      set({
        phase: 'idle',
        backend: 'local',
        backendReady: null,
        config: makeDefaultConfig(),
      })
      resetResults()
    },
  }
})

/**
 * 阶段摘要的结构化描述：渲染层按当前语言字典插值，避免 store 依赖语言状态。
 */
function summaryFor(
  id: StageId,
  result: BacktestResult | null,
  debate: DebateBrief | null,
  audit: AuditBrief | null,
): { summaryKey?: SummaryKey; summaryVars?: Record<string, string | number> } {
  switch (id) {
    case 'parse':
      return { summaryKey: 'parse' }
    case 'backtest':
      return result
        ? { summaryKey: 'backtest', summaryVars: { n: result.metrics.n_trades, d: result.metrics.n_days } }
        : { summaryKey: 'backtestFallback' }
    case 'debate':
      return debate
        ? {
            summaryKey: 'debate',
            summaryVars: { decision: debate.decision, score: debate.credibility_score },
          }
        : { summaryKey: 'debateFallback' }
    case 'audit':
      return audit
        ? {
            summaryKey: 'audit',
            summaryVars: { risk: audit.risk_grade_label, n: audit.findings.length },
          }
        : { summaryKey: 'auditFallback' }
    case 'risk':
      return { summaryKey: audit ? 'risk' : 'riskFallback' }
    case 'report':
      return { summaryKey: 'report' }
    default:
      return {}
  }
}
