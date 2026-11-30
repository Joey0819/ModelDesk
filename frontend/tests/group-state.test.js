import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildSync } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  GROUP_HARNESS_MODES,
  groupMemberKind,
  groupMemberKindLabel,
  groupSelection,
  groupRuntimeRequest,
  buildGroupRuntimePrompt,
  buildMuseHandoffPrompt,
  extractGroupDeliverable,
  groupScopeKey,
  groupDraftKey,
  groupDispatchKey,
  createGroupDispatch,
  readGroupDispatch,
  groupDispatchReceiptMatches,
  groupDispatchIntentMatches,
  groupSubmissionKey,
  createGroupSubmission,
  groupSubmissionMatches,
  readGroupSelection,
  readGroupDraft,
  readGroupSubmission,
  documentOutputOptions,
  scopedRooms,
  mergeRoomJobs,
  groupMessageRequest,
  groupMessages,
  groupRecipients,
  groupRevisionSource,
  groupTimeline,
  groupDeliveryMode,
  detectComposerTrigger,
  detectMessageHandoffIntent,
  filterComposerSuggestions,
  applyMentionCandidate,
  formatQuoteReply,
} from '../src/group-state.js';
import { computeArtifactDiff, deriveRoomArtifacts, filterArtifactsByCategory } from '../src/artifacts.js';
import { applyEvent } from '../src/workbench-state.js';

const members = [{ id: 'writer', name: 'Writer', model: 'model-a', role: 'Draft the proposal' }, { id: 'reviewer', name: 'Reviewer', model: 'model-b', role: 'Check the evidence' }];
const room = { id: 'room-a', project_id: 'project-a', team_snapshot: { name: 'Team', members } };
const job = { id: 'job-a', project_id: 'project-a', group_room_id: 'room-a', group_team_snapshot: room.team_snapshot, prompt: 'Discuss our project', models: members.map((member) => member.model), status: 'complete', created_at: '2026-10-13T01:00:00Z', updated_at: '2026-10-13T01:01:00Z', result: { messages: [{ model: 'model-a', round: 1, content: 'Actual answer' }] } };

test('an unfinished runtime dispatch restores only its own scope and accepts the matching task receipt', () => {
  const body = { project_id: 'project-a', room_id: 'room-a', member_id: 'muse', prompt: 'original with frozen context' };
  const intent = { target: 'muse', prompt: 'original' };
  const attempt = createGroupDispatch({ target: 'muse', body, intent });
  const key = groupDispatchKey('project-a', 'room-a', 'composer');
  const storage = { getItem: (requested) => requested === key ? JSON.stringify(attempt) : null };
  const receipt = { id: 'task-a', client_request_id: attempt.id, project_id: 'project-a', room_id: 'room-a' };
  assert.deepEqual(readGroupDispatch(storage, 'project-a', 'room-a', 'composer'), attempt);
  assert.equal(readGroupDispatch(storage, 'project-a', 'room-b', 'composer'), null);
  assert.equal(readGroupDispatch(storage, 'project-b', 'room-a', 'composer'), null);
  assert.equal(readGroupDispatch(storage, 'project-a', 'room-a', 'form'), null);
  assert.equal(readGroupDispatch({ getItem: () => JSON.stringify(attempt) }, 'project-b', 'room-a', 'composer'), null);
  assert.equal(groupDispatchReceiptMatches(attempt, receipt), true);
  assert.equal(groupDispatchReceiptMatches(attempt, { ...receipt, room_id: 'room-b' }), false);
  assert.equal(groupDispatchReceiptMatches(attempt, { ...receipt, client_request_id: 'previous-request' }), false);
  assert.equal(groupDispatchIntentMatches(attempt, intent), true);
  assert.equal(groupDispatchIntentMatches(attempt, { ...intent, prompt: 'edited' }), false);
});

test('standalone Muse attempts preserve optional project and room isolation', () => {
  const globalKey = groupDispatchKey(null, null, 'muse-panel');
  const projectKey = groupDispatchKey('project-a', null, 'muse-panel');
  assert.equal(globalKey, groupDispatchKey(undefined, undefined, 'muse-panel'));
  assert.notEqual(globalKey, projectKey);
  assert.notEqual(projectKey, groupDispatchKey('project-a', 'room-a', 'muse-panel'));
  const intent = { prompt: 'original' };
  const body = { project_id: 'project-a', room_id: null, prompt: 'original' };
  const pending = createGroupDispatch({ target: 'muse', body, intent });
  const storage = { getItem: (key) => key === projectKey ? JSON.stringify(pending) : null };
  assert.deepEqual(readGroupDispatch(storage, 'project-a', undefined, 'muse-panel'), pending);
  assert.equal(readGroupDispatch(storage, null, null, 'muse-panel'), null);
  assert.equal(readGroupDispatch({ getItem: () => JSON.stringify({ ...pending, target: 'group_task' }) }, 'project-a', null, 'muse-panel'), null);
  assert.equal(groupDispatchReceiptMatches(pending, { id: 'muse-a', project_id: 'project-a', client_request_id: pending.id }), true);
  assert.equal(groupDispatchReceiptMatches(pending, { id: 'muse-a', project_id: 'project-a', room_id: 'room-a', client_request_id: pending.id }), false);
});

test('group rooms and drafts remain isolated by project and room', () => {
  const values = { [groupScopeKey('project-a')]: JSON.stringify({ roomId: 'room-a' }), [groupDraftKey('project-a', 'room-a')]: JSON.stringify({ prompt: 'private draft', recipientIds: ['reviewer'], includeMuse: true, harnessMode: 'discuss_muse', contextTurns: 8, context: { attachment_ids: ['image-a'], project_id: 'wrong' } }) };
  const storage = { getItem: (key) => values[key] };
  assert.equal(readGroupSelection(storage, 'project-a'), 'room-a'); assert.equal(readGroupSelection(storage, 'project-b'), null);
  assert.equal(readGroupDraft(storage, 'project-a', 'room-a').prompt, 'private draft');
  assert.equal(readGroupDraft(storage, 'project-a', 'room-a').includeMuse, true);
  assert.equal(readGroupDraft(storage, 'project-a', 'room-a').harnessMode, 'discuss_muse');
  assert.equal(readGroupDraft(storage, 'project-a', 'room-b').prompt, '');
  assert.equal(readGroupDraft(storage, 'project-a', 'room-a').context.project_id, 'project-a');
  assert.deepEqual(readGroupDraft(storage, 'project-a', 'room-a').recipientIds, ['reviewer']);
  assert.equal(readGroupDraft({ getItem: () => '{invalid' }, 'p', 'r').contextTurns, 6);
  assert.equal(readGroupDraft(storage, 'project-a', 'room-a').deliveryMode, 'auto');
  assert.equal(readGroupDraft({ getItem: () => JSON.stringify({ deliveryMode: 'discussion' }) }, 'p', 'r').deliveryMode, 'discussion');
  assert.deepEqual(scopedRooms([room, { id: 'other', project_id: 'project-b' }, { id: 'standalone' }], 'project-a'), [room]);
});

test('a pending send retains its frozen settings through reload and recognizes edits to the room draft', () => {
  const body = groupMessageRequest({ prompt: 'Original request', deliveryMode: 'discussion', contextMode: 'fresh', context: { attachment_ids: ['file-1'] } });
  const pending = createGroupSubmission(body, 'discuss_agent');
  assert.match(pending.id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.notEqual(pending.id, createGroupSubmission(body, 'discuss_agent').id);
  const storage = { getItem: (key) => key === groupSubmissionKey('project-a', 'room-a') ? JSON.stringify(pending) : '{invalid' };
  const restored = readGroupSubmission(storage, 'project-a', 'room-a');
  assert.deepEqual(restored, pending);
  assert.equal(readGroupSubmission(storage, 'project-a', 'room-b'), null);
  assert.equal(readGroupSubmission(storage, 'project-b', 'room-a'), null);
  assert.equal(groupSubmissionMatches(restored, body, 'discuss_agent'), true);
  assert.equal(groupSubmissionMatches(restored, { ...body, attachment_ids: ['file-2'] }, 'discuss_agent'), false);
  assert.equal(groupSubmissionMatches(restored, body, 'relay'), false);
  assert.equal(readGroupDraft({ getItem: () => JSON.stringify({ contextMode: 'fresh' }) }, 'p', 'r').contextMode, 'fresh');
});

test('an explicit revision source stays with its room draft and participates in send receipt matching', () => {
  const revisionSource = { jobId: 'earlier-draft', label: 'Earlier draft' };
  const draft = { prompt: 'Revise the introduction', revisionSource };
  const storage = { getItem: (key) => key === groupDraftKey('project-a', 'room-a') ? JSON.stringify(draft) : null };
  const restored = readGroupDraft(storage, 'project-a', 'room-a');
  assert.deepEqual(restored.revisionSource, revisionSource);
  assert.equal(readGroupDraft(storage, 'project-a', 'room-b').revisionSource, null);
  assert.equal(readGroupDraft(storage, 'project-b', 'room-a').revisionSource, null);
  assert.equal(readGroupDraft({ getItem: () => JSON.stringify({ ...draft, contextMode: 'fresh' }) }, 'project-a', 'room-a').revisionSource, null);
  const body = groupMessageRequest(restored);
  assert.equal(body.revision_source_job_id, revisionSource.jobId);
  assert.equal(Object.hasOwn(body, 'revisionSource'), false);
  const pending = createGroupSubmission(body, 'relay');
  assert.equal(groupSubmissionMatches(pending, groupMessageRequest(restored), 'relay'), true);
  assert.equal(groupSubmissionMatches(pending, groupMessageRequest({ ...restored, revisionSource: { ...revisionSource, jobId: 'later-draft' } }), 'relay'), false);
  assert.equal(groupSubmissionMatches(pending, groupMessageRequest({ ...restored, revisionSource: null }), 'relay'), false);
  assert.equal(Object.hasOwn(groupMessageRequest({ ...restored, contextMode: 'fresh' }), 'revision_source_job_id'), false);
  assert.equal(Object.hasOwn(groupMessageRequest({ prompt: 'Revise the earlier draft', context: { revision_source_job_id: revisionSource.jobId } }), 'revision_source_job_id'), false);
});

test('document delivery choices survive room reload and map to exact backend fields without becoming shared context', () => {
  const values = {};
  const storage = { getItem: (key) => values[key] };
  for (const formats of [null, [], ['docx', 'pdf', 'html']]) {
    values[groupDraftKey('project-a', 'room-a')] = JSON.stringify({ prompt: 'Prepare our report', documentFormats: formats, documentLayout: 'article' });
    const restored = readGroupDraft(storage, 'project-a', 'room-a');
    assert.deepEqual(restored.documentFormats, formats);
    assert.equal(restored.documentLayout, 'article');
    const request = groupMessageRequest({ ...restored, context: { document_formats: ['unsafe'], document_layout: 'unknown' } });
    assert.deepEqual(request.document_formats, formats);
    assert.equal(request.document_layout, 'article');
    if (Array.isArray(restored.documentFormats)) {
      restored.documentFormats.push('invalid');
      assert.deepEqual(request.document_formats, formats);
    }
    assert.deepEqual(readGroupDraft(storage, 'project-a', 'room-b').documentFormats, null);
    assert.deepEqual(readGroupDraft(storage, 'project-b', 'room-a').documentFormats, null);
  }
  assert.deepEqual(documentOutputOptions({ documentFormats: ['docx', 'docx', 'unsafe', 'pdf'], documentLayout: 'unsafe' }), { documentFormats: ['docx', 'pdf'], documentLayout: 'auto' });
  assert.deepEqual(documentOutputOptions({ documentFormats: 'docx' }), { documentFormats: null, documentLayout: 'auto' });
  const legacy = groupMessageRequest({ prompt: 'Old saved draft' });
  assert.equal(Object.hasOwn(legacy, 'document_formats'), false);
  assert.equal(Object.hasOwn(legacy, 'document_layout'), false);
});

test('paginated group messages deduplicate, preserve older turns, and reject foreign room responses', () => {
  const newer = { ...job, id: 'job-b', created_at: '2026-10-13T02:00:00Z', updated_at: '2026-10-13T02:00:00Z' };
  const loaded = mergeRoomJobs([newer], [job, newer, { ...job, id: 'foreign-room', group_room_id: 'room-b' }, { ...job, id: 'foreign-project', project_id: 'project-b' }], 'project-a', 'room-a');
  assert.deepEqual(loaded.map((item) => item.id), ['job-a', 'job-b']);
  const withUpdate = mergeRoomJobs(loaded, [{ ...newer, status: 'running', updated_at: '2026-10-12T00:00:00Z' }], 'project-a', 'room-a');
  assert.equal(withUpdate.at(-1).status, 'complete');
});

test('group routing uses explicit member IDs and never text or model-generated mentions', () => {
  const body = groupMessageRequest({ prompt: ' @Writer please answer ', recipientIds: ['reviewer'], context: { project_id: 'different-project', attachment_ids: ['image'], tools: ['math'], model: 'fake', roles: 'override', secret: 'not copied' }, contextTurns: 4 });
  assert.equal(body.prompt, '@Writer please answer'); assert.deepEqual(body.recipient_member_ids, ['reviewer']);
  assert.deepEqual(body.attachment_ids, ['image']); assert.deepEqual(body.tools, ['math']); assert.equal(body.context_turns, 4);
  assert.equal(body.rounds, 1);
  assert.equal(body.delivery_mode, 'auto');
  assert.equal(body.context_mode, 'continue');
  assert.equal(groupMessageRequest({ prompt: 'New story', contextMode: 'fresh' }).context_mode, 'fresh');
  assert.equal(groupMessageRequest({ prompt: 'Continue', contextMode: 'invalid' }).context_mode, 'continue');
  assert.equal(groupMessageRequest({ prompt: 'Discuss', recipientIds: [], context: {}, deliveryMode: 'discussion' }).delivery_mode, 'discussion');
  assert.equal(groupMessageRequest({ prompt: 'Work', recipientIds: [], context: {}, deliveryMode: 'unknown' }).delivery_mode, 'auto');
  assert.equal(groupMessageRequest({ prompt: 'Two rounds', recipientIds: [], context: {}, rounds: 2 }).rounds, 2);
  for (const key of ['project_id', 'model', 'roles', 'secret']) assert.equal(key in body, false);
});

test('streamed group member identity survives replay with error and partial flags', () => {
  const event = { job_id: job.id, seq: 1, type: 'message', member_id: 'reviewer', member_name: 'Frozen Reviewer', role: 'Frozen Reviewer', model: 'model-b', round: 1, content: 'partial evidence', incomplete: true };
  const streamed = applyEvent({ ...job, result: null, events: [] }, event);
  assert.equal(streamed.result.messages[0].member_id, 'reviewer'); assert.equal(streamed.result.messages[0].member_name, 'Frozen Reviewer');
  assert.equal(streamed.result.messages[0].incomplete, true); assert.equal(applyEvent(streamed, event).result.messages.length, 1);
  const messages = groupMessages(job, { ...room, team_snapshot: { members: [{ ...members[0], name: 'Later edited' }] } });
  assert.equal(messages[0].member_name, 'Writer');
});

test('roster edits preserve recipients and role identities in saved turns', () => {
  const changed = { ...room, team_snapshot: { members: [{ ...members[0], name: 'Changed', model: 'grok' }] } };
  assert.deepEqual(groupRecipients(job, changed), members);
  assert.deepEqual(groupRecipients({ ...job, group_recipient_member_ids: ['reviewer'] }, changed), [members[1]]);
  const sameModel = { ...job, group_team_snapshot: { members: members.map((member) => ({ ...member, model: 'grok' })) }, result: { messages: [{ member_id: 'writer', model: 'grok', content: 'draft' }, { member_id: 'reviewer', model: 'grok', content: 'review' }] } };
  assert.deepEqual(groupMessages(sameModel, changed).map((message) => message.member_name), ['Writer', 'Reviewer']);
});

test('Muse actual replies and CLI agent tasks join the room transcript in chronological order without crossing projects', () => {
  const task = { id: 'muse-a', project_id: 'project-a', room_id: 'room-a', created_at: '2026-10-13T02:00:00Z', response: 'Observed reply' };
  const agentTask = { id: 'agent-a', project_id: 'project-a', room_id: 'room-a', created_at: '2026-10-13T03:00:00Z', output: 'Code updated' };
  const entries = groupTimeline(
    [job, { ...job, id: 'otherjob', project_id: 'project-b' }],
    [task, { ...task, id: 'othermuse', room_id: 'room-b' }],
    'project-a',
    'room-a',
    [agentTask, { ...agentTask, id: 'otheragent', room_id: 'room-b' }],
  );
  assert.deepEqual(entries.map((item) => item.type), ['discussion', 'muse', 'agent_task']);
  assert.deepEqual(entries.map((item) => item.value.id), [job.id, task.id, agentTask.id]);
});

test('group harness synthesizes completed member deliverables for Muse and Agent handoff', () => {
  assert.equal(GROUP_HARNESS_MODES.length, 4);
  assert.match(extractGroupDeliverable(job, room), /【Writer】：Actual answer/);
  const handoff = buildMuseHandoffPrompt('Create a scene prompt', job, room);
  assert.match(handoff, /Create a scene prompt/);
  assert.match(handoff, /【Writer】：Actual answer/);
});

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const compiled = buildSync({ stdin: { contents: 'export {GroupTurn, GroupMuseTurn, GroupAgentTaskTurn, GroupDeliveryProgress, GroupDeliveryModeSelector, GroupLiveActivityBar} from "./src/components/GroupWorkspace.jsx"; export {default as WorkspaceNavigation} from "./src/components/WorkspaceNavigation.jsx"; export {default as CommandPalette} from "./src/components/CommandPalette.jsx"; export {buildCommandItems, filterCommandItems} from "./src/workbench-sessions.js";', resolveDir: root }, bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false, external: ['react', 'react/jsx-runtime'], define: { 'import.meta.env': '{}' }, loader: { '.css': 'empty' } });
const filename = path.join(root, 'tests/group-virtual.cjs');
const module = new Module(filename); module.paths = Module._nodeModulePaths(path.dirname(filename)); module._compile(compiled.outputFiles[0].text, filename);
const { GroupTurn, GroupMuseTurn, GroupAgentTaskTurn, GroupDeliveryProgress, GroupDeliveryModeSelector, GroupLiveActivityBar, WorkspaceNavigation, CommandPalette, buildCommandItems, filterCommandItems } = module.exports;

test('a saved group report previews its own text without fetching its media or exposing raw HTML', () => {
  const render = (delivery) => renderToStaticMarkup(React.createElement(GroupDeliveryProgress, {
    job: { ...job, group_delivery_mode: 'auto', result: { delivery } }, onOpenArtifacts() {},
  }));
  const html = render({ status: 'partial', title: 'Review draft', preview_content: '# Review draft\n\nActual saved introduction.\n\n![figure](https://example.org/figure.png)' });
  assert.match(html, /<h3[^>]*>Review draft<\/h3>/);
  assert.match(html, /成果正文摘录/);
  assert.match(html, /Actual saved introduction/);
  assert.match(html, /查看部分成果/);
  assert.doesNotMatch(html, /example.org|<img/);
  assert.doesNotMatch(render({ status: 'complete', content: '<html><body>Source only</body></html>' }), /成果正文摘录|Source only/);
});

test('automatic delivery timeline distinguishes execution progress, full results, and blocked steps', () => {
  const delivery = { status: 'partial', title: '实际文章初稿', content: '完整收到的文章正文', steps: [
    { id: 'writing', member_id: 'writer', member_name: 'Writer', status: 'complete', instruction: '完成文章正文' },
    { id: 'images', member_id: 'muse', member_name: 'Muse', status: 'error', instruction: '生成配图', error: '未收到实际回复' },
  ], limitations: ['配图尚未生成'] };
  const html = renderToStaticMarkup(React.createElement(GroupTurn, { job: { ...job, group_delivery_mode: 'auto', result: { ...job.result, delivery } }, room, onOpenArtifacts() {}, onSendToMuse() {}, onHandOffToAgent() {} }));
  assert.match(html, /已保留部分成果/);
  assert.match(html, /Writer/); assert.match(html, /已完成/); assert.match(html, /Muse/); assert.match(html, /执行失败/);
  assert.match(html, /未收到实际回复/); assert.match(html, /配图尚未生成/); assert.match(html, /查看部分成果/);
  assert.match(html, /<details class="group-delivery-discussion"><summary>查看讨论与规划记录/);
  assert.doesNotMatch(html, /准备 Muse 任务|交由代码 Agent/);
  const blocked = renderToStaticMarkup(React.createElement(GroupDeliveryProgress, { job: { ...job, result: { delivery: { status: 'blocked' } } }, onOpenArtifacts() {} }));
  assert.match(blocked, /尚未生成完整成果/); assert.doesNotMatch(blocked, /查看完整成果/);
  const mode = renderToStaticMarkup(React.createElement(GroupDeliveryModeSelector, { value: 'auto', onChange() {} }));
  assert.match(mode, /aria-pressed="true" class="selected">自动完成/); assert.match(mode, /仅讨论/);
});

test('only actual local group or routine work offers a draft revision action, even if final delivery was blocked', () => {
  const discussion = { ...job, mode: 'group', group_delivery_mode: 'discussion', conversation_id: room.id };
  const draftTitle = '为什么现在的 AI 回答前要停顿几十秒';
  const step = { id: 'draft', kind: 'model', status: 'complete', output: `# ${draftTitle} ##\n\nThe saved article body`, output_sha256: 'a'.repeat(64) };
  const delivery = { status: 'blocked', title: '每周AI热点知识公众号图文文章', steps: [step] };
  const routine = { ...discussion, group_delivery_mode: 'auto', external_source: { platform: 'routine' }, result: { delivery } };
  const render = (record) => renderToStaticMarkup(React.createElement(GroupTurn, { job: record, room, onOpenArtifacts() {}, onRevise() {} }));
  assert.deepEqual(groupRevisionSource(routine, room), { jobId: job.id, label: draftTitle });
  assert.match(render(routine), /任务未完成.*基于本轮修改/);
  assert.match(render(discussion), /基于本轮修改/);
  assert.match(render({ ...discussion, group_revision_source_id: 'origin-job' }), /data-revision-origin-job="origin-job">修改底稿 · origin-job/);
  const legacy = { ...routine, result: { delivery: { ...delivery, steps: [{ ...step, output_sha256: undefined }] }, messages: [{ step_id: step.id, content: step.output }] } };
  assert.match(render(legacy), /基于本轮修改/);
  for (const origin of [
    { ...routine, external_source: { platform: 'feishu' } },
    { ...routine, external_source: { platform: 'other' } },
    { ...routine, group_room_id: 'room-b' },
    { ...routine, conversation_id: 'room-b' },
    { ...routine, project_id: 'project-b' },
    { ...routine, mode: 'group_agent' },
    { ...routine, status: 'running' },
    { ...routine, result: { delivery: { ...delivery, steps: [{ ...step, output: ' ' }] } } },
    { ...routine, result: { delivery: { ...delivery, steps: [{ ...step, truncated: true }] } } },
    { ...routine, result: { delivery: { ...delivery, steps: [{ ...step, output_kind: 'image' }] } } },
    { ...routine, result: { delivery: { ...delivery, steps: [{ ...step, output_sha256: undefined }] } } },
    { ...discussion, result: { messages: [{ ...job.result.messages[0], phase: 'plan' }] } },
  ]) {
    assert.equal(groupRevisionSource(origin, room), null);
    assert.doesNotMatch(render(origin), /基于本轮修改/);
  }
});

test('automatic delivery replay and context retain real final content without treating unfinished plans as output', () => {
  assert.equal(groupDeliveryMode(job), 'discussion');
  const active = { ...job, status: 'running', group_delivery_mode: 'auto', result: { messages: [{ model: 'gpt', content: 'A plan that is not delivered' }] }, events: [] };
  const progress = { job_id: job.id, seq: 9, type: 'delivery', delivery: { status: 'working', title: 'Article', steps: [{ id: 'a', status: 'running' }] } };
  const streamed = applyEvent(active, progress);
  assert.equal(streamed.result.delivery.status, 'working');
  assert.equal(streamed.result.messages.length, 1);
  assert.equal(applyEvent(streamed, progress).events.length, 1);
  const completed = { ...streamed, status: 'complete', result: { ...streamed.result, delivery: { status: 'complete', content: 'Actual final article body' } } };
  assert.equal(extractGroupDeliverable(active, room), '');
  assert.equal(extractGroupDeliverable({ ...completed, result: { ...completed.result, delivery: { status: 'partial', content: 'Incomplete' } } }, room), '');
  assert.equal(extractGroupDeliverable(completed, room), 'Actual final article body');
  const runtimePrompt = buildGroupRuntimePrompt('Review the completed article', [completed], room);
  assert.match(runtimePrompt, /Actual final article body/); assert.doesNotMatch(runtimePrompt, /A plan that is not delivered/);
  assert.equal(buildGroupRuntimePrompt('Review', [{ ...active, status: 'complete' }], room), 'Review');
});

test('actual continuous timeline exposes attributed full messages and useful actions including Muse and Agent handoff', () => {
  const html = renderToStaticMarkup(React.createElement(GroupTurn, { job, room, onOpenArtifacts() {}, onSendToMuse() {}, onHandOffToAgent() {} }));
  assert.match(html, /Discuss our project/); assert.match(html, /Actual answer/); assert.match(html, /Writer/); assert.match(html, /model-a/);
  assert.match(html, /复制这条提问/); assert.match(html, /复制 Writer 的发言/);
  assert.equal((html.match(/查看本轮发言/g) || []).length, 1);
  assert.match(html, /准备 Muse 任务/); assert.match(html, /交由代码 Agent/);
  assert.equal(html.includes('展开完整发言'), false);
  const agentHtml = renderToStaticMarkup(React.createElement(GroupAgentTaskTurn, { task: { id: 't1', member: { name: 'Engineer' }, engine: 'codex', status: 'complete', prompt: 'Implement feature', output: 'All tests passed' }, onOpenTaskMode() {}, onUseAgentOutput() {} }));
  assert.match(agentHtml, /Engineer/); assert.match(agentHtml, /All tests passed/); assert.match(agentHtml, /引用结果继续讨论/);
});

test('automatically assigned child tasks keep generated prompts collapsed and actual outputs visible', () => {
  const prompt = 'Task instructions\n{"quoted_context":"<script>never execute</script>"}';
  const autoTask = { id: 'child', parent_job_id: 'parent', project_id: 'project-a', room_id: 'room-a', member: { name: 'Engineer' }, engine: 'codex', status: 'complete', prompt, output: 'Actual code result', response: 'Actual Muse reply', sent: true, completion_evidence: 'framed_assistant_reply' };
  const agent = renderToStaticMarkup(React.createElement(GroupAgentTaskTurn, { task: autoTask, onOpenTaskMode() {} }));
  const muse = renderToStaticMarkup(React.createElement(GroupMuseTurn, { task: autoTask, projectId: 'project-a', roomId: 'room-a', onUseReply() {}, onOpenMuse() {} }));
  for (const html of [agent, muse]) {
    assert.match(html, /<strong>自动分配<\/strong>/);
    assert.match(html, /<details class="group-task-prompt-details"><summary>查看任务说明与引用上下文<\/summary><pre>/);
    assert.match(html, /&quot;quoted_context&quot;/); assert.match(html, /&lt;script&gt;never execute&lt;\/script&gt;/);
    assert.doesNotMatch(html, /<details[^>]*open|<strong>你<\/strong>/);
  }
  assert.match(agent, /Actual code result/); assert.match(muse, /Actual Muse reply/);
  const manual = renderToStaticMarkup(React.createElement(GroupAgentTaskTurn, { task: { ...autoTask, parent_job_id: null }, onOpenTaskMode() {} }));
  assert.match(manual, /<strong>你<\/strong>/); assert.doesNotMatch(manual, /group-task-prompt-details/);
});

test('native Muse transcript distinguishes complete observed replies from partial output', () => {
  const task = { id: 'muse', project_id: 'project-a', room_id: 'room-a', prompt: 'Research this', status: 'complete', sent: true, completion_evidence: 'framed_assistant_reply', response: 'Observed Muse reply' };
  const render = (value) => renderToStaticMarkup(React.createElement(GroupMuseTurn, { task: value, projectId: 'project-a', roomId: 'room-a', onUseReply() {}, onOpenMuse() {} }));
  assert.match(render(task), /Observed Muse reply/);
  assert.match(render(task), /引用回复继续讨论/);
  const partial = render({ ...task, status: 'uncertain' });
  assert.match(partial, /回复尚未确认完整/);
  assert.equal(partial.includes('引用回复继续讨论'), false);
});

test('group navigation is a primary workspace while single tools and missions remain discoverable', () => {
  const html = renderToStaticMarkup(React.createElement(WorkspaceNavigation, { workspace: 'groups', platformSection: 'overview', mode: 'chat', activeJobs: [] }));
  assert.match(html, /项目群聊/); assert.match(html, /协作任务/); assert.match(html, /单项协作/); assert.match(html, /项目资源/);
  assert.equal([...html.matchAll(/aria-current="page"/g)].length, 1);
  assert.doesNotMatch(html, /aria-label="工作模式"/);
});


test('mixed member broadcast is LLM discussion while explicit runtime selection preserves actual identity', () => {
  const codex = { id: 'builder', name: 'Engineer', kind: 'codex', model: null };
  const muse = { id: 'creative', name: 'Creative', kind: 'muse', model: null };
  const roster = [...members, codex, muse];
  assert.equal(groupMemberKind(members[0]), 'model');
  assert.equal(groupMemberKindLabel(codex), 'Codex Agent');
  assert.deepEqual(groupSelection(roster, []).discussionMembers, members);
  assert.equal(groupSelection(roster, []).runtimeMember, undefined);
  assert.equal(groupSelection(roster, ['builder']).runtimeMember.id, 'builder');
  assert.deepEqual(groupRecipients({ group_team_snapshot: { members: roster } }, room), members);
  assert.deepEqual(groupRecipients({ group_team_snapshot: { members: roster }, group_recipient_member_ids: roster.map((member) => member.id) }, room), members);
  const request = groupRuntimeRequest({ member: codex, projectId: 'project-a', roomId: 'room-a', prompt: ' Implement feature ' });
  assert.deepEqual(request, { target: 'group_task', body: { project_id: 'project-a', room_id: 'room-a', member_id: 'builder', prompt: 'Implement feature', engine: 'codex', kind: 'code' } });
  const museRequest = groupRuntimeRequest({ member: muse, projectId: 'project-a', roomId: 'room-a', prompt: 'Research proposal' });
  assert.equal(museRequest.target, 'muse');
  assert.equal(museRequest.body.member_id, 'creative');
  assert.equal('model' in museRequest.body, false);
  assert.throws(() => groupRuntimeRequest({ member: members[0], projectId: 'p', roomId: 'r', prompt: '@Muse run this' }), /运行时 Agent/);
  assert.throws(() => groupRuntimeRequest({ member: codex, roomId: 'r', prompt: 'Code' }), /Git/);
});

test('runtime task context is bounded, quoted, and scoped to actual completed group outputs', () => {
  const fixtureRoom = { ...room, team_snapshot: { ...room.team_snapshot, coordinator_model: 'lead-model' } };
  const outputTask = { id: 'code', project_id: room.project_id, room_id: room.id, status: 'complete', created_at: '2026-10-13T02:00:00Z', member: { name: 'Engineer' }, output: 'Actual execution result' };
  const unverifiedMuse = { ...outputTask, id: 'muse', created_at: '2026-10-13T03:00:00Z', output: undefined, response: 'Invented source', sent: true, harness_generated: true, completion_evidence: 'framed_assistant_reply' };
  const requestPrompt = buildGroupRuntimePrompt('Implement export', [job, { ...job, id: 'other', group_room_id: 'elsewhere', result: { messages: [{ content: 'Foreign content' }] } }], fixtureRoom, [outputTask, { ...outputTask, id: 'failed', status: 'error', output: 'Failed result' }], [unverifiedMuse]);
  assert.match(requestPrompt, /Implement export/);
  assert.match(requestPrompt, /Actual answer/);
  assert.match(requestPrompt, /Actual execution result/);
  assert.match(requestPrompt, /不代表新的执行授权/);
  assert.doesNotMatch(requestPrompt, /Foreign content|Failed result|Invented source/);
  assert.ok(buildGroupRuntimePrompt('x'.repeat(20000), [job], fixtureRoom).length <= 12000);
});

test('coordinator plan and synthesis keep phase attribution during streamed replay and rendering', () => {
  const event = { job_id: job.id, seq: 1, type: 'message', member_id: '__coordinator__', member_name: '群主控', model: 'lead-model', round: 1, phase: 'plan', content: 'Delegate real work explicitly.' };
  const streamed = applyEvent({ ...job, result: null, events: [] }, event);
  assert.equal(streamed.result.messages[0].phase, 'plan');
  const html = renderToStaticMarkup(React.createElement(GroupTurn, { job: streamed, room, onOpenArtifacts() {} }));
  assert.match(html, /统筹规划/);
  assert.match(html, /lead-model/);
  const synthesis = { ...streamed, result: { messages: [{ ...streamed.result.messages[0], phase: 'synthesis' }] } };
  assert.match(renderToStaticMarkup(React.createElement(GroupTurn, { job: synthesis, room, onOpenArtifacts() {} })), /统筹汇总/);
});


test('failed synthesis, planning, and incomplete content cannot become completed handoff conclusions', () => {
  const planning = { member_id: '__coordinator__', member_name: '统筹模型', model: 'lead', phase: 'plan', content: 'Plan-only text must not be promoted.' };
  const incomplete = { model: 'model-a', content: 'Truncated member answer', incomplete: true };
  const failedSynthesis = { model: 'lead', phase: 'synthesis', content: '', error: 'Gateway timeout' };
  const failed = { ...job, result: { partial_failure: true, messages: [planning, incomplete, failedSynthesis] } };
  assert.equal(extractGroupDeliverable(failed, room), '');
  assert.equal(buildMuseHandoffPrompt('Original task', failed, room), 'Original task');
  assert.equal(buildGroupRuntimePrompt('Explicit work', [failed], room), 'Explicit work');
  assert.equal(extractGroupDeliverable({ ...job, result: { messages: [planning, incomplete] } }, room), '');
  const complete = { ...job, result: { messages: [planning, { ...planning, phase: 'synthesis', content: 'Actual completed synthesis' }] } };
  assert.match(extractGroupDeliverable(complete, room), /Actual completed synthesis/);
  assert.doesNotMatch(extractGroupDeliverable(complete, room), /Plan-only/);
});

test('restored selections cannot silently choose an executor after a member type changes', () => {
  const changedRoster = [{ ...members[0], kind: 'codex' }, members[1], { id: 'muse', kind: 'muse' }];
  for (const ids of [['writer', 'reviewer'], ['writer', 'muse'], ['writer', 'removed-member']]) {
    const selection = groupSelection(changedRoster, ids);
    assert.equal(selection.runtimeMember, undefined);
    assert.match(selection.selectionError, /重新选择/);
  }
  assert.equal(groupSelection(changedRoster, ['writer']).runtimeMember.id, 'writer');
  assert.equal(groupSelection(changedRoster, ['writer']).selectionError, '');
  assert.deepEqual(groupSelection(changedRoster, []).discussionMembers, [members[1]]);
});

test('composer @ mention and / recipe autocomplete detects triggers and preserves explicit recipient boundaries', () => {
  const roster = [...members, { id: 'muse', name: 'Muse', kind: 'muse' }, { id: 'codex', name: 'Codex', kind: 'codex' }];
  const mentionTrigger = detectComposerTrigger('请帮我看看 @wr', 9);
  assert.equal(mentionTrigger.type, 'mention');
  assert.equal(mentionTrigger.query, 'wr');
  const mentionCandidates = filterComposerSuggestions(mentionTrigger, roster);
  assert.equal(mentionCandidates.length, 1);
  assert.equal(mentionCandidates[0].id, 'writer');
  const appliedModel = applyMentionCandidate('请帮我看看 @wr', mentionTrigger, mentionCandidates[0], ['reviewer'], roster);
  assert.equal(appliedModel.prompt, '请帮我看看 ');
  assert.deepEqual(appliedModel.recipientIds, ['reviewer', 'writer']);

  const museTrigger = detectComposerTrigger('@mu', 3);
  const museCandidates = filterComposerSuggestions(museTrigger, roster);
  const appliedMuse = applyMentionCandidate('@mu', museTrigger, museCandidates[0], ['writer'], roster);
  assert.equal(appliedMuse.prompt, '');
  assert.deepEqual(appliedMuse.recipientIds, ['muse']);

  const recipeTrigger = detectComposerTrigger('/vid', 4);
  assert.equal(recipeTrigger.type, 'recipe');
  const recipes = filterComposerSuggestions(recipeTrigger, roster);
  assert.equal(recipes[0].recipe.command, '/video');

  const reviewTrigger = detectComposerTrigger('/code-rev', 9);
  const reviewRecipes = filterComposerSuggestions(reviewTrigger, roster);
  assert.equal(reviewRecipes[0].recipe.command, '/code-review');

  const quoted = formatQuoteReply({ member_name: 'Writer', content: 'First line\nSecond line' }, '');
  assert.match(quoted, /> 【Writer】：First line/);
  assert.match(quoted, /针对以上内容，请进一步：/);
});

test('live activity bar, quote reply action, room artifact gallery, and command palette render cleanly', () => {
  const liveHtml = renderToStaticMarkup(React.createElement(GroupLiveActivityBar, {
    activeJob: { ...job, status: 'running', group_delivery_mode: 'auto' },
    museTasks: [{ id: 'm1', monitoring: true, status: 'running' }],
    agentTasks: [{ id: 'a1', status: 'running', engine: 'codex', member: { name: 'Codex' } }],
    onScrollToLatest() {},
    onOpenMuse() {},
    onOpenCodeTasks() {},
    onCancelJob() {},
  }));
  assert.match(liveHtml, /实时协同中/);
  assert.match(liveHtml, /自动统筹与交付中/);
  assert.match(liveHtml, /Muse 窗口同步中/);
  assert.match(liveHtml, /代码 Agent 运行中/);

  const smartJob = {
    ...job,
    result: {
      messages: [
        { model: 'model-a', round: 1, content: '分镜一：海边阳台镜头，接着修改 src/App.jsx 的函数```js\nfunction test() {}\n```' },
      ],
    },
  };
  assert.deepEqual(detectMessageHandoffIntent(smartJob.result.messages[0].content), { isVideoStoryboard: true, isCodeProposal: true });
  const turnHtml = renderToStaticMarkup(React.createElement(GroupTurn, {
    job: smartJob,
    room,
    onOpenArtifacts() {},
    onSendToMuse() {},
    onHandOffToAgent() {},
    onQuoteReply() {},
  }));
  assert.match(turnHtml, /@Writer 追问/);
  assert.match(turnHtml, /一键交给 @Muse 生成视频/);
  assert.match(turnHtml, /交给 @Codex 执行修改/);

  const diff = computeArtifactDiff('line 1\nline 2', 'line 1\nline 3');
  assert.equal(diff.addedCount, 1);
  assert.equal(diff.removedCount, 1);

  const roomArtifacts = deriveRoomArtifacts({
    jobs: [job],
    museTasks: [{ id: 'm-video', status: 'complete', created_at: '2026-10-14T01:00:00Z', completion_evidence: 'framed_assistant_reply', response: 'Scene ready', video_url: '/muse-media/test.mp4' }],
    agentTasks: [{ id: 'a-code', status: 'complete', created_at: '2026-10-14T02:00:00Z', output: 'Done', diff: 'diff --git a/x b/x' }],
  });
  assert.ok(roomArtifacts.length >= 3);
  assert.equal(filterArtifactsByCategory(roomArtifacts, 'media').length, 1);
  assert.equal(filterArtifactsByCategory(roomArtifacts, 'code').length, 2);

  const cmdItems = buildCommandItems({ mode: 'chat', theme: 'light', sidebarCollapsed: false, artifactsOpen: true, history: [], projects: [{ id: 'p1', name: 'Alpha' }] });
  assert.ok(filterCommandItems(cmdItems, '项目群聊').length >= 1);
  assert.ok(filterCommandItems(cmdItems, 'Alpha').length === 1);
  const paletteHtml = renderToStaticMarkup(React.createElement(CommandPalette, { open: true, mode: 'chat', theme: 'light' }));
  assert.match(paletteHtml, /全局快捷命令面板/);
});
