// 隔离构建只供 Mock 浏览器验收使用，不修改真实登录配置。
import { build } from '../frontend/node_modules/vite/dist/node/index.js'
import path from 'node:path'

if (!process.env.FRONTEND_TEST_DIST) throw new Error('FRONTEND_TEST_DIST is required')
process.env.VITE_OIDC_AUTHORITY = ''
const root = path.resolve('frontend')
await build({ root, configFile: path.join(root, 'vite.config.js'), base: './',
  build: { outDir: path.resolve(process.env.FRONTEND_TEST_DIST), emptyOutDir: false } })
