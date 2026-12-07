'use strict';
const { SYSTEM_DEFAULT_KEY } = require('./decide.js');

const MAX_USAGE_AGE_MS = 5 * 60 * 1000;

// 使用量が読めない・古い・別の認証先の値なら、切替判断には使わない。
function usageStatus(usage, key, now = Date.now()) {
  const reading = usage?.usageMetadata?.readingAccount;
  const expectedId = key === SYSTEM_DEFAULT_KEY ? null : key;
  if (!usage || usage.provider !== 'claude' || usage.status !== 'ok' || usage.error
    || !Number.isFinite(usage.updatedAt) || now - usage.updatedAt > MAX_USAGE_AGE_MS
    || usage.updatedAt > now + 60_000 || !reading || reading.runtime !== 'host'
    || reading.accountId !== expectedId) return 'unknown';
  const windows = ['session', 'weekly', 'monthly'].map(name => usage[name]).filter(Boolean);
  if (!windows.length || windows.some(window => !Number.isFinite(window.usedPercent) || window.usedPercent < 0
    || (window.resetsAt != null && (!Number.isFinite(window.resetsAt) || window.resetsAt <= now)))) return 'unknown';
  return windows.some(window => window.usedPercent >= 100) ? 'limited' : 'available';
}

function accountUsage(snapshot, now = Date.now()) {
  const current = snapshot.claude.activeAccountId ?? SYSTEM_DEFAULT_KEY;
  const statuses = { [current]: usageStatus(snapshot.rateLimits?.claude, current, now) };
  for (const item of snapshot.rateLimits?.inactiveClaudeAccounts ?? []) {
    const key = item.accountId === 'claude-system-default' ? SYSTEM_DEFAULT_KEY : item.accountId;
    if (key !== current) statuses[key] = item.isFetching ? 'unknown' : usageStatus(item.rateLimits, key, now);
  }
  return { current, statuses };
}

function chooseAccount(current, statuses, candidates) {
  // 今のアカウントが使える間は、ほかの残量が多くても切り替えない。
  if (statuses[current] !== 'limited') return { action: 'keep', reason: `current-${statuses[current] ?? 'unknown'}`, target: current };
  const target = candidates.find(key => key !== current && statuses[key] === 'available');
  return target ? { action: 'switch', reason: 'current-limited', target }
    : { action: 'keep', reason: 'no-available-account', target: current };
}

module.exports = { usageStatus, accountUsage, chooseAccount };
