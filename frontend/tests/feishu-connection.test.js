import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildSync } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { FEISHU_SETUP_URL, feishuBinding, feishuBody, feishuConnectionStatus, feishuDraft, feishuIssue, feishuSenderIds, rebaseFeishuDraft, roomFeishuSummary, safeFeishuError } from '../src/feishu-state.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const compiled = buildSync({ stdin: { contents: 'export {default as FeishuConnection, FeishuAllGroupsMatrix, FeishuConfigurationForm, FeishuConnectionOverview, FeishuRecentReceipts} from "./src/components/FeishuConnection.jsx"; export {default as GroupFeishuDialog, GroupFeishuAccess, FeishuReuseChoices} from "./src/components/GroupFeishuDialog.jsx"; export {FeishuBindingPermissions, FeishuReceiptList, RECEIPT_STATES, padLatin, receiptTimeLabel, selectFeishuReceipts, useFeishuChatDiscovery} from "./src/components/FeishuShared.jsx"; export {feishuApi} from "./src/feishu-api.js"; export {machineInfo} from "./src/machine.js";', resolveDir: root }, bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false, external: ['react', 'react/jsx-runtime'], define: { 'import.meta.env': '{}' }, loader: { '.css': 'empty' } });
const filename = path.join(root, 'tests/feishu-virtual.cjs');
const module = new Module(filename); module.paths = Module._nodeModulePaths(path.dirname(filename)); module._compile(compiled.outputFiles[0].text, filename);
const { FeishuConnection, FeishuAllGroupsMatrix, FeishuConfigurationForm, FeishuConnectionOverview, FeishuRecentReceipts, GroupFeishuDialog, GroupFeishuAccess, FeishuReuseChoices, FeishuBindingPermissions, FeishuReceiptList, RECEIPT_STATES, padLatin, receiptTimeLabel, selectFeishuReceipts, useFeishuChatDiscovery, feishuApi, machineInfo } = module.exports;
const binding = { chat_id: 'oc_allowed', name: 'Work group', project_id: 'project-a', room_id: 'room-a', allowed_sender_ids: ['ou_owner'], allow_native: false, natural_language_tasks: false };
const config = { app_id: 'cli_myapp', enabled: true, has_app_secret: true, bindings: [binding], edit_revision: 'initial-test-version' };

test('Feishu drafts never restore credentials or arbitrary server fields and body preserves only explicit grants', () => {
  const draft = feishuDraft({ ...config, app_secret: 'server-private-value', token: 'server-token', bindings: [{ ...binding, hidden: 'private', allow_native: undefined }] });
  assert.equal(draft.app_secret, ''); assert.equal(draft.has_app_secret, true);
  assert.equal('token' in draft, false); assert.equal('hidden' in draft.bindings[0], false);
  assert.equal(draft.bindings[0].allow_native, false);
  const body = feishuBody({ ...draft, arbitrary_url: 'https://attacker.invalid', bindings: [{ ...draft.bindings[0], sender_text: 'not sent' }] });
  assert.deepEqual(body, { enabled: true, app_id: 'cli_myapp', owner_sender_ids: [], bindings: [binding] });
  assert.equal('app_secret' in body, false); assert.equal('has_app_secret' in body, false); assert.equal('original_app_id' in body, false);
  assert.equal(feishuBody({ ...draft, app_secret: ' replacement ' }).app_secret, 'replacement');
  assert.deepEqual(feishuSenderIds('ou_a\nou_b,ou_a， ou_c'), ['ou_a', 'ou_b', 'ou_c']);
  assert.equal(feishuBinding().allow_native, false);
  assert.equal(feishuBinding().natural_language_tasks, false);
  assert.equal(feishuBody({ ...draft, bindings: [{ ...binding, natural_language_tasks: true }] }).bindings[0].natural_language_tasks, true);
});

test('Feishu validation permits a discovery-only listener and validates explicit chat destinations', () => {
  assert.equal(feishuIssue(feishuDraft(config)), '');
  assert.match(feishuIssue(feishuDraft()), /App ID/);
  assert.match(feishuIssue({ ...feishuDraft(config), has_app_secret: false }), /App Secret/);
  assert.match(feishuIssue({ ...feishuDraft(config), app_id: 'cli_other' }), /更换 App ID/);
  assert.equal(feishuIssue({ ...feishuDraft(config), app_id: 'cli_other', app_secret: 'new-value' }), '');
  assert.equal(feishuIssue({ ...feishuDraft(config), bindings: [] }), '');
  assert.match(feishuIssue({ ...feishuDraft(config), bindings: [{ ...binding, room_id: '' }] }), /项目群/);
  assert.match(feishuIssue({ ...feishuDraft(config), bindings: [binding, binding] }), /只能绑定一个/);
  assert.equal(feishuIssue({ ...feishuDraft(config), enabled: false, bindings: [] }), '');
});

test('Feishu actual configuration form uses password-only entry and explicit chat/sender/native controls', () => {
  const draft = feishuDraft({ ...config, app_secret: 'never-return-this-secret' });
  const html = renderToStaticMarkup(React.createElement(FeishuConfigurationForm, { draft, projects: [{ id: 'project-a', name: 'My project' }], chats: [{ chat_id: binding.chat_id, name: binding.name }], onChange() {}, onSave() {} }));
  assert.match(html, /aria-label="飞书 App Secret" type="password"/); assert.match(html, /留空保留/);
  assert.doesNotMatch(html, /never-return-this-secret|localStorage/);
  assert.match(html, /允许的飞书会话/); assert.match(html, /oc_allowed/); assert.match(html, /My project/); assert.match(html, /room-a/);
  assert.match(html, /允许的用户 Open ID/); assert.match(html, /允许此会话触发这台电脑原生 Agent/);
  assert.match(html, /<input type="checkbox"\/><span>允许此会话触发/); assert.match(html, /保存飞书设置/);
});

test('actual Feishu status view distinguishes saved credentials from real connection and message delivery', () => {
  const render = (props = {}) => renderToStaticMarkup(React.createElement(FeishuConnectionOverview, { connection: { config, status: { state: 'connecting', reason: '等待长连接' } }, onRefresh() {}, onTest() {}, onDiscover() {}, ...props }));
  const fresh = render({ connection: { config: {}, status: { state: 'not_configured' } } });
  assert.match(fresh, /未配置/); assert.doesNotMatch(fresh, /class="connection-state verified"/);
  assert.equal(feishuConnectionStatus({ state: 'connected' }, { ...config, enabled: false }), '已停用');
  assert.match(render(), /正在连接/); assert.doesNotMatch(render(), /class="connection-state verified"/);
  assert.match(render({ connection: { config, status: { state: 'connected' } } }), /class="connection-state verified">长连接在线/);
  const failed = render({ error: '服务无法访问' });
  assert.match(failed, /状态未确认/); assert.match(failed, /role="alert"/); assert.match(failed, /重新读取/);
  assert.match(fresh, /im.message.receive_v1/); assert.match(fresh, /\/modeldesk status/); assert.match(fresh, /\/modeldesk cancel/);
  assert.match(fresh, /\/modeldesk task/); assert.match(fresh, /\/modeldesk continue/); assert.match(fresh, /只沿用你指定任务的历史和成果/);
  const unbound = render({ connection: { config: { ...config, bindings: [] }, status: { state: 'connected' } } });
  assert.match(unbound, /已连接，但尚未允许任何聊天/); assert.match(unbound, /未绑定会话不会执行指令/);
  assert.match(fresh, /成果回执确认交付/); assert.match(fresh, /官方长连接配置指南/);
  assert.ok(fresh.includes(FEISHU_SETUP_URL));
  const remote = render({ remote: true }); assert.match(remote, /请在这台电脑设置/); assert.doesNotMatch(remote, /验证已保存的应用凭据/);
  assert.equal(safeFeishuError('failed for exact-secret', 'exact-secret'), 'failed for [密钥已隐藏]');
});

// A macOS host reports itself through status.platform; the Feishu copy must
// follow it (Mac labels) instead of the neutral fallback. The neutral branch
// stays covered by the assertions above; both host shapes are pinned here.
test('Feishu host copy follows the platform report on macOS and stays neutral without one', () => {
  const macStatus = { platform: { system: 'Darwin', is_macos: true, is_linux: false, is_windows: false, has_native_muse_bridge: true, machine_label: '\u8fd9\u53f0 Mac', machine_short: 'Mac' } };
  const mac = machineInfo(macStatus);
  assert.equal(mac.label, '\u8fd9\u53f0 Mac'); assert.equal(mac.short, 'Mac'); assert.equal(mac.isMacos, true);
  const form = renderToStaticMarkup(React.createElement(FeishuConfigurationForm, { draft: feishuDraft(config), machine: mac, onChange() {} }));
  assert.match(form, /\u5bc6\u94a5\u4ec5\u4fdd\u5b58\u5728\u8fd9\u53f0 Mac\u7684\u670d\u52a1\u4e2d/);
  assert.match(form, /\u5141\u8bb8\u6b64\u4f1a\u8bdd\u89e6\u53d1Mac\u539f\u751f Agent\uff08\u5982 Muse\uff09/);
  assert.doesNotMatch(form, /\u8fd9\u53f0\u7535\u8111/);
  const overview = renderToStaticMarkup(React.createElement(FeishuConnectionOverview, { connection: { config, status: { state: 'connected' } }, machine: mac, onRefresh() {}, onTest() {}, onDiscover() {} }));
  assert.match(overview, /ModelDesk \u5728\u8fd9\u53f0 Mac\u6267\u884c/);
  assert.match(overview, /Mac\u4e0e ModelDesk \u670d\u52a1\u9700\u8981\u4fdd\u6301\u8fd0\u884c\u5e76\u8054\u7f51/);
  const remoteOverview = renderToStaticMarkup(React.createElement(FeishuConnectionOverview, { connection: { config: {}, status: { state: 'not_configured' } }, remote: true, machine: mac, onRefresh() {}, onTest() {}, onDiscover() {} }));
  assert.match(remoteOverview, /\u8bf7\u5728Mac\u8bbe\u7f6e/);
  assert.doesNotMatch(remoteOverview, /\u8bf7\u5728\u8fd9\u53f0\u7535\u8111\u8bbe\u7f6e/);
});

test('Feishu API uses fixed local endpoints and transmits changed credentials only on explicit save', async () => {
  const previous = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, options) => { calls.push({ url, ...options }); return { ok: true, json: async () => ({ config, status: { state: 'disabled' } }) }; };
  try {
    await assert.rejects(feishuApi.save({}, ''), /未提供飞书设置版本/);
    await feishuApi.get(); await feishuApi.save(feishuBody(feishuDraft(config)), config.edit_revision); await feishuApi.test(); await feishuApi.chats('page + one');
    assert.deepEqual(calls.map((call) => [new URL(call.url).pathname + new URL(call.url).search, call.method]), [
      ['/api/feishu', 'GET'], ['/api/feishu', 'PUT'], ['/api/feishu/test', 'POST'], ['/api/feishu/chats?page_token=page%20%2B%20one', 'GET'],
    ]);
    assert.equal('app_secret' in JSON.parse(calls[1].body), false);
    assert.equal(calls[1].headers['X-ModelDesk-Feishu-Revision'], config.edit_revision);
    assert.equal(calls[2].body, undefined);
    globalThis.fetch = async () => ({ ok: false, status: 403, json: async () => ({ detail: '仅可在 Mac 配置' }) });
    await assert.rejects(feishuApi.get(), /仅可在 Mac 配置/);
    globalThis.fetch = async () => { throw new Error('offline'); };
    await assert.rejects(feishuApi.get(), /暂时无法访问/);
  } finally { globalThis.fetch = previous; }
});

test('retry matches bindings by chat ID, keeping other windows’ grants, additions, removals and order', () => {
  const b = { ...binding, chat_id: 'oc_b' };
  const removed = { ...binding, chat_id: 'oc_removed' };
  const added = { ...binding, chat_id: 'oc_added', allow_native: true };
  const base = feishuDraft({ ...config, bindings: [binding, b, removed] });
  const draft = feishuDraft({ ...config, bindings: [{ ...binding, name: 'my draft' }, b, removed] });
  const latest = feishuDraft({ ...config, edit_revision: 'fresh', bindings: [added, { ...b, allowed_sender_ids: ['ou_new'] }, binding] });
  const result = rebaseFeishuDraft(base, draft, latest);
  assert.deepEqual(result.conflicts, []);
  assert.deepEqual(result.draft.bindings, [latest.bindings[0], latest.bindings[1], draft.bindings[0]]);
  assert.equal(result.draft.edit_revision, 'fresh');
});

test('concurrent edits of a binding, a deleted binding, or a secret require explicit reconciliation', () => {
  const base = feishuDraft(config);
  const mine = feishuDraft({ ...config, bindings: [{ ...binding, name: 'my draft' }] });
  const latest = feishuDraft({ ...config, bindings: [{ ...binding, room_id: 'different-room', allow_native: true }] });
  const edited = rebaseFeishuDraft(base, mine, latest);
  assert.deepEqual(edited.conflicts, ['会话 oc_allowed']);
  assert.deepEqual(edited.draft.bindings, latest.bindings);
  assert.deepEqual(rebaseFeishuDraft(base, mine, { ...latest, bindings: [] }).conflicts, edited.conflicts);
  const secret = rebaseFeishuDraft(base, { ...mine, app_secret: 'new-value' }, base);
  assert.deepEqual(secret.conflicts, ['App Secret']);
  assert.equal(secret.draft.app_secret, '');
  assert.deepEqual(secret.draft.bindings, mine.bindings);
  const otherBot = rebaseFeishuDraft(base, mine, { ...latest, app_id: 'cli_other' });
  assert.equal(otherBot.changedBot, true);
  assert.deepEqual(otherBot.draft.bindings, latest.bindings);
  const renamed = feishuDraft({ ...config, bindings: [{ ...binding, chat_id: 'oc_renamed' }] });
  const moved = rebaseFeishuDraft(base, renamed, latest);
  assert.deepEqual(moved.conflicts, ['新增与移除的会话']);
  assert.deepEqual(moved.draft.bindings, latest.bindings);
});

test('Feishu receipt renderer exposes bounded actual delivery failures separately from task completion', () => {
  const records = [
    { id: 'oldest', state: 'delivered', reason: 'Too old to show', updated_at: '2026-11-01T00:00:00Z' },
    ...['received', 'dispatching', 'monitoring', 'delivered', 'needs_attention'].map((state, index) => ({ id: `r-${index}`, state, reason: state === 'needs_attention' ? '文件过大，飞书尚未收到完整成果' : `Actual ${state} receipt`, chat_id: 'oc_allowed', job_id: `job-${index}`, prompt: 'never-render-original-prompt', app_secret: 'never-render-private-field', updated_at: `2026-11-02T0${index}:00:00Z` })),
  ];
  const html = renderToStaticMarkup(React.createElement(FeishuRecentReceipts, { recent: records }));
  assert.match(html, /<details class="feishu-recent-receipts"><summary>最近指令与回传（5）/);
  assert.doesNotMatch(html, /<details[^>]*open|Too old to show|never-render-original-prompt|never-render-private-field/);
  assert.match(html, /文件过大，飞书尚未收到完整成果/); assert.match(html, /收发需要处理/); assert.match(html, /回传已确认/);
  assert.match(html, /正在等待任务/); assert.match(html, /正在派发/); assert.match(html, /已接收指令/);
  assert.match(html, /关联任务：job-4/); assert.match(html, /飞书会话：oc_allowed/);
  const renderShortcut = (recent) => renderToStaticMarkup(React.createElement(FeishuRecentReceipts, { recent, onOpenTodo() {} }));
  assert.match(renderShortcut(records), /查看飞书任务/);
  assert.doesNotMatch(renderShortcut([{ id: 'status', state: 'delivered' }]), /查看飞书任务/);
  assert.ok(html.indexOf('文件过大') < html.indexOf('Actual delivered receipt'));
  assert.deepEqual(records.map((record) => record.id), ['oldest', 'r-0', 'r-1', 'r-2', 'r-3', 'r-4']);
  const empty = renderToStaticMarkup(React.createElement(FeishuRecentReceipts));
  assert.match(empty, /暂无指令回执/); assert.doesNotMatch(empty, /回传已确认/);
  for (const [state, label] of [['attention', '任务有待处理事项'], ['rejected', '指令已拒绝']]) assert.match(renderToStaticMarkup(React.createElement(FeishuRecentReceipts, { recent: [{ id: state, state, reason: 'Actual reason' }] })), new RegExp(label));
});

test('Feishu owner allowlist is normalized, validated and only enters the body when configured', () => {
  const draft = feishuDraft({ ...config, owner_sender_ids: ['ou_owner1', 'ou_owner1', 'ou_owner2'] });
  assert.deepEqual(draft.owner_sender_ids, ['ou_owner1', 'ou_owner2']);
  assert.equal(draft.owner_text, undefined);
  assert.deepEqual(feishuDraft({ ...config, owner_sender_ids: 'not-a-list' }).owner_sender_ids, []);
  const body = feishuBody({ ...draft, owner_text: 'never-sent' });
  assert.deepEqual(body.owner_sender_ids, ['ou_owner1', 'ou_owner2']);
  const parsed = feishuBody({ ...draft, owner_sender_ids: feishuSenderIds('ou_owner3\nou_owner4,ou_owner3') });
  assert.deepEqual(parsed.owner_sender_ids, ['ou_owner3', 'ou_owner4']);
  assert.equal(feishuBody(feishuDraft(config)).owner_sender_ids.length, 0);
});

test('Feishu owner validation rejects malformed ids and enforces the cap of ten', () => {
  const base = feishuDraft(config);
  assert.equal(feishuIssue({ ...base, owner_sender_ids: ['ou_ok'] }), '');
  assert.match(feishuIssue({ ...base, owner_sender_ids: ['not_ou'] }), /管理员 Open ID/);
  assert.match(feishuIssue({ ...base, owner_sender_ids: ['ou_ok', 'cli_bad'] }), /管理员 Open ID/);
  assert.match(feishuIssue({ ...base, owner_sender_ids: Array.from({ length: 11 }, (_, i) => `ou_cap${i}`) }), /最多 10 个/);
  assert.equal(feishuIssue({ ...base, owner_sender_ids: Array.from({ length: 10 }, (_, i) => `ou_cap${i}`) }), '');
});

test('Feishu configuration form exposes the owner allowlist with p2p-only self-service wording', () => {
  const draft = feishuDraft({ ...config, owner_sender_ids: ['ou_owner1'] });
  const html = renderToStaticMarkup(React.createElement(FeishuConfigurationForm, { draft, projects: [{ id: 'project-a', name: 'My project' }], chats: [], onChange() {}, onSave() {} }));
  assert.match(html, /aria-label="飞书自助开通管理员 Open ID"/);
  assert.match(html, /ou_owner1/);
  assert.match(html, /\/modeldesk setup/);
  assert.match(html, /私聊/);
  assert.match(html, /留空则完全关闭/);
  assert.match(html, /最多 10 个/);
  const noOwners = renderToStaticMarkup(React.createElement(FeishuConfigurationForm, { draft: feishuDraft(config), projects: [], chats: [], onChange() {}, onSave() {} }));
  assert.match(noOwners, /留空则完全关闭飞书内自助开通/);
});

test('roomFeishuSummary resolves direct bindings, all-groups coverage, offline, unbound and unconfigured states', () => {
  const onlineStatus = { state: 'connected' };
  const direct = roomFeishuSummary({ config, status: onlineStatus }, 'project-a', 'room-a');
  assert.equal(direct.configured, true);
  assert.equal(direct.enabled, true);
  assert.equal(direct.online, true);
  assert.equal(direct.directBindings.length, 1);
  assert.equal(direct.allGroupsBindings.length, 0);
  assert.equal(direct.bound, true);
  assert.equal(direct.connected, true);
  assert.equal(direct.statusLabel, '已连接');

  const allGroupsConfig = { ...config, bindings: [{ ...binding, allow_all_groups: true }] };
  const covered = roomFeishuSummary({ config: allGroupsConfig, status: onlineStatus }, 'project-b', 'room-b');
  assert.equal(covered.directBindings.length, 0);
  assert.equal(covered.allGroupsBindings.length, 1);
  assert.equal(covered.bound, true);
  assert.equal(covered.connected, true);
  assert.equal(covered.statusLabel, '已连接');

  const directWithAllGroups = roomFeishuSummary({ config: allGroupsConfig, status: onlineStatus }, 'project-a', 'room-a');
  assert.equal(directWithAllGroups.directBindings.length, 1);
  assert.equal(directWithAllGroups.allGroupsBindings.length, 0);

  const offline = roomFeishuSummary({ config, status: { state: 'reconnecting' } }, 'project-a', 'room-a');
  assert.equal(offline.online, false);
  assert.equal(offline.bound, true);
  assert.equal(offline.connected, false);
  assert.equal(offline.statusLabel, '已绑定（未在线）');

  const disabled = roomFeishuSummary({ config: { ...config, enabled: false }, status: onlineStatus }, 'project-a', 'room-a');
  assert.equal(disabled.online, false);
  assert.equal(disabled.statusLabel, '已绑定（未在线）');

  const unbound = roomFeishuSummary({ config, status: onlineStatus }, 'project-b', 'room-b');
  assert.equal(unbound.configured, true);
  assert.equal(unbound.bound, false);
  assert.equal(unbound.connected, false);
  assert.equal(unbound.statusLabel, '未连接');

  const unconfigured = roomFeishuSummary({ config: {}, status: { state: 'not_configured' } }, 'project-a', 'room-a');
  assert.equal(unconfigured.configured, false);
  assert.equal(unconfigured.statusLabel, '未配置机器人');

  const defensive = roomFeishuSummary([], null, 'room-x');
  assert.equal(defensive.configured, false);
  assert.equal(defensive.connected, false);
  assert.equal(defensive.statusLabel, '未配置机器人');
});

test('feishuBody omits false multi-group flags for compatibility and emits them when enabled', () => {
  const baseDraft = feishuDraft(config);
  assert.equal(baseDraft.bindings[0].allow_all_groups, false);
  assert.equal(baseDraft.bindings[0].push_group_results, false);
  const defaultBody = feishuBody(baseDraft);
  assert.deepEqual(Object.keys(defaultBody.bindings[0]).sort(), ['allow_native', 'allowed_sender_ids', 'chat_id', 'name', 'natural_language_tasks', 'project_id', 'room_id']);

  const enabledBody = feishuBody({
    ...baseDraft,
    bindings: [{ ...baseDraft.bindings[0], allow_all_groups: true, push_group_results: true }],
  });
  assert.equal(enabledBody.bindings[0].allow_all_groups, true);
  assert.equal(enabledBody.bindings[0].push_group_results, true);
});

test('feishuApi room binding endpoints construct expected URLs, methods and payloads', async () => {
  const previous = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push({ url, ...options });
    return { ok: true, json: async () => ({ config, status: { state: 'connected' }, rooms: [] }) };
  };
  try {
    await feishuApi.rooms();
    await feishuApi.saveRoomBinding('room/1', { chat_id: 'oc_1', allow_all_groups: true });
    await feishuApi.removeRoomBinding('room/1', 'oc_1', 'proj a');
    await feishuApi.removeRoomBinding('room-2', 'oc_2', null);
    assert.deepEqual(
      calls.map((call) => [new URL(call.url).pathname + new URL(call.url).search, call.method]),
      [
        ['/api/feishu/rooms', 'GET'],
        ['/api/feishu/rooms/room%2F1/binding', 'PUT'],
        ['/api/feishu/rooms/room%2F1/binding/oc_1?project_id=proj%20a', 'DELETE'],
        ['/api/feishu/rooms/room-2/binding/oc_2', 'DELETE'],
      ],
    );
    assert.deepEqual(JSON.parse(calls[1].body), { chat_id: 'oc_1', allow_all_groups: true });
  } finally {
    globalThis.fetch = previous;
  }
});

test('FeishuConfigurationForm, FeishuConnectionOverview, FeishuAllGroupsMatrix and GroupFeishuDialog expose multi-group controls', () => {
  const formHtml = renderToStaticMarkup(React.createElement(FeishuConfigurationForm, {
    draft: feishuDraft({ ...config, bindings: [{ ...binding, allow_all_groups: true, push_group_results: true }] }),
    projects: [{ id: 'project-a', name: 'My project' }],
    chats: [],
    onChange() {},
    onSave() {},
  }));
  assert.match(formHtml, /允许此会话访问与切换全部 ModelDesk 项目群/);
  assert.match(formHtml, /将本群在桌面端 \/ 自动化完成的成果自动推送到飞书/);
  assert.match(formHtml, /\/modeldesk groups/);

  const overviewHtml = renderToStaticMarkup(React.createElement(FeishuConnectionOverview, {
    connection: { config, status: { state: 'not_configured' } },
    onRefresh() {},
    onTest() {},
    onDiscover() {},
  }));
  assert.match(overviewHtml, /\/modeldesk groups/);
  assert.match(overviewHtml, /\/modeldesk use 序号或群名/);
  assert.match(overviewHtml, /\/modeldesk to 序号或群名 整理方案/);

  const rooms = [
    { id: 'room-a', project_id: 'project-a', project_name: '项目甲', title: '研发群', member_count: 4 },
    { id: 'room-b', project_id: 'project-b', project_name: '项目乙', title: '增长群', member_count: 3 },
  ];
  const matrixSingleHtml = renderToStaticMarkup(React.createElement(FeishuAllGroupsMatrix, {
    rooms,
    config,
    status: { state: 'connected' },
    onOpenGroupRoom() {},
    onEnableAllGroups() {},
    onAddRoomBinding() {},
  }));
  assert.match(matrixSingleHtml, /全部项目群飞书接入总览（已接入 1 \/ 总共 2 个群）/);
  assert.match(matrixSingleHtml, /一键开启「全部项目群接入」/);
  assert.match(matrixSingleHtml, /专属飞书绑定/);
  assert.match(matrixSingleHtml, /未接入/);
  assert.match(matrixSingleHtml, /打开群聊/);
  assert.match(matrixSingleHtml, /添加到绑定/);

  const matrixAllHtml = renderToStaticMarkup(React.createElement(FeishuAllGroupsMatrix, {
    rooms,
    config: { ...config, bindings: [{ ...binding, allow_all_groups: true }] },
    status: { state: 'connected' },
    onOpenGroupRoom() {},
    onEnableAllGroups() {},
    onAddRoomBinding() {},
  }));
  assert.match(matrixAllHtml, /全部项目群飞书接入总览（已接入 2 \/ 总共 2 个群）/);
  assert.doesNotMatch(matrixAllHtml, /一键开启「全部项目群接入」/);
  assert.match(matrixAllHtml, /全群机器人已接入/);

  const dialogHtml = renderToStaticMarkup(React.createElement(GroupFeishuDialog, {
    room: { id: 'room-b', title: '增长群' },
    projectId: 'project-b',
    access: { room_id: 'room-b', project_id: 'project-b', mode: 'none', status: 'connected' },
    onOpenFeishuSettings() {},
    onClose() {},
  }));
  assert.match(dialogHtml, /<dialog[^>]*closedby="any"/);
  assert.doesNotMatch(dialogHtml, /role="dialog"|aria-modal/);
  assert.match(dialogHtml, /飞书机器人连接/);
  assert.match(dialogHtml, /绑定或复用飞书会话/);
  assert.doesNotMatch(dialogHtml, /保存当前群飞书绑定|oc_allowed|ou_owner/);
});


test('paired room panel offers stable scoped commands and opens the verified private bot', () => {
  const roomId = '631207af-0178-4dbd-a6b0-e68827f6ddae';
  const access = {
    room_id: roomId,
    mode: 'all_groups',
    status: 'connected',
    destination: 'private',
    switch_command: `/modeldesk use ${roomId}`,
    bot_url: 'https://applink.feishu.cn/client/bot/open?appId=cli_myapp',
  };
  const panel = (data) => renderToStaticMarkup(React.createElement(GroupFeishuAccess, { access: data, remote: true }));
  const shared = panel(access);
  assert.ok(shared.includes(`/modeldesk use ${roomId}`));
  assert.ok(shared.includes(`/modeldesk to ${roomId} 任务内容`));
  assert.match(shared, /href="https:\/\/applink\.feishu\.cn\/client\/bot\/open\?appId=cli_myapp"/);
  assert.match(shared, /复制切换指令/);
  assert.doesNotMatch(shared, /配置飞书机器人|管理飞书会话绑定|Chat ID/);
  const group = panel({ ...access, mode: 'direct', destination: 'group', switch_command: null, bot_url: null });
  assert.match(group, /@ 机器人/);
  assert.match(group, /\/modeldesk task 任务内容/);
  assert.doesNotMatch(group, /打开飞书机器人|复制切换指令/);
  const offline = panel({ ...access, status: 'disconnected', switch_command: null, bot_url: null });
  assert.match(offline, /刷新连接状态/);
  assert.doesNotMatch(offline, /\/modeldesk (?:use|to|task)|打开飞书机器人/);
});

test('scoped room lookup has retry feedback and remote setup stays on the host', () => {
  const panel = (props) => renderToStaticMarkup(React.createElement(GroupFeishuAccess, props));
  assert.match(panel({}), /role="status">正在读取/);
  assert.match(panel({ error: '无法读取本群', remote: true }), /role="alert">无法读取本群.*重试/);
  const access = { status: 'not_configured', mode: 'none' };
  assert.match(panel({ access, remote: false }), /<button[^>]+>配置飞书机器人/);
  assert.doesNotMatch(panel({ access, remote: true }), /<button[^>]+>配置飞书机器人/);
});

test('local reuse offers one existing session immediately and requires a choice for several', () => {
  const reuse = (bindings) => renderToStaticMarkup(React.createElement(FeishuReuseChoices, { bindings, busy: false }));
  const single = reuse([binding]);
  assert.match(single, /Work group/);
  assert.doesNotMatch(single, /<select|disabled/);
  const several = reuse([binding, { ...binding, name: 'Another room', chat_id: 'oc_second' }]);
  assert.match(several, /<option value="" selected="">请选择会话/);
  assert.match(several, /<button[^>]+disabled="">开启全部项目群接入/);
  assert.match(several, /Another room · oc_second/);
  assert.doesNotMatch(several, /ou_owner/);
});

test('Feishu room access and existing-session reuse send only scoped requests', async () => {
  const savedFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push({ url: new URL(url), options });
    return new Response('{}');
  };
  try {
    const controller = new AbortController();
    await feishuApi.roomAccess('room/one', 'project A', controller.signal);
    await feishuApi.roomAccess('room-two', null);
    await feishuApi.enableAllGroups('room/one', 'oc_target', 'project A');
    assert.deepEqual(requests.map(({ url, options }) => [url.pathname + url.search, options.method]), [
      ['/api/groups/room%2Fone/feishu?project_id=project%20A', 'GET'],
      ['/api/groups/room-two/feishu', 'GET'],
      ['/api/feishu/rooms/room%2Fone/binding/oc_target/allow-all-groups', 'PUT'],
    ]);
    assert.equal(requests[0].options.signal, controller.signal);
    assert.equal(requests[0].options.body, undefined);
    assert.deepEqual(JSON.parse(requests[2].options.body), { project_id: 'project A' });
  } finally {
    globalThis.fetch = savedFetch;
  }
});

test('feishuApi.activateRoom posts scoped room activation payload', async () => {
  const savedFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push({ url: new URL(url), options });
    return { ok: true, json: async () => ({ activated: true, feishu_notified: true }) };
  };
  try {
    await feishuApi.activateRoom('room/1', 'proj A', { notify_feishu: true });
    await feishuApi.activateRoom('room-2', null);
    assert.deepEqual(
      calls.map(({ url, options }) => [url.pathname + url.search, options.method]),
      [
        ['/api/feishu/rooms/room%2F1/activate', 'POST'],
        ['/api/feishu/rooms/room-2/activate', 'POST'],
      ],
    );
    assert.deepEqual(JSON.parse(calls[0].options.body), { project_id: 'proj A', notify_feishu: true });
    assert.deepEqual(JSON.parse(calls[1].options.body), { project_id: null });
  } finally {
    globalThis.fetch = savedFetch;
  }
});

test('GroupFeishuAccess exposes local 1-click activate and natural-language tips while hiding activate on remote clients', () => {
  const access = {
    room_id: 'room-mst',
    project_id: 'proj-mst',
    mode: 'all_groups',
    status: 'connected',
    destination: 'private',
    switch_command: '/modeldesk use room-mst',
    bot_url: 'https://applink.feishu.cn/client/bot/open?appId=cli_myapp',
  };
  const localHtml = renderToStaticMarkup(React.createElement(GroupFeishuAccess, {
    access,
    roomTitle: 'MST项目群',
    remote: false,
    onActivate() {},
  }));
  assert.match(localHtml, /<button[^>]+>一键设为飞书当前默认群<\/button>/);
  assert.match(localHtml, /打开飞书机器人/);
  assert.match(localHtml, /在飞书里直接发自然语言（无需记群 ID）/);
  assert.match(localHtml, /直接发你的需求/);
  assert.match(localHtml, /切换群 MST项目群/);
  assert.match(localHtml, /找群 关键词/);
  assert.match(localHtml, /当前群/);
  assert.match(localHtml, /群列表/);
  assert.match(localHtml, /\/modeldesk use room-mst/);

  const activatingHtml = renderToStaticMarkup(React.createElement(GroupFeishuAccess, {
    access,
    roomTitle: 'MST项目群',
    remote: false,
    activating: true,
    onActivate() {},
  }));
  assert.match(activatingHtml, /disabled="">正在切换飞书默认群…<\/button>/);

  const remoteHtml = renderToStaticMarkup(React.createElement(GroupFeishuAccess, {
    access,
    roomTitle: 'MST项目群',
    remote: true,
    onActivate() {},
  }));
  assert.doesNotMatch(remoteHtml, /一键设为飞书当前默认群|正在切换飞书默认群/);
  assert.match(remoteHtml, /\/modeldesk use room-mst/);
  assert.match(remoteHtml, /复制切换指令/);
});

test('FeishuShared FeishuBindingPermissions unifies settings and dialog variants with host-aware copy', () => {
  assert.equal(typeof FeishuConnection, 'function');
  assert.equal(typeof useFeishuChatDiscovery, 'function');
  assert.equal(padLatin('Mac', { before: true, after: true }), ' Mac ');
  assert.equal(padLatin('这台电脑', { before: true, after: true }), '这台电脑');

  const mac = machineInfo({ platform: { system: 'Darwin', is_macos: true, machine_label: '这台 Mac', machine_short: 'Mac' } });
  const sample = feishuBinding({
    chat_id: 'oc_shared',
    allowed_sender_ids: ['ou_alice', 'ou_bob'],
    natural_language_tasks: true,
    allow_all_groups: true,
    push_group_results: true,
    allow_native: false,
  });

  const settingsHtml = renderToStaticMarkup(React.createElement(FeishuBindingPermissions, {
    binding: sample,
    machine: mac,
    senderAriaLabel: '飞书会话 1 允许的用户',
    onPatch() {},
  }));
  assert.match(settingsHtml, /<details class="feishu-binding-advanced"><summary>发起人限制与本机权限<\/summary>/);
  assert.match(settingsHtml, /aria-label="飞书会话 1 允许的用户"/);
  assert.match(settingsHtml, /ou_alice\nou_bob/);
  assert.match(settingsHtml, /直接用自然语言派发任务/);
  assert.match(settingsHtml, /允许此会话访问与切换全部 ModelDesk 项目群/);
  assert.match(settingsHtml, /将本群在桌面端 \/ 自动化完成的成果自动推送到飞书/);
  assert.match(settingsHtml, /\/modeldesk groups/);
  assert.match(settingsHtml, /<input type="checkbox"\/><span>允许此会话触发Mac原生 Agent（如 Muse）<\/span>/);
  assert.match(settingsHtml, /Mac 仍需解锁并授予所需权限/);

  const dialogNeutralHtml = renderToStaticMarkup(React.createElement(FeishuBindingPermissions, {
    binding: { ...sample, allow_native: true, sender_text: 'ou_custom\n' },
    variant: 'dialog',
    onPatch() {},
  }));
  assert.match(dialogNeutralHtml, /<div class="group-feishu-toggles">/);
  assert.match(dialogNeutralHtml, /<details class="group-feishu-advanced"><summary>发起人限制与本机权限<\/summary><div class="group-feishu-advanced-body">/);
  assert.match(dialogNeutralHtml, /<label for="[^"]+">允许的用户 Open ID（可选）<\/label><textarea id="[^"]+" rows="2"/);
  assert.doesNotMatch(dialogNeutralHtml, /aria-label=/);
  assert.match(dialogNeutralHtml, /ou_custom\n<\/textarea>/);
  assert.match(dialogNeutralHtml, /允许此会话触发这台电脑原生 Agent（如 Muse）/);
  assert.doesNotMatch(dialogNeutralHtml, /class="connection-help"|Mac/);

  const dialogMacHtml = renderToStaticMarkup(React.createElement(FeishuBindingPermissions, {
    binding: sample,
    machine: mac,
    variant: 'dialog',
    onPatch() {},
  }));
  assert.match(dialogMacHtml, /允许此会话触发Mac原生 Agent（如 Muse）/);
});

test('FeishuShared FeishuReceiptList and helpers unify bounded receipt rendering for global and room views', () => {
  assert.equal(RECEIPT_STATES.delivered, '回传已确认');
  assert.equal(receiptTimeLabel('not-a-date'), '');
  assert.ok(receiptTimeLabel('2026-11-02T05:30:00Z').length > 0);

  const raw = [
    { id: 'r-old', state: 'delivered', chat_id: 'oc_room', reason: 'Oldest hidden', updated_at: '2026-11-01T00:00:00Z' },
    { id: 'r-other', state: 'delivered', chat_id: 'oc_other', reason: 'Other chat', updated_at: '2026-11-03T00:00:00Z' },
    { id: 'r-ok', state: 'delivered', chat_id: 'oc_room', job_id: 'job-1', reason: 'Delivered ok', updated_at: '2026-11-02T01:00:00Z' },
    { id: 'r-issue', state: 'needs_attention', chat_id: 'oc_room', job_id: 'job-2', reason: 'Upload blocked', updated_at: '2026-11-02T02:00:00Z' },
    { id: 'r-unknown', state: 'mystery', chat_id: 'oc_room', updated_at: '2026-11-02T03:00:00Z' },
  ];
  const filtered = selectFeishuReceipts(raw, { chatIds: new Set(['oc_room']), limit: 3 });
  assert.deepEqual(filtered.map((item) => item.id), ['r-unknown', 'r-issue', 'r-ok']);
  assert.deepEqual(selectFeishuReceipts(raw, { chatIds: new Set() }), []);

  const roomHtml = renderToStaticMarkup(React.createElement(FeishuReceiptList, {
    records: filtered,
    issueClassName: 'issue',
  }));
  assert.match(roomHtml, /<strong class="">状态待核对<\/strong>/);
  assert.match(roomHtml, /<strong class="issue">收发需要处理<\/strong>/);
  assert.match(roomHtml, /<strong class="">回传已确认<\/strong>/);
  assert.match(roomHtml, /<code>飞书会话：oc_room<\/code><code>关联任务：job-2<\/code>/);
  assert.ok(roomHtml.indexOf('Upload blocked') < roomHtml.indexOf('Delivered ok'));

  const emptyRoomHtml = renderToStaticMarkup(React.createElement(FeishuReceiptList, {
    records: [],
    emptyClassName: 'group-feishu-hint',
    emptyText: '暂无与本群绑定的飞书指令回执。',
  }));
  assert.equal(emptyRoomHtml, '<p class="group-feishu-hint">暂无与本群绑定的飞书指令回执。</p>');
});
