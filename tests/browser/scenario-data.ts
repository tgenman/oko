// Compact synthetic scenario inputs for current reader packets.
// These are not HTTP contracts; actual responses validate against canonical v3.

export type EffectiveSettings = {
  effective: EffectiveValues;
  feed?: SubscriptionFeed;
  overrides: SettingOverrides;
};

export type EffectiveValues = {
  originals: {
    owner: string | null;
    scope: 'default' | 'oko' | 'folder' | 'feed';
    value: boolean;
  };
  prompt_filters: {
    owner: string | null;
    scope: 'default' | 'oko' | 'folder' | 'feed';
    value: string;
  };
  filter_enabled: {
    owner: string | null;
    scope: 'default' | 'oko' | 'folder' | 'feed';
    value: boolean;
  };
  prompt_theses: {
    owner: string | null;
    scope: 'default' | 'oko' | 'folder' | 'feed';
    value: string;
  };
  theses: {
    owner: string | null;
    scope: 'default' | 'oko' | 'folder' | 'feed';
    value: boolean;
  };
};

export type FeedVerification = {
  existing: SubscriptionFeed | null;
  kind: 'rss' | 'youtube';
  title: string;
  url: string;
  verification: string;
};

export type History = {
  available: number;
  cancelled?: boolean;
  count: number | null;
  count_text: string | null;
  date: string | null;
  discovery_error?: string | null;
  discovery_retry_at?: number | null;
  errors: Array<HistoryError>;
  frozen: boolean;
  incomplete: number;
  loaded: number;
  mode: 'count' | 'date';
  paused: boolean;
  requests?: number;
  resume?: number;
  retrying: number;
  run?: string;
  scan_complete: boolean;
  since: number | null;
  state: 'pending' | 'loading' | 'done' | 'selecting' | 'paused' | 'waiting' | 'cancelled';
  timezone: string;
  unavailable: number;
  viewed: number;
  waiting?: boolean;
  warnings?: Array<string>;
};

export type HistoryError = {
  item: string;
  message: string;
};

export type InitialHistoryStatus = {
  available: number;
  cancelled?: boolean;
  count: number | null;
  count_text: string | null;
  date: string | null;
  discovery_error?: string | null;
  discovery_retry_at?: number | null;
  errors: Array<HistoryError>;
  feed_id: string;
  frozen: boolean;
  incomplete: number;
  loaded: number;
  mode: 'count' | 'date';
  paused: boolean;
  requests?: number;
  resume?: number;
  retrying: number;
  run?: string;
  scan_complete: boolean;
  since: number | null;
  state: 'pending' | 'loading' | 'done' | 'selecting' | 'paused' | 'waiting' | 'cancelled';
  timezone: string;
  unavailable: number;
  viewed: number;
  waiting?: boolean;
  warnings?: Array<string>;
};

export type Job = {
  count: number;
  error: string | null;
  kind: 'discover' | 'fetch' | 'theses' | 'filter';
  status: 'pending' | 'running' | 'done' | 'cancelled';
};

export type Problem = {
  action: ProblemAction | null;
  code: string;
  consequence: string;
  created_at: number;
  id: string;
  next_at: number | null;
  next_step: string;
  objects: Array<ProblemObject>;
  operation?: string;
  reason?: string;
  section: 'action' | 'wait' | 'object';
  state: 'current' | 'retrying';
  title: string;
};

export type ProblemAction = {
  id?: string;
  kind: string;
  page?: string;
  scope?: 'oko' | 'folder' | 'feed';
};

export type ProblemObject = {
  id: string;
  kind: 'settings' | 'feed' | 'material';
  label: string;
};

export type ProblemSnapshot = {
  count: number;
  current: Array<Problem>;
  updated_at: number;
};

export type SettingOverrides = {
  originals?: boolean;
  prompt_filters?: string;
  filter_enabled?: boolean;
  prompt_theses?: string;
  theses?: boolean;
};

export type SourceStatus = {
  changes?: string | null;
  error?: string | null;
  feed_id: string;
  gap?: string | null;
  title: string;
};

export type Status = {
  debug_count?: number;
  debug_persistence_error?: string;
  error?: string | null;
  errors: Array<string>;
  initial_histories?: Array<InitialHistoryStatus>;
  jobs?: Array<Job>;
  live_tabs?: number;
  problems?: ProblemSnapshot;
  ready_sources: number;
  sources: Array<SourceStatus>;
  stage: string;
  stopped?: boolean;
  total_sources: number;
  youtube?: YouTube | null;
};

export type SubscriptionFeed = {
  connection?: string;
  folder_id: string;
  id: string;
  identity?: string;
  importance?: 'normal' | 'elevated' | 'high';
  initial_history?: History | null;
  kind: 'rss' | 'telegram' | 'youtube' | 'unresolved';
  original_urls?: Array<string>;
  public_ai?: boolean | null;
  telegram_username?: string | null;
  title: string;
  transport?: 'rss' | 'telegram' | 'youtube' | null;
};

export type SubscriptionFolder = {
  id: string;
  position: number;
  title: string;
};

export type Subscriptions = {
  feeds: Array<SubscriptionFeed>;
  folders: Array<SubscriptionFolder>;
};

export type YouTube = {
  address: string;
  has_password: boolean;
  has_username: boolean;
  mode: 'direct' | 'proxy';
  next_at: number;
  paused: boolean;
  reason: string;
  strikes: number;
};
