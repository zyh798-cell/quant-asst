import { useMemo, useState } from 'react'

import { riskLabel, type Dict } from '@/i18n/dict'
import type { DebateGraphData, DebateGraphRound } from '@/types'
import './debate-graph.css'

/**
 * 辩论拓扑图：bull -> bear -> risk_officer -> adjudicator 的多 Agent 流程
 * （含逐轮子节点）渲染为发光节点 + 流动边。手写 SVG，零运行时图表依赖。
 *
 * 布局：固定分层，轮次从左到右；每轮四类节点纵向堆叠。坐标全部手写计算，
 * viewBox 随轮次自适应。节点着色映射风控门控三语义（通过/驳回/待定），
 * fail-closed 的 critical 节点以醒目发光环区分。
 *
 * 动效：流动边用 stroke-dashoffset 动画；``prefers-reduced-motion: reduce``
 * 时关流动动画只留静态图（CSS 分支，见 debate-graph.css）。
 *
 * 数据降级：字段缺失时 toDebateGraph 已补全静态骨架（节点全 pending/critical），
 * 本组件照常渲染不白屏。
 */

interface DebateGraphProps {
  data: DebateGraphData
  /** 当前语言字典（渲染层负责标签与状态文案，组件本身语言无关） */
  t: Dict
  /** 是否处于字段缺失降级态（骨架图），用于顶部提示 */
  degraded?: boolean
}

/** 节点纵向行序：多头 / 空头 / 风控 / 裁决 */
const ROWS = ['bull', 'bear', 'risk', 'adjud'] as const
type RowKey = (typeof ROWS)[number]

/** 布局常量（手写坐标；viewBox 随轮次推导） */
const L = {
  marginX: 48,
  topPad: 40,
  bottomPad: 32,
  nodeW: 192,
  nodeH: 72,
  colGap: 96, // 轮次间水平留白（承载跨轮流动边）
  rowGap: 30, // 同列节点纵向留白（承载轮内流动边）
}

/** 行 -> y 坐标（行序 0..3） */
const rowY = (row: number): number => L.topPad + row * (L.nodeH + L.rowGap)
/** 轮 -> x 坐标（轮序 0..n-1） */
const colX = (round: number): number => L.marginX + round * (L.nodeW + L.colGap)
/** 单节点左上角 */
const nodeRect = (round: number, row: number) => ({
  x: colX(round),
  y: rowY(row),
  w: L.nodeW,
  h: L.nodeH,
})
export function graphSize(nRounds: number): { w: number; h: number } {
  return {
    w: L.marginX * 2 + nRounds * L.nodeW + Math.max(0, nRounds - 1) * L.colGap,
    h: L.topPad + 4 * L.nodeH + 3 * L.rowGap + L.bottomPad,
  }
}

function truncate(text: string, max: number): string {
  const s = ` ${text}`.trim()
  return s.length > max ? `${s.slice(0, max - 1)}…` : s
}

/** 节点三态（通过/驳回/待定）：风控取拦截或 critical -> 驳回；裁决末轮有摘要 -> 通过 */
export function stateOf(round: DebateGraphRound, row: RowKey): string {
  switch (row) {
    case 'bull':
      return round.bull.verdict
    case 'bear':
      return round.bear.verdict
    case 'risk':
      return round.risk.blocked || round.risk.severity === 'critical' ? 'rejected' : 'kept'
    case 'adjud':
      return round.adjudication.summary ? 'kept' : 'pending'
  }
}

/** fail-closed：风控节点处于拦截或致命级 -> 醒目发光环（critical 区分） */
export function isCriticalNode(round: DebateGraphRound, row: RowKey): boolean {
  return row === 'risk' && (round.risk.blocked || round.risk.severity === 'critical')
}

/** 节点总数（每轮四类节点），供渲染数断言 */
export function nodeCount(data: DebateGraphData): number {
  return Math.max(1, data.meta.total_rounds, data.rounds.length) * 4
}

/** 角色名（i18n） */
function roleLabel(t: Dict, row: RowKey): string {
  switch (row) {
    case 'bull':
      return t.dgRoleBull
    case 'bear':
      return t.dgRoleBear
    case 'risk':
      return t.dgRoleRisk
    case 'adjud':
      return t.dgRoleAdjudicator
  }
}

/** 单轮该方摘要（展示 + hover 全文共用） */
function rowSummary(round: DebateGraphRound, row: RowKey, t: Dict): string {
  switch (row) {
    case 'bull':
      return round.bull.summary
    case 'bear':
      return round.bear.summary
    case 'risk':
      return `${t.dgSeverity}: ${riskLabel(t, round.risk.severity)}${
        round.risk.blocked ? ` (${t.dgBlocked})` : ''
      }`
    case 'adjud':
      return round.adjudication.summary || t.dgStatePending
  }
}

interface Edge {
  x1: number
  y1: number
  x2: number
  y2: number
  key: string
}

/** 轮内边：bull/bear -> risk，risk -> adjudicator（中点接出） */
function intraEdges(r: number): Edge[] {
  const bull = nodeRect(r, 0)
  const bear = nodeRect(r, 1)
  const risk = nodeRect(r, 2)
  const adj = nodeRect(r, 3)
  const out = (x: number, y: number, rx: number, ry: number) => ({ x1: x, y1: y, x2: rx, y2: ry })
  return [
    { key: `r${r}-bull-risk`, ...out(bull.x + bull.w, bull.y + bull.h / 2, risk.x, risk.y + risk.h / 2) },
    { key: `r${r}-bear-risk`, ...out(bear.x + bear.w, bear.y + bear.h / 2, risk.x, risk.y + risk.h / 2) },
    { key: `r${r}-risk-adj`, ...out(risk.x + risk.w, risk.y + risk.h / 2, adj.x, adj.y + adj.h / 2) },
  ]
}

/** 跨轮边：本轮 adjudicator -> 下轮 bull */
function crossEdge(r: number): Edge {
  const adj = nodeRect(r, 3)
  const nextBull = nodeRect(r + 1, 0)
  return {
    key: `r${r}-adj-next`,
    x1: adj.x + adj.w,
    y1: adj.y + adj.h / 2,
    x2: nextBull.x,
    y2: nextBull.y + nextBull.h / 2,
  }
}

export function DebateGraph({ data, t, degraded = false }: DebateGraphProps) {
  const [hovered, setHovered] = useState<string | null>(null)
  const n = Math.max(1, data.meta.total_rounds, data.rounds.length)
  const { w, h } = graphSize(n)

  // 边集合（轮内 + 跨轮）随轮次推导一次
  const edges = useMemo<Edge[]>(() => {
    const out: Edge[] = []
    for (let r = 0; r < n; r += 1) {
      out.push(...intraEdges(r))
      if (r < n - 1) out.push(crossEdge(r))
    }
    return out
  }, [n])

  const symbol = data.meta.symbol

  return (
    <div className="dg-wrap">
      {degraded && (
        <p className="dg-fallback" role="note">
          {t.dgFallback}
        </p>
      )}
      <div className="dg-scroll">
        <svg
          className="dg-svg"
          viewBox={`0 0 ${w} ${h}`}
          role="img"
          aria-label={`${t.dgTitle}: ${symbol || '—'}, ${n} ${t.dgRoundLabel}, ${
            data.meta.blocked ? t.dgBlocked : t.dgUnblocked
          }`}
        >
          <defs>
            {/* 发光环：仅 critical / blocked 节点启用，语义化而非装饰 */}
            <filter id="dg-glow" x="-40%" y="-40%" width="180%" height="180%">
              <feGaussianBlur stdDeviation="6" result="blur" />
              <feMerge>
                <feMergeNode in="blur" />
                <feMergeNode in="SourceGraphic" />
              </feMerge>
            </filter>
            <marker
              id="dg-arrow"
              viewBox="0 0 10 10"
              refX="9"
              refY="5"
              markerWidth="7"
              markerHeight="7"
              orient="auto-start-reverse"
            >
              <path d="M0,0 L10,5 L0,10 z" className="dg-arrowhead" />
            </marker>
          </defs>

          {/* 轮次表头 */}
          {Array.from({ length: n }, (_, r) => (
            <text
              key={`h-${r}`}
              x={colX(r) + L.nodeW / 2}
              y={L.topPad - 14}
              textAnchor="middle"
              className="dg-roundlabel"
            >
              {t.dgRound.replace('{n}', String(r + 1))}
            </text>
          ))}

          {/* 流动边 */}
          <g className="dg-edges">
            {edges.map((e) => (
              <g key={e.key}>
                {/* 底层基线（静态，带箭头） */}
                <line
                  x1={e.x1}
                  y1={e.y1}
                  x2={e.x2}
                  y2={e.y2}
                  markerEnd="url(#dg-arrow)"
                  className="dg-edge-base"
                />
                {/* 流动虚线（动画层，dashoffset 位移） */}
                <line x1={e.x1} y1={e.y1} x2={e.x2} y2={e.y2} className="dg-edge-flow" />
              </g>
            ))}
          </g>

          {/* 节点 */}
          {data.rounds.map((round, r) =>
            ROWS.map((row, rowIdx) => {
              const state = stateOf(round, row)
              const isCritical = isCriticalNode(round, row)
              const rect = nodeRect(r, rowIdx)
              const fullText = rowSummary(round, row, t)
              const nodeId = `n-${r}-${row}`
              const isHovered = hovered === nodeId
              return (
                <g
                  key={nodeId}
                  className={`dg-node dg-node--${state}${isCritical ? ' dg-node--critical' : ''}`}
                  data-state={state}
                  onMouseEnter={() => setHovered(nodeId)}
                  onMouseLeave={() => setHovered(null)}
                  onFocus={() => setHovered(nodeId)}
                  onBlur={() => setHovered(null)}
                  tabIndex={0}
                  role="group"
                  aria-label={`${roleLabel(t, row)} ${
                    state === 'kept' ? t.dgStateKept : state === 'rejected' ? t.dgStateRejected : t.dgStatePending
                  }: ${fullText}`}
                >
                  <rect x={rect.x} y={rect.y} width={rect.w} height={rect.h} rx={10} />
                  {/* 角色标签 + 状态小标 */}
                  <text x={rect.x + 12} y={rect.y + 22} className="dg-node__role">
                    {roleLabel(t, row)}
                  </text>
                  <text
                    x={rect.x + rect.w - 12}
                    y={rect.y + 22}
                    textAnchor="end"
                    className="dg-node__state"
                  >
                    {state === 'kept'
                      ? t.dgStateKept
                      : state === 'rejected'
                        ? t.dgStateRejected
                        : t.dgStatePending}
                  </text>
                  {/* 摘要（截断；hover / focus 展开全文） */}
                  <text x={rect.x + 12} y={rect.y + 42} className="dg-node__sum">
                    {truncate(fullText, 24)}
                  </text>
                  {/* 次级说明：风控节点显拦截标记，其余显中性占位 */}
                  <text x={rect.x + 12} y={rect.y + 58} className="dg-node__sub">
                    {row === 'risk' && round.risk.blocked ? t.dgBlocked : t.dgStateNeutral}
                  </text>
                  {isHovered && fullText && (
                    <foreignObject
                      x={rect.x}
                      y={rect.y + rect.h + 6}
                      width={Math.max(rect.w, 280)}
                      height={80}
                    >
                      <div className="dg-tooltip">{truncate(fullText, 160)}</div>
                    </foreignObject>
                  )}
                </g>
              )
            }),
          )}
        </svg>
      </div>

      {/* 图例（颜色与形状双通道，不靠色盲单一编码） */}
      <div className="dg-legend" aria-hidden>
        <span className="dg-legend__item" data-legend="kept">
          <i /> {t.dgStateKept}
        </span>
        <span className="dg-legend__item" data-legend="rejected">
          <i /> {t.dgStateRejected}
        </span>
        <span className="dg-legend__item" data-legend="pending">
          <i /> {t.dgStatePending}
        </span>
        <span className="dg-legend__item dg-legend__critical">
          <i /> {t.dgCritical}
        </span>
      </div>

      {/* 门控拦截徽标（fail-closed） */}
      {data.meta.blocked && (
        <p className="dg-blocked" role="status">
          {t.dgBlockedBadge}
        </p>
      )}
    </div>
  )
}
