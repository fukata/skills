'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { stoppedAtLimit, readProcess, sameProcess, resumeOneStopped } = require('../lib/stopped.js');
const { carryOverArgs } = require('../lib/decide.js');

const screen = ['❯', '⚠ Usage limit reached · limit resets 8am', 'Continuing automatically at 8am · Esc to cancel', 'bypass permissions on'];
function fixture() {
  const process = { pid: 123, startTime: '456', sessionId: '11111111-1111-4111-8111-111111111111', handle: 'term-1',
    env: { CLAUDE_CONFIG_DIR: '/profiles/a/home', ORCA_CLAUDE_PROFILE_POINTER: '/profiles/selected-host' } };
  const events = [];
  return { events, input: {
    processes: [process], terminals: [{ handle: 'term-1', agentIdentity: 'claude', connected: true, writable: true, executionHostId: 'local' }],
    accounts: { identities: { a: 'A', b: 'B' }, systemDefaultAccount: 'system-default' },
    statuses: { a: 'limited', b: 'available' }, target: 'b', home: '/profiles/b/home', attempts: {},
    screen: async () => screen, reread: () => process,
    reserve: async () => events.push('reserve'), restart: async () => { events.push('restart'); return true; }
  } };
}

test('現在の上限待機表示だけを再開対象とし、処理中や過去のエラー表示を除く', () => {
  assert.equal(stoppedAtLimit(screen), true);
  assert.equal(stoppedAtLimit([...screen, 'esc to interrupt']), false);
  assert.equal(stoppedAtLimit([...screen, ...Array(20).fill('作業完了')]), false);
  assert.equal(stoppedAtLimit(['作業完了', '❯']), false);
});
test('停止を確認した1セッションだけを利用可能なアカウントで再開する', async () => {
  const f = fixture();
  assert.equal((await resumeOneStopped(f.input)).reason, 'resumed');
  assert.deepEqual(f.events, ['reserve', 'restart']);
});
test('元のアカウントが利用可能・不明ならセッションを停止しない', async () => {
  for (const status of ['available', 'unknown']) {
    const f = fixture(); f.input.statuses.a = status;
    assert.equal((await resumeOneStopped(f.input)).reason, 'no-stopped-session');
    assert.deepEqual(f.events, []);
  }
});
test('再開直前に動き出した・PIDが再利用された・会話が変わった場合は触らない', async () => {
  for (const condition of ['working', 'pid-reused', 'session-changed', 'exited']) {
    const f = fixture();
    if (condition === 'working') { let reads = 0; f.input.screen = async () => ++reads === 1 ? screen : ['Working', 'esc to interrupt']; }
    if (condition === 'pid-reused') f.input.reread = () => ({ ...f.input.processes[0], startTime: 'new' });
    if (condition === 'session-changed') f.input.reread = () => ({ ...f.input.processes[0], sessionId: 'new' });
    if (condition === 'exited') f.input.reread = () => null;
    await resumeOneStopped(f.input);
    assert.deepEqual(f.events, [], condition);
  }
});
test('同じセッションを30分以内に再試行しない・複数プロセスの端末を触らない', async () => {
  for (const condition of ['retry', 'duplicate', 'same-identity', 'remote']) {
    const f = fixture();
    if (condition === 'retry') f.input.attempts[f.input.processes[0].sessionId] = Date.now();
    if (condition === 'duplicate') f.input.processes.push({ ...f.input.processes[0], pid: 124 });
    if (condition === 'same-identity') f.input.accounts.identities.b = 'A';
    if (condition === 'remote') f.input.terminals[0].executionHostId = 'remote';
    await resumeOneStopped(f.input);
    assert.deepEqual(f.events, [], condition);
  }
});
test('dry-run は再開候補を報告するだけで予約も停止も行わない', async () => {
  const f = fixture(); f.input.dryRun = true;
  assert.equal((await resumeOneStopped(f.input)).reason, 'would-resume');
  assert.deepEqual(f.events, []);
});
test('セッションIDとプロセスの対応が確認できる対話 Claude だけを検出する', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stopped-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const proc = path.join(dir, 'proc/123'); const config = path.join(dir, 'profile');
  fs.mkdirSync(proc, { recursive: true }); fs.mkdirSync(path.join(config, 'sessions'), { recursive: true });
  fs.writeFileSync(path.join(proc, 'comm'), 'claude\n');
  fs.writeFileSync(path.join(proc, 'environ'), `ORCA_TERMINAL_HANDLE=term-1\0CLAUDE_CONFIG_DIR=${config}\0ORCA_CLAUDE_PROFILE_POINTER=/profiles/selected-host\0`);
  fs.writeFileSync(path.join(proc, 'cmdline'), 'claude\0--dangerously-skip-permissions\0');
  fs.writeFileSync(path.join(proc, 'stat'), `123 (claude) ${Array(19).fill('0').join(' ')} 456`);
  const metadata = path.join(config, 'sessions/123.json');
  fs.writeFileSync(metadata, JSON.stringify({ pid: 123, sessionId: fixture().input.processes[0].sessionId }));
  const process = readProcess(123, path.join(dir, 'proc'));
  assert.equal(process.startTime, '456');
  assert.equal(sameProcess(process, readProcess(123, path.join(dir, 'proc'))), true);
  fs.writeFileSync(path.join(proc, 'cmdline'), 'claude\0-p\0prompt\0');
  assert.equal(readProcess(123, path.join(dir, 'proc')), null);
  fs.writeFileSync(path.join(proc, 'cmdline'), 'claude\0');
  fs.writeFileSync(metadata, JSON.stringify({ pid: 124, sessionId: process.sessionId }));
  assert.equal(readProcess(123, path.join(dir, 'proc')), null);
});
test('Orca の agent-view プラグインの起動引数を再開時も維持する', () => {
  assert.deepEqual(carryOverArgs(['--plugin-dir', '/orca/plugin', '--dangerously-skip-permissions', '--resume', 'old']),
    ['--plugin-dir', '/orca/plugin', '--dangerously-skip-permissions']);
});
