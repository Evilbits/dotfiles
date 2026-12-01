// Shared logic for the PreToolUse guards (bash-guard.mjs, post-guard.mjs).
// Rules that are purely mechanical live here instead of in CLAUDE.md or
// memory, so they hold every time and cost no context.
//
// evaluateBash(command, cwd)   -> { decision: 'deny' | 'ask', reason } | null
// evaluateMcp(toolName, input) -> { decision: 'deny', reason } | null
import { readFileSync } from 'node:fs';
import { isAbsolute, resolve } from 'node:path';
import { homedir } from 'node:os';

// ---------------------------------------------------------------------------
// Checks on text that leaves the session (MR descriptions, notes, Jira, Slack)
// ---------------------------------------------------------------------------

// Uppercase key shapes that are standards or versions, never Jira projects.
const NOT_JIRA = new Set(
  'UTF SHA ISO AES RFC ES HTTP TLS SSL COVID CVE GHSA GPT WCAG RSA MD IPV ECMA NIST PKCS FIPS HL ICD CPT ARM X86 PEP ASCII ANSI IEEE OWASP LLM CWE'.split(
    ' ',
  ),
);
const JIRA_KEY_RE = /(?<![\w/.-])([A-Z][A-Z0-9]{1,9})-(\d+)(?![\w/-])/g;
const MR_REF_RE = /!(\d+)\b/g;
const TAILNET_RE = /\b(?:[\w-]+\.)+ts\.net\b/gi;
const ATTRIBUTION_RES = [
  [/^[ \t>]*co-authored-by:/im, 'a `Co-Authored-By:` line'],
  [/generated with \[?claude[ -]?code/i, 'a "Generated with Claude Code" line'],
];

const uniq = (xs) => [...new Set(xs)];

/** Problems that make text unfit to commit or post: attribution lines. */
export function attributionProblems(text) {
  return ATTRIBUTION_RES.filter(([re]) => re.test(text)).map(([, what]) => `remove ${what}`);
}

/**
 * Drops every reference that is properly linked, so what is left are the bare
 * ones. A key or MR inside link text counts as linked only when the link's URL
 * points at that same key (/browse/KEY) or MR (merge_requests/NNN).
 */
function stripLinkedReferences(text) {
  const keepUnlinked = (label, url) => {
    let rest = label.replace(JIRA_KEY_RE, (m, p, n) =>
      new RegExp(`/browse/${p}-${n}(?!\\d)`, 'i').test(url) ? ' ' : m,
    );
    rest = rest.replace(MR_REF_RE, (m, n) =>
      new RegExp(`merge_requests/${n}(?!\\d)`).test(url) ? ' ' : m,
    );
    return ` ${rest} `;
  };
  return (
    text
      .replace(/```[\s\S]*?(```|$)|~~~[\s\S]*?(~~~|$)/g, ' ')
      .replace(/\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)/g, (_, label, url) =>
        keepUnlinked(label, url),
      )
      .replace(/<a\s[^>]*href=["']([^"']+)["'][^>]*>([\s\S]*?)<\/a>/gi, (_, url, label) =>
        keepUnlinked(label, url),
      )
      .replace(/<(https?:\/\/[^|>\s]+)\|([^>]*)>/g, (_, url, label) => keepUnlinked(label, url))
      .replace(/https?:\/\/[^\s)>\]"'`]+/g, ' ')
      .replace(/`[^`\n]*`/g, ' ')
  );
}

/** Every problem in a posted body: bare Jira keys, bare MR refs, tailnet URLs, attribution. */
export function postBodyProblems(text) {
  if (typeof text !== 'string' || !text) return [];
  const problems = [];
  const tailnet = uniq(text.match(TAILNET_RE) ?? []);
  if (tailnet.length)
    problems.push(
      `remove the tailnet URL(s) (${tailnet.join(', ')}): they point at Rasmus's machine`,
    );
  const rest = stripLinkedReferences(text);
  const keys = uniq(
    [...rest.matchAll(JIRA_KEY_RE)].filter(([, p]) => !NOT_JIRA.has(p)).map(([m]) => m),
  );
  if (keys.length)
    problems.push(
      `link the bare Jira key(s) ${keys.join(', ')} as [${keys[0]}](https://doxyme.atlassian.net/browse/${keys[0]})`,
    );
  const mrs = uniq([...rest.matchAll(MR_REF_RE)].map(([m]) => m));
  if (mrs.length)
    problems.push(
      `link the bare MR reference(s) ${mrs.join(', ')} as [${mrs[0]}](https://gitlab.com/<group>/<project>/-/merge_requests/${mrs[0].slice(1)})`,
    );
  return problems.concat(attributionProblems(text));
}

/** Titles and summaries carry plain keys by convention, so only tailnet URLs and double drafts. */
export function postTitleProblems(text) {
  if (typeof text !== 'string' || !text) return [];
  const problems = [];
  const tailnet = uniq(text.match(TAILNET_RE) ?? []);
  if (tailnet.length) problems.push(`remove the tailnet URL(s) (${tailnet.join(', ')}) from the title`);
  if (/^\s*draft:\s*draft:/i.test(text)) problems.push('the title says "Draft: Draft:"');
  return problems;
}

// ---------------------------------------------------------------------------
// Shell parsing: enough of bash to read flags, quoted values, $(cat file),
// heredocs and simple variables. It never throws on odd input.
// ---------------------------------------------------------------------------

const HEREDOC_RE = /(?<!<)<<(-?)[ \t]*(['"]?)([A-Za-z_][\w-]*)\2/g;

/** Replaces each heredoc with a placeholder word and returns the bodies. */
export function extractHeredocs(cmd) {
  const bodies = [];
  const lines = cmd.split('\n');
  const out = [];
  let li = 0;
  while (li < lines.length) {
    const pending = [];
    out.push(
      lines[li].replace(HEREDOC_RE, (_, dash, __, delim) => {
        pending.push({ idx: bodies.length, dash, delim });
        bodies.push('');
        return ` __HEREDOC_${bodies.length - 1}__ `;
      }),
    );
    li++;
    for (const p of pending) {
      const body = [];
      while (li < lines.length) {
        const line = lines[li++];
        if ((p.dash ? line.replace(/^\t+/, '') : line).trimEnd() === p.delim) break;
        body.push(line);
      }
      bodies[p.idx] = body.join('\n');
    }
  }
  return { command: out.join('\n'), bodies };
}

/** Splits a command into segments (at ; && || | & newline) of words made of parts. */
export function tokenize(cmd) {
  const segments = [];
  let words = [];
  let cur = null;
  const push = (part) => {
    cur ??= { parts: [] };
    cur.parts.push(part);
  };
  const lit = (v) => push({ t: 'lit', v });
  const endWord = () => {
    if (cur) words.push(cur);
    cur = null;
  };
  const endSeg = () => {
    endWord();
    if (words.length) segments.push(words);
    words = [];
  };
  const n = cmd.length;
  const readSubst = (start, close = ')') => {
    let depth = 1;
    let j = start;
    let q = null;
    while (j < n && depth) {
      const c = cmd[j];
      if (q) {
        if (c === '\\' && q === '"') j++;
        else if (c === q) q = null;
      } else if (close === '`') {
        if (c === '\\') j++;
        else if (c === '`') depth = 0;
      } else if (c === "'" || c === '"') q = c;
      else if (c === '\\') j++;
      else if (c === '(') depth++;
      else if (c === ')') depth--;
      j++;
    }
    return { inner: cmd.slice(start, depth ? j : j - 1), end: j };
  };
  const readVar = (i) => {
    if (cmd[i + 1] === '{') {
      const j = cmd.indexOf('}', i + 2);
      if (j > 0) return { name: cmd.slice(i + 2, j).replace(/[:#%/].*$/, ''), end: j + 1 };
    }
    const m = /^[A-Za-z_]\w*/.exec(cmd.slice(i + 1));
    return m ? { name: m[0], end: i + 1 + m[0].length } : null;
  };

  let i = 0;
  while (i < n) {
    const c = cmd[i];
    if (c === '\\') {
      if (cmd[i + 1] !== '\n') lit(cmd[i + 1] ?? '');
      i += 2;
    } else if (c === "'") {
      const j = cmd.indexOf("'", i + 1);
      const end = j < 0 ? n : j;
      lit(cmd.slice(i + 1, end));
      i = end + 1;
    } else if (c === '$' && cmd[i + 1] === "'") {
      let j = i + 2;
      let buf = '';
      const esc = { n: '\n', t: '\t', r: '\r', '\\': '\\', "'": "'", '"': '"' };
      while (j < n && cmd[j] !== "'") {
        if (cmd[j] === '\\' && j + 1 < n) {
          buf += esc[cmd[j + 1]] ?? `\\${cmd[j + 1]}`;
          j += 2;
        } else buf += cmd[j++];
      }
      lit(buf);
      i = j + 1;
    } else if (c === '"') {
      i++;
      let buf = '';
      const flush = () => {
        if (buf) lit(buf);
        buf = '';
      };
      cur ??= { parts: [] };
      while (i < n && cmd[i] !== '"') {
        const d = cmd[i];
        if (d === '\\' && i + 1 < n && '"\\$`\n'.includes(cmd[i + 1])) {
          if (cmd[i + 1] !== '\n') buf += cmd[i + 1];
          i += 2;
        } else if (d === '$' && cmd[i + 1] === '(') {
          flush();
          const s = readSubst(i + 2);
          push({ t: 'sub', v: s.inner });
          i = s.end;
        } else if (d === '`') {
          flush();
          const s = readSubst(i + 1, '`');
          push({ t: 'sub', v: s.inner });
          i = s.end;
        } else if (d === '$' && readVar(i)) {
          flush();
          const v = readVar(i);
          push({ t: 'var', v: v.name });
          i = v.end;
        } else buf += cmd[i++];
      }
      flush();
      i++;
    } else if (c === '$' && cmd[i + 1] === '(') {
      const s = readSubst(i + 2);
      push({ t: 'sub', v: s.inner });
      i = s.end;
    } else if (c === '`') {
      const s = readSubst(i + 1, '`');
      push({ t: 'sub', v: s.inner });
      i = s.end;
    } else if (c === '$' && readVar(i)) {
      const v = readVar(i);
      push({ t: 'var', v: v.name });
      i = v.end;
    } else if (c === '#' && !cur) {
      const j = cmd.indexOf('\n', i);
      i = j < 0 ? n : j;
    } else if (c === ' ' || c === '\t') {
      endWord();
      i++;
    } else if (c === '\n' || c === ';') {
      endSeg();
      i++;
    } else if ((c === '&' || c === '|') && !/[<>]/.test(cmd[i - 1] ?? '') && cmd[i + 1] !== '>') {
      endSeg();
      i += cmd[i + 1] === c || (c === '|' && cmd[i + 1] === '&') ? 2 : 1;
    } else {
      lit(c);
      i++;
    }
  }
  endSeg();
  return segments;
}

const expandHome = (p) => (p.startsWith('~/') ? resolve(homedir(), p.slice(2)) : p);

function readFileSafe(path, cwd) {
  try {
    const p = expandHome(path);
    return readFileSync(isAbsolute(p) ? p : resolve(cwd || process.cwd(), p), 'utf8');
  } catch {
    return null;
  }
}

const unquote = (s) => s.replace(/^(['"])(.*)\1$/s, '$2');

function resolveSubst(inner, ctx) {
  const h = /__HEREDOC_(\d+)__/.exec(inner);
  if (h) return ctx.heredocs[Number(h[1])] ?? null;
  const m = /^\s*(?:cat\s+|<\s*)(\S+)\s*$/.exec(inner);
  return m ? readFileSafe(unquote(m[1]), ctx.cwd) : null;
}

function resolveWord(word, ctx) {
  let text = '';
  for (const p of word.parts) {
    if (p.t === 'lit') text += p.v;
    else if (p.t === 'var') text += ctx.vars.get(p.v) ?? '';
    else text += resolveSubst(p.v, ctx) ?? '';
  }
  return text;
}

const WRAPPERS = new Set(['command', 'env', 'sudo', 'time', 'nohup', 'exec', 'builtin']);
const ASSIGN_RE = /^[A-Za-z_]\w*=/;

/** Resolves segments into { argv, env, stdin, raw } with variables carried across segments. */
export function parseCommand(command, cwd) {
  const { command: flat, bodies } = extractHeredocs(command);
  const ctx = { cwd, heredocs: bodies, vars: new Map() };
  const parsed = [];
  for (const words of tokenize(flat)) {
    let argv = words.map((w) => resolveWord(w, ctx));
    let stdin = null;
    const kept = [];
    for (let k = 0; k < argv.length; k++) {
      const a = argv[k];
      const h = /^__HEREDOC_(\d+)__$/.exec(a);
      if (h) stdin = bodies[Number(h[1])];
      else if (a === '<<<') stdin = argv[++k] ?? '';
      else if (a.startsWith('<<<')) stdin = a.slice(3);
      else if (a === '<') stdin = readFileSafe(argv[++k] ?? '', cwd);
      else if (/^<[^<(]/.test(a)) stdin = readFileSafe(a.slice(1), cwd);
      else if (/^\d*(>>?|&>|>&)$/.test(a)) k++;
      else if (/^\d*(>>?|&>|>&)\S/.test(a)) continue;
      else kept.push(a);
    }
    argv = kept;
    const env = new Map();
    while (argv.length && (ASSIGN_RE.test(argv[0]) || WRAPPERS.has(argv[0]) || argv[0] === 'export')) {
      const a = argv.shift();
      if (ASSIGN_RE.test(a)) env.set(a.slice(0, a.indexOf('=')), a.slice(a.indexOf('=') + 1));
    }
    if (!argv.length) for (const [k, v] of env) ctx.vars.set(k, v);
    parsed.push({ argv, env, stdin });
  }
  return { segments: parsed, heredocs: bodies };
}

// ---------------------------------------------------------------------------
// Bash rules
// ---------------------------------------------------------------------------

/** Values of a flag given as `--long v`, `--long=v`, `-s v` or `-sv`. */
function optValues(args, longs, shorts = []) {
  const vals = [];
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    for (const l of longs) {
      if (a === l) vals.push(args[++i] ?? '');
      else if (a.startsWith(`${l}=`)) vals.push(a.slice(l.length + 1));
    }
    for (const s of shorts) {
      if (a === `-${s}`) vals.push(args[++i] ?? '');
      else if (a.startsWith(`-${s}`) && !a.startsWith('--') && a.length > 2) vals.push(a.slice(2));
    }
  }
  return vals;
}

const hasFlag = (args, ...flags) => args.some((a) => flags.includes(a));

/** Splits `git [global opts] <sub> <args>`, collecting `-c` config values. */
function gitParts(argv) {
  const config = [];
  let i = 1;
  while (i < argv.length && argv[i].startsWith('-')) {
    const a = argv[i];
    if (a === '-c') config.push(argv[++i] ?? '');
    else if (a === '-C' || a === '--git-dir' || a === '--work-tree' || a === '--namespace') i++;
    else if (a.startsWith('-c')) config.push(a.slice(2));
    i++;
  }
  return { config, sub: argv[i], args: argv.slice(i + 1) };
}

const COMMIT_VALUE_LONGS = new Set([
  '--author',
  '--date',
  '--reuse-message',
  '--reedit-message',
  '--fixup',
  '--squash',
  '--cleanup',
  '--template',
  '--pathspec-from-file',
]);

function gitCommitProblems(args, seg, heredocs, cwd) {
  const deny = [];
  const messages = [];
  const readMsg = (f) =>
    f === '-' ? (seg.stdin ?? heredocs.join('\n')) : (readFileSafe(f, cwd) ?? '');
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === '--') break;
    if (a.startsWith('--')) {
      const eq = a.indexOf('=');
      const name = eq < 0 ? a : a.slice(0, eq);
      const val = eq < 0 ? undefined : a.slice(eq + 1);
      if (name === '--all') deny.push('Never `git commit -a`/`--all`. Stage by file or hunk.');
      else if (name === '--no-verify')
        deny.push('Never bypass git hooks (--no-verify / -n). Let pre-commit run.');
      else if (name === '--message') messages.push(val ?? args[++i] ?? '');
      else if (name === '--file') messages.push(readMsg(val ?? args[++i] ?? ''));
      else if (name === '--trailer') messages.push(`\n${val ?? args[++i] ?? ''}`);
      else if (COMMIT_VALUE_LONGS.has(name) && val === undefined) i++;
      continue;
    }
    if (!a.startsWith('-') || a.length < 2) continue;
    for (let k = 1; k < a.length; k++) {
      const ch = a[k];
      if (ch === 'a') deny.push('Never `git commit -a`/`--all`. Stage by file or hunk.');
      if (ch === 'n') deny.push('Never bypass git hooks (--no-verify / -n). Let pre-commit run.');
      if ('mFCct'.includes(ch)) {
        const v = a.slice(k + 1) || args[++i] || '';
        if (ch === 'm') messages.push(v);
        if (ch === 'F') messages.push(readMsg(v));
        break;
      }
      if (ch === 'S' || ch === 'u') break;
    }
  }
  const attribution = attributionProblems(messages.join('\n'));
  if (attribution.length)
    deny.push(`Commit message: ${attribution.join('; ')}. Commits carry no AI attribution.`);
  return deny;
}

function gitProblems(seg, heredocs, cwd) {
  const { config, sub, args } = gitParts(seg.argv);
  const deny = [];
  if (config.some((c) => /^core\.hookspath=/i.test(c)) || /^(0|false)$/i.test(seg.env.get('HUSKY') ?? ''))
    deny.push('Never bypass git hooks (core.hooksPath / HUSKY=0). Let pre-commit run.');
  if (sub === 'add') {
    const all = args.some(
      (a) =>
        a === '.' ||
        a === './' ||
        a === ':/' ||
        a === '--all' ||
        (/^-[a-zA-Z]+$/.test(a) && a.includes('A')),
    );
    if (all) deny.push('Never `git add .`/`-A`/`--all`. Stage by file or hunk.');
  } else if (sub === 'commit') {
    deny.push(...gitCommitProblems(args, seg, heredocs, cwd));
  } else if (['push', 'merge', 'rebase', 'am', 'cherry-pick', 'revert', 'pull'].includes(sub)) {
    if (args.includes('--no-verify'))
      deny.push('Never bypass git hooks (--no-verify). Let pre-commit run.');
  }
  return deny;
}

const GLAB_API_VALUE_FLAGS = new Set([
  '-X',
  '--method',
  '-f',
  '--raw-field',
  '-F',
  '--field',
  '-H',
  '--header',
  '--input',
  '--hostname',
  '-q',
  '--jq',
  '-t',
  '--template',
  '--cache',
]);

/** Returns { post: bool, problems: [] } for a glab invocation. */
function glabProblems(seg, cwd) {
  const argv = seg.argv;
  const problems = [];
  const deny = [];
  let post = false;
  const mr = argv.indexOf('mr');
  const api = argv.indexOf('api');
  if (mr > 0 && mr < 3) {
    const sub = argv[mr + 1];
    const args = argv.slice(mr + 2);
    if (['create', 'new', 'update'].includes(sub)) {
      post = true;
      const titles = optValues(args, ['--title'], ['t']);
      if (
        hasFlag(args, '--draft', '--wip') &&
        titles.some((t) => /^\s*(draft|wip)\s*:|^\s*\[(draft|wip)\]/i.test(t))
      )
        deny.push(
          'Make the MR a draft one way: keep `--draft` and drop the "Draft:" prefix from the title.',
        );
      if (sub === 'update' && hasFlag(args, '--ready', '-r'))
        deny.push('Marking an MR ready is Rasmus\'s call alone. Tell him the flag is his to flip.');
      for (const t of titles) problems.push(...postTitleProblems(t));
      for (const d of optValues(args, ['--description'], ['d']))
        if (d !== '-') problems.push(...postBodyProblems(d));
    } else if (['note', 'comment'].includes(sub)) {
      post = true;
      for (const m of optValues(args, ['--message'], ['m'])) problems.push(...postBodyProblems(m));
    }
  } else if (api > 0 && api < 3) {
    const args = argv.slice(api + 1);
    let endpoint = '';
    for (let i = 0; i < args.length; i++) {
      if (GLAB_API_VALUE_FLAGS.has(args[i])) i++;
      else if (!args[i].startsWith('-')) {
        endpoint = args[i];
        break;
      }
    }
    const method = (optValues(args, ['--method'], ['X'])[0] ?? '').toUpperCase();
    const fields = [
      ...optValues(args, ['--raw-field'], ['f']).map((f) => [f, false]),
      ...optValues(args, ['--field'], ['F']).map((f) => [f, true]),
    ];
    const inputs = optValues(args, ['--input']);
    const writes = method ? ['POST', 'PUT', 'PATCH'].includes(method) : fields.length + inputs.length > 0;
    if (writes && /(notes|discussions|merge_requests|issues)\b/.test(endpoint)) {
      post = true;
      const check = (key, value) => {
        if (['body', 'description', 'note', 'message'].includes(key))
          problems.push(...postBodyProblems(value));
        else if (key === 'title') problems.push(...postTitleProblems(value));
      };
      for (const [f, typed] of fields) {
        const eq = f.indexOf('=');
        if (eq < 0) continue;
        let value = f.slice(eq + 1);
        if (typed && value.startsWith('@'))
          value = value === '@-' ? (seg.stdin ?? '') : (readFileSafe(value.slice(1), cwd) ?? '');
        check(f.slice(0, eq), value);
      }
      for (const inp of inputs) {
        const raw = inp === '-' ? seg.stdin : readFileSafe(inp, cwd);
        try {
          const json = JSON.parse(raw ?? '');
          for (const [k, v] of Object.entries(json ?? {})) if (typeof v === 'string') check(k, v);
        } catch {
          // Not JSON: nothing to read fields from.
        }
      }
    }
  }
  if (problems.length)
    deny.push(`Text being posted needs fixing: ${uniq(problems).join('; ')}.`);
  return { post, deny };
}

// Match at start of command or after a shell separator so `pnpm nx` and
// `NX_DAEMON=false pnpm nx` stay allowed while `npx nx` / bare `nx` are not.
const atCmdStart = (word) =>
  new RegExp(`(^|[;&|]\\s*|\\$\\(\\s*)(\\w+=\\S*\\s+)*${word}(\\s|$)`);

const DENY_RE = [
  [atCmdStart('npx\\s+nx'), 'Use `NX_DAEMON=false pnpm nx ...`, never `npx nx` (wrong version).'],
  [atCmdStart('nx'), 'Use `NX_DAEMON=false pnpm nx ...`, never bare `nx`.'],
  [
    /\bnx\b[^;&|\n]*\s--test(PathPatterns?|File)\b/,
    'Pass the spec path after the target (`pnpm nx run <project>:test <path> --watch=false`); `--testPathPattern`/`--testFile` do not filter.',
  ],
];

const ASK_RE = [
  [/\bgit\s+push\b[^;&|]*(\s--force(-with-lease)?\b|\s-f\b)/, 'Force push rewrites remote history.'],
  [/\bgit\s+reset\s+--hard\b/, '`git reset --hard` discards work.'],
  [/\bgit\s+rebase\b/, 'Rebase rewrites history. Only when asked this turn.'],
  [/\bgit\s+commit\b[^;&|]*--amend\b/, 'Amend rewrites history. Only when asked this turn.'],
  [/\bgit\s+branch\s+(-D|--delete\s+--force)\b/, 'Force-deleting a branch.'],
  [/\brm\s+-[a-zA-Z]*(rf|fr)\b/, 'Recursive force delete.'],
  [/\bgit\s+(checkout|restore)\s+(--\s+)?\.(\s|$)/, 'Discards all working-tree changes.'],
];

// Used only if the parser itself fails, so the old guarantees still hold.
const FALLBACK_DENY_RE = [
  [/\bgit\b[^;&|\n]*\s--no-verify\b/, 'Never bypass git hooks (--no-verify). Let pre-commit run.'],
  [/\bgit\s+add\s+(\.|-A|--all)(\s|$)/, 'Never `git add .`/-A. Stage by file or hunk.'],
];

function bashDenials(command, cwd, depth = 0) {
  const { segments, heredocs } = parseCommand(command, cwd);
  const deny = [];
  let posts = false;
  for (const seg of segments) {
    const cmd = (seg.argv[0] ?? '').replace(/^.*\//, '');
    if (cmd === 'git') deny.push(...gitProblems(seg, heredocs, cwd));
    else if (cmd === 'glab') {
      const r = glabProblems(seg, cwd);
      posts ||= r.post;
      deny.push(...r.deny);
    } else if (['bash', 'sh', 'zsh'].includes(cmd) && depth < 2) {
      const c = seg.argv.indexOf('-c');
      if (c > 0 && seg.argv[c + 1]) deny.push(...bashDenials(seg.argv[c + 1], cwd, depth + 1));
    }
  }
  if (posts && /\bpbpaste\b/.test(command))
    deny.push('Build the post body from a file written in this command, never from `pbpaste`.');
  return uniq(deny);
}

export function evaluateBash(command, cwd) {
  if (typeof command !== 'string' || !command) return null;
  for (const [re, reason] of DENY_RE) if (re.test(command)) return { decision: 'deny', reason };
  let deny;
  try {
    deny = bashDenials(command, cwd);
  } catch {
    deny = FALLBACK_DENY_RE.filter(([re]) => re.test(command)).map(([, r]) => r);
  }
  if (deny.length) return { decision: 'deny', reason: deny.join(' ') };
  for (const [re, reason] of ASK_RE) if (re.test(command)) return { decision: 'ask', reason };
  return null;
}

// ---------------------------------------------------------------------------
// MCP posting tools
// ---------------------------------------------------------------------------

/** All text in a value; ADF text nodes with a link mark come back as markdown links. */
function strings(value) {
  if (typeof value === 'string') return [value];
  if (Array.isArray(value)) return value.flatMap(strings);
  if (value && typeof value === 'object') {
    if (value.type === 'text' && typeof value.text === 'string') {
      const href = value.marks?.find((m) => m?.type === 'link')?.attrs?.href;
      return [href ? `[${value.text}](${href})` : value.text];
    }
    if (value.type === 'doc' || Array.isArray(value.content)) return [strings(value.content).join(' ')];
    return Object.values(value).flatMap(strings);
  }
  return [];
}

const GITLAB = '^mcp__(?:gitLab|claude_ai_Gitlab)__';
const ATLASSIAN = '^mcp__(?:atlassian|claude_ai_Atlassian\\w*)__';

const MCP_RULES = [
  { re: new RegExp(`${GITLAB}save_note$`), body: (i) => [i.body] },
  {
    re: new RegExp(`${GITLAB}save_merge_request$`),
    body: (i) => [i.description],
    title: (i) => [i.title],
  },
  {
    re: new RegExp(`${GITLAB}save_merge_request_review$`),
    body: (i) => [i.body, i.summary, i.verdict, ...(i.comments ?? []).map((c) => c?.body)],
    deny: (i) =>
      i.method === 'submit_review'
        ? 'submit_review posts plain notes and records no review. Post through glab draft_notes + bulk_publish with reviewer_state.'
        : null,
  },
  {
    re: new RegExp(`${ATLASSIAN}createJiraIssue$`),
    body: (i) => [i.description],
    title: (i) => [i.summary],
  },
  {
    re: new RegExp(`${ATLASSIAN}editJiraIssue$`),
    body: (i) => [i.description, i.fields?.description, i.fields?.environment],
    title: (i) => [i.summary, i.fields?.summary],
  },
  {
    re: new RegExp(`${ATLASSIAN}(?:addCommentToJiraIssue|addOrEditJiraIssueComment)$`),
    body: (i) => [i.commentBody, i.body, i.comment],
  },
  {
    re: /^mcp__claude_ai_Slack__slack_(?:send_message|schedule_message|send_message_draft)$/,
    body: (i) => [i.message, i.text],
  },
];

export function evaluateMcp(toolName, input) {
  const rule = MCP_RULES.find((r) => r.re.test(toolName ?? ''));
  if (!rule || !input || typeof input !== 'object') return null;
  const hard = rule.deny?.(input);
  if (hard) return { decision: 'deny', reason: hard };
  const problems = [
    ...(rule.body?.(input) ?? []).flatMap(strings).flatMap(postBodyProblems),
    ...(rule.title?.(input) ?? []).flatMap(strings).flatMap(postTitleProblems),
  ];
  if (!problems.length) return null;
  return { decision: 'deny', reason: `Text being posted needs fixing: ${uniq(problems).join('; ')}.` };
}

// ---------------------------------------------------------------------------
// Hook plumbing
// ---------------------------------------------------------------------------

export function runHook(evaluate, tag) {
  let raw = '';
  process.stdin.setEncoding('utf8');
  process.stdin.on('data', (c) => (raw += c));
  process.stdin.on('end', () => {
    let input;
    try {
      input = JSON.parse(raw);
    } catch {
      process.exit(0);
    }
    const verdict = evaluate(input);
    if (verdict)
      process.stdout.write(
        JSON.stringify({
          hookSpecificOutput: {
            hookEventName: 'PreToolUse',
            permissionDecision: verdict.decision,
            permissionDecisionReason: `[${tag}] ${verdict.reason}`,
          },
        }),
      );
    process.exit(0);
  });
}
