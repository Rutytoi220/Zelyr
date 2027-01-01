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

export interface ToolChip {
  id: string;
  name: string;
  status: "running" | "done" | "error";
  summary?: string;
  args?: string;
  result?: string;
  duration_ms?: number;
  backup_id?: string | null;
  backup_action?: "modify" | "create" | null;
  undo_available?: boolean;
  undo_status?: string | null;
  undo_message?: string | null;
}

export interface UndoBackupResponse {
  ok: boolean;
  backup_id: string;
  status: string;
  error?: string | null;
  message: string;
  original_path?: string | null;
}

export interface SessionMessage {
  role: string;
  content: string;
  timestamp?: string | number | null;
  thought?: string | null;
  tools?: ToolChip[];
  animate?: boolean;
}

export interface StreamStartResult {
  used_stream: boolean;
}

export type ChatStreamEvent =
  | { type: "thought"; delta: string }
  | {
      type: "tool";
      id?: string;
      name: string;
      status: "running" | "done" | "error";
      summary?: string;
      args?: string;
      result?: string;
      duration_ms?: number;
      backup_id?: string | null;
      backup_action?: "modify" | "create" | null;
      undo_available?: boolean;
      undo_status?: string | null;
    }
  | { type: "token"; delta: string }
  | { type: "done"; session_id: string; title: string }
  | { type: "error"; message: string };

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

export interface UiSettings {
  safety_mode: "ask" | "autopilot";
  wayland_sandbox: "direct" | "headless";
  tool_schema_mode: "auto" | "compact" | "full";
  auto_syntax_check: boolean;
  show_thinking: boolean;
}

export interface SettingsResponse {
  ok: boolean;
  settings: UiSettings;
  wayland_backends: string[];
}

export interface OllamaStatusResponse {
  ok: boolean;
  installed: boolean;
  running: boolean;
  binary_path?: string | null;
  base_url?: string | null;
  download_url?: string | null;
  install_hint?: string | null;
  message?: string | null;
}
