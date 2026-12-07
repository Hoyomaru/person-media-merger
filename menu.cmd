@echo off
chcp 65001 >nul
rem pmm のメニュー。ダブルクリックで開きます（scripts\make_shortcut.ps1 でデスクトップに置けます）。
title pmm メニュー
cd /d "%~dp0"
".venv\Scripts\pmm.exe" menu
pause
