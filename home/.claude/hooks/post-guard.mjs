// PreToolUse hook for the MCP tools that post text (GitLab notes and MRs,
// Jira issues and comments, Slack messages): denies bare Jira keys, bare MR
// references, tailnet URLs and AI attribution in what would be posted.
// The rules live in guard-lib.mjs.
import { evaluateMcp, runHook } from './guard-lib.mjs';

runHook((input) => evaluateMcp(input?.tool_name, input?.tool_input), 'post-guard');
