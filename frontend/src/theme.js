export const THEME_STORAGE_KEY = 'invoice-console-theme'

export function initialTheme(storage, prefersDark = false) {
  try {
    const saved = storage?.getItem(THEME_STORAGE_KEY)
    if (saved === 'light' || saved === 'dark') return saved
  } catch { /* 禁用存储时仍可使用主题。 */ }
  return prefersDark ? 'dark' : 'light'
}

export function applyTheme(theme, root, storage) {
  const value = theme === 'dark' ? 'dark' : 'light'
  root.dataset.theme = value
  root.style.colorScheme = value
  if (root.ownerDocument) root.ownerDocument.querySelector('meta[name="theme-color"]')?.setAttribute('content', value === 'dark' ? '#19191e' : '#eeedf0')
  try { storage?.setItem(THEME_STORAGE_KEY, value) } catch { /* 仅当前会话生效。 */ }
  return value
}
