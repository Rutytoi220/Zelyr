mod gateway;

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            gateway::gateway_health,
            gateway::gateway_status,
            gateway::gateway_models,
            gateway::gateway_list_sessions,
            gateway::gateway_get_session,
            gateway::gateway_create_session,
            gateway::gateway_delete_session,
            gateway::gateway_chat,
            gateway::gateway_chat_stream,
            gateway::gateway_undo_backup,
            gateway::gateway_get_settings,
            gateway::gateway_update_settings,
            gateway::gateway_ollama_status,
            gateway::gateway_ollama_start,
            gateway::gateway_ollama_install,
            gateway::gateway_start,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Zelyr Desktop");
}
