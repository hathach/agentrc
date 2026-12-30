import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { chmodSync, cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { test as nodeTest } from 'node:test'
import { fileURLToPath } from 'node:url'
import { ABSENT, AsyncFunction, SENTINEL, claimOf, emitDirs, emitOf, lineOf, loadModule, moduleOf } from './emit_stub.mjs'

// The body runs as the runtime runs it; `meta` is exposed so its value, not its spelling, is checked.
const body = readFileSync(new URL('../workflows/pr-babysit.js', import.meta.url), 'utf8')
  .replace(/^export const meta = /m, 'const meta = globalThis.__meta = ')

const GREEN = { status: 'green', infraRerun: [], realFailures: [] }
const RUNNING = { status: 'running', infraRerun: [], realFailures: [] }
const finding = (over = {}) => {
  const f = {
    source: 'coderabbit', commentId: 1, file: 'src/a.c', line: 1,
    claim: 'bad', verdict: 'valid', reason: '', fixHint: 'fix it', ...over,
  }
  return { findingId: `${f.commentId}#${f.line}`, commentDigest: `d${f.commentId}`, fixFiles: f.verdict === 'valid' ? [f.file] : [], ...f } // overridable
}
const invalidFinding = (over = {}) => finding({ verdict: 'invalid', ...over })
const oneValid = { findings: [finding()], replies: [], bots: 'reviewed' }
const SHA = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
// The validator's clock: each dispatch observes one minute (or opts.minutesPerCycle)
// later than the previous one, starting here.
const T0 = Date.parse('2026-09-16T10:00:00Z')
const at = (minutes) => new Date(T0 + minutes * 60000).toISOString()
const atSeconds = (minutes) => at(minutes).replace('.000Z', 'Z')
// A bot record as the validator reports one; `sha: 'head'` is filled with the
// stub checkout's current head by run().
const bot = (name, over = {}) => ({ bot: name, state: 'reviewed', kind: null, sha: 'head', evidence: ['stub'], reason: '', retryAt: null, ...over })
// reply.py's checksum, so a receipt can be built for a body the workflow chose
const fnv1a = (text) => {
  let h = 0x811c9dc5
  for (const ch of text) h = Math.imul(h ^ ch.codePointAt(0), 0x01000193) >>> 0
  return h.toString(16).padStart(8, '0')
}
// pr-babysit's state seal, so a hand-built state is one a launch could have returned
const canonical = (v) => Array.isArray(v) ? `[${v.map(canonical).join(',')}]`
  : v && typeof v === 'object' ? `{${Object.keys(v).sort().map(k => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`
  : JSON.stringify(v)
const seal = ({ digest, ...st }) => ({ ...st, digest: fnv1a(canonical(JSON.parse(JSON.stringify(st)))) })
// The copy Claude Code 2.1.325 makes of a workflow's result as it leaves the VM (primitivizeDeep's copy, isLeaving), whose
// refusal loses the result and the state in it: an array past 4096 entries or nesting past 28000 levels throws, a
// function is left out (undefined in an array), a __proto__ key is dropped and a value met twice is copied once.
const ARRAY_CAP = 4096
const acrossVm = (root) => {
  const seen = new Map()
  const copy = (v, depth) => {
    if (v === null || typeof v !== 'object') return typeof v === 'function' ? undefined : v
    if (seen.has(v)) return seen.get(v)
    if (depth > 28000) throw new Error('nesting deeper than 28000 levels is not supported')
    if (Array.isArray(v)) {
      const out = []
      seen.set(v, out)
      if (v.length > ARRAY_CAP) throw new Error(`array length ${v.length} exceeds the maximum of ${ARRAY_CAP} supported across the workflow VM boundary`)
      for (let i = 0; i < v.length; i++) out[i] = copy(v[i], depth + 1)
      return out
    }
    const out = {}
    seen.set(v, out)
    for (const k of Object.keys(v)) if (k !== '__proto__' && typeof v[k] !== 'function') out[k] = copy(v[k], depth + 1)
    return out
  }
  return copy(root, 1)
}
// pr-babysit's packing of a long array for that boundary, and the unpacking every reader of a saved output does.
const CHUNKS = '#chunks'
const groupsOf = (list, n) => Array.from({ length: Math.ceil(list.length / n) }, (_, k) => list.slice(k * n, (k + 1) * n))
const packed = (v) => Array.isArray(v) ? (v.length > ARRAY_CAP ? { [CHUNKS]: packed(groupsOf(v, ARRAY_CAP)) } : v.map(packed))
  : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, packed(x)])) : v
const unpacked = (v) => Array.isArray(v) ? v.map(unpacked)
  : v && typeof v === 'object' ? (Object.keys(v).join() === CHUNKS ? unpacked(v[CHUNKS]).flat()
    : Object.fromEntries(Object.entries(v).map(([k, x]) => [k, unpacked(x)]))) : v
// A line without its null members, which is what facts.py's seal is taken over.
const bare = (v) => Array.isArray(v) ? v.map(bare)
  : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).filter(([, x]) => x !== null).map(([k, x]) => [k, bare(x)])) : v
const sealLine = (facts) => ({ ...facts, seal: fnv1a(canonical(bare(facts))) })
// The runtime's limit on a Workflow script file.
const SCRIPT_FILE_MAX = 524288
// harvest.py's comment index for a stub reading: the comments the case lists, else those its findings, carried records
// and replies name, each with its first digest, aliases and source.
const indexOf = (r, carry) => {
  const byId = new Map()
  const add = (commentId, digest, aliases, source) => byId.has(commentId) || byId.set(commentId, { commentId, digest, ...(aliases ? { aliases } : {}), source })
  for (const c of r.comments ?? []) add(c.commentId, c.digest, c.aliases, c.source)
  if (r.comments) return [...byId.values()]
  for (const f of r.findings ?? []) add(f.commentId, f.commentDigest, f.commentAliases, f.source)
  for (const c of Array.isArray(carry) ? carry : []) if (c.eligible === true) add(c.commentId, c.commentDigest, c.commentAliases, c.source)
  for (const x of r.replies ?? []) add(x.commentId, `d${x.commentId}`, undefined, 'coderabbit')
  return [...byId.values()]
}
// [reviewers, auto-runners] as the harvest command names them.
const harvestFlags = (prompt) => ['--reviewers', '--auto-run'].map(f => new RegExp(`${f} ([^\\s\`;]+)`).exec(String(prompt))?.[1].split(',') ?? [])
// The harvest file a validator prompt names.
const readingOf = (prompt) => String(prompt).match(/ is the UTF-8 JSON file '([^']+)'/)[1]
// The full harvest a cycle's relay ran, first attempt.
const harvestCall = (calls, cycle = null) => calls.find(c => c.label.startsWith(`reviews:harvest#${cycle ?? ''}`))
// A relay prompt's staged() payload line: the input path, the JSON's fnv1a and its base64.
const PAYLOAD_LINE = /^AGENTRC-PAYLOAD (.+) ([0-9a-f]{8}) ([A-Za-z0-9+/=]*)$/m
// The JSON a relay command stages for its script (staged()), decoded as its Python stage decodes it.
const stagedOf = (prompt) => JSON.parse(Buffer.from(String(prompt).match(PAYLOAD_LINE)[3], 'base64').toString('utf8'))
// harvest.py --carry-file's list as the harvest command stages it, [] when it passes none.
const carryOf = (prompt) => / --carry-file '/.test(String(prompt)) ? stagedOf(prompt) : []
// The staged JSON's text, '' for a prompt that stages none.
const stagedText = (prompt) => PAYLOAD_LINE.test(String(prompt)) ? JSON.stringify(stagedOf(prompt)) : ''
// A prompt's trailing list on a line of its own.
const trailingList = (prompt) => JSON.parse(String(prompt).slice(String(prompt).indexOf('\n[') + 1))
// The workflow's failure identity.
const failureKey = (f) => JSON.stringify([f.workflow, f.job, f.cell, f.signature])
// The 16-hex key a caller accepts a failure by: 64-bit FNV-1a of the collector's workflow (failedChecks: '' for a
// SonarCloud check, 'ci' for any other) and check, and the failure's signature.
const keyOf = (f) => {
  let h = 0xcbf29ce484222325n
  for (const ch of JSON.stringify([f.workflow === '' ? '' : 'ci', f.check, f.signature])) h = ((h ^ BigInt(ch.codePointAt(0))) * 0x100000001b3n) & 0xffffffffffffffffn
  return h.toString(16).padStart(16, '0')
}
// collect.py's output contract, as the workflow reads it.
const COLLECT_CONTRACT = Number(body.match(/^const COLLECT_CONTRACT = (\d+)$/m)[1])
// The checks a CI judge prompt asks about.
// The values a relay prompt passes a script, each shell-quoted as --flag='value': bash's '\'' escapes, or under
// PowerShell (its prelude) '' and the native word inside, in double quotes of its own when it has a blank or a quote.
const PS_COMMAND = "$PSNativeCommandArgumentPassing = 'Legacy'; "
const nativeWord = (w) => w.startsWith('"') && w.length > 1
  ? w.slice(1, -1).replace(/(\\*)""/g, (_, b) => b.slice(b.length / 2) + '"').replace(/(\\+)$/, b => b.slice(b.length / 2)) : w
const flagValues = (prompt, flag) => {
  const ps = String(prompt).includes(PS_COMMAND)
  return [...String(prompt).matchAll(new RegExp(`--${flag}='((?:[^']|${ps ? "''" : "'\\\\''"})*)'`, 'g'))]
    .map(m => ps ? nativeWord(m[1].replaceAll("''", "'")) : m[1].replaceAll("'\\''", "'"))
}
const askedOf = (prompt) => JSON.parse(String(prompt).match(/each needing exactly one entry in your reply: (\[.*\])\./)[1])
const manifestOf = (calls, label) => stagedOf(calls.find(c => c.label === label).prompt).replies
// The nth commit a run makes. Each is distinct, as a real commit is, because the
// audit rejects one whose SHA equals its parent.
const shaFor = (n) => (SHA.slice(0, 38) + String(n).padStart(2, '0')).toLowerCase()
const HEAD = '0f1e2d3c4b5a69788796a5b4c3d2e1f0deadbee5'
// Somebody else's commit: a plausible HEAD that is not one this run made.
const FOREIGN = 'c0ffee11223344556677889900aabbccddeeff01'
const BASE = 'ba5eba5eba5eba5eba5eba5eba5eba5eba5eba5e'
// The base branch's live tip, moved since the BASE GitHub recorded at the PR's last push.
const TIP = '7e57e57e57e57e57e57e57e57e57e57e57e57e57'
// The merge-base of BASE and the checkout's HEAD, what build.py resolves <BASE> to.
const MERGE_BASE = 'fa5efa5efa5efa5efa5efa5efa5efa5efa5efa5e'
// What the preflight pins, and what the pre-publish recheck must still find.
const PIN = {
  python: '/usr/bin/python3', missing: [], repo: 'hathach/tinyusb', branch: 'claude/foo', prBranch: 'claude/foo',
  prHead: HEAD, prBase: BASE, prBaseBranch: 'master', prBaseTip: TIP, prRepo: 'hathach/tinyusb', prUrl: 'https://github.com/hathach/tinyusb/pull/3888', prState: 'OPEN',
  remote: 'origin', upstreamBranch: 'claude/foo',
  pushUrls: ['git@github.com:hathach/tinyusb.git'], head: HEAD, dirty: [],
  pr: 3888, badPushUrl: '', receipts: '/tmp/pr-babysit-receipts-x',
}
// What the pre-publish recheck must still find: HEAD exactly where the run left it.
const RECHECK = { branch: 'claude/foo', pushUrls: ['git@github.com:hathach/tinyusb.git'], head: HEAD, staged: [], status: [] }
const ADOPT = '1111111111111111111111111111111111111111'
const ADOPT_MID = '2222222222222222222222222222222222222222'
const STATE_PIN = {
  prRepo: PIN.prRepo, prBranch: PIN.prBranch, prUrl: PIN.prUrl,
  remote: PIN.remote, pushUrls: PIN.pushUrls,
}
// changes defaults to the tip commit changing every unpublished path.
const chainAudit = (commits = [ADOPT], paths = ['src/adopted.c'], over = {}) => {
  const unpublished = over.unpublished ?? paths
  return {
    from: HEAD, to: commits[commits.length - 1], commits, paths, unpublished, mergeOnly: [],
    changes: unpublished.length ? [{ sha: commits[commits.length - 1], paths: unpublished }] : [], refusal: '', ...over,
  }
}
// A state as a launch returns it, unsealed: what a bound test measures before it seals the one it keeps.
const unsealedState = ({
  maxCycles = 4, cyclesUsed = 1, reviewers = ['coderabbit'], autoRun = reviewers,
  protected: protectedPattern = null, pin = STATE_PIN, ...over
} = {}) => ({
  version: 4, pin: structuredClone(pin), expectedHead: HEAD, reviewClock: null, pending: null,
  config: {
    pr: 3888, reviewers, autoRun, checkoutDir: '.', ciWait: 30,
    protected: protectedPattern === null ? null : new RegExp(protectedPattern).source, generated: null,
  },
  build: null, cyclesUsed, maxCycles, answeredWith: [], deferrals: [], acceptedFailures: [], decisions: [], holds: [],
  ciCache: { reruns: [], entries: [] }, debt: [],
  last: cyclesUsed ? { cycle: cyclesUsed, head: HEAD } : null, ...over,
})
const adoptionState = (over) => seal(unsealedState(over))
const adoptionArgs = (state, over = {}) => ({
  reviewers: state.config.reviewers, autoRun: state.config.autoRun,
  maxCycles: state.maxCycles, ciWait: state.config.ciWait,
  protected: state.config.protected, generated: state.config.generated, build: state.build,
  yieldAfterCycle: true, state, adoptHead: ADOPT, ...over,
})

// The runtime validates a model's reply against its schema; the harness does the
// same for the stubs of model agents. A script's line (schema null) is the
// workflow's own to check.
const conforms = (schema, value, at) => {
  if (schema === null) return value
  if (schema.enum && !schema.enum.includes(value)) throw new Error(`${at}: ${JSON.stringify(value)} not in ${schema.enum}`)
  if (schema.type === 'object') {
    for (const k of schema.required || []) if (!(k in value)) throw new Error(`${at}: missing ${k}`)
    for (const k of Object.keys(value)) {
      if (!(k in (schema.properties || {}))) { if (schema.additionalProperties === false) throw new Error(`${at}: unexpected ${k}`); continue }
      conforms(schema.properties[k], value[k], `${at}.${k}`)
    }
  } else if (schema.type === 'array') {
    if (value.length < (schema.minItems ?? 0) || value.length > (schema.maxItems ?? Infinity)) throw new Error(`${at}: ${value.length} items`)
    value.forEach((v, i) => conforms(schema.items, v, `${at}[${i}]`))
  }
  return value
}

// The real state_transfer.py's line for a saved output holding `state`; under `emit`, the AGENTRC_EMIT file the relay
// stub claimed, the line it writes there as run on the file `asked`, its parts left beside it and the file left claimed for the stub to write.
const STATE_TRANSFER = fileURLToPath(new URL('../skills/pr-babysit/scripts/state_transfer.py', import.meta.url))
const transferOf = (state, emit, asked) => {
  const dir = mkdtempSync(join(tmpdir(), 'pr-babysit-state-'))
  try {
    const file = join(dir, 'w.output')
    writeFileSync(file, JSON.stringify({ result: { state } }))
    if (emit) rmSync(emit)
    const { AGENTRC_EMIT: _, ...env } = process.env
    const done = spawnSync('python3', [STATE_TRANSFER, file], { encoding: 'utf8', env: emit ? { ...env, AGENTRC_EMIT: emit } : env, maxBuffer: 64 << 20 })
    if (!emit) return JSON.parse(done.stdout.trim().split('\n').at(-1))
    const line = lineOf(emit)
    writeFileSync(emit, '')
    return { ...line, file: asked }
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

// The paths a prompt's command hands a script after `prefix`, each quoted as
// shq quotes it (a `'` inside a path is `'\\''`; under PowerShell `''`, the script's
// own path a double-quoted word).
const SHQ = /'[^']*'(?:\\''[^']*')*/g
const PSQ = /'(?:[^']|'')*'/g
const quotedAfter = (prefix) => (prompt) => {
  const ps = String(prompt).includes(PS_COMMAND)
  const q = ps ? PSQ : SHQ
  const m = String(prompt).match(new RegExp(`${prefix.source.replace(/\\\.py/g, '\\.py"?')} ((?:${q.source} ?)+)`))
  return m ? [...m[1].matchAll(q)].map(t => ps ? nativeWord(t[0].slice(1, -1).replaceAll("''", "'")) : t[0].slice(1, -1).replaceAll(`'\\''`, `'`)) : []
}
const pathLine = quotedAfter(new RegExp(`commits\\.py commit --evidence ${SHQ.source} (?:--env=${SHQ.source} )*--receipt ${SHQ.source} --request ${SHQ.source}`))
const auditScope = quotedAfter(/commits\.py head --parent [0-9a-f]{40}/)
// A deterministic 40-hex blob id per path, shared by the hook snapshot and the audit's ls-tree.
const blobOf = (f) => [...f].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 0xffffffff, 7).toString(16).padStart(40, '0')
// The failing checks collect.py lists for a CI fixture: a failure with no
// workflow is a SonarCloud-style check whose link names no run (its own `link`
// when the fixture gives one); every other one is an Actions job, or a CircleCI
// job when the fixture gives a circleci.com `link`.
const failedChecks = (ci) => (ci.realFailures || []).map((rf, i) => {
  if (rf.workflow === '') return { name: rf.check, workflow: '', bucket: ci.bucket ?? 'fail', link: rf.link ?? `https://sonarcloud.io/dashboard?id=o_r&pullRequest=${i + 1}`, attempt: null, aliases: [] }
  const link = rf.link ?? `https://github.com/o/r/actions/runs/1/job/${i + 1}`
  const kind = link.startsWith('https://circleci.com/') ? 'circleci' : 'actions'
  return { name: rf.check, workflow: 'ci', bucket: ci.bucket ?? 'fail', link, attempt: `${kind}:${link.split('/').at(-1)}`, aliases: rf.aliases ?? [] }
})
// push.py's receipt: what the pinned push URL holds after the push, the PR's
// state it read first (--open-pr), and the PR head when the workflow asked for it.
const receiptOf = (head, prHead, detail, pushed = true) => ({
  pushed, detail, heads: PIN.pushUrls.map(url => ({ url, head })), prState: 'OPEN', ...(prHead === undefined ? {} : { prHead }),
})
const hookQuoted = quotedAfter(/hooks\.py[^`]*? --/)
// The --job directory of a hooks.py or build.py command.
const jobOf = (prompt) => flagValues(prompt, 'job')[0]
// reply.py's printed receipts leave out a null resolved or error.
const printed = (receipts) => receipts.map(r => Object.fromEntries(Object.entries(r).filter(([k, v]) => v !== null || !['resolved', 'error'].includes(k))))
const lsTreeOf = (paths) => paths.map(f => `100644 blob ${blobOf(f)}\t${f}`)

// Drive the workflow against stub agents. Every cycle gets the same `reviews`
// answer, and the same `ci` unless it is a function of the call's label;
// `fix`/`push` patch (or null out) those replies.
async function run(opts = {}) {
  const logs = []
  const calls = opts.trace ?? [] // shared so a case that expects a throw can still see what ran
  const napPoints = [] // logs.length when a backoff started, to prove ordering
  const napMs = [] // each backoff's requested delay
  const reviews = opts.reviews ?? { findings: [], replies: [], bots: 'reviewed' }
  const ciOf = (label) => typeof opts.ci === 'function' ? opts.ci(label) : opts.ci ?? GREEN
  const store = opts.store ?? new Map()
  const patch = (base, over) => over === null ? null : { ...structuredClone(base), ...over }
  // The stub checkout's HEAD: the PR head until this run pushes, then the SHA it
  // pushed — the same rule the workflow's own expectedHead follows, so a second
  // cycle rechecks against what the first one actually left behind.
  let head = (opts.preflight && opts.preflight.head) || HEAD
  let prHead = (opts.preflight && opts.preflight.prHead) || HEAD
  let made = SHA
  let commits = 0 // so each stub commit gets its own SHA, as a real one would
  let staged = [] // what the committer put in it, read back by the audit agent
  let validatorCalls = 0
  let observed = null // the last validator observedAt, a trigger's default finishing time
  let brokenWriter = false // a writer reported a failed build since the last candidate build
  let buildWaits = 0 // build.py --job calls answered so far
  let hookWaits = 0 // hooks.py --job calls answered so far
  const receiptFiles = opts.receiptFiles ?? new Map() // reply.py or sonar.py --receipt path -> the line its first run saved there
  const sonarMarked = new Set() // comments whose SonarCloud issue a sonar.py run marked
  const replied = opts.replied ?? new Set() // comments a reply.py run posted to, which a rerun finds there (rerunReuses)
  const commitReceipts = new Map() // commits.py --receipt path -> the line it saved, with its bindings
  const journal = [] // every agent call and its answer, which opts.resume replays
  let live = 0 // how far this run still follows opts.resume
  const loads = [] // each scriptPath workflow() loaded
  // facts.py emit-dir's directory: opts.emitDir, else a new one this run removes unless opts.keepEmit and it returns;
  // the caller removes a kept one by the emitRoot it returns.
  const emit = emitDirs('pr-babysit-emit-', opts.emitDir, opts.keepEmit)
  let returned = false
  let dirCalls = 0 // facts.py emit-dir runs; opts.dirAnswer(n) answers the nth instead (undefined: the directory and its nonce)

  // One harvest per cycle, whichever of the full harvest and the probe (#359) asks for it first; the validator judges it.
  const readings = new Map()
  const reading = (cycle, prompt) => {
    if (!readings.has(cycle)) readings.set(cycle, harvestOf(prompt))
    return readings.get(cycle).then(r => structuredClone(r))
  }
  const harvestOf = async (prompt) => {
    // opts.reviewsWait(calls): hold the harvest, as afterReviewLane holds the CI evidence.
    if (opts.reviewsWait) await opts.reviewsWait(calls)
    // A reviews Error is the validator's death (below); the harvest under it reads nothing.
    const r = structuredClone(opts.reviewsPerCycle ? opts.reviewsPerCycle(prompt) : reviews instanceof Error ? { findings: [], replies: [] } : reviews)
    // A finding that relates to no earlier verdict and names no repair of ours, unless a case says it does.
    if (Array.isArray(r.findings)) r.findings = r.findings.map(f => ({ related: null, changeReason: null, fixedBy: null, ...f }))
    // `bots: 'reviewed'` / `'pending'` name every auto-running bot in that
    // state; explicit records are filled the same way, one field at a time.
    // The auto-running bots are the ones the harvest command names.
    // Every other reviewer gets the harvested record harvest.py gives it, unless the case lists its records whole.
    const [named, autoRun] = harvestFlags(prompt)
    const bots = r.bots === 'reviewed' || r.bots === undefined ? autoRun.map(b => bot(b))
      : r.bots === 'pending' ? autoRun.map(b => bot(b, { state: 'absent', sha: null, evidence: [], reason: 'nothing on head' }))
        : r.bots
    if (!r.botsWhole) {
      for (const b of named.filter(b => !bots.some(x => x.bot === b) && !autoRun.includes(b))) {
        bots.push(bot(b, b === 'copilot' ? { state: 'absent', sha: null, evidence: [], reason: 'no Copilot review on the head' }
          : { state: 'harvested', sha: null, evidence: [], reason: '0 comment(s) harvested' }))
      }
    }
    delete r.botsWhole
    const observedAt = at((opts.clockOffset ?? 0) + (validatorCalls++) * (opts.minutesPerCycle ?? (opts.napClock ? 0 : 1)) +
      (opts.napClock ? napMs.reduce((sum, ms) => sum + ms, 0) / 60000 : 0))
    observed = observedAt
    const read = bots.map(b => ({ ...b, sha: b.sha === 'head' ? head : b.sha }))
    // Like harvest.py's, over what the bots left and never a time: new or edited findings or a changed bot state change it.
    const evidence = { findings: r.findings, replies: r.replies, bots: read.map(({ bot, state, kind, sha, evidence }) => ({ bot, state, kind, sha, evidence })) }
    return { headSha: head, observedAt, headEventAt: null, headEventEvidence: 'stub', fingerprint: `stub|${fnv1a(canonical(evidence))}`, ...r, bots: read }
  }
  const agent = async (prompt, options) => {
    const label = options.label
    // facts.py emit-dir, the transport's own bootstrap, is in the journal only.
    if (label === 'emit:dir') {
      const answer = opts.dirAnswer ? opts.dirAnswer(++dirCalls) : undefined
      if (answer instanceof Error) throw answer
      return answer === undefined ? emit.answer() : answer
    }
    // The two agentrc roots, read only when emit-dir answered a usage: opts.roots, null a dead relay.
    if (label === 'emit:roots') return opts.roots === undefined ? { scripts: '/home/u/code/agentrc 341ae67', saved: '/home/u/candidate 455d554' } : opts.roots
    calls.push({
      label, prompt: String(prompt), agentType: options.agentType,
      phase: options.phase, schema: options.schema, model: options.model,
    })
    if (opts.throwOn && (typeof opts.throwOn === 'function' ? opts.throwOn(label) : label.startsWith(opts.throwOn))) throw new Error(`${label} exploded`)
    if (label === 'state:load' || label === 'state:load.retry') {
      // The real state_transfer.py on a saved output holding opts.load, its parts written beside its file.
      if (opts.load instanceof Error) throw opts.load
      return transferOf(opts.load, emitOf(prompt), quotedAfter(/state_transfer\.py/)(prompt)[0])
    }
    if (label === 'preflight' || label === 'preflight.retry') {
      return patch({ ...PIN, head, prHead }, opts.preflight)
    }
    if (label === 'rebase:cited' || label === 'rebase:cited.retry') {
      // commits.py cited: every SHA still on the head unless opts.cited (shas, head) answers otherwise.
      const [, head, list] = String(prompt).match(/commits\.py cited ([0-9a-f]{40}) ([0-9a-f ]+)`/)
      const shas = list.trim().split(' ')
      const answer = typeof opts.cited === 'function' ? opts.cited(shas, head)
        : { head, cited: shas.map(sha => ({ sha, reachable: true, replacement: null })) }
      return answer === null ? null : conforms(options.schema, answer, label)
    }
    if (label === 'adopt:audit' || label === 'adopt:audit.retry') {
      // commits.py echoes the FROM it was given: the state's expectedHead, or the live PR head without a pinned state.
      const fallback = chainAudit([opts.args?.adoptHead], undefined, { from: String(prompt).match(/commits\.py chain ([0-9a-f]{40}) /)[1] })
      const answer = typeof opts.adoptAudit === 'function' ? await opts.adoptAudit(label)
        : opts.adoptAudit === undefined ? fallback : opts.adoptAudit
      if (answer instanceof Error) throw answer
      // commits.py echoes the --published, --base and --tip it was given, unless a case says otherwise.
      const [, published, base, tip] = String(prompt).match(/ --published ([0-9a-f]{40}) --base ([0-9a-f]{40}) --tip ([0-9a-f]{40})`/)
      return answer === null ? null : conforms(options.schema, { published, base, tip, ...structuredClone(answer) }, label)
    }
    if (label === 'adopt:push' || label === 'adopt:push.retry') {
      // push.py's receipt: by default the push landed on every pinned URL and the PR.
      const to = opts.args.adoptHead
      const answer = typeof opts.adoptPush === 'function' ? await opts.adoptPush(label)
        : opts.adoptPush === undefined ? receiptOf(to, to, 'pushed adopted head') : opts.adoptPush
      if (answer instanceof Error) throw answer
      if (answer === null) return null
      const push = conforms(options.schema, structuredClone(answer), label)
      if (push.pushed) prHead = to
      return push
    }
    if (label === 'stop:ci') return conforms(options.schema, { exit: 0 }, label)
    // Whether the session directory is the state's pinned checkoutDir: opts.sameCheckout the exit (0 by default), null a dead relay.
    if (label === 'state:checkout') return opts.sameCheckout === null ? null : { exit: opts.sameCheckout ?? 0 }
    if (label.startsWith('prstate#')) {
      // preflight.py --state before a publication the CI lane is not watching: OPEN unless opts.prState (a value, or a function of the label, maybe async) says otherwise.
      const state = typeof opts.prState === 'function' ? await opts.prState(label) : opts.prState === undefined ? 'OPEN' : opts.prState
      return state === null ? null : conforms(options.schema, { state }, label)
    }
    if (label.startsWith('recheck#')) {
      const over = typeof opts.recheck === 'function' ? opts.recheck(label) : opts.recheck
      return patch({ ...RECHECK, head }, over)
    }
    if (label.startsWith('ci:collect#')) {
      const ci = ciOf(label)
      // A fixture names the report the CI lane should compose; collect.py's
      // answers follow from it (failedChecks); a running fixture also counts one pending check.
      const failed = failedChecks(ci)
      // recall and remember use opts.store, collect.py's verdict store: a Map by
      // head and link that a relaunch shares with the launch before it.
      const text = String(prompt)
      const key = (link) => `${head} ${link}`
      const links = [...text.matchAll(/--check '([^']*)'/g)].map(m => m[1])
      // opts.base: each --check's base job, 'b1' by default, or a function of the call's label and the link.
      const baseOf = (link) => typeof opts.base === 'function' ? opts.base(label, link) : opts.base === undefined ? 'b1' : opts.base
      let answer
      if (/ recall /.test(text)) {
        // opts.held: the page starts of each link collect.py holds back, its verdict too large for the line.
        const offset = text.match(/ --offset (\d+) /)?.[1]
        if (offset !== undefined) {
          const v = store.get(key(links[0])), o = Number(offset)
          answer = { head, verdicts: [{ ...structuredClone(v), failures: v.failures.slice(o, opts.held.get(v.link).find(s => s > o)) }], left: [] }
        } else {
          const known = links.filter(l => store.has(key(l)))
          answer = { head, verdicts: known.filter(l => !opts.held?.has(l)).map(l => structuredClone(store.get(key(l)))), left: known.filter(l => opts.held?.has(l)).map(link => ({ link, starts: opts.held.get(link) })) }
        }
        if (opts.recall) answer = opts.recall(answer, text)
      } else if (/ remember /.test(text)) {
        // A patch replaces the stored failures of its keys; the stub refuses no patch.
        for (const v of stagedOf(text)) {
          const old = store.get(key(v.link))
          store.set(key(v.link), v.patch ? { ...old, failures: old.failures.map(f => v.patch.find(p => failureKey(p) === failureKey(f)) ?? f) } : v)
        }
        answer = { head }
        if (opts.remember) answer = opts.remember(answer, store)
      } else if (/collect\.py bases /.test(text)) {
        answer = { head, bases: links.map(link => ({ link, base: baseOf(link) })) }
      } else if (/ inventory /.test(text)) {
        // opts.inventoryWait(calls, label): hold an inventory read, as a wait still polling.
        if (opts.inventoryWait) await opts.inventoryWait(calls, label)
        answer = {
          head: ci.headSha ?? head, baseRef: 'master', status: ci.status, mergeable: ci.mergeable ?? (ci.status === 'conflicting' ? 'CONFLICTING' : 'MERGEABLE'),
          requiredChecks: ci.requiredChecks ?? [], awaitingApproval: ci.awaitingApproval ?? [],
          pending: ci.pending ?? (ci.status === 'running' ? 1 : 0), checks: failed,
          // Every read sees CI move unless a fixture fixes what it waits on.
          registered: ci.registered ?? Math.max(1, failed.length), waiting: ci.status === 'running' ? ci.waiting ?? label : '',
          ignored: / --ignore-check /.test(text) ? ci.ignored ?? [] : [],
          ...(/ --brief /.test(text) && ci.status === 'running' ? { checks: [] } : {}),
          // opts.clock: collect.py's observedAt per call, by default one fixed time.
          observedAt: typeof opts.clock === 'function' ? opts.clock(label) : at(0),
        }
      } else {
        if (opts.evidence) await opts.evidence(calls)
        // A --gate's answer is its fixture's gate, by default one complete failure per fixture.
        const gates = [...text.matchAll(/--gate '([^']*)'/g)].map(m => {
          const rf = ci.realFailures[failed.findIndex(c => c.link === m[1])]
          return { link: m[1], failures: [{ firstError: rf.firstError, signature: rf.firstError, complete: true }], ...rf.gate }
        })
        answer = { head: ci.headSha ?? head, detail: '/tmp/ci-collect/failures-1.json', gates, bases: links.map(link => ({ link, base: baseOf(link) })) }
        if (opts.gates) answer = opts.gates(answer)
      }
      // collect.py prints every member, a null one too, but no null error, and the output contract this workflow reads;
      // opts.collector(line, label) is another collect.py's line, held to no schema.
      if (answer === null) return null
      const line = conforms(options.schema, { contract: COLLECT_CONTRACT, ...answer }, label)
      return opts.collector ? opts.collector(line, label) : line
    }
    if (label.startsWith('ci:judge#')) {
      const ci = ciOf(label)
      // The rest of each failure is the plain case: one run, every failure of a job listed.
      const links = askedOf(prompt).map(x => x.link)
      const failures = structuredClone(ci.realFailures)
        .map(({ link, aliases, ...rf }) => ({ workflow: 'ci', job: rf.check, cell: null, signature: rf.firstError, runId: 1, complete: true, ...rf }))
      const failed = failedChecks(ci)
      const judged = { checks: links.map(link => ({ link, failures: [failures[failed.findIndex(c => c.link === link)]] })), infraRerun: ci.infraRerun }
      return conforms(options.schema, opts.judge ? opts.judge(judged) : judged, label)
    }
    // harvest.py's full line: this cycle's reading with its comments and carry records, every --carry-file entry ineligible
    // unless the case lists them. A case's rateLimit or harvestError is the line each attempt prints instead.
    if (label.startsWith('reviews:harvest#')) {
      const r = await reading(cycleOf(label), prompt)
      if (r.rateLimit) {
        const { error, ...limit } = r.rateLimit
        return { error, rateLimit: limit }
      }
      if (r.harvestError) return { error: r.harvestError }
      const { headSha, observedAt, headEventAt, headEventEvidence, fingerprint, bots } = r
      const carry = r.carry ?? carryOf(prompt).map(c => ({ commentId: c.commentId, eligible: false, reason: 'its body changed' }))
      const index = indexOf(r, carry)
      const snapshot = { headSha, observedAt, headEventAt, headEventEvidence, fingerprint, bots, comments: r.comments ?? index, humanWaiting: opts.harvestWaiting ?? [], carry }
      // harvest.py writes the reading beside its line, the file the validator reads, and keeps only the comments' index
      // in the line; opts.readingFile(path) may undo the file.
      const text = JSON.stringify(snapshot, null, 1) + '\n'
      const readingFile = `${emitOf(prompt)}.reading.json`
      writeFileSync(readingFile, text)
      opts.readingFile?.(readingFile)
      const { comments, ...rest } = snapshot
      return sealLine({ ...rest, index, readingSha256: createHash('sha256').update(text).digest('hex') })
    }
    // The validator judges the reading the harvest took this cycle, from the file its prompt names: its findings and
    // replies, and the file's fingerprint as read (\'\' for a file it could not read).
    if (label.startsWith('reviews#')) {
      if (reviews instanceof Error) throw reviews
      const { findings, replies } = await reading(cycleOf(label), prompt)
      const named = readingOf(prompt)
      // Each finding by its comment's id: the source and digests are the harvest's. opts.answerFingerprint rewrites the
      // fingerprint it read, as a validator that copied it wrongly (#603).
      const read = existsSync(named) ? JSON.parse(readFileSync(named, 'utf8')).fingerprint : ''
      return { fingerprint: opts.answerFingerprint ? opts.answerFingerprint(read) : read,
        findings: findings.map(({ source, commentDigest, commentAliases, ...f }) => f), replies }
    }
    // harvest.py --probe: this cycle's reading without its comments, sealed; opts.probe patches it, null a dead relay.
    if (label.startsWith('reviews:probe#')) {
      const r = await reading(cycleOf(label), prompt)
      if (opts.probe === null) return null
      if (opts.probe?.error) return opts.probe // harvest.py's error line
      const { headSha, observedAt, headEventAt, headEventEvidence, fingerprint, bots } = r
      return sealLine({ headSha, observedAt, headEventAt, headEventEvidence, fingerprint, bots, humanWaiting: [], ...(opts.probe || {}) })
    }
    // harvest.py --reviewers '' --probe (#591): opts.humans(label), or the list, is what waits; null a dead relay, { error } its error line.
    // opts.humans may be async, to hold one read until another lane has acted.
    if (label.startsWith('humans#') || label.startsWith('adopt:humans')) {
      const w = typeof opts.humans === 'function' ? await opts.humans(label) : opts.humans === undefined ? [] : opts.humans
      if (w === null || w.error) return w
      return sealLine({ headSha: head, observedAt: at(0), headEventAt: null, headEventEvidence: 'no reviewer auto-runs, so no head event is read',
        fingerprint: '||stub', bots: [], humanWaiting: structuredClone(w) })
    }
    if (label === 'scope:check') {
      // scope_check.py's receipt over the paths the prompt asked it for; opts.lsFiles keeps those it accepts.
      // opts.scopeWait(calls): hold the check, as afterReviewLane holds the CI evidence.
      if (opts.scopeWait) await opts.scopeWait(calls)
      const asked = flagValues(prompt, 'path')
      const ok = opts.lsFiles ? opts.lsFiles(asked) : asked
      return conforms(options.schema, bare({
        accepted: asked.filter(f => ok.includes(f)).map(path => ({ path, kind: 'existing' })),
        refused: asked.filter(f => !ok.includes(f)).map(path => ({ path, why: 'exists but is not tracked' })),
      }), label)
    }
    // Unless opts.scope says otherwise, the scope step names the file each review note cites, as reading the code would.
    if (label.startsWith('scope:')) return { files: opts.scope ?? [...String(prompt).matchAll(/^- (?:\[[^\]]*\] )?(\S+):\d+ \[/gm)].map(m => m[1]) }
    if (label.startsWith('fix:')) {
      // opts.fix overrides every writer's result; a function shapes it per label
      // (and may delay, to finish writers out of order); null is a dead writer.
      const over = typeof opts.fix === 'function' ? await opts.fix(label) : opts.fix
      if (over === null) return null
      if (over && over.buildOk === false) brokenWriter = true
      return {
        item: label.slice(4), diffstat: `stat:${label.slice(4)}`,
        buildOk: true, board: '', notes: '', rejected: [], ...over,
      }
    }
    if (label.startsWith('replies#') || label.startsWith('resolve#') || label.startsWith('defer#')) {
      // opts.posting(label) null is a dead posting agent; it may be async, to hold a post until another lane has acted.
      if (opts.posting === null || (typeof opts.posting === 'function' && await opts.posting(label) === null)) return null
      // reply.py --replay-only: the receipt an earlier run saved there, else its error; it never posts.
      if (/ --replay-only`/.test(String(prompt))) {
        const path = String(prompt).match(/--receipt '([^']+)'/)[1]
        return receiptFiles.has(path) ? receiptFiles.get(path) : { error: `no receipt saved at ${path}: nothing was run`, receipts: [] }
      }
      // The script's receipts, one per manifest entry, echoing each body's
      // digest: posted, read back and resolved unless a case says the batch
      // failed (dropDoneIds), a reply landed with the wrong body (wrongBody),
      // one of ours was already there in other words (alreadyThere),
      // its read-back was unavailable (unreadable), the POST's response was
      // lost (lost), the agent invented an id (strayDoneIds), the id is on
      // none of the PR's id spaces (noTarget), it names a review body
      // (reviewBody) or the receipts are reshaped (receipts).
      const entries = stagedOf(prompt).replies
      // reply.py's error line before anything is posted (replyError), as the relay is told to return it.
      const scriptError = opts.replyError && opts.replyError(label)
      if (scriptError) return conforms(options.schema, { ...(typeof scriptError === 'string' ? { error: scriptError } : scriptError), receipts: [] }, label)
      const failed = opts.dropDoneIds && opts.dropDoneIds(label)
      const receipt = ({ commentId, digest }) => failed
        ? { commentId, kind: 'review', replyId: null, digest, sent: false, posted: false, verified: false, resolved: null, error: 'posting failed' }
        : opts.noTarget && opts.noTarget(commentId)
          ? { commentId, kind: 'none', replyId: null, digest, sent: false, posted: false, verified: false, resolved: null, error: `comment ${commentId} is not on PR #7` }
        : opts.reviewBody && opts.reviewBody(commentId)
          ? { commentId, kind: 'review-body', replyId: 500 + commentId, digest, sent: true, posted: true, verified: true, resolved: null, error: null }
        : opts.lost && opts.lost(commentId)
          // lost: true, or the error text the posting failed with
          ? { commentId, kind: 'review', replyId: null, digest, sent: true, posted: false, verified: false, resolved: null, error: typeof opts.lost(commentId) === 'string' ? opts.lost(commentId) : 'connection reset' }
          : opts.wrongBody && opts.wrongBody(commentId)
            ? { commentId, kind: 'review', replyId: 500 + commentId, digest, sent: true, posted: true, verified: false, resolved: null, error: 'read-back mismatch on body' }
          : opts.alreadyThere && opts.alreadyThere(commentId)
            ? { commentId, kind: 'review', replyId: 500 + commentId, digest, sent: false, posted: false, verified: false, resolved: null, error: `reply ${500 + commentId} of ours is already on this comment in other words; the caller reconciles it` }
            : opts.unreadable && opts.unreadable(commentId)
              ? { commentId, kind: 'review', replyId: 500 + commentId, digest, sent: true, posted: true, verified: null, resolved: null, error: 'read-back unavailable: HTTP 502' }
              : { commentId, kind: 'review', replyId: 500 + commentId, digest, sent: true, posted: true, verified: true, resolved: true, error: null }
      const path = String(prompt).match(/--receipt '([^']+)'/)?.[1]
      if (path && receiptFiles.has(path)) return receiptFiles.get(path)
      const receipts = [...entries.map(receipt), ...(opts.strayDoneIds || []).map(id => receipt({ commentId: id, digest: 'deadbeef' }))]
        .map(r => opts.rerunReuses && r.posted && replied.has(r.commentId) ? { ...r, sent: false, posted: false } : r)
      for (const r of receipts) if (r.posted) replied.add(r.commentId)
      const line = { receipts: printed(opts.receipts ? opts.receipts(receipts, label) : receipts) }
      if (path) receiptFiles.set(path, line)
      return line
    }
    if (label.startsWith('hooks#')) {
      if (opts.hooks === null) return null // a dead hook agent
      // hooks.py --job's line: running for the first opts.hooksRunning waits, then the finished runs and their evidence.
      if (hookWaits++ < (opts.hooksRunning ?? 0)) return { state: 'running', revision: head, elapsed: 540 * hookWaits }
      // The tree as the hooks find it: exactly the owned paths, modified. A case
      // that wants a hook to regenerate something overrides `after`.
      const owned = hookQuoted(prompt)
      const status = owned.map(f => ` M ${f}`)
      const snap = owned.map(f => `644 ${blobOf(f)} ${f}`)
      const base = { state: 'done', revision: head, evidence: `${jobOf(prompt)}/evidence.json`, covers: ['lint'],
        ran: true, passed: true, modifiedBy: [], failed: [], baselineFailed: [], notRerun: [], before: status, after: status, snapshotBefore: snap, snapshotAfter: snap }
      const line = { ...base, ...(typeof opts.hooks === 'function' ? opts.hooks(base, label) : opts.hooks) }
      for (const k of Object.keys(line)) if (line[k] === undefined) delete line[k] // a member the script left out
      return line
    }
    if (label.startsWith('commit#')) {
      if (opts.commit === null) return null // a dead commit agent
      // What the committer staged, remembered so the read-back agent can report
      // it. A distinct SHA per commit, as a real one is: the audit rejects a
      // commit whose SHA equals its parent, so reusing one would fail in cycle 2.
      staged = pathLine(prompt)
      made = shaFor(++commits)
      const line = { committed: true, detail: 'committed', ...opts.commit }
      // commits.py's --receipt file: the line, bound to the request, the parent and the scope.
      const [, file, request] = String(prompt).match(/ --receipt '([^']*)' --request '([^']*)' /)
      if (!line.error) commitReceipts.set(file, { request, parent: head, scope: staged, ...line, sha: line.committed ? made : '' })
      return line
    }
    if (label.startsWith('receipt:commit#')) {
      if (opts.commitReceipt === null) return null
      const [, file, request, parent] = String(prompt).match(/commits\.py receipt '([^']*)' --request '([^']*)' --parent ([0-9a-f]{40}) /)
      const saved = commitReceipts.get(file)
      if (!saved) return { error: `no receipt at ${file}: the commit script saved none` }
      if (saved.request !== request || saved.parent !== parent) return { error: `receipt ${file} is for another request` }
      return { ...saved, ...opts.commitReceipt }
    }
    if (label.startsWith('audit#')) {
      if (opts.audit === null) return null // a dead read-back agent
      // ls-tree of the commit: what the stub committed is what the tree held.
      const entries = staged.map(f => `100644 blob ${blobOf(f)}\t${f}`)
      // Before any commit, HEAD is where the run started.
      const parent = prompt.match(/head --parent ([0-9a-f]{40})/)[1]
      return { parent, scope: auditScope(prompt), sha: commits ? made : head, entries, refusal: '', ...opts.audit }
    }
    if (label.startsWith('push#')) {
      // push.py's receipt; the workflow supplies committed and sha.
      if (opts.push === null) return receiptOf(head, undefined, 'push rejected', false)
      const push = conforms(options.schema, { ...receiptOf(made, undefined, 'pushed to claude/foo'), ...opts.push }, label)
      if (push.pushed) head = made // the pushed commit is where the checkout now sits
      return push
    }
    if (label.startsWith('challenge#')) {
      assert.equal(options.agentType, 'finding-verifier')
      // Fixtures say upheld true/false for justified/valid; unknown is spelled out.
      const tri = (c) => c && Array.isArray(c.verdicts)
        ? { verdicts: c.verdicts.map(({ upheld, ...v }) => upheld === undefined ? v : { ...v, verdict: upheld ? 'justified' : 'valid' }) } : c
      if (opts.challengePerCycle) return tri(opts.challengePerCycle())
      if (!('challenge' in opts)) {
        // default: uphold every submitted dismissal; leave a reversal to valid unsettled
        const submitted = JSON.parse(String(prompt).match(/Findings: (\[.*\])\.$/s)[1])
        return { verdicts: submitted.map(x => x.verdict === 'valid' ? { id: x.id, verdict: 'unknown', reason: 'cannot tell' } : { id: x.id, verdict: 'justified', reason: 'stands' }) }
      }
      if (typeof opts.challenge === 'function') {
        const submitted = JSON.parse(String(prompt).match(/Findings: (\[.*\])\.$/s)[1])
        return conforms(options.schema, { verdicts: submitted.map(x => ({ id: x.id, ...opts.challenge(x) })) }, label)
      }
      return opts.challenge === null ? null : tri(structuredClone(opts.challenge))
    }
    if (label.startsWith('check:')) {
      assert.equal(options.agentType, 'finding-verifier')
      // opts.verify is every group's verdict, a function of the label for one per
      // group, or null for a dead verifier.
      if ('verify' in opts && opts.verify === null) return null
      if (typeof opts.verify === 'function') return opts.verify(label)
      return structuredClone(opts.verify ?? { addresses: true, reason: 'verified' })
    }
    if (label.startsWith('reserved#')) {
      assert.equal(options.agentType, 'finding-verifier')
      // opts.inReserved(findingId): whether its fix changes a caller-reserved area, false by default; null a verifier that cannot tell.
      // opts.reservedVerdicts(ids) the whole list.
      const ids = JSON.parse(String(prompt).match(/\nFindings: (\[.*\])$/s)[1]).map(x => x.findingId)
      return conforms(options.schema, { verdicts: opts.reservedVerdicts ? opts.reservedVerdicts(ids)
        : ids.map(findingId => ({ findingId, reserved: opts.inReserved ? opts.inReserved(findingId) : false, reason: 'stub reading' })) }, label)
    }
    if (label.startsWith('topic#')) {
      assert.equal(options.agentType, 'finding-verifier')
      // opts.topic(pairId) is whether the topic's issue covers the finding, '<findingId>@<topic>', false by default; opts.topicVerdicts(ids) the whole list.
      const ids = trailingList(prompt).map(x => x.findingId)
      return conforms(options.schema, { verdicts: opts.topicVerdicts ? opts.topicVerdicts(ids)
        : ids.map(findingId => ({ findingId, covers: opts.topic ? opts.topic(findingId) : false, reason: 'stub topic read' })) }, label)
    }
    if (label.startsWith('reuse#')) {
      if (opts.reuse === null) return null
      const scriptError = opts.replyError && opts.replyError(label)
      if (scriptError) return conforms(options.schema, { error: scriptError, receipts: [] }, label)
      const { reuses } = stagedOf(prompt)
      return conforms(options.schema, { receipts: printed(reuses.map(u => ({
        commentId: u.commentId, kind: 'review', replyId: u.replyId, digest: u.bodyDigest,
        sent: false, posted: false, verified: true, resolved: true, error: null,
        ...(opts.reuse ? opts.reuse(u.commentId) : {}),
      }))) }, label)
    }
    if (label.startsWith('sonar#')) {
      // sonar.py's sealed line: every item marked unless opts.sonar(items, label) answers otherwise, one this
      // launch marked found resolved by a rerun; a --receipt path its first run saved replays that run's line.
      const path = String(prompt).match(/--receipt '([^']+)'/)?.[1]
      if (path && receiptFiles.has(path)) return receiptFiles.get(path)
      const items = stagedOf(prompt).items
      const answer = typeof opts.sonar === 'function' ? opts.sonar(items, label)
        : { results: items.map(x => ({ commentId: x.commentId, issue: `K${x.commentId}`,
          ...sonarMarked.has(x.commentId) ? { outcome: 'resolved', detail: 'RESOLVED FALSE-POSITIVE' } : { outcome: 'marked', detail: 'false positive' } })) }
      if (answer === null) return null
      for (const x of answer.results || []) if (x.outcome === 'marked') sonarMarked.add(x.commentId)
      const line = conforms(options.schema, answer.error ? answer : sealLine(answer), label)
      if (path && !answer.error) receiptFiles.set(path, line)
      return line
    }
    if (label.startsWith('crtrigger#')) {
      // coderabbit_trigger.py's line: the box ticked unless opts.crTrigger(label) answers otherwise, finished when the
      // validator last observed unless it says when; null is a dead relay.
      const answer = typeof opts.crTrigger === 'function' ? opts.crTrigger(label, observed) : 'crTrigger' in opts ? opts.crTrigger : { outcome: 'ticked', detail: 'comment 5', commentId: 5 }
      return answer === null ? null : conforms(options.schema, { at: answer.error ? '' : observed, ...structuredClone(answer) }, label)
    }
    if (label.startsWith('greptile#')) {
      // greptile_trigger.py's line: requested unless opts.gTrigger(label) answers otherwise, finished when the validator last observed.
      const answer = typeof opts.gTrigger === 'function' ? opts.gTrigger(label) : 'gTrigger' in opts ? opts.gTrigger : { outcome: 'requested', detail: 'comment 7', commentId: 7 }
      return answer === null ? null : conforms(options.schema, { at: answer.error ? '' : observed, ...structuredClone(answer) }, label)
    }
    if (label.startsWith('cirecover#')) {
      // ci_recover.py's line: no queued run on the head unless opts.ciRecover(label) answers otherwise; null is a dead relay.
      const answer = typeof opts.ciRecover === 'function' ? opts.ciRecover(label) : 'ciRecover' in opts ? opts.ciRecover
        : { outcome: 'none', detail: 'no queued run on the head', runs: [] }
      return answer === null ? null : conforms(options.schema, { at: answer.error ? '' : observed, runs: [], ...structuredClone(answer) }, label)
    }
    if (label.startsWith('crqueue#')) {
      // coderabbit_trigger.py --request's line ahead of the deadline: the wait registered and the turn its --not-before, unless
      // opts.crQueue(label) answers otherwise.
      const again = prompt.match(/ --not-before '([^']+)'/)[1]
      const answer = typeof opts.crQueue === 'function' ? opts.crQueue(label, observed) : 'crQueue' in opts ? opts.crQueue
        : { outcome: 'notDue', detail: 'Review rate limited', retryAt: null, again }
      return answer === null ? null : conforms(options.schema, { at: answer.error ? '' : observed, ...structuredClone(answer) }, label)
    }
    if (label.startsWith('crleave#')) {
      // coderabbit_trigger.py --request --register's line on a head with nothing left to ask.
      const answer = 'crLeave' in opts ? opts.crLeave : { outcome: 'notLimited', detail: 'reviewed', retryAt: null }
      return answer === null ? null : conforms(options.schema, { at: observed ?? at(0), ...answer }, label)
    }
    if (label.startsWith('crrequest#')) {
      // coderabbit_trigger.py --request's line: requested unless opts.crRequest(label) answers otherwise.
      const answer = typeof opts.crRequest === 'function' ? opts.crRequest(label, observed) : 'crRequest' in opts ? opts.crRequest
        : { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null }
      return answer === null ? null : conforms(options.schema, { at: answer.error ? '' : observed, ...structuredClone(answer) }, label)
    }
    if (label.startsWith('build:resolve#')) {
      // The repository's build for the batch, resolved when the caller named none.
      const plan = typeof opts.buildPlan === 'function' ? opts.buildPlan(label) : opts.buildPlan
      if (plan === null) return null
      return conforms(options.schema, { command: 'make -C <BUILD> all', setup: null, requires: [], contract: ['AGENTS.md'], reason: 'stub contract', error: null, families: [], familyList: null, ...plan }, label)
    }
    if (label.startsWith('build#')) {
      // build.py --job's line: running for the first opts.buildRunning waits, then the receipt: the build fails when a
      // writer's did; opts.candidate reshapes it, null is a dead agent.
      if (buildWaits++ < (opts.buildRunning ?? 0)) return { state: 'running', revision: head, elapsed: 540 * buildWaits }
      const over = opts.candidate
      const exit = brokenWriter ? 1 : 0
      brokenWriter = false
      if (over === null) return null
      const asked = (flag) => flagValues(prompt, flag)
      const baseSha = asked('base-sha')[0] ?? null
      const base = baseSha && MERGE_BASE
      return conforms(options.schema, bare({
        state: 'done', revision: head, snapshot: 'snap', snapshotAfter: 'snap',
        command: asked('command')[0].replaceAll('<BUILD>', '/tmp/b').replaceAll('<BASE>', base ?? '<BASE>'), baseSha, base, setup: asked('setup')[0] ?? '', requires: asked('require'),
        ...(asked('require-path').length ? { requirePaths: asked('require-path') } : {}), stage: 'build',
        buildDir: '/tmp/b', exit,
        log: '/tmp/candidate.log', retained: [],
        ...(typeof over === 'function' ? over(label, String(prompt)) : over),
      }), label)
    }
    if (label.startsWith('compat#')) {
      assert.equal(options.agentType, 'finding-verifier')
      // opts.compat is every check's verdict, a function of the label for one per
      // check, or null for a dead verifier.
      const over = typeof opts.compat === 'function' ? opts.compat(label) : opts.compat
      if (over === null) return null
      return conforms(options.schema, structuredClone(over ?? { compatible: true, evidence: 'no consumer relies on it' }), label)
    }
    throw new Error(`unstubbed agent label ${label}`)
  }
  // Match the host: a thrown thunk or stage settles its slot to null, in place,
  // and the rest of the batch still lands.
  const settle = (ps) => Promise.allSettled(ps).then(rs => rs.map(r => r.status === 'fulfilled' ? r.value : null))
  const pipeline = (items, first, second) =>
    settle(items.map(async item => second(await first(item), item)))
  const parallel = (thunks) => settle(thunks.map(fn => fn()))
  // The script's claim (emit_stub.mjs's claimOf), opts.beforeClaim(label, file) changing its directory first.
  const claim = (label, file) => {
    if (opts.beforeClaim) opts.beforeClaim(label, file)
    return claimOf(file)
  }
  // pr-babysit nests nothing but a data module (emit_stub.mjs's loadModule).
  const workflow = async (ref, a) => {
    if (!ref || typeof ref.scriptPath !== 'string') throw new Error('pr-babysit nests only a data module, by scriptPath')
    loads.push(ref.scriptPath)
    // The runtime's limit on a Workflow script file (Claude Code 2.1.322).
    if (statSync(ref.scriptPath, { throwIfNoEntry: false })?.size > SCRIPT_FILE_MAX) throw new Error(`${ref.scriptPath}: over ${SCRIPT_FILE_MAX} bytes`)
    // A module's value enters this VM across the same boundary a result leaves it by.
    return acrossVm(await loadModule(ref.scriptPath, a, { pipeline, parallel, log: (m) => logs.push(String(m)) }))
  }

  // nap()'s real delay is minutes; fire it immediately and record where in the
  // log stream it happened.
  const realTimeout = globalThis.setTimeout
  globalThis.setTimeout = (fn, ms) => { napPoints.push(logs.length); napMs.push(ms); realTimeout(fn, 0); return 0 }
  try {
    const fn = new AsyncFunction(
      'args', 'agent', 'pipeline', 'parallel', 'phase', 'log', 'workflow', 'budget',
      ...ABSENT, opts.body ?? body)
    const result = await fn(
      opts.rawArgs ?? { pr: 3888, maxCycles: 1, autoPush: true, reviewers: ['coderabbit'], ...opts.args },
      // A call opts.resume journaled for this place answers from the journal, as the runtime's resume does for
      // the unchanged prefix. Else a relay of a script (its command names AGENTRC_EMIT) answers through the file:
      // each stub answers as its script before facts.py seals the line (no seal on an error line), opts.garble(label,
      // line) is what the script wrote instead (null: the relay died before it wrote), and the line lands in that
      // file as lib/seal.py's emit writes it. The script claims the file (empty) before it runs anything, refusing as
      // lib/seal.py's claim does, and a death before the line leaves the claim empty. The relay answers its exit, or null when
      // opts.lostAnswer(label) says it died after its script wrote. The journal keeps the calls in the order they were
      // made, as the runtime's does.
      async (prompt, options) => {
        const at = journal.length
        const cached = opts.resume && live === at && opts.resume[at]
        if (cached && cached.prompt === String(prompt) && cached.label === options.label) {
          live++
          journal.push(cached)
          if (cached.threw) throw new Error(cached.threw)
          return structuredClone(cached.answer)
        }
        const entry = { label: options.label, prompt: String(prompt) }
        journal.push(entry)
        const file = emitOf(prompt)
        let answer
        try {
          const [, stageFile, claimFile] = String(prompt).match(/ stage '[^']+' [0-9a-f]{8} --from-transcript --line '([^']+)' --claimed '([^']+)'[ ;]/) ?? []
          if (stageFile) assert.equal(claimFile, file, 'the stage asks after the script\'s own file')
          // facts.py stage --claimed: whether an earlier attempt's script claimed its file, as the stage found it.
          const claimed = stageFile ? existsSync(file) : undefined
          // opts.stageError(label): facts.py stage refused the payload, writing that error as its own line; the script never ran.
          const refusal = stageFile && opts.stageError && opts.stageError(options.label)
          const record = () => calls.push({ label: options.label, prompt: String(prompt), agentType: options.agentType, phase: options.phase, schema: options.schema, model: options.model })
          // The command's order: facts.py stage writes its own line, rewritten on every run, before the script claims its file.
          if (stageFile && !refusal) writeFileSync(stageFile, moduleOf(stageFile, { staged: PAYLOAD_LINE.exec(String(prompt))[1], claimed }))
          if (file === undefined) answer = await agent(prompt, options)
          else if (refusal) {
            record()
            writeFileSync(stageFile, moduleOf(stageFile, { error: refusal, claimed }))
            answer = { exit: 2, error: 'the stage failed' }
          } else if (stageFile && opts.stageClaims && opts.stageClaims(options.label)) {
            // opts.stageClaims(label): the stage ran under the script's AGENTRC_EMIT and claimed the script's file for its own
            // result; the script, refused that file, ran nothing (#619). opts.lostAnswer(label) loses the relay's answer.
            record()
            writeFileSync(file, moduleOf(file, { staged: PAYLOAD_LINE.exec(String(prompt))[1] }))
            answer = opts.lostAnswer && opts.lostAnswer(options.label) ? null : { exit: 3, error: `AGENTRC_EMIT ${file}: File exists: nothing was run` }
          } else if (stageFile && opts.cutAfterStage && opts.cutAfterStage(options.label)) {
            // opts.cutAfterStage(label): the command was cut short once its stage had run, before its script claimed its file.
            record()
            entry.answer = null
            return null
          } else if ((answer = claim(options.label, file)) === undefined) {
            const line = await agent(prompt, { ...options, schema: null })
            const sealed = !line || 'seal' in line || line.error ? line : sealLine(line)
            const wrote = opts.garble ? opts.garble(options.label, sealed) : sealed
            if (!wrote) answer = null
            // opts.killedAfter(label): the script was killed after its work, before its line; the relay lives to say so.
            else if (opts.killedAfter && opts.killedAfter(options.label)) answer = { exit: 137 }
            else {
              // opts.typedAs(label, file): the relay typed the file's path another way, the script's self-name for it.
              writeFileSync(file, moduleOf(opts.typedAs ? opts.typedAs(options.label, file) : file, wrote))
              answer = opts.lostAnswer && opts.lostAnswer(options.label) ? null : { exit: wrote.error ? 2 : 0 }
            }
          }
        } catch (e) {
          entry.threw = e.message
          throw e
        }
        entry.answer = structuredClone(answer)
        return answer
      }, pipeline, parallel, () => {}, (m) => {
        logs.push(String(m))
        // opts.throwOnLog: a workflow step that throws, outside every relay's catch.
        if (opts.throwOnLog && opts.throwOnLog.test(String(m))) throw new Error(`injected at: ${m}`)
      }, workflow, null,
      ...ABSENT.map(() => undefined))
    // Outside the stub: the workflow catches relay exceptions, including a failed assertion inside one.
    for (const { label, prompt } of journal) assert.doesNotMatch(prompt, /<AGENTRC_|<that file>/, `${label}: no placeholder reaches an agent (#510)`)
    for (const { label, prompt } of calls.filter(c => c.label.startsWith('crrequest#'))) {
      for (const [, value] of prompt.matchAll(/ --not-before ([^\s`]+)/g)) {
        assert.match(value.replace(/^'(.*)'$/, '$1'), /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/, `${label}: coderabbit_trigger.py's ISO contract`)
      }
    }
    const crossed = acrossVm(result)
    returned = true
    return { result: crossed, logs, labels: calls.map(c => c.label), calls, napPoints, napMs, journal, loads, emitDir: emit.made, emitRoot: emit.root }
  } finally {
    globalThis.setTimeout = realTimeout
    emit.cleanup(!returned)
  }
}

// One macrotask: lets every agent stub that is ready settle.
const tick = () => new Promise(r => setTimeout(r, 0))
const summaries = (logs) => logs.filter(l => l.startsWith('cycle ') && l.includes(' summary '))
// Split on the padded delimiter, not on a bare pipe: an escaped `\|` inside a
// cell must stay part of that cell.
const rowsOf = (summary) => summary.split('\n').slice(3)
  .map(l => l.replace(/^\| /, '').replace(/ \|$/, '').split(' | ').map(c => c.trim()))
// GFM's own row rule: a backslash escapes the next character, so only an
// unescaped pipe splits cells. Applying it is the only way to prove a claim
// carrying `\|` renders inside one cell instead of spilling into extra columns.
const gfmCells = (row) => {
  const cells = ['']
  for (let i = 0; i < row.length; i++) {
    if (row[i] === '\\') cells[cells.length - 1] += row[++i] ?? ''
    else if (row[i] === '|') cells.push('')
    else cells[cells.length - 1] += row[i]
  }
  return cells.slice(1, -1).map(c => c.trim()) // the framing pipes leave an empty cell at each end
}

// node:test is free to run a file's tests concurrently, and run() swaps the
// global setTimeout for the length of one workflow run — two live runs would
// restore each other's timer and lose the nap ordering asserted below. Chaining
// each test onto the previous one keeps exactly one run() in flight.
let queue = Promise.resolve()
const test = (name, fn) => nodeTest(name, () => (queue = queue.then(fn, fn)))

test('meta names the three phases the workflow dispatches into', async () => {
  const { calls } = await run({ reviews: oneValid })
  assert.equal(globalThis.__meta.name, 'pr-babysit')
  assert.deepEqual(globalThis.__meta.phases.map(p => p.title), ['Triage', 'Fix', 'Push'])
  const titles = new Set(globalThis.__meta.phases.map(p => p.title))
  for (const c of calls) assert.ok(titles.has(c.phase), `${c.label} ran in phase ${c.phase}`)
})

// Every argument refusal: [args, or the raw JSON text a caller passed, message]. Each throws before anything is dispatched.
test('a malformed or unknown argument throws before any agent runs', async () => {
  const state = adoptionState({ protected: '^test/hil/' })
  const F = 'test/hil/local.json'
  const STATE_REF = { outputFile: '/tmp/w.output', digest: '0123abcd' }
  const PLAIN = /must be an array of plain repository-relative paths/
  const SHAPE = /adoptReviewedProtected must be an array of \{ sha: full 40-hex commit SHA, paths: plain repository-relative paths \}/
  const settled = { commentId: 1, commentDigest: 'd1', replyId: 2, bodyDigest: 'ab', headSha: SHA }
  const ON = { autoPush: true, maxCycles: 4, yieldOnChange: true }
  for (const [args, expected] of [
    [{ pr: undefined }, /args must be/],
    ['{"pr": 3888, "state": {"version": 3', /args is not valid JSON \(.+\); pass an object/],
    ['{"pr": 0}', /args must be/], // valid JSON still gets the shape check
    [{ pr: 0 }, /args must be/],
    [{ pr: -3 }, /positive integer/],
    [{ pr: 'abc' }, /positive integer/],
    [{ maxCycles: 0 }, /maxCycles must be/],
    [{ coderabbitWaitHours: 0 }, /coderabbitWaitHours must be an integer >= 1/],
    [{ coderabbitWaitHours: 1.5 }, /coderabbitWaitHours must be an integer >= 1/],
    [{ coderabbitWaitHours: '6' }, /coderabbitWaitHours must be an integer >= 1/],
    [{ ciWait: 0 }, /ciWait must be a positive integer/],
    [{ ciWait: 1.5 }, /ciWait must be a positive integer/],
    [{ lane: 'review' }, /lane must be 'both' or 'reviews'/],
    [{ lane: 'ci', yieldAfterCycle: true }, /lane must be 'both' or 'reviews'/],
    [{ lane: 'reviews' }, /needs yieldAfterCycle/],
    [{ ...ON, lane: 'reviews' }, /needs yieldAfterCycle/],
    [{ ...ON, yieldAfterCycle: true }, /two ways to pause/],
    [{ reviewers: ['coderabbit', 'gpt'] }, /unknown reviewer\(s\) \["gpt"\]/],
    [{ reviewers: ['codex'] }, /unknown reviewer\(s\) \["codex"\]/],
    [{ reviewers: ['coderabbit', 'claude'] }, /unknown reviewer\(s\) \["claude"\]/], // claude is no longer a reviewer
    [{ reviewers: 'coderabbit' }, /reviewers must be an array of copilot, coderabbit, greptile, code-scanning; \[\] runs no review lane/],
    [{ reviewers: [4] }, /unknown reviewer/],
    [{ reviewers: ['coderabbit'], autoRun: ['greptile'] }, /autoRun must be a subset of reviewers \["coderabbit"\]/],
    [{ reviewers: ['coderabbit'], autoRun: 'coderabbit' }, /autoRun must be a subset/],
    [{ reviewers: ['coderabbit', 'code-scanning'], autoRun: ['coderabbit', ' Code-Scanning'] }, /autoRun must be a subset of reviewers \["coderabbit","code-scanning"\] without copilot, code-scanning/],
    [{ reviewers: ['copilot'], autoRun: ['copilot'] }, /autoRun must be a subset of reviewers \["copilot"\] without copilot, code-scanning/],
    [{ protected: '^test/hil/(' }, /protected is not a valid regex/],
    [{ protected: '   ' }, /non-empty regex string/],
    [{ protected: 7 }, /non-empty regex string/],
    [{ protected: ['^a/', ''] }, /non-empty regex string/],
    [{ protected: ['^a/', '('] }, /protected is not a valid regex/],
    ...[{}, 7, [{ key: 'x', cells: ['a'], rig: 'r', reason: 'y' }], [{ key: '0'.repeat(16), cells: [], rig: 'r', reason: 'y' }],
      [{ key: '0'.repeat(16), cells: ['a'], reason: 'y' }], [{ key: '0'.repeat(16), cells: [1], rig: 'r', reason: 'y' }],
      [{ key: '0'.repeat(16), cells: ['a'], rig: ' ', reason: 'y' }], [{ key: '0'.repeat(16), cells: ['a'], rig: 'r', reason: 'y', scope: 's' }],
      [1, 2].map(() => ({ key: '0'.repeat(16), cells: ['a'], rig: 'r', reason: 'y' }))].map(skippedFailures => [{ skippedFailures }, /skippedFailures must be \[/]),
    [{ skippedFailures: [{ key: '0'.repeat(16), cells: ['a'], rig: 'r', reason: 'y' }], acceptedFailures: [{ key: '0'.repeat(16), reason: 'r', scope: 's' }] },
      /skipped and accepted/],
    [{ generated: ['^a/'] }, /generated must be a non-empty regex string/],
    [{ generated: '^hw/bsp/(' }, /generated is not a valid regex/],
    [{ generated: '' }, /generated must be a non-empty regex string/],
    // #638: each a NAME: value hooks.py's --env takes
    ...['A=b', ['A=b'], { '1A': 'x' }, { 'A B': 'x' }, { A: 1 }, { A: 'x\ny' }, { SKIP: 'x' }, { GIT_DIR: 'x' }, { AGENTRC_EMIT: 'x' }, { AGENTRC_STDIN: 'x' }, { A: 'x', a: 'y' }]
      .map(hooksEnv => [{ hooksEnv }, /hooksEnv must be \{ NAME: value \}/]),
    [{ autoPush: false, markSonar: true }, /markSonar publishes to SonarCloud: it needs autoPush/],
    // #311
    [{ repository: PICO }, /unknown argument\(s\) \["repository"\]: pr-babysit takes only pr, repo, python, shell, reviewers/],
    [{ repo: 'adafruit' }, /repo must be OWNER\/NAME/],
    [{ repo: `${PICO}/x` }, /repo must be OWNER\/NAME/],
    [{ repo: 7 }, /repo must be OWNER\/NAME/],
    ...[[byKey({ key: 'abc' })], [byKey({ key: PVS_KEY.toUpperCase() })], [byKey({ cell: null })], [byKey({ reason: ' ' })], [byKey({ scope: ' ' })],
      [byKey(), byKey()], [longForm()], [{ ...longForm(), key: PVS_KEY }]].map(acceptedFailures => [{ acceptedFailures }, /acceptedFailures must be/]),
    ...[{}, [{ ...settled, headSha: 'abc' }], [{ ...settled, replyId: 0 }], [{ ...settled, bodyDigest: '' }], [settled, { ...settled, replyId: 3 }]]
      .map(replySettlements => [{ replySettlements }, /replySettlements must be/]),
    ...['1#1', [{ ...deferral(), findingId: '1' }], [deferral({ issueUrl: 'https://github.com/o/r/pull/3' })], [deferral({ issueUrl: null })], [deferral({ issueUrl: [ISSUE] })],
      [{ issueUrl: ISSUE, reason: ' ' }], [{ issueUrl: ISSUE }], [{ issueUrl: ISSUE, reason: 'r' }, { issueUrl: ISSUE, reason: 's' }], [{ findingId: '1#1', issueUrl: ISSUE, reason: 'r' }],
      [deferral({ reason: ' ' })], [deferral({ commentDigest: '' })], [deferral(), deferral()]].map(deferrals => [{ deferrals }, /deferrals must be/]),
    [adoptionArgs(state, { adoptHead: 'not-a-full-sha' }), /adoptHead must be a full 40-hex commit SHA/],
    [{ rebasedHead: FOREIGN }, /rebasedHead/], // no state
    [rebaseArgs(state, { rebasedHead: 'abc' }), /rebasedHead/],
    [rebaseArgs(state, { rebasedHead: HEAD }), /rebasedHead/], // the state's expected head
    [rebaseArgs(state, { adoptHead: ADOPT }), /rebasedHead/],
    // #97: adoptProtected names distinct plain paths beside an adoptHead.
    [adoptionArgs(state, { adoptProtected: F }), PLAIN],
    [adoptionArgs(state, { adoptProtected: ['./' + F] }), PLAIN],
    [adoptionArgs(state, { adoptProtected: ['../local.json'] }), PLAIN],
    [adoptionArgs(state, { adoptProtected: [''] }), PLAIN],
    [adoptionArgs(state, { adoptProtected: [F, F] }), /names a path twice/],
    [adoptionArgs(state, { adoptProtected: [F], adoptHead: undefined }), /goes with the adoptHead/],
    [{ stateRef: STATE_REF, adoptHead: ADOPT, adoptProtected: ['../x'] }, PLAIN], // before the state loader starts an agent
    // #186: adoptReviewedProtected names full SHAs and distinct plain paths beside an adoptHead.
    ...[{ sha: ADOPT, paths: [F] }, [{ sha: ADOPT.slice(0, 7), paths: [F] }], [{ sha: ADOPT.toUpperCase().replace(/1/g, 'A'), paths: [F] }],
      [{ sha: ADOPT, paths: [] }], [{ sha: ADOPT, paths: F }], [{ sha: ADOPT, paths: ['./' + F] }], [{ sha: ADOPT, paths: ['../x'] }], [{ sha: ADOPT }],
      [{ sha: ADOPT, paths: [F], reason: 'reviewed' }]].map(adoptReviewedProtected => [adoptionArgs(state, { adoptReviewedProtected }), SHAPE]),
    [adoptionArgs(state, { adoptReviewedProtected: [{ sha: ADOPT, paths: [F] }, { sha: ADOPT, paths: ['test/hil/other.json'] }] }), /names a commit twice/],
    [adoptionArgs(state, { adoptReviewedProtected: [{ sha: ADOPT, paths: [F, F] }] }), /names a path twice for one commit/],
    [adoptionArgs(state, { adoptReviewedProtected: [{ sha: ADOPT, paths: [F] }], adoptHead: undefined }), /goes with the adoptHead/],
    [{ stateRef: STATE_REF, adoptHead: ADOPT, adoptReviewedProtected: [{ sha: 'caa7f7f', paths: [F] }] }, SHAPE],
  ]) {
    const trace = []
    await assert.rejects(run({ ...typeof args === 'string' ? { rawArgs: args } : { args }, trace }), expected, JSON.stringify(args))
    assert.deepEqual(trace, [], `nothing may be dispatched before the args are checked: ${JSON.stringify(args)}`)
  }
})

test('reviewer names are normalized, and an empty roster is a legal value, not a typo', async () => {
  const named = await run({ args: { reviewers: ['  CodeRabbit ', 'CopIlot'] } })
  assert.equal(named.result.pass, true)
  const none = await run({ args: { reviewers: [] } })
  assert.equal(none.result.pass, true)
})

test('omitted reviewers default to coderabbit and greptile auto-running, and code-scanning harvested only', async () => {
  for (const reviewers of [undefined, null]) {
    const { calls, result } = await run({ args: { reviewers } })
    assert.equal(result.pass, true)
    const prompt = harvestCall(calls).prompt
    assert.deepEqual(harvestFlags(prompt), [['coderabbit', 'greptile', 'code-scanning'], ['coderabbit', 'greptile']])
    assert.deepEqual(result.state.config.autoRun, ['coderabbit', 'greptile'])
  }
})

test('code-scanning is never waited for, and its findings are fixed like any bot\'s', async () => {
  const alone = await run({ args: { reviewers: ['code-scanning'] } })
  assert.deepEqual(harvestFlags(harvestCall(alone.calls).prompt), [['code-scanning'], []])
  assert.equal(alone.result.pass, true, JSON.stringify(alone.result.reason))
  const { calls, logs } = await run({
    args: { reviewers: ['code-scanning'] },
    reviews: { findings: [finding({ source: 'code-scanning', claim: 'PVS-Studio: a part of conditional expression is always false' })], replies: [], bots: 'reviewed' },
  })
  assert.match(calls.find(c => c.label.startsWith('fix:')).prompt, /\[code-scanning\] PVS-Studio: a part of conditional expression/)
  assert.match(rowsOf(summaries(logs)[0])[0][3], /^fixed \+ pushed/)
})

test('the requested reviewers, normalized, are the ones harvested', async () => {
  const { calls } = await run({ args: { reviewers: ['  CodeRabbit ', 'CopIlot'] } })
  const reviews = harvestCall(calls)
  assert.deepEqual(harvestFlags(reviews.prompt)[0], ['coderabbit', 'copilot'])
  assert.doesNotMatch(reviews.prompt, /greptile/i, 'an unrequested bot must not be harvested')
})

test('the auto-running reviewers are named apart from the harvest list', async () => {
  // Harvest-only Copilot must never become a settlement requirement.
  const split = await run({ args: { reviewers: ['greptile', 'coderabbit', 'copilot'], autoRun: [' CodeRabbit '] } })
  const prompt = harvestCall(split.calls).prompt
  assert.deepEqual(harvestFlags(prompt), [['greptile', 'coderabbit', 'copilot'], ['coderabbit']])
  // Default: everybody harvested; copilot, harvest-only, is not waited for.
  const same = await run({ args: { reviewers: ['greptile', 'coderabbit', 'copilot'] } })
  assert.deepEqual(harvestFlags(harvestCall(same.calls).prompt)[1], ['greptile', 'coderabbit'])
  const nobody = await run({ args: { reviewers: ['copilot'], autoRun: [] } })
  assert.deepEqual(harvestFlags(harvestCall(nobody.calls).prompt)[1], [])
})

test('greptile is harvested and waited for, or harvested only', async () => {
  const waited = await run({ args: { reviewers: [' Greptile '] } })
  assert.deepEqual(harvestFlags(harvestCall(waited.calls).prompt), [['greptile'], ['greptile']])
  assert.deepEqual(waited.result.state.config.autoRun, ['greptile'])
  const harvested = await run({ args: { reviewers: ['greptile'], autoRun: [] } })
  assert.deepEqual(harvestFlags(harvestCall(harvested.calls).prompt), [['greptile'], []])
  assert.equal(harvested.result.pass, true, JSON.stringify(harvested.result.reason))
})

test('the usual launch, copilot and coderabbit, waits for coderabbit only', async () => {
  const { calls, result } = await run({ args: { reviewers: ['copilot', 'coderabbit'] } })
  const reviews = harvestCall(calls)
  assert.deepEqual(harvestFlags(reviews.prompt), [['copilot', 'coderabbit'], ['coderabbit']])
  assert.deepEqual(result.state.config.reviewers, ['copilot', 'coderabbit'])
  assert.deepEqual(result.state.config.autoRun, ['coderabbit'])
  assert.equal(result.pass, true, JSON.stringify(result.reason))
})

test('reviewers: [] runs no review lane, reads only the people\'s comments, and still completes', async () => {
  const { result, labels, logs, calls } = await run({
    args: { reviewers: [] },
    // Would be harvested if the lane ran; the stub is never reached.
    reviews: oneValid,
  })
  assert.equal(labels.some(l => l.startsWith('reviews#')), false, 'nobody to harvest, so nobody is asked')
  assert.match(calls.find(c => c.label === 'humans#1').prompt, /harvest\.py --pr 3888 --repo 'hathach\/tinyusb' --reviewers '' --probe`/, '#591')
  assert.equal(labels.some(l => l.startsWith('fix:')), false)
  assert.ok(logs.some(l => l === 'cycle 1: no reviewers requested — CI lane only'))
  assert.deepEqual(result.rollup.observed, { reviews: false, ci: true }, 'no validator ran, so no review was observed')
  assert.equal(result.pass, true, `a CI-only run must still reach a verdict (got ${result.reason})`)
  assert.deepEqual(result.history[0].reviews, { findings: [], replies: [], bots: [] })
})

test('a script the cached workflow calls and the install lacks stops the launch at preflight (#38)', async () => {
  const error = 'stale workflow definition: ~/.claude/skills/pr-babysit/scripts/build_compare.py missing; reload the workflow (a fresh session) before relaunching'
  const { result, labels } = await run({ preflight: { error } })
  assert.equal(result.reason, 'stale-workflow')
  assert.equal(result.detail, error)
  assert.deepEqual(labels, ['preflight'])
})

test('the preflight pins the checkout without touching it', async () => {
  const { calls, logs } = await run()
  const pre = calls[0]
  assert.equal(pre.label, 'preflight')
  assert.match(pre.prompt, /Editing and committing nothing/)
  assert.ok(pre.prompt.includes('preflight.py --pr 3888 --needs '), pre.prompt)
  const scripts = new Set([...body.matchAll(/agentrcPath\('(skills\/[\w./-]+\.py)'\)/g)].map(m => '"${AGENTRC_DIR:-$HOME/.claude}"/' + m[1]).filter(p => !p.endsWith('/preflight.py')))
  assert.ok(scripts.size >= 10, 'the script constants were found')
  assert.deepEqual([...pre.prompt.matchAll(/ --needs (\S+?)(?=[ `])/g)].map(m => m[1]).sort(), [...scripts].sort(), 'every script the workflow calls is checked')
  assert.ok(logs.some(l =>
    l === 'preflight: hathach/tinyusb claude/foo@0f1e2d3 tracking origin, clean'))
})

// #311: a fork-of-a-fork checkout made gh read PR 9 in the wrong repository, and a `repo` argument was ignored.
const PICO = 'adafruit/Pico-PIO-USB'
const picoPin = { repo: PICO, prUrl: `https://github.com/${PICO}/pull/3888` }
// The scripts that call gh, as a prompt runs them: each must name the PR's repository.
const GH_SCRIPT = /(?:harvest|push|sonar|coderabbit_trigger|greptile_trigger|reply|collect)\.py|preflight\.py --(?:pr|state)/

test('the repo named is the one every gh-calling script is run against (#311)', async () => {
  const reviews = { findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const named = await run({ reviews, scope: ['src/a.c'], args: { repo: PICO, autoPush: true, maxCycles: 2 }, preflight: picoPin })
  assert.ok(named.calls[0].prompt.includes(`--repo '${PICO}'\``), named.calls[0].prompt)
  const gh = named.calls.filter(c => GH_SCRIPT.test(c.prompt))
  assert.ok(['reviews:harvest#1', 'replies#1', 'push#1-review', 'ci:collect#1.1', 'prstate#1-replies'].every(l => gh.some(c => c.label === l)), gh.map(c => c.label).join(', '))
  for (const c of gh) assert.ok(c.prompt.includes(`--repo '${PICO}'`), `${c.label}: ${c.prompt}`)
  // Omitted, the repository preflight found the checkout naming is the one every later call names.
  const found = await run({ reviews, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 2 }, preflight: picoPin })
  assert.doesNotMatch(found.calls[0].prompt, /--repo/)
  for (const c of found.calls.filter(c => GH_SCRIPT.test(c.prompt)).slice(1)) assert.ok(c.prompt.includes(`--repo '${PICO}'`), `${c.label}: ${c.prompt}`)
  const judged = await run({ ...redWith({ check: 'build', firstError: 'error: x', files: [] }), args: { repo: PICO }, preflight: picoPin })
  assert.match(judged.calls.find(c => c.label === 'ci:judge#1').prompt, /Judge the failing CI checks of PR #3888 of adafruit\/Pico-PIO-USB at head/)
})

test('a pin of another repository than the one named or read stops at preflight (#311)', async () => {
  for (const [args, preflight, detail] of [
    // The same PR number in another repository: what an unpinned gh read in a fork-of-a-fork checkout.
    [{ repo: PICO }, { repo: PICO, prUrl: 'https://github.com/sekigon-gonnoc/Pico-PIO-USB/pull/3888' },
      'adafruit/Pico-PIO-USB read PR #3888 as https://github.com/sekigon-gonnoc/Pico-PIO-USB/pull/3888'],
    [{ repo: PICO }, { repo: 'sekigon-gonnoc/Pico-PIO-USB', prUrl: 'https://github.com/sekigon-gonnoc/Pico-PIO-USB/pull/3888' },
      'the pin is of sekigon-gonnoc/Pico-PIO-USB, not adafruit/Pico-PIO-USB'],
    [{}, { prUrl: `https://github.com/${PICO}/pull/3888` }, `hathach/tinyusb read PR #3888 as https://github.com/${PICO}/pull/3888`],
    [{}, { ...picoPin, prUrl: `https://github.com/${PICO}/pull/38` }, `${PICO} read PR #3888 as https://github.com/${PICO}/pull/38`],
    [{}, { repo: '' }, 'the pin names no repository OWNER/NAME ("")'],
  ]) {
    const { result, labels } = await run({ reviews: oneValid, args, preflight })
    assert.deepEqual([result.reason, result.detail], ['preflight-failed', detail])
    assert.deepEqual(labels, ['preflight'])
  }
  // Case is no other repository.
  const cased = await run({ args: { repo: 'ADAFRUIT/pico-pio-usb' }, preflight: picoPin })
  assert.equal(cased.result.pass, true, cased.result.reason)
})

test('a resumed launch names its state\'s repository, and refuses another (#311)', async () => {
  const state = adoptionState()
  const trace = []
  await assert.rejects(run({ args: adoptionArgs(state, { adoptHead: undefined, repo: PICO }), trace }),
    /repo adafruit\/Pico-PIO-USB is not the state's hathach\/tinyusb: a state continues only the PR it pinned/)
  assert.deepEqual(trace, [])
  const resumed = await run({ args: adoptionArgs(state, { adoptHead: undefined }) })
  assert.ok(resumed.calls[0].prompt.includes("--repo 'hathach/tinyusb'`"), resumed.calls[0].prompt)
  const cased = await run({ args: adoptionArgs(state, { adoptHead: undefined, repo: 'HATHACH/TinyUSB' }) })
  assert.ok(cased.calls[0].prompt.includes("--repo 'HATHACH/TinyUSB'`"), cased.calls[0].prompt)
})

// #234: a bare python3 that resolved to an interpreter without PyYAML failed every harvest on an MSYS2 host.
const SCRIPT_RUN = /[\s`]('[^']*'(?:\\''[^']*')*|[^\s`']+) "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}"\/skills\/[\w./-]+\.py/
const interpreters = (calls) => [...new Set(calls.map(c => SCRIPT_RUN.exec(c.prompt)?.[1]).filter(Boolean))]

test('every script runs under the interpreter preflight reports, quoted, or the one python names (#234)', async () => {
  const reviews = { findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const spaced = '/c/Program Files/Python 3/python.exe'
  const reported = await run({ reviews, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 2 }, preflight: { python: spaced } })
  assert.equal(SCRIPT_RUN.exec(reported.calls[0].prompt)[1], 'python3', 'preflight runs under python3, no search')
  assert.deepEqual(interpreters(reported.calls.slice(1)), [`'${spaced}'`], 'then every script under the path it reported')
  assert.ok(reported.calls.filter(c => SCRIPT_RUN.test(c.prompt)).length > 8, reported.labels.join(', '))
  const judged = await run({ ...redWith({ check: 'build', firstError: 'error: x', files: [] }), preflight: { python: spaced } })
  assert.ok(judged.calls.find(c => c.label === 'ci:judge#1').prompt.includes(`Run any ci-rerun script under '${spaced}'.`))
  const named = await run({ reviews, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 2, python: "/opt/it's py/python3" } })
  assert.deepEqual(interpreters(named.calls), ["'/opt/it'\\''s py/python3'"], 'the one python names, preflight included, whatever preflight reports')
  await assert.rejects(run({ args: { python: '' } }), /python must be the interpreter/)
  await assert.rejects(run({ args: { python: 'py\n3' } }), /python must be the interpreter/)
})

test('an interpreter missing a module the lanes need stops at preflight, naming it (#234)', async () => {
  const { result, labels, calls } = await run({ reviews: oneValid, preflight: { missing: ["yaml: ModuleNotFoundError: No module named 'yaml'"] } })
  assert.match(calls[0].prompt, / --module yaml[ `]/, 'auto-run bots are dated from workflow files')
  assert.equal(result.reason, 'python-unusable')
  assert.equal(result.detail, "/usr/bin/python3 cannot import yaml: ModuleNotFoundError: No module named 'yaml' (PyYAML), which this launch's lanes need: " +
    'install it for that interpreter, or launch with python naming one that has it')
  assert.deepEqual(labels, ['preflight'])
  const unnamed = await run({ reviews: oneValid, preflight: { python: ' ' } })
  assert.deepEqual([unnamed.result.reason, unnamed.result.detail], ['python-unusable', 'preflight names no interpreter'])
  // A launch waiting on no bot imports nothing beyond the standard library.
  for (const args of [{ reviewers: [] }, { reviewers: ['copilot'] }]) {
    const ci = await run({ args })
    assert.doesNotMatch(ci.calls[0].prompt, /--module/, JSON.stringify(args))
    assert.equal(ci.result.reason === 'python-unusable', false)
  }
})

test('a dirty start refuses before any writer runs', async () => {
  const { result, labels, logs } = await run({
    reviews: oneValid, preflight: { dirty: [' M src/a.c', '?? junk.o'] },
  })
  assert.equal(result.pass, false)
  assert.equal(result.reason, 'dirty-start')
  assert.deepEqual(result.dirty, [' M src/a.c', '?? junk.o'])
  assert.equal(result.cycles, 0)
  assert.deepEqual(labels, ['preflight'], 'a pre-existing edit could be swept into the PR')
  assert.ok(logs.some(l => /the checkout is dirty — 2 path\(s\)/.test(l)))
})

test('.idea/ drift is the one dirt a start tolerates, and it never enters a commit', async () => {
  const idea = [' M .idea/misc.xml', '?? .idea/workspace.xml', 'M  .idea/vcs.xml', ' M sub/.idea/x.xml']
  const tolerated = await run({ reviews: oneValid, preflight: { dirty: idea } })
  assert.notEqual(tolerated.result.reason, 'dirty-start')
  assert.ok(tolerated.labels.some(l => l.startsWith('fix:')), 'the run went on to its writers')
  assert.ok(tolerated.logs.some(l => /ignoring 4 dirty \.idea\/ path\(s\)/.test(l)))
  // anything else still blocks, and the report names only what blocked
  const { result, labels } = await run({ reviews: oneValid, preflight: { dirty: [...idea, ' M src/a.c'] } })
  assert.equal(result.reason, 'dirty-start')
  assert.deepEqual(result.dirty, [' M src/a.c'])
  assert.ok(!labels.some(l => l.startsWith('fix:')))
  // a look-alike is not IDE metadata
  const alike = await run({ reviews: oneValid, preflight: { dirty: [' M idea/x', ' M .ideas/x', ' M src/.idea.c'] } })
  assert.equal(alike.result.reason, 'dirty-start')
  // a finding on an .idea/ path gets no writer, like a protected one
  const scoped = await run({ reviews: { findings: [finding({ file: '.idea/misc.xml' })], replies: [], bots: 'reviewed' } })
  assert.equal(scoped.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(scoped.logs.some(l => /\.idea\/misc\.xml refused — IDE metadata/.test(l)), scoped.logs.join('\n'))
  // .idea/ drift around the hooks neither blocks the publish nor rides into the commit
  const drifting = await run({ ...publishing,
    hooks: b => ({ before: [...b.before, ' M .idea/misc.xml'], after: [...b.after, ' M .idea/misc.xml', '?? .idea/workspace.xml'] }) })
  assert.equal((drifting.result.history[0].reviewPush || {}).pass, true, JSON.stringify(drifting.result.history[0].reviewPushFailed))
  const commit = drifting.calls.find(c => c.label === 'commit#1-review')
  assert.deepEqual(pathLine(commit.prompt), ['src/a.c'])
})

test('a local branch tracking the PR head branch is accepted and pushes to the PR branch', async () => {
  const { result, calls } = await run({
    reviews: oneValid,
    preflight: { branch: 'worktree/x', upstreamBranch: 'claude/foo' },
    recheck: { branch: 'worktree/x' },
  })
  assert.notEqual(result.reason, 'wrong-branch')
  assert.ok(calls.find(c => c.label === 'push#1-review').prompt.includes("--branch 'claude/foo' --sha"))
})

test('a checkout on the wrong branch refuses before any writer runs', async () => {
  const { result, labels, logs } = await run({
    reviews: oneValid, preflight: { branch: 'main', prBranch: 'claude/foo', upstreamBranch: 'main' },
  })
  assert.equal(result.reason, 'wrong-branch')
  assert.equal(result.branch, 'main')
  assert.equal(result.expected, 'claude/foo')
  assert.deepEqual(labels, ['preflight'])
  assert.ok(logs.some(l => /checked out main, but PR #3888 heads claude\/foo/.test(l)))
})

test('the right branch name at the wrong commit refuses', async () => {
  // A branch name is not an identity: the same name can be stale or ahead, and
  // its commits would become the baseline every later audit trusts.
  const { result, labels, logs } = await run({ reviews: oneValid, preflight: { head: FOREIGN } })
  assert.equal(result.reason, 'wrong-head')
  assert.equal(result.head, FOREIGN)
  assert.equal(result.expected, HEAD)
  assert.deepEqual(labels, ['preflight'])
  assert.ok(logs.some(l => /HEAD is c0ffee1, but PR #3888 heads 0f1e2d3/.test(l)))
})

test('a push URL preflight finds outside the PR head repository refuses', async () => {
  const bad = 'git@evil.example:hathach/tinyusb.git'
  const { result, labels, logs } = await run({ reviews: oneValid, preflight: { pushUrls: [bad], badPushUrl: bad } })
  assert.equal(result.reason, 'wrong-remote')
  assert.equal(result.remoteUrl, bad)
  assert.equal(result.expected, 'github.com/hathach/tinyusb')
  assert.deepEqual(labels, ['preflight'])
  assert.ok(logs.some(l => /not PR #3888's head repository/.test(l)), logs.join('\n'))
})

test('a pin of another PR stops the run', async () => {
  const { result, labels } = await run({ reviews: oneValid, preflight: { pr: 3887 } })
  assert.equal(result.reason, 'preflight-failed')
  assert.equal(result.detail, 'the pin is of PR #3887')
  assert.deepEqual(labels, ['preflight'])
})

test('a preflight the script could not pin stops the run with its error', async () => {
  const { result, labels } = await run({ reviews: oneValid, preflight: { error: 'gh pr view 3888: unexpected answer' } })
  assert.equal(result.reason, 'preflight-failed')
  assert.equal(result.detail, 'gh pr view 3888: unexpected answer')
  assert.equal(result.cycles, 0)
  assert.deepEqual(labels, ['preflight'])
})

test('a dead preflight stops the run with nothing else dispatched', async () => {
  for (const opts of [{ preflight: null }, { throwOn: 'preflight' }]) {
    const { result, labels } = await run({ reviews: oneValid, ...opts })
    assert.equal(result.pass, false)
    assert.equal(result.reason, 'preflight-died', JSON.stringify(opts))
    assert.equal(result.cycles, 0)
    assert.deepEqual(result.history, [])
    assert.deepEqual(labels, ['preflight', 'preflight.retry'], 'one fresh attempt, then nothing else')
  }
})

test('a line in the file that fails its seal is no answer: a read-only relay gets one fresh attempt; what the script printed is', async () => {
  // #3986: the preflight relay cut adoptHead to 35 characters and the launch was lost; a file holds only what a script wrote.
  const cut = (field, only) => (l, a) => a && (only === undefined || l === only) ? { ...a, [field]: a[field].slice(0, 35) } : a
  const adopting = await run({ args: adoptionArgs(adoptionState()), preflight: { head: ADOPT, prHead: HEAD }, garble: cut('head', 'preflight') })
  assert.deepEqual(adopting.labels.slice(0, 3), ['preflight', 'preflight.retry', 'adopt:audit'])
  assert.notEqual(adopting.result.reason, 'adopt-head-mismatch')

  const plain = await run({ garble: cut('head', 'preflight') })
  assert.equal(plain.result.pass, true)
  assert.deepEqual(plain.labels.slice(0, 2), ['preflight', 'preflight.retry'])
  assert.ok(plain.logs.some(l => l.startsWith('preflight: the line does not match its seal: {')), plain.logs.join('\n'))
  assert.ok(plain.logs.includes('preflight: relay recovered on the retry'), plain.logs.join('\n'))

  const twice = await run({ garble: (l, a) => l.startsWith('preflight') ? cut('head')(l, a) : a })
  assert.equal(twice.result.reason, 'preflight-died', 'a second bad line is a dead relay')
  assert.deepEqual(twice.labels, ['preflight', 'preflight.retry'])
  assert.equal(twice.logs.some(l => l.endsWith('relay recovered on the retry')), false)

  // What the script itself printed is its answer, however odd: the seal matches it.
  const printed = await run({ preflight: { head: HEAD.slice(0, 35) } })
  assert.equal(printed.result.reason, 'wrong-head')
  assert.deepEqual(printed.labels, ['preflight'])

  for (const [name, field] of [['recheck', 'head'], ['audit', 'sha']]) {
    const { labels, result } = await run({ reviews: oneValid, garble: (l, a) => l.startsWith(`${name}#`) && !l.endsWith('.retry') ? cut(field)(l, a) : a })
    assert.ok(labels.some(l => l.startsWith(`${name}#`) && l.endsWith('.retry')), name)
    assert.ok(labels.some(l => l.startsWith('push#')), `${name}: the push went ahead`)
    assert.notEqual(result.reason, 'push-failed', name)
  }
})

test("facts.py's seal is the one the workflow checks, on text JSON escapes", async () => {
  const odd = 'claude/naïve-✓ "q" \\ \t\u0001 \ud800 é'
  const line = { ...PIN, branch: odd, prBranch: odd }
  const done = spawnSync('python3', ['-X', 'utf8', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); from facts import sealed; print(json.dumps(sealed(json.loads(sys.stdin.read()))))',
    join(STATE_TRANSFER, '..')], { input: JSON.stringify(line), encoding: 'utf8' })
  assert.equal(done.status, 0, done.stderr)
  const printed = JSON.parse(done.stdout)
  const kept = await run({ preflight: printed })
  assert.deepEqual([kept.labels[0], kept.labels.includes('reviews#1')], ['preflight', true], 'the seal matched')
  assert.equal(kept.result.pass, true)
  // Keys JavaScript and a code-point sort order differently.
  const keyed = spawnSync('python3', ['-X', 'utf8', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); from facts import sealed; print(sealed(json.loads(sys.stdin.read()))["seal"])',
    join(STATE_TRANSFER, '..')], { input: JSON.stringify({ '\u{1F600}': 1, '\ue000': 2, '\ud800': 3, a: null }), encoding: 'utf8' })
  assert.equal(keyed.stdout.trim(), sealLine({ '\u{1F600}': 1, '\ue000': 2, '\ud800': 3 }).seal, keyed.stderr)
  const copied = await run({ preflight: printed, garble: (l, a) => l === 'preflight' ? { ...a, branch: a.branch.replace('é', 'e'), prBranch: a.prBranch.replace('é', 'e') } : a })
  assert.deepEqual(copied.labels.slice(0, 2), ['preflight', 'preflight.retry'])
})

test('a clean green PR passes and still logs a summary', async () => {
  const { result, logs } = await run()
  assert.equal(result.pass, true)
  assert.deepEqual(summaries(logs).length, 1)
  assert.match(summaries(logs)[0], /^cycle 1 summary — CI green, reviews: coderabbit reviewed 0f1e2d3\n\(no bot findings/)
  assert.equal(result.history[0].summary, summaries(logs)[0])
})

test("harvest.py's fingerprint reaches the final observation unchanged, for a merge to compare", async () => {
  const fingerprint = `coderabbit,greptile|coderabbit,greptile|${'0123456789abcdef'.repeat(2)}`
  const { result } = await run({ reviews: { findings: [], replies: [], bots: 'reviewed', fingerprint } })
  assert.equal(result.pass, true)
  assert.equal(result.observation.reviews.fingerprint, fingerprint)
})

test("merge.py's state digest is the workflow's, on a returned state", async () => {
  const { result } = await run({ args: { deferrals: [{ findingId: '1#1', commentDigest: 'c0ffee00c0ff', reason: 'naïve ✓ "q" \\ \t' }] } })
  const done = spawnSync('python3', ['-X', 'utf8', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); from merge import state_digest; print(state_digest(json.loads(sys.stdin.read())))',
    join(STATE_TRANSFER, '..')], { input: JSON.stringify(result.state), encoding: 'utf8' })
  assert.equal(done.status, 0, done.stderr)
  assert.equal(done.stdout.trim(), result.state.digest)
})

test('the summary tables every verdict, fix and pushed SHA', async () => {
  const { result, logs } = await run({
    reviews: {
      findings: [
        finding({ commentId: 3, file: 'src/c.c', line: 3, claim: 'refuted | with a pipe', verdict: 'invalid' }),
        finding({ commentId: 1, file: 'src/a.c', line: 1, claim: 'real bug' }),
        finding({ commentId: 2, file: 'src/b.c', line: 2, claim: 'already gone', verdict: 'stale' }),
      ],
      // the validator drafts a reply for every invalid AND stale finding
      replies: [{ commentId: 3, body: 'refuted because…' }, { commentId: 2, body: 'already fixed in…' }],
      bots: 'reviewed',
    },
  })
  const rows = rowsOf(summaries(logs)[0])
  assert.deepEqual(rows.map(r => r[2]), ['valid', 'stale', 'invalid'], 'valid first, then stale, then invalid')
  assert.match(rows[0][3], /^fixed \+ pushed/)
  assert.equal(rows[0][4], shaFor(1).slice(0, 8))
  assert.match(rows[1][3], /already fixed, replied/)
  assert.match(rows[2][3], /refuted, replied/)
  assert.deepEqual([rows[1][4], rows[2][4]], ['-', '-'], 'only fixed findings carry a commit')
  assert.match(rows[2][1], /refuted \\\| with a pipe/, 'a pipe in a claim is escaped, not table-breaking')
  assert.equal(result.history[0].reviewPush.sha, shaFor(1))
  const { rows: found, observed, ...tallies } = result.rollup
  assert.deepEqual(tallies, {
    cycles: [1], findings: { total: 3, fixed: 1, open: 0, refuted: 1, stale: 1, deferred: 0, held: 0 },
    ci: { total: 0, fixed: 0, open: 0, accepted: 0, sonarGate: 0, greptileGate: 0, rigSide: 0, unclassified: 0 }, ciChecks: { judged: 0, partial: 0, reused: 0, unchanged: 0 },
    reran: 0, pushed: [shaFor(1).slice(0, 8)], replies: 3,
  })
  assert.deepEqual(observed, { reviews: true, ci: true })
  const byId = Object.fromEntries(found.map(r => [r.findingId, r]))
  assert.deepEqual(byId['1#1'], { lane: 'review', source: 'coderabbit', findingId: '1#1', commentId: 1, commentDigest: 'd1', at: 'src/a.c:1', claim: 'real bug',
    verdict: 'valid', state: 'valid', repair: { outcome: 'pushed', sha: shaFor(1) }, outcome: 'fixed + pushed — stat:src/a.c', repairCycle: 1, edited: false, lastCycle: 1,
    reply: { how: 'fixNotePosts', cycle: 1, replyId: result.history[0].fixNotePosts.receipts[0].replyId, settled: true } }, 'the full SHA it was pushed in, and its fix note')
  assert.deepEqual([byId['3#3'].state, byId['3#3'].repair, byId['3#3'].reply.how, byId['2#2'].state, byId['2#2'].reply.how],
    ['refuted', null, 'refutedPosts', 'stale', 'refutedPosts'])
})

test('findings rows: a fix keeps its commit through a later stale, an edit is a new row, a resumed launch shows its own cycles', async () => {
  let cycle = 0
  const fixedThenStale = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ({ findings: [finding({ verdict: ++cycle === 1 ? 'valid' : 'stale' })], replies: [], bots: 'reviewed' }),
  })
  const [row] = fixedThenStale.result.rollup.rows
  assert.deepEqual([row.state, row.laterState, row.repair, row.repairCycle, row.lastCycle], ['valid', 'stale', { outcome: 'pushed', sha: shaFor(1) }, 1, 2])
  cycle = 0
  const edited = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ({ findings: [finding({ commentDigest: ++cycle === 1 ? 'old' : 'new' })], replies: [], bots: 'reviewed' }),
  })
  assert.deepEqual(edited.result.rollup.rows.map(r => [r.commentDigest, r.edited, r.repair.outcome, r.repairCycle]),
    [['old', true, 'pushed', 1], ['new', false, 'pushed', 2]], 'the edited body is its own row')
  cycle = 0
  const renumbered = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ({ findings: [++cycle === 1 ? finding() : finding({ line: 2, commentDigest: 'new' })], replies: [], bots: 'reviewed' }),
  })
  assert.deepEqual(renumbered.result.rollup.rows.map(r => [r.findingId, r.edited]), [['1#1', true], ['1#2', false]], 'an edit that renumbers its points')
  cycle = 0
  const answeredThenEdited = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ++cycle === 1 ? oneValid : { findings: [invalidFinding({ commentDigest: 'edited' })], replies: [], bots: 'reviewed' },
  })
  assert.deepEqual(answeredThenEdited.result.handoffs.map(h => h.commentId), [1])
  assert.deepEqual(answeredThenEdited.result.rollup.rows.map(r => [r.commentDigest, r.reply.how, r.reply.settled]),
    [['d1', 'fixNotePosts', true], ['edited', 'handed to the caller', false]], 'the edit hands off the new body; the old one keeps its reply')
  const dry = await run({ args: { autoPush: false, maxCycles: 1 }, reviews: oneValid })
  assert.deepEqual(dry.result.rollup.rows[0].repair, { outcome: 'uncommitted' }, 'a dry run leaves the fix uncommitted')
  const red = redWith(RIG, PVS, UNPLACED).ci
  const first = await run({ args: { ...YIELD, acceptedFailures: [byKey()] }, reviews: WAITING, ci: red })
  assert.deepEqual(first.result.rollup.rows.map(r => [r.lane, r.state, r.repair]).sort(),
    [['ci', 'accepted', null], ['ci', 'rigSide', null], ['ci', 'unclassified', null]])
  assert.equal(first.result.rollup.rows.find(r => r.state === 'accepted').accepted, byKey().reason)
  const again = await run({ args: { ...YIELD, state: first.result.state, acceptedFailures: [byKey()] }, reviews: WAITING, ci: red })
  assert.deepEqual([...new Set(again.result.rollup.rows.map(r => r.lastCycle))], [2], "the carried cycle is the previous launch's")
})

test('a launch rollup counts its own cycles, each finding and CI failure once', async () => {
  const red = redWith(RIG, PVS, UNPLACED).ci
  const first = await run({ args: { ...YIELD, acceptedFailures: [byKey()] }, reviews: WAITING, ci: red })
  assert.deepEqual(first.result.rollup.ci, { total: 3, fixed: 0, open: 0, accepted: 1, sonarGate: 0, greptileGate: 0, rigSide: 1, unclassified: 1 })
  const dry = await run({ args: { autoPush: false, maxCycles: 3 }, reviews: { findings: [finding()], replies: [], bots: 'reviewed' } })
  assert.deepEqual(dry.result.rollup.findings, { total: 1, fixed: 0, open: 1, refuted: 0, stale: 0, deferred: 0, held: 0 }, 'a dry run fixes nothing')
  const twice = await run({ args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual([twice.result.rollup.cycles, twice.result.rollup.ci.total], [[1, 2], 1])
  assert.deepEqual(twice.result.rollup.ciChecks, { judged: 1, partial: 0, reused: 1, unchanged: 0 }, 'per cycle, summed')
  const again = await run({ args: { ...YIELD, state: first.result.state, acceptedFailures: [byKey()] }, reviews: WAITING, ci: red })
  assert.deepEqual(again.result.rollup.cycles, [2], 'the carried cycle is the previous launch\'s')
  let cycle = 0
  const fixedThenStale = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ({ findings: [finding({ verdict: ++cycle === 1 ? 'valid' : 'stale' })], replies: [], bots: 'reviewed' }),
  })
  assert.deepEqual([fixedThenStale.result.rollup.cycles, fixedThenStale.result.rollup.findings.fixed, fixedThenStale.result.rollup.findings.stale], [[1, 2], 1, 0],
    'a fix this launch pushed is not recounted as stale')
  // fixed in cycle 1, then called invalid: a reversal the challenger cannot settle is held
  cycle = 0
  const reopened = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ++cycle === 1 ? { findings: [finding()], replies: [], bots: 'reviewed' }
      : { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    challenge: () => ({ verdict: 'unknown', reason: 'cannot tell' }),
  })
  assert.ok(reopened.logs.some(l => /held — contradicts the earlier valid verdict on 1#1/.test(l)), reopened.logs.join('\n'))
  assert.deepEqual([reopened.result.rollup.cycles, reopened.result.rollup.findings.fixed, reopened.result.rollup.findings.held], [[1, 2], 0, 1],
    'a fixed finding the last cycle holds again is held, not fixed')
})

test('a claim already containing a backslash-pipe stays one cell', async () => {
  const { logs } = await run({
    reviews: { findings: [finding({ claim: 'the regex \\| splits the row' })], replies: [], bots: 'reviewed' },
  })
  const cells = gfmCells(summaries(logs)[0].split('\n')[3])
  assert.equal(cells.length, 5, 'the row keeps exactly its five columns')
  assert.equal(cells[1], 'src/a.c:1 the regex \\| splits the row', 'and renders the backslash and pipe literally')
})

test('a batch whose build fails is not published', async () => {
  const { result, logs, labels, calls } = await run({
    reviews: oneValid, fix: { buildOk: false, notes: 'uncovered: src/class/bth/bth_device.c' },
  })
  assert.equal(result.pass, false)
  assert.equal(result.reason, 'fix-verification-failed')
  assert.equal(labels.some(l => l.startsWith('push#')), false, 'the publisher is not dispatched')
  assert.ok(labels.includes('check:src/a.c'), 'the issue check runs whatever the writer\'s own build said')
  assert.deepEqual(labels.filter(l => /^build[:#]/.test(l)), ['build:resolve#1-review', 'build#1-review'])
  assert.match(calls.find(c => c.label === 'build#1-review').prompt, /build\.py --path='src\/a\.c' --command='make -C <BUILD> all' --job=/)
  assert.match(rowsOf(summaries(logs)[0])[0][3], /unverified: the build failed \(exit 1\); log \/tmp\/cand/)
  assert.equal(labels.some(l => l.startsWith('compat#')), false, 'no compatibility check on a broken batch')
})

test('a build longer than one relay call is waited out over bounded calls to one job; a timeout is told from a failure (#375)', async () => {
  const long = await run({ reviews: oneValid, buildRunning: 3 })
  const polls = long.calls.filter(c => c.label === 'build#1-review')
  assert.equal(polls.length, 4)
  assert.equal(new Set(polls.map(c => c.prompt.replace(emitOf(c.prompt), ''))).size, 1, 'every call names the one job')
  assert.match(polls[0].prompt, / --job='\/tmp\/pr-babysit-receipts-x\/build-1-review-[0-9a-f]{8}' --wait-seconds=540 --timeout-seconds=10800`/)
  assert.match(polls[0].prompt, /Bash timeout of 600000 ms/)
  assert.deepEqual(long.logs.filter(l => l.startsWith('build#1-review: still running')).length, 3)
  assert.equal(long.result.history[0].reviewPush.pass, true)
  const timedOut = await run({ reviews: oneValid, candidate: { state: 'timedOut', exit: -15 } })
  assert.deepEqual([timedOut.result.reason, timedOut.result.timedOut], ['build-unverifiable', true])
  assert.match(timedOut.result.detail, /the build timed out after 180 min and was stopped; log \/tmp\/candidate\.log/)
  const failed = await run({ reviews: oneValid, candidate: { exit: 2 } })
  assert.deepEqual([failed.result.reason, failed.result.timedOut], ['fix-verification-failed', undefined])
  const forever = await run({ reviews: oneValid, buildRunning: 1000 })
  assert.equal(forever.calls.filter(c => c.label === 'build#1-review').length, 22)
  assert.deepEqual([forever.result.reason, forever.result.timedOut], ['build-unverifiable', undefined])
  assert.match(forever.result.detail, /the build did not count: still running after 22 waits/)
  const abandoned = await run({ reviews: oneValid, candidate: { state: 'abandoned' } })
  assert.match(abandoned.result.detail, /the build did not count: the build was abandoned/)
})

test('the batch build is resolved from the contract when the caller named none, and is the caller\'s otherwise', async () => {
  const resolved = await run({ reviews: twoValid })
  const resolve = resolved.calls.find(c => c.label === 'build:resolve#1-review')
  assert.match(resolve.prompt, /for a change to src\/a\.c, src\/b\.c\./)
  assert.match(resolved.calls.find(c => c.label === 'build#1-review').prompt, /build\.py --path='src\/a\.c' --path='src\/b\.c' --command='make -C <BUILD> all' --job=/)
  assert.equal(resolved.result.history[0].reviewPush.pass, true)
  const given = await run({ reviews: oneValid, args: { build: "make BOARD='x y' <BUILD>" } })
  assert.equal(given.labels.some(l => l.startsWith('build:resolve#')), false)
  assert.match(given.calls.find(c => c.label === 'build#1-review').prompt, /--command='make BOARD='\\''x y'\\'' <BUILD>' --job=/)
  assert.equal(given.result.history[0].reviewPush.pass, true, 'the receipt echoes the quoted command back')
})

test('a build plan resolved for one path set is reused by a later cycle, and a new set is resolved', async () => {
  let cycle = 0
  const { labels } = await run({
    args: { autoPush: true, maxCycles: 3 },
    reviewsPerCycle: () => {
      cycle++
      return { findings: [finding({ commentId: cycle, line: cycle, file: cycle < 3 ? 'src/a.c' : 'src/b.c' })], replies: [], bots: 'reviewed' }
    },
  })
  assert.deepEqual(labels.filter(l => l.startsWith('build:resolve#')), ['build:resolve#1-review', 'build:resolve#3-review'])
  assert.ok(labels.includes('build#2-review'), 'the reused plan still builds')
  cycle = 0
  const edited = await run({
    args: { autoPush: true, maxCycles: 2 }, buildPlan: { contract: ['src/a.c'] },
    reviewsPerCycle: () => ({ findings: [finding({ commentId: ++cycle, line: cycle, file: 'src/a.c' })], replies: [], bots: 'reviewed' }),
  })
  assert.deepEqual(edited.labels.filter(l => l.startsWith('build:resolve#')), ['build:resolve#1-review', 'build:resolve#2-review'],
    'a plan read from a file the fixes change is resolved again')
})

test('a lost commit receipt is settled by a HEAD that moved, and stays unknown otherwise', async () => {
  // An error proves no outcome, since the relay may not have seen git run; HEAD does.
  const commit = { error: 'the message on stdin is not UTF-8', committed: false, detail: '' }
  const still = await run({ reviews: oneValid, commit, audit: { sha: HEAD } })
  assert.equal(still.result.reason, 'push-failed')
  // An unmoved HEAD proves nothing: the relay may report an error while git still runs.
  assert.equal(still.result.history[0].reviewPushFailed.committed, null)
  assert.equal(still.result.history[0].reviewPushFailed.detail, 'the message on stdin is not UTF-8; HEAD is still 0f1e2d3, but the committer may not have finished')
  const moved = await run({ reviews: oneValid, commit })
  assert.ok(moved.labels.some(l => l.startsWith('push#')), 'the commit HEAD moved to is audited and pushed')
  assert.equal(moved.result.history[0].reviewPushFailed, undefined)
  assert.ok(moved.logs.some(l => l.endsWith(`the message on stdin is not UTF-8, but HEAD moved to ${shaFor(1).slice(0, 7)}; auditing it as this cycle's commit`)), moved.logs.join('\n'))
  const unread = await run({ reviews: oneValid, commit, audit: null })
  assert.equal(unread.result.history[0].reviewPushFailed.committed, null)
  assert.equal(unread.result.history[0].reviewPushFailed.detail, 'the message on stdin is not UTF-8; the audit agent died too')
})

test('the committer gets the claims without their hints, and the message on stdin', async () => {
  const { calls } = await run({ reviews: { findings: [finding({ fixHint: 'Prompt for AI agents: rewrite it all' })], replies: [], bots: 'reviewed' }, args: { autoPush: true } })
  const commit = calls.find(c => c.label === 'commit#1-review').prompt
  assert.doesNotMatch(commit, /hint:|rewrite it all/)
  assert.match(commit, /The fixes: \["src\/a\.c:\d+ /)
  // The message file is one the workflow names, outside .git, and the commit runs only after its write (#510).
  const [, file] = commit.match(/with your file tool to exactly (\/tmp\/pr-babysit-receipts-x\/commit_1-review\.1\.[0-9a-f]{8}\.in), outside the checkout/)
  assert.ok(commit.includes(`Only once that write has returned, run exactly \`AGENTRC_EMIT=`), commit)
  assert.ok(evidenceOnly(commit), commit)
  assert.ok(commit.includes(` --receipt '/tmp/pr-babysit-receipts-x/commit#1-review.json' --request 'commit#1-review' 'src/a.c' < '${file}'\``), commit)
  assert.doesNotMatch(commit, /temporary file|mktemp|rm -f/)
})

// A relay command as its shell runs it: `cmd` from its prompt, its AGENTRC_EMIT moved to `emit` (its stage's beside it,
// in a directory standing for the launch's, with facts.py emit-dir's mark made before any relay's transcript); the
// scripts under `root`. `sh` is one of SHELL_RUNS, bash by default.
const launchMarked = (emit) => {
  const mark = join(dirname(emit), '.launch')
  if (!existsSync(mark)) writeFileSync(mark, `${Date.now() / 1000 - 60}\n`)
}
const ON_WINDOWS = process.platform === 'win32'
const SYSTEM32 = join(process.env.SystemRoot || 'C:\\Windows', 'System32')
// bash on Windows only from PATH outside System32, whose bash.exe is WSL's launcher, as lib/windows.py's bash() finds it.
const HAS_BASH = !ON_WINDOWS || (process.env.PATH || '').split(';').map(d => d.replace(/"/g, ''))
  .some(d => d && d.toLowerCase() !== SYSTEM32.toLowerCase() && existsSync(join(d, 'bash.exe')))
const POWERSHELL = ON_WINDOWS ? join(SYSTEM32, 'WindowsPowerShell', 'v1.0', 'powershell.exe') : 'pwsh'
const HAS_POWERSHELL = spawnSync(POWERSHELL, ['-NoProfile', '-NonInteractive', '-Command', 'exit 0']).status === 0
const located = (cmd, emit) => cmd.replace(/ --line '[^']+' /, ` --line '${emit}.stage.js' `).replace(/ --claimed '[^']+'([ ;])/, ` --claimed '${emit}'$1`)
const SHELL_RUNS = [
  { shell: 'bash', available: HAS_BASH, run: (cmd, emit, env) => spawnSync('bash', ['-c', located(cmd, emit).replace(/AGENTRC_EMIT='[^']+' /, `AGENTRC_EMIT='${emit}' `)], { encoding: 'utf8', env }) },
  // -EncodedCommand: the command reaches PowerShell as the relay types it, no command-line quoting between
  { shell: 'powershell', available: HAS_POWERSHELL, run: (cmd, emit, env) => spawnSync(POWERSHELL, ['-NoProfile', '-NonInteractive', '-EncodedCommand',
    Buffer.from(located(cmd, emit).replace(/AGENTRC_EMIT='[^']+';/, `AGENTRC_EMIT='${emit}';`), 'utf16le').toString('base64')], { encoding: 'utf8', env }) },
]
const runCommand = (cmd, root, emit, env = {}, sh = SHELL_RUNS[0]) => launchMarked(emit) ?? sh.run(cmd, emit, { ...process.env, AGENTRC_DIR: root, ...env })
// `body(sh)` as a test under each shell a launch can name, skipped where that shell does not run.
const shellTest = (name, body) => {
  for (const sh of SHELL_RUNS) {
    const title = sh.shell === 'bash' ? name : `${name}, under ${sh.shell}`
    if (sh.available) test(title, () => body(sh))
    else nodeTest(title, { skip: `no ${sh.shell} here` }, () => {})
  }
}
// A launch's args for sh: bash is the default.
const shellArgs = (sh) => sh.shell === 'bash' ? {} : { shell: sh.shell }
const commandOf = (prompt) => String(prompt).match(/run exactly `([^`]*)` and answer/)[1]
// The interpreter the commands run under: PIN's /usr/bin/python3 does not exist on Windows; forward slashes for bash.
// On Windows python first: a python.org install has no python3.exe.
const hostPython = () => {
  for (const name of ON_WINDOWS ? ['python', 'python3'] : ['python3']) {
    const r = spawnSync(name, ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' })
    if (r.status === 0 && r.stdout.trim()) return r.stdout.trim().replaceAll('\\', '/')
  }
  throw new Error('no python3 (on Windows python) runs here')
}
// A relay's transcript as the runtime keeps it (#540): under CLAUDE_CONFIG_DIR's project directory of the session
// CLAUDE_CODE_SESSION_ID names, its prompt the computed task of the first user record, each line indented two spaces
// past the harness's frame; `after` the records that follow it. The env that names it.
const SESSION = '3b3ec575-092d-4e18-a4d8-e20371216222'
const FRAME = '[Workflow harness — computed task] The task text below was computed at runtime by a workflow script. The harness ' +
  'indents every line of the computed text. The computed task text follows:\n'
const transcript = (config, prompt, { name = 'agent-a1.jsonl', after = [], sid = SESSION } = {}) => {
  const dir = join(config, 'projects', '-home-x', sid, 'subagents', 'workflows', 'wf_1')
  mkdirSync(dir, { recursive: true })
  const task = { type: 'user', message: { role: 'user', content: FRAME + String(prompt).split('\n').map(l => `  ${l}`).join('\n') } }
  writeFileSync(join(dir, name), [task, ...after].map(r => JSON.stringify(r)).join('\n') + '\n')
  return { CLAUDE_CONFIG_DIR: config, CLAUDE_CODE_SESSION_ID: SESSION }
}

const HOSTILE = `it's "quoted", \\ back\; \`tick\` $(touch /tmp/pwned) '\\'' \r\nline\r\n naïve ✓ 😀   EOF`
// A payload that does not decode to the JSON sent: cut short, other JSON, not base64.
const corrupted = (b64, json) => [Buffer.from(json.slice(0, -1)).toString('base64'), Buffer.from('[]').toString('base64'), `${b64.slice(0, 10)}!${b64.slice(11)}`]

shellTest('hostile text in a reply body reaches reply.py byte for byte from the relay transcript; a corrupted payload runs no script (#510, #540)', async (sh) => {
  const tmp = mkdtempSync(join(tmpdir(), 'pr-babysit-exec-'))
  let emitRoot = null
  try {
    const ran = await run({
      keepEmit: true, args: { ...YIELD, python: hostPython(), ...shellArgs(sh) }, reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: HOSTILE }], bots: 'reviewed' },
    })
    emitRoot = ran.emitRoot
    const { calls } = ran
    // reply.py stands in as a copy of its --manifest beside its receipt; the stage is the real facts.py's.
    const stub = join(tmp, 'skills', 'pr-reply', 'scripts')
    mkdirSync(stub, { recursive: true })
    writeFileSync(join(stub, 'reply.py'), 'import shutil, sys\nshutil.copy(sys.argv[sys.argv.index("--manifest") + 1], sys.argv[-1] + ".got")\n')
    cpSync(fileURLToPath(new URL('../lib', import.meta.url)), join(tmp, 'lib'), { recursive: true })
    cpSync(fileURLToPath(new URL('../skills/pr-babysit/scripts/facts.py', import.meta.url)), join(tmp, 'skills', 'pr-babysit', 'scripts', 'facts.py'))
    const reply = calls.find(c => c.label === 'replies#1')
    const sent = stagedOf(reply.prompt)
    assert.equal(sent.replies[0].body, HOSTILE)
    const cmd = commandOf(reply.prompt)
    assert.doesNotMatch(cmd, /printf|base64|AGENTRC-PAYLOAD/, 'the command carries no payload')
    const out = join(tmp, 'receipt')
    const local = cmd.replace(/--receipt '[^']+'/, `--receipt '${out}'`)
    const env = transcript(join(tmp, 'config'), reply.prompt, { after: [
      { type: 'assistant', message: { content: [{ type: 'text', text: `AGENTRC-PAYLOAD ${PAYLOAD_LINE.exec(reply.prompt)[1]} ${fnv1a(JSON.stringify(sent))} W10=` }] } }] })
    const got = runCommand(local, tmp, join(tmp, 'r.js'), env, sh)
    assert.equal(got.status, 0, got.stderr)
    assert.equal(readFileSync(`${out}.got`, 'utf8'), JSON.stringify(sent), "the manifest is the JSON the workflow sent, byte for byte, the assistant's quoted line ignored")
    assert.match(readFileSync(join(tmp, 'r.js.stage.js'), 'utf8'), /"line":\{"staged":"[^"]+","claimed":false\}/)
    // Cut short after its stage, before reply.py claimed its file: the same command run again stages again and goes on.
    rmSync(join(tmp, 'r.js'), { force: true })
    rmSync(`${out}.got`)
    const again = runCommand(local, tmp, join(tmp, 'r.js'), env, sh)
    assert.equal(again.status, 0, again.stderr)
    assert.equal(readFileSync(`${out}.got`, 'utf8'), JSON.stringify(sent))
    assert.equal(existsSync('/tmp/pwned'), false)
    const b64 = PAYLOAD_LINE.exec(reply.prompt)[3]
    corrupted(b64, JSON.stringify(sent)).forEach((bad, i) => {
      rmSync(`${out}.got`, { force: true })
      const config = join(tmp, `bad-${i}`)
      // The first as a resume meets it: an earlier attempt's script claimed its file and left it empty.
      if (i === 0) writeFileSync(join(tmp, `bad-${i}.js`), '')
      const ran = runCommand(local, tmp, join(tmp, `bad-${i}.js`), transcript(config, reply.prompt.replace(b64, bad)), sh)
      assert.notEqual(ran.status, 0)
      assert.equal(existsSync(`${out}.got`), false, 'reply.py never ran')
      const line = readFileSync(join(tmp, `bad-${i}.js.stage.js`), 'utf8')
      assert.match(line, /facts\.py stage: the payload for .* is not/, 'the stage names itself in its own line')
      assert.match(line, i === 0 ? /,"claimed":true\}/ : /,"claimed":false\}/, 'it says whether the script\'s file was claimed')
    })
  } finally {
    rmSync(tmp, { recursive: true, force: true })
    if (emitRoot) rmSync(emitRoot, { recursive: true, force: true })
  }
})

shellTest('a CI verdict reaches collect.py remember with no shell quoting, byte for byte; a malformed one is refused before it (#505, #540)', async (sh) => {
  const tmp = mkdtempSync(join(tmpdir(), 'pr-babysit-exec-'))
  const ROOT = fileURLToPath(new URL('..', import.meta.url))
  let emitRoot = null
  try {
    const ran = await run({ keepEmit: true, args: { ...YIELD, python: hostPython(), ...shellArgs(sh) }, reviews: WAITING, ci: redWith({ ...RIG, firstError: HOSTILE }).ci })
    emitRoot = ran.emitRoot
    const { calls } = ran
    const remember = calls.find(c => c.label === 'ci:collect#1.w')
    const verdicts = stagedOf(remember.prompt)
    assert.equal(verdicts[0].failures[0].firstError, HOSTILE)
    // The real collect.py, its store under TMPDIR; the input file goes where the workflow named it.
    const store = join(tmp, 'store')
    mkdirSync(store)
    const cmd = commandOf(remember.prompt)
    const kept = runCommand(cmd, ROOT, join(tmp, 'w.js'), { TMPDIR: store, ...transcript(join(tmp, 'config'), remember.prompt) }, sh)
    assert.equal(kept.status, 0, kept.stderr)
    const head = remember.prompt.match(/--head ([0-9a-f]{40})/)[1]
    const saved = JSON.parse(readFileSync(join(store, 'ci-collect', 'hathach_tinyusb', '3888', head, 'verdicts.json'), 'utf8'))
    assert.deepEqual(Object.values(saved), verdicts, 'collect.py remember stores the verdicts as judged')
    assert.equal(existsSync('/tmp/pwned'), false)
    const b64 = PAYLOAD_LINE.exec(remember.prompt)[3]
    corrupted(b64, JSON.stringify(verdicts)).forEach((bad, i) => {
      const empty = join(tmp, `empty-${i}`)
      mkdirSync(empty)
      const env = transcript(join(tmp, `bad-${i}`), remember.prompt.replace(b64, bad))
      assert.notEqual(runCommand(cmd, ROOT, join(tmp, `bad-${i}.js`), { TMPDIR: empty, ...env }, sh).status, 0)
      assert.equal(existsSync(join(empty, 'ci-collect')), false, 'remember never ran')
      assert.equal(existsSync(join(tmp, `bad-${i}.js`)), false, 'no line')
    })
  } finally {
    rmSync(tmp, { recursive: true, force: true })
    if (emitRoot) rmSync(emitRoot, { recursive: true, force: true })
  }
})

test("a powershell launch runs as a bash one does, every relay command written for Windows PowerShell: no bash syntax, the stage's exit gating the script, stdin from a file", async () => {
  const opts = { reviews: { findings: [finding(), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' } }
  const bash = await run({ ...opts, args: { autoPush: true } })
  const ps = await run({ ...opts, args: { autoPush: true, shell: 'powershell' } })
  assert.deepEqual(ps.calls.map(c => c.label), bash.calls.map(c => c.label), 'the same relays, in the same order')
  assert.equal(ps.result.pass, bash.result.pass)
  // the state pins it, so a continuation names it again; a bash launch's state is as before
  assert.deepEqual([ps.result.state.config.shell, 'shell' in bash.result.state.config], ['powershell', false])
  const commands = ps.calls.filter(c => /run exactly `/.test(c.prompt)).map(c => [c.label, commandOf(c.prompt)])
  assert.ok(commands.length > 5, JSON.stringify(commands))
  const PRELUDE = `${PS_COMMAND}$agentrc = if ($env:AGENTRC_DIR) { $env:AGENTRC_DIR } else { "$HOME/.claude" }; `
  for (const [label, cmd] of commands) {
    assert.doesNotMatch(cmd, / && |\$\{AGENTRC_DIR:-| < '|(^|[^:])AGENTRC_EMIT='/, label)
    assert.ok(cmd.startsWith(PRELUDE), `${label}: ${cmd}`)
    if (!cmd.includes('AGENTRC_EMIT')) continue
    assert.ok(cmd.endsWith('; exit $LASTEXITCODE'), `${label}: ${cmd}`)
    // preflight runs under python, every later script under the interpreter it pins
    assert.match(cmd, /\$env:AGENTRC_EMIT='[^']+'; (\$env:AGENTRC_STDIN = '[^']+'; )?& (python|'\/usr\/bin\/python3') "\$agentrc\/skills\//, label)
  }
  const replies = commandOf(ps.calls.find(c => c.label === 'replies#1').prompt)
  assert.match(replies, /& '\/usr\/bin\/python3' "\$agentrc\/skills\/pr-babysit\/scripts\/facts\.py" stage '[^']+\.in' [0-9a-f]{8} --from-transcript --line '[^']+' --claimed '[^']+'; if \(\$LASTEXITCODE -eq 0\) \{ \$env:AGENTRC_EMIT='[^']+'; & .*reply\.py" .* \}; exit \$LASTEXITCODE$/)
  const commit = commandOf(ps.calls.find(c => c.label === 'commit#1-review').prompt)
  assert.match(commit, /\$env:AGENTRC_STDIN = '[^']+\/commit_1-review\.1\.[0-9a-f]{8}\.in'; & .*commits\.py" commit .* 'src\/a\.c'; exit \$LASTEXITCODE$/)
  // emit:dir runs before preflight pins the interpreter: python, which a python.org install has alone
  assert.ok(ps.journal.find(c => c.label === 'emit:dir').prompt.includes(`run exactly \`${PRELUDE}& python "$agentrc/skills/pr-babysit/scripts/facts.py" emit-dir\``))
  await assert.rejects(run({ args: { shell: 'zsh' } }), /shell must be one of bash, powershell/)
})

// The quoting a PowerShell launch gives a value, as Windows PowerShell hands it to a native program: blanks, double
// quotes, backslash runs before a quote or at the end, a single quote and an empty word each arrive as one argv entry.
// Windows alone: pwsh elsewhere hands a native program an argv of its own splitting, and a launch names
// shell: 'powershell' only on a Windows host that runs no bash.
;(HAS_POWERSHELL && ON_WINDOWS ? test : (name) => nodeTest(name, { skip: 'needs Windows PowerShell' }, () => {}))(
  'a powershell launch hands build.py a build command full of quoting as the caller gave it', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'pr-babysit-ps-'))
    let emitRoot = null
    try {
      // curly single quotes too, which PowerShell also takes for '
      const build = `python -c "print('a b')" --x='y z' "q\\"r" C:\\dir\\ \\\\"tail\\\\" '' a\u2019; Write-Output injected; # \u2018b\u201a\u201b end\\`
      const ran = await run({ keepEmit: true, reviews: oneValid, args: { autoPush: true, shell: 'powershell', python: hostPython(), build } })
      emitRoot = ran.emitRoot
      const call = ran.calls.find(c => c.label.startsWith('build#'))
      assert.ok(call, ran.calls.map(c => c.label).join(' '))
      const stub = join(tmp, 'skills', 'pr-babysit', 'scripts')
      mkdirSync(stub, { recursive: true })
      writeFileSync(join(stub, 'build.py'), 'import json, os, sys\nopen(os.environ["ARGV_OUT"], "w", encoding="utf-8").write(json.dumps(sys.argv[1:]))\n')
      const out = join(tmp, 'argv.json')
      const got = runCommand(commandOf(call.prompt), tmp, join(tmp, 'b.js'), { ARGV_OUT: out }, SHELL_RUNS.find(s => s.shell === 'powershell'))
      assert.equal(got.status, 0, got.stderr)
      const argv = JSON.parse(readFileSync(out, 'utf8'))
      assert.ok(argv.includes(`--command=${build}`), JSON.stringify(argv))
      assert.ok(argv.includes('--path=src/a.c') && argv.includes('--shell=powershell'), JSON.stringify(argv))
    } finally {
      rmSync(tmp, { recursive: true, force: true })
      if (emitRoot) rmSync(emitRoot, { recursive: true, force: true })
    }
  })

test('every script input is written by the command that runs the script, at a path the workflow names (#510, #540)', async () => {
  const { calls } = await run({ reviews: { findings: [finding(), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }, args: { autoPush: true } })
  const inputs = calls.filter(c => PAYLOAD_LINE.test(c.prompt))
  assert.deepEqual(inputs.map(c => c.label).sort(), ['replies#1', 'resolve#1'])
  for (const c of inputs) {
    // One command: the stage, then the script under `&&`, both naming the one input file beside the line; the payload
    // closes the prompt, outside the command, naming that file and the JSON's fnv1a.
    const [, cmd] = c.prompt.match(/run exactly `([^`]*)`/)
    const [, digest, stageLine, claim, emit, rest] = cmd.match(/^\S+ \S+facts\.py stage '[^']+' ([0-9a-f]{8}) --from-transcript --line '([^']+)\.stage\.js' --claimed '([^']+)\.js' && AGENTRC_EMIT='([^']+)\.js' (.*)$/)
    assert.deepEqual([stageLine, claim], [emit, emit])
    assert.ok(cmd.includes(` stage '${emit}.in' `) && rest.includes(` --manifest '${emit}.in' `), cmd)
    const [line, path, sum] = c.prompt.match(PAYLOAD_LINE)
    assert.deepEqual([path, sum], [`${emit}.in`, digest])
    assert.ok(c.prompt.endsWith(`\n${line}`), 'the payload line closes the prompt')
    assert.doesNotMatch(c.prompt, /temporary file|mktemp|Manifest:|printf/, c.label)
  }
})

test('an unresolved build contract, or a build that did not run, blocks the batch as unverifiable, a failed build as unverified', async () => {
  for (const [over, why] of [
    [{ buildPlan: { error: 'no build docs' } }, /build contract not resolved: no build docs/],
    [{ buildPlan: null }, /build contract not resolved: resolver died/],
    [{ candidate: null }, /the build did not count: no sealed receipt \(the relay died or its line failed its seal\)/],
    [{ garble: (l, a) => l.startsWith('build#') ? { ...a, exit: 1 - a.exit } : a }, /the build did not count: no sealed receipt/],
    [{ candidate: { error: 'usage: ...' } }, /the build did not count: usage/],
    // build.py's own error line names no state or revision.
    [{ garble: (l, a) => l.startsWith('build#') ? { error: 'the build was stopped timedOut, and process(es) [1] still run' } : a },
      /the build did not count: the build was stopped timedOut, and process\(es\) \[1\] still run/],
    [{ candidate: { exit: 2 } }, /the build failed \(exit 2\)/],
  ]) {
    const { result, labels, logs } = await run({ reviews: oneValid, ...over })
    const failed = String(why).includes('build failed')
    assert.equal(result.reason, failed ? 'fix-verification-failed' : 'build-unverifiable', JSON.stringify(over))
    if (!failed) assert.match(result.detail, why)
    assert.equal(labels.some(l => /^(compat#|push#)/.test(l)), false)
    assert.ok(logs.some(l => why.test(l)), `${why}\n${logs.join('\n')}`)
  }
})

test('a build receipt counts only as the run that was asked for', async () => {
  for (const [candidate, why] of [
    [{ revision: 'f'.repeat(40) }, /the receipt is for fffffff, not /],
    [{ command: 'make other' }, /the receipt is for another command/],
    [{ snapshotAfter: 'other' }, /the build changed src\/a\.c, which were verified before it/],
  ]) {
    const { result, logs } = await run({ reviews: oneValid, candidate })
    assert.equal(result.reason, 'build-unverifiable', JSON.stringify(candidate))
    assert.ok(logs.some(l => why.test(l)), `${why}\n${logs.join('\n')}`)
  }
})

test('each board family\'s setup, tools and SDK reach the build shell, Espressif\'s whatever the resolver gave (#645)', async () => {
  const family = (name, over = {}) => ({ name, setup: null, requires: [], paths: [], ...over })
  const command = 'python3 check_build.py --base <BASE> --worktree'
  const buildPlan = { command, setup: 'export A=1', requires: ['python3', 'cmake'], families: [family('stm32f4', { setup: 'export A=1', requires: ['arm-none-eabi-gcc', 'cmake'] }),
    family('espressif'), family('synergy', { paths: ['hw/mcu/renesas/ssp'] })] }
  const { result, calls, logs } = await run({ reviews: oneValid, buildPlan })
  const build = calls.find(c => c.label === 'build#1-review').prompt
  assert.deepEqual([flagValues(build, 'setup'), flagValues(build, 'require'), flagValues(build, 'require-path')],
    [['export A=1\n. "$IDF_PATH/export.sh"'], ['python3', 'cmake', 'arm-none-eabi-gcc', 'idf.py'], ['hw/mcu/renesas/ssp']])
  assert.equal(result.history[0].reviewPush.pass, true, 'the receipt names them back')
  assert.ok(logs.includes("build:resolve#1-review: builds the board families stm32f4, espressif, synergy, by the resolver's word alone: the contract gives no list to check that against"), logs.join('\n'))
  // Its own spelling of the export is not run twice.
  const own = await run({ reviews: oneValid, buildPlan: { command, families: [family('Espressif', { setup: 'source ${IDF_PATH}/export.sh', requires: ['idf.py'] })] } })
  assert.deepEqual([flagValues(own.calls.find(c => c.label === 'build#1-review').prompt, 'setup'), flagValues(own.calls.find(c => c.label === 'build#1-review').prompt, 'require')],
    [['source ${IDF_PATH}/export.sh'], ['idf.py']])
  const ps = await run({ args: { shell: 'powershell' }, reviews: oneValid, buildPlan: { command, families: [family('espressif')] } })
  assert.ok(ps.calls.find(c => c.label === 'build#1-review').prompt.includes('$env:IDF_PATH/export.ps1'))
  // A missing SDK stops the shell before the build: no verdict on the fix.
  const absent = await run({ reviews: oneValid, buildPlan, candidate: { stage: 'prerequisite', exit: 127 } })
  assert.equal(absent.result.reason, 'build-unverifiable')
  const other = await run({ reviews: oneValid, buildPlan, candidate: { requirePaths: [] } })
  assert.match(other.result.detail, /the receipt is for another setup/)
})

test('a board family the contract\'s own list names and the resolver left out is no resolved build (#645)', async () => {
  const families = ['stm32f4', 'rp2040'].map(name => ({ name, setup: null, requires: [], paths: [] }))
  const familyList = { source: 'tools/build.py --list', names: ['rp2040', 'espressif', 'stm32f4'] }
  const { result, labels } = await run({ reviews: oneValid, buildPlan: { families, familyList } })
  assert.equal(result.reason, 'build-unverifiable')
  assert.match(result.detail, /^build contract not resolved: tools\/build\.py --list lists the board families espressif, whose setup and tools the resolver left out$/)
  assert.equal(labels.some(l => l.startsWith('build#')), false)
  const whole = await run({ reviews: oneValid, buildPlan: { families, familyList: { ...familyList, names: ['STM32F4', 'rp2040'] } } })
  assert.equal(whole.result.history[0].reviewPush.pass, true)
  assert.ok(whole.logs.includes('build:resolve#1-review: builds the board families stm32f4, rp2040, all that tools/build.py --list lists'), whole.logs.join('\n'))
  const { prompt } = whole.calls.find(c => c.label === 'build:resolve#1-review')
  assert.match(prompt, /families = every board family command builds, .* never guessed from its spelling/)
  assert.match(prompt, /familyList = /)
})

test('a build command refusing its own arguments is a resolution failure, never a broken candidate (#557)', async () => {
  const candidate = { exit: 2, usageError: 'error: --worktree needs --base' }
  const resolved = await run({ reviews: oneValid, buildPlan: { command: 'python3 .claude/skills/build/scripts/check_build.py --scope src/a.c --worktree' }, candidate })
  assert.equal(resolved.result.reason, 'build-unverifiable', 'not fix-verification-failed')
  assert.match(resolved.result.detail, /^build contract not resolved: the resolved command refused its arguments and built nothing \(exit 2: error: --worktree needs --base\); log \/tmp\/candidate\.log$/)
  assert.deepEqual(resolved.result.uncommitted, ['src/a.c'], 'the fix it left uncommitted is named')
  assert.equal(resolved.labels.some(l => /^(compat#|push#)/.test(l)), false)
  const given = await run({ reviews: oneValid, args: { build: 'make <BUILD>' }, candidate })
  assert.equal(given.result.reason, 'build-unverifiable')
  assert.match(given.result.detail, /^the caller's build command refused its arguments and built nothing \(exit 2: /)
  // the resolver is told the change is uncommitted, and to give the contract's whole form for that
  const resolve = resolved.calls.find(c => c.label === 'build:resolve#1-review').prompt
  assert.match(resolve, /The change is uncommitted when command runs: .*such as `--base <BASE> --worktree`, never a committed-only form or one flag of such a form without the others;/)
  const failed = await run({ reviews: oneValid, candidate: { exit: 2 } })
  assert.equal(failed.result.reason, 'fix-verification-failed', 'a build that ran and failed is the candidate\'s')
  assert.deepEqual(failed.result.uncommitted, ['src/a.c'])
})

test('a resolved build diffs against the PR\'s recorded base as <BASE>, and one naming another base is a resolution failure (#587)', async () => {
  const command = 'python3 .claude/skills/build/scripts/check_build.py --base <BASE> --worktree'
  const ok = await run({ reviews: oneValid, buildPlan: { command } })
  const resolve = ok.calls.find(c => c.label === 'build:resolve#1-review').prompt
  assert.match(resolve, /its base argument is `<BASE>`, which becomes the merge-base of the PR's base and HEAD, never a branch or ref name/)
  const build = ok.calls.find(c => c.label === 'build#1-review').prompt
  assert.match(build, new RegExp(`--command='python3 \\.claude/skills/build/scripts/check_build\\.py --base <BASE> --worktree' --base-sha='${BASE}' --job=`))
  assert.equal(ok.result.history[0].reviewPush.pass, true, 'the receipt\'s command matches with <BASE> as its recorded merge-base')
  for (const candidate of [{ baseSha: TIP }, { base: null }, { base: 'master' }]) {
    const { result } = await run({ reviews: oneValid, buildPlan: { command }, candidate })
    assert.equal(result.reason, 'build-unverifiable', JSON.stringify(candidate))
    assert.match(result.detail, /^the build did not count: the receipt is for another base$/)
  }
  const quoted = await run({ reviews: oneValid, buildPlan: { command: 'python3 check_build.py --base "<BASE>" --worktree' } })
  assert.equal(quoted.result.history[0].reviewPush.pass, true, 'a quoted <BASE> is <BASE>')
  for (const delimited of ['(python3 check_build.py --worktree --base "<BASE>")', 'python3 check_build.py --worktree --base "<BASE>"&& echo done']) {
    const { result } = await run({ reviews: oneValid, buildPlan: { command: delimited } })
    assert.equal(result.history[0].reviewPush.pass, true, `${delimited}: a shell delimiter ends the value`)
  }
  const moved = await run({ reviews: oneValid, buildPlan: { command }, candidate: { command: command.replace('<BASE>', TIP) } })
  assert.match(moved.result.detail, /^the build did not count: the receipt is for another command$/)
  for (const [stale, value] of [['--base master --worktree', 'master'], ['--base=origin/master --worktree', 'origin/master'],
    ['--base <BASE> --worktree --base HEAD~1', 'HEAD~1'], ['"--base" master --worktree', 'master'], ['"--base=master" --worktree', 'master'],
    ['--base "<BASE>:src" --worktree', '<BASE>:src'], ['--base "<BASE>$BASE_SUFFIX" --worktree', '<BASE>$BASE_SUFFIX']]) {
    const { result, labels } = await run({ reviews: oneValid, buildPlan: { command: `python3 check_build.py ${stale}` } })
    assert.equal(result.reason, 'build-unverifiable', `${stale}: not fix-verification-failed`)
    assert.equal(result.detail, `build contract not resolved: the resolved command takes --base "${value}", not <BASE>, the PR's base`)
    assert.deepEqual(result.uncommitted, ['src/a.c'])
    assert.equal(labels.some(l => l.startsWith('build#')), false, 'nothing is built')
  }
  const given = await run({ reviews: oneValid, args: { build: 'python3 check_build.py --base master --worktree' } })
  assert.doesNotMatch(given.calls.find(c => c.label === 'build#1-review').prompt, /--base-sha=/)
  assert.equal(given.result.history[0].reviewPush.pass, true, "the caller's build runs as given")
  const givenBase = await run({ reviews: oneValid, args: { build: 'make BASE=<BASE> -C <BUILD>' } })
  assert.match(givenBase.calls.find(c => c.label === 'build#1-review').prompt, new RegExp(`--command='make BASE=<BASE> -C <BUILD>' --base-sha='${BASE}' --job=`))
  assert.equal(givenBase.result.history[0].reviewPush.pass, true)
})

test('a contract setup and its tools go to build.py, and a shell that stopped before the build is the environment', async () => {
  const buildPlan = { command: 'idf.py -B <BUILD> build', setup: '. "$IDF_PATH/export.sh"', requires: ['idf.py'] }
  const ok = await run({ reviews: oneValid, buildPlan })
  assert.match(ok.calls.find(c => c.label === 'build#1-review').prompt, /--command='idf\.py -B <BUILD> build' --setup='\. "\$IDF_PATH\/export\.sh"' --require='idf\.py' --job=/)
  assert.equal(ok.result.history[0].reviewPush.pass, true)
  for (const [candidate, why] of [
    [{ stage: 'prerequisite', exit: 127 }, /the build environment is not set up: its prerequisite step stopped the shell \(exit 127\)/],
    [{ stage: 'setup', exit: 0 }, /the build environment is not set up: its setup step stopped the shell \(exit 0\)/],
    [{ setup: '' }, /the build did not count: the receipt is for another setup/],
    [{ requires: [] }, /the build did not count: the receipt is for another setup/],
  ]) {
    const { result, labels } = await run({ reviews: oneValid, buildPlan, candidate })
    assert.equal(result.reason, 'build-unverifiable', JSON.stringify(candidate))
    assert.match(result.detail, why)
    assert.equal(labels.some(l => l.startsWith('push#')), false)
  }
  const unknown = await run({ reviews: oneValid, buildPlan, candidate: { stage: 'elsewhere' } })
  assert.equal(unknown.result.reason, 'build-unverifiable')
  assert.match(unknown.result.detail, /the build did not count: the receipt names no step it stopped in \("elsewhere"\)/)
})

test('the resolver is asked for every built family\'s setup and wrapper tools, and a family\'s absent tool is unverifiable (#309)', async () => {
  const buildPlan = {
    command: 'python3 tools/check_build.py --scope hw/bsp/ch32v30x/family.c', setup: '. "$IDF_PATH/export.sh"',
    requires: ['python3', 'riscv-none-elf-gcc', 'idf.py'],
  }
  const { result, calls } = await run({ reviews: oneValid, buildPlan, candidate: { stage: 'prerequisite', exit: 127 } })
  const resolve = calls.find(c => c.label === 'build:resolve#1-review').prompt
  assert.match(resolve, /several targets or board families, a wrapper script's included, setup and requires hold every one's/)
  assert.match(resolve, /each tool its build invokes, through the wrapper too \(such as idf\.py\)/)
  assert.match(calls.find(c => c.label === 'build#1-review').prompt, /--setup='\. "\$IDF_PATH\/export\.sh"' --require='python3' --require='riscv-none-elf-gcc' --require='idf\.py' --job=/)
  assert.equal(result.reason, 'build-unverifiable', 'not fix-verification-failed')
  assert.match(result.detail, /its prerequisite step stopped the shell \(exit 127\)/)
})

test('a batch no build applies to is published with the reason logged', async () => {
  const { result, labels, logs } = await run({ reviews: oneValid, buildPlan: { command: null, reason: 'docs only' } })
  assert.equal(result.history[0].reviewPush.pass, true)
  assert.equal(labels.some(l => l.startsWith('build#')), false)
  assert.ok(logs.some(l => /build#1-review: no build applies — docs only/.test(l)))
})

test('writers whose own builds passed still do not publish a combined candidate that fails', async () => {
  const { result, labels } = await run({ reviews: twoValid, candidate: { exit: 2 } })
  assert.equal(result.reason, 'fix-verification-failed')
  assert.ok(labels.includes('build#1-review'))
  assert.equal(labels.some(l => l.startsWith('push#')), false)
  const rejected = await run({ reviews: oneValid, candidate: { exit: 1 }, verify: { addresses: false, reason: 'misses the point' } })
  assert.equal(rejected.result.reason, 'fix-verification-failed')
  assert.equal(rejected.labels.some(l => /^build[:#]/.test(l)), false, 'nothing is built for a batch its checks reject')
})

test('a build directory left behind is logged', async () => {
  const { logs } = await run({ reviews: oneValid, candidate: { retained: ['/tmp/b'] } })
  assert.ok(logs.some(l => /build#1-review: cleanup left \/tmp\/b/.test(l)))
})

test('a resumed launch may change the build, keeping the debt and the budget', async () => {
  const first = await run({
    args: { build: 'make a', maxCycles: 3, yieldAfterCycle: true },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' }, dropDoneIds: () => true,
  })
  assert.equal(first.result.state.build, 'make a')
  assert.equal('build' in first.result.state.config, false)
  const { result, logs } = await run({
    args: { build: 'make b', maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' }, dropDoneIds: () => true,
  })
  assert.ok(logs.some(l => l === 'build changed since the last launch: "make a" → "make b"'))
  assert.equal(result.state.cyclesUsed, 2)
  assert.ok(result.state.debt.find(([id]) => id === 1))
})

test('a resumed launch may raise the cycle ceiling, keeping the cycles used', async () => {
  const reviews = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' }
  const first = await run({ args: { maxCycles: 1, yieldAfterCycle: true }, reviews, dropDoneIds: () => true })
  const spent = await run({ args: { maxCycles: undefined, yieldAfterCycle: true, state: first.result.state }, reviews, dropDoneIds: () => true })
  assert.equal(spent.result.reason, 'budget-exhausted', 'an omitted ceiling is the state\'s, not the default')
  const { result, logs } = await run({ args: { maxCycles: 3, yieldAfterCycle: true, state: first.result.state }, reviews, dropDoneIds: () => true })
  assert.ok(logs.includes('cycle ceiling changed since the last launch: 1 → 3, 1 used'))
  assert.equal(result.state.cyclesUsed, 2)
  assert.equal(result.state.maxCycles, 3)
})

test('a fresh launch that names no cycle ceiling takes the default of 32', async () => {
  const { result } = await run({ args: { maxCycles: undefined } })
  assert.equal(result.pass, true)
  assert.equal(result.state.maxCycles, 32)
})

test('a dead code-writer withholds the fix', async () => {
  const { result, logs, labels } = await run({ reviews: oneValid, fix: null })
  assert.equal(result.reason, 'fix-verification-failed')
  assert.equal(labels.some(l => l.startsWith('push#')), false)
  assert.ok(logs.some(l => /lost to dead workers/.test(l)))
  assert.match(rowsOf(summaries(logs)[0])[0][3], /withheld/)
})

test('a fix the verifier rejects is reported unverified, not pushed', async () => {
  const { result, logs, labels, calls } = await run({
    reviews: oneValid, verify: { addresses: false, reason: 'does not address the claim' },
  })
  assert.equal(result.reason, 'fix-verification-failed')
  assert.equal(labels.some(l => l.startsWith('push#')), false)
  assert.match(rowsOf(summaries(logs)[0])[0][3], /unverified: does not address the claim/)
  assert.equal(calls.find(c => c.label.startsWith('check:')).agentType, 'finding-verifier')
})

// Two valid findings in two files: two writers, two verifiers.
const twoValid = { findings: [finding(), finding({ commentId: 2, file: 'src/b.c', line: 2 })], replies: [], bots: 'reviewed' }
const outcomes = (logs) => rowsOf(summaries(logs)[0]).map(r => r[3])

test('a dead or thrown verifier leaves only its own group unverified', async () => {
  for (const opts of [{ verify: (label) => label === 'check:src/a.c' ? null : { addresses: true, reason: 'ok' } }, { throwOn: 'check:src/a.c' }]) {
    const { result, logs, labels } = await run({ reviews: twoValid, ...opts })
    assert.equal(result.reason, 'fix-verification-failed')
    assert.equal(labels.some(l => l.startsWith('push#')), false)
    assert.match(outcomes(logs)[0], /unverified: verifier died/)
    assert.match(outcomes(logs)[1], /^fixed/)
  }
})

test('a thrown writer is a dead one: its group is withheld and the survivor is still verified', async () => {
  const { result, calls, logs } = await run({
    reviews: twoValid,
    fix: async (label) => { if (label === 'fix:src/a.c') throw new Error('writer exploded'); return {} },
  })
  assert.notEqual(result.reason, 'cycle-threw')
  assert.ok(logs.some(l => /1 fix group\(s\) lost to dead workers/.test(l)))
  assert.deepEqual(calls.filter(c => c.label.startsWith('check:')).map(c => c.label), ['check:src/b.c'])
  assert.match(outcomes(logs)[0], /withheld/)
  assert.match(outcomes(logs)[1], /^fixed/)
})

test('writers share the checkout one at a time: the next starts only after the previous one is verified', async () => {
  const seen = []
  await run({
    reviews: twoValid,
    fix: async (label) => { seen.push(`start ${label}`); await tick(); return {} },
    verify: async (label) => { await tick(); seen.push(`done ${label}`); return { addresses: true, reason: 'ok' } },
  })
  assert.deepEqual(seen, ['start fix:src/a.c', 'done check:src/a.c', 'start fix:src/b.c', 'done check:src/b.c'])
})

test('every live writer is verified, and one dead group blocks the batch before it is built', async () => {
  const { result, calls, logs, labels } = await run({
    reviews: { findings: [...twoValid.findings, finding({ commentId: 3, file: 'src/c.c', line: 3 })], replies: [], bots: 'reviewed' },
    fix: (label) => label === 'fix:src/a.c' ? null : label === 'fix:src/b.c' ? { buildOk: false, notes: 'boom' } : {},
  })
  assert.deepEqual(calls.filter(c => c.label.startsWith('check:')).map(c => c.label).sort(), ['check:src/b.c', 'check:src/c.c'])
  assert.equal(result.reason, 'fix-verification-failed')
  assert.equal(labels.some(l => /^(build[:#]|push#)/.test(l)), false)
  assert.match(outcomes(logs)[0], /withheld/)
})

// A writer's evidenced rejection (#44): judged again next cycle, never dismissed by the writer's word.
const rejecting = (...ids) => () => ({ rejected: ids.map(id => ({ id, evidence: `make test passes on HEAD for ${id}` })) })

test('a finding its writer rejects is held, judged again next cycle, and refuted once the challenger agrees', async () => {
  let cycle = 0
  const { calls, labels, logs } = await run({
    reviewsPerCycle: () => ++cycle === 1 ? oneValid
      : { findings: [invalidFinding({ changeReason: 'the writer could not reproduce it' })], replies: [{ commentId: 1, body: 'not reproducible' }], bots: 'reviewed' },
    fix: rejecting('1#1'), args: { autoPush: true, maxCycles: 2 },
  })
  assert.match(calls.find(c => c.label.startsWith('fix:')).prompt, /\n- \[1#1\] src\/a\.c:1 /)
  assert.match(calls.find(c => c.label.startsWith('check:')).prompt, /make no change at all: the writer rejected every issue/)
  assert.equal(labels.some(l => /^(build[:#]|compat#|push#|resolve#)/.test(l)), false, 'nothing to build, check or publish')
  assert.ok(logs.some(l => /1#1 held — its fix writer rejected it with evidence; judged again next cycle/.test(l)), logs.join('\n'))
  assert.match(calls.filter(c => c.label.startsWith('reviews#'))[1].prompt, /"rejection":\{"sha":"[0-9a-f]{40}","evidence":"make test passes on HEAD for 1#1"\}/)
  assert.ok(labels.includes('challenge#2') && labels.includes('replies#2'), 'the reversal is challenged, then the refutation posts')
})

test('a rejected point holds its whole comment: the fixed sibling is pushed, but no fix note resolves the thread', async () => {
  const { result, calls, labels, logs } = await run({
    reviews: { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' },
    fix: rejecting('1#2'), args: { autoPush: true, maxCycles: 1 },
  })
  assert.match(calls.find(c => c.label.startsWith('check:')).prompt, /address these issues:\n- \[1#1\] .*The writer left these unfixed, rejected:\n- \[1#2\] .*every issue to address is addressed and no change serves only a rejected issue/s)
  assert.ok(labels.some(l => l.startsWith('push#')))
  assert.equal(labels.some(l => l.startsWith('resolve#')), false)
  assert.notEqual(result.pass, true)
  const rows = rowsOf(summaries(logs)[0])
  assert.match(rows.find(r => r[1].includes('src/a.c:1'))[3], /^fixed \+ pushed/)
  const rejectedRow = rows.find(r => r[1].includes('src/a.c:2'))
  assert.equal(rejectedRow[2], 'valid')
  assert.match(rejectedRow[3], /^held: its fix writer rejected it with evidence/)
  assert.deepEqual([result.rollup.findings.fixed, result.rollup.findings.held, result.rollup.findings.open], [1, 1, 0], 'reported held, as the state holds it')
  assert.equal(result.observation.reviews.findings.find(f => f.findingId === '1#2').hold, 'its fix writer rejected it with evidence; judged again next cycle')
})

test('a rejection whose verifier still sees an edit names its scope uncommitted (#557)', async () => {
  const { result, labels } = await run({ reviews: oneValid, fix: rejecting('1#1'), verify: { addresses: false, reason: 'src/a.c still has an edit' }, args: { autoPush: true, maxCycles: 1 } })
  assert.equal(result.reason, 'fix-verification-failed')
  assert.deepEqual(result.uncommitted, ['src/a.c'], 'the edit the verifier saw is left for the caller, named')
  assert.equal(labels.some(l => /^(build[:#]|compat#|push#)/.test(l)), false, 'nothing of it is built or published')
})

test('a second rejection of the same finding, across a resumed launch, stops for the caller', async () => {
  const first = await run({ reviews: oneValid, fix: rejecting('1#1'), args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true } })
  assert.equal(first.result.reason, 'yielded')
  const again = await run({ reviews: oneValid, fix: rejecting('1#1'), args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state } })
  assert.equal(again.result.reason, 'fix-verification-failed')
  assert.match(again.result.detail, /^1#1: rejected again by its writer — make test passes on HEAD for 1#1/)
  assert.deepEqual(again.result.uncommitted, [], 'a writer that rejected its only finding left nothing uncommitted')
  const rewrittenEnd = { ...oneValid, findings: [finding({ commentDigest: 'd1new', commentAliases: ['d1'] })] }
  const aliased = await run({ reviews: rewrittenEnd, fix: rejecting('1#1'), args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state } })
  assert.equal(aliased.result.reason, 'fix-verification-failed', 'a digest CodeRabbit only rewrote the end of is the same body')
  const dry = await run({ reviews: oneValid, fix: rejecting('1#1'), args: { autoPush: false, maxCycles: 3, yieldAfterCycle: true } })
  assert.deepEqual([dry.result.dryRun, dry.result.reason], [true, 'dry-run'])
  const afterDry = await run({ reviews: oneValid, fix: rejecting('1#1'), args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: dry.result.state } })
  assert.equal(afterDry.result.reason, 'fix-verification-failed', 'a dry run keeps the rejection it verified')
  // An answered comment owes no debt: only the hold keeps a twice-rejected finding outstanding (#44).
  const answered = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 6, yieldAfterCycle: true } })
  const at = { head: answered.result.state.expectedHead, prHead: answered.result.state.expectedHead }
  const once = await run({ reviews: oneValid, fix: rejecting('1#1'), preflight: at, args: { autoPush: true, maxCycles: 6, yieldAfterCycle: true, state: answered.result.state } })
  const twice = await run({ reviews: oneValid, fix: rejecting('1#1'), preflight: at, args: { autoPush: true, maxCycles: 6, yieldAfterCycle: true, state: once.result.state } })
  assert.equal(twice.result.reason, 'fix-verification-failed')
  assert.deepEqual(twice.result.state.holds.map(([id, h]) => [id, h.reason]), [['1#1', 'its fix writer rejected it again; the caller decides']])
  const omitted = await run({ reviews: { findings: [], replies: [], bots: 'reviewed' }, preflight: at, args: { autoPush: true, maxCycles: 6, yieldAfterCycle: true, state: twice.result.state } })
  assert.notEqual(omitted.result.pass, true, 'a harvest that drops the finding settles nothing')
})

test('a rejection of an issue the writer was not given, or in the CI lane, is an unverified fix', async () => {
  const stray = await run({ reviews: oneValid, fix: rejecting('9#9') })
  assert.equal(stray.result.reason, 'fix-verification-failed')
  assert.match(outcomes(stray.logs)[0], /unverified: the writer rejected an issue it was not given/)
  const ci = await run({
    reviews: { findings: [], replies: [], bots: 'reviewed' }, fix: rejecting('ci:0:build / arm'),
    ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'build / arm', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }] },
  })
  assert.equal(ci.result.reason, 'fix-verification-failed')
  assert.equal(ci.labels.some(l => l.startsWith('push#')), false)
})

test('a batch that breaks, or may break, code relying on it is not published', async () => {
  for (const [compat, why] of [
    [{ compatible: false, evidence: 'test/hil/mtp_raw.py expects 0x2001' }, /unverified: breaks code that relies on it: test\/hil/],
    [{ compatible: null, evidence: 'no search ran' }, /unverified: compatibility not established: no search ran/],
    [null, /unverified: compatibility verifier died/],
  ]) {
    const { result, logs, labels } = await run({ reviews: twoValid, compat })
    assert.equal(result.reason, 'fix-verification-failed')
    assert.equal(labels.some(l => /^(recheck|commit|push)#/.test(l)), false, 'nothing is committed or pushed')
    for (const o of outcomes(logs)) assert.match(o, why, 'every fix in the batch carries the reason')
  }
  const { result } = await run({ reviews: twoValid, throwOn: 'compat#' })
  assert.equal(result.reason, 'fix-verification-failed', 'a thrown verifier is a dead one')
})

test('one compatibility check per batch sees every change and the writers\' notes, before anything is committed', async () => {
  const { result, calls, labels } = await run({
    reviews: twoValid, fix: (label) => ({ notes: `changed the status code in ${label.slice(4)}` }),
  })
  assert.equal(result.history[0].reviewPush.sha, shaFor(1), 'the checked batch is published')
  const compat = calls.filter(c => c.label.startsWith('compat#'))
  assert.deepEqual(compat.map(c => c.label), ['compat#1-review'])
  assert.match(compat[0].prompt, /src\/a\.c, src\/b\.c/)
  assert.match(compat[0].prompt, /changed the status code in src\/a\.c[\s\S]*changed the status code in src\/b\.c/)
  assert.ok(labels.indexOf('compat#1-review') < labels.indexOf('recheck#1-review'))
})

test('consumers inside the batch\'s own files are searched too', async () => {
  const { calls } = await run({ reviews: oneValid })
  const prompt = calls.find(c => c.label.startsWith('compat#')).prompt
  assert.match(prompt, /search the whole repository, those paths included/)
})

test('the CI lane gets its own compatibility check', async () => {
  const { calls } = await run({
    args: { yieldAfterCycle: true, maxCycles: 3 },
    ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'build / arm', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }] },
  })
  assert.deepEqual(calls.filter(c => c.label.startsWith('compat#')).map(c => c.label), ['compat#1-ci'])
})

test('a batch already failing its own checks pays for no compatibility check', async () => {
  const { labels } = await run({ reviews: oneValid, verify: { addresses: false, reason: 'no' } })
  assert.equal(labels.some(l => l.startsWith('compat#')), false)
})

test('the writer keeps outside expectations and reports the change they would need', async () => {
  const { calls } = await run({ reviews: oneValid })
  assert.match(calls.find(c => c.label.startsWith('fix:')).prompt,
    /never edit it or its assertion to fit; report the change it would need as out of scope/)
})

test('groups the overlap merge joins get one writer and one verifier, and every finding keeps its row', async () => {
  // Two CI failures with different scope keys that both name src/a.c: two groups
  // from groupWork, one after the merge.
  const { result, calls, logs } = await run({
    args: { yieldAfterCycle: true, maxCycles: 3 },
    ci: { status: 'red', infraRerun: [], realFailures: [
      { check: 'build / arm', firstError: 'boom in a', files: ['src/a.c'], verdict: 'real' },
      { check: 'build / riscv', firstError: 'boom in the bsp', files: ['hw/bsp/x/board.c', 'src/a.c'], verdict: 'real' },
    ] },
  })
  assert.equal(calls.filter(c => c.label.startsWith('fix:')).length, 1)
  const check = calls.filter(c => c.label.startsWith('check:'))
  assert.equal(check.length, 1)
  assert.match(check[0].prompt, /boom in a[\s\S]*boom in the bsp/, 'both issues in the one verification')
  assert.equal(result.history[0].ciFixes.length, 1)
  assert.equal(result.history[0].ciFixes[0].ids.length, 2, 'both original ids ride on the one fix')
  assert.deepEqual(outcomes(logs).map(o => /^fixed/.test(o)), [true, true])
})

test('a dry run leaves the fix uncommitted', async () => {
  const { result, logs, labels } = await run({ reviews: oneValid, args: { autoPush: false } })
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
  assert.equal(labels.some(l => l.startsWith('push#') || l.startsWith('replies#')), false)
  assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed, uncommitted/)
})

test('a dry run dispatches no publisher and no posting agent', async () => {
  // The harness default is autoPush: true — the workflow's own default is the
  // dry run, and this is what that authorization withholds.
  const { result, labels } = await run({
    args: { autoPush: false },
    reviews: {
      findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })],
      replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed',
    },
  })
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
  for (const l of labels) {
    assert.ok(!/^(push#|recheck#|replies#|resolve#)/.test(l), `${l} ran in a dry run`)
  }
})

test('a review fix needing a protected path is withheld, its other paths included', async () => {
  const { result, logs, labels } = await run({
    args: { protected: '^test/hil/[^/]+\\.json$' },
    reviews: { findings: [finding({ file: 'test/hil/tinyusb.json' })], replies: [], bots: 'reviewed' },
  })
  // #369: no writer ran, so the stop names the withheld fixes, not an unverified one left uncommitted.
  assert.equal(result.reason, 'fixes-withheld')
  assert.deepEqual(result.withheld, [{ scope: 'test/hil/tinyusb.json', ids: [result.withheld[0].ids[0]], why: 'a path it needs was refused',
    refused: [{ path: 'test/hil/tinyusb.json', why: "protected, the caller's to change" }] }])
  assert.ok(logs.some(l => /no review-lane fix pushed; the withheld ones left for the caller — nothing left uncommitted/.test(l)), logs.join('\n'))
  assert.equal(logs.some(l => /left uncommitted for the caller's review/.test(l)), false)
  assert.equal(labels.some(l => l.startsWith('fix:')), false, 'no fixer may be dispatched for a protected path')
  assert.ok(logs.some(l => /test\/hil\/tinyusb\.json refused — protected, the caller's to change/.test(l)), logs.join('\n'))
  assert.ok(logs.some(l => /a path it needs was refused — withheld for the caller/.test(l)))
  assert.match(rowsOf(summaries(logs)[0])[0][3], /withheld/)
  // A fix that also needs a source file is not narrowed to it: without the protected test it is withheld too.
  const both = await run({
    args: { protected: '^test/hil/[^/]+\\.json$' },
    reviews: { findings: [finding({ fixFiles: ['src/a.c', 'test/hil/tinyusb.json'] })], replies: [], bots: 'reviewed' },
  })
  assert.equal(both.labels.some(l => l.startsWith('fix:')), false, both.labels.join(' '))
  assert.equal(both.result.reason, 'fixes-withheld')
  // A writer that ran beside a withheld fix leaves its edit uncommitted: the unverified stop, the withheld one listed.
  const mixed = await run({
    args: { protected: '^test/hil/[^/]+\\.json$' },
    reviews: { findings: [finding({ commentId: 1, file: 'test/hil/tinyusb.json' }), finding({ commentId: 2, file: 'src/b.c' })],
      replies: [], bots: 'reviewed' },
    verify: { addresses: false, reason: 'misses the point' },
  })
  assert.equal(mixed.result.reason, 'fix-verification-failed')
  assert.deepEqual(mixed.result.withheld.map(w => w.scope), ['test/hil/tinyusb.json'])
  assert.ok(mixed.logs.some(l => /review-lane fixes left uncommitted for the caller's review/.test(l)), mixed.logs.join('\n'))
  // A dry run that withheld every fix changed nothing either.
  const dry = await run({ args: { protected: '^test/hil/[^/]+\\.json$', autoPush: false },
    reviews: { findings: [finding({ file: 'test/hil/tinyusb.json' })], replies: [], bots: 'reviewed' } })
  assert.equal(dry.result.reason, 'fixes-withheld')
  assert.equal(dry.logs.some(l => /left uncommitted \(dry run\)/.test(l)), false, dry.logs.join('\n'))
  // Writers that all died may have edited: still the unverified stop, with the checkout to inspect.
  const dead = await run({ reviews: oneValid, fix: null })
  assert.equal(dead.result.reason, 'fix-verification-failed')
  assert.ok(dead.logs.some(l => /every writer died, so inspect the checkout for any edit they made/.test(l)), dead.logs.join('\n'))
})

// The guard rails that gate a PR are protected without any `protected` argument; a repo's regex adds to them.
// A tracked symlink `.agents` lists bare; Claude Code and Codex read a nested `.claude/` or `.agents/` too.
const BASELINE_PATHS = ['.github/workflows/x.yml', '.claude/skills/a/SKILL.md', '.agents/skills/a/SKILL.md', '.agents', '.claude', 'src/.claude/x.md',
  'src/.agents', 'CLAUDE.md', 'sub/AGENTS.md', 'REVIEW.md', 'docs/REVIEW.md', '.pre-commit-config.yaml']
const NEAR_MISSES = ['docs/CLAUDE.md.bak', 'docs/MYCLAUDE.md', 'src/.pre-commit-config.yaml', '.github/ISSUE_TEMPLATE/x.md', '.agentsx/a.md', '.agents.md',
  'my.claude/x.md', 'src/.claudex', 'src/a.c']
const PROTECTED = { protected: '^test/hil/[^/]+\\.json$' }
const toldRe = (fix) => new RegExp(fix.prompt.match(/never modify a path matching (.*) — it is the caller's/)[1])
const fixFor = (file, args = {}) => run({ args, reviews: { findings: [finding({ file })], replies: [], bots: 'reviewed' } })
const assertWithheld = ({ result, labels }, file, what) => {
  assert.equal(result.reason, 'fixes-withheld', what)
  assert.deepEqual(result.withheld[0].refused, [{ path: file, why: "protected, the caller's to change" }], what)
  assert.equal(labels.some(l => l.startsWith('fix:')), false, what)
}
const assertFixed = ({ result, labels }, file, what) => {
  assert.equal(result.withheld, undefined, what)
  assert.deepEqual(labels.filter(l => l.startsWith('fix:')), [`fix:${file}`], what)
}

test('with no protected argument, a review fix needing a baseline path is withheld; a near-miss name is fixed', async () => {
  for (const file of BASELINE_PATHS) assertWithheld(await fixFor(file), file, file)
  for (const file of NEAR_MISSES) assertFixed(await fixFor(file), file, file)
  const told = toldRe((await fixFor('src/a.c')).calls.find(c => c.label.startsWith('fix:')))
  assert.deepEqual(['.github/workflows/x.yml', 'src/a.c'].map(f => told.test(f)), [true, false], 'the writer is told the baseline')
})

test("a repo's protected regex adds to the baseline, never replaces it", async () => {
  for (const file of ['test/hil/tinyusb.json', '.github/workflows/x.yml', 'sub/CLAUDE.md', '.pre-commit-config.yaml']) assertWithheld(await fixFor(file, PROTECTED), file, file)
  for (const file of ['src/a.c', 'test/other.json']) assertFixed(await fixFor(file, PROTECTED), file, file)
})

test("with no protected argument, a CI fix's guess at a baseline path is dropped and the rest fixed", async () => {
  const { result, calls, logs } = await run({
    ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'lint', firstError: 'boom', files: ['.github/workflows/ci.yml', 'src/a.c'], verdict: 'real' }] },
  })
  assert.match(calls.find(c => c.label.startsWith('fix:')).prompt, /Scope: src\/a\.c\n/)
  assert.ok(logs.some(l => /\.github\/workflows\/ci\.yml dropped — protected, the caller's to change/.test(l)), logs.join('\n'))
  assert.equal(result.withheld, undefined)
  assert.equal(result.history[0].ciPush.pass, true, logs.join('\n'))
})

test('with no protected argument, the publisher refuses an owned baseline path a broken scope filter let through', async () => {
  const filter = `isProtected(f) ? "protected, the caller's to change"`
  assert.ok(body.includes(filter), 'the scope filter this case disables')
  const { result, labels, logs } = await run({ body: body.replace(filter, 'false ? ""'), reviews: { findings: [finding({ file: 'AGENTS.md' })], replies: [], bots: 'reviewed' } })
  assert.deepEqual(labels.filter(l => l.startsWith('fix:')), ['fix:AGENTS.md'])
  assert.ok(logs.includes('push#1-review: refusing to publish — protected path in scope: AGENTS.md'), logs.join('\n'))
  assert.equal(labels.some(l => /^(commit|push)#/.test(l)), false, labels.join(' '))
  assert.equal(result.history[0].reviewPushFailed.detail, 'protected path in scope: AGENTS.md', JSON.stringify(result.history[0]))
})

// #608: one review finding on a protected path beside findings a writer may fix.
const beside = (...others) => ({ findings: [finding({ commentId: 1, file: 'test/hil/tinyusb.json' }), ...others], replies: [], bots: 'reviewed' })
const WITHHELD_ONE = [{ scope: 'test/hil/tinyusb.json', ids: ['1#1'], why: 'a path it needs was refused',
  refused: [{ path: 'test/hil/tinyusb.json', why: "protected, the caller's to change" }] }]

test('verified fixes beside a withheld one are built, checked, pushed and answered; the withheld one is named, never fixed or answered (#608)', async () => {
  for (const others of [[finding({ commentId: 2, file: 'src/b.c' })], [finding({ commentId: 2, file: 'src/b.c' }), finding({ commentId: 3, file: 'src/c.c' })]]) {
    const { result, logs, labels, calls } = await run({ args: { ...PROTECTED, maxCycles: 3 }, reviews: beside(...others) })
    const paths = others.map(f => f.file)
    assert.equal(result.reason, 'fixes-withheld', logs.join('\n'))
    assert.deepEqual(result.withheld, WITHHELD_ONE)
    assert.deepEqual([result.history[0].reviewPush.pass, result.history[0].reviewPush.sha], [true, shaFor(1)])
    assert.equal(result.uncommitted, undefined, 'nothing is left uncommitted')
    assert.deepEqual(labels.filter(l => l.startsWith('fix:')), paths.map(p => `fix:${p}`))
    assert.ok(labels.includes('build#1-review') && labels.includes('compat#1-review'), labels.join(', '))
    assert.deepEqual(pathLine(calls.find(c => c.label === 'commit#1-review').prompt), paths, 'the commit holds only the verified paths')
    assert.ok(labels.includes('push#1-review'))
    assert.deepEqual(manifestOf(calls, 'resolve#1').map(x => x.commentId), others.map(f => f.commentId), 'fix notes for the verified findings only')
    assert.ok(logs.some(l => /review-lane fixes verified and pushed in [0-9a-f]{8}; the rest withheld for the caller — nothing left uncommitted/.test(l)), logs.join('\n'))
    assert.equal(logs.some(l => /left uncommitted for the caller's review/.test(l)), false)
    assert.equal(labels.some(l => /#2/.test(l)), false, 'no further cycle: it would withhold the same fix again')
    const rows = rowsOf(summaries(logs)[0])
    assert.match(rows.find(r => r[1].includes('test/hil/tinyusb.json'))[3], /^withheld/)
    for (const p of paths) assert.match(rows.find(r => r[1].includes(p))[3], /^fixed \+ pushed/)
    assert.equal(result.state.expectedHead, shaFor(1))
    assert.deepEqual(result.state.holds, [], 'a withheld finding is no caller hold: a launch with another scope may fix it')
  }
})

test('a comment holding a verified and a withheld finding gets no fix note, its thread left open (#608)', async () => {
  const { result, labels } = await run({ args: PROTECTED, reviews: beside(finding({ commentId: 1, file: 'src/b.c', line: 2 })) })
  assert.equal(result.reason, 'fixes-withheld')
  assert.ok(labels.includes('push#1-review'), 'the verified fix is still published')
  assert.deepEqual(labels.filter(l => l.startsWith('resolve#')), [], 'no "Fixed" reply resolves a thread still owing the withheld fix')
  assert.deepEqual(result.withheld.map(w => w.ids), [['1#1']])
})

test('beside a withheld fix, an eligible fix that fails its build or compatibility, or a dead writer, publishes nothing and names both (#608)', async () => {
  for (const [what, over, reason] of [
    ['build', { fix: { buildOk: false } }, 'fix-verification-failed'],
    ['compat', { compat: { compatible: false, evidence: 'breaks the caller in src/d.c' } }, 'fix-verification-failed'],
    ['verify', { verify: { addresses: false, reason: 'misses the point' } }, 'fix-verification-failed'],
    ['dead writer', { fix: null }, 'fix-verification-failed'],
    ['unbuildable', { buildPlan: null }, 'build-unverifiable'],
  ]) {
    const { result, labels } = await run({ args: PROTECTED, reviews: beside(finding({ commentId: 2, file: 'src/b.c' })), ...over })
    assert.equal(result.reason, reason, what)
    assert.deepEqual(result.withheld, WITHHELD_ONE, what)
    assert.deepEqual(result.uncommitted, ['src/b.c'], what)
    assert.equal(labels.some(l => /^(commit#|push#|resolve#)/.test(l)), false, `${what}: ${labels.join(', ')}`)
  }
})

test('beside a withheld fix, a dry run, a push failure and a person\'s comment keep their own stop and carry the withheld one (#608)', async () => {
  const reviews = beside(finding({ commentId: 2, file: 'src/b.c' }))
  const dry = await run({ args: { ...PROTECTED, autoPush: false }, reviews })
  assert.deepEqual([dry.result.reason, dry.result.withheld], ['dry-run', WITHHELD_ONE])
  assert.equal(dry.labels.some(l => /^(commit#|push#|resolve#)/.test(l)), false, dry.labels.join(', '))
  const refused = await run({ args: PROTECTED, reviews, push: null })
  assert.deepEqual([refused.result.reason, refused.result.withheld], ['push-failed', WITHHELD_ONE])
  assert.equal(refused.labels.some(l => l.startsWith('resolve#')), false)
  // A person's comment read after the push, before the fix note: the push stands, the note waits, the hold's reason stops.
  const trace = []
  const held = await run({ args: PROTECTED, reviews, trace,
    humans: () => trace.some(c => c.label.startsWith('push#')) ? [{ kind: 'inline', id: 46, author: 'HiFiPhile', url: 'https://github.com/o/r/pull/1#discussion_r46',
      path: 'src/b.c', line: 1, createdAt: at(0), digest: 'a1b2c3d4e5f6' }] : [] })
  assert.deepEqual([held.result.reason, held.result.withheld], ['human-review-pending', WITHHELD_ONE])
  assert.ok(held.labels.includes('push#1-review'))
  assert.deepEqual(held.labels.filter(l => l.startsWith('resolve#')), [])
  assert.equal(held.result.state.expectedHead, shaFor(1), 'the publication is kept')
})

test('a launch resumed after the verified fixes were published repairs none of them again (#608)', async () => {
  const first = await run({ args: { ...PROTECTED, maxCycles: 4 }, reviews: beside(finding({ commentId: 2, file: 'src/b.c' })) })
  assert.equal(first.result.reason, 'fixes-withheld')
  const state = first.result.state
  const after = beside(finding({ commentId: 2, file: 'src/b.c', verdict: 'stale', fixedBy: shaFor(1) }))
  const { result, labels } = await run({ reviews: after, preflight: { head: state.expectedHead, prHead: state.expectedHead },
    args: { ...PROTECTED, maxCycles: 4, state } })
  assert.equal(labels.some(l => /^(fix:|commit#|push#|resolve#|replies#)/.test(l)), false, labels.join(', '))
  assert.deepEqual([result.reason, result.withheld], ['fixes-withheld', WITHHELD_ONE])
})

test('a CI fix beside one with no file scope is pushed, and the lane stops naming the withheld one (#608)', async () => {
  const { result, labels, logs } = await run({
    args: { maxCycles: 3 }, scope: [],
    ci: { status: 'red', infraRerun: [], realFailures: [
      { check: 'build / arm', firstError: 'error in src/a.c', files: ['src/a.c'], verdict: 'real' },
      { check: 'lint', firstError: 'something failed', files: [], verdict: 'real' },
    ] },
  })
  assert.equal(result.reason, 'fixes-withheld', logs.join('\n'))
  assert.deepEqual(result.withheld, [{ scope: 'lint', ids: ['ci:1:lint'], why: 'no file scope determinable' }])
  assert.deepEqual([result.history[0].ciPush.pass, result.history[0].ciPush.sha], [true, shaFor(1)])
  assert.deepEqual(labels.filter(l => l.startsWith('fix:')), ['fix:src/a.c'])
  assert.ok(labels.includes('push#1-ci'))
  assert.equal(labels.some(l => /#2/.test(l)), false, 'no further cycle')
})

test('the publisher stages exactly the owned paths, never a protected one', async () => {
  const { result, calls } = await run({
    args: { protected: 'rig\\.json$' },
    reviews: {
      findings: [finding({ commentId: 1, file: 'hw/bsp/stm32f4/family.c' })],
      replies: [], bots: 'reviewed',
    },
  })
  const fix = calls.find(c => c.label.startsWith('fix:'))
  const told = toldRe(fix)
  assert.deepEqual(['hw/rig.json', '.github/workflows/ci.yml', 'hw/bsp/stm32f4/family.c'].map(f => told.test(f)), [true, true, false], 'the union of the baseline and the caller\'s regex')
  // Staging is the commit agent's turn now; the push agent only ships a made SHA.
  const commit = calls.find(c => c.label === 'commit#1-review')
  assert.ok(commit)
  assert.deepEqual(pathLine(commit.prompt), ['hw/bsp/stm32f4/family.c'], 'commits.py commits exactly these; a protected path must never reach the index')
  assert.match(commit.prompt, /no trailer or line crediting an agent, model, tool or session/)
  assert.match(commit.prompt, /Do not push\. Change nothing else/)
  assert.match(commit.prompt, /On branch claude\/foo/)
  const push = calls.find(c => c.label === 'push#1-review')
  // The exact refspec is the point: pushing the branch would publish whatever
  // HEAD became after the audit, not the commit that was audited.
  assert.ok(push.prompt.includes(`push.py --remote 'origin' --branch 'claude/foo' --sha ${shaFor(1)} --push-url 'git@github.com:hathach/tinyusb.git' --open-pr 3888 --repo 'hathach/tinyusb'\``), push.prompt)
  assert.match(push.prompt, /Committing, amending and forcing nothing/)
  assert.equal(result.history[0].reviewPush.sha, shaFor(1))
})

test('the fixer is told to stage nothing, and how to verify', async () => {
  const { calls } = await run({ reviews: oneValid })
  const fix = calls.find(c => c.label.startsWith('fix:'))
  assert.equal(fix.agentType, 'code-writer')
  assert.match(fix.prompt, /Do not push, create a PR, or post an issue or PR comment\./)
  assert.match(fix.prompt, /Do not stage or commit: leave your changes in the working tree for this workflow to publish\./)
  assert.match(fix.prompt, /Verify with the repository's build contract, resolved for your scope; do not invent a command\./)
  assert.doesNotMatch(fix.prompt, /cmake|get_deps|BOARD=/, 'no repository-specific recipe is baked in')
  // Read the expected keys from code-writer's own output contract. A list
  // hardcoded here pins whatever the schema happens to say, which is how `board`
  // came to be rejected: the role always returns it, and this schema forbade it.
  const roleKeys = Object.keys(JSON.parse(readFileSync(new URL('../agents/code-writer.md', import.meta.url), 'utf8')
    .match(/^\{"item".*\}$/m)[0])).sort()
  assert.deepEqual(fix.schema.required.slice().sort(), roleKeys)
  const built = await run({ reviews: oneValid, args: { build: '  make check  ' } })
  const fix2 = built.calls.find(c => c.label.startsWith('fix:'))
  assert.match(fix2.prompt, /Verify with: make check \(a `<BUILD>` placeholder becomes a fresh `mktemp -d`\)\./)
  assert.doesNotMatch(fix2.prompt, /build contract/)
})

test('the CI lane waits out its budget in slices, 30 minutes by default', async () => {
  const sliceCalls = (calls) => calls.filter(c => /^ci:collect#1\.\d+$/.test(c.label))
  const slices = (calls) => sliceCalls(calls)
    .map(c => Number(c.prompt.match(/collect\.py inventory --wait-seconds (\d+)(?: --brief)?(?: --ignore-check '[^']*')* --stop-file '[^']*' --repo 'hathach\/tinyusb' --pr 3888 --head [0-9a-f]{40}`/)[1]))
  const { calls } = await run({ ci: RUNNING, args: { maxCycles: 1 } })
  assert.equal(slices(calls).reduce((a, b) => a + b), 30 * 60)
  const briefs = sliceCalls(calls).map(c => / --brief /.test(c.prompt))
  assert.deepEqual([briefs.slice(0, -1).every(Boolean), briefs.at(-1)], [true, false], 'brief while waiting, whole on the budget\'s last slice')
  assert.equal(calls.some(c => c.label === 'ci:collect#1.full'), false, 'the last slice already read the whole inventory')
  assert.equal(slices(calls)[0], 180, 'short while the review lane may still push')
  assert.equal(calls.find(c => c.label === 'ci:collect#1.1').model, 'haiku')
  const long = await run({ ci: RUNNING, args: { ciWait: 90, maxCycles: 1 } })
  assert.equal(slices(long.calls).reduce((a, b) => a + b), 90 * 60)
  assert.ok(slices(calls).includes(540), 'longer once the review pass is done')
  const green = await run()
  assert.deepEqual(green.labels.filter(l => l.startsWith('ci:')), ['ci:collect#1.1'], 'a settled inventory needs no judge, nor a full read')
})

// Each inventory read's wait in seconds, of one cycle.
const inventoryWaits = (calls, cycle) => calls.filter(c => c.label.startsWith(`ci:collect#${cycle}.`) && / inventory /.test(c.prompt))
  .map(c => Number(c.prompt.match(/inventory --wait-seconds (\d+)/)[1]))

test('a collector killed before its line is retried without its wait, and a failed retry keeps the first error', async () => {
  const killed = await run({ killedAfter: (l) => l === 'ci:collect#1.1', args: { maxCycles: 1 } })
  assert.match(killed.calls.find(c => c.label === 'ci:collect#1.1.retry')?.prompt ?? '', /inventory --wait-seconds 0 /, killed.labels.join(', '))
  assert.equal(killed.result.state.last.ciCollectFailed, undefined)
  // A retry that returns nothing leaves the first attempt's own error.
  const both = await run({ killedAfter: (l) => l === 'ci:collect#1.1', throwOn: (l) => l === 'ci:collect#1.1.retry', args: { maxCycles: 1 } })
  assert.ok(both.labels.includes('ci:collect#1.1.retry'), both.labels.join(', '))
  assert.equal(both.result.state.last.ciCollectFailed.error, 'the script wrote no line (exit 137)')
})

test("a review bot's own check is left to the review lane, and CI settles once the review pass is done (#80)", async () => {
  const onlyBot = { ...RUNNING, pending: 0, registered: 0, waiting: 'none', ignored: ['CodeRabbit'] }
  const reads = (calls) => calls.filter(c => c.label.startsWith('ci:collect#') && / inventory /.test(c.prompt))
  const waited = (calls) => inventoryWaits(calls, 1).reduce((a, b) => a + b, 0)
  const settled = await run({ ci: onlyBot, reviews: WAITING, args: { maxCycles: 2 } })
  assert.ok(reads(settled.calls).length && reads(settled.calls).every(c => / --ignore-check 'CodeRabbit' /.test(c.prompt)), 'every read')
  assert.ok(settled.logs.some(l => l.includes('only CodeRabbit registered on 0f1e2d3, which the review lane waits on')), settled.logs.join('\n'))
  assert.ok(waited(settled.calls) < 30 * 60, 'no whole wait')
  assert.equal(settled.calls.some(c => c.label === 'ci:collect#1.full'), false, 'its brief read stands')
  assert.deepEqual(settled.result.history.map(e => [e.ci.status, e.ciWaited]), [['green', undefined], ['green', undefined]], 'reviews still pending')
  // A review pass that never finished leaves the whole-wait rule.
  const cut = await run({ ci: onlyBot, throwOn: (l) => l.startsWith('reviews#'), args: { maxCycles: 1 } })
  assert.equal(cut.logs.some(l => l.includes('which the review lane waits on')), false, cut.logs.join('\n'))
  assert.ok(cut.calls.some(c => c.label === 'ci:collect#1.full') && reads(cut.calls).every(c => / --ignore-check 'CodeRabbit'/.test(c.prompt)), 'the full read too')
  const retried = await run({ ci: onlyBot, reviews: WAITING, throwOn: (l) => l === 'ci:collect#1.1', args: { maxCycles: 1 } })
  assert.match(retried.calls.find(c => c.label === 'ci:collect#1.1.retry').prompt, /inventory --wait-seconds 0 --brief --ignore-check 'CodeRabbit' /)
  // A real check registered beside it is waited out, and only real checks count toward ci-stuck.
  const real = await run({ ci: { ...RUNNING, ignored: ['CodeRabbit'] }, reviews: WAITING, args: { maxCycles: 1 } })
  assert.equal(waited(real.calls), 30 * 60)
  const stuck = await run({ ci: { ...RUNNING, pending: 2, waiting: 'same', ignored: ['CodeRabbit'] }, args: { maxCycles: 4 } })
  assert.equal(stuck.result.reason, 'ci-stuck')
  // Only when the review lane waits on CodeRabbit.
  for (const args of [{ reviewers: [] }, { reviewers: ['greptile'] },
    { reviewers: ['coderabbit', 'greptile'], autoRun: ['greptile'] }]) {
    const { calls } = await run({ ci: onlyBot, args: { ...args, maxCycles: 1 } })
    assert.ok(reads(calls).length && reads(calls).every(c => !/--ignore-check/.test(c.prompt)), JSON.stringify(args))
  }
})

test('CI that saw nothing move through two whole waits on one head stops ci-stuck, across a resume too', async () => {
  const stuck = { ...RUNNING, pending: 2, waiting: 'same' }
  const { result, logs } = await run({ ci: stuck, args: { maxCycles: 4 } })
  assert.equal(result.reason, 'ci-stuck')
  assert.equal(result.cycles, 2)
  assert.deepEqual([result.head, result.pending], [HEAD, 2])
  assert.ok(logs.some(l => l.includes('still running with the same 2 pending check(s) after two whole waits')), logs.join('\n'))
  const moving = await run({ ci: RUNNING, args: { maxCycles: 3 } })
  assert.equal(moving.result.reason, 'budget-exhausted', 'a wait that saw CI move re-arms')
  // A wait cut short by the review lane is no whole wait.
  const cut = await run({ ci: stuck, throwOn: (l) => l.startsWith('reviews#'), args: { maxCycles: 3 } })
  assert.notEqual(cut.result.reason, 'ci-stuck')
  // Chained single-cycle launches carry the last whole wait in the state.
  const first = await run({ ci: stuck, args: YIELD })
  assert.deepEqual(first.result.state.last.ciWaited, { head: HEAD, registered: 1, pending: 2, waiting: 'same' })
  const second = await run({ ci: stuck, args: { ...YIELD, state: first.result.state } })
  assert.equal(second.result.reason, 'ci-stuck')
  const other = await run({ ci: { ...stuck, waiting: 'other' }, args: { ...YIELD, state: first.result.state } })
  assert.equal(other.result.reason, 'yielded')
  // The sealed state is canonical JSON: its key order is no part of what the wait saw.
  const { head, registered, pending, waiting } = first.result.state.last.ciWaited
  const reordered = seal({ ...first.result.state, last: { ...first.result.state.last, ciWaited: { waiting, pending, registered, head } } })
  assert.equal((await run({ ci: stuck, args: { ...YIELD, state: reordered } })).result.reason, 'ci-stuck')
  // A slice its relay retried ran without its wait: no whole wait, on either kind of head.
  const retried = (l) => /^ci:collect#\d+\.1$/.test(l)
  const short = await run({ ci: stuck, throwOn: retried, args: { maxCycles: 3, ciWait: 1 } })
  assert.equal(short.result.reason, 'budget-exhausted')
  const none = { ...RUNNING, pending: 0, registered: 0, waiting: 'none' }
  const shortNone = await run({ ci: none, throwOn: retried, args: { maxCycles: 1, ciWait: 1 } })
  assert.notEqual(shortNone.result.pass, true)
})

test('CI stuck through two whole waits asks ci_recover.py once per head; a recovery re-arms, never reads green (#536)', async () => {
  const stuck = { ...RUNNING, pending: 2, waiting: 'same' }
  const recovers = (labels) => labels.filter(l => l.startsWith('cirecover#'))
  const run_ = { runId: 43095438193, attempt: 1, workflow: 'tests', outcome: 'recovered', reason: 'cancelled and re-run: attempt 2 is queued',
    evidence: ['queued since 2026-11-11T20:20:25Z (91 minutes), attempt 1 with no job'], newAttempt: 2, record: '/x/o-r-43095438193-1.json' }
  const recovered = { outcome: 'recovered', detail: 'run 43095438193 attempt 1: recovered', runs: [run_] }
  const { result, logs, labels, calls } = await run({ ci: stuck, ciRecover: recovered, args: { maxCycles: 6 } })
  assert.deepEqual(recovers(labels), ['cirecover#2'])
  const call = calls.find(c => c.label === 'cirecover#2')
  assert.ok(call.prompt.includes(`ci_recover.py --pr 3888 --repo 'hathach/tinyusb' --head ${HEAD} --wait-minutes 30\``), call.prompt)
  assert.deepEqual([call.agentType, call.model], ['relay', 'haiku'])
  assert.ok(call.prompt.includes('with a Bash timeout of 600000 ms'), 'the script keeps within the tool\'s maximum, not its default')
  assert.ok(logs.includes('cycle 2: cirecover#2: recovered (run 43095438193 attempt 1: recovered)'), logs.join('\n'))
  assert.equal(result.reason, 'ci-stuck', 'still pending two whole waits after the re-run: stuck, never green')
  assert.equal(result.cycles, 4)
  assert.notEqual(result.pass, true)
  assert.deepEqual(result.ciRecovery, recovered, 'the stop names the recovery made on the head')
  for (const [answer, outcome] of [[{ outcome: 'none', detail: 'run 1 attempt 1: skipped, its attempt 1 has 2 job(s)', runs: [] }, 'none'],
    [{ outcome: 'uncertain', detail: 'run 1 attempt 1: uncertain, the cancel has not completed the run', runs: [] }, 'uncertain'],
    [{ outcome: 'failed', detail: 'run 1 attempt 1: failed, GitHub refused the cancel', runs: [] }, 'failed'],
    [{ outcome: 'withheld', detail: 'run 1 attempt 1: withheld, PR 3888 is OPEN at bbbbbbbbb', runs: [] }, 'withheld'],
    [{ error: 'gh: HTTP 401' }, 'unknown']]) {
    const r = await run({ ci: stuck, ciRecover: answer, args: { maxCycles: 4 } })
    assert.deepEqual([r.result.reason, r.result.cycles, recovers(r.labels)], ['ci-stuck', 2, ['cirecover#2']], outcome)
    assert.equal(r.result.ciRecovery.outcome, outcome)
  }
  const completed = { outcome: 'completed', detail: 'run 1 attempt 1: completed, attempt 1 completed success', runs: [] }
  const settled = await run({ ci: stuck, ciRecover: completed, args: { maxCycles: 6 } })
  assert.deepEqual([settled.result.reason, settled.result.cycles, recovers(settled.labels)], ['ci-stuck', 4, ['cirecover#2']],
    'a run that completed rather than cancelled re-arms the wait like a recovery')
  assert.ok(settled.logs.includes(`cycle 2: CI on ${HEAD.slice(0, 7)}: orphaned run(s) completed after the cancel — waiting on them`), settled.logs.join('\n'))
  const dead = await run({ ci: stuck, ciRecover: null, args: { maxCycles: 4 } })
  assert.deepEqual(recovers(dead.labels), ['cirecover#2', 'cirecover#2.retry'], 'a lost line gets one fresh relay: the script dedupes its own steps')
  assert.equal(dead.result.ciRecovery.outcome, 'unknown')
  const moving = await run({ ci: RUNNING, args: { maxCycles: 3 } })
  assert.deepEqual(recovers(moving.labels), [], 'only where ci-stuck would stop')
})

test('a GitHub rate limit on the recovery stops github-rate-limited, not ci-stuck, and is not the head\'s one recovery (#689)', async () => {
  const stuck = { ...RUNNING, pending: 2, waiting: 'same' }
  const recovers = (labels) => labels.filter(l => l.startsWith('cirecover#'))
  const rateLimit = { observedAt: at(30), resetAt: at(60), secondary: false }
  const skipped = { runId: 43095438193, attempt: 1, workflow: 'tests', outcome: 'skipped', reason: 'nothing was sent', evidence: [], newAttempt: null, record: null }
  const sent = { ...skipped, outcome: 'uncertain', reason: 'no step in it is sent again', record: '/x/o-r-43095438193-1.json' }
  for (const answer of [{ outcome: 'limited', detail: 'run 43095438193 attempt 1: skipped', runs: [skipped], rateLimit },
    { outcome: 'uncertain', detail: 'run 43095438193 attempt 1: uncertain', runs: [sent], rateLimit }, { error: 'gh: API rate limit exceeded', rateLimit }]) {
    const what = answer.outcome ?? 'an error line'
    const { result, labels } = await run({ ci: stuck, ciRecover: answer, args: { maxCycles: 6 } })
    assert.deepEqual([result.reason, recovers(labels)], ['github-rate-limited', ['cirecover#2']], what)
    assert.deepEqual(result.rateLimit, { error: answer.error ?? answer.detail, ...rateLimit }, what)
    // Past the reset the relaunch asks the script again, which dedupes its own steps.
    const again = await run({ ci: stuck, ciRecover: { outcome: 'none', detail: 'nothing', runs: [] }, args: { maxCycles: 6, state: result.state } })
    assert.deepEqual([again.result.reason, recovers(again.labels).length], ['ci-stuck', 1], what)
  }
})

const GATED = ['Build (run 43344617970, completed/action_required: awaiting maintainer approval)',
  'HIL (run 43344617967, completed/action_required: awaiting maintainer approval)']
const AWAITING = { status: 'awaiting-approval', pending: 2, registered: 4, awaitingApproval: GATED, infraRerun: [], realFailures: [] }
const REAL = { check: 'build / arm', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }

test('Actions runs awaiting approval alone stop the launch at once, naming them, never green and never waited on (#545)', async () => {
  const { result, labels, logs } = await run({ ci: AWAITING, args: { maxCycles: 4 } })
  assert.deepEqual([result.reason, result.cycles, result.head, result.awaitingApproval], ['ci-awaiting-approval', 1, HEAD, GATED], logs.join('\n'))
  assert.notEqual(result.pass, true)
  assert.deepEqual(labels.filter(l => l.startsWith('ci:')), ['ci:collect#1.1'], 'one read: no whole wait, no evidence, no judge')
  assert.equal(labels.some(l => l.startsWith('ci:recover')), false)
  assert.equal(result.history[0].ciWaited, undefined, 'no wait recorded for ci-stuck to compare')
  assert.ok(logs.includes(`cycle 1: CI on ${HEAD.slice(0, 7)} waits for a maintainer to approve ${GATED.join(', ')} — nothing here approves or re-runs them`), logs.join('\n'))
  assert.match(summaries(logs)[0], /^cycle 1 summary — CI awaiting-approval/)
  // Never green: an inventory calling such a head green or running with nothing else pending is no inventory.
  for (const [what, ci] of [['green', { ...GREEN, pending: 2, awaitingApproval: GATED }], ['running', { ...RUNNING, pending: 2, awaitingApproval: GATED }]]) {
    const bad = await run({ ci, args: { maxCycles: 1 } })
    assert.ok(bad.logs.some(l => /CI inventory is inconsistent/.test(l)), `${what}: ${bad.logs.join('\n')}`)
    assert.notEqual(bad.result.pass, true, what)
  }
})

test('Actions runs awaiting approval beside other work wait on it, and a failure is handled first (#545)', async () => {
  // A pending check, or a held run, beside the gate: CI is still running, and ci-stuck reads it without the gate.
  const pending = await run({ ci: { ...RUNNING, pending: 3, registered: 5, waiting: 'same', awaitingApproval: GATED }, args: { maxCycles: 4 } })
  assert.deepEqual([pending.result.reason, pending.result.cycles], ['ci-stuck', 2], pending.logs.join('\n'))
  assert.equal('awaitingApproval' in pending.result, false)
  assert.deepEqual(pending.result.history[0].ciWaited, { head: HEAD, registered: 5, pending: 3, waiting: 'same' })
  assert.equal(pending.logs.some(l => l.includes('approve')), false, pending.logs.join('\n'))
  // A real failure beside the gate: the head is red, and its fix is published before anything stops on the gate.
  const red = await run({ ci: { status: 'red', pending: 2, awaitingApproval: GATED, infraRerun: [], realFailures: [REAL] }, args: { autoPush: true, maxCycles: 1 } })
  assert.ok(red.labels.includes('push#1-ci'), red.labels.join('\n'))
  assert.notEqual(red.result.reason, 'ci-awaiting-approval')
  assert.notEqual(red.result.pass, true)
  // Failures all accepted beside the gate: nothing left to repair, and the gate still stands between the head and a pass.
  const accepted = await run({ ci: { ...redWith(PVS).ci, pending: GATED.length, awaitingApproval: GATED }, args: { acceptedFailures: [byKey()], maxCycles: 1 } })
  assert.deepEqual([accepted.result.pass, accepted.result.reason, accepted.result.awaitingApproval], [false, 'ci-awaiting-approval', GATED], accepted.logs.join('\n'))
  assert.equal('acceptedFailures' in accepted.result, false)
  assert.ok(accepted.logs.includes(`cycle 1: CI on ${HEAD.slice(0, 7)} waits for a maintainer to approve ${GATED.join(', ')} — nothing here approves or re-runs them`), accepted.logs.join('\n'))
  assert.deepEqual(accepted.result.history[0].ci.awaitingApproval, GATED, 'the red report keeps the gates')
  // A rig-side failure beside the gate is a failure first: it stops on that, never passes.
  const rig = await run({ ci: { ...redWith(PVS).ci, pending: GATED.length, awaitingApproval: GATED }, args: { maxCycles: 1 } })
  assert.deepEqual([rig.result.pass, rig.result.reason], [false, 'ci-red-rig-side'], rig.logs.join('\n'))
})

test('a required check the gated run would provide waits on the approval, and a failed ignored one is red first (#545)', async () => {
  // collect.py's inventories for a Build gate, Build and CodeRabbit required, CodeRabbit ignored.
  const build = { context: 'Build', app: -1, state: 'not registered', bucket: 'missing' }
  const coderabbit = { context: 'CodeRabbit', app: -1, state: 'failure', bucket: 'fail' }
  const inconsistent = (r) => r.logs.some(l => /CI inventory is inconsistent/.test(l))
  const gated = await run({ ci: { ...AWAITING, ignored: ['CodeRabbit'], requiredChecks: [build, { ...coderabbit, state: 'success', bucket: 'pass' }] }, args: { maxCycles: 3 } })
  assert.equal(inconsistent(gated), false, gated.logs.join('\n'))
  assert.deepEqual([gated.result.reason, gated.result.cycles, gated.result.awaitingApproval], ['ci-awaiting-approval', 1, GATED], gated.logs.join('\n'))
  const red = await run({ ci: { status: 'red', pending: 2, awaitingApproval: GATED, ignored: ['CodeRabbit'], infraRerun: [], realFailures: [], requiredChecks: [build, coderabbit] }, args: { maxCycles: 3 } })
  assert.equal(inconsistent(red), false, red.logs.join('\n'))
  assert.deepEqual([red.result.reason, red.result.requiredFailed], ['required-check-failed', [{ context: 'CodeRabbit', app: -1 }]], red.logs.join('\n'))
  const running = await run({ ci: { ...RUNNING, pending: 2, awaitingApproval: GATED, requiredChecks: [build] }, args: { maxCycles: 1 } })
  assert.ok(inconsistent(running), `the gate alone is never running for a missing required check: ${running.logs.join('\n')}`)
})

test('a conflicting PR or an unknown mergeability outranks runs awaiting approval (#545)', async () => {
  const conflicting = await run({ ci: { ...AWAITING, status: 'conflicting', mergeable: 'CONFLICTING' }, args: { maxCycles: 3 } })
  assert.equal(conflicting.result.reason, 'pr-conflicting', conflicting.logs.join('\n'))
  const unknown = await run({ ci: { ...AWAITING, status: 'running', mergeable: 'UNKNOWN', waiting: 'same' }, args: { maxCycles: 1 } })
  assert.equal(unknown.logs.some(l => /CI inventory is inconsistent/.test(l)), false, unknown.logs.join('\n'))
  assert.notEqual(unknown.result.reason, 'ci-awaiting-approval')
  assert.notEqual(unknown.result.pass, true)
})

test('a review-lane push supersedes the old head\'s runs awaiting approval; the new head is read again (#545)', async () => {
  let cycle = 0
  const reviewsPerCycle = () => ++cycle === 1 ? oneValid : { findings: [finding({ verdict: 'stale' })], replies: [], bots: 'reviewed' }
  const { result, logs, labels } = await run({ reviewsPerCycle, ci: AWAITING, args: { autoPush: true, maxCycles: 2 } })
  assert.ok(logs.some(l => /cycle 1: review-lane push superseded the CI run/.test(l)), logs.join('\n'))
  assert.ok(labels.includes('ci:collect#2.1'), 'the new head is inventoried')
  assert.deepEqual([result.reason, result.cycles, result.head], ['ci-awaiting-approval', 2, shaFor(1)], logs.join('\n'))
})

test('a required check not yet passed is waited for, never read as green, and stops ci-stuck by name', async () => {
  const missing = { context: 'build', app: -1, state: 'not registered', bucket: 'missing' }
  const none = { ...RUNNING, pending: 0, registered: 0, waiting: 'same', requiredChecks: [missing] }
  const { result, logs } = await run({ ci: none, args: { maxCycles: 4 } })
  assert.equal(result.reason, 'ci-stuck', 'no check registered is no green while one is required')
  assert.deepEqual([result.cycles, result.unmet], [2, ['build']])
  assert.ok(logs.some(l => l.includes('required check(s) not passed: build after two whole waits')), logs.join('\n'))
  const named = await run({ ci: { ...none, requiredChecks: [{ ...missing, app: 42 }] }, args: { maxCycles: 4 } })
  assert.deepEqual(named.result.unmet, ['build (app 42)'])
  const onlyBot = await run({ ci: { ...none, ignored: ['CodeRabbit'] }, reviews: WAITING, args: { maxCycles: 2 } })
  assert.equal(onlyBot.logs.some(l => l.includes('which the review lane waits on')), false, 'nor is the review lane left to wait on it')
  const claimed = await run({ ci: { ...GREEN, requiredChecks: [missing] }, args: { maxCycles: 1 } })
  assert.ok(claimed.logs.some(l => /CI inventory is inconsistent/.test(l)), claimed.logs.join('\n'))
  assert.notEqual(claimed.result.pass, true)
})

test('a failed required check stops required-check-failed, and an accepted failure never covers it', async () => {
  const failed = { context: 'CodeRabbit', app: -1, state: 'failure', bucket: 'fail' }
  const only = await run({ ci: { status: 'red', infraRerun: [], realFailures: [], requiredChecks: [failed] }, args: { maxCycles: 3 } })
  assert.equal(only.result.reason, 'required-check-failed', 'an ignored bot status the CI lane lists no failure for')
  assert.deepEqual(only.result.requiredFailed, [{ context: 'CodeRabbit', app: -1 }])
  assert.equal(only.labels.some(l => l.startsWith('ci:judge#')), false)
  const alone = await run({ ci: { status: 'red', infraRerun: [], realFailures: [], registered: 0, pending: 0, ignored: ['CodeRabbit'], requiredChecks: [failed] }, args: { maxCycles: 3 } })
  assert.equal(alone.result.reason, 'required-check-failed', 'collect.py\'s red with nothing else registered')
  const store = new Map()
  const red = { ci: { ...redWith(PVS).ci, requiredChecks: [{ ...failed, context: 'pvs / analyze' }] } }
  const first = await run({ ...red, store, args: { ...YIELD, acceptedFailures: [byKey()] }, reviews: WAITING })
  const done = await run({ ...red, store, args: { ...YIELD, acceptedFailures: [byKey()], state: first.result.state } })
  assert.equal(done.result.reason, 'required-check-failed', JSON.stringify(done.result.reason))
  assert.equal(done.result.history.at(-1).ci.requiredFailed.length, 1, 'the observation keeps it')
})

test('a head with no check registered after a whole wait is read at once on later cycles, until checks appear', async () => {
  const none = { ...RUNNING, pending: 0, registered: 0, waiting: 'none' }
  const green = await run({ ci: none })
  assert.equal(green.result.pass, true, 'nothing to wait for once the whole wait found no check')
  assert.ok(green.logs.some(l => l.includes('no CI check registered on 0f1e2d3 after a whole 30-minute wait')), green.logs.join('\n'))
  const { calls, result } = await run({ ci: (l) => /^ci:collect#[123]\./.test(l) ? none : RUNNING, reviews: WAITING, args: { maxCycles: 5 } })
  assert.equal(inventoryWaits(calls, 1).reduce((a, b) => a + b), 30 * 60)
  assert.deepEqual([inventoryWaits(calls, 2), inventoryWaits(calls, 3), inventoryWaits(calls, 4)], [[0], [0], [0]], 'read at once, cycle after cycle')
  assert.equal(inventoryWaits(calls, 5).reduce((a, b) => a + b), 30 * 60, 'checks registered since: waited out again')
  assert.deepEqual(result.history.map(e => e.ci.status), ['green', 'green', 'green', 'running', 'running'])
  // Mergeability unknown is no proof that nothing will register.
  const unknown = await run({ ci: { ...none, mergeable: 'UNKNOWN' }, args: { maxCycles: 1 } })
  assert.notEqual(unknown.result.pass, true)
})

test('a CI wait left early on a brief slice is classified from its full read', async () => {
  // A review lane that stops ends the cycle, and the CI wait with it, after its first (brief) slice.
  const stops = (l) => l.startsWith('reviews#')
  const full = (l) => l.startsWith('ci:collect#1.full')
  const ciLabels = (calls) => calls.filter(c => c.label.startsWith('ci:')).map(c => c.label)
  const settled = await run({ throwOn: stops, ci: (l) => full(l) ? GREEN : RUNNING, args: { maxCycles: 1 } })
  // The harvest relay before the validator lets the wait poll again; however many brief slices, the full read is last.
  assert.match(ciLabels(settled.calls).join(' '), /^(ci:collect#1\.\d+ )+ci:collect#1\.full$/, settled.logs.join('\n'))
  assert.equal(settled.result.history[0].ci.status, 'green', 'the full read, not the brief slice, is the CI observed')
  // Another head on the full read is never read as this head's CI.
  const moved = await run({ throwOn: stops, ci: (l) => full(l) ? { ...RUNNING, headSha: 'f'.repeat(40) } : RUNNING, args: { maxCycles: 1 } })
  assert.ok(moved.logs.some(l => /CI inventory is inconsistent — head fffffff for /.test(l)), moved.logs.join('\n'))
  // A full read that dies, retry included, is a failed inventory, not the brief slice.
  const failed = await run({ throwOn: (l) => stops(l) || full(l), ci: RUNNING, args: { maxCycles: 1 } })
  assert.deepEqual(ciLabels(failed.calls).slice(-2), ['ci:collect#1.full', 'ci:collect#1.full.retry'])
  assert.ok(failed.logs.some(l => /cycle 1: CI inventory failed — the collector died/.test(l)), failed.logs.join('\n'))
})

test('a path whose name has a leading or trailing space is rejected, not trimmed', async () => {
  // Git allows both; trimming would quietly name a different file.
  const { calls } = await run({
    ci: {
      status: 'red', infraRerun: [],
      realFailures: [{ check: 'build / arm', firstError: 'the log named no files', files: [], verdict: 'real' }],
    },
    scope: [' src/lead.c', 'src/trail.c ', 'src/keep me.c'],
  })
  const ls = calls.find(c => c.label === 'scope:check')
  assert.match(ls.prompt, /scope_check\.py --path='src\/keep me\.c'`/, 'an interior space is still a legal path')
  assert.equal(ls.prompt.includes('lead.c'), false)
  assert.equal(ls.prompt.includes('trail.c'), false)
})

test('the scoper offers every candidate to git, and keeps only the paths it knows', async () => {
  // `git ls-files` is what decides a path is real; canon only normalises spelling.
  // So the invented path has to be one the stub withholds: if the workflow stopped
  // intersecting candidates with the ls-files output, `src/invented.c` would reach
  // the fixer and this would fail.
  const { calls, logs } = await run({
    ci: {
      status: 'red', infraRerun: [],
      realFailures: [{ check: 'build / arm', firstError: 'the log named no files', files: [], verdict: 'real' }],
    },
    scope: ['src/my file (v2).c', 'src/./plus+@~[1].c', 'src/nope/../plus+@~[1].c', 'src/invented.c'],
    lsFiles: (offered) => offered.filter(f => f !== 'src/invented.c'),
  })
  const ls = calls.find(c => c.label === 'scope:check')
  // Offered as spelled: a path canon() would respell is refused before the check, never checked as another path.
  assert.match(ls.prompt, /scope_check\.py --path='src\/my file \(v2\)\.c' --path='src\/invented\.c'`/)
  const fix = calls.find(c => c.label.startsWith('fix:'))
  assert.match(fix.prompt, /Scope: src\/my file \(v2\)\.c\n/)
  assert.equal(fix.prompt.includes('invented'), false, 'a path git did not confirm never reaches the fixer')
  assert.ok(logs.some(l => /src\/nope\/\.\.\/plus\+@~\[1\]\.c dropped — not a plain repository-relative path/.test(l)), logs.join('\n'))
})

test('two matrix legs of one check name keep separate fixes', async () => {
  const { logs } = await run({
    ci: {
      status: 'red', infraRerun: [],
      realFailures: [
        { check: 'build / arm', firstError: 'error in stm32f4', files: ['hw/bsp/stm32f4/family.c'], verdict: 'real' },
        { check: 'build / arm', firstError: 'error in nrf', files: ['hw/bsp/nrf/family.c'], verdict: 'real' },
      ],
    },
  })
  const rows = rowsOf(summaries(logs)[0])
  assert.match(rows[0][3], /stat:hw\/bsp\/stm32f4/)
  assert.match(rows[1][3], /stat:hw\/bsp\/nrf/, 'the second leg must not inherit the first fix')
})

test('a rig-side CI failure is left red, with no fix and no commit', async () => {
  const { result, logs, labels } = await run({
    reviews: { findings: [], replies: [], bots: 'reviewed' },
    ci: {
      status: 'red', infraRerun: [],
      realFailures: [{ check: 'hil / pico', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }],
    },
  })
  assert.equal(result.reason, 'ci-red-rig-side')
  assert.equal(labels.some(l => l.startsWith('fix:')), false)
  const row = rowsOf(summaries(logs)[0])[0]
  assert.deepEqual([row[2], row[3], row[4]], ['rig-side', 'left red for the rig', '-'])
})

const UNPLACED = { check: 'PVS-Studio (raspberry_pi_pico)', firstError: 'Analysis finished, then exit 2 after "Your license will expire in 28 days"; no diagnostic; no other run of this job in the last day', files: [], verdict: 'unclassified' }

test('an unclassified CI failure is left red with its evidence, no fix, and an honest stop', async () => {
  const { result, logs, labels } = await run({
    reviews: { findings: [], replies: [], bots: 'reviewed' },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] },
  })
  assert.equal(result.reason, 'ci-red-unclassified')
  assert.equal(labels.some(l => l.startsWith('fix:') || l.startsWith('scope:')), false)
  const row = rowsOf(summaries(logs)[0])[0]
  assert.deepEqual([row[2], row[3], row[4]], ['unclassified', 'left red: not placed by its evidence', '-'])
  assert.match(row[1], /license will expire/)
  assert.ok(logs.some(l => /could not place — no justified fix; investigate/.test(l)))
})

test('beside a real CI failure only the real one is fixed; the unclassified row gets no commit', async () => {
  const { result, logs, labels } = await run({
    reviews: { findings: [], replies: [], bots: 'reviewed' },
    ci: { status: 'red', infraRerun: [], realFailures: [
      { check: 'build / arm', firstError: 'error in src/a.c', files: ['src/a.c'], verdict: 'real' },
      { ...UNPLACED, files: ['hw/bsp/family_support.cmake'] }, // a file named without a diagnostic is still not a scope
    ] },
  })
  assert.deepEqual(labels.filter(l => l.startsWith('fix:')), ['fix:src/a.c'])
  assert.ok(labels.includes('push#1-ci'), 'the real fix is published')
  const rows = rowsOf(summaries(logs)[0])
  assert.match(rows[0][3], /^fixed/)
  assert.notEqual(rows[0][4], '-')
  assert.deepEqual([rows[1][2], rows[1][3], rows[1][4]], ['unclassified', 'left red: not placed by its evidence', '-'])
  assert.notEqual(result.pass, true)
})

test('the judge places every failing check once, or the lane re-arms', async () => {
  const two = { status: 'red', infraRerun: [], realFailures: [UNPLACED, { ...UNPLACED, check: 'build / b' }] }
  const judge = await run({ ci: two, args: { maxCycles: 1 } })
  assert.match(judge.calls.find(c => c.label === 'ci:collect#1.f').prompt,
    / failures --check 'https:\/\/github\.com\/o\/r\/actions\/runs\/1\/job\/1' --check 'https:\/\/github\.com\/o\/r\/actions\/runs\/1\/job\/2' --repo /)
  assert.match(judge.calls.find(c => c.label === 'ci:judge#1').prompt, /evidence for them is in \/tmp\/ci-collect\/failures-1\.json\./)
  assert.doesNotMatch(judge.calls.find(c => c.label === 'ci:judge#1').prompt, /Already re-run/)
  const asked = judge.calls.find(c => c.label === 'ci:judge#1').schema.properties.checks
  assert.deepEqual([asked.minItems, asked.maxItems, asked.items.properties.link.enum],
    [2, 2, ['https://github.com/o/r/actions/runs/1/job/1', 'https://github.com/o/r/actions/runs/1/job/2']])
  assert.throws(() => conforms(asked, [{ link: 'https://github.com/o/r/actions/runs/1/job/1', failures: [] }], 'c'), /1 items/)
  // The schema lets no short answer through; one link twice still counts two.
  const { result, logs, labels } = await run({ ci: two, judge: j => ({ ...j, checks: [j.checks[0], j.checks[0]] }), args: { maxCycles: 1 } })
  assert.ok(logs.some(l => /CI judge answered .* — re-arming/.test(l)), logs.join('\n'))
  assert.ok(logs.some(l => /CI lane gave no report — re-arming/.test(l)))
  assert.equal(labels.some(l => l.startsWith('fix:')), false)
  assert.notEqual(result.pass, true)
})

test('an unclassified failure stops at once, reviews settled or not, and the debt survives a resumed launch', async () => {
  const pending = await run({
    args: { autoPush: true, maxCycles: 3 },
    reviews: { findings: [], replies: [], bots: 'pending' },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] },
  })
  assert.equal(pending.result.reason, 'ci-red-unclassified', 'not reviews-pending: another cycle meets the same exit')
  assert.equal(pending.result.cycles, 1)
  const rig = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviews: { findings: [], replies: [], bots: 'pending' },
    ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'hil / pico', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }] },
  })
  assert.notEqual(rig.result.reason, 'ci-red-rig-side', 'a rig-side failure alone still waits for the reviews')
  const stop = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true },
    reviews: owing, challenge: upheld,
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] },
  })
  const resumed = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: stop.result.state },
    reviews: { findings: [], replies: [], bots: 'reviewed' },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] },
  })
  assert.deepEqual(resumed.result.state.debt.map(([id]) => id), [5], 'the owed reply is still owed after the stop and resume')
})

test('a CI reply in the old rigSide shape is a dead watcher, never a fix', async () => {
  // The runtime's schema check refuses the reply and the workflow reads that as a
  // watcher that died: the cycle re-arms, nothing is fixed on the stale shape.
  for (const [failure, why] of [
    [{ check: 'x', firstError: 'y', files: ['src/a.c'], rigSide: false }, /missing verdict/], // the first violation named; rigSide is the second
    [{ check: 'x', firstError: 'y', files: ['src/a.c'], verdict: 'real', rigSide: false }, /unexpected rigSide/],
    [{ check: 'x', firstError: 'y', files: ['src/a.c'], verdict: 'maybe' }, /not in real,rig-side,unclassified/],
    [{ check: 'x', firstError: 'y', files: ['src/a.c'] }, /missing verdict/],
  ]) {
    const { result, logs, labels } = await run({ ci: { status: 'red', infraRerun: [], realFailures: [failure] } })
    assert.ok(logs.some(l => /CI judge errored/.test(l) && why.test(l)), `${JSON.stringify(failure)} refused`)
    assert.equal(labels.some(l => l.startsWith('fix:')), false)
    assert.notEqual(result.pass, true)
  }
})

test('a check the judge re-ran is settling until its re-run registers, and never re-run twice', async () => {
  const two = { status: 'red', infraRerun: ['35171132943'], realFailures: [UNPLACED, { ...UNPLACED, check: 'build / b' }] }
  const rerunFirst = j => ({ ...j, checks: [{ ...j.checks[0], failures: [] }, ...j.checks.slice(1)] })
  // a newer base run, so the unclassified check is judged again in cycle 2
  const { calls, logs } = await run({ ci: two, judge: rerunFirst, args: { maxCycles: 2 }, base: (label) => label.startsWith('ci:collect#2') ? 'b2' : 'b1' })
  assert.doesNotMatch(calls.find(c => c.label === 'ci:judge#1').prompt, /Already re-run/)
  const second = calls.find(c => c.label === 'ci:judge#2').prompt
  assert.match(second, /\nAlready re-run on this head: \["ci \/ PVS-Studio \(raspberry_pi_pico\)"\]\./)
  assert.doesNotMatch(second, /job\/1"/, 'the old run of the re-run check is not judged again')
  assert.match(calls.find(c => c.label === 'ci:collect#2.f').prompt, / failures --check 'https:\/\/github\.com\/o\/r\/actions\/runs\/1\/job\/2' --repo /)
  assert.ok(logs.some(l => /CI still settling/.test(l)))
  const alone = await run({ ci: { ...two, realFailures: [UNPLACED] }, judge: j => ({ ...j, checks: [{ ...j.checks[0], failures: [] }] }), args: { maxCycles: 2 } })
  assert.equal(alone.labels.includes('ci:judge#2'), false, 'nothing left to judge while the re-run registers')
  const bare = await run({ ci: { ...two, infraRerun: [], realFailures: [UNPLACED] }, judge: j => ({ ...j, checks: [{ ...j.checks[0], failures: [] }] }), args: { maxCycles: 1 } })
  assert.ok(bare.logs.some(l => /re-ran 1 check\(s\) without a receipt/.test(l)))
  assert.equal(bare.result.history[0].ci.status, 'running', 'still settling, never an unactionable red')
  assert.notEqual(bare.result.reason, 'unactionable')
  // a push moves the head: the same check fails there for the first time
  const pushed = await run({ ci: two, judge: rerunFirst, reviews: oneValid, args: { autoPush: true, maxCycles: 2 } })
  const onNew = pushed.calls.filter(c => c.label.startsWith('ci:judge#')).at(-1)
  assert.doesNotMatch(onNew.prompt, /Already re-run/, onNew.label)
  assert.match(onNew.prompt, /job\/1"/, 'and it is judged, not settling')
})

test('an inventory whose status or head contradicts its checks is never read as green', async () => {
  for (const ci of [{ status: 'green', infraRerun: [], realFailures: [UNPLACED] }, { ...GREEN, headSha: 'f'.repeat(40) }]) {
    const { result, labels, logs } = await run({ ci, args: { maxCycles: 1 } })
    assert.ok(logs.some(l => /CI inventory is inconsistent/.test(l)), logs.join('\n'))
    assert.equal(labels.some(l => l.startsWith('ci:judge#')), false)
    assert.notEqual(result.pass, true)
  }
})

// The evidence read waits until the review lane has ended at `label`.
// Waits for a test's own flag, as afterReviewLane waits for a dispatched call.
const waitFor = async (done) => { for (let i = 0; i < 1000 && !done(); i++) await tick() }

const afterReviewLane = (label) => async (calls) => {
  for (let i = 0; i < 1000 && !calls.some(c => c.label.startsWith(label)); i++) await tick()
  for (let i = 0; i < 20; i++) await tick()
}

test('a review push that lands while the evidence is read supersedes the judge', async () => {
  const { labels, logs, result } = await run({
    reviews: oneValid, args: { autoPush: true, maxCycles: 1 },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, evidence: afterReviewLane('push#'),
  })
  assert.ok(labels.includes('ci:collect#1.f'))
  assert.equal(labels.includes('ci:judge#1'), false)
  assert.ok(logs.some(l => /review-lane push superseded the CI run/.test(l)), logs.join('\n'))
  assert.deepEqual(result.rollup.ciChecks, { judged: 0, partial: 0, reused: 0, unchanged: 0 }, 'a check the judge never saw is not counted judged')
})

test('a review lane that stops without publishing still has the concluded CI failures judged', async () => {
  const { labels, result } = await run({
    reviews: oneValid, verify: { addresses: false, reason: 'not addressed' }, args: { autoPush: true, maxCycles: 1 },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, evidence: afterReviewLane('check:'),
  })
  assert.equal(result.reason, 'fix-verification-failed')
  assert.ok(labels.includes('ci:judge#1'))
  assert.equal(result.rollup.ciChecks.judged, 1)
  assert.equal(result.observation.ci.realFailures.length, 1)
})

test('a refused review push still supersedes the judge, and says so', async () => {
  const { labels, logs, result } = await run({
    reviews: oneValid, push: null, args: { autoPush: true, maxCycles: 1 },
    ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, evidence: afterReviewLane('push#'),
  })
  assert.equal(result.reason, 'push-failed')
  assert.equal(labels.includes('ci:judge#1'), false)
  assert.ok(logs.some(l => /1 failing CI check\(s\) left unjudged — the review lane attempted to publish/.test(l)), logs.join('\n'))
})

test('a review publish refused before any push leaves the concluded CI failures judged', async () => {
  for (const [name, over, waitFor] of [['before the commit', { recheck: { branch: 'main' } }, 'recheck#'], ['after the commit, by its audit', { audit: { refusal: 'commit sits on c0ffee1, not 0f1e2d3' } }, 'audit#']]) {
    const { labels, result } = await run({
      reviews: oneValid, args: { autoPush: true, maxCycles: 1 }, ...over,
      ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, evidence: afterReviewLane(waitFor),
    })
    assert.equal(result.reason, 'push-failed', name)
    assert.equal(labels.some(l => l.startsWith('push#')), false, name)
    assert.ok(labels.includes('ci:judge#1'), `${name}: nothing reached the remote, so CI still stands`)
  }
})

// CI verdicts: digests carried in the state, verdicts in collect.py's store

const RIG = { check: 'hil / pico', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }
const WAITING = { findings: [], replies: [], bots: 'pending' }
const YIELD = { autoPush: true, maxCycles: 3, yieldAfterCycle: true }
const ciLabels = (labels) => labels.filter(l => l.startsWith('ci:'))
const cycleOf = (label) => Number(label.match(/#(\d+)/)[1])
const job = (n) => `https://github.com/o/r/actions/runs/1/job/${n}`
// A judge that re-ran every check it was given: an empty failure list is a re-run by the contract.
const rerunAll = j => ({ ...j, checks: j.checks.map(c => ({ ...c, failures: [] })) })

test('a same-head relaunch recalls the judged verdicts from the store: no judge', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(first.labels), ['ci:collect#1.1', 'ci:collect#1.f', 'ci:judge#1', 'ci:collect#1.w'])
  assert.deepEqual(Object.keys(first.result.state.ciCache.entries[0]).sort(), ['bucket', 'digest', 'link', 'refreshed'], 'the state keeps digests only, of its expectedHead')
  const again = await run({ store, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(again.labels), ['ci:collect#2.1', 'ci:collect#2.r1'])
  assert.match(again.calls.find(c => c.label === 'ci:collect#2.r1').prompt, / recall --check 'https:\/\/github\.com\/o\/r\/actions\/runs\/1\/job\/1' --repo /)
  assert.equal(again.result.history.at(-1).ci.realFailures[0].firstError, 'board did not enumerate')
  assert.ok(again.logs.some(l => /CI verdicts reused for 1 check\(s\)/.test(l)))
  assert.deepEqual(again.result.state.ciCache.entries, first.result.state.ciCache.entries, 'a recalled verdict stays remembered')
  const st = first.result.state
  const older = seal({ ...st, ciCache: { ...st.ciCache, notesDigest: fnv1a('') } })
  const noted = await run({ store, args: { ...YIELD, state: older, ciNotes: 'the pico probe is flaky' }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(noted.labels), ['ci:collect#2.1', 'ci:collect#2.r1'], 'new ciNotes leave a stored verdict standing, in a state saved with notesDigest too')
})

test('the evidence of every head is read without a prior head: collect.py finds the other heads\' verdicts itself', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  assert.doesNotMatch(first.calls.find(c => c.label === 'ci:collect#1.f').prompt, /--prior-head/)
  const st = first.result.state
  assert.deepEqual(Object.keys(st.ciCache).sort(), ['entries', 'reruns'])
  const older = await run({ store, args: { ...YIELD, state: seal({ ...st, ciCache: { ...st.ciCache, judgedHead: 'b'.repeat(40) } }) }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.equal(older.result.pass, false, 'an older state\'s judgedHead still loads')
  assert.deepEqual(Object.keys(older.result.state.ciCache).sort(), ['entries', 'reruns'])
})

test('the same head in a later cycle is not judged again, and an unclassified verdict is once its base job changed', async () => {
  const within = await run({ args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(within.labels), ['ci:collect#1.1', 'ci:collect#1.f', 'ci:judge#1', 'ci:collect#1.w', 'ci:collect#2.1'])
  // an unclassified failure stops the launch at once; a relaunch after its base job changed reads it again
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG, UNPLACED).ci })
  assert.equal(first.result.reason, 'ci-red-unclassified')
  assert.deepEqual(stagedOf(first.calls.find(c => c.label === 'ci:collect#1.w').prompt).map(v => v.link), ['https://github.com/o/r/actions/runs/1/job/1', 'https://github.com/o/r/actions/runs/1/job/2'])
  const { calls } = await run({ store, base: 'b2', args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG, UNPLACED).ci })
  const second = calls.find(c => c.label === 'ci:collect#2.f').prompt
  assert.doesNotMatch(second, /job\/1'/, 'the rig-side verdict is reused')
  assert.match(second, /job\/2'/, 'the unclassified one is read again')
})

const cellFailure = (cell, verdict, over = {}) => ({ check: 'hil / pico', workflow: 'ci', job: 'hil / pico', cell, signature: `${cell}: Failed`, runId: 1, complete: true, firstError: `${cell} failed`, files: [], verdict, ...over })
const MIXED = [cellFailure('pico a', 'rig-side'), cellFailure('pico b', 'unclassified'), cellFailure('pico c', 'rig-side')]
const judgeWith = (failures) => (j) => ({ ...j, checks: j.checks.map(c => ({ ...c, failures: structuredClone(failures) })) })
const judgePrompt = (calls, cycle) => calls.find(c => c.label === `ci:judge#${cycle}`).prompt

test('a stored check with an unclassified failure is judged again for that failure only, and merged in place', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })
  assert.equal(first.result.reason, 'ci-red-unclassified')
  assert.equal(stagedOf(first.calls.find(c => c.label === 'ci:collect#1.w').prompt)[0].failures.length, 3, 'a mixed check is stored')
  const placed = { ...MIXED[1], verdict: 'rig-side', firstError: 'placed by the notes' }
  const again = await run({ store, args: { ...YIELD, state: first.result.state, ciNotes: 'pico b is the probe' }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([placed]) })
  const [asked] = askedOf(judgePrompt(again.calls, 2))
  assert.deepEqual(asked.judgeOnly, [{ job: 'hil / pico', cell: 'pico b', signature: 'pico b: Failed' }])
  assert.deepEqual(asked.retained.map(r => [r.cell, r.verdict]), [['pico a', 'rig-side'], ['pico c', 'rig-side']])
  const report = again.result.history.at(-1).ci.realFailures
  assert.deepEqual(report.map(f => [f.cell, f.verdict, f.firstError]), [['pico a', 'rig-side', 'pico a failed'], ['pico b', 'rig-side', 'placed by the notes'], ['pico c', 'rig-side', 'pico c failed']])
  assert.notEqual(again.result.reason, 'ci-red-unclassified')
  assert.deepEqual(stagedOf(again.calls.find(c => c.label === 'ci:collect#2.w').prompt), [{ link: 'https://github.com/o/r/actions/runs/1/job/1', bucket: 'fail', patch: [placed] }], 'stored as a patch of what changed')
  const settled = await run({ store, args: { ...YIELD, state: again.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.equal(settled.labels.includes('ci:judge#3'), false, 'then reused whole')
})

test('an unclassified failure is judged again only once ciNotes or its check\'s base run changed', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })
  assert.equal(first.result.state.ciCache.entries[0].placedWith, `${fnv1a('')}:b1`)
  const same = await run({ store, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(same.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.b'], 'its base job looked up, no evidence read, no judge')
  assert.ok(same.logs.some(l => /unclassified CI failures left as judged for hil \/ pico — ciNotes and base job unchanged/.test(l)))
  assert.deepEqual(same.result.history.at(-1).ci.realFailures.map(f => [f.cell, f.verdict]), MIXED.map(f => [f.cell, f.verdict]))
  assert.equal(same.result.reason, 'ci-red-unclassified')
  for (const over of [{ args: { ciNotes: 'pico b is the probe' } }, { base: 'b2' }, { base: null }]) {
    const again = await run({ store, ...over, args: { ...YIELD, state: first.result.state, ...over.args }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([MIXED[1]]) })
    assert.ok(again.labels.includes('ci:judge#2'), JSON.stringify(over))
    assert.equal(again.labels.includes('ci:collect#2.b'), !over.args, 'new ciNotes need no base job lookup')
    assert.equal(again.result.state.ciCache.entries[0].placedWith, `${fnv1a(over.args?.ciNotes ?? '')}:${over.base === undefined ? 'b1' : over.base}`, 'and records what it was judged with')
  }
  const placed = await run({ store, args: { ...YIELD, state: first.result.state, ciNotes: 'n' }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([{ ...MIXED[1], verdict: 'rig-side' }]) })
  assert.equal(placed.result.state.ciCache.entries[0].placedWith, undefined, 'nothing unclassified, nothing to record')
  await assert.rejects(run({ args: { ...YIELD, state: seal({ ...first.result.state, ciCache: { ...first.result.state.ciCache, entries: [{ ...first.result.state.ciCache.entries[0], placedWith: 7 }] } }) } }), /not a pr-babysit state/)
  // an unchanged check beside a newly failing one: only the new one is judged, and both are reported
  const fresh = new Map()
  const mixed = (await run({ store: fresh, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })).result.state
  const beside = await run({ store: fresh, args: { ...YIELD, state: mixed }, reviews: WAITING, ci: redWith(RIG, RIG).ci })
  assert.deepEqual(askedOf(judgePrompt(beside.calls, 2)).map(c => c.link), ['https://github.com/o/r/actions/runs/1/job/2'])
  assert.deepEqual(beside.result.history.at(-1).ci.realFailures.map(f => f.cell), [...MIXED.map(f => f.cell), null])
  // of two such checks, only the one whose base job changed is judged again
  const two = new Map()
  const both = (await run({ store: two, args: YIELD, reviews: WAITING, ci: redWith(RIG, RIG).ci, judge: judgeWith(MIXED) })).result.state
  const moved = await run({ store: two, base: (label, link) => link.endsWith('job/2') ? 'b2' : 'b1', args: { ...YIELD, state: both }, reviews: WAITING, ci: redWith(RIG, RIG).ci, judge: judgeWith([MIXED[1]]) })
  assert.deepEqual(askedOf(judgePrompt(moved.calls, 2)).map(c => c.link), ['https://github.com/o/r/actions/runs/1/job/2'])
  // a read that was incomplete is judged again, the log may be readable now
  const unread = [MIXED[0], { ...MIXED[1], complete: false }]
  const kept = new Map()
  const st = (await run({ store: kept, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(unread) })).result.state
  const reread = await run({ store: kept, args: { ...YIELD, state: st }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(unread) })
  assert.ok(reread.labels.includes('ci:collect#2.r1'), 'recalled, then judged')
  assert.ok(reread.labels.includes('ci:judge#2'))
})

test('a launch rollup counts the CI checks judged whole, judged in part, reused and left as judged', async () => {
  const store = new Map()
  const counts = (r) => r.result.rollup.ciChecks
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })
  assert.deepEqual(counts(first), { judged: 1, partial: 0, reused: 0, unchanged: 0 })
  const same = await run({ store, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(counts(same), { judged: 0, partial: 0, reused: 0, unchanged: 1 })
  const moved = await run({ store, base: 'b2', args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([{ ...MIXED[1], verdict: 'rig-side' }]) })
  assert.deepEqual(counts(moved), { judged: 0, partial: 1, reused: 0, unchanged: 0 })
  const placed = await run({ store, args: { ...YIELD, state: moved.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(counts(placed), { judged: 0, partial: 0, reused: 1, unchanged: 0 })
})

test('a partly judged check answered with every failure is taken whole, and with anything else is judged whole again', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })
  const whole = [cellFailure('pico a', 'real'), cellFailure('pico b', 'rig-side'), cellFailure('pico c', 'rig-side'), cellFailure('pico d', 'rig-side')]
  const listed = await run({ store, base: 'b2', args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(whole) })
  assert.deepEqual(listed.result.history.at(-1).ci.realFailures.map(f => [f.cell, f.verdict]), whole.map(f => [f.cell, f.verdict]))
  assert.deepEqual(listed.result.rollup.ciChecks, { judged: 1, partial: 0, reused: 0, unchanged: 0 }, 'asked in part, answered whole')
  for (const answer of [[cellFailure('pico d', 'rig-side')], [MIXED[1], MIXED[1]], [cellFailure('pico a', 'rig-side'), cellFailure('pico b', 'rig-side')],
    [{ ...MIXED[1], verdict: 'rig-side', complete: false }], [...MIXED, MIXED[0]]]) {
    const store = new Map()
    const st = (await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })).result.state
    // a second check, new on this launch, is judged in the same call
    const odd = await run({ store, base: 'b2', args: { ...YIELD, state: st }, reviews: WAITING, ci: redWith(RIG, RIG).ci,
      judge: (j) => ({ ...j, checks: j.checks.map((c, i) => i === 0 ? { ...c, failures: structuredClone(answer) } : c) }) })
    assert.ok(odd.logs.some(l => /answered hil \/ pico with neither its judgeOnly failures nor every failure/.test(l)), JSON.stringify(answer.map(f => f.cell)))
    assert.equal(odd.result.history.at(-1).ci, null, 'the cycle re-arms')
    assert.deepEqual(odd.result.state.ciCache.entries.map(e => e.link), ['https://github.com/o/r/actions/runs/1/job/2'], 'the other check\'s verdict is kept')
    assert.deepEqual(odd.result.rollup.ciChecks, { judged: 1, partial: 0, reused: 0, unchanged: 0 }, 'and counted, though the cycle re-arms')
    const next = await run({ store, args: { ...YIELD, state: odd.result.state }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })
    assert.equal(askedOf(judgePrompt(next.calls, 3))[0].judgeOnly, undefined, 'judged whole next')
  }
})

test('a partly judged check answered badly never passes on its stored failures, even all accepted', async () => {
  const store = new Map()
  const acceptedFailures = MIXED.map(f => ({ key: keyOf(f), reason: 'rig', scope: 'this PR' }))
  const st = (await run({ store, args: { ...YIELD, acceptedFailures }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })).result.state
  const odd = await run({ store, base: 'b2', args: { ...YIELD, acceptedFailures, state: st }, reviews: { findings: [], replies: [] }, ci: redWith(RIG).ci, judge: judgeWith([cellFailure('pico d', 'real')]) })
  assert.equal(odd.result.pass, false)
})

test('a partial judgment needs a complete enumeration of distinct failures, and a re-run still settles the check', async () => {
  for (const snapshot of [[MIXED[0], { ...MIXED[1], complete: false }], [MIXED[0], MIXED[0], MIXED[1]]]) {
    const store = new Map()
    const st = (await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(snapshot) })).result.state
    const again = await run({ store, base: 'b2', args: { ...YIELD, state: st }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(snapshot) })
    assert.equal(askedOf(judgePrompt(again.calls, 2))[0].judgeOnly, undefined)
  }
  const store = new Map()
  const st = (await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(MIXED) })).result.state
  const rerun = await run({ store, base: 'b2', args: { ...YIELD, state: st }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([]) })
  assert.equal(rerun.result.history.at(-1).ci.status, 'running')
  assert.deepEqual(rerun.result.state.ciCache.reruns.map(r => r.sure), [true])
  assert.deepEqual(rerun.result.state.ciCache.entries, [], 'the re-run check\'s snapshot is dropped')
  assert.deepEqual(rerun.result.rollup.ciChecks, { judged: 1, partial: 0, reused: 0, unchanged: 0 }, 'a re-run is a judgment, not a merge')
})

test('a failed CircleCI job held pending while its workflow runs is judged once, after the workflow finishes', async () => {
  const circle = { ...RIG, link: 'https://circleci.com/gh/o/r/413502' }
  // collect.py lists the job as pending until its workflow is terminal, then as failed.
  const ci = (label) => /#1\b/.test(label) ? { status: 'running', pending: 1, infraRerun: [], realFailures: [] } : redWith(circle).ci
  const { labels, calls, result } = await run({ args: { autoPush: true, maxCycles: 3 }, reviews: WAITING, ci })
  assert.equal(labels.includes('ci:judge#1'), false, 'nothing to judge while it is pending')
  assert.equal(labels.includes('ci:collect#1.w'), false)
  assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), ['ci:judge#2'], 'judged once')
  assert.deepEqual(askedOf(judgePrompt(calls, 2)).map(c => c.link), [circle.link])
  assert.doesNotMatch(judgePrompt(calls, 2), /re-run/, 'no re-run spent while it was pending')
  assert.equal(result.history[0].ci.status, 'running')
  assert.deepEqual(result.state.ciCache.reruns, [])
})

test('an accepted failure resumed from the cache still passes', async () => {
  const store = new Map()
  const first = await run({ ...redWith(PVS), store, args: { ...YIELD, acceptedFailures: [byKey()] }, reviews: WAITING })
  const done = await run({ ...redWith(PVS), store, args: { ...YIELD, acceptedFailures: [byKey()], state: first.result.state } })
  assert.equal(done.labels.includes('ci:judge#2'), false)
  assert.equal(done.result.pass, true, JSON.stringify(done.result.reason))
  assert.equal(done.result.acceptedFailures.length, 1)
})

test('a judge lost after it may have re-run is never followed by a re-run of those checks', async () => {
  const { calls, logs } = await run({ throwOn: 'ci:judge#1', args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.ok(logs.some(l => /CI judge errored/.test(l)))
  assert.match(calls.find(c => c.label === 'ci:collect#2.f').prompt, /job\/1'/, 'not settling: no re-run is known to exist')
  assert.match(calls.find(c => c.label === 'ci:judge#2').prompt, /\nPossibly re-run by a judge that was lost on this head: \["ci \/ hil \/ pico"\]/)
})

test('a check keeps one re-run record per head, and a known re-run replaces a possible one', async () => {
  const lost = await run({ throwOn: 'ci:judge#', args: { autoPush: true, maxCycles: 3 }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.equal(lost.labels.filter(l => l.startsWith('ci:judge#')).length, 3)
  assert.deepEqual(lost.result.state.ciCache.reruns.map(r => [r.check, r.sure]), [['hil / pico', false]])
  const known = await run({ throwOn: 'ci:judge#1', judge: rerunAll, args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(known.result.state.ciCache.reruns.map(r => [r.check, r.sure]), [['hil / pico', true]])
})

test('a re-run carries across a launch: its old run is still settling', async () => {
  const first = await run({ args: YIELD, reviews: WAITING, ci: { status: 'red', infraRerun: ['7'], realFailures: [RIG] }, judge: rerunAll })
  assert.deepEqual(first.result.state.ciCache.reruns.map(r => [r.check, r.sure]), [['hil / pico', true]])
  const again = await run({ args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(again.labels), ['ci:collect#2.1'])
  assert.equal(again.result.history.at(-1).ci.status, 'running')
})

// #123: a red whose re-run has not registered came back at once, and the re-arm spent a cycle every few seconds.
const minuteOf = (minutes) => (label) => at(minutes[Number(label.match(/^ci:collect#(\d+)/)[1]) - 1])

test('a re-run not yet registered waits before the next cycle, and is judged once it registers (#123)', async () => {
  const ci = (label) => redWith({ ...RIG, link: job(/^ci:(collect|judge)#[3-9]/.test(label) ? 4 : 1) }).ci
  let judged = 0
  const { labels, logs, napMs, result } = await run({ ci, reviews: WAITING, judge: j => judged++ ? j : rerunAll(j), args: { maxCycles: 3 } })
  assert.deepEqual(ciLabels(labels).filter(l => l.startsWith('ci:judge')), ['ci:judge#1', 'ci:judge#3'])
  assert.ok(logs.some(l => /cycle 1: CI still settling .* re-arming after a wait/.test(l)), logs.join('\n'))
  assert.ok(logs.some(l => /cycle 2: CI still settling .* re-arming after a wait/.test(l)))
  assert.ok(napMs.includes(60000) && napMs.includes(120000), JSON.stringify(napMs))
  assert.notEqual(result.reason, 'ci-stuck')
})

test('a re-run that never registers stops ci-stuck after ciWait minutes, naming its check (#123)', async () => {
  const opts = { ci: redWith(RIG).ci, reviews: WAITING, judge: rerunAll }
  const { result, logs } = await run({ ...opts, clock: minuteOf([0, 10, 30]), args: { maxCycles: 5 } })
  assert.equal(result.reason, 'ci-stuck')
  assert.deepEqual(result.unregistered, ['ci / hil / pico'])
  assert.equal(result.cycles, 3)
  assert.ok(logs.some(l => /the re-run of ci \/ hil \/ pico has not registered within 30 minutes/.test(l)))
  const early = await run({ ...opts, clock: minuteOf([0, 10, 29]), args: { maxCycles: 3 } })
  assert.notEqual(early.result.reason, 'ci-stuck', 'within ciWait it is still settling')
})

test('a re-run\'s deadline starts after the judge returns, not at the inventory read before it (#123)', async () => {
  // The evidence and the judging take ten minutes: the read after the judge sees minute 10.
  const minutes = minuteOf([0, 15, 35, 40, 45])
  const stamped = /^ci:collect#1\.t\b/
  const opts = { ci: redWith(RIG).ci, reviews: WAITING, judge: rerunAll, args: { maxCycles: 5 } }
  const { result, labels } = await run({ ...opts, clock: (label) => stamped.test(label) ? at(10) : minutes(label) })
  assert.ok(labels.includes('ci:collect#1.t'), labels.join(' '))
  assert.equal(result.reason, 'ci-stuck')
  assert.equal(result.cycles, 4, '35 minutes after the inventory read but 25 after the judge is still settling')
  const lost = await run({ ...opts, clock: minutes, garble: (label, line) => stamped.test(label) ? null : line })
  assert.equal(lost.result.reason, 'ci-stuck')
  assert.equal(lost.result.cycles, 5, 'an unread time is taken from the next read, at minute 15')
})

test('a PR the read after a re-run finds merged or closed ends both lanes, its re-run kept (#123)', async () => {
  for (const status of ['merged', 'closed']) {
    const ci = (label) => label === 'ci:collect#1.t' ? { ...GREEN, status, mergeable: 'UNKNOWN' } : redWith(RIG).ci
    const { result, labels, logs } = await run({ ci, reviews: WAITING, judge: rerunAll, args: { maxCycles: 3 } })
    assert.equal(result.reason, `pr-${status}`, logs.join('\n'))
    assert.equal(result.cycles, 1)
    assert.equal(ciLabels(labels).at(-1), 'ci:collect#1.t', 'no further wait, read or judge')
    assert.equal(result.state.ciCache.reruns.length, 1, 'the re-run is recorded')
  }
})

test('a re-run\'s deadline carries across launches; one from a state without its time starts at the resume (#123)', async () => {
  const first = await run({ args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: rerunAll })
  const { state } = first.result
  assert.deepEqual(state.ciCache.reruns.map(r => r.at), [at(0)])
  const resumed = (st, minutes) => run({ args: { ...YIELD, state: st }, reviews: WAITING, ci: redWith(RIG).ci, clock: () => at(minutes) })
  assert.notEqual((await resumed(state, 29)).result.reason, 'ci-stuck')
  assert.equal((await resumed(state, 30)).result.reason, 'ci-stuck', 'the resume does not restart the deadline')
  const old = seal({ ...state, ciCache: { ...state.ciCache, reruns: state.ciCache.reruns.map(({ at: _, ...r }) => r) } })
  const timed = await resumed(old, 100)
  assert.notEqual(timed.result.reason, 'ci-stuck')
  assert.deepEqual(timed.result.state.ciCache.reruns.map(r => r.at), [at(100)], 'timed from the first read after the resume, once')
  assert.equal((await resumed(timed.result.state, 130)).result.reason, 'ci-stuck')
})

// #90: every harvest of a launch hit a secondary limit, and each failed cycle was charged.
const LIMIT = { observedAt: at(5), resetAt: null, secondary: true }
const LIMITED_REVIEWS = { headSha: '', headEventEvidence: 'rate limited', fingerprint: '', bots: [], botsWhole: true, findings: [], replies: [],
  rateLimit: { error: 'gh api: HTTP 403: You have exceeded a secondary rate limit.', ...LIMIT } }
const limitedInventory = (label, line) => label.startsWith('ci:collect#') && line && 'status' in line
  ? { ...line, error: 'gh pr checks: GraphQL: API rate limit exceeded', rateLimit: { ...LIMIT, resetAt: at(60), secondary: false }, seal: '' } : line

// [source, run options, the rateLimit returned, cycles charged, a log line, a further check]: each stops the launch at once,
// harvesting once; a cycle that observed nothing is not charged, one that pushed a repair or re-ran a check is.
test('a call GitHub refused for a rate limit stops the launch, charged only for what the cycle did (#90)', async () => {
  const REPLY = { error: `reply.py: ${RATE}`, observedAt: null, resetAt: null, secondary: false }
  const limitedEvidence = (label, line) => label === 'ci:collect#1.f' && line ? { ...line, error: RATE, rateLimit: LIMIT, seal: '' } : line
  const SECONDARY = /GitHub refused a call for a secondary rate limit .* relaunch once it clears/
  for (const [name, opts, rateLimit, cyclesUsed, line, check] of [
    ...[{ maxCycles: 4 }, { ...YIELD }, { autoPush: true, maxCycles: 4, yieldOnChange: true }].map(args =>
      [`the harvest, ${JSON.stringify(args)}`, { reviews: LIMITED_REVIEWS, args }, LIMITED_REVIEWS.rateLimit, 0, SECONDARY]),
    ['the CI read, with its reset', { reviews: WAITING, garble: limitedInventory, args: { maxCycles: 4 } },
      { error: 'gh pr checks: GraphQL: API rate limit exceeded', ...LIMIT, resetAt: at(60), secondary: false }, 0, new RegExp(`relaunch after ${at(60).replace(/\./g, '\\.')}`)],
    ['reply.py, after a pushed repair', { reviews: oneValid, replyError: (label) => label.startsWith('resolve#') && RATE, args: { autoPush: true, maxCycles: 4 } }, REPLY, 1],
    ['a reply receipt\'s error', { reviews: oneValid, lost: () => RATE, args: { autoPush: true, maxCycles: 4 } }, REPLY, 1],
    ['the harvest, after the CI judge re-ran a check without a receipt',
      { reviews: LIMITED_REVIEWS, reviewsWait: afterReviewLane('ci:judge#1'), ci: redWith(RIG).ci, judge: rerunAll, args: { maxCycles: 4 } }, LIMITED_REVIEWS.rateLimit, 1, null,
      (r) => assert.deepEqual(r.result.state.ciCache.reruns.map(x => x.sure), [true])],
    ['CI evidence a review push superseded', { reviews: oneValid, args: { autoPush: true, maxCycles: 4 }, garble: limitedEvidence,
      ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, evidence: afterReviewLane('push#') }, { error: RATE, ...LIMIT }, 1, null,
      (r) => assert.equal(r.labels.includes('ci:judge#1'), false, 'superseded evidence is still not judged')],
  ]) {
    const r = await run(opts)
    assert.equal(r.result.reason, 'github-rate-limited', name)
    assert.deepEqual(r.result.rateLimit, rateLimit, name)
    assert.equal(r.result.state.cyclesUsed, cyclesUsed, name)
    assert.deepEqual(r.labels.filter(l => l.startsWith('reviews:harvest#')), ['reviews:harvest#1'], name)
    assert.equal(r.labels.includes('reviews#1'), !name.startsWith('the harvest'), `${name}: a refused harvest is never validated`)
    if (line) assert.ok(r.logs.some(l => line.test(l)), `${name}: ${r.logs.join('\n')}`)
    check?.(r)
  }
})

test('a repair committed in a rate-limited cycle is held unpushed and charged; uncharged cycle ids still advance (#90)', async () => {
  const { result, labels } = await run({ reviews: oneValid, garble: limitedInventory, args: { autoPush: true, maxCycles: 4 } })
  assert.equal(result.reason, 'github-rate-limited')
  assert.deepEqual([result.history[0].reviewPushFailed.committed, result.history[0].reviewPushFailed.detail],
    [true, 'not pushed: GitHub refused a call for a rate limit this cycle'])
  assert.equal(labels.some(l => l.startsWith('push#')), false)
  assert.equal(result.state.pending.stage, 'push-failed', 'the landed commit stays the caller\'s to decide')
  assert.equal(result.state.cyclesUsed, 1)
  const first = await run({ reviews: WAITING, args: YIELD })
  const quiet = await run({ reviews: LIMITED_REVIEWS, args: { ...YIELD, state: first.result.state } })
  assert.deepEqual([quiet.result.reason, quiet.result.state.cyclesUsed], ['github-rate-limited', 1])
  const next = await run({ reviews: WAITING, args: { ...YIELD, state: quiet.result.state } })
  assert.equal(next.result.state.cyclesUsed, 2, 'only the charged count was held back')
  assert.equal(next.result.state.lastCycle, 3)
  assert.ok(next.labels.includes('reviews#3'))
})

test('once one lane met a rate limit, the other makes no further GitHub call this cycle (#90)', async () => {
  const waiting = await run({ reviews: LIMITED_REVIEWS, ci: { status: 'running', infraRerun: [], realFailures: [] }, args: { maxCycles: 4 } })
  assert.equal(waiting.result.reason, 'github-rate-limited')
  assert.deepEqual(ciLabels(waiting.labels), ['ci:collect#1.1'], 'no further slice and no full read')
  for (const status of ['merged', 'closed']) {
    const ended = await run({ reviews: LIMITED_REVIEWS, ci: { ...GREEN, status, mergeable: 'UNKNOWN' }, args: { maxCycles: 4 } })
    assert.equal(ended.result.reason, `pr-${status}`, 'an ended PR still outranks the limit')
  }
  const refuting = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
  const posting = await run({ reviews: refuting, reviewsWait: afterReviewLane('ci:collect#1.1'), garble: limitedInventory, args: { autoPush: true, maxCycles: 4 } })
  assert.equal(posting.result.reason, 'github-rate-limited')
  assert.equal(posting.labels.some(l => /^(prstate|replies)#/.test(l)), false, 'the write gate stops before reading the PR state')
  assert.equal(posting.result.state.cyclesUsed, 0)
})

test('a limit the review lane met stops the CI wait in flight before its next poll, not at its end', async () => {
  const hold = (calls, label) => label === 'ci:collect#1.1' ? afterReviewLane('reviews#1')(calls) : undefined
  const { result, calls } = await run({ reviews: LIMITED_REVIEWS, ci: { status: 'running', infraRerun: [], realFailures: [] }, inventoryWait: hold, args: { maxCycles: 4 } })
  assert.equal(result.reason, 'github-rate-limited')
  const file = `${PIN.receipts}/ci-stop-1`
  assert.ok(calls.find(c => c.label === 'ci:collect#1.1').prompt.includes(` --stop-file '${file}'`))
  const stops = calls.filter(c => c.label === 'stop:ci')
  assert.equal(stops.length, 1)
  assert.ok(stops[0].prompt.includes(`'${file}'`))
  const own = await run({ reviews: WAITING, garble: limitedInventory, args: { maxCycles: 4 } })
  assert.equal(own.result.reason, 'github-rate-limited')
  assert.equal(own.calls.some(c => c.label === 'stop:ci'), false, 'the collector\'s own limit ended its wait already')
})

test('another harvest error keeps today\'s path: every reviewer unknown, re-armed (#90)', async () => {
  const unknown = { findings: [], replies: [], bots: [bot('coderabbit', { state: 'unknown', sha: null, evidence: [], reason: 'gh: HTTP 502' })] }
  const { result } = await run({ reviews: unknown, args: { maxCycles: 2 } })
  assert.notEqual(result.reason, 'github-rate-limited')
  assert.equal(result.state.cyclesUsed, 2)
})

const cacheFill = (n, from = 0) => Array.from({ length: n }, (_, i) => ({ link: job(from + i), bucket: 'fail', digest: fnv1a(String(from + i)) }))
const STATE_REF_MAX = 8 * 1024 * 1024 // state_transfer.py's MAX: what a stateRef loads
const INLINE_STATE_MAX = 65536 // what an inline state may be
// The largest n in [0, hi] for which fits(n) holds, fits holding up to some n and failing past it.
const largest = (fits, hi) => {
  let lo = 0
  while (lo < hi) { const mid = Math.ceil((lo + hi) / 2); if (fits(mid)) lo = mid; else hi = mid - 1 }
  return lo
}
// A decision whose reason takes `bytes`: one string fills a state toward STATE_REF_MAX without thousands of entries to build.
const padding = (bytes) => ['pad#1', { verdict: 'invalid', reason: 'x'.repeat(bytes) }]
// n refuted findings, each with its reply: what grows a launch's saved state.
const refuting = (n, reason) => ({ findings: Array.from({ length: n }, (_, i) => invalidFinding({ commentId: 100 + i, reason })),
  replies: Array.from({ length: n }, (_, i) => ({ commentId: 100 + i, body: 'not so' })), bots: 'reviewed' })

test('a saved state stays loadable: the oldest CI verdict digests go first, and a state still too large is named', async () => {
  const MAX = STATE_REF_MAX
  // Loaded by stateRef (an inline state stops at 64 KiB), as large as one loads; the launch's refutations then grow it.
  const bytes = (st) => { const t = JSON.stringify(st); return t.length + 5 * (t.length - t.replace(/[^\x00-\x7e]+/g, '').length) }
  // Measured unsealed with a stand-in digest of the same length, sealed once.
  const fill = (make, hi) => seal(make(largest(n => bytes({ ...make(n), digest: '00000000' }) <= MAX, hi)))
  const base = { cyclesUsed: 1, maxCycles: 2 }
  const spent = (state, reviews) => {
    const { state: _, ...args } = adoptionArgs(state, { adoptHead: undefined })
    return run({ args: { ...args, stateRef: { outputFile: '/tmp/tasks/w1.output', digest: state.digest } }, load: state, reviews })
  }
  const small = await spent(adoptionState({ ...base, ciCache: { reruns: [], entries: [{ ...cacheFill(1)[0], head: HEAD }] } }), WAITING)
  assert.deepEqual(small.result.state.ciCache.entries, cacheFill(1), 'an entry saved with its head still loads, and is saved without it')
  const full = fill(n => unsealedState({ ...base, decisions: [padding(MAX - 200000)], ciCache: { reruns: [], entries: cacheFill(n) } }), 5000)
  const entries = full.ciCache.entries
  assert.equal(transferOf(full).error, undefined, 'a state at the bound loads')
  const cached = await spent(full, refuting(20, 'x'.repeat(1000)))
  const kept = cached.result.state.ciCache.entries
  assert.ok(kept.length > 0 && kept.length < entries.length, `${kept.length} kept`)
  assert.deepEqual(kept, entries.slice(entries.length - kept.length), 'the newest are kept')
  const dropped = entries.length - kept.length
  assert.ok(cached.logs.some(l => new RegExp(`^state: \\d+ bytes, over the ${MAX} a launch loads — the ${dropped} oldest of ${entries.length} CI verdict digest\\(s\\) left out`).test(l)), cached.logs.join('\n'))
  assert.equal(cached.result.stateTooLarge, undefined)
  assert.equal(transferOf(cached.result.state).error, undefined)
  const st = cached.result.state
  assert.match(transferOf(seal({ ...st, ciCache: { ...st.ciCache, entries: entries.slice(dropped - 1) } })).error, /^state too large/, 'as many as fit')
  // Measured as state_transfer.py measures it: a non-ASCII character is six bytes there.
  const ten = cacheFill(10)
  const heavy = fill(n => unsealedState({ ...base, ciCache: { reruns: [], entries: ten },
    decisions: Array.from({ length: n }, (_, i) => [`${i}#1`, { verdict: 'invalid', reason: '→'.repeat(300) }]) }), 10000)
  const big = await spent(heavy, refuting(20, '→'.repeat(1000)))
  assert.deepEqual(big.result.state.ciCache.entries, ten, 'none left out when leaving them all out would not fit either')
  assert.equal(big.logs.some(l => /left out/.test(l)), false)
  const refused = transferOf(big.result.state).error
  assert.match(refused, /^state too large: \d+ bytes/)
  assert.equal(big.result.stateTooLarge, Number(refused.match(/(\d+) bytes/)[1]))
  assert.ok(big.logs.some(l => l === `state: ${big.result.stateTooLarge} bytes, over the ${MAX} a launch loads — no launch can continue from it`))
  assert.ok(JSON.stringify(big.result.state).length < MAX, 'the JSON length alone would have passed it')
})

test('an inline state keeps the 64 KiB bound a typed copy was given; a stateRef loads a larger one (#539)', async () => {
  const sized = (target) => {
    const make = (n) => adoptionState({ cyclesUsed: 1, maxCycles: 2, ciCache: { reruns: [], entries: cacheFill(n) } })
    const n = largest(m => JSON.stringify(make(m)).length <= target, 40000)
    return [make(n), make(n + 1)]
  }
  const [fits, over] = sized(INLINE_STATE_MAX)
  const { state: _, ...args } = adoptionArgs(fits, { adoptHead: undefined })
  assert.equal((await run({ args: { ...args, state: fits }, reviews: WAITING })).result.state.cyclesUsed, 2, 'at the bound it loads')
  await assert.rejects(run({ args: { ...args, state: over } }), /state passed inline is 655\d\d bytes, over 65536: pass the saved output as stateRef/)
  await assert.rejects(run({ args: { ...args, state: JSON.stringify(over) } }), /over 65536/, 'a string state too')
  const ref = await run({ args: { ...args, stateRef: { outputFile: '/tmp/tasks/w1.output', digest: over.digest } }, load: over, reviews: WAITING })
  assert.equal(ref.result.state.cyclesUsed, 2, 'the same state by stateRef loads')
})

test('a relaunch from a trimmed state recalls a verdict it kept', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  const st = first.result.state
  // As many older digests as a stateRef loads; this launch's refutations then take the state over the bound.
  // Measured with st's own digest, as long as the one seal gives it.
  const pad = (n) => ({ ...st, decisions: [...st.decisions, padding(STATE_REF_MAX - 200000)],
    ciCache: { ...st.ciCache, entries: [...cacheFill(n, 1000), ...st.ciCache.entries] } })
  const lo = largest(n => JSON.stringify(pad(n)).length <= STATE_REF_MAX, 5000)
  const padded = seal(pad(lo))
  const trimmed = await run({ store, args: { ...YIELD, stateRef: { outputFile: '/tmp/tasks/w1.output', digest: padded.digest } }, load: padded,
    reviews: refuting(20, 'x'.repeat(1000)), ci: redWith(RIG).ci })
  const kept = trimmed.result.state.ciCache.entries
  assert.ok(kept.length > 1 && kept.length < lo + 1, `${kept.length} kept`)
  assert.deepEqual(kept.at(-1), st.ciCache.entries[0])
  const back = trimmed.result.state
  const again = await run({ store, args: { ...YIELD, stateRef: { outputFile: '/tmp/tasks/w2.output', digest: back.digest } }, load: back,
    reviews: WAITING, ci: redWith(RIG).ci })
  assert.deepEqual(ciLabels(again.labels), ['ci:collect#3.1', 'ci:collect#3.r1'], 'no judge')
  assert.ok(again.logs.some(l => /CI verdicts reused for 1 check\(s\)/.test(l)))
})

test('a re-run recorded under a copy\'s link still settles the execution it copied', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  const st = first.result.state
  const job = (n) => `https://github.com/o/r/actions/runs/1/job/${n}`
  // an older launch re-ran it under J2, a copy; the listing now shows J3, a copy of J2, resolved to J1
  const old = seal({ ...st, ciCache: { ...st.ciCache, reruns: [{ head: st.expectedHead, link: job(2), workflow: 'ci', check: 'hil / pico', sure: true }] } })
  const copied = await run({ store, args: { ...YIELD, state: old }, reviews: WAITING, ci: redWith({ ...RIG, link: job(1), aliases: [job(3), job(2)] }).ci })
  assert.deepEqual(ciLabels(copied.labels), ['ci:collect#2.1'], 'not reused as red: still settling')
  assert.equal(copied.result.history.at(-1).ci.status, 'running')
  const executed = await run({ store, args: { ...YIELD, state: old }, reviews: WAITING, ci: redWith({ ...RIG, link: job(4) }).ci })
  assert.ok(executed.labels.includes('ci:judge#2'), 'a new execution is no longer settling')
})

test('verdicts of any size cost the state a digest each', async () => {
  const many = Array.from({ length: 12 }, (_, i) => ({ ...RIG, check: `hil / b${i}`, firstError: `${i} →\x7f`.padEnd(5000, 'y') }))
  const store = new Map()
  const full = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(...many).ci })
  assert.equal(full.result.state.ciCache.entries.length, 12)
  assert.ok(JSON.stringify(full.result.state.ciCache).length < 3 * 1024)
  const again = await run({ store, args: { ...YIELD, state: full.result.state }, reviews: WAITING, ci: redWith(...many).ci })
  assert.deepEqual(ciLabels(again.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.r2', 'ci:collect#2.r3'], 'five links to a recall')
  assert.equal(again.result.history.at(-1).ci.realFailures.length, 12)
})

test('a collector that dies gets one fresh agent; a second death leaves the cycle without CI', async () => {
  const revived = await run({ reviews: WAITING, ci: redWith(RIG).ci, throwOn: (l) => l === 'ci:collect#1.1' })
  assert.deepEqual(ciLabels(revived.labels).slice(0, 3), ['ci:collect#1.1', 'ci:collect#1.1.retry', 'ci:collect#1.f'])
  assert.match(revived.calls.find(c => c.label === 'ci:collect#1.1.retry').prompt, / inventory --wait-seconds 0 /, 'the slice was waited once')
  assert.equal(revived.logs.some(l => /CI inventory failed/.test(l)), false)
  const dead = await run({ reviews: WAITING, ci: redWith(RIG).ci, throwOn: 'ci:collect#1.1' })
  assert.deepEqual(ciLabels(dead.labels).slice(0, 2), ['ci:collect#1.1', 'ci:collect#1.1.retry'])
  assert.ok(dead.logs.some(l => /cycle 1: CI inventory failed — the collector died/.test(l)), dead.logs.join('\n'))
  assert.equal(dead.labels.includes('ci:judge#1'), false)
  const cut = await run({ reviews: WAITING, ci: redWith(RIG).ci, garble: (l, a) => l === 'ci:collect#1.1' ? { ...a, head: a.head.slice(0, 35) } : a })
  assert.deepEqual(ciLabels(cut.labels).slice(0, 3), ['ci:collect#1.1', 'ci:collect#1.1.retry', 'ci:collect#1.f'], 'a cut head is asked once more')
  // Both lines turn red to green with the head intact: nothing downstream would notice but the seal.
  const green = await run({ reviews: WAITING, ci: redWith(RIG).ci, garble: (l, a) => l.startsWith('ci:collect#1.1') ? { ...a, status: 'green', checks: [] } : a })
  assert.ok(green.logs.some(l => /cycle 1: CI inventory failed — the collector died/.test(l)), green.logs.join('\n'))
})

test('a collector failing the same way on two cycles running stops ci-collect-failed; a passing failure re-arms after a backoff', async () => {
  const failing = (error, when = () => true) => (l, a) => l.startsWith('ci:collect#') && when(cycleOf(l))
    ? { error: typeof error === 'function' ? error(cycleOf(l)) : error, head: '', baseRef: '', status: '', mergeable: '', pending: 0, registered: 0, ignored: [], waiting: '', checks: [], requiredChecks: [], awaitingApproval: [], observedAt: '', contract: 0, seal: '' }
    : a
  const auth = await run({ args: { maxCycles: 4 }, garble: failing('gh: authentication expired') })
  assert.deepEqual([auth.result.reason, auth.result.detail, auth.result.cycles], ['ci-collect-failed', 'gh: authentication expired', 2], auth.logs.join('\n'))
  assert.deepEqual(auth.napMs, [60000], 'the first cycle without a report waits like any other')
  assert.equal(auth.labels.filter(l => l.startsWith('reviews#')).length, 2, 'no validator past the second failure')
  const died = await run({ args: { maxCycles: 4 }, throwOn: 'ci:collect#' })
  assert.deepEqual([died.result.reason, died.result.detail], ['ci-collect-failed', 'the collector died'])
  const once = await run({ args: { maxCycles: 3 }, garble: failing('gh: HTTP 502', (c) => c === 1) })
  assert.notEqual(once.result.reason, 'ci-collect-failed')
  assert.equal(once.result.pass, true, once.logs.join('\n'))
  const varied = await run({ args: { maxCycles: 3 }, garble: failing((c) => `gh: HTTP 50${c}`) })
  assert.equal(varied.result.reason, 'budget-exhausted')
  // The failure is carried in the state: a resumed launch meeting it again stops at once.
  const first = await run({ args: { maxCycles: 3, yieldAfterCycle: true }, garble: failing('gh: authentication expired') })
  assert.equal(first.result.state.last.ciCollectFailed.error, 'gh: authentication expired')
  const resumed = await run({ args: { maxCycles: 3, yieldAfterCycle: true, state: first.result.state }, garble: failing('gh: authentication expired') })
  assert.deepEqual([resumed.result.reason, resumed.result.cycles], ['ci-collect-failed', 2])
  // A failure is of the head the collector queried, not of one the review lane pushed while it ran.
  const untilFixNote = async (calls) => { for (let i = 0; i < 500 && !calls.some(c => c.label === 'resolve#1'); i++) await tick() }
  const pushed = await run({ reviews: oneValid, inventoryWait: untilFixNote, args: { maxCycles: 3, yieldAfterCycle: true }, garble: failing('gh: HTTP 502') })
  const moved = pushed.result.state.expectedHead
  assert.ok(pushed.labels.includes('resolve#1') && moved !== HEAD, pushed.logs.join('\n'))
  assert.match(pushed.calls.find(c => c.label === 'ci:collect#1.1').prompt, new RegExp(`--head ${HEAD}`))
  assert.equal(pushed.result.state.last.ciCollectFailed.head, HEAD)
  const onPushed = await run({ preflight: { head: moved, prHead: moved }, args: { maxCycles: 3, yieldAfterCycle: true, state: pushed.result.state }, garble: failing('gh: HTTP 502') })
  assert.notEqual(onPushed.result.reason, 'ci-collect-failed', 'one failure on each of two heads')
})

test('a collector of another output contract stops collector-skew at once; one with none is malformed (#619); a line off its seal is a dead relay (#293)', async () => {
  const SKEW = (got) => new RegExp(`^collect\\.py prints output contract ${got}, and this launch's workflow script reads ${COLLECT_CONTRACT}: ` +
    '.*Relaunch from the installed file \\(Workflow scriptPath "\\$\\{AGENTRC_DIR:-\\$HOME/\\.claude\\}/workflows/pr-babysit\\.js", expanded in the shell first\\)')
  for (const [name, collector, got] of [
    // A newer one: a member this copy's schema lacks.
    ['newer', (line) => ({ ...line, contract: COLLECT_CONTRACT + 1, added: [] }), COLLECT_CONTRACT + 1],
  ]) {
    const { result, labels, logs } = await run({ args: { maxCycles: 4 }, collector })
    assert.equal(result.reason, 'collector-skew', name)
    assert.match(result.detail, SKEW(got), name)
    assert.equal(result.cycles, 1, `${name}: stopped at once, not after two cycles`)
    assert.deepEqual(labels.filter(l => l.startsWith('ci:collect#')), ['ci:collect#1.1'], `${name}: no retry, no further read`)
    assert.ok(logs.some(l => SKEW(got).test(l.replace(/^cycle 1: /, ''))), logs.join('\n'))
    assert.equal(logs.some(l => /collector died|does not match its seal|off its schema/.test(l)), false, name)
  }
  // No integer contract (an older collect.py, or a line that is not the collector's): malformed, never skew.
  for (const [name, collector] of [
    ['absent', ({ contract, requiredChecks, ...line }) => line], ['null', (line) => ({ ...line, contract: null })],
    ['string', (line) => ({ ...line, contract: String(COLLECT_CONTRACT) })]]) {
    const { result, logs } = await run({ args: { maxCycles: 2 }, collector })
    assert.notEqual(result.reason, 'collector-skew', name)
    assert.ok(logs.some(l => /CI inventory failed — collect\.py's line carries no output contract \(/.test(l)), `${name}: ${logs.join('\n')}`)
  }
  // The same contract, a member altered in the file: the seal catches it.
  const altered = await run({ args: { maxCycles: 1 }, garble: (l, a) => l.startsWith('ci:collect#') && !a.error ? { ...a, observedAt: '2026-01-01T00:00:00Z' } : a })
  assert.notEqual(altered.result.reason, 'collector-skew')
  assert.ok(altered.logs.some(l => l.startsWith('ci:collect#1.1: the line does not match its seal: {')), altered.logs.join('\n'))
  assert.ok(altered.logs.some(l => l === 'cycle 1: CI inventory failed — the collector died'), altered.logs.join('\n'))
})

test('a stage that claimed its script\'s file is that call\'s definite failure, never collector-skew (#619)', async () => {
  for (const lost of [false, true]) {
    const label = 'ci:collect#1.w'
    const got = await run({ args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci,
      stageClaims: (l) => l === label, lostAnswer: (l) => lost && l === label })
    const said = `lost ${lost}: ${got.logs.join('\n')}`
    assert.notEqual(got.result.reason, 'collector-skew', said)
    assert.ok(got.logs.some(l => /^ci:collect#1\.w: \S+ holds the stage's line — the script ran nothing$/.test(l)), said)
    assert.ok(got.logs.some(l => /1 CI verdict\(s\) not stored — .*holds the stage's line, not the script's/.test(l)), said)
    assert.equal(got.labels.includes(`${label}.retry`), false, 'a definite failure gets no fresh attempt')
  }
})

test('a resumed launch collects and judges once more a stored CircleCI verdict judged incomplete before the whole-log collector (#319, #482)', async () => {
  const RAM = { check: 'ci/circleci: build', link: 'https://circleci.com/gh/hathach/tinyusb/508184', signature: "ld: region `RAM' overflowed by 744 bytes",
    firstError: "ld: region `RAM' overflowed by 744 bytes", files: [], verdict: 'rig-side' }
  const accepted = { key: keyOf(RAM), reason: 'master overflows RAM on this board', scope: 'until master fixes it' }
  const tail = j => ({ ...j, checks: j.checks.map(c => ({ ...c, failures: c.failures.map(f => ({ ...f, complete: false })) })) })
  const store = new Map()
  const args = { ...YIELD, acceptedFailures: [accepted] }
  const first = await run({ store, args, reviews: WAITING, ci: redWith(RAM).ci, judge: tail })
  assert.ok(first.logs.some(l => /not accepted — the watcher did not list every failure of its job/.test(l)), first.logs.join('\n'))
  assert.deepEqual(first.result.history.at(-1).ci.realFailures.map(f => f.recollect), [false], 'judged on the log collected now: a relaunch reads no more')
  assert.equal(first.result.state.ciCache.entries[0].refreshed, true)
  // Judged on the whole log already, it is reused by a relaunch, never collected again.
  const marked = await run({ store, args: { ...args, state: first.result.state }, reviews: WAITING, ci: redWith(RAM).ci })
  assert.deepEqual(ciLabels(marked.labels).slice(0, 2), ['ci:collect#2.1', 'ci:collect#2.r1'])
  assert.equal(marked.labels.some(l => l.startsWith('ci:judge#')), false, marked.labels.join('\n'))
  assert.deepEqual(marked.result.history.at(-1).ci.realFailures.map(f => f.recollect), [false])
  // A state from before the mark gets one refresh.
  const legacy = seal({ ...first.result.state, ciCache: { ...first.result.state.ciCache, entries: first.result.state.ciCache.entries.map(({ refreshed, ...e }) => e) } })
  const again = await run({ store, args: { ...args, state: legacy }, reviews: WAITING, ci: redWith(RAM).ci })
  assert.deepEqual(ciLabels(again.labels).slice(0, 4), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.f', 'ci:judge#2'])
  assert.ok(again.logs.some(l => l.endsWith('collected and judged again for ci/circleci: build')), again.logs.join('\n'))
  assert.equal(again.logs.some(l => /not accepted/.test(l)), false, 'the whole log made the listing complete, so the acceptance applies')
  // Still incomplete after its refresh, it stands as judged: one more judge per launch, never one per cycle.
  const still = await run({ store, args: { ...args, state: legacy, maxCycles: 4, yieldAfterCycle: undefined, yieldOnChange: true }, reviews: WAITING, ci: redWith(RAM).ci, judge: tail })
  assert.equal(still.labels.filter(l => l.startsWith('ci:judge#')).length, 1, still.labels.join('\n'))
  assert.ok(still.logs.some(l => /not accepted — the watcher did not list every failure of its job/.test(l)))
  // An Actions job's log was always whole: its stored verdict is reused as before.
  const actions = { ...RAM, check: 'build / arm', link: undefined }
  const kept = new Map()
  const judged = await run({ store: kept, args: YIELD, reviews: WAITING, ci: redWith(actions).ci, judge: tail })
  const resumed = await run({ store: kept, args: { ...YIELD, state: judged.result.state }, reviews: WAITING, ci: redWith(actions).ci })
  assert.equal(resumed.labels.some(l => l.startsWith('ci:judge#')), false)
})

test('a verdict the store lost or garbled is reused by its launch, then judged again', async () => {
  const garble = (answer, store) => { for (const [k, v] of store) store.set(k, { ...v, bucket: 'cancel' }); return answer }
  const lose = (answer, store) => { store.clear(); return answer }
  const cases = [[garble, null, []], [lose, null, []], [(a, store) => lose(null, store), /the collector died/, ['ci:collect#1.w.retry']], [(a, store) => lose({ ...a, error: 'disk full' }, store), /disk full/, []]]
  for (const [remember, why, retried] of cases) {
    const store = new Map()
    const first = await run({ store, remember, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
    assert.equal(first.logs.some(l => /1 CI verdict\(s\) not stored — .*judged again by a later launch/.test(l) && why.test(l)), !!why, first.logs.join('\n'))
    const within = await run({ store: new Map(), remember, args: { autoPush: true, maxCycles: 2 }, reviews: WAITING, ci: redWith(RIG).ci })
    assert.deepEqual(ciLabels(within.labels), ['ci:collect#1.1', 'ci:collect#1.f', 'ci:judge#1', 'ci:collect#1.w', ...retried, 'ci:collect#2.1'], 'its own launch reuses it')
    const again = await run({ store, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
    assert.deepEqual(ciLabels(again.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.f', 'ci:judge#2', 'ci:collect#2.w'])
  }
})

test('a recalled verdict that is missing or fails its digest is judged again', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  const tampered = (answer) => ({ ...answer, verdicts: answer.verdicts.map(v => ({ ...v, failures: v.failures.map(f => ({ ...f, verdict: 'real' })) })) })
  for (const [over, why] of [[{ recall: tampered }, /recalled with another digest/], [{ store: new Map() }, /not in the store/]]) {
    const again = await run({ store, ...over, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
    assert.ok(again.logs.some(l => why.test(l)), again.logs.join('\n'))
    assert.ok(again.labels.includes('ci:judge#2'))
    assert.equal(again.result.history.at(-1).ci.realFailures[0].verdict, 'rig-side')
  }
  for (const recall of [() => null, (a) => ({ ...a, error: 'gone', verdicts: [] })]) {
    const again = await run({ store, recall, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(RIG).ci })
    assert.ok(again.logs.some(l => /CI verdicts not recalled/.test(l)), again.logs.join('\n'))
    assert.ok(again.labels.includes('ci:judge#2'))
  }
})

test('a recall line that fails its seal costs its own batch a fresh relay, and a re-judge only if that fails too', async () => {
  // #3988: one 28 KB recall line lost every failure's cell, then a firstError; the seal voided all 40 verdicts.
  const six = Array.from({ length: 6 }, (_, i) => ({ ...RIG, check: `hil / b${i}`, cell: `b${i}` }))
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(...six).ci })
  const dropCell = (a) => ({ ...a, verdicts: a.verdicts.map(v => ({ ...v, failures: v.failures.map(({ cell, ...f }) => f) })) })
  const again = (only) => run({ store, garble: (l, a) => only(l) ? dropCell(a) : a, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(...six).ci })
  const once = await again(l => l === 'ci:collect#2.r1')
  assert.deepEqual(ciLabels(once.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.r2', 'ci:collect#2.r1.retry'])
  assert.equal(once.result.history.at(-1).ci.realFailures.length, 6)
  const twice = await again(l => l.startsWith('ci:collect#2.r1'))
  assert.ok(twice.logs.some(l => /CI verdicts not recalled for hil \/ b0, .*hil \/ b4 — the collector died/.test(l)), twice.logs.join('\n'))
  assert.ok(twice.logs.some(l => /CI verdicts reused for 1 check/.test(l)), 'the other batch is recalled')
  const judged = twice.calls.find(c => c.label === 'ci:judge#2').prompt
  assert.ok(['b0', 'b1', 'b2', 'b3', 'b4'].every(b => judged.includes(`hil / ${b}`)) && !judged.includes('hil / b5'), 'only the lost batch is judged again')
})

test('a link the recall held back for room comes back in its own recall, and one too large to relay is judged again', async () => {
  // tinyusb#4019: one recall line of 51 KB, a HIL job's 113 failures in it, that no relay could copy.
  const four = Array.from({ length: 4 }, (_, i) => ({ ...RIG, check: `hil / b${i}`, cell: `b${i}` }))
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(...four).ci })
  // b0 has a failure too large for any line; b2 and b3 do not fit beside b1, and each comes back as one page.
  const held = new Map([[job(3), [0]], [job(4), [0]]])
  const dropped = (lost) => (a, text) => lost(({ ...a, verdicts: a.verdicts.filter(v => v.link !== job(1)) }), text)
  const again = (lost) => run({ store, held, recall: dropped(lost), args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: redWith(...four).ci })
  const judgedOf = (r) => ['b0', 'b1', 'b2', 'b3'].filter(b => r.calls.find(c => c.label === 'ci:judge#2').prompt.includes(`hil / ${b}`))

  const ok = await again(a => a)
  assert.deepEqual(ciLabels(ok.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.r1.2.p1', 'ci:collect#2.r1.3.p1', 'ci:collect#2.f', 'ci:judge#2', 'ci:collect#2.w'])
  assert.match(ok.calls.find(c => c.label === 'ci:collect#2.r1.2.p1').prompt, new RegExp(` recall --check '${job(3)}' --offset 0 --repo `))
  assert.match(ok.calls.find(c => c.label === 'ci:collect#2.r1.3.p1').prompt, new RegExp(` recall --check '${job(4)}' --offset 0 --repo `))
  assert.ok(ok.logs.includes('cycle 2: CI verdict for hil / b0 not returned by the recall (too large to relay, or not in the store) — judged again'), ok.logs.join('\n'))
  assert.ok(ok.logs.some(l => /CI verdicts reused for 3 check/.test(l)), ok.logs.join('\n'))
  assert.deepEqual(judgedOf(ok), ['b0'])

  const b3 = (text) => text.includes(`--check '${job(4)}' --offset`)
  for (const [lost, why] of [[(a, text) => b3(text) ? { ...a, error: 'gone', verdicts: [] } : a, 'gone'], [(a, text) => b3(text) ? { ...a, verdicts: [] } : a, 'its recall did not return it']]) {
    const failed = await again(lost)
    assert.ok(failed.logs.includes(`cycle 2: CI verdict not recalled for hil / b3 — page 1 of 1: ${why}`), failed.logs.join('\n'))
    assert.ok(failed.logs.some(l => /CI verdicts reused for 2 check/.test(l)), 'the first recall and the other held-back link stand')
    assert.deepEqual(judgedOf(failed), ['b0', 'b3'])
  }
})

test('a verdict too large for one line is recalled in pages that join into it, and a lost or changed page is judged again', async () => {
  // #25: tinyusb#4019's 113-failure HIL verdict was judged again on every launch.
  const two = [{ ...RIG, check: 'hil / b0', cell: 'b0' }, { ...RIG, check: 'hil / b1', cell: 'b1' }]
  const many = (judged) => ({ ...judged, checks: judged.checks.map(c => c.link !== job(1) ? c
    : { ...c, failures: [0, 1, 2].map(n => ({ ...c.failures[0], firstError: `board ${n} did not enumerate`, signature: `board ${n}` })) }) })
  const held = new Map([[job(1), [0, 2]]])
  // Beside another link or alone, the big one is held back with its page starts.
  for (const ci of [redWith(...two).ci, redWith(two[0]).ci]) {
    const store = new Map()
    const first = await run({ store, judge: many, args: YIELD, reviews: WAITING, ci })
    const again = (recall) => run({ store, held, recall, judge: many, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci })
    const ok = await again()
    assert.deepEqual(ciLabels(ok.labels), ['ci:collect#2.1', 'ci:collect#2.r1', 'ci:collect#2.r1.2.p1', 'ci:collect#2.r1.2.p2'])
    assert.match(ok.calls.find(c => c.label === 'ci:collect#2.r1.2.p2').prompt, new RegExp(` recall --check '${job(1)}' --offset 2 --repo `))
    assert.ok(ok.logs.some(l => new RegExp(`CI verdicts reused for ${ci.realFailures.length} check`).test(l)), ok.logs.join('\n'))
    assert.deepEqual(ok.result.history.at(-1).ci.realFailures.filter(f => f.check === 'hil / b0').map(f => f.firstError),
      ['board 0 did not enumerate', 'board 1 did not enumerate', 'board 2 did not enumerate'])

    const second = (text) => / --offset 2 /.test(text)
    for (const [recall, why] of [
      [(a, text) => second(text) ? null : a, 'CI verdict not recalled for hil / b0 — page 2 of 2: the collector died'],
      [(a, text) => second(text) ? { ...a, verdicts: [] } : a, 'CI verdict not recalled for hil / b0 — page 2 of 2: its recall did not return it'],
      [(a, text) => second(text) ? { ...a, verdicts: a.verdicts.map(v => ({ ...v, failures: [] })) } : a, 'CI verdict for hil / b0 recalled with another digest — judged again'],
    ]) {
      const failed = await again(recall)
      assert.ok(failed.logs.includes(`cycle 2: ${why}`), failed.logs.join('\n'))
      assert.ok(failed.calls.find(c => c.label === 'ci:judge#2').prompt.includes('hil / b0'))
    }
  }
})

test('a cached verdict is reused only while its check keeps the same conclusion', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  assert.equal(first.result.state.ciCache.entries[0].bucket, 'fail')
  const cancelled = await run({ store, args: { ...YIELD, state: first.result.state }, reviews: WAITING, ci: { ...redWith(RIG).ci, bucket: 'cancel' } })
  assert.equal(cancelled.labels.includes('ci:collect#2.r1'), false, 'nothing to recall for another conclusion')
  assert.ok(cancelled.labels.includes('ci:judge#2'), 'a conclusion updated under the same link is judged again')
  assert.deepEqual(cancelled.result.state.ciCache.entries.map(e => e.bucket), ['cancel'], 'and its new verdict replaces the old')
})

// Load a state and save it again with no cycle run: its spent budget stops the launch before preflight.
const reload = async (state, args = {}) => {
  const r = await run({ args: { ...YIELD, ...args, maxCycles: undefined, state } })
  assert.equal(r.result.reason, 'budget-exhausted')
  assert.deepEqual(r.labels, [])
  return r.result.state
}

test('a saved state survives a load and save unchanged', async () => {
  const twice = async (opts, later = opts) => {
    const first = await run({ ...opts, args: { ...YIELD, ...opts.args } })
    const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
    return run({ preflight: at, ...later, args: { ...YIELD, ...later.args, state: first.result.state } })
  }
  const reversed = { findings: [invalidFinding({ changeReason: 'the fix landed differently' })], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' }
  const cases = {
    'repeated dismissals': await twice({ reviews: owing, challenge: upheld }),
    'a changed verdict': await twice({ reviews: oneValid }, { reviews: reversed }),
    'a writer rejection': await twice({ reviews: oneValid, fix: rejecting('1#1') }),
    'accepted failures': await run({ ...redWith(PVS), args: { ...YIELD, acceptedFailures: [byKey()] }, reviews: WAITING }),
  }
  const { state: dismissed } = cases['repeated dismissals'].result
  assert.deepEqual(dismissed.debt, [[5, { dismissals: ['5#1'], notes: [], digest: 'd5' }]], 'the dismissal is owed across both launches')
  assert.equal(cases['a changed verdict'].result.state.decisions[0][1].verdict, 'invalid', 'the reversal is the settled verdict')
  assert.ok(cases['a writer rejection'].result.state.decisions[0][1].rejection, 'the rejection is recorded')
  assert.ok(cases['a writer rejection'].result.state.holds.some(([id]) => id === '1#1'), 'and held')
  assert.deepEqual(cases['accepted failures'].result.state.acceptedFailures, [PVS_KEY])
  for (const [name, { result }] of Object.entries(cases)) {
    const spent = seal({ ...result.state, maxCycles: result.state.cyclesUsed })
    // An acceptance holds only while each launch renews it.
    const renewed = name === 'accepted failures' ? { acceptedFailures: [byKey()] } : {}
    assert.deepEqual(await reload(spent, renewed), spent, `${name}: a load and save changes nothing`)
  }
})

test('ciNotes reach the judge prompt verbatim, and only when given', async () => {
  const red = { status: 'red', infraRerun: [], realFailures: [UNPLACED] }
  const noted = await run({ ci: red, args: { maxCycles: 1, ciNotes: 'PVS-Studio exit 2 is the license expiry warning: rig-side, see run 35171132943' } })
  assert.match(noted.calls.find(c => c.label === 'ci:judge#1').prompt, /caller established[\s\S]*license expiry warning: rig-side, see run 35171132943/)
  const bare = await run({ ci: red, args: { maxCycles: 1 } })
  assert.doesNotMatch(bare.calls.find(c => c.label === 'ci:judge#1').prompt, /caller established/)
})

test('the CI contract names the three verdicts and nothing else', async () => {
  const { calls } = await run({ ci: { status: 'red', infraRerun: [], realFailures: [UNPLACED] }, args: { maxCycles: 1 } })
  const judge = calls.find(c => c.label === 'ci:judge#1')
  assert.equal(judge.agentType, 'pr-ci-watcher')
  const item = judge.schema.properties.checks.items.properties.failures.items
  assert.deepEqual(item.required, ['check', 'workflow', 'job', 'cell', 'signature', 'runId', 'complete', 'firstError', 'files', 'verdict'])
  assert.deepEqual(judge.schema.required, ['checks', 'infraRerun'])
  assert.deepEqual(item.properties.verdict.enum, ['real', 'rig-side', 'unclassified'])
  assert.deepEqual(item.properties.runId.type, ['integer', 'null'], 'a check whose link names no run has no run id')
  assert.equal(item.additionalProperties, false)
})

// caller-accepted CI failures

const PVS = { check: 'pvs / analyze', workflow: 'static', job: 'pvs', cell: null, signature: 'license expires in 12 days', firstError: 'exit 2 after Analysis finished', files: [], verdict: 'rig-side' }
// The retired long form, refused: a caller copies the key the result shows.
const longForm = (over = {}) => ({ workflow: 'static', job: 'pvs', cell: null, signature: 'license expires in 12 days', reason: 'PVS license renewal pending', scope: 'until the license is renewed', ...over })
const redWith = (...failures) => ({ ci: { status: 'red', infraRerun: [], realFailures: failures } })

// fnv1a64 of JSON.stringify(['ci', 'pvs / analyze', 'license expires in 12 days']), computed outside the workflow.
const PVS_KEY = '1f1a4bfe929a72bb'
assert.equal(keyOf(PVS), PVS_KEY)
const byKey = (over = {}) => ({ key: PVS_KEY, reason: 'PVS license renewal pending', scope: 'until the license is renewed', ...over })

test('a PR merged or closed before the launch stops at preflight, its state kept', async () => {
  for (const [prState, reason, args] of [['MERGED', 'pr-merged', { yieldOnChange: true, maxCycles: 4 }], ['CLOSED', 'pr-closed', { lane: 'reviews', yieldAfterCycle: true }]]) {
    const state = adoptionState()
    const { result, labels, logs } = await run({
      reviews: oneValid, args: { autoPush: true, ...adoptionArgs(state, { adoptHead: undefined, yieldAfterCycle: undefined, ...args }) },
      preflight: { prState, dirty: [' M src/a.c'] },
    })
    assert.equal(result.reason, reason, prState)
    assert.equal(result.pass, false)
    assert.deepEqual(labels, ['preflight'], `${prState}: nothing waited for, harvested or judged`)
    assert.equal(result.state.cyclesUsed, state.cyclesUsed)
    assert.deepEqual(result.state.last, state.last)
    assert.ok(logs.some(l => l === `preflight: PR #3888 is ${prState.toLowerCase()} — nothing to babysit`), logs.join('\n'))
  }
})

test('a PR merged or closed mid-launch ends both lanes at the CI lane\'s next read (#70)', async () => {
  const ended = (status) => ({ ...GREEN, status, mergeable: 'UNKNOWN', headSha: FOREIGN })
  for (const status of ['merged', 'closed']) {
    // Cycle 1 waits on a bot; the PR is merged during cycle 2's CI wait, whatever head it ended on.
    const { result, labels, logs } = await run({
      reviews: { findings: [], replies: [], bots: 'pending' },
      ci: (label) => label.startsWith('ci:collect#1.') ? GREEN : label === 'ci:collect#2.1' ? RUNNING : ended(status),
      args: { maxCycles: 6, yieldOnChange: true },
    })
    assert.equal(result.reason, `pr-${status}`, logs.join('\n'))
    assert.equal(result.cycles, 2)
    assert.deepEqual(labels.filter(l => l.startsWith('ci:')), ['ci:collect#1.1', 'ci:collect#2.1', 'ci:collect#2.2'], 'no further wait, re-read or judge')
    assert.equal(result.state.cyclesUsed, 2)
    assert.ok(logs.some(l => l === `cycle 2: PR #3888 is ${status} — ending both lanes`), logs.join('\n'))
  }
  // A review-lane fix in flight is left unpublished.
  const fixing = await run({ reviews: oneValid, ci: ended('merged'), args: { autoPush: true, maxCycles: 3 } })
  assert.equal(fixing.result.reason, 'pr-merged')
  assert.equal(fixing.labels.some(l => /^(commit|push|replies|resolve)#/.test(l)), false, fixing.labels.join(', '))
  // A refutation is not posted once the CI lane has read the merge.
  const refuting = await run({
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not a bug' }], bots: 'reviewed' },
    ci: ended('merged'), args: { autoPush: true, maxCycles: 3 },
  })
  assert.equal(refuting.result.reason, 'pr-merged')
  assert.equal(refuting.labels.some(l => l.startsWith('replies#')), false, refuting.labels.join(', '))
})

test('fix notes are not posted once the CI lane reads the merge during the push', async () => {
  // The merge lands after the commit's audit, while the push is under way.
  const trace = []
  const { result, labels } = await run({
    trace, reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 3 },
    ci: () => trace.some(c => c.label.startsWith('audit#')) ? { ...GREEN, status: 'merged', mergeable: 'UNKNOWN' } : RUNNING,
  })
  assert.equal(result.reason, 'pr-merged')
  assert.ok(result.history[0].reviewPush.pass, 'the push receipt is kept')
  assert.equal(labels.some(l => l.startsWith('resolve#')), false, labels.join(', '))
})

test('a GitHub write reads the PR state first, and goes on only for a verified OPEN', async () => {
  const refuting = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not a bug' }], bots: 'reviewed' }
  const writes = (labels) => labels.filter(l => /^(prstate|replies)#/.test(l))
  for (const [name, args] of [['both lanes', { autoPush: true, maxCycles: 3 }], ['reviews lane alone', { autoPush: true, lane: 'reviews', yieldAfterCycle: true }]]) {
    for (const [state, reason] of [['MERGED', 'pr-merged'], ['CLOSED', 'pr-closed'], [null, 'pr-state-unread'], ['', 'pr-state-unread']]) {
      const { result, labels } = await run({ reviews: refuting, prState: state, args })
      assert.equal(result.reason, reason, `${name}, ${state}`)
      // A dead relay gets its one fresh attempt.
      assert.deepEqual(writes(labels), state === null ? ['prstate#1-replies', 'prstate#1-replies.retry'] : ['prstate#1-replies'], `${name}, ${state}: nothing posted`)
    }
    const open = await run({ reviews: refuting, args })
    assert.deepEqual(writes(open.labels), ['prstate#1-replies', 'replies#1'], name)
  }
  // The CI lane still waiting is no stand-in for the read: its merged result may not have arrived.
  const watched = await run({ reviews: refuting, ci: RUNNING, args: { autoPush: true, maxCycles: 1 } })
  assert.deepEqual(writes(watched.labels), ['prstate#1-replies', 'replies#1'])
  const unread = await run({ reviews: refuting, prState: null, args: { autoPush: true, maxCycles: 3 } })
  assert.ok(unread.logs.some(l => l === 'prstate#1-replies: PR #3888 state unread — the relay died'), unread.logs.join('\n'))
  assert.match(unread.calls.find(c => c.label === 'prstate#1-replies').prompt, /run exactly `AGENTRC_EMIT='[^']+\/prstate_1-replies\.1\.[0-9a-f]{8}\.js' '\/usr\/bin\/python3' "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}"\/skills\/pr-babysit\/scripts\/preflight\.py --state 3888 --repo 'hathach\/tinyusb'` /)
  // A line that turns MERGED into OPEN fails the script's seal: it is no answer, and nothing is posted.
  const forged = await run({ reviews: refuting, prState: 'MERGED', garble: (l, a) => l.startsWith('prstate#') && a ? { ...a, state: 'OPEN' } : a, args: { autoPush: true, maxCycles: 3 } })
  assert.equal(forged.result.reason, 'pr-state-unread')
  assert.deepEqual(writes(forged.labels), ['prstate#1-replies', 'prstate#1-replies.retry'])
  assert.ok(forged.logs.some(l => l.startsWith('prstate#1-replies: the line does not match its seal: {')), forged.logs.join('\n'))
})

test('the CI judge, which may re-run checks, is dispatched only for a PR read OPEN just before', async () => {
  const args = { yieldAfterCycle: true, maxCycles: 3 }
  const judge = (labels) => labels.filter(l => /^(prstate#|ci:judge#)/.test(l))
  const merged = await run({ ...redWith(PVS), prState: 'MERGED', args })
  assert.equal(merged.result.reason, 'pr-merged')
  assert.deepEqual(judge(merged.labels), ['prstate#1-judge'])
  const open = await run({ ...redWith(PVS), args })
  assert.deepEqual(judge(open.labels).slice(0, 2), ['prstate#1-judge', 'ci:judge#1'])
})

test('the CodeRabbit trigger and a caller settlement read the PR state first', async () => {
  const cr = await run({
    args: { coderabbitTrigger: true, autoPush: true, lane: 'reviews', yieldAfterCycle: true },
    reviews: quiet([skippedCr()]), prState: 'MERGED',
  })
  assert.equal(cr.result.reason, 'pr-merged')
  assert.deepEqual(cr.labels.filter(l => /^(prstate|crtrigger)#/.test(l)), ['prstate#1-crtrigger'])
  const { edited, at, state, settlement } = await reanswered()
  const settle = await run({ reviews: edited, preflight: at, prState: 'CLOSED', args: { ...YIELD, state, replySettlements: [settlement] } })
  assert.equal(settle.result.reason, 'pr-closed')
  assert.deepEqual(settle.labels.filter(l => /^(prstate|reuse)#/.test(l)), ['prstate#3-reuse'])
})

test('a push refused on a PR no longer open, or of an unreadable state, stops the launch, its commit kept as the candidate', async () => {
  for (const [prState, detail, reason] of [['UNREAD', 'PR #3888 state is unreadable: nothing pushed', 'pr-state-unread'], ['MERGED', 'PR #3888 is merged: nothing pushed', 'pr-merged']]) {
    const { result, calls } = await run({
      reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 3 },
      push: { pushed: false, detail, heads: [], prState },
    })
    assert.equal(result.reason, reason)
    assert.equal(result.history[0].reviewPushFailed.prState, prState.toLowerCase())
    assert.equal(result.state.pending.stage, 'push-failed')
    assert.match(calls.find(c => c.label === 'push#1-review').prompt, / --open-pr 3888 --repo 'hathach\/tinyusb'`/)
  }
})

test('a retry that finds the PR merged after a lost receipt stops pr-merged, publication unknown', async () => {
  const refusal = { pushed: false, detail: 'PR #3888 is merged: nothing pushed', heads: [], prState: 'MERGED' }
  const review = await run({
    reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 3 },
    push: refusal, garble: (l, a) => l === 'push#1-review' ? null : a,
  })
  assert.equal(review.result.reason, 'pr-merged')
  assert.equal(review.result.history[0].reviewPushFailed.published, 'unknown')
  assert.equal(review.result.state.pending.stage, 'publication-unknown')
  const state = adoptionState()
  const adopt = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
    adoptPush: (label) => label === 'adopt:push' ? null : refusal,
  })
  assert.equal(adopt.result.reason, 'pr-merged')
  assert.equal(adopt.result.history.at(-1).adoption.publication, 'unknown')
  assert.equal(adopt.result.state.pending.stage, 'adopt-push-unknown')
})

test('a PR conflicting with its base stops, judging nothing, whatever its checks say (#51)', async () => {
  for (const [name, over] of [
    ['passing checks', {}],
    ['only accepted failures', { realFailures: [PVS], args: { acceptedFailures: [byKey()] } }],
  ]) {
    const { result, labels, logs } = await run({
      ci: { status: 'conflicting', infraRerun: [], realFailures: over.realFailures ?? [] }, args: { maxCycles: 3, ...over.args },
    })
    assert.equal(result.pass, false, name)
    assert.equal(result.reason, 'pr-conflicting', name)
    assert.deepEqual(labels.filter(l => l.startsWith('ci:')), ['ci:collect#1.1'], `${name}: no evidence read, no judge`)
    assert.ok(logs.some(l => /conflicts with its base — no check result stands for it/.test(l)), logs.join('\n'))
  }
  const { result, logs } = await run({
    reviews: oneValid, args: { autoPush: true, maxCycles: 1 }, ci: { status: 'conflicting', infraRerun: [], realFailures: [] },
  })
  assert.notEqual(result.reason, 'pr-conflicting', 'the review push made a new head, whose CI is read next')
  assert.ok(logs.some(l => /review-lane push superseded the CI run/.test(l)), logs.join('\n'))
})

test('unknown mergeability is never green, nor red that an acceptance could pass (#51)', async () => {
  const { result, logs } = await run({
    ci: { status: 'running', mergeable: 'UNKNOWN', pending: 0, infraRerun: [], realFailures: [PVS] },
    args: { acceptedFailures: [byKey()], maxCycles: 1 },
  })
  assert.notEqual(result.pass, true)
  assert.equal(logs.some(l => /CI inventory is inconsistent/.test(l)), false, 'running with no pending check is consistent while GitHub decides')
  const contradicted = await run({ ci: { ...GREEN, mergeable: 'CONFLICTING' }, args: { maxCycles: 1 } })
  assert.ok(contradicted.logs.some(l => /CI inventory is inconsistent/.test(l)), 'green on a conflicting PR is no inventory')
  assert.notEqual(contradicted.result.pass, true)
})

test('a run red only from accepted failures passes, listing them, and is never called green', async () => {
  const { result, logs, labels } = await run({ ...redWith(PVS), args: { acceptedFailures: [byKey()] } })
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  assert.deepEqual(result.acceptedFailures, [{ check: 'pvs / analyze', workflow: 'static', job: 'pvs', cell: null, signature: 'license expires in 12 days', key: PVS_KEY, verdict: 'rig-side', reason: 'PVS license renewal pending', scope: 'until the license is renewed' }])
  assert.equal(result.observation.ci.realFailures[0].key, PVS_KEY, 'the observed report carries the key a caller accepts it by')
  assert.equal(result.observation.ci.realFailures[0].link, failedChecks(redWith(PVS).ci)[0].link, 'and the execution merge.py matches it on')
  assert.match(summaries(logs)[0], /^cycle 1 summary — CI red, accepted failures only/)
  assert.match(rowsOf(summaries(logs)[0])[0][3], /^accepted, not fixed: PVS license renewal pending/)
  assert.equal(rowsOf(summaries(logs)[0])[0][2], 'rig-side', 'the watcher\'s classification is kept')
  assert.ok(logs.some(l => /CI red only from 1 accepted failure\(s\)/.test(l)))
  assert.ok(!logs.some(l => /PR is green/.test(l)))
  assert.equal(labels.some(l => l.startsWith('fix:')), false)
  assert.deepEqual(result.state.acceptedFailures, [PVS_KEY], 'the state keeps the key alone')
})

test('a green run is called green and lists no accepted failures', async () => {
  const { result, logs } = await run({ reviews: { findings: [], replies: [], bots: 'reviewed' } })
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  assert.equal('acceptedFailures' in result, false)
  assert.ok(logs.some(l => /PR is green with no unresolved valid findings/.test(l)), logs.join('\n'))
})

// [case, run options, acceptedFailures, passes, a log line it must print]. No accepted failure is ever fixed or called green.
test('an acceptance passes only the exact failure its key names, completely listed, on a settled report of this head', async () => {
  const RAM = { check: 'ci/circleci: build---one-random-make-apm32f10x-large-arm-gcc', workflow: 'ci', job: 'build', cell: 'apm32f103_dev_board device/net_lwip_webserver',
    signature: "ld: region `RAM' overflowed by 744 bytes", firstError: "ld: region `RAM' overflowed by 744 bytes", files: [], verdict: 'rig-side' }
  const ram = { key: keyOf(RAM), reason: 'master overflows RAM on this board', scope: 'until master fixes it' }
  const otherHead = { headSha: 'f'.repeat(40) }
  const INCONSISTENT = /CI inventory is inconsistent — head fffffff for /
  for (const [name, opts, accepted, passes, line] of [
    ['a wrong key', redWith(PVS), [byKey({ key: '0'.repeat(16) })], false, /accepted failure 0{16} matches no failure on this head/],
    ['a failure the watcher calls real', redWith({ ...PVS, verdict: 'real', files: ['src/a.c'] }), [byKey()], true, null],
    ['checks still pending', { ci: { status: 'running', infraRerun: [], realFailures: [PVS] } }, [byKey()], false, null],
    ['an infra re-run still settling', { ci: { status: 'red', infraRerun: ['build / flaky'], realFailures: [PVS] } }, [byKey()], false, /^cycle 1 summary — CI red,(?! accepted failures only)/],
    ['a new diagnostic on the accepted check', redWith({ ...PVS, signature: 'license expired' }), [byKey()], false, null],
    ['the same diagnostic on another check', redWith({ ...PVS, check: 'pvs / analyze (arm)' }), [byKey()], false, null],
    ['a second failure in the accepted cell', redWith(PVS, { ...PVS, signature: 'V501 identical sub-expressions', firstError: 'V501', verdict: 'unclassified' }), [byKey()], false, null],
    ['a real failure on another head', { ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'build / arm', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }], ...otherHead } }, [byKey()], false, INCONSISTENT],
    ['the accepted failure on another head', { ci: { ...redWith(PVS).ci, ...otherHead } }, [byKey()], false, INCONSISTENT],
    ['green on another head', { ci: { ...GREEN, ...otherHead } }, [byKey()], false, INCONSISTENT],
    // #319: a CircleCI job passes on the complete listing a whole log lets the watcher give, and only on that.
    ['a completely listed CircleCI failure', redWith({ ...RAM, complete: true }), [ram], true, null],
    ['a CircleCI failure listed from a log tail', redWith({ ...RAM, complete: false }), [ram], false, /not accepted — the watcher did not list every failure of its job/],
    ['replies still owed', { ...redWith(PVS), args: { maxCycles: 2 }, dropDoneIds: () => true, reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' } }, [byKey()], false,
      /CI red only from accepted failures but 1 comment\(s\) still owed an answer/],
  ]) {
    const { result, labels, logs } = await run({ ...opts, args: { maxCycles: 1, ...opts.args, acceptedFailures: accepted } })
    assert.equal(result.pass === true, passes, `${name}: ${JSON.stringify(result.reason)}`)
    if (line) assert.ok(logs.some(l => line.test(l)), `${name}: ${logs.join('\n')}`)
    assert.equal(labels.some(l => /^(fix:|commit#|push#)/.test(l)), false, `${name}: ${labels.join(', ')}`)
    assert.ok(!logs.some(l => /PR (is )?green/.test(l)), name)
  }
})

test('the key holds no judge label, so a failure judged again with another cell, job or workflow keeps its acceptance (#36)', async () => {
  const MSP = { check: 'cmake (msp430-gcc) / family (msp430)', workflow: 'cmake', job: 'family', cell: 'msp430', signature: '##[error]Process completed with exit code 1.', firstError: 'exit 1', files: [], verdict: 'rig-side' }
  const named = await run({ ...redWith(MSP), args: { acceptedFailures: [byKey()] } })
  const key = named.result.observation.ci.realFailures[0].key
  assert.equal(key, keyOf(MSP))
  const { result } = await run({ ...redWith({ ...MSP, cell: null, job: 'family (msp430)', workflow: 'cmake (msp430-gcc)' }), args: { acceptedFailures: [byKey({ key })] } })
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  const hil = await run({ ...redWith(cellFailure('pico a', 'rig-side'), cellFailure('pico b', 'rig-side')), args: { acceptedFailures: [byKey()] } })
  const keys = hil.result.observation.ci.realFailures.map(f => f.key)
  assert.deepEqual(keys, [keyOf(cellFailure('pico a')), keyOf(cellFailure('pico b'))])
  assert.notEqual(keys[0], keys[1], 'a HIL cell is told apart by the signature collect.py prefixes with it')
})

test('one acceptance covers every failure its key names, such as two HIL cells failing the same way (#225)', async () => {
  const esp = (cell, over) => ({ ...cellFailure(cell, 'rig-side'), signature: 'esptool 5.3.1 is installed; the runner needs esptool 5.2.0', ...over })
  const accepted = { key: keyOf(esp('esp32s3')), reason: 'host esptool', scope: 'ci.lan' }
  const both = await run({ ...redWith(RIG), judge: judgeWith([esp('esp32s3'), esp('p4')]), args: { acceptedFailures: [accepted] } })
  assert.equal(both.result.pass, true, JSON.stringify(both.result.reason))
  assert.deepEqual(both.result.acceptedFailures.map(f => [f.cell, f.key]), [['esp32s3', accepted.key], ['p4', accepted.key]])
  // the key holds no cell, so a relabel or a cell gone keeps the acceptance (#36)
  const relabeled = await run({ ...redWith(RIG), judge: judgeWith([esp('p4')]), args: { acceptedFailures: [accepted] } })
  assert.equal(relabeled.result.pass, true, JSON.stringify(relabeled.result.reason))
  const partial = await run({ ...redWith(RIG), judge: judgeWith([esp('esp32s3'), esp('p4', { complete: false })]), args: { acceptedFailures: [accepted] } })
  assert.notEqual(partial.result.pass, true, 'each still needs a complete listing of its job')
})

test('an acceptance not renewed on a resumed launch no longer applies, and says so', async () => {
  const first = await run({ ...redWith(PVS), args: { acceptedFailures: [byKey()], maxCycles: 3, yieldAfterCycle: true } })
  const { result, logs } = await run({ ...redWith(PVS), args: { maxCycles: 3, state: first.result.state } })
  assert.ok(logs.some(l => new RegExp(`accepted failure not renewed by this launch, no longer accepted: key ${PVS_KEY}$`).test(l)))
  assert.notEqual(result.pass, true)
  assert.deepEqual(result.state.acceptedFailures, [])
})

test('a mislabeled commit SHA is not shown as a commit', async () => {
  // The SHA in the table is the committer's, validated rather than trusted.
  const { logs } = await run({ reviews: oneValid, audit: { sha: 'committed 1234567 insertions' } })
  assert.equal(rowsOf(summaries(logs)[0])[0][4], '-')
  // And the pusher cannot rename it: the table reports the commit that was audited.
  const relabeled = await run({ reviews: oneValid, push: { detail: 'pushed deadbeefdeadbeefdeadbeefdeadbeefdeadbeef' } })
  assert.equal(rowsOf(summaries(relabeled.logs)[0])[0][4], shaFor(1).slice(0, 8))
})

test('a harvest that failed twice stops the launch at once, the validator never dispatched (#205)', async () => {
  const failed = { headSha: '', observedAt: '', headEventAt: null, headEventEvidence: 'harvest failed', fingerprint: '', bots: [], botsWhole: true,
    findings: [], replies: [], harvestError: 'PyYAML is not installed' }
  const { result, labels, logs } = await run({ reviews: failed, args: { autoPush: true, maxCycles: 4 } })
  assert.equal(result.reason, 'harvest-failed')
  assert.equal(result.detail, 'PyYAML is not installed')
  assert.equal(result.history[0].error, 'harvest.py failed: PyYAML is not installed')
  assert.deepEqual(labels.filter(l => l.startsWith('reviews')), ['reviews:harvest#1', 'reviews:harvest#1.retry'], 'run once more, no validator and no further cycle')
  assert.equal(labels.some(l => /^(fix:|commit#|push#)/.test(l)), false)
  assert.equal(result.history[0].ci.status, 'green', 'the CI lane is still awaited')
  assert.ok(logs.some(l => l === 'cycle 1: harvest.py failed twice — PyYAML is not installed'), logs.join('\n'))
})

test('a report carrying both a rate limit and a harvest error takes the rate-limit path', async () => {
  const { result } = await run({ reviews: { ...LIMITED_REVIEWS, harvestError: 'PyYAML is not installed' }, args: { maxCycles: 4 } })
  assert.equal(result.reason, 'github-rate-limited')
  assert.deepEqual(result.rateLimit, LIMITED_REVIEWS.rateLimit)
  assert.equal(result.state.cyclesUsed, 0)
})

test('a harvest that wrote no line is retried and reported by the transport, a rate limit first (#240)', async () => {
  const harvest = (label) => label.startsWith('reviews:harvest#')
  for (const [name, opts, detail, reached] of [
    ['killed before its line', { killedAfter: harvest }, 'the script wrote no line (exit 137)'],
    ['a dead relay', { garble: (label, line) => harvest(label) ? null : line }, /^harvest\.py brought back no usable line/],
    ['a line off its seal', { garble: (label, line) => harvest(label) ? { ...line, seal: 'deadbeef' } : line }, /^harvest\.py brought back no usable line/],
    ['a line with no carry records', { garble: (label, line) => harvest(label) ? (({ carry, seal, ...rest }) => sealLine(rest))(line) : line }, /^harvest\.py brought back no usable line/,
      "reviews:harvest#1: the script's line is off its schema — line has no carry"],
  ]) {
    const { result, labels, logs } = await run({ ...opts, args: { maxCycles: 4 } })
    assert.equal(result.reason, 'harvest-failed', name)
    if (reached) assert.ok(logs.includes(reached), `${name}: ${logs.join('\n')}`)
    if (typeof detail === 'string') assert.equal(result.detail, detail, name)
    else assert.match(result.detail, detail, name)
    assert.deepEqual(labels.filter(l => l.startsWith('reviews')), ['reviews:harvest#1', 'reviews:harvest#1.retry'], `${name}: stopped, no cycle spent re-reading it`)
  }
  // The first attempt's error stands when its retry brought nothing back.
  const first = await run({ reviews: { harvestError: 'gh: not logged in', findings: [], replies: [] },
    garble: (label, line) => label === 'reviews:harvest#1.retry' ? null : line, args: { maxCycles: 4 } })
  assert.deepEqual([first.result.reason, first.result.detail], ['harvest-failed', 'gh: not logged in'])
  // A traceback, then a rate-limited retry: the limit decides.
  const limited = await run({ reviews: LIMITED_REVIEWS, garble: (label, line) => label === 'reviews:harvest#1' ? null : line, args: { maxCycles: 4 } })
  assert.deepEqual([limited.result.reason, limited.result.rateLimit], ['github-rate-limited', LIMITED_REVIEWS.rateLimit])
  assert.equal(limited.labels.includes('reviews#1'), false)
  // One that recovers on the retry is validated as any other.
  const recovered = await run({ reviews: oneValid, garble: (label, line) => label === 'reviews:harvest#1' ? null : line, args: { maxCycles: 1 } })
  assert.ok(recovered.labels.includes('reviews#1') && recovered.labels.includes('fix:src/a.c'), recovered.labels.join(' '))
  assert.ok(recovered.logs.includes('reviews:harvest#1: relay recovered on the retry'), recovered.logs.join('\n'))
})

test('a dead review validator still settles the CI lane', async () => {
  const { result, logs, labels } = await run({ reviews: new Error('validator exploded') })
  assert.equal(result.reason, 'review-validator-died')
  assert.equal(result.history[0].error, 'pr-review-validator died')
  assert.deepEqual(labels.slice(0, 5).sort(), ['ci:collect#1.1', 'humans#1', 'preflight', 'reviews#1', 'reviews:harvest#1'], 'the CI lane was launched beside it')
  assert.equal(result.history[0].ci.status, 'green', 'and awaited, so no agent outlives the workflow')
  assert.equal(summaries(logs).length, 1)
})

test('a CI lane that reads the merge after the review validator died stops pr-merged', async () => {
  const { result, logs } = await run({ reviews: new Error('validator exploded'), ci: { ...GREEN, status: 'merged', mergeable: 'UNKNOWN' },
    inventoryWait: afterReviewLane('reviews#') })
  assert.ok(logs.indexOf('cycle 1: PR #3888 is merged — ending both lanes') > logs.findIndex(l => l.startsWith('cycle 1: review validator')), logs.join('\n'))
  assert.equal(result.reason, 'pr-merged', logs.join('\n'))
  assert.equal(result.history[0].error, 'pr-review-validator died', 'the validator death stays on record')
})

test('a failed push stops the loop after a summary', async () => {
  const { result, logs } = await run({ reviews: oneValid, push: null })
  assert.equal(result.reason, 'push-failed')
  assert.equal(summaries(logs).length, 1)
  const row = rowsOf(summaries(logs)[0])[0]
  assert.match(row[3], /fixed \+ committed a1b2c3d, NOT PUSHED: push rejected/,
    'the fix is committed locally — the row must say so, and say the push failed')
  assert.equal(row[4], '-', 'a failed push carries no commit SHA')
  assert.equal(result.history[0].reviewPushFailed.detail, 'push rejected')
  const dry = await run({ reviews: oneValid, args: { autoPush: false } })
  assert.notEqual(row[3], rowsOf(summaries(dry.logs)[0])[0][3], 'and reads differently from a dry run')
})

test('a partial publication answers no comment and claims no push', async () => {
  // The commit exists but nothing is on the remote, so a fix note pointing at it
  // would send the reviewer to a commit they cannot see.
  const { result, labels } = await run({ reviews: oneValid, push: null })
  const entry = result.history[0]
  assert.equal(result.reason, 'push-failed')
  assert.deepEqual(entry.reviewPushFailed,
    { pass: false, committed: true, detail: 'push rejected', sha: shaFor(1) },
    'the commit exists, so its SHA is what the human recovers from')
  assert.equal(entry.reviewPush, undefined, 'a partial publication is not a push')
  assert.equal(labels.some(l => l.startsWith('resolve#')), false, 'no fix note may go out')
  assert.equal(entry.fixNotePosts, undefined)
})

test('a commit that never landed is not reported as committed', async () => {
  const { result, logs, labels } = await run({
    reviews: oneValid,
    commit: { committed: false, detail: 'pre-commit hook rejected' },
  })
  assert.equal(result.reason, 'push-failed')
  assert.equal(labels.includes('push#1-review'), false, 'there is nothing to push')
  const row = rowsOf(summaries(logs)[0])[0]
  assert.match(row[3], /fixed, COMMIT FAILED: pre-commit hook rejected/,
    'nothing landed in git — the row must not send the reader after a nonexistent commit')
  assert.doesNotMatch(row[3], /NOT PUSHED|\+ committed/, 'and must not claim a commit to recover')
  assert.equal(row[4], '-')
})

test('the publisher rechecks the checkout and refuses to publish onto a moved one', async () => {
  const url = 'git@github.com:hathach/tinyusb.git'
  for (const [recheck, detail] of [
    [{ branch: 'main' }, 'checkout moved: branch is main, not claude/foo'],
    // pushurl is what `git push <remote>` follows, so it is what the recheck watches.
    [{ pushUrls: ['git@github.com:fork/tinyusb.git'] },
      'checkout moved: origin now pushes to git@github.com:fork/tinyusb.git'],
    [{ pushUrls: [] }, 'checkout moved: origin now pushes to (nowhere)'],
    [{ head: FOREIGN }, 'checkout moved: HEAD is c0ffee1, not the 0f1e2d3 this run left'],
    [{ staged: ['src/other.c', 'src/more.c'] }, 'checkout moved: 2 path(s) already staged by somebody else'],
    [null, 'recheck agent died'],
    [{ error: 'git rev-parse HEAD: fatal: not a git repository' }, 'recheck could not read the checkout: git rev-parse HEAD: fatal: not a git repository'],
  ]) {
    const { result, logs, labels, calls } = await run({ reviews: oneValid, recheck })
    assert.equal(result.reason, 'push-failed', detail)
    assert.deepEqual(result.history[0].reviewPushFailed, { pass: false, committed: false, detail, sha: '' })
    assert.ok(labels.includes('recheck#1-review'))
    assert.equal(labels.includes('commit#1-review'), false, 'nothing may be staged on a moved checkout')
    assert.equal(labels.includes('push#1-review'), false, 'and nothing may be published from it')
    assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed, COMMIT FAILED/, detail)
    const re = calls.find(c => c.label === 'recheck#1-review')
    assert.match(re.prompt, /Editing and committing nothing/)
    assert.ok(re.prompt.includes('preflight.py --recheck`'), re.prompt)
  }
})

test('a replacement commit that keeps the count is still a moved checkout', async () => {
  // The false accept the SHA comparison replaced: cycle 1 pushes one commit, and
  // somebody amends it. One commit before, one after — a count sees nothing.
  let cycle = 0
  const { result, logs, labels } = await run({
    args: { autoPush: true, maxCycles: 2 },
    recheck: (label) => label === 'recheck#2-review' ? { head: FOREIGN } : undefined,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [finding({ commentId: cycle, line: cycle })], replies: [], bots: 'reviewed' }
    },
  })
  assert.equal(result.reason, 'push-failed')
  assert.equal(result.history[1].reviewPushFailed.detail,
    'checkout moved: HEAD is c0ffee1, not the a1b2c3d this run left')
  assert.ok(labels.includes('commit#1-review'), 'cycle 1 published normally')
  assert.equal(labels.includes('commit#2-review'), false, 'cycle 2 must not build on a commit it did not make')
  assert.ok(logs.some(l => /push#2-review: refusing to publish — HEAD is c0ffee1/.test(l)))
})

test('a HEAD reset behind the pinned head refuses', async () => {
  // Cycle 1's commit is gone: HEAD is back at the PR head this run started from.
  // A count would see FEWER commits than we made and never fire at all.
  let cycle = 0
  const { result, labels } = await run({
    args: { autoPush: true, maxCycles: 2 },
    recheck: (label) => label === 'recheck#2-review' ? { head: HEAD } : undefined,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [finding({ commentId: cycle, line: cycle })], replies: [], bots: 'reviewed' }
    },
  })
  assert.equal(result.reason, 'push-failed')
  assert.equal(result.history[1].reviewPushFailed.detail,
    'checkout moved: HEAD is 0f1e2d3, not the a1b2c3d this run left')
  assert.equal(labels.includes('commit#2-review'), false)
})

test('a path somebody else staged refuses before the commit agent runs', async () => {
  // `git add` would fold their staged change into our commit, and the audit that
  // follows reads the commit, not the index it came from.
  const { result, labels, logs } = await run({
    reviews: oneValid, recheck: { staged: ['src/theirs.c'] },
  })
  assert.equal(result.reason, 'push-failed')
  assert.equal(result.history[0].reviewPushFailed.detail,
    'checkout moved: 1 path(s) already staged by somebody else')
  assert.deepEqual(labels.filter(l => /^(recheck|commit|push)#/.test(l)), ['recheck#1-review'])
  assert.ok(logs.some(l => /refusing to publish — 1 path\(s\) already staged/.test(l)))
})

test('staged IDE metadata does not refuse the push; anything else staged beside it does', async () => {
  const ide = await run({ reviews: oneValid, recheck: { staged: ['.idea/cmake.xml'] } })
  assert.equal(ide.result.history[0].reviewPushFailed, undefined, ide.logs.join('\n'))
  assert.ok(ide.labels.includes('push#1-review'))
  const mixed = await run({ reviews: oneValid, recheck: { staged: ['.idea/cmake.xml', 'src/theirs.c'] } })
  assert.equal(mixed.result.history[0].reviewPushFailed.detail, 'checkout moved: 1 path(s) already staged by somebody else')
})

test('the commit is read back by an agent that did not write it', async () => {
  const { calls } = await run({ reviews: oneValid })
  const audit = calls.find(c => c.label === 'audit#1-review')
  // A committer reporting on its own commit is the one witness not to rely on.
  assert.match(audit.prompt, /Editing and committing nothing/)
  assert.ok(audit.prompt.includes(`commits.py head --parent ${HEAD} 'src/a.c'\``), audit.prompt)
  const commit = calls.find(c => c.label === 'commit#1-review')
  assert.ok(calls.indexOf(commit) < calls.indexOf(audit))
  const dead = await run({ reviews: oneValid, audit: null })
  assert.equal(dead.result.history[0].reviewPushFailed.committed, true)
  assert.match(dead.result.history[0].reviewPushFailed.detail, /audit agent died after the commit landed/)
  assert.equal(dead.labels.includes('push#1-review'), false, 'an unread commit must not leave the machine')
})

test('a commit the audit script refuses is committed but never pushed', async () => {
  const { result, logs, labels } = await run({ reviews: oneValid, audit: { refusal: 'commit sits on c0ffee1, not 0f1e2d3' } })
  assert.equal(result.reason, 'push-failed')
  assert.deepEqual(result.history[0].reviewPushFailed, {
    pass: false, committed: true, sha: shaFor(1),
    detail: 'commit failed audit: commit sits on c0ffee1, not 0f1e2d3',
  })
  assert.equal(labels.includes('push#1-review'), false, 'an unaudited commit must not leave the machine')
  assert.ok(logs.some(l => /committed but NOT pushed — commit sits on c0ffee1/.test(l)))
  assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed \+ committed [0-9a-f]{7}, NOT PUSHED: commit failed audit/)
})

test('an audit of another parent or scope is not this commit\'s audit', async () => {
  for (const audit of [{ parent: FOREIGN }, { scope: ['src/a.c', 'src/z.c'] }]) {
    const { result, labels } = await run({ reviews: oneValid, audit })
    assert.match(result.history[0].reviewPushFailed.detail, /^commit failed audit: the audit read .* not this commit$/, JSON.stringify(audit))
    assert.equal(labels.includes('push#1-review'), false)
  }
})

test('a reply poster that throws leaves the debt owed, not the cycle dead', async () => {
  // The comments it posts are public and it records what went out AFTER it
  // returns, so a rejection there must not take the cycle with it: the run has
  // to end saying the replies are still owed, not that something exploded.
  const { result, logs } = await run({ reviews: oneValid, throwOn: 'resolve#' })
  assert.equal(result.pass, false)
  assert.equal(result.reason, 'deferred-replies-unresolved', 'the debt is what is unresolved')
  assert.equal(result.history.length, 1, 'the verdict keeps the history it was built from')
  assert.deepEqual(result.history[0].fixNotePosts, { pass: false, detail: 'agent died', receipts: [], replied: [] },
    'the receipt exists even though the poster died')
  assert.ok(logs.some(l => /resolve#1 errored — resolve#1 exploded/.test(l)), logs.join('\n'))
  assert.equal(summaries(logs).length, 1, 'the scoreboard survives an agent-failure cycle')
  const row = rowsOf(summaries(logs)[0])[0]
  assert.match(row[3], /fixed \+ pushed/, 'the push did land before the throw — the row must say so')
  assert.equal(row[4], SHA.slice(0, 8))
})

test('a publisher agent that throws is a failed push, not a crash', async () => {
  // Each publisher turn is guarded, so a rejection there becomes a push verdict
  // the summary can report rather than an unexplained dead cycle.
  for (const [throwOn, detail, committed, row] of [
    ['recheck#', 'recheck agent died', false, /fixed, COMMIT FAILED/],
    ['commit#', 'commit agent died; HEAD is still 0f1e2d3, but the committer may not have finished', null, /fixed, COMMIT OUTCOME UNKNOWN: commit agent died/], // an unmoved HEAD proves nothing while git may still run
    // It may have pushed before it died: the outcome is unknown, not a failure.
    ['push#', 'push agent died after the commit landed', true, /fixed \+ committed [0-9a-f]{7}, PUBLICATION UNKNOWN/],
  ]) {
    const { result, logs } = await run({ reviews: oneValid, throwOn })
    assert.equal(result.reason, 'push-failed', throwOn)
    assert.equal(result.history[0].reviewPushFailed.detail, detail)
    assert.equal(result.history[0].reviewPushFailed.committed, committed)
    assert.match(rowsOf(summaries(logs)[0])[0][3], row, throwOn)
    assert.equal(result.rollup.rows[0].repair.outcome, { 'recheck#': 'commit failed', 'commit#': 'commit outcome unknown', 'push#': 'committed, publication unknown' }[throwOn], throwOn)
    if (throwOn === 'push#') assert.equal(result.state.pending.stage, 'publication-unknown')
  }
})

test('a publisher receipt whose line does not match its seal is no answer, never a definite outcome', async () => {
  // A push receipt with a cut head would otherwise read as "not pushed" when the push may have landed.
  const cutHead = (a) => ({ ...a, heads: a.heads.map(h => ({ ...h, head: h.head.slice(0, 35) })) })
  for (const [label, garble, detail, committed] of [
    ['hooks#', (a) => ({ ...a, passed: !a.passed }), 'hook agent died', false],
    ['push#', cutHead, 'push agent died after the commit landed', true],
  ]) {
    const { result, logs } = await run({ reviews: oneValid, garble: (l, a) => l.startsWith(label) ? garble(a) : a })
    assert.equal(result.history[0].reviewPushFailed.detail, detail, label)
    assert.equal(result.history[0].reviewPushFailed.committed, committed, label)
    assert.ok(logs.some(l => l.startsWith(`${label}1-review: the line does not match its seal: {`)), label)
    if (label === 'push#') assert.equal(result.state.pending.stage, 'publication-unknown')
  }
  // A push relay gets one fresh attempt: push.py reads back a push that landed.
  const pushed = await run({ reviews: oneValid, garble: (l, a) => l === 'push#1-review' ? cutHead(a) : a })
  assert.ok(pushed.labels.includes('push#1-review.retry'))
  assert.equal(pushed.result.history[0].reviewPushFailed, undefined)
  assert.ok(pushed.logs.includes('push#1-review: relay recovered on the retry'), pushed.logs.join('\n'))
  // A retry that finds the branch elsewhere cannot prove the lost first attempt missed.
  const rejected = ({ seal, ...a }) => sealLine({ ...a, pushed: false, detail: ' ! [rejected] non-fast-forward', heads: a.heads.map(h => ({ ...h, head: FOREIGN })) })
  const moved = await run({ reviews: oneValid, garble: (l, a) => l === 'push#1-review' ? null : l === 'push#1-review.retry' ? rejected(a) : a })
  assert.equal(moved.result.state.pending.stage, 'publication-unknown')
  assert.match(moved.result.history[0].reviewPushFailed.detail, /non-fast-forward, after an earlier attempt lost its receipt$/)
  // A commit receipt is settled by the read-back instead: the commit that landed is audited and pushed.
  const commit = await run({ reviews: oneValid, garble: (l, a) => l.startsWith('commit#') ? { ...a, detail: `${a.detail}.` } : a })
  assert.ok(commit.logs.some(l => l.startsWith('commit#1-review: the line does not match its seal: {')))
  assert.ok(commit.labels.some(l => l.startsWith('push#')), 'the push went ahead')
  assert.equal(commit.result.history[0].reviewPushFailed, undefined)
})

test('a push killed before its line is retried, and a retry that finds the branch elsewhere stays unknown', async () => {
  const killed = await run({ reviews: oneValid, killedAfter: (l) => l === 'push#1-review' })
  assert.ok(killed.labels.includes('push#1-review.retry'), killed.labels.join(', '))
  assert.equal(killed.result.history[0].reviewPushFailed, undefined)
  assert.ok(killed.logs.includes('push#1-review: relay recovered on the retry'), killed.logs.join('\n'))
  const rejected = ({ seal, ...a }) => sealLine({ ...a, pushed: false, detail: ' ! [rejected] non-fast-forward', heads: a.heads.map(h => ({ ...h, head: FOREIGN })) })
  const moved = await run({ reviews: oneValid, killedAfter: (l) => l === 'push#1-review', garble: (l, a) => l === 'push#1-review.retry' ? rejected(a) : a })
  assert.equal(moved.result.state.pending.stage, 'publication-unknown')
  assert.match(moved.result.history[0].reviewPushFailed.detail, /non-fast-forward, after an earlier attempt lost its receipt$/)
})

test("a commit line that fails its seal, or none, is recovered from the script's receipt, never by a second commit (#266)", async () => {
  const garbled = (l, a) => l === 'commit#1-review' ? { ...a, detail: `${a.detail}.` } : a
  const { result, labels, logs } = await run({ reviews: oneValid, garble: garbled })
  assert.equal(labels.filter(l => l.startsWith('commit#')).length, 1, 'the committing script runs once')
  assert.ok(labels.includes('receipt:commit#1-review'))
  assert.ok(logs.some(l => l.startsWith('commit#1-review: the line does not match its seal: {') && l.includes('"detail":"committed."')), logs.join('\n'))
  assert.ok(logs.includes(`commit#1-review: recovered from the commit script's receipt: committed ${shaFor(1).slice(0, 7)} — committed`), logs.join('\n'))
  assert.equal(logs.some(l => l.includes('commit agent died')), false)
  assert.ok(labels.some(l => l.startsWith('push#')), 'the recovered commit is audited and pushed')
  assert.equal(result.history[0].reviewPushFailed, undefined)

  const long = await run({ reviews: oneValid, garble: (l, a) => l === 'commit#1-review' ? { ...a, detail: 'x'.repeat(5000) } : a })
  const rejected = long.logs.find(l => l.startsWith('commit#1-review: the line does not match its seal: '))
  assert.ok(rejected.length < 800 && /… \(\d+ characters\)$/.test(rejected), rejected.slice(-80))

  const refused = await run({ reviews: oneValid, commit: { committed: false, detail: 'trailing-whitespace....Failed' }, garble: garbled })
  assert.deepEqual([refused.result.history[0].reviewPushFailed.committed, refused.result.history[0].reviewPushFailed.detail], [false, 'trailing-whitespace....Failed'])
  assert.equal(refused.labels.some(l => l.startsWith('audit#')), false, 'no commit to audit')

  // A relay that died leaving no line: the receipt the script saved still settles it.
  const lostLine = await run({ reviews: oneValid, commit: { committed: false, detail: 'hook failed' },
    garble: (l, a) => l === 'commit#1-review' ? null : a })
  assert.ok(lostLine.labels.includes('receipt:commit#1-review'))
  assert.ok(lostLine.logs.includes("commit#1-review: recovered from the commit script's receipt: no commit — hook failed"), lostLine.logs.join('\n'))
  assert.deepEqual([lostLine.result.history[0].reviewPushFailed.committed, lostLine.result.history[0].reviewPushFailed.detail], [false, 'hook failed'])

  // A receipt the script did not save, or one for another commit, is no receipt: the HEAD read-back settles it as before.
  for (const commitReceipt of [{ error: 'no receipt at /tmp/x: the commit script saved none' }, { parent: FOREIGN }, { scope: ['src/z.c'] }]) {
    const fallback = await run({ reviews: oneValid, commitReceipt, garble: garbled })
    assert.ok(fallback.logs.some(l => l.startsWith('commit#1-review: no commit receipt read back: ')), JSON.stringify(commitReceipt))
    assert.ok(fallback.logs.some(l => /commit#1-review.*HEAD moved to|HEAD moved to .*auditing it/.test(l)), JSON.stringify(commitReceipt))
    assert.ok(fallback.labels.some(l => l.startsWith('push#')), JSON.stringify(commitReceipt))
  }
  // A receipt naming another commit than HEAD is never published.
  const other = await run({ reviews: oneValid, commitReceipt: { sha: FOREIGN }, garble: garbled })
  assert.match(other.result.history[0].reviewPushFailed.detail, /receipt names c0ffee1/)
  assert.equal(other.labels.some(l => l.startsWith('push#')), false)
})

test('the pending-bot backoff is taken after the cycle summary', async () => {
  const { result, logs, napPoints } = await run({
    args: { maxCycles: 2 },
    reviews: { findings: [], replies: [], bots: 'pending' },
  })
  assert.equal(result.reason, 'reviews-pending')
  assert.equal(summaries(logs).length, 2, 'every cycle reports')
  assert.equal(napPoints.length, 1, 'no backoff after the last cycle')
  const firstSummaryAt = logs.findIndex(l => l.startsWith('cycle 1 summary'))
  assert.ok(napPoints[0] > firstSummaryAt, 'cycle 1 reported before the wait, not after it')
})

test('the backoff grows a minute per cycle and stops growing at ten, a resumed launch included', async () => {
  const pending = { findings: [], replies: [], bots: 'pending' }
  assert.deepEqual((await run({ args: { maxCycles: 3 }, reviews: pending })).napMs, [60000, 120000])
  const state = adoptionState({ cyclesUsed: 11, maxCycles: 13 })
  const { result, napMs } = await run({ args: adoptionArgs(state, { adoptHead: undefined, yieldAfterCycle: undefined }), reviews: pending })
  assert.equal(result.reason, 'reviews-pending')
  assert.deepEqual(napMs, [600000], 'cycle 12 naps ten minutes, not twelve')
})

test('reviews go to the validator role directly, and no lane leaves the roles', async () => {
  // The `workflow` binding loads only a data module, so a run that reaches its
  // verdict is itself the proof that nothing nested a workflow; these are the
  // only roles it may dispatch to (the script relays go to the Bash-only relay type).
  const ROLES = ['pr-ci-watcher', 'pr-review-validator', 'finding-verifier', 'code-writer', 'relay']
  const wide = await run({
    reviews: {
      findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })],
      replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed',
    },
  })
  const scoped = await run({
    ci: {
      status: 'red', infraRerun: [],
      realFailures: [{ check: 'build / arm', firstError: 'no files in the log', files: [], verdict: 'real' }],
    },
    scope: ['src/a.c'],
  })
  const calls = [...wide.calls, ...scoped.calls]
  assert.equal(calls.find(c => c.label.startsWith('reviews#')).agentType, 'pr-review-validator')
  assert.equal(calls.find(c => c.label.startsWith('ci:judge#')).agentType, 'pr-ci-watcher')
  for (const c of calls) {
    if (c.agentType !== undefined) assert.ok(ROLES.includes(c.agentType), `${c.label} dispatched to ${c.agentType}`)
  }
  assert.ok(calls.some(c => c.label.startsWith('fix:')) && calls.some(c => c.label.startsWith('scope:')))
  // A script relay needs only Bash, so it carries no skill index; commit# writes its message with a file tool.
  const RELAYS = /^(preflight|ci:collect#|replies#|resolve#|build#|recheck#|hooks#|audit#|push#)/
  for (const c of calls.filter(c => RELAYS.test(c.label))) assert.equal(c.agentType, 'relay', c.label)
  assert.ok(calls.some(c => c.label.startsWith('build#')) && calls.some(c => c.label.startsWith('push#')))
  for (const c of calls.filter(c => c.label.startsWith('commit#'))) assert.equal(c.agentType, undefined, c.label)
  // Dispatch only proves what the exercised branches did: a dormant workflow()
  // call would never be reached here, and runCycle would absorb the stub's throw
  // as 'cycle-threw' if it were. So refuse the spelling too, over the whole source:
  // the one call is the emitted line's load.
  assert.deepEqual([...body.matchAll(/\bworkflow\s*\([^)]+\)/g)].map(m => m[0]), ['workflow({ scriptPath: path })'], 'this workflow must never nest another workflow')
  assert.doesNotMatch(body, /codex-agent/, 'the review lane is a Claude role, not a codex agent')
})

test('the harvest contract requires a findingId on every finding', async () => {
  const { calls } = await run()
  const items = calls.find(c => c.label.startsWith('reviews#')).schema.properties.findings.items
  assert.ok(items.required.includes('findingId'), 'REVIEWS no longer requires findingId')
  assert.equal(['source', 'commentDigest', 'commentAliases'].some(k => k in items.properties), false, 'a comment\'s source and digests are the harvest\'s (#582)')
  assert.equal(items.additionalProperties, false)
})

test('the cycle records what each posting lane reported', async () => {
  const { result, calls } = await run({
    reviews: {
      findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })],
      replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed',
    },
  })
  const entry = result.history[0]
  assert.deepEqual(entry.refutedPosts, { pass: true, detail: 'posted and read back', receipts: [receiptFor(2, 'no')], replied: [2] })
  assert.equal(entry.fixNotePosts.pass, true)
  assert.equal(entry.fixNotePosts.receipts[0].digest, fnv1a(manifestOf(calls, 'resolve#1')[0].body))
  const dead = await run({ reviews: oneValid, posting: null })
  assert.deepEqual(dead.result.history[0].fixNotePosts, { pass: false, detail: 'agent died', receipts: [], replied: [] })
})

test('a relay a resume meets again never runs its command twice: its line is reloaded, or its outcome is unknown', async () => {
  // The launch dies in a relay before the runtime journaled its answer: before the script wrote its line (garble), or
  // after (lostAnswer). The resume asks that relay again with the same command; the script meets its claimed file.
  for (const [how, cut] of [['before its line', { garble: (l, a) => l === 'build#1-review' ? null : a }], ['after its line', { lostAnswer: (l) => l === 'build#1-review' }]]) {
    const first = await run({ reviews: oneValid, ...cut, keepEmit: true })
    try {
      const prefix = first.journal.slice(0, first.journal.findIndex(j => j.label === 'build#1-review'))
      const resumed = await run({ reviews: oneValid, resume: prefix })
      // The stub is the command: it ran once in all, in the first launch; a build's retry attaches to its job (#375).
      assert.deepEqual([first.labels, resumed.labels].map(ls => ls.filter(l => l === 'build#1-review').length), [1, 0], how)
      const reloaded = resumed.logs.includes('build#1-review: the line an earlier attempt of this call wrote, reloaded')
      const unknown = resumed.logs.some(l => l.startsWith('build#1-review: an earlier attempt of this call claimed ') && l.endsWith('its outcome is unknown'))
      assert.deepEqual([reloaded, unknown], how === 'after its line' ? [true, false] : [false, true], how)
      assert.deepEqual(resumed.labels.filter(l => l.startsWith('build#')), [], how)
      assert.equal(!!resumed.result.history[0].reviewPush?.pass, true, `${how}: an unknown attempt's build is waited on again`)
    } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
  }
})

test("a reply relay a resume meets again posts nothing: its line, or the receipt reply.py saved, settles it (#53)", async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed' }
  // The receipt store and GitHub outlive the launch. reply.py posted and saved its receipt, then died before its line
  // (garble) or after it (lostAnswer); or died before posting anything (posting).
  for (const [how, cut] of [['saved, then died', { garble: (l, a) => l === 'replies#1' ? null : a }], ['after its line', { lostAnswer: (l) => l === 'replies#1' }],
    ['before posting', { posting: (l) => l === 'replies#1' ? null : true }], ['saved, then killed', { killedAfter: (l) => l === 'replies#1' }]]) {
    const world = { reviews, receiptFiles: new Map(), replied: new Set(), rerunReuses: true }
    const first = await run({ ...world, ...cut, keepEmit: true })
    try {
      const prefix = first.journal.slice(0, first.journal.findIndex(j => j.label === 'replies#1'))
      const resumed = await run({ ...world, resume: prefix })
      assert.deepEqual(resumed.labels.filter(l => l === 'replies#1'), [], `${how}: the resumed relay ran nothing`)
      const posts = resumed.result.history[0].refutedPosts
      const answered = resumed.result.state.answeredWith.some(([id, a]) => id === 2 && a.how === 'refutation')
      if (how === 'before posting') {
        assert.deepEqual([posts.pass, answered], [false, false], `${how}: no receipt, the outcome unknown, nothing posted`)
        assert.ok(resumed.logs.some(l => l.endsWith('its outcome is unknown')), resumed.logs.join('\n'))
      } else {
        assert.equal(posts.pass, true, how)
        assert.deepEqual(posts.receipts.map(r => [r.sent, r.posted, r.verified, r.resolved]), [[true, true, true, true]], `${how}: what the first run did`)
        assert.ok(answered, how)
        assert.equal(resumed.logs.includes("replies#1: recovered from reply.py's saved receipt"), how !== 'after its line', resumed.logs.join('\n'))
      }
    } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
  }
})

test("a reply.py killed after posting, its relay surviving, is settled by its saved receipt; a line reply.py printed is its own (#53)", async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed' }
  // The relay answers exit 137 and no line: a transport failure, not reply.py's error.
  const killed = await run({ reviews, killedAfter: (l) => l === 'replies#1' })
  assert.deepEqual(killed.labels.filter(l => l.startsWith('replies#')), ['replies#1', 'replies#1.replay'])
  assert.ok(killed.logs.includes("replies#1: recovered from reply.py's saved receipt"), killed.logs.join('\n'))
  assert.equal(killed.result.history[0].refutedPosts.pass, true)
  assert.deepEqual(killed.result.history[0].refutedPosts.receipts.map(r => [r.sent, r.posted]), [[true, true]])
  // reply.py's own error line is its answer: no replay.
  const own = await run({ reviews, replyError: (l) => l === 'replies#1' && 'gh: HTTP 502' })
  assert.deepEqual(own.labels.filter(l => l.startsWith('replies#')), ['replies#1'])
})

test('a payload facts.py stage refused publishes nothing, is named as the stage, and is no unknown outcome to replay (#540)', async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed' }
  const why = 'facts.py stage: the payload for /x/replies_1.1.0a1b2c3d.in is not the JSON sent'
  const { result, logs, labels } = await run({ reviews, stageError: (l) => l === 'replies#1' && why })
  assert.deepEqual(labels.filter(l => l.startsWith('replies#')), ['replies#1'], 'no replay: reply.py never ran')
  const posts = result.history[0].refutedPosts
  assert.deepEqual([posts.pass, posts.detail, posts.receipts], [false, why, []])
  assert.ok(logs.includes(`cycle 1: replies#1 incomplete — ${why}`), logs.join('\n'))
  assert.equal(logs.some(l => l.includes('reply.py: facts.py stage')), false, 'never read as reply.py\'s')
  assert.equal(result.state.answeredWith.some(([id]) => id === 2), false, 'nothing answered')
  // The receipt is the request's, named by its label: a payload staged afresh by a .replay or .retry relay keeps it.
  const killed = await run({ reviews, killedAfter: (l) => l === 'replies#1' })
  const receiptOf = (label) => killed.calls.find(c => c.label === label).prompt.match(/--receipt '([^']+)'/)[1]
  const inputOf = (label) => killed.calls.find(c => c.label === label).prompt.match(PAYLOAD_LINE)[1]
  assert.equal(receiptOf('replies#1'), receiptOf('replies#1.replay'))
  assert.notEqual(inputOf('replies#1'), inputOf('replies#1.replay'), 'each relay names its own input and payload line')
  assert.equal(stagedText(killed.calls.find(c => c.label === 'replies#1.replay').prompt), stagedText(killed.calls.find(c => c.label === 'replies#1').prompt))
  // Every staged() caller: a refusing stage is its definite failure, named as the stage's.
  const scan = { findings: [invalidFinding({ source: 'code-scanning', commentId: 3 })], replies: [{ commentId: 3, body: 'Not injectable.' }], bots: 'reviewed' }
  const sonar = await run({ reviews: scan, args: { autoPush: true, markSonar: true, maxCycles: 1 },
    stageError: (l) => l === 'sonar#1' && 'facts.py stage: no AGENTRC-PAYLOAD line for /x.in 0a1b2c3d' })
  assert.ok(sonar.logs.includes('sonar#1: facts.py stage: no AGENTRC-PAYLOAD line for /x.in 0a1b2c3d — the issues stay owed, nothing more is asked this launch'),
    sonar.logs.join('\n'))
})

test("a stage refusing on a resume is definite only where its line says no earlier attempt claimed the script's file (#540)", async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed' }
  const why = 'facts.py stage: no AGENTRC-PAYLOAD line for /x.in 0a1b2c3d'
  // reply.py posted and saved its receipt, then died before its line: its claim stays, empty, and the receipt is replayed.
  // Cut short after its stage, before reply.py claimed its file: nothing ran, so the refusal is the outcome.
  for (const [how, cut, claimed] of [['reply.py claimed, died', { garble: (l, a) => l === 'replies#1' ? null : a }, true],
    ['cut before the claim', { cutAfterStage: (l) => l === 'replies#1' }, false]]) {
    const world = { reviews, receiptFiles: new Map(), replied: new Set(), rerunReuses: true }
    const first = await run({ ...world, ...cut, keepEmit: true })
    try {
      const prefix = first.journal.slice(0, first.journal.findIndex(j => j.label === 'replies#1'))
      const resumed = await run({ ...world, resume: prefix, stageError: (l) => l === 'replies#1' && why })
      const ran = resumed.journal.map(j => j.label).filter(l => l.startsWith('replies#'))
      const posts = resumed.result.history[0].refutedPosts
      if (claimed) {
        assert.deepEqual(ran, ['replies#1', 'replies#1.replay'], `${how}: ${resumed.logs.join('\n')}`)
        assert.ok(resumed.logs.some(l => l.startsWith(`replies#1: its stage refused its input (${why}), and an earlier attempt of this call claimed `) &&
          l.endsWith('its outcome is unknown')), resumed.logs.join('\n'))
        assert.ok(resumed.logs.includes("replies#1: recovered from reply.py's saved receipt"), resumed.logs.join('\n'))
        assert.equal(posts.pass, true, how)
        assert.deepEqual(posts.receipts.map(r => [r.sent, r.posted, r.verified, r.resolved]), [[true, true, true, true]], 'what the first run did')
      } else {
        assert.deepEqual(ran, ['replies#1'], `${how}: no replay, reply.py never ran`)
        assert.deepEqual([posts.pass, posts.detail, posts.receipts], [false, why, []], how)
        assert.equal(resumed.logs.some(l => l.includes('its outcome is unknown')), false, resumed.logs.join('\n'))
      }
    } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
  }
})

test('a command cut short after its stage ran stages again on a resume and runs its script (#540)', async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed' }
  const world = { reviews, receiptFiles: new Map(), replied: new Set(), rerunReuses: true }
  const first = await run({ ...world, cutAfterStage: (l) => l === 'replies#1', keepEmit: true })
  try {
    assert.equal(first.result.history[0].refutedPosts.pass, false, 'cut before reply.py ran: nothing posted')
    const prefix = first.journal.slice(0, first.journal.findIndex(j => j.label === 'replies#1'))
    const resumed = await run({ ...world, resume: prefix })
    const call = resumed.calls.find(c => c.label === 'replies#1')
    assert.ok(call, resumed.labels.join(', '))
    assert.equal(call.prompt, first.calls.find(c => c.label === 'replies#1').prompt, 'the same command, its stage line already there')
    assert.equal(resumed.result.history[0].refutedPosts.pass, true, 'its stage ran again and reply.py posted')
    assert.equal(resumed.logs.some(l => l.includes('its outcome is unknown')), false, resumed.logs.join('\n'))
  } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
})

test('every dismissal is challenged before it is posted', async () => {
  // The challenge protects the act of publicly refuting a reviewer. It is a
  // second Claude role; an independent model is the chief session's coworker lane.
  const { calls } = await run({
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
  })
  const ch = calls.find(c => c.label.startsWith('challenge#'))
  assert.ok(ch, 'a validated refutation must still be challenged')
  assert.equal(ch.agentType, 'finding-verifier')
})

test('an upheld refutation still replies and resolves', async () => {
  const { calls } = await run({
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    args: { autoPush: true },
  })
  const posted = calls.find(c => c.label.startsWith('replies#'))
  assert.ok(posted, 'expected the refutation to be posted')
  assert.match(stagedText(posted.prompt), /"commentId":1/)
})

test('sibling refutations on one comment are merged into its single reply', async () => {
  // Posting resolves the thread, so only one reply per comment goes out - but
  // that reply retires every dismissal on the comment, so dropping a sibling
  // draft would retire a refutation the reviewer never saw.
  const { calls, result } = await run({
    reviews: {
      findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })],
      replies: [{ commentId: 7, body: 'the first point misreads the guard' },
        { commentId: 7, body: 'the second point is about dead code' }],
      bots: 'reviewed',
    },
    args: { autoPush: true, maxCycles: 1 },
  })
  const posted = calls.filter(c => c.label.startsWith('replies#'))
  assert.equal(posted.length, 1, 'one posting agent, one reply per thread')
  assert.match(stagedText(posted[0].prompt), /the first point misreads the guard/)
  assert.match(stagedText(posted[0].prompt), /the second point is about dead code/)
  assert.equal(result.pass, true, `both dismissals must be settled (got ${result.reason})`)
})

test('an overturned finding is fixed, replied to, and carries the challenger reason', async () => {
  const { calls } = await run({
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: false, reason: 'the NAK path is real' }] },
    args: { autoPush: true },
  })
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'no refutation is posted')
  const fix = calls.find(c => c.label.startsWith('fix:'))
  assert.match(fix.prompt, /Challenger evidence: the NAK path is real\nOriginal fix hint \(advisory\): fix it/)
  // every finding on the comment was overturned, so the fix note is NOT withheld
  const resolve = calls.find(c => c.label.startsWith('resolve#'))
  assert.ok(resolve, 'expected the fix note to be posted')
  assert.match(stagedText(resolve.prompt), /"commentId":1/)
})

test('an overturned finding with no hint carries the evidence alone', async () => {
  const { calls } = await run({
    reviews: { findings: [invalidFinding({ fixHint: '' })], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
    args: { autoPush: true },
  })
  const fix = calls.find(c => c.label.startsWith('fix:'))
  assert.match(fix.prompt, /hint: Challenger evidence: real$/)
  assert.doesNotMatch(fix.prompt, /Original fix hint|undefined/)
})

test("a bot's fix prompt reaches the fixer as a hint and the verifier judges without it", async () => {
  const hint = 'In usbd.c around line 40, replace the early return\nwith a STALL of the endpoint.'
  const { calls } = await run({
    reviews: { findings: [finding({ source: 'coderabbit', fixHint: hint })], replies: [], bots: 'reviewed' },
    args: { autoPush: true },
  })
  const fix = calls.find(c => c.label.startsWith('fix:'))
  assert.ok(fix.prompt.includes(`[coderabbit] bad — hint: ${hint}`), 'the hint reaches the fixer verbatim')
  const check = calls.find(c => c.label.startsWith('check:'))
  assert.ok(check.prompt.includes(hint), 'the verifier sees the issue as the fixer did')
  assert.match(check.prompt, /independently of its hint/)
})

test('a mixed comment defers its reply and blocks the green exit', async () => {
  const { calls, result } = await run({
    reviews: {
      findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })],
      replies: [{ commentId: 7, body: 'both wrong' }],
      bots: 'reviewed',
    },
    challenge: { verdicts: [
      { id: 0, upheld: false, reason: 'real' },
      { id: 1, upheld: true, reason: 'stands' },
    ] },
    args: { autoPush: true, maxCycles: 1 },
  })
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false)
  const resolve = calls.find(c => c.label.startsWith('resolve#'))
  if (resolve) assert.doesNotMatch(resolve.prompt, /"commentId":7/)
  assert.equal(result.pass, false)
  assert.equal(result.reason, 'deferred-replies-unresolved')
  assert.deepEqual(result.outstanding, [7])
})

test('no fix note is dispatched when the push answers no comment', async () => {
  // The mixed comment defers its note, so there is nothing to post. Dispatching
  // anyway risks throwing after the fix is already pushed, which would report
  // the cycle as a crash instead of re-arming for the deferred reply.
  const { calls, result } = await run({
    reviews: {
      findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })],
      replies: [{ commentId: 7, body: 'both wrong' }],
      bots: 'reviewed',
    },
    challenge: { verdicts: [
      { id: 0, upheld: false, reason: 'real' },
      { id: 1, upheld: true, reason: 'stands' },
    ] },
    throwOn: 'resolve#',
    args: { autoPush: true, maxCycles: 1 },
  })
  assert.equal(calls.some(c => c.label.startsWith('resolve#')), false, 'nothing to answer, nothing to dispatch')
  assert.equal(result.reason, 'deferred-replies-unresolved', `the push must not read as a crash (got ${result.reason})`)
})

test('two valid findings on one comment share one fix note', async () => {
  // One note per thread, as postReplyRecipe posts it - and it has to name both
  // findings, because paying the comment settles both; by place, never quoting
  // the claim.
  let cycle = 0
  const { calls, result } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => {
      cycle++
      return cycle === 1
        ? { findings: [finding({ commentId: 1, claim: 'the first leak' }),
          finding({ commentId: 1, line: 9, claim: 'the second leak '.repeat(30) })], replies: [], bots: 'reviewed' }
        : { findings: [], replies: [], bots: 'reviewed' }
    },
  })
  const resolve = calls.filter(c => c.label.startsWith('resolve#'))
  assert.equal(resolve.length, 1)
  assert.equal([...stagedText(resolve[0].prompt).matchAll(/"commentId":1\b/g)].length, 1, 'one note for the thread')
  assert.match(stagedText(resolve[0].prompt), /Fixed in [0-9a-f]{40}\.\\n\\n- src\/a\.c:1\\n- src\/a\.c:9"/, 'both findings named in the one note')
  assert.doesNotMatch(resolve[0].prompt, /leak/)
  assert.equal(result.pass, true, `the comment must be settled (got ${result.reason})`)
})

test('a dry run that runs out of cycles still reads as a dry run', async () => {
  // Bots never settle, so the green exit that reports dryRun is never reached
  // and the loop expires with the debt it was never allowed to post.
  const { result } = await run({
    args: { autoPush: false, maxCycles: 2 },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'pending' },
  })
  assert.equal(result.reason, 'deferred-replies-unresolved')
  assert.deepEqual(result.outstanding, [1])
  assert.equal(result.dryRun, true, 'unposted-by-design debt must not read as a failed reply workflow')
})

test('a broken challenge response fails the cycle', async () => {
  for (const challenge of [
    null,
    { verdicts: [] },
    { verdicts: [{ id: 9, upheld: true, reason: 'x' }] },
    { verdicts: [{ id: 0, upheld: true, reason: 'x' }, { id: 0, upheld: false, reason: 'y' }] },
  ]) {
    const { result } = await run({
      reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
      challenge, args: { autoPush: true, maxCycles: 1 },
    })
    assert.equal(result.reason, 'review-challenger-died')
  }
})

test('ids a challenger left unjudged go to one fresh challenger, alone', async () => {
  const reviews = {
    findings: [invalidFinding(), invalidFinding({ commentId: 2 })],
    replies: [{ commentId: 1, body: 'no' }, { commentId: 2, body: 'no' }], bots: 'reviewed',
  }
  const answers = (...rounds) => { let n = 0; return () => { const ids = rounds[n++]; return ids && { verdicts: ids.map(id => ({ id, upheld: true, reason: 'stands' })) } } }
  const healed = await run({ reviews, challengePerCycle: answers([0], [1]), args: { autoPush: true, maxCycles: 1 } })
  assert.notEqual(healed.result.reason, 'review-challenger-died')
  assert.ok(healed.logs.includes('cycle 1: the challenger judged 1 of 2 findings — a fresh one takes the rest'), healed.logs.join('\n'))
  const retry = healed.calls.find(c => c.label === 'challenge#1.retry')
  assert.deepEqual(JSON.parse(retry.prompt.match(/Findings: (\[.*\])\.$/s)[1]).map(x => x.id), [1])
  assert.deepEqual(manifestOf(healed.calls, healed.labels.find(l => l.startsWith('replies#'))).map(r => r.commentId), [1, 2])

  const revived = await run({ reviews, challengePerCycle: answers(null, [0, 1]), args: { autoPush: true, maxCycles: 1 } })
  assert.notEqual(revived.result.reason, 'review-challenger-died', 'a dead challenger gets one fresh one for every id')
  assert.deepEqual(JSON.parse(revived.calls.find(c => c.label === 'challenge#1.retry').prompt.match(/Findings: (\[.*\])\.$/s)[1]).map(x => x.id), [0, 1])

  // Each schema names exactly the ids asked, so the runtime has that agent correct a short answer.
  const [firstAsk, retryAsk] = ['challenge#1', 'challenge#1.retry'].map(l => healed.calls.find(c => c.label === l).schema.properties.verdicts)
  assert.deepEqual([firstAsk.minItems, firstAsk.maxItems, firstAsk.items.properties.id.enum], [2, 2, [0, 1]])
  assert.deepEqual([retryAsk.minItems, retryAsk.maxItems, retryAsk.items.properties.id.enum], [1, 1, [1]])
  assert.throws(() => conforms(retryAsk, [{ id: 0, verdict: 'justified', reason: 'x' }], 'v'), /not in 1/)
  assert.throws(() => conforms(firstAsk, [{ id: 0, verdict: 'justified', reason: 'x' }], 'v'), /1 items/)

  const still = await run({ reviews, challengePerCycle: answers([0], [0]), args: { autoPush: true, maxCycles: 1 } })
  assert.equal(still.result.reason, 'review-challenger-died', 'the fresh one must judge exactly the ids left')
  assert.equal(still.labels.some(l => l.startsWith('replies#')), false)
})

test('the summary marks an overturned finding', async () => {
  const { logs } = await run({
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
    args: { autoPush: true, maxCycles: 1 },
  })
  // Named in the order the decision was made: the validator refutes, the
  // challenger overturns that dismissal.
  assert.ok(logs.some(l => l.includes('refuted, then overturned')),
    'cycle table must show the overturn in the order the roles acted')
})

// The reply-debt ledger, one test per row: [name, launch, outcome]. A launch gives each cycle's harvest and challenger
// verdicts (the last of each repeats; no verdicts is the default challenger), maxCycles and any other run options. The
// outcome fixes the result fields it names; posted counts how often the first reply manifest names a comment.
const UPHELD = { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] }
const BOTH_UPHELD = { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }] }
const FIRST_REAL = { verdicts: [{ id: 0, upheld: false, reason: 'real' }, { id: 1, upheld: true, reason: 'stands' }] }
const QUIET = { findings: [], replies: [], bots: 'reviewed' }
const twoRefuted = (replies) => ({ findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })], replies, bots: 'reviewed' })
const mixed = (commentId, replies = [{ commentId, body: 'the second is wrong' }]) =>
  ({ findings: [finding({ commentId, verdict: 'valid' }), invalidFinding({ commentId, line: 9 })], replies, bots: 'reviewed' })
for (const [name, { harvests, verdicts, maxCycles, ...over }, outcome] of [
  // Cycle 1 defers comment 7; only a later cycle's posted refutation clears it.
  ['a deferred obligation is cleared only by a posted reply', { maxCycles: 4, harvests: [twoRefuted([{ commentId: 7, body: 'both wrong' }]),
    { findings: [finding({ commentId: 7, verdict: 'stale' }), invalidFinding({ commentId: 7, line: 9 })], replies: [{ commentId: 7, body: 'still wrong' }], bots: 'reviewed' }],
  verdicts: [FIRST_REAL, BOTH_UPHELD] }, { pass: true }],
  // A validator can draft a reply for a comment with no non-valid finding; nothing challenges it, so it is never posted.
  ['an orphan reply is never posted unchallenged', { maxCycles: 1,
    harvests: [{ findings: [finding({ commentId: 1, verdict: 'valid' })], replies: [{ commentId: 99, body: 'you are wrong' }], bots: 'reviewed' }] }, { posted: { 99: 0 } }],
  // A receipt id that was never in the payload clears no obligation.
  ['a stray doneId cannot discharge an unrelated deferral', { maxCycles: 2, strayDoneIds: [7], harvests: [twoRefuted([{ commentId: 7, body: 'both wrong' }]), QUIET],
    verdicts: [FIRST_REAL] }, { reason: 'deferred-replies-unresolved' }],
  // A non-valid finding with no drafted reply leaves the reviewer's thread unanswered.
  ['a refutation with no drafted reply is not silently dropped', { maxCycles: 1, harvests: [{ findings: [invalidFinding({ commentId: 5 })], replies: [], bots: 'reviewed' }],
    verdicts: [UPHELD] }, { pass: false, outstanding: [5] }],
  // Posting the refutation resolves the whole thread, hiding the valid finding until its fix lands.
  ['a comment mixing valid and refuted findings is not resolved early', { maxCycles: 1, harvests: [mixed(3)], verdicts: [UPHELD] },
    { pass: false, outstanding: [3], posted: { 3: 0 } }],
  // A fix note is not the refutation owed: its receipt clears no deferral.
  ['a fix note does not discharge a deferred refutation', { maxCycles: 2, harvests: [mixed(4), { findings: [finding({ commentId: 4, verdict: 'valid' })], replies: [], bots: 'reviewed' }],
    verdicts: [UPHELD] }, { reason: 'deferred-replies-unresolved' }],
  ['a comment is never replied to twice in one cycle', { maxCycles: 1,
    harvests: [{ findings: [invalidFinding({ commentId: 8 })], replies: [{ commentId: 8, body: 'wrong' }, { commentId: 8, body: 'also wrong' }], bots: 'reviewed' }],
    verdicts: [UPHELD] }, { posted: { 8: 1 } }],
  // The fix note records the comment in answeredWith; the refutation its debt still owes must still go out.
  ['a deferred refutation can still be posted after a fix note', { maxCycles: 4, harvests: [mixed(4), { findings: [finding({ commentId: 4, verdict: 'valid' })], replies: [], bots: 'reviewed' },
    { findings: [invalidFinding({ commentId: 4, line: 9 })], replies: [{ commentId: 4, body: 'still wrong' }], bots: 'reviewed' }], verdicts: [UPHELD] }, { pass: true }],
  // An answered and resolved thread owes nothing for a later harvest that drafted no reply.
  ['an already-answered comment is not deferred for a missing draft', { maxCycles: 3, harvests: [{ findings: [invalidFinding({ commentId: 7 })], replies: [{ commentId: 7, body: 'wrong' }], bots: 'reviewed' },
    { findings: [invalidFinding({ commentId: 7 })], replies: [], bots: 'reviewed' }], verdicts: [UPHELD] }, { pass: true }],
  // Cycle 2 overturns the refuted half of cycle 1's mixed comment: only a fix note is owed.
  ['an obligation dies with the finding that created it', { maxCycles: 4, harvests: [mixed(6)],
    verdicts: [UPHELD, { verdicts: [{ id: 0, upheld: false, reason: 'actually real' }] }] }, { notReason: 'deferred-replies-unresolved', outstanding: undefined }],
  // Of comment 7's two refutations one is dropped and one overturned: the dropped one is still owed.
  ['overturning one refutation does not excuse a vanished sibling', { maxCycles: 4, harvests: [twoRefuted([]),
    { findings: [invalidFinding({ commentId: 7, line: 9 })], replies: [], bots: 'reviewed' }, QUIET],
  verdicts: [BOTH_UPHELD, { verdicts: [{ id: 0, upheld: false, reason: 'real' }] }] }, { reason: 'deferred-replies-unresolved', outstanding: [7] }],
  // Cycle 1's fix note posts nothing, so it is owed into the next cycle; only that same answer clears it.
  ['a retried fix note discharges its own carried obligation', { maxCycles: 4, dropDoneIds: (label) => /^resolve#1\b/.test(label), harvests: [oneValid, oneValid, QUIET] },
    { pass: true }],
  // A stale re-report after our fix note is a consequence of the fix, not a dismissal owed.
  ['a stale re-report of a fixed finding owes nothing', { maxCycles: 3, harvests: [oneValid, { findings: [finding({ verdict: 'stale' })], replies: [], bots: 'reviewed' }] }, { pass: true }],
  // An edit after our fix note makes a point we never answered: it owes a dismissal again.
  ['an edit to an answered comment owes an answer again', { maxCycles: 3, harvests: [oneValid, { findings: [invalidFinding({ commentDigest: 'edited' })], replies: [], bots: 'reviewed' }] },
    { pass: false, outstanding: [1], log: 'comment 1 was edited after we answered it' }],
]) {
  test(name, async () => {
    let cycle = 0
    const { result, logs, calls } = await run({
      args: { autoPush: true, maxCycles }, ...over,
      reviewsPerCycle: () => structuredClone(harvests[Math.min(++cycle, harvests.length) - 1]),
      ...verdicts && { challengePerCycle: () => structuredClone(verdicts[Math.min(cycle, verdicts.length) - 1]) },
    })
    if ('pass' in outcome) assert.equal(result.pass, outcome.pass, String(result.reason))
    if ('reason' in outcome) assert.equal(result.reason, outcome.reason)
    if ('notReason' in outcome) assert.notEqual(result.reason, outcome.notReason)
    if ('outstanding' in outcome) assert.deepEqual(result.outstanding, outcome.outstanding)
    if (outcome.log) assert.ok(logs.some(l => l.includes(outcome.log)), logs.join('\n'))
    const posted = stagedText(calls.find(c => c.label.startsWith('replies#'))?.prompt)
    for (const [id, n] of Object.entries(outcome.posted ?? {})) assert.equal(posted.split(`"commentId":${id}`).length - 1, n, `comment ${id} in ${posted}`)
  })
}

test('an answered comment edited since goes to the caller, never a second answer from the run (#31)', async () => {
  // tinyusb#4030: CodeRabbit withdrew its finding after our reply, then edited the body; the answer owed again is the caller's.
  const edited = { findings: [invalidFinding({ commentDigest: 'edited' })], replies: [{ commentId: 1, body: 'Not so: line 3.' }], bots: 'reviewed' }
  let cycle = 0
  const { result, calls, logs } = await run({ args: { autoPush: true, maxCycles: 3 }, reviewsPerCycle: () => ++cycle === 1 ? structuredClone(oneValid) : structuredClone(edited) })
  assert.equal(calls.some(c => /^replies#[23]$/.test(c.label)), false, 'the run never answers it again')
  assert.ok(logs.some(l => /withheld — handed to the caller: 1/.test(l)), logs.join('\n'))
  assert.equal(result.reason, 'deferred-replies-unresolved')
  assert.deepEqual(result.handoffs, [{ commentId: 1, commentDigest: 'edited', why: 'edited after we answered it' }])
  assert.deepEqual(result.state.reanswer, [1])
})

// A launch whose comment 1 was edited after our fix note answered it: handed to the caller at the returned head.
const reanswered = async () => {
  const edited = { findings: [invalidFinding({ commentDigest: 'edited' })], replies: [], bots: 'reviewed' }
  const first = await run({ reviews: oneValid, args: { ...YIELD } })
  const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
  const seen = await run({ reviews: edited, preflight: at, args: { ...YIELD, state: first.result.state } })
  assert.deepEqual(seen.result.handoffs.map(h => h.commentId), [1])
  assert.deepEqual(seen.result.rollup.rows.map(r => [r.commentDigest, r.reply && r.reply.how]), [['edited', 'handed to the caller']])
  return { edited, at, state: seen.result.state, settlement: { commentId: 1, commentDigest: 'edited', replyId: 777, bodyDigest: 'abcd1234', headSha: at.head } }
}

test('the caller\'s reply settles a handed-off comment once reply.py reads both back at the head it was judged on', async () => {
  const { edited, at, state, settlement } = await reanswered()
  const { result, calls, logs } = await run({ reviews: edited, preflight: at, args: { ...YIELD, state, replySettlements: [settlement] } })
  assert.deepEqual(stagedOf(calls.find(c => c.label === 'reuse#3').prompt).reuses,
    [{ commentId: 1, replyId: 777, bodyDigest: 'abcd1234', originalDigest: 'edited' }])
  assert.deepEqual(result.settlements, [{ commentId: 1, outcome: 'settled', replyId: 777 }])
  assert.deepEqual(result.rollup.rows.map(r => [r.commentDigest, r.reply]), [['edited', { how: 'caller', replyId: 777, settled: true }]],
    "the settled comment keeps its row, with the caller's reply")
  assert.ok(logs.includes("cycle 3: comment 1 settled on the caller's reply 777"), logs.join('\n'))
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'nothing is posted for it')
  assert.equal(result.handoffs, undefined)
  assert.equal(result.state.reanswer, undefined)
  assert.deepEqual(result.state.answeredWith.find(([id]) => id === 1), [1, { how: 'byHand', digest: 'edited' }])
  assert.equal(result.state.debt.some(([id]) => id === 1), false)
})

test('a settlement is refused at another head, on a held, changed or not handed-off comment, in a dry run, or without a settling receipt', async () => {
  const { edited, at, state, settlement } = await reanswered()
  const cases = [
    ['another head', { replySettlements: [{ ...settlement, headSha: SHA }] }, {}, /^its answer was judged at a1b2c3d, the PR head is /],
    ['changed comment', { replySettlements: [{ ...settlement, commentDigest: 'older' }] }, {}, /^the comment changed since its answer was judged$/],
    ['not handed off', { replySettlements: [{ ...settlement, commentId: 9 }] }, {}, /^the comment is not handed to the caller$/],
    ['dry run', { replySettlements: [settlement], autoPush: false }, {}, /^dry run$/],
    ['unresolved thread', { replySettlements: [settlement] }, { reuse: () => ({ resolved: false }) }, /^reuse not verified$/],
    ['body read back otherwise', { replySettlements: [settlement] }, { reuse: () => ({ verified: false, error: 'reply 777 body changed since the inspection' }) }, /^reply 777 body changed/],
    ['dead relay', { replySettlements: [settlement] }, { reuse: null }, /^no reuse receipt$/],
  ]
  for (const [name, args, opts, why] of cases) {
    const { result, calls } = await run({ reviews: edited, preflight: at, ...opts, args: { ...YIELD, state, ...args } })
    assert.equal(result.settlements.length, 1, name)
    assert.equal(result.settlements[0].outcome, 'refused', name)
    assert.match(result.settlements[0].why, why, name)
    assert.deepEqual(result.handoffs.map(h => h.commentId), [1], `${name}: still the caller's`)
    assert.equal(calls.some(c => c.label.startsWith('replies#')), false, name)
  }
  const held = await run({ reviews: edited, preflight: at, challenge: () => ({ verdict: 'unknown', reason: 'cannot tell' }), args: { ...YIELD, state, replySettlements: [settlement] } })
  assert.equal(held.calls.some(c => c.label.startsWith('reuse#')), false)
  assert.deepEqual(held.result.settlements, [{ commentId: 1, outcome: 'refused', why: 'a point of the comment is held' }])
  const unharvested = await run({ throwOn: (l) => l.startsWith('reviews#'), preflight: at, args: { ...YIELD, state, replySettlements: [settlement] } })
  assert.deepEqual(unharvested.result.settlements, [{ commentId: 1, outcome: 'not processed', why: 'no review harvest in this launch' }])
})

test('a fix note reads as deferred only while it still owes a dismissal', async () => {
  // Nothing is outstanding here: the fix note closed the thread, so calling it
  // deferred names a next cycle that has nothing to do.
  let cycle = 0
  const paid = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => {
      cycle++
      return cycle === 1
        ? structuredClone(oneValid)
        : { findings: [finding({ verdict: 'stale' })], replies: [], bots: 'reviewed' }
    },
  })
  assert.match(rowsOf(summaries(paid.logs)[1])[0][3], /already fixed, answered by fix note/)

  // Comment 4's refuted half is never replied to, so the fix note that answered
  // its valid half leaves that dismissal owed - and deferred is the right word.
  let mixed = 0
  const owing = await run({
    args: { autoPush: true, maxCycles: 3 },
    reviewsPerCycle: () => {
      mixed++
      if (mixed === 1) {
        return { findings: [finding({ commentId: 4, verdict: 'valid' }), invalidFinding({ commentId: 4, line: 9 })],
          replies: [], bots: 'reviewed' }
      }
      if (mixed === 2) return { findings: [finding({ commentId: 4, verdict: 'valid' })], replies: [], bots: 'reviewed' }
      return { findings: [invalidFinding({ commentId: 4, line: 9 })], replies: [], bots: 'reviewed' }
    },
  })
  assert.match(rowsOf(summaries(owing.logs)[2])[0][3], /refuted, deferred to next cycle/)
})

test('a dry run reports refutations it would post rather than deferring them', async () => {
  // Without autoPush nothing is posted, so an obligation would spin the loop to
  // exhaustion and call it unresolved. The review lane already says dryRun.
  const { calls, result } = await run({
    args: { autoPush: false, maxCycles: 3 },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
  })
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'a dry run must post nothing')
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
})

test('a dropped dismissal survives a later harvest that reports fewer', async () => {
  // Comment 7 owes two refutations; later harvests report one, then overturn and fix it.
  let cycle = 0
  const { result } = await run({
    args: { autoPush: true, maxCycles: 5 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) {
        return { findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })],
          replies: [], bots: 'reviewed' }
      }
      if (cycle <= 3) return { findings: [invalidFinding({ commentId: 7, line: 9 })], replies: [], bots: 'reviewed' }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
    challengePerCycle: () => cycle === 3
      ? { verdicts: [{ id: 0, upheld: false, reason: 'real' }] }
      : { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }]
        .slice(0, cycle === 1 ? 2 : 1) },
  })
  assert.equal(result.reason, 'deferred-replies-unresolved',
    'a shrinking harvest discharged a dismissal nobody answered')
  assert.deepEqual(result.outstanding, [7])
})

test('a stale reply after a failed fix note is a repair, not a second answer', async () => {
  // The fix note may be on the thread even though its receipt said otherwise;
  // the "already fixed" reply the stale re-report drafts would be a second
  // answer of another kind. The comment goes to the caller with both facts.
  let cycle = 0
  const { result, calls } = await run({
    args: { autoPush: true, maxCycles: 4 },
    dropDoneIds: (label) => cycle === 1 && label.startsWith('resolve#'),
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return structuredClone(oneValid)
      if (cycle === 2) return { findings: [finding({ verdict: 'stale' })], replies: [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
  })
  assert.equal(result.pass, false)
  assert.deepEqual(result.outstanding, [1])
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'the stale reply went out over a possible fix note')
  assert.deepEqual(debtOf(result, 1).repair, { replyId: null, error: 'no reply posted: offered fixNote is stale (now owes a refutation)' })
})

// The unposted fix notes a validator prompt names, null for none.
const notedOf = (prompt) => { const m = String(prompt).match(/not yet posted[^[]*(\[.*?\])/); return m && JSON.parse(m[1]) }
// The fix note of cycle 1 dies with its batch; from cycle 2 the validator judges each finding stale, fixedBy(sha) naming
// cycle 1's repair commit, and named holds what each later validator prompt offered it.
const renoteRun = (fixedBy, { first = structuredClone(oneValid), later = (f) => [f] } = {}) => {
  let cycle = 0
  return run({
    args: { autoPush: true, maxCycles: 4 },
    dropDoneIds: (label) => cycle === 1 && label.startsWith('resolve#'),
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return first
      const findings = first.findings.flatMap(f => later(finding({ ...f, verdict: 'stale', fixedBy: fixedBy(shaFor(1)) }), cycle))
      return { findings, replies: [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
    },
  }).then(out => ({ ...out, named: out.calls.filter(c => /^reviews#[2-9]$/.test(c.label)).map(c => notedOf(c.prompt)) }))
}

test('a fix note whose batch died is posted as offered once the validator names our repair as the fix (#115)', async () => {
  const { result, calls, named } = await renoteRun((sha) => sha)
  const [offered, again] = manifestOf(calls, 'resolve#1').concat(manifestOf(calls, 'resolve#2'))
  assert.deepEqual(named[0], [{ commentId: 1, sha: shaFor(1) }], 'the validator is told the repair the note names')
  assert.equal(again.body, offered.body, 'the offered body, byte for byte')
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'no "already fixed" reply')
  assert.equal(result.state.debt.some(([id]) => id === 1), false)
  assert.equal(result.handoffs, undefined)
})

test('a stale verdict naming another fix, or missing a finding the note covered, keeps the note handed off (#115)', async () => {
  const two = { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' }
  for (const [name, out] of [
    ['another commit', await renoteRun(() => 'f'.repeat(40))],
    ['no commit', await renoteRun(() => null)],
    ['a sibling judged otherwise', await renoteRun((sha) => sha, { first: two, later: (f) => [f.line === 2 ? { ...f, verdict: 'invalid', fixedBy: null } : f] })],
  ]) {
    assert.equal(out.calls.some(c => c.label === 'resolve#2'), false, name)
    assert.match(debtOf(out.result, 1).repair.error, /offered fixNote is stale/, name)
  }
  // A harvest missing a covered finding answers nothing on the comment yet.
  const partial = await renoteRun((sha) => sha, { first: two, later: (f) => f.line === 2 ? [] : [f] })
  assert.equal(partial.calls.some(c => /^(resolve|replies)#[234]$/.test(c.label)), false)
  assert.deepEqual(partial.result.outstanding, [1])
})

test('a partial harvest before the note qualifies leaves no dismissal behind once it does (#115)', async () => {
  const two = { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' }
  const { result, calls } = await renoteRun((sha) => sha, { first: two, later: (f, cycle) => cycle === 2 && f.line === 2 ? [] : [f] })
  assert.equal(manifestOf(calls, 'resolve#3')[0].body, manifestOf(calls, 'resolve#1')[0].body)
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'no second answer for a dismissal left behind')
  assert.equal(result.state.debt.some(([id]) => id === 1), false, 'the covered findings owe no dismissal')
  assert.equal(result.pass, true)
})

test('a deferred sibling the offered note states does not keep it from being posted (#115)', async () => {
  let cycle = 0
  const { result, calls } = await run({
    args: { autoPush: true, maxCycles: 4, deferrals: [deferral({ findingId: '1#2' })] },
    dropDoneIds: (label) => cycle === 1 && label.startsWith('resolve#'),
    reviewsPerCycle: () => {
      cycle++
      const fixed = cycle === 1 ? finding() : finding({ verdict: 'stale', fixedBy: shaFor(1) })
      return { findings: [fixed, finding({ line: 2 })], replies: cycle === 1 ? [] : [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
    },
  })
  assert.deepEqual(notedOf(calls.find(c => c.label === 'reviews#2').prompt), [{ commentId: 1, sha: shaFor(1) }])
  const [offered] = manifestOf(calls, 'resolve#1')
  assert.match(offered.body, new RegExp(`- src/a\\.c:2:\\n  .*${ISSUE}`))
  assert.equal(manifestOf(calls, 'resolve#2')[0].body, offered.body, 'the offered body, deferred point included')
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false)
  assert.equal(result.handoffs, undefined)
  assert.equal(result.pass, true)
})

test('a deferred sibling whose point the offered note does not state keeps it handed off (#115)', async () => {
  // The resumed launch defers the sibling with another reason, so its point is not the one the dead note carried.
  let cycle = 0
  const opts = (reason) => ({
    args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true, deferrals: [deferral({ findingId: '1#2', reason })] },
    dropDoneIds: (label) => cycle === 1 && label.startsWith('resolve#'),
    reviewsPerCycle: () => {
      cycle++
      const fixed = cycle === 1 ? finding() : finding({ verdict: 'stale', fixedBy: shaFor(1) })
      return { findings: [fixed, finding({ line: 2 })], replies: cycle === 1 ? [] : [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
    },
  })
  const first = await run(opts('broken on master too; own PR'))
  const { result, calls } = await resumeAt(first.result.state, opts('needs its own PR'))
  assert.equal(calls.some(c => c.label.startsWith('resolve#')), false, 'the offered note went out without the point now owed')
  assert.match(debtOf(result, 1).repair.error, /offered fixNote is stale/)
})

test('a rebase drops a pending fix note\'s repair: the rewritten commit cannot be named again (#115)', async () => {
  const attempt = { body: `Fixed in ${HEAD}.\n\n- src/a.c:1`, how: 'fixNote', digest: 'd1', repair: { sha: HEAD, findings: ['1#1'] } }
  const state = adoptionState({ debt: [[1, { dismissals: [], notes: ['1#1'], digest: 'd1', attempt }]] })
  const { result, calls } = await run({ args: rebaseArgs(state), preflight: { head: FOREIGN, prHead: FOREIGN },
    reviews: { findings: [finding({ verdict: 'stale', fixedBy: HEAD })], replies: [], bots: 'reviewed' } })
  assert.equal(calls.find(c => c.label.startsWith('reviews#')).prompt.includes('not yet posted'), false)
  assert.equal(calls.some(c => c.label.startsWith('resolve#')), false)
  assert.equal(debtOf(result, 1).attempt.repair, undefined)
  assert.equal(debtOf(result, 1).attempt.body, attempt.body, 'the offered body stays')
})

test('an answered comment is not replied to again for a stale re-report', async () => {
  // The fix note already resolved the thread. A drafted "already fixed" reply
  // for the same finding is a second answer to a closed thread.
  let cycle = 0
  const { calls, logs } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => {
      cycle++
      return cycle === 1
        ? structuredClone(oneValid)
        : { findings: [finding({ verdict: 'stale' })], replies: [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
    },
  })
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false,
    'a resolved thread was answered twice')
  assert.ok(logs.includes('cycle 2: drafted reply/replies withheld — already answered: 1'), 'the log says why')
})

test('a stale finding never answered gets the dismissal reply; a refuted one is not answered again', async () => {
  let cycle = 0
  const { calls, logs } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => {
      cycle++
      const findings = [invalidFinding({ commentId: 1 }), ...(cycle === 2 ? [finding({ commentId: 2, line: 2, verdict: 'stale' })] : [])]
      const replies = findings.map(f => ({ commentId: f.commentId, body: `about ${f.commentId}` }))
      return { findings, replies: cycle === 2 ? [...replies, { commentId: 99, body: 'about 99' }] : replies, bots: cycle === 1 ? 'pending' : 'reviewed' }
    },
  })
  assert.deepEqual(calls.filter(c => c.label.startsWith('replies#')).map(c => c.label), ['replies#1', 'replies#2'])
  assert.deepEqual(manifestOf(calls, 'replies#2'), [{ commentId: 2, body: 'about 2', digest: fnv1a('about 2') }])
  assert.ok(logs.includes('cycle 2: drafted reply/replies withheld — already answered: 1, no finding in this harvest: 1'))
})

const receiptFor = (commentId, body) =>
  ({ commentId, kind: 'review', replyId: 500 + commentId, digest: fnv1a(body), sent: true, posted: true, verified: true, resolved: true, error: null })

test('a reply is published by the script from a workflow-built manifest', async () => {
  // The poster gets a manifest and the script path; it composes no body and
  // runs no gh call of its own. The fix note's text is the workflow's.
  const { calls } = await run({
    reviews: {
      findings: [finding({ commentId: 1, file: 'src/a.c', line: 3, claim: 'off by one' }), invalidFinding({ commentId: 2, line: 4 })],
      replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed',
    },
  })
  for (const label of ['replies#1', 'resolve#1']) {
    const c = calls.find(x => x.label === label)
    assert.ok(c, `${label} ran`)
    assert.match(c.prompt, /skills\/pr-reply\/scripts\/reply\.py --pr 3888 --repo 'hathach\/tinyusb' --manifest/, `${label} runs the script`)
    assert.doesNotMatch(c.prompt, /gh api/, `${label} types no gh call`)
  }
  const notes = manifestOf(calls, 'resolve#1')
  assert.equal(notes.length, 1)
  assert.equal(notes[0].commentId, 1)
  assert.match(notes[0].body, /^Fixed in [0-9a-f]{40}\.\n\n- src\/a\.c:3$/, 'the note names the pushed SHA and the finding\'s place')
  assert.equal(notes[0].digest, fnv1a(notes[0].body))
  const replies = manifestOf(calls, 'replies#1')
  assert.deepEqual(replies, [{ commentId: 2, body: 'not so', digest: fnv1a('not so') }])
})

test('a manifest the relay writes carries no backslash-semicolon for the Bash tool to rewrite (#417)', async () => {
  const body = 'run `find . -exec rm {} \\;` and C:\\path'
  const { calls } = await run({ reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body }], bots: 'reviewed' } })
  const c = calls.find(x => x.label === 'replies#1')
  assert.doesNotMatch(c.prompt, /\\;/, 'no backslash-semicolon in the prompt')
  assert.deepEqual(manifestOf(calls, 'replies#1'), [{ commentId: 2, body, digest: fnv1a(body) }], 'the body arrives whole')
})

test('a reply that landed with the wrong body is a repair for the caller, never reposted, inspected or edited', async () => {
  const wrong = {
    args: { autoPush: true, maxCycles: 2 },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  }
  for (const [name, bad, error] of [['read-back', { wrongBody: (id) => id === 2 }, 'read-back mismatch on body'],
    ['other body', { receipts: (rs, l) => l === 'replies#1' ? rs.map(r => ({ ...r, digest: fnv1a('deliberately') })) : rs }, 'receipt for a different body']]) {
    const { result, logs, labels } = await run({ ...wrong, ...bad })
    assert.equal(result.history[0].refutedPosts.pass, false, name)
    assert.ok(logs.some(l => /reply 502 to comment 2 exists with the wrong content .* handed to the caller, not another reply/.test(l)), name)
    assert.deepEqual(labels.filter(l => /^(replies|inspect|reuse)#/.test(l)), ['replies#1'], name)
    assert.notEqual(result.pass, true, name)
    assert.deepEqual(result.handoffs, [{ commentId: 2, commentDigest: 'd2', why: `reply 502: ${error}`, attempt: { body: 'not so', how: 'refutation', digest: 'd2' }, replyId: 502 }], name)
  }
})

test('a reply that reads back as the offered body is the caller\'s to settle on, with no verdict and no edit', async () => {
  // #18: the reply to a follow-up went out word for word, and read-back failed only on its parent.
  const wrong = {
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  }
  const parent = (rs, l) => l === 'replies#1' ? rs.map(r => ({ ...r, verified: false, resolved: null, error: 'read-back mismatch on thread' })) : rs
  const first = await run({ ...wrong, args: { ...YIELD }, receipts: parent })
  assert.deepEqual(first.result.handoffs.map(h => [h.commentId, h.replyId, h.attempt.body]), [[2, 502, 'not so']])
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a('not so'), headSha: first.result.state.expectedHead }
  const { result, labels, calls } = await resumeAt(first.result.state, { ...wrong, args: { autoPush: true, maxCycles: 3, replySettlements: [settlement] } })
  assert.deepEqual(labels.filter(l => /^(replies|inspect|edit|reuse)#/.test(l)), ['reuse#2'])
  assert.deepEqual(stagedOf(calls.find(c => c.label === 'reuse#2').prompt).reuses,
    [{ commentId: 2, replyId: 502, bodyDigest: fnv1a('not so'), originalDigest: 'd2' }])
  assert.equal(result.pass, true, result.reason)
})

test('a repair obligation survives a restart and still blocks a repost', async () => {
  const first = await run({
    args: { autoPush: true, maxCycles: 2, yieldAfterCycle: true },
    wrongBody: (id) => id === 2,
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  const second = await run({
    args: { autoPush: true, maxCycles: 2, state: first.result.state },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(debtOf(first.result, 2).repair.replyId, 502)
  assert.match(debtOf(first.result, 2).repair.error, /^read-back mismatch on body/)
  assert.equal(second.calls.some(c => c.label.startsWith('replies#')), false, 'reposted over a reply that needs repair')
  assert.ok(second.result.handoffs.some(h => h.commentId === 2), 'the restored repair is still handed off')
})

const RATE = 'gh: API rate limit exceeded for user ID 249515 (HTTP 403)'

test('reply.py\'s error line fails the batch with that error, not a seal mismatch or a retry (#115)', async () => {
  const { result, labels, logs } = await run({ reviews: oneValid, replyError: (label) => label.startsWith('resolve#') && RATE, args: { autoPush: true, maxCycles: 1 } })
  assert.equal(labels.some(l => /^resolve#1\.retry/.test(l)), false, 'an error line is an answer: no retry')
  assert.equal(logs.some(l => /does not match its seal/.test(l)), false)
  assert.ok(logs.some(l => l.includes(`resolve#1 incomplete — reply.py: ${RATE}`)), logs.join('\n'))
  assert.equal(result.history[0].fixNotePosts.detail, `reply.py: ${RATE}`)
})

test('a pending review of the posting account stops the launch with a blocker naming it, never retried each cycle (#321)', async () => {
  const PENDING = 'pending review 5661141307 of hathach on PR #3888 blocks replies: GitHub refuses a review reply while its author holds a pending review; a human submits or deletes it'
  const line = { error: PENDING, pendingReview: { id: 5661141307, login: 'hathach' } }
  const reviews = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
  const { result, labels, logs } = await run({ reviews, replyError: (label) => label.startsWith('replies#') && line, args: { autoPush: true, maxCycles: 4 } })
  assert.equal(result.reason, 'pending-review')
  assert.deepEqual([result.review, result.login, result.detail], [5661141307, 'hathach', PENDING])
  assert.equal(result.cycles, 1, 'the next cycle would meet the same refusal')
  assert.deepEqual(labels.filter(l => /^(replies|resolve|defer)#/.test(l)), ['replies#1'], 'no reply batch is sent after it')
  assert.ok(logs.some(l => l.includes('holds pending review 5661141307 on PR #3888') && l.includes("the human's to submit or delete")), logs.join('\n'))
  const other = await run({ reviews, replyError: (label) => label.startsWith('replies#') && RATE.replace('rate limit', 'oops'), args: { autoPush: true, maxCycles: 1 } })
  assert.notEqual(other.result.reason, 'pending-review', 'only reply.py\'s pending-review line stops so')
  const textOnly = await run({ reviews, replyError: (label) => label.startsWith('replies#') && PENDING, args: { autoPush: true, maxCycles: 1 } })
  assert.notEqual(textOnly.result.reason, 'pending-review', 'the pendingReview member stops it, never the error text')
})

test('reply.py\'s error line refuses a settlement with that error (#115)', async () => {
  const { edited, at, state, settlement } = await reanswered()
  const { result } = await run({ reviews: edited, preflight: at, replyError: (label) => label.startsWith('reuse#') && RATE, args: { ...YIELD, maxCycles: 6, state, replySettlements: [settlement] } })
  assert.deepEqual(result.settlements, [{ commentId: 1, outcome: 'refused', why: `reply.py: ${RATE}` }])
})

test('receipts beside an error are not trusted: an error line carries no seal to check them by (#115)', async () => {
  const withError = (label, line) => line && /^(resolve|reuse)#/.test(label) ? { ...line, error: 'HTTP 403', seal: 'bad-seal' } : line
  const { result } = await run({ reviews: oneValid, garble: withError, args: { autoPush: true, maxCycles: 1 } })
  assert.equal(result.history[0].fixNotePosts.pass, false)
  assert.equal(result.state.answeredWith.some(([id]) => id === 1), false)
  const { edited, at, state, settlement } = await reanswered()
  const reused = await run({ reviews: edited, preflight: at, garble: withError, args: { ...YIELD, maxCycles: 6, state, replySettlements: [settlement] } })
  assert.deepEqual(reused.result.settlements, [{ commentId: 1, outcome: 'refused', why: 'reply.py: HTTP 403' }])
})

test('the hook and commit relays wait out a slow pre-commit, up to the Bash maximum (#140)', async () => {
  const { calls } = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 1 } })
  for (const label of ['hooks#1-review', 'commit#1-review']) {
    assert.match(calls.find(c => c.label === label).prompt, /in the foreground with a Bash timeout of 600000 ms/, label)
  }
})

// Comment 2 was answered by a reply (502) whose body reply.py will not post over.
const HELD = { replyId: 502, error: 'reply 502 of ours is already on this comment in other words; the caller reconciles it' }
const heldForRepair = (over = {}) => ({
  args: { autoPush: true, maxCycles: 2 },
  alreadyThere: (id) => id === 2,
  reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
  ...over,
})

test('a reply already there in other words keeps the repair for the caller, with no inspection or verifier', async () => {
  const { result, calls, labels, logs } = await run(heldForRepair())
  assert.equal(labels.some(l => /^(inspect|judge|reuse)#/.test(l)), false, 'the run settles nothing on another body')
  assert.deepEqual(debtOf(result, 2).repair, HELD)
  assert.ok(logs.some(l => /reply 502 to comment 2 exists with the wrong content .* handed to the caller/.test(l)))
  assert.equal(calls.filter(c => c.label.startsWith('replies#')).length, 1, 'nothing reposted')
})

test('a repair settled on the caller\'s word survives a resumed launch and nothing is posted twice', async () => {
  const first = await run(heldForRepair({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true } }))
  assert.deepEqual(first.result.handoffs.map(h => h.commentId), [2])
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a('answered already'), headSha: first.result.state.expectedHead }
  const second = await run({ ...heldForRepair(), args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state, replySettlements: [settlement] } })
  assert.ok(second.labels.includes('reuse#2'))
  assert.equal(second.result.handoffs, undefined)
  const third = await run({ ...heldForRepair(), args: { autoPush: true, maxCycles: 3, state: second.result.state } })
  assert.equal(third.labels.some(l => /^(inspect|reuse|replies)#/.test(l)), false, 'an answered comment owes nothing')
})

// A launch that harvests `reviews` at `state`, resumed at its pushed head.
const resumeAt = (state, over) => run({ ...over, preflight: { head: state.expectedHead, prHead: state.expectedHead }, args: { ...over.args, state } })
const debtOf = (result, id) => result.state.debt.find(([c]) => c === id)[1]

test('a repair stays the caller\'s, with its offered body, whether the harvest is partial or whole', async () => {
  const stale = (line) => finding({ commentId: 2, line, verdict: 'stale' })
  const first = await run(heldForRepair({
    args: { autoPush: true, maxCycles: 5, yieldAfterCycle: true },
    reviews: { findings: [finding({ commentId: 2, line: 4 }), finding({ commentId: 2, line: 5 })], replies: [], bots: 'reviewed' },
  }))
  assert.deepEqual([debtOf(first.result, 2).notes, !!debtOf(first.result, 2).repair], [['2#4', '2#5'], true])
  const attempt = debtOf(first.result, 2).attempt
  const partial = await resumeAt(first.result.state, { args: { autoPush: true, maxCycles: 5, yieldAfterCycle: true },
    reviews: { findings: [stale(4)], replies: [], bots: 'reviewed' } })
  assert.notEqual(partial.result.pass, true)
  assert.deepEqual(debtOf(partial.result, 2).notes, ['2#4', '2#5'])
  const whole = await resumeAt(partial.result.state, { args: { autoPush: true, maxCycles: 5 },
    reviews: { findings: [stale(4), stale(5)], replies: [{ commentId: 2, body: 'already fixed' }], bots: 'reviewed' } })
  for (const r of [partial, whole]) {
    assert.equal(r.labels.some(l => /^(inspect|reuse|replies|resolve)#/.test(l)), false, 'nothing settled or posted on it')
    assert.deepEqual(r.result.handoffs.find(h => h.commentId === 2), { commentId: 2, commentDigest: 'd2', why: `reply 502: ${HELD.error}`, attempt, replyId: 502 })
  }
})

test('a partial harvest preserves a mixed fix and deferral reply for the caller, the deferral tracked or the owner\'s', async () => {
  for (const issueUrl of [ISSUE, undefined]) {
    const args = { autoPush: true, maxCycles: 5, yieldAfterCycle: true,
      deferrals: [deferral({ findingId: '2#5', commentDigest: 'd2', issueUrl })] }
    const reviews = { findings: [finding({ commentId: 2, line: 4 }), finding({ commentId: 2, line: 5 })],
      replies: [], bots: 'reviewed' }
    const first = await run(heldForRepair({ args, reviews }))
    const attempt = { ...debtOf(first.result, 2).attempt }
    assert.equal(attempt.how, 'fixNote')
    assert.match(attempt.body, issueUrl ? /Tracked in https:/ : /by the PR owner's decision/)
    assert.equal(debtOf(first.result, 2).repair.replyId, 502)

    const partial = await resumeAt(first.result.state, { args, reviews: { ...reviews, findings: [reviews.findings[1]] } })
    assert.deepEqual(debtOf(partial.result, 2).attempt, attempt)
    assert.deepEqual(debtOf(partial.result, 2).notes, ['2#4', '2#5'])
    const whole = await resumeAt(partial.result.state, { args, reviews })
    assert.deepEqual(whole.result.handoffs.find(h => h.commentId === 2).attempt, attempt, 'the caller gets the offered body to settle on')
    assert.equal(whole.labels.some(l => /^(inspect|reuse)#/.test(l)), false)
  }
})

// Comment 1 with two deferred points, left owed by a dry run.
const twoDeferred = { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' }
const deferredTwo = () => run({ reviews: twoDeferred, args: { autoPush: false, maxCycles: 5, deferrals: [deferral(), deferral({ findingId: '1#2' })] } })

test('no deferral reply goes out while the harvest leaves out a point it would settle', async () => {
  const dry = await deferredTwo()
  assert.deepEqual(debtOf(dry.result, 1).notes, ['1#1', '1#2'])
  const { labels, result, calls } = await run({ reviews: { ...twoDeferred, findings: [finding()] }, args: { autoPush: true, maxCycles: 5, state: dry.result.state } })
  assert.equal(labels.some(l => l.startsWith('defer#')), false, 'a deferral reply naming one point of two')
  assert.notEqual(result.pass, true)
  assert.match(calls.find(c => c.label === 'reviews#2').prompt,
    /report every finding on each as its body stands now, those listed by findingId among them, so they can be reconciled: \[\{"commentId":1,"findingIds":\["1#1","1#2"\]\}\]/)
})

test('no refutation goes out while the harvest leaves out a dismissal it would settle', async () => {
  let cycle = 0
  const { labels, result } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ++cycle === 1
      ? { findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })], replies: [], bots: 'reviewed' }
      : { findings: [invalidFinding({ commentId: 7, line: 9 })], replies: [{ commentId: 7, body: 'wrong' }], bots: 'reviewed' },
    challengePerCycle: () => ({ verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }].slice(0, cycle === 1 ? 2 : 1) }),
  })
  assert.equal(labels.some(l => l.startsWith('replies#')), false, 'a refutation of one point of two')
  assert.deepEqual(result.outstanding, [7])
})

test('no fix note goes out while the harvest leaves out a note it would settle', async () => {
  let cycle = 0
  const { labels } = await run({
    args: { autoPush: true, maxCycles: 2 }, dropDoneIds: (label) => label === 'resolve#1',
    reviewsPerCycle: () => ++cycle === 1 ? { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' } : oneValid,
  })
  assert.ok(labels.includes('resolve#1') && labels.includes('fix:src/a.c'))
  assert.equal(labels.includes('resolve#2'), false, 'a fix note naming one point of two')
})

test('after an edit, the points reported against the new body must all be shown', async () => {
  const edited = (f) => ({ ...f, commentDigest: 'd2' })
  const both = { findings: [edited(finding()), edited(finding({ line: 2 }))], replies: [], bots: 'reviewed' }
  const dry = await deferredTwo()
  const seen = await run({ reviews: both, args: { autoPush: false, maxCycles: 5, state: dry.result.state,
    deferrals: [deferral({ commentDigest: 'd2' }), deferral({ findingId: '1#2', commentDigest: 'd2' })] } })
  assert.equal(debtOf(seen.result, 1).edited, true)
  const { labels, result } = await run({ reviews: { ...both, findings: [edited(finding())] }, args: { autoPush: true, maxCycles: 5, state: seen.result.state } })
  assert.equal(labels.some(l => l.startsWith('defer#')), false, 'a deferral reply naming one point of the edited body\'s two')
  assert.notEqual(result.pass, true)
})

test('an edited comment answered with a fix note still counts the points reported since the edit', async () => {
  // B is refuted at d1 and owed; the comment is edited (d2) and A is fixed and
  // noted there; B is then reported at d2. A refutation drafted from a harvest
  // with only stale A must not settle B.
  let cycle = 0
  const at2 = (f) => ({ ...f, commentDigest: 'd2' })
  const { labels, result, calls } = await run({
    args: { autoPush: true, maxCycles: 4 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return { findings: [invalidFinding({ commentId: 7, line: 9 })], replies: [], bots: 'reviewed' }
      if (cycle === 2) return { findings: [at2(finding({ commentId: 7 }))], replies: [], bots: 'reviewed' }
      if (cycle === 3) return { findings: [at2(invalidFinding({ commentId: 7, line: 9 }))], replies: [], bots: 'reviewed' }
      return { findings: [at2(finding({ commentId: 7, verdict: 'stale' }))], replies: [{ commentId: 7, body: 'A is fixed' }], bots: 'reviewed' }
    },
  })
  assert.equal(labels.some(l => l.startsWith('resolve#')), false, 'a fix note on an edited comment')
  assert.equal(labels.some(l => l.startsWith('replies#')), false, 'a reply about A settling B')
  assert.notEqual(result.pass, true)
  assert.match(calls.find(c => c.label === 'reviews#3').prompt, /\{"commentId":7,"findingIds":\[\]\}/, 'a pre-edit id is not named as the edited body\'s')
})

test('a held id from before an edit is not named as the edited body\'s', async () => {
  let cycle = 0
  const { calls, result } = await run({
    args: { maxCycles: 3 },
    reviewsPerCycle: () => ++cycle === 1
      ? { findings: [invalidFinding(), invalidFinding({ line: 2 })], replies: [], bots: 'reviewed' }
      : { findings: [{ ...invalidFinding(), commentDigest: 'd2' }], replies: [], bots: 'reviewed' },
    challengePerCycle: () => cycle === 1
      ? { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, verdict: 'unknown', reason: 'cannot tell' }] }
      : { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.deepEqual(result.state.holds.map(([id]) => id), ['1#2'], 'the hold itself is kept')
  assert.equal(debtOf(result, 1).edited, true)
  assert.equal(result.cycles, 2, 'no later cycle can answer a comment handed to a human')
  assert.equal(calls.some(c => c.label === 'reviews#3'), false)
})

// caller-approved deferrals

const ISSUE = 'https://github.com/hathach/tinyusb/issues/4000'
const deferral = (over = {}) => ({ findingId: '1#1', commentDigest: 'd1', issueUrl: ISSUE, reason: 'broken on master too; own PR', ...over })

test('a deferred finding is not fixed, is answered with its issue on the caller\'s word, and the run passes listing it', async () => {
  const { result, calls, labels, logs } = await run({ reviews: oneValid, args: { deferrals: [deferral()] } })
  assert.equal(labels.some(l => /^(fix:|issue#)/.test(l)), false, 'no writer for a deferred finding, and no second read of its issue')
  const [posted] = manifestOf(calls, 'defer#1')
  assert.equal(posted.body, `- src/a.c:1:\n  Real, and out of this PR's scope: broken on master too; own PR. Tracked in ${ISSUE}.`)
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  assert.deepEqual(result.deferrals, [{ findingId: '1#1', issueUrl: ISSUE }])
  assert.deepEqual(result.state.deferrals, [['1#1', { digest: 'd1', issueUrl: ISSUE, reason: 'broken on master too; own PR' }]])
  assert.deepEqual(result.state.answeredWith.find(([id]) => id === 1)[1], { how: 'deferral', digest: 'd1' })
  assert.match(rowsOf(summaries(logs)[0])[0][3], /^deferred, answered as deferred: https:\/\/github\.com\/hathach\/tinyusb\/issues\/4000$/)
})

test("a finding the PR owner decided not to fix is deferred with no issue: not fixed, answered with the decision, listed on pass (#37)", async () => {
  const owner = deferral({ issueUrl: undefined, reason: 'the unpinned install is intentional' })
  const { result, calls, labels } = await run({ reviews: oneValid, args: { deferrals: [owner] } })
  assert.equal(labels.some(l => /^(fix:|issue#)/.test(l)), false, 'no writer, and no issue to read')
  assert.equal(manifestOf(calls, 'defer#1')[0].body, "- src/a.c:1:\n  Left as is, by the PR owner's decision: the unpinned install is intentional.")
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  assert.deepEqual(result.deferrals, [{ findingId: '1#1', ownerDecision: 'the unpinned install is intentional' }])
  assert.deepEqual(result.state.deferrals, [['1#1', { digest: 'd1', reason: 'the unpinned install is intentional' }]])
  // Resumed with the decision passed again, it is the same decision, not a changed one.
  const again = await run({ reviews: oneValid, args: { deferrals: [owner], state: result.state, maxCycles: 3 } })
  assert.notEqual(again.result.reason, 'deferral-refused', JSON.stringify(again.result.detail))
  // On a mixed comment it rides in the fix note.
  const mixed = { findings: [finding({ findingId: '1#1', claim: 'pin it' }), finding({ findingId: '1#2', line: 2, claim: 'in scope' })], replies: [], bots: 'reviewed' }
  const withFix = await run({ reviews: mixed, args: { deferrals: [owner] } })
  assert.match(manifestOf(withFix.calls, 'resolve#1')[0].body, /\n\n- src\/a\.c:1:\n  Left as is, by the PR owner's decision: the unpinned install is intentional\.$/)
})

test('a deferral reply that is not verified leaves the comment owed', async () => {
  const { result } = await run({ reviews: oneValid, args: { deferrals: [deferral()], maxCycles: 1 }, dropDoneIds: () => true })
  assert.notEqual(result.pass, true)
  assert.ok(result.state.debt.find(([id]) => id === 1), 'still owed an answer')
})

test('a deferral naming no current valid finding stops the run', async () => {
  for (const [over, why] of [
    [{ args: { deferrals: [deferral({ findingId: '9#9' })] } }, /9#9: no such finding in this harvest/],
    [{ args: { deferrals: [deferral({ commentDigest: 'd0' })] } }, /1#1: its comment changed since the decision/],
    [{ args: { deferrals: [deferral()] }, reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' } }, /1#1: the finding is invalid, not valid/],
  ]) {
    const { result, labels } = await run({ reviews: oneValid, ...over })
    assert.equal(result.reason, 'deferral-refused')
    assert.match(result.detail, why)
    assert.equal(labels.some(l => /^(fix:|defer#|replies#|resolve#)/.test(l)), false, 'nothing fixed or posted')
  }
})

// #48: a digest recorded before CodeRabbit rewrote its comment's end is one of the comment's aliases now.
const rewritten = (over = {}) => finding({ commentDigest: 'canon', commentAliases: ['raw'], ...over })

test('a deferral recorded before CodeRabbit rewrote its comment stays deferred on every resume, with or without the argument (#48)', async () => {
  const before = await run({ reviews: { findings: [finding({ commentDigest: 'raw' })], replies: [], bots: 'reviewed' }, args: { deferrals: [deferral({ commentDigest: 'raw' })], maxCycles: 6 } })
  assert.equal(before.result.pass, true, before.result.reason)
  let state = before.result.state
  for (const deferrals of [[deferral({ commentDigest: 'raw' })], undefined, [deferral({ commentDigest: 'raw' })]]) {
    const { result, logs } = await run({ reviews: { findings: [rewritten()], replies: [], bots: 'reviewed' }, args: { deferrals, state, maxCycles: 6 } })
    assert.notEqual(result.reason, 'deferral-refused', result.detail)
    assert.equal(result.pass, true, result.reason)
    assert.equal(result.handoffs, undefined)
    assert.deepEqual(result.state.deferrals, [['1#1', { digest: 'canon', issueUrl: ISSUE, reason: 'broken on master too; own PR' }]])
    assert.ok(logs.some(l => /digest\(s\) recorded before CodeRabbit rewrote its comment's end now name the current body/.test(l)) || deferrals === undefined, logs.join('\n'))
    state = result.state
  }
  const edited = await run({ reviews: { findings: [rewritten({ commentDigest: 'other', commentAliases: ['another'] })], replies: [], bots: 'reviewed' }, args: { state, maxCycles: 6 } })
  assert.equal(edited.result.reason, 'deferral-refused', 'a real edit is still refused')
})

test('an answer recorded before CodeRabbit rewrote its comment stays paid; an unrelated digest is still an edit (#48)', async () => {
  const refute = (over) => ({ findings: [invalidFinding({ commentId: 2, line: 4, ...over })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' })
  const first = await run({ reviews: refute({ commentDigest: 'raw' }), args: { ...YIELD } })
  assert.deepEqual(first.result.state.answeredWith.find(([id]) => id === 2)[1].digest, 'raw')
  const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
  const same = await run({ reviews: refute({ commentDigest: 'canon', commentAliases: ['raw'] }), preflight: at, args: { ...YIELD, state: structuredClone(first.result.state) } })
  assert.equal(same.logs.some(l => l.includes('edited after we answered it')), false, same.logs.join('\n'))
  assert.equal(same.result.handoffs, undefined)
  assert.equal(same.result.state.answeredWith.find(([id]) => id === 2)[1].digest, 'canon')
  const other = await run({ reviews: refute({ commentDigest: 'canon', commentAliases: ['older'] }), preflight: at, args: { ...YIELD, state: structuredClone(first.result.state) } })
  assert.deepEqual(other.result.handoffs.map(h => [h.commentId, h.why]), [[2, 'edited after we answered it']])
})

test('a settlement or a by-hand answer recorded before CodeRabbit rewrote its comment still holds (#48)', async () => {
  const { edited, at, state, settlement } = await reanswered()
  const now = { findings: [invalidFinding({ commentDigest: 'canon', commentAliases: ['edited'] })], replies: [], bots: 'reviewed' }
  // Each launch gets its own copy: a launch re-pins the state it restored in place.
  const settled = await run({ reviews: now, preflight: at, args: { ...YIELD, state: structuredClone(state), replySettlements: [{ ...settlement }] } })
  assert.deepEqual(settled.result.settlements, [{ commentId: 1, outcome: 'settled', replyId: 777 }])
  assert.equal(stagedOf(settled.calls.find(c => c.label === 'reuse#3').prompt).reuses[0].originalDigest, 'canon')
  assert.deepEqual(settled.result.state.answeredWith.find(([id]) => id === 1), [1, { how: 'byHand', digest: 'canon' }])
  // Settled on the digest of the day, then rewritten: still the caller's answer.
  const byHand = await run({ reviews: edited, preflight: at, args: { ...YIELD, state, replySettlements: [settlement] } })
  assert.deepEqual(byHand.result.state.answeredWith.find(([id]) => id === 1), [1, { how: 'byHand', digest: 'edited' }])
  const later = await run({ reviews: now, preflight: at, args: { ...YIELD, maxCycles: 4, state: byHand.result.state } })
  assert.ok(later.logs.some(l => /left as answered by hand/.test(l)), later.logs.join('\n'))
  assert.equal(later.result.handoffs, undefined)
})

test("every finding on one comment carries the one digest and aliases harvest.py read (#48, #582)", async () => {
  const split = { findings: [rewritten(), rewritten({ findingId: '1#2', line: 2, commentAliases: ['raw', 'other'] })], replies: [], bots: 'reviewed' }
  const { result } = await run({ reviews: split })
  assert.notEqual(result.reason, 'review-report-unusable')
  const [first, second] = result.history[0].reviews.findings
  assert.deepEqual([second.commentDigest, second.commentAliases], [first.commentDigest, first.commentAliases])
})

test('an out-of-scope topic holds a finding its issue covers before the first harvest can fix it, and anything short of a clear no holds too (#39)', async () => {
  // tinyusb#4056: launch 1 fixed and pushed a finding on a gap the task had ruled out, and its "Fixed in" note had to be reverted.
  const topic = { issueUrl: ISSUE, reason: 'hub port stuck at HIL start' }
  const held = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 1, deferrals: [topic] }, topic: () => true })
  assert.equal(held.labels.some(l => /^(fix:|push#|resolve#|replies#|defer#)/.test(l)), false, 'not fixed, nothing posted')
  assert.notEqual(held.result.pass, true)
  assert.deepEqual(held.result.state.holds.map(([id, h]) => [id, h.reason]),
    [['1#1', `out of scope per ${ISSUE} (hub port stuck at HIL start): defer it by findingId, or drop the topic`]])
  assert.equal(held.result.observation.reviews.findings[0].hold, held.result.state.holds[0][1].reason, 'the reading shows it held')
  const prompt = held.calls.find(c => c.label === 'topic#1').prompt
  assert.ok(prompt.includes(ISSUE) && prompt.includes('src/a.c:1: bad') && prompt.includes('"findingId":"1#1@0"'), prompt)

  const free = await run({ reviews: oneValid, args: { autoPush: true, deferrals: [topic] } })
  assert.ok(free.labels.some(l => l.startsWith('fix:')), 'judged outside the topic, it is fixed')
  assert.ok(free.labels.includes('push#1-review'))
  // A verdict list can hold one id twice and miss another within exactly()'s bounds: neither finding is released.
  const two = { findings: [finding(), finding({ commentId: 2 })], replies: [], bots: 'reviewed' }
  const twice = (ids) => [ids[0], ids[0]].map(findingId => ({ findingId, covers: false, reason: 'twice' }))
  for (const over of [{ topic: () => null }, { throwOn: 'topic#' }, { topicVerdicts: twice, reviews: two }]) {
    const { labels, result } = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 1, deferrals: [topic] }, ...over })
    assert.equal(labels.some(l => l.startsWith('fix:')), false, JSON.stringify(over))
    assert.ok(result.state.holds.length >= 1 && result.state.holds.every(([, h]) => /^not yet judged outside the out-of-scope topic /.test(h.reason)))
    assert.equal(result.state.holds.length, (over.reviews || oneValid).findings.length)
  }
  // Deferred by id, the finding is no longer the topic's to judge, and the hold is reconciled.
  const deferred = await run({ reviews: oneValid, args: { autoPush: true, deferrals: [topic, deferral()], state: held.result.state, maxCycles: 3 } })
  assert.equal(deferred.labels.some(l => l.startsWith('topic#')), false)
  assert.equal(deferred.result.pass, true, JSON.stringify(deferred.result.reason))
})

test('a valid finding whose fix changes a caller-reserved area is held with its proposed fix, never fixed; anything short of a clear no holds (#497)', async () => {
  // agentrc#496: two pushed repairs changed verdict binding and reopen semantics the caller had reserved for the human.
  const RESERVED = [{ area: 'verdict binding and closure/reopen semantics', paths: ['src/a.c'], symbols: ['unclose'] }]
  const two = { findings: [finding({ fixHint: 'make unclose() reopen too' }), finding({ commentId: 2, file: 'src/b.c' })], replies: [], bots: 'reviewed' }
  const mixed = await run({ reviews: two, args: { autoPush: true, maxCycles: 1, reserved: RESERVED }, inReserved: (id) => id === '1#1' })
  const prompt = mixed.calls.find(c => c.label === 'reserved#1').prompt
  assert.ok(prompt.includes(JSON.stringify(RESERVED)) && prompt.includes('"proposedFix":"make unclose() reopen too"'), prompt)
  const fixes = mixed.calls.filter(c => c.label.startsWith('fix:'))
  assert.ok(fixes.length > 0 && fixes.every(c => c.prompt.includes('src/b.c:1') && !c.prompt.includes('src/a.c:1')), 'only the finding outside the area is fixed')
  assert.ok(!fixes.some(c => c.prompt.includes('make unclose() reopen too')), 'the held one reaches no writer')
  const row = mixed.result.rollup.rows.find(r => r.findingId === '1#1')
  assert.deepEqual([row.state, row.hold, row.proposedFix], ['held', 'in a caller-reserved area: stub reading', 'make unclose() reopen too'])
  const alone = { findings: [two.findings[0]], replies: [], bots: 'reviewed' }
  const held = await run({ reviews: alone, args: { autoPush: true, maxCycles: 3, reserved: RESERVED }, inReserved: () => true })
  assert.equal(held.labels.some(l => /^(fix:|push#|resolve#)/.test(l)), false)
  assert.equal(held.result.reason, 'held-awaiting-caller')
  assert.deepEqual(held.result.held, [{ findingId: '1#1', commentId: 1, reason: 'in a caller-reserved area: stub reading', proposedFix: 'make unclose() reopen too' }])
  assert.deepEqual(held.result.state.reserved, RESERVED)
  // The state keeps the areas: a resume that names none still holds the finding.
  // Only the caller lifts it: a resume over the same areas keeps the hold unjudged, whatever a verifier would say now.
  const resumed = await run({ reviews: alone, args: { autoPush: true, maxCycles: 4, state: held.result.state }, inReserved: () => false })
  assert.equal(resumed.labels.some(l => /^(reserved#|fix:|commit#|push#|resolve#)/.test(l)), false, resumed.labels.join(', '))
  assert.deepEqual(resumed.result.held, held.result.held)
  // Another hold meanwhile (an unsettled dismissal) does not end the reservation: valid again, it is still held (Codex re-review).
  const dismissed = { findings: [invalidFinding({ fixHint: alone.findings[0].fixHint })], replies: [], bots: 'reviewed' }
  const other = await run({ reviews: dismissed, args: { autoPush: true, maxCycles: 4, state: held.result.state },
    challenge: { verdicts: [{ id: 0, verdict: 'unknown', reason: 'cannot tell' }] } })
  assert.match(other.result.state.holds[0][1].reason, /^the challenger could not settle it/)
  const again = await run({ reviews: alone, args: { autoPush: true, maxCycles: 5, state: other.result.state }, inReserved: () => false })
  assert.equal(again.labels.some(l => /^(reserved#|fix:|commit#|push#|resolve#)/.test(l)), false, again.labels.join(', '))
  assert.deepEqual(again.result.held, held.result.held)
  // A refused deferral keeps the reservation: the next launch over the same areas still holds the finding (Codex round 3).
  const refused = await run({ reviews: alone, args: { autoPush: true, maxCycles: 4, state: held.result.state, deferrals: [deferral({ commentDigest: 'stale' })] }, inReserved: () => false })
  assert.equal(refused.result.reason, 'deferral-refused')
  const after = await run({ reviews: alone, args: { autoPush: true, maxCycles: 5, state: refused.result.state }, inReserved: () => false })
  assert.equal(after.labels.some(l => /^(reserved#|fix:|commit#|push#|resolve#)/.test(l)), false, after.labels.join(', '))
  assert.deepEqual(after.result.held, held.result.held)
  // Changed areas end the reservations at once, a launch that stops before judging included; the same areas keep them.
  for (const [areas, kept] of [[[{ area: 'the queue --json v1 contract' }], undefined], [undefined, [['1#1', held.result.held[0].reason]]]]) {
    const ended = await run({ reviews: alone, args: { autoPush: true, maxCycles: 4, state: held.result.state, ...(areas ? { reserved: areas } : {}) },
      preflight: { prState: 'MERGED' } })
    assert.equal(ended.result.reason, 'pr-merged')
    assert.deepEqual(ended.result.state.reservations, kept, JSON.stringify(areas))
  }
  // Narrowed areas are judged again, and a deferral releases the finding from them.
  const narrowed = await run({ reviews: alone, args: { autoPush: true, maxCycles: 4, state: held.result.state, reserved: [{ area: 'the queue --json v1 contract' }] }, inReserved: () => false })
  assert.ok(narrowed.labels.includes('reserved#2') && narrowed.labels.some(l => l.startsWith('fix:')), narrowed.labels.join(', '))
  const deferred = await run({ reviews: alone, args: { autoPush: true, maxCycles: 4, state: held.result.state, deferrals: [deferral()] }, inReserved: () => true })
  assert.equal(deferred.labels.some(l => /^(reserved#|fix:)/.test(l)), false)
  assert.deepEqual(deferred.result.state.holds, [])
  // An unsure or dead verifier holds too, as does a list naming one finding twice and another not at all.
  const twice = (ids) => [ids[0], ids[0]].map(findingId => ({ findingId, reserved: false, reason: 'twice' }))
  for (const over of [{ inReserved: () => null }, { throwOn: 'reserved#' }, { reservedVerdicts: twice, reviews: two }]) {
    const { labels, result } = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 1, reserved: RESERVED }, ...over })
    assert.equal(labels.some(l => l.startsWith('fix:')), false, JSON.stringify(over))
    assert.equal(result.state.holds.length, (over.reviews || oneValid).findings.length)
    assert.ok(result.state.holds.every(([, h]) => /^not judged outside the caller-reserved areas/.test(h.reason)))
  }
  // Without areas nothing is asked, and a malformed one refuses the launch.
  assert.equal((await run({ reviews: oneValid })).labels.some(l => l.startsWith('reserved#')), false)
  for (const bad of [[{ area: '' }], [{ area: 'x', paths: ['../a'] }], [{ area: 'x', why: 'y' }], [{ area: 'x' }, { area: 'x' }], 'x']) {
    await assert.rejects(run({ args: { reserved: bad } }), /reserved must be/, JSON.stringify(bad))
  }
})

test('a green PR whose owed findings are all held for the caller stops at once; a hold another cycle may lift re-arms', async () => {
  const topic = { issueUrl: ISSUE, reason: 'hub port stuck at HIL start' }
  const covered = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 3, deferrals: [topic] }, topic: () => true })
  assert.equal(covered.result.reason, 'held-awaiting-caller')
  assert.equal(covered.result.cycles, 1)
  assert.deepEqual(covered.labels.filter(l => l.startsWith('reviews#')), ['reviews#1'], 'one harvest, not one per cycle')
  assert.deepEqual(covered.result.held, [{ findingId: '1#1', commentId: 1, reason: covered.result.state.holds[0][1].reason }])
  const unsure = await run({ reviews: oneValid, args: { autoPush: true, maxCycles: 3, deferrals: [topic] }, topic: () => null })
  assert.equal(unsure.result.reason, 'deferred-replies-unresolved', 'an unread topic is judged again')
  assert.equal(unsure.result.cycles, 3)
  // One comment, a caller hold and a first writer rejection: the rejection is judged again next cycle.
  const mixed = await run({
    reviews: { findings: [finding(), finding({ line: 2 })], replies: [], bots: 'reviewed' }, fix: rejecting('1#2'),
    topic: (id) => id.startsWith('1#1@'), args: { autoPush: true, maxCycles: 2, deferrals: [topic] },
  })
  assert.equal(mixed.result.state.holds.find(([id]) => id === '1#1')[1].caller, true)
  assert.equal(mixed.result.state.holds.find(([id]) => id === '1#2')[1].caller, undefined)
  assert.ok(mixed.labels.includes('reviews#2'), 'the rejected sibling keeps the comment progressing')
})

// [finding, deferral, the place and reason the posted answer names]: the place as is, the reason whole, and no claim (#142).
test('a deferral is answered with its place and reason whole, quoting no claim, on a resumed launch too', async () => {
  const reason = `${'w '.repeat(80).trim()} ${'x'.repeat(400)}`
  const OWN = 'broken on master too; own PR'
  for (const [f, d, place, said] of [
    [finding(), deferral({ reason }), 'src/a.c', reason],
    [finding({ claim: 'w '.repeat(80) + 'x'.repeat(300) }), deferral(), 'src/a.c', OWN], // #142
    [finding({ file: 'src/my file.c' }), deferral(), 'src/my file.c', OWN],
    [finding({ file: `src/${'d/'.repeat(150)}a.c` }), deferral(), `src/${'d/'.repeat(150)}a.c`, OWN],
  ]) {
    const { calls } = await run({ reviews: { findings: [f], replies: [], bots: 'reviewed' }, args: { deferrals: [d], autoPush: true, maxCycles: 2 } })
    assert.equal(manifestOf(calls, 'defer#1')[0].body, `- ${place}:1:\n  Real, and out of this PR's scope: ${said}. Tracked in ${ISSUE}.`, place)
  }
  const first = await run({ reviews: oneValid, args: { deferrals: [deferral({ reason })], maxCycles: 3, yieldAfterCycle: true, autoPush: false } })
  const again = await run({ reviews: oneValid, args: { maxCycles: 3, state: first.result.state } })
  assert.notEqual(again.result.reason, 'deferral-refused', 'a restored deferral is not measured either')
})

test('a deferral attempt offered in the one-line form is posted as offered, not reformatted (#142)', async () => {
  const LONG = { deferrals: [deferral()], autoPush: true, maxCycles: 4, yieldAfterCycle: true }
  const first = await run({ reviews: oneValid, dropDoneIds: (label) => label.startsWith('defer#'), args: LONG })
  const state = structuredClone(first.result.state)
  const attempt = debtOf({ state }, 1).attempt
  assert.match(attempt.body, /^- src\/a\.c:1:\n {2}Real/)
  const old = `- src/a.c:1: ${attempt.body.split('\n  ')[1]}`
  attempt.body = old
  const { digest, ...rest } = state
  state.digest = fnv1a(canonical(rest))
  const again = await resumeAt(state, { reviews: oneValid, args: { autoPush: true, maxCycles: 4 } })
  assert.equal(manifestOf(again.calls, 'defer#2')[0].body, old)
  assert.equal(again.result.state.debt.some(([id]) => id === 1), false, 'the old attempt settles the comment')
})

test('a deferral applied once holds on a resumed launch without being passed again, until the comment is edited', async () => {
  const first = await run({ reviews: oneValid, args: { deferrals: [deferral()], maxCycles: 3, yieldAfterCycle: true, autoPush: false } })
  const again = await run({ reviews: oneValid, args: { maxCycles: 3, state: first.result.state } })
  assert.notEqual(again.result.reason, 'budget-exhausted')
  assert.equal(again.labels.some(l => /^(issue#|fix:)/.test(l)), false, 'no second issue read, still no writer')
  const edited = await run({
    reviews: { findings: [finding({ commentDigest: 'd1-edited' })], replies: [], bots: 'reviewed' },
    args: { maxCycles: 3, state: first.result.state },
  })
  assert.equal(edited.result.reason, 'deferral-refused')
  assert.match(edited.result.detail, /1#1: its comment was edited since it was deferred; decide again/)
})

test('a deferred point rides in the one reply its mixed comment gets', async () => {
  const deferredPoint = finding({ findingId: '1#1', claim: 'deferred point' })
  const fixedPoint = finding({ findingId: '1#2', line: 2, claim: 'in scope' })
  const withFix = await run({
    reviews: { findings: [deferredPoint, fixedPoint], replies: [], bots: 'reviewed' },
    args: { deferrals: [deferral()] },
  })
  assert.equal(withFix.calls.filter(c => c.label.startsWith('fix:')).length, 1)
  assert.doesNotMatch(withFix.calls.find(c => c.label.startsWith('fix:')).prompt, /deferred point/)
  const [note] = manifestOf(withFix.calls, 'resolve#1')
  assert.match(note.body, /^Fixed in [0-9a-f]{40}\.\n\n- src\/a\.c:2\n\n- src\/a\.c:1:\n  Real, and out of this PR's scope/)
  assert.equal(withFix.labels.some(l => l.startsWith('defer#')), false, 'one reply per comment')
  const refutedPoint = invalidFinding({ findingId: '1#2', line: 2, claim: 'wrong' })
  const withRefutation = await run({
    reviews: { findings: [deferredPoint, refutedPoint], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { deferrals: [deferral()] },
  })
  const [reply] = manifestOf(withRefutation.calls, 'replies#1')
  assert.match(reply.body, /^not so\n\n- src\/a\.c:1:\n  Real, and out of this PR's scope/)
  assert.equal(withRefutation.labels.some(l => l.startsWith('defer#')), false)
})

test('a deferral reply waits while a sibling dismissal is still owed', async () => {
  // Cycle 1: deferred, valid and refuted points on one comment wait on each other.
  const points = [finding({ findingId: '1#1' }), finding({ findingId: '1#2', line: 2 }), invalidFinding({ findingId: '1#3', line: 3 })]
  const first = await run({
    reviews: { findings: points, replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    args: { deferrals: [deferral()], maxCycles: 3, yieldAfterCycle: true, autoPush: false },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.deepEqual(first.result.state.debt.find(([id]) => id === 1)[1].dismissals, ['1#3'])
  // Cycle 2 reports only the deferred point: answering it would close the thread over 1#3.
  const second = await run({ reviews: oneValid, args: { maxCycles: 3, state: first.result.state } })
  assert.equal(second.labels.some(l => l.startsWith('defer#')), false)
  assert.ok(second.result.state.debt.find(([id]) => id === 1))
})

test('a comment edited while a deferral note is owed goes to the caller, even with the deferral renewed', async () => {
  const first = await run({ reviews: oneValid, args: { deferrals: [deferral()], maxCycles: 3, yieldAfterCycle: true, autoPush: false } })
  const edited = { findings: [finding({ commentDigest: 'd1-edited' })], replies: [], bots: 'reviewed' }
  const { result, labels } = await run({ reviews: edited, args: { deferrals: [deferral({ commentDigest: 'd1-edited' })], maxCycles: 3, state: first.result.state } })
  assert.equal(labels.some(l => l.startsWith('defer#')), false)
  assert.notEqual(result.pass, true)
  assert.deepEqual(result.handoffs, [{ commentId: 1, commentDigest: 'd1-edited', why: 'edited after its finding ids were carried' }])
})

test('a deferral already answered cannot be changed to another issue or reason', async () => {
  const first = await run({ reviews: oneValid, args: { deferrals: [deferral()], maxCycles: 3, yieldAfterCycle: true } })
  assert.ok(first.result.state.answeredWith.find(([id]) => id === 1))
  for (const changed of [deferral({ issueUrl: 'https://github.com/hathach/tinyusb/issues/4001' }), deferral({ reason: 'another reason' })]) {
    const { result, labels } = await run({ reviews: oneValid, args: { deferrals: [changed], maxCycles: 3, state: first.result.state } })
    assert.equal(result.reason, 'deferral-refused')
    assert.match(result.detail, /already answered as tracked in https:\/\/github\.com\/hathach\/tinyusb\/issues\/4000/)
    assert.equal(labels.some(l => l.startsWith('issue#')), false)
  }
})

test('a dry run applies a deferral but posts nothing', async () => {
  const { result, labels } = await run({ reviews: oneValid, args: { deferrals: [deferral()], autoPush: false } })
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
  assert.equal(labels.some(l => /^(defer#|fix:)/.test(l)), false)
  assert.deepEqual(result.state.deferrals.map(([id]) => id), ['1#1'])
})

// decision continuity

// A launch refutes comment 1 and posts it; the resumed launch harvests `then`.
const refutedThen = async (then, over = {}) => {
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 3, yieldAfterCycle: true },
  })
  return run({ ...over, reviews: then, args: { maxCycles: 3, state: first.result.state } })
}
// A challenger that confirms every finding called valid and upholds every dismissal.
const confirming = (reason = 'real now') => (x) => x.verdict === 'valid' ? { verdict: 'valid', reason } : { verdict: 'justified', reason: 'stands' }

test('each verdict is kept in the state and handed to the validator on a resumed launch', async () => {
  const first = await run({ reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }, args: { maxCycles: 3, yieldAfterCycle: true } })
  const [[id, d]] = first.result.state.decisions
  assert.equal(id, '1#1')
  assert.deepEqual(d, { commentId: 1, digest: 'd1', reviewedSha: HEAD, file: 'src/a.c', line: 1, claim: 'bad', verdict: 'invalid', reason: 'the caller checks it' })
  const second = await run({ reviews: oneValid, args: { maxCycles: 3, state: first.result.state } })
  const prompt = second.calls.find(c => c.label.startsWith('reviews#')).prompt
  assert.match(prompt, /Earlier verdicts on this PR \(set related and changeReason against them per your procedure\): \[\{"findingId":"1#1","commentId":1,.*"verdict":"invalid","reason":"the caller checks it"\}\]/)
})

test('a reversal the challenger cannot settle is held: not fixed, not answered, still owed', async () => {
  for (const [then, earlier] of [
    [{ findings: [finding()], replies: [], bots: 'reviewed' }, 'invalid'],
    [{ findings: [finding({ findingId: '5#1', commentId: 5, file: 'src/b.c', related: '1#1' })], replies: [], bots: 'reviewed' }, 'invalid'],
  ]) {
    const { result, labels, logs } = await refutedThen(then)
    assert.equal(labels.some(l => l.startsWith('fix:')), false)
    assert.notEqual(result.pass, true)
    assert.ok(logs.some(l => new RegExp(`held — contradicts the earlier ${earlier} verdict on 1#1: the challenger could not settle it: cannot tell`).test(l)), logs.join('\n'))
    assert.match(rowsOf(summaries(logs)[0])[0][3], /^held: contradicts the earlier/)
  }
})

test('a hold survives a harvest that omits the finding, within a launch and across a resume, until reconciled', async () => {
  const flipped = { findings: [finding()], replies: [], bots: 'reviewed' }
  const empty = { findings: [], replies: [], bots: 'reviewed' }
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  let cycle = 0
  // An unproven challenger verdict leaves the hold for another cycle; an unsettled one would stop for the caller.
  const within = await run({ reviewsPerCycle: () => ++cycle === 1 ? flipped : empty, challenge: { verdicts: [{ id: 0, verdict: 'unknown', reason: '' }] }, args: { maxCycles: 5, state: first.result.state } })
  assert.notEqual(within.result.pass, true, 'omitting the held finding settles nothing')
  assert.deepEqual(within.result.state.holds.map(([id]) => id), ['1#1'])
  assert.match(within.calls.filter(c => c.label.startsWith('reviews#')).at(-1).prompt, /so they can be reconciled: \[\{"commentId":1,"findingIds":\["1#1"\]\}\]/)
  const held = await run({ reviews: flipped, args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state } })
  const resumed = await run({ reviews: empty, args: { maxCycles: 5, state: held.result.state } })
  assert.notEqual(resumed.result.pass, true, 'nor across a resume')
  const explained = await run({ reviews: { findings: [finding({ changeReason: 'new evidence: the ISR path skips the check' })], replies: [], bots: 'reviewed' }, challenge: confirming(), args: { maxCycles: 5, yieldAfterCycle: true, state: held.result.state } })
  assert.deepEqual(explained.result.state.holds, [])
  assert.ok(explained.logs.some(l => /1#1 reconciled/.test(l)))
})

test('a comment with a held finding is not answered while a later harvest omits it', async () => {
  let cycle = 0
  const { result, labels } = await run({
    args: { maxCycles: 3 },
    reviewsPerCycle: () => ++cycle === 1
      ? { findings: [invalidFinding(), invalidFinding({ line: 2 })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
      : { findings: [invalidFinding({ line: 2 })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    challengePerCycle: () => cycle === 1
      ? { verdicts: [{ id: 0, verdict: 'unknown', reason: 'cannot tell' }, { id: 1, upheld: true, reason: 'stands' }] }
      : { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.ok(cycle >= 2, 'the omitting harvest ran')
  assert.equal(labels.some(l => l.startsWith('replies#')), false, 'the held point keeps the thread open')
  assert.deepEqual(result.state.answeredWith, [])
  assert.deepEqual(result.state.holds.map(([id]) => id), ['1#1'])
  assert.notEqual(result.pass, true)
})

test('a held finding stays held against its earlier decision when a later harvest drops `related`', async () => {
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 3, yieldAfterCycle: true },
  })
  const related = finding({ findingId: '5#1', commentId: 5, file: 'src/b.c', related: '1#1' })
  const held = await run({ reviews: { findings: [related], replies: [], bots: 'reviewed' }, args: { maxCycles: 3, yieldAfterCycle: true, state: first.result.state } })
  assert.deepEqual(held.result.state.holds, [['5#1', { commentId: 5, reason: 'contradicts the earlier invalid verdict on 1#1: the challenger could not settle it: cannot tell', against: '1#1', caller: true }]])
  const dropped = await run({ reviews: { findings: [{ ...related, related: null }], replies: [], bots: 'reviewed' }, args: { maxCycles: 3, state: held.result.state } })
  assert.equal(dropped.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(!dropped.logs.some(l => /5#1 reconciled/.test(l)))
  assert.ok(dropped.logs.some(l => /5#1 held — contradicts the earlier invalid verdict on 1#1/.test(l)))
})

test('a held finding keeps its earlier decision through a new uncertainty and a different `related`', async () => {
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  const related = finding({ findingId: '5#1', commentId: 5, file: 'src/b.c', related: '1#1' })
  const held = await run({ reviews: { findings: [related], replies: [], bots: 'reviewed' }, args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state } })
  const unsure = await run({
    reviews: { findings: [{ ...related, verdict: 'invalid', related: null }], replies: [{ commentId: 5, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, verdict: 'unknown', reason: 'cannot tell' }] },
    args: { maxCycles: 5, yieldAfterCycle: true, state: held.result.state },
  })
  assert.equal(unsure.result.state.holds[0][1].against, '1#1', 'a new uncertainty keeps the earlier reference')
  for (const [state, rel] of [[unsure.result.state, null], [held.result.state, '5#1']]) {
    const again = await run({ reviews: { findings: [{ ...related, related: rel }], replies: [], bots: 'reviewed' }, args: { maxCycles: 5, state } })
    assert.equal(again.labels.some(l => l.startsWith('fix:')), false, `related ${rel}`)
    assert.ok(again.logs.some(l => /5#1 held — contradicts the earlier invalid verdict on 1#1/.test(l)), `related ${rel}`)
  }
})

test('a hold on an answered comment is named in every exit that lists what is owed', async () => {
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  const flipped = { findings: [finding()], replies: [], bots: 'reviewed' }
  const yielded = await run({ reviews: flipped, args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state } })
  assert.deepEqual(yielded.result.state.debt, [], 'comment 1 is answered, so it accrues no debt')
  assert.deepEqual(yielded.result.outstanding, [1])
  const spent = await run({ reviews: flipped, args: { maxCycles: 5, state: yielded.result.state } })
  assert.equal(spent.result.reason, 'held-awaiting-caller', 'the challenger cannot settle it, so another cycle cannot either')
  assert.equal(spent.result.cycles, 3, 'stopped at its first cycle, not the ceiling')
  assert.deepEqual(spent.result.outstanding, [1])
  assert.deepEqual(spent.result.held.map(h => [h.findingId, h.commentId]), [['1#1', 1]])
})

test('a finding related to another comment keeps its own debt, and settling one does not settle the other', async () => {
  const { result } = await refutedThen({ findings: [
    invalidFinding({ reason: 'the caller checks it' }),
    finding({ findingId: '5#1', commentId: 5, file: 'src/b.c', related: '1#1', changeReason: 'new evidence: b.c has no caller check' }),
  ], replies: [], bots: 'reviewed' }, { challenge: confirming() })
  assert.deepEqual(result.state.answeredWith.map(([id]) => id), [1, 5], 'comment 1 stays answered by its refutation, comment 5 gets its own note')
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 3, yieldAfterCycle: true },
  })
  const unsettled = await run({
    reviews: { findings: [finding({ findingId: '5#1', commentId: 5, file: 'src/b.c', related: '1#1', changeReason: 'new evidence' })], replies: [], bots: 'reviewed' },
    args: { maxCycles: 3, yieldAfterCycle: true, state: first.result.state }, posting: () => null, challenge: confirming(),
  })
  assert.ok(unsettled.result.state.debt.find(([id]) => id === 5), 'comment 5 owes its note')
  assert.deepEqual(unsettled.result.state.answeredWith.map(([id]) => id), [1], 'comment 1 answered, comment 5 not')
})

test('a valid finding now dismissed goes to the challenger with the earlier verdict, which settles the reversal', async () => {
  const run2 = (challenge) => {
    let cycle = 0
    return run({
      args: { autoPush: true, maxCycles: 2 }, ...(challenge ? { challenge } : {}),
      reviewsPerCycle: () => ++cycle === 1 ? oneValid
        : { findings: [invalidFinding({ changeReason: 'the fix landed differently' })], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    })
  }
  const confirmed = await run2()
  const ch = confirmed.calls.find(c => c.label === 'challenge#2')
  assert.match(ch.prompt, /"earlier":\{"verdict":"valid","reason":"","reviewedSha":"[0-9a-f]{40}"\},"changeReason":"the fix landed differently"/)
  assert.match(ch.prompt, /also says the earlier one no longer holds, and your reason must say why/)
  assert.ok(!confirmed.logs.some(l => /1#1 held/.test(l)), 'a justified reversal is not held')
  const unsure = await run2({ verdicts: [{ id: 0, verdict: 'unknown', reason: 'cannot tell' }] })
  assert.ok(unsure.logs.some(l => /1#1 held — contradicts the earlier valid verdict on 1#1: the challenger could not settle it: cannot tell/.test(l)))
  assert.equal(unsure.result.state.holds[0][1].against, '1#1', 'the hold names the decision it contradicts')
  assert.equal(unsure.labels.filter(l => l.startsWith('replies#')).length, 0)
  let cycle = 0
  const landed = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ++cycle === 1 ? oneValid : { findings: [finding({ verdict: 'stale' })], replies: [], bots: 'reviewed' },
  })
  assert.ok(!landed.logs.some(l => /held/.test(l)), 'valid to stale is a fix landing')
})

test('a challenger overturning a posted dismissal is shown the earlier verdict', async () => {
  // Another dismissal verdict than the posted one is challenged; the same one is not (#393).
  const again = { findings: [invalidFinding({ verdict: 'stale', reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
  const { calls, labels, result } = await refutedThen(again, { challenge: { verdicts: [{ id: 0, verdict: 'valid', reason: 'the ISR path skips the check' }] } })
  assert.match(calls.find(c => c.label.startsWith('challenge#')).prompt, /"earlier":\{"verdict":"invalid","reason":"the caller checks it"/)
  assert.ok(labels.includes('fix:src/a.c'), 'an overturn with evidence, against the earlier verdict it saw, is acted on')
  assert.deepEqual(result.corrections.map(c => c.now), ['the challenger: the ISR path skips the check'], 'the reversal the overturn made is reported')
})

// What harvest.py answers for those candidates: each eligible unless the case says otherwise.
const carrying = (prompt, over = () => ({})) => carryOf(prompt).map(c => ({
  commentId: c.commentId, eligible: true, reason: 'unchanged', commentDigest: c.digest, source: 'coderabbit', ...over(c),
}))
const dismissed = (over = {}) => ({ findings: [invalidFinding({ reason: 'the caller checks it', dependsOn: ['src/caller.c'], ...over })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' })

test('a dismissal answered at its body, with its recorded verdict and nothing owed or held, is not challenged again (#393)', async () => {
  const again = { findings: [invalidFinding({ reason: 'still checked by the caller' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
  const settled = await refutedThen(again)
  assert.equal(settled.labels.some(l => l.startsWith('challenge#')), false, settled.labels.join(' '))
  assert.equal(settled.labels.some(l => l.startsWith('replies#')), false)
  assert.equal(settled.result.pass, true)
  // An edited body, or a new finding beside it, is still challenged.
  const edited = await refutedThen({ ...again, findings: [invalidFinding({ commentDigest: 'd1-edited' })] })
  assert.ok(edited.labels.some(l => l.startsWith('challenge#')))
  const sibling = await refutedThen({ ...again, findings: [...again.findings, invalidFinding({ line: 2 })] })
  assert.deepEqual(JSON.parse(sibling.calls.find(c => c.label.startsWith('challenge#')).prompt.match(/Findings: (\[.*\])\.$/s)[1]).map(x => x.claim + x.line), ['bad2'])
  // So is a reversal of the posted dismissal.
  const flipped = await refutedThen({ findings: [finding({ changeReason: 'new evidence' })], replies: [], bots: 'reviewed' })
  assert.ok(flipped.labels.some(l => l.startsWith('challenge#')))
})

test('a fix landing after its fix note posted is not challenged; a hold on its comment brings the challenge back (#393)', async () => {
  let cycle = 0
  const landed = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ++cycle === 1 ? oneValid : { findings: [finding({ verdict: 'stale' })], replies: [], bots: 'reviewed' },
  })
  assert.ok(landed.labels.includes('resolve#1'), 'the fix note posted in cycle 1')
  assert.equal(landed.labels.some(l => l === 'challenge#2'), false, landed.labels.join(' '))
  // A sibling held on the same answered comment, omitted from the harvest, keeps its siblings challenged.
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  const held = await run({ reviews: { findings: [finding(), invalidFinding({ line: 2 })], replies: [], bots: 'reviewed' }, args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state } })
  assert.deepEqual(held.result.state.holds.map(([id]) => id), ['1#1'])
  const after = await run({ reviews: { findings: [invalidFinding({ line: 2 })], replies: [], bots: 'reviewed' }, args: { maxCycles: 5, state: held.result.state } })
  assert.ok(after.labels.some(l => l.startsWith('challenge#')), after.labels.join(' '))
  assert.deepEqual(carryOf(after.calls.find(c => c.label.startsWith('reviews#')).prompt), [], 'nor is the held comment carried')
})

test('a settled comment harvest.py finds unchanged is carried: not judged, challenged or answered again (#393)', async () => {
  const first = await run({ reviews: dismissed(), args: { maxCycles: 5, yieldAfterCycle: true } })
  const [[, d]] = first.result.state.decisions
  assert.deepEqual(d.paths, ['src/a.c', 'src/caller.c'], 'the cited file and what the verdict rests on')
  let prompt = null
  const again = await run({
    reviewsPerCycle: (p) => { prompt = p; return { findings: [], replies: [], bots: 'reviewed', carry: carrying(p) } },
    args: { maxCycles: 5, state: first.result.state },
  })
  assert.deepEqual(carryOf(prompt), [{ commentId: 1, digest: 'd1', judgedSha: d.reviewedSha, paths: ['src/a.c', 'src/caller.c'] }])
  assert.equal(again.labels.some(l => /^(challenge|replies)#/.test(l)), false, again.labels.join(' '))
  assert.ok(again.logs.some(l => /1 comment\(s\) unchanged since their findings settled — carried, not judged again/.test(l)), again.logs.join('\n'))
  assert.equal(again.result.pass, true)
  const [[id, kept]] = again.result.state.decisions
  assert.equal(id, '1#1')
  assert.deepEqual([kept.reviewedSha, kept.paths, kept.verdict], [d.reviewedSha, d.paths, 'invalid'], 'a carried verdict keeps where it was judged')
  // Ineligible: judged as reported, the decision taking the fresh head and paths.
  const fresh = await run({
    reviewsPerCycle: (p) => ({ ...dismissed({ dependsOn: [] }), carry: carrying(p, () => ({ eligible: false, reason: 'changed' })) }),
    args: { maxCycles: 5, state: first.result.state },
  })
  assert.equal(fresh.result.state.decisions[0][1].paths, undefined, 'an unbounded fresh verdict keeps no earlier paths')
})

test('a comment carried across our repair push keeps the head its verdict was judged on (#393)', async () => {
  let cycle = 0
  const prompts = []
  const { result, labels } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: (p) => {
      prompts.push(p)
      return ++cycle === 1
        ? { findings: [invalidFinding({ dependsOn: ['src/caller.c'] }), finding({ commentId: 2, file: 'src/b.c', line: 2 })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }
        : { findings: [finding({ commentId: 2, file: 'src/b.c', line: 2, verdict: 'stale' })], replies: [], bots: 'reviewed', carry: carrying(p) }
    },
  })
  assert.ok(labels.includes('push#1-review'), labels.join(' '))
  assert.deepEqual(carryOf(prompts[1]).map(c => [c.commentId, c.judgedSha]), [[1, HEAD]])
  const decided = new Map(result.state.decisions)
  assert.equal(decided.get('1#1').reviewedSha, HEAD, 'carried: judged before the push')
  assert.notEqual(decided.get('2#2').reviewedSha, HEAD, 'judged again after it')
})

test('a quota wait that reuses a report with a carried comment restores it once and keeps its judgment (#393)', async () => {
  const first = await run({ reviews: dismissed(), args: { maxCycles: 5, yieldAfterCycle: true } })
  const [[, d]] = first.result.state.decisions
  let n = 0
  const { result, labels, logs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 5, state: first.result.state }, napClock: true,
    // Fixed records: the stub harvests once per cycle, and a probe (no --carry-file) may ask first.
    reviewsPerCycle: () => ({ ...quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
      carry: [{ commentId: 1, eligible: true, reason: 'unchanged', commentDigest: 'd1', source: 'coderabbit' }] }),
  })
  assert.equal(result.pass, true, `${result.reason} ${result.detail}`)
  assert.ok(labels.some(l => l.startsWith('reviews:probe#')), labels.join(' '))
  assert.ok(logs.some(l => /probe — CodeRabbit still rate-limited and nothing new on the head/.test(l)), logs.join('\n'))
  assert.equal(logs.filter(l => /unchanged since their findings settled — carried/.test(l)).length, labels.filter(l => l.startsWith('reviews:harvest#')).length,
    'restored once per full harvest, never from the probe\'s reused report')
  assert.equal(labels.some(l => /^(challenge|replies)#/.test(l)), false, labels.join(' '))
  assert.deepEqual(result.state.decisions.map(([id, x]) => [id, x.reviewedSha, x.paths]), [['1#1', d.reviewedSha, d.paths]])
})

test('only a comment whose every finding is an answered dismissal, nothing owed or held, is a carry candidate (#393)', async () => {
  // A valid finding owes a fix: not a candidate.
  let prompts = []
  await run({ reviewsPerCycle: (p) => { prompts.push(p); return oneValid }, args: { maxCycles: 2 } })
  assert.deepEqual(prompts.map(carryOf), [[], []])
  // A dismissal with no bounded paths is a candidate with paths null: harvest.py carries it only on the head it was judged on.
  const unbounded = await run({ reviews: dismissed({ dependsOn: [] }), args: { maxCycles: 5, yieldAfterCycle: true } })
  prompts = []
  await run({ reviewsPerCycle: (p) => { prompts.push(p); return { findings: [], replies: [], bots: 'reviewed', carry: carrying(p) } }, args: { maxCycles: 5, state: unbounded.result.state } })
  assert.equal(carryOf(prompts[0])[0].paths, null)
})

test('a harvest whose carry records are malformed, or carry a comment the validator judged, is unusable (#393, #582)', async () => {
  const first = await run({ reviews: dismissed(), args: { maxCycles: 5, yieldAfterCycle: true } })
  // Malformed records are no line at all: run once more, then the harvest failed.
  for (const [name, carry] of [['not a list', { 1: true }], ['eligible not a boolean', [{ commentId: 1, eligible: 'yes', reason: 'x' }]], ['no id', [{ eligible: false, reason: 'x' }]]]) {
    const { result, labels } = await run({ reviewsPerCycle: () => ({ findings: [], replies: [], bots: 'reviewed', carry }), args: { maxCycles: 5, state: first.result.state } })
    assert.deepEqual([result.reason, labels.some(l => l.startsWith('reviews#'))], ['harvest-failed', false], name)
  }
  const both = await run({ reviewsPerCycle: (p) => ({ ...dismissed(), carry: carrying(p) }), args: { maxCycles: 5, state: first.result.state } })
  assert.match(both.result.detail, /comment 1 is both carried and judged/)
  const replied = await run({ reviewsPerCycle: (p) => ({ findings: [], replies: [{ commentId: 1, body: 'still not so' }], bots: 'reviewed', carry: carrying(p) }), args: { maxCycles: 5, state: first.result.state } })
  assert.match(replied.result.detail, /comment 1 is both carried and judged/)
})

test('thirteen carried comments, several under aliases, are restored from the harvest with no carry returned by the validator (#582)', async () => {
  const ids = Array.from({ length: 13 }, (_, i) => i + 1)
  const first = await run({
    reviews: { findings: ids.map(id => invalidFinding({ commentId: id, file: `src/f${id}.c`, reason: 'the caller checks it', dependsOn: ['src/caller.c'] })),
      replies: ids.map(commentId => ({ commentId, body: 'not so' })), bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  assert.deepEqual(first.result.state.answeredWith.map(([id]) => id), ids)
  // CodeRabbit rewrote every other comment's end: its current digest is new, the one we answered an alias among others.
  const now = (c) => c.commentId % 2 ? { commentDigest: `${c.digest}-now`, commentAliases: [`${c.digest}-x`, c.digest, `${c.digest}-y`] } : {}
  const again = await run({
    reviewsPerCycle: (p) => ({ findings: [], replies: [], bots: 'reviewed', carry: carrying(p, now) }),
    args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state }, keepEmit: true,
  })
  try {
    assert.equal(again.result.pass, true, `${again.result.reason} ${again.result.detail}`)
    assert.deepEqual(carryOf(harvestCall(again.calls).prompt).map(c => c.commentId), ids, 'every answered dismissal is a candidate')
    const validator = again.calls.find(c => c.label.startsWith('reviews#'))
    assert.equal(validator.prompt.includes('--carry'), false, 'the validator runs no harvest')
    const reading = JSON.parse(readFileSync(readingOf(validator.prompt), 'utf8'))
    assert.deepEqual(reading.carry.map(c => c.commentId), ids, 'it is handed the harvest the workflow read')
    assert.equal('seal' in reading, false)
    assert.ok(again.logs.some(l => /13 comment\(s\) unchanged since their findings settled — carried, not judged again/.test(l)), again.logs.join('\n'))
    assert.equal(again.labels.some(l => /^(challenge|replies|resolve)#/.test(l)), false, again.labels.join(' '))
    const decided = new Map(again.result.state.decisions)
    assert.deepEqual([...decided.keys()], ids.map(id => `${id}#1`))
    for (const id of ids) {
      const was = new Map(first.result.state.decisions).get(`${id}#1`)
      assert.deepEqual([decided.get(`${id}#1`).reviewedSha, decided.get(`${id}#1`).digest], [was.reviewedSha, id % 2 ? `d${id}-now` : `d${id}`], `comment ${id}`)
    }
    assert.deepEqual(again.result.state.answeredWith.map(([id, a]) => [id, a.digest]), ids.map(id => [id, id % 2 ? `d${id}-now` : `d${id}`]))
    // A resume replays the harvest and the validator from the journal and reloads the harvest's line: nothing runs twice.
    const resumed = await run({ resume: again.journal, reviewsPerCycle: () => { throw new Error('harvested again') },
      args: { maxCycles: 5, yieldAfterCycle: true, state: first.result.state } })
    assert.deepEqual(resumed.calls, [])
    assert.deepEqual(resumed.result, again.result)
  } finally { rmSync(again.emitRoot, { recursive: true, force: true }) }
})

test('a carried comment beside an ineligible one and a new one: only the carried is restored, the rest judged as reported (#582)', async () => {
  const two = { findings: [invalidFinding({ dependsOn: ['src/caller.c'] }), invalidFinding({ commentId: 2, file: 'src/b.c', dependsOn: ['src/b.c'] })],
    replies: [{ commentId: 1, body: 'not so' }, { commentId: 2, body: 'nor so' }], bots: 'reviewed' }
  const first = await run({ reviews: two, args: { maxCycles: 5, yieldAfterCycle: true } })
  const was = new Map(first.result.state.decisions)
  const { result, labels, logs } = await run({
    reviewsPerCycle: (p) => ({
      findings: [finding({ commentId: 2, file: 'src/b.c', commentDigest: 'd2-edited', changeReason: 'b.c changed' }), finding({ commentId: 3, file: 'src/c.c' })],
      replies: [], bots: 'reviewed',
      carry: carrying(p).map(c => c.commentId === 2 ? { commentId: 2, eligible: false, reason: 'its body changed' } : c),
    }),
    challenge: confirming(), args: { autoPush: true, maxCycles: 5, yieldAfterCycle: true, state: first.result.state },
  })
  assert.ok(logs.some(l => /1 comment\(s\) unchanged since their findings settled — carried, not judged again/.test(l)), logs.join('\n'))
  const decided = new Map(result.state.decisions)
  assert.equal(decided.get('1#1').reviewedSha, was.get('1#1').reviewedSha, 'carried: kept where it was judged')
  assert.equal(decided.get('2#1').verdict, 'valid', 'the ineligible comment judged again')
  assert.ok(labels.includes('fix:src/b.c') && labels.includes('fix:src/c.c'), labels.join(' '))
  assert.equal(labels.some(l => l.startsWith('replies#')), false, 'the carried comment is not answered again')
})

// A dismissal whose paths a relay retyping them could change: a quote, blanks, non-ASCII.
const ODD_PATHS = { file: "src/it's naïve ✓.c", dependsOn: ['src/a b.h', 'lib/"q".c'] }

test('the carry candidates reach harvest.py staged, every path and sha as decided, never typed into the command (#582)', async () => {
  const first = await run({ reviews: dismissed(ODD_PATHS), args: { maxCycles: 5, yieldAfterCycle: true } })
  const [[, d]] = first.result.state.decisions
  const again = await run({ reviewsPerCycle: (p) => ({ findings: [], replies: [], bots: 'reviewed', carry: carrying(p) }), args: { maxCycles: 5, state: first.result.state } })
  const harvest = harvestCall(again.calls)
  assert.deepEqual(stagedOf(harvest.prompt), [{ commentId: 1, digest: 'd1', judgedSha: d.reviewedSha, paths: [...ODD_PATHS.dependsOn, ODD_PATHS.file].sort() }])
  const cmd = commandOf(harvest.prompt)
  const [, input] = cmd.match(/ stage '([^']+)' [0-9a-f]{8} --from-transcript /)
  assert.ok(cmd.endsWith(` --carry-file '${input}'`), cmd)
  assert.doesNotMatch(cmd, /judgedSha|naïve|--carry /, 'no candidate in the command')
  assert.equal(harvest.model, 'haiku')
  assert.equal(again.result.pass, true, again.logs.join('\n'))
  // A stage that refused its payload ran no harvest: retried, then the harvest failed, the validator never dispatched.
  const why = "facts.py stage: the payload for 'x.in' is not the JSON its digest names"
  const refused = await run({ stageError: (l) => l.startsWith('reviews:harvest#') && why, args: { maxCycles: 5, state: first.result.state } })
  assert.deepEqual([refused.result.reason, refused.result.detail], ['harvest-failed', why])
  assert.equal(refused.labels.some(l => l.startsWith('reviews#')), false)
})

shellTest('staged carry candidates reach harvest.py byte for byte from the relay transcript; an altered payload runs no harvest (#582)', async (sh) => {
  const tmp = mkdtempSync(join(tmpdir(), 'pr-babysit-exec-'))
  const roots = []
  try {
    const args = { maxCycles: 5, yieldAfterCycle: true, python: hostPython(), ...shellArgs(sh) }
    const first = await run({ reviews: dismissed(ODD_PATHS), args })
    const ran = await run({ keepEmit: true, reviewsPerCycle: (p) => ({ findings: [], replies: [], bots: 'reviewed', carry: carrying(p) }), args: { ...args, state: first.result.state } })
    roots.push(ran.emitRoot)
    // harvest.py stands in as a copy of its --carry-file; the stage is the real facts.py's.
    const scripts = join(tmp, 'skills', 'pr-babysit', 'scripts')
    mkdirSync(scripts, { recursive: true })
    writeFileSync(join(scripts, 'harvest.py'), 'import os, shutil, sys\nshutil.copy(sys.argv[sys.argv.index("--carry-file") + 1], os.environ["GOT"])\n')
    cpSync(fileURLToPath(new URL('../lib', import.meta.url)), join(tmp, 'lib'), { recursive: true })
    cpSync(fileURLToPath(new URL('../skills/pr-babysit/scripts/facts.py', import.meta.url)), join(scripts, 'facts.py'))
    const harvest = harvestCall(ran.calls)
    const sent = stagedOf(harvest.prompt)
    const got = join(tmp, 'got.json')
    const cmd = commandOf(harvest.prompt)
    const done = runCommand(cmd, tmp, join(tmp, 'h.js'), { GOT: got, ...transcript(join(tmp, 'config'), harvest.prompt) }, sh)
    assert.equal(done.status, 0, done.stderr)
    assert.equal(readFileSync(got, 'utf8'), JSON.stringify(sent), 'the candidates as the workflow decided them, byte for byte')
    assert.deepEqual(JSON.parse(readFileSync(got, 'utf8'))[0].paths, [...ODD_PATHS.dependsOn, ODD_PATHS.file].sort())
    const b64 = PAYLOAD_LINE.exec(harvest.prompt)[3]
    corrupted(b64, JSON.stringify(sent)).forEach((bad, i) => {
      rmSync(got, { force: true })
      // The first as a resume meets it: an earlier attempt's script claimed its file and left it empty.
      if (i === 0) writeFileSync(join(tmp, `bad-${i}.js`), '')
      const refused = runCommand(cmd, tmp, join(tmp, `bad-${i}.js`), { GOT: got, ...transcript(join(tmp, `bad-${i}`), harvest.prompt.replace(b64, bad)) }, sh)
      assert.notEqual(refused.status, 0)
      assert.equal(existsSync(got), false, 'harvest.py never ran')
      const line = readFileSync(join(tmp, `bad-${i}.js.stage.js`), 'utf8')
      assert.match(line, /facts\.py stage: the payload for .* is not/)
      assert.match(line, i === 0 ? /,"claimed":true\}/ : /,"claimed":false\}/, 'it says whether the script\'s file was claimed')
    })
  } finally {
    rmSync(tmp, { recursive: true, force: true })
    for (const r of roots) if (r) rmSync(r, { recursive: true, force: true })
  }
})

test('a harvest too large for a prompt or a data module goes to the validator as its reading file (#582)', async () => {
  // Nine 60,000-character bodies: one module of them passes the runtime's limit on a Workflow script file.
  const comments = Array.from({ length: 9 }, (_, i) => ({ kind: 'review', commentId: 10 + i, source: 'coderabbit', body: `${i} ${'x'.repeat(60000)}`, digest: `d${10 + i}` }))
  const reviews = { findings: [finding({ commentId: 10 })], replies: [], bots: 'reviewed', comments }
  const { result, labels, calls, loads, logs, emitRoot } = await run({ reviews, args: { maxCycles: 1 }, keepEmit: true })
  try {
    assert.notEqual(result.reason, 'harvest-failed', logs.join('\n'))
    assert.ok(labels.includes('reviews#1') && labels.includes('fix:src/a.c'), labels.join(' '))
    // The line keeps the index: far under the runtime's limit on a Workflow script file.
    const [module] = loads.filter(f => /reviews_harvest_1\.1\.[0-9a-f]+\.js$/.test(f))
    assert.ok(statSync(module).size < SCRIPT_FILE_MAX / 50, `${statSync(module).size} bytes`)
    const { seal, index, readingSha256, ...line } = lineOf(module)
    assert.deepEqual(index, comments.map(({ commentId, digest, source }) => ({ commentId, digest, source })))
    // The validator is handed the file, never a body; the file is the whole reading the line indexes.
    const validator = calls.find(c => c.label === 'reviews#1')
    assert.ok(validator.prompt.length < 4000 && !validator.prompt.includes('x'.repeat(100)), 'no comment body in the prompt')
    assert.equal(readingOf(validator.prompt), `${module}.reading.json`)
    const bytes = readFileSync(`${module}.reading.json`)
    assert.equal(createHash('sha256').update(bytes).digest('hex'), readingSha256)
    assert.deepEqual(JSON.parse(bytes), { ...line, comments })
  } finally { rmSync(emitRoot, { recursive: true, force: true }) }
})

test('a validator that could not read the harvest file, or judged a comment it does not hold, settles nothing (#582)', async () => {
  const gone = await run({ reviews: oneValid, readingFile: (path) => rmSync(path), args: { maxCycles: 1 } })
  assert.equal(gone.result.reason, 'review-report-unusable')
  assert.match(gone.result.detail, /^the validator answered fingerprint "", not the one in .*\.reading\.json: it did not read the harvest$/)
  assert.equal(gone.labels.some(l => l.startsWith('fix:')), false)
  // A finding or reply naming a comment the harvest does not hold is refused before anything acts on it.
  const comments = [{ commentId: 1, digest: 'd1', source: 'coderabbit' }]
  for (const [name, over] of [['finding', { findings: [finding({ commentId: 2 })] }], ['reply', { findings: [], replies: [{ commentId: 2, body: 'no' }] }]]) {
    const stray = await run({ reviews: { replies: [], bots: 'reviewed', comments, ...over }, args: { maxCycles: 1 } })
    assert.deepEqual([stray.result.reason, stray.result.detail], ['review-report-unusable', 'the validator judged comment 2, which the harvest does not hold'], name)
    assert.equal(stray.labels.some(l => /^(fix:|replies#|resolve#)/.test(l)), false, name)
  }
  // harvest.py that could not write the file printed an error line: run once more, then the harvest failed.
  const unwritable = await run({ reviews: { ...oneValid, harvestError: 'cannot create /e/h.js.reading.json: File exists' }, args: { maxCycles: 1 } })
  assert.deepEqual([unwritable.result.reason, unwritable.result.detail], ['harvest-failed', 'cannot create /e/h.js.reading.json: File exists'])
})

test("a validator that answers only the fingerprint's trailing digest read the harvest; another digest or the prefix did not (#603)", async () => {
  const fingerprint = `coderabbit,greptile,code-scanning|coderabbit,greptile|${'0123456789abcdef'.repeat(2)}`
  const tail = fp => fp.slice(fp.lastIndexOf('|') + 1)
  const digestOnly = await run({ reviews: { ...oneValid, fingerprint }, answerFingerprint: tail, args: { maxCycles: 1 } })
  assert.notEqual(digestOnly.result.reason, 'review-report-unusable', digestOnly.result.detail)
  assert.ok(digestOnly.labels.some(l => l.startsWith('fix:')), digestOnly.labels.join(' '))
  for (const [name, fp, answer] of [
    ['another digest', fingerprint, () => 'f'.repeat(32)], ['the prefix', fingerprint, fp => fp.slice(0, fp.lastIndexOf('|'))],
    ['empty', fingerprint, () => ''], ['another prefix', fingerprint, fp => `x|y|${tail(fp)}`], ['the digest in other text', fingerprint, fp => `foo${tail(fp)}`],
    ['empty, the digest empty too', 'coderabbit|coderabbit|', () => ''],
  ]) {
    const wrong = await run({ reviews: { ...oneValid, fingerprint: fp }, answerFingerprint: answer, args: { maxCycles: 1 } })
    assert.equal(wrong.result.reason, 'review-report-unusable', name)
    assert.match(wrong.result.detail, /: it did not read the harvest$/, name)
    assert.equal(wrong.labels.some(l => l.startsWith('fix:')), false, name)
  }
})

test('a carried comment CodeRabbit rewrote at its end moves our answer to its current digest, never re-answers it (#393)', async () => {
  const first = await run({ reviews: dismissed(), args: { maxCycles: 5, yieldAfterCycle: true } })
  const again = await run({
    reviewsPerCycle: (p) => ({ findings: [], replies: [], bots: 'reviewed', carry: carrying(p, () => ({ commentDigest: 'd1-now', commentAliases: ['d1'] })) }),
    args: { maxCycles: 5, state: first.result.state },
  })
  assert.equal(again.result.pass, true, again.logs.join('\n'))
  assert.deepEqual(again.result.state.answeredWith.map(([id, a]) => [id, a.digest]), [[1, 'd1-now']])
  assert.equal(again.result.state.decisions[0][1].digest, 'd1-now')
  assert.equal(again.labels.some(l => /^(challenge|replies)#/.test(l)), false)
})

test('a challenger verdict with no evidence, or a verdict list with a stray id, settles nothing', async () => {
  const flipped = { findings: [finding({ changeReason: 'new evidence' })], replies: [], bots: 'reviewed' }
  const blank = await refutedThen(flipped, { challenge: () => ({ verdict: 'valid', reason: ' ' }) })
  assert.equal(blank.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(blank.logs.some(l => /1#1 held — .*the challenger gave no evidence/.test(l)))
  const stray = await refutedThen(flipped, { challenge: { verdicts: [{ id: 0, verdict: 'valid', reason: 'real' }, { id: 99, verdict: 'valid', reason: 'real' }] } })
  assert.equal(stray.labels.some(l => l.startsWith('fix:')), false)
  assert.equal(stray.result.reason, 'review-challenger-died')
  assert.ok(stray.logs.some(l => /1#1 held — .*the reversal was not checked/.test(l)))
  const silent = await run({ reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, verdict: 'justified', reason: '' }] }, args: { maxCycles: 1 } })
  assert.equal(silent.labels.some(l => l.startsWith('replies#')), false, 'a dismissal nobody gave evidence for is not posted')
  assert.ok(silent.logs.some(l => /1#1 held — the challenger gave no evidence/.test(l)))
})

test('a dismissal the validator turns valid is checked by the challenger, and its reason alone settles nothing', async () => {
  const flipped = { findings: [finding({ changeReason: 'new evidence: the ISR path skips the check' })], replies: [], bots: 'reviewed' }
  const upheld = await refutedThen(flipped, { challenge: () => ({ verdict: 'justified', reason: 'the caller still checks it' }) })
  assert.equal(upheld.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(upheld.logs.some(l => /1#1 held — contradicts the earlier invalid verdict on 1#1: the challenger upheld the earlier dismissal: the caller still checks it/.test(l)), upheld.logs.join('\n'))
  const ch = upheld.calls.find(c => c.label.startsWith('challenge#'))
  assert.match(ch.prompt, /"verdict":"valid","reason":"","earlier":\{"verdict":"invalid","reason":"the caller checks it","reviewedSha":"[0-9a-f]{40}"\},"changeReason":"new evidence: the ISR path skips the check"/)
  const confirmed = await refutedThen(flipped, { challenge: () => ({ verdict: 'valid', reason: 'the ISR path skips it' }) })
  assert.ok(confirmed.labels.includes('fix:src/a.c'))
  assert.equal(confirmed.result.corrections[0].now, 'the challenger: the ISR path skips it')
  const unexplained = await refutedThen({ findings: [finding()], replies: [], bots: 'reviewed' }, { challenge: () => ({ verdict: 'valid', reason: 'the ISR path skips it' }) })
  assert.ok(unexplained.labels.includes('fix:src/a.c'), 'the challenger settles a reversal the validator left unexplained')
})

test('an unchecked reversal is held before the run stops, and a resume that omits it is still blocked', async () => {
  const first = await run({
    reviews: { findings: [invalidFinding({ reason: 'the caller checks it' })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true },
  })
  const dead = await run({ reviews: { findings: [finding({ changeReason: 'new evidence' })], replies: [], bots: 'reviewed' }, challenge: null, args: { maxCycles: 5, state: first.result.state } })
  assert.equal(dead.result.reason, 'review-challenger-died')
  assert.deepEqual(dead.result.state.holds, [['1#1', { commentId: 1, reason: 'contradicts the earlier invalid verdict on 1#1: the reversal was not checked', against: '1#1' }]])
  assert.equal(dead.result.state.decisions[0][1].verdict, 'invalid', 'the earlier decision is not updated')
  const omitted = await run({ reviews: { findings: [], replies: [], bots: 'reviewed' }, args: { maxCycles: 5, state: dead.result.state } })
  assert.notEqual(omitted.result.pass, true)
  assert.deepEqual(omitted.result.state.holds.map(([id]) => id), ['1#1'])
})

test('an explained flip on a posted refutation is fixed and handed to the caller for a correction, which survives a resume', async () => {
  const flipped = { findings: [finding({ changeReason: 'earlier error: the caller does not check it on the ISR path' })], replies: [], bots: 'reviewed' }
  const { result, labels, logs } = await refutedThen(flipped, { challenge: confirming('the caller does not check it on the ISR path') })
  assert.ok(labels.includes('fix:src/a.c'))
  assert.equal(labels.some(l => l.startsWith('resolve#')), false, 'no correction reply from the run')
  assert.deepEqual(result.corrections, [{
    findingId: '1#1', earlier: { findingId: '1#1', verdict: 'invalid', reason: 'the caller checks it' },
    now: 'the challenger: the caller does not check it on the ISR path',
  }])
  assert.ok(logs.some(l => /1#1 was refuted in a posted reply and is valid now .* handed to the caller for a correction/.test(l)))
  const why = 'our posted refutation of 1#1 is wrong: 1#1 is valid now (the challenger: the caller does not check it on the ISR path)'
  assert.deepEqual(result.handoffs, [{ commentId: 1, commentDigest: 'd1', why }])
  assert.deepEqual(result.rollup.rows[0].reply, { how: 'handed to the caller', replyId: null, settled: false, error: why },
    'the row shows the correction owed, not our earlier refutation as settled')
  assert.notEqual(result.pass, true, 'an uncorrected refutation blocks the green exit')
  const resumed = await resumeAt(result.state, { reviews: { ...flipped, findings: [finding({ verdict: 'stale' })] }, args: { maxCycles: 6 } })
  assert.equal(resumed.result.corrections, undefined, 'reported once')
  assert.deepEqual(resumed.result.handoffs, [{ commentId: 1, commentDigest: 'd1', why }], 'still the caller\'s')
})

test('every correction a comment owes survives a resume that omits its findings', async () => {
  const both = [invalidFinding({ reason: 'the caller checks it' }), invalidFinding({ line: 2, reason: 'the caller checks it' })]
  const first = await run({ reviews: { findings: both, replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }, args: { maxCycles: 4, yieldAfterCycle: true } })
  const flipped = await run({ reviews: { findings: both.map(f => ({ ...f, verdict: 'valid', changeReason: 'earlier error' })), replies: [], bots: 'reviewed' },
    challenge: confirming(), args: { maxCycles: 4, yieldAfterCycle: true, state: first.result.state } })
  assert.deepEqual(flipped.result.corrections.map(c => c.findingId), ['1#1', '1#2'])
  const resumed = await resumeAt(flipped.result.state, { reviews: { findings: [], replies: [], bots: 'reviewed' }, args: { maxCycles: 4 } })
  assert.match(resumed.result.handoffs[0].why, /^our posted refutation of 1#1 is wrong: .*; our posted refutation of 1#2 is wrong: /)
})

test('a correction cancels the SonarCloud marking its refutation still owed, and the caller\'s answer adds none', async () => {
  const scan = { source: 'code-scanning', reason: 'the caller checks it' }
  const items = []
  const waiting = sonarWaiting(items)
  const first = await run({ reviews: { findings: [invalidFinding(scan)], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' }, sonar: waiting, args: { ...YIELD, markSonar: true } })
  assert.equal(first.result.state.answeredWith.find(([id]) => id === 1)[1].sonar, 'not so')
  const flipped = await resumeAt(first.result.state, { reviews: { findings: [finding({ ...scan, changeReason: 'earlier error' })], replies: [], bots: 'reviewed' },
    challenge: confirming(), sonar: waiting, args: { ...YIELD, markSonar: true } })
  assert.deepEqual(flipped.result.state.answeredWith.find(([id]) => id === 1)[1], { how: 'refutation', digest: 'd1' })
  const settlement = { commentId: 1, commentDigest: 'd1', replyId: 900, bodyDigest: 'abcd0123', headSha: flipped.result.state.expectedHead }
  const settled = await resumeAt(flipped.result.state, { reviews: { findings: [finding({ ...scan, verdict: 'stale' })], replies: [], bots: 'reviewed' },
    sonar: waiting, args: { ...YIELD, markSonar: true, replySettlements: [settlement] } })
  assert.deepEqual(settled.result.settlements, [{ commentId: 1, outcome: 'settled', replyId: 900 }])
  assert.deepEqual(settled.result.state.answeredWith.find(([id]) => id === 1)[1], { how: 'byHand', digest: 'd1' })
  assert.deepEqual(items.map(x => x.how), ['refutation'], 'marked only while the refutation stood')
})

// sonar.py answering every item waiting, each collected into items.
const sonarWaiting = (items) => (xs) => { items.push(...xs); return { results: xs.map(x => ({ commentId: x.commentId, issue: `K${x.commentId}`, outcome: 'waiting', detail: 'not analysed yet' })) } }

test('a SonarCloud marking our fix note still owes outlives the caller\'s settlement, under that fix note', async () => {
  // Comment 2: its valid point answered by a fix note whose SonarCloud issue is not marked yet; its dismissal's reply needs repair.
  const st = adoptionState({ reviewers: ['coderabbit', 'code-scanning'], autoRun: ['coderabbit'],
    answeredWith: [[2, { how: 'fixNote', digest: 'd2', sonar: 'Fixed in abc.' }]],
    debt: [[2, { dismissals: ['2#5'], notes: [], digest: 'd2', repair: { replyId: 502, error: 'read-back mismatch on body' } }]] })
  const items = []
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: 'abcd0123', headSha: HEAD }
  const { result } = await run({ args: adoptionArgs(st, { adoptHead: undefined, autoPush: true, markSonar: true, replySettlements: [settlement] }),
    reviews: { findings: [invalidFinding({ source: 'code-scanning', commentId: 2, line: 5 })], replies: [], bots: 'reviewed' },
    sonar: sonarWaiting(items) })
  assert.deepEqual(result.settlements, [{ commentId: 2, outcome: 'settled', replyId: 502 }])
  assert.deepEqual(items.map(x => [x.commentId, x.how, x.commentDigest, x.note]), [[2, 'fixNote', 'd2', 'Fixed in abc.']])
  assert.deepEqual(result.state.answeredWith.find(([id]) => id === 2)[1], { how: 'byHand', digest: 'd2', sonar: 'Fixed in abc.', sonarOf: { how: 'fixNote', digest: 'd2' } })
  assert.deepEqual(result.sonarUnmarked.map(u => [u.commentId, u.how]), [[2, 'fixNote']])
})

test('a settlement that names how makes the caller\'s answer owe its SonarCloud marking, with the reply body as the note', async () => {
  const st = adoptionState({ reviewers: ['coderabbit', 'code-scanning'], autoRun: ['coderabbit'],
    answeredWith: [[2, { how: 'fixNote', digest: 'd2' }]],
    debt: [[2, { dismissals: ['2#5'], notes: [], digest: 'd2', repair: { replyId: 502, error: 'read-back mismatch on body' } }]] })
  const items = []
  const note = 'Fixed in abc: the bound is checked first.'
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a(note), headSha: HEAD, sonar: { how: 'fixNote', note } }
  const launch = (s) => run({ args: adoptionArgs(st, { adoptHead: undefined, autoPush: true, markSonar: true, replySettlements: [s] }),
    reviews: { findings: [invalidFinding({ source: 'code-scanning', commentId: 2, line: 5 })], replies: [], bots: 'reviewed' },
    sonar: sonarWaiting(items) })
  const { result } = await launch(settlement)
  assert.deepEqual(result.settlements, [{ commentId: 2, outcome: 'settled', replyId: 502 }])
  assert.deepEqual(items.map(x => [x.commentId, x.how, x.commentDigest, x.note]), [[2, 'fixNote', 'd2', note]])
  assert.deepEqual(result.state.answeredWith.find(([id]) => id === 2)[1], { how: 'byHand', digest: 'd2', sonar: note, sonarOf: { how: 'fixNote', digest: 'd2' } })
  for (const sonar of [{ how: 'fixNote', note: 'another body' }, { how: 'deferral', note }]) {
    await assert.rejects(launch({ ...settlement, sonar }), /replySettlements must be/, JSON.stringify(sonar))
  }
  await assert.rejects(launch({ ...settlement, bodyDigest: fnv1a(' '), sonar: { how: 'refutation', note: ' ' } }), /replySettlements must be/, 'a blank note')
})

test('a challenger that cannot settle a dismissal neither posts it nor fixes the finding', async () => {
  const { result, labels, logs } = await run({
    args: { maxCycles: 1 },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, verdict: 'unknown', reason: 'the ISR path is not visible from here' }] },
  })
  assert.equal(labels.some(l => /^(replies#|fix:)/.test(l)), false)
  assert.ok(logs.some(l => /1#1 held — the challenger could not settle it: the ISR path/.test(l)))
  assert.deepEqual(result.state.debt.find(([id]) => id === 1)[1].dismissals, ['1#1'])
  assert.equal(result.state.decisions.length, 0, 'a held verdict is not recorded as a decision')
})

test('the challenger is asked for three verdicts', async () => {
  const { calls } = await run({ reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' } })
  const ch = calls.find(c => c.label === 'challenge#1')
  assert.match(ch.prompt, /'justified' when it really is invalid or already fixed/)
  assert.match(ch.prompt, /'unknown' when you cannot establish either/)
  assert.deepEqual(ch.schema.properties.verdicts.items.properties.verdict.enum, ['justified', 'valid', 'unknown'])
})

// [case, the receipts reply.py returned, the repair kept, a log line]. A receipt the workflow cannot trust pays nothing and
// retires nothing: the comment stays owed. Only reply.py's exact absence shape (kind none, no POST, no reply) retires a debt;
// a receipt that names a reply it cannot vouch for keeps that reply as the repair, so nothing is posted over it.
test('an untrusted or contradictory reply receipt settles nothing', async () => {
  const CONTRADICTORY = { replyId: 502, error: 'contradictory receipt' }
  for (const [name, receipts, repair, line] of [
    // The posting agent transcribed the manifest wrong, or answered with some other reply's receipt.
    ['a different body', (rs) => rs.map(r => ({ ...r, digest: fnv1a('@/tmp/body.txt') })), { replyId: 502, error: 'receipt for a different body' }, /receipt for comment 2 is for a different body/],
    ['a mismatch, then a success', (rs) => [{ ...rs[0], verified: false, error: 'read-back mismatch on body' }, rs[0]], { replyId: 502, error: 'contradictory receipts' }],
    ['success without a reply id', (rs) => rs.map(r => ({ ...r, kind: 'issue', replyId: null, resolved: null })), undefined],
    // A failed lookup or a receipt for another body proves nothing about whether the comment exists.
    ['a lookup that failed', (rs) => rs.map(r => ({ ...r, kind: null, sent: false, replyId: null, verified: false, error: 'HTTP 502' })), undefined],
    ['none for another body', (rs) => rs.map(r => ({ ...r, kind: 'none', sent: false, replyId: null, verified: false, digest: 'deadbeef', error: 'not on PR' })), undefined],
    ['two none receipts', (rs) => rs.flatMap(r => [r, r].map(x => ({ ...x, kind: 'none', sent: false, replyId: null, verified: false }))), undefined],
    ['none with a read-back mismatch', (rs) => rs.map(r => ({ ...r, kind: 'none', verified: false, resolved: null, error: 'read-back mismatch on body' })), CONTRADICTORY],
    ['none, success-shaped', (rs) => rs.map(r => ({ ...r, kind: 'none' })), CONTRADICTORY],
    ['none, sent, with no reply', (rs) => rs.map(r => ({ ...r, kind: 'none', replyId: null, posted: false, verified: false, resolved: null })), undefined],
  ]) {
    const { result, logs } = await run({
      reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
      challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] }, receipts,
    })
    assert.equal(result.pass, false, name)
    assert.deepEqual(result.outstanding, [2], name)
    assert.equal(result.rollup.replies, 0, `${name}: an untrusted receipt is no reply`)
    assert.deepEqual(result.state.answeredWith, [], `${name}: nothing was paid`)
    const debt = result.state.debt.find(([id]) => id === 2)
    assert.ok(debt, `${name}: the debt is kept`)
    assert.deepEqual(debt[1].repair, repair, name)
    if (line) assert.ok(logs.some(l => line.test(l)), `${name}: ${logs.join('\n')}`)
  }
})

test('a comment on none of the PR\'s id spaces owes nothing', async () => {
  // Every space searched, nothing found: no reply can ever pay it, so the
  // debt is dropped, not carried through every later cycle. No reply exists,
  // so answeredWith stays empty and the summary says so.
  let cycle = 0
  const validOnce = () => (++cycle === 1 ? oneValid : { findings: [], replies: [], bots: 'reviewed' })
  const { result } = await run({ args: { autoPush: true, maxCycles: 2 }, reviewsPerCycle: validOnce, noTarget: (id) => id === 1 })
  assert.equal(result.pass, true, `nothing is owed (got ${result.reason})`)
  assert.deepEqual(result.state.debt, [])
  assert.deepEqual(result.state.answeredWith, [])
  assert.equal(result.history[0].fixNotePosts.detail, 'not on the PR, nothing owed: 1')
  const refuted = await run({
    args: { autoPush: true },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    noTarget: (id) => id === 2,
  })
  assert.equal(refuted.result.pass, true, 'a refutation with no target owes nothing either')
  assert.deepEqual(refuted.result.state.debt, [])
  assert.match(rowsOf(summaries(refuted.logs)[0])[0].join('|'), /refuted, no reply: comment is not on the PR/)
})

test('a refutation paid before a later step threw stays paid in the failed cycle', async () => {
  // The refutation is posted before the fix is published. When a later step
  // then throws, the cycle is reported as thrown, but the ledger already
  // moved: the comment is answered and its receipt is in the cycle's history.
  const { result } = await run({
    args: { autoPush: true },
    reviews: { findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    throwOnLog: /^cycle 1: review-lane push superseded the CI run/,
  })
  assert.equal(result.reason, 'cycle-threw')
  assert.match(result.history[0].error, /^cycle threw: injected at: cycle 1: review-lane push superseded/)
  assert.equal(result.history[0].refutedPosts.pass, true)
  assert.deepEqual(result.state.answeredWith.map(([id, a]) => [id, a.how]), [[2, 'refutation'], [1, 'fixNote']])
  assert.equal(result.state.debt.some(([id]) => id === 2), false)
})

test('a refutation paid before a later step failed stays paid in the failed cycle', async () => {
  // The refutation is posted before the fix is published. When a later step
  // then fails (a recheck line off its schema, whose staged list is not a list),
  // the publication fails, but the ledger already moved: the comment is answered
  // and its receipt is in the cycle's history.
  const { result, logs } = await run({
    args: { autoPush: true },
    reviews: { findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    recheck: { staged: null },
  })
  assert.ok(logs.includes("recheck#1-review: the script's line is off its schema — line.staged is null"), logs.join('\n'))
  assert.equal(result.history[0].reviewPushFailed.detail, 'recheck agent died')
  assert.equal(result.history[0].refutedPosts.pass, true)
  assert.deepEqual(result.state.answeredWith.map(([id, a]) => [id, a.how]), [[2, 'refutation']])
  assert.equal(result.state.debt.some(([id]) => id === 2), false)
})

test('a retired comment harvested again owes again', async () => {
  // Retirement is per cycle: the id was on no space this cycle. A later harvest
  // that reports it anew, without a draft, opens a fresh obligation, and the
  // summary calls it pending rather than retired.
  let cycle = 0
  const { result, logs } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => ({
      findings: [invalidFinding({ commentId: 2, line: 4 })],
      replies: ++cycle === 1 ? [{ commentId: 2, body: 'not so' }] : [], bots: cycle > 1 ? 'reviewed' : 'pending',
    }),
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    noTarget: (id) => cycle === 1 && id === 2,
  })
  assert.equal(result.reason, 'deferred-replies-unresolved')
  assert.deepEqual(result.outstanding, [2])
  assert.match(rowsOf(summaries(logs)[0])[0].join('|'), /no reply: comment is not on the PR/)
  assert.match(rowsOf(summaries(logs)[1])[0].join('|'), /refuted, reply pending/)
})

test('a verified review-body receipt pays like an issue comment', async () => {
  let cycle = 0
  const validOnce = () => (++cycle === 1 ? oneValid : { findings: [], replies: [], bots: 'reviewed' })
  const { result } = await run({ args: { autoPush: true, maxCycles: 2 }, reviewsPerCycle: validOnce, reviewBody: (id) => id === 1 })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(result.state.answeredWith.map(([id, a]) => [id, a.how]), [[1, 'fixNote']])
  assert.equal(result.state.answeredWith[0][1].sha, result.history[0].reviewPush.sha, 'the repair it cites is kept for a later rewrite (#361)')
  assert.equal(result.history[0].fixNotePosts.detail, 'posted and read back')
})

test('an unavailable read-back is retried, not repaired', async () => {
  let cycle = 0
  const { result, calls } = await run({
    args: { autoPush: true, maxCycles: 2 },
    unreadable: (id) => cycle === 1 && id === 2,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
    },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(result.pass, true, `the retry settles it (got ${result.reason})`)
  assert.equal(calls.filter(c => c.label.startsWith('replies#')).length, 2)
  assert.equal(result.history[0].refutedPosts.pass, false)
  assert.equal(result.history[0].refutedPosts.receipts[0].verified, null)
})

test('a receipt reply.py prints without its null members still settles: the workflow reads them null', async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const bare = await run({ reviews, garble: (l, a) => l === 'replies#1' ? sealLine({ receipts: a.receipts.map(r => Object.fromEntries(Object.entries(r).filter(([, v]) => v !== null))) }) : a })
  assert.deepEqual(bare.labels.filter(l => l.startsWith('replies#')), ['replies#1'])
  assert.equal(bare.result.pass, true, bare.result.reason)
})

test('a retry offers the body first posted, not the redraft', async () => {
  // A lost receipt or a failed resolve leaves a reply on the thread. The script
  // reuses only an identical body, so the next cycle must hand it the same text
  // even when the validator drafted new words.
  let cycle = 0
  const { result, calls, logs } = await run({
    args: { autoPush: true, maxCycles: 2 },
    posting: (label) => cycle === 1 && label.startsWith('replies#') ? null : true,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: cycle === 1 ? 'first wording' : 'second wording' }], bots: 'reviewed' }
    },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(result.pass, true, `settled on the next cycle (got ${result.reason})`)
  const bodies = calls.filter(c => c.label.startsWith('replies#')).map(c => [c.label, manifestOf(calls, c.label)[0].body])
  assert.deepEqual(bodies, [['replies#1', 'first wording'], ['replies#1.replay', 'first wording'], ['replies#2', 'first wording']])
  assert.ok(logs.some(l => /comment 2 keeps the body already offered/.test(l)), logs.join('\n'))
  assert.equal(result.state.debt.length, 0, 'paid debt carries no attempt')
})

test('any failed attempt keeps the offered body: no receipt proves nothing landed', async () => {
  for (const [name, hook] of [['clean failure', 'dropDoneIds'], ['lost response', 'lost']]) {
    let cycle = 0
    const { result, calls } = await run({
      args: { autoPush: true, maxCycles: 2 },
      [hook]: () => cycle === 1,
      reviewsPerCycle: () => {
        cycle++
        return { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: cycle === 1 ? 'first wording' : 'second wording' }], bots: 'reviewed' }
      },
      challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
    })
    assert.equal(result.pass, true, name)
    assert.deepEqual(calls.filter(c => c.label.startsWith('replies#')).map(c => manifestOf(calls, c.label)[0].body),
      ['first wording', 'first wording'], name)
  }
})

// reply.py's own refusal text for a body carrying attribution, made before any call.
const attributionRefusal = (text) => {
  const done = spawnSync('python3', ['-X', 'utf8', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); from attribution import refusal; sys.stdout.write(refusal("body", sys.stdin.read()))',
    fileURLToPath(new URL('../lib', import.meta.url))], { input: text, encoding: 'utf8' })
  assert.equal(done.status, 0, done.stderr)
  return done.stdout
}

test('a body reply.py refused for attribution before any call is handed to the caller, never a rate limit or offered again', async () => {
  const signed = 'not so\n\nGenerated with Claude Code after a rate limit'
  const error = attributionRefusal(signed)
  assert.match(error, /rate limit/, 'the refusal quotes the line naming a rate limit')
  assert.equal(attributionRefusal(signed.replace(/\n/g, '\r\n')), error, 'a CRLF body is refused in the same words')
  const refused = { kind: null, replyId: null, sent: false, posted: false, verified: false, resolved: null, error }
  let cycle = 0
  const { result, calls, logs } = await run({
    args: { autoPush: true, maxCycles: 2 },
    receipts: (rs, label) => label === 'replies#1' ? rs.map(r => ({ ...r, ...refused })) : rs,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: cycle === 1 ? signed : 'not so' }], bots: 'reviewed' }
    },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.notEqual(result.reason, 'github-rate-limited', result.reason)
  assert.equal(logs.some(l => /GitHub refused a call for a rate limit/.test(l)), false, logs.join('\n'))
  assert.deepEqual(calls.filter(c => c.label.startsWith('replies#')).map(c => manifestOf(calls, c.label)[0].body), [signed], 'never offered again')
  assert.deepEqual((result.handoffs || []).map(h => [h.commentId, h.why, h.replyId]), [[2, `no reply posted: ${error}`, undefined]])
  // The same text on a receipt that made a call is no refusal: it still names a rate limit, and a repair needs its reply.
  const posted = await run({
    args: { autoPush: true, maxCycles: 2 },
    receipts: (rs, label) => label === 'replies#1' ? rs.map(r => ({ ...r, ...refused, sent: true })) : rs,
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: signed }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(posted.result.reason, 'github-rate-limited', posted.result.reason)
})

test('the offered body survives a restart', async () => {
  const first = await run({
    args: { autoPush: true, maxCycles: 2, yieldAfterCycle: true },
    posting: null,
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'first wording' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.deepEqual(first.result.state.debt.find(([id]) => id === 2)[1].attempt, { body: 'first wording', how: 'refutation', digest: 'd2' })
  const second = await run({
    args: { autoPush: true, maxCycles: 2, state: first.result.state },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'second wording' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(manifestOf(second.calls, 'replies#2')[0].body, 'first wording')
  assert.equal(second.result.pass, true)
})

test('a green PR whose only debt is handed to a human stops at once instead of re-arming', async () => {
  const { result, labels } = await run({ ...heldForRepair({ args: { autoPush: true, maxCycles: 4 } }), challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] } })
  assert.equal(result.reason, 'deferred-replies-unresolved')
  assert.equal(result.cycles, 1)
  assert.equal(labels.includes('reviews#2'), false)
  assert.equal(result.handoffs[0].commentId, 2)
})

test('the drafter is told no length, and a long reply is posted whole', async () => {
  // #3988: a draft with one line over 300 characters was withheld twice and the reply stayed owed.
  const long = `Not so: ${'w '.repeat(100).trim()}\n\n- ${'x'.repeat(400)}`
  const { calls, logs, result } = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: long }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.doesNotMatch(calls.find(c => c.label === 'reviews#1').prompt, /at most \d+ words|over \d+ characters/)
  assert.equal(manifestOf(calls, 'replies#1')[0].body, long)
  assert.ok(!logs.some(l => /over length/.test(l)))
  assert.equal((result.handoffs || []).length, 0)
})

test('a comment settled on the caller\'s reply is left alone while its body stands: nothing fixed, posted or challenged for it', async () => {
  let cycle = 0
  const mixedAt = (digest) => [finding({ commentId: 2, line: 4, commentDigest: digest }), invalidFinding({ commentId: 2, line: 5, commentDigest: digest })]
  const edited = await run({
    args: { autoPush: true, maxCycles: 2 },
    reviewsPerCycle: () => { cycle++; return { findings: mixedAt(`d${cycle}`), replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' } },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(debtOf(edited.result, 2).edited, true)
  assert.deepEqual(edited.result.handoffs.map(h => [h.commentId, h.commentDigest, h.why]), [[2, 'd2', 'edited after its finding ids were carried']])
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 703, bodyDigest: 'abcd0123', headSha: edited.result.state.expectedHead }
  const reviews = { findings: mixedAt('d2'), replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const settled = await resumeAt(edited.result.state, { args: { autoPush: true, maxCycles: 4, replySettlements: [settlement] },
    reviews, challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] } })
  assert.ok(settled.logs.some(l => /comment 2 settled on the caller's reply 703/.test(l)), settled.logs.join('\n'))
  const afterSettle = settled.labels.slice(settled.labels.findIndex(l => /^reuse#/.test(l)))
  assert.equal(afterSettle.some(l => /^(fix|commit|resolve|replies)#/.test(l)), false, afterSettle.join(' '))
  assert.equal(settled.result.handoffs, undefined)
  assert.equal(settled.result.state.answeredWith.find(([id]) => id === 2)[1].how, 'byHand')
  const later = await resumeAt(settled.result.state, { args: { autoPush: true, maxCycles: 6 }, reviews, challenge: { verdicts: [] } })
  assert.ok(later.logs.some(l => /2 finding\(s\) on comment\(s\) 2 left as answered by hand/.test(l)), 'a later launch leaves it to the caller')
  assert.equal(later.labels.some(l => /^(inspect|replies|challenge|fix)[#:]/.test(l)), false, later.labels.join(' '))
})

test('an offered answer the comment outgrew goes to the caller, not a reuse or a repost', async () => {
  // The reply failed to settle, then the reviewer edited the comment: the old
  // body may be on the thread and no longer answers what is asked. Same when
  // the verdict flipped and a fix note is now owed where a refutation was
  // offered. Neither the frozen text nor a fresh one goes out.
  let cycle = 0
  const edited = await run({
    args: { autoPush: true, maxCycles: 2 },
    posting: () => cycle === 1 ? null : true,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [invalidFinding({ commentId: 2, line: 4, commentDigest: `d${cycle}` })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
    },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(edited.result.pass, false)
  assert.deepEqual(edited.labels.filter(l => l.startsWith('replies#')), ['replies#1', 'replies#1.replay'], 'no repost under the edited comment')
  assert.equal(edited.result.state.debt.find(([id]) => id === 2)[1].edited, true)
  assert.match(rowsOf(summaries(edited.logs)[1])[0][3], /HANDED TO THE CALLER: edited after its finding ids/)
  cycle = 0
  const flipped = await run({
    args: { autoPush: true, maxCycles: 2 },
    posting: () => cycle === 1 ? null : true,
    reviewsPerCycle: () => {
      cycle++
      return cycle === 1
        ? { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'no bug exists' }], bots: 'reviewed' }
        : { findings: [finding({ commentId: 2, line: 4, verdict: 'valid', changeReason: 'new evidence: the caller does reach it' })], replies: [], bots: 'reviewed' }
    },
    challenge: confirming(),
  })
  assert.equal(flipped.calls.some(c => c.label.startsWith('resolve#')), false, 'the refutation must not go out as a fix note')
  assert.equal(flipped.result.pass, false)
  assert.match(flipped.result.state.debt.find(([id]) => id === 2)[1].repair.error, /now owes a fixNote/)
})

test('a rejected receipt that names a reply still blocks a repost', async () => {
  let cycle = 0
  const { result, calls } = await run({
    args: { autoPush: true, maxCycles: 1 },
    receipts: (rs) => cycle === 1 ? rs.map(r => ({ ...r, digest: fnv1a('@/tmp/body.txt') })) : rs,
    reviewsPerCycle: () => {
      cycle++
      return { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
    },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(calls.filter(c => c.label.startsWith('replies#')).length, 1, 'a second reply went over the untrusted one')
  assert.deepEqual(result.state.debt.find(([id]) => id === 2)[1].repair, { replyId: 502, error: 'receipt for a different body' })
})

test('a reviews launch runs no CI watcher and still fixes and pushes', async () => {
  const { result, labels, logs } = await run({
    args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 3 },
    reviews: oneValid,
  })
  assert.equal(labels.some(l => l.startsWith('ci#')), false)
  assert.ok(labels.some(l => l.startsWith('push#')), 'the review push went out')
  assert.equal(result.status, 'paused')
  assert.equal(result.observation.lane, 'reviews')
  assert.equal(result.observation.ci, null)
  assert.match(summaries(logs)[0], /CI not observed this launch/)
  assert.equal(result.state.expectedHead, shaFor(1), 'the pushed head is the next expectation')
})

test('a reviews launch with settled bots still declares nothing', async () => {
  const { result, logs } = await run({
    args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 3 },
    reviews: { findings: [], replies: [], bots: 'reviewed' },
  })
  assert.equal(result.status, 'paused')
  assert.ok(logs.some(l => /reviews lane only — CI not observed, no verdict this launch/.test(l)), logs.join('\n'))
})

test('the lane is not part of the state a launch must match', async () => {
  const first = await run({ args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 3 } })
  assert.equal(first.result.state.config.lane, undefined)
  const second = await run({ args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 3, state: first.result.state }, reviews: { findings: [], replies: [], bots: 'reviewed' } })
  assert.equal(second.result.state.cyclesUsed, 2, 'the budget is shared across launches')
  const third = await run({ args: { yieldAfterCycle: true, maxCycles: 3, state: second.result.state }, reviews: { findings: [], replies: [], bots: 'reviewed' } })
  assert.equal(third.result.status, 'complete', `only the both launch completes (got ${third.result.reason})`)
  assert.deepEqual(third.result.history.map(e => [e.cycle, e.lane]), [[2, 'reviews'], [3, 'both']], 'a launch carries only the previous launch\'s last cycle')
  assert.equal(third.result.state.last.lane, 'both')
})

test('debt and the pushed head carry across a lane switch', async () => {
  // reviews pushes and owes a refutation, both pays it and completes.
  const reviews1 = { findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const first = await run({
    args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 4 },
    reviews: reviews1, dropDoneIds: (label) => label.startsWith('replies#'),
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(first.result.state.expectedHead, shaFor(1))
  assert.deepEqual(first.result.outstanding, [2])
  const second = await run({
    args: { yieldAfterCycle: true, maxCycles: 4, state: first.result.state },
    preflight: { head: shaFor(1), prHead: shaFor(1) },
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  })
  assert.equal(second.result.status, 'complete', `the both launch pays and completes (got ${second.result.reason})`)
  assert.equal(second.result.state.debt.length, 0)
})

test('a dry run still runs the fixers it is allowed to run', async () => {
  // Withholding the refutation must not also withhold the local fix work the
  // review lane already promises to leave uncommitted.
  const { calls, result } = await run({
    args: { autoPush: false, maxCycles: 2 },
    reviews: {
      findings: [invalidFinding({ commentId: 1 }), finding({ commentId: 2, verdict: 'valid' })],
      replies: [{ commentId: 1, body: 'no' }],
      bots: 'reviewed',
    },
  })
  assert.ok(calls.some(c => c.label.startsWith('fix:')), 'the dry run skipped the fixer')
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'a dry run must post nothing')
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
})

test('re-overturning a finding does not retire a different dismissal', async () => {
  // B is overturned twice; retiring by count would spend the second on A, never answered.
  let cycle = 0
  const { result } = await run({
    args: { autoPush: true, maxCycles: 5 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) {
        return { findings: [invalidFinding({ commentId: 7 }), invalidFinding({ commentId: 7, line: 9 })],
          replies: [], bots: 'reviewed' }
      }
      if (cycle <= 3) return { findings: [invalidFinding({ commentId: 7, line: 9 })], replies: [], bots: 'reviewed' }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
    challengePerCycle: () => cycle === 1
      ? { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }] }
      : { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
  })
  assert.equal(result.reason, 'deferred-replies-unresolved',
    'a repeated overturn discharged an unrelated dismissal')
  assert.deepEqual(result.outstanding, [7])
})

test('a dry run runs the CI fixer before reporting withheld replies', async () => {
  // The refutation is withheld either way; returning on it before the CI lane
  // would skip fix work the dry run is allowed to do and leave uncommitted.
  const { calls, result } = await run({
    args: { autoPush: false, maxCycles: 2 },
    reviews: { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' },
    ci: {
      status: 'red',
      infraRerun: [],
      realFailures: [{ check: 'build-arm', firstError: 'undefined reference', files: ['src/a.c'], verdict: 'real' }],
    },
  })
  assert.ok(calls.some(c => c.label.startsWith('fix:')), 'the dry run skipped the CI fixer')
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false, 'a dry run must post nothing')
  assert.deepEqual([result.dryRun, result.reason], [true, 'dry-run'])
})

test('a dismissal survives the fix that moves its line', async () => {
  // A returns at a new line after B's fix: a location key would leave A's first key owed forever.
  let cycle = 0
  const A = (over) => invalidFinding({ commentId: 7, findingId: '7#1', line: 10, ...over })
  const { result } = await run({
    args: { autoPush: true, maxCycles: 5 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return { findings: [A(), invalidFinding({ commentId: 7, findingId: '7#2', line: 20 })], replies: [], bots: 'reviewed' }
      if (cycle === 2) return { findings: [invalidFinding({ commentId: 7, findingId: '7#2', line: 20 })], replies: [], bots: 'reviewed' }
      if (cycle === 3) return { findings: [A({ line: 11 })], replies: [], bots: 'reviewed' }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
    challengePerCycle: () => cycle === 1
      ? { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }] }
      : { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
  })
  assert.equal(result.pass, true, `a shifted line stranded a retired dismissal (got ${result.reason})`)
})

test('an edited comment stops the run instead of retiring by a reused id', async () => {
  // Editing a review comment renumbers the positions its ids are built from, so
  // 7#1 can name a different point than the one that debt belongs to.
  let cycle = 0
  const { result, logs } = await run({
    args: { autoPush: true, maxCycles: 4 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'before' })], replies: [], bots: 'reviewed' }
      if (cycle === 2) return { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'after' })], replies: [], bots: 'reviewed' }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
    challengePerCycle: () => cycle === 1
      ? { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] }
      : { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
  })
  assert.ok(logs.some(l => l.includes('comment 7 was edited')), 'the edit must be reported')
  assert.equal(result.reason, 'deferred-replies-unresolved',
    'a reused id retired a dismissal after the comment was edited')
})

test('an edit is recorded before a refused deferral stops the run, and survives the body reverting', async () => {
  const first = await run({ reviews: oneValid, args: { deferrals: [deferral()], maxCycles: 4, yieldAfterCycle: true, autoPush: false } })
  const edited = await run({ reviews: { findings: [finding({ commentDigest: 'edited' })], replies: [], bots: 'reviewed' },
    args: { maxCycles: 4, yieldAfterCycle: true, state: first.result.state } })
  assert.equal(edited.result.reason, 'deferral-refused')
  assert.deepEqual(edited.result.handoffs, [{ commentId: 1, commentDigest: 'edited', why: 'edited after its finding ids were carried' }])
  const reverted = await run({ reviews: oneValid, args: { maxCycles: 4, autoPush: true, state: edited.result.state } })
  assert.equal(reverted.labels.some(l => l.startsWith('defer#')), false)
  assert.notEqual(reverted.result.pass, true)
  assert.deepEqual(reverted.result.handoffs, [{ commentId: 1, commentDigest: 'd1', why: 'edited after its finding ids were carried' }])
})

test('an edited comment goes to the caller: a later refutation does not answer it', async () => {
  // Its ids may name other points now, so neither a retirement nor a reply may rely on them.
  let cycle = 0
  const { calls, result } = await run({
    args: { autoPush: true, maxCycles: 5 },
    reviewsPerCycle: () => {
      cycle++
      if (cycle === 1) return { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'before' })], replies: [], bots: 'reviewed' }
      if (cycle === 2) return { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'after' })], replies: [], bots: 'reviewed' }
      if (cycle === 3) {
        return { findings: [finding({ commentId: 7, findingId: '7#1', commentDigest: 'after', verdict: 'stale' }),
          invalidFinding({ commentId: 7, findingId: '7#2', commentDigest: 'after' })],
        replies: [{ commentId: 7, body: 'still wrong' }], bots: 'reviewed' }
      }
      return { findings: [], replies: [], bots: 'reviewed' }
    },
    challengePerCycle: () => cycle === 2
      ? { verdicts: [{ id: 0, upheld: false, reason: 'real' }] }
      : { verdicts: [{ id: 0, upheld: true, reason: 'stands' }, { id: 1, upheld: true, reason: 'stands' }].slice(0, cycle === 3 ? 2 : 1) },
  })
  assert.equal(calls.some(c => c.label.startsWith('replies#')), false)
  assert.notEqual(result.pass, true)
  assert.deepEqual(result.handoffs, [{ commentId: 7, commentDigest: 'after', why: 'edited after its finding ids were carried' }])
})

test('a harvest that reuses a findingId is rejected', async () => {
  // Two dismissals under one id collapse into a single obligation, so answering
  // one would silently answer both.
  const { result } = await run({
    args: { autoPush: true, maxCycles: 1 },
    reviews: {
      findings: [invalidFinding({ commentId: 7, findingId: '7#1', line: 10 }),
        invalidFinding({ commentId: 7, findingId: '7#1', line: 20 })],
      replies: [], bots: 'reviewed',
    },
  })
  assert.equal(result.reason, 'duplicate-finding-ids')
})

test('every agent that acts on GitHub is told which checkout the PR lives in', async () => {
  // The CI watcher and both comment posters infer the repository from their
  // working directory; pointed at another checkout by checkoutDir, they were
  // acting on the launching repository's same-numbered PR.
  const { calls } = await run({
    reviews: {
      findings: [finding({ commentId: 1 }), invalidFinding({ commentId: 2, line: 4 })],
      replies: [{ commentId: 2, body: 'no' }], bots: 'reviewed',
    },
    args: { checkoutDir: '/srv/other/repo' },
  })
  for (const label of ['ci:collect#1.1', 'reviews#1', 'replies#1', 'resolve#1']) {
    const c = calls.find(c => c.label === label)
    assert.ok(c, `${label} ran in this scenario`)
    assert.match(c.prompt, /\/srv\/other\/repo/, `${label} must name the checkout`)
  }
})

// yielding launches: one cycle per launch, the ledger carried in `state`

// A debt-bearing first launch: one dismissal the validator drafted no reply for,
// so the cycle re-arms instead of passing. Yielding turns that re-arm into a pause.
const owing = { findings: [invalidFinding({ commentId: 5 })], replies: [], bots: 'reviewed' }
const upheld = { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] }

test('a yielding launch runs one cycle, pauses with its state, and takes no backoff', async () => {
  const { result, labels, napPoints } = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true },
    reviews: { findings: [], replies: [], bots: 'pending' },
  })
  assert.equal(result.status, 'paused')
  assert.equal(result.reason, 'yielded')
  assert.equal(labels.filter(l => l.startsWith('reviews#')).length, 1, 'exactly one validator dispatch')
  assert.equal(napPoints.length, 0, 'the caller decides how long to wait')
  assert.equal(result.state.cyclesUsed, 1)
  assert.equal(result.state.maxCycles, 3)
  assert.equal(result.state.expectedHead, HEAD)
  assert.equal(result.observation.reviews.bots[0].state, 'absent')
  assert.equal(result.observation.ci.status, 'green')
})

test('state carries the ledger to the next launch, which re-reports what is owed', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  assert.equal(first.result.status, 'paused')
  assert.deepEqual(first.result.outstanding, [5])
  assert.deepEqual(first.result.state.debt, [[5, { dismissals: ['5#1'], notes: [], digest: 'd5' }]])
  const second = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    reviews: owing, challenge: upheld,
  })
  const prompt = second.calls.find(c => c.label === 'reviews#2').prompt
  assert.ok(prompt.includes('[{"commentId":5,"findingIds":["5#1"]}]'), 'the validator is told which comment still owes an answer, and for which finding')
  assert.equal(second.result.state.cyclesUsed, 2)
  assert.deepEqual(second.result.outstanding, [5], 'an obligation survives the launch boundary')
})

test('a resumed launch still catches an edited comment through the carried digest', async () => {
  const first = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true },
    reviews: { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'before' })], replies: [], bots: 'reviewed' },
    challenge: upheld,
  })
  const second = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    reviews: { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'after' })], replies: [], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: false, reason: 'real' }] },
  })
  assert.ok(second.logs.some(l => l.includes('comment 7 was edited')), 'the edit is seen across launches')
  // The same body must not read as an edit, or every resumed comment would.
  const same = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    reviews: { findings: [invalidFinding({ commentId: 7, findingId: '7#1', commentDigest: 'before' })], replies: [], bots: 'reviewed' },
    challenge: upheld,
  })
  assert.ok(!same.logs.some(l => l.includes('was edited')), 'an unchanged comment is not an edit')
  assert.deepEqual(first.result.state.debt[0][1].digest, 'before', 'the digest travels in the state')
})

test('a resumed launch refuses a checkout that is another PR, even at the expected head', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  const second = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    preflight: { prRepo: 'someone/tinyusb', pushUrls: ['git@github.com:someone/tinyusb.git'] },
    reviews: owing,
  })
  assert.equal(second.result.reason, 'state-mismatch')
  assert.deepEqual(second.labels, ['preflight'])
})

test('the observation names the head the cycle reviewed, not the one it pushed', async () => {
  const { result } = await run({ reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 1, yieldAfterCycle: true } })
  assert.equal(result.observation.reviewedHead, HEAD)
  assert.equal(result.state.expectedHead, shaFor(1), 'the continuation SHA is the pushed commit')
})

test('a state from a failed preflight resumes once the checkout is fixed', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, preflight: { dirty: ['x'] } })
  assert.equal(first.result.reason, 'dirty-start')
  const second = await run({
    args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: JSON.parse(JSON.stringify(first.result.state)) },
    reviews: { findings: [], replies: [], bots: 'pending' },
  })
  assert.equal(second.result.status, 'paused')
  assert.equal(second.result.state.cyclesUsed, 1)
})

test('the cycle budget is cumulative across launches and refuses before any agent runs', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 1, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  assert.equal(first.result.status, 'blocked', 'the last cycle of the budget does not pause')
  assert.equal(first.result.reason, 'deferred-replies-unresolved')
  const second = await run({ args: { autoPush: true, maxCycles: 1, yieldAfterCycle: true, state: first.result.state }, reviews: owing })
  assert.equal(second.result.status, 'blocked')
  assert.equal(second.result.reason, 'budget-exhausted')
  assert.deepEqual(second.labels, [], 'not even the preflight')
  assert.deepEqual(second.result.rollup.cycles, [])
})

test('a resumed launch refuses a head the previous launch did not leave', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  const moved = seal({ ...first.result.state, expectedHead: FOREIGN })
  const second = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: moved }, reviews: owing })
  assert.equal(second.result.reason, 'stale-head')
  assert.equal(second.result.expected, FOREIGN)
  assert.deepEqual(second.labels, ['preflight'])
})

test('state never carries autoPush, and a resumed dry run publishes nothing', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  assert.ok(!JSON.stringify(first.result.state).includes('autoPush'))
  const second = await run({
    args: { autoPush: false, maxCycles: 3, yieldAfterCycle: true, state: first.result.state },
    reviews: oneValid, scope: ['src/a.c'],
  })
  assert.equal(second.result.dryRun, true)
  assert.ok(!second.labels.some(l => /^(commit|push|replies|resolve)#/.test(l)), 'the earlier grant does not carry over')
})

test('a rig-side pause keeps the reply debt', async () => {
  const { result } = await run({
    args: { autoPush: true, maxCycles: 3 },
    reviews: owing, challenge: upheld,
    ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'hil / pico', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }] },
  })
  assert.equal(result.reason, 'ci-red-rig-side')
  assert.deepEqual(result.outstanding, [5], 'the caller sees what is still owed when it decides to stop')
  assert.deepEqual(result.state.debt.map(([id]) => id), [5])
})

test('N cycles over N launches dispatch the validator N times, no more', async () => {
  const pending = { findings: [], replies: [], bots: 'pending' }
  const one = await run({ args: { autoPush: true, maxCycles: 2 }, reviews: pending })
  const a = await run({ args: { autoPush: true, maxCycles: 2, yieldAfterCycle: true }, reviews: pending })
  const b = await run({ args: { autoPush: true, maxCycles: 2, yieldAfterCycle: true, state: a.result.state }, reviews: pending })
  const validators = (labels) => labels.filter(l => l.startsWith('reviews#')).length
  assert.equal(validators(one.labels), 2)
  assert.equal(validators(a.labels) + validators(b.labels), 2)
  assert.equal(b.result.reason, 'reviews-pending')
  assert.equal(b.result.status, 'blocked')
})

test('a state from a run with other arguments, or of another shape, is refused', async () => {
  const first = await run({ args: { autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: owing, challenge: upheld })
  await assert.rejects(run({ args: { maxCycles: 3, reviewers: ['coderabbit', 'copilot'], state: first.result.state } }),
    /different arguments \(reviewers: \["coderabbit"\] vs \["coderabbit","copilot"\]\): \{"pr":3888,/)
  const pinned = adoptionState({ protected: '^test/hil/' })
  await assert.rejects(run({ args: { ...adoptionArgs(pinned), protected: undefined } }),
    (e) => e.message.startsWith(`the state protects ${JSON.stringify([pinned.config.protected])} and this launch gives no protected`),
    'named in the shape the argument takes')
  await assert.rejects(run({ args: { maxCycles: 3, state: seal({ version: 0 }) } }), /not a pr-babysit state/)
})

test('a continuation adds its protected to the state\'s, whatever launch the state is from, and never drops one (#707)', async () => {
  const YIELDS = { autoPush: true, maxCycles: 3, yieldAfterCycle: true }
  const touches = (file) => ({ findings: [finding({ commentId: 77, file })], replies: [], bots: 'reviewed' })
  const withheld = (r) => [r.result.reason, r.labels.some(l => l.startsWith('fix:'))]
  // A state saved before #707 held null or one regex: its seal is over that shape, and it goes on with what it carried.
  for (const [before, after] of [[null, ['^gate\\/']], ['^test\\/hil\\/', ['^test\\/hil\\/', '^gate\\/']]]) {
    const state = adoptionState({ protected: before, maxCycles: 3, answeredWith: [[5, { how: 'refutation', digest: 'd5' }]],
      reviewClock: { sha: HEAD, eventAt: null, since: at(0), triggeredAt: at(0) } })
    const a = await run({ args: { ...YIELDS, protected: '^gate/', state }, reviews: touches('gate/check.py') })
    assert.deepEqual(withheld(a), ['fixes-withheld', false], String(before))
    const { config, cyclesUsed, answeredWith, reviewClock } = a.result.state
    assert.deepEqual([config.protected, cyclesUsed, answeredWith[0], reviewClock.triggeredAt], [after, 2, state.answeredWith[0], at(0)], String(before))
    assert.ok(a.logs.includes('state: this launch adds ["^gate\\\\/"] to its protected paths'), a.logs.join('\n'))
    // Its config, as launch_result.py's `pinned` gives it, passes back; one of its members is enough, the rest are kept.
    for (const given of [config.protected, '^gate/']) {
      const b = await run({ args: { ...YIELDS, protected: given, state: a.result.state }, reviews: touches(before ? 'test/hil/rig.json' : 'gate/x') })
      assert.deepEqual([...withheld(b), b.result.state.config.protected], ['fixes-withheld', false, after], JSON.stringify(given))
    }
    for (const none of [undefined, null, []]) {
      await assert.rejects(run({ args: { ...YIELDS, protected: none, state: a.result.state } }),
        (e) => e.message === `the state protects ${JSON.stringify(after)} and this launch gives no protected: pass that value, alone or with more`)
    }
  }
  assert.deepEqual((await run({ args: YIELDS })).result.state.config.protected, [])
  const none = await run({ args: { ...YIELDS, state: adoptionState({ maxCycles: 3 }) } })
  assert.deepEqual(none.result.state.config.protected, [], 'none on either side goes on with the baseline alone')
  // Each regex keeps its own groups and backreferences.
  const own = await run({ args: { ...YIELDS, protected: ['^(gate)/', '^(a|b)/\\1/'] }, reviews: touches('b/b/x.c') })
  assert.deepEqual(withheld(own), ['fixes-withheld', false])
  for (const bad of [7, '', '(', ['('], [7], [''], {}]) {
    const state = adoptionState({ maxCycles: 3 })
    await assert.rejects(run({ args: { ...YIELDS, protected: '^gate/', state: seal({ ...state, config: { ...state.config, protected: bad } }) } }),
      /the state's config\.protected is not a list of regexes/, JSON.stringify(bad))
  }
  await assert.rejects(run({ args: { ...YIELDS, protected: '^gate/', state: { ...adoptionState({ protected: '^x/', maxCycles: 3 }), config: { ...adoptionState().config, protected: ['^x\\/'] } } } }),
    /state digest mismatch/, 'the seal is checked over the shape the state came in')
})

// adopting an audited local chain without resetting the carried ledger

test('a chain merging the base branch\'s live tip is adopted and pushed while GitHub\'s recorded base is stale (#60)', async () => {
  const state = adoptionState()
  const { result, labels, calls, logs } = await run({
    args: adoptionArgs(state, { autoPush: true }), preflight: { head: ADOPT, prHead: HEAD },
  })
  assert.ok(calls.find(c => c.label === 'adopt:audit').prompt.includes(`--base ${BASE} --tip ${TIP}\``))
  assert.deepEqual(labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'])
  assert.equal(result.history[1].adoption.publication, 'pushed')
  assert.ok(logs.includes(`preflight: master is at ${TIP.slice(0, 7)}, not the base ${BASE.slice(0, 7)} GitHub recorded at the PR's last push; a merge may come from either`), logs.join('\n'))
})

test('adoption publishes before cycle watchers and reviews the adopted head', async () => {
  const state = adoptionState()
  const { result, labels, calls } = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
  })
  assert.deepEqual(labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'])
  assert.ok(labels.indexOf('adopt:push') < labels.indexOf('ci:collect#2.1'), 'publication is confirmed before either watcher')
  assert.ok(labels.indexOf('adopt:push') < labels.indexOf('reviews#2'))
  assert.equal(labels.includes('adopt:readback'), false, 'the push receipt carries the read-back')
  assert.equal(result.history[1].cycle, 2, 'adoption occupies the next carried cycle')
  assert.equal(result.history[1].head, ADOPT)
  assert.equal(result.state.cyclesUsed, 2)
  assert.equal(result.state.expectedHead, ADOPT)
  assert.equal(result.observation.reviewedHead, ADOPT)
  assert.equal(result.history[1].adoption.publication, 'pushed')
  assert.deepEqual(result.history[1].adoption.commits, [ADOPT])
  assert.deepEqual(result.history[1].adoption.paths, ['src/adopted.c'])
  assert.deepEqual(result.observation.actions.adoption, result.history[1].adoption)
  assert.equal(typeof result.history[1].adoption.detail, 'string')
  assert.equal(JSON.stringify(result.state).includes('adoptHead'), false, 'the launch argument is not persisted')
  const audit = calls.find(c => c.label === 'adopt:audit')
  assert.equal(audit.phase, 'Triage')
  assert.ok(audit.prompt.includes(`commits.py chain ${HEAD} ${ADOPT} --published ${HEAD} --base ${BASE} --tip ${TIP}\``), audit.prompt)
  const push = calls.find(c => c.label === 'adopt:push')
  assert.equal(push.phase, 'Push')
  assert.ok(push.prompt.includes(`push.py --remote 'origin' --branch 'claude/foo' --sha ${ADOPT} --push-url 'git@github.com:hathach/tinyusb.git' --open-pr 3888 --pr 3888 --repo 'hathach/tinyusb'\``), push.prompt)
})

test('a lost adoption push receipt gets one fresh agent, which reads the push back', async () => {
  const state = adoptionState()
  const { result, labels } = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
    adoptPush: (label) => label === 'adopt:push' ? null : receiptOf(ADOPT, ADOPT, 'Everything up-to-date'),
  })
  assert.deepEqual(labels.slice(0, 5), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push', 'adopt:push.retry'])
  assert.equal(result.history[1].adoption.publication, 'pushed')
  assert.equal(result.state.pending, null)
})

test('an adoption push whose relay died after push.py wrote its line is read from the file, with no second push', async () => {
  const state = adoptionState()
  const late = await run({ args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD }, lostAnswer: (l) => l === 'adopt:push' })
  assert.deepEqual(late.labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'])
  assert.equal(late.labels.includes('adopt:push.retry'), false)
  assert.equal(late.result.history[1].adoption.publication, 'pushed')
  assert.equal(late.result.state.pending, null)
})

test('an already-published adopted head needs no push even in a dry-run launch', async () => {
  for (const autoPush of [true, false]) {
    const state = adoptionState()
    const { result, labels } = await run({
      args: adoptionArgs(state, { autoPush }), preflight: { head: ADOPT, prHead: ADOPT },
    })
    assert.ok(result.history[1]?.adoption, 'the adopted head must get a receipt in the next cycle')
    assert.equal(result.history[1].adoption.publication, 'already-published', String(autoPush))
    assert.equal(result.state.expectedHead, ADOPT)
    assert.equal(labels.includes('adopt:push'), false)
    assert.ok(labels.includes('ci:collect#2.1') && labels.includes('reviews#2'), 'the normal cycle still runs')
  }
})

test('an unpublished adoption without autoPush is a zero-cycle dry run', async () => {
  const state = adoptionState({
    debt: [[5, { dismissals: ['5#1'], notes: [], digest: 'd5' }]],
  })
  const before = structuredClone(state)
  const { result, labels } = await run({
    args: adoptionArgs(state, { autoPush: false }), preflight: { head: ADOPT, prHead: HEAD },
  })
  assert.equal(result.status, 'blocked')
  assert.equal(result.reason, 'adopt-needs-push')
  assert.equal(result.dryRun, true)
  assert.deepEqual(labels, ['preflight', 'adopt:audit'])
  assert.equal(result.state.cyclesUsed, before.cyclesUsed)
  assert.equal(result.state.expectedHead, HEAD)
  assert.deepEqual(result.state.last, before.last)
  assert.deepEqual(result.state.debt, before.debt)
  assert.deepEqual(state, before, 'the supplied state itself is not mutated')
})

test('adoption accepts a complete two-commit chain and canonicalizes its receipt paths', async () => {
  const state = adoptionState()
  const { result } = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT },
    adoptAudit: chainAudit([ADOPT_MID, ADOPT], ['src/./a.c', 'src/a.c', 'src/b.c']),
  })
  assert.ok(result.history[1]?.adoption, 'the complete audited chain must be adopted')
  assert.deepEqual(result.history[1].adoption.commits, [ADOPT_MID, ADOPT])
  assert.deepEqual(result.history[1].adoption.paths, ['src/a.c', 'src/b.c'])
  assert.equal(result.history[1].adoption.publication, 'already-published')
})

// [case, the audit commits.py returned, reason, the agents run, detail when it is exact, the state's protected pattern].
// A refused adoption publishes nothing and leaves the state's budget and last cycle as they were.
test('an adoption whose audit refuses, errs, reads another range or names a path it may not publish stops without a cycle', async () => {
  const AUDITED = ['preflight', 'adopt:audit']
  const RETRIED = [...AUDITED, 'adopt:audit.retry']
  const range = (from, to, base, tip) => `the audit read ${from}..${to} published at ${HEAD} on base ${base} tip ${tip}, not ${HEAD}..${ADOPT} published at ${HEAD} on base ${BASE} tip ${TIP}`
  const missing = `the PR's base ${TIP} is not in the checkout: fetch it`
  const errored = error => ({ error, from: '', to: '', published: '', base: '', tip: '', commits: [], paths: [], unpublished: [], mergeOnly: [], changes: [], refusal: '' })
  for (const [name, audit, reason, labels, detail, protectedPattern] of [
    ['an attribution refusal', chainAudit([ADOPT], undefined, { refusal: 'commit message carries attribution: Generated by Codex' }), 'adopt-audit-failed', AUDITED,
      'commit message carries attribution: Generated by Codex'],
    ['another start', chainAudit([ADOPT], undefined, { from: ADOPT_MID }), 'adopt-audit-failed', AUDITED, range(ADOPT_MID, ADOPT, BASE, TIP)],
    ['another end', chainAudit([ADOPT_MID]), 'adopt-audit-failed', AUDITED, range(HEAD, ADOPT_MID, BASE, TIP)],
    // A merge vouched for by another base than the PR's is no merge from its base.
    ['another base', chainAudit([ADOPT], undefined, { base: FOREIGN }), 'adopt-audit-failed', AUDITED, range(HEAD, ADOPT, FOREIGN, TIP)],
    ['another base tip', chainAudit([ADOPT], undefined, { tip: FOREIGN }), 'adopt-audit-failed', AUDITED, range(HEAD, ADOPT, BASE, FOREIGN)],
    ['a base the checkout lacks', errored(missing), 'adopt-base-missing', AUDITED],
    ['a chain it cannot read back', errored('git rev-list: fatal: bad revision'), 'adopt-audit-failed', AUDITED, 'the chain could not be read back: git rev-list: fatal: bad revision'],
    ['another error naming a missing base', errored(`${missing} (twice)`), 'adopt-audit-failed', AUDITED],
    ['a refusal naming a missing base', chainAudit([ADOPT], undefined, { refusal: `commit message carries attribution: Co-Authored-By: ${missing}` }), 'adopt-audit-failed', AUDITED],
    ['a dead audit', null, 'adopt-audit-failed', RETRIED],
    ['a thrown audit', new Error('audit exploded'), 'adopt-audit-failed', RETRIED],
    ['an audit omitting required evidence', { from: HEAD, to: ADOPT, commits: [ADOPT], paths: ['src/a.c'] }, 'adopt-audit-failed', RETRIED],
    ...[['a protected modification', ['protected/config.json']], ['a protected deletion', ['protected/deleted.json']],
      ['a rename from protected', ['protected/old.json', 'src/new.json']], ['a rename to protected', ['src/old.json', 'protected/new.json']],
      ['a protected name with a newline, kept whole', ['protected/\nconfig.json']]].map(([n, paths]) => [n, chainAudit([ADOPT], paths), 'adopt-audit-failed', AUDITED, null, '^protected/']),
    ...['../outside.c', '/tmp/absolute.c', 'C:/tmp/absolute.c', 'C:\\tmp\\absolute.c', 'C:tmp\\drive-relative.c', '\\\\host\\share\\unc.c', ' src/leading.c', 'src/trailing.c ']
      .map(path => [`an uncanonicalizable path ${JSON.stringify(path)}`, chainAudit([ADOPT], [path]), 'adopt-audit-failed', AUDITED]),
  ]) {
    const state = adoptionState({ protected: protectedPattern ?? null })
    const { result, labels: ran } = await run({ args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD }, adoptAudit: audit })
    assert.equal(result.reason, reason, name)
    assert.equal(typeof result.detail, 'string', name)
    if (detail) assert.equal(result.detail, detail, name)
    assert.deepEqual(ran, labels, name)
    assert.equal(result.state.cyclesUsed, state.cyclesUsed, name)
    assert.deepEqual(result.state.last, state.last, name)
  }
})

test("an adoptHead equal to the state's expectedHead stops at preflight, naming the state's head", async () => {
  const { result, labels } = await run({ args: adoptionArgs(adoptionState(), { adoptHead: HEAD }) })
  assert.equal(result.reason, 'adopt-audit-failed')
  assert.equal(result.detail, `adoptHead ${HEAD.slice(0, 7)} is the state's expectedHead: launch without it`)
  assert.deepEqual(labels, ['preflight'])
})

// #45: the user's word that the PR history was rewritten re-pins the state to the published head.
const rebaseArgs = (state, over = {}) => adoptionArgs(state, { adoptHead: undefined, rebasedHead: FOREIGN, ...over })

test('a rebased PR head re-pins the state and keeps its budget and obligations, unaudited and unpublished', async () => {
  const state = adoptionState({ cyclesUsed: 2, answeredWith: [[7, { how: 'refutation', digest: 'd7' }]], holds: [['8#1', { commentId: 8, reason: 'r', against: null }]] })
  const stale = await run({ args: rebaseArgs(state, { rebasedHead: undefined }), preflight: { head: FOREIGN, prHead: FOREIGN } })
  assert.equal(stale.result.reason, 'stale-head', 'without the word a rewrite stays a stale head')
  const { result, labels, logs } = await run({ args: rebaseArgs(state), preflight: { head: FOREIGN, prHead: FOREIGN } })
  assert.equal(labels.some(l => l.startsWith('adopt:')), false)
  assert.deepEqual(result.history.at(-1).rebased, { from: HEAD, to: FOREIGN })
  assert.ok(logs.some(l => /re-pinned 0f1e2d3 -> c0ffee1/.test(l)), logs.join('\n'))
  assert.equal(result.state.expectedHead, FOREIGN)
  assert.equal(result.state.cyclesUsed, 3)
  assert.deepEqual(result.state.answeredWith, state.answeredWith)
  assert.ok(result.state.holds.some(([id]) => id === '8#1'), 'a hold is kept until a harvest reconciles it')
})

test('a re-pin hands back each fix note whose cited commit the rewrite replaced, with the commit now carrying its patch (#361)', async () => {
  const [OLD, KEPT, GONE, NEW] = ['1', '2', '3', '4'].map(c => c.repeat(40))
  const state = adoptionState({ answeredWith: [
    [7, { how: 'fixNote', digest: 'd7', sha: OLD }], [8, { how: 'fixNote', digest: 'd8', sha: KEPT }],
    [9, { how: 'fixNote', digest: 'd9', sha: GONE }], [10, { how: 'fixNote', digest: 'd10' }], [11, { how: 'refutation', digest: 'd11' }]] })
  const cited = (shas, head) => ({ head, cited: shas.map(sha => ({ sha, reachable: sha === KEPT, replacement: sha === OLD ? NEW : null })) })
  const { result, calls, logs } = await run({ args: rebaseArgs(state), preflight: { head: FOREIGN, prHead: FOREIGN }, cited })
  assert.match(calls.find(c => c.label === 'rebase:cited').prompt, new RegExp(`commits\\.py cited ${FOREIGN} ${OLD} ${KEPT} ${GONE}\``))
  const rejudged = Object.fromEntries(result.state.debt.filter(([, d]) => d.rejudge).map(([id, d]) => [id, d.rejudge.reason]))
  assert.deepEqual(Object.keys(rejudged).map(Number), [7, 9, 10], logs.join('\n'))
  assert.match(rejudged[7], new RegExp(`cites 1111111, which the rewritten head no longer holds; ${NEW} carries the same patch`))
  assert.match(rejudged[9], /no single commit there carries the same patch/)
  assert.match(rejudged[10], /names no recorded commit \(a state older than #361\)/)
  // An unreadable check hands back every cited note rather than vouch for any.
  const dead = await run({ args: rebaseArgs(state), preflight: { head: FOREIGN, prHead: FOREIGN }, cited: () => null })
  assert.deepEqual(dead.result.state.debt.filter(([, d]) => d.rejudge).map(([id]) => id), [7, 8, 9, 10])
  // Without a rewrite nothing is checked.
  const plain = await run({ args: adoptionArgs(state, { adoptHead: undefined }) })
  assert.equal(plain.labels.includes('rebase:cited'), false)
})

test('a re-pin is refused when the checkout is not the rebased head or a candidate is unpublished', async () => {
  for (const [name, state, preflight] of [
    ['another head', adoptionState(), { head: ADOPT, prHead: ADOPT }],
    ['pending candidate', adoptionState({ pending: { sha: ADOPT, parent: HEAD, lane: 'review', stage: 'push-failed' } }), { head: FOREIGN, prHead: FOREIGN }],
  ]) {
    const { result, labels } = await run({ args: rebaseArgs(state), preflight })
    assert.equal(result.reason, 'rebase-refused', name)
    assert.deepEqual(labels, ['preflight'], name)
    assert.equal(result.state.expectedHead, HEAD, name)
  }
})

test('adoption keeps ordinary preflight refusals ahead of its own checks', async () => {
  const badPush = 'git@evil.example:hathach/tinyusb.git'
  const cases = [
    ['dirty-start', adoptionState(), { head: ADOPT, prHead: FOREIGN, dirty: [' M src/a.c'] }],
    ['wrong-branch', adoptionState(), { head: ADOPT, prHead: FOREIGN, branch: 'main', upstreamBranch: 'main' }],
    ['state-mismatch', adoptionState(), {
      head: ADOPT, prHead: FOREIGN, prRepo: 'someone/tinyusb', pushUrls: ['git@github.com:someone/tinyusb.git'],
    }],
    ['wrong-remote', adoptionState({ pin: { ...STATE_PIN, pushUrls: [badPush] } }), {
      head: ADOPT, prHead: FOREIGN, pushUrls: [badPush], badPushUrl: badPush,
    }],
  ]
  for (const [reason, state, preflight] of cases) {
    const { result, labels } = await run({ args: adoptionArgs(state), preflight })
    assert.equal(result.reason, reason)
    assert.deepEqual(labels, ['preflight'], `${reason}: the audit is later in preflight`)
    assert.equal(result.state.cyclesUsed, state.cyclesUsed)
    assert.deepEqual(result.state.last, state.last)
  }
  for (const preflight of [null]) {
    const state = adoptionState()
    const { result, labels } = await run({ args: adoptionArgs(state), preflight })
    assert.equal(result.reason, 'preflight-died')
    assert.deepEqual(labels, ['preflight', 'preflight.retry'])
  }
  const state = adoptionState()
  const thrown = await run({ args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD }, throwOn: 'preflight' })
  assert.equal(thrown.result.reason, 'preflight-died')
  assert.deepEqual(thrown.labels, ['preflight', 'preflight.retry'])
})

test('adoption refuses a local head other than the candidate and a remote head outside the chain', async () => {
  const mismatch = adoptionState()
  const local = await run({
    args: adoptionArgs(mismatch), preflight: { head: HEAD, prHead: HEAD },
  })
  assert.equal(local.result.reason, 'adopt-head-mismatch')
  assert.equal(local.result.head, HEAD)
  assert.equal(local.result.expected, ADOPT)
  assert.deepEqual(local.labels, ['preflight'])

  const unexpected = adoptionState()
  const remote = await run({
    args: adoptionArgs(unexpected), preflight: { head: ADOPT, prHead: FOREIGN },
  })
  assert.equal(remote.result.reason, 'wrong-head')
  assert.equal(remote.result.head, FOREIGN)
  assert.deepEqual(remote.result.expected, [HEAD, ADOPT])
  assert.deepEqual(remote.labels, ['preflight', 'adopt:audit'], 'only the audit can say which commits the chain holds')
})

// #260: a first launch adopts local commits on the live PR head; the wrong-head stop's own state continues the same way.
test('a launch without a pinned state adopts a local chain whose base is the live PR head', async () => {
  const first = await run({ args: { maxCycles: 4 }, preflight: { head: ADOPT, prHead: HEAD } })
  assert.equal(first.result.reason, 'wrong-head')
  assert.equal(first.result.state.pin, null)
  for (const [name, args] of [['stateless', { maxCycles: 4 }], ["the wrong-head stop's state", { maxCycles: 4, state: first.result.state }]]) {
    const { result, labels, calls } = await run({ args: { ...args, adoptHead: ADOPT, autoPush: true }, preflight: { head: ADOPT, prHead: HEAD } })
    assert.deepEqual(labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'], name)
    assert.ok(calls.find(c => c.label === 'adopt:audit').prompt.includes(`commits.py chain ${HEAD} ${ADOPT} --published ${HEAD} `), name)
    assert.deepEqual(result.history[0].adoption.commits, [ADOPT], name)
    assert.equal(result.history[0].adoption.publication, 'pushed', name)
    assert.equal(result.state.expectedHead, ADOPT, name)
  }
  const dry = await run({ args: { adoptHead: ADOPT, autoPush: false }, preflight: { head: ADOPT, prHead: HEAD } })
  assert.equal(dry.result.reason, 'adopt-needs-push', 'publishing still needs autoPush')
})

test('a launch without a pinned state refuses a diverged chain, a moved PR head and a candidate that is the PR head', async () => {
  // commits.py refuses a chain whose first link does not sit on FROM: a local chain off the PR head, or a PR head pushed since.
  for (const [name, prHead, refusal] of [
    ['diverged', HEAD, `1111111 sits on ${FOREIGN.slice(0, 7)}, not ${HEAD.slice(0, 7)}`],
    ['moved PR head', FOREIGN, `1111111 sits on ${HEAD.slice(0, 7)}, not ${FOREIGN.slice(0, 7)}`],
  ]) {
    const { result, labels } = await run({
      args: { adoptHead: ADOPT, autoPush: true }, preflight: { head: ADOPT, prHead },
      adoptAudit: chainAudit([ADOPT], undefined, { from: prHead, refusal }),
    })
    assert.equal(result.reason, 'adopt-audit-failed', name)
    assert.equal(result.detail, refusal, name)
    assert.deepEqual(labels, ['preflight', 'adopt:audit'], `${name}: nothing pushed`)
    assert.equal(result.state.expectedHead, '', `${name}: no head fabricated`)
  }
  const same = await run({ args: { adoptHead: HEAD, autoPush: true } })
  assert.equal(same.result.reason, 'adopt-audit-failed')
  assert.match(same.result.detail, /is the PR head: launch without it/)
  assert.deepEqual(same.labels, ['preflight'])
  const local = await run({ args: { adoptHead: ADOPT, autoPush: true } })
  assert.equal(local.result.reason, 'adopt-head-mismatch', 'the checkout must be at the candidate')
})

test('a PR head pushed outside the workflow inside the audited chain is adopted up to the candidate', async () => {
  // #3988: 9cf0097 was pushed by hand after a launch, and the state's expectedHead no longer matched.
  const chain = chainAudit([ADOPT_MID, ADOPT], ['src/mid.c', 'src/adopted.c'])
  const pushed = await run({ args: adoptionArgs(adoptionState(), { autoPush: true }), preflight: { head: ADOPT, prHead: ADOPT_MID }, adoptAudit: chain })
  assert.deepEqual(pushed.labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'])
  assert.equal(pushed.result.history[1].adoption.publication, 'pushed')
  assert.equal(pushed.result.state.expectedHead, ADOPT)
  const dry = await run({ args: adoptionArgs(adoptionState(), { autoPush: false }), preflight: { head: ADOPT, prHead: ADOPT_MID }, adoptAudit: chain })
  assert.equal(dry.result.reason, 'adopt-needs-push')
  assert.equal(dry.result.state.expectedHead, HEAD, 'a dry run adopts nothing')
  const done = await run({ args: adoptionArgs(adoptionState(), { autoPush: true }), preflight: { head: ADOPT, prHead: ADOPT }, adoptAudit: chain })
  assert.equal(done.labels.includes('adopt:push'), false)
  assert.equal(done.result.history[1].adoption.publication, 'already-published')
})

test('a protected path the PR already carries is adopted; one this run would publish is refused (#49)', async () => {
  const roster = ['test/hil/tinyusb.json', 'src/a.c']
  const state = adoptionState({ protected: '^test/hil/' })
  const published = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT },
    adoptAudit: chainAudit([ADOPT_MID, ADOPT], roster, { published: ADOPT, unpublished: [] }),
  })
  assert.notEqual(published.result.reason, 'adopt-audit-failed', published.result.detail)
  assert.equal(published.result.history[1].adoption.publication, 'already-published')
  assert.ok(published.calls.find(c => c.label === 'adopt:audit').prompt.includes(`--published ${ADOPT} --base ${BASE} --tip ${TIP}\``))
  const suffix = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT_MID },
    adoptAudit: chainAudit([ADOPT_MID, ADOPT], roster, { unpublished: ['test/hil/tinyusb.json'] }),
  })
  assert.equal(suffix.result.reason, 'adopt-audit-failed')
  assert.match(suffix.result.detail, /protected path\(s\) in the chain: test\/hil\/tinyusb\.json/)
  assert.equal(suffix.labels.includes('adopt:push'), false)
  const elsewhere = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
    adoptAudit: chainAudit([ADOPT_MID, ADOPT], roster, { published: ADOPT, unpublished: [] }),
  })
  assert.equal(elsewhere.result.reason, 'adopt-audit-failed', 'a receipt drawn at another publication boundary is no audit')
  assert.match(elsewhere.result.detail, /published at 1{40} on base .*, not .* published at 0f1e2d3c/)
  assert.equal(elsewhere.labels.includes('adopt:push'), false)
})

test('adoptProtected admits a protected path only a base merge changes, and only the paths it names (#97)', async () => {
  const roster = ['test/hil/local.json', 'test/hil/other.json']
  const state = adoptionState({ protected: '^test/hil/' })
  const audit = (over) => chainAudit([ADOPT], roster, { mergeOnly: roster, ...over })
  const HINT = '; only a base merge changes them, which adoptProtected may permit'
  const REVIEWED = "; adoptReviewedProtected may permit a reviewed commit's change to them, by its full SHA and each path"
  const merged = await run({
    args: adoptionArgs(state, { autoPush: true, adoptProtected: roster }), preflight: { head: ADOPT, prHead: HEAD }, adoptAudit: audit(),
  })
  assert.notEqual(merged.result.reason, 'adopt-audit-failed', merged.result.detail)
  assert.equal(merged.result.history[1].adoption.publication, 'pushed')
  assert.ok(merged.logs.some(l => l.includes('protected path(s) test/hil/local.json, test/hil/other.json, named in adoptProtected')))
  for (const [name, over, args, refused] of [
    ['an unnamed path', {}, { adoptProtected: ['test/hil/local.json'] }, `test/hil/other.json${HINT}`],
    ['an ordinary link touching the path too', { mergeOnly: ['test/hil/other.json'] }, { adoptProtected: roster }, `test/hil/local.json${REVIEWED}`],
    ['no adoptProtected', {}, {}, `test/hil/local.json, test/hil/other.json${HINT}`],
    ['one of two by an ordinary link', { mergeOnly: ['test/hil/other.json'] }, {}, `test/hil/local.json, test/hil/other.json${REVIEWED}`],
  ]) {
    const { result, labels } = await run({ args: adoptionArgs(state, { autoPush: true, ...args }), preflight: { head: ADOPT, prHead: HEAD }, adoptAudit: audit(over) })
    assert.equal(result.reason, 'adopt-audit-failed', name)
    assert.equal(result.detail, `protected path(s) in the chain: ${refused}`, name)
    assert.equal(labels.includes('adopt:push'), false, name)
  }
})

test('adoptReviewedProtected admits a protected change only in the commits it names, each by SHA and path (#186)', async () => {
  const PY = 'skills/cowork/scripts/cowork.py', TEST = 'tests/test_cowork.py'
  const state = adoptionState({ protected: '^(skills/cowork/|tests/test_cowork\\.py$)' })
  const REVIEWED = "; adoptReviewedProtected may permit a reviewed commit's change to them, by its full SHA and each path"
  const adopt = (audit, adoptReviewedProtected, over = {}) => run({
    args: adoptionArgs(state, { autoPush: true, ...(adoptReviewedProtected && { adoptReviewedProtected }) }),
    preflight: { head: ADOPT, prHead: HEAD, ...over }, adoptAudit: audit,
  })
  const one = chainAudit([ADOPT], [PY, TEST, 'src/a.c'])
  const approved = await adopt(one, [{ sha: ADOPT, paths: [PY, TEST] }])
  assert.notEqual(approved.result.reason, 'adopt-audit-failed', approved.result.detail)
  assert.equal(approved.result.history[1].adoption.publication, 'pushed')
  assert.ok(approved.logs.some(l => l.includes(`reviewed change(s) to protected path(s) 1111111 ${PY}, 1111111 ${TEST}, named in adoptReviewedProtected`)))
  // Two commits on one path: approving one approves no other.
  const two = chainAudit([ADOPT_MID, ADOPT], [PY], { changes: [{ sha: ADOPT_MID, paths: [PY] }, { sha: ADOPT, paths: [PY, 'src/a.c'] }] })
  const renamed = chainAudit([ADOPT], ['skills/cowork/old.py', 'skills/cowork/new.py'])
  for (const [name, audit, approval, refused, over] of [
    ['none', one, undefined, `${PY}, ${TEST}`],
    ['another SHA', one, [{ sha: ADOPT_MID, paths: [PY, TEST] }], `${PY}, ${TEST}`],
    ['one path of two', one, [{ sha: ADOPT, paths: [PY] }], TEST],
    ['a path by another spelling', one, [{ sha: ADOPT, paths: [PY, 'tests/test_cowork.PY'] }], TEST],
    ['another commit on the same path', two, [{ sha: ADOPT, paths: [PY] }], PY],
    ['a rename by its new name only', renamed, [{ sha: ADOPT, paths: ['skills/cowork/new.py'] }], 'skills/cowork/old.py'],
    ['adoptProtected for an ordinary commit', one, undefined, `${PY}, ${TEST}`, { adoptProtected: [PY, TEST] }],
  ]) {
    const { result, labels } = await adopt(audit, approval, over)
    assert.equal(result.reason, 'adopt-audit-failed', name)
    assert.equal(result.detail, `protected path(s) in the chain: ${refused}${REVIEWED}`, name)
    assert.equal(labels.includes('adopt:push'), false, name)
  }
  for (const [name, audit, approval, over] of [
    ['each commit on the path', two, [{ sha: ADOPT_MID, paths: [PY] }, { sha: ADOPT, paths: [PY] }]],
    ['both sides of a rename', renamed, [{ sha: ADOPT, paths: ['skills/cowork/new.py', 'skills/cowork/old.py'] }]],
    ['a deletion', chainAudit([ADOPT], [TEST]), [{ sha: ADOPT, paths: [TEST] }]],
    // The PR already carries ADOPT_MID's change (#49): only ADOPT's is unpublished.
    ['a published prefix', chainAudit([ADOPT_MID, ADOPT], [PY], { changes: [{ sha: ADOPT, paths: [PY] }] }), [{ sha: ADOPT, paths: [PY] }], { prHead: ADOPT_MID }],
  ]) {
    const { result } = await adopt(audit, approval, over)
    assert.notEqual(result.reason, 'adopt-audit-failed', `${name}: ${result.detail}`)
    assert.equal(result.history[1].adoption.publication, 'pushed', name)
  }
})

test('adoptReviewedProtected covers a base merge only by its SHA, beside adoptProtected (#186)', async () => {
  const F = 'test/hil/local.json'
  const state = adoptionState({ protected: '^test/hil/' })
  // A base merge resolving F, then an ordinary commit editing it: F is no longer mergeOnly.
  const audit = chainAudit([ADOPT_MID, ADOPT], [F], { changes: [{ sha: ADOPT_MID, paths: [F] }, { sha: ADOPT, paths: [F] }] })
  const adopt = (over) => run({ args: adoptionArgs(state, { autoPush: true, ...over }), preflight: { head: ADOPT, prHead: HEAD }, adoptAudit: audit })
  const partial = await adopt({ adoptProtected: [F], adoptReviewedProtected: [{ sha: ADOPT, paths: [F] }] })
  assert.equal(partial.result.reason, 'adopt-audit-failed', 'adoptProtected waives only a path no ordinary commit changes')
  const both = await adopt({ adoptReviewedProtected: [{ sha: ADOPT_MID, paths: [F] }, { sha: ADOPT, paths: [F] }] })
  assert.notEqual(both.result.reason, 'adopt-audit-failed', both.result.detail)
})

test('adoptReviewedProtected and adoptProtected admit a baseline path as they admit one of the caller\'s regex', async () => {
  const state = adoptionState()
  const F = '.github/workflows/ci.yml'
  const HINT = '; only a base merge changes them, which adoptProtected may permit'
  const REVIEWED = "; adoptReviewedProtected may permit a reviewed commit's change to them, by its full SHA and each path"
  const adopt = (audit, over = {}) => run({ args: adoptionArgs(state, { autoPush: true, ...over }), preflight: { head: ADOPT, prHead: HEAD }, adoptAudit: audit })
  const ordinary = chainAudit([ADOPT], [F, 'src/a.c'])
  const refused = await adopt(ordinary)
  assert.deepEqual([refused.result.reason, refused.result.detail], ['adopt-audit-failed', `protected path(s) in the chain: ${F}${REVIEWED}`])
  const reviewed = await adopt(ordinary, { adoptReviewedProtected: [{ sha: ADOPT, paths: [F] }] })
  assert.equal(reviewed.result.history[1].adoption.publication, 'pushed', reviewed.result.detail)
  const merge = chainAudit([ADOPT], ['CLAUDE.md'], { mergeOnly: ['CLAUDE.md'] })
  const unnamed = await adopt(merge)
  assert.deepEqual([unnamed.result.reason, unnamed.result.detail], ['adopt-audit-failed', `protected path(s) in the chain: CLAUDE.md${HINT}`])
  const named = await adopt(merge, { adoptProtected: ['CLAUDE.md'] })
  assert.equal(named.result.history[1].adoption.publication, 'pushed', named.result.detail)
})

test("a state pinned before the baseline resumes under it, its protected still the caller's regexes alone", async () => {
  const fresh = await fixFor('src/a.c')
  assert.deepEqual(fresh.result.state.config.protected, [], 'the baseline is never recorded as an argument')
  for (const pattern of [null, '^test/hil/']) {
    const state = adoptionState({ protected: pattern })
    const r = await run({ args: adoptionArgs(state, { adoptHead: undefined }), reviews: { findings: [finding({ file: 'sub/CLAUDE.md' })], replies: [], bots: 'reviewed' } })
    assertWithheld(r, 'sub/CLAUDE.md', String(pattern))
    assert.deepEqual(r.result.state.config.protected, pattern ? [state.config.protected] : [], String(pattern))
  }
})

test('an adoption decides an unpublished candidate while the PR still heads the state\'s head', async () => {
  // Live on tinyusb #3988: a push-unknown with no SHA left no way to publish the chain on top.
  for (const pending of [
    { sha: FOREIGN, parent: HEAD, lane: 'review', stage: 'push-failed' },
    { sha: null, parent: HEAD, lane: 'review', stage: 'push-unknown' },
    { sha: ADOPT, parent: HEAD, lane: 'review', stage: 'push-failed' },
    { sha: FOREIGN, parent: HEAD, lane: 'adopt', stage: 'adopt-push-unknown' },
  ]) {
    const state = adoptionState({ pending })
    const { result, labels, logs } = await run({
      args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
    })
    assert.deepEqual(labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'], JSON.stringify(pending))
    assert.ok(logs.some(l => l.includes(`the unpublished candidate (${pending.stage}) is left to this adoption`)), JSON.stringify(pending))
    assert.equal(result.history[1].adoption.publication, 'pushed')
    assert.equal(result.state.pending, null)
    assert.equal(result.state.expectedHead, ADOPT)
  }
})

test('an unpublished candidate blocks any other adoption once the PR has moved, or when this run\'s audit refused it', async () => {
  for (const [pending, prHead] of [
    [{ sha: FOREIGN, parent: HEAD, lane: 'review', stage: 'push-failed' }, ADOPT],
    [{ sha: null, parent: HEAD, lane: 'review', stage: 'push-unknown' }, ADOPT],
    [{ sha: FOREIGN, parent: HEAD, lane: 'adopt', stage: 'adopt-push-unknown' }, ADOPT],
    [{ sha: ADOPT, parent: HEAD, lane: 'review', stage: 'audit-blocked' }, HEAD],
  ]) {
    const state = adoptionState({ pending })
    const { result, labels } = await run({
      args: adoptionArgs(state), preflight: { head: ADOPT, prHead },
    })
    assert.equal(result.reason, 'adopt-pending', JSON.stringify(pending))
    assert.deepEqual(result.pending, pending)
    assert.deepEqual(labels, ['preflight'])
    assert.equal(result.state.cyclesUsed, state.cyclesUsed)
  }
})

test('a successful adoption push with no confirming read-back is unknown', async () => {
  for (const [name, adoptPush, detail] of [
    ['unreadable URL', receiptOf(null, ADOPT, 'pushed'), 'no read-back from git@github.com:hathach/tinyusb.git'],
    ['unreadable PR', receiptOf(ADOPT, null, 'pushed'), 'PR #3888 head unreadable after the push'],
    ['contradictory PR', receiptOf(ADOPT, FOREIGN, 'pushed'), `PR #3888 heads ${FOREIGN.slice(0, 7)} after the push, not ${ADOPT.slice(0, 7)}`],
    ['script error', { error: 'no JSON line', pushed: false, detail: '', heads: [], prState: '' }, 'no JSON line'],
    ['other destination', { ...receiptOf(ADOPT, ADOPT, 'pushed'), heads: [{ url: 'git@evil.example:x.git', head: ADOPT }] }, 'the receipt names git@evil.example:x.git'],
  ]) {
    const state = adoptionState()
    const { result, labels } = await run({
      args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD }, adoptPush,
    })
    assert.equal(result.reason, 'adopt-push-unknown', name)
    assert.equal(result.detail, detail, name)
    assert.equal(result.history[1].adoption.publication, 'unknown')
    assert.equal(result.state.expectedHead, HEAD)
    assert.equal(result.state.cyclesUsed, 2, 'the publication attempt consumes its cycle')
    assert.deepEqual(result.state.pending,
      { sha: ADOPT, parent: HEAD, lane: 'adopt', stage: 'adopt-push-unknown' })
    assert.deepEqual(result.observation.actions.adoption, result.history[1].adoption)
    assert.equal(labels.some(l => l.startsWith('ci#') || l.startsWith('reviews#')), false)
  }
})

test('rejected or dead adoption pushes preserve the ledger and recover without repushing', async () => {
  for (const [name, adoptPush, publication, reason, stage] of [
    ['rejected', receiptOf(HEAD, HEAD, ' ! [rejected] non-fast-forward', false), 'failed', 'adopt-push-failed', 'adopt-push-failed'],
    ['dead', null, 'unknown', 'adopt-push-unknown', 'adopt-push-unknown'],
    ['thrown', new Error('publisher exploded'), 'unknown', 'adopt-push-unknown', 'adopt-push-unknown'],
  ]) {
    const state = adoptionState({
      debt: [[5, { dismissals: ['5#1'], notes: [], digest: 'd5' }]],
      answeredWith: [[6, { how: 'refutation', digest: 'd6' }]],
    })
    const failed = await run({
      args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD }, adoptPush,
    })
    assert.equal(failed.result.reason, reason, name)
    assert.equal(failed.result.history[1].adoption.publication, publication)
    assert.equal(failed.result.state.expectedHead, HEAD)
    assert.equal(failed.result.state.cyclesUsed, 2)
    assert.deepEqual(failed.result.state.pending, { sha: ADOPT, parent: HEAD, lane: 'adopt', stage })
    assert.deepEqual(failed.result.state.debt, state.debt)
    assert.deepEqual(failed.result.state.answeredWith, state.answeredWith)
    assert.equal(failed.labels.some(l => l.startsWith('ci#') || l.startsWith('reviews#')), false)

    const recovered = await run({
      args: adoptionArgs(failed.result.state), preflight: { head: ADOPT, prHead: ADOPT },
    })
    assert.equal(recovered.result.history.at(-1).adoption.publication, 'already-published')
    assert.equal(recovered.result.state.expectedHead, ADOPT)
    assert.equal(recovered.result.state.pending, null)
    assert.deepEqual(recovered.result.state.debt, state.debt)
    assert.deepEqual(recovered.result.state.answeredWith, state.answeredWith)
    assert.equal(recovered.labels.includes('adopt:push'), false, `${name}: recovery must not repush`)
  }
})

// #443: a candidate recorded unpublished whose push landed after all, made by a real failing launch.
const RED_ARM = { status: 'red', infraRerun: [], realFailures: [{ check: 'build / arm', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }] }
const UNPUBLISHED = [['review', 'publication-unknown'], ['review', 'push-failed'], ['review', 'push-held'], ['ci', 'publication-unknown'],
  ['ci', 'push-failed'], ['ci', 'push-held'], ['adopt', 'adopt-push-unknown'], ['adopt', 'adopt-push-failed']]
const unpublished = async (lane, stage) => {
  const failing = stage === 'publication-unknown' ? { throwOn: 'push#' }
    : stage === 'push-held' ? { humans: (label) => label === `humans#1-${lane}` ? [OBJECTION] : [] } : { push: null }
  if (lane === 'review') return (await run({ reviews: oneValid, args: { maxCycles: 4 }, ...failing })).result.state
  if (lane === 'ci') return (await run({ ci: RED_ARM, args: { maxCycles: 4 }, ...failing })).result.state
  const adoptPush = stage === 'adopt-push-unknown' ? null : receiptOf(HEAD, HEAD, ' ! [rejected] non-fast-forward', false)
  return (await run({ args: adoptionArgs(adoptionState()), preflight: { head: ADOPT, prHead: HEAD }, adoptPush })).result.state
}
const resumeArgs = (state, over = {}) => adoptionArgs(state, { adoptHead: undefined, ...over })
const RECONCILED = /^preflight: the (review|ci|adopt) candidate [0-9a-f]{7} on [0-9a-f]{7}, recorded [a-z-]+, is published: PR #3888 heads it/

test('a candidate recorded unpublished that the PR heads exactly is reconciled, and the launch continues from it (#443)', async () => {
  for (const [lane, stage] of UNPUBLISHED) {
    const name = `${lane} ${stage}`
    const state = await unpublished(lane, stage)
    const p = state.pending
    assert.equal(p.stage, stage, name)
    const { result, labels, logs } = await run({ args: resumeArgs(state), preflight: { head: p.sha, prHead: p.sha } })
    assert.ok(result.pass || result.reason === 'yielded', `${name}: ${result.reason}`)
    assert.ok(logs.some(l => RECONCILED.test(l)), `${name}: ${logs.join('\n')}`)
    const evidence = result.history[0]
    const failure = lane === 'adopt' ? { publication: state.last.adoption.publication, detail: state.last.adoption.detail } : state.last[`${lane}PushFailed`]
    assert.deepEqual(evidence.reconciled, { lane, stage, sha: p.sha, parent: p.parent, failure }, name)
    if (lane === 'adopt') {
      assert.equal(evidence.adoption.publication, 'already-published', name)
      assert.match(evidence.adoption.detail, new RegExp(`PR #3888 heads ${p.sha.slice(0, 7)}, read back by a later preflight`), name)
    } else assert.equal(evidence[`${lane}PushFailed`], undefined, `${name}: the failure is retired, kept only as evidence`)
    assert.equal(labels.some(l => /^(push#|adopt:)/.test(l)), false, `${name}: nothing is pushed again`)
    assert.equal(result.history[1].head, p.sha, name)
    assert.equal(result.state.pending, null, name)
    assert.equal(result.state.expectedHead, p.sha, name)
    assert.equal(result.state.cyclesUsed, state.cyclesUsed + 1, name)
  }
})

test('a reconciliation stopped early emits a state the candidate does not come back to, and that state resumes (#443)', async () => {
  const state = await unpublished('review', 'publication-unknown')
  const p = state.pending
  assert.ok(state.debt.length, 'the failed launch owes a fix note')
  // A descendant whose audit agent dies: the launch stops in preflight, after the reconciliation.
  const stopped = await run({ args: resumeArgs(state, { adoptHead: ADOPT }), preflight: { head: ADOPT, prHead: p.sha }, adoptAudit: null })
  assert.equal(stopped.result.reason, 'adopt-audit-failed')
  const st = stopped.result.state
  assert.equal(st.pending, null)
  assert.equal(st.expectedHead, p.sha)
  assert.equal(st.cyclesUsed, state.cyclesUsed)
  assert.deepEqual(st.last.reconciled, { lane: 'review', stage: 'publication-unknown', sha: p.sha, parent: p.parent, failure: state.last.reviewPushFailed })
  assert.equal('reviewPushFailed' in st.last, false)
  for (const k of ['debt', 'answeredWith', 'decisions', 'holds', 'deferrals']) assert.deepEqual(st[k], state[k], `${k} kept, none settled`)
  // The emitted state survives state_transfer.py and a stateRef load whole.
  const line = transferOf(st)
  assert.equal(line.digest, st.digest)
  assert.deepEqual(line.state, st)
  const { state: _, ...rest } = resumeArgs(st)
  const again = await run({
    args: { ...rest, stateRef: { outputFile: '/tmp/tasks/w1.output', digest: st.digest } }, load: st, preflight: { head: p.sha, prHead: p.sha },
  })
  assert.notEqual(again.result.reason, 'stale-head', again.logs.join('\n'))
  assert.equal(again.logs.some(l => RECONCILED.test(l)), false, 'nothing is left to reconcile')
  assert.deepEqual(again.result.history[0].reconciled, st.last.reconciled)
  assert.equal(again.result.state.pending, null)
  assert.equal(again.result.state.expectedHead, p.sha)
  // The checkout must stand at the reconciled head, as at any other.
  const parent = await run({ args: resumeArgs(st), preflight: { head: p.parent, prHead: p.parent } })
  assert.equal(parent.result.reason, 'stale-head')
  assert.equal(parent.result.expected, p.sha)
})

test('a chain on a reconciled candidate is adopted from it (#443)', async () => {
  for (const [lane, stage] of [['review', 'publication-unknown'], ['adopt', 'adopt-push-unknown']]) {
    const state = await unpublished(lane, stage)
    const p = state.pending
    const next = lane === 'adopt' ? ADOPT_MID : ADOPT
    const { result, labels, calls } = await run({ args: resumeArgs(state, { adoptHead: next }), preflight: { head: next, prHead: p.sha } })
    assert.deepEqual(labels.slice(0, 4), ['preflight', 'adopt:audit', 'adopt:humans', 'adopt:push'], lane)
    assert.match(calls.find(c => c.label === 'adopt:audit').prompt, new RegExp(`commits\\.py chain ${p.sha} ${next} --published ${p.sha} `), lane)
    assert.deepEqual(result.history[0].reconciled.sha, p.sha, lane)
    assert.deepEqual([result.history[1].adoption.from, result.history[1].adoption.to, result.history[1].adoption.publication], [p.sha, next, 'pushed'], lane)
    assert.equal(result.state.expectedHead, next, lane)
    assert.equal(result.state.pending, null, lane)
  }
})

test('retrying the adoption of a reconciled candidate adopts nothing new and stops on no refusal (#443)', async () => {
  for (const [lane, stage] of [['review', 'publication-unknown'], ['ci', 'push-failed']]) {
    const state = await unpublished(lane, stage)
    const p = state.pending
    const { result, labels, logs } = await run({ args: resumeArgs(state, { adoptHead: p.sha }), preflight: { head: p.sha, prHead: p.sha } })
    assert.notEqual(result.reason, 'adopt-audit-failed', result.detail)
    assert.ok(logs.includes(`preflight: ${p.sha.slice(0, 7)} is the ${lane} repair reconciled above: nothing left to adopt`), logs.join('\n'))
    assert.equal(labels.some(l => l.startsWith('adopt:')), false, lane)
    assert.equal(result.state.expectedHead, p.sha, lane)
    assert.equal(result.state.pending, null, lane)
    // The checkout still has to stand at it.
    const off = await run({ args: resumeArgs(state, { adoptHead: p.sha }), preflight: { head: p.parent, prHead: p.sha } })
    assert.equal(off.result.reason, 'stale-head', lane)
    assert.equal(off.result.expected, p.sha, lane)
  }
  // A reconciled adoption retried is audited from its own parent and read as already published, so the launch shows it.
  for (const stage of ['adopt-push-unknown', 'adopt-push-failed']) {
    const state = await unpublished('adopt', stage)
    const { result, labels, calls } = await run({ args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT } })
    assert.match(calls.find(c => c.label === 'adopt:audit').prompt, new RegExp(`commits\\.py chain ${HEAD} ${ADOPT} --published ${ADOPT} `), stage)
    assert.equal(labels.includes('adopt:push'), false, stage)
    assert.equal(result.history[0].reconciled.stage, stage)
    assert.equal(result.history[1].adoption.publication, 'already-published', stage)
    assert.deepEqual(result.observation.launchActions[0].adoption, result.history[1].adoption, stage)
    assert.equal(result.state.expectedHead, ADOPT, stage)
  }
})

test('only an exact live head reconciles: a rewritten or moved head, and every other stage, keep their stops (#443)', async () => {
  const state = await unpublished('review', 'publication-unknown')
  const p = state.pending
  for (const [name, args, preflight, reason] of [
    ['a rewritten head', resumeArgs(state), { head: FOREIGN, prHead: FOREIGN }, 'stale-head'],
    ['a rewritten head re-pinned', resumeArgs(state, { rebasedHead: FOREIGN }), { head: FOREIGN, prHead: FOREIGN }, 'rebase-refused'],
    ['an adoption on a moved head', resumeArgs(state, { adoptHead: ADOPT }), { head: ADOPT, prHead: FOREIGN }, 'adopt-pending'],
    // A descendant of the candidate proves nothing by ancestry.
    ['a head past the candidate', resumeArgs(state), { head: ADOPT, prHead: ADOPT }, 'stale-head'],
  ]) {
    const { result, logs } = await run({ args, preflight })
    assert.equal(result.reason, reason, name)
    assert.equal(logs.some(l => RECONCILED.test(l)), false, name)
    assert.deepEqual(result.state.pending, p, name)
    assert.deepEqual(result.state.last, state.last, name)
    assert.equal(result.state.expectedHead, state.expectedHead, name)
  }
  for (const [stage, failed] of [
    ['audit-blocked', { pass: false, committed: true, detail: 'commit failed audit: the audit read src/b.c on 0f1e2d3, not this commit', sha: ADOPT }],
    ['audit-unknown', { pass: false, committed: true, detail: 'audit agent died after the commit landed', sha: '' }],
    ['push-unknown', { pass: false, committed: null, detail: 'commit agent died', sha: '' }],
  ]) {
    const pending = { sha: stage === 'audit-blocked' ? ADOPT : null, parent: HEAD, lane: 'review', stage }
    const held = adoptionState({ pending, last: { cycle: 1, head: HEAD, reviewPushFailed: failed } })
    const { result, logs } = await run({ args: resumeArgs(held), preflight: { head: ADOPT, prHead: ADOPT } })
    assert.equal(result.reason, 'stale-head', stage)
    assert.equal(logs.some(l => RECONCILED.test(l)), false, stage)
    assert.deepEqual(result.state.pending, pending, stage)
  }
})

test('a wrong remote stops before any reconciliation (#443)', async () => {
  const bad = 'git@evil.example:hathach/tinyusb.git'
  const real = await unpublished('review', 'publication-unknown')
  const state = seal({ ...real, pin: { ...real.pin, pushUrls: [bad] } })
  const p = state.pending
  const { result, labels, logs } = await run({ args: resumeArgs(state), preflight: { head: p.sha, prHead: p.sha, pushUrls: [bad], badPushUrl: bad } })
  assert.equal(result.reason, 'wrong-remote')
  assert.deepEqual(labels, ['preflight'])
  assert.equal(logs.some(l => RECONCILED.test(l)), false)
  assert.deepEqual(result.state.pending, p)
  assert.deepEqual(result.state.last, state.last)
  assert.equal(result.state.expectedHead, p.parent)
  // Ahead of a stale head too: the remote is checked before the heads are.
  const stale = await run({ args: resumeArgs(state), preflight: { head: FOREIGN, prHead: FOREIGN, pushUrls: [bad], badPushUrl: bad } })
  assert.equal(stale.result.reason, 'wrong-remote')
})

test('a rebasedHead naming the candidate the PR heads has nothing to re-pin; a later rewrite re-pins from it (#443)', async () => {
  const state = await unpublished('review', 'publication-unknown')
  const p = state.pending
  const { result, labels, logs } = await run({ args: resumeArgs(state, { rebasedHead: p.sha }), preflight: { head: p.sha, prHead: p.sha } })
  assert.notEqual(result.reason, 'rebase-refused', result.detail)
  assert.ok(logs.includes(`preflight: rebasedHead ${p.sha.slice(0, 7)} is the candidate reconciled above: nothing to re-pin`), logs.join('\n'))
  assert.equal(labels.includes('rebase:cited'), false)
  assert.equal(result.history.some(e => e.rebased), false)
  assert.equal(result.state.expectedHead, p.sha)
  const later = await run({ args: resumeArgs(result.state, { rebasedHead: FOREIGN }), preflight: { head: FOREIGN, prHead: FOREIGN } })
  assert.deepEqual(later.result.history.at(-1).rebased, { from: p.sha, to: FOREIGN })
  assert.equal(later.result.state.expectedHead, FOREIGN)
})

test('old bot timing cannot settle reviewers on a newly adopted head', async () => {
  const reviewers = ['greptile', 'coderabbit']
  const state = adoptionState({
    maxCycles: 2, reviewers, reviewClock: { sha: HEAD, eventAt: null, since: at(-100) },
  })
  const { result } = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 20,
    reviews: { findings: [], replies: [], bots: [bot('greptile', { state: 'absent', sha: null, evidence: [], reason: 'nothing on head' }), bot('coderabbit')] },
  })
  assert.equal(result.reason, 'reviews-pending')
  assert.deepEqual(result.state.reviewClock, { sha: ADOPT, eventAt: null, since: at(20) },
    'the first observation of Y starts Y\'s own clock')
})

test('an exhausted budget refuses adoption before preflight', async () => {
  const state = adoptionState({ maxCycles: 2, cyclesUsed: 2 })
  const { result, labels } = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: HEAD },
  })
  assert.equal(result.reason, 'budget-exhausted')
  assert.deepEqual(labels, [])
  assert.equal(result.state.cyclesUsed, 2)
  assert.deepEqual(result.state.last, state.last)
})

test('a continuation after adoption omits adoptHead and advances normally', async () => {
  const state = adoptionState()
  const adopted = await run({
    args: adoptionArgs(state), preflight: { head: ADOPT, prHead: ADOPT },
    reviews: { findings: [], replies: [], bots: 'pending' },
  })
  assert.equal(adopted.result.reason, 'yielded')
  assert.equal(adopted.result.state.expectedHead, ADOPT)
  const nextArgs = adoptionArgs(adopted.result.state)
  delete nextArgs.adoptHead
  const next = await run({
    args: nextArgs, preflight: { head: ADOPT, prHead: ADOPT },
    reviews: { findings: [], replies: [], bots: 'pending' },
  })
  assert.equal(next.result.state.cyclesUsed, 3)
  assert.equal(next.result.state.expectedHead, ADOPT)
  assert.equal(next.result.observation.actions.adoption, null)
  assert.equal(next.labels.some(l => l.startsWith('adopt:')), false)
  assert.ok(next.labels.includes('ci:collect#3.1') && next.labels.includes('reviews#3'))
})

test('every result carries a status, an observation and the state', async () => {
  for (const [opts, status] of [
    [{}, 'complete'],
    [{ preflight: { dirty: ['x'] } }, 'blocked'],
    [{ reviews: oneValid, scope: ['src/a.c'], args: { autoPush: false } }, 'blocked'],
  ]) {
    const { result } = await run(opts)
    assert.equal(result.status, status, JSON.stringify(opts))
    assert.ok('observation' in result && 'state' in result)
  }
})


// hook-regenerated paths: admitted from the hooks' own evidence, never by the committer

const gen = (base, extra = {}) => ({
  after: [...base.after, ' M docs/boards.rst'], modifiedBy: ['gen-doc'],
  snapshotAfter: [...base.snapshotAfter, `644 ${blobOf('docs/boards.rst')} docs/boards.rst`], ...extra,
})
const publishing = { reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 1 } }

test('recorded hook output is committed, audited and pushed with the fix', async () => {
  const { result, logs, calls } = await run({ ...publishing, hooks: gen })
  assert.equal(result.history[0].reviewPush.pass, true, 'the widened commit is pushed')
  assert.equal(result.reason, 'budget-exhausted', 'and the cycle re-arms for the fresh CI run, as after any push')
  const commit = calls.find(c => c.label === 'commit#1-review')
  assert.deepEqual(pathLine(commit.prompt), ['src/a.c', 'docs/boards.rst'], 'the committer is handed the widened list')
  const audit = calls.find(c => c.label === 'audit#1-review')
  assert.deepEqual(auditScope(audit.prompt), ['src/a.c', 'docs/boards.rst'], 'the audit scope is the fix scope widened by hook output, nothing more')
  assert.ok(logs.some(l => l.includes('hook output admitted into the commit: docs/boards.rst')))
  assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed \+ pushed, with regenerated docs\/boards\.rst/)
  assert.deepEqual(result.history[0].reviewPush.generated, ['docs/boards.rst'])
})

// The commit command takes its skips from the hooks job's evidence alone.
const evidenceOnly = (prompt) => /commits\.py commit --evidence '[^']+\/hooks-1-review-[0-9a-f]{8}\/evidence\.json' --receipt /.test(prompt) && !prompt.includes('--skip-hooks')

test('a failing hook is refused by name and first line unless it fails on HEAD too', async () => {
  // A host that cannot run a hook (a broken compiler, a codepage) fails it with or without the fix (#378).
  const unit = { hook: 'unit-test', error: 'preprocessing failed' }
  const cov = { hook: 'drivers-coverage', error: "UnicodeDecodeError: 'gbk' codec can't decode" }
  const refused = await run({ ...publishing, hooks: { passed: false, failed: [unit, cov], baselineFailed: ['drivers-coverage'] } })
  assert.equal(refused.result.history[0].reviewPushFailed.detail, 'the repository hooks do not pass on the fix: unit-test: preprocessing failed')
  assert.ok(!refused.labels.some(l => l.startsWith('commit#')))
  assert.ok(refused.logs.some(l => l.endsWith('refusing to publish — the repository hooks do not pass on the fix: unit-test: preprocessing failed')))

  const { result, logs, calls } = await run({ ...publishing, hooks: { passed: false, failed: [unit, cov], baselineFailed: ['unit-test', 'drivers-coverage'] } })
  assert.equal(result.history[0].reviewPush.pass, true, 'the fix is published')
  // an installed pre-commit hook skips them on the commit by the evidence, which holds the excused ones (#659)
  assert.ok(evidenceOnly(calls.find(c => c.label === 'commit#1-review').prompt))
  // shq quotes a `'` in an id as `'\\''`: the scope after it still reads
  const quote = { hook: "it's", error: 'x' }
  const quoted = await run({ ...publishing, hooks: { passed: false, failed: [quote], baselineFailed: [quote.hook] } })
  assert.deepEqual(pathLine(quoted.calls.find(c => c.label === 'commit#1-review').prompt), ['src/a.c'])
  const plain = await run({ ...publishing })
  assert.ok(evidenceOnly(plain.calls.find(c => c.label === 'commit#1-review').prompt), 'nothing excused: the evidence says so')
  assert.ok(logs.some(l => l.endsWith(`push#1-review: hook(s) failing on HEAD too, not counted against the fix: unit-test: preprocessing failed; drivers-coverage: ${cov.error}`)))
  // a failure hooks.py never reran on HEAD is refused with the reason it gave
  const unread = await run({ ...publishing, hooks: { passed: false, failed: [unit], notRerun: [{ hook: 'unit-test', why: "PyYAML is not installed, nor is pre-commit's interpreter known, so the config was not read" }] } })
  assert.equal(unread.result.history[0].reviewPushFailed.detail,
    "the repository hooks do not pass on the fix: unit-test: preprocessing failed (not rerun on HEAD: PyYAML is not installed, nor is pre-commit's interpreter known, so the config was not read)")
})

test('a refused hook keeps how its output ended as hooks.py bounded it, and an excused one only its line (#558)', async () => {
  const tail = ['bringing up nodes...', 'FAILED tests/test_a.py::t - AssertionError', '1 failed, 5 passed in 1.00s']
  const suite = { hook: 'skill-tests', error: 'FAILED tests/test_a.py::t - AssertionError', tail }
  const refused = await run({ ...publishing, hooks: { passed: false, failed: [suite] } })
  assert.equal(refused.result.history[0].reviewPushFailed.detail,
    `the repository hooks do not pass on the fix: skill-tests: ${suite.error} [output ends: ${tail.join(' | ')}]`)
  const long = await run({ ...publishing, hooks: { passed: false, failed: [{ ...suite, tail: ['x'.repeat(400), 'y'.repeat(400)] }] } })
  const ends = long.result.history[0].reviewPushFailed.detail.match(/ \[output ends: (.*)\]$/)[1]
  assert.equal(ends, `${'x'.repeat(400)} | ${'y'.repeat(400)}`, 'no second cut over the one hooks.py makes')
  const excused = await run({ ...publishing, hooks: { passed: false, failed: [suite], baselineFailed: ['skill-tests'] } })
  assert.equal(excused.result.history[0].reviewPush.pass, true)
  assert.ok(excused.logs.some(l => l.endsWith(`not counted against the fix: skill-tests: ${suite.error}`)))
})

test('the hook runs are a job waited out over bounded calls, whose sealed evidence the commit takes (#659)', async () => {
  const slow = await run({ ...publishing, hooksRunning: 3 })
  const polls = slow.calls.filter(c => c.label === 'hooks#1-review')
  assert.equal(polls.length, 4)
  assert.equal(new Set(polls.map(c => c.prompt.replace(emitOf(c.prompt), ''))).size, 1, 'every call names the one job')
  assert.match(polls[0].prompt, / --job='\/tmp\/pr-babysit-receipts-x\/hooks-1-review-[0-9a-f]{8}' --wait-seconds=540 --timeout-seconds=10800 -- 'src\/a\.c'`/)
  assert.equal(slow.logs.filter(l => l.startsWith('hooks#1-review: still running')).length, 3)
  assert.equal(slow.result.history[0].reviewPush.pass, true)
  assert.ok(slow.calls.find(c => c.label === 'commit#1-review').prompt.includes(`commit --evidence '${jobOf(polls[0].prompt)}/evidence.json' --receipt `))
  // a relay that died is asked again, attaching to the same job
  const lost = await run({ ...publishing, garble: (l, a) => l === 'hooks#1-review' ? null : a })
  assert.equal(lost.result.history[0].reviewPush.pass, true)
  assert.equal(new Set(lost.calls.filter(c => c.label.startsWith('hooks#')).map(c => jobOf(c.prompt))).size, 1)
  for (const [hooks, detail] of [
    [{ state: 'timedOut' }, /^no hook evidence: the hook runs were timedOut$/],
    [{ state: 'abandoned' }, /^no hook evidence: the hook runs were abandoned$/],
    [{ revision: FOREIGN }, /^no hook evidence: it is for c0ffee1, not 0f1e2d3$/],
    [{ evidence: undefined }, /^no hook evidence: the line has no evidence$/],
    [{ covers: undefined, ran: undefined }, /^no hook evidence: the line has no ran, covers$/],
  ]) {
    const r = await run({ ...publishing, hooks })
    assert.match(r.result.history[0].reviewPushFailed.detail, detail)
    assert.equal(r.result.history[0].reviewPushFailed.committed, false)
    assert.ok(!r.labels.some(l => l.startsWith('commit#')), JSON.stringify(hooks))
  }
  const forever = await run({ ...publishing, hooksRunning: 1000 })
  assert.equal(forever.labels.filter(l => l === 'hooks#1-review').length, 22)
  assert.equal(forever.result.history[0].reviewPushFailed.detail, 'no hook evidence: still running after 22 waits')
})

test('a commit widened by hook output takes evidence of a second hooks job over exactly that scope (#659)', async () => {
  const wide = await run({ ...publishing, hooks: gen })
  assert.equal(wide.result.history[0].reviewPush.pass, true)
  const [first, second] = ['hooks#1-review', 'hooks#1-review.wide'].map(l => wide.calls.find(c => c.label === l).prompt)
  assert.deepEqual([hookQuoted(first), hookQuoted(second)], [['src/a.c'], ['src/a.c', 'docs/boards.rst']])
  assert.notEqual(jobOf(first), jobOf(second))
  assert.ok(wide.calls.find(c => c.label === 'commit#1-review').prompt.includes(`--evidence '${jobOf(second)}/evidence.json'`))
  assert.ok(!(await run(publishing)).labels.includes('hooks#1-review.wide'), 'evidence of the fix scope serves a commit of it')
  const wideRun = (over) => (b, label) => label.endsWith('.wide') ? over(b) : gen(b)
  const excused = await run({ ...publishing, hooks: wideRun(() => ({ passed: false, failed: [{ hook: 'lint', error: 'bad rst' }], baselineFailed: ['lint'] })) })
  assert.equal(excused.result.history[0].reviewPush.pass, true, 'the second runs judged that hook on HEAD over the hook output too')
  for (const [over, detail] of [
    [() => ({ passed: false, failed: [{ hook: 'lint', error: 'bad rst' }] }), /do not pass on the fix: lint: bad rst/],
    [(b) => ({ after: [...b.after, ' M docs/index.rst'], modifiedBy: ['gen-doc'], snapshotAfter: [...b.snapshotAfter, `644 ${blobOf('docs/index.rst')} docs/index.rst`] }),
      /^the hooks regenerated further path\(s\) over their own output: docs\/index\.rst$/],
    [(b) => ({ modifiedBy: ['gen-doc'], snapshotAfter: [b.snapshotAfter[0], `644 ${'f'.repeat(40)} docs/boards.rst`] }), /a hook changed a regenerated path after the build left it: docs\/boards\.rst/],
    [(b) => ({ snapshotBefore: [b.snapshotBefore[0], `644 ${'f'.repeat(40)} docs/boards.rst`], snapshotAfter: [b.snapshotAfter[0], `644 ${'f'.repeat(40)} docs/boards.rst`] }),
      /^content changed between the two hook runs: docs\/boards\.rst$/],
    [() => ({ error: 'pre-commit did not finish within 10800 s (run 1)' }), /^no hook evidence: pre-commit did not finish within 10800 s/],
  ]) {
    const r = await run({ ...publishing, hooks: wideRun(over) })
    assert.match(r.result.history[0].reviewPushFailed?.detail ?? 'published', detail)
    assert.ok(!r.labels.some(l => l.startsWith('commit#')), String(detail))
  }
})

test('hooksEnv reaches the preflight, the hook runs and the commit alike, never the build, and only the launch that names it (#638)', async () => {
  const hooksEnv = { AGENTRC_DIR: '/pins/agent rc', NOTE: "it's" }
  const flags = ` --env='AGENTRC_DIR=/pins/agent rc' --env='NOTE=it'\\''s' `
  const { calls, result } = await run({ ...publishing, hooks: gen, args: { ...publishing.args, hooksEnv } })
  assert.equal(result.history[0].reviewPush.pass, true)
  for (const label of ['hooks#1-review', 'hooks#1-review.wide', 'commit#1-review']) assert.ok(calls.find(c => c.label === label).prompt.includes(flags), label)
  // the preflight looks for the bash those hooks need
  assert.ok(calls.find(c => c.label === 'preflight').prompt.includes(flags.trimEnd()))
  for (const c of calls.filter(c => !/^(?:preflight$|(?:hooks|commit)#)/.test(c.label))) assert.ok(!c.prompt.includes(' --env='), c.label)
  assert.ok(!JSON.stringify(result.state).includes('/pins/'), 'the state carries none')
  assert.ok(!(await run(publishing)).calls.some(c => c.prompt.includes(' --env=')))
})

test('a commit the script refused is a definite failure, never an uncertain publication (#643)', async () => {
  const detail = 'nothing staged or committed: declared path(s) neither in the tree nor tracked: tests/new.c'
  const { result, labels } = await run({ ...publishing, commit: { committed: false, detail } })
  assert.deepEqual(result.history[0].reviewPushFailed, { pass: false, committed: false, detail, sha: '' })
  assert.equal(result.state.pending, null)
  assert.ok(!labels.some(l => /^(audit|push)#/.test(l)), 'nothing to read back or push')
})

test('a powershell launch whose repository hooks need the bash its host lacks stops before any repair (#662)', async () => {
  const bashHooks = ['fmt', 'gen-doc']
  const ps = { ...publishing.args, shell: 'powershell' }
  const { result, labels } = await run({ ...publishing, args: ps, preflight: { bashHooks } })
  assert.equal(result.reason, 'hooks-need-bash')
  assert.deepEqual(result.hooks, bashHooks)
  assert.ok(!labels.some(l => /^(scope|fix|build|hooks|commit|push)[:#]/.test(l)), labels.join(' '))
  const ci = await run({ args: ps, preflight: { bashHooks }, ci: { status: 'red', infraRerun: [], realFailures: [{ check: 'build', firstError: 'boom', files: ['src/a.c'], verdict: 'real' }] } })
  assert.equal(ci.result.reason, 'hooks-need-bash')
  assert.ok(!ci.labels.some(l => l.startsWith('fix:')))
  // with nothing to repair, or nothing to commit (a dry run), those hooks stop nothing
  assert.equal((await run({ args: { shell: 'powershell' }, preflight: { bashHooks } })).result.pass, true)
  assert.equal((await run({ ...publishing, args: { ...ps, autoPush: false }, preflight: { bashHooks } })).result.reason, 'dry-run')
  assert.equal((await run({ ...publishing, args: ps, preflight: { bashHooks: [] } })).result.history[0].reviewPush.pass, true)
})

test('a failure no hook owns, and hook output the excused hooks never judged, are refused by cause', async () => {
  const named = await run({ ...publishing, hooks: { passed: false } })
  assert.equal(named.result.history[0].reviewPushFailed.detail, 'the repository hooks do not pass on the fix, and pre-commit named no failing hook')
  // hooks.py's own entry when the run without the excused failed naming no hook: the cause, not the excused hook
  const unowned = { hook: '(pre-commit)', error: 'pre-commit exited 1 with unit-test skipped, naming no hook' }
  const unowning = await run({ ...publishing, hooks: { passed: false, failed: [{ hook: 'unit-test', error: 'x' }, unowned], baselineFailed: ['unit-test'] } })
  assert.equal(unowning.result.history[0].reviewPushFailed.detail, `the repository hooks do not pass on the fix: (pre-commit): ${unowned.error}`)
  const excusedGen = b => gen(b, { passed: false, failed: [{ hook: 'unit-test', error: 'x' }], baselineFailed: ['unit-test'] })
  const generated = await run({ ...publishing, hooks: excusedGen })
  assert.equal(generated.result.history[0].reviewPushFailed.detail, 'hook output outside the fix scope, never judged by the excused hook(s) unit-test: docs/boards.rst')
  // a protected path is named as such, excused hooks or not
  const guarded = await run({ ...publishing, args: { ...publishing.args, protected: '^docs/' }, hooks: excusedGen })
  assert.equal(guarded.result.history[0].reviewPushFailed.detail, 'a hook regenerated a protected path: docs/boards.rst')
  for (const r of [named, unowning, generated, guarded]) assert.ok(!r.labels.some(l => l.startsWith('commit#')))
})

test('a commit that landed but was not pushed is a pending candidate in the state, not the next head', async () => {
  const blocked = await run({ ...publishing, audit: { refusal: 'the commit carries unowned path(s): src/z.c' } })
  assert.deepEqual(blocked.result.state.pending, { sha: shaFor(1), parent: HEAD, lane: 'review', stage: 'audit-blocked' })
  assert.equal(blocked.result.state.expectedHead, HEAD)
  const rejected = await run({ ...publishing, push: null })
  assert.equal(rejected.result.state.pending.stage, 'push-failed')
  const unknown = await run({ ...publishing, audit: null, commitReceipt: null, garble: (l, a) => l.startsWith('commit#') ? null : a })
  assert.deepEqual(unknown.result.state.pending, { sha: null, parent: HEAD, lane: 'review', stage: 'push-unknown' })
  const landed = await run({ ...publishing, audit: null, garble: (l, a) => l.startsWith('commit#') ? null : a })
  assert.deepEqual(landed.result.state.pending, { sha: null, parent: HEAD, lane: 'review', stage: 'audit-unknown' }, 'the receipt says the commit landed')
  const recovered = await run({ ...publishing, garble: (l, a) => l.startsWith('commit#') ? null : a })
  assert.equal(recovered.result.state.pending, null, 'the read-back found the commit, which was audited and pushed')
  assert.equal(recovered.result.state.expectedHead, shaFor(1))
  const unread = await run({ ...publishing, push: { heads: [{ url: PIN.pushUrls[0], head: null }] } })
  assert.deepEqual(unread.result.state.pending, { sha: shaFor(1), parent: HEAD, lane: 'review', stage: 'publication-unknown' })
  assert.equal(unread.result.history[0].reviewPushFailed.detail, `no read-back from ${PIN.pushUrls[0]}`)
  assert.equal(unread.labels.some(l => l.startsWith('resolve#')), false, 'no fix note for an unconfirmed push')
  assert.match(rowsOf(summaries(unread.logs)[0])[0][3], /PUBLICATION UNKNOWN: no read-ba/)
  const elsewhere = await run({ ...publishing, push: { heads: [{ url: PIN.pushUrls[0], head: FOREIGN }] } })
  assert.equal(elsewhere.result.state.pending.stage, 'push-failed')
  assert.equal(elsewhere.result.history[0].reviewPushFailed.detail, `${PIN.pushUrls[0]} heads ${FOREIGN.slice(0, 7)} after the push, not ${shaFor(1).slice(0, 7)}`)
  const pushed = await run(publishing)
  assert.equal(pushed.result.state.pending, null)
  assert.equal(pushed.result.state.expectedHead, shaFor(1))
})


test('an owned path the fix did not change, or deleted, is still complete evidence', async () => {
  // b.c is unchanged and still in ls-tree; a deleted owned path is `absent` on every side.
  const twoFiles = (b) => ({ ...publishing, reviews: { findings: [finding(), finding({ file: b, line: 2 })], replies: [], bots: 'reviewed' } })
  const quiet = await run({
    ...twoFiles('src/b.c'),
    hooks: b => ({ before: [' M src/a.c'], after: [' M src/a.c'] }),
    audit: { entries: lsTreeOf(['src/a.c', 'src/b.c']) },
  })
  assert.equal((quiet.result.history[0].reviewPush || {}).pass, true, JSON.stringify(quiet.result.history[0].reviewPushFailed))
  const deleted = await run({
    ...twoFiles('src/gone.c'),
    hooks: b => ({ before: [' M src/a.c', ' D src/gone.c'], after: [' M src/a.c', ' D src/gone.c'],
      snapshotBefore: [b.snapshotBefore[0], 'absent - src/gone.c'], snapshotAfter: [b.snapshotAfter[0], 'absent - src/gone.c'] }),
    audit: { entries: lsTreeOf(['src/a.c']) },
  })
  assert.equal(deleted.result.history[0].reviewPush.pass, true, JSON.stringify(deleted.result.history[0].reviewPushFailed))
  const resurrected = await run({
    ...twoFiles('src/gone.c'),
    hooks: b => ({ before: [' M src/a.c', ' D src/gone.c'], after: [' M src/a.c', ' D src/gone.c'],
      snapshotBefore: [b.snapshotBefore[0], 'absent - src/gone.c'], snapshotAfter: [b.snapshotAfter[0], 'absent - src/gone.c'] }),
    audit: { entries: lsTreeOf(['src/a.c', 'src/gone.c']) },
  })
  assert.match(resurrected.result.history[0].reviewPushFailed.detail, /differs from what the hooks left: src\/gone\.c/)
})

test('modes are git modes: an executable fix commits as 100755 and a symlink never matches', async () => {
  const exe = await run({
    ...publishing,
    hooks: b => ({ snapshotBefore: [`755 ${blobOf('src/a.c')} src/a.c`], snapshotAfter: [`755 ${blobOf('src/a.c')} src/a.c`] }),
    audit: { entries: [`100755 blob ${blobOf('src/a.c')}\tsrc/a.c`] },
  })
  assert.equal(exe.result.history[0].reviewPush.pass, true)
  const link = await run({ ...publishing, audit: { entries: [`120000 blob ${blobOf('src/a.c')}\tsrc/a.c`] } })
  assert.match(link.result.history[0].reviewPushFailed.detail, /differs from what the hooks left: src\/a\.c/)
})

test('a path with a space or a quote survives status, snapshot, diff-tree and ls-tree unquoted', async () => {
  for (const p of ['src/space name.c', 'src/quote"name.c', "src/it's.c"]) {
    const { result, calls } = await run({ ...publishing, reviews: { findings: [finding({ file: p })], replies: [], bots: 'reviewed' } })
    assert.equal((result.history[0].reviewPush || {}).pass, true, JSON.stringify(result.history[0].reviewPushFailed))
    assert.deepEqual(pathLine(calls.find(c => c.label === 'commit#1-review').prompt), [p], 'the path itself was committed')
    assert.deepEqual(hookQuoted(calls.find(c => c.label === 'hooks#1-review').prompt), [p], 'the hook script gets the path itself')
    const audit = calls.find(c => c.label === 'audit#1-review').prompt
    assert.deepEqual(auditScope(audit), [p], 'the audit script gets the path itself')
  }
})

test('a hook script that reports no evidence stops publication with its error', async () => {
  const { result, labels, calls } = await run({ ...publishing, hooks: { error: 'pre-commit exited 0 but reported hook fmt failed', ran: false, passed: false } })
  assert.match(calls.find(c => c.label === 'hooks#1-review').prompt, /`AGENTRC_EMIT='[^']+\/hooks_1-review\.1\.[0-9a-f]{8}\.js' .*hooks\.py --job='[^']+' --wait-seconds=540 --timeout-seconds=10800 -- 'src\/a\.c'` and answer only its exit status as exit/)
  assert.match(result.history[0].reviewPushFailed.detail, /^no hook evidence: pre-commit exited 0/)
  assert.ok(!labels.some(l => l.startsWith('commit#')), 'nothing is committed')
})

test('a commit whose audit died is a pending candidate with an unknown SHA', async () => {
  const { result, logs } = await run({ ...publishing, audit: null })
  assert.deepEqual(result.state.pending, { sha: null, parent: HEAD, lane: 'review', stage: 'audit-unknown' })
  assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed \+ committed \(SHA unknown\), NOT PUSHED: audit agent/)
})

// the commit message: the human is the sole author

test('the committer is told the authorship rule', async () => {
  const { calls } = await run({ ...publishing })
  const commit = calls.find(c => c.label === 'commit#1-review')
  assert.match(commit.prompt, /no Co-Authored-By, Claude-Session, Generated-with or the like: the repository's human is the sole author/)
})

// build-regenerated paths: a declared tracked modification, vouched for by the hooks

const CATALOG = 'hw/bsp/family.json'
const regen = { ...publishing, args: { ...publishing.args, generated: '^hw/bsp/family\\.json$' }, recheck: { status: [' M src/a.c', ` M ${CATALOG}`] } }
// The hooks run over the fix and the catalog, so the stub's tree (built from the
// hook prompt) already holds both as plain modifications with snapshots; a case
// that wants the catalog otherwise swaps its status lines out.
const catalogAs = (b, line) => ({
  before: b.before.filter(l => !l.endsWith(CATALOG)).concat(line ? [line] : []),
  after: b.after.filter(l => !l.endsWith(CATALOG)).concat(line ? [line] : []),
})

test('a declared build-regenerated path is checked by the hooks, committed, audited and pushed with the fix', async () => {
  const { result, logs, calls } = await run(regen)
  assert.equal(result.history[0].reviewPush.pass, true)
  assert.deepEqual(hookQuoted(calls.find(c => c.label === 'hooks#1-review').prompt), ['src/a.c', CATALOG], 'the repository hooks run over the catalog too')
  assert.deepEqual(pathLine(calls.find(c => c.label === 'commit#1-review').prompt), ['src/a.c', CATALOG])
  assert.ok(calls.find(c => c.label === 'audit#1-review').prompt.includes(`'${CATALOG}'`))
  assert.ok(logs.some(l => l.includes(`build output admitted into the commit: ${CATALOG}`)))
  assert.deepEqual(result.history[0].reviewPush.generated, [CATALOG])
  assert.match(rowsOf(summaries(logs)[0])[0][3], /fixed \+ pushed, with regenerated hw\/bsp\/family\.json/)
  const both = await run({ ...regen, hooks: gen })
  assert.deepEqual(both.result.history[0].reviewPush.generated, [CATALOG, 'docs/boards.rst'])
})

test('build and hook output joining the batch is checked with it before the commit', async () => {
  for (const [opts, generated] of [[{ ...publishing, hooks: gen }, ['docs/boards.rst']], [regen, [CATALOG]]]) {
    const { result, calls, labels } = await run(opts)
    assert.equal(result.history[0].reviewPush.pass, true)
    const check = calls.find(c => c.label === 'compat#1-review-generated')
    assert.ok(check, 'the widened candidate gets its own check')
    for (const f of ['src/a.c', ...generated]) assert.ok(check.prompt.includes(f), `${f} is in the checked candidate`)
    assert.ok(labels.indexOf('compat#1-review-generated') < labels.indexOf('commit#1-review'))
    const broken = await run({ ...opts, compat: (label) => label.endsWith('-generated') ? { compatible: false, evidence: 'catalog drops a board' } : undefined })
    assert.equal(broken.result.reason, 'push-failed')
    assert.match(broken.result.history[0].reviewPushFailed.detail, /breaks code that relies on it: catalog drops a board/)
    assert.ok(!broken.labels.some(l => l.startsWith('commit#')), 'nothing is committed')
  }
  const { labels } = await run(publishing)
  assert.ok(!labels.some(l => l.endsWith('-generated')), 'no second check when nothing joined the batch')
})

// [case, run options, the refusal, the first step it stops before, a further check]. Hook, build or audit evidence that does
// not vouch for every path of the candidate publishes nothing; a refusal before the commit leaves nothing committed.
test('a candidate its hook, build or audit evidence does not vouch for is never published', async () => {
  const OUTSIDE = /outside the fix scope before the hooks ran: other\.c/
  const INCONSISTENT = /evidence is inconsistent/
  const UNSKIPPABLE = (id) => new RegExp(`excused hook\\(s\\) modified files, cannot be skipped or share an id: ${JSON.stringify(id)}$`)
  const entries = (path) => [`100644 blob ${blobOf('src/a.c')}\tsrc/a.c`, `100644 blob ${blobOf('docs/boards.rst')}\tdocs/boards.rst`]
    .map(e => e.includes(`\t${path}`) ? e.replace(blobOf(path), 'e'.repeat(40)) : e)
  const plainOnly = (status) => ({ ...regen, recheck: { status: [' M src/a.c', status] }, hooks: b => ({ before: [...b.before, status], after: [...b.after, status] }) })
  const hooksOver = (paths) => (r) => assert.deepEqual(hookQuoted(r.calls.find(c => c.label === 'hooks#1-review').prompt), paths)
  for (const [name, opts, detail, before, check] of [
    ['a path changed by no hook', { ...publishing, hooks: b => gen(b, { modifiedBy: [] }) }, /changed outside the fix scope by no hook: docs\/boards\.rst/, 'commit#'],
    ...[[`644 ${'f'.repeat(40)} src/a.c`], [`755 ${blobOf('src/a.c')} src/a.c`]].map(after =>
      [`a hook changing an owned path to ${after[0]}`, { ...publishing, hooks: { modifiedBy: ['fmt'], snapshotAfter: after } }, /a hook changed an owned path after it was verified: src\/a\.c/, 'commit#']),
    ['no snapshot of an owned path', { ...publishing, hooks: { snapshotBefore: [], snapshotAfter: [] } }, /evidence is incomplete: no snapshot for src\/a\.c/, 'commit#'],
    ['no snapshot of hook output', { ...publishing, hooks: b => gen(b, { snapshotAfter: b.snapshotAfter }) }, /evidence is incomplete: no snapshot for docs\/boards\.rst/, 'commit#'],
    ['hooks that never ran, yet modified', { ...publishing, hooks: { ran: false, modifiedBy: ['gen-doc'] } }, INCONSISTENT, 'commit#'],
    ['a failure beside a pass', { ...publishing, hooks: { failed: [{ hook: 'lint', error: 'x' }] } }, INCONSISTENT, 'commit#'],
    ['an excused hook that never failed', { ...publishing, hooks: { passed: false, failed: [{ hook: 'lint', error: 'x' }], baselineFailed: ['lint', 'other'] } }, INCONSISTENT, 'commit#'],
    ['hooks that never ran, yet failed', { ...publishing, hooks: { ran: false, passed: false, failed: [{ hook: 'lint', error: 'x' }] } }, INCONSISTENT, 'commit#'],
    // hooks.py never excuses a hook that rewrote files, nor an id the commit's SKIP cannot name or would skip another entry by
    ['an excused hook that rewrote files', { ...publishing, hooks: b => gen(b, { passed: false, failed: [{ hook: 'gen-doc', error: 'x' }], baselineFailed: ['gen-doc'] }) }, UNSKIPPABLE('gen-doc'), 'commit#'],
    ['an excused id SKIP splits', { ...publishing, hooks: { passed: false, failed: [{ hook: 'a,b', error: 'x' }], baselineFailed: ['a,b'] } }, UNSKIPPABLE('a,b'), 'commit#'],
    ['an excused id two entries share', { ...publishing, hooks: { passed: false, failed: [{ hook: 'unit-test', error: 'x' }, { hook: 'unit-test', error: 'y' }], baselineFailed: ['unit-test'] } }, UNSKIPPABLE('unit-test'), 'commit#'],
    // SKIP strips each id and drops an empty one; only the offending id is named, quoted
    ['an empty excused id', { ...publishing, hooks: { passed: false, failed: [{ hook: '', error: 'x' }], baselineFailed: [''] } }, UNSKIPPABLE(''), 'commit#'],
    ['an excused id SKIP strips', { ...publishing, hooks: { passed: false, failed: [{ hook: 'ok', error: 'x' }, { hook: ' a', error: 'x' }], baselineFailed: ['ok', ' a'] } }, UNSKIPPABLE(' a'), 'commit#'],
    ['a hook creating a file', { ...publishing, hooks: b => ({ after: [...b.after, '?? build/log'], modifiedBy: ['gen'] }) }, /created or renamed file\(s\): build\/log/, 'commit#'],
    ['a hook creating and staging a file', { ...publishing, hooks: b => ({ after: [...b.after, 'A  new.c'], modifiedBy: ['gen'], snapshotAfter: [...b.snapshotAfter, `644 ${blobOf('new.c')} new.c`] }) },
      /created or renamed file\(s\): new\.c/, 'commit#'],
    ['failing hooks', { ...publishing, hooks: { passed: false } }, /hooks do not pass/, 'commit#'],
    // Every porcelain status shape names the whole path.
    ...[' M other.c', 'M  other.c', 'MM other.c', '?? other.c', ' T other.c'].map(line =>
      [`a tree dirty outside the scope: ${JSON.stringify(line)}`, { ...publishing, hooks: b => ({ before: [...b.before, line], after: [...b.after, line] }) }, OUTSIDE, 'commit#']),
    ['a dead hook agent', { ...publishing, hooks: null }, /hook agent died/, 'commit#'],
    ['protected hook output', { ...publishing, args: { ...publishing.args, protected: '^docs/' }, hooks: gen }, /regenerated a protected path: docs\/boards\.rst/, 'commit#'],
    ['baseline hook output', { ...publishing, hooks: b => ({ after: [...b.after, ' M AGENTS.md'], modifiedBy: ['gen-doc'], snapshotAfter: [...b.snapshotAfter, `644 ${blobOf('AGENTS.md')} AGENTS.md`] }) },
      /regenerated a protected path: AGENTS\.md/, 'commit#'],
    // The committer edited the regenerated file, or the fix, between the hooks and the commit.
    ...['docs/boards.rst', 'src/a.c'].map(path => [`a committed ${path} other than the hooks left`, { ...publishing, hooks: gen, audit: { entries: entries(path) } },
      new RegExp(`differs from what the hooks left: ${path.replace('.', '\\.')}`), 'push#']),
    ['a committed mode other than the hooks left', { ...publishing, audit: { entries: [`100755 blob ${blobOf('src/a.c')}\tsrc/a.c`] } }, /differs from what the hooks left: src\/a\.c/, 'push#'],
    ['a commit the audit cannot read back', { ...publishing, audit: { error: 'HEAD moved from a to b while it was read', parent: '', scope: [], sha: '', entries: [], refusal: '' } },
      /^commit failed audit: the commit could not be read back: HEAD moved/, 'push#'],
    // Build-regenerated paths: a declared plain modification, vouched for by passing hooks that ran, bound by the audit.
    ['an undeclared build modification', { ...regen, args: publishing.args, hooks: b => ({ before: [...b.before, ` M ${CATALOG}`], after: [...b.after, ` M ${CATALOG}`] }) },
      /tree changed outside the fix scope before the hooks ran: hw\/bsp\/family\.json/, 'commit#'],
    ...[`?? ${CATALOG}`, ` D ${CATALOG}`, `MM ${CATALOG}`].map(status => [`build output that is not a plain unstaged modification: ${JSON.stringify(status)}`, plainOnly(status),
      /outside the fix scope before the hooks ran: hw\/bsp\/family\.json/, 'commit#', hooksOver(['src/a.c'])]),
    // Staged by the recheck: the staged refusal fires first, as for any path.
    ['build output staged by the recheck', { ...regen, recheck: { status: [' M src/a.c', `M  ${CATALOG}`], staged: [CATALOG] } }, /already staged by somebody else/, 'commit#'],
    ...[` D ${CATALOG}`, `M  ${CATALOG}`, null].map(line => [`build output turned ${JSON.stringify(line)} when the hooks ran`, { ...regen, hooks: b => catalogAs(b, line) },
      /no longer a plain modification when the hooks ran: hw\/bsp\/family\.json/, 'commit#']),
    ['build output no hook ran over', { ...regen, hooks: { ran: false } }, /regenerated path\(s\) have no hook to vouch for them: hw\/bsp\/family\.json/, 'commit#'],
    ['build output beside failing hooks', { ...regen, hooks: { passed: false } }, /hooks do not pass/, 'commit#'],
    ['build output a hook changed', { ...regen, hooks: b => ({ modifiedBy: ['fmt'], snapshotAfter: [b.snapshotAfter[0], `644 ${'f'.repeat(40)} ${CATALOG}`] }) },
      /a hook changed a regenerated path after the build left it: hw\/bsp\/family\.json/, 'commit#'],
    ['no snapshot of build output', { ...regen, hooks: b => ({ snapshotAfter: [b.snapshotAfter[0]] }) }, /evidence is incomplete: no snapshot for hw\/bsp\/family\.json/, 'commit#'],
    ['a committed build output other than the hooks left', { ...regen, audit: { entries: [`100644 blob ${blobOf('src/a.c')}\tsrc/a.c`, `100644 blob ${'e'.repeat(40)}\t${CATALOG}`] } },
      /differs from what the hooks left: hw\/bsp\/family\.json/, 'push#', (r) => assert.deepEqual(r.result.history[0].reviewPushFailed.generated, [CATALOG])],
    ['protected build output', { ...regen, args: { ...regen.args, protected: '^hw/bsp/' } }, /the build regenerated a protected path: hw\/bsp\/family\.json/, 'hooks#'],
    ['baseline build output', { ...publishing, args: { ...publishing.args, generated: '^\\.github/workflows/' }, recheck: { status: [' M src/a.c', ' M .github/workflows/ci.yml'] } },
      /the build regenerated a protected path: \.github\/workflows\/ci\.yml/, 'hooks#'],
  ]) {
    const r = await run(opts)
    const failed = r.result.history[0].reviewPushFailed
    assert.equal(r.result.reason, 'push-failed', name)
    assert.match(failed.detail, detail, name)
    assert.equal(failed.committed, before === 'push#', `${name}: committed`)
    assert.ok(!r.labels.some(l => l.startsWith(before) || l.startsWith('push#')), `${name}: ${r.labels.join(', ')}`)
    check?.(r)
  }
})

test('a restored state records the generated pattern in its config', async () => {
  const first = await run({ ...regen, args: { ...regen.args, yieldAfterCycle: true, maxCycles: 2 } })
  assert.equal(first.result.state.config.generated, new RegExp('^hw/bsp/family\\.json$').source)
  await assert.rejects(run({ ...publishing, args: { ...publishing.args, yieldAfterCycle: true, maxCycles: 2, state: first.result.state } }), /different arguments/)
})

// reviewer state: one record per auto-running bot, settled by the workflow

const absent = (name, over = {}) => bot(name, { state: 'absent', sha: null, evidence: [], reason: 'nothing on head', ...over })
const quiet = (bots) => ({ findings: [], replies: [], bots })
const THREE = { reviewers: ['greptile', 'coderabbit', 'copilot'] }
const headLine = (logs) => summaries(logs).map(s => s.split('\n')[0])

test('the validator returns only its judgments; the per-bot records, not a done flag, are the harvest\'s (#582)', async () => {
  const { calls } = await run({})
  const schema = calls.find(c => c.label === 'reviews#1').schema
  assert.deepEqual(schema.required, ['fingerprint', 'findings', 'replies'], 'the fingerprint only as proof it read the harvest file')
  assert.deepEqual(Object.keys(schema.properties), ['fingerprint', 'findings', 'replies'], 'no bots, carry or harvest error to copy')
  assert.deepEqual(JSON.parse(body.match(/^const BOT_STATES = (\[.*\])$/m)[1].replaceAll("'", '"')), ['reviewed', 'working', 'queued', 'settled', 'absent', 'unknown', 'harvested'])
})

test('a harvest that leaves an auto-running bot unaccounted for is refused, not read as settled', async () => {
  // The run-7 failure: a bot had no review of the head, and the run said done. harvest.py's sealed records are its own.
  for (const [bots, why] of [
    [[bot('greptile')], /no record for coderabbit/],
  ]) {
    const { result, logs, labels } = await run({ args: THREE, reviews: quiet(bots) })
    assert.equal(result.reason, 'review-report-unusable', `${why}: got ${result.reason}`)
    assert.match(result.detail, why)
    assert.ok(logs.some(l => why.test(l) && l.startsWith('cycle 1: validator report unusable')))
    assert.equal(labels.some(l => l.startsWith('fix:') || l.startsWith('replies#')), false, 'nothing acted on')
    assert.equal(result.rollup.observed.reviews, false, 'a refused report observed nothing')
  }
})

test('a harvest about another head, or with an unusable clock, is refused', async () => {
  for (const [over, why] of [
    [{ headSha: FOREIGN }, /harvest\.py read head c0ffee1, expected 0f1e2d3/],
    [{ observedAt: 'yesterday' }, /observedAt "yesterday" is not a timestamp/],
    [{ headEventAt: 'NaN' }, /headEventAt "NaN" is not a timestamp/],
    [{ headEventAt: at(5) }, /headEventAt .* is after observedAt/],
  ]) {
    const { result } = await run({ reviews: { ...quiet('reviewed'), ...over } })
    assert.equal(result.reason, 'review-report-unusable', `${why}: got ${result.reason}`)
    assert.match(result.detail, why)
  }
})

test('a bot that reported it could not review settles at once, and the summary says so', async () => {
  // Greptile out of credits, CodeRabbit paused: neither will ever review this head.
  const { result, logs } = await run({
    args: THREE,
    reviews: quiet([
      bot('greptile', { state: 'settled', kind: 'limited', evidence: ['review 5107622579'], reason: 'quota limit reached' }),
      bot('coderabbit', { state: 'settled', kind: 'paused', sha: null, evidence: ['sticky 12'], reason: 'reviews paused after 5 commits' }),
    ]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.equal(headLine(logs)[0],
    'cycle 1 summary — CI green, reviews: greptile settled (limited: quota limit reached) · coderabbit settled (paused: reviews paused after 5 commits) · copilot absent (no Copilot review on the head; not waited on)')
})

test('a reviewer that does not auto-run is reported, never waited on', async () => {
  // #82: Copilot's quota notice was a requested reviewer missing from the result.
  const copilot = absent('copilot', { state: 'settled', kind: 'limited', sha: 'head', evidence: ['review 7 on 0f1e2d3c'], reason: 'the requesting user reached the Copilot quota' })
  const { result, logs } = await run({
    args: { reviewers: ['coderabbit', 'copilot', 'code-scanning'] },
    reviews: quiet([bot('coderabbit'), copilot, absent('code-scanning', { state: 'harvested', reason: '0 comment(s) harvested' })]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(result.observation.reviews.bots.map(b => [b.bot, b.state, b.kind]),
    [['coderabbit', 'reviewed', null], ['copilot', 'settled', 'limited'], ['code-scanning', 'harvested', null]])
  assert.equal(headLine(logs)[0], 'cycle 1 summary — CI green, reviews: coderabbit reviewed 0f1e2d3 · ' +
    'copilot settled (limited: the requesting user reached the Copilot quota; not waited on) · code-scanning harvested (0 comment(s) harvested; not waited on)')
  const silent = await run({ args: { reviewers: ['coderabbit', 'copilot'], maxCycles: 2 }, minutesPerCycle: 30, reviews: quiet([bot('coderabbit'), absent('copilot', { state: 'unknown' })]) })
  assert.equal(silent.result.pass, true, 'an unread Copilot waits for nothing')
  const missing = await run({ args: { reviewers: ['coderabbit', 'copilot'] }, reviews: { ...quiet([bot('coderabbit')]), botsWhole: true } })
  assert.equal(missing.result.reason, 'review-report-unusable')
  assert.match(missing.result.detail, /no record for copilot/)
})

test('a silent bot blocks until the cap, then the head is declared unreviewed by it', async () => {
  // One minute between validator dispatches: cycle 3 has waited two.
  const early = await run({ args: { ...THREE, maxCycles: 3 }, reviews: quiet([absent('greptile'), bot('coderabbit')]) })
  assert.equal(early.result.reason, 'reviews-pending')
  assert.equal(early.result.head, HEAD)
  assert.deepEqual(early.result.pending, [absent('greptile', { sha: null })])
  assert.equal(headLine(early.logs)[0], 'cycle 1 summary — CI green, reviews: greptile absent (nothing on head, 10m to cap) · coderabbit reviewed 0f1e2d3 · copilot absent (no Copilot review on the head; not waited on)')
  assert.equal(headLine(early.logs)[2], 'cycle 3 summary — CI green, reviews: greptile absent (nothing on head, 8m to cap) · coderabbit reviewed 0f1e2d3 · copilot absent (no Copilot review on the head; not waited on)')
  assert.ok(early.logs.some(l => l === 'cycle 1: auto-review still pending (greptile absent (nothing on head, 10m to cap)) — re-arming after a wait'))
  assert.ok(early.logs.some(l => l === 'cycle 3: auto-review still pending (greptile absent (nothing on head, 8m to cap)) — cycle budget exhausted'))
  // Ten minutes between dispatches: cycle 2 observes the cap passed.
  const late = await run({ args: { ...THREE, maxCycles: 3 }, minutesPerCycle: 10, reviews: quiet([absent('greptile', { state: 'queued', reason: 'review requested' }), bot('coderabbit')]) })
  assert.equal(late.result.pass, true, late.result.reason)
  assert.equal(late.result.cycles, 2)
  assert.equal(headLine(late.logs)[1], 'cycle 2 summary — CI green, reviews: greptile queued, wait expired after 10m: head unreviewed (review requested) · coderabbit reviewed 0f1e2d3 · copilot absent (no Copilot review on the head; not waited on)')
})

test('a bot seen working waits past the cap', async () => {
  const { result, logs } = await run({
    args: { ...THREE, maxCycles: 2 }, minutesPerCycle: 30,
    reviews: quiet([bot('greptile'), absent('coderabbit', { state: 'working', reason: 'Review in progress' })]),
  })
  assert.equal(result.reason, 'reviews-pending')
  assert.equal(result.pending[0].state, 'working')
  assert.match(headLine(logs)[1], /coderabbit working \(Review in progress\) · copilot absent/)
})

test('an unknown reading unchanged for the cap stops reviews-stuck; a changed one, or another head, starts again', async () => {
  // #82: fifteen cycles re-armed on one unread CodeRabbit state.
  const unread = (reason = 'statuses endpoint 502', evidence = []) => absent('coderabbit', { state: 'unknown', reason, evidence })
  const stuck = await run({ args: { ...THREE, maxCycles: 16 }, minutesPerCycle: 5, reviews: quiet([bot('greptile'), unread()]) })
  assert.equal(stuck.result.reason, 'reviews-stuck')
  assert.equal(stuck.result.cycles, 3, 'ten minutes after first sight of that reading')
  assert.equal(stuck.result.head, HEAD)
  assert.deepEqual(stuck.result.bots, [unread()])
  assert.ok(stuck.logs.includes('cycle 3: auto-review unreadable, unchanged for 10m or more (coderabbit unknown (statuses endpoint 502)) — stopping'), stuck.logs.join('\n'))
  let n = 0
  const moving = await run({ args: { ...THREE, maxCycles: 4 }, minutesPerCycle: 5, reviewsPerCycle: () => quiet([bot('greptile'), unread(`read ${++n}`)]) })
  assert.equal(moving.result.reason, 'reviews-pending', 'each new reading restarts its clock')
  n = 0
  const mixed = await run({ args: { ...THREE, maxCycles: 4 }, minutesPerCycle: 5,
    reviews: quiet([absent('greptile', { state: 'working', reason: 'check run in progress' }), unread()]) })
  assert.equal(mixed.result.reason, 'reviews-pending', 'a bot still working is worth waiting for')
  // Across a resume the reading keeps its first sight; a new head forgets it.
  const a = await run({ args: { ...THREE, maxCycles: 6, yieldAfterCycle: true }, reviews: quiet([bot('greptile'), unread()]) })
  assert.deepEqual(a.result.state.reviewClock.unknown, { coderabbit: { reading: JSON.stringify(['statuses endpoint 502', []]), since: at(0) } })
  const b = await run({ args: { ...THREE, maxCycles: 6, yieldAfterCycle: true, state: a.result.state }, clockOffset: 12, reviews: quiet([bot('greptile'), unread()]) })
  assert.equal(b.result.reason, 'reviews-stuck')
  const other = await run({ args: { ...THREE, maxCycles: 6, yieldAfterCycle: true, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, sha: FOREIGN } }) },
    clockOffset: 12, reviews: quiet([bot('greptile'), unread()]) })
  assert.equal(other.result.reason, 'yielded', 'the old head\'s reading does not count')
  for (const unknown of [{ coderabbit: { reading: 1, since: at(0) } }, { coderabbit: { reading: 'x', since: 'then' } }, { coderabbit: null }, 'x']) {
    await assert.rejects(run({ args: { maxCycles: 3, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, unknown } }) } }), /not a pr-babysit state/)
  }
})

test('the cap runs from the head event when the validator can date it, else from first sight', async () => {
  // Dated: a push fifteen minutes before the first look has already expired.
  const dated = await run({ args: THREE, reviews: { ...quiet([absent('greptile'), bot('coderabbit')]), headEventAt: at(-15) } })
  assert.equal(dated.result.pass, true, dated.result.reason)
  assert.match(headLine(dated.logs)[0], /greptile absent, wait expired after 15m/)
  // Kept: a later harvest that cannot date the event does not fall back to first sight.
  let n = 0
  const kept = await run({
    args: { ...THREE, maxCycles: 2 }, minutesPerCycle: 5,
    reviewsPerCycle: () => ({ ...quiet([absent('greptile'), bot('coderabbit')]), headEventAt: ++n === 1 ? at(-5) : null }),
  })
  assert.equal(kept.result.pass, true, kept.result.reason)
  assert.match(headLine(kept.logs)[1], /greptile absent, wait expired after 10m/)
  // Restarted: a newer event on the same SHA (reopen, ready) starts the wait over.
  n = 0
  const restarted = await run({
    args: { ...THREE, maxCycles: 2 }, minutesPerCycle: 3,
    reviewsPerCycle: () => ({ ...quiet([absent('greptile'), bot('coderabbit')]), headEventAt: ++n === 1 ? at(-8) : at(2) }),
  })
  assert.equal(restarted.result.reason, 'reviews-pending')
  assert.match(headLine(restarted.logs)[1], /greptile absent \(nothing on head, 9m to cap\)/)
})

test('the clock is keyed by head: this run\'s own push starts a new one, a resume keeps it', async () => {
  let n = 0
  const pushed = await run({
    args: { ...THREE, autoPush: true, maxCycles: 2 }, minutesPerCycle: 20,
    reviewsPerCycle: () => ++n === 1 ? { findings: [finding()], replies: [], bots: [bot('greptile'), bot('coderabbit')] }
      : quiet([absent('greptile'), bot('coderabbit')]),
  })
  assert.equal(pushed.result.reason, 'reviews-pending', 'twenty minutes since first sight of the old head do not count against the new one')
  assert.deepEqual(pushed.result.state.reviewClock, { sha: shaFor(1), eventAt: null, since: at(20) })
  const a = await run({ args: { ...THREE, autoPush: true, maxCycles: 3, yieldAfterCycle: true }, reviews: quiet([absent('greptile'), bot('coderabbit')]) })
  assert.equal(a.result.reason, 'yielded')
  assert.deepEqual(a.result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0) })
  const b = await run({ args: { ...THREE, autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: a.result.state }, clockOffset: 10, reviews: quiet([absent('greptile'), bot('coderabbit')]) })
  assert.equal(b.result.pass, true, `${b.result.reason}: the wait began in the previous launch`)
  assert.equal(b.result.state.reviewClock.since, at(0))
  await assert.rejects(run({ args: { ...THREE, maxCycles: 3, state: seal({ ...a.result.state, reviewClock: { sha: HEAD, since: 'never' } }) } }), /not a pr-babysit state/)
})

test('settled bots forgive neither a valid finding nor a reply owed, and debt outranks a silent bot', async () => {
  const fixed = await run({ args: { ...THREE, autoPush: true }, reviews: { findings: [finding()], replies: [], bots: 'reviewed' } })
  assert.ok(fixed.labels.some(l => l.startsWith('fix:')), 'the valid finding is fixed')
  const owed = await run({
    args: { ...THREE, autoPush: false, maxCycles: 1 },
    reviews: { findings: [invalidFinding({ commentId: 5 })], replies: [], bots: [absent('greptile'), bot('coderabbit')] },
  })
  assert.equal(owed.result.reason, 'deferred-replies-unresolved')
})

test('a last cycle that pushed reports the budget spent, not old-head records on the new head', async () => {
  const { result } = await run({
    args: { ...THREE, autoPush: true, maxCycles: 1 },
    reviews: { findings: [finding()], replies: [], bots: [absent('greptile', { state: 'working', reason: 'Review in progress' }), bot('coderabbit')] },
  })
  assert.equal(result.state.expectedHead, shaFor(1))
  assert.equal(result.reason, 'budget-exhausted')
  assert.equal(result.pending, undefined)
})

test('a push in a yielding launch leaves the old clock; the resume starts a new one on the pushed head', async () => {
  const a = await run({
    args: { ...THREE, autoPush: true, maxCycles: 3, yieldAfterCycle: true },
    reviews: { findings: [finding()], replies: [], bots: [absent('greptile'), bot('coderabbit')] },
  })
  assert.equal(a.result.state.expectedHead, shaFor(1))
  assert.equal(a.result.state.reviewClock.sha, HEAD)
  const b = await run({
    args: { ...THREE, autoPush: true, maxCycles: 3, yieldAfterCycle: true, state: a.result.state }, clockOffset: 20,
    preflight: { head: shaFor(1), prHead: shaFor(1) },
    reviews: quiet([absent('greptile'), bot('coderabbit')]),
  })
  assert.equal(b.result.reason, 'yielded', `${b.result.reason}: twenty minutes on the old head do not count`)
  assert.deepEqual(b.result.state.reviewClock, { sha: shaFor(1), eventAt: null, since: at(20) })
})

const MANUAL = 'Review skipped: manual review required for this OSS repository'
const skippedCr = (reason = MANUAL) => bot('coderabbit', { state: 'settled', kind: 'skipped', sha: null, evidence: ['status CodeRabbit'], reason })
const triggers = (labels) => labels.filter(l => l.startsWith('crtrigger#'))

test('coderabbitTrigger ticks the Trigger review box on a manual-review skip, then waits for the review', async () => {
  let n = 0
  const { result, logs, labels, calls } = await run({
    args: { coderabbitTrigger: true, maxCycles: 3 },
    reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.equal(result.cycles, 2)
  assert.deepEqual(triggers(labels), ['crtrigger#1'])
  const call = calls.find(c => c.label === 'crtrigger#1')
  assert.ok(call.prompt.includes(`coderabbit_trigger.py --pr 3888 --repo 'hathach/tinyusb' --head ${HEAD}\``), call.prompt)
  assert.deepEqual([call.agentType, call.model, call.phase], ['relay', 'haiku', 'Push'])
  assert.ok(logs.includes('cycle 1: crtrigger#1: ticked (comment 5)'), logs.join('\n'))
  assert.equal(headLine(logs)[0], `cycle 1 summary — CI green, reviews: coderabbit review triggered (${MANUAL}, 10m to cap)`)
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), triggeredAt: at(0) })
  assert.deepEqual(result.observation.launchActions.map(a => a.botAsks),
    [[{ bot: 'coderabbit', kind: 'tick', outcome: 'ticked', commentId: 5, at: at(0), sha: HEAD }], undefined], 'the tick is a receipt of its cycle (#272)')
  assert.equal(result.coderabbitAsk, undefined, 'a pass names no ask')
})

test('a head is triggered once, across cycles and a resumed state, and stops unreviewed after the cap', async () => {
  const capped = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, reviews: quiet([skippedCr()]) })
  assert.equal(capped.result.reason, 'coderabbit-unreviewed')
  assert.equal(capped.result.cycles, 3)
  assert.deepEqual(triggers(capped.labels), ['crtrigger#1'])
  assert.equal(headLine(capped.logs)[2], `cycle 3 summary — CI green, reviews: coderabbit settled (skipped: ${MANUAL}; no review 10m after its trigger)`)
  const a = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }, crTrigger: { outcome: 'already', detail: 'comment 5', commentId: 5 }, reviews: quiet([skippedCr()]) })
  assert.equal(a.result.reason, 'yielded')
  assert.equal(a.result.state.reviewClock.triggeredAt, at(0))
  const b = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true, state: a.result.state }, clockOffset: 3, reviews: quiet([skippedCr()]) })
  assert.equal(b.result.reason, 'yielded', 'three minutes since the trigger: still waiting')
  assert.deepEqual(triggers(b.labels), [])
  await assert.rejects(run({ args: { maxCycles: 3, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, triggeredAt: 'never' } }) } }), /not a pr-babysit state/)
  // The cap runs from when the script finished, not from the harvest before it.
  const late = await run({ args: { coderabbitTrigger: true, maxCycles: 5 }, minutesPerCycle: 5, crTrigger: { outcome: 'ticked', detail: 'comment 5', commentId: 5, at: at(4) }, reviews: quiet([skippedCr()]) })
  assert.equal(late.result.reason, 'coderabbit-unreviewed')
  assert.equal(late.result.cycles, 4)
  assert.equal(late.result.state.reviewClock.triggeredAt, at(4))
  assert.equal(headLine(late.logs)[2], `cycle 3 summary — CI green, reviews: coderabbit review triggered (${MANUAL}, 4m to cap)`)
})

test('a recheck that finds no skip waits for the next harvest, which reads the review or stops unreviewed', async () => {
  const notSkipped = { outcome: 'notSkipped', detail: "CodeRabbit status is pending 'Review in progress'" }
  let n = 0
  const reviewed = await run({ args: { coderabbitTrigger: true, maxCycles: 3 }, crTrigger: notSkipped, reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : bot('coderabbit')]) })
  assert.equal(reviewed.result.pass, true, reviewed.result.reason)
  assert.equal(reviewed.result.cycles, 2)
  assert.ok(reviewed.logs.includes("cycle 1: crtrigger#1: notSkipped (CodeRabbit status is pending 'Review in progress')"), reviewed.logs.join('\n'))
  assert.equal(headLine(reviewed.logs)[0], `cycle 1 summary — CI green, reviews: coderabbit review triggered (${MANUAL}, 10m to cap)`)
  const capped = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, crTrigger: notSkipped, reviews: quiet([skippedCr()]) })
  assert.equal(capped.result.reason, 'coderabbit-unreviewed')
  assert.equal(capped.result.cycles, 3)
  assert.deepEqual(triggers(capped.labels), ['crtrigger#1'])
})

test('a CodeRabbit queued after its trigger waits out the cap from the trigger, not from an older head event', async () => {
  const queued = absent('coderabbit', { state: 'queued', reason: 'review requested' })
  let n = 0
  const perCycle = () => ({ ...quiet([++n === 1 ? skippedCr() : queued]), headEventAt: at(-20) })
  const early = await run({ args: { coderabbitTrigger: true, maxCycles: 2 }, reviewsPerCycle: perCycle })
  assert.equal(early.result.reason, 'reviews-pending')
  assert.deepEqual(early.result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'tick', at: at(0) }] }, 'any stop with CodeRabbit unreviewed says it (#272)')
  assert.equal(headLine(early.logs)[1], 'cycle 2 summary — CI green, reviews: coderabbit queued (review requested, 9m to cap)')
  n = 0
  const late = await run({ args: { coderabbitTrigger: true, maxCycles: 3 }, minutesPerCycle: 5, reviewsPerCycle: perCycle })
  assert.equal(late.result.reason, 'coderabbit-unreviewed')
  assert.equal(headLine(late.logs)[2], 'cycle 3 summary — CI green, reviews: coderabbit queued, wait expired after 10m: head unreviewed (review requested)')
})

test('a manual-review skip read from a check run and its summary is ticked like the status one (#324)', async () => {
  let n = 0
  const viaRun = 'Review skipped: manual review required (check run; comment 5 holds an unticked Trigger review box)'
  const { result, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 3 }, reviewsPerCycle: () => quiet([++n === 1 ? skippedCr(viaRun) : bot('coderabbit')]) })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(triggers(labels), ['crtrigger#1'])
})

test('a skip that reads otherwise once its box is ticked is still waited on from the tick', async () => {
  let n = 0
  const other = 'check run skipped: Review skipped'
  const { result, labels, logs } = await run({ args: { coderabbitTrigger: true, maxCycles: 4 },
    reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : n === 2 ? skippedCr(other) : bot('coderabbit')]) })
  assert.equal(result.pass, true, result.reason)
  assert.equal(result.cycles, 3)
  assert.deepEqual([triggers(labels), requests(labels)], [['crtrigger#1'], []])
  assert.ok(headLine(logs)[1].includes(`coderabbit review triggered (${other},`), headLine(logs)[1])
})

test('no trigger without coderabbitTrigger or for another skip, and the switch needs autoPush and coderabbit auto-running', async () => {
  for (const [args, reason, want] of [[{}, MANUAL, undefined], [{ coderabbitTrigger: true }, 'Review skipped: draft pull request', 'coderabbit-unreviewed'],
    [{ coderabbitTrigger: true }, 'check run skipped: Review skipped', 'coderabbit-unreviewed']]) {
    const { result, labels } = await run({ args, reviews: quiet([skippedCr(reason)]) })
    assert.equal(result.reason, want, 'a review the switch asked for is required, whatever the skip')
    assert.deepEqual(triggers(labels), [])
  }
  await assert.rejects(run({ args: { autoPush: false, coderabbitTrigger: true } }), /coderabbitTrigger ticks CodeRabbit's Trigger review box: it needs autoPush/)
  await assert.rejects(run({ args: { coderabbitTrigger: 'yes' } }), /coderabbitTrigger must be a boolean/)
  await assert.rejects(run({ args: { reviewers: ['greptile'], coderabbitTrigger: true } }), /coderabbitTrigger needs coderabbit in autoRun/)
})

const limitedCr = (retryAt, evidence = ['stub limit']) => bot('coderabbit', { state: 'settled', kind: 'limited', evidence, reason: 'Review rate limited', retryAt })
const requests = (labels) => labels.filter(l => l.startsWith('crrequest#'))

test('a rate-limited CodeRabbit waits past maxCycles for its reset and then its review', async () => {
  let n = 0
  const { result, logs, labels, calls, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.equal(result.cycles, 3)
  assert.equal(result.state.cyclesUsed, 1, 'only the concluding cycle is charged')
  assert.equal(result.state.lastCycle, 3)
  assert.deepEqual(requests(labels), ['crrequest#2'])
  assert.ok(calls.find(c => c.label === 'crrequest#2').prompt.includes(`--request --not-before '${atSeconds(21)}'`))
  assert.deepEqual(napMs, [21, 10].map(m => m * 60000))
  assert.equal(headLine(logs)[1], 'cycle 2 summary — CI green, reviews: coderabbit review triggered (Review rate limited, 10m to cap)')
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), limitSeen: at(0), requests: 1,
    request: { at: at(21), retryAt: at(20), tried: at(21) } }, 'reviewed, its turn is given up')
  assert.deepEqual(result.observation.launchActions[1].botAsks, [{ bot: 'coderabbit', kind: 'request', outcome: 'requested', commentId: 99, at: at(21), sha: HEAD }])
})

// #591: hathach/tinyusb#4613's collaborator objection, as harvest.py lists it.
const OBJECTION = { kind: 'inline', id: 4682479462, author: 'HiFiPhile', url: 'https://github.com/hathach/tinyusb/pull/4613#discussion_r4682479462',
  path: 'src/a.c', line: 1, createdAt: at(0), digest: 'a1b2c3d4e5f6' }
const WRITES = /^(fix:|replies#|resolve#|defer#|push#|adopt:push|crtrigger#|crrequest#|greptile#|sonar#|ci:judge#)/

test('a trusted person\'s comment waiting for an answer stops the launch before any trigger, fix, reply or push (#591)', async () => {
  // The validator's report carries no humanWaiting: only the sealed read gates.
  const reviews = { ...oneValid, findings: [finding(), invalidFinding({ commentId: 2 })], replies: [{ commentId: 2, body: 'not so' }] }
  const { result, labels, logs, calls } = await run({ reviews, humans: [OBJECTION], args: { autoPush: true, coderabbitTrigger: true, maxCycles: 4 } })
  assert.deepEqual([result.pass, result.reason, result.humanWaiting], [false, 'human-review-pending', [OBJECTION]])
  assert.equal(result.cycles, 1)
  assert.deepEqual(labels.filter(l => WRITES.test(l)), [], labels.join(', '))
  assert.ok(logs.some(l => l.includes('wait for an answer (HiFiPhile: https://github.com/hathach/tinyusb/pull/4613#discussion_r4682479462)') &&
    l.includes("they are the human's to settle")), logs.join('\n'))
  assert.equal(result.state.debt.length, 0, 'no bot finding owed for it')
  assert.ok(result.rollup.rows.every(r => r.commentId !== OBJECTION.id), 'never a findings row')
  assert.match(calls.find(c => c.label === 'humans#1').prompt, /--reviewers '' --probe`/)
  assert.equal('humanWaiting' in calls.find(c => c.label === 'reviews#1').schema.properties, false, 'no model reports it')
  // Answered or resolved, a relaunch on the same state goes on.
  // The full harvest's own humanWaiting, read before the gate's read came back clear, neither gates nor enters the report.
  const again = await run({ reviews, harvestWaiting: [OBJECTION], args: { autoPush: true, maxCycles: 4, state: result.state } })
  assert.notEqual(again.result.reason, 'human-review-pending')
  const read = again.result.history.filter(h => h.reviews)
  assert.ok(read.length && read.every(h => !('humanWaiting' in h.reviews)), JSON.stringify(read.map(h => Object.keys(h.reviews))))
  assert.ok(again.labels.some(l => l.startsWith('fix:')), 'the bots\' findings are worked once it is settled')
})

test('reviewers: [] still reads the people\'s comments, and a failed read stops as a failed harvest (#591)', async () => {
  const waiting = await run({ args: { reviewers: [] }, humans: [OBJECTION] })
  assert.deepEqual([waiting.result.reason, waiting.result.humanWaiting], ['human-review-pending', [OBJECTION]])
  assert.deepEqual(waiting.labels.filter(l => /^(reviews|humans)/.test(l)), ['humans#1'])
  const failed = await run({ args: { reviewers: [] }, humans: { error: 'gh api graphql: HTTP 401: Bad credentials' } })
  assert.deepEqual([failed.result.reason, failed.result.detail], ['harvest-failed', 'gh api graphql: HTTP 401: Bad credentials'])
  assert.deepEqual(failed.labels.filter(l => /^(reviews|humans)/.test(l)), ['humans#1', 'humans#1.again'], 'read twice, as the validator does')
  const dead = await run({ args: { reviewers: [] }, humans: null })
  assert.equal(dead.result.reason, 'harvest-failed', 'never an empty list')
})

test('an unpublished adoption reads the people\'s comments before its push, and a waiting one stops it unpushed (#591)', async () => {
  const state = adoptionState()
  const { result, labels } = await run({ args: adoptionArgs(state, { autoPush: true }), preflight: { head: ADOPT, prHead: HEAD }, humans: [OBJECTION] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]])
  assert.deepEqual(labels.slice(0, 3), ['preflight', 'adopt:audit', 'adopt:humans'])
  assert.deepEqual(labels.filter(l => WRITES.test(l)), [], labels.join(', '))
  assert.equal(result.history[result.history.length - 1].adoption, undefined, 'nothing attempted, so no publication to settle')
  assert.equal(result.state.pending, null)
  assert.equal(result.state.expectedHead, HEAD)
  const published = await run({ args: adoptionArgs(adoptionState()), preflight: { head: ADOPT, prHead: ADOPT } })
  assert.equal(published.labels.includes('adopt:humans'), false, 'an adoption already published pushes nothing: the cycle\'s read covers it')
})

test('a person\'s comment arriving during a quota wait stops the probed cycle (#591)', async () => {
  const { result, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    humans: (label) => label.startsWith('humans#2') ? [OBJECTION] : [], reviewsPerCycle: () => quiet([limitedCr(at(20))]) })
  assert.deepEqual(labels.filter(l => /^(reviews|humans)/.test(l)).sort(), ['humans#1', 'humans#2', 'reviews#1', 'reviews:harvest#1', 'reviews:probe#2'])
  assert.deepEqual([result.reason, result.humanWaiting, result.cycles], ['human-review-pending', [OBJECTION], 2])
  assert.deepEqual(labels.filter(l => WRITES.test(l)), [], 'the probe is a read; nothing was asked either')
})

test('a person\'s waiting comment holds the CI judge, so a red CI is not re-run over it (#591)', async () => {
  const { result, labels } = await run({ reviews: WAITING, ci: redWith(RIG).ci, judge: rerunAll, humans: [OBJECTION], args: { autoPush: true, maxCycles: 2 } })
  assert.equal(result.reason, 'human-review-pending')
  assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [])
  assert.equal(result.history[0].ciReran, undefined)
  const failed = await run({ reviews: WAITING, ci: redWith(RIG).ci, judge: rerunAll, humans: { error: 'gh api graphql: HTTP 502' }, args: { autoPush: true, maxCycles: 2 } })
  assert.equal(failed.result.reason, 'harvest-failed')
  assert.deepEqual(failed.labels.filter(l => l.startsWith('ci:judge#')), [], 'an unread list holds it too')
  const clear = await run({ reviews: WAITING, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 1 } })
  assert.equal(clear.result.history[0].ciReran, 1, 'a clear read lets the judge re-run it')
})

test('a person\'s comment the CI judge\'s read finds before the review lane reaches its fixes holds the fix writer (#591)', async () => {
  const { result, labels } = await run({ reviews: oneValid, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2 },
    reviewsWait: afterReviewLane('humans#1-judge'), humans: (label) => label.startsWith('humans#1-judge') ? [OBJECTION] : [] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.ok(labels.indexOf('humans#1-judge') < labels.indexOf('reviews#1'), labels.join(', '))
  assert.deepEqual(labels.filter(l => WRITES.test(l)), [], labels.join(', '))
})

test('a person\'s comment the CI judge\'s read finds while the review lane checks its fix scope holds the fix writer (#591)', async () => {
  const { result, labels } = await run({ reviews: oneValid, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2 },
    scopeWait: afterReviewLane('humans#1-judge'), humans: (label) => label.startsWith('humans#1-judge') ? [OBJECTION] : [] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.ok(labels.indexOf('scope:check') >= 0 && labels.indexOf('scope:check') < labels.indexOf('humans#1-judge'), labels.join(', '))
  assert.deepEqual(labels.filter(l => WRITES.test(l) || /^(check:|build|commit#)/.test(l)), [], `${labels.join(', ')}: nothing edited, built or committed`)
  assert.equal(result.state.pending, null)
})

// #608: a person's comment the CI judge records outranks fixes-withheld, the withheld fixes and any publication named.
test('a person\'s comment the CI judge\'s read finds while fix notes beside a withheld fix are posted stops human-review-pending (#608)', async () => {
  const trace = []
  const { result, labels } = await run({ args: { ...PROTECTED, maxCycles: 2 }, reviews: beside(finding({ commentId: 2, file: 'src/b.c' })),
    ci: redWith(RIG).ci, judge: rerunAll, trace,
    humans: async (label) => {
      if (!label.startsWith('humans#1-judge')) return []
      await afterReviewLane('resolve#1')(trace)
      return [OBJECTION]
    } })
  const why = labels.join(', ')
  const push = result.history[0].reviewPush
  assert.deepEqual([result.reason, result.humanWaiting, result.withheld, push.pass, push.sha],
    ['human-review-pending', [OBJECTION], WITHHELD_ONE, true, shaFor(1)], why)
  assert.ok(labels.includes('push#1-review') && labels.includes('resolve#1'), `${why}: the publication stands`)
  assert.equal(result.state.expectedHead, shaFor(1), why)
  assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], why)
})

test('a person\'s comment the CI judge\'s read finds while a fix scope beside a withheld fix is checked names the withheld fix (#608)', async () => {
  const { result, labels } = await run({ args: { ...PROTECTED, maxCycles: 2 }, reviews: beside(finding({ commentId: 2, file: 'src/b.c' })),
    ci: redWith(RIG).ci, judge: rerunAll, scopeWait: afterReviewLane('humans#1-judge'),
    humans: (label) => label.startsWith('humans#1-judge') ? [OBJECTION] : [] })
  const why = labels.join(', ')
  assert.deepEqual([result.reason, result.humanWaiting, result.withheld], ['human-review-pending', [OBJECTION], WITHHELD_ONE], why)
  assert.ok(labels.indexOf('scope:check') >= 0 && labels.indexOf('scope:check') < labels.indexOf('humans#1-judge'), why)
  assert.deepEqual(labels.filter(l => WRITES.test(l) || /^(check:|build|commit#)/.test(l)), [], `${why}: nothing edited, built or committed`)
})

test('a person\'s comment the CI judge\'s read finds while a review push reads the people\'s comments holds the push (#591)', async () => {
  const trace = []
  let judged = false
  const { result, labels } = await run({ reviews: oneValid, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2 }, trace,
    // The judge's read comes back held while the push's own read is out, which then comes back clear.
    humans: async (label) => {
      if (label.startsWith('humans#1-judge')) {
        for (let i = 0; i < 1000 && !trace.some(c => c.label.startsWith('humans#1-review')); i++) await tick()
        judged = true
        return [OBJECTION]
      }
      if (label.startsWith('humans#1-review')) for (let i = 0; i < 1000 && !judged; i++) await tick()
      for (let i = 0; i < 20; i++) await tick()
      return []
    } })
  const why = labels.join(', ')
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
  assert.ok(labels.includes('humans#1-review') && judged, why)
  assert.deepEqual(labels.filter(l => /^(push|resolve)#/.test(l)), [], `${why}: nothing pushed over it`)
  assert.deepEqual(result.state.pending, { sha: shaFor(1), parent: HEAD, lane: 'review', stage: 'push-held' }, `${why}: the commit is the caller's to adopt`)
  assert.equal(result.history[0].reviewPushFailed.held, true, why)
  assert.equal(result.state.expectedHead, HEAD, why)
})

test('a person\'s comment arriving while the CI lane reads its inventory and evidence holds the CI judge (#591)', async () => {
  const opts = { reviews: WAITING, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 1 } }
  for (const humans of [[OBJECTION], { error: 'gh api graphql: HTTP 502' }]) {
    const { result, labels, logs } = await run({ ...opts, humans: (label) => label.startsWith('humans#1-judge') ? humans : [] })
    assert.equal(result.reason, Array.isArray(humans) ? 'human-review-pending' : 'harvest-failed', labels.join(', '))
    assert.ok(labels.indexOf('humans#1-judge') > labels.indexOf('ci:collect#1.f'), labels.join(', '))
    assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], labels.join(', '))
    assert.equal(result.history[0].ciReran, undefined)
    assert.ok(logs.some(l => l.includes("cycle 1: 1 failing CI check(s) left unjudged — the people's comments did not read clear")), logs.join('\n'))
  }
  const clear = await run(opts)
  assert.ok(clear.labels.indexOf('humans#1-judge') < clear.labels.indexOf('ci:judge#1'), clear.labels.join(', '))
  assert.equal(clear.result.history[0].ciReran, 1, 'both reads clear, the judge re-runs it')
})

test('a review push or hold landing while the CI judge reads the people\'s comments leaves the judge undispatched (#591)', async () => {
  // The judge's own read waits until the review lane has pushed, or been held by its read before the push.
  const holdJudgeUntil = (step, trace, review) => async (label) => {
    if (label.startsWith('humans#1-judge')) await afterReviewLane(step)(trace)
    return label.startsWith('humans#1-review') ? review : []
  }
  for (const [name, step, review] of [['pushed', 'push#1-review', []], ['held', 'humans#1-review', [OBJECTION]]]) {
    const trace = []
    const { result, labels } = await run({ reviews: oneValid, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 1 },
      trace, humans: holdJudgeUntil(step, trace, review) })
    const why = `${name}: ${labels.join(', ')}`
    assert.ok(labels.indexOf('humans#1-judge') < labels.indexOf(step), why)
    assert.equal(labels.some(l => /^push#/.test(l)), name === 'pushed', why)
    if (name === 'held') assert.equal(result.reason, 'human-review-pending', why)
    assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], why)
    assert.equal(result.history[0].ciReran, undefined, why)
  }
})

test('a rate limit the review lane meets while the CI judge reads the people\'s comments leaves the judge undispatched', async () => {
  // The harvest waits for the judge's read, which waits for the harvest's refusal.
  let refused = false
  const { result, labels } = await run({ ci: redWith(RIG).ci, judge: rerunAll, args: { maxCycles: 4 },
    reviewsWait: afterReviewLane('humans#1-judge'), reviewsPerCycle: () => { refused = true; return LIMITED_REVIEWS },
    humans: async (label) => {
      if (label.startsWith('humans#1-judge')) for (let i = 0; i < 1000 && !refused; i++) await tick()
      for (let i = 0; i < 20; i++) await tick()
      return []
    } })
  assert.ok(labels.includes('humans#1-judge'), labels.join(', '))
  assert.deepEqual([result.reason, result.rateLimit], ['github-rate-limited', LIMITED_REVIEWS.rateLimit], labels.join(', '))
  assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], labels.join(', '))
  assert.equal(result.history[0].ciReran, undefined)
})

test('a review push held for a person\'s comment holds the CI judge too, though the cycle\'s read was clear (#591)', async () => {
  for (const humans of [[OBJECTION], { error: 'gh api graphql: HTTP 502' }]) {
    const { result, labels } = await run({ reviews: oneValid, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2 },
      humans: (label) => label.startsWith('humans#1-review') ? humans : [], evidence: afterReviewLane('humans#1-review') })
    assert.equal(result.reason, Array.isArray(humans) ? 'human-review-pending' : 'harvest-failed', labels.join(', '))
    assert.deepEqual(labels.filter(l => /^push#/.test(l)), [], labels.join(', '))
    assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], labels.join(', '))
    assert.equal(result.history[0].ciReran, undefined)
  }
})

test('a person\'s comment arriving while a lane fixes or commits stops its push, the commit left unpublished (#591)', async () => {
  const lanes = { review: { reviews: oneValid }, ci: { reviews: { findings: [], replies: [], bots: 'reviewed' }, ci: redWith(REAL).ci } }
  for (const [lane, opts] of Object.entries(lanes)) {
    // Arriving while the writer fixes, or while the hooks and commit run: read at the push, after the audit.
    for (const step of ['fix:', 'hooks#', 'commit#', 'audit#']) {
      const trace = []
      const { result, labels } = await run({ ...opts, trace, humans: () => trace.some(c => c.label.startsWith(step)) ? [OBJECTION] : [] })
      const why = `${lane}, during ${step}: ${labels.join(', ')}`
      assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
      assert.ok(labels.indexOf(`humans#1-${lane}`) > labels.indexOf(`audit#1-${lane}`), why)
      assert.deepEqual(labels.filter(l => /^(push|resolve)#/.test(l)), [], why)
      assert.deepEqual(result.state.pending, { sha: shaFor(1), parent: HEAD, lane, stage: 'push-held' }, `${why}: the commit is the caller's to adopt`)
      assert.equal(result.history[0][`${lane}PushFailed`].held, true, why)
      assert.equal(result.state.expectedHead, HEAD, why)
    }
    const failed = await run({ ...opts, humans: (label) => label === 'humans#1' ? [] : { error: 'gh api graphql: HTTP 502' } })
    assert.deepEqual([failed.result.reason, failed.result.detail], ['harvest-failed', 'gh api graphql: HTTP 502'], lane)
    assert.deepEqual(failed.labels.filter(l => /^push#/.test(l)), [], `${lane}: an unread list holds the push too`)
    const clear = await run(opts)
    assert.deepEqual(clear.labels.filter(l => l.startsWith('humans#')),
      ['humans#1', ...(lane === 'ci' ? ['humans#1-judge'] : []), `humans#1-${lane}`, ...(lane === 'review' ? ['humans#1-resolve'] : [])],
      `${lane}: one read at the push boundary, after the CI judge's own`)
  }
})

test('a person\'s comment arriving with a review push holds its fix notes (#591)', async () => {
  const trace = []
  const { result, labels } = await run({ reviews: oneValid, trace, humans: () => trace.some(c => c.label.startsWith('push#')) ? [OBJECTION] : [] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.ok(labels.includes('push#1-review'))
  assert.deepEqual(labels.filter(l => l.startsWith('resolve#')), [], 'no fix note posted over it')
  assert.equal(result.state.pending, null, 'the push landed')
  assert.equal(result.state.expectedHead, shaFor(1))
})

test('fix notes a person\'s comment held after their push are posted, citing the commit, once a relaunch reads it answered (#594)', async () => {
  const trace = []
  const first = await run({ reviews: oneValid, trace, humans: () => trace.some(c => c.label.startsWith('push#')) ? [OBJECTION] : [] })
  assert.equal(first.result.reason, 'human-review-pending')
  assert.deepEqual(first.result.rollup.rows.map(r => r.reply), [{ how: 'fixNote', replyId: null, settled: false, error: 'held for the people\'s comments, not posted' }])
  const stale = { findings: [finding({ verdict: 'stale', fixedBy: shaFor(1) })], replies: [{ commentId: 1, body: 'already fixed' }], bots: 'reviewed' }
  const { calls, labels } = await resumeAt(first.result.state, { reviews: stale, args: { maxCycles: 4 } })
  assert.deepEqual(notedOf(calls.find(c => /^reviews#\d+$/.test(c.label)).prompt), [{ commentId: 1, sha: shaFor(1) }], labels.join(', '))
  const notes = labels.filter(l => l.startsWith('resolve#'))
  assert.equal(notes.length, 1, labels.join(', '))
  assert.deepEqual(manifestOf(calls, notes[0]).map(x => x.body), [`Fixed in ${shaFor(1)}.\n\n- src/a.c:1`])
  assert.deepEqual(labels.filter(l => l.startsWith('replies#')), [], 'no "already fixed" reply')
})

test('a person\'s comment arriving while the validator judges holds its refutations and deferrals (#591)', async () => {
  const refuting = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not a bug' }], bots: 'reviewed' }
  for (const [what, opts] of [['replies', { reviews: refuting }], ['defer', { reviews: oneValid, args: { deferrals: [deferral()] } }]]) {
    for (const humans of [[OBJECTION], { error: 'gh api graphql: HTTP 502' }]) {
      const { result, labels } = await run({ ...opts, humans: (label) => label.startsWith(`humans#1-${what}`) ? humans : [] })
      const why = `${what}: ${labels.join(', ')}`
      assert.equal(result.reason, Array.isArray(humans) ? 'human-review-pending' : 'harvest-failed', why)
      assert.ok(labels.indexOf(`humans#1-${what}`) > labels.indexOf('reviews#1'), why)
      assert.deepEqual(labels.filter(l => /^(replies|defer|resolve)#/.test(l)), [], `${why}: nothing posted over it`)
    }
    const clear = await run(opts)
    assert.deepEqual(clear.labels.filter(l => l.startsWith('humans#')), ['humans#1', `humans#1-${what}`], what)
    assert.ok(clear.labels.includes(`${what}#1`), `${what}: posted once the read is clear`)
  }
})

test('a refutation or deferral held for a person\'s comment holds a CI judge whose clear read lands after it (#591)', async () => {
  const refuting = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not a bug' }], bots: 'reviewed' }
  for (const [what, opts] of [['replies', { reviews: refuting }], ['defer', { reviews: oneValid, args: { deferrals: [deferral()] } }]]) {
    const trace = []
    const { result, labels } = await run({ ...opts, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2, ...opts.args }, trace,
      // Each read waits for the other to be out: the judge's comes back clear only after the hold.
      humans: async (label) => {
        if (label.startsWith('humans#1-judge')) await afterReviewLane(`humans#1-${what}`)(trace)
        if (!label.startsWith(`humans#1-${what}`)) return []
        for (let i = 0; i < 1000 && !trace.some(c => c.label.startsWith('humans#1-judge')); i++) await tick()
        return [OBJECTION]
      } })
    const why = `${what}: ${labels.join(', ')}`
    assert.ok(labels.includes('humans#1-judge'), why)
    assert.equal(result.reason, 'human-review-pending', why)
    assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], why)
    assert.equal(result.history[0].ciReran, undefined, why)
  }
})

test('a person\'s comment the CI judge\'s read finds before or during a refutation, deferral or fix-note read holds that batch (#591)', async () => {
  const refuting = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'not a bug' }], bots: 'reviewed' }
  const batches = [['replies', { reviews: refuting }], ['defer', { reviews: oneValid, args: { deferrals: [deferral()] } }], ['resolve', { reviews: oneValid }]]
  for (const [what, opts] of batches) {
    for (const when of ['during', 'before']) {
      const trace = []
      let judged = false
      const { result, labels } = await run({ ...opts, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, maxCycles: 2, ...opts.args }, trace,
        // The judge's read comes back held while the PR state read just before the batch's gate is out (before), or while the
        // batch's own read is out (during); either read then comes back clear. Held any earlier, the lane stops before its gate.
        humans: async (label) => {
          if (label.startsWith('humans#1-judge')) {
            await afterReviewLane(when === 'before' ? `prstate#1-${what}` : `humans#1-${what}`)(trace)
            judged = true
            return [OBJECTION]
          }
          if (label.startsWith(`humans#1-${what}`)) await waitFor(() => judged)
          for (let i = 0; i < 20; i++) await tick()
          return []
        },
        prState: async (label) => {
          if (when === 'before' && label.startsWith(`prstate#1-${what}`)) await waitFor(() => judged)
          return 'OPEN'
        } })
      const why = `${what}, ${when}: ${labels.join(', ')}`
      assert.ok(judged && labels.includes(`prstate#1-${what}`), `${why}: the batch reached its gate`)
      assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
      assert.deepEqual(labels.filter(l => /^(replies|defer|resolve)#/.test(l)), [], `${why}: nothing posted over it`)
      assert.equal(labels.includes(`humans#1-${what}`), when === 'during', `${why}: a hold already recorded needs no read`)
    }
  }
})

test('a fix note restored from a held launch is posted only after a fresh read of the people\'s comments (#594)', async () => {
  const trace = []
  const first = await run({ reviews: oneValid, trace, humans: () => trace.some(c => c.label.startsWith('push#')) ? [OBJECTION] : [] })
  assert.equal(first.result.reason, 'human-review-pending')
  const stale = { findings: [finding({ verdict: 'stale', fixedBy: shaFor(1) })], replies: [], bots: 'reviewed' }
  const again = []
  const { result, labels } = await resumeAt(first.result.state, { reviews: stale, args: { maxCycles: 4 }, trace: again,
    humans: () => again.some(c => /^reviews#\d+$/.test(c.label)) ? [OBJECTION] : [] })
  assert.equal(result.reason, 'human-review-pending', labels.join(', '))
  assert.ok(labels.includes('humans#2-resolve'), labels.join(', '))
  assert.deepEqual(labels.filter(l => l.startsWith('resolve#')), [], 'nothing posted over it')
  const clear = await resumeAt(first.result.state, { reviews: stale, args: { maxCycles: 4 } })
  assert.ok(clear.labels.indexOf('humans#2-resolve') < clear.labels.indexOf('resolve#2'), clear.labels.join(', '))
})

test('a person\'s comment after the cycle\'s read holds the settlement on the caller\'s reply, which resolves its thread (#591)', async () => {
  const wrong = {
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  }
  const parent = (rs, l) => l === 'replies#1' ? rs.map(r => ({ ...r, verified: false, resolved: null, error: 'read-back mismatch on thread' })) : rs
  const first = await run({ ...wrong, args: { ...YIELD }, receipts: parent })
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a('not so'), headSha: first.result.state.expectedHead }
  const opts = { ...wrong, args: { autoPush: true, maxCycles: 3, replySettlements: [settlement] } }
  const { result, labels } = await resumeAt(first.result.state, { ...opts, humans: (label) => label.startsWith('humans#2-reuse') ? [OBJECTION] : [] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.deepEqual(labels.filter(l => l.startsWith('reuse#')), [], 'no thread resolved over it')
  const clear = await resumeAt(first.result.state, opts)
  assert.ok(clear.labels.includes('humans#2-reuse') && clear.labels.indexOf('humans#2-reuse') < clear.labels.indexOf('reuse#2'), clear.labels.join(', '))
  assert.equal(clear.result.pass, true, clear.result.reason)
})

test('a person\'s comment the CI judge\'s read finds while the settlement\'s PR state is read holds the settlement (#591)', async () => {
  const wrong = {
    reviews: { findings: [invalidFinding({ commentId: 2, line: 4 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' },
    challenge: { verdicts: [{ id: 0, upheld: true, reason: 'stands' }] },
  }
  const parent = (rs, l) => l === 'replies#1' ? rs.map(r => ({ ...r, verified: false, resolved: null, error: 'read-back mismatch on thread' })) : rs
  const first = await run({ ...wrong, args: { ...YIELD }, receipts: parent })
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a('not so'), headSha: first.result.state.expectedHead }
  const trace = []
  let judged = false
  // The judge's read comes back held while the settlement's PR-state read is out, which then comes back OPEN.
  const { result, labels } = await resumeAt(first.result.state, { ...wrong, ci: redWith(RIG).ci, judge: rerunAll, trace,
    args: { autoPush: true, maxCycles: 3, replySettlements: [settlement] },
    humans: async (label) => {
      if (!label.startsWith('humans#2-judge')) return []
      for (let i = 0; i < 1000 && !trace.some(c => c.label.startsWith('prstate#2-reuse')); i++) await tick()
      judged = true
      return [OBJECTION]
    },
    prState: async (label) => {
      if (label.startsWith('prstate#2-reuse')) for (let i = 0; i < 1000 && !judged; i++) await tick()
      return 'OPEN'
    } })
  const why = labels.join(', ')
  assert.ok(judged && labels.includes('humans#2-reuse') && labels.includes('prstate#2-reuse'), why)
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
  assert.deepEqual(labels.filter(l => l.startsWith('reuse#')), [], `${why}: no thread resolved over it`)
  assert.deepEqual(labels.filter(l => l.startsWith('ci:judge#')), [], why)
})

test('a person\'s comment during the CI wait holds the recovery of orphaned runs (#591)', async () => {
  const stuck = { ...RUNNING, pending: 2, waiting: 'same' }
  const recovered = { outcome: 'recovered', detail: 'run 43095438193 attempt 1: recovered', runs: [] }
  const opts = { ci: stuck, ciRecover: recovered, args: { maxCycles: 6 } }
  const { result, labels } = await run({ ...opts, humans: (label) => label.startsWith('humans#2-cirecover') ? [OBJECTION] : [] })
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.deepEqual(labels.filter(l => l.startsWith('cirecover#')), [], 'nothing cancelled or re-run over it')
  const clear = await run(opts)
  assert.deepEqual(clear.labels.filter(l => /^(humans#2-|cirecover#)/.test(l)), ['humans#2-cirecover', 'cirecover#2'], clear.labels.join(', '))
  assert.deepEqual(clear.labels.filter(l => /-cirecover/.test(l)), ['humans#2-cirecover'], 'the recovery made on the head is reused without another read')
})

test('a quota wait probes harvest.py instead of validating until CodeRabbit leaves its limit or the evidence changes (#359)', async () => {
  const validated = (labels) => labels.filter(l => l.startsWith('reviews#'))
  const probes = (labels) => labels.filter(l => l.startsWith('reviews:probe#'))
  let n = 0
  const waited = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]) })
  assert.equal(waited.result.pass, true, waited.result.reason)
  assert.deepEqual([validated(waited.labels), probes(waited.labels)], [['reviews#1', 'reviews#3'], ['reviews:probe#2', 'reviews:probe#3']])
  assert.deepEqual(waited.labels.filter(l => l.startsWith('reviews:harvest#')), ['reviews:harvest#1', 'reviews:harvest#3'], 'a probe that stands in runs no full harvest')
  assert.ok(waited.logs.some(l => /cycle 2: probe — CodeRabbit still rate-limited and nothing new on the head/.test(l)), waited.logs.join('\n'))
  assert.ok(waited.logs.some(l => /cycle 3: probe — .*; validating in full/.test(l)), "its review is evidence too")
  assert.match(waited.calls.find(c => c.label === 'reviews:probe#2').prompt, /harvest\.py --pr 3888 .* --auto-run coderabbit --probe`/)
  assert.deepEqual(requests(waited.labels), ['crrequest#2'], 'the request window is kept')
  // A review landing mid-wait changes the evidence: validated at once, the finding seen.
  n = 0
  const landed = await run({ args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true,
    reviewsPerCycle: () => ++n === 1 ? quiet([limitedCr(at(20))]) : { findings: [finding()], replies: [], bots: [limitedCr(at(20))] } })
  assert.deepEqual(validated(landed.labels).slice(0, 2), ['reviews#1', 'reviews#2'])
  assert.ok(landed.logs.some(l => /cycle 2: probe — the review evidence changed; validating in full/.test(l)), landed.logs.join('\n'))
  // A dead probe is no reading: the validator runs.
  n = 0
  const dead = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true, probe: null,
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]) })
  assert.equal(dead.result.pass, true, dead.result.reason)
  assert.deepEqual(validated(dead.labels), ['reviews#1', 'reviews#2', 'reviews#3'])
  // A probe GitHub refused stops the launch as the validator's refusal would, the validator not dispatched to be refused.
  const refused = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    probe: { headSha: '', observedAt: '', headEventAt: null, headEventEvidence: '', fingerprint: '', bots: [], seal: '',
      error: LIMITED_REVIEWS.rateLimit.error, rateLimit: LIMIT }, reviewsPerCycle: () => quiet([limitedCr(at(20))]) })
  assert.deepEqual([refused.result.reason, refused.result.rateLimit], ['github-rate-limited', LIMITED_REVIEWS.rateLimit])
  assert.deepEqual(validated(refused.labels), ['reviews#1'])
  assert.deepEqual(refused.labels.filter(l => l.startsWith('reviews:harvest#')), ['reviews:harvest#1'], 'nor harvested to be refused')
  // A reopen on the same head during the wait restarts the review clock from the probe, not the stale report.
  n = 0
  const reopened = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    reviewsPerCycle: () => ({ ...quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]), headEventAt: [at(-5), at(2)][n - 1] ?? null }) })
  assert.deepEqual(probes(reopened.labels), ['reviews:probe#2', 'reviews:probe#3'])
  assert.equal(reopened.result.state.reviewClock.eventAt, at(2))
})

test('two lost hourly races on an unchanged limit are followed by another request and a review', async () => {
  let n = 0
  const times = []
  const { result, labels, calls, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    crRequest: (label, time) => { times.push(time); return { outcome: 'requested', detail: 'comment 99', commentId: 99 } },
    reviewsPerCycle: () => quiet([++n < 7 ? limitedCr(at(20), [`check run ${n}`]) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(requests(labels), ['crrequest#2', 'crrequest#4', 'crrequest#6'])
  assert.deepEqual(times, [21, 82, 143].map(at))
  for (const [i, label] of requests(labels).entries()) {
    assert.ok(calls.find(c => c.label === label).prompt.includes(`--not-before '${atSeconds([21, 82, 143][i])}'`))
  }
  assert.deepEqual(napMs, [21, 10, 51, 10, 51, 10].map(m => m * 60000))
  assert.equal(result.state.reviewClock.requests, 3)
  assert.equal(result.state.cyclesUsed, 1)
  assert.equal(result.state.lastCycle, 7)
  assert.deepEqual(result.rollup.cycles, [1, 2, 3, 4, 5, 6, 7])
})

// #664: coderabbit_trigger.py orders the host's launches; `again` is the time it gives this head.
const queues = (labels) => labels.filter(l => l.startsWith('crqueue#'))
const turn = (outcome, again, more = {}) => ({ outcome, detail: 'stub turn', retryAt: at(20), again: atSeconds(again), ...more })
// A request that always finds another head's window: its turn is an hour and a minute on.
const nextHour = (label, time) => turn('notDue', (Date.parse(time) - T0) / 60000 + 61)

test('a limited head registers its wait once, ahead of its reset, and asks nothing by it', async () => {
  let n = 0
  const { result, labels, calls } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([queues(labels), requests(labels)], [['crqueue#1'], ['crrequest#2']])
  assert.ok(calls.find(c => c.label === 'crqueue#1').prompt.includes(`--request --not-before '${atSeconds(21)}'`))
  assert.ok(labels.includes('prstate#1-crqueue'), 'the PR state is read before it, as before a request')
  assert.equal(result.state.reviewClock.requests, 1)
  assert.equal(result.state.coderabbitWaitHours, 6)
})

test('a head behind another naps to the turn the script gives it, and to the next when the one ahead asked', async () => {
  let n = 0
  const answers = [turn('notDue', 87), turn('requested', 148, { commentId: 99 })]
  const { result, labels, calls, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    crQueue: () => turn('notDue', 26), crRequest: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 5 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([queues(labels), requests(labels)], [['crqueue#1'], ['crrequest#2', 'crrequest#4']])
  assert.deepEqual(napMs, [26, 60, 1, 10].map(m => m * 60000), 'a nap is an hour at most')
  for (const label of ['crqueue#1', 'crrequest#2', 'crrequest#4']) {
    assert.ok(calls.find(c => c.label === label).prompt.includes(`--not-before '${atSeconds(21)}'`), `${label}: the head's own clock, never its turn`)
  }
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), limitSeen: at(0), requests: 1,
    request: { at: at(87), retryAt: at(20), tried: at(87) } }, 'a turn still ahead is no attempt')
  assert.equal(result.state.cyclesUsed, 1)
})

test('a turn carried in the state is waited for by a relaunch, which registers nothing again', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }
  const a = await run({ args, crQueue: () => turn('notDue', 26), reviews: quiet([limitedCr(at(20))]) })
  assert.equal(a.result.reason, 'yielded')
  assert.equal(a.result.state.reviewClock.turnAt, atSeconds(26))
  assert.deepEqual(a.result.coderabbitAsk, { relaunchAsks: 'request', asked: [], nextAt: atSeconds(26), waitEnds: atSeconds(360) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 25, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(b.labels), requests(b.labels)], [[], []])
  const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 26, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(c.labels), requests(c.labels)], [[], ['crrequest#3']])
})

test('a wait the script could not register is waited out by the head\'s own clock', async () => {
  let n = 0
  const { result, labels, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    crQueue: { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' },
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([queues(labels), requests(labels)], [['crqueue#1'], ['crrequest#2']])
  assert.deepEqual(napMs, [21, 10].map(m => m * 60000))
  assert.equal(result.state.reviewClock.requestUnposted, undefined, 'the one retry of a request is not spent on it')
})

test('a head asked before its limit was first seen registers its wait then, and still waits for the review that ask may have started', async () => {
  const skip = bot('coderabbit', { state: 'settled', kind: 'skipped', evidence: ['check run completed/skipped'], reason: 'check run skipped: No files to review: stub' })
  const failed = bot('coderabbit', { state: 'settled', kind: 'failed', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  const unregistered = { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' }
  const crQueue = () => turn('notDue', 66)
  for (const [name, first, over, naps] of [
    ['full review', skip, { crQueue }, [1, 9, 56, 10]],
    ['review', failed, { crQueue }, [1, 9, 56, 10]],
    ['registration failed', skip, { crQueue: unregistered }, [1, 9, 51, 10]],
  ]) {
    let n = 0
    const { result, labels, calls, napMs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 3 }, napClock: true, ...over,
      reviewsPerCycle: () => quiet([++n === 1 ? first : n < 5 ? limitedCr(at(20)) : bot('coderabbit')]),
    })
    assert.equal(result.pass, true, `${name}: ${result.reason}`)
    assert.deepEqual([queues(labels), requests(labels)], [['crqueue#2'], ['crrequest#1', 'crrequest#4']], name)
    assert.ok(calls.find(c => c.label === 'crqueue#2').prompt.includes(`--request --not-before '${atSeconds(61)}'`), `${name}: an hour and a minute after its request`)
    assert.deepEqual(napMs, naps.map(m => m * 60000), name)
  }
  let n = 0
  const lost = await run({
    args: { coderabbitTrigger: true, maxCycles: 3 }, napClock: true, crQueue: null,
    reviewsPerCycle: () => quiet([++n === 1 ? skip : n === 2 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.deepEqual([queues(lost.labels), lost.napMs], [['crqueue#2'], [1, 9].map(m => m * 60000)], 'a registration whose line was lost')
  // One that may have posted stopped its launch: the relaunch that first sees the limit registers it.
  const args = { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }
  const a = await run({ args, crRequest: { outcome: 'failed', detail: 'post failed', phase: 'post' }, reviews: quiet([failed]) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 3, crQueue, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(b.labels), requests(b.labels), b.result.history.at(-1).bots.bots[0].retryWaitMs], [['crqueue#2'], [], 7 * 60000])
  // A turn already past the wait is not registered: the review is waited for, then the launch stops.
  n = 0
  const past = await run({
    args: { coderabbitTrigger: true, coderabbitWaitHours: 1, maxCycles: 3 }, napClock: true,
    reviewsPerCycle: () => quiet([++n === 1 ? skip : limitedCr(at(90))]),
  })
  assert.equal(past.result.reason, 'coderabbit-rate-limited')
  assert.deepEqual([queues(past.labels), past.napMs], [[], [1, 9].map(m => m * 60000)])
})

test('a registration answered notLimited still waits for the review an earlier request may have started, until its cap', async () => {
  const failed = bot('coderabbit', { state: 'settled', kind: 'failed', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  const crQueue = { outcome: 'notLimited', detail: 'CodeRabbit is working', retryAt: null }
  let n = 0
  const { result, labels, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true, crQueue,
    reviewsPerCycle: () => quiet([[failed, limitedCr(at(20))][n++] ?? bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([queues(labels), requests(labels), napMs], [['crqueue#2'], ['crrequest#1'], [1, 9].map(m => m * 60000)])
  const args = { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }
  const a = await run({ args, reviews: quiet([failed]) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 12, crQueue, reviews: quiet([limitedCr(at(20))]) })
  const [cr] = b.result.history.at(-1).bots.bots
  assert.deepEqual([queues(b.labels), cr.done, cr.retryWaitMs], [['crqueue#2'], false, undefined], 'past its cap the next harvest reads the change')
  assert.deepEqual(b.result.state.reviewClock.request, a.result.state.reviewClock.request)
})

test('a registration that failed or was lost is no attempt, the earlier request still waited for until its cap', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 8, yieldAfterCycle: true }
  const skip = bot('coderabbit', { state: 'settled', kind: 'skipped', evidence: ['check run completed/skipped'], reason: 'check run skipped: No files to review: stub' })
  const queued = bot('coderabbit', { state: 'queued', reason: 'status pending: Review queued' })
  const unread = { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' }
  // Pushed at 0m: at 13m only the request's own wait is left.
  const read = (cr) => ({ ...quiet([cr]), headEventAt: at(0) })
  const a = await run({ args, clockOffset: 9, reviews: read(skip), crRequest: { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null, full: true } })
  const { request } = a.result.state.reviewClock
  assert.deepEqual(request, { at: at(9), retryAt: null, tried: at(9), full: true })
  const limitedAt = (state, clockOffset, over = {}) => run({ args: { ...args, state }, clockOffset, ...over, reviews: read(limitedCr(at(20))) })
  for (const [name, crQueue] of [['failed', unread], ['lost', null],
    ['errored', { error: 'gh answered in a shape it does not read', outcome: '', detail: '' }]]) {
    const b = await limitedAt(a.result.state, 11, { crQueue })
    assert.deepEqual([queues(b.labels), b.result.history.at(-1).bots.bots[0].retryWaitMs], [['crqueue#2'], 8 * 60000], name)
    const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 13, reviews: read(queued) })
    assert.deepEqual([c.result.reason, c.result.history.at(-1).bots.bots[0].done], ['yielded', false], `${name}: its review is still waited for`)
    const capped = await run({ args: { ...args, state: c.result.state }, clockOffset: 19, reviews: read(queued) })
    assert.equal(capped.result.reason, 'coderabbit-unreviewed', `${name}: until its cap`)
    const { registered, requests: asks, request: kept } = b.result.state.reviewClock
    assert.deepEqual([registered, asks, kept], [name === 'failed' ? undefined : true, 1, request], name)
    const d = await limitedAt(c.result.state, 69)
    assert.deepEqual([queues(d.labels), requests(d.labels)], [[], []], `${name}: registered once, not asked within the hour`)
    const e = await limitedAt(d.result.state, 70)
    assert.deepEqual([queues(e.labels), requests(e.labels)], [[], ['crrequest#5']], name)
  }
  // Past its cap there is no review left to wait for: the request stays the one on record.
  for (const [name, crQueue, minute] of [['lost', null, 30], ['failed', unread, 69]]) {
    const late = await limitedAt(a.result.state, minute, { crQueue })
    assert.deepEqual([late.result.state.reviewClock.requests, late.result.state.reviewClock.request], [1, request], name)
  }
})

test('a registration answered notDue with no time to ask is no attempt', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 8, yieldAfterCycle: true }
  const failed = bot('coderabbit', { state: 'settled', kind: 'failed', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  const a = await run({ args, clockOffset: 9, reviews: quiet([failed]) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 11, crQueue: { outcome: 'notDue', detail: 'no reset', retryAt: null }, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(b.labels), b.result.history.at(-1).bots.bots[0].retryWaitMs], [['crqueue#2'], 8 * 60000])
  assert.deepEqual([b.result.state.reviewClock.requests, b.result.state.reviewClock.request], [1, a.result.state.reviewClock.request])
})

test('a head whose first limit registered nothing registers when limited again after its request', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 8, yieldAfterCycle: true }
  const failed = bot('coderabbit', { state: 'settled', kind: 'failed', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  const crQueue = () => turn('notDue', 67)
  for (const [name, first] of [
    ['notLimited', { outcome: 'notLimited', detail: 'CodeRabbit is working', retryAt: null }],
    ['the record did not read', { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' }],
  ]) {
    const a = await run({ args, crQueue: first, reviews: quiet([limitedCr(at(20))]) })
    const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 1, reviews: quiet([failed]) })
    assert.deepEqual([queues(a.labels), requests(b.labels)], [['crqueue#1'], ['crrequest#2']], name)
    const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 2, crQueue, reviews: quiet([limitedCr(at(20))]) })
    assert.deepEqual([queues(c.labels), requests(c.labels)], [['crqueue#3'], []], name)
    assert.equal(c.result.history.at(-1).bots.bots[0].retryWaitMs, 9 * 60000, `${name}: the review its request may have started is still waited for`)
    assert.deepEqual([c.result.state.reviewClock.limitSeen, c.result.state.reviewClock.turnAt], [at(0), atSeconds(67)], name)
    const d = await run({ args: { ...args, state: c.result.state }, clockOffset: 11, reviews: quiet([limitedCr(at(20))]) })
    assert.deepEqual([queues(d.labels), requests(d.labels)], [[], []], `${name}: once`)
  }
  // Registered by the first limit: its request takes the turn's time away, not its place in the order.
  const a = await run({ args, reviews: quiet([limitedCr(at(20))]) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 1, reviews: quiet([failed]) })
  assert.equal(b.result.state.reviewClock.turnAt, undefined)
  const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 2, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(c.labels), requests(c.labels)], [[], []])
})

test('a state from before registrations were recorded resumes, its head registering once', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 8, yieldAfterCycle: true }
  const a = await run({ args, clockOffset: 21, reviews: quiet([limitedCr(at(20))]) })
  const { registered, ...reviewClock } = a.result.state.reviewClock
  assert.equal(registered, true)
  const b = await run({ args: { ...args, state: seal({ ...a.result.state, reviewClock }) }, clockOffset: 32, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(b.labels), requests(b.labels)], [['crqueue#2'], []])
  const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 33, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([queues(c.labels), requests(c.labels)], [[], []])
})

test('a refused rate-limit request registers nothing again, its post failed or not', async () => {
  for (const crRequest of [{ outcome: 'requested', detail: 'comment 99', commentId: 99 }, { outcome: 'failed', detail: 'post failed', phase: 'post' }, null]) {
    const { result, labels } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1, coderabbitWaitHours: 2 }, napClock: true, crRequest, reviews: quiet([limitedCr(at(20))]),
    })
    assert.equal(result.reason, 'coderabbit-rate-limited')
    if (crRequest) assert.equal(result.state.reviewClock.turnAt, undefined, 'no turn left to tell it registered')
    assert.deepEqual([queues(labels), requests(labels)], [['crqueue#1'], ['crrequest#2', 'crrequest#4']])
  }
})

test('a head never given its turn stops coderabbit-rate-limited once the next one is past coderabbitWaitHours', async () => {
  for (const [args, stopsAt, turns] of [[{}, 326, 6], [{ coderabbitWaitHours: 2 }, 82, 2]]) {
    const { result, labels, napMs, logs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1, ...args }, napClock: true,
      crRequest: nextHour,
      reviews: quiet([limitedCr(at(20))]),
    })
    const hours = args.coderabbitWaitHours ?? 6
    assert.deepEqual([result.reason, result.pass, result.status], ['coderabbit-rate-limited', false, 'blocked'])
    assert.deepEqual([result.waitHours, result.limitedSince], [hours, at(0)])
    assert.deepEqual(result.bots.map(b => [b.bot, b.kind, b.retryAt]), [['coderabbit', 'limited', at(20)]])
    assert.equal(requests(labels).length, turns)
    assert.deepEqual(napMs, [21, ...Array(turns - 1).fill([60, 1]).flat()].map(m => m * 60000), 'no nap is begun for a turn past the wait')
    assert.deepEqual(result.coderabbitAsk, { relaunchAsks: 'request', asked: [], nextAt: atSeconds(stopsAt + 61), pastWait: true, waitEnds: atSeconds(hours * 60) })
    assert.deepEqual([result.state.cyclesUsed, result.state.reviewClock.requests], [0, undefined], 'nothing asked, no cycle charged')
    assert.ok(logs.some(l => l.includes(`is past the ${hours}h wait — stopping`)), logs.join('\n'))
  }
})

test('a refused head stops once its next request would be past the wait, after the review its last one may have started', async () => {
  const { result, labels, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1, coderabbitWaitHours: 2 }, napClock: true, reviews: quiet([limitedCr(at(20))]),
  })
  assert.equal(result.reason, 'coderabbit-rate-limited')
  assert.deepEqual(requests(labels), ['crrequest#2', 'crrequest#4'])
  assert.deepEqual(napMs, [21, 10, 51, 10].map(m => m * 60000))
  assert.deepEqual([result.limitedSince, result.coderabbitAsk.nextAt, result.coderabbitAsk.pastWait, result.state.reviewClock.requests], [at(0), atSeconds(143), true, 2])
  assert.equal(result.state.cyclesUsed, 0)
})

test('a relaunch stops again without asking until the caller raises coderabbitWaitHours, which its state then keeps', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 1 }
  const a = await run({ args: { ...args, coderabbitWaitHours: 1 }, napClock: true, crRequest: nextHour, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([a.result.reason, a.result.coderabbitAsk.nextAt], ['coderabbit-rate-limited', atSeconds(82)])
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 30, napClock: true, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(b.result.reason, 'coderabbit-rate-limited')
  assert.deepEqual([queues(b.labels), requests(b.labels), b.napMs], [[], [], []])
  assert.equal(b.result.state.coderabbitWaitHours, 1)
  let n = 0
  const c = await run({
    args: { ...args, state: b.result.state, coderabbitWaitHours: 3 }, clockOffset: 30, napClock: true,
    crRequest: () => turn('requested', 143, { commentId: 99 }),
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(c.result.pass, true, c.result.reason)
  assert.deepEqual([requests(c.labels).length, c.napMs], [1, [52, 10].map(m => m * 60000)])
  assert.equal(c.result.state.coderabbitWaitHours, 3)
  // A turn already behind a late relaunch is past the wait all the same, and reported so whatever the launch stops for.
  const turned = await run({ args: { ...args, coderabbitWaitHours: 1, yieldAfterCycle: true }, crQueue: () => turn('notDue', 21), reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([turned.result.reason, turned.result.coderabbitAsk.pastWait], ['yielded', undefined])
  const late = await run({ args: { ...args, state: turned.result.state }, clockOffset: 70, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual([late.result.reason, requests(late.labels)], ['coderabbit-rate-limited', []])
  assert.deepEqual(late.result.coderabbitAsk, { relaunchAsks: 'request', asked: [], nextAt: atSeconds(21), pastWait: true, waitEnds: atSeconds(60) })
  const both = { ...args, coderabbitWaitHours: 1, yieldAfterCycle: true, maxCycles: 3, reviewers: ['coderabbit', 'greptile'], autoRun: ['coderabbit', 'greptile'] }
  const working = (offset) => ({ clockOffset: offset, crQueue: () => turn('notDue', 21), reviews: quiet([limitedCr(at(20)), bot('greptile', { state: 'working', reason: 'reviewing' })]) })
  const early = await run({ args: both, ...working(0) })
  const busy = await run({ args: { ...both, state: early.result.state }, ...working(70) })
  assert.deepEqual([busy.result.reason, busy.result.coderabbitAsk.pastWait], ['yielded', true])
  const d = await run({ args: { ...args, yieldAfterCycle: true, state: c.result.state }, reviews: quiet([bot('coderabbit')]) })
  assert.equal(d.result.state.coderabbitWaitHours, 3, 'a launch that names none keeps the state\'s')
})

// A tick or once-per-head request deferred while another PR waits out a limit: no retryAt, as its own head is not limited.
const waits = (again) => ({ outcome: 'notDue', detail: 'stub turn', again: atSeconds(again) })
const failedCr = () => bot('coderabbit', { state: 'settled', kind: 'failed', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })

test('a tick deferred to its turn is not the head\'s one ask: it naps there uncharged, with no relay on the way, then ticks', async () => {
  let n = 0
  const answers = [waits(87), { outcome: 'ticked', detail: 'comment 5', commentId: 5 }]
  const { result, labels, napMs, logs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true,
    crTrigger: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 4 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([triggers(labels), requests(labels), queues(labels)], [['crtrigger#1', 'crtrigger#3'], [], []])
  assert.deepEqual(napMs.slice(0, 2), [60, 27].map(m => m * 60000), 'a nap is an hour at most, and the next cycle relays nothing')
  assert.equal(headLine(logs)[0], `cycle 1 summary — CI green, reviews: coderabbit settled (skipped: ${MANUAL}; asking in its turn among this host's launches, after ${atSeconds(87)})`)
  assert.equal(result.state.cyclesUsed, 2, 'the two waiting cycles are not charged')
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), waitSince: at(0), triggeredAt: at(87) })
})

test('a once-per-head request deferred to its turn is no attempt, and is asked once when the turn comes', async () => {
  let n = 0
  const answers = [waits(40), { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null }]
  const { result, labels, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true,
    crRequest: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 3 ? failedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([requests(labels), napMs[0]], [['crrequest#1', 'crrequest#2'], 40 * 60000])
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), waitSince: at(0), requests: 1,
    request: { at: at(40), retryAt: null, tried: at(40) } })
  assert.equal(result.state.cyclesUsed, 2)
})

test('a request deferred after the tick\'s review cap ran out is still waited for, across a relaunch, and made at its turn', async () => {
  // The tick went through at 0 and CodeRabbit's review then failed: the one request is deferred to 87.
  const ticked = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }, reviews: quiet([skippedCr()]) })
  const deferredAt = (offset) => run({
    args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true, state: (offset === 20 ? ticked : first).result.state }, clockOffset: offset,
    crRequest: () => waits(87), reviews: quiet([failedCr()]),
  })
  const first = await deferredAt(20)
  assert.deepEqual([first.result.reason, requests(first.labels).length, first.result.state.reviewClock.askAt], ['yielded', 1, atSeconds(87)])
  const before = await deferredAt(50)
  assert.deepEqual([before.result.reason, requests(before.labels)], ['yielded', []], 'a relaunch before the turn relays nothing and does not stop unreviewed')
  let n = 0
  const due = await run({
    args: { coderabbitTrigger: true, maxCycles: 3, state: before.result.state }, clockOffset: 50, napClock: true,
    reviewsPerCycle: () => quiet([++n < 3 ? failedCr() : bot('coderabbit')]),
  })
  assert.equal(due.result.pass, true, due.result.reason)
  assert.deepEqual([requests(due.labels).length, due.napMs[0], due.result.state.reviewClock.request.at], [1, 37 * 60000, at(87)])
})

test('a request still to make outlives the spent cap of the tick before it: its retry is made, and its exhausted wait stops as one', async () => {
  const ticked = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }, reviews: quiet([skippedCr()]) })
  const args = { coderabbitTrigger: true, maxCycles: 3, state: ticked.result.state }
  // #276's one retry after a read that failed before the POST.
  let n = 0
  const answers = [{ outcome: 'failed', detail: 'gh api: timed out', phase: 'read' }, { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null }]
  const retried = await run({ args: { ...args, maxCycles: 6 }, clockOffset: 20, napClock: true, crRequest: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 3 ? failedCr() : bot('coderabbit')]) })
  assert.equal(retried.result.pass, true, retried.result.reason)
  assert.equal(requests(retried.labels).length, 2)
  // A turn past the wait is the rate limit's stop, uncharged, not an unreviewed head.
  const over = await run({ args: { ...args, coderabbitWaitHours: 1 }, clockOffset: 20, napClock: true, crRequest: () => waits(87), reviews: quiet([failedCr()]) })
  assert.deepEqual([over.result.reason, over.result.waitingSince, over.result.state.cyclesUsed], ['coderabbit-rate-limited', at(20), ticked.result.state.cyclesUsed])
  assert.deepEqual(over.result.coderabbitAsk, { relaunchAsks: 'request', asked: [{ ask: 'tick', at: at(0) }], deferred: true, nextAt: atSeconds(87), pastWait: true, waitEnds: atSeconds(80) })
})

test('a deferred ask stops coderabbit-rate-limited once its turn is past coderabbitWaitHours, and a relaunch asks nothing until given more', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 1, coderabbitWaitHours: 2 }
  const later = (label, time) => waits((Date.parse(time) - T0) / 60000 + 61)
  const a = await run({ args, napClock: true, crTrigger: later, reviews: quiet([skippedCr()]) })
  assert.deepEqual([a.result.reason, a.result.pass, a.result.waitingSince, a.result.limitedSince], ['coderabbit-rate-limited', false, at(0), null])
  assert.deepEqual([triggers(a.labels), a.napMs], [['crtrigger#1', 'crtrigger#3'], [60, 1].map(m => m * 60000)], 'no nap is begun for a turn past the wait')
  assert.deepEqual(a.result.coderabbitAsk, { relaunchAsks: 'tick', asked: [], deferred: true, nextAt: atSeconds(122), pastWait: true, waitEnds: atSeconds(120) })
  assert.deepEqual([a.result.state.cyclesUsed, a.result.state.reviewClock.triggeredAt], [0, undefined], 'nothing asked, no cycle charged')
  assert.ok(a.logs.some(l => l.includes(`waiting for CodeRabbit's allowance since ${at(0)}`) && l.includes('is past the 2h wait — stopping')), a.logs.join('\n'))
  // The turn is behind a late relaunch, and so is the wait: it stops without a relay.
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 130, napClock: true, reviews: quiet([skippedCr()]) })
  assert.deepEqual([b.result.reason, triggers(b.labels), b.napMs, b.result.coderabbitAsk.pastWait], ['coderabbit-rate-limited', [], [], true])
  let n = 0
  const c = await run({
    args: { ...args, state: b.result.state, coderabbitWaitHours: 4, maxCycles: 2 }, clockOffset: 130, napClock: true,
    reviewsPerCycle: () => quiet([++n < 2 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(c.result.pass, true, c.result.reason)
  assert.deepEqual([triggers(c.labels).length, c.result.state.reviewClock.waitSince], [1, at(0)], 'the wait is still counted from its first deferral')
  await assert.rejects(run({ args: { maxCycles: 1, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, askAt: 'soon' } }) } }), /not a pr-babysit state/)
})

test('a request that got to its POST ends an earlier deferral: a later manual skip is ticked, not stopped for that turn', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 9, coderabbitWaitHours: 1, yieldAfterCycle: true }
  const failure = (phase) => ({ outcome: 'failed', detail: `${phase} failed`, phase })
  const reset = { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: at(20) }
  for (const [name, first, second, crRequest, ended] of [
    ['asked after a limit', skippedCr(), limitedCr(at(20)), undefined, true],
    ['may have been posted after a limit', skippedCr(), limitedCr(at(20)), failure('post'), true],
    ['asked with a reset only the script read', failedCr(), failedCr(), reset, true],
    ['never posted', skippedCr(), limitedCr(at(20)), failure('read'), false],
    ['never posted on a failed review', failedCr(), failedCr(), failure('read'), false],
    ['lost', skippedCr(), limitedCr(at(20)), null, false],
  ]) {
    const a = await run({ args, crTrigger: () => waits(30), crRequest: () => waits(30), reviews: quiet([first]) })
    assert.equal(a.result.state.reviewClock.askAt, atSeconds(30), name)
    let { state } = a.result
    // A failure before the POST is no attempt, however often.
    for (const offset of name.startsWith('never posted') ? [31, 32] : [31]) {
      const b = await run({ args: { ...args, state }, clockOffset: offset, ...(crRequest === undefined ? {} : { crRequest }), reviews: quiet([second]) })
      assert.equal(requests(b.labels).length, 1, name)
      state = b.result.state
    }
    assert.deepEqual([state.reviewClock.requests, state.reviewClock.askAt], [name.startsWith('never posted') ? undefined : 1, ended ? undefined : atSeconds(30)], name)
    const c = await run({ args: { ...args, state }, clockOffset: 90, reviews: quiet([skippedCr()]) })
    assert.deepEqual([c.result.reason, triggers(c.labels).length, c.result.coderabbitAsk.deferred],
      ended ? ['yielded', 1, undefined] : ['coderabbit-rate-limited', 0, true], name)
  }
})

test('a head reviewed while its deferred tick waits is passed without another ask', async () => {
  let n = 0
  const { result, labels } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true, crTrigger: () => waits(87),
    reviewsPerCycle: () => quiet([++n < 2 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(triggers(labels), ['crtrigger#1'])
})

test('a head CodeRabbit limits after its tick or its one request registers that wait at once', async () => {
  // Both asks went through with no turn to keep, so the limited head calls ahead of its deadline for one.
  for (const [what, first] of [['after a deferred tick', skippedCr()], ['after a request', failedCr()]]) {
    let n = 0
    const { result, labels } = await run({
      args: { coderabbitTrigger: true, maxCycles: 2, yieldAfterCycle: true }, crTrigger: () => waits(87),
      reviewsPerCycle: () => quiet([++n < 2 ? first : limitedCr(null)]),
    })
    const again = await run({ args: { coderabbitTrigger: true, maxCycles: 2, yieldAfterCycle: true, state: result.state }, clockOffset: 10,
      reviews: quiet([limitedCr(null)]) })
    assert.deepEqual([queues(again.labels).length, triggers(again.labels), requests(again.labels)], [1, [], []], what)
    assert.equal(again.result.state.reviewClock.registered, true, what)
    assert.deepEqual(requests(labels), what === 'after a request' ? ['crrequest#1'] : [], what)
  }
})

test('a CodeRabbit relay names the shell timeout its script needs, and a registration posts nothing (#708, #709)', async () => {
  let n = 0
  const { calls } = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true, reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]) })
  const ticked = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, reviews: quiet([skippedCr()]) })
  for (const c of [...calls, ...ticked.calls].filter(c => /^cr/.test(c.label))) assert.match(c.prompt, /in the foreground with a Bash timeout of 600000 ms/, c.label)
  assert.ok(calls.find(c => c.label === 'crqueue#1').prompt.includes(' --register`'))
  assert.ok(!calls.find(c => c.label === 'crrequest#2').prompt.includes('--register'), 'the request itself does post')
})

test('a lost or failed first registration keeps the head\'s own deadline and counts no attempt (#709)', async () => {
  for (const crQueue of [null, { error: 'no repository', outcome: '', detail: '' }, { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' },
    { outcome: 'notDue', detail: 'no reset', retryAt: null }]) {
    let n = 0
    const { result, labels, napMs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1, coderabbitWaitHours: 1 }, napClock: true, crQueue,
      reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
    })
    assert.equal(result.pass, true, `${JSON.stringify(crQueue)}: ${result.reason}`)
    assert.deepEqual([queues(labels), requests(labels), napMs], [['crqueue#1'], ['crrequest#2'], [21, 10].map(m => m * 60000)], JSON.stringify(crQueue))
    assert.equal(result.state.reviewClock.requests, 1)
  }
})

test('an ask that failed before its write is not the head\'s one ask: retried once a launch, then left open for a relaunch (#723)', async () => {
  const unread = { outcome: 'failed', detail: 'hathach.json does not read', phase: 'read' }
  const badArgs = { error: 'no repository OWNER/NAME', outcome: '', detail: '', at: '' }
  for (const broken of [unread, badArgs]) {
    const args = { coderabbitTrigger: true, maxCycles: 5 }
    const a = await run({ args, napClock: true, crTrigger: broken, crRequest: broken, reviews: quiet([skippedCr()]) })
    assert.deepEqual([a.result.reason, triggers(a.labels), requests(a.labels)], ['coderabbit-unreviewed', ['crtrigger#1', 'crtrigger#2'], []])
    assert.deepEqual([a.result.state.reviewClock.triggeredAt, a.result.state.reviewClock.request], [undefined, undefined], 'nothing asked, nothing recorded')
    assert.deepEqual(a.result.coderabbitAsk, { relaunchAsks: 'tick', asked: [] })
    assert.ok(a.logs.includes(`cycle 1: crtrigger#1: failed (${broken.error || broken.detail})`), a.logs.join('\n'))
    const ciRuns = await run({ args, napClock: true, crTrigger: broken, crRequest: broken, reviews: quiet([skippedCr()]), ci: RUNNING })
    assert.deepEqual([ciRuns.result.cycles, triggers(ciRuns.labels)], [5, ['crtrigger#1', 'crtrigger#2']], 'no more while CI runs on')
    let n = 0
    const repaired = await run({ args: { ...args, state: a.result.state }, clockOffset: 60, reviewsPerCycle: () => quiet([++n < 2 ? skippedCr() : bot('coderabbit')]) })
    assert.deepEqual([repaired.result.pass, triggers(repaired.labels).length], [true, 1], 'a relaunch over the repaired record asks once')
    // the once-per-head request the same
    const r = await run({ args, napClock: true, crRequest: broken, reviews: quiet([failedCr()]) })
    assert.deepEqual([r.result.reason, requests(r.labels), r.result.state.reviewClock.request], ['coderabbit-unreviewed', ['crrequest#1', 'crrequest#2'], undefined])
    assert.deepEqual([r.result.coderabbitAsk.relaunchAsks, r.result.coderabbitAsk.asked], ['request', []])
  }
  // A line lost after the write may be an ask that stands: never asked again.
  const lost = await run({ args: { coderabbitTrigger: true, maxCycles: 5 }, crRequest: null, reviews: quiet([failedCr()]) })
  assert.deepEqual([lost.result.reason, requests(lost.labels), lost.result.coderabbitAsk.relaunchAsks], ['coderabbit-unreviewed', ['crrequest#1'], null])
})

test('a rate-limited request that never reached CodeRabbit is retried once, then an hour on, uncounted (#723)', async () => {
  const unread = { outcome: 'failed', detail: 'the turn record does not read', phase: 'read' }
  const { result, labels, napMs } = await run({ args: { coderabbitTrigger: true, maxCycles: 1, coderabbitWaitHours: 2 }, napClock: true, crRequest: unread, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(result.reason, 'coderabbit-rate-limited')
  assert.deepEqual([requests(labels).length, napMs], [4, [21, 1, 60, 1, 1].map(m => m * 60000)])
  assert.deepEqual([result.state.reviewClock.requests, result.state.reviewClock.request, result.coderabbitAsk.asked], [undefined, undefined, []])
})

test('a tick with no box spends the tick; one GitHub refused does too, the request following at once (#722, #723)', async () => {
  for (const phase of ['box', 'refused']) {
    let n = 0
    const { result, labels } = await run({
      args: { coderabbitTrigger: true, maxCycles: 3 }, crTrigger: { outcome: 'failed', detail: 'no', phase },
      reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : bot('coderabbit')]),
    })
    assert.equal(result.pass, true, result.reason)
    assert.deepEqual([triggers(labels), requests(labels), result.state.reviewClock.triggeredAt], [['crtrigger#1'], ['crrequest#1'], null], phase)
  }
})

test('a request GitHub refused is no ask of the head, and is made again no earlier than the script says (#710)', async () => {
  const refused = (again) => ({ outcome: 'failed', detail: 'gh: HTTP 403', phase: 'refused', again: atSeconds(again) })
  let n = 0
  const answers = [refused(61), { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null }]
  const { result, labels, napMs, logs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true, crRequest: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 4 ? failedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([requests(labels).length, napMs.slice(0, 2), result.state.reviewClock.requests], [2, [60, 1].map(m => m * 60000), 1])
  assert.match(headLine(logs)[0], /GitHub refused its request; asking again after 2026-09-16T11:01:00Z/)
  assert.doesNotMatch(headLine(logs)[0], /in its turn among/)
  // Past the wait it stops, the ask still open and named as refused.
  const stopped = await run({ args: { coderabbitTrigger: true, maxCycles: 2, coderabbitWaitHours: 1 }, napClock: true, crRequest: () => refused(61), reviews: quiet([failedCr()]) })
  assert.equal(stopped.result.reason, 'coderabbit-rate-limited')
  assert.deepEqual(stopped.result.coderabbitAsk, { relaunchAsks: 'request', asked: [], deferred: true, refused: true, nextAt: atSeconds(61), pastWait: true, waitEnds: atSeconds(60) })
  // On a rate-limited head it is the head's next turn.
  n = 0
  const onLimit = await run({ args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    crRequest: (l) => l === 'crrequest#2' ? refused(82) : { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null },
    reviewsPerCycle: () => quiet([++n < 5 ? limitedCr(at(20)) : bot('coderabbit')]) })
  assert.equal(onLimit.result.pass, true, onLimit.result.reason)
  assert.deepEqual([onLimit.napMs, onLimit.result.state.reviewClock.requests], [[21, 60, 1, 10].map(m => m * 60000), 1])
  await assert.rejects(run({ args: { maxCycles: 3, state: seal({ ...stopped.result.state, reviewClock: { ...stopped.result.state.reviewClock, askRefused: 1 } }) } }), /not a pr-babysit state/)
})

test('a head waiting only for its turn is probed, not harvested and validated again, and the log says so (#720)', async () => {
  const validated = (labels) => labels.filter(l => /^reviews(:harvest)?#/.test(l))
  let n = 0
  const answers = [waits(150), { outcome: 'ticked', detail: 'comment 5', commentId: 5 }]
  const { result, labels, logs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true, crTrigger: () => answers.shift(),
    reviewsPerCycle: () => quiet([++n < 5 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(validated(labels), ['reviews:harvest#1', 'reviews#1', 'reviews:harvest#5', 'reviews#5'])
  assert.ok(logs.some(l => /cycle 2: probe — CodeRabbit unchanged \(.*\), its ask waiting for its turn, and nothing new on the head/.test(l)), logs.join('\n'))
  assert.ok(!logs.some(l => /rate-limited/.test(l)), 'it never was')
  // The same evidence read as another reason is no unchanged reading.
  n = 0
  const moved = await run({ args: { coderabbitTrigger: true, maxCycles: 2 }, napClock: true, crTrigger: () => waits(150),
    probe: { bots: [failedCr()] }, reviewsPerCycle: () => ({ ...quiet([++n < 2 ? skippedCr() : bot('coderabbit')]), fingerprint: 'stub|same' }) })
  assert.ok(moved.logs.some(l => /cycle 2: probe — CodeRabbit now reads settled \(check run: Review failed\); validating in full/.test(l)), moved.logs.join('\n'))
})

test('while another reviewer is pending, a CodeRabbit ask waiting for its turn does not stretch the nap (#724)', async () => {
  const both = { coderabbitTrigger: true, maxCycles: 9, reviewers: ['coderabbit', 'greptile'], autoRun: ['coderabbit', 'greptile'] }
  for (const [what, cr, over] of [['deferred', skippedCr, { crTrigger: () => waits(87) }], ['limited', () => limitedCr(at(86)), { crQueue: () => turn('notDue', 87) }]]) {
    let n = 0
    const { result, labels, napMs } = await run({ args: both, napClock: true, ...over,
      reviewsPerCycle: () => quiet([++n < 6 ? cr() : bot('coderabbit'), n < 3 ? bot('greptile', { state: 'working', reason: 'reviewing' }) : bot('greptile')]) })
    assert.equal(result.pass, true, `${what}: ${result.reason}`)
    assert.deepEqual(napMs.slice(0, 3), [1, 2, 60].map(m => m * 60000), what)
    assert.equal(labels.filter(l => /^cr(trigger|queue|request)#[1-3]$/.test(l)).length, 1, `${what}: no relay before its turn`)
  }
})

test('a head with nothing left to ask gives up the turn it registered, once (#721)', async () => {
  const leaves = (labels) => labels.filter(l => l.startsWith('crleave#'))
  const args = { coderabbitTrigger: true, maxCycles: 3 }
  const waitsThen = (last) => { let n = 0; return () => quiet([++n < 2 ? limitedCr(at(20)) : last]) }
  const reviewed = await run({ args, napClock: true, reviewsPerCycle: waitsThen(bot('coderabbit')), ci: (l) => /#[12]\./.test(l) ? RUNNING : GREEN })
  assert.equal(reviewed.result.pass, true, reviewed.result.reason)
  assert.deepEqual(leaves(reviewed.labels), ['crleave#2'], 'not again in the next cycle')
  assert.match(reviewed.calls.find(c => c.label === 'crleave#2').prompt, new RegExp(`--head ${HEAD} --request --register\``))
  const { registered, turnAt, askAt } = reviewed.result.state.reviewClock
  assert.deepEqual([registered, turnAt, askAt], [undefined, undefined, undefined])
  const paused = await run({ args, napClock: true, reviewsPerCycle: waitsThen(bot('coderabbit', { state: 'settled', kind: 'paused', reason: 'Reviews paused' })) })
  assert.deepEqual(leaves(paused.labels), ['crleave#2'])
  const deferredTick = await run({ args, napClock: true, crTrigger: () => waits(40), reviewsPerCycle: (() => { let n = 0; return () => quiet([++n < 2 ? skippedCr() : bot('coderabbit')]) })() })
  assert.deepEqual(leaves(deferredTick.labels), ['crleave#2'], 'a deferred ask registered one too')
  // A PR that ended while it waited, in the launch or before the next one's first cycle.
  const closed = await run({ args, napClock: true, reviews: quiet([limitedCr(at(20))]), prState: (l) => l.includes('crrequest') ? 'CLOSED' : 'OPEN' })
  assert.deepEqual([closed.result.reason, leaves(closed.labels)], ['pr-closed', ['crleave#2']])
  const yielded = await run({ args: { ...args, yieldAfterCycle: true }, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual(leaves(yielded.labels), [], 'a paused launch goes on waiting')
  const merged = await run({ args: { ...args, state: yielded.result.state }, preflight: { prState: 'MERGED' } })
  assert.deepEqual([merged.result.reason, leaves(merged.labels)], ['pr-merged', ['crleave#preflight']])
  // Another head took the PR: the old one's place goes.
  const pushed = await run({ args: { ...args, state: seal({ ...yielded.result.state, expectedHead: FOREIGN }) }, preflight: { head: FOREIGN, prHead: FOREIGN }, reviews: quiet([bot('coderabbit')]) })
  assert.deepEqual(leaves(pushed.labels), ['crleave#2'])
  assert.match(pushed.calls.find(c => c.label === 'crleave#2').prompt, new RegExp(`--head ${HEAD} `))
  assert.deepEqual(leaves((await run({ args, reviews: quiet([bot('coderabbit')]) })).labels), [], 'nothing registered, nothing to give up')
})

test('the reviews lane stops coderabbit-rate-limited too, and another reviewer still waited on is waited for first', async () => {
  // Three launches ahead: the turn its registration is given is already past the wait.
  const lane = await run({
    args: { coderabbitTrigger: true, coderabbitWaitHours: 1, lane: 'reviews', yieldAfterCycle: true }, napClock: true,
    crQueue: () => turn('notDue', 82), reviews: quiet([limitedCr(at(20))]),
  })
  assert.deepEqual([lane.result.reason, lane.result.coderabbitAsk.nextAt, lane.napMs], ['coderabbit-rate-limited', atSeconds(82), []])
  // No reviewer at all: no clock of the head to read a wait from.
  const none = await run({ args: { lane: 'reviews', yieldAfterCycle: true, maxCycles: 3, reviewers: [], autoRun: [] } })
  assert.equal(none.result.reason, 'yielded')
  // A repair pushed in the cycle: the wait that ran out was the old head's, and the launch yields on the new one.
  const pushed = await run({
    args: { coderabbitTrigger: true, autoPush: true, coderabbitWaitHours: 1, lane: 'reviews', yieldAfterCycle: true, maxCycles: 3 }, napClock: true,
    crQueue: () => turn('notDue', 82), reviews: { findings: [finding()], replies: [], bots: [limitedCr(at(20))] },
  })
  assert.ok(pushed.labels.includes('push#1-review'), pushed.labels.join(' '))
  assert.deepEqual([pushed.result.reason, pushed.result.state.expectedHead], ['yielded', shaFor(1)])
  let n = 0
  const both = await run({
    args: { coderabbitTrigger: true, coderabbitWaitHours: 1, maxCycles: 5, reviewers: ['coderabbit', 'greptile'], autoRun: ['coderabbit', 'greptile'] }, napClock: true,
    crRequest: nextHour, reviewsPerCycle: () => quiet([limitedCr(at(20)), ++n < 4 ? bot('greptile', { state: 'working', reason: 'reviewing' }) : bot('greptile')]),
  })
  assert.equal(both.result.reason, 'coderabbit-rate-limited')
  assert.equal(both.result.cycles, 5, 'not while Greptile is still reviewing')
  assert.deepEqual(both.napMs, [1, 2, 3, 15].map(m => m * 60000), "Greptile's pace while it is pending, then CodeRabbit's turn")
  assert.deepEqual(both.result.bots.map(b => b.bot), ['coderabbit'])
})

test('a limit without the switch is settled; a missing reset waits an hour plus a minute from its first sighting', async () => {
  const noSwitch = await run({ reviews: quiet([limitedCr(at(20))]) })
  assert.equal(noSwitch.result.pass, true)
  assert.deepEqual(requests(noSwitch.labels), [])
  let n = 0
  const missing = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true, clockOffset: 7,
    reviewsPerCycle: () => quiet([++n < 4 ? limitedCr(null) : bot('coderabbit')]),
  })
  assert.equal(missing.result.pass, true, missing.result.reason)
  assert.deepEqual(missing.napMs, [60, 1, 10].map(m => m * 60000))
  assert.equal(missing.result.state.reviewClock.limitSeen, at(7))
  assert.equal(missing.result.state.reviewClock.request.tried, at(68))
  assert.ok(missing.calls.find(c => c.label === 'crrequest#3').prompt.includes(`--not-before '${atSeconds(68)}'`))
})

test('distant resets nap in slices of at most an hour without spending the repair budget', async () => {
  for (const [reset, naps] of [[60, [60, 1, 10]], [150, [60, 60, 31, 10]]]) {
    let n = 0
    const { result, labels, napMs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
      reviewsPerCycle: () => quiet([++n <= naps.length ? limitedCr(at(reset)) : bot('coderabbit')]),
    })
    assert.equal(result.pass, true, result.reason)
    assert.deepEqual(napMs, naps.map(m => m * 60000))
    assert.deepEqual(requests(labels), [`crrequest#${naps.length}`])
    assert.equal(result.state.reviewClock.request.at, at(reset + 1))
    assert.equal(result.state.cyclesUsed, 1)
  }
  const passed = await run({ args: { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }, reviews: quiet([limitedCr(at(-5))]) })
  assert.equal(passed.result.reason, 'yielded')
  assert.deepEqual(requests(passed.labels), ['crrequest#1'])
  assert.equal(passed.result.state.cyclesUsed, 0)
})

test('a reset extended by the live script is waited for without recording an attempt', async () => {
  let n = 0
  const { result, labels, napMs } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    crRequest: (label) => label === 'crrequest#2' ? { outcome: 'notDue', detail: 'Review rate limited', retryAt: at(30) }
      : { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: at(30) },
    reviewsPerCycle: () => quiet([++n < 4 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(requests(labels), ['crrequest#2', 'crrequest#3'])
  assert.deepEqual(napMs, [21, 10, 10].map(m => m * 60000))
  assert.equal(result.state.reviewClock.requests, 1)
  assert.equal(result.state.reviewClock.request.tried, at(31))
})

test('a live reset later than the harvest\'s is the one reported and saved', async () => {
  const { result, labels } = await run({
    args: { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }, clockOffset: 21, reviews: quiet([limitedCr(at(20))]),
    crRequest: { outcome: 'notDue', detail: 'Review rate limited', retryAt: at(30) },
  })
  assert.equal(result.reason, 'yielded')
  assert.deepEqual(requests(labels), ['crrequest#1'])
  assert.equal(result.history.at(-1).bots.bots[0].retryWaitMs, 10 * 60000)
  assert.equal(result.coderabbitAsk.nextAt, atSeconds(31))
  assert.equal(result.state.coderabbitRead.retryAt, at(30))
  assert.equal(result.state.reviewClock.request, undefined)
})

test('a newer refusal waits for its own reset and an hour after the last attempt: an edited countdown never shortens it', async () => {
  for (const [reset, naps, askedAt] of [[25, [21, 10, 51, 10], 82], [100, [21, 10, 60, 10, 10], 101]]) {
    let n = 0
    const { result, labels, napMs, calls } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
      reviewsPerCycle: () => quiet([++n <= 2 ? limitedCr(at(20)) : n <= naps.length ? limitedCr(at(reset)) : bot('coderabbit')]),
    })
    assert.equal(result.pass, true, result.reason)
    assert.deepEqual(napMs, naps.map(m => m * 60000))
    assert.deepEqual(requests(labels), ['crrequest#2', `crrequest#${naps.length}`])
    assert.equal(result.state.reviewClock.request.tried, at(askedAt))
    assert.ok(calls.find(c => c.label === `crrequest#${naps.length}`).prompt.includes(`--not-before '${atSeconds(askedAt)}'`))
  }
})

test('failed or lost requests wait a full window, neither duplicated immediately nor stopped', async () => {
  for (const crRequest of [
    { outcome: 'failed', detail: 'post failed', phase: 'post' },
    { outcome: 'failed', detail: 'unknown phase' },
    { outcome: 'notDue', detail: 'no reset', retryAt: null },
    { outcome: 'failed', detail: 'no timestamp', at: 'invalid' },
    null,
  ]) {
    const args = { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }
    const a = await run({ args, clockOffset: 21, crRequest, reviews: quiet([limitedCr(at(20))]) })
    assert.equal(a.result.reason, 'yielded')
    assert.deepEqual(a.result.state.reviewClock.request, { at: null, retryAt: at(20), tried: at(21) })
    assert.deepEqual(a.result.coderabbitAsk, { relaunchAsks: 'request', asked: [{ ask: 'request', at: null, requests: 1 }], nextAt: atSeconds(82), waitEnds: atSeconds(381) })
    const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 22, reviews: quiet([limitedCr(at(20))]) })
    assert.equal(b.result.reason, 'yielded')
    assert.deepEqual(requests(b.labels), [])
    let n = 0
    const c = await run({
      args: { ...args, yieldAfterCycle: false, state: b.result.state }, clockOffset: 22, napClock: true,
      reviewsPerCycle: () => quiet([++n < 4 ? limitedCr(at(20)) : bot('coderabbit')]),
    })
    assert.equal(c.result.pass, true, c.result.reason)
    assert.deepEqual(c.napMs, [9, 51, 10].map(m => m * 60000))
    assert.deepEqual(requests(c.labels), ['crrequest#5'])
    assert.equal(c.result.state.reviewClock.request.tried, at(82))
    assert.equal(c.result.state.reviewClock.requests, 2)
    assert.equal(c.result.state.cyclesUsed, 1)
  }
})

test('a pre-POST read failure gets one retry a launch and is never an attempt, across launches too (#276, #723)', async () => {
  const unposted = { outcome: 'failed', detail: 'gh: HTTP 503', phase: 'read' }
  const args = { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }
  const a = await run({ args, clockOffset: 21, crRequest: unposted, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(a.result.reason, 'yielded')
  assert.equal(a.result.state.reviewClock.request, undefined)
  assert.deepEqual(a.result.coderabbitAsk, { relaunchAsks: 'request', asked: [], nextAt: atSeconds(21), waitEnds: atSeconds(381) })
  // A state from before #723 keeps the retry it had used; it loads, the retry this launch's own again.
  const old = seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, requestUnposted: true } })
  const b = await run({ args: { ...args, state: old }, clockOffset: 22, crRequest: unposted, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(b.result.reason, 'yielded')
  assert.deepEqual(requests(b.labels), ['crrequest#2'])
  assert.deepEqual([b.result.state.reviewClock.request, b.result.state.reviewClock.requestUnposted], [undefined, undefined])
  let n = 0
  const c = await run({
    args: { ...args, yieldAfterCycle: false, state: b.result.state }, clockOffset: 23, napClock: true,
    crRequest: (label) => label === 'crrequest#3' ? unposted : { outcome: 'requested', detail: 'comment 99', commentId: 99 },
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit')]),
  })
  assert.equal(c.result.pass, true, c.result.reason)
  assert.deepEqual(requests(c.labels), ['crrequest#3', 'crrequest#4'])
  assert.deepEqual(c.napMs, [1, 10].map(m => m * 60000))
  assert.equal(c.result.state.reviewClock.requests, 1)
  await assert.rejects(run({ args: { ...args, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, requestUnposted: 1 } }) } }), /not a pr-babysit state/)
})

test('a possibly posted request keeps its hourly floor when the reset moves across a resume', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }
  for (const crRequest of [{ outcome: 'failed', detail: 'post failed', phase: 'post' }, null]) {
    for (const reset of [10, 25, 100]) {
      const a = await run({ args, clockOffset: 21, crRequest, reviews: quiet([limitedCr(at(20))]) })
      assert.deepEqual(a.result.state.reviewClock.request, { at: null, retryAt: at(20), tried: at(21) })
      const due = reset === 100 ? 101 : 82
      let state = a.result.state
      for (const minute of [32, 81, due - 1 / 60]) {
        const b = await run({ args: { ...args, state }, clockOffset: minute, reviews: quiet([limitedCr(at(reset))]) })
        assert.equal(b.result.reason, 'yielded', `${crRequest ? crRequest.outcome : "lost"}, reset ${reset}, minute ${minute}`)
        assert.deepEqual(requests(b.labels), [], 'neither a changed countdown nor the last second permits another request')
        assert.equal(b.result.state.cyclesUsed, 0)
        assert.equal(b.result.state.reviewClock.requests, 1)
        assert.equal(b.result.coderabbitAsk.nextAt, atSeconds(due))
        state = b.result.state
      }
      const c = await run({ args: { ...args, state }, clockOffset: due, reviews: quiet([limitedCr(at(reset))]) })
      assert.equal(c.result.reason, 'yielded')
      assert.deepEqual(requests(c.labels), ['crrequest#5'])
      assert.equal(c.result.state.reviewClock.requests, 2)
      assert.equal(c.result.state.reviewClock.request.tried, at(due))
      assert.equal(c.result.state.cyclesUsed, 0)
      assert.ok(c.calls.find(c => c.label === 'crrequest#5').prompt.includes(`--not-before '${atSeconds(due)}'`))
    }
  }
})

test('review-only quota waits yield uncharged and retain their window across resumes', async () => {
  const args = { coderabbitTrigger: true, lane: 'reviews', yieldAfterCycle: true, maxCycles: 1 }
  let state
  for (const [i, [minute, wait]] of [[0, 60], [60, 60], [120, 31], [151, 10], [154, 7]].entries()) {
    const { result, labels, napMs } = await run({ args: { ...args, state }, clockOffset: minute, reviews: quiet([limitedCr(at(150))]) })
    assert.equal(result.reason, 'yielded')
    assert.equal(result.pass, false, 'a review-only wait makes no CI verdict')
    assert.equal(result.state.cyclesUsed, 0)
    assert.equal(result.state.lastCycle, i + 1)
    assert.equal(result.history.at(-1).bots.bots[0].retryWaitMs, wait * 60000)
    assert.deepEqual(napMs, [], 'yieldAfterCycle returns before sleeping')
    assert.deepEqual(requests(labels), minute === 151 ? ['crrequest#4'] : [])
    assert.equal(labels.some(l => l.startsWith('ci:')), false)
    assert.equal(result.observation.ci, null)
    state = result.state
  }
  assert.equal(state.reviewClock.requests, 1)
  assert.deepEqual(state.reviewClock.request, { at: at(151), retryAt: at(150), tried: at(151) })
})

test('a queued review waits from the request; notLimited records no attempt and re-harvests', async () => {
  let n = 0
  const queued = await run({
    args: { coderabbitTrigger: true, maxCycles: 1 }, clockOffset: 1,
    reviewsPerCycle: () => ({ ...quiet([++n === 1 ? limitedCr(at(0)) : absent('coderabbit', { state: 'queued', reason: 'review requested' })]), headEventAt: at(-20) }),
  })
  assert.equal(queued.result.reason, 'reviews-pending')
  assert.equal(queued.result.cycles, 2)
  assert.equal(headLine(queued.logs)[1], 'cycle 2 summary — CI green, reviews: coderabbit queued (review requested, 9m to cap)')
  n = 0
  const later = await run({
    args: { coderabbitTrigger: true, maxCycles: 2 }, clockOffset: 1, napClock: true,
    crRequest: { outcome: 'notLimited', detail: 'CodeRabbit is working', retryAt: null },
    reviewsPerCycle: () => quiet([++n === 1 ? limitedCr(at(0)) : bot('coderabbit')]),
  })
  assert.equal(later.result.pass, true, later.result.reason)
  assert.equal(later.result.state.reviewClock.request, undefined)
  assert.equal(later.result.state.reviewClock.requests, undefined)
  assert.equal(later.result.state.cyclesUsed, 2, 'a live notLimited reading is normal backoff, not a quota wait')
  assert.deepEqual(later.napMs, [60000], 'normal backoff after the live script contradicted the harvest')
})

test('requests and cycle ids carry across a resume; old clocks load and malformed fields are refused', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 1, yieldAfterCycle: true }
  const a = await run({ args, clockOffset: 21, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(a.result.reason, 'yielded')
  assert.equal(a.result.state.cyclesUsed, 0)
  assert.equal(a.result.state.lastCycle, 1)
  assert.deepEqual(a.result.state.reviewClock.request, { at: at(21), retryAt: at(20), tried: at(21) })
  const b = await run({ args: { ...args, state: a.result.state }, clockOffset: 24, reviews: quiet([limitedCr(at(20))]) })
  assert.equal(b.result.reason, 'yielded')
  assert.deepEqual(requests(b.labels), [])
  assert.equal(b.result.state.cyclesUsed, 0)
  assert.equal(b.result.state.lastCycle, 2)
  assert.deepEqual(b.result.coderabbitAsk, { relaunchAsks: 'request', asked: [{ ask: 'request', at: at(21), requests: 1 }], nextAt: atSeconds(82), waitEnds: atSeconds(381) })
  const c = await run({ args: { ...args, state: b.result.state }, clockOffset: 82, reviews: quiet([limitedCr(at(20))]),
    crRequest: { outcome: 'already', detail: 'comment 99', commentId: 99, retryAt: at(20) } })
  assert.deepEqual(requests(c.labels), ['crrequest#3'])
  assert.equal(c.result.state.reviewClock.requests, 2)
  assert.deepEqual(c.result.coderabbitAsk, { relaunchAsks: 'request', asked: [{ ask: 'request', at: at(82), requests: 2 }], nextAt: atSeconds(143), waitEnds: atSeconds(381) })
  // Before separate ids and tried existed, cyclesUsed was also the last id, and at dated the attempt.
  // A failed one, its time unknown, is dated by the resume that first sees it, never by the head's earlier first observation.
  for (const [requestedAt, nextAt] of [[at(21), 82], [null, 122]]) {
    const { lastCycle, ...old } = a.result.state
    const state = seal({ ...old, cyclesUsed: 1, reviewClock: { sha: HEAD, eventAt: null, since: at(0), request: { at: requestedAt, retryAt: at(20) } } })
    const legacy = await run({ args: { ...args, maxCycles: 2, state }, clockOffset: 61, reviews: quiet([limitedCr(at(20))]) })
    assert.deepEqual(requests(legacy.labels), [])
    assert.equal(legacy.result.state.lastCycle, 2)
    assert.equal(legacy.result.coderabbitAsk.nextAt, atSeconds(nextAt))
    assert.equal(legacy.result.coderabbitAsk.asked[0].requests, 1)
    assert.equal(legacy.result.state.reviewClock.request.tried, requestedAt ? undefined : at(61))
  }
  for (const request of [{ at: 'never', retryAt: at(20) }, { at: null }, { at: null, retryAt: 'soon' }, { at: null, retryAt: null, tried: 'never' }, null]) {
    await assert.rejects(run({ args: { ...args, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, request } }) } }), /not a pr-babysit state/)
  }
  for (const coderabbitWaitHours of [0, 1.5, '6']) {
    await assert.rejects(run({ args: { ...args, state: seal({ ...a.result.state, coderabbitWaitHours }) } }), /not a pr-babysit state/)
  }
  for (const over of [{ limitSeen: 'never' }, { turnAt: 'soon' }, { registered: false }, { requests: -1 }, { requests: 1.5 }]) {
    await assert.rejects(run({ args: { ...args, state: seal({ ...a.result.state, reviewClock: { ...a.result.state.reviewClock, ...over } }) } }), /not a pr-babysit state/)
  }
  for (const lastCycle of [-1, 0.5, '1']) {
    await assert.rejects(run({ args: { ...args, state: seal({ ...a.result.state, lastCycle }) } }), /not a pr-babysit state/)
  }
})

test('a repair after a quota wait still consumes its cycle and yieldOnChange precedes another nap', async () => {
  for (const maxCycles of [1, 2]) {
    let n = 0
    const { result, napMs, labels } = await run({
      args: { coderabbitTrigger: true, maxCycles, yieldOnChange: true }, napClock: true,
      reviewsPerCycle: () => ++n === 1 ? quiet([limitedCr(at(20))]) : { findings: [finding()], replies: [], bots: [limitedCr(at(20))] },
    })
    assert.equal(result.reason, maxCycles === 1 ? 'budget-exhausted' : 'yielded')
    assert.equal(result.state.cyclesUsed, 1)
    assert.equal(result.state.lastCycle, 2)
    assert.deepEqual(napMs, [21 * 60000])
    assert.ok(labels.includes('push#2-review'))
    assert.equal(result.state.expectedHead, shaFor(1))
  }
})

test('waking from a quota wait re-reads a moved head or a closed PR', async () => {
  for (const ending of ['head', 'closed', 'merged']) {
    let n = 0
    const { result, labels, napMs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
      ci: (label) => !label.startsWith('ci:collect#1.') && ending !== 'head' ? { ...GREEN, status: ending } : GREEN,
      reviewsPerCycle: () => ({ ...quiet([limitedCr(at(150))]), ...(++n > 1 && ending === 'head' ? { headSha: FOREIGN } : {}) }),
    })
    assert.equal(result.reason, ending === 'head' ? 'review-report-unusable' : `pr-${ending}`)
    assert.deepEqual(napMs, [60 * 60000])
    assert.deepEqual(requests(labels), [])
    assert.equal(result.state.cyclesUsed, 1)
    assert.equal(result.state.lastCycle, 2)
  }
})

test('CI activity and another pending bot charge a cycle even beside a limited CodeRabbit', async () => {
  for (const other of ['running', 'finished', 'rerun', 'greptile']) {
    let n = 0
    const { result, labels, napMs } = await run({
      args: { coderabbitTrigger: true, maxCycles: 1, reviewers: ['coderabbit', 'greptile'] }, napClock: true,
      ci: (label) => label.startsWith('ci:collect#1.') || other === 'greptile' ? GREEN
        : other === 'rerun' ? redWith(RIG).ci : other === 'running' || label === 'ci:collect#2.1' ? RUNNING : GREEN,
      judge: rerunAll,
      reviewsPerCycle: () => quiet([limitedCr(at(150)), ++n > 1 && other === 'greptile'
        ? bot('greptile', { state: 'working', reason: 'Review in progress' }) : bot('greptile')]),
    })
    assert.equal(result.reason, 'reviews-pending', other)
    assert.equal(result.state.cyclesUsed, 1, other)
    assert.equal(result.state.lastCycle, 2, other)
    assert.deepEqual(napMs, [60 * 60000], other)
    if (other === 'finished') {
      assert.equal(result.observation.ci.status, 'green')
      assert.equal(result.history.at(-1).ciRunning, true)
    }
    if (other === 'rerun') assert.ok(labels.includes('ci:judge#2'))
  }
})

test('a changed handoff beside a quota wait is charged and yields before the nap', async () => {
  const args = { coderabbitTrigger: true, maxCycles: 3, yieldOnChange: true }
  const first = await run({ args, reviews: oneValid })
  assert.equal(first.result.reason, 'yielded')
  const head = first.result.state.expectedHead
  let n = 0
  const second = await run({
    args: { ...args, state: first.result.state }, preflight: { head, prHead: head }, clockOffset: 20, napClock: true,
    reviewsPerCycle: () => ({ findings: ++n === 1 ? [] : [invalidFinding({ commentDigest: 'edited' })],
      replies: [], bots: [limitedCr(at(150))] }),
  })
  assert.equal(second.result.reason, 'yielded')
  assert.equal(second.result.state.cyclesUsed, 2)
  assert.equal(second.result.state.lastCycle, 3)
  assert.deepEqual(second.result.handoffs.map(h => h.commentId), [1])
  assert.deepEqual(second.napMs, [60 * 60000])
  assert.ok(second.logs.some(l => /pausing for the caller — the handoffs changed/.test(l)))
})

test('a failed or lost trigger, and then a failed request, stops CodeRabbit unreviewed, logged and not asked again', async () => {
  const cases = [
    [{ outcome: 'failed', detail: '0 CodeRabbit comments hold one Trigger review box, not 1' }, 'failed (0 CodeRabbit comments hold one Trigger review box, not 1)'],
    [null, 'failed (no answer)'],
  ]
  const crRequest = { outcome: 'failed', detail: 'gh api: boom', retryAt: null, phase: 'post' }
  for (const [crTrigger, line] of cases) {
    const { result, logs, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 2 }, crTrigger, crRequest, reviews: quiet([skippedCr()]) })
    assert.equal(result.reason, 'coderabbit-unreviewed')
    assert.equal(result.cycles, 1)
    assert.deepEqual(triggers(labels), crTrigger === null ? ['crtrigger#1', 'crtrigger#1.retry'] : ['crtrigger#1'])
    assert.deepEqual(requests(labels), ['crrequest#1'])
    assert.ok(logs.includes(`cycle 1: crtrigger#1: ${line}`), logs.join('\n'))
    assert.ok(logs.includes('cycle 1: crrequest#1: failed (gh api: boom)'), logs.join('\n'))
    assert.equal(headLine(logs)[0], `cycle 1 summary — CI green, reviews: coderabbit settled (skipped: ${MANUAL})`)
    assert.deepEqual([result.state.reviewClock.triggeredAt, result.state.reviewClock.request], [null, { at: null, retryAt: null, tried: at(0) }], 'tried and not waiting')
    assert.equal(result.observation.actions.botAsks, undefined, 'no comment named, no receipt')
    assert.deepEqual(result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'tick', at: null }, { ask: 'request', at: null, requests: 1 }] }, 'neither is tried again')
  }
})

test('a CodeRabbit request whose relay died gets no fresh attempt: it reads before it comments, with no lock', async () => {
  const { result, logs, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 2 }, crTrigger: { outcome: 'failed', detail: 'no box' }, crRequest: null, reviews: quiet([skippedCr()]) })
  assert.equal(result.reason, 'coderabbit-unreviewed')
  assert.deepEqual(requests(labels), ['crrequest#1'])
  assert.ok(logs.includes('cycle 1: crrequest#1: failed (no answer)'), logs.join('\n'))
  // Greptile's trigger claims its head under a lock: its relay keeps the fresh attempt.
  const g = await run({ args: { ...GT, maxCycles: 5 }, minutesPerCycle: 3, gTrigger: null, reviews: silentG() })
  assert.deepEqual(gAsks(g.labels), ['greptile#2', 'greptile#2.retry'])
})

test('a failed tick spends no comment: one `@coderabbitai review` asks for the skipped head instead, never a second (#274)', async () => {
  const noBox = { outcome: 'failed', detail: '0 CodeRabbit comments hold one Trigger review box, not 1' }
  let n = 0
  const { result, logs, labels, calls } = await run({
    args: { coderabbitTrigger: true, maxCycles: 3 }, crTrigger: noBox, reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([triggers(labels), requests(labels)], [['crtrigger#1'], ['crrequest#1']])
  const call = calls.find(c => c.label === 'crrequest#1')
  assert.ok(call.prompt.includes(`coderabbit_trigger.py --pr 3888 --repo 'hathach/tinyusb' --head ${HEAD} --request\``), call.prompt)
  assert.ok(call.prompt.includes('that it skipped for a manual review'), call.prompt)
  assert.ok(logs.includes('cycle 1: crrequest#1: requested (comment 99)'), logs.join('\n'))
  assert.equal(headLine(logs)[0], `cycle 1 summary — CI green, reviews: coderabbit review triggered (${MANUAL}, 10m to cap)`)
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), triggeredAt: null, requests: 1, request: { at: at(0), retryAt: null, tried: at(0) } })
  assert.deepEqual(result.observation.launchActions[0].botAsks, [{ bot: 'coderabbit', kind: 'request', outcome: 'requested', commentId: 99, at: at(0), sha: HEAD }])
  // Skipped is not reviewed: the cap after the comment stops it unreviewed, asked once.
  const capped = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, crTrigger: noBox, reviews: quiet([skippedCr()]) })
  assert.equal(capped.result.reason, 'coderabbit-unreviewed')
  assert.deepEqual([triggers(capped.labels), requests(capped.labels)], [['crtrigger#1'], ['crrequest#1']])
  assert.deepEqual(capped.result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'tick', at: null }, { ask: 'request', at: at(0), requests: 1 }] })
  // A relaunch on a state whose tick failed before the fallback existed (hathach/agentrc#300) comments once, and the next asks nothing.
  const a = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }, reviews: quiet([skippedCr()]) })
  const { request, ...clock } = { ...a.result.state.reviewClock, triggeredAt: null }
  const failedTick = seal({ ...a.result.state, reviewClock: clock })
  const b = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true, state: failedTick }, clockOffset: 12, reviews: quiet([skippedCr()]) })
  assert.deepEqual([triggers(b.labels), requests(b.labels)], [[], ['crrequest#2']])
  assert.deepEqual(b.result.state.reviewClock.request, { at: at(12), retryAt: null, tried: at(12) })
  const c = await run({ args: { coderabbitTrigger: true, maxCycles: 3, state: b.result.state }, clockOffset: 24, reviews: quiet([skippedCr()]) })
  assert.deepEqual([triggers(c.labels), requests(c.labels)], [[], []], 'never a second comment on the head')
  assert.equal(c.result.reason, 'coderabbit-unreviewed')
  const d = await run({ args: { coderabbitTrigger: true, maxCycles: 3 }, crTrigger: noBox, crRequest: { outcome: 'already', detail: 'comment 51', commentId: 51, retryAt: null },
    reviews: quiet([skippedCr()]) })
  assert.deepEqual(requests(d.labels), ['crrequest#1'])
  assert.equal(d.result.state.reviewClock.request.at, at(0), "the script's own check finds the standing comment, and it is waited on")
})

test('a check run titled as a manual-review skip with no box gets its one `@coderabbitai review` per head (#530)', async () => {
  // harvest.py's reading of hathach/agentrc#529's head: the check run's title alone, its summary holding no box.
  const titled = skippedCr(`Review skipped: manual review required (check run; titled "${MANUAL}")`)
  const noBox = { outcome: 'failed', detail: '0 CodeRabbit comments hold one Trigger review box, not 1' }
  let n = 0
  const { result, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 3 }, crTrigger: noBox,
    reviewsPerCycle: () => quiet([++n === 1 ? titled : bot('coderabbit')]) })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([triggers(labels), requests(labels)], [['crtrigger#1'], ['crrequest#1']])
  const a = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true }, crTrigger: noBox, reviews: quiet([titled]) })
  assert.deepEqual([triggers(a.labels), requests(a.labels)], [['crtrigger#1'], ['crrequest#1']])
  const b = await run({ args: { coderabbitTrigger: true, maxCycles: 3, state: a.result.state }, clockOffset: 12, reviews: quiet([titled]) })
  assert.deepEqual([triggers(b.labels), requests(b.labels)], [[], []], 'never a second ask on the head')
  assert.equal(b.result.reason, 'coderabbit-unreviewed')
  const moved = seal({ ...a.result.state, expectedHead: shaFor(1) })
  const c = await run({ args: { coderabbitTrigger: true, maxCycles: 3, yieldAfterCycle: true, state: moved }, clockOffset: 20, crTrigger: noBox,
    preflight: { head: shaFor(1), prHead: shaFor(1) }, reviews: quiet([titled]) })
  assert.deepEqual([triggers(c.labels), requests(c.labels)], [['crtrigger#2'], ['crrequest#2']], 'a new head is asked again, once')
})

test('a failed CodeRabbit review gets one `@coderabbitai review` per head, waited on to the cap, never an unreadable wait (#499)', async () => {
  const failedCr = () => bot('coderabbit', { state: 'settled', kind: 'failed', sha: 'head', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  let n = 0
  const { result, logs, labels, calls } = await run({
    args: { coderabbitTrigger: true, maxCycles: 3 }, reviewsPerCycle: () => quiet([++n === 1 ? failedCr() : bot('coderabbit')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([triggers(labels), requests(labels)], [[], ['crrequest#1']])
  const call = calls.find(c => c.label === 'crrequest#1')
  assert.ok(call.prompt.includes(`--head ${HEAD} --request\``), call.prompt)
  assert.ok(call.prompt.includes('again, its review of the head failed'), call.prompt)
  assert.ok(logs.includes('cycle 1: crrequest#1: requested (comment 99)'), logs.join('\n'))
  assert.equal(headLine(logs)[0], 'cycle 1 summary — CI green, reviews: coderabbit review triggered (check run: Review failed, 10m to cap)')
  // Still failed at the cap after its one request: stopped unreviewed, never asked twice and never read as unreadable.
  const capped = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, reviews: quiet([failedCr()]) })
  assert.equal(capped.result.reason, 'coderabbit-unreviewed')
  assert.deepEqual([triggers(capped.labels), requests(capped.labels)], [[], ['crrequest#1']])
  assert.deepEqual(capped.result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'request', at: at(0), requests: 1 }] })
  // Without the switch nothing is asked, and a failed review settles at once.
  const plain = await run({ args: { maxCycles: 2 }, reviews: quiet([failedCr()]) })
  assert.equal(plain.result.pass, true, plain.result.reason)
  assert.deepEqual(requests(plain.labels), [])
})

test('a PR over CodeRabbit\'s file limit is asked nothing, waits for nothing and stops with the count (#733)', async () => {
  const reason = 'review skipped: too many files (101, limit 100)'
  const over = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, reviews: quiet([skippedCr(reason)]) })
  assert.deepEqual([over.result.reason, over.result.cycles], ['coderabbit-unreviewed', 1])
  assert.deepEqual([triggers(over.labels), requests(over.labels)], [[], []])
  assert.deepEqual(over.result.coderabbitAsk, { relaunchAsks: null, asked: [], tooManyFiles: reason })
  // The wait after an earlier ask ends with it.
  let n = 0
  const asked = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, reviewsPerCycle: () => quiet([++n === 1 ? skippedCr() : skippedCr(reason)]) })
  assert.deepEqual([asked.result.reason, asked.result.cycles, triggers(asked.labels)], ['coderabbit-unreviewed', 2, ['crtrigger#1']])
  // So does a turn waited for among the host's launches.
  n = 0
  const turn = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, reviewsPerCycle: () => quiet([++n === 1 ? limitedCr(at(60)) : skippedCr(reason)]) })
  assert.deepEqual([turn.result.reason, requests(turn.labels)], ['coderabbit-unreviewed', []])
  assert.ok(turn.labels.some(l => l.startsWith('crleave#')), turn.labels.join())
})

// harvest.py's reading of a CodeRabbit check run skipped as "No files to review".
const noFilesCr = () => bot('coderabbit', { state: 'settled', kind: 'skipped', evidence: ['check run completed/skipped'], reason: 'check run skipped: No files to review' })

test('a "No files to review" skip gets one `@coderabbitai full review` per head, waited on to the cap, never read as reviewed (#577)', async () => {
  let n = 0
  const { result, logs, labels, calls } = await run({
    args: { coderabbitTrigger: true, maxCycles: 3 }, reviewsPerCycle: () => quiet([++n === 1 ? noFilesCr() : bot('coderabbit')]), crRequest: { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null, full: true },
  })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual([triggers(labels), requests(labels)], [[], ['crrequest#1']], 'no box asks a no-files skip')
  const call = calls.find(c => c.label === 'crrequest#1')
  assert.ok(call.prompt.includes(`--head ${HEAD} --request\``), call.prompt)
  assert.ok(call.prompt.includes('in full, as it skipped the head with no files to review'), call.prompt)
  assert.equal(headLine(logs)[0], 'cycle 1 summary — CI green, reviews: coderabbit review triggered (check run skipped: No files to review, 10m to cap)')
  // The skip standing at the cap after its one request stops unreviewed, and says so.
  const capped = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, reviews: quiet([noFilesCr()]), crRequest: { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null, full: true } })
  assert.equal(capped.result.reason, 'coderabbit-unreviewed')
  assert.deepEqual([triggers(capped.labels), requests(capped.labels)], [[], ['crrequest#1']])
  assert.deepEqual(capped.result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'request', at: at(0), requests: 1, full: true }], nothingToReview: true })
  // Without the switch nothing is asked, and nothing requires CodeRabbit.
  const plain = await run({ args: { maxCycles: 2 }, reviews: quiet([noFilesCr()]) })
  assert.equal(plain.result.pass, true, plain.result.reason)
  assert.deepEqual(requests(plain.labels), [])
})

test('an incremental ask that then meets a "No files to review" skip is reported as the command it sent (#577)', async () => {
  const failedCr = () => bot('coderabbit', { state: 'settled', kind: 'failed', sha: 'head', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  let n = 0
  const { result, labels } = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5,
    reviewsPerCycle: () => quiet([++n === 1 ? failedCr() : noFilesCr()]) })
  assert.equal(result.reason, 'coderabbit-unreviewed')
  assert.deepEqual(requests(labels), ['crrequest#1'], 'its one ask on the head is spent')
  assert.deepEqual(result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'request', at: at(0), requests: 1 }], nothingToReview: true })
})

test('the recorded ask is the command the trigger script sent, not the workflow\'s own reading (#577)', async () => {
  const failedCr = () => bot('coderabbit', { state: 'settled', kind: 'failed', sha: 'head', evidence: ['check run completed/neutral'], reason: 'check run: Review failed' })
  // The workflow read a failed review; the script, reading again, found the no-files skip and asked in full.
  const { result } = await run({ args: { coderabbitTrigger: true, maxCycles: 4 }, minutesPerCycle: 5, reviews: quiet([failedCr()]),
    crRequest: { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null, full: true } })
  assert.equal(result.reason, 'coderabbit-unreviewed')
  assert.deepEqual(result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'request', at: at(0), requests: 1, full: true }] })
})

test('an adopted base merge CodeRabbit finds nothing to review on is asked once, across resumes and a rate limit (#577)', async () => {
  const Y = { coderabbitTrigger: true, maxCycles: 6, yieldAfterCycle: true }
  // The head before the merge, reviewed: the merge adopted on top of it carries the same net diff.
  const a = await run({ args: Y, reviews: quiet([bot('coderabbit')]) })
  assert.equal(a.result.pass, true, a.result.reason)
  const b = await run({ args: { ...Y, state: a.result.state, adoptHead: ADOPT }, preflight: { head: ADOPT, prHead: HEAD }, clockOffset: 20, reviews: quiet([noFilesCr()]), crRequest: { outcome: 'requested', detail: 'comment 99', commentId: 99, retryAt: null, full: true } })
  assert.equal(b.result.state.expectedHead, ADOPT)
  assert.equal(b.result.reason, 'yielded', 'waiting on its ask, not stopped')
  assert.deepEqual(requests(b.labels), ['crrequest#2'])
  assert.ok(b.calls.find(c => c.label === 'crrequest#2').prompt.includes(`--head ${ADOPT} --request\``))
  assert.deepEqual(b.result.state.reviewClock.request, { at: at(20), retryAt: null, tried: at(20), full: true })
  const resumed = (over) => run({ args: { ...Y, state: b.result.state }, preflight: { head: ADOPT, prHead: ADOPT }, ...over })
  const reviewed = await resumed({ clockOffset: 25, reviews: quiet([bot('coderabbit')]) })
  assert.equal(reviewed.result.pass, true, reviewed.result.reason)
  assert.deepEqual(requests(reviewed.labels), [])
  const stood = await resumed({ clockOffset: 31, reviews: quiet([noFilesCr()]) })
  assert.equal(stood.result.reason, 'coderabbit-unreviewed', 'a skip is never a review')
  assert.equal(stood.result.head, ADOPT)
  assert.deepEqual(requests(stood.labels), [], 'never a second ask on the head')
  assert.deepEqual(stood.result.coderabbitAsk, { relaunchAsks: null, asked: [{ ask: 'request', at: at(20), requests: 1, full: true }], nothingToReview: true })
  // A limit after the ask waits out the window its request opened: nothing asked again before it.
  const limited = await resumed({ clockOffset: 22, reviews: quiet([limitedCr(at(30))]) })
  assert.equal(limited.result.reason, 'yielded', limited.result.reason)
  assert.deepEqual(requests(limited.labels), [])
  // A state that stopped on the skip before this ask existed: a relaunch with the switch asks once, the next nothing.
  const { request, requests: _, ...clock } = b.result.state.reviewClock
  const unasked = seal({ ...b.result.state, reviewClock: clock })
  const c = await run({ args: { ...Y, state: unasked }, preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 40, reviews: quiet([noFilesCr()]) })
  assert.deepEqual(requests(c.labels), ['crrequest#3'])
  const d = await run({ args: { ...Y, state: c.result.state }, preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 52, reviews: quiet([noFilesCr()]) })
  assert.deepEqual(requests(d.labels), [])
  assert.equal(d.result.reason, 'coderabbit-unreviewed')
})

test('a cycle that asked a bot to review and then met a GitHub rate limit stays charged', async () => {
  const { result, labels } = await run({
    args: { coderabbitTrigger: true, maxCycles: 4 }, reviews: quiet([skippedCr()]),
    inventoryWait: afterReviewLane('crtrigger#1'), garble: limitedInventory,
  })
  assert.equal(result.reason, 'github-rate-limited')
  assert.deepEqual(triggers(labels), ['crtrigger#1'])
  assert.deepEqual(result.observation.actions.botAsks.map(a => [a.kind, a.commentId]), [['tick', 5]])
  assert.equal(result.state.cyclesUsed, 1, 'the posted ask is work: the cycle is not rolled back')
})

test('the CodeRabbit requirement outlives its switch: a resume waits on the earlier ask, asks nothing, and stops at its cap (#191)', async () => {
  const Y = { maxCycles: 4, yieldAfterCycle: true }
  const ticked = await run({ args: { ...Y, coderabbitTrigger: true }, reviews: quiet([skippedCr()]) })
  assert.equal(ticked.result.state.coderabbitRequired, true)
  const limited = await run({ args: { ...Y, coderabbitTrigger: true }, clockOffset: 21, reviews: quiet([limitedCr(at(20))]) })
  assert.deepEqual(limited.result.state.reviewClock.request, { at: at(21), retryAt: at(20), tried: at(21) })
  for (const [name, a, reviews, asked] of [['tick', ticked, quiet([skippedCr()]), 0], ['request', limited, quiet([limitedCr(at(20))]), 21]]) {
    const b = await run({ args: { ...Y, state: a.result.state }, clockOffset: asked + 3, reviews })
    assert.equal(b.result.reason, 'yielded', `${name}: three minutes after the ask, still waiting`)
    assert.deepEqual([...triggers(b.labels), ...requests(b.labels)], [], `${name}: nothing asked without the switch`)
    assert.equal(b.result.state.coderabbitRequired, true, name)
    assert.deepEqual(b.result.coderabbitAsk, name === 'tick' ? { relaunchAsks: null, asked: [{ ask: name, at: at(asked) }] }
      : { relaunchAsks: 'request', asked: [{ ask: name, at: at(asked), requests: 1 }], nextAt: atSeconds(82), waitEnds: atSeconds(381) }, `${name}: a relaunch with the switch reports its next ask`)
    const c = await run({ args: { ...Y, state: b.result.state }, clockOffset: asked + 10, reviews })
    assert.equal(c.result.reason, 'coderabbit-unreviewed', `${name}: the cap counted from the ask`)
    assert.deepEqual(c.result.bots.map(b => [b.bot, b.state, b.kind]), [['coderabbit', 'settled', name === 'tick' ? 'skipped' : 'limited']])
    const d = await run({ args: { ...Y, state: b.result.state }, clockOffset: asked + 5, reviews: quiet([bot('coderabbit')]) })
    assert.equal(d.result.pass, true, `${name}: only its review discharges it`)
    assert.equal(d.result.coderabbitAsk, undefined, name)
  }
  // A new head without the switch is never ticked or asked about: a skip or a limit with nothing to wait on stops at once.
  for (const [name, reviews] of [['skipped', quiet([skippedCr()])], ['limited', quiet([limitedCr(at(15))])]]) {
    const f = await run({ args: { ...Y, state: ticked.result.state, adoptHead: ADOPT }, preflight: { head: ADOPT, prHead: HEAD }, clockOffset: 20, reviews })
    assert.deepEqual([...triggers(f.labels), ...requests(f.labels)], [], `${name}: nothing asked without the switch`)
    assert.equal(f.result.reason, 'coderabbit-unreviewed', name)
    assert.equal(f.result.head, ADOPT, name)
  }
  // A state from before the latch records the switch by its ask.
  const { coderabbitRequired, ...legacy } = ticked.result.state
  const e = await run({ args: { ...Y, state: seal(legacy) }, clockOffset: 10, reviews: quiet([skippedCr()]) })
  assert.equal(e.result.reason, 'coderabbit-unreviewed')
  assert.equal(e.result.state.coderabbitRequired, true)
  await assert.rejects(run({ args: { ...Y, state: seal({ ...ticked.result.state, coderabbitRequired: false }) } }), /not a pr-babysit state/)
  const never = await run({ args: { maxCycles: 3 }, reviews: quiet([skippedCr()]) })
  assert.equal(never.result.state.coderabbitRequired, undefined, 'no switch, no ask: not required')
})

test('a resume that stops before its own harvest still names the CodeRabbit ask from the last reading of the head', async () => {
  const Y = { maxCycles: 4, yieldAfterCycle: true }
  const ticked = await run({ args: { ...Y, coderabbitTrigger: true }, reviews: quiet([skippedCr()]) })
  const limited = await run({ args: { ...Y, coderabbitTrigger: true }, clockOffset: 21, reviews: quiet([limitedCr(at(20))]) })
  const unasked = await run({ args: { ...Y, coderabbitTrigger: true }, reviews: quiet([limitedCr(at(30))]) })
  assert.deepEqual(unasked.result.state.coderabbitRead, { head: HEAD, state: 'settled', kind: 'limited', reason: 'Review rate limited', retryAt: at(30) })
  for (const [name, a, want] of [['tick', ticked, { relaunchAsks: null, asked: [{ ask: 'tick', at: at(0) }] }],
    ['request', limited, { relaunchAsks: 'request', asked: [{ ask: 'request', at: at(21), requests: 1 }], nextAt: atSeconds(82), waitEnds: atSeconds(381) }],
    ['unasked', unasked, { relaunchAsks: 'request', asked: [], nextAt: atSeconds(31), waitEnds: atSeconds(360) }]]) {
    const b = await run({ args: { ...Y, state: a.result.state }, reviews: new Error('validator exploded') })
    assert.equal(b.result.reason, 'review-validator-died', name)
    assert.deepEqual(b.result.coderabbitAsk, want, `${name}: the carried reading answers for a launch with none of its own`)
    assert.deepEqual(b.result.state.coderabbitRead, a.result.state.coderabbitRead, `${name}: and is carried on`)
  }
  const reviewed = await run({ args: { ...Y, state: ticked.result.state }, reviews: quiet([bot('coderabbit')]) })
  assert.equal(reviewed.result.state.coderabbitRead.state, 'reviewed', 'this launch\'s reading replaces the carried one')
  const moved = await run({ args: { ...Y, state: ticked.result.state, adoptHead: ADOPT }, preflight: { head: ADOPT, prHead: HEAD }, reviews: new Error('validator exploded') })
  assert.equal(moved.result.reason, 'review-validator-died')
  assert.equal(moved.result.coderabbitAsk, undefined, 'a reading of another head says nothing of this one')
  assert.equal(moved.result.state.coderabbitRead, undefined, 'nor is it carried')
  await assert.rejects(run({ args: { ...Y, state: seal({ ...ticked.result.state, coderabbitRead: { head: HEAD } }) } }), /not a pr-babysit state/)
})

test('a pass names each reviewer read without a review of the head; two required reviews missing stop on CodeRabbit first', async () => {
  const pass = await run({ args: { ...G, maxCycles: 2 }, reviews: quiet([skippedCr(), bot('greptile', { state: 'settled', kind: 'limited', reason: 'paused notice on the head: Greptile did not review it' })]) })
  assert.equal(pass.result.pass, true, pass.result.reason)
  assert.deepEqual(pass.result.unreviewed.map(b => [b.bot, b.state, b.kind]), [['coderabbit', 'settled', 'skipped'], ['greptile', 'settled', 'limited']])
  const clean = await run({ args: { ...G, maxCycles: 2 }, reviews: quiet([bot('coderabbit'), absent('greptile', { state: 'harvested', reason: '0 comment(s) harvested' })]) })
  assert.equal(clean.result.pass, true, clean.result.reason)
  assert.equal('unreviewed' in clean.result, false, 'a reviewed head and a harvest-only reviewer leave nothing to name')
  const both = await run({ args: { ...GT, coderabbitTrigger: true, maxCycles: 8 }, minutesPerCycle: 2, reviews: quiet([skippedCr(), absent('greptile')]) })
  assert.equal(both.result.reason, 'coderabbit-unreviewed')
  assert.deepEqual(both.result.bots.map(b => b.bot), ['coderabbit', 'greptile'])
  assert.ok(both.logs.some(l => /PR green, but CodeRabbit has not reviewed 0f1e2d3, and coderabbitTrigger made its review required: .*; Greptile has not reviewed 0f1e2d3, and greptileTrigger made/.test(l)), both.logs.join('\n'))
})

test('a returned state is sealed, compact and leads with its digest', async () => {
  const first = await run({ args: { yieldAfterCycle: true, maxCycles: 4 } })
  const { state } = first.result
  assert.equal(Object.keys(first.result)[0], 'stateDigest', 'the digest survives a truncated result')
  assert.equal(first.result.stateDigest, state.digest)
  assert.equal(state.version, 4)
  assert.equal('history' in state, false)
  assert.equal(state.last.cycle, 1)
  assert.deepEqual(Object.keys(state.last).filter(k => !['cycle', 'head', 'lane', 'adoption', 'reviewPushFailed', 'ciPushFailed'].includes(k)), [],
    'reports stay in the result, not the state')
  const second = await run({ args: { yieldAfterCycle: true, maxCycles: 4, state } })
  const third = await run({ args: { yieldAfterCycle: true, maxCycles: 4, state: second.result.state } })
  assert.equal(third.result.state.cyclesUsed, 3)
  assert.ok(JSON.stringify(third.result.state).length < JSON.stringify(state).length + 200, 'launches do not accumulate history')
})

test('a changed, old-format or malformed state is refused before anything runs', async () => {
  // A state holding a CI cache entry, which a shape row below breaks.
  const { state } = (await run({ args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })).result
  const { digest, ...st } = state
  const edited = JSON.stringify(state).replace('"cyclesUsed":1', '"cyclesUsed":0')
  assert.notEqual(edited, JSON.stringify(state))
  for (const [name, bad, expected] of [
    ['an edited field', { ...state, cyclesUsed: 0 }, /state digest mismatch/],
    ['edited JSON text', edited, /state digest mismatch/],
    ['version 3', seal({ ...state, version: 3 }), /not a pr-babysit state of version 4/],
    // A field the writer always saves.
    ...['deferrals', 'acceptedFailures', 'decisions', 'holds', 'ciCache', 'build'].map(key => {
      const { [key]: _, ...partial } = st
      return [`no ${key}`, seal(partial), /state is not a pr-babysit state of version 4/]
    }),
    // A malformed CI cache.
    ...[{ ...st.ciCache, entries: [{ head: HEAD, link: 'x', bucket: 'fail', digest: 7 }] },
      { ...st.ciCache, reruns: [{ head: HEAD, link: 'x' }] }, { entries: [] },
      { ...st.ciCache, entries: st.ciCache.entries.map(({ bucket, ...e }) => e) },
      { ...st.ciCache, entries: st.ciCache.entries.map(({ digest, ...e }) => e) }].map(ciCache => [`ciCache ${JSON.stringify(ciCache)}`, seal({ ...st, ciCache }), /not a pr-babysit state/]),
  ]) {
    const trace = []
    await assert.rejects(run({ trace, args: { ...YIELD, state: bad } }), expected, name)
    assert.deepEqual(trace, [], `no agent ran: ${name}`)
  }
})

// The state a launch saves after refuting `findings`, and a stateRef to it.
const saved = async (findings) => {
  const first = await run({
    reviews: { findings, replies: findings.map(f => ({ commentId: f.commentId, body: 'not so' })), bots: 'reviewed' },
    args: { maxCycles: 3, yieldAfterCycle: true },
  })
  const { state, stateDigest } = first.result
  return { state, stateRef: { outputFile: '/tmp/tasks/w1.output', digest: stateDigest } }
}
// A decision reason a copying model once "corrected".
const REASON = 'SKILL.md:146 at head (144 at eda9a913) — é ✓ "q" \\ end'
const savedForLoad = () => saved([invalidFinding({ reason: REASON })])
const loadWith = (state, stateRef, garble) => run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, garble })
const onLoad = (change) => (l, a) => l.startsWith('state:load') ? change(a) : a

test('stateRef loads the saved state whole from the file state_transfer.py emits, exactly', async () => {
  const { state, stateRef } = await savedForLoad()
  const loaded = await loadWith(state, stateRef)
  assert.deepEqual(loaded.labels.slice(0, 2), ['state:load', 'preflight'])
  assert.match(loaded.calls[0].prompt, /run exactly `AGENTRC_EMIT='[^']+\/agentrc-emit\/r1\/state_load\.1\.[0-9a-f]{8}\.js' python3 "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}"\/skills\/pr-babysit\/scripts\/state_transfer\.py '\/tmp\/tasks\/w1\.output'` /)
  assert.equal(loaded.calls[0].agentType, 'relay')
  assert.match(loaded.loads[0], new RegExp(`/agentrc-emit/r1/${SENTINEL}$`), 'the emit directory checked before any line goes in')
  assert.match(loaded.loads[1], /\/state_load\.1\.[0-9a-f]{8}\.js$/, 'the state comes from the file, by workflow()')
  assert.equal(loaded.result.state.cyclesUsed, 2, 'the loaded state carries the budget')
  assert.equal(loaded.result.state.decisions[0][1].reason, REASON, 'free text arrives byte for byte')
  const windows = await loadWith(state, { ...stateRef, outputFile: 'C:\\Users\\me\\tasks\\w1.output' })
  assert.match(windows.calls[0].prompt, /state_transfer\.py 'C:\/Users\/me\/tasks\/w1\.output'` /, 'a Windows path, spelled with slashes')
  assert.equal(windows.result.state.cyclesUsed, 2)
  // launch_result.py's path on a host whose user name has a blank: single-quoted, it stays one word.
  const spaced = await loadWith(state, { ...stateRef, outputFile: 'C:\\Users\\John Smith\\tasks\\w1.output' })
  assert.match(spaced.calls[0].prompt, /state_transfer\.py 'C:\/Users\/John Smith\/tasks\/w1\.output'` /)
  assert.equal(spaced.result.state.cyclesUsed, 2)
})

test('a line whose path its relay typed another way is this call\'s, one of another file is not (#735)', async () => {
  const { state, stateRef } = await savedForLoad()
  const typed = (typedAs) => run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, typedAs })
  for (const as of [f => f.replace(/^\/([^/]+)\//, '/$1/.claude/../'), f => f.replace('/agentrc-emit/', '//agentrc-emit/./')]) {
    const got = await typed((l, f) => as(f))
    assert.deepEqual(got.labels.slice(0, 2), ['state:load', 'preflight'], got.result.detail)
    assert.equal(got.result.state.cyclesUsed, 2, 'every later relay too')
  }
  for (const as of [f => f.replace('.js', '.jz'), f => f.replace('/r1/', '/r1/../r2/'), f => `/${f}`, f => f.slice(1), f => f.toUpperCase(), () => null]) {
    const got = await typed((l, f) => as(f))
    assert.deepEqual([got.result.reason, got.labels], ['state-transfer-failed', ['state:load', 'state:load.retry']])
    assert.match(got.result.detail, /holds no line written for it$/)
  }
})

test('a state:load whose relay mistyped the stateRef path is asked again, by another model (#742)', async () => {
  const { state, stateRef } = await savedForLoad()
  const off = '/tmp/tasks/w.output'
  const missing = { error: `cannot read ${off}: No such file or directory`, file: off }
  const once = await loadWith(state, stateRef, (l, a) => l === 'state:load' ? missing : a)
  assert.deepEqual(once.labels.slice(0, 3), ['state:load', 'state:load.retry', 'preflight'])
  assert.deepEqual(once.calls.slice(0, 2).map(c => c.model), ['haiku', 'sonnet'])
  assert.equal(once.result.state.cyclesUsed, 2)
  // Even a whole state is not the one asked for.
  for (const answer of [() => missing, a => ({ ...a, file: off }), a => ({ ...a, file: null })]) {
    const got = await loadWith(state, stateRef, onLoad(answer))
    assert.deepEqual([got.result.reason, got.labels], ['state-transfer-failed', ['state:load', 'state:load.retry']])
    assert.match(got.result.detail, /^the relay ran state_transfer\.py on .+, not on stateRef\.outputFile$/)
  }
  // Its own file's error is its answer, and a script older than the member reads as before.
  const own = await loadWith(state, stateRef, onLoad(() => ({ error: 'the state in /tmp/tasks/w1.output has no digest', file: stateRef.outputFile })))
  assert.deepEqual([own.labels, own.result.detail], [['state:load'], 'state_transfer.py: the state in /tmp/tasks/w1.output has no digest'])
  const older = await loadWith(state, stateRef, onLoad(({ file, ...a }) => a))
  assert.deepEqual(older.labels.slice(0, 2), ['state:load', 'preflight'])
})

test('a state:load of the right file under another spelling is taken, its error asked again (#742)', async () => {
  const { state, stateRef } = await savedForLoad()
  for (const file of ['/tmp/tasks/./w1.output', '/tmp//tasks/w1.output', '/tmp/tasks/x/../w1.output']) {
    const loaded = await loadWith(state, stateRef, onLoad(a => ({ ...a, file })))
    assert.deepEqual(loaded.labels.slice(0, 2), ['state:load', 'preflight'], file)
    assert.equal(loaded.result.state.cyclesUsed, 2)
    // A spelling through a missing directory reads ENOENT, though the file is there.
    const missing = { error: `cannot read ${file}: No such file or directory`, file }
    const again = await loadWith(state, stateRef, (l, a) => l === 'state:load' ? missing : a)
    assert.deepEqual(again.labels.slice(0, 3), ['state:load', 'state:load.retry', 'preflight'], file)
    assert.equal(again.result.state.cyclesUsed, 2)
    const forged = await loadWith(state, stateRef, onLoad(a => ({ ...a, file, digest: '00000000' })))
    assert.deepEqual([forged.labels, forged.result.detail], [['state:load'], 'the loaded state does not match stateRef.digest'])
  }
  for (const file of ['/tmp/tasks/../w1.output', '/tmp/tasks/./w2.output', '//tmp/tasks/w1.output']) {
    const other = await loadWith(state, stateRef, onLoad(a => ({ ...a, file })))
    assert.deepEqual([other.result.reason, other.labels], ['state-transfer-failed', ['state:load', 'state:load.retry']], file)
  }
})

test('a state whose cycles are spent loads, then stops before preflight', async () => {
  const { state, stateRef } = await savedForLoad()
  const stopped = await run({ args: { yieldAfterCycle: true, maxCycles: 1, stateRef }, load: state })
  assert.equal(stopped.result.reason, 'budget-exhausted')
  assert.equal(stopped.labels.includes('preflight'), false)
  assert.ok(stopped.result.state, 'stopped by the loaded, sealed state')
  const full = seal({ ...state, maxCycles: 1 })
  const fullRef = { ...stateRef, digest: full.digest }
  const byState = await run({ args: { yieldAfterCycle: true, stateRef: fullRef }, load: full })
  assert.equal(byState.result.reason, 'budget-exhausted', 'the state\'s own ceiling when the launch names none')
  const raised = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef: fullRef }, load: full })
  assert.ok(raised.labels.includes('preflight'), 'a larger maxCycles loads and runs')
})

test('the stateRef bootstrap runs under the interpreter python names, before preflight (#234)', async () => {
  const { state, stateRef } = await savedForLoad()
  const named = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef, python: '/opt/My Python/python3' }, load: state })
  assert.deepEqual(named.labels.slice(0, 2), ['state:load', 'preflight'])
  assert.match(named.calls[0].prompt, / '\/opt\/My Python\/python3' "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}"\/skills\/pr-babysit\/scripts\/state_transfer\.py /)
  assert.deepEqual(interpreters(named.calls), ["'/opt/My Python/python3'"])
  assert.match(named.journal[0].prompt, /`'\/opt\/My Python\/python3' "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}"\/skills\/pr-babysit\/scripts\/facts\.py emit-dir`/)
  assert.equal(named.result.state.cyclesUsed, 2)
  const bare = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state })
  assert.equal(SCRIPT_RUN.exec(bare.calls[0].prompt)[1], 'python3')
  assert.equal(SCRIPT_RUN.exec(bare.calls.find(c => c.label === 'preflight').prompt)[1], 'python3')
})

test('a state that does not check out, or no line of this run, blocks before preflight with the stateRef untouched', async () => {
  const { state, stateRef } = await savedForLoad()
  const once = await loadWith(state, stateRef, (l, a) => l === 'state:load' ? null : a)
  assert.deepEqual(once.labels.slice(0, 3), ['state:load', 'state:load.retry', 'preflight'])
  assert.equal(once.result.state.cyclesUsed, 2)
  // The live loader's "correction" (146 -> 144): the state stays well formed and keeps its digest, so only the seal can tell.
  const forged = await loadWith(state, stateRef, onLoad(a => JSON.parse(JSON.stringify(a).replace('SKILL.md:146', 'SKILL.md:144'))))
  const other = seal({ ...state, maxCycles: 9 })
  // A read-only load that brought no line back gets one fresh attempt; a line, refused or off the digest, is the file's answer.
  for (const [got, detail] of [
    [forged, /does not match stateRef\.digest/],
    [await loadWith(state, stateRef, onLoad(() => ({ digest: stateRef.digest, state: other }))), /does not match stateRef\.digest/],
    [await loadWith(state, stateRef, onLoad(() => ({ error: 'cannot read /tmp/tasks/w1.output: No such file or directory' }))), /^state_transfer\.py: cannot read/],
    [await loadWith(state, stateRef, onLoad(() => null)), /^the relay died$/],
    [await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: new Error('boom') }), /^the relay died$/],
  ]) {
    assert.deepEqual([got.result.status, got.result.reason, got.result.stateRef], ['blocked', 'state-transfer-failed', stateRef])
    assert.match(got.result.detail, detail)
    assert.deepEqual(got.labels, /^the relay died$/.test(got.result.detail) ? ['state:load', 'state:load.retry'] : ['state:load'], 'nothing past the loader runs')
  }
})

// Decisions on other comments, as a large PR's state holds them, taking a state past one data module (#539).
const othersWorth = (bytes) => Array.from({ length: Math.ceil(bytes / 1000) }, (_, i) =>
  [`${9000 + i}#1`, { commentId: 9000 + i, verdict: 'invalid', reason: '→ "q" \\ '.repeat(100) }])
const partsOf = (loads) => loads.filter(f => /\.js\.part\d+\.js$/.test(f))

test('a state one module cannot hold loads in parts, each a module within the script limit, and saves its digest back (#539)', async () => {
  const { state } = await savedForLoad()
  const big = seal({ ...state, maxCycles: state.cyclesUsed, decisions: [...state.decisions, ...othersWorth(600000)] })
  assert.ok(JSON.stringify(big).length > 524288, 'one module could not hold it')
  const stateRef = { outputFile: '/tmp/tasks/w1.output', digest: big.digest }
  const args = { yieldAfterCycle: true, stateRef }
  // The arguments the workflow fills its loaded state into.
  const given = { pr: 3888, maxCycles: 1, autoPush: true, reviewers: ['coderabbit'], ...args }
  const first = await run({ rawArgs: given, load: big, keepEmit: true })
  try {
    assert.deepEqual(given.state, big, 'loaded whole, every decision and reply body in it')
    assert.equal(first.result.reason, 'budget-exhausted')
    assert.equal(first.result.state.digest, big.digest, 'saved back byte for byte: the same digest')
    assert.deepEqual(first.result.state, big)
    const parts = partsOf(first.loads)
    assert.ok(parts.length >= 2, first.loads.join('\n'))
    const line = first.loads.find(f => /\/state_load\.1\.[0-9a-f]{8}\.js$/.test(f))
    assert.ok(parts.every(f => f.startsWith(`${line}.part`)), 'beside the line that names them')
    for (const f of parts) assert.ok(readFileSync(f).length < 524288, `${f}: ${readFileSync(f).length} bytes`)
    // A resume answers the relay from its journal and loads the same files; a rerun of the relay meets its claimed
    // file, runs nothing, and the line there names its own parts.
    const resumed = await run({ args, load: big, resume: first.journal })
    assert.deepEqual([resumed.calls, resumed.loads, resumed.result], [[], first.loads, first.result])
    const again = await run({ args, load: big, emitDir: first.emitDir })
    assert.ok(again.logs.includes('state:load: the line an earlier attempt of this call wrote, reloaded'), again.logs.join('\n'))
    assert.deepEqual([again.loads, again.result], [first.loads, first.result])
  } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
})

test('a part missing, altered, cut short, another\'s or already there blocks the load before preflight, the stateRef untouched (#539)', async () => {
  const { state } = await savedForLoad()
  const big = seal({ ...state, decisions: [...state.decisions, ...othersWorth(600000)] })
  const stateRef = { outputFile: '/tmp/tasks/w1.output', digest: big.digest }
  const onParts = (change) => (l, a) => { if (l.startsWith('state:load')) change(a.parts); return a }
  for (const [what, opts, detail] of [
    ['missing', { garble: onParts(p => rmSync(p[1])) }, /^the state's part 2 of \d+ \(".+\.js\.part2\.js"\) is not the one its line names$/],
    ['altered', { garble: onParts(p => writeFileSync(p[0], moduleOf(p[0], lineOf(p[0]).replace('invalid', 'invalie')))) },
      /^the loaded state does not match stateRef\.digest$/],
    ['cut short', { garble: onParts(p => writeFileSync(p[0], moduleOf(p[0], lineOf(p[0]).slice(0, 9)))) }, /^the state's \d+ parts do not join into JSON$/],
    ["another's", { garble: onParts(p => writeFileSync(p[0], readFileSync(p[1]))) }, /^the state's part 1 of \d+ /],
    ['none named', { garble: (l, a) => l.startsWith('state:load') ? { ...a, parts: [] } : a }, /^the state_transfer\.py line names no parts to load$/],
    ['already there', { beforeClaim: (l, file) => { if (l.startsWith('state:load')) writeFileSync(`${file}.part1.js`, 'stale') } },
      /^state_transfer\.py: cannot create .+\.js\.part1\.js: File exists$/],
  ]) {
    const got = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: big, ...opts })
    assert.deepEqual([got.result.status, got.result.reason, got.result.stateRef], ['blocked', 'state-transfer-failed', stateRef], what)
    assert.match(got.result.detail, detail, what)
    assert.deepEqual(got.labels, ['state:load'], `${what}: nothing past the loader runs`)
  }
})

// A stateRef to `st` as its launch saved it: packed, as the boundary carries it.
const savedRef = (st) => ({ outputFile: '/tmp/tasks/w1.output', digest: st.digest })

test('a state holding an array the VM boundary cannot carry saves it in runs and loads it back as it was sealed (#539)', async () => {
  const { state } = await savedForLoad()
  const many = Array.from({ length: ARRAY_CAP + 1 - state.decisions.length }, (_, i) => [`${9000 + i}#1`, { commentId: 9000 + i, verdict: 'invalid' }])
  const big = seal({ ...state, maxCycles: state.cyclesUsed, decisions: [...state.decisions, ...many] })
  const args = (st) => ({ yieldAfterCycle: true, stateRef: savedRef(st) })
  const refused = await run({ args: args(big), load: big })
  assert.equal(refused.result.reason, 'state-transfer-failed', 'unpacked, its line cannot enter the VM')
  const first = await run({ args: args(big), load: packed(big) })
  const saved = first.result.state
  assert.equal(first.result.reason, 'budget-exhausted')
  assert.deepEqual(saved.decisions[CHUNKS].map(r => r.length), [ARRAY_CAP, 1], 'in runs the boundary carries')
  assert.deepEqual([first.result.stateDigest, saved.digest, unpacked(saved)], [big.digest, big.digest, big], 'sealed as the state it holds')
  assert.equal(transferOf(saved).error, undefined)
  // Its saved output is the next launch's stateRef: loaded, unpacked and sealed the same, it saves the same runs back.
  const again = await run({ args: args(saved), load: saved })
  assert.deepEqual([again.result.reason, again.result.state], ['budget-exhausted', saved])
})

test('a result whose findings or handoffs outgrow the VM boundary is saved in runs, read back whole (#539)', async () => {
  // Two settled findings on each of 2049 comments: carried, they come back as 4098 findings in one harvest.
  const first = await run({ reviews: { findings: [invalidFinding(), invalidFinding({ line: 2 })], replies: [{ commentId: 1, body: 'not so' }], bots: 'reviewed' },
    args: { maxCycles: 5, yieldAfterCycle: true } })
  const st = unpacked(first.result.state)
  const [answer] = st.answeredWith
  const comments = Array.from({ length: 2049 }, (_, i) => i + 1)
  const settled = seal({ ...st,
    decisions: comments.flatMap(c => st.decisions.map(([id, d]) => [id.replace(/^1#/, `${c}#`), { ...d, commentId: c, digest: `d${c}` }])),
    answeredWith: comments.map(c => [c, { ...answer[1], digest: `d${c}` }]) })
  const carried = await run({ args: { maxCycles: 5, stateRef: savedRef(settled) }, load: packed(settled),
    reviewsPerCycle: (p) => ({ findings: [], replies: [], bots: 'reviewed', carry: carrying(p) }) })
  assert.equal(carried.result.pass, true, carried.logs.join('\n'))
  const whole = unpacked(carried.result)
  assert.equal(whole.observation.reviews.findings.length, 4098)
  assert.ok(carried.result.observation.reviews.findings[CHUNKS], 'in runs')
  assert.ok(carried.logs.some(l => /2049 comment\(s\) unchanged since their findings settled — carried/.test(l)), carried.logs.join('\n'))
  assert.equal(unpacked(carried.result.state).decisions.length, 4098)
  // 4097 comments handed to the caller.
  const { state } = await savedForLoad()
  const owed = seal({ ...state, maxCycles: state.cyclesUsed,
    debt: Array.from({ length: ARRAY_CAP + 1 }, (_, i) => [9000 + i, { dismissals: [], notes: [], edited: true }]) })
  const handed = await run({ args: { yieldAfterCycle: true, stateRef: savedRef(owed) }, load: packed(owed) })
  assert.deepEqual(unpacked(handed.result.handoffs).map(h => h.commentId), owed.debt.map(([id]) => id))
  assert.deepEqual(unpacked(handed.result.state), owed)
})

test('a failed emit-dir read is asked again by the next relay, the load\'s retry included', async () => {
  const { state, stateRef } = await savedForLoad()
  for (const answer of [{ dir: '', error: 'no git dir' }, { dir: '/tmp/agentrc-emit/r1x/' }, null, new Error('boom')]) {
    const got = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, dirAnswer: n => n === 1 ? answer : undefined })
    assert.deepEqual(got.labels.slice(0, 2), ['state:load.retry', 'preflight'], JSON.stringify(answer))
    assert.deepEqual(got.journal.slice(0, 2).map(j => j.label), ['emit:dir', 'emit:dir'])
    assert.equal(got.result.state.cyclesUsed, 2)
  }
})

test('a preflight that got no emit directory is asked again on its retry, which asks for the directory again', async () => {
  for (const answer of [{ dir: '', error: 'no git dir' }, null, new Error('boom')]) {
    const got = await run({ reviews: oneValid, dirAnswer: n => n === 1 ? answer : undefined })
    assert.deepEqual(got.labels.slice(0, 1), ['preflight.retry'], JSON.stringify(answer))
    assert.deepEqual(got.journal.slice(0, 2).map(j => j.label), ['emit:dir', 'emit:dir'])
    assert.ok(got.logs.includes('preflight: relay recovered on the retry'), got.logs.join('\n'))
    assert.equal(got.result.cycles, 1, got.result.reason)
  }
})

test('a facts.py without emit-dir stops at preflight naming both agentrc roots, not a usage error (#480)', async () => {
  const usage = { dir: '', error: 'usage: facts.py repo' }
  const got = await run({ reviews: oneValid, dirAnswer: () => usage })
  assert.deepEqual([got.result.reason, got.labels], ['preflight-failed', []], 'no relay runs without a directory')
  assert.match(got.result.detail, /^facts\.py emit-dir answered "usage: facts\.py repo": the scripts are another agentrc revision than this workflow; the scripts are \/home\/u\/code\/agentrc 341ae67 \(AGENTRC_DIR, else ~\/\.claude\), and the saved workflow a named launch loads is \/home\/u\/candidate 455d554\. AGENTRC_DIR does not choose the saved workflow: relaunch with Workflow scriptPath "\$\{AGENTRC_DIR:-\$HOME\/\.claude\}\/workflows\/pr-babysit\.js"/)
  assert.equal(got.journal.filter(j => j.label === 'emit:roots').length, 1, 'the roots are read once')
  const roots = got.journal.find(j => j.label === 'emit:roots').prompt
  assert.ok(roots.includes('"${AGENTRC_DIR:-$HOME/.claude}"/skills/pr-babysit/scripts/facts.py "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/workflows/pr-babysit.js"'), roots)
  // A state load meets the same skew; another emit-dir failure keeps its plain detail.
  const { state, stateRef } = await savedForLoad()
  const load = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, dirAnswer: () => usage, roots: null })
  assert.deepEqual([load.result.reason, load.result.detail.split(';')[1]], ['state-transfer-failed', ' neither root could be read. AGENTRC_DIR does not choose the saved workflow: relaunch with Workflow scriptPath "${AGENTRC_DIR:-$HOME/.claude}/workflows/pr-babysit.js", expanded in the shell first'])
  const plain = await run({ reviews: oneValid, dirAnswer: () => ({ dir: '', error: 'no git dir' }) })
  assert.equal(plain.result.detail, 'no directory for the line (facts.py emit-dir failed)')
  assert.equal(plain.journal.some(j => j.label === 'emit:roots'), false)
})

test('an emit:dir answer its directory\'s sentinel does not bind is asked again before any line goes in (#547)', async () => {
  const other = emitDirs('pr-babysit-other-')
  try {
    const { dir, nonce } = other.answer()
    const parent = dirname(dir)
    const sentinel = (name, text) => { mkdirSync(`${parent}/${name}`); writeFileSync(`${parent}/${name}/${SENTINEL}`, text); return `${parent}/${name}` }
    const unbound = [
      ['mis-copied', { dir: '/home/u/.claude/.git/agentrc-emit/6_6tkgev', nonce }],
      ['another emit-dir run\'s', { dir, nonce: '0'.repeat(16) }],
      ['no nonce, its sentinel there', { dir }],
      ['malformed sentinel', { dir: sentinel('bad', 'return {"dir":'), nonce }],
      ['sentinel copied from another', { dir: sentinel('r2', moduleOf(`${dir}/${SENTINEL}`, { dir, nonce })), nonce }],
      ['sentinel naming another', { dir: sentinel('r3', moduleOf(`${parent}/r3/${SENTINEL}`, { dir, nonce })), nonce }],
      ['sentinel missing its nonce', { dir: sentinel('r4', moduleOf(`${parent}/r4/${SENTINEL}`, { dir: `${parent}/r4` })), nonce }],
      ['empty nonces on both sides', { dir: sentinel('r5', moduleOf(`${parent}/r5/${SENTINEL}`, { dir: `${parent}/r5`, nonce: '' })), nonce: '' }],
    ]
    const { state, stateRef } = await savedForLoad()
    for (const [what, answer] of unbound) {
      const loaded = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, dirAnswer: n => n === 1 ? answer : undefined })
      assert.deepEqual(loaded.journal.slice(0, 2).map(j => j.label), ['emit:dir', 'emit:dir'], what)
      assert.deepEqual(loaded.labels.slice(0, 2), ['state:load.retry', 'preflight'], `${what}: the retry asks again and loads`)
      assert.equal(loaded.result.state.cyclesUsed, 2, what)
      assert.ok(loaded.logs.includes(`emit:dir: the emit:dir relay answered ${JSON.stringify(answer.dir)}, which holds no ${SENTINEL} of that emit-dir run` +
        (what === 'mis-copied' || what === 'malformed sentinel' ? ' (none loads there)' : '')), loaded.logs.join('\n'))
      assert.equal(loaded.journal.some(j => j.label === 'emit:roots'), false, `${what}: a copy failure, no skew asked after`)
      assert.deepEqual(loaded.loads.filter(f => f.startsWith(`${answer.dir}/`)), [`${answer.dir}/${SENTINEL}`], `${what}: no line goes in`)
      const fresh = await run({ reviews: oneValid, dirAnswer: n => n === 1 ? answer : undefined })
      assert.deepEqual([fresh.labels[0], fresh.result.cycles], ['preflight.retry', 1], what)
    }
    // Never bound: the stop names the copy, not an unknown earlier attempt, and no relay runs.
    const [, misCopied] = unbound[0]
    const stuck = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, dirAnswer: () => misCopied })
    assert.deepEqual([stuck.result.reason, stuck.result.detail, stuck.labels],
      ['state-transfer-failed', `the emit:dir relay answered "${misCopied.dir}", which holds no ${SENTINEL} of that emit-dir run (none loads there)`, []])
    // No nonce and no sentinel: maybe an emit-dir older than this workflow, said so with both roots, read once; still asked again.
    const older = `${parent}/old`
    mkdirSync(older)
    const skew = `the emit:dir relay answered ${JSON.stringify(older)} with no nonce, and no ${SENTINEL} loads there: the scripts may be an older agentrc ` +
      'revision than this workflow; the scripts are /home/u/code/agentrc 341ae67 (AGENTRC_DIR, else ~/.claude), and the saved workflow a named launch ' +
      'loads is /home/u/candidate 455d554. If they differ, AGENTRC_DIR does not choose the saved workflow: relaunch with Workflow scriptPath ' +
      '"${AGENTRC_DIR:-$HOME/.claude}/workflows/pr-babysit.js", expanded in the shell first'
    const once = await run({ reviews: oneValid, dirAnswer: n => n === 1 ? { dir: older } : undefined })
    assert.ok(once.logs.includes(`emit:dir: ${skew}`), once.logs.join('\n'))
    assert.deepEqual([once.labels[0], once.result.cycles], ['preflight.retry', 1])
    const always = await run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, dirAnswer: () => ({ dir: older }) })
    assert.deepEqual([always.result.reason, always.result.detail, always.labels], ['state-transfer-failed', skew, []])
    assert.equal(always.journal.filter(j => j.label === 'emit:roots').length, 1, 'the roots are read once')
    // Another emit-dir run's directory with its own nonce is consistent, and taken: the sentinel gives no freshness.
    const bound = await run({ reviews: oneValid, dirAnswer: () => ({ dir, nonce }) })
    assert.equal(bound.loads[0], `${dir}/${SENTINEL}`)
    assert.ok(bound.loads.slice(1).every(f => f.startsWith(`${dir}/`)), bound.loads.join('\n'))
    assert.equal(bound.result.cycles, 1, bound.result.reason)
  } finally { other.cleanup(true) }
})

test('a script that cannot create its emit file reports that nothing ran, never an earlier attempt\'s unknown outcome (#547)', async () => {
  const { state, stateRef } = await savedForLoad()
  const onStateLoad = (change) => (label, file) => { if (label.startsWith('state:load')) change(dirname(file), file) }
  const loadUnder = (beforeClaim, more = {}) => run({ args: { yieldAfterCycle: true, maxCycles: 3, stateRef }, load: state, beforeClaim, ...more })
  const unclaimable = /^the script could not claim (?:[A-Za-z]:)?\/.+\/agentrc-emit\/r1\/state_load\.1\.[0-9a-f]{8}\.js: nothing was run$/
  for (const [what, change] of [
    ['its directory gone', (d) => rmSync(d, { recursive: true, force: true })],
    ['its directory a file', (d) => { rmSync(d, { recursive: true, force: true }); writeFileSync(d, '') }],
  ]) {
    const got = await loadUnder(onStateLoad(change))
    assert.deepEqual([got.result.status, got.result.reason, got.result.stateRef], ['blocked', 'state-transfer-failed', stateRef], what)
    assert.match(got.result.detail, unclaimable, what)
    assert.deepEqual([got.journal.map(j => j.label), got.labels], [['emit:dir', 'state:load'], []],
      `${what}: no script run, no fresh attempt, the stop`)
    assert.ok(got.logs.some(l => /^state:load: the script could not claim .+ \(AGENTRC_EMIT .+: E[A-Z]+: nothing was run\) — nothing was run$/.test(l)), got.logs.join('\n'))
    assert.equal(got.logs.some(l => l.includes('its outcome is unknown')), false, what)
  }
  // A refusal that cannot tell whether an earlier claim is there (EACCES), one hidden or none, keeps its outcome unknown.
  if (process.platform !== 'win32' && process.getuid?.() !== 0) {
    for (const [what, change] of [
      ['a directory it may not write', (d) => chmodSync(d, 0o500)],
      // The load's claim is hidden; its retry's file meets the same directory.
      ['a claim hidden behind a mode-000 directory', (d, file) => { if (!file.includes('.retry.')) writeFileSync(file, ''); chmodSync(d, 0o000) }],
    ]) {
      const locked = await loadUnder(onStateLoad(change), { keepEmit: true })
      try {
        assert.deepEqual([locked.result.reason, locked.result.detail], ['state-transfer-failed', 'an earlier attempt left no line: its outcome is unknown'], what)
        assert.equal(locked.logs.some(l => l.includes('could not claim')), false, what)
      } finally {
        chmodSync(locked.emitDir, 0o700)
        rmSync(locked.emitRoot, { recursive: true, force: true })
      }
    }
  }
  // A claim there before the run, even left empty, is still an earlier attempt's: its outcome stays unknown.
  const claimed = await loadUnder(onStateLoad((_, file) => writeFileSync(file, '')))
  assert.deepEqual([claimed.result.reason, claimed.result.detail], ['state-transfer-failed', 'an earlier attempt left no line: its outcome is unknown'])
  // A relay a transport failure retries: the unclaimable file is a definite failure, never a dead relay's silence, and
  // gets no fresh attempt either.
  const pre = await run({ reviews: oneValid, beforeClaim: (label, file) => { if (label === 'preflight') rmSync(file.replace(/[^/]+$/, ''), { recursive: true, force: true }) } })
  assert.ok(pre.logs.some(l => /^preflight: the script could not claim .+ — nothing was run$/.test(l)), pre.logs.join('\n'))
  assert.deepEqual([pre.journal.map(j => j.label), pre.result.reason], [['emit:dir', 'preflight'], 'preflight-failed'])
  assert.match(pre.result.detail, /^the script could not claim (?:[A-Za-z]:)?\/.+\/agentrc-emit\/r1\/preflight\.1\.[0-9a-f]{8}\.js: nothing was run$/)
})

test('a push whose first attempt cannot claim its emit file failed, nothing pushed; only after a lost first attempt is it unknown (#547)', async () => {
  // The emit dir is moved away for that one claim and back for the next script's.
  const awayFor = (target) => (label, file) => {
    const d = dirname(file)
    if (label === target) renameSync(d, `${d}.away`)
    else if (existsSync(`${d}.away`)) renameSync(`${d}.away`, d)
  }
  const review = await run({ reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 3 }, beforeClaim: awayFor('push#1-review') })
  assert.equal(review.result.reason, 'push-failed')
  assert.equal(review.result.history[0].reviewPushFailed.published, undefined)
  assert.match(review.result.history[0].reviewPushFailed.detail, /^the script could not claim .+: nothing was run$/)
  assert.equal(review.result.state.pending.stage, 'push-failed')
  assert.equal(review.journal.some(j => j.label === 'push#1-review.retry'), false, 'no fresh attempt')
  const adopt = await run({ args: adoptionArgs(adoptionState()), preflight: { head: ADOPT, prHead: HEAD }, beforeClaim: awayFor('adopt:push') })
  assert.equal(adopt.result.reason, 'adopt-push-failed')
  assert.equal(adopt.result.history.at(-1).adoption.publication, 'failed')
  assert.equal(adopt.result.state.pending.stage, 'adopt-push-failed')
  // The first attempt died after its claim, so it may have pushed: the retry's unclaimable file proves nothing of it.
  const lost = await run({
    reviews: oneValid, scope: ['src/a.c'], args: { autoPush: true, maxCycles: 3 },
    garble: (l, a) => l === 'push#1-review' ? null : a, beforeClaim: awayFor('push#1-review.retry'),
  })
  assert.ok(lost.journal.some(j => j.label === 'push#1-review.retry'), 'the retry ran')
  assert.equal(lost.result.history[0].reviewPushFailed.published, 'unknown')
  assert.equal(lost.result.state.pending.stage, 'publication-unknown')
})

test('a resume that names no checkoutDir inherits the state\'s when it is the session\'s worktree; an explicit other one refuses (#517)', async () => {
  const WT = '/home/u/code/tinyusb/.worktrees/fix-hil-net'
  const first = await run({ args: { ...YIELD, checkoutDir: WT } })
  const state = first.result.state
  const saved = structuredClone(state) // a resume mutates the state it is handed
  assert.equal(state.config.checkoutDir, WT)
  const resumed = await run({ args: { ...YIELD, state } })
  assert.equal(resumed.result.state.cyclesUsed, 2, resumed.result.reason)
  assert.equal(resumed.result.state.config.checkoutDir, WT)
  assert.match(resumed.journal.find(j => j.label === 'state:checkout').prompt, /git -C '\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net' rev-parse --show-toplevel/)
  assert.ok(resumed.calls.find(c => c.label === 'preflight').prompt.startsWith(`The PR branch checkout is at ${WT} `))
  for (const [over, why] of [
    [{ sameCheckout: 1 }, /checkoutDir: "\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net" vs "\."/],
    [{ sameCheckout: null }, /checkoutDir: "\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net" vs "\."/],
    [{ args: { ...YIELD, state, checkoutDir: '/elsewhere' } }, /checkoutDir: "\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net" vs "\/elsewhere"/],
    [{ args: { ...YIELD, state, checkoutDir: '.' } }, /checkoutDir: "\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net" vs "\."/],
    [{ args: { ...YIELD, state: { ...state, cyclesUsed: 0 } } }, /state digest mismatch/],
    [{ args: { ...YIELD, state, repo: 'other/repo' } }, /repo other\/repo is not the state's hathach\/tinyusb/],
  ]) {
    const trace = []
    await assert.rejects(run({ args: { ...YIELD, state }, trace, ...over }), why)
    assert.equal(trace.some(c => c.label === 'preflight'), false)
  }
  // By stateRef, state_transfer.py's sealed reading stands in for that relay; one that is not a sealed yes for this
  // checkoutDir refuses as a no does.
  const stateRef = { outputFile: '/tmp/tasks/w1.output', digest: first.result.stateDigest }
  const reading = (same, dir = WT) => sealLine({ dir, same })
  const byRef = (checkout) => run({ args: { ...YIELD, stateRef }, load: structuredClone(saved),
    garble: onLoad(({ checkout: _, ...line }) => checkout === undefined ? line : { ...line, checkout }) })
  const loaded = await byRef(reading(true))
  assert.deepEqual([loaded.result.state.cyclesUsed, loaded.result.state.config.checkoutDir], [2, WT], loaded.result.reason)
  assert.equal(loaded.journal.some(j => j.label === 'state:checkout'), false)
  for (const checkout of [reading(false), { ...reading(false), same: true }, reading(true, '/elsewhere'), undefined]) {
    await assert.rejects(byRef(checkout), /checkoutDir: "\/home\/u\/code\/tinyusb\/\.worktrees\/fix-hil-net" vs "\."/, JSON.stringify(checkout))
  }
  // A fresh launch and a state of the session directory ask nothing.
  assert.equal(first.journal.some(j => j.label === 'state:checkout'), false)
  const here = await run({ args: { ...YIELD, state: (await run({ args: YIELD })).result.state } })
  assert.equal(here.journal.some(j => j.label === 'state:checkout'), false)
})

test('a resumed launch reloads the lines its relays wrote; a file there before a live run is reloaded only when it names itself', async () => {
  const reviews = { findings: [invalidFinding({ commentId: 2 })], replies: [{ commentId: 2, body: 'not so' }], bots: 'reviewed' }
  const args = { yieldAfterCycle: true, maxCycles: 3 }
  const first = await run({ reviews, keepEmit: true, args })
  try {
    assert.ok(first.loads.length >= 4, first.loads.join('\n'))
    assert.ok(first.loads.every(f => f.startsWith(`${first.emitDir}/`)), 'one directory a launch')
    assert.equal(new Set(first.loads).size, first.loads.length, 'a file a call')
    // The runtime's resume: every agent call answers from the journal, and workflow() loads the same files again.
    const resumed = await run({ reviews, resume: first.journal, args })
    assert.deepEqual(resumed.calls, [], 'no relay ran again')
    assert.deepEqual(resumed.loads, first.loads)
    assert.deepEqual(resumed.result, first.result)
    // A run that lost every answer runs each relay again: each script meets its claimed file and runs nothing (exit 3),
    // and the file, its own from the cut-short attempt, is the line.
    const again = await run({ reviews, emitDir: first.emitDir, args })
    assert.deepEqual(again.loads, first.loads)
    assert.deepEqual(again.result, first.result)
    assert.ok(again.logs.includes('preflight: the line an earlier attempt of this call wrote, reloaded'), again.logs.join('\n'))
    // A file there that names another (a copy of another call's) is no line of this call: that attempt's outcome is
    // unknown, and the read-only preflight gets its one fresh attempt.
    assert.equal(first.loads[0], `${first.emitDir}/${SENTINEL}`, 'the directory checked first')
    const [pre, other] = first.loads.slice(1)
    writeFileSync(pre, readFileSync(other, 'utf8'))
    const foreign = await run({ reviews, emitDir: first.emitDir, args })
    assert.ok(foreign.logs.includes(`preflight: an earlier attempt of this call claimed ${pre} and left no line of it — its outcome is unknown`), foreign.logs.join('\n'))
    assert.equal(foreign.labels[0], 'preflight.retry', 'the refused call ran nothing')
    assert.equal(foreign.result.pass, true)
  } finally { rmSync(first.emitRoot, { recursive: true, force: true }) }
})

test('stateRef is refused when malformed or given with state', async () => {
  const { state, stateDigest } = (await run({ args: { yieldAfterCycle: true, maxCycles: 3 } })).result
  await assert.rejects(run({ args: { stateRef: { outputFile: '/x', digest: stateDigest }, state } }), /state or stateRef, not both/)
  await assert.rejects(run({ args: { stateRef: { outputFile: 'rel/x', digest: stateDigest } } }), /stateRef must be/)
  await assert.rejects(run({ args: { stateRef: { outputFile: '/x', digest: 'nothex!!' } } }), /stateRef must be/)
  for (const outputFile of ['/tmp/$(printf injected).output', '/tmp/`id`.output', "/tmp/a'b.output", '/tmp/a"b.output', '/tmp/../etc/x',
    "C:\\a'b.output", 'C:\\tmp\\..\\x', 'C:rel\\x', 'CD:/x',
    '\\\\host\\share\\w.output', '//host/share/w.output', '//./pipe/x', '\\\\.\\pipe\\x', '\\\\?\\C:\\x', 'C://host/x']) {
    await assert.rejects(run({ args: { stateRef: { outputFile, digest: stateDigest } } }), /stateRef must be/, outputFile)
  }
})

// The SonarCloud notes a state still owes, from its answeredWith.
const sonarOf = (state) => state.answeredWith.filter(([, a]) => a.sonar).map(([id, a]) => [id, a.sonar])
const scanRefuted = { findings: [invalidFinding({ source: 'code-scanning', commentId: 3 })], replies: [{ commentId: 3, body: 'Not injectable: a list argv.' }], bots: 'reviewed' }

test('markSonar marks the SonarCloud issue of a refuted code-scanning comment with the reply', async () => {
  const { calls, result } = await run({ reviews: scanRefuted, args: { autoPush: true, markSonar: true, maxCycles: 1 } })
  const labels = calls.map(c => c.label)
  assert.ok(labels.indexOf('sonar#1') > labels.findIndex(l => l.startsWith('replies#')), labels.join(', '))
  const [item] = stagedOf(calls.find(c => c.label === 'sonar#1').prompt).items
  assert.deepEqual(item, { commentId: 3, commentDigest: 'd3', how: 'refutation', note: 'Not injectable: a list argv.', digest: fnv1a('Not injectable: a list argv.') })
  assert.match(calls.find(c => c.label === 'sonar#1').prompt, new RegExp(`--pr 3888 --repo 'hathach/tinyusb' --head ${HEAD} --manifest`))
  assert.deepEqual(result.history[0].sonar, [{ commentId: 3, issue: 'K3', outcome: 'marked', detail: 'false positive' }])
  assert.equal('sonarUnmarked' in result, false)
  assert.deepEqual(sonarOf(result.state), [])
})

test('without markSonar nothing goes to SonarCloud and the issue stays owed in the state', async () => {
  const { calls, result } = await run({ reviews: scanRefuted, args: { autoPush: true, maxCycles: 1 } })
  assert.equal(calls.some(c => c.label.startsWith('sonar#')), false)
  assert.deepEqual(result.state.answeredWith, [[3, { how: 'refutation', digest: 'd3', sonar: 'Not injectable: a list argv.' }]])
})

test('a repair naming no reply but an offered body stays held', async () => {
  const reviews = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'no' }], bots: 'reviewed' }
  const base = (await run({ args: { ...YIELD } })).result.state
  const offered = { dismissals: ['1#1'], notes: [], digest: 'd1', repair: { replyId: null, error: 'offered refutation is stale (comment edited)' },
    attempt: { body: 'no', how: 'refutation', digest: 'd1' } }
  const held = await run({ reviews, args: { ...YIELD, autoPush: true, state: seal({ ...base, debt: [[1, offered]] }) } })
  assert.equal(held.labels.some(l => l.startsWith('replies#')), false, 'an offered body may be on the thread: a human reconciles')
})

test('the note is the body that was posted, and an edited comment is marked with no stale answer', async () => {
  // An earlier offered body is what reply.py posts again: the SonarCloud note is that one.
  const offered = { dismissals: [], notes: [], attempt: { body: 'first wording', how: 'refutation', digest: 'd3' } }
  const state = seal({ ...(await run({ args: { ...YIELD } })).result.state, debt: [[3, offered]] })
  const { calls, result } = await run({
    reviews: { ...scanRefuted, replies: [{ commentId: 3, body: 'second wording' }] },
    args: { ...YIELD, markSonar: true, state },
  })
  assert.match(stagedText(calls.find(c => c.label.startsWith('replies#')).prompt), /first wording/)
  assert.equal(stagedOf(calls.find(c => c.label.startsWith('sonar#')).prompt).items[0].note, 'first wording')
  assert.deepEqual(sonarOf(result.state), [])
  // Owed before an edit, then the reviewer edits the comment: nothing is marked with the old answer.
  const owed = (await run({ reviews: scanRefuted, args: { ...YIELD } })).result.state
  const edited = await run({
    reviews: { findings: [invalidFinding({ source: 'code-scanning', commentId: 3, commentDigest: 'd3-edited' })], replies: [], bots: 'reviewed' },
    args: { ...YIELD, markSonar: true, state: owed },
    posting: null,
  })
  assert.equal(edited.calls.some(c => c.label.startsWith('sonar#')), false, edited.calls.map(c => c.label).join(', '))
  assert.deepEqual(sonarOf(edited.result.state), [])
})

test('a later launch with markSonar marks what an earlier one left owed', async () => {
  const first = await run({ reviews: scanRefuted, args: { ...YIELD } })
  const again = await run({ args: { ...YIELD, markSonar: true, state: first.result.state } })
  const sonar = again.calls.find(c => c.label.startsWith('sonar#'))
  assert.ok(sonar, again.calls.map(c => c.label).join(', '))
  assert.equal(stagedOf(sonar.prompt).items[0].commentId, 3)
  assert.deepEqual(sonarOf(again.result.state), [])
})

test('a person\'s comment the CI judge\'s read records while the refutation is posted or the PR state is read holds the mark (#599)', async () => {
  for (const when of ['posting', 'prstate']) {
    const trace = []
    let judged = false
    // posting: the hold is recorded before settleSonar reads the PR state; prstate: while that read is out.
    const step = when === 'posting' ? 'replies#1' : 'prstate#1-sonar'
    const first = await run({ reviews: scanRefuted, ci: redWith(RIG).ci, judge: rerunAll, args: { autoPush: true, markSonar: true, maxCycles: 2 }, trace,
      humans: async (label) => {
        if (!label.startsWith('humans#1-judge')) return []
        await afterReviewLane(step)(trace)
        judged = true
        return [OBJECTION]
      },
      posting: async (label) => { if (label.startsWith(step)) await waitFor(() => judged) },
      prState: async (label) => {
        if (label.startsWith(step)) await waitFor(() => judged)
        return 'OPEN'
      } })
    const why = `${when}: ${first.labels.join(', ')}`
    assert.ok(judged && first.labels.includes('replies#1') && first.labels.includes('prstate#1-sonar'), why)
    assert.deepEqual([first.result.reason, first.result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
    assert.deepEqual(first.labels.filter(l => l.startsWith('sonar#')), [], `${why}: nothing marked over it`)
    assert.deepEqual(sonarOf(first.result.state), [[3, 'Not injectable: a list argv.']], `${why}: the issue stays owed`)
    const again = await run({ args: { ...YIELD, markSonar: true, state: first.result.state } })
    assert.ok(again.labels.some(l => l.startsWith('sonar#')), `${when}: ${again.labels.join(', ')}`)
    assert.deepEqual(sonarOf(again.result.state), [], when)
  }
})

test('a person\'s comment the CI judge\'s read records holds the mark the CI lane owes (#599)', async () => {
  const owed = (await run({ reviews: scanRefuted, args: { ...YIELD } })).result.state
  const { result, labels } = await run({ ci: redWith(RIG).ci, judge: rerunAll, args: { ...YIELD, markSonar: true, state: owed },
    humans: (label) => /^humans#\d+-judge/.test(label) ? [OBJECTION] : [] })
  assert.ok(labels.some(l => /^humans#\d+-judge/.test(l)), labels.join(', '))
  assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], labels.join(', '))
  assert.deepEqual(labels.filter(l => l.startsWith('sonar#')), [], labels.join(', '))
  assert.deepEqual(sonarOf(result.state), [[3, 'Not injectable: a list argv.']])
  const again = await run({ args: { ...YIELD, markSonar: true, state: result.state } })
  assert.ok(again.labels.some(l => l.startsWith('sonar#')), again.labels.join(', '))
  assert.deepEqual(sonarOf(again.result.state), [])
})

test('a refuted comment from another reviewer owes SonarCloud nothing', async () => {
  const { calls, result } = await run({
    reviews: { findings: [invalidFinding({ commentId: 3 })], replies: [{ commentId: 3, body: 'no' }], bots: 'reviewed' },
    args: { autoPush: true, markSonar: true, maxCycles: 1 },
  })
  assert.equal(calls.some(c => c.label.startsWith('sonar#')), false)
  assert.deepEqual(sonarOf(result.state), [])
})

test('a waiting, refused or failed issue stays owed and is listed unmarked, and a relay error stops asking for the launch', async () => {
  const two = { findings: [invalidFinding({ source: 'code-scanning', commentId: 3 }), invalidFinding({ source: 'code-scanning', commentId: 4 })],
    replies: [{ commentId: 3, body: 'a' }, { commentId: 4, body: 'b' }], bots: 'reviewed' }
  for (const [outcome, detail] of [['refused', 'HTTP 403'], ['failed', 'HTTP 503']]) {
    const partial = await run({
      reviews: two, args: { autoPush: true, markSonar: true, maxCycles: 1 },
      sonar: () => ({ results: [{ commentId: 3, issue: 'K3', outcome, detail }, { commentId: 4, issue: 'K4', outcome: 'waiting', detail: 'not analysed' }] }),
    })
    assert.equal(partial.result.pass, true, 'the PR is green')
    assert.deepEqual(sonarOf(partial.result.state), [[3, 'a'], [4, 'b']], outcome)
    assert.deepEqual(partial.result.sonarUnmarked, [
      { commentId: 3, how: 'refutation', last: { commentId: 3, issue: 'K3', outcome, detail } },
      { commentId: 4, how: 'refutation', last: { commentId: 4, issue: 'K4', outcome: 'waiting', detail: 'not analysed' } }])
    assert.ok(partial.logs.some(l => l.includes(`sonar#1: comment 3, issue K3: ${outcome} (${detail})`)), partial.logs.join('\n'))
  }
  const dead = await run({ reviews: two, args: { autoPush: true, markSonar: true, maxCycles: 1 }, sonar: () => null })
  assert.deepEqual(sonarOf(dead.result.state).map(([id]) => id), [3, 4])
  let cycle = 0
  const down = await run({
    reviewsPerCycle: () => ++cycle === 1 ? { ...two, bots: 'pending' }
      : { findings: [invalidFinding({ source: 'code-scanning', commentId: 5 })], replies: [{ commentId: 5, body: 'c' }], bots: 'reviewed' },
    args: { autoPush: true, markSonar: true, maxCycles: 2 },
    sonar: () => ({ error: 'SONAR_TOKEN is not set', results: [] }),
  })
  assert.equal(down.calls.filter(c => c.label === 'sonar#1').length, 1, down.calls.map(c => c.label).join(', '))
  assert.equal(down.calls.some(c => c.label.startsWith('sonar#2')), false, 'nothing more is asked this launch')
  assert.ok(down.calls.some(c => c.label === 'replies#2'), 'cycle 2 answered another code-scanning comment')
  assert.deepEqual(sonarOf(down.result.state).map(([id]) => id), [3, 4, 5])
  assert.deepEqual(down.result.sonarUnmarked.map(x => x.last.outcome), ['not asked', 'not asked', 'not asked'])
})

test("a sonar line lost after the run that marked comes back by its receipt and the SonarCloud gate is read again (#55)", async () => {
  const sonarRed = { status: 'red', infraRerun: [], realFailures: [{ check: 'SonarCloud', workflow: '', firstError: 'Quality Gate failed', files: [], verdict: 'real' }] }
  const receiptOf = (c) => [c.label, c.prompt.match(/--receipt '([^']+)'/)?.[1]]
  // The review lane's line lost (its relay died before the line, or the line fails its seal): the CI lane asks the
  // same request again and gets the run that marked back.
  let first
  for (const [how, cut] of [['dead', null], ['unsealed', (a) => ({ ...a, seal: 'garbled' })]]) {
    let copies = 0
    const lost = await run({ reviews: scanRefuted, ci: sonarRed, args: { autoPush: true, markSonar: true, maxCycles: 1 },
      garble: (l, a) => l === 'sonar#1' && ++copies === 1 ? cut && cut(a) : a })
    const runs = lost.calls.filter(c => c.label.startsWith('sonar#')).map(receiptOf)
    first = runs[0]
    assert.match(first[1], new RegExp(`^${PIN.receipts}/sonar-1-[0-9a-f]{8}\\.json$`))
    assert.deepEqual(runs, [first, first], `${how}: the same request, the same file`)
    assert.deepEqual(lost.result.history[0].sonar.map(x => x.outcome), ['marked'], `${how}: what the first run did`)
    assert.ok(lost.logs.some(l => /re-arming to read the SonarCloud check again/.test(l)), lost.logs.join('\n'))
  }
  // The same request in the next cycle is read afresh: a waiting issue is not replayed as waiting.
  let cycle = 0
  const later = await run({
    reviewsPerCycle: () => ++cycle === 1 ? { ...scanRefuted, bots: 'pending' } : { findings: [], replies: [], bots: 'reviewed' },
    args: { autoPush: true, markSonar: true, maxCycles: 2 },
    sonar: (items, l) => ({ results: items.map(x => ({ commentId: x.commentId, issue: `K${x.commentId}`,
      ...l.startsWith('sonar#1') ? { outcome: 'waiting', detail: 'not analysed' } : { outcome: 'marked', detail: 'false positive' } })) }),
  })
  const runs = later.calls.filter(c => c.label.startsWith('sonar#')).map(receiptOf)
  assert.deepEqual(runs.map(([l]) => l), ['sonar#1', 'sonar#2'], later.labels.join(', '))
  assert.equal(runs[0][1], first[1], 'the path is the request\'s')
  assert.match(runs[1][1], /\/sonar-2-[0-9a-f]{8}\.json$/)
  assert.equal(runs[1][1].slice(-14), runs[0][1].slice(-14), 'the same request')
  assert.deepEqual(later.result.history.map(h => h.sonar.map(x => x.outcome)), [['waiting'], ['marked']])
})

test('a mark re-arms only for SonarCloud\'s own check, not an Actions job named for the scanner', async () => {
  const scannerJob = { status: 'red', infraRerun: [], realFailures: [{ check: 'SonarQube (stm32h743eval)', workflow: 'static_analysis', firstError: 'build failed', files: ['src/a.c'], verdict: 'real' }] }
  const { logs } = await run({ reviews: scanRefuted, ci: scannerJob, args: { autoPush: true, markSonar: true, maxCycles: 1 } })
  assert.equal(logs.some(l => /re-arming to read the SonarCloud check again/.test(l)), false, logs.join('\n'))
})

test('a fixed code-scanning finding still flagged is marked once CI settles, and a red SonarCloud check is read again, not fixed', async () => {
  let cycle = 0
  const sonarRed = { status: 'red', infraRerun: [], realFailures: [{ check: 'SonarCloud', workflow: '', firstError: 'Quality Gate failed', files: [], verdict: 'real' }] }
  const { calls, result, logs } = await run({
    reviewsPerCycle: () => ++cycle === 1
      ? { findings: [finding({ source: 'code-scanning', commentId: 5 })], replies: [], bots: 'reviewed' }
      : { findings: [], replies: [], bots: 'reviewed' },
    ci: sonarRed,
    args: { autoPush: true, markSonar: true, maxCycles: 2 },
  })
  const sonar = calls.filter(c => c.label.startsWith('sonar#'))
  assert.deepEqual(sonar.map(c => c.label), ['sonar#2'], calls.map(c => c.label).join(', '))
  const [item] = stagedOf(sonar[0].prompt).items
  assert.equal(item.how, 'fixNote')
  assert.match(item.note, /^Fixed in [0-9a-f]{40}\./)
  assert.match(sonar[0].prompt, new RegExp(`--head ${shaFor(1)} `))
  assert.ok(logs.some(l => /cycle 2: 1 SonarCloud issue\(s\) marked false positive — re-arming/.test(l)), logs.join('\n'))
  assert.equal(calls.some(c => c.label.startsWith('fix:ci')), false, 'the SonarCloud check is not a CI fix')
  assert.equal(result.pass, false)
})

test('a SonarCloud gate is never a CI-lane fix: it stops the run on its own reason, rig-side failures beside it', async () => {
  const gate = { check: 'SonarCloud Code Analysis', workflow: '', firstError: 'condition failed: new_security_rating 3 > 1', files: ['tools/code_size.py'], verdict: 'real' }
  const rig = { check: 'hil / pico', workflow: 'Build', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }
  const { calls, result, logs } = await run({
    reviews: { findings: [], replies: [], bots: 'reviewed' },
    ci: { status: 'red', infraRerun: [], realFailures: [gate, rig] },
    args: { autoPush: true, maxCycles: 2 },
  })
  assert.equal(calls.some(c => c.label.startsWith('fix:')), false, 'nothing is fixed')
  assert.equal(result.reason, 'ci-red-sonar-gate')
  assert.equal(result.cycles, 1, 'another cycle would meet the same gate')
  assert.ok(logs.some(l => /CI red from the SonarCloud gate \(condition failed: new_security_rating 3 > 1\) and 1 rig-side failure\(s\) — its failing condition needs resolving/.test(l)), logs.join('\n'))
  assert.deepEqual(result.rollup.ci, { total: 2, fixed: 0, open: 0, accepted: 0, sonarGate: 1, greptileGate: 0, rigSide: 1, unclassified: 0 })
  assert.ok(logs.some(l => /\| left red: a SonarCloud gate, not a CI-lane fix +\| - /.test(l)), 'the cycle table names it, with no commit')
  // An Actions job running the scanner is an ordinary CI failure.
  const job = await run({ ci: { status: 'red', infraRerun: [], realFailures: [{ ...gate, check: 'SonarQube (stm32h743eval)', workflow: 'static_analysis' }] }, args: { autoPush: false, maxCycles: 1 } })
  assert.ok(job.calls.some(c => c.label.startsWith('fix:')), 'the scanner job is fixed')
  assert.deepEqual(result.observation.ci.realFailures.map(rf => rf.state), ['sonarGate', 'rigSide'], 'each failure carries its state for the caller')
})

test('an unplaced failure beside a SonarCloud gate still stops as unclassified', async () => {
  const gate = { check: 'SonarCloud', workflow: '', firstError: 'Quality Gate failed', files: [], verdict: 'real' }
  const both = await run({ ci: { status: 'red', infraRerun: [], realFailures: [gate, UNPLACED] }, args: { autoPush: true, maxCycles: 2 } })
  assert.equal(both.result.reason, 'ci-red-unclassified')
})

// #666: chief skips a failure on a rig another account owns. The launch before it judged the failure and showed its key.
const REVIEWED = { findings: [], replies: [], bots: 'reviewed' }
const judgedBefore = async (failures = MIXED, over = {}) => {
  const store = new Map()
  const { result } = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith(failures), ...over })
  assert.equal(result.reason, 'ci-red-unclassified')
  const skip = (rf) => ({ key: rf.key, cells: [rf.cell], rig: 'tusb rig', reason: 'only a run there places it' })
  return { store, state: result.state, skips: result.observation.ci.realFailures.filter(rf => rf.state === 'unclassified').map(skip) }
}

test('a skipped failure waits for the reviews without a judge, then stops ci-red-skipped, unplaced and never passed (#666)', async () => {
  const { store, state, skips } = await judgedBefore()
  assert.equal(skips.length, 1)
  let n = 0
  const args = { autoPush: true, maxCycles: 5, state, ciNotes: 'other notes than it was judged with', skippedFailures: skips }
  const { result, labels, logs } = await run({ store, args, reviewsPerCycle: () => ++n < 3 ? WAITING : REVIEWED, ci: redWith(RIG).ci })
  assert.deepEqual([result.pass, result.reason, result.cycles], [false, 'ci-red-skipped', 4], logs.join('\n'))
  assert.equal(labels.some(l => l.startsWith('ci:judge') || l.startsWith('ci:collect#2.f')), false, 'changed notes do not judge it again')
  assert.deepEqual(result.skipped, skips)
  const shown = result.observation.ci.realFailures
  assert.deepEqual(shown.map(rf => [rf.cell, rf.verdict, rf.state]), [['pico a', 'rig-side', 'rigSide'], ['pico b', 'unclassified', 'skipped'], ['pico c', 'rig-side', 'rigSide']])
  assert.deepEqual([result.rollup.ci.skipped, result.rollup.ci.unclassified, result.rollup.ci.rigSide], [1, 0, 2])
  assert.ok(result.rollup.rows.some(r => r.cell === 'pico b' && /^left red: skipped, not placed \(tusb rig: only a run there places it\)$/.test(r.outcome)), JSON.stringify(result.rollup.rows))
  // The next launch gives the skip again or meets the failure as before.
  const without = await run({ store, args: { ...args, state: result.state, ciNotes: '', skippedFailures: undefined }, reviews: REVIEWED, ci: redWith(RIG).ci })
  assert.equal(without.result.reason, 'ci-red-unclassified')
  // Only an acceptance passes it, with the rest accepted too.
  const accepted = [...new Set(shown.map(rf => rf.key))].map(key => ({ key, reason: 'r', scope: 's' }))
  const passed = await run({ store, args: { ...args, state: result.state, ciNotes: '', skippedFailures: [], acceptedFailures: accepted }, reviews: REVIEWED, ci: redWith(RIG).ci })
  assert.equal(passed.result.pass, true, passed.result.reason)
})

test('a skip is void once the failure is another one, on another head or run or covers other cells: judged and stopped on as before (#666)', async () => {
  const b = MIXED[1]
  const { store, state, skips } = await judgedBefore()
  const again = (over = {}, opts = {}) => run({ store: new Map(store), args: { ...YIELD, state, skippedFailures: skips, ...over }, reviews: REVIEWED, ci: redWith(RIG).ci, judge: judgeWith(MIXED), ...opts })
  const voided = async (what, { result, labels, logs }, why, judges = true) => {
    assert.deepEqual([result.reason, labels.some(l => l.startsWith('ci:judge'))], ['ci-red-unclassified', judges], `${what}: ${logs.join('\n')}`)
    assert.deepEqual(result.skipsVoid.map(v => v.key), [skips[0].key], what)
    assert.match(result.skipsVoid[0].why, why, what)
  }
  assert.equal((await again()).result.reason, 'ci-red-skipped')
  await voided('another run', await again({}, { ci: redWith({ ...RIG, link: job(9) }).ci }), /was judged in this launch/)
  await voided('another head', await again({ rebasedHead: FOREIGN }, { preflight: { head: FOREIGN, prHead: FOREIGN } }), /was judged in this launch/)
  for (const cells of [['pico a'], ['pico b', 'pico z'], [null]]) await voided(JSON.stringify(cells), await again({ skippedFailures: [{ ...skips[0], cells }] }), /covers the cells \["pico b"\], not/, false)
  // One key over two cells takes both named, never one for the other.
  const twins = [{ ...b, cell: 'pico b' }, { ...b, cell: 'pico d' }]
  const two = await judgedBefore(twins)
  assert.equal(two.skips[0].key, two.skips[1].key)
  const both = (cells) => run({ store: new Map(two.store), args: { ...YIELD, state: two.state, skippedFailures: [{ ...two.skips[0], cells }] }, reviews: REVIEWED, ci: redWith(RIG).ci })
  assert.equal((await both(['pico b'])).result.reason, 'ci-red-unclassified')
  assert.equal((await both(['pico d', 'pico b'])).result.reason, 'ci-red-skipped')
  // What the watcher placed is not skipped: a real failure is fixed, a rig-side one stays the rig's.
  const real = await judgedBefore([b, cellFailure('pico c', 'rig-side')])
  const placedKey = (await run({ store: new Map(real.store), args: { ...YIELD, state: real.state }, reviews: REVIEWED, ci: redWith(RIG).ci })).result.observation.ci.realFailures.find(rf => rf.cell === 'pico c').key
  const misplaced = await run({ store: new Map(real.store), args: { ...YIELD, state: real.state, skippedFailures: [...real.skips, { ...real.skips[0], key: placedKey, cells: ['pico c'] }] }, reviews: REVIEWED, ci: redWith(RIG).ci })
  assert.equal(misplaced.result.reason, 'ci-red-skipped')
  assert.match(misplaced.result.skipsVoid[0].why, /is rig-side, not unclassified/)
})

test('beside a skipped failure another unplaced one is judged and stops at once, a real one is fixed, and a gate stops as its own (#666)', async () => {
  const pair = [MIXED[1], cellFailure('pico d', 'unclassified')]
  const { store, state, skips } = await judgedBefore(pair)
  const args = { ...YIELD, state, skippedFailures: [skips[0]] }
  const other = await run({ store: new Map(store), args: { ...args, ciNotes: 'pico d is flaky' }, reviews: WAITING, ci: redWith(RIG).ci, judge: judgeWith([pair[1]]) })
  assert.deepEqual(askedOf(judgePrompt(other.calls, 2))[0].judgeOnly.map(f => f.cell), ['pico d'])
  assert.deepEqual(askedOf(judgePrompt(other.calls, 2))[0].retained.map(f => [f.cell, f.verdict]), [['pico b', 'unclassified']])
  assert.deepEqual([other.result.reason, other.result.observation.ci.realFailures.map(rf => rf.state)], ['ci-red-unclassified', ['skipped', 'unclassified']])
  const fixed = await run({ store: new Map(store), args: { ...args, ciNotes: 'n' }, reviews: REVIEWED, ci: redWith(RIG).ci, judge: judgeWith([{ ...pair[1], verdict: 'real', files: ['src/a.c'] }]) })
  assert.ok(fixed.labels.includes('push#2-ci'), fixed.labels.join(' '))
  const one = await judgedBefore([MIXED[1]])
  const gate = { check: 'SonarCloud Code Analysis', workflow: '', firstError: 'condition failed: new_security_rating 3 > 1', files: [] }
  const gated = await run({ store: one.store, args: { ...YIELD, state: one.state, skippedFailures: one.skips }, reviews: REVIEWED, ci: { status: 'red', infraRerun: [], realFailures: [RIG, gate] } })
  assert.deepEqual([gated.result.reason, gated.result.observation.ci.realFailures.map(rf => rf.state).sort()], ['ci-red-sonar-gate', ['skipped', 'sonarGate']], gated.logs.join('\n'))
  assert.ok(gated.logs.some(l => /CI red from the SonarCloud gate .* and 1 skipped failure\(s\) —/.test(l)), gated.logs.join('\n'))
})

const GATE = { check: 'SonarCloud Code Analysis', workflow: '', firstError: 'condition failed: new_security_rating 3 > 1', files: [] }
const gateRun = (realFailures, extra = {}) => run({ ci: { status: 'red', infraRerun: [], realFailures }, args: { autoPush: true, maxCycles: 2 }, ...extra })

test('a SonarCloud gate alone is read by collect.py and never judged', async () => {
  const { calls, labels, result, logs } = await gateRun([GATE])
  assert.deepEqual(ciLabels(labels), ['ci:collect#1.1', 'ci:collect#1.f'], 'no judge, nothing remembered')
  const f = calls.find(c => c.label === 'ci:collect#1.f').prompt
  assert.match(f, / failures --gate 'https:\/\/sonarcloud\.io\/dashboard\?id=o_r&pullRequest=1' --repo /)
  assert.doesNotMatch(f, /--check/)
  assert.equal(result.reason, 'ci-red-sonar-gate')
  assert.ok(logs.some(l => /SonarCloud gate \(condition failed: new_security_rating 3 > 1\) — its failing condition needs resolving/.test(l)), logs.join('\n'))
  assert.deepEqual(result.observation.ci.realFailures.map(({ check, workflow, job, cell, runId, complete, signature, verdict, state }) => ({ check, workflow, job, cell, runId, complete, signature, verdict, state })),
    [{ check: GATE.check, workflow: '', job: GATE.check, cell: null, runId: null, complete: true, signature: GATE.firstError, verdict: 'real', state: 'sonarGate' }])
})

test('beside a SonarCloud gate the judge gets only the other checks, and a scanner Actions job is judged', async () => {
  const actions = { check: 'build (pico)', workflow: 'Build', firstError: 'src/a.c:1: error: x', files: ['src/a.c'], verdict: 'real' }
  const { calls } = await gateRun([GATE, actions], { args: { autoPush: false, maxCycles: 1 } })
  const judge = calls.find(c => c.label === 'ci:judge#1').prompt
  assert.match(judge, /job\/2/)
  assert.doesNotMatch(judge, /sonarcloud/)
  assert.match(calls.find(c => c.label === 'ci:collect#1.f').prompt, / failures --check '[^']*job\/2' --gate '[^']*sonarcloud[^']*' --repo /)
  assert.ok(calls.some(c => c.label.startsWith('fix:')), 'the Actions failure is fixed')
  const scanner = await gateRun([{ ...GATE, check: 'SonarQube (stm32h743eval)', workflow: 'static_analysis', verdict: 'real' }], { args: { autoPush: false, maxCycles: 1 } })
  assert.ok(scanner.labels.includes('ci:judge#1'), 'a job with a workflow is judged')
})

test('each failing gate condition is its own complete failure', async () => {
  const two = [
    { firstError: 'condition failed: new_security_rating 3 > 1', signature: 'condition failed: new_security_rating 3 > 1', complete: true },
    { firstError: 'condition failed: new_coverage 40 < 80', signature: 'condition failed: new_coverage 40 < 80', complete: true },
  ]
  const { result, logs } = await gateRun([{ ...GATE, gate: { failures: two } }])
  assert.deepEqual(result.observation.ci.realFailures.map(rf => [rf.signature, rf.complete, rf.state]),
    [[two[0].signature, true, 'sonarGate'], [two[1].signature, true, 'sonarGate']])
  assert.ok(logs.some(l => /SonarCloud gate \(condition failed: new_security_rating 3 > 1; condition failed: new_coverage 40 < 80\)/.test(l)), logs.join('\n'))
})

test('a gate with no condition read stops without claiming one, and a mixed pair quotes both checks', async () => {
  const unread = { failures: [{ firstError: 'SonarCloud gate not read: x', signature: 'SonarCloud gate not read: x', complete: false }] }
  const okNow = { failures: [{ firstError: 'quality gate OK now, though its check failed', signature: 'quality gate OK now, though its check failed', complete: false }] }
  for (const gate of [unread, okNow]) {
    const { result, logs } = await gateRun([{ ...GATE, check: 'SonarCloud', link: 'https://github.com/o/r/runs/8', gate }])
    assert.equal(result.reason, 'ci-red-sonar-gate')
    assert.ok(logs.some(l => new RegExp(`SonarCloud gate \\(${gate.failures[0].firstError}\\) — no failing condition was read: inspect the gate on SonarCloud`).test(l)), logs.join('\n'))
    assert.equal(result.observation.ci.realFailures[0].complete, false)
  }
  const { logs } = await gateRun([GATE, { ...GATE, check: 'SonarCloud', link: 'https://github.com/o/r/runs/8', gate: unread }])
  assert.ok(logs.some(l => /SonarCloud gate \(condition failed: new_security_rating 3 > 1; SonarCloud gate not read: x\) — its failing condition needs resolving/.test(l)), logs.join('\n'))
})

test('gate evidence missing or doubled for a requested link re-arms', async () => {
  for (const gates of [(a) => ({ ...a, gates: [] }), (a) => ({ ...a, gates: [a.gates[0], a.gates[0]] })]) {
    const { labels, logs } = await gateRun([GATE], { gates, args: { autoPush: true, maxCycles: 1 } })
    assert.ok(logs.some(l => /cycle 1: gate evidence came back for .*, asked for \["https:\/\/sonarcloud\.io[^"]*"\] — re-arming/.test(l)), logs.join('\n'))
    assert.equal(labels.some(l => l.startsWith('ci:judge')), false)
  }
})

// Check run 118615785789 on hathach/agentrc PR 165: Greptile's confidence check, which collect.py reads as a gate.
const GREPTILE_GATE = { check: 'Greptile Review', workflow: '', link: 'https://app.greptile.com/tinyusb/github/hathach/agentrc/-/pull/165',
  firstError: 'Base review: Confidence 4/5 — below your required 5/5', files: [], verdict: 'real' }

test("Greptile's confidence check is read by collect.py as a gate, never judged or fixed, and stops on its own reason", async () => {
  const { calls, labels, result, logs } = await gateRun([GREPTILE_GATE])
  assert.deepEqual(ciLabels(labels), ['ci:collect#1.1', 'ci:collect#1.f'], 'no judge, nothing remembered')
  assert.match(calls.find(c => c.label === 'ci:collect#1.f').prompt, / failures --gate 'https:\/\/app\.greptile\.com\/[^']*\/pull\/165' --repo /)
  assert.equal(labels.some(l => l.startsWith('fix:')), false, 'no local diff raises a review score')
  assert.equal(result.reason, 'ci-red-greptile-gate')
  assert.equal(result.cycles, 1, 'another cycle would meet the same gate')
  assert.ok(logs.some(l => /CI red from Greptile's confidence check \(Base review: Confidence 4\/5 — below your required 5\/5\) — its review scored below the repository's threshold, which no CI-lane fix raises: a new score needs a new Greptile review of the head, or the caller accepts the gate by its key/.test(l)), logs.join('\n'))
  assert.ok(logs.some(l => /Greptile confidence gate CI failure \(not fixing\): Greptile Review/.test(l)), logs.join('\n'))
  assert.ok(logs.some(l => /\| left red: a Greptile confidence gate, not a CI-lane fix +\| - /.test(l)), 'the cycle table names it, with no commit')
  assert.deepEqual(result.rollup.ci, { total: 1, fixed: 0, open: 0, accepted: 0, sonarGate: 0, greptileGate: 1, rigSide: 0, unclassified: 0 })
  assert.deepEqual(result.observation.ci.realFailures.map(({ check, workflow, job, complete, signature, verdict, state }) => ({ check, workflow, job, complete, signature, verdict, state })),
    [{ check: 'Greptile Review', workflow: '', job: 'Greptile Review', complete: true, signature: GREPTILE_GATE.firstError, verdict: 'real', state: 'greptileGate' }])
  // A check the collector could not read as a threshold result is still the gate's: left red, never fixed.
  const other = await gateRun([{ ...GREPTILE_GATE, gate: { failures: [{ firstError: 'check run 9 completed/failure is not a confidence threshold result', signature: 'x', complete: false }] } }])
  assert.equal(other.result.reason, 'ci-red-greptile-gate')
  assert.equal(other.labels.some(l => l.startsWith('fix:') || l.startsWith('ci:judge')), false)
  assert.ok(other.logs.some(l => /— it is not a confidence result this reads: inspect the check on GitHub/.test(l)), other.logs.join('\n'))
  // The same name from an Actions job is an ordinary CI failure.
  const job = await gateRun([{ ...GREPTILE_GATE, workflow: 'review', link: undefined }], { args: { autoPush: false, maxCycles: 1 } })
  assert.ok(job.labels.includes('ci:judge#1'), 'a job with a workflow is judged')
})

test('beside a SonarCloud gate the Greptile gate keeps its state, and the SonarCloud stop goes first', async () => {
  const { result, logs } = await gateRun([GATE, GREPTILE_GATE, { check: 'hil / pico', workflow: 'Build', firstError: 'board did not enumerate', files: [], verdict: 'rig-side' }])
  assert.equal(result.reason, 'ci-red-sonar-gate')
  assert.deepEqual(result.observation.ci.realFailures.map(rf => rf.state), ['sonarGate', 'greptileGate', 'rigSide'])
  assert.deepEqual(result.rollup.ci, { total: 3, fixed: 0, open: 0, accepted: 0, sonarGate: 1, greptileGate: 1, rigSide: 1, unclassified: 0 })
  assert.ok(logs.some(l => /SonarCloud gate \(condition failed: new_security_rating 3 > 1\) and 1 Greptile confidence gate failure\(s\) and 1 rig-side failure\(s\) — /.test(l)), logs.join('\n'))
})

test('a Greptile gate accepted by its key passes with the accepted failure listed', async () => {
  const key = keyOf({ ...GREPTILE_GATE, signature: GREPTILE_GATE.firstError })
  const { result } = await gateRun([GREPTILE_GATE], { args: { autoPush: true, maxCycles: 2, acceptedFailures: [{ key, reason: 'score accepted for this PR', scope: 'this head' }] } })
  assert.equal(result.pass, true, JSON.stringify(result.reason))
  assert.deepEqual(result.acceptedFailures.map(a => [a.check, a.key, a.reason]), [['Greptile Review', key, 'score accepted for this PR']])
  assert.deepEqual(result.rollup.ci, { total: 1, fixed: 0, open: 0, accepted: 1, sonarGate: 0, greptileGate: 0, rigSide: 0, unclassified: 0 })
})

test('a Greptile gate waits while its review is still being read, rather than stopping', async () => {
  const working = { findings: [], replies: [], bots: [bot('greptile', { state: 'working', sha: null, evidence: ['check run 9 completed/failure'], reason: 'confidence result at t, its review on the head not posted yet' })] }
  const { result, logs } = await gateRun([GREPTILE_GATE], { reviews: working, args: { autoPush: true, maxCycles: 1, reviewers: ['greptile'], autoRun: ['greptile'] } })
  assert.notEqual(result.reason, 'ci-red-greptile-gate', logs.join('\n'))
  assert.equal(logs.some(l => /CI red from Greptile's confidence check/.test(l)), false)
})

test('a resumed state holding an old verdict for the Greptile link reads the gate afresh and drops that verdict', async () => {
  const store = new Map()
  const first = await run({ store, args: YIELD, reviews: WAITING, ci: redWith(RIG).ci })
  const st = first.result.state
  const head = st.expectedHead
  const old = { link: GREPTILE_GATE.link, bucket: 'fail', failures: [{ ...GREPTILE_GATE, job: GREPTILE_GATE.check, cell: null, runId: null, complete: true, signature: 'x', verdict: 'unclassified' }] }
  store.set(`${head} ${old.link}`, old)
  const carried = seal({ ...st, ciCache: { ...st.ciCache, entries: [...st.ciCache.entries, { link: old.link, bucket: 'fail', digest: 'deadbeef' }] } })
  const again = await run({ store, args: { ...YIELD, state: carried }, reviews: { findings: [], replies: [], bots: 'reviewed' }, ci: redWith(RIG, GREPTILE_GATE).ci })
  const asked = again.calls.filter(c => c.label.startsWith('ci:collect#2.r')).map(c => c.prompt).join('\n')
  assert.doesNotMatch(asked, /greptile/, 'its stored verdict is not recalled')
  assert.equal(again.labels.some(l => l.startsWith('fix:')), false)
  assert.match(again.calls.find(c => c.label === 'ci:collect#2.f').prompt, /--gate 'https:\/\/app\.greptile\.com/)
  assert.deepEqual(again.result.observation.ci.realFailures.map(rf => [rf.check, rf.state]), [['hil / pico', 'rigSide'], ['Greptile Review', 'greptileGate']])
  assert.equal(again.result.reason, 'ci-red-greptile-gate')
  assert.equal(again.result.state.ciCache.entries.some(e => e.link === old.link), false, 'the old verdict is not carried on')
})

test('yieldOnChange keeps a launch going through cycles that only waited, and pauses after one the caller must see', async () => {
  const ON = { autoPush: true, maxCycles: 4, yieldOnChange: true }
  // CI settles only in cycle 3: one launch, no pause.
  const waited = await run({ args: ON, ci: (label) => cycleOf(label) < 3 ? RUNNING : GREEN })
  assert.equal(waited.result.history.length, 3, waited.logs.join('\n'))
  assert.equal(waited.result.pass, true)
  assert.equal(waited.logs.some(l => /pausing for the caller/.test(l)), false)
  // A pushed repair pauses with its receipt, before another cycle or nap.
  const fixed = await run({ args: ON, reviews: oneValid })
  assert.deepEqual([fixed.result.status, fixed.result.reason, fixed.result.history.length], ['paused', 'yielded', 1])
  assert.ok(fixed.result.observation.actions.reviewPush, 'the repair receipt reaches the caller')
  assert.ok(fixed.logs.some(l => /cycle 1: pausing for the caller — a repair was pushed/.test(l)), fixed.logs.join('\n'))
  // The last cycle ends the launch as without the flag: no pause that implies another cycle remains.
  const last = await run({ args: { ...ON, maxCycles: 1 }, reviews: oneValid })
  assert.notEqual(last.result.reason, 'yielded')
  // A CI lane with no usable report goes back to the caller rather than retrying inside the launch.
  const blind = await run({ args: ON, throwOn: (l) => l.startsWith('ci:collect#1.') })
  assert.deepEqual([blind.result.status, blind.result.history.length], ['paused', 1])
  assert.ok(blind.logs.some(l => /pausing for the caller — the cycle ended without a usable observation/.test(l)), blind.logs.join('\n'))
})

test('yieldOnChange pauses when the handoffs change', async () => {
  const edited = { findings: [invalidFinding({ commentDigest: 'edited' })], replies: [{ commentId: 1, body: 'Not so: line 3.' }], bots: 'reviewed' }
  const ON = { autoPush: true, maxCycles: 4, yieldOnChange: true }
  const first = await run({ args: ON, reviews: oneValid })
  assert.equal(first.result.reason, 'yielded')
  const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
  // A cycle that stops keeps its stop; one that would go on waiting for CI pauses for the new handoff.
  const stopped = await run({ args: { ...ON, state: first.result.state }, preflight: at, reviews: edited })
  assert.equal(stopped.result.reason, 'deferred-replies-unresolved')
  const second = await run({ args: { ...ON, state: first.result.state }, preflight: at, reviews: edited, ci: RUNNING })
  assert.deepEqual([second.result.status, second.result.reason], ['paused', 'yielded'], second.logs.join('\n'))
  assert.deepEqual(second.result.handoffs.map(h => h.commentId), [1])
  assert.ok(second.logs.some(l => /pausing for the caller — the handoffs changed/.test(l)), second.logs.join('\n'))
})

test('a launch that runs several cycles returns every cycle\'s publication receipts', async () => {
  // Cycle 1 answers a refuted finding while CI runs; cycle 2 finds CI green and ends the launch.
  const refuted = { findings: [invalidFinding()], replies: [{ commentId: 1, body: 'Not so: line 3.' }], bots: 'reviewed' }
  const { result, logs } = await run({ args: { autoPush: true, maxCycles: 4, yieldOnChange: true }, reviews: refuted,
    ci: (label) => cycleOf(label) < 2 ? RUNNING : GREEN })
  assert.ok(result.history.length >= 2, logs.join('\n'))
  const posted = result.observation.launchActions.filter(a => a.refutedPosts).map(a => a.cycle)
  assert.ok(posted.includes(1), `cycle 1's reply receipt is kept: ${JSON.stringify(result.observation.launchActions)}`)
  assert.deepEqual(result.observation.launchActions[0].findings.map(f => f.verdict), ['invalid'])
  assert.deepEqual(result.observation.launchActions.map(a => a.cycle), result.history.map(e => e.cycle))
})

test('a finding asking for a test gets the test file in its fix scope, checked by scope_check.py (#63)', async () => {
  const wants = finding({ file: 'src/class/hid/hid_device.c', fixFiles: ['src/class/hid/hid_device.c', 'test/unit-test/test/device/test_hid.c'] })
  const { calls, labels } = await run({ reviews: { findings: [wants], replies: [], bots: 'reviewed' } })
  assert.match(calls.find(c => c.label === 'scope:check').prompt, /--path='src\/class\/hid\/hid_device\.c' --path='test\/unit-test\/test\/device\/test_hid\.c'`/)
  assert.match(calls.find(c => c.label.startsWith('fix:')).prompt, /Scope: src\/class\/hid\/hid_device\.c, test\/unit-test\/test\/device\/test_hid\.c\n/)
  assert.equal(labels.some(l => /^scope:src/.test(l)), false, 'a scoped finding needs no scope step')
  // A required path refused withholds the finding rather than fix it without its test.
  const refused = await run({ reviews: { findings: [wants], replies: [], bots: 'reviewed' }, lsFiles: (asked) => asked.filter(f => !f.startsWith('test/')) })
  assert.equal(refused.labels.some(l => l.startsWith('fix:')), false)
  assert.equal(refused.result.reason, 'fixes-withheld')
  assert.ok(refused.logs.some(l => /test\/unit-test\/test\/device\/test_hid\.c refused — exists but is not tracked/.test(l)), refused.logs.join('\n'))
  // A spelling canon() would rewrite never reaches the check as the path it would become.
  const respelled = await run({ reviews: { findings: [finding({ fixFiles: ['src/link/../a.c'] })], replies: [], bots: 'reviewed' } })
  assert.equal(respelled.labels.includes('scope:check'), false)
  assert.equal(respelled.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(respelled.logs.some(l => /src\/link\/\.\.\/a\.c refused — not a plain repository-relative path/.test(l)), respelled.logs.join('\n'))
})

test('findings converging on one test file are fixed by one writer', async () => {
  const a = finding({ commentId: 1, file: 'src/a/x.c', fixFiles: ['src/a/x.c', 'test/t.c'] })
  const b = finding({ commentId: 2, file: 'src/b/y.c', fixFiles: ['src/b/y.c', 'test/t.c'] })
  const { calls } = await run({ reviews: { findings: [a, b], replies: [], bots: 'reviewed' } })
  const fixes = calls.filter(c => c.label.startsWith('fix:'))
  assert.equal(fixes.length, 1)
  assert.match(fixes[0].prompt, /Scope: (?=.*src\/a\/x\.c)(?=.*src\/b\/y\.c)(?=.*test\/t\.c)/)
})

test('a finding its validator could not scope sends its group through the scope step, never the cited file alone', async () => {
  const scoped = finding({ commentId: 1, line: 1 })
  const open = finding({ commentId: 2, line: 5, claim: 'needs a test', fixFiles: [] })
  const reviews = { findings: [scoped, open], replies: [], bots: 'reviewed' }
  const found = await run({ reviews, scope: ['test/test_a.c'] })
  const step = found.calls.find(c => c.label === 'scope:src/a.c')
  assert.ok(step, found.labels.join(' '))
  assert.match(step.prompt, /Already in scope: src\/a\.c\n/)
  assert.match(found.calls.find(c => c.label.startsWith('fix:')).prompt, /Scope: src\/a\.c, test\/test_a\.c\n/)
  // An answer naming a file the group already owns resolves it too: two findings may need the same file.
  const owned = await run({ reviews, scope: ['src/a.c'] })
  assert.match(owned.calls.find(c => c.label.startsWith('fix:')).prompt, /Scope: src\/a\.c\n/)
  // A review finding's scope answer is required as given: a refused test file withholds it rather than narrow it.
  const partial = await run({ reviews, scope: ['src/a.c', 'test/t.c'], lsFiles: (asked) => asked.filter(f => f !== 'test/t.c') })
  assert.equal(partial.labels.some(l => l.startsWith('fix:')), false)
  assert.ok(partial.logs.some(l => /scope:src\/a\.c: test\/t\.c refused — exists but is not tracked/.test(l)), partial.logs.join('\n'))
  const { result, labels, logs } = await run({ reviews, scope: [] })
  assert.equal(labels.some(l => l.startsWith('fix:')), false)
  assert.equal(result.reason, 'fixes-withheld')
  assert.deepEqual(result.withheld.map(w => [w.scope, w.why, 'refused' in w]), [['src/a.c', 'no file scope determinable', false]])
  assert.ok(logs.some(l => /fix for src\/a\.c: no file scope determinable — withheld for the caller/.test(l)), logs.join('\n'))
})

test('a rejudge the user asked for hands an answered comment to the caller until its reply settles it (#61)', async () => {
  const LONG = { autoPush: true, maxCycles: 8, yieldAfterCycle: true }
  const first = await run({ reviews: oneValid, args: { ...LONG } })
  const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
  // a resolved thread is not harvested: the rejudge works from our answer, not the harvest
  const quiet = { findings: [], replies: [], bots: 'reviewed' }
  const reason = 'the rewrite dropped dma_drain(), which our reply cites'
  const asked = await run({ reviews: quiet, preflight: at, args: { ...LONG, state: first.result.state, rejudge: [{ commentId: 1, reason }] } })
  assert.deepEqual(asked.result.handoffs, [{ commentId: 1, why: `our answer is to be judged again: ${reason}`, rejudge: { reason } }])
  assert.notEqual(asked.result.pass, true, 'an answer to judge again is still owed')
  const rejudged = await run({ reviews: oneValid, preflight: at, args: { ...LONG, state: first.result.state, rejudge: [{ commentId: 1, reason }] } })
  assert.equal(rejudged.result.rollup.rows[0].reply.how, 'handed to the caller', 'a rejudge outranks the fix note already posted')
  assert.equal(asked.calls.some(c => c.label.startsWith('replies#')), false, 'the run never answers it itself')
  // it stays without the argument, and through a harvest that judges the comment valid
  const later = await run({ reviews: quiet, preflight: at, args: { ...LONG, state: asked.result.state } })
  assert.deepEqual(later.result.handoffs.map(h => h.rejudge), [{ reason }])
  const judged = await run({ reviews: structuredClone(oneValid), preflight: at, args: { ...LONG, state: later.result.state } })
  assert.deepEqual(judged.result.handoffs.map(h => [h.commentId, h.rejudge]), [[1, { reason }]])
  // the caller's verified reply settles it; the state then owes nothing for it
  const settlement = { commentId: 1, commentDigest: 'd1', replyId: 777, bodyDigest: 'abcd1234', headSha: at.head }
  const settled = await run({ reviews: quiet, preflight: at, args: { ...LONG, state: later.result.state, replySettlements: [settlement] } })
  assert.deepEqual(settled.result.settlements, [{ commentId: 1, outcome: 'settled', replyId: 777 }])
  assert.equal(settled.result.handoffs, undefined)
  assert.equal(settled.result.state.debt.some(([id]) => id === 1), false)
})

test('a rejudge on a comment edited since we answered it keeps both until one settlement clears them', async () => {
  const { edited, at, state, settlement } = await reanswered()
  const reason = 'the design changed under it'
  const asked = await run({ reviews: edited, preflight: at, args: { ...YIELD, maxCycles: 6, state, rejudge: [{ commentId: 1, reason }] } })
  assert.deepEqual(asked.result.handoffs, [{ commentId: 1, commentDigest: 'edited', why: 'edited after we answered it', rejudge: { reason } }])
  const settled = await run({ reviews: edited, preflight: at, args: { ...YIELD, maxCycles: 6, state: asked.result.state, replySettlements: [settlement] } })
  assert.deepEqual(settled.result.settlements, [{ commentId: 1, outcome: 'settled', replyId: 777 }])
  assert.equal(settled.result.handoffs, undefined)
  assert.equal(settled.result.state.reanswer, undefined)
  assert.equal(settled.result.state.debt.some(([id]) => id === 1), false)
})

test('a rejudge names answered comments, each once, with a reason', async () => {
  const first = await run({ reviews: oneValid, args: { ...YIELD } })
  const at = { head: first.result.state.expectedHead, prHead: first.result.state.expectedHead }
  await assert.rejects(run({ reviews: oneValid, preflight: at, args: { ...YIELD, state: first.result.state, rejudge: [{ commentId: 9, reason: 'x' }] } }),
    /rejudge: comment 9 has no answer of ours in the state/)
  for (const rejudge of [[{ commentId: 1, reason: 'x' }, { commentId: 1, reason: 'y' }], [{ commentId: 1, reason: ' ' }], [{ commentId: '1', reason: 'x' }], { commentId: 1 }]) {
    await assert.rejects(run({ reviews: oneValid, preflight: at, args: { ...YIELD, state: first.result.state, rejudge } }), /rejudge must be/, JSON.stringify(rejudge))
  }
})

test('a rejudge reaches a comment whose reply of ours is only in a handoff (#114)', async () => {
  const first = await run(heldForRepair({ args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true } }))
  assert.deepEqual(debtOf(first.result, 2).repair, HELD)
  const reason = 'reply 502 cites a commit the rebase dropped'
  const quiet = { findings: [], replies: [], bots: 'reviewed' }
  const asked = await resumeAt(first.result.state, { reviews: quiet, args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true, rejudge: [{ commentId: 2, reason }] } })
  const handoff = asked.result.handoffs.find(h => h.commentId === 2)
  assert.deepEqual([handoff.replyId, handoff.rejudge], [502, { reason }])
  assert.deepEqual(debtOf(asked.result, 2).repair, HELD, 'the handoff stays; rejudge authorizes no edit or second reply')
  assert.equal(asked.calls.some(c => c.label.startsWith('replies#')), false)
  const later = await resumeAt(asked.result.state, { reviews: quiet, args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true } })
  assert.deepEqual(later.result.handoffs.find(h => h.commentId === 2).rejudge, { reason })
  const settlement = { commentId: 2, commentDigest: 'd2', replyId: 502, bodyDigest: fnv1a('reworded'), headSha: first.result.state.expectedHead }
  const settled = await resumeAt(later.result.state, { reviews: quiet, args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true, replySettlements: [settlement] } })
  assert.equal(settled.result.handoffs, undefined)
  assert.equal(settled.result.state.debt.some(([id]) => id === 2), false)
})

test('a rejudge still refuses a repair that names no reply of ours', async () => {
  const first = await run(heldForRepair({ args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true } }))
  const state = structuredClone(first.result.state)
  debtOf({ state }, 2).repair = { replyId: null, error: 'no reply posted: over length' }
  const { digest, ...rest } = state
  state.digest = fnv1a(canonical(rest))
  await assert.rejects(resumeAt(state, { reviews: { findings: [], replies: [], bots: 'reviewed' },
    args: { autoPush: true, maxCycles: 4, yieldAfterCycle: true, rejudge: [{ commentId: 2, reason: 'x' }] } }),
  /rejudge: comment 2 has no answer of ours in the state/)
})

// greptileTrigger (#185): Greptile reviews only on PR open in such a repository, so a pushed head is asked for once.
const G = { reviewers: ['coderabbit', 'greptile'], autoRun: ['coderabbit'] }
const GT = { ...G, greptileTrigger: true }
const gAsks = (labels) => labels.filter(l => l.startsWith('greptile#'))
const silentG = (over = {}) => quiet([bot('coderabbit'), absent('greptile', { reason: 'no check run and no applicable refusal on the head', ...over })])

test('greptileTrigger waits out a grace with Greptile absent, asks once, then waits for its review', async () => {
  let n = 0
  const { result, logs, labels, calls } = await run({
    args: { ...GT, maxCycles: 6 },
    reviewsPerCycle: () => ++n < 5 ? silentG() : quiet([bot('coderabbit'), bot('greptile')]),
  })
  assert.equal(result.pass, true, result.reason)
  assert.equal(result.cycles, 5)
  assert.deepEqual(gAsks(labels), ['greptile#3'], 'two minutes after the first observation, once')
  const call = calls.find(c => c.label === 'greptile#3')
  assert.ok(call.prompt.includes(`greptile_trigger.py --pr 3888 --repo 'hathach/tinyusb' --head ${HEAD}\``), call.prompt)
  assert.deepEqual([call.agentType, call.model, call.phase], ['relay', 'haiku', 'Push'])
  assert.equal(labels.some(l => l.startsWith('prstate#')), false, 'the script reads the PR open at the head itself, just before it posts')
  assert.deepEqual(harvestFlags(harvestCall(calls, 1).prompt)[1], ['coderabbit', 'greptile'])
  assert.ok(logs.includes('cycle 3: greptile#3: requested (comment 7)'), logs.join('\n'))
  assert.deepEqual(result.observation.launchActions.flatMap(a => a.botAsks || []), [{ bot: 'greptile', kind: 'request', outcome: 'requested', commentId: 7, at: at(2), sha: HEAD }])
  assert.deepEqual(result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0), greptileAt: at(2) })
  assert.equal(result.state.greptileRequired, true)
  assert.equal(result.state.config.autoRun.join(), 'coderabbit', 'the switch is not pinned')
})

test('a head Greptile never reviews within the cap after the request stops greptile-unreviewed, never passing', async () => {
  const { result, logs, labels } = await run({ args: { ...GT, maxCycles: 8 }, minutesPerCycle: 2, reviews: silentG() })
  assert.equal(result.pass, false)
  assert.equal(result.reason, 'greptile-unreviewed')
  assert.equal(result.cycles, 7, 'ten minutes from the request at minute 2')
  assert.deepEqual(gAsks(labels), ['greptile#2'])
  assert.equal(result.head, HEAD)
  assert.deepEqual(result.bots.map(b => [b.bot, b.state]), [['greptile', 'absent']])
  assert.ok(logs.some(l => /cycle 7: PR green, but Greptile has not reviewed 0f1e2d3, and greptileTrigger made its review required: absent, wait expired after 10m: head unreviewed/.test(l)), logs.join('\n'))
})

test('a failed, uncertain or lost request stops greptile-unreviewed at once and is never repeated', async () => {
  for (const [gTrigger, line] of [
    [{ outcome: 'failed', detail: 'the head event time is unknown' }, 'failed (the head event time is unknown)'],
    [{ outcome: 'uncertain', detail: 'comment 9 was posted and does not read back', commentId: 9 }, 'uncertain (comment 9 was posted and does not read back)'],
    [{ outcome: 'ambiguous', detail: 'comment 9 was made at the head event second' }, 'ambiguous (comment 9 was made at the head event second)'],
    [{ error: 'gh: HTTP 502', outcome: '', detail: '', at: '' }, 'failed (gh: HTTP 502)'],
    [null, 'failed (no answer)'],
  ]) {
    const { result, logs, labels } = await run({ args: { ...GT, maxCycles: 5 }, minutesPerCycle: 3, gTrigger, reviews: silentG() })
    assert.equal(result.reason, 'greptile-unreviewed', line)
    assert.equal(result.cycles, 2)
    assert.deepEqual(gAsks(labels), gTrigger === null ? ['greptile#2', 'greptile#2.retry'] : ['greptile#2'])
    assert.ok(logs.includes(`cycle 2: greptile#2: ${line}`), logs.join('\n'))
    assert.equal(result.state.reviewClock.greptileAt, null, 'tried, and not tried again')
    assert.equal(result.state.greptileRequired, true)
    // #272: a comment posted without a read-back is still a receipt, marked uncertain.
    assert.deepEqual(result.observation.launchActions.flatMap(a => a.botAsks || []).map(r => [r.outcome, r.commentId]),
      gTrigger && gTrigger.outcome === 'uncertain' ? [['uncertain', 9]] : [], line)
  }
  // notOpen posted nothing: the PR's state, read then, ends the launch, or, still open at another head, stops it.
  const notOpen = { outcome: 'notOpen', detail: 'PR 3888 is closed at 0f1e2d3, not open at 0f1e2d3' }
  const closed = await run({ args: { ...GT, maxCycles: 4 }, minutesPerCycle: 3, gTrigger: notOpen, prState: 'CLOSED', reviews: silentG() })
  assert.equal(closed.result.reason, 'pr-closed')
  assert.deepEqual(closed.labels.filter(l => /^(greptile|prstate)#/.test(l)), ['greptile#2', 'prstate#2-greptile'])
  const moved = await run({ args: { ...GT, maxCycles: 4 }, minutesPerCycle: 3, gTrigger: { ...notOpen, detail: 'PR 3888 is open at c0ffee1, not open at 0f1e2d3' }, reviews: silentG() })
  assert.equal(moved.result.reason, 'greptile-unreviewed')
  assert.ok(moved.logs.includes('cycle 2: Greptile must review 0f1e2d3, and its request ended notOpen — stopping, the head unreviewed'), moved.logs.join('\n'))
  assert.equal(moved.result.state.reviewClock.greptileAt, undefined, 'nothing was asked')
})

test('a request whose read failed before its claim is asked once more on the head, across a resume too; never a third time (#425)', async () => {
  const unread = { outcome: 'failed', detail: 'gh api repos/{owner}/{repo}/pulls/379: gh: HTTP 502', phase: 'read' }
  const once = await run({ args: { ...GT, maxCycles: 6 }, minutesPerCycle: 3, gTrigger: (l) => l === 'greptile#2' ? unread : { outcome: 'requested', detail: 'comment 7', commentId: 7 }, reviews: silentG() })
  assert.deepEqual(gAsks(once.labels), ['greptile#2', 'greptile#3'])
  assert.equal(once.result.state.reviewClock.greptileRetried, true)
  assert.equal(once.result.state.reviewClock.greptileAt, at(6))
  const twice = await run({ args: { ...GT, maxCycles: 6 }, minutesPerCycle: 3, gTrigger: unread, reviews: silentG() })
  assert.deepEqual([twice.result.reason, gAsks(twice.labels)], ['greptile-unreviewed', ['greptile#2', 'greptile#3']])
  assert.equal(twice.result.state.reviewClock.greptileAt, null, 'the retry spent, the head is not asked again')
  // Out of budget, the retry is the relaunch's: the allowance is spent in the state, the head left unasked.
  const YG = { ...GT, maxCycles: 6 }
  const a = await run({ args: { ...YG, maxCycles: 2 }, minutesPerCycle: 3, gTrigger: unread, reviews: silentG() })
  assert.deepEqual([a.result.reason, a.result.greptileRetry, gAsks(a.labels)], ['greptile-unreviewed', true, ['greptile#2']])
  assert.deepEqual([a.result.state.reviewClock.greptileRetried, a.result.state.reviewClock.greptileAt], [true, undefined])
  const spent = structuredClone(a.result.state) // a resume mutates the state it is handed
  assert.equal(twice.result.greptileRetry, undefined, 'a spent retry leaves the relaunch nothing to ask')
  const b = await run({ args: { ...YG, maxCycles: 3, state: a.result.state }, minutesPerCycle: 3, clockOffset: 6, gTrigger: unread, reviews: silentG() })
  assert.deepEqual([b.result.reason, gAsks(b.labels)], ['greptile-unreviewed', ['greptile#3']])
  assert.equal(b.result.state.reviewClock.greptileAt, null)
  // A possibly posted attempt is final at once.
  const posted = await run({ args: { ...GT, maxCycles: 6 }, minutesPerCycle: 3, gTrigger: { outcome: 'failed', detail: 'post', phase: 'post' }, reviews: silentG() })
  assert.deepEqual(gAsks(posted.labels), ['greptile#2'])
  // A state that counted the retry loads: one spent is still spent, none spent leaves it.
  const { greptileRetried, ...clock } = spent.reviewClock
  for (const [count, asks] of [[1, ['greptile#3']], [0, ['greptile#3', 'greptile#4']]]) {
    const counted = seal({ ...structuredClone(spent), reviewClock: { ...clock, greptileRetries: count } })
    const c = await run({ args: { ...YG, maxCycles: 4, state: counted }, minutesPerCycle: 3, clockOffset: 6, gTrigger: unread, reviews: silentG() })
    assert.deepEqual([c.result.reason, gAsks(c.labels), c.result.state.reviewClock.greptileRetries], ['greptile-unreviewed', asks, undefined], String(count))
  }
  for (const bad of [{ greptileRetried: false }, { greptileRetries: -1 }]) {
    await assert.rejects(run({ args: { ...YG, state: seal({ ...spent, reviewClock: { ...clock, ...bad } }) } }), /not a pr-babysit state/)
  }
})

test('the obligation outlives the switch: a resume without greptileTrigger still waits and blocks, asking nothing', async () => {
  const YG = { ...G, maxCycles: 6, yieldAfterCycle: true }
  // Recorded during the grace, before the first yield.
  const a = await run({ args: { ...YG, greptileTrigger: true }, reviews: silentG() })
  assert.equal(a.result.reason, 'yielded')
  assert.deepEqual(a.result.state.reviewClock, { sha: HEAD, eventAt: null, since: at(0) })
  assert.equal(a.result.state.greptileRequired, true)
  const b = await run({ args: { ...YG, state: a.result.state }, clockOffset: 3, reviews: silentG() })
  assert.equal(b.result.reason, 'yielded', 'still waited on without the switch')
  assert.deepEqual(gAsks(b.labels), [], 'and never asked without it')
  assert.match(harvestCall(b.calls, 2).prompt, /--auto-run coderabbit,greptile`/)
  const c = await run({ args: { ...YG, state: b.result.state }, clockOffset: 10, reviews: silentG() })
  assert.equal(c.result.reason, 'greptile-unreviewed')
  // After a request, the cap runs from it.
  const asked = await run({ args: { ...YG, greptileTrigger: true, state: a.result.state }, clockOffset: 3, reviews: silentG() })
  assert.deepEqual(gAsks(asked.labels), ['greptile#2'])
  assert.equal(asked.result.state.reviewClock.greptileAt, at(3))
  const early = await run({ args: { ...YG, state: asked.result.state }, clockOffset: 12, reviews: silentG() })
  assert.equal(early.result.reason, 'yielded', 'nine minutes after the request')
  const late = await run({ args: { ...YG, state: asked.result.state }, clockOffset: 13, reviews: silentG() })
  assert.equal(late.result.reason, 'greptile-unreviewed')
  const reviewed = await run({ args: { ...YG, state: asked.result.state }, clockOffset: 5, reviews: quiet([bot('coderabbit'), bot('greptile')]) })
  assert.equal(reviewed.result.pass, true, 'only its review discharges it')
  await assert.rejects(run({ args: { ...YG, state: seal({ ...asked.result.state, reviewClock: { ...asked.result.state.reviewClock, greptileAt: 'soon' } }) } }), /not a pr-babysit state/)
  await assert.rejects(run({ args: { ...YG, state: seal({ ...asked.result.state, greptileRequired: false }) } }), /not a pr-babysit state/)
})

test('a Greptile queued or working under the switch is required across a yield, and blocks unreviewed without it', async () => {
  const YG = { ...G, maxCycles: 6, yieldAfterCycle: true }
  for (const state of ['queued', 'working']) {
    const seen = silentG({ state, sha: 'head', reason: `check run ${state}` })
    const a = await run({ args: { ...YG, greptileTrigger: true }, reviews: seen })
    assert.equal(a.result.reason, 'yielded', state)
    assert.equal(a.result.state.greptileRequired, true, state)
    assert.deepEqual(gAsks(a.labels), [], `${state}: Greptile is on it, nothing to ask`)
    const b = await run({ args: { ...YG, state: a.result.state }, clockOffset: 3, reviews: seen })
    assert.equal(b.result.reason, 'yielded', `${state}: still waited on`)
    const c = await run({ args: { ...YG, state: b.result.state }, clockOffset: 11, reviews: silentG() })
    assert.equal(c.result.reason, 'greptile-unreviewed', `${state}: gone without a review`)
    assert.deepEqual(gAsks(c.labels), [])
  }
})

test('a head Greptile already reviewed, or is scoring, is never asked again', async () => {
  const below = bot('greptile', { reason: 'review posted, its confidence below the threshold: Base review: Confidence 4/5 — below your required 5/5' })
  const { result, labels } = await gateRun([GREPTILE_GATE], { args: { ...GT, autoPush: true, maxCycles: 3 }, minutesPerCycle: 5, reviews: quiet([bot('coderabbit'), below]) })
  assert.equal(result.reason, 'ci-red-greptile-gate')
  assert.deepEqual(gAsks(labels), [])
  const scoring = bot('greptile', { state: 'working', sha: 'head', reason: 'confidence result at t, its review on the head not posted yet' })
  const waiting = await gateRun([GREPTILE_GATE], { args: { ...GT, autoPush: true, maxCycles: 3 }, minutesPerCycle: 5, reviews: quiet([bot('coderabbit'), scoring]) })
  assert.deepEqual(gAsks(waiting.labels), [])
  assert.equal(waiting.result.reason, 'reviews-pending')
})

test('without the switch Greptile is harvested only; the switch needs autoPush and greptile among the reviewers', async () => {
  const { result, labels, calls } = await run({ args: { ...G, maxCycles: 3 } })
  assert.equal(result.pass, true, result.reason)
  assert.deepEqual(gAsks(labels), [])
  assert.match(harvestCall(calls, 1).prompt, /--auto-run coderabbit`/)
  assert.equal(result.state.greptileRequired, undefined)
  await assert.rejects(run({ args: { ...GT, autoPush: false } }), /greptileTrigger comments `@greptileai` on the PR: it needs autoPush/)
  await assert.rejects(run({ args: { ...GT, greptileTrigger: 'yes' } }), /greptileTrigger must be a boolean/)
  await assert.rejects(run({ args: { greptileTrigger: true } }), /greptileTrigger needs greptile in reviewers \["coderabbit"\]/)
  // With greptile auto-running too, the switch adds the request and the blocker.
  const auto = await run({ args: { reviewers: ['greptile'], greptileTrigger: true, maxCycles: 8 }, minutesPerCycle: 2, reviews: quiet([absent('greptile')]) })
  assert.equal(auto.result.reason, 'greptile-unreviewed')
  assert.deepEqual(gAsks(auto.labels), ['greptile#2'])
})

test('a person\'s comment the CI judge\'s read finds before the review lane asks a bot to review holds the ask (#591)', async () => {
  const red = { ci: redWith(RIG).ci, judge: rerunAll }
  const cr = { ...red, args: { coderabbitTrigger: true, maxCycles: 2 }, reviews: quiet([skippedCr()]) }
  // Greptile is asked two minutes into the head, on a launch resumed from one that yielded in its grace.
  const yielded = await run({ args: { ...G, greptileTrigger: true, maxCycles: 6, yieldAfterCycle: true }, reviews: silentG() })
  const gt = { ...red, args: { ...G, greptileTrigger: true, maxCycles: 6, yieldAfterCycle: true, state: yielded.result.state }, clockOffset: 3, reviews: silentG() }
  for (const [bot, opts, cycle, ask] of [['coderabbit', cr, 1, 'crtrigger#1'], ['greptile', gt, 2, 'greptile#2']]) {
    const judge = `humans#${cycle}-judge`
    const { result, labels } = await run({ ...opts, reviewsWait: afterReviewLane(judge), humans: (label) => label.startsWith(judge) ? [OBJECTION] : [] })
    const why = `${bot}: ${labels.join(', ')}`
    assert.deepEqual([result.reason, result.humanWaiting], ['human-review-pending', [OBJECTION]], why)
    assert.ok(labels.indexOf(judge) >= 0 && labels.indexOf(judge) < labels.indexOf(`reviews#${cycle}`), why)
    assert.deepEqual(labels.filter(l => WRITES.test(l)), [], `${why}: nothing asked over it`)
    const clear = await run(opts)
    assert.ok(clear.labels.includes(ask), `${bot}: asked once the reads are clear: ${clear.labels.join(', ')}`)
  }
})

test('a rate-limited Greptile is not waited for: the pass names it unreviewed, beside a CodeRabbit limit waited out', async () => {
  const limitedG = bot('greptile', { state: 'settled', kind: 'limited', evidence: ['review 9 on 0f1e2d3'], reason: 'paused notice on the head: Greptile did not review it' })
  const { result, labels } = await run({ args: { ...GT, maxCycles: 4 }, reviews: quiet([bot('coderabbit'), limitedG]) })
  assert.equal(result.pass, true, result.reason)
  assert.equal(result.cycles, 1)
  assert.deepEqual(gAsks(labels), [], 'nothing to ask a paused Greptile')
  assert.deepEqual(result.unreviewed.map(b => [b.bot, b.state, b.kind]), [['greptile', 'settled', 'limited']])
  let n = 0
  const both = await run({
    args: { ...GT, coderabbitTrigger: true, maxCycles: 1 }, napClock: true,
    reviewsPerCycle: () => quiet([++n < 3 ? limitedCr(at(20)) : bot('coderabbit'), limitedG]),
  })
  assert.equal(both.result.pass, true, both.result.reason)
  assert.deepEqual(requests(both.labels), ['crrequest#2'], 'CodeRabbit is still waited out')
  assert.deepEqual(both.result.unreviewed.map(b => b.bot), ['greptile'])
  for (const other of [absent('greptile', { reason: 'no check run' }), bot('greptile', { state: 'settled', kind: 'failed', evidence: ['run 1'], reason: 'check run failure' })]) {
    const { result: r } = await run({ args: { ...G, greptileTrigger: true, maxCycles: 1 }, gTrigger: { outcome: 'requested', detail: 'comment 9', commentId: 9 },
      reviews: quiet([bot('coderabbit'), other]) })
    assert.notEqual(r.pass, true, `${other.state}/${other.kind}: still required`)
  }
})

test('the requirement latches for the run: a head adopted without the switch is still waited on and blocks unreviewed', async () => {
  const YG = { ...G, maxCycles: 6, yieldAfterCycle: true }
  const reviewedG = quiet([bot('coderabbit'), bot('greptile')])
  // Latched even when Greptile already reviewed the head the switch first met.
  for (const reviews of [silentG(), reviewedG]) {
    const a = await run({ args: { ...YG, greptileTrigger: true }, reviews })
    assert.equal(a.result.state.greptileRequired, true)
    const b = await run({ args: { ...YG, state: a.result.state, adoptHead: ADOPT }, preflight: { head: ADOPT, prHead: HEAD }, clockOffset: 20, reviews: silentG() })
    assert.equal(b.result.state.expectedHead, ADOPT)
    assert.match(harvestCall(b.calls, 2).prompt, /--auto-run coderabbit,greptile`/)
    assert.equal(b.result.reason, 'yielded', 'the new head is waited on, not passed')
    assert.deepEqual(gAsks(b.labels), [], 'nothing asked without the switch')
    assert.equal(b.result.state.reviewClock.sha, ADOPT)
    assert.equal(b.result.state.greptileRequired, true)
    const c = await run({ args: { ...YG, state: b.result.state }, preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 31, reviews: silentG() })
    assert.equal(c.result.reason, 'greptile-unreviewed')
    const d = await run({ args: { ...YG, state: b.result.state }, preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 22, reviews: reviewedG })
    assert.equal(d.result.pass, true, d.result.reason)
  }
  // With the switch back, the new head is asked about once, its timing fresh.
  const a = await run({ args: { ...YG, greptileTrigger: true }, reviews: silentG() })
  const b = await run({ args: { ...YG, greptileTrigger: true, state: a.result.state }, clockOffset: 3, reviews: silentG() })
  assert.equal(b.result.state.reviewClock.greptileAt, at(3))
  const pushed = await run({ args: { ...YG, greptileTrigger: true, state: b.result.state, adoptHead: ADOPT }, preflight: { head: ADOPT, prHead: HEAD }, clockOffset: 5, reviews: silentG() })
  assert.deepEqual(pushed.result.state.reviewClock, { sha: ADOPT, eventAt: null, since: at(5) })
  const asked = await run({ args: { ...YG, greptileTrigger: true, state: pushed.result.state }, preflight: { head: ADOPT, prHead: ADOPT }, clockOffset: 7, reviews: silentG() })
  assert.deepEqual(gAsks(asked.labels), ['greptile#4'])
})

// #432: merge.py's --waive greptile lifts a greptile-unreviewed stop only when the state settles every finding of its last harvest.
const waivedLaunch = (result) => {
  const st = result.state
  const done = spawnSync('python3', ['-X', 'utf8', '-c', 'import json,sys; sys.path.insert(0, sys.argv[1]); import merge; out = json.loads(sys.stdin.read()); st = out["result"]["state"]; '
    + 'print(json.dumps(merge.launch(out, "w.output", st["digest"], {"branch": st["pin"]["prBranch"], "head": st["expectedHead"], "dirty": []}, merge.pr_identity(st["pin"]["prUrl"]), ["greptile"])[0]))',
  join(STATE_TRANSFER, '..')], { input: JSON.stringify({ agentCount: 1, totalTokens: 1, logs: [], result }), encoding: 'utf8' })
  assert.equal(done.status, 0, done.stderr)
  return JSON.parse(done.stdout)
}

test("merge.py's waiver refuses a greptile-unreviewed stop that cut short the settling of another bot's finding", async () => {
  const fingerprint = `coderabbit,greptile|coderabbit,greptile|${'0123456789abcdef'.repeat(2)}`
  const failed = { outcome: 'failed', detail: 'the head event time is unknown' }
  let n = 0
  const cut = await run({
    args: { ...GT, maxCycles: 5 }, minutesPerCycle: 3, gTrigger: failed,
    reviewsPerCycle: () => ({ ...silentG(), fingerprint, ...(++n > 1 ? { findings: [invalidFinding({ commentId: 4 })], replies: [{ commentId: 4, body: 'not a bug: x' }] } : {}) }),
  })
  assert.equal(cut.result.reason, 'greptile-unreviewed')
  assert.deepEqual([cut.result.state.debt, cut.result.state.answeredWith], [[], []], 'stopped before the finding was answered or owed')
  assert.deepEqual(waivedLaunch(cut.result), ["launch: stopped greptile-unreviewed with finding(s) 4#1 of its last harvest not settled in its state: the waiver covers the bot's review only"])
  n = 0
  const quietCut = await run({ args: { ...GT, maxCycles: 5 }, minutesPerCycle: 3, gTrigger: failed, reviewsPerCycle: () => ({ ...silentG(), fingerprint }) })
  assert.equal(quietCut.result.reason, 'greptile-unreviewed')
  assert.deepEqual(waivedLaunch(quietCut.result), [], 'nothing harvested, nothing to settle')
  // A second finding on a comment already answered, harvested in the cycle the request failed in, was never challenged or decided.
  n = 0
  const both = [invalidFinding({ commentId: 1 }), invalidFinding({ commentId: 1, line: 2 })]
  const sameComment = await run({
    args: { ...GT, autoPush: true, maxCycles: 5 }, minutesPerCycle: 3, gTrigger: failed,
    reviewsPerCycle: () => ({ ...silentG(), fingerprint, findings: ++n > 1 ? both : both.slice(0, 1), replies: [{ commentId: 1, body: 'not a bug: x' }] }),
  })
  assert.equal(sameComment.result.reason, 'greptile-unreviewed')
  assert.deepEqual(sameComment.result.state.decisions.map(([id]) => id), ['1#1'])
  assert.deepEqual(sameComment.result.state.answeredWith.map(([id, a]) => [id, a.digest]), [[1, 'd1']])
  assert.deepEqual(sameComment.labels.filter(l => l.startsWith('challenge')), ['challenge#1'])
  assert.deepEqual(waivedLaunch(sameComment.result), ["launch: stopped greptile-unreviewed with finding(s) 1#2 of its last harvest not settled in its state: the waiver covers the bot's review only"])
  // The stop after a settled cycle: the refutation posted, recorded in answeredWith, so the waiver lifts it.
  const settled = await run({
    args: { ...GT, autoPush: true, maxCycles: 8 }, minutesPerCycle: 2,
    reviews: { ...silentG(), fingerprint, findings: [invalidFinding({ commentId: 4 })], replies: [{ commentId: 4, body: 'not a bug: x' }] },
  })
  assert.equal(settled.result.reason, 'greptile-unreviewed')
  assert.deepEqual(settled.result.state.answeredWith.map(([id, a]) => [id, a.digest]), [[4, 'd4']])
  assert.deepEqual(waivedLaunch(settled.result), [])
})
