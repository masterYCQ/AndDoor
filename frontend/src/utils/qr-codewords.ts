/** ISO/IEC 18004 Model 2，按版本 1～40 排列的 L 级纠错参数。 */
const parityLengths = [0,7,10,15,20,26,18,20,24,30,18,20,24,26,30,22,24,28,30,28,28,28,28,30,30,26,28,30,30,30,30,30,30,30,30,30,30,30,30,30,30]
const blockCounts = [0,1,1,1,1,1,2,2,2,2,4,4,4,4,4,6,6,6,6,7,8,8,9,9,10,12,12,12,13,14,15,16,17,18,19,19,20,21,22,24,25]

function capacity(version: number) {
  const centers = Math.floor(version / 7) + 2
  let modules = (16 * version + 128) * version + 64
  if (version >= 2) modules -= (25 * centers - 10) * centers - 55
  if (version >= 7) modules -= 36
  return Math.floor(modules / 8) - blockCounts[version] * parityLengths[version]
}

// QR 纠错码使用 GF(256) 的本原多项式 x⁸+x⁴+x³+x²+1。
function multiply(a: number, b: number) {
  let result = 0
  while (b) {
    if (b & 1) result ^= a
    a = (a << 1) ^ (a & 128 ? 0x11d : 0)
    b >>>= 1
  }
  return result
}

function generator(degree: number) {
  let coefficients = [1]
  let root = 1
  for (let i = 0; i < degree; i++) {
    const next = [...coefficients, 0]
    coefficients.forEach((value, j) => { next[j + 1] ^= multiply(value, root) })
    coefficients = next
    root = multiply(root, 2)
  }
  return coefficients.slice(1)
}

function correction(data: number[], divisor: number[]) {
  const remainder = new Uint8Array(divisor.length)
  for (const byte of data) {
    const factor = byte ^ remainder[0]
    for (let i = 0; i < divisor.length; i++) {
      remainder[i] = (remainder[i + 1] ?? 0) ^ multiply(factor, divisor[i])
    }
  }
  return remainder
}

function interleave(data: number[], version: number) {
  const count = blockCounts[version]
  const short = Math.floor(data.length / count)
  const divisor = generator(parityLengths[version])
  const blocks: number[][] = []
  let cursor = 0
  // 较长的数据块排在最后，纠错块均为等长。
  for (let i = 0; i < count; i++) {
    const length = short + Number(i >= count - data.length % count)
    blocks.push(data.slice(cursor, cursor + length))
    cursor += length
  }
  const result: number[] = []
  for (let i = 0; i <= short; i++) {
    for (const block of blocks) if (i < block.length) result.push(block[i])
  }
  const parity = blocks.map(block => correction(block, divisor))
  for (let i = 0; i < divisor.length; i++) for (const block of parity) result.push(block[i])
  return result
}

/** 按原始 UTF-8 字节编码完整网址。超出单码容量时禁止截断或外部缩址。 */
export function qrCodewords(url: string) {
  const bytes = new TextEncoder().encode(url)
  const utf8 = bytes.some(byte => byte >= 128)
  const length = (version: number) => (utf8 ? 12 : 0) + 4 + (version < 10 ? 8 : 16) + bytes.length * 8
  let version = 1
  while (version <= 40 && length(version) > capacity(version) * 8) version++
  if (version > 40) throw Error('网址超出单个二维码容量，请使用复制网址。')
  const data: number[] = []
  let position = 0
  function append(value: number, bits: number) {
    for (let i = bits - 1; i >= 0; i--) {
      if (!(position % 8)) data.push(0)
      data[data.length - 1] |= ((value >>> i) & 1) << (7 - position % 8)
      position++
    }
  }
  if (utf8) append(0x71a, 12) // ECI 26 指定 UTF-8。
  append(4, 4)
  append(bytes.length, version < 10 ? 8 : 16)
  for (const byte of bytes) append(byte, 8)
  const total = capacity(version)
  append(0, Math.min(4, total * 8 - position))
  for (let i = 0; data.length < total; i++) data.push(i % 2 ? 0x11 : 0xec)
  return { version, words: interleave(data, version) }
}
