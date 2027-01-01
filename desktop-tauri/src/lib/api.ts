import { invoke } from "@tauri-apps/api/core";
import type {
  ActionResult,
  ChatResponse,
  CreateSessionResponse,
  HealthResponse,
  ModelsResponse,
  SessionDetailResponse,
  SessionsResponse,
  SettingsResponse,
  StatusResponse,
  StreamStartResult,
  UiSettings,
  UndoBackupResponse,
} from "../types";

export const api = {
  health: () => invoke<HealthResponse>("gateway_health"),
  status: () => invoke<StatusResponse>("gateway_status"),
  models: () => invoke<ModelsResponse>("gateway_models"),
  listSessions: () => invoke<SessionsResponse>("gateway_list_sessions"),
  getSession: (sessionId: string) =>
    invoke<SessionDetailResponse>("gateway_get_session", { sessionId }),
  createSession: (title?: string) =>
    invoke<CreateSessionResponse>("gateway_create_session", { title: title ?? null }),
  deleteSession: (sessionId: string) =>
    invoke<ActionResult>("gateway_delete_session", { sessionId }),
  chat: (message: string, sessionId?: string | null) =>
    invoke<ChatResponse>("gateway_chat", {
      message,
      sessionId: sessionId ?? null,
    }),
  chatStream: (message: string, sessionId?: string | null) =>
    invoke<StreamStartResult>("gateway_chat_stream", {
      message,
      sessionId: sessionId ?? null,
    }),
  undoBackup: (backupId: string) =>
    invoke<UndoBackupResponse>("gateway_undo_backup", { backupId }),
  getSettings: () => invoke<SettingsResponse>("gateway_get_settings"),
  updateSettings: (updates: Partial<UiSettings>) =>
    invoke<SettingsResponse>("gateway_update_settings", { updates }),
  startGateway: () => invoke<ActionResult>("gateway_start"),
};
