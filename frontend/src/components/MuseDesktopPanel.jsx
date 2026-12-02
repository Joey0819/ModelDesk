import { useCallback, useEffect, useRef, useState } from 'react';
import { museApi } from '../muse-api';
import { useAdaptivePoll } from '../hooks/useAdaptivePoll';
import { REMOTE_CLIENT } from '../api-base';
import { groupDispatchIntentMatches } from '../group-state';
import useGroupDispatch from '../hooks/useGroupDispatch';
import {
  MUSE_STATUS,
  normalizeMuseSource,
  canUseMuseReply,
  mergeMuseTasks,
  museDraftKey,
  museReadiness,
  readMuseDraft,
  safeMuseThreadUrl,
  scopedMuseTasks,
} from '../muse-state';
import { resolveMuseVideoUrl } from '../muse-video';
import { Icon, Markdown } from './WorkbenchResults';
import { CopyTextButton } from './ConversationActions';
import './MuseDesktopPanel.css';

const dateLabel = (date) => date ? new Date(date).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';

export function MusePermissionRecovery({ probe, bridge = globalThis.modelDesk, remote = REMOTE_CLIENT, onError = () => {} }) {
  if (!museReadiness(probe).permission_required) return null;
  const helper = typeof probe?.bridge_helper_path === 'string' && probe.bridge_helper_path.startsWith('/') && !Array.from(probe.bridge_helper_path).some((char) => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127) ? probe.bridge_helper_path : '';
  const act = async (method, message) => {
    try { if (await bridge[method]() !== true) throw new Error(message); }
    catch { onError(message); }
  };
  return <section className="muse-permission-recovery" aria-label="恢复 Muse 窗口权限">
    <strong>恢复 Muse 自动协作</strong>
    {remote ? <p>请在运行 ModelDesk 的 Mac 上打开 Muse 面板，完成辅助功能授权，然后重新检查连接。</p> : <>
      <p>打开“系统设置 → 隐私与安全性 → 辅助功能”，用“＋”添加下面的桥接程序并开启开关。授权后返回这里点击“检查连接”。</p>
      {helper ? <div className="muse-bridge-path"><code>{helper}</code><CopyTextButton text={helper} label="复制桥接路径" /></div> : <p>桥接程序位于 ModelDesk 项目的 <code>desktop/bin/muse-bridge</code>。如列表已有旧条目但仍无法连接，请重新添加当前程序。</p>}
      <div className="muse-permission-actions">
        {typeof bridge?.openAccessibilitySettings === 'function' && <button type="button" className="subtle-button" onClick={() => act('openAccessibilitySettings', '无法打开系统设置，请手动进入“隐私与安全性 → 辅助功能”。')}>打开辅助功能设置</button>}
        {typeof bridge?.revealMuseBridge === 'function' && <button type="button" className="subtle-button" onClick={() => act('revealMuseBridge', '未能显示桥接程序，请用上方路径在 Finder 中找到 muse-bridge。')}>显示需授权的桥接程序</button>}
      </div>
    </>}
  </section>;
}

export function MuseTaskCard({ task: rawTask, projectId, roomId, busy, onCancel, onObserve, onResumeDraft, onRefreshMedia, onUseReply }) {
  const task = normalizeMuseSource(rawTask);
  const threadUrl = safeMuseThreadUrl(task.thread_url);
  const usable = canUseMuseReply(task, projectId, roomId);
  const videoUrl = resolveMuseVideoUrl(task);
  return <section className="muse-task-card" aria-label="Muse 任务与实际回复">
    <header><span className={`muse-task-status muse-task-${task.status}`}>{task.monitoring && <span className="activity-dot" />}{MUSE_STATUS[task.status] || task.status}</span><time>{dateLabel(task.created_at)}</time>{threadUrl && <a href={threadUrl} target="_blank" rel="noopener noreferrer">打开 Muse 会话 ↗</a>}</header>
    <details className="muse-task-prompt"><summary>{task.prompt?.slice(0, 100) || '交给 Muse 的任务'}</summary><Markdown>{task.prompt || ''}</Markdown><CopyTextButton text={task.prompt || ''} label="复制 Muse 任务" /></details>
    {task.skill_application && <details className="muse-task-prompt"><summary>本次 Skills · {task.skill_application.skills.map((skill) => skill.name).join('、')} · {task.sent === true ? '已随任务发送' : '已准备，尚未确认送达'}</summary><p>{task.skill_application.mode === 'adapted_guidance' ? `由 ${task.skill_application.prepared_by} 整理为 Muse 创作指引` : '按角色传递技能指令'}。使用 Muse 自身能力；未安装原生插件。</p>{task.skill_application.skills.map((skill) => <p key={skill.id}>{skill.name} · 版本 {(skill.revision || skill.sha256).slice(0, 12)}</p>)}<Markdown>{task.skill_application.guidance || ''}</Markdown><CopyTextButton text={task.skill_application.guidance || ''} label="复制本次 Skill 指引" /></details>}
    {task.error && <p className="output-error" role="status">{task.error}</p>}
    {onResumeDraft && task.status === 'error' && task.sent === false && task.uncertain === false && task.native_error_code === 'draft_content_mismatch' && <button type="button" className="subtle-button" disabled={busy} onClick={() => onResumeDraft(task)}>核对并恢复未发送的原草稿</button>}
    {videoUrl && (
      <div className="muse-video-card" aria-label="Muse 已回传视频">
        <div className="muse-video-header">
          <strong>Muse 返回的视频链接</strong>
          <a className="subtle-button" href={videoUrl} download>下载原始视频</a>
        </div>
        <video className="muse-inline-video" src={videoUrl} controls playsInline preload="metadata" loop />
      </div>
    )}
    {task.media_delivery?.errors?.length > 0 && <p className="output-error" role="status">{task.media_delivery.errors.join('；')}</p>}
    {task.media_delivery && <p>实际回收：{task.media_delivery.images} 张图片 · {task.media_delivery.videos} 个视频</p>}
    {task.response ? <div className="muse-observed-response"><div className="muse-response-heading"><strong>{usable ? 'Muse 实际回复' : '已读取的部分内容'}</strong><CopyTextButton text={task.response} label="复制 Muse 回复" /></div><Markdown>{task.response}</Markdown></div> : <p className="muse-response-empty">{task.monitoring ? '正在等待 Muse 原生窗口中的回复。' : '尚未读取到实际回复。'}</p>}
    <div className="muse-task-actions">{task.monitoring ? <button type="button" className="subtle-button" disabled={busy} onClick={() => onCancel(task)}>停止本地观察</button> : task.sent === true && task.status !== 'complete' && threadUrl ? <button type="button" className="subtle-button" disabled={busy} onClick={() => onObserve(task)}>继续观察原会话</button> : null}{task.status === 'complete' && onRefreshMedia && <button type="button" className="subtle-button" disabled={busy} onClick={() => onRefreshMedia(task)}>重新回收原会话附件</button>}<a href={museApi.exportUrl(task.id, projectId)} download>导出 Markdown</a><a href={museApi.exportUrl(task.id, projectId, 'json')} download>JSON</a>{usable && onUseReply && <button type="button" className="primary-button" disabled={busy} onClick={() => onUseReply(task)}><Icon name="group" size={14} />使用 Muse 回复继续讨论</button>}</div>
    <p className="muse-task-boundary">{task.monitoring ? '停止本地观察不会停止 Muse 云端任务；需要停止操作时，请在 Muse 中处理。' : task.verification || '这里只记录 Muse 窗口实际返回的内容，外部操作是否成功仍需核查。'}</p>
  </section>;
}

export default function MuseDesktopPanel({ projectId, roomId, onUseReply }) {
  return <ScopedMuseDesktopPanel key={museDraftKey(projectId, roomId)} projectId={projectId || null} roomId={roomId || null} onUseReply={onUseReply} />;
}

function ScopedMuseDesktopPanel({ projectId, roomId, onUseReply }) {
  const [saved] = useState(() => readMuseDraft(localStorage, projectId, roomId));
  const [prompt, setPrompt] = useState(saved.prompt);
  const [taskId, setTaskId] = useState(saved.taskId);
  const [tasks, setTasks] = useState([]);
  const [probe, setProbe] = useState(null);
  const [probing, setProbing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [readError, setReadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [dispatchNotice, setDispatchNotice] = useState('');
  const [appliedDispatch, setAppliedDispatch] = useState(null);
  const [open, setOpen] = useState(false);
  const alive = useRef(true);
  const appliedDispatchRef = useRef(null);
  const hasMonitoring = tasks.some((task) => task.monitoring);
  const task = tasks.find((item) => item.id === taskId);
  const readiness = museReadiness(probe);
  const checkConnection = useCallback(async () => {
    setProbing(true);
    try { const result = await museApi.status(); if (alive.current) setProbe(result); }
    catch (failure) { if (alive.current) setProbe({ ok: false, installed: null, permission: null, error: failure.message }); }
    finally { if (alive.current) setProbing(false); }
  }, []);
  const refresh = useCallback(async () => {
    try {
      const raw = await museApi.list(projectId, roomId);
      const result = scopedMuseTasks(raw.map(normalizeMuseSource), projectId, roomId);
      if (!alive.current) return;
      setTasks((previous) => mergeMuseTasks(previous, result, projectId, roomId));
      setTaskId((current) => current || result[0]?.id || null);
      setReadError('');
    } catch (failure) { if (alive.current) setReadError(failure.message); }
  }, [projectId, roomId]);
  const refreshAfterDispatch = useCallback(() => Promise.all([refresh(), checkConnection()]), [refresh, checkConnection]);
  const dispatch = useGroupDispatch({ projectId, roomId, channel: 'muse-panel', museTasks: tasks, onRefresh: refreshAfterDispatch });
  const { pending, accepted, warning, acknowledge } = dispatch;
  const canDispatch = Boolean(prompt.trim() && !busy && !dispatch.busy && !pending && readiness.ready && !REMOTE_CLIENT);
  const canRetry = pending && !accepted && !busy && !dispatch.busy && !REMOTE_CLIENT;
  useEffect(() => { alive.current = true; checkConnection(); return () => { alive.current = false; }; }, [checkConnection]);
  useAdaptivePoll(refresh, {
    active: hasMonitoring || Boolean(pending),
    activeMs: hasMonitoring ? 2500 : 4000,
    idleMs: 60000,
  });
  useEffect(() => {
    localStorage.setItem(museDraftKey(projectId, roomId), JSON.stringify({ prompt, taskId }));
    if (appliedDispatch) acknowledge(appliedDispatch);
  }, [projectId, roomId, prompt, taskId, appliedDispatch, acknowledge]);
  useEffect(() => {
    if (!accepted || !pending || appliedDispatchRef.current === pending.id) return;
    appliedDispatchRef.current = pending.id;
    const sameDraft = groupDispatchIntentMatches(pending, { prompt });
    if (sameDraft) setPrompt('');
    setTasks((previous) => mergeMuseTasks(previous, [normalizeMuseSource(accepted)], projectId, roomId));
    setTaskId(accepted.id);
    setDispatchNotice(sameDraft ? '任务记录已保存。' : '上次任务记录已确认，当前草稿已保留。');
    setAppliedDispatch(pending.id);
  }, [accepted, pending, projectId, roomId, prompt]);
  const send = (event) => {
    event.preventDefault(); if (!canDispatch) return;
    setActionError('');
    setDispatchNotice('');
    const body = { project_id: projectId, room_id: roomId, prompt: prompt.trim(), timeout_seconds: 600 };
    void dispatch.send({ target: 'muse', body, intent: { prompt } });
  };
  const mutateTask = async (selected, action) => {
    if (busy || dispatch.busy) return;
    setBusy(true); setActionError('');
    try {
      const updated = await action(selected.id, projectId);
      const hydrated = normalizeMuseSource(updated);
      if (alive.current) setTasks((previous) => scopedMuseTasks([hydrated, ...previous.filter((item) => item.id !== updated.id)], projectId, roomId));
    } catch (failure) { if (alive.current) setActionError(failure.message); }
    finally { if (alive.current) setBusy(false); }
  };
  const openMuse = async () => { try { const result = await window.modelDesk.openMuse(); if (result === false || result?.error) throw new Error(result?.error || '无法打开 Muse，请手动打开应用。'); await checkConnection(); } catch (failure) { if (alive.current) setActionError(failure.message || '无法打开 Muse，请手动打开应用。'); } };
  const useReply = (selected) => { if (canUseMuseReply(selected, projectId, roomId)) { onUseReply?.(selected); setOpen(false); } };
  return <details className="muse-desktop-panel" open={open} onToggle={(event) => { const next = event.currentTarget.open; setOpen(next); if (next) { checkConnection(); refresh(); } }}>
    <summary><span className="muse-native-mark">M</span><strong>Muse <small>原生应用桥接 · 读取真实回复与成果链接</small></strong><span className={readiness.ready ? "muse-ready" : "muse-not-ready"}>{hasMonitoring ? '正在处理 Muse 任务' : readiness.label}</span><Icon name="chevron" size={13} /></summary>
    <div className="muse-panel-body">
      <div className="muse-connection"><p>{readiness.detail}</p>{typeof window !== "undefined" && typeof window.modelDesk?.openMuse === "function" && <button type="button" className="subtle-button" onClick={openMuse}>打开 Muse</button>}<button type="button" className="subtle-button" disabled={probing} onClick={checkConnection}><Icon name="refresh" size={13} />{probing ? '正在检查' : '检查连接'}</button></div>
      <MusePermissionRecovery probe={probe} onError={setActionError} />
      <form className="muse-task-composer" onSubmit={send}><label><span>交给 Muse 的任务</span><textarea aria-label="Muse 任务要求" value={prompt} maxLength={12000} rows={2} onChange={(event) => setPrompt(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); send(event); } }} placeholder="例如：研究这个方案并说明实际交付结果。也可将 Muse 添加为群成员后明确派发任务。" /></label><div><p>任务通过本机 Muse 窗口发送。时间线保留实际读取的回复；仅展示真实返回的视频链接。</p><button type="submit" className="primary-button" disabled={!canDispatch}><Icon name="send" size={14} />{busy || dispatch.busy ? '正在处理' : '派发 Muse'}</button></div></form>
      {REMOTE_CLIENT && <p className="mission-form-note">Muse 原生窗口操作需要在 Mac 端派发。</p>}
      {(readError || actionError) && <p className="output-error" role="alert">{actionError || readError}{readError && <button type="button" className="subtle-button" onClick={refresh}>重新读取</button>}</p>}
      {(dispatch.error || warning) && <p className="output-error" role="alert">{warning || dispatch.error}</p>}
      {canRetry && !dispatch.error && !warning && <p className="mission-form-note" role="status">上次派发待确认。重试会使用原任务要求。</p>}
      {canRetry && <button type="button" className="subtle-button" onClick={() => dispatch.send()}>{warning ? '重新检查上次派发' : '重试上次派发'}</button>}
      {dispatchNotice && <p className="mission-form-note" role="status">{dispatchNotice}</p>}
      {tasks.length > 0 && <label className="muse-task-picker"><span>{roomId ? '本群 Muse 任务' : 'Muse 任务记录'}</span><select aria-label="查看 Muse 任务" value={taskId || ''} onChange={(event) => setTaskId(event.target.value)}>{taskId && !task && <option value={taskId}>所选任务暂不可用</option>}{tasks.map((item) => <option key={item.id} value={item.id}>{MUSE_STATUS[item.status] || item.status} · {item.prompt?.slice(0, 60)} · {dateLabel(item.created_at)}</option>)}</select></label>}
      {task && <MuseTaskCard task={task} projectId={projectId} roomId={roomId} busy={busy || dispatch.busy} onCancel={(selected) => mutateTask(selected, museApi.cancel)} onObserve={(selected) => mutateTask(selected, museApi.observe)} onResumeDraft={(selected) => mutateTask(selected, museApi.resumeDraft)} onRefreshMedia={(selected) => mutateTask(selected, museApi.refreshMedia)} onUseReply={onUseReply ? useReply : undefined} />}
    </div>
  </details>;
}
