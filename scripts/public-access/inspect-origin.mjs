// 只输出当前源站源码与私有配置的摘要，不监听端口、不输出秘密。
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
const config = JSON.parse(readFileSync(process.argv[2], 'utf8'))
const secret = readFileSync(config.originKeyFile, 'utf8').trim()
const sources = ['origin.mjs', 'routes.mjs', 'api-routes.mjs'].map(name => readFileSync(new URL(name, import.meta.url), 'utf8')).join('\n')
console.log(createHash('sha256').update(JSON.stringify({ publicOrigin: config.publicOrigin, originPort: config.originPort, secret, sources })).digest('hex'))
