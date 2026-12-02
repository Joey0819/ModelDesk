import { API_BASE, apiFetch } from './api-base';

async function request(path = '', method = 'GET', body, options = {}) {
  let response;
  try {
    response = await apiFetch(`${API_BASE}/api${path}`, {
      method,
      signal: options.signal,
      ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json', ...options.headers }, body: JSON.stringify(body) }),
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
    throw new Error('飞书连接服务暂时无法访问，请检查运行 ModelDesk 的这台电脑上的服务。');
  }
  if (!response.ok) {
    let detail;
    try { detail = (await response.json()).detail; } catch { /* Preserve the failure. */ }
    if (Array.isArray(detail)) detail = detail.map((item) => item.msg).join('；');
    const error = new Error(typeof detail === 'string' ? detail : detail?.message || `飞书请求失败（${response.status}）`);
    error.status = response.status;
    error.code = detail?.code;
    throw error;
  }
  return response.json();
}
export const feishuApi = {
  get: () => request('/feishu'),
  save: async (body, revision) => {
    if (!revision) throw new Error('当前服务未提供飞书设置版本。请更新服务后重新打开设置。');
    return request('/feishu', 'PUT', body, { headers: { 'X-ModelDesk-Feishu-Revision': revision } });
  },
  test: () => request('/feishu/test', 'POST'),
  chats: (pageToken) => request(`/feishu/chats${pageToken ? `?page_token=${encodeURIComponent(pageToken)}` : ''}`),
  rooms: () => request('/feishu/rooms'),
  roomAccess: (roomId, projectId, signal) => request(`/groups/${encodeURIComponent(roomId)}/feishu${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`, 'GET', undefined, { signal }),
  activateRoom: (roomId, projectId, options = {}) => request(
    `/feishu/rooms/${encodeURIComponent(roomId)}/activate`,
    'POST',
    { project_id: projectId || null, ...options },
  ),
  enableAllGroups: (roomId, chatId, projectId) => request(`/feishu/rooms/${encodeURIComponent(roomId)}/binding/${encodeURIComponent(chatId)}/allow-all-groups`, 'PUT', { project_id: projectId || null }),
  saveRoomBinding: (roomId, body) => request(`/feishu/rooms/${encodeURIComponent(roomId)}/binding`, 'PUT', body),
  removeRoomBinding: (roomId, chatId, projectId) => request(`/feishu/rooms/${encodeURIComponent(roomId)}/binding/${encodeURIComponent(chatId)}${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`, 'DELETE'),
};
