export const fields = {name:'名称', description:'描述', url:'网址'}
export interface Condition { field:keyof typeof fields; mode:'keyword'|'regex'; text:string }
export interface Rule { name:string; enabled:boolean; match:'all'|'any'; category_id:string; conditions:Condition[] }
export const RULE_LIMIT = 30
export const CONDITION_LIMIT = 5
const record = (value:unknown): value is Record<string,unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const text = (value:unknown, limit:number): value is string => typeof value === 'string' && !!value.trim() && Array.from(value).length <= limit

function validCondition(value:unknown): value is Condition {
  if (!record(value) || Object.keys(value).length !== 3 || !text(value.text,80) ||
    typeof value.field !== 'string' || !Object.hasOwn(fields,value.field)) return false
  if (value.mode === 'keyword') return true
  if (value.mode !== 'regex' || /[()*+?{}|]|\\(?![dDsSwW.\[\]\\^$-])/.test(value.text)) return false
  try { return !new RegExp(value.text.trim(),'iu').test('') }
  catch { return false }
}

/** 同时用于设置响应、导入和匹配测试，只允许有界的固定长度正则。 */
export function validRules(value:unknown): value is Rule[] {
  return Array.isArray(value) && value.length <= RULE_LIMIT && value.every((rule:unknown) =>
    record(rule) && Object.keys(rule).length === 5 && text(rule.name,60) && typeof rule.enabled === 'boolean' &&
    (rule.match === 'all' || rule.match === 'any') && typeof rule.category_id === 'string' &&
    /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(rule.category_id) &&
    Array.isArray(rule.conditions) && rule.conditions.length > 0 && rule.conditions.length <= CONDITION_LIMIT &&
    rule.conditions.every(validCondition))
}

/** 编译一次后用于整批离线清单，数组顺序决定优先级。 */
export function classifier(rules:Rule[], groups: {id:string}[]) {
  if (!validRules(rules)) throw Error('请核对规则名称、目标分类、条件和正则语法')
  const ids = new Set(groups.map(group=>group.id))
  const enabled = rules.filter(rule=>rule.enabled && ids.has(rule.category_id)).map(rule=>{
    const checks = rule.conditions.map(condition=>{
      const value = condition.text.trim()
      const pattern = condition.mode === 'regex' ? new RegExp(value,'iu') : undefined
      const keyword = value.toLowerCase()
      return (entry:Record<keyof typeof fields,string>) => {
        const field = entry[condition.field]
        return pattern ? pattern.test(field) : field.toLowerCase().includes(keyword)
      }
    })
    return {rule,checks}
  })
  return (entry:Record<keyof typeof fields,string>) => enabled.find(({rule,checks})=>
    rule.match === 'all' ? checks.every(check=>check(entry)) : checks.some(check=>check(entry)))?.rule
}
