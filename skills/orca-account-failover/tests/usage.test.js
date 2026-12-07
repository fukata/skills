'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { usageStatus, accountUsage, chooseAccount } = require('../lib/usage.js');

const NOW = 1_800_000_000_000;
function usage(key, percent = 20) {
  return { provider: 'claude', status: 'ok', error: null, updatedAt: NOW,
    session: { usedPercent: percent, resetsAt: NOW + 3600000 },
    weekly: { usedPercent: 50, resetsAt: NOW + 86400000 },
    usageMetadata: { readingAccount: { accountId: key === 'system-default' ? null : key, runtime: 'host' } } };
}

test('現在のアカウントに利用枠があれば、残量の多い別アカウントへ移らない', () => {
  assert.deepEqual(chooseAccount('current', { current: 'available', other: 'available' }, ['other', 'current']),
    { action: 'keep', reason: 'current-available', target: 'current' });
});

test('現在のアカウントが上限なら、利用可能な候補だけに切り替える', () => {
  assert.deepEqual(chooseAccount('current', { current: 'limited', stale: 'unknown', limited: 'limited', other: 'available' },
    ['stale', 'limited', 'other']), { action: 'switch', reason: 'current-limited', target: 'other' });
});

test('全候補が上限か不明なら現在のアカウントを維持する', () => {
  assert.equal(chooseAccount('current', { current: 'limited', other: 'unknown' }, ['other']).reason, 'no-available-account');
  assert.equal(chooseAccount('current', { current: 'unknown', other: 'available' }, ['other']).reason, 'current-unknown');
});

test('短期・週次・月次のいずれかが100%なら上限とみなす', () => {
  for (const name of ['session', 'weekly', 'monthly']) {
    const u = usage('a');
    u[name] = { usedPercent: 100, resetsAt: NOW + 1000 };
    assert.equal(usageStatus(u, 'a', NOW), 'limited');
  }
  assert.equal(usageStatus(usage('a', 99), 'a', NOW), 'available');
});

test('取得エラー・古い値・別アカウントの値・リセット済みの値を判断に使わない', () => {
  const mutations = [
    u => { u.error = 'rate limited'; },
    u => { u.status = 'error'; },
    u => { u.updatedAt = NOW - 300001; },
    u => { u.updatedAt = NOW + 60001; },
    u => { u.usageMetadata.readingAccount.accountId = 'other'; },
    u => { u.usageMetadata.readingAccount.runtime = 'wsl'; },
    u => { delete u.usageMetadata; },
    u => { u.session.resetsAt = NOW; },
    u => { u.session.usedPercent = '100'; },
    u => { u.session.usedPercent = -1; },
    u => { u.session = null; u.weekly = null; }
  ];
  for (const mutate of mutations) {
    const u = usage('a'); mutate(u);
    assert.equal(usageStatus(u, 'a', NOW), 'unknown', String(mutate));
  }
});

test('System Default と管理アカウントをそれぞれの使用量に対応させる', () => {
  const snapshot = { claude: { activeAccountId: 'a' }, rateLimits: {
    claude: usage('a', 100), inactiveClaudeAccounts: [
      { accountId: 'claude-system-default', rateLimits: usage('system-default') },
      { accountId: 'b', rateLimits: usage('b'), isFetching: true }
    ] } };
  assert.deepEqual(accountUsage(snapshot, NOW), { current: 'a', statuses: { a: 'limited', 'system-default': 'available', b: 'unknown' } });
  snapshot.claude.activeAccountId = null;
  snapshot.rateLimits.claude = usage('system-default', 100);
  assert.equal(accountUsage(snapshot, NOW).statuses['system-default'], 'limited');
});
