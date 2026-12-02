import { useEffect, useRef, useState } from 'react';
import { workbenchApi } from '../api';
import { jobOutcomeStatus } from '../workbench-state';
import { useProjects } from '../project-context';
import { readableSize } from '../attachment-files';
import WorkspaceDialog from './WorkspaceDialog';
import AttachmentComposer from './AttachmentComposer';
import { Icon } from './WorkbenchResults';
import AutonomyTaskCenter from './AutonomyTaskCenter';
import './ProjectHub.css';

const labels = { chat: '多模型聊天', council: '匿名评审', camel: '角色对话', crewai: '任务协作', group: '模型群聊', camel_workforce: 'Workforce', crewai_flow: '条件流程', sdk_script: 'SDK 脚本', review: '代码审查' };
const statuses = { queued: '排队中', running: '运行中', complete: '已完成', completed: '已完成', partial: '部分完成', blocked: '受阻', error: '失败', failed: '失败', cancelled: '已停止', interrupted: '已中断' };

export default function ProjectHub({ attachmentIds = [], onAttachmentIds, includeShared = true, onIncludeShared, jobs = [], onOpenJob, onOpenReview, onOpenTodo, onOpenAutonomyTask, onOpenFeishu, status, showProjectBar = true }) {
  const hub = useProjects();
  const [name, setName] = useState(''), [description, setDescription] = useState(''), [path, setPath] = useState('');
  const [creating, setCreating] = useState(false), [error, setError] = useState('');
  const currentProject = useRef(hub.activeProjectId); currentProject.current = hub.activeProjectId;
  const create = async (event) => {
    event.preventDefault(); if (!name.trim() || creating) return; setCreating(true); setError('');
    try { await hub.createProject({ name: name.trim(), description: description.trim(), path: path.trim() || null }); setName(''); setDescription(''); setPath(''); }
    catch (failure) { setError(failure.message); } finally { setCreating(false); }
  };
  const choosePath = async () => { try { const selected = await window.modelDesk.chooseProjectDirectory(); if (selected) setPath(typeof selected === 'string' ? selected : selected.path); } catch (failure) { setError(failure.message); } };
  if (!showProjectBar && !hub.createOpen && !hub.managerOpen) return null;
  return <div className="project-hub">
    {showProjectBar && <div className="project-hub-bar"><label><Icon name="folder" size={17} /><span>当前项目</span><select aria-label="选择共享项目" value={hub.activeProjectId || ''} onChange={(event) => { hub.selectProject(event.target.value || null); setError(''); }}><option value="">未选择项目</option>{hub.projects.map((project) => <option value={project.id} key={project.id}>{project.name}{project.managed ? '' : ' · 本地目录'}</option>)}</select></label><button type="button" onClick={hub.openCreate}><Icon name="plus" size={15} />新建项目</button><button type="button" className="project-materials-trigger" disabled={!hub.activeProjectId} onClick={hub.openManager}><Icon name="library" size={16} />项目资料{hub.assets.length > 0 && <span>{hub.assets.length}</span>}</button>{hub.loading && <span className="project-hub-loading">正在读取项目…</span>}{onOpenAutonomyTask && <AutonomyTaskCenter key={hub.activeProjectId || "unassigned"} projectId={hub.activeProjectId} projectName={hub.activeProject?.name} onOpenTask={onOpenAutonomyTask} onOpenTodo={onOpenTodo} onOpenFeishu={onOpenFeishu} status={status} />}</div>}
    {hub.error && <p className="project-hub-service-error" role="alert">{hub.error}<button type="button" onClick={hub.refreshProjects}>重新连接</button></p>}
    {hub.createOpen && <section className="project-create-inline" aria-label="新建或选择项目"><header><div><strong>给资料一个项目空间</strong><span>不需要代码目录。名称填好就能继续上传、聊天或协作。</span></div><button type="button" className="icon-button" onClick={hub.closeCreate} disabled={creating} aria-label="关闭新建项目"><Icon name="close" size={18} /></button></header>{hub.projects.length > 0 && <label className="project-inline-existing"><span>也可直接使用已有项目</span><select value="" aria-label="把已选择文件加入现有项目" onChange={(event) => { if (event.target.value) hub.selectProject(event.target.value); }}><option value="">选择已有项目…</option>{hub.projects.map((project) => <option value={project.id} key={project.id}>{project.name}</option>)}</select></label>}<form onSubmit={create}><label><span>项目名称</span><input autoFocus value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：公众号选题、旅行计划、科研调研" maxLength={120} required /></label><label><span>说明（可选）</span><input value={description} onChange={(event) => setDescription(event.target.value)} placeholder="这个项目希望完成什么？" maxLength={2000} /></label><details><summary>绑定本地目录（可选，代码项目可使用）</summary><div className="project-optional-path"><input value={path} onChange={(event) => setPath(event.target.value)} placeholder="留空将创建受管理的资料空间" />{window.modelDesk?.chooseProjectDirectory && <button type="button" onClick={choosePath}>选择目录</button>}</div></details>{error && <p className="attachment-error" role="alert">{error}</p>}<footer><span>未填写目录时，上传资料保存在本机项目空间。</span><button type="submit" className="primary-button" disabled={creating || !name.trim()}>{creating ? '正在创建' : '创建并继续'}</button></footer></form></section>}
    <ProjectAssetsManager key={hub.activeProjectId || 'unassigned'} hub={hub} currentProject={currentProject}
      attachmentIds={attachmentIds} onAttachmentIds={onAttachmentIds} includeShared={includeShared}
      onIncludeShared={onIncludeShared} jobs={jobs} onOpenJob={onOpenJob} onOpenReview={onOpenReview}
      onOpenTodo={onOpenTodo} />
  </div>;
}

function ProjectDirectoryFiles({ projectId, query }) {
  const [catalog, setCatalog] = useState(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let current = true;
    workbenchApi.getProject(projectId).then((project) => {
      if (project.id !== projectId) throw new Error('返回的文件清单属于其他项目。');
      if (current) setCatalog({ paths: (project.files || []).map((file) => file.path), truncated: project.truncated, error: project.error });
    }).catch((failure) => { if (current) setCatalog({ error: failure.message }); });
    return () => { current = false; };
  }, [projectId, attempt]);

  const paths = catalog?.paths || [];
  const search = query.trim().toLowerCase();
  const matching = paths.filter((path) => path.toLowerCase().includes(search));
  return <section className="project-directory-files" aria-label="本地项目文件">
    <header><strong><Icon name="folder" size={15} />项目目录</strong>
      {catalog && !catalog.error && <span>{catalog.truncated ? '已列出 ' : ''}{paths.length} 个文件</span>}
    </header>
    {!catalog ? <p role="status">正在读取目录…</p> : catalog.error ?
      <p role="alert">{catalog.error} <button type="button" onClick={() => { setCatalog(null); setAttempt((value) => value + 1); }}>重新读取</button></p> :
      matching.length ? <ul tabIndex={0} aria-label="目录中的文件">{matching.map((path) => <li key={path}>{path}</li>)}</ul> :
      <p>{search ? '目录中没有匹配的文件。' : '此目录没有可列出的文件。'}</p>}
  </section>;
}

function ProjectAssetsManager({ hub, currentProject, attachmentIds, onAttachmentIds,
  includeShared, onIncludeShared, jobs, onOpenJob, onOpenReview, onOpenTodo }) {
  const [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [tab, setTab] = useState('assets'), [preview, setPreview] = useState(null), [query, setQuery] = useState('');
  const [editing, setEditing] = useState(false), [editName, setEditName] = useState(''), [editDescription, setEditDescription] = useState(''), [instructions, setInstructions] = useState('');
  const folderComposer = useRef(null);
  const updateShared = async (asset, shared) => {
    const id = hub.activeProjectId; setError('');
    try { await workbenchApi.updateAsset(id, asset.id, { shared }); await hub.refreshAssets(id); }
    catch (failure) { if (id === currentProject.current) setError(failure.message); }
  };
  const removeAsset = async (asset) => {
    const id = hub.activeProjectId; setError('');
    try { await workbenchApi.removeAsset(id, asset.id); await hub.refreshAssets(id); if (id === currentProject.current) { onAttachmentIds?.(attachmentIds.filter((value) => value !== asset.id)); setNotice('已移除项目中的这份上传资料。原本机文件保留。'); if (preview?.id === asset.id) setPreview(null); } }
    catch (failure) { if (id === currentProject.current) setError(failure.message); }
  };
  const editProject = () => { setEditName(hub.activeProject?.name || ''); setEditDescription(hub.activeProject?.description || ''); setInstructions(hub.activeProject?.instructions || ''); setEditing(true); };
  const saveProject = async (event) => { event.preventDefault(); const id = hub.activeProjectId; setError(''); try { await workbenchApi.updateProject(id, { name: editName.trim(), description: editDescription.trim(), instructions }); await hub.refreshProjects(); if (id === currentProject.current) { setEditing(false); setNotice('项目说明与工作要求已保存。'); } } catch (failure) { setError(failure.message); } };
  const hasDirectory = Boolean(hub.activeProject?.path && !hub.activeProject.managed);
  const filteredAssets = hub.assets.filter((asset) => `${asset.name} ${asset.relative_path}`.toLowerCase().includes(query.toLowerCase()));
  const projectJobs = jobs.filter((job) => (job.project_id || null) === hub.activeProjectId);
  const startProject = () => {
    hub.closeManager();
    hub.openCreate();
  };

  if (!hub.managerOpen) return null;
  return <WorkspaceDialog className="project-assets-manager" onDismiss={hub.closeManager} aria-label="项目资料与历史"><header><div><strong>{hub.activeProject?.name || '项目空间'}</strong><span>{hub.activeProject?.description || '项目资料可用于所有统一协作方式与 SDK、流程。'}</span></div><div className="project-manager-actions">{hub.activeProject && onOpenTodo && <button type="button" className="subtle-button" onClick={() => { hub.closeManager(); onOpenTodo(hub.activeProjectId); }}><Icon name="dashboard" size={15} />任务看板</button>}{hub.activeProjectId && <button type="button" className="subtle-button" onClick={() => { hub.closeManager(); onOpenReview?.(hub.activeProjectId); }}>代码审查</button>}<button type="button" className="icon-button" onClick={hub.closeManager} aria-label="关闭项目资料"><Icon name="close" size={19} /></button></div></header><div className="project-manager-tabs">{[['assets', '文件与图片'], ['folders', '文件夹'], ['history', '项目历史'], ['settings', '项目说明']].map(([id, label]) => <button type="button" key={id} className={tab === id ? 'selected' : ''} onClick={() => { setTab(id); setPreview(null); }}>{label}</button>)}</div><div className="project-manager-body">{error && <p className="attachment-error" role="alert">{error}</p>}{notice && <p className="attachment-notice" role="status">{notice}</p>}{!hub.activeProjectId ? <div className="project-manager-empty"><p>选择或新建一个项目后，再管理资料。</p>
        {hub.projects.length > 0 && <label className="project-inline-existing"><span>选择已有项目</span>
          <select value="" onChange={(event) => hub.selectProject(event.target.value)}>
            <option value="">选择项目…</option>
            {hub.projects.map((project) => <option value={project.id} key={project.id}>{project.name}</option>)}
          </select>
        </label>}
        <button type="button" onClick={startProject}>新建项目</button></div> : tab === 'assets' ? <><div className="project-assets-toolbar"><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索文件名或文件夹路径…" aria-label="搜索项目资料" /><span>{hub.assets.length} 项上传资料</span></div><AttachmentComposer compact attachmentIds={attachmentIds} onChange={onAttachmentIds} includeShared={includeShared} onIncludeShared={onIncludeShared} /><p className="project-assets-explanation">“本轮”只加入当前任务；“共用”会在项目任务中引用。原图像素与提取的文本实际送入模型，文件名不会替代内容。</p><div className="project-assets-list">{filteredAssets.map((asset) => <article className={asset.status !== 'ready' ? 'asset-unavailable' : ''} key={asset.id}><button type="button" className="asset-preview-button" onClick={() => setPreview(asset)} aria-label={`预览 ${asset.name}`}>{asset.kind === 'image' ? <img src={workbenchApi.assetUrl(asset)} alt={asset.name} /> : <Icon name="file" size={23} />}</button><div className="asset-row-main"><strong title={asset.relative_path || asset.name}>{asset.name}</strong><small title={asset.relative_path}>{asset.relative_path || asset.name}</small><span>{readableSize(asset.size)} · {asset.kind === 'image' ? `${asset.width || '?'} × ${asset.height || '?'} 像素` : asset.kind === 'text' ? '已提取文本' : '不能提供给模型'}{asset.truncated && ' · 文本已截断'}</span>{asset.reason && <p>{asset.reason}</p>}</div><div className="asset-row-choices"><label><input type="checkbox" disabled={asset.status !== 'ready'} checked={attachmentIds.includes(asset.id)} onChange={(event) => onAttachmentIds?.(event.target.checked ? [...new Set([...attachmentIds, asset.id])] : attachmentIds.filter((id) => id !== asset.id))} />本轮</label><label><input type="checkbox" disabled={asset.status !== 'ready'} checked={Boolean(asset.shared)} onChange={(event) => updateShared(asset, event.target.checked)} />共用</label><button type="button" onClick={() => removeAsset(asset)}>移除</button></div></article>)}</div>{!filteredAssets.length && !hasDirectory && <p className="project-manager-empty">{query ? '没有匹配的上传资料。' : '还没有资料。可添加图片、文档或选择文件夹中的文件。'}</p>}{hasDirectory && <ProjectDirectoryFiles key={hub.activeProject.path} projectId={hub.activeProjectId} query={query} />}{preview && <section className="asset-inline-preview"><header><strong title={preview.name}>{preview.name}</strong><div><a href={workbenchApi.assetUrl(preview)} download={preview.name}>下载资料副本</a><button type="button" onClick={() => setPreview(null)}>收起</button></div></header>{preview.kind === 'image' ? <img src={workbenchApi.assetUrl(preview)} alt={preview.name} /> : <pre>{preview.text_preview || preview.reason || '此格式尚不能提取文本。原文件保留在项目中。'}</pre>}</section>}</> : tab === 'folders' ? <><p className="project-assets-explanation">添加目录后先查看清单，再勾选要复制的文件；不会自动读入凭据、缓存或链接目录。</p><AttachmentComposer ref={folderComposer} compact attachmentIds={attachmentIds} onChange={onAttachmentIds} includeShared={includeShared} onIncludeShared={onIncludeShared} />{hub.activeProject?.folders?.map((folder) => <div className="project-folder-row" key={folder.id}><Icon name="folder" size={19} /><div><strong>{folder.name}</strong><small title={folder.path}>{folder.path}</small></div><button type="button" onClick={() => folderComposer.current?.previewFolder(folder, hub.activeProjectId).catch((failure) => setError(failure.message))}>选择要导入的文件</button><button type="button" onClick={async () => { try { await workbenchApi.removeFolder(hub.activeProjectId, folder.id); await hub.refreshProjects(); } catch (failure) { setError(failure.message); } }}>解除目录引用</button></div>)}<p className="project-assets-explanation">浏览器选择的文件夹会按相对路径上传；桌面版还可保留用户明确选择的本地目录引用。</p></> : tab === 'history' ? <div className="project-job-list">{projectJobs.length ? projectJobs.map((job) => { const outcome = jobOutcomeStatus(job); return <button type="button" key={job.id} onClick={() => { hub.closeManager(); onOpenJob?.(job); }}><span><strong title={job.prompt}>{job.prompt || '运行记录'}</strong><small>{labels[job.mode] || job.mode} · {new Date(job.created_at).toLocaleString('zh-CN')}</small></span><em className={`status-${outcome}`}>{statuses[outcome] || outcome}</em></button>; }) : <p className="project-manager-empty">这个项目还没有运行记录。上传资料后，就可以开始任务。</p>}</div> : editing ? <form className="project-settings-editor" onSubmit={saveProject}><label><span>项目名称</span><input value={editName} onChange={(event) => setEditName(event.target.value)} required /></label><label><span>说明</span><textarea rows={2} value={editDescription} onChange={(event) => setEditDescription(event.target.value)} /></label><label><span>项目工作要求</span><textarea rows={5} value={instructions} onChange={(event) => setInstructions(event.target.value)} placeholder="例如：使用中文；先核实来源再写作；附上引用。" /></label><button type="submit" className="primary-button">保存项目说明</button></form> : <div className="project-manager-settings"><h3>{hub.activeProject?.name}</h3><p>{hub.activeProject?.description || '尚未填写项目说明。'}</p><pre>{hub.activeProject?.instructions || '尚未填写项目工作要求。'}</pre><span>{hub.activeProject?.managed ? '受管理的本机资料空间' : '已绑定本地目录'}</span><button type="button" className="subtle-button" onClick={editProject}>编辑说明与工作要求</button></div>}</div></WorkspaceDialog>;
}
