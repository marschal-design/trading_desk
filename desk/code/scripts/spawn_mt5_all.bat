@echo off
REM Spawn all 8 portable MT5 terminals (process-level) using the canonical paths.
REM Thin wrapper around scripts/spawn_all_terminals.py — the real logic lives there.
REM To also log in + enable AutoTrading, run: python -m scripts.enable_autotrading --account <id>

cd /d "%~dp0.."
python -m scripts.spawn_all_terminals %*
