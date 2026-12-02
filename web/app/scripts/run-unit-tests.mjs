// 零依赖前端单测运行器：rolldown（vite 自带）把 TS 测试入口打成单文件后交给 Node。
// 不引入 vitest / playwright，避免为一条用例扩依赖树。
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

import { rolldown } from 'rolldown'

const root = resolve(import.meta.dirname, '..')

// 所有测试入口在此登记；打包成单一 bundle 以共享 testkit 的计数与汇总状态。
const entries = [
  'src/i18n/__tests__/i18n.test.ts',
  'src/lib/__tests__/api.test.ts',
  'src/store/__tests__/studio.test.ts',
  'src/components/debate/__tests__/debate-graph.test.ts',
]
const outFile = resolve(root, '.test-dist/all-tests.mjs')

const VIRTUAL_ID = 'quant-asst-all-tests'
const virtualSource = entries
  .map((rel) => `import ${JSON.stringify(resolve(root, rel))}`)
  .join('\n')

// CSS 中和：rolldown 已移除 CSS 打包（生产构建仍由 Vite 处理）。
// 测试里把任何 .css 导入解析到空模块，避免打包器报错、又不影响组件逻辑。
const CSS_VIRTUAL_ID = 'quant-asst-empty-css'

const bundle = await rolldown({
  input: VIRTUAL_ID,
  plugins: [
    {
      name: 'virtual-test-entry',
      resolveId(id) {
        return id === VIRTUAL_ID ? id : null
      },
      load(id) {
        return id === VIRTUAL_ID ? virtualSource : null
      },
    },
    {
      name: 'null-css',
      resolveId(id) {
        return /\.css$/.test(id) ? CSS_VIRTUAL_ID : null
      },
      load(id) {
        return id === CSS_VIRTUAL_ID ? 'export default {}' : null
      },
    },
  ],
  resolve: {
    alias: { '@': resolve(root, 'src') + '/' },
  },
})

await bundle.write({
  file: outFile,
  format: 'esm',
})

await import(pathToFileURL(outFile).href)
