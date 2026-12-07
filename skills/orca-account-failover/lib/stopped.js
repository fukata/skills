'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { isPrintMode } = require('./decide.js');
const { failedAccountKey } = require('./profiles.js');

const SESSION_ID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function stoppedAtLimit(lines) {
  if (!Array.isArray(lines)) return false;
  const tail = lines.slice(-14);
  // 過去のエラーが残っているだけの実行中画面は除く。
  if (/esc to interrupt/i.test(tail.slice(-6).join('\n'))) return false;
  return tail.some(line => /^\s*[^\w]*Usage limit reached\s*[·:]/i.test(line));
}

function readProcess(pid, procRoot = '/proc') {
  try {
    const root = path.join(procRoot, String(pid));
    if (fs.readFileSync(path.join(root, 'comm'), 'utf8').trim() !== 'claude') return null;
    const env = Object.fromEntries(fs.readFileSync(path.join(root, 'environ'), 'utf8').split('\0')
      .filter(entry => entry.includes('=')).map(entry => [entry.slice(0, entry.indexOf('=')), entry.slice(entry.indexOf('=') + 1)]));
    if (!env.ORCA_TERMINAL_HANDLE || !path.isAbsolute(env.ORCA_CLAUDE_PROFILE_POINTER ?? '')) return null;
    const args = fs.readFileSync(path.join(root, 'cmdline'), 'utf8').split('\0').slice(1);
    if (args.at(-1) === '') args.pop();
    if (isPrintMode(args)) return null;
    const stat = fs.readFileSync(path.join(root, 'stat'), 'utf8');
    const startTime = stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19];
    const config = env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude');
    const session = JSON.parse(fs.readFileSync(path.join(config, 'sessions', `${pid}.json`), 'utf8'));
    if (session.pid !== Number(pid) || !SESSION_ID.test(session.sessionId) || !startTime) return null;
    return { pid: Number(pid), args, env, startTime, sessionId: session.sessionId, handle: env.ORCA_TERMINAL_HANDLE };
  } catch {
    return null; // 終了済み・管理外・セッションIDが分からないプロセスは触らない。
  }
}

function findProcesses(procRoot = '/proc') {
  return fs.readdirSync(procRoot).filter(name => /^\d+$/.test(name)).map(pid => readProcess(pid, procRoot)).filter(Boolean);
}

function sessionAccount(process, accounts) {
  return failedAccountKey({ configDir: process.env.CLAUDE_CONFIG_DIR,
    userConfigDir: process.env.ORCA_CLAUDE_USER_CONFIG_DIR, homeDir: os.homedir(),
    profilesRoot: path.dirname(process.env.ORCA_CLAUDE_PROFILE_POINTER), systemDefaultAccount: accounts.systemDefaultAccount });
}

function sameProcess(before, after) {
  return Boolean(after) && before.pid === after.pid && before.startTime === after.startTime
    && before.sessionId === after.sessionId && before.handle === after.handle;
}

async function resumeOneStopped({ processes, terminals, accounts, statuses, target, home, attempts,
  screen, reread = readProcess, restart, reserve, dryRun = false, now = Date.now() }) {
  if (statuses[target] !== 'available') return { reason: 'target-unavailable' };
  for (const process of processes) {
    if (processes.filter(other => other.handle === process.handle).length !== 1) continue;
    const terminal = terminals.find(item => item.handle === process.handle && item.agentIdentity === 'claude'
      && item.connected && item.writable && item.executionHostId === 'local');
    const failed = sessionAccount(process, accounts);
    if (!terminal || failed === target || statuses[failed] !== 'limited') continue;
    if (accounts.identities[failed] && accounts.identities[failed] === accounts.identities[target]) continue;
    if (now - (attempts[process.sessionId] ?? 0) < 30 * 60 * 1000) continue;
    if (!stoppedAtLimit(await screen(process.handle))) continue;
    if (!sameProcess(process, reread(process.pid))) continue;
    if (dryRun) return { reason: 'would-resume', session: process.sessionId, from: failed, to: target };
    // 停止直前にも現在画面を読む。履歴の上限表示だけで動いている作業を止めない。
    if (!stoppedAtLimit(await screen(process.handle)) || !sameProcess(process, reread(process.pid))) continue;
    await reserve(process.sessionId, now);
    const resumed = await restart({ claude: process, handle: process.handle, sessionId: process.sessionId,
      home, context: { session: process.sessionId, from: failed, to: target, source: 'poll' } });
    return { reason: resumed ? 'resumed' : 'resume-unconfirmed', session: process.sessionId, from: failed, to: target };
  }
  return { reason: 'no-stopped-session' };
}

module.exports = { stoppedAtLimit, readProcess, findProcesses, sameProcess, resumeOneStopped };
