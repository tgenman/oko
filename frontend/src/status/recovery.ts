import type {Problem, RecoveryIntent, RuntimeStatus} from '../api/generated/types.gen';
export type Section = 'action' | 'wait' | 'object';
const presentation: Record<Problem['code'], {section: Section; title: string}> = {
  processor_not_configured: {section: 'action', title: 'No Model Selected'},
  public_ai_not_allowed: {section: 'action', title: 'Processing Not Allowed'},
  source_unavailable: {section: 'object', title: 'Source Temporarily Unavailable'},
  material_incomplete: {section: 'object', title: 'Item Not Fully Saved'},
  processing_failed: {section: 'object', title: 'Processing Failed'},
  youtube_rate_limited: {section: 'wait', title: 'YouTube Rate Limit Reached'},
  storage_unavailable: {section: 'action', title: 'Storage unavailable'},
  material_save_failed: {section: 'object', title: 'Could Not Save Item'},
  material_read_failed: {section: 'object', title: 'Could Not Read Local Item'},
};
export const section = (problem: Problem): Section => presentation[problem.code]?.section || 'object';
export const problemTitle = (problem: Problem) =>
  problem.code === 'processor_not_configured' &&
  problem.affected.some((r) => r.kind === 'processor' && r.processor_id === 'codex')
    ? 'No Codex Model Selected'
    : presentation[problem.code]?.title || problem.title;
export function problemConsequence(problem: Problem): string {
  switch (problem.code) {
    case 'processor_not_configured':
      return problem.affected.some((r) => r.kind === 'processor' && r.processor_id === 'codex')
        ? 'Summaries are not being generated yet.'
        : problem.consequence;
    case 'storage_unavailable':
      return 'Collection and processing are stopped.';
    case 'material_incomplete':
      return 'The available portion can still be read.';
    default:
      return problem.consequence;
  }
}
export const isNavigation = (intent: RecoveryIntent) =>
  ['configure_processor', 'change_setting', 'inspect_materials'].includes(intent.kind);
export function recoveryLabel(intent: RecoveryIntent): string {
  switch (intent.kind) {
    case 'configure_processor':
      return 'Configure Model';
    case 'change_setting':
      return 'Open Settings';
    case 'inspect_materials':
      return 'Show Items';
    case 'retry_material':
      return 'Retry Download';
    case 'retry_theses':
      return 'Retry Processing';
    case 'retry_filter':
      return 'Retry Filtering';
    case 'retry_collection':
      return intent.target.scope === 'feed'
        ? 'Refresh Source'
        : intent.target.scope === 'folder'
          ? 'Refresh Folder'
          : 'Refresh Sources';
  }
}
export function workText(state: RuntimeStatus): string {
  if (state.runtime_state === 'disabled') return 'Oko is off';
  if (state.runtime_state === 'stopped') return 'Oko stopped';
  if (state.runtime_state === 'unavailable') return 'Storage unavailable';
  const labels = state.work.flatMap((work) => {
    switch (work.phase) {
      case 'idle':
        return [];
      case 'collecting':
        return ['Collecting Sources'];
      case 'processing':
        return [work.operation === 'filter' ? 'Filtering' : 'Generating summary'];
      case 'waiting':
        return ['Waiting'];
    }
  });
  return [...new Set(labels)].join(' · ') || 'Done';
}
