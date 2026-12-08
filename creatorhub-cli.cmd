@echo off
rem CreatorHub 统一 CLI 启动器（Fork 扩展，独立文件，零改动上游脚本）。
rem 用法：creatorhub-cli.cmd --help
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  set "PY=python"
)

"%PY%" -m app.cli %*
