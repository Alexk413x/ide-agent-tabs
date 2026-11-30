import assert from 'node:assert/strict';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { test } from 'node:test';
import { AgentSettings } from '../agentSettings';
import { CONFIG_FILE, SHARED_DEFAULTS, SharedSettings, SyncedSetting } from '../sharedSettings';
import { followSharedDefault, followSharedSettings, settingsChanged, SHARED_KEYS, SHARED_SETTING_NAMES, shareDefault, shareSettings, SyncDeps } from '../sharedSync';
import { tempDir } from './support';

function fixture(values: Partial<SharedSettings> = {}, defaultAgent?: string, fail = false) {
  const home = tempDir('iat-sync-');
  const warnings: string[] = [];
  const updates: [string, unknown][] = [];
  const settings = new AgentSettings(home, w => warnings.push(w));
  const deps: SyncDeps = {
    settings,
    ide: {
      defaultAgent: () => defaultAgent,
      value: <K extends SyncedSetting>(key: K) => (values[key] ?? SHARED_DEFAULTS[key]) as SharedSettings[K],
      update: (name, value) => {
        updates.push([name, value]);
        return fail ? Promise.reject(new Error('read-only')) : Promise.resolve();
      },
    },
    warn: w => warnings.push(w),
  };
  const config = path.join(home, CONFIG_FILE);
  const saved = () => (fs.existsSync(config) ? JSON.parse(fs.readFileSync(config, 'utf8')) : undefined);
  return { deps, warnings, updates, config, saved };
}

test('every synced setting has an IDE setting name', () => {
  assert.deepEqual(new Set(SHARED_KEYS), new Set(Object.keys(SHARED_DEFAULTS).filter(k => k !== 'launchVia' && k !== 'sharedTransport')));
  assert.equal(SHARED_SETTING_NAMES.tabRouting, 'openNewTabsIn');
  assert.equal(SHARED_SETTING_NAMES.tabHost, 'tabHost');
});

test('sharing writes only the IDE values that differ from config.json', () => {
  const { deps, saved } = fixture({ terminal: 'wezterm', allowResume: false });
  shareSettings(deps);
  assert.deepEqual(saved(), { terminal: 'wezterm', allowResume: false });
});

test('following config.json updates the IDE settings, and shares IDE values config.json lacks', async () => {
  const { deps, updates, config, saved } = fixture({ shell: '/opt/pwsh' });
  fs.writeFileSync(config, '{"terminal": "kitty"}');
  await followSharedSettings(deps);
  assert.deepEqual(updates, [['preferredTerminal', 'kitty']]);
  assert.deepEqual(saved(), { terminal: 'kitty', shell: '/opt/pwsh' });
});

test('the tab host and fixed routing sync between the IDE settings and config.json', async () => {
  const { deps, updates, config, saved } = fixture({ tabRouting: 'fixed', tabHost: 'ghostty' });
  shareSettings(deps);
  assert.deepEqual(saved(), { tabRouting: 'fixed', tabHost: 'ghostty' });

  const reset = fixture({ tabRouting: 'fixed', tabHost: 'auto' });
  fs.writeFileSync(reset.config, '{"tabHost": "kitty", "tabRouting": "fixed"}');
  shareSettings(reset.deps);
  assert.deepEqual(reset.saved(), { tabRouting: 'fixed' });

  const follow = fixture();
  fs.writeFileSync(follow.config, '{"tabHost": "cursor", "tabRouting": "fixed"}');
  await followSharedSettings(follow.deps);
  assert.deepEqual(follow.updates, [['openNewTabsIn', 'fixed'], ['tabHost', 'cursor']]);
  assert.deepEqual(updates, []);
  assert.equal(fs.existsSync(config), true);
});

test('a broken config.json is neither followed nor overwritten', async () => {
  const { deps, updates, config } = fixture({ terminal: 'wezterm' });
  fs.writeFileSync(config, '{broken');
  shareSettings(deps);
  await followSharedSettings(deps);
  assert.deepEqual(updates, []);
  assert.equal(fs.readFileSync(config, 'utf8'), '{broken');
});

test('the IDE follows the shared default agent and logs a failed update', async () => {
  const { deps, updates, warnings, config } = fixture({}, 'claude', true);
  fs.writeFileSync(config, '{"defaultAgent": "codex"}');
  await followSharedDefault(deps);
  assert.deepEqual(updates, [['defaultAgent', 'codex']]);
  assert.deepEqual(warnings, ['Could not update ideAgentTabs.defaultAgent: read-only']);
});

test('an unknown shared default is replaced by the IDE default', async () => {
  const { deps, updates, config, saved } = fixture();
  fs.writeFileSync(config, '{"defaultAgent": "nope"}');
  await followSharedDefault(deps);
  assert.deepEqual(updates, []);
  assert.equal(saved().defaultAgent, 'claude');
});

test('a configuration change reports whether a shared setting or the default agent changed', () => {
  const { deps, saved } = fixture({ focusNewTabs: 'never' });
  assert.equal(settingsChanged(deps, () => false), false);
  assert.equal(saved(), undefined);
  assert.equal(settingsChanged(deps, s => s === 'ideAgentTabs.focusNewTabs'), true);
  assert.deepEqual(saved(), { focusNewTabs: 'never' });
  assert.equal(settingsChanged(deps, s => s === 'ideAgentTabs.defaultAgent'), true);
  assert.deepEqual(saved(), { focusNewTabs: 'never', defaultAgent: 'claude' });
});

test('a workspace default agent never reaches config.json', () => {
  const { deps, saved, warnings } = fixture({}, 'claude');
  const workspace = new AgentSettings(deps.settings.home, w => warnings.push(w), () => 'codex');
  assert.equal(workspace.defaultProfile().name, 'codex');
  shareDefault({ ...deps, settings: workspace });
  assert.equal(saved().defaultAgent, 'claude');
});

test('a changed user default agent is shared, and an unknown one leaves the shared default alone', () => {
  const { deps, config, saved } = fixture({}, 'codex');
  shareDefault(deps);
  assert.equal(saved().defaultAgent, 'codex');
  const unknown = fixture({}, 'nope');
  fs.writeFileSync(unknown.config, '{"defaultAgent": "copilot"}');
  shareDefault(unknown.deps);
  assert.equal(unknown.saved().defaultAgent, 'copilot');
  assert.ok(config);
});

test('rexHosts sync both ways by value, without writes or loops for an equal list', async () => {
  assert.equal(SHARED_SETTING_NAMES.rexHosts, 'rexHosts');

  const share = fixture({ rexHosts: ['Office Pc', 'Lab Mac'] });
  shareSettings(share.deps);
  assert.deepEqual(share.saved(), { rexHosts: ['Office Pc', 'Lab Mac'] });

  const same = fixture({ rexHosts: ['Office Pc'] });
  fs.writeFileSync(same.config, '{"rexHosts": ["Office Pc"]}');
  const before = fs.statSync(same.config).mtimeMs;
  shareSettings(same.deps);
  await followSharedSettings(same.deps);
  assert.deepEqual(same.updates, []);
  assert.equal(fs.statSync(same.config).mtimeMs, before);
  assert.deepEqual(same.saved(), { rexHosts: ['Office Pc'] });

  const cleared = fixture({ rexHosts: [], terminal: 'kitty' });
  fs.writeFileSync(cleared.config, '{"rexHosts": ["Office Pc"], "terminal": "kitty"}');
  shareSettings(cleared.deps);
  assert.deepEqual(cleared.saved(), { terminal: 'kitty' });

  const follow = fixture();
  fs.writeFileSync(follow.config, '{"rexHosts": [" Office Pc", "Lab Mac", "Office Pc"]}');
  await followSharedSettings(follow.deps);
  assert.deepEqual(follow.updates, [['rexHosts', ['Office Pc', 'Lab Mac']]]);

  const pushed = fixture({ rexHosts: ['Lab Mac'] });
  fs.writeFileSync(pushed.config, '{"terminal": "kitty"}');
  await followSharedSettings(pushed.deps);
  assert.deepEqual(pushed.updates, [['preferredTerminal', 'kitty']]);
  assert.deepEqual(pushed.saved(), { terminal: 'kitty', rexHosts: ['Lab Mac'] });
});
