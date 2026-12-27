/**
 * 前端类型：与后端 Pydantic 模型（core/schemas.py）字段对齐。
 * 后端接口层返回的 JSON 直接对应这些类型，不在此重复定义业务口径。
 */

export interface BacktestMetrics {
  total_return: number
  annual_return: number | null
  max_drawdown: number
  sharpe: number | null
  win_rate: number | null
  /** 盈亏比（盈利总额 / 亏损总额），后端未提供时为 null */
  profit_factor: number | null
  n_trades: number
  n_days: number
}

export interface EquityPoint {
  date: string
  nav: number
  drawdown: number
}

export interface Trade {
  date: string
  side: 'buy' | 'sell'
  price: number
  shares: number
  amount: number
  /** 费前盈亏：滑点已含在成交价内，但未扣佣金/印花税/过户费 */
  pnl: number | null
  /** 净盈亏：已扣买卖双边 explicit 费用（归档结果可能没有该字段） */
  pnl_net: number | null
}

export interface BacktestResult {
  symbol: string
  market: string
  period_start: string
  period_end: string
  metrics: BacktestMetrics
  equity: EquityPoint[]
  trades: Trade[]
  /** 样例数据须可识别（GUIDELINES.md 1.6） */
  sample: boolean
}

export type RiskLevel = 'low' | 'medium' | 'high' | 'critical'
export type Decision = 'adopt' | 'revise' | 'reject' | 'blocked'

export interface AuditFinding {
  category: string
  title: string
  severity: RiskLevel
  recommendation: string
}

export interface AuditBrief {
  overall_risk_level: RiskLevel
  risk_grade_label: string
  findings: AuditFinding[]
  tradability: 'allowed' | 'restricted' | 'prohibited'
}

export interface DebateBrief {
  credibility_score: number
  decision: Decision
  consensus: string[]
  disagreements: string[]
  bull_points: string[]
  bear_points: string[]
  risk_findings: string[]
  rationale: string
}

/**
 * 辩论拓扑图节点状态：通过（kept）/ 驳回（rejected）/ 待核验（pending）。
 * 与后端 DebateGraphNode.verdict 一一对应（server/schemas.py）。
 */
export type DebateNodeVerdict = 'kept' | 'rejected' | 'pending'

/** 拓扑图单方节点：该轮摘要 + 经风控校验的留存状态。 */
export interface DebateGraphNode {
  summary: string
  verdict: DebateNodeVerdict
}

/** 拓扑图风控节点：本轮最高严重级 + 是否拦截。 */
export interface DebateGraphRisk {
  severity: RiskLevel
  blocked: boolean
}

/** 拓扑图裁决节点：最终结论摘要（仅末轮填充）。 */
export interface DebateGraphAdjudication {
  summary: string
}

/** 拓扑图单轮：bull -> bear -> risk -> adjudication 四类节点。 */
export interface DebateGraphRound {
  round: number
  bull: DebateGraphNode
  bear: DebateGraphNode
  risk: DebateGraphRisk
  adjudication: DebateGraphAdjudication
}

/** 拓扑图元信息：标的、总轮次、是否被门控拦截。 */
export interface DebateGraphMeta {
  symbol: string
  total_rounds: number
  blocked: boolean
}

/** GET /api/studio/debate-graph 响应体（Studio Debate Graph 面板数据源）。 */
export interface DebateGraphData {
  rounds: DebateGraphRound[]
  meta: DebateGraphMeta
}

export interface ReportBrief {
  markdown: string
  html_url: string | null
}

/** 阶段标识与状态由接口层 DTO 统一给出（server/schemas.py） */
import type { StageId, StageStatus } from '@/types/api'

export type { StageId, StageStatus } from '@/types/api'

/**
 * 前端视图阶段的展示文案：store 保存结构化摘要，标签与插值在渲染层完成，
 * 以便切换语言时不重建状态。
 */
export interface Stage {
  id: StageId
  label?: string
  status: StageStatus
  summary?: string
  summaryKey?: SummaryKey
  summaryVars?: Record<string, string | number>
}

export type SummaryKey =
  | 'parse'
  | 'backtest'
  | 'backtestFallback'
  | 'debate'
  | 'debateFallback'
  | 'audit'
  | 'auditFallback'
  | 'risk'
  | 'riskFallback'
  | 'report'

/** 风控综合结论（server 阶段 risk 的 final_report 子集） */
export interface FinalBrief {
  final_decision: Decision
  credibility_score: number
  overall_risk_level: RiskLevel
  risk_banner: string
  trade_advisory: string
  executive_summary: string
}

export interface RunConfig {
  strategy: string
  symbol: string
  market: string
  periodStart: string
  periodEnd: string
  initialCapital: number
  mock: boolean
}
