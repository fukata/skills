'use strict';
// AI を起動せず、Orca の使用量から選択アカウントを確認する定期実行用の入口。
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createClient, listClaudeAccounts, selectClaudeAccount, runOrcaCli } = require('./lib/orca.js');
const { accountUsage, chooseAccount } = require('./lib/usage.js');
const { launchHome } = require('./lib/profiles.js');
const { withStateLock } = require('./lib/lock.js');
const { findProcesses, resumeOneStopped } = require('./lib/stopped.js');
const { restartSession } = require('./worker.js');

function readCli(args) {
  const response = runOrcaCli([...args, '--json']);
  if (!response.ok) throw new Error(`Orca CLI failed: ${response.stderr.trim().slice(0, 500)}`);
  const parsed = JSON.parse(response.stdout);
  if (!parsed.ok || !parsed.result) throw new Error('Orca CLI request failed');
  return parsed.result;
}

async function pollAccounts({ client, readAccounts, usable, dryRun = false }) {
  const snapshot = await client.listAccounts();
  const accounts = await readAccounts(snapshot);
  const { current, statuses } = accountUsage(snapshot);
  const candidates = accounts.accountIds.filter(key => !accounts.needsSignIn.includes(key) && usable(key, accounts));
  const decision = chooseAccount(current, statuses, candidates);
  const result = { ...decision, current, statuses, dryRun };
  if (decision.action !== 'switch' || dryRun) return result;

  // ロックは hook と共有する。人の手による切替も、変更直前の読み戻しで検出する。
  const fresh = await client.listAccounts();
  const checked = accountUsage(fresh);
  const freshAccounts = await readAccounts(fresh);
  const freshCandidates = freshAccounts.accountIds.filter(key => !freshAccounts.needsSignIn.includes(key) && usable(key, freshAccounts));
  const freshDecision = chooseAccount(checked.current, checked.statuses, freshCandidates);
  if (checked.current !== current || freshDecision.action !== 'switch' || freshDecision.target !== decision.target
    || freshAccounts.identities[decision.target] !== accounts.identities[decision.target]) {
    return { ...result, action: 'keep', target: checked.current, reason: 'account-state-changed' };
  }
  await selectClaudeAccount(client, decision.target);
  return { ...result, switched: true };
}

async function main() {
  const args = process.argv.slice(2);
  if (args.some(arg => !['--dry-run', '--precheck', '--resume-stopped'].includes(arg))) {
    throw new Error('usage: node poll.js [--dry-run] [--precheck] [--resume-stopped]');
  }
  const stateDir = process.env.ORCA_ACCOUNT_FAILOVER_STATE_DIR
    || path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), '.local/state'), 'orca-account-failover');
  const userData = process.env.ORCA_ACCOUNT_FAILOVER_ORCA_USER_DATA_DIR
    || path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config'), 'orca');
  fs.mkdirSync(stateDir, { recursive: true });
  const report = (event) => {
    const record = JSON.stringify({ ts: new Date().toISOString(), ...event });
    fs.appendFileSync(path.join(stateDir, 'poll.log'), `${record}\n`);
    process.stdout.write(`${record}\n`);
  };
  if (fs.existsSync(path.join(stateDir, 'disabled'))) {
    report({ action: 'keep', reason: 'disabled' });
    return;
  }
  try {
    await withStateLock(stateDir, async () => {
      if (fs.existsSync(path.join(stateDir, 'disabled'))) return;
      const client = createClient();
      const dryRun = args.includes('--dry-run');
      const readAccounts = snapshot => listClaudeAccounts({ listAccounts: async () => snapshot });
      const result = await pollAccounts({
        client, dryRun, readAccounts,
        usable: (key, accounts) => launchHome({ key, profilesRoot: path.join(userData, 'claude-profiles'),
          systemDefaultAccount: accounts.systemDefaultAccount }) !== null
      });
      report(result);
      if (!args.includes('--resume-stopped') || result.statuses[result.target] !== 'available') return;
      const snapshot = await client.listAccounts();
      const checked = accountUsage(snapshot);
      if (checked.current !== (dryRun ? result.current : result.target) || checked.statuses[result.target] !== 'available') return;
      const accounts = await readAccounts(snapshot);
      const home = launchHome({ key: result.target, profilesRoot: path.join(userData, 'claude-profiles'),
        systemDefaultAccount: accounts.systemDefaultAccount });
      if (home === null) return;
      const attemptsFile = path.join(stateDir, 'poll-resumes.json');
      const attempts = fs.existsSync(attemptsFile) ? JSON.parse(fs.readFileSync(attemptsFile, 'utf8')) : {};
      const resumed = await resumeOneStopped({
        processes: findProcesses(), terminals: readCli(['terminal', 'list']).terminals,
        accounts, statuses: checked.statuses, target: result.target, home, attempts, dryRun,
        screen: handle => readCli(['terminal', 'read', '--terminal', handle, '--screen']).terminal.tail,
        reserve: (sessionId, at) => {
          const retained = Object.fromEntries(Object.entries(attempts).filter(([, previous]) => at - previous < 86400000));
          retained[sessionId] = at;
          const temp = `${attemptsFile}.${process.pid}.tmp`;
          fs.writeFileSync(temp, JSON.stringify(retained), { mode: 0o600 });
          fs.renameSync(temp, attemptsFile);
        },
        restart: options => restartSession({ ...options, stateDir, report: (event, fields) => report({ event, ...fields }) })
      });
      report({ action: 'resume-check', ...resumed, dryRun });
    }, { timeoutMs: 0 });
  } catch (error) {
    report({ action: 'error', message: error.message });
    process.exitCode = 1;
  }
}

if (require.main === module) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; }).finally(() => {
    // Orca の定期 precheck は非ゼロなら AI を起動しない。成功時も意図的にスキップする。
    if (process.argv.includes('--precheck')) process.exitCode = 1;
  });
}

module.exports = { pollAccounts };
