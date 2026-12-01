// Feeds sample PreToolUse input to bash-guard.mjs and post-guard.mjs.
// Run: node --test ~/.claude/hooks/tests/
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const hooks = join(dirname(fileURLToPath(import.meta.url)), '..');
const dir = mkdtempSync(join(tmpdir(), 'guard-test-'));
const file = (name, content) => {
  writeFileSync(join(dir, name), content);
  return name;
};

function run(script, input) {
  const r = spawnSync('node', [join(hooks, script)], { input: JSON.stringify(input), encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout ? JSON.parse(r.stdout).hookSpecificOutput : null;
}
const bash = (command) => run('bash-guard.mjs', { tool_name: 'Bash', tool_input: { command }, cwd: dir });
const mcp = (tool_name, tool_input) => run('post-guard.mjs', { tool_name, tool_input, cwd: dir });

const denied = (out, re) => {
  assert.equal(out?.permissionDecision, 'deny', `expected deny, got ${JSON.stringify(out)}`);
  if (re) assert.match(out.permissionDecisionReason, re);
};
const allowed = (out) => assert.equal(out, null, `expected allow, got ${JSON.stringify(out)}`);

const DESC_OK =
  'Fixes [PROD-1234](https://doxyme.atlassian.net/browse/PROD-1234). Follows [!19570](https://gitlab.com/doxyme/code/doxyme-core/-/merge_requests/19570).';

test('git add: whole-tree staging is denied', () => {
  for (const c of [
    'git add .',
    'git add -A',
    'git add --all',
    'git add -Av',
    'git -C ~/dev/x add .',
    'cd /tmp && git add . && git commit -m "x"',
    'bash -c "git add -A"',
  ])
    denied(bash(c), /Stage by file/);
});

test('git add: paths and hunks are allowed', () => {
  for (const c of ['git add src/a.ts', 'git add -p src/a.ts', 'git add ./src', 'git add .gitignore', 'git add -u src'])
    allowed(bash(c));
});

test('git commit -a / --all is denied', () => {
  for (const c of ['git commit -a -m "x"', 'git commit -am "x"', 'git commit --all -m x', 'git commit -qam x'])
    denied(bash(c), /commit -a/);
});

test('git commit with an "a" inside the message is allowed', () => {
  allowed(bash('git commit -m "-a and --all are banned"'));
  allowed(bash('git commit -m "Add a guard"'));
});

test('hook bypass is denied', () => {
  for (const c of [
    'git commit --no-verify -m x',
    'git commit -nm x',
    'git push --no-verify origin x',
    'git -c core.hooksPath=/dev/null commit -m x',
    'HUSKY=0 git commit -m x',
  ])
    denied(bash(c), /bypass git hooks/);
});

test('--no-verify outside git is not a bypass', () => {
  allowed(bash('grep -rn -- "--no-verify" ~/notes'));
  allowed(bash('echo "never use --no-verify"'));
});

test('commit message attribution is denied: -m, heredoc, -F file, -F - heredoc, --trailer', () => {
  denied(bash('git commit -m "feat: x" -m "Co-Authored-By: Claude <noreply@anthropic.com>"'), /Co-Authored-By/);
  denied(
    bash(`git commit -m "$(cat <<'EOF'
fix: NOJIRA - Thing

Body.

Co-Authored-By: Claude Opus <noreply@anthropic.com>
EOF
)"`),
    /Co-Authored-By/,
  );
  const f = file('msg.txt', 'chore: x\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n');
  denied(bash(`git commit -F ${f}`), /Generated with Claude Code/);
  denied(bash(`git commit -F - <<EOF\nx\n\nco-authored-by: Bot <b@x>\nEOF`), /Co-Authored-By/);
  denied(bash(`cat <<EOF | git commit -F -\nx\n\nCo-Authored-By: Bot <b@x>\nEOF`), /Co-Authored-By/);
  denied(bash('git commit -m x --trailer "Co-authored-by: Bot <b@x>"'), /Co-Authored-By/);
});

test('clean commit messages are allowed', () => {
  allowed(bash('git commit -m "feat(auth): PROD-1234 - Add OAuth2 login"'));
  allowed(
    bash(`git commit -m "$(cat <<'EOF'
fix: NOJIRA - Thing

Mentions co-authors in prose, which is fine.
EOF
)"`),
  );
});

test('glab: --draft plus a Draft: title is denied', () => {
  denied(bash('glab mr create --draft --title "Draft: feat: PROD-1 - x" -d "y"'), /draft one way/);
  denied(bash('glab mr update 12 --draft -t "Draft: x"'), /draft one way/);
});

test('glab: one draft marker is allowed', () => {
  allowed(bash('glab mr create --draft --title "feat: PROD-1 - x" --description "No refs."'));
  allowed(bash('glab mr update 12 --title "Draft: x"'));
});

test('glab: marking an MR ready is denied', () => {
  denied(bash('glab mr update 12 --ready'), /call alone/);
});

test('glab: bare references in descriptions and notes are denied', () => {
  denied(bash('glab mr create --draft -t "feat: PROD-1 - x" -d "Fixes PROD-1234."'), /bare Jira key.*PROD-1234/);
  denied(bash('glab mr note 12 -m "Blocked by !19570"'), /bare MR reference.*!19570/);
  denied(bash('glab mr note 12 --message="See SEC-3180"'), /SEC-3180/);
  denied(
    bash(`glab mr update 12 --description "$(cat <<'EOF'
## Description of change

Part of PROD-1234.
EOF
)"`),
    /PROD-1234/,
  );
  const f = file('desc.md', 'Blocked by !123');
  denied(bash(`glab mr update 12 -d "$(cat ${f})"`), /!123/);
  denied(bash(`BODY=$(cat ${f}); glab mr note 12 -m "$BODY"`), /!123/);
});

test('glab: linked references and code are allowed', () => {
  allowed(bash(`glab mr create --draft -t "feat: PROD-1 - x" -d "${DESC_OK}"`));
  allowed(bash('glab mr note 12 -m "See https://doxyme.atlassian.net/browse/PROD-1234 and https://gitlab.com/a/b/-/merge_requests/5"'));
  allowed(bash('glab mr note 12 -m "Run \\`git checkout PROD-1234-fix\\` and keep UTF-8, SHA-256."'));
  allowed(bash('glab mr note 12 -m "Branch prod-1234-fix, file PROD-1234-notes.md"'));
});

test('glab: a key linked to the wrong ticket is still bare', () => {
  denied(bash('glab mr note 12 -m "[PROD-1](https://doxyme.atlassian.net/browse/PROD-2)"'), /PROD-1\b/);
  denied(bash('glab mr note 12 -m "[PROD-1 design](https://doxyme.atlassian.net/wiki/x)"'), /PROD-1/);
});

test('glab: tailnet URLs and attribution are denied in posts', () => {
  denied(bash('glab mr note 12 -m "Try https://rasmuss-macbook-pro.dropbear-barbel.ts.net:4200/x"'), /tailnet/);
  denied(bash('glab mr create --draft -t "x on host.ts.net" -d "y"'), /tailnet/);
  denied(bash('glab mr create --draft -t "x" -d "Body\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"'), /Generated with/);
});

test('glab api: body fields, @files and --input JSON are checked', () => {
  denied(bash('glab api -X POST projects/1/merge_requests/2/notes -f body="Fixes PROD-9"'), /PROD-9/);
  const f = file('note.md', 'See !44');
  denied(bash(`glab api projects/1/merge_requests/2/draft_notes -F body=@${f}`), /!44/);
  const j = file('body.json', JSON.stringify({ body: 'host.ts.net link' }));
  denied(bash(`glab api --method PUT projects/1/merge_requests/2/notes/3 --input ${j}`), /tailnet/);
  allowed(bash('glab api projects/1/merge_requests/2/notes'));
  allowed(bash(`glab api -X POST projects/1/merge_requests/2/notes -f body="${DESC_OK}"`));
  allowed(bash('glab api projects/1/merge_requests/2/draft_notes/bulk_publish -X POST -f reviewer_state=reviewed'));
});

test('glab: post bodies from pbpaste are denied', () => {
  denied(bash('BODY=$(pbpaste); glab mr note 12 -m "$BODY"'), /pbpaste/);
  allowed(bash('glab mr view 12 | pbcopy'));
});

test('non-posting commands with keys or MR refs are allowed', () => {
  allowed(bash('git checkout -b PROD-1234-thing'));
  allowed(bash('glab mr view 19570'));
  allowed(bash('echo "PROD-1234 !123 host.ts.net"'));
  allowed(bash('git log --grep PROD-1234'));
});

test('nx rules still hold', () => {
  denied(bash('nx run frontend:test'), /bare `nx`/);
  denied(bash('npx nx run frontend:test'), /npx nx/);
  denied(bash('NX_DAEMON=false pnpm nx test frontend --testPathPattern=foo'), /do not filter/);
  allowed(bash('NX_DAEMON=false pnpm nx run frontend:test apps/frontend/a.spec.ts --watch=false'));
});

test('ask rules still hold', () => {
  assert.equal(bash('git push --force-with-lease origin x')?.permissionDecision, 'ask');
  assert.equal(bash('git rebase origin/master')?.permissionDecision, 'ask');
});

test('MCP GitLab notes, MRs and reviews', () => {
  for (const server of ['gitLab', 'claude_ai_Gitlab']) {
    denied(mcp(`mcp__${server}__save_note`, { url: 'u', body: 'Fixes PROD-12' }), /PROD-12/);
    allowed(mcp(`mcp__${server}__save_note`, { url: 'u', body: DESC_OK }));
    denied(
      mcp(`mcp__${server}__save_merge_request`, { project_id: '1', title: 'feat: PROD-1 - x', description: 'Blocked by !5' }),
      /!5/,
    );
    allowed(mcp(`mcp__${server}__save_merge_request`, { project_id: '1', title: 'Draft: feat: PROD-1 - x', description: DESC_OK }));
    denied(mcp(`mcp__${server}__save_merge_request`, { project_id: '1', title: 'Draft: Draft: x' }), /Draft: Draft/);
    denied(
      mcp(`mcp__${server}__save_merge_request_review`, { method: 'create_diff_note', body: 'see a.ts.net' }),
      /tailnet/,
    );
    denied(mcp(`mcp__${server}__save_merge_request_review`, { method: 'submit_review', comments: [] }), /submit_review/);
    allowed(mcp(`mcp__${server}__save_merge_request_review`, { method: 'approve' }));
  }
});

test('MCP Jira create, edit and comment on both servers', () => {
  for (const server of ['atlassian', 'claude_ai_Atlassian']) {
    denied(
      mcp(`mcp__${server}__createJiraIssue`, { cloudId: 'c', projectKey: 'PROD', summary: 'x', issueType: 'Task', description: 'Depends on PROD-3' }),
      /PROD-3/,
    );
    allowed(
      mcp(`mcp__${server}__createJiraIssue`, {
        cloudId: 'c',
        projectKey: 'PROD',
        parent: 'PROD-1',
        summary: 'Follow-up to PROD-2',
        issueType: 'Task',
        description: 'Depends on [PROD-3](https://doxyme.atlassian.net/browse/PROD-3)',
      }),
    );
    denied(mcp(`mcp__${server}__editJiraIssue`, { cloudId: 'c', issueIdOrKey: 'PROD-1', fields: { description: 'See !12' } }), /!12/);
    allowed(mcp(`mcp__${server}__editJiraIssue`, { cloudId: 'c', issueIdOrKey: 'PROD-1', fields: { labels: ['x'] } }));
    denied(mcp(`mcp__${server}__addOrEditJiraIssueComment`, { cloudId: 'c', issueIdOrKey: 'PROD-1', commentBody: 'Dup of PROD-4' }), /PROD-4/);
    denied(mcp(`mcp__${server}__addCommentToJiraIssue`, { cloudId: 'c', issueIdOrKey: 'PROD-1', commentBody: 'x.ts.net' }), /tailnet/);
    allowed(
      mcp(`mcp__${server}__addOrEditJiraIssueComment`, {
        cloudId: 'c',
        issueIdOrKey: 'PROD-1',
        contentFormat: 'html',
        commentBody: '<p>Dup of <a href="https://doxyme.atlassian.net/browse/PROD-4">PROD-4</a></p>',
      }),
    );
  }
});

test('MCP Jira ADF bodies with link marks count as linked', () => {
  const adf = (marks) => ({
    type: 'doc',
    content: [{ type: 'paragraph', content: [{ type: 'text', text: 'PROD-7', marks }] }],
  });
  allowed(
    mcp('mcp__atlassian__editJiraIssue', {
      issueIdOrKey: 'PROD-1',
      fields: { description: adf([{ type: 'link', attrs: { href: 'https://doxyme.atlassian.net/browse/PROD-7' } }]) },
    }),
  );
  denied(mcp('mcp__atlassian__editJiraIssue', { issueIdOrKey: 'PROD-1', fields: { description: adf([]) } }), /PROD-7/);
});

test('MCP Slack send, schedule and draft', () => {
  for (const t of ['slack_send_message', 'slack_schedule_message', 'slack_send_message_draft']) {
    denied(mcp(`mcp__claude_ai_Slack__${t}`, { channel_id: 'C1', message: '1. !19570: does x' }), /!19570/);
    allowed(
      mcp(`mcp__claude_ai_Slack__${t}`, {
        channel_id: 'C1',
        message: '1. <https://gitlab.com/a/b/-/merge_requests/19570|!19570>: does x, [PROD-1](https://doxyme.atlassian.net/browse/PROD-1)',
      }),
    );
  }
});

test('other MCP tools are ignored', () => {
  allowed(mcp('mcp__atlassian__getJiraIssue', { issueIdOrKey: 'PROD-1' }));
  allowed(mcp('mcp__claude_ai_Slack__slack_read_thread', { message: 'PROD-1' }));
});
