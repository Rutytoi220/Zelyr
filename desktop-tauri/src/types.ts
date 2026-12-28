export interface HealthResponse {
  online: boolean;
  base_url: string;
  status?: string | null;
  version?: string | null;
  error?: string | null;
}

export interface ModelsResponse {
  ok: boolean;
  provider: string;
  active_model: string;
  models: string[];
}

export interface SessionSummary {
  session_id: string;
  title: string;
  updated_at?: string | number | null;
  message_count?: number | null;
}

export interface SessionsResponse {
  ok: boolean;
  sessions: SessionSummary[];
}

export interface SessionMessage {
  role: string;
  content: string;
  timestamp?: string | number | null;
  thought?: string | null;
  animate?: boolean;
}

export interface SessionDetailResponse {
  ok: boolean;
  session: SessionSummary;
  messages: SessionMessage[];
}

export interface CreateSessionResponse {
  ok: boolean;
  session: SessionSummary;
}

export interface ChatResponse {
  ok: boolean;
  reply: string;
  session_id: string;
  title: string;
  thought?: string | null;
}

export interface ActionResult {
  ok: boolean;
  message: string;
}
