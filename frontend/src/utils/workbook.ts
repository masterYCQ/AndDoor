/** 在本机生成小型单页 Open XML 工作簿，文本一律使用 inlineStr，禁止公式和外部链接。 */
type Cell = string | number
const encoder = new TextEncoder()
const xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
const office = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
const sheet = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
const relationships = 'http://schemas.openxmlformats.org/package/2006/relationships'
const mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

// ZIP 使用标准 CRC-32 和不压缩模式，固定五个条目，无需第三方依赖或网络服务。
const crcTable = Uint32Array.from({length:256},(_,i)=>{
  let n=i
  for (let bit=0;bit<8;bit++) n=(n>>>1)^((n&1)?0xedb88320:0)
  return n>>>0
})
function crc32(bytes:Uint8Array) {
  let crc=0xffffffff
  for (const byte of bytes) crc=(crc>>>8)^crcTable[(crc^byte)&255]
  return (crc^0xffffffff)>>>0
}
function archive(files:Record<string,string>) {
  const body:BlobPart[]=[]
  const directory:BlobPart[]=[]
  let offset=0
  let directorySize=0
  const entries=Object.entries(files)
  for (const [name,text] of entries) {
    const path=encoder.encode(name)
    const content=encoder.encode(text)
    const header=new DataView(new ArrayBuffer(30))
    header.setUint32(0,0x04034b50,true)
    header.setUint16(4,20,true)
    header.setUint16(12,33,true) // DOS 最早有效日期 1980-01-01
    header.setUint32(14,crc32(content),true)
    header.setUint32(18,content.length,true)
    header.setUint32(22,content.length,true)
    header.setUint16(26,path.length,true)
    const entry=new DataView(new ArrayBuffer(46))
    entry.setUint32(0,0x02014b50,true)
    entry.setUint16(4,20,true)
    new Uint8Array(entry.buffer,6,26).set(new Uint8Array(header.buffer,4))
    entry.setUint32(42,offset,true)
    body.push(header.buffer,path,content)
    directory.push(entry.buffer,path)
    offset+=30+path.length+content.length
    directorySize+=46+path.length
  }
  const end=new DataView(new ArrayBuffer(22))
  end.setUint32(0,0x06054b50,true)
  end.setUint16(8,entries.length,true)
  end.setUint16(10,entries.length,true)
  end.setUint32(12,directorySize,true)
  end.setUint32(16,offset,true)
  return new Blob([...body,...directory,end.buffer],{type:mime})
}
function cell(value:Cell) {
  if (typeof value==='number' && Number.isFinite(value)) return `<c t="n"><v>${value}</v></c>`
  const text=String(value).replace(/_x[0-9a-f]{4}_/gi,match=>'_x005F_'+match.slice(1))
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ufffe\uffff]/g,'�')
    .replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('\r','&#13;')
  return `<c t="inlineStr"><is><t xml:space="preserve">${text}</t></is></c>`
}
/** 构建一份无宏、无外部引用的表格。调用方仅传入已筛选且允许导出的字段。 */
export function workbook(headers:string[], rows:Cell[][]) {
  const values=[headers,...rows].map((row,i)=>`<row r="${i+1}">${row.map(cell).join('')}</row>`).join('')
  return archive({
    '[Content_Types].xml':xml+`<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="${mime}.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>`,
    '_rels/.rels':xml+`<Relationships xmlns="${relationships}"><Relationship Id="rId1" Type="${office}/officeDocument" Target="xl/workbook.xml"/></Relationships>`,
    'xl/workbook.xml':xml+`<workbook xmlns="${sheet}" xmlns:r="${office}"><sheets><sheet name="数据" sheetId="1" r:id="rId1"/></sheets></workbook>`,
    'xl/_rels/workbook.xml.rels':xml+`<Relationships xmlns="${relationships}"><Relationship Id="rId1" Type="${office}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>`,
    'xl/worksheets/sheet1.xml':xml+`<worksheet xmlns="${sheet}"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="${headers.length}" width="24" customWidth="1"/></cols><sheetData>${values}</sheetData></worksheet>`,
  })
}

/** 下载完成后释放临时地址。 */
export function downloadWorkbook(name:string,headers:string[],rows:Cell[][]) {
  const url=URL.createObjectURL(workbook(headers,rows))
  const link=document.createElement('a')
  link.href=url
  link.download=`${name}.xlsx`
  link.click()
  window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}
