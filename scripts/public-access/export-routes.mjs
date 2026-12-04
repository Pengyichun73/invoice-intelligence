// 从实际前端API客户端导出白名单，不开放任意/api前缀。
import { readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse } from '../../frontend/node_modules/@babel/parser/lib/index.js'

const constants = new Map()
const routes = new Map()
function template(node) {
  if (node?.type === 'StringLiteral') return node.value
  if (node?.type === 'Identifier') return constants.get(node.name)
  if (node?.type !== 'TemplateLiteral') return undefined
  return node.quasis.map((part, index) => part.value.cooked + (index < node.expressions.length
    ? template(node.expressions[index]) ?? '{id}' : '')).join('')
}
function walk(node, visit) {
  if (!node || typeof node !== 'object') return
  if (node.type) visit(node)
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(item => walk(item, visit))
    else if (value && typeof value === 'object') walk(value, visit)
  }
}
for (const name of ['invoice.js', 'governance.js']) {
  const source = readFileSync(new URL(`../../frontend/src/api/${name}`, import.meta.url), 'utf8')
  const tree = parse(source, { sourceType: 'module' })
  walk(tree, node => {
    if (node.type === 'VariableDeclarator' && node.id.type === 'Identifier') {
      const value = template(node.init)
      if (value?.startsWith('/api/v1/')) constants.set(node.id.name, value)
    }
    if (node.type !== 'CallExpression' || !['get', 'getBlob', 'write'].includes(node.callee.name)) return
    const path = template(node.arguments[0])?.split('?')[0]
    if (!path?.startsWith('/api/v1/')) return
    let method = node.callee.name === 'write' ? 'POST' : 'GET'
    const option = node.arguments[1]?.properties?.find(property => property.key?.name === 'method')
    if (option) {
      method = template(option.value)
      if (!method) throw new Error('Dynamic HTTP method requires explicit review')
    }
    routes.set(`${method} ${path}`, [method, path])
  })
}
// 原生下载及运维只读就绪接口，仍由API执行原租户、权限、短时授权验证。
for (const path of ['/api/v1/ready', '/api/v1/documents/{id}/download-url', '/api/v1/documents/{id}/content']) {
  routes.set(`GET ${path}`, ['GET', path])
}
const output = [...routes.values()].sort((a, b) => a.join(' ').localeCompare(b.join(' ')))
writeFileSync(fileURLToPath(new URL('./api-routes.mjs', import.meta.url)),
  `// 由export-routes.mjs从前端客户端生成；修改后必须复核，禁止替换为任意前缀。\nexport const API_ROUTES = ${JSON.stringify(output, null, 2)}\n`, 'utf8')
console.log(JSON.stringify({ routes: output.length }))
