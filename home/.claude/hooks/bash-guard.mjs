// PreToolUse hook for Bash: deterministic enforcement of rules that otherwise
// live only in CLAUDE.md / memory and can be rationalised away by the model.
// The rules live in guard-lib.mjs.
//
// deny  -> the command is never run (model is told why so it can adjust)
// ask   -> user gets a permission prompt even if an allow rule would match
import { evaluateBash, runHook } from './guard-lib.mjs';

runHook((input) => evaluateBash(input?.tool_input?.command, input?.cwd), 'bash-guard');
