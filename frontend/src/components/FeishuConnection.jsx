import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { REMOTE_CLIENT } from '../api-base';
import { feishuApi } from '../feishu-api';
import { FEISHU_SETUP_URL, feishuBinding, feishuBody, feishuConnectionStatus, feishuDraft, feishuIssue, feishuSenderIds, rebaseFeishuDraft, roomFeishuSummary, safeFeishuError } from '../feishu-state';
import { groupApi } from '../group-api';
import { useAdaptivePoll } from '../hooks/useAdaptivePoll';
import { useProjects } from '../project-context';
import { machineInfo, NEUTRAL_MACHINE } from '../machine';
import { Icon } from './WorkbenchResults';
import './FeishuConnection.css';

const padLatin = (value, { before = false, after = false } = {}) => {
  const text = String(value || '');
  const leading = before && /^[A-Za-z0-9]/.test(text) ? ' ' : '';
  const trailing = after && /[A-Za-z0-9]$/.test(text) ? ' ' : '';
  return `${leading}${text}${trailing}`;
};

function BindingRoomSelect({ projectId, roomId, disabled, onChange }) {
  const [rooms, setRooms] = useState([]), [loading, setLoading] = useState(true), [error, setError] = useState('');
  useEffect(() => {
    let disposed = false;
    groupApi.list(projectId).then((items) => {
      if (!disposed) setRooms((Array.isArray(items) ? items : []).filter((room) => (room.project_id || null) === (projectId || null)));
    }).catch((failure) => { if (!disposed) setError(failure.message); }).finally(() => { if (!disposed) setLoading(false); });
    return () => { disposed = true; };
  }, [projectId]);
  return <label><span>ModelDesk 项目群</span><select aria-label="飞书绑定的 ModelDesk 项目群" value={roomId || ''} disabled={disabled || loading} onChange={(event) => onChange(event.target.value)}>
    <option value="">{loading ? '正在读取项目群…' : rooms.length ? '请选择项目群' : '请先在此项目中创建群聊'}</option>
    {roomId && !rooms.some((room) => room.id === roomId) && <option value={roomId}>{roomId} · {loading ? '正在核对' : '未在当前群列表找到'}</option>}
    {rooms.map((room) => <option key={room.id} value={room.id}>{room.title}</option>)}
  </select>{error && <small className="output-error">{error}</small>}</label>;
}

export function FeishuConfigurationForm({ draft, projects = [], chats = [], busy = false, conflict, onUseLatest, onChange, onSave, renderRoomSelect, machine = NEUTRAL_MACHINE }) {
  const patch = (index, change) => onChange({ ...draft, bindings: draft.bindings.map((binding, at) => at === index ? { ...binding, ...change } : binding) });
  return <form className="connection-editor feishu-config-form" autoComplete="off" onSubmit={onSave}>
    <fieldset disabled={busy}>
      <h3>自建应用凭据</h3>
      <p className="connection-help">一个机器人可以连接多个协作组，凭据只需配置一次。新建 ModelDesk 协作组后，在下方添加或切换聊天绑定即可，无需再创建飞书机器人。</p>
      <label><span>App ID</span><input aria-label="飞书 App ID" value={draft.app_id} required spellCheck={false} autoCapitalize="none" placeholder="cli_…" onChange={(event) => onChange({ ...draft, app_id: event.target.value })} /></label>
      <label><span>App Secret {draft.has_app_secret && <small>已保存 · 留空保留</small>}</span><input aria-label="飞书 App Secret" type="password" autoComplete="new-password" autoCapitalize="none" spellCheck={false} value={draft.app_secret} placeholder={draft.has_app_secret ? '仅在更换密钥时填写' : '从飞书开发者后台复制到这里'} onChange={(event) => onChange({ ...draft, app_secret: event.target.value })} /></label>
      <p className="connection-help">密钥仅保存在{machine.label}的服务中，保存后不会回填到页面，也不会写入浏览器本地存储。</p>
      <h3>自助开通管理员（可选）</h3>
      <p className="connection-help">只有下面列出的这些人的<strong>私聊</strong>可以用 <code>/modeldesk setup</code> 在飞书里直接创建项目、团队和项目群并绑定会话；群聊永远不能自助开通，必须在本机添加绑定。留空则完全关闭飞书内自助开通。</p>
      <label><span>管理员 Open ID（最多 10 个）</span><textarea aria-label="飞书自助开通管理员 Open ID" rows={2} value={draft.owner_text ?? draft.owner_sender_ids.join('\n')} placeholder="每行一个 ou_… 开头的 Open ID；只有这些人可以在私聊里 /modeldesk setup 创建项目" spellCheck={false} onChange={(event) => onChange({ ...draft, owner_text: event.target.value, owner_sender_ids: feishuSenderIds(event.target.value) })} /></label>
      <h3>允许的飞书会话</h3>
      <p className="connection-help">一个机器人可以服务多个项目群。每个允许的飞书会话绑定一个项目群，使用该群的角色与项目资料。新任务单独保存历史。</p>
      <datalist id="modeldesk-feishu-chat-options">{chats.map((chat) => <option key={chat.chat_id} value={chat.chat_id}>{chat.name || chat.chat_id}</option>)}</datalist>
      {draft.bindings.map((binding, index) => <section className="feishu-binding" key={index} aria-label={`飞书会话绑定 ${index + 1}`}>
        <header><strong>会话 {index + 1}</strong><button type="button" className="subtle-button" onClick={() => onChange({ ...draft, bindings: draft.bindings.filter((_, at) => at !== index) })}>移除绑定</button></header>
        <label><span>飞书 Chat ID</span><input aria-label={`飞书会话 ${index + 1} Chat ID`} value={binding.chat_id} list="modeldesk-feishu-chat-options" required spellCheck={false} placeholder="oc_…（选择已读取的群聊或粘贴精确 ID）" onChange={(event) => patch(index, { chat_id: event.target.value, name: chats.find((chat) => chat.chat_id === event.target.value)?.name || binding.name })} /></label>
        <label><span>会话备注</span><input aria-label={`飞书会话 ${index + 1} 备注`} value={binding.name} maxLength={100} placeholder="例如：我的工作群" onChange={(event) => patch(index, { name: event.target.value })} /></label>
        <div className="feishu-binding-destination"><label><span>ModelDesk 项目</span><select aria-label={`飞书会话 ${index + 1} 项目`} value={binding.project_id || ''} onChange={(event) => patch(index, { project_id: event.target.value || null, room_id: '' })}>
          <option value="">未关联项目的群聊</option>
          {binding.project_id && !projects.some((project) => project.id === binding.project_id) && <option value={binding.project_id}>{binding.project_id} · 项目待核对</option>}
          {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
        </select></label>{renderRoomSelect ? renderRoomSelect(binding, (room_id) => patch(index, { room_id }), index) : <label><span>ModelDesk 项目群</span><input aria-label={`飞书会话 ${index + 1} 项目群 ID`} value={binding.room_id} required onChange={(event) => patch(index, { room_id: event.target.value })} /></label>}</div>
        <label className="connection-enabled"><input type="checkbox" checked={binding.natural_language_tasks} onChange={(event) => patch(index, { natural_language_tasks: event.target.checked })} /><span>直接用自然语言派发任务</span></label>
        <p className="connection-help">单独发一条需求即可开始新任务。要修改自己的任务，回复它的回执或成果，写下修改要求。群聊中请 @机器人。</p>
        <label className="connection-enabled"><input type="checkbox" checked={Boolean(binding.allow_all_groups)} onChange={(event) => patch(index, { allow_all_groups: event.target.checked })} /><span>允许此会话访问与切换全部 ModelDesk 项目群</span></label>
        <p className="connection-help">开启后，在飞书发送 <code>/modeldesk groups</code> 查看所有项目群，<code>/modeldesk use 群名</code> 切换，或 <code>/modeldesk to 群名 任务</code> 直接派发。</p>
        <label className="connection-enabled"><input type="checkbox" checked={Boolean(binding.push_group_results)} onChange={(event) => patch(index, { push_group_results: event.target.checked })} /><span>将本群在桌面端 / 自动化完成的成果自动推送到飞书</span></label>
        <p className="connection-help">开启后，在本机桌面端或群聊自动化完成的新任务会自动推送摘要与附件到此飞书会话。</p>
        <details className="feishu-binding-advanced"><summary>发起人限制与本机权限</summary>
          <label><span>允许的用户 Open ID（可选）</span><textarea aria-label={`飞书会话 ${index + 1} 允许的用户`} rows={2} value={binding.sender_text ?? binding.allowed_sender_ids.join('\n')} placeholder="留空：允许此会话中的所有用户；每行一个 Open ID 可限制发起人" onChange={(event) => patch(index, { sender_text: event.target.value, allowed_sender_ids: feishuSenderIds(event.target.value) })} /></label>
          <label className="connection-enabled"><input type="checkbox" checked={binding.allow_native} onChange={(event) => patch(index, { allow_native: event.target.checked })} /><span>允许此会话触发{machine.short}原生 Agent（如 Muse）</span></label>
          <p className="connection-help">默认关闭。开启后，此会话中获准的用户可让任务操作本机原生应用；{padLatin(machine.short, { after: true })}仍需解锁并授予所需权限。代码合入保留审批。</p>
        </details>
      </section>)}
      <button type="button" className="subtle-button" onClick={() => onChange({ ...draft, bindings: [...draft.bindings, feishuBinding()] })}><Icon name="plus" size={14} />允许一个飞书会话</button>
      <label className="connection-enabled"><input type="checkbox" checked={draft.enabled} onChange={(event) => onChange({ ...draft, enabled: event.target.checked })} /><span>启用飞书收发任务</span></label>
      <p className="connection-help">保存后启动官方长连接；仅处理允许会话，按各会话的指令或自然语言设置接收。无需开放公网端口。</p>
      {draft.enabled && !draft.bindings.length && <p className="feishu-unbound-note">尚未允许任何聊天。可以先保存并连接，以完成飞书事件配置和识别 Chat ID；此时不会执行任何聊天指令。之后需明确添加绑定并保存。</p>}
      {conflict && <div className="feishu-unbound-note" role="alert">
        <strong>其他窗口已更新飞书设置，你的草稿仍在这里。</strong>
        <p>{conflict.fields?.length
          ? `需要核对：${conflict.fields.join('、')}。你可以继续编辑后重试。`
          : '重试会读取最新设置，只提交你修改的部分。'}</p>
        {conflict.latest && <button type="button" className="subtle-button" onClick={onUseLatest}>
          {conflict.changedBot ? '放弃当前草稿，载入最新机器人设置' : '采用冲突项的最新值，保留其他草稿'}
        </button>}
      </div>}
      <div className="connection-save"><button type="submit" className="primary-button">{busy ? '正在保存…' : conflict ? '保留草稿并重试' : '保存飞书设置'}</button></div>
    </fieldset>
  </form>;
}

export function FeishuConnectionOverview({ connection, loading, error, notice, busy, chatsAvailable = false, onRefresh, onTest, onDiscover, onOpenGroups, remote = false, machine = NEUTRAL_MACHINE }) {
  const config = connection?.config;
  const status = connection?.status;
  const label = loading ? '正在读取状态' : error ? '状态未确认' : feishuConnectionStatus(status, config);
  const bindingCount = Array.isArray(config?.bindings) ? config.bindings.length : 0;
  const isReady = !remote && !error && status?.state === 'connected' && Boolean(config?.enabled) && bindingCount > 0;
  const botLink = config?.app_id ? `https://applink.feishu.cn/client/bot/open?appId=${encodeURIComponent(config.app_id)}` : '';
  const actionBar = remote
    ? <p className="agent-remote-note">App Secret 和允许会话在{padLatin(machine.short, { before: true, after: true })}的“Agent 与连接 → 飞书远程”配置。完成后，可直接从手机飞书派发任务和接收结果。</p>
    : <div className="agent-inline-actions feishu-connection-actions"><button type="button" className="subtle-button" disabled={busy || loading} onClick={onRefresh}>刷新连接状态</button><button type="button" className="subtle-button" disabled={busy || !config?.app_id || !config?.has_app_secret} onClick={onTest}>验证已保存的应用凭据</button><button type="button" className="subtle-button" disabled={busy || !config?.app_id || !config?.has_app_secret} onClick={onDiscover}>{chatsAvailable ? '继续读取可用群聊' : '读取可用群聊'}</button><button type="button" className="subtle-button" onClick={onOpenGroups}>打开项目群</button></div>;
  return <>
    <div className="agent-section-heading"><div><h2>飞书远程指令与成果</h2><p>在手机飞书发出任务，ModelDesk 在{machine.label}执行，再把状态、成果和可用文件回传原会话。</p></div><span className={`connection-state ${!error && status?.state === 'connected' && config?.enabled ? 'verified' : ''}`}>{remote ? `请在${machine.short}设置` : label}</span></div>
    {error && <div className="error-banner" role="alert">{error}<button type="button" className="subtle-button" onClick={onRefresh}>重新读取</button></div>}
    {notice && <p className="agent-notice" role="status">{notice}</p>}
    {!remote && status?.reason && <p className="connection-help">连接说明：{status.reason}</p>}
    {isReady && (
      <div className="feishu-ready-banner">
        <div className="feishu-ready-summary">
          <span className="feishu-ready-dot" aria-hidden="true" />
          <div className="feishu-ready-text">
            <strong>飞书长连接运行正常</strong>
            <span>已授权 {bindingCount} 个会话，可在手机飞书直接派发任务并接收成果回传。</span>
          </div>
        </div>
        {botLink && <a className="feishu-ready-bot-link" href={botLink} target="_blank" rel="noreferrer">直接打开已配置的飞书机器人</a>}
      </div>
    )}
    {isReady && actionBar}
    {!remote && config?.enabled && !config.bindings?.length && <p className="feishu-unbound-note">{status?.state === 'connected' ? '已连接，但尚未允许任何聊天。' : '尚未允许任何聊天。'}可先完成事件订阅、识别 Chat ID，再添加绑定。未绑定会话不会执行指令或回传成果。</p>}
    <details className="feishu-guide-disclosure" open={!isReady}>
      <summary>{isReady ? '配置指南、所需权限与飞书指令说明（已就绪，按需展开）' : '配置步骤、所需权限与飞书指令说明'}</summary>
      <div className="feishu-guide-body">
        <ol className="feishu-setup-steps">
          <li>在<a href="https://open.feishu.cn/app" target="_blank" rel="noreferrer">飞书开发者后台</a>创建企业自建应用，开启机器人能力并配置收发消息权限。</li>
          <li>填写下方凭据并启用连接，再在“事件与回调”选择“使用长连接接收事件”，订阅 <code>im.message.receive_v1</code> 并发布应用。<a href={FEISHU_SETUP_URL} target="_blank" rel="noreferrer">官方长连接配置指南</a></li>
          <li>把机器人加入目标会话，发送一条消息（群聊中需 @机器人）。从下方“最近收到的未绑定会话”添加对应 Chat ID，选择项目群并保存；也可读取机器人可见的群聊或粘贴已核对的 ID。未绑定时不会执行任务。</li>
        </ol>
        {!isReady && botLink && <p className="connection-help"><a href={botLink} target="_blank" rel="noreferrer">直接打开已配置的飞书机器人</a>。手机搜索不到时，可在手机打开此链接，并确认当前飞书账号和组织在应用的可用范围内。</p>}
        <details className="feishu-required-permissions"><summary>需要开通哪些飞书权限？</summary><ul>
          <li><code>im:message.p2p_msg:readonly</code>：读取发给机器人的单聊消息</li>
          <li><code>im:message.group_at_msg:readonly</code>：接收群聊中 @机器人的消息</li>
          <li><code>im:message:send_as_bot</code>：以机器人身份回复</li>
          <li><code>im:resource</code>：回传文件成果</li>
          <li><code>im:chat:read</code> 或 <code>im:chat:readonly</code>：读取可用群聊列表（用于选择 Chat ID）</li>
        </ul><p>权限与事件配置完成后，发布应用版本，让目标用户可使用该机器人。</p></details>
        <div className="feishu-command-guide"><strong>绑定后，在飞书发送</strong><p>开启自然语言派发后，直接发需求即可。要修改某份成果，回复对应回执并写下修改要求。也可用以下指令。</p><code>/modeldesk task 帮我完成一份竞品分析报告</code><code>/modeldesk continue 完整任务ID 缩短报告结论</code><code>/modeldesk status</code><code>/modeldesk groups</code><code>/modeldesk use 序号或群名</code><code>/modeldesk to 序号或群名 整理方案</code><p><code>task</code> 单独开始一项工作。<code>continue</code> 只沿用你指定任务的历史和成果。开启「全部项目群接入」后可用 <code>groups</code> / <code>use</code> / <code>to</code> 查看、切换或跨群派发任务。任务 ID 可以在回执中找到。群聊中请 @机器人。停止任务可发送 <code>/modeldesk cancel 完整任务UUID</code>。请以飞书中的成果回执确认交付。</p></div>
        <div className="feishu-command-guide"><strong>还没有任何绑定时</strong><p>配置了管理员 Open ID 后，管理员可直接在飞书<strong>私聊</strong>里发送 <code>/modeldesk setup 项目名</code>（可选 <code>with 模型1,模型2</code> 指定成员模型）自助创建项目、团队和项目群并绑定当前会话，再用 <code>/modeldesk confirm 4位确认码</code> 二次确认执行；<code>/modeldesk unlink</code> 可解除当前会话绑定。群聊不支持自助开通。</p><code>/modeldesk setup 竞品分析</code><code>/modeldesk setup 竞品分析 with qwen3.8-max,glm-5.3</code><code>/modeldesk confirm 1234</code><code>/modeldesk unlink</code></div>
      </div>
    </details>
    <p className="connection-help">{machine.short}与 ModelDesk 服务需要保持运行并联网；原生应用操作还需要{padLatin(machine.short, { before: true, after: true })}解锁。此连接采用官方出站长连接，无需配置 Webhook 或内网穿透。</p>
    {!isReady && actionBar}
  </>;
}

export function FeishuRecentReceipts({ recent = [], onOpenTodo }) {
  const records = (Array.isArray(recent) ? recent : [])
    .filter((item) => item && typeof item.id === 'string')
    .sort((a, b) => String(b.updated_at || b.created_at || '').localeCompare(String(a.updated_at || a.created_at || ''))).slice(0, 5);
  const states = { received: '已接收指令', dispatching: '正在派发', monitoring: '正在等待任务', attention: '任务有待处理事项', delivered: '回传已确认', needs_attention: '收发需要处理', rejected: '指令已拒绝' };
  const timeLabel = (value) => {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  };
  return <details className="feishu-recent-receipts">
    <summary>最近指令与回传（{records.length}）</summary>
    <p>展示最近 5 条实际收发记录。任务执行结果与飞书回传分别记录；文件权限、大小或送达未确认等问题会保留在这里。</p>
    {onOpenTodo && Array.isArray(recent) && recent.some((item) => typeof item?.job_id === 'string' && item.job_id) && <button type="button" className="subtle-button" onClick={onOpenTodo}><Icon name="dashboard" size={15} />查看飞书任务</button>}
    {!records.length ? <p>暂无指令回执。绑定并保存允许的会话后，可从飞书发送 /modeldesk 指令。</p> : <ol>{records.map((record) => <li key={record.id}>
      <header><strong className={['attention', 'needs_attention', 'rejected'].includes(record.state) ? 'feishu-receipt-issue' : ''}>{states[record.state] || '状态待核对'}</strong><time dateTime={record.updated_at || record.created_at}>{timeLabel(record.updated_at || record.created_at)}</time></header>
      {typeof record.reason === 'string' && record.reason && <p>{record.reason}</p>}
      <div>{typeof record.chat_id === 'string' && record.chat_id && <code>飞书会话：{record.chat_id}</code>}{typeof record.job_id === 'string' && record.job_id && <code>关联任务：{record.job_id}</code>}</div>
    </li>)}</ol>}
  </details>;
}

export function FeishuAllGroupsMatrix({
  rooms = [],
  config,
  status,
  activeProjectId = null,
  busy = false,
  onOpenGroupRoom,
  onEnableAllGroups,
  onAddRoomBinding,
}) {
  const [query, setQuery] = useState('');
  const [expanded, setExpanded] = useState(false);
  const DEFAULT_VISIBLE = 6;
  const list = useMemo(() => (Array.isArray(rooms) ? rooms : []), [rooms]);
  const bindings = useMemo(
    () => (Array.isArray(config?.bindings) ? config.bindings.map(feishuBinding) : []),
    [config],
  );
  const canOneClickAllGroups = bindings.length > 0 && !bindings.some((item) => item.allow_all_groups);
  const entries = useMemo(() => {
    const mapped = list.map((room, index) => {
      const summary = roomFeishuSummary({ config, status }, room.project_id, room.id);
      const mode = summary.directBindings.length > 0
        ? 'direct'
        : summary.allGroupsBindings.length > 0
          ? 'all_groups'
          : 'unbound';
      const priority = mode === 'direct'
        ? 0
        : (activeProjectId && room.project_id === activeProjectId)
          ? 1
          : mode === 'all_groups'
            ? 2
            : 3;
      return { room, summary, mode, priority, index };
    });
    return mapped.sort((a, b) => a.priority - b.priority || a.index - b.index);
  }, [list, config, status, activeProjectId]);

  const coveredCount = entries.filter((entry) => entry.mode !== 'unbound').length;
  const trimmedQuery = query.trim().toLowerCase();
  const matchedEntries = trimmedQuery
    ? entries.filter(({ room }) => `${room.project_name || ''} ${room.title || ''}`.toLowerCase().includes(trimmedQuery))
    : entries;
  const collapsible = !trimmedQuery && matchedEntries.length > DEFAULT_VISIBLE;
  const visibleEntries = collapsible && !expanded ? matchedEntries.slice(0, DEFAULT_VISIBLE) : matchedEntries;

  return <section className="feishu-groups-matrix" aria-label="全部项目群飞书接入总览">
    <div className="feishu-groups-matrix-header">
      <div className="feishu-groups-matrix-title">
        <h3>全部项目群飞书接入总览（已接入 {coveredCount} / 总共 {list.length} 个群）</h3>
        <p className="connection-help">一个飞书机器人即可服务全部 ModelDesk 项目群；既可一键开启全群切换，也可为重要群配置专属飞书会话。</p>
      </div>
      {canOneClickAllGroups && onEnableAllGroups && (
        <button
          type="button"
          className="primary-button feishu-enable-all-button"
          disabled={busy}
          onClick={onEnableAllGroups}
        >
          {busy ? '正在启用…' : '一键开启「全部项目群接入」'}
        </button>
      )}
    </div>
    {list.length > 6 && (
      <label className="feishu-groups-filter">
        <Icon name="search" size={14} />
        <input
          type="search"
          aria-label="筛选项目群"
          value={query}
          placeholder="搜索项目名称或群聊名称…"
          onChange={(event) => setQuery(event.target.value)}
        />
      </label>
    )}
    {list.length === 0 ? (
      <p className="connection-help">暂无项目群。先在「项目群聊」中创建群聊，即可在此或群聊顶部一键接入飞书机器人。</p>
    ) : matchedEntries.length === 0 ? (
      <p className="connection-help">没有匹配「{query.trim()}」的项目群。</p>
    ) : (
      <>
        <div className="feishu-groups-grid">
          {visibleEntries.map(({ room, summary, mode }) => {
            const roomLabel = room.title || room.id;
            const statusText = mode === 'direct'
              ? '专属飞书绑定'
              : mode === 'all_groups'
                ? '全群机器人已接入'
                : '未接入';
            return (
              <article key={`${room.project_id || 'unassigned'}:${room.id}`} className={`feishu-group-card feishu-group-${mode}`}>
                <header>
                  <span className="feishu-group-project" title={room.project_name || '独立项目'}>
                    {room.project_name || '独立项目'}
                  </span>
                  <span className={`feishu-group-status ${mode}`}>{statusText}</span>
                </header>
                <strong title={roomLabel}>{roomLabel}</strong>
                <p className="feishu-group-meta">
                  {typeof room.member_count === 'number' ? `${room.member_count} 位成员` : '项目协作群'}
                  {mode === 'direct' && summary.directBindings[0]?.chat_id ? ` · ${summary.directBindings[0].name || summary.directBindings[0].chat_id}` : ''}
                </p>
                <div className="feishu-group-actions">
                  {onOpenGroupRoom && (
                    <button
                      type="button"
                      className="subtle-button"
                      aria-label={`打开群聊 ${roomLabel}`}
                      onClick={() => onOpenGroupRoom(room.project_id || null, room.id)}
                    >
                      打开群聊
                    </button>
                  )}
                  {mode !== 'direct' && onAddRoomBinding && (
                    <button
                      type="button"
                      className="subtle-button"
                      aria-label={`添加到绑定 ${roomLabel}`}
                      disabled={busy}
                      onClick={() => onAddRoomBinding(room)}
                    >
                      添加到绑定
                    </button>
                  )}
                </div>
              </article>
            );
          })}
        </div>
        {collapsible && (
          <div className="feishu-groups-more-row">
            <button
              type="button"
              className="subtle-button"
              onClick={() => setExpanded((previous) => !previous)}
            >
              {expanded ? `收起至前 ${DEFAULT_VISIBLE} 个项目群` : `展开其余 ${matchedEntries.length - DEFAULT_VISIBLE} 个项目群（共 ${matchedEntries.length} 个）`}
            </button>
          </div>
        )}
      </>
    )}
  </section>;
}

function savedEditor(config) {
  const base = feishuDraft(config);
  return { base, draft: base, conflict: null };
}

export default function FeishuConnection({ onOpenGroups, onOpenGroupRoom, onOpenTodo, status }) {
  const machine = machineInfo(status);
  const { projects, activeProjectId } = useProjects();
  const [connection, setConnection] = useState(null), [editor, setEditor] = useState(null), [loading, setLoading] = useState(!REMOTE_CLIENT), [busy, setBusy] = useState(false), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const draft = editor?.draft;
  const setDraft = (change) => setEditor((previous) => previous && ({
    ...previous, draft: typeof change === 'function' ? change(previous.draft) : change,
    conflict: previous.conflict ? {} : null,
  }));
  const [loadError, setLoadError] = useState('');
  const [chats, setChats] = useState([]), [pageToken, setPageToken] = useState(null);
  const alive = useRef(true), secretRef = useRef(''), formAnchorRef = useRef(null);
  useEffect(() => { secretRef.current = draft?.app_secret || ''; }, [draft?.app_secret]);
  const reload = useCallback(async (initializeDraft = false) => {
    try {
      let result;
      try {
        result = await feishuApi.rooms();
      } catch (roomsFailure) {
        if (roomsFailure?.status === 404 || roomsFailure?.status === 405) {
          result = await feishuApi.get();
        } else {
          throw roomsFailure;
        }
      }
      if (alive.current) {
        setConnection(result);
        if (initializeDraft) setEditor((previous) => !previous || previous.base === previous.draft ? savedEditor(result.config) : previous);
        setLoadError('');
      }
    } catch (failure) { if (alive.current) setLoadError(safeFeishuError(failure, secretRef.current)); }
    finally { if (alive.current) setLoading(false); }
  }, []);
  const feishuConnecting = ['connecting', 'starting', 'reconnecting'].includes(connection?.status);
  const pollFeishu = useCallback(() => reload(false), [reload]);
  useEffect(() => {
    alive.current = true;
    if (REMOTE_CLIENT) return () => { alive.current = false; };
    reload(true);
    const onChanged = () => reload(false);
    window.addEventListener('modeldesk-feishu-changed', onChanged);
    return () => { alive.current = false; window.removeEventListener('modeldesk-feishu-changed', onChanged); };
  }, [reload]);
  useAdaptivePoll(pollFeishu, {
    enabled: !REMOTE_CLIENT,
    immediate: false,
    active: feishuConnecting || busy,
    activeMs: 5000,
    idleMs: 55000,
  });
  const perform = async (action) => {
    if (busy) return;
    setBusy(true); setError(''); setNotice('');
    try { await action(); }
    catch (failure) { if (alive.current) setError(safeFeishuError(failure, secretRef.current)); }
    finally { if (alive.current) setBusy(false); }
  };
  const save = (event) => {
    event.preventDefault();
    const issue = feishuIssue(draft);
    if (issue) { setError(issue); return; }
    perform(async () => {
      let pending = draft;
      let revision = editor.base.edit_revision;
      if (editor.conflict) {
        const current = await feishuApi.get();
        if (!alive.current) return;
        const latest = feishuDraft(current.config);
        if (!latest.edit_revision) throw new Error('暂时无法读取最新飞书设置，你的草稿已保留。');
        const merged = rebaseFeishuDraft(editor.base, draft, latest);
        if (merged.conflicts.length) {
          setEditor((previous) => ({ ...previous, conflict: { latest, fields: merged.conflicts, changedBot: merged.changedBot } }));
          return;
        }
        pending = merged.draft;
        revision = latest.edit_revision;
      }
      let result;
      try {
        result = await feishuApi.save(feishuBody(pending), revision);
      } catch (failure) {
        if (failure.code !== 'feishu_stale_config') throw failure;
        if (alive.current) setEditor((previous) => ({ ...previous, conflict: {} }));
        return;
      }
      if (!alive.current) return;
      setConnection((previous) => ({ ...previous, ...result, rooms: result.rooms ?? previous?.rooms }));
      setEditor(savedEditor(result.config)); setChats([]); setPageToken(null);
      setNotice(editor.conflict ? '你的草稿已保存，其他窗口的修改已保留。' : '飞书设置已保存。请核对上方的实际连接状态，再从允许的飞书会话发送任务验证收发。');
      window.dispatchEvent(new Event('modeldesk-feishu-changed'));
    });
  };
  const useLatestValues = () => {
    const latest = editor.conflict.latest;
    const merged = rebaseFeishuDraft(editor.base, draft, latest);
    setEditor({ base: latest, draft: merged.draft, conflict: null });
    setError('');
    setNotice('已载入最新值。请核对草稿后保存。');
  };
  const enableAllGroups = () => {
    const binding = connection?.config?.bindings?.[0];
    if (!binding) return;
    perform(async () => {
      await feishuApi.enableAllGroups(binding.room_id, binding.chat_id, binding.project_id);
      await reload(true);
      if (!alive.current) return;
      setNotice('已一键开启「全部项目群接入」。在飞书发送 /modeldesk groups 即可查看并切换全部项目群。');
      window.dispatchEvent(new Event('modeldesk-feishu-changed'));
    });
  };
  const addRoomBinding = (room) => {
    setDraft((previous) => {
      const current = previous || feishuDraft(connection?.config || {});
      return {
        ...current,
        bindings: [
          ...current.bindings,
          feishuBinding({
            project_id: room.project_id || null,
            room_id: room.id,
            name: room.title || '',
            natural_language_tasks: true,
          }),
        ],
      };
    });
    setNotice(`已在下方添加「${room.title || room.id}」的绑定草稿，请填写或选择飞书 Chat ID 后点击「保存飞书设置」。`);
    requestAnimationFrame(() => formAnchorRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }));
  };
  const test = () => perform(async () => {
    const result = await feishuApi.test();
    if (!result.ok) throw new Error(result.message || '应用凭据验证未通过，请检查配置。');
    if (alive.current) setNotice(`${result.message || '应用凭据验证通过。'} 尚未验证飞书消息收发，请从允许的会话发送任务。`);
    await reload();
  });
  const discover = () => perform(async () => {
    const result = await feishuApi.chats(pageToken);
    if (!alive.current) return;
    const items = Array.isArray(result.items) ? result.items.filter((item) => typeof item.chat_id === 'string') : [];
    setChats((previous) => [...new Map([...previous, ...items].map((item) => [item.chat_id, item])).values()]);
    setPageToken(result.has_more && typeof result.page_token === 'string' ? result.page_token : null);
    setNotice(items.length ? '已读取机器人可见的会话。仍需在下方选择或粘贴 Chat ID 并保存绑定。' : '暂未读取到会话。请把机器人加入目标群，或填写你已核对的 Chat ID。');
  });
  const unboundChats = (Array.isArray(connection?.observed_chats) ? connection.observed_chats : [])
    .filter((item) => typeof item.chat_id === 'string' && !draft?.bindings.some((binding) => binding.chat_id === item.chat_id));
  const latestObserved = (connection?.observed_chats || []).filter((item) => typeof item.last_reason === 'string')
    .sort((a, b) => String(b.last_seen_at).localeCompare(String(a.last_seen_at)))[0];
  return <section className="feishu-connection">
    <FeishuConnectionOverview connection={connection} loading={loading} error={error || loadError} notice={notice} busy={busy} remote={REMOTE_CLIENT} chatsAvailable={Boolean(pageToken)} machine={machine} onRefresh={() => { setError(''); reload(!draft); }} onTest={test} onDiscover={discover} onOpenGroups={onOpenGroups} />
    {!REMOTE_CLIENT && connection && <FeishuRecentReceipts recent={connection.recent} onOpenTodo={onOpenTodo} />}
    {!REMOTE_CLIENT && connection && <FeishuAllGroupsMatrix rooms={connection.rooms} config={connection.config} status={connection.status} activeProjectId={activeProjectId} busy={busy} onOpenGroupRoom={onOpenGroupRoom} onEnableAllGroups={enableAllGroups} onAddRoomBinding={addRoomBinding} />}
    {!REMOTE_CLIENT && latestObserved && <p className="connection-help" role="status">最近一条手机消息：{latestObserved.last_reason}</p>}
    {!REMOTE_CLIENT && draft && <div ref={formAnchorRef}><FeishuConfigurationForm draft={draft} projects={projects} chats={chats} busy={busy} machine={machine} conflict={editor.conflict} onUseLatest={useLatestValues} onChange={setDraft} onSave={save} renderRoomSelect={(binding, onChange, index) => <BindingRoomSelect key={`${index}:${binding.project_id || 'unassigned'}`} projectId={binding.project_id} roomId={binding.room_id} disabled={busy} onChange={onChange} />} /></div>}
    {!REMOTE_CLIENT && draft && <details className="feishu-observed-chats"><summary>最近收到的未绑定会话（{unboundChats.length}）</summary><p>{unboundChats.length ? '这些会话只保留识别信息，尚未授权执行。你需要添加绑定并保存，才能接受对应会话的指令。' : '暂无未绑定会话。长连接在线并保存事件配置后，向机器人发送消息，再刷新连接状态。'}</p><ul>{unboundChats.map((chat) => <li key={chat.chat_id}><div><code>{chat.chat_id}</code><small>{chat.chat_type === 'p2p' ? '单聊' : '群聊'}{chat.last_sender_id ? ` · 最近发起人：${chat.last_sender_id}` : ''}</small></div><button type="button" className="subtle-button" disabled={busy} onClick={() => setDraft((previous) => ({ ...previous, bindings: [...previous.bindings, feishuBinding({ chat_id: chat.chat_id, project_id: activeProjectId })] }))}>添加为允许会话</button></li>)}</ul></details>}
  </section>;
}
