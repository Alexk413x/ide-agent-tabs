import { isPlainObject, parseObject } from './request';

export const DETECTED_FILE = 'detected.json';
export const CONFIG_FILE = 'config.json';
export const AUTO = 'auto';

const TAB_ROUTINGS = ['project', 'caller', 'fixed'] as const;
export const TAB_HOSTS = [
  'auto',
  'windows-terminal',
  'ghostty',
  'iterm2',
  'kitty',
  'wezterm',
  'tmux',
  'rex',
  'vscode',
  'cursor',
  'windsurf',
  'antigravity',
  'idea',
  'pycharm',
  'android-studio',
] as const;
const TERMINAL_WINDOWS = ['last', 'dedicated'] as const;
const LAUNCH_VIA = ['direct', 'ori'] as const;
const FOCUS_NEW_TABS = ['auto', 'always', 'never'] as const;
const CLAUDE_MOD = ['on', 'off'] as const;
const SHARED_TRANSPORT = ['pipe', 'http'] as const;

type TabRouting = (typeof TAB_ROUTINGS)[number];
type TabHost = (typeof TAB_HOSTS)[number];
type TerminalWindow = (typeof TERMINAL_WINDOWS)[number];
export type LaunchVia = (typeof LAUNCH_VIA)[number];
type FocusNewTabs = (typeof FOCUS_NEW_TABS)[number];
type ClaudeMod = (typeof CLAUDE_MOD)[number];
export type SharedTransport = (typeof SHARED_TRANSPORT)[number];

export interface SharedSettings {
  tabRouting: TabRouting;
  tabHost: TabHost;
  terminal: string;
  shell: string;
  terminalWindow: TerminalWindow;
  launchVia: LaunchVia;
  closeAfterHandoff: boolean;
  allowResume: boolean;
  showOriAgents: boolean;
  showLmStudioAgents: boolean;
  showOllamaAgents: boolean;
  focusNewTabs: FocusNewTabs;
  claudeMod: ClaudeMod;
  sharedTransport: SharedTransport;
}

export type SyncedSetting = Exclude<keyof SharedSettings, 'launchVia' | 'sharedTransport'>;

export const SHARED_DEFAULTS: Readonly<SharedSettings> = Object.freeze({
  tabRouting: 'project',
  tabHost: AUTO,
  terminal: AUTO,
  shell: AUTO,
  terminalWindow: 'last',
  launchVia: 'direct',
  closeAfterHandoff: true,
  allowResume: true,
  showOriAgents: false,
  showLmStudioAgents: false,
  showOllamaAgents: false,
  focusNewTabs: AUTO,
  claudeMod: 'on',
  sharedTransport: 'pipe',
});

interface DetectedTerminal {
  id: string;
  name: string;
}

interface DetectedShell {
  path: string;
  label: string;
}

export interface DetectedOri {
  path: string;
  version?: string;
  agents: string[];
}

export interface Detected {
  terminals: DetectedTerminal[];
  shells: DetectedShell[];
  ori: DetectedOri | null;
}

function oneOf<T extends string>(allowed: readonly T[], value: unknown): T | undefined {
  return allowed.find(a => a === value);
}

function pathOrAuto(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  return value.trim() === '' ? AUTO : value;
}

const PATH_SETTINGS = ['terminal', 'shell'] as const;

const CHOICE_SETTINGS: ReadonlyArray<readonly [keyof SharedSettings, readonly string[]]> = [
  ['tabRouting', TAB_ROUTINGS],
  ['tabHost', TAB_HOSTS],
  ['terminalWindow', TERMINAL_WINDOWS],
  ['launchVia', LAUNCH_VIA],
  ['focusNewTabs', FOCUS_NEW_TABS],
  ['claudeMod', CLAUDE_MOD],
  ['sharedTransport', SHARED_TRANSPORT],
];

const BOOLEAN_SETTINGS = ['closeAfterHandoff', 'allowResume', 'showOriAgents', 'showLmStudioAgents', 'showOllamaAgents'] as const;

export function readSharedSettings(text: string): Partial<SharedSettings> {
  const root = parseObject(text, CONFIG_FILE);
  const found: Partial<SharedSettings> = {};
  for (const key of PATH_SETTINGS) {
    const value = pathOrAuto(root[key]);
    if (value !== undefined) found[key] = value;
  }
  for (const key of BOOLEAN_SETTINGS) {
    const value = root[key];
    if (typeof value === 'boolean') found[key] = value;
  }
  for (const [key, allowed] of CHOICE_SETTINGS) {
    const value = oneOf<string>(allowed, root[key]);
    if (value !== undefined) Object.assign(found, { [key]: value });
  }
  return found;
}

export function editConfig(existing: string | undefined, edit: (root: Record<string, unknown>) => void): string {
  const root = existing === undefined || existing.trim() === '' ? {} : parseObject(existing, CONFIG_FILE);
  edit(root);
  return JSON.stringify(root, null, 2) + '\n';
}

export function withSharedValue(existing: string | undefined, key: SyncedSetting, value: string | boolean): string {
  return editConfig(existing, root => {
    if (typeof value === 'boolean') {
      if (value === SHARED_DEFAULTS[key]) delete root[key];
      else root[key] = value;
    } else if (value === AUTO || value.trim() === '' || (key === 'claudeMod' && value === SHARED_DEFAULTS.claudeMod)) delete root[key];
    else root[key] = value;
  });
}

function detectedPairs(list: unknown, keyField: string, labelField: string): Array<{ key: string; label: string }> {
  const pairs: Array<{ key: string; label: string }> = [];
  if (!Array.isArray(list)) return pairs;
  for (const entry of list) {
    if (entry === null || typeof entry !== 'object') continue;
    const fields = entry as Record<string, unknown>;
    const key = fields[keyField];
    const label = fields[labelField];
    if (typeof key === 'string' && key !== '') pairs.push({ key, label: typeof label === 'string' && label !== '' ? label : key });
  }
  return pairs;
}

export function parseDetected(text: string): Detected {
  const root = parseObject(text, DETECTED_FILE);
  const terminals = detectedPairs(root.terminals, 'id', 'name').map(({ key, label }) => ({ id: key, name: label }));
  const shells = detectedPairs(root.shells, 'path', 'label').map(({ key, label }) => ({ path: key, label }));
  return { terminals, shells, ori: parseOri(root.ori) };
}

function parseOri(value: unknown): DetectedOri | null {
  if (!isPlainObject(value)) return null;
  const { path, version, agents } = value;
  if (typeof path !== 'string' || path === '') return null;
  return {
    path,
    version: typeof version === 'string' && version !== '' ? version : undefined,
    agents: Array.isArray(agents) ? agents.filter((a): a is string => typeof a === 'string' && a !== '') : [],
  };
}

interface InspectedSetting {
  globalValue?: unknown;
  workspaceValue?: unknown;
  workspaceFolderValue?: unknown;
}

export function userSettingValue<K extends SyncedSetting>(key: K, inspected: InspectedSetting | undefined): SharedSettings[K] {
  const value = inspected?.globalValue;
  const fallback = SHARED_DEFAULTS[key];
  if (typeof fallback === 'boolean') return (typeof value === 'boolean' ? value : fallback) as SharedSettings[K];
  return (typeof value === 'string' && value.trim() !== '' ? value : fallback) as SharedSettings[K];
}
