/** Rebuild streamed output from durable events without applying a replay twice. */
export function applyEvent(job, event) {
  if (!job || job.id !== event.job_id) return job;
  const events = job.events || [];
  if (event.seq && events.some((item) => item.seq === event.seq)) return job;
  const next = { ...job, events: [...events, event], updated_at: event.created_at || job.updated_at };
  if (event.type === 'started') next.status = 'running';
  if (event.type === 'delta') {
    const responses = [...(job.result?.responses || [])];
    const index = responses.findIndex((item) => item.model === event.model);
    if (index < 0) responses.push({ model: event.model, text: event.text });
    else responses[index] = { ...responses[index], text: (responses[index].text || '') + event.text };
    next.result = { ...job.result, responses };
  }
  if (event.type === 'stage') {
    const keys = { responses: 'stage1', rankings: 'stage2', synthesis: 'stage3' };
    next.result = { ...job.result, [keys[event.stage] || event.stage]: event.data, ...(event.metadata ? { metadata: event.metadata } : {}) };
    if (event.stage === 'context') { next.context_references = event.data?.references || []; next.context_truncated = Boolean(event.data?.truncated); }
    if (event.stage === 'memory_saved') next.remembered_memory = event.data;
    if (event.stage === 'conversational_context') next.context_history = event.data;
    if (event.stage === 'attachments') { next.attachments = event.data?.items || []; next.attachment_manifest = event.data?.manifest; next.history_attachment_manifest = event.data?.history_manifest; }
  }
  if (event.type === 'message') {
    const message = { model: event.model, round: event.round, content: event.content, ...Object.fromEntries(['member_id', 'member_name', 'role', 'phase'].filter((key) => event[key] !== undefined).map((key) => [key, event[key]])), ...(event.error !== undefined ? { error: event.error } : {}), ...(event.incomplete !== undefined ? { incomplete: event.incomplete } : {}) };
    next.result = { ...job.result, partial_failure: Boolean(job.result?.partial_failure || event.error || event.incomplete), messages: [...(job.result?.messages || []), message] };
  }
  if (event.type === 'delivery') {
    const delivery = event.delivery || event.data;
    if (delivery && typeof delivery === 'object' && !Array.isArray(delivery)) {
      next.group_delivery_mode = 'auto';
      next.result = { ...job.result, delivery: { ...job.result?.delivery, ...delivery } };
    }
  }
  if (event.type === 'autonomy' && event.autonomy && typeof event.autonomy === 'object' && !Array.isArray(event.autonomy)) {
    next.autonomy = { ...job.autonomy, ...event.autonomy };
  }
  if (event.type === 'framework_message') {
    next.result = { ...job.result, partial: true, messages: [...(job.result?.messages || []), { role: event.role, model: event.model, round: event.round, content: event.content }] };
    if (['research', 'finalization', 'finalization_error'].includes(event.phase)) {
      const { type: _type, seq: _seq, job_id: _job, created_at: _created, ...diagnostic } = event;
      next.result.format_diagnostics = [...(job.result?.format_diagnostics || []), { ...diagnostic, raw: event.raw ?? event.content }];
    }
  }
  if (event.type === 'framework_task') {
    const { type: _type, seq: _seq, job_id: _job, created_at: _created, ...task } = event;
    if (event.native_event) {
      // Native callbacks describe worker/task lifecycle, not finished task outputs.
      next.result = { ...job.result, partial: true, process: 'workforce', workforce_events: [...(job.result?.workforce_events || []), event.native_event] };
    } else {
      const tasks = [...(job.result?.tasks || [])];
      const index = task.id ? tasks.findIndex((item) => item.id === task.id) : -1;
      if (index < 0) tasks.push(task); else tasks[index] = task;
      next.result = { ...job.result, partial: true, tasks };
    }
  }
  if (['started', 'delivery', 'complete', 'error', 'cancelled'].includes(event.type)) {
    delete next.outcome_status;
    delete next.delivery_status;
  }
  if (event.type === 'complete') { next.status = 'complete'; next.result = event.result; }
  if (event.type === 'error') { next.status = 'error'; next.error = event.message; }
  if (event.type === 'cancelled') next.status = 'cancelled';
  return next;
}

export function jobOutcomeStatus(job) {
  if (!job?.status) return job?.outcome_status || 'queued';
  if (job.status !== 'complete') return job.status;
  const result = job.result;
  if (result && typeof result === 'object') {
    const delivery = result.delivery;
    if (delivery && typeof delivery === 'object') {
      const deliveryStatus = delivery.status;
      if (deliveryStatus === 'blocked') return 'blocked';
      const validationStatus = delivery.validation?.status;
      if (deliveryStatus === 'partial' || ['needs_revision', 'unavailable'].includes(validationStatus)) {
        return 'partial';
      }
      if (['planning', 'working', 'assembling'].includes(deliveryStatus)) return 'running';
      if (deliveryStatus === 'complete') return 'complete';
    }
    if (result.partial_failure || result.partial) return 'partial';
    return 'complete';
  }
  if (job.outcome_status) return job.outcome_status;
  if (job.delivery_status === 'blocked') return 'blocked';
  if (job.delivery_status === 'partial') return 'partial';
  if (['planning', 'working', 'assembling'].includes(job.delivery_status)) return 'running';
  return 'complete';
}

export function hydrateJob(saved) {
  const replayed = (saved.events || []).reduce(applyEvent, { ...saved, events: [], result: null });
  return { ...replayed, status: saved.status, result: saved.result ?? replayed.result, error: saved.error || replayed.error };
}
