# Zelyr Model Registry (`MODELS.md`)

> Auto-managed by `zelyr.engine.models_registry`. Manual edits to `tier`, `domains`,
> `vision`, `tools`, `max_complexity`, `enabled`, and `notes` are preserved on re-sync.
> Last synced: `2027-01-01 20:29 UTC`

| selector | provider | name | size_gb | tier | domains | vision | tools | max_complexity | installed | enabled | notes |
|---|---|---|---:|---|---|---|---:|---:|---|---|---|
| ollama/bonsai-2:27b | ollama | bonsai-2:27b | 8.30 | large | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 1.00 | yes | yes | auto-discovered |
| ollama/gemma4:12b | ollama | gemma4:12b | 8.00 | medium | casual,file_lookup,sysadmin,reasoning,vision | yes | yes | 0.80 | yes | yes | auto-discovered |
| ollama/gemma4:e4b | ollama | gemma4:e4b | 6.60 | small | casual,file_lookup,reasoning,vision | yes | yes | 0.55 | yes | yes | auto-discovered |
| ollama/hf.co/maternion/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M | ollama | hf.co/maternion/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M | 9.10 | medium | casual,file_lookup,sysadmin,reasoning,vision | yes | yes | 0.80 | yes | yes | auto-discovered |
| ollama/llama3.2:1b | ollama | llama3.2:1b | 1.30 | tiny | casual,file_lookup | no | yes | 0.35 | yes | yes | auto-discovered |
| ollama/llama3.2:3b | ollama | llama3.2:3b | 2.00 | small | casual,file_lookup | no | yes | 0.55 | yes | yes | auto-discovered |
| ollama/qwen2.5:3b | ollama | qwen2.5:3b | 1.90 | small | casual,file_lookup,coding | no | yes | 0.55 | yes | yes | auto-discovered |
| ollama/qwen2.5:7b | ollama | qwen2.5:7b | 4.70 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen3.5:0.8B | ollama | qwen3.5:0.8B | 1.30 | tiny | casual,file_lookup,coding,reasoning,vision | yes | yes | 0.35 | yes | yes | auto-discovered |
| ollama/qwen3.5:2b | ollama | qwen3.5:2b | 2.70 | tiny | casual,file_lookup,coding,reasoning,vision | yes | yes | 0.35 | yes | yes | auto-discovered |
| ollama/qwen3.5:4b | ollama | qwen3.5:4b | 3.30 | small | casual,file_lookup,coding,reasoning,vision | yes | yes | 0.55 | yes | yes | auto-discovered |
| ollama/qwen3.5:9B | ollama | qwen3.5:9B | 6.60 | medium | casual,file_lookup,sysadmin,coding,reasoning,vision | yes | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen3.6:35b-a3b | ollama | qwen3.6:35b-a3b | 22.00 | large | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 1.00 | yes | yes | auto-discovered |
| ollama/qwen36-1toknow:latest | ollama | qwen36-1toknow:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-256k:latest | ollama | qwen36-256k:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-32k:latest | ollama | qwen36-32k:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-48k:latest | ollama | qwen36-48k:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-512k:latest | ollama | qwen36-512k:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-64k:latest | ollama | qwen36-64k:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-min-1ctx:latest | ollama | qwen36-min-1ctx:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen36-min:latest | ollama | qwen36-min:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen3:0.6b | ollama | qwen3:0.6b | 0.51 | tiny | casual,file_lookup,coding,reasoning | no | yes | 0.35 | yes | yes | auto-discovered |
| ollama/qwen3:1.7b | ollama | qwen3:1.7b | 1.40 | tiny | casual,file_lookup,coding,reasoning | no | yes | 0.35 | yes | yes | auto-discovered |
| ollama/qwen3:4b | ollama | qwen3:4b | 2.50 | small | casual,file_lookup,coding,reasoning | no | yes | 0.55 | yes | yes | auto-discovered |
| ollama/qwen3:8b | ollama | qwen3:8b | 5.20 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen4:latest | ollama | qwen4:latest | 36.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/qwen:latest | ollama | qwen:latest | 2.30 | medium | casual,file_lookup,sysadmin,reasoning | no | yes | 0.80 | yes | yes | auto-discovered |
| ollama/smollm2:135m | ollama | smollm2:135m | 0.26 | tiny | casual,file_lookup | no | no | 0.35 | yes | yes | auto-discovered |
| ollama/127.0.0.1:5000/test/qwen3-copy:latest | ollama | 127.0.0.1:5000/test/qwen3-copy:latest | 2.50 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
| ollama/localhost:5000/test/qwen3-copy:latest | ollama | localhost:5000/test/qwen3-copy:latest | 2.50 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
| ollama/localhost:5000/test/qwen36-copy:latest | ollama | localhost:5000/test/qwen36-copy:latest | 22.00 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
| ollama/qwen36-text:latest | ollama | qwen36-text:latest | 2.50 | medium | casual,file_lookup,sysadmin,coding,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
| ollama/zz1:latest | ollama | zz1:latest | 2.50 | medium | casual,file_lookup,sysadmin,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
| ollama/zz2:latest | ollama | zz2:latest | 2.50 | medium | casual,file_lookup,sysadmin,reasoning | no | yes | 0.80 | no | yes | auto-discovered |
