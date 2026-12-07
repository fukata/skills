'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { pollAccounts } = require('../poll.js');
const { withStateLock } = require('../lib/lock.js');

function usage(id, percent) {
  return { provider: 'claude', status: 'ok', updatedAt: Date.now(),
    weekly: { usedPercent: percent, resetsAt: Date.now() + 3600000 },
    usageMetadata: { readingAccount: { accountId: id, runtime: 'host' } } };
}
function fixture(percent = 100) {
  const snapshot = { claude: { activeAccountId: 'a', accounts: [] }, rateLimits: {
    claude: usage('a', percent), inactiveClaudeAccounts: [{ accountId: 'b', rateLimits: usage('b', 20) }] } };
  const selected = [];
  const input = {
    client: {
      async listAccounts() { return snapshot; },
      async selectAccount(id) { selected.push(id); snapshot.claude.activeAccountId = id; }
    },
    async readAccounts() { return { accountIds: ['a', 'b'], needsSignIn: [], identities: { a: 'A', b: 'B' } }; },
    usable: () => true
  };
  return { snapshot, selected, input };
}

test('枠が残るアカウントでは select を一度も呼ばない', async () => {
  const f = fixture(99);
  assert.equal((await pollAccounts(f.input)).reason, 'current-available');
  assert.deepEqual(f.selected, []);
});
test('上限なら利用可能な候補へ切り替えて読み戻す', async () => {
  const f = fixture();
  assert.equal((await pollAccounts(f.input)).switched, true);
  assert.deepEqual(f.selected, ['b']);
});
test('dry-run・再ログイン要求・認証ファイルなしでは切り替えない', async () => {
  for (const condition of ['dry', 'login', 'credentials']) {
    const f = fixture();
    if (condition === 'dry') f.input.dryRun = true;
    if (condition === 'login') f.input.readAccounts = async () => ({ accountIds: ['a', 'b'], needsSignIn: ['b'], identities: {} });
    if (condition === 'credentials') f.input.usable = key => key !== 'b';
    await pollAccounts(f.input);
    assert.deepEqual(f.selected, [], condition);
  }
});
test('確認中に手動でアカウントが変わった場合は上書きしない', async () => {
  const f = fixture(); let reads = 0;
  f.input.client.listAccounts = async () => {
    if (++reads > 1) f.snapshot.claude.activeAccountId = 'manual';
    return f.snapshot;
  };
  assert.equal((await pollAccounts(f.input)).reason, 'account-state-changed');
  assert.deepEqual(f.selected, []);
});
test('切替前の再確認で候補の残量が尽きた場合は切り替えない', async () => {
  const f = fixture(); let reads = 0;
  f.input.client.listAccounts = async () => {
    if (++reads > 1) f.snapshot.rateLimits.inactiveClaudeAccounts[0].rateLimits.weekly.usedPercent = 100;
    return f.snapshot;
  };
  assert.equal((await pollAccounts(f.input)).reason, 'account-state-changed');
  assert.deepEqual(f.selected, []);
});
test('一覧の取得に失敗したら選択しない', async () => {
  const f = fixture();
  f.input.client.listAccounts = async () => { throw new Error('offline'); };
  await assert.rejects(pollAccounts(f.input), /offline/);
  assert.deepEqual(f.selected, []);
});

function temp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'poll-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
test('hook と定期実行は同じロックで直列に動く', async (t) => {
  const dir = temp(t); const events = [];
  await Promise.all([1, 2].map(i => withStateLock(dir, async () => {
    events.push(`start${i}`);
    await new Promise(resolve => setTimeout(resolve, 20));
    events.push(`end${i}`);
  })));
  assert.deepEqual(events, ['start1', 'end1', 'start2', 'end2']);
});
test('定期実行は hook のロックを待たずに終了し、ロックを奪わない', async (t) => {
  const dir = temp(t);
  await withStateLock(dir, async () => {
    await assert.rejects(withStateLock(dir, async () => assert.fail('実行されてはいけない'), { timeoutMs: 0 }), /lock timeout/);
    assert.equal(fs.readFileSync(path.join(dir, 'lock/owner'), 'utf8'), String(process.pid));
  });
});
test('precheck は成功・失敗・無効化のいずれでも AI 起動を許す終了コード0を返さない', (t) => {
  const dir = temp(t);
  const cli = path.join(dir, 'orca-test');
  const snapshot = fixture(50).snapshot;
  fs.writeFileSync(cli, `#!${process.execPath}\nconsole.log(${JSON.stringify(JSON.stringify({ ok: true, result: snapshot }))});`, { mode: 0o700 });
  const env = { PATH: process.env.PATH, HOME: dir, XDG_CONFIG_HOME: dir,
    ORCA_CLI_COMMAND: cli, ORCA_ACCOUNT_FAILOVER_STATE_DIR: dir };
  const run = (...args) => spawnSync(process.execPath, [path.join(__dirname, '../poll.js'), ...args], { env, encoding: 'utf8' });
  assert.equal(run('--dry-run').status, 0);
  assert.equal(run('--precheck').status, 1);
  fs.writeFileSync(cli, `#!${process.execPath}\nprocess.exit(1);`);
  assert.equal(run('--precheck').status, 1);
  fs.writeFileSync(path.join(dir, 'disabled'), '');
  assert.equal(run('--precheck').status, 1);
  assert.match(run('--dry-run').stdout, /disabled/);
});
