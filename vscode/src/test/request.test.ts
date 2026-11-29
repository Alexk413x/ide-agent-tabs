import assert from 'node:assert/strict';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { test } from 'node:test';
import {
  BadRequest,
  closestBase,
  isAbsolutePath,
  isReservedEnv,
  MAX_ENTRIES,
  MAX_INPUT_CHARS,
  MAX_PROMPT_CHARS,
  openRequestOf,
  parseClose,
  parseEmpty,
  parseInput,
  parseOpenRequest,
  sameFolder,
} from '../request';
import { onWindows, tempDir } from './support';

const dir = tempDir('iat-request-');

function body(fields: Record<string, unknown>) {
  return JSON.stringify({ path: dir, ...fields });
}

test('parses path and prompt', () => {
  const request = parseOpenRequest(body({ prompt: 'hello' }));
  assert.equal(request.path, dir);
  assert.equal(request.prompt, 'hello');
});

test('normalizes the path and drops a trailing separator', () => {
  assert.equal(parseOpenRequest(JSON.stringify({ path: dir + path.sep })).path, dir);
  assert.equal(parseOpenRequest(JSON.stringify({ path: path.join(dir, 'x', '..') })).path, dir);
});

test('blank prompt means no prompt', () => {
  assert.equal(parseOpenRequest(body({})).prompt, undefined);
  assert.equal(parseOpenRequest(body({ prompt: '  ' })).prompt, undefined);
  assert.equal(parseOpenRequest(body({ prompt: null })).prompt, undefined);
});

test('rejects bad bodies', () => {
  for (const bad of ['', 'not json', '[]', 'null', '"x"', '{"prompt":"x"}', '{"path":1}', body({ prompt: {} })]) {
    assert.throws(() => parseOpenRequest(bad), BadRequest, bad);
  }
});

test('rejects relative and missing directories', () => {
  assert.throws(() => openRequestOf({ path: 'relative\\dir' }), BadRequest);
  assert.throws(() => openRequestOf({ path: 'relative/dir' }), BadRequest);
  assert.throws(() => openRequestOf({ path: path.join(dir, 'absent') }), BadRequest);
  assert.throws(() => openRequestOf({ path: `${dir}\0x` }), BadRequest);
  const file = path.join(dir, 'f.txt');
  fs.writeFileSync(file, 'x');
  assert.throws(() => openRequestOf({ path: file }), BadRequest);
});

test('absolute means rooted with a drive or UNC share on Windows', () => {
  assert.ok(isAbsolutePath('C:\\work', true));
  assert.ok(isAbsolutePath('c:/work', true));
  assert.ok(isAbsolutePath('\\\\server\\share', true));
  assert.ok(!isAbsolutePath('\\work', true));
  assert.ok(!isAbsolutePath('C:work', true));
  assert.ok(!isAbsolutePath('/work', true));
  assert.ok(isAbsolutePath('/work', false));
  assert.ok(!isAbsolutePath('work', false));
});

test('rejects an oversized prompt', () => {
  assert.throws(() => openRequestOf({ path: dir, prompt: 'x'.repeat(MAX_PROMPT_CHARS + 1) }), BadRequest);
  assert.equal(openRequestOf({ path: dir, prompt: 'x'.repeat(MAX_PROMPT_CHARS) }).prompt?.length, MAX_PROMPT_CHARS);
});

test('parses args and env', () => {
  const request = parseOpenRequest(body({ args: ['--plugin-dir', 'C:\\a b'], env: { FOO: 'x y', EMPTY: '' } }));
  assert.deepEqual(request.args, ['--plugin-dir', 'C:\\a b']);
  assert.deepEqual(request.env, { FOO: 'x y', EMPTY: '' });
});

test('parses an optional agent', () => {
  assert.equal(parseOpenRequest(body({ agent: 'codex' })).agent, 'codex');
  assert.equal(parseOpenRequest(body({})).agent, undefined);
  assert.equal(parseOpenRequest(body({ agent: null })).agent, undefined);
  for (const agent of [1, '  ', ['codex']]) {
    assert.throws(() => parseOpenRequest(body({ agent })), BadRequest, JSON.stringify(agent));
  }
});

test('focus is an optional boolean that defaults to false', () => {
  assert.equal(parseOpenRequest(body({})).focus, false);
  assert.equal(parseOpenRequest(body({ focus: null })).focus, false);
  assert.equal(parseOpenRequest(body({ focus: true })).focus, true);
  assert.equal(parseOpenRequest(body({ focus: false })).focus, false);
  for (const focus of ['true', 1, {}]) assert.throws(() => parseOpenRequest(body({ focus })), BadRequest, JSON.stringify(focus));
  assert.equal(openRequestOf({ path: dir }).focus, false);
});

test('parses an optional model and via', () => {
  const request = parseOpenRequest(body({ model: 'anthropic/claude-sonnet-4.5:beta', via: 'ori' }));
  assert.equal(request.model, 'anthropic/claude-sonnet-4.5:beta');
  assert.equal(request.via, 'ori');
  assert.equal(parseOpenRequest(body({ via: 'direct' })).via, 'direct');
  const bare = parseOpenRequest(body({}));
  assert.equal(bare.model, undefined);
  assert.equal(bare.via, undefined);
  assert.equal(parseOpenRequest(body({ model: null, via: null })).model, undefined);
  for (const bad of [{ model: '' }, { model: 'has space' }, { model: 'a;b' }, { model: 'x'.repeat(201) }, { model: 1 }, { via: 'cloud' }, { via: 'ORI' }, { via: 1 }]) {
    assert.throws(() => parseOpenRequest(body(bad)), BadRequest, JSON.stringify(bad));
  }
  assert.equal(parseOpenRequest(body({ model: 'x'.repeat(200) })).model?.length, 200);
});

test('an ori: agent name opens its base agent through Ori', () => {
  for (const extra of [{}, { via: 'ori' }]) {
    const request = parseOpenRequest(body({ agent: 'ori:claude', ...extra }));
    assert.deepEqual([request.agent, request.via], ['claude', 'ori']);
  }
  assert.throws(() => parseOpenRequest(body({ agent: 'ori:claude', via: 'direct' })), new BadRequest("agent ori:claude opens through Ori, so via must be 'ori' or left out"));
  assert.throws(() => parseOpenRequest(body({ agent: 'ori: ' })), new BadRequest('agent ori:  names no agent after ori:'));
});

test('args and env are optional', () => {
  const request = parseOpenRequest(body({}));
  assert.deepEqual(request.args, []);
  assert.deepEqual(request.env, {});
  assert.deepEqual(parseOpenRequest(body({ args: null, env: null })).args, []);
});

test('rejects bad args and env', () => {
  const bad: Record<string, unknown>[] = [
    { args: '--x' },
    { args: [1] },
    { args: [['x']] },
    { args: ['a\0b'] },
    { env: ['A'] },
    { env: { A: 1 } },
    { env: { 'A=B': 'x' } },
    { env: { 'A B': 'x' } },
    { env: { '': 'x' } },
    { env: { JEDITERM_SOURCE: 'x' } },
    { env: { ide_agent_tabs_id: 'x' } },
    { env: { IDE_AGENT_TABS_ARG_0: 'x' } },
    { env: { JEDITERM_SOURCE_ARGS: 'x' } },
    { env: { A: 'x'.repeat(MAX_PROMPT_CHARS + 1) } },
  ];
  for (const fields of bad) {
    assert.throws(() => parseOpenRequest(body(fields)), BadRequest, JSON.stringify(fields));
  }
  assert.throws(() => openRequestOf({ path: dir, args: Array(MAX_ENTRIES + 1).fill('x') }), BadRequest);
  assert.throws(() => openRequestOf({ path: dir, args: ['x'.repeat(MAX_PROMPT_CHARS + 1)] }), BadRequest);
  assert.throws(() => openRequestOf({ path: dir, env: { A: 'x\0y' } }), BadRequest);
  const many = Object.fromEntries(Array.from({ length: MAX_ENTRIES + 1 }, (_, i) => [`V${i}`, 'x']));
  assert.throws(() => openRequestOf({ path: dir, env: many }), BadRequest);
  openRequestOf({ path: dir, args: Array(MAX_ENTRIES).fill('x') });
});

test('close takes a string id and an optional closeWindow', () => {
  assert.deepEqual(parseClose('{"id":"abc"}'), { id: 'abc', closeWindow: false });
  assert.deepEqual(parseClose('{"id":"abc","closeWindow":true}'), { id: 'abc', closeWindow: true });
  assert.deepEqual(parseClose('{"id":"abc","closeWindow":null}'), { id: 'abc', closeWindow: false });
  for (const bad of ['', '{}', '{"id":""}', '{"id":"  "}', '{"id":7}', '[]', 'nope', '{"id":"abc","closeWindow":"yes"}']) {
    assert.throws(() => parseClose(bad), BadRequest, bad);
  }
});

test('same folder ignores a trailing separator, and case only on Windows', () => {
  assert.equal(sameFolder('/work/repo', '/work/repo/', false), true);
  assert.equal(sameFolder('/work/repo', '/work/repo/sub', false), false);
  assert.equal(sameFolder('/work/repo/sub', '/work/repo', false), false);
  assert.equal(sameFolder('/Work/Repo', '/work/repo', false), false);
  assert.equal(sameFolder('C:\\Work\\Repo', 'c:\\work\\repo\\', true), true);
});

test('input takes an id and one line of text', () => {
  assert.deepEqual(parseInput('{"id":"abc","text":"Agent Tabs: new message from codex 1a2b. Call read_messages."}'), {
    id: 'abc',
    text: 'Agent Tabs: new message from codex 1a2b. Call read_messages.',
  });
  assert.equal(parseInput(JSON.stringify({ id: 'abc', text: 'é'.repeat(MAX_INPUT_CHARS) })).text.length, MAX_INPUT_CHARS);
});

test('input rejects a missing id, missing text, long text and control characters', () => {
  const long = 'x'.repeat(MAX_INPUT_CHARS + 1);
  const bad: unknown[] = [
    {},
    { text: 'hi' },
    { id: '', text: 'hi' },
    { id: 'abc' },
    { id: 'abc', text: '' },
    { id: 'abc', text: '  ' },
    { id: 'abc', text: 7 },
    { id: 'abc', text: long },
    ...['\r', '\n', '\t', '\u001b', '\u0000', '\u007f', '\u009b'].map(c => ({ id: 'abc', text: `a${c}b` })),
  ];
  for (const body of bad) assert.throws(() => parseInput(JSON.stringify(body)), BadRequest, JSON.stringify(body));
  for (const raw of ['', '[]', 'nope']) assert.throws(() => parseInput(raw), BadRequest, raw);
});

test('list accepts an empty body or an object', () => {
  parseEmpty('');
  parseEmpty('{}');
  assert.throws(() => parseEmpty('[]'), BadRequest);
  assert.throws(() => parseEmpty('nope'), BadRequest);
});

test('plugin variables and the startup variables are reserved', () => {
  for (const name of ['JEDITERM_SOURCE', 'jediterm_source_args', 'IDE_AGENT_TABS_ID', 'IDE_AGENT_TABS_ARG_0', 'ide_agent_tabs_argc']) {
    assert.ok(isReservedEnv(name), name);
  }
  assert.ok(!isReservedEnv('CLAUDE_CODE_USE_BEDROCK'));
});

test('closest base picks the deepest containing folder', () => {
  const a = path.join(dir, 'work');
  const b = path.join(a, 'repo');
  const c = path.join(dir, 'other');
  assert.equal(closestBase(path.join(b, 'sub'), [a, b, c]), 1);
  assert.equal(closestBase(path.join(a, 'x'), [a, b]), 0);
  assert.equal(closestBase(b, [a, b]), 1);
  assert.equal(closestBase(path.join(dir, 'none'), [a, b, c]), undefined);
  assert.equal(closestBase(`${a}-sibling`, [a]), undefined);
});

test('closest base ignores case on Windows', () => {
  assert.equal(closestBase('c:\\WORK\\Repo', ['C:\\work', 'C:\\work\\repo'], true), 1);
  assert.equal(closestBase('C:\\work\\x', ['C:\\'], true), 0);
  assert.equal(closestBase('/Work/repo', ['/work'], false), undefined);
  if (onWindows) assert.equal(closestBase('c:\\WORK', ['C:\\work\\']), 0);
});
