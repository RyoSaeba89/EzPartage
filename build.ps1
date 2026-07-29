# Construit EzPartage.exe (fichier unique, sans dependance a installer).
#
# Prerequis : Python 3.10+ et PyInstaller  ->  pip install pyinstaller
# Usage     : .\build.ps1

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot

# Regenere l'icone depuis son script source (aucune dependance graphique)
python "$root\tools\make_icon.py" "$root\EzPartage.ico"

python -m PyInstaller --onefile --windowed --clean --noconfirm `
    --name "EzPartage" `
    --icon "$root\EzPartage.ico" `
    --add-data "$root\EzPartage.ico;." `
    --distpath "$root" `
    --workpath "$root\.build" `
    --specpath "$root\.build" `
    --exclude-module numpy --exclude-module PIL --exclude-module pytest `
    "$root\EzPartage.pyw"

Remove-Item "$root\.build" -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "`nTermine : $root\EzPartage.exe" -ForegroundColor Green
