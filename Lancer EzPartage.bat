@echo off
rem Lance EzPartage (version script) sans fenetre de console.

where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0EzPartage.pyw"
    exit /b
)

where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw "%~dp0EzPartage.pyw"
    exit /b
)

echo Python est introuvable dans le PATH.
echo Installe-le depuis https://www.python.org/downloads/ puis relance ce fichier.
pause
