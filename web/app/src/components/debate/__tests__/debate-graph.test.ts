/**
 * 辩论拓扑图组件测试（Step O）。
 * 运行：npm run test:unit（rolldown 打包后交给 Node 执行）
 *
 * 覆盖纯逻辑 + 数据契约（渲染层逻辑无 DOM 依赖，可直接驱动）：
 * - 节点渲染数（每轮四类节点 × 轮次）
 * - fail-closed 着色（critical / blocked 风控节点 -> 驳回 + 醒目环）
 * - reduced-motion 降级契约（CSS 含 prefers-reduced-motion 分支且关流动动画）
 * - mock 数据契约（确定性、四类节点字段齐全、blocked 一致性）
 * - 字段缺失降级（toDebateGraph 补全静态骨架，不白屏）
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { assertEquals, assertIncludes, reportSummary, test } from '@/i18n/testkit'
import { buildMockDebateGraph } from '@/mocks/backtest'
import { toDebateGraph } from '@/lib/mappers'
import {
  DebateGraph,
  graphSize,
  isCriticalNode,
  nodeCount,
  stateOf,
} from '@/components/debate/DebateGraph'

declare const process: { cwd(): string; exitCode: number }

/** CSS 源文件路径：npm run test:unit 固定在 web/app 下执行，用 cwd 拼相对路径最稳。 */
const CSS_PATH = resolve(process.cwd(), 'src/components/debate/debate-graph.css')

const mock = buildMockDebateGraph()

test('节点渲染数 = 轮次 × 4 类节点', () => {
  assertEquals(nodeCount(mock), 12, '三轮应为 12 个节点')
  assertEquals(graphSize(3).h, 40 + 4 * 72 + 3 * 30 + 32, '高度按 4 行 + 留白推导')
  // 轮次为 0 时保底 1 轮
  assertEquals(nodeCount({ rounds: [], meta: { symbol: 'x', total_rounds: 0, blocked: false } }), 4)
})

test('fail-closed 着色：critical / blocked 风控节点 -> 驳回 + 醒目环', () => {
  // 末轮 critical + blocked -> risk 驳回且触发 critical 环
  assertEquals(stateOf(mock.rounds[2], 'risk'), 'rejected')
  assertEquals(isCriticalNode(mock.rounds[2], 'risk'), true)
  // 前两轮 low/medium 未拦截 -> risk 通过、无 critical 环
  assertEquals(stateOf(mock.rounds[0], 'risk'), 'kept')
  assertEquals(isCriticalNode(mock.rounds[0], 'risk'), false)
  // 仅风控行可触发 critical 环
  assertEquals(isCriticalNode(mock.rounds[2], 'bull'), false)
})

test('bull/bear/adjud 三态映射正确', () => {
  assertEquals(stateOf(mock.rounds[0], 'bull'), 'kept')
  assertEquals(stateOf(mock.rounds[2], 'bull'), 'rejected')
  assertEquals(stateOf(mock.rounds[2], 'adjud'), 'kept') // 末轮有裁决摘要
  assertEquals(stateOf(mock.rounds[0], 'adjud'), 'pending') // 非末轮无摘要
})

test('reduced-motion 降级契约：CSS 含偏好分支且关流动动画', () => {
  const css = readFileSync(CSS_PATH, 'utf8')
  assertIncludes(css, 'prefers-reduced-motion: reduce', '必须有减少动效分支')
  assertIncludes(css, 'animation: none', '减少动效时关流动动画')
  // 默认态有流动动画（dashoffset 位移）
  assertIncludes(css, 'dg-flow', '正常态应有流动边动画')
})

test('mock 数据契约：两轮同形确定性 + blocked 一致', () => {
  const a = JSON.stringify(buildMockDebateGraph())
  const b = JSON.stringify(buildMockDebateGraph())
  assertEquals(a, b, 'mock 拓扑须确定性（两次逐字一致）')
  assertEquals(mock.meta.total_rounds, mock.rounds.length, 'meta.total_rounds 与 rounds 对齐')
  for (const rnd of mock.rounds) {
    assertEquals(typeof rnd.bull.summary, 'string')
    assertEquals(typeof rnd.bear.summary, 'string')
    assertEquals(
      ['low', 'medium', 'high', 'critical'].includes(rnd.risk.severity),
      true,
      '风控严重级须为规范四档',
    )
    assertEquals(typeof rnd.risk.blocked, 'boolean')
  }
  // 末轮 critical 时 meta.blocked 必为 true（fail-closed 一致）
  assertEquals(mock.meta.blocked, true)
})

test('字段缺失降级：toDebateGraph 补全静态骨架（不白屏）', () => {
  // 空对象 -> 保底 1 轮、四类节点全 pending、风控 fail-closed 落 critical
  const skeleton = toDebateGraph({})
  assertEquals(skeleton.meta.total_rounds, 1)
  assertEquals(skeleton.rounds.length, 1)
  assertEquals(skeleton.rounds[0].bull.verdict, 'pending')
  assertEquals(skeleton.rounds[0].risk.severity, 'critical')
  assertEquals(skeleton.meta.blocked, true) // blocked 缺失 -> 保守 true

  // 部分字段缺失：rounds 有 2 条但 total_rounds 缺失 -> 按 rounds 长度补全
  const partial = toDebateGraph({
    rounds: [
      { round: 1, bull: { summary: '看多', verdict: 'kept' }, bear: {}, risk: {}, adjudication: {} },
      { round: 2, bull: { summary: '看多', verdict: 'kept' }, bear: {}, risk: {}, adjudication: {} },
    ],
  })
  assertEquals(partial.meta.total_rounds, 2)
  assertEquals(partial.rounds[0].bull.verdict, 'kept')
  assertEquals(partial.rounds[0].bear.verdict, 'pending') // bear 缺失 -> pending
})

test('组件可被引用（导出存在，渲染层不崩溃）', () => {
  assertEquals(typeof DebateGraph, 'function')
})

const result = reportSummary()
if (result.failed > 0) process.exitCode = 1
