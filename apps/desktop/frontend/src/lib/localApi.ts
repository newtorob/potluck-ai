/**
 * HTTP client for the Python sidecar running at 127.0.0.1:8321.
 *
 * All inference and model management goes through this client.
 * Prompts never leave the machine - this API is strictly local.
 *
 * Base URL is configurable via VITE_LOCAL_API_URL for testing,
 * defaulting to the sidecar's hard-coded address.
 */

import type { ChatMessage, ChatOptions } from '@/types/chat';
import type { ModelAvailability, SplitModelPin, SplitSelection, SplitStatus } from '@/types/modelAvailability';
import type { Model, DownloadProgress } from '@/types/models';
import type { ModelUse } from '@/lib/modelRecommendations';
import { coordinatorBase } from '@/stores/connectionStore';

const LOCAL_BASE =
  (import.meta.env['VITE_LOCAL_API_URL'] as string | undefined) ?? 'http://127.0.0.1:8321';

// Coordinator URL - the Phase G control plane (separate from the local
// sidecar). Read from the runtime connection store (settings UI +
// localStorage) rather than a compile-time constant, so users can point
// at a coordinator on another machine in their fleet (LAN / Tailscale /
// hosted) without rebuilding. See `stores/connectionStore.ts` for the
// bootstrap precedence + persistence model. Imported below.

// ---------------------------------------------------------------------------
// Internal helpers
// ---------------------------------------------------------------------------

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body: unknown = await res.json().catch(() => ({}));
    const msg =
      typeof body === 'object' && body !== null && 'detail' in body
        ? String(body.detail)
        : res.statusText;
    throw new Error(`[localApi] ${res.status}: ${msg}`);
  }
  return res.json() as Promise<T>;
}

/**
 * Like handleResponse but treats 204 No Content as success, returning void.
 * Used for DELETE endpoints that return no body.
 */
async function handle204(res: Response): Promise<void> {
  if (res.status === 204) return;
  if (!res.ok) {
    const body: unknown = await res.json().catch(() => ({}));
    const msg =
      typeof body === 'object' && body !== null && 'detail' in body
        ? String(body.detail)
        : res.statusText;
    throw new Error(`[localApi] ${res.status}: ${msg}`);
  }
}

// ---------------------------------------------------------------------------
// Timed fetch - bounds every non-streaming sidecar/coordinator call
// ---------------------------------------------------------------------------

// Captured before any rewrite so the wrapper always calls the real global.
const nativeFetch = fetch;

// Default ceiling for fast local calls (health, lists, CRUD, settings). Without
// it, a hung or still-starting sidecar leaves the promise pending forever, and a
// polling loop then stacks a backlog of requests that all resolve at once.
const DEFAULT_TIMEOUT_MS = 30_000;
// Model load streams a large GGUF into VRAM; extraction runs model inference.
// Give them generous ceilings so a legitimately slow op is not aborted.
const LOAD_TIMEOUT_MS = 180_000;

/**
 * Wraps the native global with an automatic timeout. Streaming endpoints (SSE)
 * must not use this - they are long-lived and call nativeFetch() directly with
 * their own caller-provided abort signal. A signal passed in init is composed
 * with the timeout: whichever aborts first wins.
 */
async function timedFetch(
  input: string,
  init: RequestInit = {},
  timeoutMs = DEFAULT_TIMEOUT_MS,
): Promise<Response> {
  const ctrl = new AbortController();
  const incoming = init.signal ?? undefined;
  const onIncomingAbort = () => ctrl.abort(incoming?.reason);
  if (incoming) {
    if (incoming.aborted) ctrl.abort(incoming.reason);
    else incoming.addEventListener('abort', onIncomingAbort, { once: true });
  }
  const timer = setTimeout(
    () => ctrl.abort(new DOMException(`[localApi] timed out after ${timeoutMs}ms`, 'TimeoutError')),
    timeoutMs,
  );
  try {
    return await nativeFetch(input, { ...init, signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
    if (incoming) incoming.removeEventListener('abort', onIncomingAbort);
  }
}

// ---------------------------------------------------------------------------
// Readiness probes
// ---------------------------------------------------------------------------

/**
 * Response from GET /readiness/gpu-test.
 *
 * Runs a real device op (matrix multiply or equivalent) on the selected
 * runtime. ok=true means the GPU/runtime actually computed - not just
 * "a GPU is detected". This is an action, not a passive poll: it may take
 * a moment and should never be called on a polling interval.
 */
export interface GpuTestResult {
  ok: boolean;
  device: 'cuda' | 'mps' | 'dml' | 'cpu';
  ran: 'inference' | 'compute' | 'none';
  latency_ms: number;
  detail: string;
}

// ---------------------------------------------------------------------------
// Health
// ---------------------------------------------------------------------------

/** Pipeline-parallel engine status (mirror of PipelineParallelEngine.describe()). */
export interface PipelineStatus {
  model_id: string;
  strategy: 'pipeline';
  head_layers: number;
  n_layers: number;
  downstream: string;
  device: string;
  dtype: string;
}

/** Whole-model engine status (mirror of WholeModelEngine.describe()). Surfaced on
 *  /health under loaded_pipeline when a model fits on this machine alone (the
 *  auto-pipeline planner's whole-model short-circuit); shares the same slot as
 *  PipelineStatus, discriminated by `strategy`. */
export interface WholeModelStatus {
  model_id: string;
  strategy: 'whole-model';
  n_layers: number;
  device: string;
  dtype: string;
}

export interface HealthResponse {
  status: 'ok';
  model_loaded: boolean;
  active_model_id: string | null;
  /** Present when the shared runtime owns startup restoration. */
  model_restore?: { status: 'idle' | 'disabled' | 'loading' | 'restored' | 'failed' | 'cancelled'; model_id: string | null };
  /** Context window actually loaded into the runtime. Null when no model is loaded. */
  n_ctx_loaded?: number | null;
  /** Big Model Mode: list of llama.cpp RPC endpoints the current model
   *  is distributed across. Null when loaded locally or no model loaded. */
  loaded_rpc_servers?: string[] | null;
  /** Pipeline-parallel: the distributed engine's status (head layers, the
   *  downstream peer, device/dtype) when a model is loaded with the pipeline
   *  strategy. Null otherwise. The other WAN-viable "big model" path,
   *  sibling to loaded_rpc_servers. Also carries the whole-model engine's
   *  status (strategy 'whole-model') when the model fits on this machine alone. */
  loaded_pipeline?: PipelineStatus | WholeModelStatus | null;
  /** Shared (continuous) batching: true when the loaded model is served through
   *  a continuous batcher so concurrent requests share batched forward passes.
   *  Only the transformers paths (whole-model / pipeline) can be loaded this way;
   *  always false on the single-stream + llama.cpp paths. The frontend reads this
   *  as the source of truth for the shared-batching toggle. */
  continuous_batch?: boolean;
}

// ---------------------------------------------------------------------------
// Settings shapes (mirror Python PotluckSettings)
// ---------------------------------------------------------------------------

export interface RuntimeSettings {
  startup_model_id?: string | null;
  context_size: number;
  gpu_layers: number;
  threads: number;
  temperature: number;
  max_tokens: number;
}

export interface PrivacySettings {
  chat_history_enabled: boolean;
  telemetry_enabled: boolean;
  crash_reports_enabled: boolean;
  memory_enabled: boolean;
}

export interface NetworkSettings {
  contributor_mode: boolean;
  /** Who else the machine answers while the toggle is on. Absent or null:
   *  not chosen, which keeps what the build did before the choice existed. */
  contributor_audience?: 'mine' | 'circles' | 'everyone' | null;
  /** Coordinator jobs this machine serves at once; the contributor loop
   *  declines beyond it and heartbeats carry it. */
  max_concurrent_jobs: number;
  contributor_schedule: Record<string, unknown> | null;
  max_gpu_percent: number;
  /** HTTP base of the coordinator this node talks to. Synced from the
   *  connection setting so the sidecar can reach the open pool. */
  coordinator_url: string;
}

export interface AppSettingsShape {
  theme: 'system' | 'light' | 'dark';
  font_size: number;
}

export interface MemorySettings {
  enabled: boolean;
  auto_extract: boolean;
  auto_retrieve: boolean;
  extraction_frequency: number;
  max_memories: number;
  max_retrieval: number;
  min_confidence_for_retrieval: number;
  retention_days: number;
  categories_enabled: string[];
}

export interface VaultSettings {
  folder: string | null;
  last_scan_at: string | null;
  file_count: number;
  chunk_count: number;
}

export interface GatewaySettings {
  enabled: boolean;
  api_key: string;
  /** Route gateway requests for models not held locally or in the household
   *  through the coordinator to the open pool. Opt-in, default off. */
  pool_routing: boolean;
}

export interface BenchmarkResult {
  model_id: string | null;
  output_tokens: number;
  ttft_ms: number;
  duration_ms: number;
  tokens_per_sec: number;
}

export type PotluckSettingsPatch = {
  [K in keyof PotluckSettings]?: PotluckSettings[K] extends object
    ? Partial<PotluckSettings[K]>
    : PotluckSettings[K];
};

export interface PotluckSettings {
  runtime: RuntimeSettings;
  privacy: PrivacySettings;
  network: NetworkSettings;
  app: AppSettingsShape;
  memory: MemorySettings;
  vault: VaultSettings;
  gateway: GatewaySettings;
  models_path: string;
  active_model_id: string | null;
  active_project: string | null;
  /** Generic string→string bag for frontend UI preferences (theme, routing
   *  scope, sidebar state, onboarding flag, etc.). The backend deep-merges
   *  patches so writing one key never drops another. */
  ui: Record<string, string>;
}

// ---------------------------------------------------------------------------
// Chat history shapes (sidecar SQLite)
// ---------------------------------------------------------------------------

/** A persisted conversation row. The frontend chatStore mirrors this
 *  shape for hydration on app start and for round-tripping renames /
 *  deletes through the local API. `network_mode` is stored as 0/1 in
 *  SQLite; we coerce to bool at the type boundary. */
export interface PersistedConversation {
  id: string;
  title: string;
  project: string | null;
  network_mode: number; // 0/1 from SQLite
  network_model_slug: string | null;
  created_at: string;
  updated_at: string;
  message_count?: number; // present in list endpoint, absent in single-get
}

/** A persisted message row. served_by is null for local-sidecar messages
 *  and "contributor" for network-routed messages (carries the meta from
 *  the SSE stream). */
export interface PersistedMessage {
  id: string;
  conversation_id: string;
  role: 'system' | 'user' | 'assistant';
  content: string;
  status: 'complete' | 'streaming' | 'partial' | 'error';
  served_by: 'contributor' | 'local' | 'household' | null;
  output_tokens: number | null;
  duration_ms: number | null;
  finish_reason: string | null;
  created_at: string;
}

export interface PersistedConversationDetail extends PersistedConversation {
  messages: PersistedMessage[];
}

// Usage dashboard (sidecar SQLite, local-only). Everything here is computed
// and stored on-device; nothing is ever uploaded. Metadata only.
// ---------------------------------------------------------------------------

export type UsageScope = 'local' | 'my_machines' | 'circle' | 'pool';

export interface UsageSummary {
  requests: number;
  input_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  total_tokens: number;
  sessions: number;
  active_days: number;
  active_streak: number;
  success_rate: number;
  p95_latency_ms: number;
  avg_ttft_ms: number;
}

export interface UsageActivityDay {
  date: string; // "YYYY-MM-DD"
  tokens: number;
  requests: number;
}

export interface UsageModel {
  model_slug: string;
  tokens: number;
  requests: number;
}

export interface UsagePace {
  last_hour_tokens: number;
  last_24h_tokens: number;
  wow_change_pct: number | null;
  cache_hit_rate: number;
  avg_ttft_ms: number;
}

export interface UsageScopeBucket {
  tokens: number;
  requests: number;
}

export interface UsageSplit {
  window_days: number;
  consumed: Record<UsageScope, UsageScopeBucket>;
  served: Record<UsageScope, UsageScopeBucket>;
  consumed_total: number;
  served_total: number;
}

/** Metadata-only completion record posted for in-app requests the sidecar
 *  could not observe itself (circle / pool / my_machines chat routes renderer
 *  -> coordinator directly). Never carries prompt or response content. */
export interface UsageRecordInput {
  direction?: 'consumed' | 'served';
  scope?: UsageScope;
  model_slug?: string | null;
  input_tokens?: number;
  output_tokens?: number;
  ttft_ms?: number | null;
  duration_ms?: number | null;
  ok?: boolean;
  error_class?: string | null;
}

// ---------------------------------------------------------------------------
// API surface
// ---------------------------------------------------------------------------

export const localApi = {
  modelAvailability(signal?: AbortSignal): Promise<ModelAvailability> {
    return timedFetch(`${LOCAL_BASE}/models/available`, signal ? { signal } : {}).then(handleResponse<ModelAvailability>);
  },
  splitStatus(signal?: AbortSignal): Promise<SplitStatus> {
    return timedFetch(`${LOCAL_BASE}/split/status`, signal ? { signal } : {}).then(handleResponse<SplitStatus>);
  },
  modelIdentity(slug: string): Promise<SplitModelPin> {
    return timedFetch(`${LOCAL_BASE}/models/${encodeURIComponent(slug)}/identity`, {}, LOAD_TIMEOUT_MS)
      .then(handleResponse<{ model: SplitModelPin }>).then(result => result.model);
  },
  splitPlan(selection: SplitSelection): Promise<unknown> {
    return timedFetch(`${LOCAL_BASE}/split/plan`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(selection) }).then(handleResponse);
  },
  splitStart(selection: SplitSelection): Promise<SplitStatus> {
    return timedFetch(`${LOCAL_BASE}/split/start`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(selection) }).then(handleResponse<SplitStatus>);
  },
  splitStop(): Promise<SplitStatus> {
    return timedFetch(`${LOCAL_BASE}/split/stop`, { method: 'POST' }).then(handleResponse<SplitStatus>);
  },
  /** GET /health - liveness check; also tells us if a model is loaded */
  health(): Promise<HealthResponse> {
    return timedFetch(`${LOCAL_BASE}/health`).then((r) => handleResponse<HealthResponse>(r));
  },
  /**
   * GET /health/inference: backend, devices and, from engines that check the
   * model's answers, the `acceptance` result. Unlike /health this route needs
   * the engine token; Electron main attaches it to every renderer request to
   * the engine, as for the other routes. Returns the raw body: lib/acceptance.ts
   * reads only the part the app shows.
   */
  inferenceHealth(): Promise<Record<string, unknown>> {
    return timedFetch(`${LOCAL_BASE}/health/inference`).then((r) =>
      handleResponse<Record<string, unknown>>(r),
    );
  },

  // ---- Chat ----------------------------------------------------------------

  /**
   * POST /chat/completions with stream: true.
   * Returns the raw Response so the caller can pipe the body through
   * lib/streaming.ts to yield tokens as an async generator.
   */
  streamChat(messages: ChatMessage[], options: ChatOptions): Promise<Response> {
    const init: RequestInit = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        messages: messages.map(({ role, content }) => ({ role, content })),
        stream: true,
        temperature: options.temperature ?? 0.7,
        max_tokens: options.maxTokens ?? 2048,
      }),
    };
    if (options.abortSignal) init.signal = options.abortSignal;
    // Streaming SSE - raw fetch, no timeout (long-lived); caller owns the abort.
    return nativeFetch(`${LOCAL_BASE}/chat/completions`, init);
  },

  // ---- Models --------------------------------------------------------------

  modelSetupOptions(use: ModelUse, signal: AbortSignal): Promise<unknown> {
    return timedFetch(`${LOCAL_BASE}/models/setup-options?use=${encodeURIComponent(use)}`, { signal })
      .then((r) => {
        if (r.status === 404) throw new Error('Update the Potluck engine to get model recommendations.');
        return handleResponse<unknown>(r);
      });
  },

  listModels(): Promise<Model[]> {
    return timedFetch(`${LOCAL_BASE}/models`).then((r) => handleResponse<Model[]>(r));
  },

  installModel(id: string): Promise<{ status: string }> {
    return timedFetch(`${LOCAL_BASE}/models/${encodeURIComponent(id)}/install`, {
      method: 'POST',
    }).then((r) => handleResponse<{ status: string }>(r));
  },

  deleteModel(id: string): Promise<{ status: string }> {
    return timedFetch(`${LOCAL_BASE}/models/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }).then((r) => handleResponse<{ status: string }>(r));
  },

  loadModel(
    id: string,
    options: {
      rpc_servers?: string[];
      /** When set, loads with the pipeline-parallel strategy: the sidecar
       *  auto-orchestrates the household (picks pipeline-eligible peers,
       *  starts their stages) and runs the model split across them. `true`
       *  uses defaults; pass an object to pin device/dtype/max nodes. */
      pipeline?: boolean | { device?: string; dtype?: string; max_nodes?: number };
      /** Opt-in shared (continuous) batching for the transformers paths
       *  (whole-model / pipeline): concurrent requests share batched forward
       *  passes instead of serialising. Default off -> single-stream path is
       *  byte-for-byte unchanged. Ignored on the llama.cpp/GGUF path. */
      continuousBatch?: boolean;
    } = {},
  ): Promise<{
    model_path: string;
    load_time_seconds: number;
    rpc_servers?: string[] | null;
    strategy?: string;
    chain?: unknown;
    continuous_batch?: boolean;
  }> {
    // Two distributed strategies share this endpoint; an empty body loads locally.
    const body: Record<string, unknown> = {};
    if (options.pipeline) {
      // Pipeline-parallel - the sidecar orchestrates the household chain itself.
      body['pipeline_auto'] = options.pipeline === true ? {} : options.pipeline;
    } else if (options.rpc_servers && options.rpc_servers.length > 0) {
      // Big Model Mode - remote llama.cpp RPC backends as ggml devices. Requires
      // the Potluck-patched llama-cpp-python wheel; the sidecar surfaces a 501 if not.
      body['rpc_servers'] = options.rpc_servers;
    }
    // Opt-in only - when off, omit it so a plain local load still sends no body.
    // The sidecar ignores it on the GGUF path.
    if (options.continuousBatch) body['continuous_batch'] = true;
    const hasBody = Object.keys(body).length > 0;
    return timedFetch(`${LOCAL_BASE}/models/${encodeURIComponent(id)}/load`, {
      method: 'POST',
      ...(hasBody
        ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
        : {}),
    }, LOAD_TIMEOUT_MS).then((r) =>
      handleResponse<{
        model_path: string;
        load_time_seconds: number;
        rpc_servers?: string[] | null;
        strategy?: string;
        chain?: unknown;
        continuous_batch?: boolean;
      }>(r),
    );
  },

  /** Benchmark the currently loaded model: real tokens/sec + time-to-first-token. */
  benchmarkModel(): Promise<BenchmarkResult> {
    return timedFetch(`${LOCAL_BASE}/models/benchmark`, { method: 'POST' }, LOAD_TIMEOUT_MS).then(
      (r) => handleResponse<BenchmarkResult>(r),
    );
  },

  downloadProgress(id: string): Promise<DownloadProgress> {
    return timedFetch(`${LOCAL_BASE}/models/${encodeURIComponent(id)}/download-progress`).then((r) =>
      handleResponse<DownloadProgress>(r),
    );
  },

  // ---- Hardware ------------------------------------------------------------

  detectHardware(): Promise<Record<string, unknown>> {
    return timedFetch(`${LOCAL_BASE}/hardware`).then((r) =>
      handleResponse<Record<string, unknown>>(r),
    );
  },

  /**
   * GET /readiness/gpu-test - run a real device op and return whether the
   * GPU/runtime actually computed. Uses LOAD_TIMEOUT_MS because an inference
   * test can take several seconds on a cold runtime.
   *
   * This is an action: call only on explicit user gesture, never on a poll.
   */
  gpuTest(): Promise<GpuTestResult> {
    return timedFetch(`${LOCAL_BASE}/readiness/gpu-test`, {}, LOAD_TIMEOUT_MS).then((r) =>
      handleResponse<GpuTestResult>(r),
    );
  },

  // ---- Settings ------------------------------------------------------------

  getSettings(): Promise<PotluckSettings> {
    return timedFetch(`${LOCAL_BASE}/settings`).then((r) => handleResponse<PotluckSettings>(r));
  },

  updateSettings(patch: PotluckSettingsPatch): Promise<PotluckSettings> {
    return timedFetch(`${LOCAL_BASE}/settings`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }).then((r) => handleResponse<PotluckSettings>(r));
  },

  /** Generate + persist a fresh gateway API key (enables the gateway). Returns
   *  the new key for one-time display. Invalidates the previous key. */
  rotateGatewayKey(): Promise<{ enabled: boolean; api_key: string }> {
    return timedFetch(`${LOCAL_BASE}/settings/gateway/rotate`, {
      method: 'POST',
    }).then((r) => handleResponse<{ enabled: boolean; api_key: string }>(r));
  },

  // ---- Usage dashboard (sidecar SQLite, local-only) ------------------------

  usage: {
    summary(windowDays = 30): Promise<UsageSummary> {
      return timedFetch(`${LOCAL_BASE}/usage/summary?window=${windowDays}`).then((r) =>
        handleResponse<UsageSummary>(r),
      );
    },

    activity(rangeDays = 365): Promise<UsageActivityDay[]> {
      return timedFetch(`${LOCAL_BASE}/usage/activity?range=${rangeDays}`).then((r) =>
        handleResponse<UsageActivityDay[]>(r),
      );
    },

    models(limit = 8): Promise<UsageModel[]> {
      return timedFetch(`${LOCAL_BASE}/usage/models?limit=${limit}`).then((r) =>
        handleResponse<UsageModel[]>(r),
      );
    },

    pace(): Promise<UsagePace> {
      return timedFetch(`${LOCAL_BASE}/usage/pace`).then((r) => handleResponse<UsagePace>(r));
    },

    split(windowDays = 30): Promise<UsageSplit> {
      return timedFetch(`${LOCAL_BASE}/usage/split?window=${windowDays}`).then((r) =>
        handleResponse<UsageSplit>(r),
      );
    },

    /** Persist a completed in-app request the sidecar could not observe (see
     *  UsageRecordInput). Fire-and-forget: telemetry must never break a chat,
     *  so callers ignore the result and swallow errors. */
    record(input: UsageRecordInput): Promise<{ ok: boolean }> {
      return timedFetch(`${LOCAL_BASE}/usage/record`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(input),
      }).then((r) => handleResponse<{ ok: boolean }>(r));
    },
  },

  // ---- Chat history (sidecar SQLite, local-only) ---------------------------

  history: {
    list(opts: { project?: string | null; include_all?: boolean; limit?: number } = {}): Promise<PersistedConversation[]> {
      const params = new URLSearchParams();
      if (opts.include_all !== undefined) params.set('include_all', opts.include_all ? 'true' : 'false');
      if (opts.project !== undefined && opts.project !== null) params.set('project', opts.project);
      if (opts.limit !== undefined) params.set('limit', String(opts.limit));
      const qs = params.toString();
      return timedFetch(`${LOCAL_BASE}/chat/conversations${qs ? `?${qs}` : ''}`).then((r) =>
        handleResponse<PersistedConversation[]>(r),
      );
    },

    get(id: string): Promise<PersistedConversationDetail> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations/${encodeURIComponent(id)}`).then((r) =>
        handleResponse<PersistedConversationDetail>(r),
      );
    },

    create(body: {
      id?: string;
      title?: string;
      project?: string | null;
      network_mode?: boolean;
      network_model_slug?: string | null;
    }): Promise<PersistedConversation> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }).then((r) => handleResponse<PersistedConversation>(r));
    },

    update(id: string, patch: {
      title?: string;
      network_mode?: boolean;
      network_model_slug?: string | null;
      project?: string | null;
      project_set?: boolean;
    }): Promise<PersistedConversation> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      }).then((r) => handleResponse<PersistedConversation>(r));
    },

    delete(id: string): Promise<void> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations/${encodeURIComponent(id)}`, {
        method: 'DELETE',
      }).then((r) => handle204(r));
    },

    appendMessage(conversationId: string, body: {
      id?: string;
      role: 'user' | 'assistant' | 'system';
      content: string;
      status?: 'complete' | 'streaming' | 'partial' | 'error';
      served_by?: 'contributor' | 'local' | 'household' | null;
      output_tokens?: number | null;
      duration_ms?: number | null;
      finish_reason?: string | null;
    }): Promise<PersistedMessage> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations/${encodeURIComponent(conversationId)}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }).then((r) => handleResponse<PersistedMessage>(r));
    },

    updateMessage(messageId: string, patch: {
      content?: string;
      status?: 'complete' | 'streaming' | 'partial' | 'error';
      served_by?: 'contributor' | 'local' | 'household' | null;
      output_tokens?: number | null;
      duration_ms?: number | null;
      finish_reason?: string | null;
    }): Promise<{ id: string; updated: boolean }> {
      return timedFetch(`${LOCAL_BASE}/chat/messages/${encodeURIComponent(messageId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      }).then((r) => handleResponse<{ id: string; updated: boolean }>(r));
    },

    clearMessages(conversationId: string): Promise<{ removed: number }> {
      return timedFetch(`${LOCAL_BASE}/chat/conversations/${encodeURIComponent(conversationId)}/messages`, {
        method: 'DELETE',
      }).then((r) => handleResponse<{ removed: number }>(r));
    },
  },

  // ---- Coordinator health probe -------------------------------------------

  network: {
    /** GET /health on the coordinator. Used as a cheap reachability probe.
     *  coordinator-bare-fetch-ok: /health has no auth dependency server-side
     *  (see coordinator/routers/health.py) - a public liveness probe. */
    health(timeoutMs = 2000): Promise<boolean> {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      return nativeFetch(`${coordinatorBase()}/health`, { signal: controller.signal })
        .then((r) => r.ok)
        .catch(() => false)
        .finally(() => clearTimeout(timer));
    },
  },
};
