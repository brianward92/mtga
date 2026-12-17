export const el = <T extends HTMLElement = HTMLElement>(selector: string) => document.querySelector<T>(selector)!
export function tag<K extends keyof HTMLElementTagNameMap>(type: K, text = '', css = '') {
  const node = document.createElement(type)
  node.textContent = text
  node.className = css
  return node
}
