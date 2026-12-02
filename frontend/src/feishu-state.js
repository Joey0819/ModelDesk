const strings = (value) => Array.isArray(value) ? [...new Set(value.filter((item) => typeof item === 'string').map((item) => item.trim()).filter(Boolean))] : [];
export const FEISHU_SETUP_URL = 'https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-';
export const feishuSenderIds = (value) => strings(String(value || '').split(/[\s,，;；]+/));
export const feishuOwnerIds = (value) => strings(value);
export const FEISHU_OWNER_PATTERN = /^ou_[A-Za-z0-9_-]{1,180}$/;
export const validFeishuOwner = (value) => FEISHU_OWNER_PATTERN.test(String(value || ''));
export function feishuBinding(value = {}) {
  return {
    chat_id: typeof value.chat_id === 'string' ? value.chat_id : '', name: typeof value.name === 'string' ? value.name : '',
    project_id: typeof value.project_id === 'string' && value.project_id ? value.project_id : null,
    room_id: typeof value.room_id === 'string' ? value.room_id : '', allowed_sender_ids: strings(value.allowed_sender_ids), allow_native: value.allow_native === true,
    natural_language_tasks: value.natural_language_tasks === true,
    allow_all_groups: value.allow_all_groups === true,
    push_group_results: value.push_group_results === true,
  };
}
/** Only whitelisted public fields enter the draft; saved credentials never return to inputs. */
export function feishuDraft(config = {}) {
  return {
    edit_revision: config.edit_revision || '',
    enabled: config.enabled === true, app_id: typeof config.app_id === 'string' ? config.app_id : '', app_secret: '',
    original_app_id: typeof config.app_id === 'string' ? config.app_id : '', has_app_secret: config.has_app_secret === true,
    owner_sender_ids: feishuOwnerIds(config.owner_sender_ids),
    bindings: Array.isArray(config.bindings) ? config.bindings.map(feishuBinding) : [],
  };
}
// Reapply only the user's edits. Treat a binding's destination and permissions
// as one unit so a concurrent move cannot grant its old permissions to a new room.
export function rebaseFeishuDraft(base, draft, latest) {
  if (base.app_id !== latest.app_id || draft.app_id.trim() !== base.app_id) {
    return { draft: latest, conflicts: ['机器人 App ID'], changedBot: true };
  }
  const conflicts = [];
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  function choose(label, original, mine, saved) {
    if (same(mine, original) || same(mine, saved)) return saved;
    if (same(saved, original)) return mine;
    conflicts.push(label);
    return saved;
  }
  function byChat(config) {
    return new Map(config.bindings.map((item) => {
      const row = feishuBinding({ ...item, chat_id: item.chat_id.trim(), name: item.name.trim() });
      return [row.chat_id, row];
    }));
  }
  const before = byChat(base), mine = byChat(draft), saved = byChat(latest);
  // A Chat ID edit is a removal and an addition in the submitted list. If
  // either side collides, accepting saved values must not apply half the move.
  const removed = [...before.keys()].filter((chat) => !mine.has(chat));
  const added = [...mine.keys()].filter((chat) => !before.has(chat));
  const moved = new Set([...removed, ...added]);
  const moveConflict = removed.length > 0 && added.length > 0 && [...moved].some((chat) =>
    !same(before.get(chat), saved.get(chat)) && !same(mine.get(chat), saved.get(chat)));
  if (moveConflict) conflicts.push('新增与移除的会话');
  const bindings = [];
  for (const chat of new Set([...saved.keys(), ...mine.keys(), ...before.keys()])) {
    const row = moveConflict && moved.has(chat) ? saved.get(chat)
      : choose(`会话 ${chat}`, before.get(chat), mine.get(chat), saved.get(chat));
    if (row) bindings.push(row);
  }
  const next = {
    ...latest, bindings,
    enabled: choose('启用状态', base.enabled, draft.enabled, latest.enabled),
    owner_sender_ids: choose('管理员', base.owner_sender_ids, draft.owner_sender_ids, latest.owner_sender_ids),
  };
  // Saved secrets are write-only. After a concurrent save we cannot verify
  // which secret is newer, so a replacement needs an explicit user decision.
  if (draft.app_secret.trim()) conflicts.push('App Secret');
  return { draft: next, conflicts };
}
export function feishuBody(draft) {
  return {
    enabled: draft.enabled === true, app_id: String(draft.app_id || '').trim(),
    owner_sender_ids: feishuOwnerIds(draft.owner_sender_ids).slice(0, 10),
    ...(String(draft.app_secret || '').trim() ? { app_secret: draft.app_secret.trim() } : {}),
    bindings: (draft.bindings || []).map((item) => {
      const binding = feishuBinding(item);
      return {
        chat_id: binding.chat_id.trim(),
        name: binding.name.trim(),
        project_id: binding.project_id,
        room_id: binding.room_id.trim(),
        allowed_sender_ids: binding.allowed_sender_ids,
        allow_native: binding.allow_native,
        natural_language_tasks: binding.natural_language_tasks,
        ...(binding.allow_all_groups ? { allow_all_groups: true } : {}),
        ...(binding.push_group_results ? { push_group_results: true } : {}),
      };
    }),
  };
}
export function feishuIssue(draft) {
  if (!draft.app_id.trim()) return '请填写飞书自建应用的 App ID。';
  if (!draft.app_secret.trim() && !draft.has_app_secret) return '请填写此自建应用的 App Secret。';
  if (draft.has_app_secret && draft.original_app_id !== draft.app_id.trim() && !draft.app_secret.trim()) return '更换 App ID 时请同时填写新 App Secret，避免沿用其他应用的凭据。';
  const owners = feishuOwnerIds(draft.owner_sender_ids);
  if (owners.length > 10) return '管理员 Open ID 最多 10 个，请精简后重试。';
  if (owners.some((item) => !validFeishuOwner(item))) return '管理员 Open ID 需以 ou_ 开头，请核对后重试。';
  if (draft.bindings.some((item) => !item.chat_id.trim() || !item.room_id.trim())) return '请为每个允许的飞书会话填写 Chat ID，并选择对应的 ModelDesk 项目群。';
  if (new Set(draft.bindings.map((item) => item.chat_id.trim())).size !== draft.bindings.length) return '同一个飞书 Chat ID 只能绑定一个项目群。';
  return '';
}
export function feishuConnectionStatus(status, config) {
  if (!config?.app_id || !config.has_app_secret) return '未配置';
  if (!config.enabled) return '已停用';
  return ({ not_configured: '未配置', disabled: '已停用', connecting: '正在连接', reconnecting: '等待自动重连', connected: '长连接在线', error: '连接失败' })[status?.state] || '连接状态未确认';
}
export function safeFeishuError(error, secret = '') {
  const message = typeof error === 'string' ? error : error?.message || '飞书请求未完成，请重新检查配置。';
  return secret ? message.split(secret).join('[密钥已隐藏]') : message;
}
export function roomFeishuSummary(feishuData, projectId, roomId) {
  const data = feishuData && typeof feishuData === 'object' && !Array.isArray(feishuData) ? feishuData : null;
  const config = data?.config && typeof data.config === 'object' ? data.config : null;
  const status = data?.status && typeof data.status === 'object' ? data.status : null;
  const pid = projectId || null;
  const configured = Boolean(config?.app_id && config?.has_app_secret);
  const enabled = Boolean(config?.enabled);
  const online = status?.state === 'connected' && enabled;
  const bindings = Array.isArray(config?.bindings) ? config.bindings.map(feishuBinding) : [];
  const isDirect = (item) => Boolean(roomId) && item.room_id === roomId && (item.project_id || null) === pid;
  const directBindings = bindings.filter(isDirect);
  const allGroupsBindings = bindings.filter((item) => item.allow_all_groups === true && !isDirect(item));
  const bound = directBindings.length > 0 || allGroupsBindings.length > 0;
  const connected = online && bound;
  const statusLabel = connected
    ? '已连接'
    : bound && !online
      ? '已绑定（未在线）'
      : !configured
        ? '未配置机器人'
        : '未连接';
  return { configured, enabled, online, directBindings, allGroupsBindings, bound, connected, statusLabel };
}
