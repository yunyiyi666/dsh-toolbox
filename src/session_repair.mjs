/**
 * session_repair.mjs —— 扫描 / 修复 DSH 会话日志里「缺 id 的消息」
 * ============================================================================
 * 🔴 为什么会有这种东西（2026-11-11 两次事故）：
 *   往 agent 的 inbox 投递消息时，如果手写裸对象 `{ content, source }`（不带 `id` / `role`），
 *   DSH 回放会话会抛 `session event at seq N lacks an identified message`，
 *   **整个会话打不开**。必须用宿主的 `createUserMessage()` 构造。
 *   万一已经被写坏，这个脚本能把 `id` / `role` 补回去（配对规则见下）。
 *
 * 会话文件结构：
 *   `session.v4.jsonl.zstd` 是**多帧 zstd 拼接**，而且 **第 1 帧必须恰好只有一行 header**。
 *   ⇒ 不能整体压成一帧（会报 "first frame is not exactly one header line"），
 *     必须按帧边界逐帧解压 → 改 → 逐帧重压，帧数保持不变。
 *
 * 用法：
 *   node session_repair.mjs scan <sessionsDir>
 *   node session_repair.mjs fix  <某个 session.v4.jsonl.zstd 的绝对路径>
 * 输出：每行一个 JSON（便于 Python 侧解析）
 * ============================================================================
 */
import fs from 'node:fs'
import zlib from 'node:zlib'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'

const MAGIC = Buffer.from([0x28, 0xb5, 0x2f, 0xfd])

function splitFrames(buf) {
  const starts = []
  let i = 0
  while (true) {
    const k = buf.indexOf(MAGIC, i)
    if (k < 0) break
    starts.push(k)
    i = k + 4
  }
  const frames = []
  for (let n = 0; n < starts.length; n++) {
    const s = starts[n]
    const e = n + 1 < starts.length ? starts[n + 1] : buf.length
    frames.push(zlib.zstdDecompressSync(buf.subarray(s, e)).toString('utf8'))
  }
  return frames
}

/** 找出所有「消息对象缺 id」的事件；返回 [{ fi, li, ev, kind }] */
function findBad(frames) {
  const bad = []
  frames.forEach((text, fi) => {
    text.split('\n').forEach((line, li) => {
      if (!line.trim()) return
      let ev
      try { ev = JSON.parse(line) } catch { return }
      const t = ev.type
      if (t === 'user/message') {
        const d = ev.data
        if (!d || typeof d !== 'object' || typeof d.id !== 'string' || d.id === '') {
          bad.push({ fi, li, ev, kind: 'user/message' })
        }
        return
      }
      if (t === 'agent/inbox/spliced') {
        const ins = (ev.data && ev.data.inserted) || []
        if (ins.some((m) => !m || typeof m.id !== 'string' || m.id === '')) {
          bad.push({ fi, li, ev, kind: 'spliced' })
        }
      }
    })
  })
  return bad
}

function scanOne(file) {
  const buf = fs.readFileSync(file)
  const frames = splitFrames(buf)
  const bad = findBad(frames)
  return { file, frames: frames.length, bad: bad.length }
}

function fixOne(file) {
  const buf = fs.readFileSync(file)
  const frames = splitFrames(buf)
  const frameLines = frames.map((t) => t.split('\n'))
  const bad = findBad(frames)
  if (!bad.length) return { file, frames: frames.length, bad: 0, fixed: 0 }

  // 配对：每个坏 spliced → 其后 seq 更大的第一个坏 user/message，两边写同一个 uuid
  // （正常样本里 spliced(seq3) 的消息 id 与 user/message(seq8) 的 id 相同）
  const sp = bad.filter((x) => x.kind === 'spliced').sort((a, b) => a.ev.seq - b.ev.seq)
  const um = bad.filter((x) => x.kind === 'user/message').sort((a, b) => a.ev.seq - b.ev.seq)
  const used = new Set()
  let fixed = 0

  for (const s of sp) {
    const target = um.find((x) => x.ev.seq > s.ev.seq && !used.has(x))
    const id = randomUUID()
    if (target) used.add(target)
    for (const m of s.ev.data.inserted || []) {
      if (!m.id) { m.id = id; if (!m.role) m.role = 'user'; fixed++ }
    }
    if (target) {
      target.ev.data.id = id
      if (!target.ev.data.role) target.ev.data.role = 'user'
      fixed++
    }
  }
  for (const x of um) {
    if (used.has(x) || (x.ev.data && x.ev.data.id)) continue
    x.ev.data.id = randomUUID()
    if (!x.ev.data.role) x.ev.data.role = 'user'
    fixed++
  }

  // 写回各自帧（行数、帧数都不变）
  for (const x of bad) frameLines[x.fi][x.li] = JSON.stringify(x.ev)
  const parts = frameLines.map((lines) => zlib.zstdCompressSync(Buffer.from(lines.join('\n'), 'utf8'),
    { params: { [zlib.constants.ZSTD_c_compressionLevel]: 3 } }))
  const merged = Buffer.concat(parts)

  // 自检：回读确认没有残留
  const back = splitFrames(merged)
  const still = findBad(back).length
  if (still) return { file, frames: frames.length, bad: bad.length, fixed: 0, error: '自检仍有 ' + still + ' 处缺 id，未写入' }
  if (back[0].trim().split('\n').length !== 1) return { file, frames: frames.length, bad: bad.length, fixed: 0, error: '第 1 帧不是单行 header，未写入' }

  fs.writeFileSync(file + '.bak-' + Date.now(), buf)
  fs.writeFileSync(file, merged)
  return { file, frames: back.length, bad: bad.length, fixed }
}

const mode = process.argv[2]
const target = process.argv[3]

if (mode === 'scan') {
  const out = []
  const walk = (dir, depth) => {
    if (depth > 3) return
    let names = []
    try { names = fs.readdirSync(dir) } catch { return }
    for (const n of names) {
      const p = join(dir, n)
      let st
      try { st = fs.statSync(p) } catch { continue }
      if (st.isDirectory()) {
        if (n === 'session.v4.jsonl.zstd') continue
        walk(p, depth + 1)
      } else if (n === 'session.v4.jsonl.zstd') {
        try { out.push(scanOne(p)) } catch (e) { out.push({ file: p, error: String(e && e.message || e) }) }
      }
    }
  }
  walk(target, 0)
  for (const r of out) process.stdout.write(JSON.stringify(r) + '\n')
} else if (mode === 'fix') {
  try {
    process.stdout.write(JSON.stringify(fixOne(target)) + '\n')
  } catch (e) {
    process.stdout.write(JSON.stringify({ file: target, error: String(e && e.message || e) }) + '\n')
  }
} else {
  process.stderr.write('用法: node session_repair.mjs scan <sessionsDir> | fix <file>\n')
  process.exit(2)
}
