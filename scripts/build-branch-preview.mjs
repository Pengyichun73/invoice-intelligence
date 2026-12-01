// 仅为独立贯通环境构建，不读取或改写用户登录存储。
import { build } from '../frontend/node_modules/vite/dist/node/index.js'
import fs from 'node:fs/promises'
import path from 'node:path'
const folder = path.resolve(process.argv[2])
const manifest = JSON.parse(await fs.readFile(path.join(folder, 'manifest.json'), 'utf8'))
if (!manifest.project.startsWith('branch-acceptance-')) throw new Error('Isolated project required')
process.env.VITE_OIDC_AUTHORITY = `http://127.0.0.1:${manifest.ports.auth}/realms/${manifest.project}`
process.env.VITE_OIDC_CLIENT_ID = 'branch-console'
const root = path.resolve('frontend')
await build({ root, configFile: path.join(root, 'vite.config.js'), base: './',
  build: { outDir: path.join(folder, 'frontend'), emptyOutDir: false } })
