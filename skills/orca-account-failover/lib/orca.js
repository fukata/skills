'use strict';
// 公開 CLI を使う。Orca の内部モジュールや配布時のディレクトリ構成には依存しない。

const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { createHash } = require('node:crypto');
const { SYSTEM_DEFAULT_KEY } = require('./decide.js');
const { spawnSync } = require('node:child_process');

const CLI_TIMEOUT_MS = 30_000;

function resolveCliCommand(env = process.env) {
  // 明示された CLI が壊れていても別の Orca に切り替えない。
  if (env.ORCA_CLI_COMMAND) return env.ORCA_CLI_COMMAND;
  if (env.ORCA_DEV_REPO_ROOT) return 'orca-dev';
  const wrapper = path.join(env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config'), 'orca', 'cli', 'bin', 'orca');
  if (fs.existsSync(wrapper)) return wrapper;
  // Linux の /usr/bin/orca はスクリーンリーダーなので起動しない。
  return 'orca-ide';
}

function createClient({ env = process.env } = {}) {
  const command = resolveCliCommand(env);
  function call(args) {
    const response = runOrcaCli(args, { command, env });
    if (!response.ok) throw new Error(`Orca CLI failed (${command}): ${response.stderr.trim().slice(0, 500)}`);
    let parsed;
    try {
      parsed = JSON.parse(response.stdout);
    } catch {
      throw new Error(`Orca CLI returned invalid JSON (${command})`);
    }
    if (parsed.ok !== true || !parsed.result) {
      throw new Error(`Orca CLI request failed (${command})`);
    }
    return parsed.result;
  }
  return {
    listAccounts: async () => call(['account', 'list', '--json']),
    selectAccount: async (accountId) => call(['account', 'select', '--agent', 'claude',
      '--account', accountId ?? 'system', '--json'])
  };
}

function readSystemDefault(snapshotPath) {
  try {
    const snapshot = JSON.parse(fs.readFileSync(snapshotPath, 'utf8'));
    const credentials = JSON.parse(snapshot.credentialsJson);
    const identity = snapshot.configOauthAccount;
    if (!credentials?.claudeAiOauth?.accessToken || !identity?.organizationUuid || !identity?.emailAddress) {
      return null;
    }
    return { email: identity.emailAddress, organizationUuid: identity.organizationUuid };
  } catch {
    // 未保存・破損・認証情報なしの場合は復帰先にしない。認証情報をログへ出さない。
    return null;
  }
}

function systemDefaultSnapshotPath() {
  const userData = process.env.ORCA_ACCOUNT_FAILOVER_ORCA_USER_DATA_DIR
    || path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config'), 'orca');
  return path.join(userData, 'claude-runtime-auth', 'system-default-auth.json');
}

/**
 * @returns {Promise<{accountIds: string[], activeId: string|null, emails: Object<string, string>,
 *   identities: Object<string, string>, needsSignIn: string[], systemDefaultAccount: string|null}>}
 *   systemDefaultAccount は、System Default で動く claude をどのアカウントとして扱うか
 *   （SYSTEM_DEFAULT_KEY、同じ認証先の管理アカウント、退避した認証情報が読めなければ null）
 */
async function listClaudeAccounts(client, { snapshotPath = systemDefaultSnapshotPath() } = {}) {
  const result = await client.listAccounts();
  const claude = result?.claude;
  if (!claude || !Array.isArray(claude.accounts)) {
    throw new Error(`accounts.list returned unexpected shape: ${JSON.stringify(Object.keys(result ?? {}))}`);
  }
  // 返ってくる順は updatedAt の降順で、再認証のたびに入れ替わる。回す順を固定するため登録順に並べる
  const accounts = [...claude.accounts].sort((a, b) => a.createdAt - b.createdAt);
  const systemDefault = readSystemDefault(snapshotPath);
  const accountIds = accounts.map((account) => account.id);
  const emails = Object.fromEntries(accounts.map((account) => [account.id, account.email]));
  // 同じメールでも Team と個人の組織が異なれば別の利用枠。組織まで一致するときだけ重複を除く。
  const sameAsSystemDefault = systemDefault && accounts.find((account) =>
    account.email === systemDefault.email && account.organizationUuid === systemDefault.organizationUuid);
  if (systemDefault && !sameAsSystemDefault) {
    accountIds.push(SYSTEM_DEFAULT_KEY);
    emails[SYSTEM_DEFAULT_KEY] = `${systemDefault.email} (system default)`;
  }
  // 認証情報そのものは保存せず、アカウントと組織の組合せを識別する。
  const identities = {};
  for (const account of [...accounts, ...(systemDefault ? [{ id: SYSTEM_DEFAULT_KEY, ...systemDefault }] : [])]) {
    if (account.email && account.organizationUuid) {
      identities[account.id] = createHash('sha256')
        .update(JSON.stringify([account.email, account.organizationUuid])).digest('hex');
    }
  }
  return {
    identities,
    accountIds,
    activeId: claude.activeAccountId ?? null,
    emails,
    // Orca は、アカウントのフォルダのログインが読めないものに needsSignIn を付ける。選んでも Orca が断る
    needsSignIn: accounts.filter((account) => account.needsSignIn).map((account) => account.id),
    systemDefaultAccount: sameAsSystemDefault ? sameAsSystemDefault.id : systemDefault ? SYSTEM_DEFAULT_KEY : null
  };
}

// 選択後に一覧を読み直す。既存セッションの移動は worker.js が対象の端末だけに行う。
async function selectClaudeAccount(client, accountId) {
  const selectedId = accountId === SYSTEM_DEFAULT_KEY ? null : accountId;
  await client.selectAccount(selectedId);
  // 戻り値の形に頼らず、一覧を取り直して切り替わったことを確かめる
  const result = await client.listAccounts();
  const activeId = result?.claude?.activeAccountId;
  if (activeId !== selectedId) {
    throw new Error(`Orca account select did not take effect (active=${activeId}, expected=${accountId})`);
  }
}

/**
 * orca CLI を実行する
 * @returns {{ok: boolean, stdout: string, stderr: string}}
 */
function runOrcaCli(args, { env = process.env, command = resolveCliCommand(env), timeout = CLI_TIMEOUT_MS } = {}) {
  const cliEnv = { ...env };
  for (const name of ['NODE_OPTIONS', 'NODE_REPL_EXTERNAL_MODULE', 'ELECTRON_RUN_AS_NODE', 'BUN_OPTIONS']) {
    delete cliEnv[name];
  }
  const result = spawnSync(command, args, {
    env: cliEnv,
    encoding: 'utf8',
    timeout
  });
  return {
    ok: !result.error && result.status === 0,
    stdout: result.stdout ?? '',
    stderr: result.error ? String(result.error.message) : (result.stderr ?? '')
  };
}

module.exports = { resolveCliCommand, createClient, listClaudeAccounts, selectClaudeAccount, runOrcaCli };
