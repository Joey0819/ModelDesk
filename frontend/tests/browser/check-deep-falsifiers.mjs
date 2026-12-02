import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { startNavigationFixture } from './navigation-fixture.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const frontendSrc = fileURLToPath(new URL('../../src', import.meta.url));
const virtualOrigin = 'http://127.0.0.1:8001';

const INTERACTIVE_AX_ROLES = new Set([
  'button', 'link', 'textbox', 'combobox', 'checkbox', 'radio',
  'tab', 'menuitem', 'option', 'listbox', 'slider', 'spinbutton',
  'switch', 'searchbox',
]);

async function walkJsFiles(dir) {
  const entries = await readdir(dir, { withFileTypes: true });
  const files = [];
  for (const entry of entries) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...await walkJsFiles(full));
    } else if (entry.name.endsWith('.js') || entry.name.endsWith('.jsx')) {
      files.push(full);
    }
  }
  return files;
}

async function scanLocalStorageSchemas() {
  const files = await walkJsFiles(frontendSrc);
  const staticKeys = new Set();
  const dynamicKeys = new Set();
  const projectWrites = [];
  let missionWorkspaceHasGroupImport = false;
  let missionWorkspaceHasCollabModes = false;

  for (const file of files) {
    const rel = relative(frontendSrc, file);
    const source = await readFile(file, 'utf-8');
    if (rel === 'components/MissionWorkspace.jsx') {
      missionWorkspaceHasGroupImport = /GroupWorkspace/.test(source);
      missionWorkspaceHasCollabModes = /collaboration-modes/.test(source);
    }
    for (const match of source.matchAll(/['"](modeldesk\.[^'"]+)['"]/g)) {
      const key = match[1];
      if (key.includes('todo.create')) continue; // sessionStorage idempotency key
      staticKeys.add(key);
    }
    for (const match of source.matchAll(/`((?:modeldesk\.|\$\{groupScopeKey)[^`\n]+)`/g)) {
      dynamicKeys.add(match[1]);
    }
    for (const match of source.matchAll(/localStorage\.(?:setItem|removeItem)\(\s*['"]modeldesk\.project['"]/g)) {
      projectWrites.push(`${rel}: ${match[0]}`);
    }
  }

  return {
    staticKeys: [...staticKeys].sort(),
    dynamicKeys: [...dynamicKeys].sort(),
    totalSchemas: staticKeys.size + dynamicKeys.size,
    projectWrites,
    missionWorkspaceHasGroupImport,
    missionWorkspaceHasCollabModes,
  };
}

async function measureAXInteractive(cdp) {
  const { nodes } = await cdp.send('Accessibility.getFullAXTree');
  let interactive = 0;
  let totalVisible = 0;
  for (const node of nodes || []) {
    if (node.ignored) continue;
    totalVisible += 1;
    const role = node.role?.value;
    if (INTERACTIVE_AX_ROLES.has(role)) interactive += 1;
  }
  return { interactive, totalVisible };
}

async function flushBrowserWork(page) {
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

// ── (b) Static Falsifier Gate ──────────────────────────────────────────────
const staticAudit = await scanLocalStorageSchemas();
assert.equal(staticAudit.missionWorkspaceHasGroupImport, false, 'MissionWorkspace must not import or mount GroupWorkspace');
assert.equal(staticAudit.missionWorkspaceHasCollabModes, false, 'MissionWorkspace must not render .collaboration-modes');
assert.ok(
  staticAudit.totalSchemas < 35,
  `Expected < 35 localStorage schemas in frontend/src/, found ${staticAudit.totalSchemas}`,
);
assert.deepEqual(
  staticAudit.projectWrites,
  [],
  `Expected zero localStorage.setItem/removeItem('modeldesk.project') calls, found: ${staticAudit.projectWrites.join(', ')}`,
);

// ── Stateful Ephemeral Fixture ─────────────────────────────────────────────
const models = [
  { id: 'gpt-6.1-sol', label: 'Fixture GPT', provider: 'codex', verified: true },
  { id: 'gemini-3-flash', label: 'Fixture Gemini', provider: 'antigravity', verified: true },
];
const baseProject = {
  id: 'fixture-project',
  name: '基线项目',
  managed: true,
  path: '/fixture/baseline',
  folders: [],
  files: [],
};
const baseRoom = {
  id: 'room-baseline-1',
  project_id: baseProject.id,
  title: '基线巡检群',
  team_snapshot: {
    id: 'team-baseline',
    name: '基线协作组',
    coordinator_model: models[0].id,
    members: [
      { id: 'writer', name: '撰写', kind: 'model', model: models[0].id },
      { id: 'reviewer', name: '复核', kind: 'model', model: models[1].id },
    ],
  },
};

// Simulates real failure traces bd8c5de9 / 7c1a8970 / 76738eb1 + one truly complete job.
const fixtureJobs = [
  {
    id: 'bd8c5de9-6695-5160-a9d5-d3c3209b3f17',
    project_id: baseProject.id,
    group_room_id: baseRoom.id,
    conversation_id: 'conv-bd8c5de9',
    mode: 'group',
    prompt: '例程巡检 bd8c5de9：预算耗尽受阻',
    status: 'complete',
    outcome_status: 'blocked',
    delivery_status: 'blocked',
    created_at: '2026-11-30T10:00:00Z',
    result: { delivery: { status: 'blocked', validation: { status: 'unavailable' } } },
  },
  {
    id: '7c1a8970-083f-53c7-91ad-5dbf0cfee90a',
    project_id: baseProject.id,
    group_room_id: baseRoom.id,
    conversation_id: 'conv-7c1a8970',
    mode: 'group',
    prompt: '例程巡检 7c1a8970：部分完成待修订',
    status: 'complete',
    outcome_status: 'partial',
    delivery_status: 'partial',
    created_at: '2026-11-30T10:05:00Z',
    result: { delivery: { status: 'partial', validation: { status: 'needs_revision' } } },
  },
  {
    id: '76738eb1-0000-4000-8000-000000000001',
    project_id: baseProject.id,
    group_room_id: baseRoom.id,
    conversation_id: 'conv-76738eb1',
    mode: 'group',
    prompt: '历史交付 76738eb1：交付受阻无步骤',
    status: 'complete',
    created_at: '2026-11-30T10:10:00Z',
    result: { delivery: { status: 'blocked', steps: [] } },
  },
  {
    id: '11111111-0000-4000-8000-000000000001',
    project_id: baseProject.id,
    conversation_id: 'conv-complete-1',
    mode: 'chat',
    prompt: '完整交付基准任务',
    status: 'complete',
    outcome_status: 'complete',
    delivery_status: 'complete',
    created_at: '2026-11-30T10:15:00Z',
    result: { responses: [{ model: models[0].id, text: '已完整交付。' }] },
  },
];

const state = {
  projects: [baseProject],
  teams: [baseRoom.team_snapshot],
  rooms: [baseRoom],
  jobs: [...fixtureJobs],
  roomMessages: new Map([[baseRoom.id, []]]),
  clientRequests: new Map(),
  feishu: {
    configured: false,
    status: 'not_configured',
    activatedRoomId: null,
    revision: 1,
    config: {
      edit_revision: 'fixture-rev-1',
      app_id: '',
      has_app_secret: false,
      enabled: true,
      owner_sender_ids: [],
      bindings: [],
    },
  },
  statusModels: [...models],
};

// Fault-injection hooks toggled by the test script.
const fault = {
  abortNextMessagePost: false,
  holdNextStatusPoll: false,
  statusPollHeld: null,
  releaseStatusPoll: null,
  holdNextAssetsProjectId: null,
  assetsHeld: null,
  releaseAssets: null,
};

let recordingIdle = false;
const idlePolls = [];
const badResponses = [];
const pageErrors = [];
const postedMessagePayloads = [];

const fixture = await startNavigationFixture();

function feishuPayload() {
  const bindings = state.feishu.configured
    ? [{
      chat_id: 'oc_fixture_shared_chat',
      name: '飞书协作主会话',
      project_id: state.projects.at(-1)?.id || baseProject.id,
      room_id: state.feishu.activatedRoomId || state.rooms.at(-1)?.id || baseRoom.id,
      allow_all_groups: true,
      enabled: true,
    }]
    : [];
  return {
    status: state.feishu.status,
    config: {
      ...state.feishu.config,
      bindings,
    },
    rooms: state.rooms.map((room) => ({
      room_id: room.id,
      project_id: room.project_id,
      title: room.title,
      active: state.feishu.activatedRoomId === room.id,
    })),
    recent_events: [],
    recent_outgoing: [],
    unmatched_chats: [],
  };
}

async function transport(route) {
  const request = route.request();
  const url = new URL(request.url());
  if (url.origin !== virtualOrigin) return route.abort();

  if (!url.pathname.startsWith('/api/') && !url.pathname.startsWith('/remote/')) {
    if (request.method() !== 'GET') return route.abort();
    return route.fulfill({ response: await route.fetch({ url: `${fixture.origin}${url.pathname}${url.search}` }) });
  }

  if (recordingIdle && request.method() === 'GET') {
    idlePolls.push(`${url.pathname}${url.search}`);
  }

  const fulfillJson = (data, status = 200) => {
    if (status === 404 || status >= 500) {
      badResponses.push(`${status} ${request.method()} ${url.pathname}`);
    }
    return route.fulfill({ status, json: data });
  };

  const { pathname, searchParams } = url;

  if (pathname === '/api/workbench/status') {
    if (fault.holdNextStatusPoll) {
      fault.holdNextStatusPoll = false;
      const staleSnapshot = [{ id: 'stale-old-model', label: 'Stale Model', provider: 'codex' }];
      fault.statusPollHeld?.resolve();
      await fault.releaseStatusPoll?.promise;
      return fulfillJson({
        gateway: { online: true },
        providers: [{ id: 'codex', label: 'ChatGPT', authenticated: true }],
        models: staleSnapshot,
        tools: {},
        platform: { system: 'Darwin', is_macos: true },
      });
    }
    return fulfillJson({
      gateway: { online: true },
      providers: [
        { id: 'codex', label: 'ChatGPT', authenticated: true },
        { id: 'antigravity', label: 'Gemini', authenticated: true },
      ],
      models: state.statusModels,
      tools: {},
      platform: { system: 'Darwin', is_macos: true },
    });
  }

  if (pathname === '/api/workbench/jobs') {
    const projectId = searchParams.get('project_id');
    const filtered = projectId ? state.jobs.filter((job) => job.project_id === projectId) : state.jobs;
    return fulfillJson(filtered);
  }
  const jobMatch = /^\/api\/workbench\/jobs\/([^/]+)$/.exec(pathname);
  if (jobMatch) {
    const found = state.jobs.find((item) => item.id === jobMatch[1]);
    return found ? fulfillJson(found) : fulfillJson({ detail: 'not found' }, 404);
  }

  if (pathname === '/api/workbench/projects') {
    if (request.method() === 'POST') {
      const body = request.postDataJSON();
      const created = {
        id: `proj-created-${state.projects.length}`,
        name: body.name,
        description: body.description || '',
        managed: !body.path,
        path: body.path || `/fixture/${state.projects.length}`,
        folders: [],
        files: [],
      };
      state.projects.push(created);
      return fulfillJson(created, 201);
    }
    return fulfillJson(state.projects);
  }
  const assetsMatch = /^\/api\/workbench\/projects\/([^/]+)\/assets$/.exec(pathname);
  if (assetsMatch) {
    const projectId = assetsMatch[1];
    if (fault.holdNextAssetsProjectId && fault.holdNextAssetsProjectId === projectId) {
      fault.holdNextAssetsProjectId = null;
      fault.assetsHeld?.resolve();
      await fault.releaseAssets?.promise;
      return fulfillJson([{
        id: `leaked-asset-${projectId}`,
        name: `stale-from-${projectId}.txt`,
        kind: 'text',
        status: 'ready',
        shared: true,
        size: 64,
      }]);
    }
    return fulfillJson([]);
  }
  const projMatch = /^\/api\/workbench\/projects\/([^/]+)$/.exec(pathname);
  if (projMatch) {
    const found = state.projects.find((item) => item.id === projMatch[1]);
    return found ? fulfillJson(found) : fulfillJson({ detail: 'not found' }, 404);
  }

  if (pathname === '/api/harness/templates') {
    return fulfillJson([
      {
        id: 'standard',
        name: '标准研究与复核',
        description: '起草并复核成果',
        steps: [{ id: 's1', title: '研究分析', mode: 'chat', instructions: '分析目标' }],
      },
    ]);
  }
  if (pathname === '/api/harness/runs') return fulfillJson([]);
  if (pathname === '/api/harness/teams') {
    if (request.method() === 'POST') {
      const body = request.postDataJSON();
      const created = { id: `team-${state.teams.length + 1}`, ...body };
      state.teams.push(created);
      return fulfillJson({ team: created }, 201);
    }
    const projectId = searchParams.get('project_id');
    return fulfillJson(state.teams.filter((t) => !projectId || !t.project_id || t.project_id === projectId));
  }

  if (pathname === '/api/groups') {
    if (request.method() === 'POST') {
      const body = request.postDataJSON();
      const team = state.teams.find((item) => item.id === body.team_id) || baseRoom.team_snapshot;
      const created = {
        id: `room-created-${state.rooms.length + 1}`,
        project_id: body.project_id || null,
        title: body.title,
        team_snapshot: team,
      };
      state.rooms.push(created);
      state.roomMessages.set(created.id, []);
      return fulfillJson(created, 201);
    }
    const projectId = searchParams.get('project_id');
    return fulfillJson(state.rooms.filter((item) => (item.project_id || null) === (projectId || null)));
  }
  if (pathname === '/api/groups/catalog') return fulfillJson(state.rooms);

  const roomFeishuMatch = /^\/api\/groups\/([^/]+)\/feishu$/.exec(pathname);
  if (roomFeishuMatch) {
    const room = state.rooms.find((item) => item.id === roomFeishuMatch[1]);
    if (!room) return fulfillJson({ detail: 'not found' }, 404);
    if (!state.feishu.configured) {
      return fulfillJson({ room_id: room.id, project_id: room.project_id, mode: 'none', status: 'not_configured' });
    }
    return fulfillJson({
      room_id: room.id,
      project_id: room.project_id,
      mode: 'all_groups',
      status: state.feishu.status,
      destination: 'private',
      active: state.feishu.activatedRoomId === room.id,
      switch_command: `/modeldesk use ${room.id}`,
      bot_url: 'https://applink.feishu.cn/client/bot/open?appId=cli_deep_falsifier',
    });
  }

  const roomMessagesMatch = /^\/api\/groups\/([^/]+)\/messages$/.exec(pathname);
  if (roomMessagesMatch) {
    const roomId = roomMessagesMatch[1];
    const room = state.rooms.find((item) => item.id === roomId);
    if (!room) return fulfillJson({ detail: 'not found' }, 404);
    if (request.method() === 'POST') {
      const body = request.postDataJSON();
      postedMessagePayloads.push({ roomId, body });
      const receiptKey = `${roomId}:${body.client_request_id}`;
      const existing = state.clientRequests.get(receiptKey);
      if (existing) {
        assert.equal(body.prompt, existing.body.prompt);
        existing.visible = true;
        return fulfillJson(existing.job);
      }
      const createdJob = {
        id: `group-job-${state.jobs.length + 1}`,
        project_id: room.project_id,
        group_room_id: room.id,
        conversation_id: room.id,
        group_client_request_id: body.client_request_id,
        group_delivery_mode: body.delivery_mode || 'auto',
        mode: 'group',
        prompt: body.prompt,
        status: 'complete',
        outcome_status: 'complete',
        delivery_status: 'complete',
        created_at: new Date().toISOString(),
        result: {
          delivery: { status: 'complete', content: '容错验证交付完成。', steps: [] },
          messages: [{ model: models[0].id, round: 1, content: '容错验证交付完成。' }],
        },
      };
      const hidden = fault.abortNextMessagePost;
      fault.abortNextMessagePost = false;
      state.clientRequests.set(receiptKey, { body, job: createdJob, visible: !hidden });
      state.roomMessages.set(room.id, [...(state.roomMessages.get(room.id) || []), createdJob]);
      if (!hidden) state.jobs.unshift(createdJob);
      if (hidden) return route.abort('failed');
      return fulfillJson(createdJob);
    }
    const visibleJobs = (state.roomMessages.get(room.id) || []).filter((job) => {
      const receipt = state.clientRequests.get(`${room.id}:${job.group_client_request_id}`);
      return !receipt || receipt.visible;
    });
    return fulfillJson({ jobs: visibleJobs, next_before: null });
  }

  const roomMatch = /^\/api\/groups\/([^/]+)$/.exec(pathname);
  if (roomMatch) {
    const room = state.rooms.find((item) => item.id === roomMatch[1]);
    return room ? fulfillJson(room) : fulfillJson({ detail: 'not found' }, 404);
  }

  if (pathname === '/api/feishu/rooms' || pathname === '/api/feishu') {
    if (request.method() === 'PUT') {
      const body = request.postDataJSON();
      state.feishu.configured = Boolean(body.app_id);
      state.feishu.status = 'connected';
      state.feishu.revision += 1;
      state.feishu.config = {
        ...state.feishu.config,
        edit_revision: `fixture-rev-${state.feishu.revision}`,
        app_id: body.app_id,
        has_app_secret: Boolean(body.app_secret || state.feishu.config.has_app_secret),
        enabled: body.enabled !== false,
        owner_sender_ids: body.owner_sender_ids || [],
      };
      return fulfillJson(feishuPayload());
    }
    return fulfillJson(feishuPayload());
  }

  const activateMatch = /^\/api\/feishu\/rooms\/([^/]+)\/activate$/.exec(pathname);
  if (activateMatch && request.method() === 'POST') {
    state.feishu.activatedRoomId = activateMatch[1];
    return fulfillJson({
      activated: true,
      room_id: activateMatch[1],
      message: '已切换飞书默认群。',
      access: {
        room_id: activateMatch[1],
        project_id: state.rooms.find((r) => r.id === activateMatch[1])?.project_id || null,
        mode: 'all_groups',
        status: 'connected',
        destination: 'private',
        active: true,
        switch_command: `/modeldesk use ${activateMatch[1]}`,
      },
    });
  }

  if (pathname === '/api/autonomy/tasks') return fulfillJson({ tasks: [], worker: { online: true, state: 'running', services: {} } });
  if (pathname === '/api/muse/tasks') return fulfillJson([]);
  if (pathname === '/api/muse/status') return fulfillJson({ installed: true, permission: true, ok: true, composer_ready: true });
  if (pathname === '/api/group-tasks') return fulfillJson([]);
  if (pathname === '/api/group-tasks/engines') return fulfillJson({ engines: [] });
  if (pathname === '/api/group-tasks/approvals') return fulfillJson([]);
  if (pathname === '/api/readiness') return fulfillJson({ checked_at: '2026-11-30T10:00:00Z', worker: { online: true, state: 'running', services: {} }, agents: [] });
  if (pathname === '/api/platform/overview') return fulfillJson({ counts: {}, runtimes: [], features: [] });
  if (pathname === '/api/platform/prompts') return fulfillJson([]);
  if (pathname === '/api/platform/tools') return fulfillJson({ tools: [], mcp: [] });
  if (pathname === '/api/platform/originals') return fulfillJson({ apps: [] });
  if (pathname === '/api/skills') return fulfillJson({ installed: [], available: [] });
  if (pathname === '/api/model-connections') return fulfillJson({ connections: [] });
  if (pathname === '/api/fleet') return fulfillJson({ nodes: [], summary: {} });
  if (pathname === '/api/todo') return fulfillJson([]);
  if (pathname === '/remote/session') return fulfillJson({ authenticated: true });
  if (pathname === '/remote/info') return fulfillJson({ platform: { system: 'Darwin', is_macos: true } });

  return fulfillJson([]);
}

let browser;
try {
  const executablePath = process.env.CHROMIUM_EXECUTABLE;
  browser = await chromium.launch({
    executablePath,
    channel: executablePath ? undefined : 'chrome',
    headless: true,
  });

  // ── Part 1: (a) Single GroupWorkspace mount + (c) Honest outcome badges + (d) 60s idle polling ──
  const idleContext = await browser.newContext({ viewport: { width: 1320, height: 900 }, serviceWorkers: 'block' });
  await idleContext.route('**/*', transport);
  const idlePage = await idleContext.newPage();
  idlePage.setDefaultTimeout(10000);
  idlePage.on('pageerror', (error) => pageErrors.push(error.message));
  await idlePage.clock.install();

  await idlePage.addInitScript(({ projectId }) => {
    localStorage.setItem('modeldesk.activeProject', projectId);
  }, { projectId: baseProject.id });

  await idlePage.goto(virtualOrigin);
  await idlePage.locator('.automatic-workspace').waitFor();
  await flushBrowserWork(idlePage);

  // (a) Verify <GroupWorkspace> is NOT mounted under missions and .collaboration-modes is gone.
  assert.equal(await idlePage.locator('.automatic-workspace').count(), 1, 'missions view renders .automatic-workspace');
  assert.equal(await idlePage.locator('.group-workspace').count(), 0, 'missions view must never mount <GroupWorkspace>');
  assert.equal(await idlePage.locator('.collaboration-modes').count(), 0, 'missions view must not render .collaboration-modes');
  assert.equal(
    await idlePage.getByRole('button', { name: '前往项目群自动协作', exact: true }).count(),
    1,
    'missions header provides compact jump action to groups',
  );

  // (c) Verify fixture jobs simulating bd8c5de9 / 7c1a8970 / 76738eb1 never render "已完成".
  const sidebarHistory = idlePage.locator('.history-list .history-item');
  await sidebarHistory.first().waitFor();
  for (const [needle, expectedLabel] of [
    ['bd8c5de9', '受阻'],
    ['7c1a8970', '部分完成'],
    ['76738eb1', '受阻'],
    ['完整交付基准任务', '已完成'],
  ]) {
    const row = sidebarHistory.filter({ hasText: needle });
    assert.equal(await row.count(), 1, `Sidebar history must show fixture job ${needle}`);
    const badge = (await row.locator('.history-status').innerText()).trim();
    assert.equal(badge, expectedLabel, `Sidebar badge for ${needle} must be ${expectedLabel}, got ${badge}`);
    if (expectedLabel !== '已完成') {
      assert.notEqual(badge, '已完成', `False "已完成" badge found for ${needle}`);
    }
  }

  // Also check ProjectHub "项目历史" tab.
  await idlePage.locator('.project-materials-trigger').click();
  const projectDialog = idlePage.getByRole('dialog', { name: '项目资料与历史' });
  await projectDialog.getByRole('button', { name: '项目历史', exact: true }).click();
  const hubRows = projectDialog.locator('.project-job-list > button');
  for (const [needle, expectedLabel] of [
    ['bd8c5de9', '受阻'],
    ['7c1a8970', '部分完成'],
    ['76738eb1', '受阻'],
    ['完整交付基准任务', '已完成'],
  ]) {
    const row = hubRows.filter({ hasText: needle });
    assert.equal(await row.count(), 1, `ProjectHub history must show ${needle}`);
    const badge = (await row.locator('em').innerText()).trim();
    assert.equal(badge, expectedLabel, `ProjectHub badge for ${needle} must be ${expectedLabel}, got ${badge}`);
  }
  await projectDialog.getByRole('button', { name: '关闭项目资料' }).click();

  // Also check PlatformOperations dashboard recent/all-runs monitor.
  await idlePage.getByRole('navigation', { name: '核心工作台切换' }).getByRole('button', { name: '项目资源', exact: true }).click();
  const recentRows = idlePage.locator('.quick-recent-list > button');
  await recentRows.first().waitFor();
  for (const [needle, expectedLabel] of [
    ['bd8c5de9', '受阻'],
    ['7c1a8970', '部分完成'],
    ['76738eb1', '受阻'],
    ['完整交付基准任务', '已完成'],
  ]) {
    const row = recentRows.filter({ hasText: needle });
    assert.equal(await row.count(), 1, `Platform dashboard must show ${needle}`);
    const badge = (await row.locator('.job-monitor-status').innerText()).trim();
    assert.equal(badge, expectedLabel, `Platform dashboard badge for ${needle} must be ${expectedLabel}, got ${badge}`);
  }

  // Return to missions and run (d) 60-second idle polling soak!
  await idlePage.getByRole('navigation', { name: '核心工作台切换' }).getByRole('button', { name: /协作任务/ }).click();
  await idlePage.locator('.automatic-workspace').waitFor();
  await flushBrowserWork(idlePage);

  idlePolls.length = 0;
  recordingIdle = true;
  for (let step = 0; step < 6; step++) {
    await idlePage.clock.fastForward(10000);
    await flushBrowserWork(idlePage);
  }
  recordingIdle = false;
  const missionsIdleCount = idlePolls.length;
  assert.ok(
    missionsIdleCount < 10,
    `60s idle missions session emitted ${missionsIdleCount} HTTP polls/min (must be < 10): ${idlePolls.join(', ')}`,
  );

  // Also verify 60s idle polling on groups view with an open room!
  await idlePage.getByRole('button', { name: '前往项目群自动协作', exact: true }).click();
  await idlePage.locator('.group-workspace').waitFor();
  assert.equal(await idlePage.locator('.group-workspace').count(), 1, 'groups view mounts <GroupWorkspace> once');
  assert.equal(await idlePage.locator('.automatic-workspace').count(), 0, 'groups view unmounts missions');
  await idlePage.getByRole('button', { name: baseRoom.title }).first().click();
  await idlePage.getByRole('textbox', { name: '群聊消息' }).waitFor();
  await flushBrowserWork(idlePage);

  idlePolls.length = 0;
  recordingIdle = true;
  for (let step = 0; step < 6; step++) {
    await idlePage.clock.fastForward(10000);
    await flushBrowserWork(idlePage);
  }
  recordingIdle = false;
  const groupsIdleCount = idlePolls.length;
  assert.ok(
    groupsIdleCount < 10,
    `60s idle groups room session emitted ${groupsIdleCount} HTTP polls/min (must be < 10): ${idlePolls.join(', ')}`,
  );

  // Verify hidden-tab gating emits 0 polls over 120s, and visibilitychange refreshes on return.
  await idlePage.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
    Object.defineProperty(document, 'hidden', { value: true, configurable: true });
  });
  idlePolls.length = 0;
  recordingIdle = true;
  await idlePage.clock.fastForward(120000);
  await flushBrowserWork(idlePage);
  const hiddenPolls = idlePolls.length;
  assert.equal(hiddenPolls, 0, `Hidden tab must emit 0 polls, emitted ${hiddenPolls}: ${idlePolls.join(', ')}`);

  await idlePage.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    Object.defineProperty(document, 'hidden', { value: false, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await flushBrowserWork(idlePage);
  recordingIdle = false;
  assert.ok(idlePolls.length > 0, 'Returning to visible tab must trigger visibilitychange refresh');
  assert.deepEqual(badResponses, [], `Unexpected 404/5xx responses during idle soak: ${badResponses.join(', ')}`);
  await idleContext.close();

  // ── Part 2: (e) Scripted Journey + CDP AXTree + Fault Injection ──
  const journeyContext = await browser.newContext({ viewport: { width: 1320, height: 900 }, serviceWorkers: 'block' });
  await journeyContext.route('**/*', transport);
  const page = await journeyContext.newPage();
  page.setDefaultTimeout(10000);
  page.on('pageerror', (error) => pageErrors.push(error.message));
  const cdp = await journeyContext.newCDPSession(page);

  const metrics = { clicks: 0, inputs: 0, modals: 0, axSamples: [] };
  const clickOp = async (locator) => { metrics.clicks += 1; await locator.click(); };
  const fillOp = async (locator, value) => { metrics.inputs += 1; await locator.fill(value); };

  await page.goto(virtualOrigin);
  await page.locator('.automatic-workspace').waitFor();
  metrics.axSamples.push({ stage: 'landing', ...(await measureAXInteractive(cdp)) });

  // Step 1: Create project
  await clickOp(page.locator('.project-hub-bar').getByRole('button', { name: '新建项目' }));
  const createForm = page.getByRole('region', { name: '新建或选择项目' });
  await fillOp(createForm.getByRole('textbox', { name: '项目名称' }), '深度验证项目');
  await clickOp(createForm.getByRole('button', { name: '创建并继续', exact: true }));
  await createForm.waitFor({ state: 'hidden' });

  const createdProject = state.projects.find((item) => item.name === '深度验证项目');
  assert.ok(createdProject, 'Server must record newly created project');
  const sharedSelect = page.getByRole('combobox', { name: '选择共享项目' });
  assert.equal(await sharedSelect.inputValue(), createdProject.id, 'DOM active project matches server');
  assert.equal(
    await page.evaluate(() => localStorage.getItem('modeldesk.activeProject')),
    createdProject.id,
    'localStorage.activeProject matches server',
  );
  assert.equal(
    await page.evaluate(() => localStorage.getItem('modeldesk.project')),
    null,
    'Legacy modeldesk.project key must never be written',
  );
  metrics.axSamples.push({ stage: 'after_create_project', ...(await measureAXInteractive(cdp)) });

  // Step 2: Open group room (via compact MissionWorkspace action -> one-click room creation)
  await clickOp(page.getByRole('button', { name: '前往项目群自动协作', exact: true }));
  await page.locator('.group-workspace').waitFor();
  await clickOp(page.getByRole('button', { name: '一键建群（保存默认协作组）', exact: true }));
  await page.getByRole('textbox', { name: '群聊消息' }).waitFor();

  const createdRoom = state.rooms.find((item) => item.project_id === createdProject.id);
  assert.ok(createdRoom, 'Server must record created group room');
  assert.equal(
    await page.evaluate((projectId) => JSON.parse(localStorage.getItem(`modeldesk.groups.v1:${projectId}`) || '{}').roomId, createdProject.id),
    createdRoom.id,
    'localStorage group selection matches created room',
  );
  metrics.axSamples.push({ stage: 'in_group_room', ...(await measureAXInteractive(cdp)) });

  // Step 3: Configure Feishu -> return -> activate room as Feishu default
  await clickOp(page.getByRole('button', { name: '飞书机器人', exact: true }));
  const feishuDialog = page.getByRole('dialog', { name: '飞书机器人连接' });
  await feishuDialog.waitFor();
  metrics.modals += 1;
  metrics.axSamples.push({ stage: 'feishu_dialog_unconfigured', ...(await measureAXInteractive(cdp)) });

  await clickOp(feishuDialog.getByRole('button', { name: '配置飞书机器人', exact: true }));
  await page.getByRole('textbox', { name: '飞书 App ID' }).waitFor();
  await fillOp(page.getByRole('textbox', { name: '飞书 App ID' }), 'cli_deep_falsifier');
  await fillOp(page.getByRole('textbox', { name: '飞书 App Secret' }), 'secret_deep_falsifier');
  await clickOp(page.getByRole('button', { name: '保存飞书设置', exact: true }));
  await page.getByText('飞书设置已保存', { exact: false }).waitFor();
  assert.equal(state.feishu.configured, true, 'Server persisted Feishu credentials');

  await clickOp(page.getByRole('navigation', { name: '核心工作台切换' }).getByRole('button', { name: /项目群聊/ }));
  await page.getByRole('textbox', { name: '群聊消息' }).waitFor();
  await clickOp(page.getByRole('button', { name: '飞书机器人', exact: true }));
  await feishuDialog.waitFor();
  metrics.modals += 1;
  await clickOp(feishuDialog.getByRole('button', { name: '一键设为飞书当前默认群', exact: true }));
  await feishuDialog.getByText('已将本群设为飞书当前默认群', { exact: false }).waitFor();
  assert.equal(state.feishu.activatedRoomId, createdRoom.id, 'Server activated the exact created room for Feishu');
  metrics.axSamples.push({ stage: 'feishu_activated', ...(await measureAXInteractive(cdp)) });
  await clickOp(feishuDialog.getByRole('button', { name: '关闭飞书连接' }));

  // ── Fault Injection Matrix (0 DOM / localStorage / server divergence) ──

  // Fault 1: Aborted POST via route.abort('failed') preserves durable client_request_id receipt.
  fault.abortNextMessagePost = true;
  await page.getByRole('textbox', { name: '群聊消息' }).fill('容错测试：断网后重试');
  await page.getByRole('button', { name: '开始完成任务', exact: true }).click();
  const retryButton = page.getByRole('button', { name: '重试上次发送', exact: true });
  await retryButton.waitFor();
  const savedReceipt = await page.evaluate(
    ({ projectId, roomId }) => JSON.parse(localStorage.getItem(`modeldesk.groups.v1:${projectId}:${roomId}:submission`) || 'null'),
    { projectId: createdProject.id, roomId: createdRoom.id },
  );
  assert.ok(savedReceipt?.id, 'Aborted POST must persist submission receipt in localStorage');
  assert.equal(postedMessagePayloads.at(-1)?.body?.client_request_id, savedReceipt.id);

  // Fault 2: Delayed stale status poll must not overwrite newer model catalog!
  fault.statusPollHeld = Promise.withResolvers();
  fault.releaseStatusPoll = Promise.withResolvers();
  fault.holdNextStatusPoll = true;
  // Trigger a status refresh via visibilitychange while stale poll is held.
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await fault.statusPollHeld.promise;
  // Update server status with a newer model and trigger a newer refresh before releasing the stale one.
  state.statusModels = [...models, { id: 'gpt-6.4-fresh', label: 'Fresh Model', provider: 'codex', verified: true }];
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await flushBrowserWork(page);
  fault.releaseStatusPoll.resolve();
  await flushBrowserWork(page);

  // Fault 3: Mid-flight project switch while previous project's assets read is delayed.
  fault.assetsHeld = Promise.withResolvers();
  fault.releaseAssets = Promise.withResolvers();
  fault.holdNextAssetsProjectId = createdProject.id;
  // Re-select createdProject? Already selected, so switch to baseProject and immediately verify stale response isolation:
  // Trigger assets read on baseProject? Instead hold createdProject when switching base -> created -> base!
  await sharedSelect.selectOption(baseProject.id);
  await flushBrowserWork(page);
  await sharedSelect.selectOption(createdProject.id);
  await fault.assetsHeld.promise;
  // Mid-flight switch back to baseProject BEFORE createdProject assets response arrives!
  await sharedSelect.selectOption(baseProject.id);
  fault.releaseAssets.resolve();
  await flushBrowserWork(page);

  assert.equal(await sharedSelect.inputValue(), baseProject.id, 'Mid-flight switch DOM holds target project');
  assert.equal(
    await page.evaluate(() => localStorage.getItem('modeldesk.activeProject')),
    baseProject.id,
    'Mid-flight switch localStorage holds target project',
  );
  assert.equal(
    await page.evaluate(() => localStorage.getItem('modeldesk.project')),
    null,
    'Mid-flight switch never writes legacy modeldesk.project',
  );
  // Open project materials modal for baseProject and ensure stale createdProject asset did NOT leak in!
  await page.locator('.project-materials-trigger').click();
  const baseDialog = page.getByRole('dialog', { name: '项目资料与历史' });
  await baseDialog.waitFor();
  assert.equal(
    await baseDialog.getByText(`stale-from-${createdProject.id}.txt`).count(),
    0,
    'Delayed assets response from previous project must never leak into newly selected project',
  );
  await baseDialog.getByRole('button', { name: '关闭项目资料' }).click();

  // Verify newer model survived the delayed stale status poll (Fault 2 verification in UI):
  await page.getByRole('navigation', { name: '核心工作台切换' }).getByRole('button', { name: /Agent 与连接/ }).click();
  await page.getByRole('button', { name: '成员与分工', exact: true }).click();
  await page.getByRole('button', { name: '统筹模型（Ruler）', exact: true }).click();
  const rulerPicker = page.getByRole('dialog', { name: '统筹模型（Ruler）', exact: true });
  await rulerPicker.locator('[data-model-option]').filter({ hasText: 'gpt-6.4-fresh' }).waitFor();
  assert.equal(
    await rulerPicker.locator('[data-model-option]').filter({ hasText: 'stale-old-model' }).count(),
    0,
    'Delayed stale status poll must never overwrite newer catalog',
  );
  await rulerPicker.getByRole('button', { name: '关闭模型选择' }).click();

  // Fault 4: Switch back to createdProject + groups -> page.reload() -> verify 0 state divergence & idempotent retry!
  await sharedSelect.selectOption(createdProject.id);
  await page.getByRole('navigation', { name: '核心工作台切换' }).getByRole('button', { name: /项目群聊/ }).click();
  await page.getByRole('textbox', { name: '群聊消息' }).waitFor();
  await page.reload();
  await page.getByRole('textbox', { name: '群聊消息' }).waitFor();

  assert.equal(await sharedSelect.inputValue(), createdProject.id, 'Post-reload DOM project matches server');
  assert.equal(
    await page.evaluate(() => localStorage.getItem('modeldesk.activeProject')),
    createdProject.id,
    'Post-reload localStorage activeProject matches DOM',
  );
  assert.equal(
    await page.getByRole('combobox', { name: '打开项目群聊' }).inputValue(),
    createdRoom.id,
    'Post-reload DOM room matches localStorage & server',
  );
  // Pending receipt from Fault 1 survived reload; retry reuses exact client_request_id and clears receipt.
  await retryButton.waitFor();
  const postCountBeforeRetry = postedMessagePayloads.length;
  await retryButton.click();
  await retryButton.waitFor({ state: 'hidden' });
  assert.equal(postedMessagePayloads.length, postCountBeforeRetry + 1);
  assert.equal(
    postedMessagePayloads.at(-1).body.client_request_id,
    savedReceipt.id,
    'Post-reload retry must reuse the exact saved client_request_id',
  );
  assert.equal(
    (state.roomMessages.get(createdRoom.id) || []).length,
    1,
    'Server must have exactly 1 deduplicated job across aborted POST + reload + retry',
  );
  await page.getByText('容错验证交付完成。').first().waitFor();
  const receiptAfterRetry = await page.evaluate(
    ({ projectId, roomId }) => localStorage.getItem(`modeldesk.groups.v1:${projectId}:${roomId}:submission`),
    { projectId: createdProject.id, roomId: createdRoom.id },
  );
  assert.equal(receiptAfterRetry, null, 'localStorage pending submission must be cleared after server confirms');

  assert.deepEqual(badResponses, [], `Unexpected 404/5xx responses: ${badResponses.join(', ')}`);
  assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join(', ')}`);

  const axSummary = metrics.axSamples.map((s) => `${s.stage}=${s.interactive}`).join(', ');
  console.log(
    `Deep falsifiers passed: localStorageSchemas=${staticAudit.totalSchemas} (<35, modeldesk.project writes=0), `
    + `singleGroupWorkspaceMount=ok, falseCompleteBadges=0, `
    + `idlePolls60s(missions=${missionsIdleCount}, groups=${groupsIdleCount}, hidden=${hiddenPolls}, errors=0), `
    + `journey(clicks=${metrics.clicks}, inputs=${metrics.inputs}, modals=${metrics.modals}, AXInteractive=[${axSummary}]), `
    + `faultInjection(abortPost+stalePoll+midFlightSwitch+reload)=0_divergence.`,
  );
  await journeyContext.close();
} finally {
  await browser?.close();
  await fixture.close();
}
