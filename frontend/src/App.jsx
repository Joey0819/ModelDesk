import ModelCatalogProvider from './components/ModelCatalogProvider';
import ModelPicker from './components/ModelPicker';
import { initialModels, retainCatalogOnFailure } from './model-catalog-state';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { PLATFORM_SECTIONS } from './platform-settings';
import { platformApi, workbenchApi } from './api';
import { MODES } from './workbench-modes';
import WorkspaceNavigation from './components/WorkspaceNavigation';
import ConversationMoreActions from './components/ConversationMoreActions';
import MissionWorkspace from './components/MissionWorkspace';
import GroupWorkspace from './components/GroupWorkspace';
import AgentSettings from './components/AgentSettings';
import MuseDesktopPanel from './components/MuseDesktopPanel';
import RemoteAccessGate from './components/RemoteAccessGate';
import RemoteAccessPanel from './components/RemoteAccessPanel';
import AutonomyTaskCenter from './components/AutonomyTaskCenter';
import { REMOTE_CLIENT } from './api-base';
import { machineShort, hostIsMacos } from './machine';
import { groupScopeKey, readGroupSelection } from './group-state';
import { groupApi } from './group-api';
import { groupTaskApi } from './group-task-api';
import { autonomyApi } from './autonomy-api';
import { checkAutonomyTarget, scopedAutonomyTasks } from './autonomy-state';
import { applyEvent, hydrateJob } from './workbench-state';
import { Icon, Markdown, JobOutput, ResultProvenance, StagePending } from './components/WorkbenchResults';
import ProjectWorkspace from './components/ProjectWorkspace';
import ProjectProvider from './components/ProjectProvider';
import ProjectHub from './components/ProjectHub';
import AttachmentComposer from './components/AttachmentComposer';
import JobAttachments from './components/JobAttachments';
import { useProjects, projectDraftKey, projectSessionKey } from './project-context';
import { attachmentIssues } from './attachment-files';
import ToolSettings from './components/ToolSettings';
import WorkflowEditor from './components/WorkflowEditor';
import WorkflowFailureNotice from './components/WorkflowFailureNotice';
import TodoBoard from './components/TodoBoard';
import { checkGroupTaskResult, checkWorkbenchResult, TODO_SOURCES, todoResultRef } from './todo-state';
import { defaultWorkflow, workflowErrors } from './workflow-settings';
import PlatformWorkspace from './components/PlatformWorkspace';
import ContextAttachments from './components/ContextAttachments';
import ArtifactPanel from './components/ArtifactPanel';
import CommandPalette from './components/CommandPalette';
import { CopyTextButton } from './components/ConversationActions';
import { SESSION_KEY, DRAFT_KEY, WORKSPACE_KEY, sessionFor, readConversationWorkspaces, readSessions, readConversationDrafts, conversationDraft, sourceSelection, conversationPreferences, restoredSession, conversationGroups, previousTurns, taskTitle } from './workbench-sessions';
import { EMPTY_CONTEXT, contextErrors, jobContext } from './platform-settings';
import './App.css';
import './components/PlatformTheme.css';
import './WorkbenchShell.css';

const STATUS_LABELS = { queued: '等待开始', running: '运行中', complete: '已完成', completed: '已完成', failed: '失败', error: '失败', cancelled: '已停止', interrupted: '已中断' };
const active = (job) => ['queued', 'running'].includes(job?.status);
const TODO_SCOPE_KEY = 'modeldesk.todo.scope';
const TODO_SOURCE_KEY = 'modeldesk.todo.source';

function savedTodoScope() {
  try {
    const scope = JSON.parse(localStorage.getItem(TODO_SCOPE_KEY));
    if (scope?.type === 'personal') return { type: 'personal' };
    if (scope?.type === 'project' && typeof scope.projectId === 'string') return scope;
    if (scope?.type === 'room' && typeof scope.roomId === 'string' && (scope.projectId === null || typeof scope.projectId === 'string')) return scope;
  } catch { /* An invalid cached selection can be replaced from the board. */ }
  return { type: 'all' };
}

const compactResultsQuery = '(max-width: 1600px)';
function subscribeToResultsLayout(listener) {
  const query = window.matchMedia(compactResultsQuery);
  query.addEventListener('change', listener);
  return () => query.removeEventListener('change', listener);
}
const usesCompactResults = () => window.matchMedia(compactResultsQuery).matches;

function dateLabel(date) {
  if (!date) return '';
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(date));
}

export default function App() { return <RemoteAccessGate><ProjectProvider><ModelDeskWorkspace /></ProjectProvider></RemoteAccessGate>; }

function ModelDeskWorkspace() {
  const projectHub = useProjects();
  const { activeProjectId, assets: projectAssets, refreshProjects } = projectHub;
  const [mode, setMode] = useState(() => Object.hasOwn(MODES, localStorage.getItem('modeldesk.mode')) ? localStorage.getItem('modeldesk.mode') : 'chat');
  const [bootSession] = useState(() => sessionFor(readSessions(localStorage), mode, activeProjectId));
  const [bootPreferences] = useState(() => conversationPreferences(bootSession.preferences));
  const [workspace, setWorkspace] = useState(() => {
    const saved = localStorage.getItem('modeldesk.view');
    if (!saved) return 'missions';
    return ['agents', 'groups', 'missions', 'projects', 'todo', 'platform'].includes(saved) ? saved : 'tools';
  });
  const agentsView = workspace === 'agents';
  const groupsView = workspace === 'groups';
  const missionView = workspace === 'missions';
  const projectView = workspace === 'projects';
  const todoView = workspace === 'todo';
  const platformView = workspace === 'platform';
  const [todoScope, setTodoScope] = useState(savedTodoScope);
  const [todoSource, setTodoSource] = useState(() => {
    const saved = localStorage.getItem(TODO_SOURCE_KEY);
    return Object.hasOwn(TODO_SOURCES, saved) ? saved : '';
  });
  const [todoRoomCatalog, setTodoRoomCatalog] = useState({ rooms: [], loading: true, error: '' });
  const [todoCatalogRevision, setTodoCatalogRevision] = useState(0);
  const [agentSettingsSection, setAgentSettingsSection] = useState('agents');
  const [groupTarget, setGroupTarget] = useState(null);
  const groupNavigation = useRef(0);
  const [groupContext, setGroupContext] = useState(() => ({ ...EMPTY_CONTEXT, project_id: activeProjectId }));
  const [projectRooms, setProjectRooms] = useState([]);
  const [paletteRooms, setPaletteRooms] = useState([]);
  const [activeGroupRoomId, setActiveGroupRoomId] = useState(() => readGroupSelection(localStorage, activeProjectId));
  const [platformSection, setPlatformSection] = useState(() => {
    const saved = localStorage.getItem('modeldesk.platformSection');
    return Object.hasOwn(PLATFORM_SECTIONS, saved) ? saved : 'overview';
  });
  const [platformAgentTab, setPlatformAgentTab] = useState('agents');
  const [context, setContext] = useState(() => ({ ...sourceSelection(bootSession.context), project_id: activeProjectId }));
  const [theme, setTheme] = useState(() => localStorage.getItem('modeldesk.theme') === 'dark' ? 'dark' : 'light');
  const [status, setStatus] = useState(null);
  const [jobs, setJobs] = useState([]);
  const [jobId, setJobId] = useState(() => bootSession.job_id || null);
  const [job, setJob] = useState(null);
  const [models, setModels] = useState(bootPreferences.models);
  const [reviewModels, setReviewModels] = useState(() => { try { return conversationPreferences({ models: JSON.parse(localStorage.getItem('modeldesk.reviewModels') || '[]') }).models; } catch { return []; } });
  const [chairman, setChairman] = useState(bootPreferences.chairman);
  const [rounds, setRounds] = useState(bootPreferences.rounds);
  const [systemPrompt, setSystemPrompt] = useState(bootPreferences.system_prompt);
  const [relayPrompt, setRelayPrompt] = useState(bootPreferences.relay_prompt);
  const [roles, setRoles] = useState(bootPreferences.roles);
  const [contextTurns, setContextTurns] = useState(bootPreferences.context_turns);
  const [workflows, setWorkflows] = useState(() => { try { const saved = JSON.parse(localStorage.getItem('modeldesk.workflows') || '{}'); return saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {}; } catch { return {}; } });
  const [prompt, setPrompt] = useState(() => bootSession.draft || '');
  const [attachmentPending, setAttachmentPending] = useState(false);
  const [workflowEditSignal, setWorkflowEditSignal] = useState(0);
  const [starting, setStarting] = useState(false);
  const [canceling, setCanceling] = useState(false);
  const [error, setError] = useState('');
  const [streamError, setStreamError] = useState(false);
  const [modelMenu, setModelMenu] = useState(false);
  const [remotePanel, setRemotePanel] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => localStorage.getItem('modeldesk.sidebarCollapsed') === 'on');
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  const [historyFilter, setHistoryFilter] = useState('all');
  const [refreshing, setRefreshing] = useState(false);
  const [historyQuery, setHistoryQuery] = useState('');
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [rememberConversation, setRememberConversation] = useState(() => localStorage.getItem('modeldesk.conversationMemory') !== 'off');
  const [artifactsOpen, setArtifactsOpen] = useState(() => localStorage.getItem('modeldesk.artifactsOpen') !== 'off');
  const [artifactWidth, setArtifactWidth] = useState(() => Math.max(320, Math.min(Math.max(320, Math.min(680, window.innerWidth - 744)), Number(localStorage.getItem('modeldesk.artifactWidth')) || 420)));
  const [artifactJob, setArtifactJob] = useState(null);
  const [projectTarget, setProjectTarget] = useState(null);
  const [mobileArtifactsOpen, setMobileArtifactsOpen] = useState(false);
  const compactResults = useSyncExternalStore(subscribeToResultsLayout, usesCompactResults, () => false);
  const [groupResultShortcut, setGroupResultShortcut] = useState(null);
  const registerGroupResultShortcut = useCallback((openResult) => setGroupResultShortcut(() => openResult), []);
  const [loadedTurns, setLoadedTurns] = useState([]);
  const inputRef = useRef(null);
  const navigationTrigger = useRef(null);
  const sidebarCloseRef = useRef(null);
  const focusNewConversation = useRef(false);
  const mainRef = useRef(null);
  const attachmentRef = useRef(null);
  const projectScopeRef = useRef(activeProjectId);
  const streamRef = useRef(null);
  const preferencesSet = useRef(false);
  const initialModeSet = useRef(Object.hasOwn(MODES, localStorage.getItem('modeldesk.mode')));
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const artifactRequest = useRef(0);
  useEffect(() => { localStorage.setItem(TODO_SCOPE_KEY, JSON.stringify(todoScope)); }, [todoScope]);
  useEffect(() => { localStorage.setItem(TODO_SOURCE_KEY, todoSource); }, [todoSource]);
  useEffect(() => {
    if (!todoView) return;
    let disposed = false;
    refreshProjects();
    groupApi.catalog().then((rooms) => {
      if (!disposed) setTodoRoomCatalog({ rooms, loading: false, error: '' });
    }).catch((failure) => {
      if (!disposed) setTodoRoomCatalog({ rooms: [], loading: false, error: failure.message });
    });
    return () => { disposed = true; };
  }, [todoView, todoCatalogRevision, refreshProjects]);
  useEffect(() => {
    let disposed = false;
    const loadRooms = () => {
      groupApi.list(activeProjectId).then((result) => {
        if (disposed) return;
        const list = Array.isArray(result) ? result : [];
        setProjectRooms(list.filter((room) => room && typeof room.id === 'string' && (room.project_id || null) === activeProjectId));
      }).catch(() => { /* Keep existing rooms on transient failure. */ });
    };
    loadRooms();
    const syncSelection = () => setActiveGroupRoomId(readGroupSelection(localStorage, activeProjectId));
    syncSelection();
    window.addEventListener('modeldesk-groups-changed', loadRooms);
    window.addEventListener('modeldesk-group-selection-changed', syncSelection);
    return () => {
      disposed = true;
      window.removeEventListener('modeldesk-groups-changed', loadRooms);
      window.removeEventListener('modeldesk-group-selection-changed', syncSelection);
    };
  }, [activeProjectId]);
  useEffect(() => {
    if (!commandPaletteOpen) return;
    let disposed = false;
    groupApi.catalog().then((rooms) => {
      if (!disposed && Array.isArray(rooms)) setPaletteRooms(rooms);
    }).catch(() => { /* Fall back to current project rooms when catalog is unavailable. */ });
    return () => { disposed = true; };
  }, [commandPaletteOpen]);
  const sessionsRef = useRef(readSessions(localStorage));
  const conversationDraftsRef = useRef(readConversationDrafts(localStorage));
  const workspacesRef = useRef(readConversationWorkspaces(localStorage));
  const rememberSession = useCallback((nextMode, patch, projectId = projectScopeRef.current) => {
    const key = projectSessionKey(projectId, nextMode);
    sessionsRef.current = { ...sessionsRef.current, [key]: { ...sessionsRef.current[key], ...patch } };
    localStorage.setItem(SESSION_KEY, JSON.stringify(sessionsRef.current));
  }, []);

  useEffect(() => {
    localStorage.setItem('modeldesk.mode', mode);
    if ((context.project_id || null) !== activeProjectId) return;
    const key = projectSessionKey(activeProjectId, mode);
    const preferences = { models, chairman, rounds, system_prompt: systemPrompt, relay_prompt: relayPrompt, roles, context_turns: contextTurns };
    sessionsRef.current = { ...sessionsRef.current, [key]: { ...sessionsRef.current[key], draft: prompt, context: sourceSelection(context), preferences } };
    if (!job || job.id === jobId && (job.project_id || null) === activeProjectId) {
      const workspace = projectDraftKey(activeProjectId, job?.conversation_id || job?.id || 'new');
      workspacesRef.current = { ...workspacesRef.current, [workspace]: { draft: prompt, context: sourceSelection(context), preferences, job_id: jobId } };
      localStorage.setItem(WORKSPACE_KEY, JSON.stringify(workspacesRef.current));
    }
    localStorage.setItem(SESSION_KEY, JSON.stringify(sessionsRef.current));
  }, [mode, prompt, context, models, chairman, rounds, systemPrompt, relayPrompt, roles, contextTurns, activeProjectId, job, jobId]);

  useEffect(() => {
    if (!job || job.id !== jobId || (job.project_id || null) !== activeProjectId) return;
    conversationDraftsRef.current = { ...conversationDraftsRef.current, [projectDraftKey(activeProjectId, job.conversation_id || job.id)]: prompt };
    localStorage.setItem(DRAFT_KEY, JSON.stringify(conversationDraftsRef.current));
  }, [job, jobId, prompt, activeProjectId]);

  const statusSequence = useRef(0);
  const appliedStatusSequence = useRef(0);
  const refreshStatus = useCallback(async () => {
    const sequence = ++statusSequence.current;
    try {
      const current = await workbenchApi.status();
      // A late poll must not replace a newer catalog read by the picker.
      if (sequence > appliedStatusSequence.current) {
        appliedStatusSequence.current = sequence;
        setStatus((previous) => retainCatalogOnFailure(previous, current));
        if (!preferencesSet.current) {
          preferencesSet.current = true;
          let saved = []; try { saved = sessionFor(sessionsRef.current, modeRef.current, projectScopeRef.current)?.preferences?.models?.length ? sessionFor(sessionsRef.current, modeRef.current, projectScopeRef.current).preferences.models : JSON.parse(localStorage.getItem('modeldesk.models') || '[]'); } catch { /* Ignore stale preferences. */ }
          setModels(initialModels(Array.isArray(saved) ? saved : [], current.models));
        }
      }
      return current;
    } catch (failure) {
      if (sequence > appliedStatusSequence.current) {
        appliedStatusSequence.current = sequence;
        setStatus((previous) => retainCatalogOnFailure(previous, { checked_at: previous?.checked_at, gateway: { online: false, error: failure.message }, providers: previous?.providers || [], models: [], tools: {}, connections_error: '暂时无法读取连接，保留上次模型列表。' }));
      }
      return null;
    }
  }, []);

  const refresh = useCallback(async () => {
    const [current, [jobsResult, projectJobsResult]] = await Promise.all([
      refreshStatus(),
      Promise.allSettled([workbenchApi.listJobs(), activeProjectId ? workbenchApi.listJobs(activeProjectId) : Promise.resolve([])]),
    ]);
    if (jobsResult.status === 'fulfilled') {
      const globalJobs = Array.isArray(jobsResult.value) ? jobsResult.value : jobsResult.value.jobs || [];
      const projectJobs = projectJobsResult.status === 'fulfilled' ? (Array.isArray(projectJobsResult.value) ? projectJobsResult.value : projectJobsResult.value.jobs || []) : [];
      setJobs([...new Map([...globalJobs, ...projectJobs].map((item) => [item.id, item])).values()]);
    }
    else setError(jobsResult.reason.message);
    return current;
  }, [activeProjectId, refreshStatus]);

  useEffect(() => { refresh(); const timer = setInterval(refresh, 15000); return () => clearInterval(timer); }, [refresh]);
  useEffect(() => {
    if (!jobId) return;
    let disposed = false; let source;
    workbenchApi.getJob(jobId).then((loaded) => {
      if (disposed) return;
      if (!MODES[loaded.mode]) { setJobId(null); return; }
      if ((loaded.project_id || null) !== projectScopeRef.current) return;
      setJob(hydrateJob(loaded)); setStreamError(false); localStorage.setItem('modeldesk.lastJob', jobId);
      const selectedMode = initialModeSet.current ? modeRef.current : loaded.mode;
      if (!initialModeSet.current) { setMode(loaded.mode); initialModeSet.current = true; }
      const workspace = workspacesRef.current[projectDraftKey(loaded.project_id, loaded.conversation_id || loaded.id)];
      const saved = workspace?.job_id === loaded.id ? workspace : restoredSession(sessionsRef.current, selectedMode, loaded);
      setContext(saved.context);
      rememberSession(selectedMode, { job_id: loaded.id });
      preferencesSet.current = true;
      const restoredModels = saved.preferences.models.length ? saved.preferences.models : loaded.models;
      setModels(restoredModels); localStorage.setItem('modeldesk.models', JSON.stringify(restoredModels));
      setChairman(saved.preferences.chairman); setRounds(saved.preferences.rounds);
      setSystemPrompt(saved.preferences.system_prompt); setRoles(saved.preferences.roles); setContextTurns(saved.preferences.context_turns);
      setRelayPrompt(saved.preferences.relay_prompt);
      if (loaded.workflow) setWorkflows((previous) => ({ ...previous, [projectSessionKey(loaded.project_id, loaded.mode)]: loaded.workflow }));
      if (!active(loaded)) return;
      const after = Math.max(0, ...(loaded.events || []).map((e) => e.seq || 0)); source = workbenchApi.events(jobId, after); streamRef.current = source;
      source.onmessage = (message) => {
        if (disposed) return;
        let event; try { event = JSON.parse(message.data); } catch { return; }
        if (!event.seq && message.lastEventId) event.seq = Number(message.lastEventId);
        setStreamError(false); setJob((previous) => applyEvent(previous, event));
        if (['complete', 'error', 'cancelled'].includes(event.type)) { source.close(); workbenchApi.getJob(jobId).then((full) => { if (!disposed) setJob(hydrateJob(full)); }).catch(() => {}); refresh(); }
      };
      source.onerror = () => { if (!disposed) setStreamError(true); };
    }).catch((failure) => { if (!disposed) { setError(failure.message); setJobId(null); localStorage.removeItem('modeldesk.lastJob'); } });
    return () => { disposed = true; source?.close(); streamRef.current = null; };
  }, [jobId, refresh, rememberSession]);

  useEffect(() => {
    if (projectScopeRef.current === activeProjectId) return;
    const previous = projectScopeRef.current; projectScopeRef.current = activeProjectId;
    const saved = sessionFor(sessionsRef.current, modeRef.current, activeProjectId);
    let disposed = false;
    queueMicrotask(() => {
      if (disposed) return; artifactRequest.current += 1;
      setJobId(saved.job_id || null); setJob(null); setArtifactJob(null); setError(''); setStreamError(false);
      setPrompt(previous === null && !job ? prompt : saved.draft || '');
      setContext({ ...sourceSelection(saved.context), project_id: activeProjectId });
      const preferences = conversationPreferences(saved.preferences); const defaults = ['gpt-6.1-sol', 'gemini-3-flash'].filter((id) => status?.models?.some((item) => item.id === id)); setModels(preferences.models.length ? preferences.models : defaults); setChairman(preferences.chairman); setRounds(preferences.rounds); setSystemPrompt(preferences.system_prompt); setRelayPrompt(preferences.relay_prompt); setRoles(preferences.roles); setContextTurns(preferences.context_turns);
      if (projectView) setProjectTarget(activeProjectId ? { project_id: activeProjectId } : null);
    });
    return () => { disposed = true; };
  }, [activeProjectId, job, prompt, projectView, status]);

  const openWorkspace = (next) => {
    setWorkspace(next);
    setSidebarOpen(false);
    localStorage.setItem('modeldesk.view', next);
  };
  const selectMode = (next) => {
    initialModeSet.current = true;
    rememberSession(mode, { job_id: jobId, draft: prompt, context: sourceSelection(context) });
    rememberSession(next, { job_id: jobId, draft: prompt, context: sourceSelection(context) });
    setMode(next); openWorkspace('tools'); setSettingsOpen(false); setError('');
    artifactRequest.current += 1; setArtifactJob(null);
  };
  const selectJob = (item, { focusResult = false } = {}) => {
    initialModeSet.current = true;
    rememberSession(mode, { job_id: jobId, draft: prompt, context: sourceSelection(context) });
    if ((item.project_id || null) !== projectScopeRef.current) {
      projectScopeRef.current = item.project_id || null; projectHub.selectProject(item.project_id || null); setJobId(null); setJob(null); setContext(sourceSelection(item));
    }
    if (item.group_room_id) {
      openGroupRoom(item.project_id, item.group_room_id, focusResult ? hydrateJob(item) : null);
      return;
    }
    if (['review', 'sdk_script'].includes(item.mode)) {
      if (item.mode === 'review') openProjects({ project_id: item.project_id, review_id: item.id });
      const request = ++artifactRequest.current;
      workbenchApi.getJob(item.id).then((full) => { if (request === artifactRequest.current) { setArtifactJob(hydrateJob(full)); setArtifactsOpen(true); setMobileArtifactsOpen(true); } }).catch((failure) => setError(failure.message));
      return;
    }
    if (!Object.hasOwn(MODES, item.mode)) return;
    const workspace = workspacesRef.current[projectDraftKey(item.project_id, item.conversation_id || item.id)];
    const draft = item.id === jobId ? prompt : workspace?.draft ?? conversationDraft(conversationDraftsRef.current, item);
    rememberSession(item.mode, { job_id: item.id, draft, context: workspace?.context || sourceSelection(item) }, item.project_id);
    openWorkspace('tools');
    artifactRequest.current += 1; setArtifactJob(null);
    if (item.id === jobId) return;
    setMode(item.mode); setJob(null); setArtifactJob(null); setJobId(item.id); setPrompt(draft); setContext(workspace?.context || sourceSelection(item)); setError('');
  };
  const openTodoResult = async (card) => {
    const request = ++artifactRequest.current;
    const ref = todoResultRef(card);
    if (!ref) throw new Error('此卡片没有可验证的成果记录，请刷新看板后重试。');
    if (ref.kind === 'group_agent') {
      const saved = await groupTaskApi.get(ref.id, ref.project_id, ref.room_id);
      checkGroupTaskResult(ref, saved);
      if (request !== artifactRequest.current) return;
      setArtifactJob({ ...saved, mode: 'group_agent' });
      setArtifactsOpen(true);
      setMobileArtifactsOpen(true);
      return;
    }
    const saved = await workbenchApi.getJob(ref.id);
    checkWorkbenchResult(card, saved);
    if (saved.group_room_id) await groupApi.get(saved.group_room_id, saved.project_id);
    if (request !== artifactRequest.current) return;
    selectJob(saved, { focusResult: true });
    if (!saved.group_room_id) {
      setArtifactsOpen(true);
      setMobileArtifactsOpen(true);
    }
  };
  const openAutonomyTask = async (target) => {
    const id = target?.id || target?.task_id;
    if (!id) throw new Error('任务通知缺少记录编号，请打开后台任务重试。');
    const request = ++artifactRequest.current;
    const [saved, inbox] = await Promise.all([workbenchApi.getJob(id), autonomyApi.list(target.project_id || null)]);
    if (request !== artifactRequest.current) return;
    const task = scopedAutonomyTasks(inbox, target.project_id).find((item) => item.id === id);
    checkAutonomyTarget(task, saved);
    if (task.room_id) await groupApi.get(task.room_id, task.project_id);
    if (request !== artifactRequest.current) return;
    await autonomyApi.read(id, task.project_id);
    if (request !== artifactRequest.current) return;
    selectJob(saved, { focusResult: true });
    globalThis.dispatchEvent?.(new Event('modeldesk-autonomy-changed'));
  };
  const autonomyOpenRef = useRef(null);
  autonomyOpenRef.current = openAutonomyTask;
  useEffect(() => {
    const unsubscribe = globalThis.modelDesk?.onOpenAutonomyTask?.((target) => {
      autonomyOpenRef.current?.(target).catch((failure) => {
        setError(failure.message);
        globalThis.dispatchEvent?.(new CustomEvent('modeldesk-autonomy-open-error', { detail: failure.message }));
      });
    });
    return () => { if (typeof unsubscribe === 'function') unsubscribe(); };
  }, []);
  const newTask = (nextMode) => { const target = typeof nextMode === 'string' && Object.hasOwn(MODES, nextMode) ? nextMode : mode; artifactRequest.current += 1; rememberSession(target, { job_id: null, draft: '' }); setJobId(null); setJob(null); setArtifactJob(null); setPrompt(''); setContext((previous) => ({ ...previous, attachment_ids: [] })); setError(''); setStreamError(false); localStorage.removeItem('modeldesk.lastJob'); inputRef.current?.focus(); };
  const openNewConversation = () => {
    focusNewConversation.current = workspace !== 'tools' || sidebarOpen || commandPaletteOpen;
    selectMode(mode);
    newTask(mode);
  };
  const chooseModels = (next) => { setModels(next); localStorage.setItem('modeldesk.models', JSON.stringify(next)); };
  const tool = status?.tools?.[mode];
  const toolAvailable = typeof tool === 'boolean' ? tool : tool?.available !== false;
  const minimum = ['chat', 'crewai', 'camel_workforce', 'crewai_flow'].includes(mode) ? 1 : 2;
  const roleMode = ['camel', 'crewai', 'camel_workforce', 'crewai_flow'].includes(mode);
  const workflowKey = projectSessionKey(activeProjectId, mode);
  const configuration = roleMode ? workflows[workflowKey] || ((bootSession.context?.project_id || null) === activeProjectId ? workflows[mode] : null) || defaultWorkflow(mode, models) : null;
  const configurationErrors = roleMode ? workflowErrors(configuration, mode, models) : [];
  const selectionValid = models.length >= minimum && (mode !== 'camel' || models.length === 2) && configurationErrors.length === 0;
  const changeWorkflow = (next) => { const updated = { ...workflows, [workflowKey]: next }; setWorkflows(updated); localStorage.setItem('modeldesk.workflows', JSON.stringify(updated)); };
  const running = active(job);
  const canSubmit = Boolean(prompt.trim() && !starting && !running && status?.gateway?.online && toolAvailable && selectionValid && (context.project_id || null) === activeProjectId && !attachmentPending && projectHub.transfers === 0 && attachmentIssues(projectAssets, context.attachment_ids, context.include_project_assets).length === 0 && contextErrors(context).length === 0);
  const send = async (event) => {
    event?.preventDefault(); if (!canSubmit) return;
    const request = artifactRequest.current;
    setStarting(true); setError(''); setStreamError(false); setModelMenu(false);
    try { const created = await workbenchApi.createJob({ mode, prompt: prompt.trim(), models, chairman: mode === 'council' ? chairman : undefined, rounds, conversation_id: rememberConversation ? job?.conversation_id : undefined, system_prompt: systemPrompt, context_turns: contextTurns, ...(mode === 'group' ? { relay_prompt: relayPrompt, roles: Object.fromEntries(models.map((id) => [id, roles[id] || ''])) } : {}), ...jobContext(context), project_id: activeProjectId, ...(roleMode ? { workflow: { ...configuration, knowledge_ids: context.knowledge_ids, memory_scope: context.memory_scope, project_id: context.project_id, snapshot_id: context.snapshot_id, mcp_server_ids: context.mcp_server_ids } } : {}) }); setJobs((previous) => [created, ...previous.filter((j) => j.id !== created.id)]); if (request === artifactRequest.current) { rememberSession(mode, { job_id: created.id, draft: '', context: sourceSelection(context) }); setJob(created); setJobId(created.id); setArtifactJob(null); setPrompt(''); setContext((previous) => ({ ...previous, attachment_ids: [] })); } }
    catch (failure) { if (request === artifactRequest.current) setError(failure.message); } finally { setStarting(false); }
  };
  const cancel = async () => { if (!job || canceling) return; const request = artifactRequest.current; setCanceling(true); try { const stopped = await workbenchApi.cancelJob(job.id); if (request === artifactRequest.current) { setJob(hydrateJob(stopped)); streamRef.current?.close(); setStreamError(false); } refresh(); } catch (failure) { if (request === artifactRequest.current) setError(failure.message); } finally { setCanceling(false); } };
  const prepareFailedTask = (category) => { setPrompt(job.prompt || ''); setError(''); if (category === 'source_unverified') { inputRef.current?.focus(); inputRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' }); } else { setSettingsOpen(true); setWorkflowEditSignal((signal) => signal + 1); } };
  const manualRefresh = async () => { setRefreshing(true); await refresh(); setRefreshing(false); };
  const scopedJobs = jobs.filter((item) => (item.project_id || null) === activeProjectId);
  const allHistory = conversationGroups(scopedJobs.filter((item) => !item.harness_run_id), historyQuery);
  const history = historyFilter === 'group'
    ? allHistory.filter((group) => Boolean(group.latest?.group_room_id))
    : historyFilter === 'single'
      ? allHistory.filter((group) => !group.latest?.group_room_id)
      : allHistory;
  const priorTurns = previousTurns(jobs, job);
  const priorTurnKey = priorTurns.slice(-contextTurns).map((item) => item.id).join('|');
  useEffect(() => {
    let disposed = false;
    const ids = priorTurnKey ? priorTurnKey.split('|') : [];
    Promise.allSettled(ids.map((id) => workbenchApi.getJob(id))).then((results) => {
      if (!disposed) setLoadedTurns(results.filter((result) => result.status === 'fulfilled').map((result) => hydrateJob(result.value)));
    });
    return () => { disposed = true; };
  }, [priorTurnKey]);
  const activeJobs = jobs.filter(active);
  const config = MODES[mode];
  const lastLog = [...(job?.events || [])].reverse().find((e) => e.type === 'log')?.text;
  const openAgentSettings = (section = 'agents') => { artifactRequest.current += 1; setArtifactJob(null); setAgentSettingsSection(section); openWorkspace('agents'); setMobileArtifactsOpen(false); };
  const openGroups = () => { artifactRequest.current += 1; setArtifactJob(null); setGroupTarget(null); openWorkspace('groups'); setMobileArtifactsOpen(false); };
  const openGroupRoom = (projectId, roomId, initialJob = null, focusMessage = false) => {
    const targetProjectId = projectId || null;
    if (!initialJob && groupsView && targetProjectId === activeProjectId && roomId === activeGroupRoomId) {
      setSidebarOpen(false);
      return;
    }
    if (targetProjectId !== activeProjectId) projectHub.selectProject(targetProjectId);
    if (roomId) localStorage.setItem(groupScopeKey(targetProjectId), JSON.stringify({ roomId }));
    artifactRequest.current += 1;
    setArtifactJob(null);
    setGroupTarget({ projectId: targetProjectId, roomId, initialJob, focusMessage, navigationId: ++groupNavigation.current });
    openWorkspace('groups');
    setMobileArtifactsOpen(false);
  };
  const openGroupWithTeam = (team) => { openGroups(); setGroupTarget({ projectId: activeProjectId, initialTeam: team, navigationId: ++groupNavigation.current }); };
  const openMissions = () => { if (missionView) { setSidebarOpen(false); return; } artifactRequest.current += 1; setArtifactJob(null); openWorkspace('missions'); setMobileArtifactsOpen(false); };
  const changeTodoScope = (scope) => { artifactRequest.current += 1; setArtifactJob(null); setMobileArtifactsOpen(false); setTodoScope(scope); };
  const openTodoBoard = (scope, source = '', room = null) => {
    changeTodoScope(scope);
    setTodoSource(source);
    if (!todoView) setTodoRoomCatalog({ rooms: room ? [room] : [], loading: true, error: '' });
    openWorkspace('todo');
  };
  const openTodo = () => openTodoBoard({ type: 'all' });
  const openFeishuTodo = () => openTodoBoard({ type: 'all' }, 'feishu');
  const openProjectTodo = (projectId) => openTodoBoard(projectId ? { type: 'project', projectId } : { type: 'personal' });
  const openRoomTodo = (room) => openTodoBoard({ type: 'room', projectId: room.project_id || null, roomId: room.id }, '', room);
  const refreshTodoRooms = () => {
    setTodoRoomCatalog((current) => ({ ...current, loading: true, error: '' }));
    setTodoCatalogRevision((current) => current + 1);
  };
  const openTodoRoom = async ({ id, project_id }, card) => {
    const request = ++artifactRequest.current;
    const source = card?.external_source;
    const jobId = source?.platform === 'workbench' && source.task_id;
    const [room, job] = await Promise.all([groupApi.get(id, project_id), jobId ? workbenchApi.getJob(jobId) : null]);
    if (room.id !== id || (room.project_id || null) !== (project_id || null)) throw new Error('群聊与所选项目不一致。请重新读取群聊列表。');
    if (jobId && (job?.id !== jobId || job.group_room_id !== room.id || (job.project_id || null) !== (room.project_id || null))) {
      throw new Error('这条任务记录与卡片的项目群不一致，请刷新看板后重试。');
    }
    if (request !== artifactRequest.current) return;
    openGroupRoom(room.project_id, room.id, job ? hydrateJob(job) : null, Boolean(job));
  };
  const openTodoProject = async (projectId) => {
    const request = ++artifactRequest.current;
    const listed = await workbenchApi.listProjects();
    if (request !== artifactRequest.current) return;
    const projects = Array.isArray(listed) ? listed : listed.projects || [];
    if (!projects.some((project) => project.id === projectId)) throw new Error('项目已解除登记。请重新读取项目列表。');
    if (projectId !== activeProjectId) projectHub.selectProject(projectId);
    openProjectTodo(projectId);
    openProjectMaterials();
  };
  const showMissionArtifact = useCallback((next, reveal = false) => { setArtifactJob(next); if (reveal) { setArtifactsOpen(true); setMobileArtifactsOpen(true); } }, []);
  const clearMissionArtifact = useCallback(() => { setArtifactJob(null); }, []);
  const openPlatform = (section, agentTab) => {
    artifactRequest.current += 1;
    setArtifactJob(null);
    if (section === 'agents' && (agentTab || !platformView || platformSection !== 'agents')) setPlatformAgentTab(agentTab || 'agents');
    openWorkspace('platform');
    setPlatformSection(section);
    localStorage.setItem('modeldesk.platformSection', section);
  };
  const openProjects = (target) => { artifactRequest.current += 1; setArtifactJob(null); setProjectTarget(target); openWorkspace('projects'); };
  const openReviewRegistration = () => openProjects({ project_id: activeProjectId, addRequested: true });
  const usePrompt = (resource) => { const next = Object.hasOwn(MODES, resource.mode) ? resource.mode : 'chat'; selectMode(next); newTask(next); setPrompt(resource.content); };
  const useAgent = (agent) => { selectMode('crewai'); newTask('crewai'); setModels([agent.model]); const workflow = { agents: [{ id: 'agent1', role: agent.role, goal: agent.goal, backstory: agent.backstory || '', model: agent.model, tools: agent.tools || [] }], tasks: [{ id: 'task1', description: '完成用户在任务输入中提出的要求。', expected_output: '符合用户要求、注明依据与限制的结果。', agent: 'agent1', context: [] }], process: 'sequential', manager_model: null, max_iter: 3 }; const updated = { ...workflows, [projectSessionKey(activeProjectId, 'crewai')]: workflow }; setWorkflows(updated); localStorage.setItem('modeldesk.workflows', JSON.stringify(updated)); };
  const onPlatformRun = (created) => { setJobs((previous) => [created, ...previous.filter((item) => item.id !== created.id)]); refresh(); };
  const savePrompt = async () => { if (!prompt.trim()) return; try { await platformApi.create('prompts', { name: prompt.trim().slice(0, 35), content: prompt.trim(), category: config.label, tags: [], mode, project_id: activeProjectId }); openPlatform('prompts'); } catch (failure) { setError(failure.message); } };
  const openNavigation = (event) => {
    navigationTrigger.current = event.currentTarget;
    setSidebarOpen(true);
  };
  const closeNavigation = () => setSidebarOpen(false);
  const openProjectMaterials = () => {
    closeNavigation();
    projectHub.openManager();
  };
  useLayoutEffect(() => {
    if (commandPaletteOpen) return;
    if (sidebarOpen) {
      sidebarCloseRef.current?.focus();
      return;
    }
    const trigger = navigationTrigger.current;
    navigationTrigger.current = null;
    if (focusNewConversation.current) {
      focusNewConversation.current = false;
      inputRef.current?.focus();
    } else if (trigger) {
      const next = trigger.isConnected ? trigger : mainRef.current?.querySelector('.workspace-shell .mobile-menu');
      next?.focus();
    }
  }, [commandPaletteOpen, sidebarOpen, workspace, platformSection]);
  useEffect(() => {
    if (!sidebarOpen) return;
    const mobile = window.matchMedia('(max-width: 820px)');
    const closeOnDesktop = (event) => { if (!event.matches) setSidebarOpen(false); };
    mobile.addEventListener('change', closeOnDesktop);
    return () => mobile.removeEventListener('change', closeOnDesktop);
  }, [sidebarOpen]);
  const handleSidebarKeys = (event) => {
    if (!sidebarOpen) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeNavigation();
    }
    if (event.key !== 'Tab') return;
    const controls = [...event.currentTarget.querySelectorAll('button:not(:disabled), input:not(:disabled)')]
      .filter((control) => control.getClientRects().length && getComputedStyle(control).visibility !== 'hidden');
    const first = controls[0];
    const last = controls.at(-1);
    if ((event.shiftKey && document.activeElement === first) || (!event.shiftKey && document.activeElement === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  };
  const toggleSidebarCollapsed = useCallback(() => {
    setSidebarCollapsed((current) => {
      const next = !current;
      localStorage.setItem('modeldesk.sidebarCollapsed', next ? 'on' : 'off');
      return next;
    });
  }, []);
  const singleWorkspace = !agentsView && !groupsView && !missionView && !todoView && !platformView && !projectView;
  const previewJob = artifactJob || (singleWorkspace ? job : null);
  const previewVisible = Boolean(previewJob && artifactsOpen && (!compactResults || mobileArtifactsOpen));
  const canOpenPreview = Boolean(previewJob || groupResultShortcut);
  const closeArtifacts = useCallback(() => {
    setMobileArtifactsOpen(false);
    if (!compactResults) {
      setArtifactsOpen(false);
      localStorage.setItem('modeldesk.artifactsOpen', 'off');
    }
  }, [compactResults]);
  const toggleArtifacts = useCallback(() => {
    if (previewVisible) return closeArtifacts();
    if (groupResultShortcut) return groupResultShortcut();
    if (!previewJob) return;
    setArtifactsOpen(true);
    if (compactResults) setMobileArtifactsOpen(true);
    else localStorage.setItem('modeldesk.artifactsOpen', 'on');
  }, [closeArtifacts, compactResults, groupResultShortcut, previewJob, previewVisible]);
  const toggleTheme = useCallback(() => {
    setTheme((current) => {
      const next = current === 'light' ? 'dark' : 'light';
      localStorage.setItem('modeldesk.theme', next);
      return next;
    });
  }, []);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'dark' ? '#1b2330' : '#FAFBFD');
    document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', theme);
  }, [theme]);
  useEffect(() => {
    const onKeyDown = (event) => {
      if (!(event.metaKey || event.ctrlKey) || event.isComposing || event.defaultPrevented) return;
      const dialog = document.querySelector('dialog:modal');
      if (dialog && !(dialog.classList.contains('command-palette-modal') && event.key.toLowerCase() === 'k')) return;
      const key = event.key.toLowerCase();
      if (key === 'k') {
        event.preventDefault();
        setCommandPaletteOpen((current) => !current);
      } else if (key === 'b') {
        event.preventDefault();
        toggleSidebarCollapsed();
      } else if (event.key === '.') {
        event.preventDefault();
        toggleArtifacts();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [toggleSidebarCollapsed, toggleArtifacts]);
  const resizeArtifacts = (event) => {
    event.preventDefault(); const initial = event.clientX; const width = artifactWidth;
    const move = (pointer) => { const next = Math.max(320, Math.min(Math.max(320, Math.min(680, window.innerWidth - 744)), width + initial - pointer.clientX)); setArtifactWidth(next); localStorage.setItem('modeldesk.artifactWidth', String(next)); };
    const done = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', done); };
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', done, { once: true });
  };

  const visibleProjectRooms = projectRooms.filter((room) => (room.project_id || null) === activeProjectId);
  const scopedGroupTarget = groupTarget?.projectId === activeProjectId ? groupTarget : null;

  return <ModelCatalogProvider theme={theme} status={status} onRefresh={refreshStatus}><div className={`modeldesk ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`} data-theme={theme}>
    <CommandPalette
      open={commandPaletteOpen}
      onClose={() => setCommandPaletteOpen(false)}
      mode={mode}
      theme={theme}
      sidebarCollapsed={sidebarCollapsed}
      artifactsOpen={previewVisible}
      canOpenArtifacts={canOpenPreview}
      history={commandPaletteOpen && historyQuery.trim() ? conversationGroups(scopedJobs.filter((item) => !item.harness_run_id)) : allHistory}
      projects={projectHub.projects || []}
      rooms={paletteRooms.length ? paletteRooms : visibleProjectRooms}
      activeProjectId={activeProjectId}
      onOpenGroups={openGroups}
      onOpenGroupRoom={openGroupRoom}
      onOpenMissions={openMissions}
      onOpenTodo={openTodo}
      onOpenProjects={projectHub.openManager}
      onOpenAgentSettings={openAgentSettings}
      onSelectMode={selectMode}
      onNewConversation={openNewConversation}
      onToggleSidebar={toggleSidebarCollapsed}
      onToggleArtifacts={toggleArtifacts}
      onToggleTheme={toggleTheme}
      onOpenRemote={() => setRemotePanel(true)}
      onSelectJob={selectJob}
      onSelectProject={(id) => projectHub.selectProject(id)}
    />
    {remotePanel && <RemoteAccessPanel onClose={() => setRemotePanel(false)} status={status} />}
    {sidebarOpen && <div className="sidebar-backdrop" aria-hidden="true" onClick={closeNavigation} />}
    <aside className={`sidebar ${sidebarOpen ? 'sidebar-open' : ''}`} role={sidebarOpen ? 'dialog' : undefined} aria-modal={sidebarOpen || undefined} aria-label={sidebarOpen ? '工作台导航' : undefined} onKeyDown={handleSidebarKeys}>
      <div className="brand">
        <span className="brand-symbol"><i /><i /><i /><i /></span>
        <div><strong>ModelDesk</strong><span>多智能体平台</span></div>
        <div className="brand-actions">
          {sidebarOpen && <button type="button" ref={sidebarCloseRef} className="icon-button sidebar-close-btn" aria-label="关闭导航" onClick={closeNavigation}><Icon name="close" size={16} /></button>}
          <button type="button" className="sidebar-quick-cmd" aria-label="打开快捷命令面板" title="全局快捷命令 (⌘K)" onClick={() => setCommandPaletteOpen(true)}>⌘K</button>
          <button type="button" className="icon-button sidebar-collapse-btn" aria-label="收起左侧导航栏" title="收起左侧导航栏 (⌘B)" onClick={toggleSidebarCollapsed}><Icon name="panel" size={14} /></button>
        </div>
      </div>
      <WorkspaceNavigation workspace={workspace} platformSection={platformSection} mode={mode} activeJobs={activeJobs} onAgents={() => openAgentSettings()} onGroups={openGroups} onMissions={openMissions} onTodo={openTodo} onMode={selectMode} onPlatform={openPlatform} onNewConversation={openNewConversation} onProjects={openProjectMaterials} />
      {visibleProjectRooms.length > 0 && (() => {
        const roomTitleCounts = new Map();
        for (const item of visibleProjectRooms) {
          const key = (item.title || '').trim();
          roomTitleCounts.set(key, (roomTitleCounts.get(key) || 0) + 1);
        }
        const roomTitleOrdinal = new Map();
        return (
          <section className="sidebar-project-rooms" aria-label="当前项目群聊">
            <div className="sidebar-rooms-heading">
              <span>当前项目群聊 ({visibleProjectRooms.length})</span>
              <button type="button" className="sidebar-rooms-all" onClick={openGroups}>全部</button>
            </div>
            <div className="sidebar-rooms-list">
              {visibleProjectRooms.map((room) => {
                const isCurrent = groupsView && activeGroupRoomId === room.id;
                const key = (room.title || '').trim();
                const duplicate = (roomTitleCounts.get(key) || 0) > 1;
                const ordinal = duplicate ? (roomTitleOrdinal.get(key) || 0) + 1 : 0;
                if (duplicate) roomTitleOrdinal.set(key, ordinal);
                const disambiguator = duplicate
                  ? `#${ordinal}${room.members?.length ? ` · ${room.members.length}人` : ''}`
                  : '';
                return (
                  <button
                    key={room.id}
                    type="button"
                    className={`sidebar-room-item${isCurrent ? ' selected' : ''}`}
                    aria-current={isCurrent ? 'page' : undefined}
                    title={duplicate ? `${room.title} (${disambiguator})` : room.title}
                    onClick={() => { openGroupRoom(room.project_id, room.id); closeNavigation(); }}
                  >
                    <Icon name="group" size={13} />
                    <span>{room.title}</span>
                    {duplicate && <small className="sidebar-room-disambiguator">{disambiguator}</small>}
                  </button>
                );
              })}
            </div>
          </section>
        );
      })()}
      <div className="history-heading">
        <span>最近会话 ({history.length})</span>
        <select className="history-kind" aria-label="筛选会话类型" value={historyFilter} onChange={(event) => setHistoryFilter(event.target.value)}>
          <option value="all">全部</option>
          <option value="group">群聊</option>
          <option value="single">单项</option>
        </select>
      </div>
      <label className="history-search"><Icon name="search" size={15} /><input aria-label="搜索最近会话" value={historyQuery} onChange={(event) => setHistoryQuery(event.target.value)} placeholder="搜索任务或内容" /></label>
      <div className="history-list">{history.length ? history.map((group) => <button key={group.id} className={`history-item ${group.jobs.some((item) => item.id === jobId) ? 'selected' : ''}`} onClick={() => selectJob(group.latest)} title={group.title}><span className="history-title">{group.title}</span><span className="history-meta"><span className={`history-status status-${group.latest.status}`}>{STATUS_LABELS[group.latest.status] || group.latest.status}</span><span>{group.jobs.length} 轮</span><time>{dateLabel(group.latest.created_at)}</time></span><small className="history-mode">{group.latest?.group_room_id ? '项目群聊' : group.modes.map((id) => MODES[id]?.label || id).join(' / ')}</small></button>) : <p className="history-empty">{historyQuery ? '没有找到匹配的会话。' : '会话会自动保存，随时回来继续。'}</p>}</div>
      <div className="sidebar-footer"><button className="phone-connect" type="button" onClick={() => { setRemotePanel(true); setSidebarOpen(false); }}><Icon name="phone" size={17} /><span>{REMOTE_CLIENT ? '远程连接' : '手机连接'}</span><Icon name="chevron" size={13} /></button><button className="theme-toggle" onClick={toggleTheme}><span><Icon name={theme === 'light' ? 'moon' : 'sun'} size={14} />{theme === 'light' ? '切换深色模式' : '切换浅色模式'}</span><small>{theme === 'light' ? '浅色' : '深色'}</small></button><div className="gateway-indicator"><span className={`status-dot ${status?.gateway?.online ? 'online' : 'offline'}`} /><strong>{status ? status.gateway?.online ? '本地网关已连接' : '本地网关未连接' : '正在检查连接'}</strong></div><span>认证信息保留在本机</span><button onClick={() => openAgentSettings("connections")}>模型与 API 连接<Icon name="settings" size={14} /></button></div>
    </aside>
    <div className="modeldesk-main" ref={mainRef} inert={sidebarOpen}>
      {sidebarCollapsed && (
        <div className="sidebar-expand-rail" role="toolbar" aria-label="快捷导航栏">
          <button type="button" className="subtle-button" onClick={toggleSidebarCollapsed} title="展开左侧导航栏 (⌘B)"><Icon name="panel" size={14} />展开导航</button>
          <button type="button" className="subtle-button" onClick={() => setCommandPaletteOpen(true)} title="打开快捷命令面板 (⌘K)"><Icon name="search" size={14} />快捷跳转 ⌘K</button>
        </div>
      )}
      <ProjectHub showProjectBar={!todoView} onOpenTodo={openProjectTodo} status={status} onOpenFeishu={() => openAgentSettings('feishu')} onOpenAutonomyTask={openAutonomyTask} jobs={jobs} attachmentIds={(groupsView ? groupContext : context).attachment_ids} onAttachmentIds={(ids) => (groupsView ? setGroupContext : setContext)((previous) => ({ ...previous, attachment_ids: ids }))} includeShared={(groupsView ? groupContext : context).include_project_assets} onIncludeShared={(enabled) => (groupsView ? setGroupContext : setContext)((previous) => ({ ...previous, include_project_assets: enabled }))} onOpenJob={selectJob} onOpenReview={(id) => openProjects({ project_id: id })} /><div className={`workspace-shell ${artifactsOpen && previewJob ? 'artifacts-visible' : ''} ${previewJob && artifactsOpen && mobileArtifactsOpen ? 'mobile-artifacts-open' : ''}`} style={{ '--artifact-width': `${artifactWidth}px` }}><>{agentsView ? <AgentSettings key={`${activeProjectId || "unassigned"}:${agentSettingsSection}`} initialSection={agentSettingsSection} status={status} models={models} onOpenNavigation={openNavigation} onOpenGroups={openGroups} onOpenGroupRoom={openGroupRoom} onStartGroup={openGroupWithTeam} onOpenFeishuTodo={openFeishuTodo} onOpenLibrary={() => openPlatform("agents")} onRefresh={refresh} /> : groupsView ? <GroupWorkspace onOpenTodo={openRoomTodo} onOpenAgentSettings={openAgentSettings} key={`${activeProjectId || "unassigned"}:${scopedGroupTarget?.navigationId || "saved"}`} initialRoomId={scopedGroupTarget?.roomId} initialJob={scopedGroupTarget?.initialJob} focusMessage={scopedGroupTarget?.focusMessage} initialTeam={scopedGroupTarget?.initialTeam} renderIntegration={(props) => hostIsMacos(status) ? (REMOTE_CLIENT ? <p className="group-remote-muse-note">Muse 原生窗口操作请在{machineShort(status)}完成。项目讨论与 Agent 任务可在此继续。</p> : <MuseDesktopPanel key={`${props.projectId || "unassigned"}:${props.roomId}`} {...props} />) : <p className="group-remote-muse-note">Muse 原生窗口操作仅在 Mac 上可用；当前主机不是 Mac。项目讨论与 Agent 任务可在此继续。</p>} status={status} models={models} context={groupContext} onContextChange={setGroupContext} onOpenNavigation={openNavigation} onOpenProjects={() => openProjects({ project_id: activeProjectId })} onOpenArtifacts={showMissionArtifact} onClearArtifacts={clearMissionArtifact} artifactsVisible={previewVisible} onCloseArtifacts={closeArtifacts} onResultShortcutChange={registerGroupResultShortcut} onToggleArtifacts={toggleArtifacts} /> : missionView ? <MissionWorkspace key={activeProjectId || 'unassigned'} status={status} models={models} onModelsChange={setModels} context={context} onContextChange={setContext} jobs={scopedJobs} onOpenNavigation={openNavigation} onOpenProjects={() => openProjects({ project_id: activeProjectId })} onOpenArtifacts={showMissionArtifact} onClearArtifacts={clearMissionArtifact} artifactsVisible={previewVisible} onCloseArtifacts={closeArtifacts} onResultShortcutChange={registerGroupResultShortcut} onToggleArtifacts={toggleArtifacts} /> : todoView ? <TodoBoard
        projects={projectHub.projects}
        rooms={todoRoomCatalog.rooms}
        roomsLoading={todoRoomCatalog.loading}
        roomsError={todoRoomCatalog.error}
        onRefreshRooms={refreshTodoRooms}
        scope={todoScope}
        onScopeChange={changeTodoScope}
        sourceFilter={todoSource}
        onSourceChange={setTodoSource}
        onOpenRoom={openTodoRoom}
        onOpenProject={openTodoProject}
        onOpenResult={openTodoResult}
        onOpenNavigation={openNavigation}
        headerActions={<AutonomyTaskCenter key={activeProjectId || 'unassigned'} projectId={activeProjectId} projectName={projectHub.activeProject?.name} onOpenTask={openAutonomyTask} onOpenFeishu={() => openAgentSettings('feishu')} status={status} />}
      /> : platformView ? <PlatformWorkspace key={platformSection} section={platformSection} onSection={openPlatform} agentTab={platformAgentTab} onAgentTab={setPlatformAgentTab} status={status} jobs={scopedJobs} models={models} context={context} onContextChange={setContext} onUsePrompt={usePrompt} onUseAgent={useAgent} onRunJob={onPlatformRun} onOpenArtifacts={(next) => { artifactRequest.current += 1; setArtifactJob(hydrateJob(next)); setArtifactsOpen(true); setMobileArtifactsOpen(true); }} onAddReviewProject={openReviewRegistration} onPreviewProjectCode={activeProjectId ? () => openProjects({ project_id: activeProjectId }) : openReviewRegistration} onStartCollaboration={openMissions} onOpenJob={selectJob} onOpenNavigation={openNavigation} /> : projectView ? <ProjectWorkspace onOpenTodo={openProjectTodo} key={`${activeProjectId || 'default'}:${projectTarget?.review_id || 'latest'}`} addRequested={Boolean(projectTarget?.addRequested)} activeProjectId={activeProjectId} onSelectSharedProject={projectHub.selectProject} attachmentContext={context} onAttachmentContextChange={setContext} initialProjectId={activeProjectId} initialReviewId={projectTarget?.project_id === activeProjectId ? projectTarget.review_id : undefined} onOpenArtifacts={(next) => { artifactRequest.current += 1; setArtifactJob(hydrateJob(next)); setArtifactsOpen(true); setMobileArtifactsOpen(true); }} status={status} jobs={jobs} models={reviewModels.length ? reviewModels : models} onModelsChange={(next) => { setReviewModels(next); localStorage.setItem('modeldesk.reviewModels', JSON.stringify(next)); }} onRefresh={refresh} onOpenNavigation={openNavigation} /> : <main className="workspace">
      <header className="workspace-header conversation-header">
        <div className="header-title">
          <button type="button" className="mobile-menu icon-button" aria-label="打开导航" onClick={openNavigation}><Icon name="menu" /></button>
          <span className="mode-header-icon"><Icon name={config.icon} size={22} /></span>
          <div><h1 title={job ? taskTitle(job.prompt) : undefined}>{job ? taskTitle(job.prompt) : '协作工作台'}</h1><span>{job && job.mode !== mode ? '下一轮：' : ''}{config.label} · {config.source}</span></div>
        </div>
        <div className="header-actions">
          <button type="button" className="subtle-button header-icon-action" aria-label="设置" title="设置" aria-expanded={settingsOpen} onClick={() => setSettingsOpen(!settingsOpen)}><Icon name="settings" size={16} /><span className="header-action-label">设置</span></button>
          <button type="button" disabled={!canOpenPreview} className={`subtle-button header-icon-action ${previewVisible ? 'selected' : ''}`} aria-label="最终产物" title="最终产物" aria-expanded={previewVisible} onClick={toggleArtifacts}><Icon name="layers" size={16} /><span className="header-action-label">最终产物</span></button>
          <ConversationMoreActions job={job} status={status} refreshing={refreshing} canSavePrompt={Boolean(prompt.trim())} onRefresh={manualRefresh} onConnections={() => openAgentSettings('connections')} onSavePrompt={savePrompt} />
        </div>
      </header>
      <div className="context-toolbar"><label className="conversation-memory"><input type="checkbox" checked={rememberConversation} disabled={running || starting} onChange={(event) => { setRememberConversation(event.target.checked); localStorage.setItem('modeldesk.conversationMemory', event.target.checked ? 'on' : 'off'); }} /><Icon name="memory" size={16} /><span>{rememberConversation ? '会话记忆已开启' : '本轮不引用历史'}</span></label><span className="conversation-turns">{job ? `${priorTurns.length + 1} 轮记录` : '新会话'}</span><button className="context-source-trigger" onClick={() => setSettingsOpen(!settingsOpen)}><Icon name="folder" size={15} />资料与工具{context.knowledge_ids.length + context.memory_ids.length + (context.snapshot_id ? 1 : 0) > 0 && <b>{context.knowledge_ids.length + context.memory_ids.length + (context.snapshot_id ? 1 : 0)}</b>}</button><button className="current-models" title={models.join(' + ')} onClick={() => { setSettingsOpen(true); setModelMenu(true); }} disabled={running || starting}>{models.length ? `${models.length} 个模型` : '选择模型'}<Icon name="chevron" size={14} /></button></div>
      {settingsOpen && <section className="workbench-settings" aria-label="协作设置"><div className="settings-heading"><strong>本会话设置</strong><span>默认配置即可开始，高级功能按需启用。</span><button className="icon-button" aria-label="收起协作设置" onClick={() => setSettingsOpen(false)}><Icon name="close" size={16} /></button></div>
      <section className="configuration-bar" aria-label="模型与任务设置"><div className="model-control"><span className="control-label">参与模型</span><ModelPicker label="选择参与模型" value={models} onChange={chooseModels} multiple disabled={running || starting} open={modelMenu} onOpenChange={setModelMenu} /></div>{mode === 'council' && <div className="inline-setting"><span>主席</span><ModelPicker label="Council 主席模型" value={chairman} onChange={setChairman} disabled={running} /></div>}{['camel', 'camel_workforce', 'group'].includes(mode) && <label className="inline-setting"><span>讨论轮数</span><select value={rounds} onChange={(e) => setRounds(Number(e.target.value))} disabled={running}>{[1, 2, 3, 4, 5, 6].map((n) => <option key={n} value={n}>{n} 轮</option>)}</select></label>}{roleMode && <span className="role-assignment">{configuration.agents.map((agent) => agent.role || '未命名角色').join(' / ')}，可编辑分工</span>}</section>
      <ContextAttachments mode={mode} value={context} onChange={setContext} jobs={jobs} disabled={running || starting} onOpenProjects={openProjects} />
      <ToolSettings mode={mode} models={models} systemPrompt={systemPrompt} onSystemPrompt={setSystemPrompt} relayPrompt={relayPrompt} onRelayPrompt={setRelayPrompt} roles={roles} onRoles={setRoles} contextTurns={contextTurns} onContextTurns={setContextTurns} disabled={running || starting} />
        <WorkflowEditor openSignal={workflowEditSignal} mode={mode} models={models} workflow={configuration} onChange={changeWorkflow} disabled={running || starting} />
      </section>}
      <div className="work-surface">
        {error && <div role="alert" className="error-banner"><span>{error}</span><button className="icon-button" aria-label="关闭错误提示" onClick={() => setError('')}><Icon name="close" size={15} /></button></div>}
        {status && !status.gateway?.online && <div className="connection-warning"><strong>本地网关未连接</strong><span>请双击 ModelDesk 启动入口，再点击刷新。</span><button className="subtle-button" onClick={manualRefresh} disabled={refreshing}><Icon name="refresh" size={15} />刷新</button></div>}
        {!toolAvailable && <div className="connection-warning"><strong>{config.source} 暂不可用</strong><span>{tool?.reason || '请检查本地依赖与服务。'}</span></div>}
        {priorTurns.length > 0 && <section className="conversation-previous" aria-label="之前的会话">{loadedTurns.map((previous) => <details className="previous-turn" key={previous.id}><summary><Icon name="chat" size={15} /><span title={taskTitle(previous.prompt)}>{taskTitle(previous.prompt)}</span><small>{MODES[previous.mode]?.label || previous.mode}</small><Icon name="chevron" size={14} /></summary><div className="previous-turn-body"><div className="prompt-actions"><CopyTextButton text={previous.prompt} label="复制这条提问" /></div><Markdown>{previous.prompt}</Markdown><JobAttachments job={previous} /><button className="subtle-button" onClick={() => { setArtifactJob(previous); setArtifactsOpen(true); setMobileArtifactsOpen(true); }}>查看这轮成果</button><JobOutput job={previous} /></div></details>)}</section>}
        {jobId && !job ? <StagePending text="正在读取保存的记录" running /> : job ? <article className="job-detail"><div className="prompt-heading"><span className="prompt-label">{job.mode === 'chat' ? '你的问题' : '任务要求'}</span><div className={`job-status status-${job.status}`}>{running && <span className="activity-dot" />}{STATUS_LABELS[job.status] || job.status}</div><time>{dateLabel(job.created_at)}</time></div><div className="prompt-text"><Markdown>{job.prompt}</Markdown><JobAttachments job={job} /><div className="prompt-actions"><CopyTextButton text={job.prompt} label="复制提问" /><button className="subtle-button" onClick={() => { setPrompt(job.prompt); inputRef.current?.focus(); }}>编辑再用</button></div></div>{running && <div className="run-progress"><span className="small-spinner" /><span>{lastLog || (mode === 'chat' ? '各模型正在独立回答，可随时停止' : mode === 'council' ? '正在执行独立回答、匿名评审与主席综合' : mode === 'group' ? '群聊模型正在依次阅读记录并发言' : '正在执行角色分工与协作')}</span></div>}{streamError && running && <div className="stream-warning">实时连接暂时中断，正在重连。后台任务继续运行。</div>}<WorkflowFailureNotice job={job} onPrepare={roleMode && !running ? prepareFailedTask : undefined} />{job.status === 'cancelled' && !['camel', 'crewai'].includes(job.mode) && <p className="result-note">任务已停止。已收到的内容保留在记录中。</p>}<JobOutput key={job.id} job={job} conversationView /><ResultProvenance job={job} /></article> : <div className="empty-workspace"><div className="workspace-illustration" aria-hidden="true"><div className="illustration-input"><span /><span /></div><div className="illustration-lines"><i /><i /></div><div className="illustration-responses"><div><b className="illustration-model">O</b><span /><span /><span /></div><div><b className="illustration-model gemini-mark">G</b><span /><span /><span /></div></div></div><h2>{mode === 'chat' ? '一个问题，多种思路' : mode === 'council' ? '让回答接受另一轮审视' : mode === 'camel' ? '把想法放进一场讨论' : mode === 'group' ? '让不同模型接着聊' : '把任务交给一个协作团队'}</h2><p>{config.description}</p><button className="example-prompt" onClick={() => { setPrompt(config.example); inputRef.current?.focus(); }}><span>试一试</span>{config.example}<Icon name="plus" size={17} /></button><div className="empty-flow">{mode === 'chat' ? <><span>统一提问</span><i /><span>同时回答</span><i /><span>并排比较</span></> : mode === 'council' ? <><span>独立回答</span><i /><span>匿名互评</span><i /><span>主席综合</span></> : mode === 'camel' ? <><span>研究员提出</span><i /><span>审稿人质询</span><i /><span>多轮完善</span></> : mode === 'group' ? <><span>共享话题</span><i /><span>依次接话</span><i /><span>多轮讨论</span></> : <><span>明确任务</span><i /><span>起草方案</span><i /><span>审查交付</span></>}</div></div>}
      </div>
      <div className="composer-wrap"><form className="composer" onSubmit={send} onDragOver={(event) => { if (event.dataTransfer.types.includes("Files")) event.preventDefault(); }} onDrop={(event) => attachmentRef.current?.handleDrop(event)}><AttachmentComposer ref={attachmentRef} attachmentIds={context.attachment_ids} onChange={(ids) => setContext((previous) => ({ ...previous, attachment_ids: ids }))} includeShared={context.include_project_assets} onIncludeShared={(enabled) => setContext((previous) => ({ ...previous, include_project_assets: enabled }))} onPendingChange={setAttachmentPending} disabled={running || starting} /><textarea onPaste={(event) => attachmentRef.current?.handlePaste(event)} ref={inputRef} aria-label={mode === 'chat' ? '输入问题' : '输入任务要求'} value={prompt} onChange={(e) => setPrompt(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(e); } }} rows={3} placeholder={job && rememberConversation ? '继续当前会话，例如：根据上面的结果，再完善一下…' : '描述你希望团队完成的任务…'} disabled={running || starting} /><div className="composer-footer"><span>{job && rememberConversation ? '接续当前会话 · Enter 发送，Shift + Enter 换行' : 'Enter 发送，Shift + Enter 换行'}{!selectionValid && <strong>{configurationErrors[0] || (mode === 'camel' ? '请选择恰好两个模型' : `请至少选择 ${minimum} 个模型`)}</strong>}</span>{running ? <button className="stop-button" type="button" disabled={canceling} onClick={cancel}><Icon name="stop" size={16} />{canceling ? '正在停止' : '停止运行'}</button> : <button className="primary-button" type="submit" disabled={!canSubmit}><Icon name="send" size={16} />{starting ? '正在启动' : config.action}</button>}</div></form><div className="composer-note"><span>会话和草稿自动保存在本机</span><button type="button" onClick={newTask} disabled={running || starting}>新建独立会话</button><button type="button" disabled={!prompt} onClick={savePrompt}>存为提示</button><button type="button" disabled={!prompt} onClick={() => setPrompt('')}>清空输入</button></div></div>
    </main>}</>{artifactsOpen && previewJob && <div className="artifact-dock"><div className="artifact-resizer" role="separator" aria-label="调整成果面板宽度" aria-orientation="vertical" aria-valuemin={320} aria-valuemax={Math.max(320, Math.min(680, window.innerWidth - 744))} aria-valuenow={artifactWidth} tabIndex={0} onPointerDown={resizeArtifacts} onKeyDown={(event) => { if (['ArrowLeft', 'ArrowRight'].includes(event.key)) { event.preventDefault(); const next = Math.max(320, Math.min(Math.max(320, Math.min(680, window.innerWidth - 744)), artifactWidth + (event.key === 'ArrowLeft' ? 24 : -24))); setArtifactWidth(next); localStorage.setItem('modeldesk.artifactWidth', String(next)); } }} /><ArtifactPanel key={previewJob.id} job={previewJob} onClose={closeArtifacts} /></div>}</div></div>
  </div></ModelCatalogProvider>;
}
