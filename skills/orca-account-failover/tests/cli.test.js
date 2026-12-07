'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { resolveCliCommand, createClient, listClaudeAccounts, selectClaudeAccount, runOrcaCli } = require('../lib/orca.js');

function fixture(t, body) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'orca-cli-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const command = path.join(dir, 'Orca CLI');
  fs.writeFileSync(command, `#!${process.execPath}\n${body}\n`, { mode: 0o700 });
  const env = { PATH: path.dirname(process.execPath), HOME: dir, XDG_CONFIG_HOME: dir,
    ORCA_CLI_COMMAND: command, TEST_DIR: dir };
  return { dir, command, env };
}

test('Electron と runtime-client.js が無くても公開 CLI で一覧・切替・確認・端末送信できる', async (t) => {
  const f = fixture(t, `
    const fs = require('node:fs');
    const args = process.argv.slice(2);
    const state = process.env.TEST_DIR + '/active';
    fs.appendFileSync(process.env.TEST_DIR + '/calls', JSON.stringify(args) + '\\n');
    if (args[0] === 'account' && args[1] === 'select') fs.writeFileSync(state, args[5]);
    const id = fs.existsSync(state) ? fs.readFileSync(state, 'utf8') : 'old';
    console.log(JSON.stringify({ ok: true, result: args[0] === 'account'
      ? { claude: { accounts: [], activeAccountId: id === 'system' ? null : id } }
      : { send: { accepted: true } } }));
  `);
  const client = createClient({ env: f.env });
  const accounts = await listClaudeAccounts(client, { snapshotPath: path.join(f.dir, 'missing') });
  assert.equal(accounts.activeId, 'old');
  await selectClaudeAccount(client, 'team');
  await selectClaudeAccount(client, 'system-default');
  const command = "bash '/path with spaces/resume.sh' 'args' 'home'";
  assert.equal(runOrcaCli(['terminal', 'send', '--terminal', 'term-test', '--text', command, '--enter', '--json'], f).ok, true);
  const calls = fs.readFileSync(path.join(f.dir, 'calls'), 'utf8').trim().split('\n').map(JSON.parse);
  assert.deepEqual(calls, [
    ['account', 'list', '--json'],
    ['account', 'select', '--agent', 'claude', '--account', 'team', '--json'],
    ['account', 'list', '--json'],
    ['account', 'select', '--agent', 'claude', '--account', 'system', '--json'],
    ['account', 'list', '--json'],
    ['terminal', 'send', '--terminal', 'term-test', '--text', command, '--enter', '--json']
  ]);
});

test('CLI は明示指定、開発版、配置済みラッパー、orca-ide の順で選び、裸の orca は選ばない', (t) => {
  const f = fixture(t, '');
  const env = { XDG_CONFIG_HOME: f.dir };
  assert.equal(resolveCliCommand(env), 'orca-ide');
  const wrapper = path.join(f.dir, 'orca', 'cli', 'bin', 'orca');
  fs.mkdirSync(path.dirname(wrapper), { recursive: true });
  fs.writeFileSync(wrapper, '');
  assert.equal(resolveCliCommand(env), wrapper);
  env.ORCA_DEV_REPO_ROOT = '/dev/orca';
  assert.equal(resolveCliCommand(env), 'orca-dev');
  env.ORCA_CLI_COMMAND = '/explicit/missing';
  assert.equal(resolveCliCommand(env), '/explicit/missing');
});

for (const [name, body, pattern] of [
  ['非ゼロ終了', 'process.stderr.write("offline"); process.exit(1);', /offline/],
  ['壊れた JSON', 'console.log("not JSON");', /invalid JSON/],
  ['拒否応答', 'console.log(JSON.stringify({ok:false,error:{code:"refused"}}));', /request failed/],
  ['結果なし', 'console.log(JSON.stringify({ok:true}));', /request failed/]
]) {
  test(`${name}なら失敗を返す`, async (t) => {
    const f = fixture(t, body);
    await assert.rejects(createClient(f).listAccounts(), pattern);
  });
}

test('指定された CLI が無くても別の CLI を起動しない', async (t) => {
  const f = fixture(t, '');
  fs.renameSync(f.command, path.join(f.dir, 'orca-ide'));
  f.env.PATH = f.dir;
  await assert.rejects(createClient(f).listAccounts(), /ENOENT/);
});

test('CLI が応答しなければ待機を打ち切る', (t) => {
  const f = fixture(t, 'setInterval(() => {}, 1000);');
  const result = runOrcaCli(['account', 'list', '--json'], { ...f, timeout: 100 });
  assert.equal(result.ok, false);
  assert.match(result.stderr, /ETIMEDOUT/);
});

test('CLI へ Node・Electron の起動オプションを引き継がない', (t) => {
  const names = ['NODE_OPTIONS', 'NODE_REPL_EXTERNAL_MODULE', 'ELECTRON_RUN_AS_NODE', 'BUN_OPTIONS'];
  const f = fixture(t, `console.log(JSON.stringify(${JSON.stringify(names)}.map(name => process.env[name] ?? null)));`);
  for (const name of names) f.env[name] = 'invalid-option';
  const result = runOrcaCli([], f);
  assert.equal(result.ok, true);
  assert.deepEqual(JSON.parse(result.stdout), names.map(() => null));
});

test('hook は Electron を探さず Node.js で worker を切り離して起動する', async (t) => {
  const f = fixture(t, '');
  fs.copyFileSync(path.join(__dirname, '..', 'hook.sh'), path.join(f.dir, 'hook.sh'));
  const marker = path.join(f.dir, 'started');
  fs.writeFileSync(path.join(f.dir, 'worker.js'), `
    require('node:fs').writeFileSync(${JSON.stringify(marker)}, JSON.stringify({
      args: process.argv.slice(2), cli: process.env.ORCA_CLI_COMMAND,
      electron: process.env.ELECTRON_RUN_AS_NODE ?? null, nodeOptions: process.env.NODE_OPTIONS ?? null
    }));
  `);
  const state = path.join(f.dir, 'state');
  const result = spawnSync('/bin/bash', [path.join(f.dir, 'hook.sh')], {
    env: { ...f.env, PATH: `${path.dirname(process.execPath)}:/usr/bin:/bin`,
      ORCA_TERMINAL_HANDLE: 'term-test', ORCA_ACCOUNT_FAILOVER_STATE_DIR: state,
      ELECTRON_RUN_AS_NODE: '1', NODE_OPTIONS: '--invalid-option' },
    input: '{}', encoding: 'utf8', timeout: 5000
  });
  assert.equal(result.status, 0, result.stderr);
  for (let i = 0; i < 100 && !fs.existsSync(marker); i++) await new Promise(resolve => setTimeout(resolve, 20));
  const started = JSON.parse(fs.readFileSync(marker, 'utf8'));
  assert.equal(started.cli, f.command);
  assert.equal(started.electron, null);
  assert.equal(started.nodeOptions, null);
  assert.equal(started.args[0], '--payload');
  assert.equal(fs.readFileSync(started.args[1], 'utf8'), '{}');
});
