import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const css = readFileSync(new URL('../src/console.css', import.meta.url), 'utf8')
const extractionCss = readFileSync(new URL('../src/extraction-pilot.css', import.meta.url), 'utf8')
const loginCss = readFileSync(new URL('../src/login.css', import.meta.url), 'utf8')
function luminance(hex) {
  let text = hex.slice(1)
  if (text.length === 3) text = [...text].map(char => char + char).join('')
  return [0, 2, 4].map(index => parseInt(text.slice(index, index + 2), 16) / 255)
    .map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
    .reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0)
}
for (const theme of ['light', 'dark']) {
  test(`${theme} 登录介绍的文本、登录按钮及错误提示保持可读对比度`, () => {
    const block = css.match(new RegExp(`:root\\[data-theme='${theme}'\\]\\s*\\{([^}]+)`))[1]
    const colors = Object.fromEntries([...block.matchAll(/--([\w-]+):\s*(#[\da-f]+)/gi)].map(match => [match[1], match[2]]))
    for (const [foreground, background] of [['text', 'bg'], ['muted', 'bg'], ['muted', 'surface'], ['accent', 'bg'], ['accent-ink', 'accent'], ['red', 'danger-bg']]) {
      const [low, high] = [luminance(colors[foreground]), luminance(colors[background])].sort((a, b) => a - b)
      assert.ok((high + .05) / (low + .05) >= 4.5, `${foreground}/${background} contrast`)
    }
  })
  test(`${theme} 提取试点的文本、主按钮和输入边界保持可读对比度`, () => {
    const block = css.match(new RegExp(`:root\\[data-theme='${theme}'\\]\\s*\\{([^}]+)`))[1]
    const colors = Object.fromEntries([...block.matchAll(/--([\w-]+):\s*(#[\da-f]+)/gi)].map(match => [match[1], match[2]]))
    for (const [foreground, background, required] of [
      ['text', 'surface', 4.5], ['muted', 'bg', 4.5], ['muted', 'surface-soft', 4.5],
      ['cyan', 'surface', 4.5], ['accent-ink', 'accent', 4.5], ['line-strong', 'input-bg', 3],
    ]) {
      const [low, high] = [luminance(colors[foreground]), luminance(colors[background])].sort((a, b) => a - b)
      assert.ok((high + .05) / (low + .05) >= required, `${foreground}/${background} contrast`)
    }
  })
  test(`${theme} 主要语义文字与状态色组合达到4.5:1`, () => {
    const block = css.match(new RegExp(`:root\\[data-theme='${theme}'\\]\\s*\\{([^}]+)`))[1]
    const colors = Object.fromEntries([...block.matchAll(/--([\w-]+):\s*(#[\da-f]+)/gi)].map(match => [match[1], match[2]]))
    for (const [foreground, background] of [['text','surface'], ['muted','surface'], ['muted','surface-soft'], ['cyan','info-bg'], ['amber','warning-bg'], ['red','danger-bg'], ['green','success-bg'], ['accent-ink','accent']]) {
      const [low, high] = [luminance(colors[foreground]), luminance(colors[background])].sort((a,b) => a-b)
      assert.ok((high + .05) / (low + .05) >= 4.5, `${foreground}/${background} contrast`)
    }
    for (const background of ['surface', 'input-bg']) {
      const [low, high] = [luminance(colors['line-strong']), luminance(colors[background])].sort((a,b) => a-b)
      assert.ok((high + .05) / (low + .05) >= 3, `control border/${background} contrast`)
    }
  })
}
