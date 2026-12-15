type Searchable = {url:string; name:string; description:string; owner:string; contact:string}

/** 仅解析已知字段，让协议和 IP:端口按原文匹配。 */
export function matches(site: Searchable, category: string, favorite: boolean, query: string): boolean {
  if (!query.trim()) return true
  const url = new URL(site.url)
  const fields = [site.url,site.name,site.description,site.owner,site.contact,category]
  return query.trim().toLowerCase().split(/\s+/).every(token => {
    const value = token.slice(token.indexOf(':') + 1)
    if (!value) return false
    switch (token.split(':', 1)[0] + (token.includes(':') ? ':' : '')) {
      case 'port:': return value === (url.port || (url.protocol === 'https:' ? '443' : '80'))
      case 'ip:': return url.hostname.includes(value) && /^[\d.]+$|^\[/.test(url.hostname)
      case 'fav:': return String(favorite) === value
      case 'cat:': return category.toLowerCase().includes(value)
      case 'owner:': return site.owner.toLowerCase().includes(value)
      case 'name:': return site.name.toLowerCase().includes(value)
      default: return fields.some(field => field.toLowerCase().includes(token))
    }
  })
}
