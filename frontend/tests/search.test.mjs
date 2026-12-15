import test from 'node:test'
import assert from 'node:assert/strict'
import { matches } from '../src/utils/search.ts'
const item = {name:'项目看板', url:'https://192.0.2.10:8443/8080', owner:'林', contact:'team@example.com', description:'Git'}
const find = query => matches(item, '研发', true, query)
test('跨字段组合搜索', () => {
  assert.ok(find('git owner:林 cat:研发 fav:true name:看板'))
  assert.ok(find('https://192.0.2.10:8443 team@'))
  assert.ok(!find('git cat:办公'))
})
test('端口只匹配实际端口', () => {
  assert.ok(find('ip:192.0.2.10 port:8443'))
  assert.ok(!find('port:8080'))
  assert.ok(!find('port:844'))
})
