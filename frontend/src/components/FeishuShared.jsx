/* eslint-disable react-refresh/only-export-components -- reason=FeishuShared co-locates shared Feishu UI components with their paired formatters and chat discovery hook expires=2027-12-31 */
import { Fragment, useCallback, useEffect, useId, useRef, useState } from 'react';
import { feishuApi } from '../feishu-api';
import { feishuSenderIds } from '../feishu-state';
import { NEUTRAL_MACHINE } from '../machine';

export const RECEIPT_STATES = {
  received: '已接收指令', dispatching: '正在派发', monitoring: '正在等待任务',
  attention: '任务有待处理事项', delivered: '回传已确认', needs_attention: '收发需要处理', rejected: '指令已拒绝',
};

const ISSUE_RECEIPT_STATES = new Set(['attention', 'needs_attention', 'rejected']);

const BINDING_TOGGLES = [
  { key: 'natural_language_tasks', label: '直接用自然语言派发任务', help: '单独发一条需求即可开始新任务。要修改自己的任务，回复它的回执或成果，写下修改要求。群聊中请 @机器人。' },
  { key: 'allow_all_groups', label: '允许此会话访问与切换全部 ModelDesk 项目群', help: <>开启后，在飞书发送 <code>/modeldesk groups</code> 查看所有项目群，<code>/modeldesk use 群名</code> 切换，或 <code>/modeldesk to 群名 任务</code> 直接派发。</> },
  { key: 'push_group_results', label: '将本群在桌面端 / 自动化完成的成果自动推送到飞书', help: '开启后，在本机桌面端或群聊自动化完成的新任务会自动推送摘要与附件到此飞书会话。' },
];

export function receiptTimeLabel(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function selectFeishuReceipts(recent, { chatIds = null, limit = 5 } = {}) {
  if (!Array.isArray(recent) || (chatIds && !chatIds.size)) return [];
  return recent
    .filter((item) => item && typeof item.id === 'string' && (!chatIds || chatIds.has(item.chat_id)))
    .sort((a, b) => String(b.updated_at || b.created_at || '').localeCompare(String(a.updated_at || a.created_at || '')))
    .slice(0, limit);
}

export function padLatin(value, { before = false, after = false } = {}) {
  const text = String(value || '');
  const leading = before && /^[A-Za-z0-9]/.test(text) ? ' ' : '';
  const trailing = after && /[A-Za-z0-9]$/.test(text) ? ' ' : '';
  return `${leading}${text}${trailing}`;
}

export function useFeishuChatDiscovery() {
  const [chats, setChats] = useState([]);
  const [pageToken, setPageToken] = useState(null);
  const aliveRef = useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => { aliveRef.current = false; };
  }, []);
  const loadMore = useCallback(async () => {
    const result = await feishuApi.chats(pageToken);
    const items = Array.isArray(result?.items) ? result.items.filter((item) => typeof item?.chat_id === 'string' && item.chat_id) : [];
    if (!aliveRef.current) return { items, aborted: true };
    setChats((previous) => [...new Map([...previous, ...items].map((item) => [item.chat_id, item])).values()]);
    setPageToken(result?.has_more && typeof result.page_token === 'string' ? result.page_token : null);
    return { items, aborted: false };
  }, [pageToken]);
  const reset = useCallback(() => { setChats([]); setPageToken(null); }, []);
  return { chats, pageToken, hasMore: Boolean(pageToken), loadMore, reset };
}

export function FeishuReceiptList({ records = [], emptyText = '暂无指令回执。', emptyClassName, issueClassName = 'feishu-receipt-issue', limit = 5 }) {
  const items = selectFeishuReceipts(records, { limit });
  if (!items.length) return <p className={emptyClassName}>{emptyText}</p>;
  return <ol>{items.map((record) => {
    const timestamp = record.updated_at || record.created_at;
    return <li key={record.id}>
      <header>
        <strong className={ISSUE_RECEIPT_STATES.has(record.state) ? issueClassName : ''}>{RECEIPT_STATES[record.state] || '状态待核对'}</strong>
        <time dateTime={timestamp}>{receiptTimeLabel(timestamp)}</time>
      </header>
      {typeof record.reason === 'string' && record.reason && <p>{record.reason}</p>}
      <div>
        {typeof record.chat_id === 'string' && record.chat_id && <code>飞书会话：{record.chat_id}</code>}
        {typeof record.job_id === 'string' && record.job_id && <code>关联任务：{record.job_id}</code>}
      </div>
    </li>;
  })}</ol>;
}

export function FeishuBindingPermissions({ binding, onPatch, machine = NEUTRAL_MACHINE, variant = 'settings', senderAriaLabel }) {
  const senderInputId = useId();
  const isDialog = variant === 'dialog';
  const checkClass = isDialog ? 'group-feishu-check' : 'connection-enabled';
  const senderValue = binding.sender_text ?? (binding.allowed_sender_ids || []).join('\n');
  const toggles = BINDING_TOGGLES.map(({ key, label, help }) => (
    <Fragment key={key}>
      <label className={checkClass}>
        <input type="checkbox" checked={Boolean(binding[key])} onChange={(event) => onPatch({ [key]: event.target.checked })} />
        <span>{label}</span>
      </label>
      {!isDialog && <p className="connection-help">{help}</p>}
    </Fragment>
  ));
  const senderTextarea = (
    <textarea
      id={isDialog ? senderInputId : undefined}
      aria-label={senderAriaLabel}
      rows={2}
      value={senderValue}
      spellCheck={false}
      placeholder="留空：允许此会话中的所有用户；每行一个 ou_… 开头的 Open ID 可限制发起人"
      onChange={(event) => onPatch({ sender_text: event.target.value, allowed_sender_ids: feishuSenderIds(event.target.value) })}
    />
  );
  const advancedContent = <>
    {isDialog
      ? <div className="group-feishu-field"><label htmlFor={senderInputId}>允许的用户 Open ID（可选）</label>{senderTextarea}</div>
      : <label><span>允许的用户 Open ID（可选）</span>{senderTextarea}</label>}
    <label className={checkClass}>
      <input type="checkbox" checked={Boolean(binding.allow_native)} onChange={(event) => onPatch({ allow_native: event.target.checked })} />
      <span>允许此会话触发{machine.short}原生 Agent（如 Muse）</span>
    </label>
    {!isDialog && <p className="connection-help">默认关闭。开启后，此会话中获准的用户可让任务操作本机原生应用；{padLatin(machine.short, { after: true })}仍需解锁并授予所需权限。代码合入保留审批。</p>}
  </>;
  return <>
    {isDialog ? <div className="group-feishu-toggles">{toggles}</div> : toggles}
    <details className={isDialog ? 'group-feishu-advanced' : 'feishu-binding-advanced'}>
      <summary>发起人限制与本机权限</summary>
      {isDialog ? <div className="group-feishu-advanced-body">{advancedContent}</div> : advancedContent}
    </details>
  </>;
}
