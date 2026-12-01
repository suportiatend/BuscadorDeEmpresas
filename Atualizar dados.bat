@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
echo Baixando a base de CNPJ da Receita Federal (cerca de 7 GB, pode levar de 20 minutos a 1 hora)...
echo.
py atualizar.py %*
echo.
pause
