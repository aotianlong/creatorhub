"""Grok (grok.com) 网页视频生成独立扩展模块。

严格遵循 FORK_GUIDE.md 低冲突规范：独立目录、独立 SQLite 存储与浏览器 Profile，
通过最小挂载点接入 CreatorHub，避免改动上游核心文件。
"""
from __future__ import annotations

from .plugin import install_grok_plugin

__all__ = ["install_grok_plugin"]
