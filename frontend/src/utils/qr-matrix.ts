import { qrCodewords } from './qr-codewords.ts'

type Matrix = Int8Array[]
const masks: ((x: number, y: number) => boolean)[] = [
  (x,y) => (x+y)%2 === 0,
  (_,y) => y%2 === 0,
  x => x%3 === 0,
  (x,y) => (x+y)%3 === 0,
  (x,y) => (Math.floor(y/2)+Math.floor(x/3))%2 === 0,
  (x,y) => (x*y)%2 + (x*y)%3 === 0,
  (x,y) => ((x*y)%2 + (x*y)%3)%2 === 0,
  (x,y) => ((x+y)%2 + (x*y)%3)%2 === 0,
]

function protectedBits(data:number, degree:number, polynomial:number) {
  let remainder = data << degree
  for (let shift = 31 - Math.clz32(remainder) - degree; shift >= 0; shift--) {
    if (remainder & (1 << (degree + shift))) remainder ^= polynomial << shift
  }
  return (data << degree) | remainder
}

function writeFormat(grid: Matrix, mask: number) {
  const n = grid.length
  const format = protectedBits(8 | mask, 10, 0x537) ^ 0x5412
  for (let i = 0; i < 15; i++) {
    const bit = (format >>> i) & 1
    if (i < 8) {
      grid[i < 6 ? i : i + 1][8] = bit
      grid[8][n - 1 - i] = bit
    } else {
      grid[8][i === 8 ? 7 : 14 - i] = bit
      grid[n - 15 + i][8] = bit
    }
  }
  grid[n - 8][8] = 1
}

function patterns(version: number) {
  const n = version * 4 + 17
  const grid = Array.from({ length:n }, () => new Int8Array(n).fill(-1))
  for (let i = 0; i < n; i++) grid[6][i] = grid[i][6] = 1 - (i % 2)
  function target(cx:number, cy:number, radius:number) {
    for (let y = Math.max(0, cy-radius); y <= Math.min(n-1, cy+radius); y++) {
      for (let x = Math.max(0, cx-radius); x <= Math.min(n-1, cx+radius); x++) {
        const distance = Math.max(Math.abs(cx-x), Math.abs(cy-y))
        grid[y][x] = Number(radius === 2 ? distance !== 1 : distance < 2 || distance === 3)
      }
    }
  }
  target(3,3,4)
  target(n-4,3,4)
  target(3,n-4,4)
  if (version > 1) {
    const count = Math.floor(version/7) + 2
    const stride = version === 32 ? 26 : 2 * Math.floor((4*version + 2*count + 1)/(2*count - 2))
    const centers = Array.from({ length:count }, (_,i) => i === 0 ? 6 : n-7-(count-1-i)*stride)
    for (const y of centers) for (const x of centers) {
      if ((x === 6 && (y === 6 || y === n-7)) || (y === 6 && x === n-7)) continue
      target(x,y,2)
    }
  }
  if (version >= 7) {
    const bits = protectedBits(version, 12, 0x1f25)
    for (let i = 0; i < 18; i++) {
      const a = n-11+i%3, b = Math.floor(i/3)
      grid[a][b] = grid[b][a] = (bits >>> i) & 1
    }
  }
  writeFormat(grid, 0)
  return grid
}

// 仅对数据区做掩码，按双列蛇形写入，跳过第六列的时序图形。
function fill(base: Matrix, words: number[], mask: number) {
  const grid = base.map(row => row.slice())
  const n = grid.length
  let bit = 0, up = true
  for (let right = n-1; right >= 1; right -= 2) {
    if (right === 6) right--
    for (let i = 0; i < n; i++) {
      const y = up ? n-1-i : i
      for (let x = right; x >= right-1; x--) {
        if (grid[y][x] !== -1) continue
        const value = ((words[bit >>> 3] ?? 0) >>> (7-bit%8)) & 1
        grid[y][x] = value ^ Number(masks[mask](x,y))
        bit++
      }
    }
    up = !up
  }
  writeFormat(grid, mask)
  return grid
}

function penalty(grid: Matrix) {
  const n = grid.length
  let score = 0, dark = 0
  for (let i = 0; i < n; i++) {
    for (const horizontal of [true, false]) {
      let run = 0, last = -1, window = 0
      for (let j = 0; j < n; j++) {
        const value = horizontal ? grid[i][j] : grid[j][i]
        run = value === last ? run + 1 : 1
        last = value
        if (run >= 5) score += run === 5 ? 3 : 1
        window = ((window << 1) | value) & 0x7ff
        if (j >= 10 && (window === 0x5d0 || window === 0x05d)) score += 40
        if (!horizontal) continue
        dark += value
        if (i && j && value === grid[i-1][j] && value === grid[i][j-1] && value === grid[i-1][j-1]) score += 3
      }
    }
  }
  return score + 10 * Math.floor(Math.abs(20 * dark / (n*n) - 10))
}

/** 生成二维码的深色模块路径，四周留出四个模块的静区。 */
export function qrSymbol(url: string) {
  const { version, words } = qrCodewords(url)
  const base = patterns(version)
  let best = base, minimum = Infinity
  for (let mask = 0; mask < masks.length; mask++) {
    const grid = fill(base, words, mask)
    const score = penalty(grid)
    if (score < minimum) { minimum = score; best = grid }
  }
  const path: string[] = []
  best.forEach((row,y) => {
    for (let x = 0; x < row.length;) {
      if (!row[x]) { x++; continue }
      const start = x
      while (row[x]) x++
      path.push(`M${start+4} ${y+4}h${x-start}v1H${start+4}z`)
    }
  })
  return { size: best.length + 8, path: path.join('') }
}
