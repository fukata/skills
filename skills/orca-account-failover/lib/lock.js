'use strict';
// hook と定期実行が同時にアカウントを切り替えないよう、共通のロックを使う。
const fs = require('node:fs');
const path = require('node:path');
const LOCK_TIMEOUT_MS = 2 * 60 * 1000;
const LOCK_STALE_MS = 5 * 60 * 1000;
const LOCK_POLL_MS = 250;
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err.code === 'EPERM';
  }
}

async function withStateLock(stateDir, task, { timeoutMs = LOCK_TIMEOUT_MS } = {}) {
  const lockDir = path.join(stateDir, 'lock');
  const ownerFile = path.join(lockDir, 'owner');
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      fs.mkdirSync(lockDir);
      break;
    } catch (err) {
      if (err.code !== 'EEXIST') {
        throw err;
      }
    }
    if (isLockStale(lockDir, ownerFile)) {
      fs.rmSync(lockDir, { recursive: true, force: true });
      continue;
    }
    if (Date.now() >= deadline) {
      throw new Error('lock timeout');
    }
    await sleep(LOCK_POLL_MS);
  }
  fs.writeFileSync(ownerFile, String(process.pid));
  try {
    return await task();
  } finally {
    fs.rmSync(lockDir, { recursive: true, force: true });
  }
}

function isLockStale(lockDir, ownerFile) {
  let owner = NaN;
  let ageMs = 0;
  try {
    ageMs = Date.now() - fs.statSync(lockDir).mtimeMs;
    owner = Number(fs.readFileSync(ownerFile, 'utf8'));
  } catch {
    // 取得直後で owner がまだ書かれていない、または相手が解放した直後
  }
  if (Number.isInteger(owner) && owner > 0) {
    return !isAlive(owner);
  }
  return ageMs > LOCK_STALE_MS;
}

module.exports = { withStateLock, isAlive };
